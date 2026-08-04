from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.ideal_config import canonical_ideal_config
from workbenches.proxy_config import normalize_proxy_lines


@dataclass(frozen=True, slots=True)
class IdealProxySlicePlan:
    role: str
    pool_size: int
    account_count: int
    nodes_per_account: int
    reserved: int

    def serialize(self) -> dict[str, Any]:
        return asdict(self)


def _plan_proxy_slices(
    role: str,
    raw_pool: str,
    account_count: int,
    *,
    target_nodes: int,
) -> IdealProxySlicePlan:
    proxies = normalize_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    if count <= 0:
        return IdealProxySlicePlan(role, len(proxies), 0, 0, 0)
    if not proxies:
        raise ValueError(f"{role} proxy pool is empty")
    if len(proxies) < count:
        raise ValueError(
            f"{role} proxy pool has {len(proxies)} records for {count} accounts; "
            "at least one unique record per account is required"
        )
    nodes_per_account = max(
        1,
        min(max(1, int(target_nodes)), len(proxies) // count or 1),
    )
    return IdealProxySlicePlan(
        role=role,
        pool_size=len(proxies),
        account_count=count,
        nodes_per_account=nodes_per_account,
        reserved=count * nodes_per_account,
    )


def _allocate_rotated_views(
    raw_pool: str,
    account_count: int,
    *,
    nodes_per_account: int,
    start_cursor: int,
) -> list[str]:
    proxies = normalize_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    nodes = max(1, int(nodes_per_account))
    start = max(0, int(start_cursor))
    return [
        "\n".join(
            proxies[(start + account_index * nodes + offset) % len(proxies)]
            for offset in range(len(proxies))
        )
        for account_index in range(count)
    ]


def reserve_ideal_proxy_assignments(
    profile_id: int,
    config: dict[str, Any],
    account_count: int,
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    canonical = canonical_ideal_config(config)
    count = max(0, int(account_count))
    if count <= 0:
        return [], {"channel": {}, "promotion": {}}

    attempts = max(1, int(canonical.get("ideal_max_attempts") or 3))
    pools = {
        "channel": str(canonical.get("ideal_nl_proxy_pool") or ""),
        "promotion": str(canonical.get("ideal_vn_proxy_pool") or ""),
    }
    plans = {
        "channel": _plan_proxy_slices(
            "iDEAL NL", pools["channel"], count, target_nodes=attempts
        ),
        "promotion": _plan_proxy_slices(
            "iDEAL VN", pools["promotion"], count, target_nodes=attempts
        ),
    }
    reservations = repository.reserve_many(
        profile_id,
        [
            ProxyPoolRequest(
                role=role,
                pool=pools[role],
                reserve_count=plans[role].reserved,
            )
            for role in ("channel", "promotion")
        ],
        module_key="ideal",
    )
    views = {
        role: _allocate_rotated_views(
            pools[role],
            count,
            nodes_per_account=plans[role].nodes_per_account,
            start_cursor=reservations[role].start,
        )
        for role in ("channel", "promotion")
    }

    assignments: list[dict[str, Any]] = []
    for index in range(count):
        item_config = dict(canonical)
        item_config["ideal_nl_proxy_pool"] = views["channel"][index]
        item_config["ideal_vn_proxy_pool"] = views["promotion"][index]
        assignments.append(item_config)

    usage = {
        role: {
            **plans[role].serialize(),
            **reservations[role].serialize(),
            "view_size": plans[role].pool_size,
        }
        for role in ("channel", "promotion")
    }
    return assignments, usage
