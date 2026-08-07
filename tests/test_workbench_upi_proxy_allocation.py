from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from core import db as db_module
from infrastructure import workbench_proxy_cursors as cursor_module
from infrastructure.workbench_proxy_cursors import (
    ProxyPoolRequest,
    WorkbenchProxyCursorRepository,
)
from workbenches.proxy_allocator import (
    allocate_rotated_proxy_views,
    import_legacy_upi_cursors,
    plan_proxy_slices,
    reserve_upi_proxy_assignments,
)
from workbenches.proxy_config import (
    canonical_upi_config,
    canonical_upi_pool_cursors,
    expand_upi_engine_config,
    normalize_upi_proxy_lines,
)


def _pool(prefix: str, count: int) -> str:
    return "\n".join(f"socks5h://{prefix}-{index}:1080" for index in range(count))


@pytest.fixture(autouse=True)
def _reset_proxy_cursor_table():
    with db_module.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE IF EXISTS proxy_pool_cursors")
    cursor_module._SCHEMA_ENGINES.discard(id(db_module.engine))
    yield
    with db_module.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE IF EXISTS proxy_pool_cursors")
    cursor_module._SCHEMA_ENGINES.discard(id(db_module.engine))


def test_canonical_config_merges_legacy_checkout_and_provider_in_order():
    config = canonical_upi_config(
        {
            "upi_checkout_proxy_pool": "checkout-1\nshared\ncheckout-1",
            "upi_provider_proxy_pool": "shared\nprovider-1",
            "upi_promotion_proxy_pool": "promo-1\npromo-1\npromo-2",
            "upi_proxy_cursors": {"checkout": 6180, "promotion": 6190, "provider": 9999},
        }
    )

    assert config["upi_inout_proxy_pool"].splitlines() == [
        "checkout-1",
        "shared",
        "provider-1",
    ]
    assert config["upi_promotion_proxy_pool"].splitlines() == ["promo-1", "promo-2"]
    assert "upi_checkout_proxy_pool" not in config
    assert "upi_provider_proxy_pool" not in config
    assert canonical_upi_pool_cursors(config) == {"channel": 6180, "promotion": 6190}


def test_expand_engine_config_maps_two_pools_to_three_legacy_parameters():
    expanded = expand_upi_engine_config(
        {
            "upi_inout_proxy_pool": "in-1\nin-2",
            "upi_promotion_proxy_pool": "mid-1",
            "local_proxy": "http://127.0.0.1:7897",
        }
    )

    assert expanded["upi_checkout_proxy_pool"] == "in-1\nin-2"
    assert expanded["upi_provider_proxy_pool"] == "in-1\nin-2"
    assert expanded["upi_promotion_proxy_pool"] == "mid-1"
    assert expanded["reuse_checkout_for_provider"] is True
    assert expanded["local_proxy"] == "http://127.0.0.1:7897"


def test_runtime_proxy_normalization_matches_frozen_upi_adapter_shape():
    assert normalize_upi_proxy_lines(
        "host:1000:user:pass\nHTTP://user:pass@HOST:1000\n"
    ) == ["socks5h://user:pass@host:1000"]


def test_explicit_empty_canonical_pool_does_not_restore_legacy_alias():
    config = canonical_upi_config(
        {
            "upi_inout_proxy_pool": "",
            "upi_checkout_proxy_pool": "legacy-in:1080",
            "upi_provider_proxy_pool": "legacy-out:1080",
            "upi_promotion_proxy_pool": "",
            "upi_middle_proxy_pool": "legacy-mid:1080",
        }
    )

    assert config["upi_inout_proxy_pool"] == ""
    assert config["upi_promotion_proxy_pool"] == ""


def test_allocator_matches_full_rotated_view_and_disjoint_leading_windows():
    pool = _pool("in", 30)
    plan = plan_proxy_slices("channel", pool, 3)
    views = allocate_rotated_proxy_views(
        pool,
        3,
        nodes_per_account=plan.nodes_per_account,
        start_cursor=0,
    )
    lines = [view.splitlines() for view in views]

    assert plan.nodes_per_account == 10
    assert plan.reserved == 30
    assert all(len(view) == 30 for view in lines)
    assert not set(lines[0][:10]) & set(lines[1][:10])
    assert not set(lines[1][:10]) & set(lines[2][:10])


def test_allocator_requires_one_unique_proxy_record_per_account():
    with pytest.raises(ValueError, match="at least one unique record per account"):
        plan_proxy_slices("channel", _pool("in", 2), 3)


