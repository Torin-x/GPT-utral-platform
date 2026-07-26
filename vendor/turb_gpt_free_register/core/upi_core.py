"""WebUI-facing adapter for the vendored reference Mode5 UPI engine."""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from typing import Callable

from . import upi_exe_engine as engine


CancelCheck = Callable[[], bool] | None
ProgressCallback = Callable[[str, str, dict], None] | None

_ENGINE_LOCK = threading.RLock()
_UPI_URL_RE = re.compile(r"https://payments\.stripe\.com/upi/instructions/[^\s\"'<>]+")


class UpiFlowError(RuntimeError):
    def __init__(self, stage: str, message: str) -> None:
        self.stage = str(stage or "reference_mode5")
        self.message = str(message or "reference Mode5 UPI failed")
        super().__init__(f"{self.stage}: {self.message}")


@contextmanager
def _cancelable_engine_lock(cancel_check: CancelCheck):
    while not _ENGINE_LOCK.acquire(timeout=0.2):
        if cancel_check and cancel_check():
            raise UpiFlowError("cancelled", "operation cancelled")
    try:
        if cancel_check and cancel_check():
            raise UpiFlowError("cancelled", "operation cancelled")
        yield
    finally:
        _ENGINE_LOCK.release()


def _emit(progress: ProgressCallback, stage: str, message: str, **data) -> None:
    if progress is None:
        return
    try:
        progress(stage, message, data)
    except TypeError:
        progress(stage, message)  # type: ignore[misc]


def _stage_for_log(message: str) -> str:
    text = str(message or "").lower()
    if "checkout" in text:
        return "checkout"
    if "proxy-alloc" in text or "proxy pin" in text:
        return "proxy"
    if "promotion" in text or "promo" in text:
        return "promotion"
    if "stripe" in text and "confirm" in text:
        return "payment_confirm"
    if "approve" in text:
        return "approve"
    if "upi_zero_link" in text or "upi link ready" in text:
        return "completed"
    return "reference_mode5"


def _normalize_proxy_pool(value: str, fallback: str, stage: str) -> str:
    proxies = engine.parse_proxy_text(value or fallback)
    if not proxies:
        raise UpiFlowError(stage, f"{stage} proxy pool is required")
    return "\n".join(proxies)


