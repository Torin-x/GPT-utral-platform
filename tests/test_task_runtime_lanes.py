from __future__ import annotations

from application.tasks import (
    TASK_TYPE_CODEX_OAUTH,
    TASK_TYPE_WORKBENCH_PIPELINE,
    claim_next_runnable_task,
    create_codex_oauth_task,
    create_workbench_pipeline_task,
    task_runtime_lane,
)


def test_codex_and_link_payment_use_independent_runtime_lanes(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "3")

    codex = task_runtime_lane(
        TASK_TYPE_CODEX_OAUTH,
        {"ids": [101], "concurrency": 1},
        "chatgpt",
    )
    link = task_runtime_lane(
        TASK_TYPE_WORKBENCH_PIPELINE,
        {"module_key": "kakao", "items": [{"account_id": 102}]},
        "chatgpt",
    )

    assert codex == {"lane": "codex_oauth", "capacity": 3, "weight": 1}
    assert link == {"lane": "link_payment", "capacity": 1, "weight": 1}


def test_link_payment_can_be_claimed_while_codex_lane_is_busy(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "1")
    create_codex_oauth_task(
        {"platform": "chatgpt", "ids": [201], "concurrency": 1}
    )
    create_workbench_pipeline_task(
        {
            "platform": "chatgpt",
            "module_key": "kakao",
            "items": [{"account_id": 202}],
        }
    )

    codex = claim_next_runnable_task()
    assert codex is not None
    assert codex["lane"] == "codex_oauth"

    link = claim_next_runnable_task(
        running_lane_usage={"codex_oauth": 1},
        busy_account_keys={"account:201"},
    )
    assert link is not None
    assert link["lane"] == "link_payment"


def test_saved_codex_capacity_allows_multiple_single_account_tasks(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "2")
    create_codex_oauth_task(
        {"platform": "chatgpt", "ids": [301], "concurrency": 1}
    )
    create_codex_oauth_task(
        {"platform": "chatgpt", "ids": [302], "concurrency": 1}
    )

    first = claim_next_runnable_task()
    assert first is not None
    assert first["lane"] == "codex_oauth"

    second = claim_next_runnable_task(
        running_lane_usage={"codex_oauth": 1},
        busy_account_keys={"account:301"},
    )
    assert second is not None
    assert second["lane"] == "codex_oauth"