def test_reserve_assignments_uses_one_channel_cursor_and_reuses_it_for_provider():
    repository = WorkbenchProxyCursorRepository()
    assignments, usage = reserve_upi_proxy_assignments(
        11,
        {
            "upi_inout_proxy_pool": _pool("in", 20),
            "upi_promotion_proxy_pool": _pool("mid", 20),
        },
        2,
        repository=repository,
    )

    assert len(assignments) == 2
    assert usage["channel"]["start"] == 0
    assert usage["channel"]["end"] == 20
    assert usage["promotion"]["start"] == 0
    assert usage["promotion"]["end"] == 20
    assert usage["provider"]["reserved"] == 0
    assert usage["provider"]["reuses_channel_session"] is True
    for item in assignments:
        assert item["upi_checkout_proxy_pool"] == item["upi_provider_proxy_pool"]
        assert item["upi_inout_proxy_pool"] == item["upi_checkout_proxy_pool"]
        assert item["reuse_checkout_for_provider"] is True


def test_two_reservations_advance_both_canonical_pool_cursors():
    repository = WorkbenchProxyCursorRepository()
    config = {
        "upi_inout_proxy_pool": _pool("in", 40),
        "upi_promotion_proxy_pool": _pool("mid", 40),
    }
    _, first = reserve_upi_proxy_assignments(12, config, 2, repository=repository)
    _, second = reserve_upi_proxy_assignments(12, config, 2, repository=repository)

    assert first["channel"]["start"] == 0
    assert first["channel"]["end"] == 20
    assert second["channel"]["start"] == 20
    assert second["channel"]["end"] == 40
    assert second["promotion"]["start"] == 20
    assert second["promotion"]["end"] == 40


def test_legacy_cursor_import_ignores_provider_and_is_idempotent():
    repository = WorkbenchProxyCursorRepository()
    config = {
        "upi_checkout_proxy_pool": _pool("in", 20),
        "upi_provider_proxy_pool": _pool("in", 20),
        "upi_promotion_proxy_pool": _pool("mid", 20),
        "upi_proxy_cursors": {"checkout": 6180, "promotion": 6190, "provider": 7777},
    }
    imported = import_legacy_upi_cursors(13, config, repository=repository)
    assert imported["channel"]["end"] == 6180
    assert imported["promotion"]["end"] == 6190

    repository.reserve_many(
        13,
        [
            ProxyPoolRequest("channel", _pool("in", 20), 10),
            ProxyPoolRequest("promotion", _pool("mid", 20), 10),
        ],
    )
    repeated = import_legacy_upi_cursors(13, config, repository=repository)
    assert repeated["channel"]["end"] == 6190
    assert repeated["promotion"]["end"] == 6200


def test_changed_pool_fingerprint_starts_new_cursor_without_rewinding_old_snapshot():
    repository = WorkbenchProxyCursorRepository()
    old_pool = _pool("old", 10)
    new_pool = _pool("new", 10)
    old = repository.reserve_many(
        14, [ProxyPoolRequest("channel", old_pool, 7)]
    )["channel"]
    new = repository.reserve_many(
        14, [ProxyPoolRequest("channel", new_pool, 3)]
    )["channel"]
    old_again = repository.reserve_many(
        14, [ProxyPoolRequest("channel", old_pool, 2)]
    )["channel"]

    assert (old.start, old.end) == (0, 7)
    assert (new.start, new.end) == (0, 3)
    assert (old_again.start, old_again.end) == (7, 9)


def test_shared_cursor_repository_supports_registration_role():
    repository = WorkbenchProxyCursorRepository()
    pool = _pool("register", 10)

    first = repository.reserve_many(
        17,
        [ProxyPoolRequest("registration", pool, 2)],
        module_key="gcash",
    )["registration"]
    second = repository.reserve_many(
        17,
        [ProxyPoolRequest("registration", pool, 2)],
        module_key="gcash",
    )["registration"]

    assert (first.start, first.end) == (0, 2)
    assert (second.start, second.end) == (2, 4)


def test_concurrent_database_reservations_never_overlap():
    repository = WorkbenchProxyCursorRepository()
    pool = _pool("in", 50)

    def reserve(_index: int) -> tuple[int, int]:
        item = repository.reserve_many(
            15, [ProxyPoolRequest("channel", pool, 7)]
        )["channel"]
        return item.start, item.end

    with ThreadPoolExecutor(max_workers=8) as executor:
        ranges = list(executor.map(reserve, range(20)))

    ordered = sorted(ranges)
    assert ordered == [(index * 7, (index + 1) * 7) for index in range(20)]
    assert repository.get_cursor(15, "channel", pool).end == 140


def test_reserve_many_validates_all_pools_before_opening_transaction():
    repository = WorkbenchProxyCursorRepository()
    with pytest.raises(ValueError, match="promotion proxy pool is empty"):
        repository.reserve_many(
            16,
            [
                ProxyPoolRequest("channel", _pool("in", 10), 5),
                ProxyPoolRequest("promotion", "", 5),
            ],
        )

    assert repository.get_cursor(16, "channel", _pool("in", 10)) is None
