from __future__ import annotations

from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.gcash_config import canonical_gcash_config
from workbenches.proxy_config import normalize_proxy_lines


def _proxy_window(proxies: list[str], start: int, size: int) -> str:
    return "\n".join(
        proxies[(start + offset) % len(proxies)]
        for offset in range(max(1, int(size)))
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

    max_attempts = max(1, int(canonical.get("gcash_max_attempts") or 3))
    nodes_per_account = {
        role: max(1, min(max_attempts, len(pools[role]) // count or 1))
        for role in active_roles
    }

    reservations = repository.reserve_many(
        profile_id,
        [
            ProxyPoolRequest(
                role=role,
                pool="\n".join(pools[role]),
                reserve_count=count * nodes_per_account[role],
            )
            for role in active_roles
        ],
        module_key="gcash",
    )
    assignments: list[dict[str, Any]] = []
    for index in range(count):
        item_config = dict(canonical)
        if "registration" in reservations:
            registration_nodes = nodes_per_account["registration"]
            item_config["registration_proxy_pool"] = _proxy_window(
                pools["registration"],
                reservations["registration"].start + index * registration_nodes,
                registration_nodes,
            )
        channel_nodes = nodes_per_account["channel"]
        item_config["gcash_checkout_proxy_pool"] = _proxy_window(
            pools["channel"],
            reservations["channel"].start + index * channel_nodes,
            channel_nodes,
        )
        promotion_nodes = nodes_per_account["promotion"]
        item_config["gcash_promotion_proxy_pool"] = _proxy_window(
            pools["promotion"],
            reservations["promotion"].start + index * promotion_nodes,
            promotion_nodes,
        )
        assignments.append(item_config)

    usage = {
        role: {
            **reservations[role].serialize(),
            "role": role,
            "pool_size": len(pools[role]),
            "account_count": count,
            "nodes_per_account": nodes_per_account[role],
            "reserved": count * nodes_per_account[role],
            "view_size": nodes_per_account[role],
        }
        for role in active_roles
    }
    return assignments, usage
