from __future__ import annotations

from typing import Any

from workbenches.proxy_config import normalized_proxy_pool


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
    seen: set[str] = set()
    for raw in reversed(value):
        if not isinstance(raw, dict):
            continue
        code = str(raw.get("code") or "").strip().upper()
        if not code or code in seen:
            continue
        seen.add(code)
        record = dict(raw)
        record["code"] = code
        records.append(record)
    records.reverse()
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
    api_payment["cdk_pool"] = _normalized_code_pool(
        api_payment.get("cdk_pool")
        or api_payment.get("codes")
        or api_payment.get("code")
        or ""
    )
    api_payment["used_cdk_pool"] = _normalized_code_pool(
        api_payment.get("used_cdk_pool") or ""
    )
    api_payment["cdk_usage_records"] = _normalized_cdk_usage_records(
        api_payment.get("cdk_usage_records")
    )
    api_payment["api_key"] = str(api_payment.get("api_key") or "").strip()
    api_payment["base_url"] = str(
        api_payment.get("base_url") or "http://kakao.sunny1023.tech"
    ).strip().rstrip("/")
    api_payment["submit_timeout"] = _bounded_int(
        api_payment.get("submit_timeout"), 75, 5, 300
    )
    api_payment["status_timeout"] = _bounded_int(
        api_payment.get("status_timeout"), 30, 5, 120
    )
    api_payment["poll_interval"] = _bounded_int(
        api_payment.get("poll_interval"), 15, 1, 60
    )
    api_payment["at_verify_interval"] = _bounded_int(
        api_payment.get("at_verify_interval"), 15, 1, 60
    )
    api_payment.pop("codes", None)
    api_payment.pop("code", None)
    api_payment.pop("cancel_timeout", None)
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
