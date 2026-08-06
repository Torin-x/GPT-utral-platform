from __future__ import annotations

from contextlib import ExitStack, contextmanager
import importlib.util
from pathlib import Path
import random
import re
import sys
import threading
from types import ModuleType
from typing import Any, Callable, Iterator

from workbenches.proxy_config import normalize_paypal_proxy_lines


class PaypalExtractError(RuntimeError):
    def __init__(self, message: str, *, error_code: str = "paypal_link_failed") -> None:
        super().__init__(message)
        self.error_code = error_code


_SOURCE_ROOT = Path(__file__).resolve().parents[1] / "paypal_global_rotation_source"
_SOURCE_CORE_PATH = _SOURCE_ROOT / "core.py"
_SOURCE_MODULE_NAME = "_paypal_global_rotation_sanitized_core"
_SOURCE_LOCK = threading.Lock()
_SOURCE_CORE: ModuleType | None = None
_SOURCE_PAYMENT_MODE = "PAYPAL全球轮转"


def load_paypal_global_source_core() -> ModuleType:
    global _SOURCE_CORE
    if _SOURCE_CORE is not None:
        return _SOURCE_CORE
    with _SOURCE_LOCK:
        if _SOURCE_CORE is not None:
            return _SOURCE_CORE
        if not _SOURCE_CORE_PATH.is_file():
            raise PaypalExtractError(
                f"Sanitized PayPal source is missing: {_SOURCE_CORE_PATH}",
                error_code="paypal_source_missing",
            )
        spec = importlib.util.spec_from_file_location(
            _SOURCE_MODULE_NAME,
            _SOURCE_CORE_PATH,
        )
        if spec is None or spec.loader is None:
            raise PaypalExtractError(
                "Unable to load sanitized PayPal source",
                error_code="paypal_source_load_failed",
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SOURCE_MODULE_NAME] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(_SOURCE_MODULE_NAME, None)
            raise
        _SOURCE_CORE = module
        return module


@contextmanager
def _source_import_path() -> Iterator[None]:
    source_path = str(_SOURCE_ROOT)
    inserted = source_path not in sys.path
    if inserted:
        sys.path.insert(0, source_path)
    try:
        yield
    finally:
        if inserted:
            try:
                sys.path.remove(source_path)
            except ValueError:
                pass


def _pool_from_text(value: str) -> list[str]:
    return normalize_paypal_proxy_lines(value)


@contextmanager
def _proxy_route(proxy: str, outer_proxy: str) -> Iterator[str]:
    outer = str(outer_proxy or "").strip()
    if not outer:
        yield proxy
        return

    from . import kakao_extract

    server, runtime_proxy = kakao_extract.start_chained_proxy_bridge(proxy, outer)
    try:
        yield runtime_proxy
    finally:
        kakao_extract.close_proxy_bridge(server)


def _masked_error(core: ModuleType, error: Exception, *proxies: str) -> str:
    message = str(error or "")
    for proxy in proxies:
        raw = str(proxy or "").strip()
        if raw:
            message = message.replace(raw, str(core.mask_proxy_url(raw)))
    return re.sub(
        r"((?:https?|socks5h?|socks4a?)://[^:@/\s]+):[^@/\s]+@",
        r"\1:***@",
        message,
        flags=re.I,
    )


def _error_code(message: str) -> str:
    lowered = str(message or "").lower()
    if "http 401" in lowered or "unauthorized" in lowered:
        return "paypal_unauthorized"
    if "promo" in lowered and "http 403" in lowered:
        return "paypal_promotion_forbidden"
    if "checkout" in lowered and "http 403" in lowered:
        return "paypal_checkout_forbidden"
    if "did not expose paypal" in lowered:
        return "paypal_not_exposed"
    if "did not extract ba or pm link" in lowered:
        return "paypal_result_missing"
    return "paypal_link_failed"


