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
from urllib.parse import urlsplit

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
_CS_FLOW_BUILD = "oai-paypal-extractor-sanitized-20260813-cs_live"
_PUBLIC_RESULT_KEYS = (
    "paypal_result_kind",
    "paypal_result_mode",
    "billing_country",
    "currency",
    "local_currency",
    "currency_fallback",
    "payment_method_country",
    "stripe_amount",
    "stripe_amount_source",
    "payment_amount_display",
    "checkout_amount",
    "payment_methods",
    "paypal_advertised_by_init",
    "local_payment",
    "local_payment_detected",
    "discount_applied",
    "payment_locale",
    "browser_timezone",
    "billing_country_source",
    "checkout_ui_mode",
    "processor_entity",
)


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


def _default_proxy_scheme(proxy: str) -> str:
    raw = str(proxy or "").strip()
    if "://" in raw:
        return "socks5h"
    hostname = str(urlsplit(f"//{raw}").hostname or "").lower().rstrip(".")
    if hostname == "711proxy.com" or hostname.endswith(".711proxy.com"):
        return "http"
    return "socks5h"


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


def _public_result_metadata(result: Any) -> dict[str, Any]:
    source = result if isinstance(result, dict) else {}
    public = {key: source[key] for key in _PUBLIC_RESULT_KEYS if key in source}
    if "payment_methods" in public:
        public["payment_methods"] = [
            str(item).strip().lower()
            for item in public["payment_methods"]
            if str(item).strip()
        ][:20]
    return public


