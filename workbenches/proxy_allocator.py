from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.proxy_config import (
    canonical_upi_config,
    canonical_upi_pool_cursors,
    expand_upi_engine_config,
    normalize_upi_proxy_lines,
)


UPI_TARGET_NODES_PER_ACCOUNT = 10


@dataclass(frozen=True, slots=True)
class ProxySlicePlan:
    role: str
    pool_size: int
    account_count: int
    nodes_per_account: int
    reserved: int

    def serialize(self) -> dict:
        return asdict(self)


def plan_proxy_slices(
    role: str,
    raw_pool: str,
    account_count: int,
    *,
    target_nodes: int = UPI_TARGET_NODES_PER_ACCOUNT,
) -> ProxySlicePlan:
    proxies = normalize_upi_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    if count <= 0:
        return ProxySlicePlan(
            role=role,
            pool_size=len(proxies),
            account_count=0,
            nodes_per_account=0,
            reserved=0,
        )
    if not proxies:
        raise ValueError(f"UPI {role} proxy pool is empty")
    if len(proxies) < count:
        raise ValueError(
            f"UPI {role} proxy pool has {len(proxies)} records for {count} accounts; "
            "at least one unique record per account is required"
        )
    nodes_per_account = max(
        1,
        min(max(1, int(target_nodes)), len(proxies) // count or 1),
    )
    return ProxySlicePlan(
        role=role,
        pool_size=len(proxies),
        account_count=count,
        nodes_per_account=nodes_per_account,
        reserved=count * nodes_per_account,
    )


def allocate_rotated_proxy_views(
    raw_pool: str,
    account_count: int,
    *,
    nodes_per_account: int,
    start_cursor: int,
) -> list[str]:
    """Match Mode5's full rotated view with disjoint leading windows."""

    proxies = normalize_upi_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    if count <= 0:
        return []
    if not proxies:
        raise ValueError("UPI proxy pool is empty")
    nodes = max(1, int(nodes_per_account))
    start = max(0, int(start_cursor))
    assignments: list[str] = []
    for account_index in range(count):
        base = start + account_index * nodes
        rotated = [
            proxies[(base + node_index) % len(proxies)]
            for node_index in range(len(proxies))
        ]
        assignments.append("\n".join(rotated))
    return assignments


def reserve_upi_proxy_assignments(
    profile_id: int,
    config: dict[str, Any],
    account_count: int,
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Reserve both canonical pools atomically and expand per-account configs."""

    canonical = canonical_upi_config(config)
    count = max(0, int(account_count))
    if count <= 0:
        return [], {"channel": {}, "promotion": {}, "provider": {}}
    pools = {
        "channel": str(canonical.get("upi_inout_proxy_pool") or ""),
        "promotion": str(canonical.get("upi_promotion_proxy_pool") or ""),
    }
    plans = {
        role: plan_proxy_slices(role, pool, count)
        for role, pool in pools.items()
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
    )
    views = {
        role: allocate_rotated_proxy_views(
            pools[role],
            count,
            nodes_per_account=plans[role].nodes_per_account,
            start_cursor=reservations[role].start,
        )
        for role in ("channel", "promotion")
    }

    assignments: list[dict[str, Any]] = []
    for index in range(count):
        account_config = expand_upi_engine_config(canonical)
        account_config["upi_inout_proxy_pool"] = views["channel"][index]
        account_config["upi_checkout_proxy_pool"] = views["channel"][index]
        account_config["upi_provider_proxy_pool"] = views["channel"][index]
        account_config["upi_promotion_proxy_pool"] = views["promotion"][index]
        account_config["reuse_checkout_for_provider"] = True
        assignments.append(account_config)

    usage = {
        role: {
            **plans[role].serialize(),
            **reservations[role].serialize(),
            "view_size": plans[role].pool_size,
        }
        for role in ("channel", "promotion")
    }
    usage["provider"] = {
        **usage["channel"],
        "role": "provider",
        "reserved": 0,
        "reuses_channel_session": True,
        "reference_role": "shared_in_pool",
    }
    return assignments, usage


def import_legacy_upi_cursors(
    profile_id: int,
    config: dict[str, Any],
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> dict[str, dict]:
    """Idempotently seed checkout/promotion totals from the legacy JSON."""

    canonical = canonical_upi_config(config)
    cursors = canonical_upi_pool_cursors(config)
    channel = repository.import_cursor_if_absent(
        profile_id,
        "channel",
        str(canonical.get("upi_inout_proxy_pool") or ""),
        cursors["channel"],
    )
    promotion = repository.import_cursor_if_absent(
        profile_id,
        "promotion",
        str(canonical.get("upi_promotion_proxy_pool") or ""),
        cursors["promotion"],
    )
    return {
        "channel": channel.serialize(),
        "promotion": promotion.serialize(),
    }
