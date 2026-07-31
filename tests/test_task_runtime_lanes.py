from __future__ import annotations

import threading

from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlmodel import Session

from application.tasks import (
    TASK_TYPE_CODEX_OAUTH,
    TASK_TYPE_WORKBENCH_PIPELINE,
    claim_next_runnable_task,
    create_codex_oauth_task,
    create_workbench_pipeline_task,
    task_runtime_account_keys,
    task_runtime_lane,
)
from core.db import WorkbenchRunItemModel, WorkbenchRunModel, engine


def test_runtime_retries_after_transient_database_pool_timeout(monkeypatch):
    import services.task_runtime as runtime_module

    calls = 0
    completed = threading.Event()
    runtime = runtime_module.TaskRuntime(max_parallel_tasks=1, poll_interval=0.01)

    def flaky_claim(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SQLAlchemyTimeoutError("pool exhausted")
        runtime._running = False
        completed.set()
        return None

    monkeypatch.setattr(runtime_module, "claim_next_runnable_task", flaky_claim)
    runtime._running = True
    dispatcher = threading.Thread(target=runtime._loop)
    dispatcher.start()

    assert completed.wait(timeout=2)
    dispatcher.join(timeout=2)
    assert not dispatcher.is_alive()
    assert calls == 2
    assert "pool exhausted" in str(runtime.status()["last_error"])


def test_runtime_status_reports_dead_dispatcher_as_unhealthy():
    from services.task_runtime import TaskRuntime

    runtime = TaskRuntime()
    runtime._running = True
    runtime._dispatcher = threading.Thread(target=lambda: None)

    status = runtime.status()

    assert status["running"] is True
    assert status["dispatcher_alive"] is False
    assert status["healthy"] is False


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


def test_explicit_codex_queue_concurrency_overrides_saved_capacity(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "3")

    codex = task_runtime_lane(
        TASK_TYPE_CODEX_OAUTH,
        {"ids": [111], "concurrency": 1, "queue_concurrency": 4},
        "chatgpt",
    )

    assert codex == {"lane": "codex_oauth", "capacity": 4, "weight": 1}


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


def test_completed_workbench_item_releases_only_that_account_lock(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "2")
    run_id = "run_dynamic_account_locks"
    workbench = create_workbench_pipeline_task(
        {
            "platform": "chatgpt",
            "module_key": "kakao",
            "run_id": run_id,
            "items": [
                {"run_item_id": 1, "account_id": 501},
                {"run_item_id": 2, "account_id": 502},
            ],
        }
    )
    with Session(engine) as session:
        session.add(
            WorkbenchRunModel(
                id=run_id,
                task_id=workbench["task_id"],
                module_key="kakao",
                entry_mode="existing_accounts",
                total=2,
            )
        )
        session.add_all(
            [
                WorkbenchRunItemModel(run_id=run_id, sequence=1, account_id=501, status="succeeded"),
                WorkbenchRunItemModel(run_id=run_id, sequence=2, account_id=502, status="running"),
            ]
        )
        session.commit()

    assert task_runtime_account_keys(
        workbench["task_id"], {"account:501", "account:502"}
    ) == {"account:502"}
    create_codex_oauth_task(
        {"platform": "chatgpt", "ids": [501], "concurrency": 1}
    )
    claimed = claim_next_runnable_task(
        running_lane_usage={"link_payment": 1},
        busy_account_keys={"account:502"},
    )
    assert claimed is not None
    assert claimed["lane"] == "codex_oauth"