def generate_opll_upi_long_link(
    access_token: str,
    checkout_proxy_url: str,
    promotion_proxy_url: str,
    provider_proxy_url: str,
    checkout_client: str = "curl",
    approve_attempt_count: int = 2,
    request_timeout: int = 8,
    cancel_check: CancelCheck = None,
    progress: ProgressCallback = None,
    exit_country: str = "IN",
    promotion_country: str = "",
    checkout_country: str = "IN",
    billing_mode: str = "trial",
    checkout_proxy_pool: str = "",
    promotion_proxy_pool: str = "",
    provider_proxy_pool: str = "",
    preferred_checkout_proxy: str = "",
    preferred_provider_proxy: str = "",
    preferred_billing_profile: dict | None = None,
) -> dict:
    """Run the copied Mode5 state machine and preserve the WebUI result shape."""
    del (
        checkout_client,
        approve_attempt_count,
        request_timeout,
        exit_country,
        promotion_country,
        checkout_country,
        preferred_checkout_proxy,
        preferred_provider_proxy,
        preferred_billing_profile,
    )
    if cancel_check and cancel_check():
        raise UpiFlowError("cancelled", "operation cancelled")

    token = engine.normalize_access_token(access_token)
    if not token:
        raise UpiFlowError("token", "access_token is empty")
    if str(billing_mode or "trial").strip().lower() != "trial":
        raise UpiFlowError(
            "billing_mode",
            "the reference Mode5 engine only supports zero-INR trial UPI",
        )

    checkout_proxies = _normalize_proxy_pool(
        checkout_proxy_pool, checkout_proxy_url, "IN channel"
    )
    promotion_proxies = _normalize_proxy_pool(
        promotion_proxy_pool, promotion_proxy_url, "BR promotion"
    )
    provider_proxies = _normalize_proxy_pool(
        provider_proxy_pool, provider_proxy_url or checkout_proxies, "IN provider"
    )
    captured_logs: list[str] = []
    original_log = engine.log

    def web_log(message: str, prefix: str = "") -> None:
        engine.raise_if_cancelled()
        line = f"{prefix}{message}" if prefix else str(message)
        captured_logs.append(line)
        if len(captured_logs) > 200:
            del captured_logs[:-200]
        _emit(progress, _stage_for_log(line), line)

    with _cancelable_engine_lock(cancel_check):
        previous_cancel_check = engine.set_cancel_check(cancel_check)
        engine.log = web_log
        try:
            result_url = str(
                engine.run(
                    token,
                    "",
                    checkout_proxy_pool=checkout_proxies,
                    promotion_proxy_pool=promotion_proxies,
                    provider_proxy_pool=provider_proxies,
                    promotion_region="BR",
                )
                or ""
            ).strip()
            details = dict(engine.LAST_UPI_DETAILS)
        except engine.OperationCancelledError as exc:
            raise UpiFlowError("cancelled", "operation cancelled") from exc
        except Exception as exc:
            error = UpiFlowError("reference_mode5", str(exc))
            error.billing_profile = dict(
                engine.LAST_UPI_DETAILS.get("billing_profile") or {}
            )
            raise error from exc
        finally:
            engine.log = original_log
            engine.set_cancel_check(previous_cancel_check)

    if cancel_check and cancel_check():
        raise UpiFlowError("cancelled", "operation cancelled")
    if not result_url:
        error = UpiFlowError(
            "reference_mode5",
            captured_logs[-1] if captured_logs else "reference Mode5 returned an empty result",
        )
        error.billing_profile = dict(details.get("billing_profile") or {})
        raise error

    upi_url = str(details.get("upi_url") or "").strip()
    if not upi_url:
        match = _UPI_URL_RE.search(result_url)
        upi_url = match.group(0) if match else ""
    if not _UPI_URL_RE.fullmatch(upi_url):
        raise UpiFlowError("result", "reference Mode5 did not return a UPI instructions URL")

    _emit(progress, "completed", "reference Mode5 generated UPI instructions", upi_url=upi_url)
    return {
        "billing_mode": "trial",
        "payment_method_country": "IN",
        "payment_method_type": "upi",
        "provider_redirect_url": upi_url,
        "long_url": upi_url,
        "upi_url": upi_url,
        "upi_qr_svg": "",
        "upi_qr_png": "",
        "upi_qr_expires_at": "",
        "upi_confirmation_mode": str(
            details.get("confirmation_mode") or "reference_mode5_protocol"
        ),
        "requested_checkout_country": "IN",
        "requested_payment_method_country": "IN",
        "checkout_proxy_country": "IN",
        "promotion_proxy_country": "BR",
        "payment_proxy_country": "IN",
        "approval_proxy_country": "IN",
        "checkout_proxy_route": "reference_in_pool",
        "promotion_proxy_route": "reference_br_pool",
        "payment_proxy_route": "reference_in_pool",
        "approve_proxy_route": "reference_in_br_plan",
        "successful_checkout_proxy": "",
        "successful_provider_proxy": "",
        "billing_profile": dict(details.get("billing_profile") or {}),
        "amount": details.get("amount"),
        "amount_source": details.get("amount_source"),
        "attempts_used": int(details.get("attempts_used") or 0),
        "approve_attempt": int(details.get("approve_attempt") or 0),
        "engine_source": "pix-link-extractor-webui-clean/upi reference Mode5",
        "reference_run_dir": str(details.get("reference_run_dir") or ""),
        "reference_stage": str(details.get("stage") or ""),
        "engine_logs": captured_logs[-80:],
    }
