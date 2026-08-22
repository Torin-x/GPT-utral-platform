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


def canonical_gcash_config(config: dict[str, Any]) -> dict[str, Any]:
    data = dict(config or {})
    data["registration_proxy_pool"] = normalized_proxy_pool(
        str(data.get("registration_proxy_pool") or "")
    )
    data["gcash_checkout_proxy_pool"] = normalized_proxy_pool(
        str(data.get("gcash_checkout_proxy_pool") or "")
    )
    data["gcash_promotion_proxy_pool"] = normalized_proxy_pool(
        str(data.get("gcash_promotion_proxy_pool") or "")
    )
    data["gcash_max_attempts"] = _bounded_int(
        data.get("gcash_max_attempts"), 3, 1, 10
    )
    data["gcash_eligibility_attempts"] = _bounded_int(
        data.get("gcash_eligibility_attempts"), 5, 1, 8
    )
    data["gcash_eligibility_unusual_activity_attempts"] = _bounded_int(
        data.get("gcash_eligibility_unusual_activity_attempts"), 5, 1, 8
    )
    data["gcash_eligibility_confirmation_attempts"] = _bounded_int(
        data.get("gcash_eligibility_confirmation_attempts"), 3, 2, 4
    )
    # Payment confirmation intentionally follows the old-AT invalidation signal
    # every ten seconds. Keep the interval fixed so saved profiles cannot drift.
    data["gcash_at_poll_interval"] = 10
    data["gcash_browser_headless"] = _normalized_bool(
        data.get("gcash_browser_headless"), True
    )
    data["gcash_payment_timeout"] = _bounded_int(
        data.get("gcash_payment_timeout"), 3600, 60, 14_400
    )
    data["gcash_qr_page_timeout"] = _bounded_int(
        data.get("gcash_qr_page_timeout"), 120, 30, 600
    )
    data["gcash_session_refresh_timeout"] = _bounded_int(
        data.get("gcash_session_refresh_timeout"), 180, 30, 600
    )
    data["gcash_plus_verify_timeout"] = _bounded_int(
        data.get("gcash_plus_verify_timeout"), 180, 30, 900
    )
    followup = data.get("codex_followup")
    data["codex_followup"] = dict(followup) if isinstance(followup, dict) else {"enabled": False}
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
    return data
