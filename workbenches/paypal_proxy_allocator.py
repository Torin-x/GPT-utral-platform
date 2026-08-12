from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
    workbench_proxy_cursors,
)
from workbenches.paypal_config import canonical_paypal_config
from workbenches.proxy_config import normalize_proxy_lines


@dataclass(frozen=True, slots=True)
class PaypalProxySlicePlan:
    role: str
    pool_size: int
    account_count: int
    nodes_per_account: int
    reserved: int

    def serialize(self) -> dict[str, Any]:
        return asdict(self)


def _plan(role: str, raw_pool: str, account_count: int, attempts: int) -> PaypalProxySlicePlan:
    proxies = normalize_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    if count <= 0:
        return PaypalProxySlicePlan(role, len(proxies), 0, 0, 0)
    if not proxies:
        raise ValueError(f"{role} proxy pool is empty")
    if len(proxies) < count:
        raise ValueError(
            f"{role} proxy pool has {len(proxies)} records for {count} accounts; "
            "at least one unique record per account is required"
        )
    nodes = max(1, min(max(1, int(attempts)), len(proxies) // count or 1))
    return PaypalProxySlicePlan(role, len(proxies), count, nodes, count * nodes)


def _views(raw_pool: str, count: int, nodes: int, start: int) -> list[str]:
    proxies = normalize_proxy_lines(raw_pool)
    if not proxies:
        return [""] * max(0, int(count))
    width = max(1, int(nodes))
    return [
        "\n".join(
            proxies[(int(start) + index * width + offset) % len(proxies)]
            for offset in range(width)
        )
        for index in range(max(0, int(count)))
    ]


def reserve_paypal_proxy_assignments(
    profile_id: int,
    config: dict[str, Any],
    account_count: int,
    *,
    repository: WorkbenchProxyCursorRepository = workbench_proxy_cursors,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    canonical = canonical_paypal_config(config)
    count = max(0, int(account_count))
    if count <= 0:
        return [], {"main": {}, "promotion": {}}
    attempts = max(1, int(canonical.get("paypal_max_attempts") or 100))
    extraction_mode = str(
        canonical.get("paypal_extraction_mode") or "auto"
    ).strip().lower()
    roles = ("main",) if extraction_mode == "oaics" else ("main", "promotion")
    pools = {
        "main": str(canonical.get("paypal_main_proxy_pool") or ""),
        "promotion": str(canonical.get("paypal_promotion_proxy_pool") or ""),
    }
    plans = {
        role: _plan(
            "PayPal main" if role == "main" else "PayPal promotion",
            pools[role],
            count,
            attempts,
        )
        for role in roles
    }
    repository_roles = {"main": "channel", "promotion": "promotion"}
    reserved = repository.reserve_many(
        profile_id,
        [
            ProxyPoolRequest(
                role=repository_roles[role],
                pool=pools[role],
                reserve_count=plans[role].reserved,
            )
            for role in roles
        ],
        module_key="paypal",
    )
    reservations = {
        role: reserved[repository_roles[role]]
        for role in roles
    }
    views = {
        role: _views(
            pools[role], count, plans[role].nodes_per_account, reservations[role].start
        )
        for role in roles
    }
    assignments: list[dict[str, Any]] = []
    for index in range(count):
        item = dict(canonical)
        item["paypal_main_proxy_pool"] = views["main"][index]
        item["paypal_promotion_proxy_pool"] = (
            views["promotion"][index] if "promotion" in views else ""
        )
        assignments.append(item)
    usage = {
        role: {
            **plans[role].serialize(),
            **reservations[role].serialize(),
            "view_size": plans[role].pool_size,
        }
        for role in roles
    }
    usage.setdefault("promotion", {})
    return assignments, usage
