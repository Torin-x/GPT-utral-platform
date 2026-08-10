from __future__ import annotations

from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.gopay_config import canonical_gopay_config
from workbenches.proxy_config import normalize_proxy_lines


def _require_pool(role: str, raw_pool: str, account_count: int) -> list[str]:
    proxies = normalize_proxy_lines(raw_pool)
    if not proxies:
        raise ValueError(f"{role} proxy pool is empty")
    if len(proxies) < account_count:
        raise ValueError(
            f"{role} proxy pool has {len(proxies)} records for {account_count} accounts; "
            "at least one unique record per account is required"
        )
    return proxies


def reserve_gopay_proxy_assignments(
    profile_id: int,
    config: dict[str, Any],
    account_count: int,
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Reserve one ID and one TH proxy start for every account in the batch."""

    canonical = canonical_gopay_config(config)
    count = max(0, int(account_count))
    if count <= 0:
        return [], {"payment": {}, "promotion": {}}

    pools = {
        "payment": _require_pool(
            "GoPay Indonesia ID",
            str(canonical.get("gopay_id_proxy_pool") or ""),
            count,
        ),
        "promotion": _require_pool(
            "GoPay Thailand TH",
            str(canonical.get("gopay_th_proxy_pool") or ""),
            count,
        ),
    }
    repository_roles = {"payment": "channel", "promotion": "promotion"}
    reserved = repository.reserve_many(
        profile_id,
        [
            ProxyPoolRequest(
                role=repository_roles[role],
                pool="\n".join(pools[role]),
                reserve_count=count,
            )
            for role in ("payment", "promotion")
        ],
        module_key="gopay",
    )
    reservations = {
        role: reserved[repository_roles[role]]
        for role in ("payment", "promotion")
    }

    assignments: list[dict[str, Any]] = []
    for index in range(count):
        item_config = dict(canonical)
        item_config["gopay_id_proxy"] = pools["payment"][
            (reservations["payment"].start + index) % len(pools["payment"])
        ]
        item_config["gopay_th_proxy"] = pools["promotion"][
            (reservations["promotion"].start + index) % len(pools["promotion"])
        ]
        assignments.append(item_config)

    usage = {
        role: {
            **reservations[role].serialize(),
            "account_count": count,
            "nodes_per_account": 1,
            "view_size": len(pools[role]),
        }
        for role in ("payment", "promotion")
    }
    return assignments, usage
