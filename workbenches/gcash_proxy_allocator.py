from __future__ import annotations

from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.gcash_config import canonical_gcash_config
from workbenches.proxy_config import normalize_proxy_lines


def _rotated_pool(proxies: list[str], start: int) -> str:
    return "\n".join(
        proxies[(start + offset) % len(proxies)]
        for offset in range(len(proxies))
    )


def reserve_gcash_proxy_assignments(
    profile_id: int,
    config: dict[str, Any],
    account_count: int,
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    canonical = canonical_gcash_config(config)
    count = max(0, int(account_count))
    if count <= 0:
        return [], {"registration": {}, "channel": {}, "promotion": {}}

    pools = {
        "registration": normalize_proxy_lines(
            str(canonical.get("registration_proxy_pool") or "")
        ),
        "channel": normalize_proxy_lines(
            str(canonical.get("gcash_checkout_proxy_pool") or "")
        ),
        "promotion": normalize_proxy_lines(
            str(canonical.get("gcash_promotion_proxy_pool") or "")
        ),
    }
    required_roles = ("channel", "promotion")
    active_roles = tuple(
        role for role in ("registration", *required_roles) if pools[role]
    )
    for role in required_roles:
        proxies = pools[role]
        if not proxies:
            raise ValueError(f"GCash {role} proxy pool is empty")
    for role in active_roles:
        proxies = pools[role]
        if len(proxies) < count:
            raise ValueError(
                f"GCash {role} proxy pool has {len(proxies)} records for "
                f"{count} accounts; at least one unique record per account is required"
            )

    reservations = repository.reserve_many(
        profile_id,
        [
            ProxyPoolRequest(
                role=role,
                pool="\n".join(pools[role]),
                reserve_count=count,
            )
            for role in active_roles
        ],
        module_key="gcash",
    )
    assignments: list[dict[str, Any]] = []
    for index in range(count):
        item_config = dict(canonical)
        if "registration" in reservations:
            item_config["registration_proxy_pool"] = _rotated_pool(
                pools["registration"], reservations["registration"].start + index
            )
        item_config["gcash_checkout_proxy_pool"] = _rotated_pool(
            pools["channel"], reservations["channel"].start + index
        )
        item_config["gcash_promotion_proxy_pool"] = _rotated_pool(
            pools["promotion"], reservations["promotion"].start + index
        )
        assignments.append(item_config)

    usage = {
        role: {
            **reservations[role].serialize(),
            "role": role,
            "pool_size": len(pools[role]),
            "account_count": count,
            "nodes_per_account": 1,
            "reserved": count,
            "view_size": len(pools[role]),
        }
        for role in active_roles
    }
    return assignments, usage
