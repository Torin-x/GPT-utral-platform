from __future__ import annotations
from typing import Any

from workbenches.proxy_config import normalized_proxy_pool


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        normalized = int(default)
    return max(minimum, min(maximum, normalized))


def canonical_gopay_config(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize the workbench-owned settings around the protected extractor."""

    data = dict(config or {})
    id_pool = str(
        data.get("gopay_id_proxy_pool")
        or data.get("gopay_indonesia_proxy_pool")
        or ""
    )
    th_pool = str(
        data.get("gopay_th_proxy_pool")
        or data.get("gopay_thailand_proxy_pool")
        or ""
    )
    data["gopay_id_proxy_pool"] = normalized_proxy_pool(id_pool)
    data["gopay_th_proxy_pool"] = normalized_proxy_pool(th_pool)
    data["gopay_max_retries"] = _bounded_int(
        data.get("gopay_max_retries"),
        20,
        0,
        100,
    )
    data["gopay_timeout"] = _bounded_int(
        data.get("gopay_timeout"),
        120,
        5,
        900,
    )
    for legacy_key in (
        "gopay_indonesia_proxy_pool",
        "gopay_thailand_proxy_pool",
    ):
        data.pop(legacy_key, None)
    return data