def _masked_error(
    core: ModuleType,
    error: Exception,
    *proxies: str,
    secrets: tuple[str, ...] = (),
) -> str:
    message = str(error or "")
    for proxy in proxies:
        raw = str(proxy or "").strip()
        if raw:
            message = message.replace(raw, str(core.mask_proxy_url(raw)))
    for secret in secrets:
        raw = str(secret or "").strip()
        if raw:
            message = message.replace(raw, "***")
    message = re.sub(
        r"((?:https?|socks5h?|socks4a?)://[^:@/\s]+):[^@/\s]+@",
        r"\1:***@",
        message,
        flags=re.I,
    )
    message = re.sub(
        r"(?i)([?&](?:ba_token|token|client_secret|confirm_token|confirmation_token)=)[^&\s\"']+",
        r"\1***",
        message,
    )
    message = re.sub(
        r"(?i)((?:access_token|refresh_token|client_secret|confirm_token|"
        r"confirmation_token(?:_id)?|sentinel(?:_token)?|ba_token|"
        r"chatgpt_cookie|session_cookie)[\"']?\s*[:=]\s*[\"']?)"
        r"[^,\s\"'&}]+",
        r"\1***",
        message,
    )
    return re.sub(
        r"(?i)\b(?:seti|pi)_[A-Za-z0-9_]+_secret_[A-Za-z0-9_-]+|\bctoken_[A-Za-z0-9_-]+",
        "***",
        message,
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
    extraction_mode: str = "auto",
    oai_chain_status: str = "unverified",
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
    route_status = str(oai_chain_status or "unverified").strip().lower()
    if route_status == "stripe":
        route_status = "cs"
    configured_mode = str(extraction_mode or "auto").strip().lower()
    if configured_mode == "global_rotation":
        configured_mode = "cs"
    if configured_mode not in {"auto", "oaics", "cs"}:
        configured_mode = "auto"
    if configured_mode == "auto":
        if route_status not in {"oaics", "cs"}:
            raise PaypalExtractError(
                "PayPal automatic extraction requires a current OAI/CS link audit",
                error_code="paypal_chain_unverified",
            )
        resolved_mode = route_status
    else:
        resolved_mode = configured_mode
    use_oaics = resolved_mode == "oaics"
    use_cs = resolved_mode == "cs"
    if not main_pool:
        raise PaypalExtractError(
            "PayPal extraction requires a main proxy pool",
            error_code="paypal_main_proxy_empty",
        )
    core = load_paypal_global_source_core()
    normalized_country = core.normalize_paypal_global_billing_country(
        str(billing_country or "JP")
    )
    normalized_locale = core.normalize_paypal_global_payment_locale(
        str(payment_locale or "en")
    )
    attempts = max(1, min(500, int(max_attempts or 100)))
    main_candidates = list(main_pool)
    random.shuffle(main_candidates)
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
            selected_main_proxy = main_candidates[(attempt - 1) % len(main_candidates)]
            main_proxy = core.normalize_proxy_url(
                selected_main_proxy,
                default_scheme=_default_proxy_scheme(selected_main_proxy),
            )
            # Match the standalone source app's _build_stage_proxy path. Some
            # providers expose a sid token in userinfo/query which must rotate
            # once per attempt while remaining sticky within that attempt.
            main_proxy = core.randomize_proxy_sid(main_proxy)
            # One sticky checkout identity must survive every stage. The legacy
            # promotion pool argument is intentionally ignored for compatibility.
            promotion_proxy = main_proxy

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
                    runtime_promotion_proxy = runtime_main_proxy
                    route_label = (
                        f"oaics main {core.mask_proxy_url(main_proxy)}"
                        if use_oaics
                        else (
                            f"checkout {core.mask_proxy_url(main_proxy)} | "
                            "reused end-to-end"
                        )
                    )
                    if str(outer_proxy or "").strip():
                        route_label += f" | chained via {core.mask_proxy_url(outer_proxy)}"
                    report(
                        "attempt",
                        f"PayPal {'oaics' if use_oaics else 'cs_live'} "
                        f"attempt {attempt}/{attempts}: {route_label}",
                    )
                    if use_oaics:
                        billing = core.opll_generate_paypal_global_profile(
                            normalized_country,
                            str(billing_email or "").strip(),
                        )
                        result = core.opll_generate_paypal_oaics_link(
                            access_token,
                            runtime_main_proxy,
                            progress_callback=emit,
                            chatgpt_cookie=str(chatgpt_cookie or ""),
                            billing=billing,
                            promotion_proxy_url=runtime_promotion_proxy or runtime_main_proxy,
                            billing_country=normalized_country,
                        )
                    else:
                        try:
                            from ..paypal_cs_source.application import (
                                extract_cs_payment_link,
                            )
                            from ..paypal_cs_source.models import ExtractionConfig
                        except ImportError:
                            # bridge_runner loads this module as top-level `core.*`.
                            from paypal_cs_source.application import (
                                extract_cs_payment_link,
                            )
                            from paypal_cs_source.models import ExtractionConfig

                        cs_result = extract_cs_payment_link(
                            ExtractionConfig(
                                access_token=access_token,
                                checkout_proxy=runtime_main_proxy,
                                update_proxy=runtime_promotion_proxy,
                                country=normalized_country,
                                payment_method="paypal",
                                apply_checkout_update=True,
                                verbose=False,
                            ),
                            stage_callback=lambda stage: report(
                                str(stage or "extracting"),
                                f"PayPal CS: {stage or 'extracting'}",
                            ),
                        )
                        result = cs_result.to_dict()
                        result["long_url"] = str(result.get("paypal_url") or "")
                        result["paypal_result_kind"] = "ba"
                link = str(result.get("long_url") or "").strip()
                result_kind = str(result.get("paypal_result_kind") or "").strip()
                if use_oaics and (
                    not link
                    or result_kind != "ba"
                    or not core.opll_is_paypal_ba_approve_url(link)
                ):
                    raise RuntimeError("PayPal oaics flow did not return a strict BA link")
                if use_cs and (
                    not link
                    or result_kind != "ba"
                    or not core.opll_is_paypal_ba_approve_url(link)
                ):
                    raise RuntimeError("PayPal CS flow did not return a strict BA link")
                report("saving", f"PayPal {result_kind} link extracted")
                return {
                    "ok": True,
                    "link": link,
                    "extraction": {
                        **_public_result_metadata(result),
                        "payment_method": "paypal",
                        "source_flow_build": (
                            str(core.PAYPAL_GLOBAL_FLOW_BUILD)
                            if use_oaics
                            else _CS_FLOW_BUILD
                        ),
                        "main_proxy": str(core.mask_proxy_url(main_proxy)),
                        "promotion_proxy": str(core.mask_proxy_url(promotion_proxy)),
                        "route": "checkout end-to-end",
                        "extraction_mode": resolved_mode,
                        "configured_extraction_mode": configured_mode,
                        "oai_chain_status": route_status,
                        "run_item_id": int(run_item_id or 0),
                        "attempt": attempt,
                        "max_attempts": attempts,
                        "failed_attempts": len(failures),
                    },
                }
            except PaypalExtractError:
                raise
            except Exception as exc:
                message = _masked_error(
                    core,
                    exc,
                    main_proxy,
                    promotion_proxy,
                    secrets=(access_token, str(chatgpt_cookie or "")),
                )
                failures.append(f"attempt {attempt}/{attempts}: {message}")
                report("retry", f"PayPal attempt {attempt}/{attempts} failed: {message}")

    last_error = failures[-1] if failures else "unknown error"
    raise PaypalExtractError(
        f"paypal_extract: all {attempts} attempt(s) failed; last error: {last_error}",
        error_code=_error_code(last_error),
    )