def run_paypal_extract(
    *,
    token: str,
    main_proxy_pool: str,
    promotion_proxy_pool: str,
    max_attempts: int = 100,
    billing_country: str = "JP",
    payment_locale: str = "en",
    billing_email: str = "",
    chatgpt_cookie: str = "",
    outer_proxy: str = "",
    run_item_id: int = 0,
    progress: Callable[[str, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    access_token = str(token or "").strip()
    if not access_token:
        raise PaypalExtractError(
            "PayPal extraction requires an access token",
            error_code="missing_access_token",
        )
    main_pool = _pool_from_text(main_proxy_pool)
    promotion_pool = _pool_from_text(promotion_proxy_pool)
    if not main_pool:
        raise PaypalExtractError(
            "PAYPAL global rotation requires a main proxy pool",
            error_code="paypal_main_proxy_empty",
        )
    if not promotion_pool:
        raise PaypalExtractError(
            "PAYPAL global rotation requires a promotion proxy pool",
            error_code="paypal_promotion_proxy_empty",
        )

    core = load_paypal_global_source_core()
    normalized_country = core.normalize_paypal_global_billing_country(
        str(billing_country or "JP")
    )
    normalized_locale = core.normalize_paypal_global_payment_locale(
        str(payment_locale or "en")
    )
    attempts = max(1, min(500, int(max_attempts or 100)))
    failures: list[str] = []

    def cancelled() -> bool:
        return bool(should_cancel and should_cancel())

    def report(stage: str, message: str) -> None:
        if cancelled():
            raise PaypalExtractError(
                "PayPal extraction cancelled",
                error_code="cancelled",
            )
        if progress:
            progress(str(stage or "extracting"), str(message or stage or "PayPal"))

    with _source_import_path():
        for attempt in range(1, attempts + 1):
            if cancelled():
                raise PaypalExtractError(
                    "PayPal extraction cancelled",
                    error_code="cancelled",
                )
            main_proxy = core.normalize_proxy_url(
                random.choice(main_pool),
                default_scheme="socks5h",
            )
            promotion_proxy = core.normalize_proxy_url(
                random.choice(promotion_pool),
                default_scheme="socks5h",
            )
            # Match the standalone source app's _build_stage_proxy path. Some
            # providers expose a sid token in userinfo/query which must rotate
            # once per attempt while remaining sticky within that attempt.
            main_proxy = core.randomize_proxy_sid(main_proxy)
            promotion_proxy = core.randomize_proxy_sid(promotion_proxy)
            def emit(payload: dict[str, Any]) -> None:
                report(
                    str(payload.get("stage_key") or payload.get("event") or "extracting"),
                    str(payload.get("stage_label") or payload.get("event") or "PayPal"),
                )

            try:
                with ExitStack() as stack:
                    runtime_main_proxy = stack.enter_context(
                        _proxy_route(main_proxy, outer_proxy)
                    )
                    runtime_promotion_proxy = stack.enter_context(
                        _proxy_route(promotion_proxy, outer_proxy)
                    )
                    route_label = (
                        f"main {core.mask_proxy_url(main_proxy)} | "
                        f"promotion {core.mask_proxy_url(promotion_proxy)} | "
                        "final reuses main"
                    )
                    if str(outer_proxy or "").strip():
                        route_label += f" | chained via {core.mask_proxy_url(outer_proxy)}"
                    report(
                        "attempt",
                        f"PAYPAL global rotation attempt {attempt}/{attempts}: {route_label}",
                    )
                    result = core.generate_payment_link(
                        access_token,
                        _SOURCE_PAYMENT_MODE,
                        runtime_main_proxy,
                        provider_proxy_url=runtime_promotion_proxy,
                        progress_callback=emit,
                        chatgpt_cookie=str(chatgpt_cookie or ""),
                        paypal_billing_email=str(billing_email or "").strip(),
                        paypal_billing_country=normalized_country,
                        paypal_payment_locale=normalized_locale,
                    )
                link = str(result.get("long_url") or "").strip()
                result_kind = str(result.get("paypal_result_kind") or "").strip()
                if not link or (result_kind and result_kind not in {"ba", "pm_redirect"}):
                    raise RuntimeError(
                        "PAYPAL global rotation did not return an accepted BA or PM link"
                    )
                report("saving", f"PayPal {result_kind} link extracted")
                return {
                    "ok": True,
                    "link": link,
                    "extraction": {
                        **result,
                        "payment_method": "paypal",
                        "source_flow_build": str(core.PAYPAL_GLOBAL_FLOW_BUILD),
                        "main_proxy": str(core.mask_proxy_url(main_proxy)),
                        "promotion_proxy": str(core.mask_proxy_url(promotion_proxy)),
                        "route": "main -> promotion -> main",
                        "run_item_id": int(run_item_id or 0),
                        "attempt": attempt,
                        "max_attempts": attempts,
                        "errors": failures[-10:],
                    },
                }
            except PaypalExtractError:
                raise
            except Exception as exc:
                message = _masked_error(core, exc, main_proxy, promotion_proxy)
                failures.append(f"attempt {attempt}/{attempts}: {message}")
                report("retry", f"PayPal attempt {attempt}/{attempts} failed: {message}")

    last_error = failures[-1] if failures else "unknown error"
    raise PaypalExtractError(
        f"paypal_extract: all {attempts} attempt(s) failed; last error: {last_error}",
        error_code=_error_code(last_error),
    )
