from __future__ import annotations

from typing import Any

from workbenches.proxy_config import normalized_proxy_pool


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = int(default)
    return max(minimum, min(maximum, parsed))


def canonical_ideal_config(config: dict[str, Any]) -> dict[str, Any]:
    data = dict(config or {})
    data["ideal_nl_proxy_pool"] = normalized_proxy_pool(
        str(data.get("ideal_nl_proxy_pool") or "")
    )
    data["ideal_vn_proxy_pool"] = normalized_proxy_pool(
        str(data.get("ideal_vn_proxy_pool") or "")
    )
    data["ideal_max_attempts"] = _bounded_int(
        data.get("ideal_max_attempts"), 3, 1, 10
    )
    data["ideal_timeout"] = _bounded_int(
        data.get("ideal_timeout"), 240, 60, 900
    )
    data["ideal_approve_workers"] = _bounded_int(
        data.get("ideal_approve_workers"), 6, 1, 16
    )
    data["ideal_approve_attempts"] = _bounded_int(
        data.get("ideal_approve_attempts"), 8, 1, 32
    )
    data["ideal_poll_seconds"] = _bounded_int(
        data.get("ideal_poll_seconds"), 40, 1, 300
    )
    data["ideal_no_discount_attempts"] = 2
    data["ideal_outer_proxy"] = str(data.get("ideal_outer_proxy") or "").strip()

    # The contract is intentionally present before the provider is integrated.
    # Keep it disabled so a saved profile can never issue an accidental request.
    payment = (
        dict(data.get("api_payment") or {})
        if isinstance(data.get("api_payment"), dict)
        else {}
    )
    payment.update(
        {
            "enabled": False,
            "configured": False,
            "provider": "pending_documentation",
            "base_url": "",
            "credential": "",
        }
    )
    data["api_payment"] = payment
    return data
