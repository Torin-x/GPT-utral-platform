from __future__ import annotations

from typing import Any

from workbenches.proxy_config import normalized_proxy_pool


KAKAO_CUSTOMER_API = "customer_api"
KAKAO_PAYMENT_LINK_API = "payment_link_api"


def kakao_payment_provider(value: Any) -> str:
    normalized = str(value or KAKAO_CUSTOMER_API).strip().lower()
    if normalized in {
        KAKAO_PAYMENT_LINK_API,
        "payment_link",
        "workstation",
        "546789",
    }:
        return KAKAO_PAYMENT_LINK_API
    return KAKAO_CUSTOMER_API


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(minimum, min(maximum, parsed))


def _normalized_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"", "0", "false", "no", "off"}


def _normalized_code_pool(value: Any) -> str:
    seen: set[str] = set()
    lines: list[str] = []
    for raw in str(value or "").splitlines():
        code = raw.strip()
        if not code or code.startswith("#") or code in seen:
            continue
        seen.add(code)
        lines.append(code)
    return "\n".join(lines)


def _normalized_cdk_usage_records(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    records: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("code") or "").strip().upper()
        if not code:
            continue
        record = dict(raw)
        record["code"] = code
        records.append(record)
    return records[-5000:]


def canonical_kakao_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize the two proxy pools and the bounded Kakao worker settings."""

    data = dict(config or {})
    data["kakao_kr_proxy_pool"] = normalized_proxy_pool(
        str(data.get("kakao_kr_proxy_pool") or data.get("kakao_checkout_proxy_pool") or "")
    )
    data["kakao_vn_proxy_pool"] = normalized_proxy_pool(
        str(data.get("kakao_vn_proxy_pool") or data.get("kakao_promotion_proxy_pool") or "")
    )
    data["kakao_max_attempts"] = _bounded_int(
        data.get("kakao_max_attempts"), 5, 1, 100
    )
    data["kakao_preflight_workers"] = _bounded_int(
        data.get("kakao_preflight_workers"), 3, 1, 8
    )
    data["kakao_approve_workers"] = _bounded_int(
        data.get("kakao_approve_workers"), 6, 1, 12
    )
    data["kakao_approve_mode"] = (
        "rage"
        if str(data.get("kakao_approve_mode") or "classic").strip().lower() == "rage"
        else "classic"
    )
    data["kakao_timeout"] = _bounded_int(data.get("kakao_timeout"), 30, 5, 120)
    data["kakao_poll_timeout"] = _bounded_int(
        data.get("kakao_poll_timeout"), 45, 15, 300
    )
    data["kakao_outer_proxy"] = str(data.get("kakao_outer_proxy") or "").strip()
    api_payment = (
        dict(data.get("api_payment") or {})
        if isinstance(data.get("api_payment"), dict)
        else {}
    )
    api_payment["enabled"] = _normalized_bool(api_payment.get("enabled"), False)
    api_payment["provider"] = kakao_payment_provider(api_payment.get("provider"))
    api_payment["cdk_pool"] = _normalized_code_pool(
        api_payment.get("cdk_pool")
        or api_payment.get("codes")
        or api_payment.get("code")
        or ""
    )
    api_payment["used_cdk_pool"] = _normalized_code_pool(
        api_payment.get("used_cdk_pool") or ""
    )
    api_payment["payment_link_cdk_pool"] = _normalized_code_pool(
        api_payment.get("payment_link_cdk_pool")
        or api_payment.get("submit_cdk_pool")
        or ""
    )
    api_payment["cdk_usage_records"] = _normalized_cdk_usage_records(
        api_payment.get("cdk_usage_records")
    )
    api_payment["base_url"] = "https://customer.i7wap.xyz"
    api_payment["payment_link_base_url"] = "https://kakao.546789.shop"
    api_payment.pop("payment_method", None)
    api_payment["submit_timeout"] = _bounded_int(
        api_payment.get("submit_timeout"), 75, 5, 300
    )
    api_payment["status_timeout"] = _bounded_int(
        api_payment.get("status_timeout"), 30, 5, 120
    )
    api_payment["poll_interval"] = _bounded_int(
        api_payment.get("poll_interval"), 15, 1, 60
    )
    api_payment["payment_link_submit_timeout"] = _bounded_int(
        api_payment.get("payment_link_submit_timeout"), 30, 5, 120
    )
    api_payment["payment_link_status_timeout"] = _bounded_int(
        api_payment.get("payment_link_status_timeout"), 30, 5, 120
    )
    api_payment["payment_link_poll_interval"] = _bounded_int(
        api_payment.get("payment_link_poll_interval"), 5, 1, 60
    )
    api_payment["plus_verify_timeout"] = _bounded_int(
        api_payment.get("plus_verify_timeout"), 90, 5, 300
    )
    api_payment["plus_verify_interval"] = _bounded_int(
        api_payment.get("plus_verify_interval"), 5, 1, 60
    )
    api_payment["plus_recheck_mode"] = (
        "strong"
        if str(api_payment.get("plus_recheck_mode") or "weak").strip().lower()
        == "strong"
        else "weak"
    )
    api_payment.pop("api_key", None)
    api_payment.pop("at_verify_interval", None)
    api_payment.pop("codes", None)
    api_payment.pop("code", None)
    api_payment.pop("cancel_timeout", None)
    api_payment.pop("submit_cdk_pool", None)
    data["api_payment"] = api_payment
    data["smart_account_refill"] = _normalized_bool(
        data.get("smart_account_refill"), True
    )
    data["account_batch_target"] = _bounded_int(
        data.get("account_batch_target"), 10, 1, 1000
    )
    data["account_scan_limit"] = _bounded_int(
        data.get("account_scan_limit"), 200, 1, 1_000_000
    )
    data["account_inventory_target"] = _bounded_int(
        data.get("account_inventory_target"), 1, 1, 10
    )
    data["account_dispatch_order"] = [
        "newest_within_limit",
        "dynamic_register",
    ]
    for legacy_key in ("kakao_checkout_proxy_pool", "kakao_promotion_proxy_pool"):
        data.pop(legacy_key, None)
    return data
