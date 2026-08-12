from __future__ import annotations

import threading

from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlmodel import Session

from application.tasks import (
    TASK_TYPE_CODEX_OAUTH,
    TASK_TYPE_OAI_CHAIN_AUDIT,
    TASK_TYPE_WORKBENCH_PIPELINE,
    claim_next_runnable_task,
    create_codex_oauth_task,
    create_oai_chain_audit_task,
    create_workbench_pipeline_task,
    task_runtime_account_keys,
    task_runtime_lane,
)
from core.db import TaskModel, WorkbenchRunItemModel, WorkbenchRunModel, engine
from core.task_limits import MAX_CODEX_OAUTH_CONCURRENCY, MAX_OAI_CHAIN_AUDIT_CONCURRENCY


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
    ideal = task_runtime_lane(
        TASK_TYPE_WORKBENCH_PIPELINE,
        {"module_key": "ideal", "items": [{"account_id": 103}]},
        "chatgpt",
    )
    paypal = task_runtime_lane(
        TASK_TYPE_WORKBENCH_PIPELINE,
        {"module_key": "paypal", "items": [{"account_id": 104}]},
        "chatgpt",
    )
    gopay = task_runtime_lane(
        TASK_TYPE_WORKBENCH_PIPELINE,
        {"module_key": "gopay", "items": [{"account_id": 105}]},
        "chatgpt",
    )

    assert codex == {"lane": "codex_oauth", "capacity": 3, "weight": 1}
    assert link == {"lane": "link_payment", "capacity": 1, "weight": 1}
    assert ideal == link
    assert paypal == link
    assert gopay == link


def test_oai_chain_audit_uses_a_dedicated_ten_account_lane():
    account_ids = list(range(1001, 1013))

    lane = task_runtime_lane(
        TASK_TYPE_OAI_CHAIN_AUDIT,
        {"ids": account_ids, "concurrency": 99},
        "chatgpt",
    )
    single = task_runtime_lane(
        TASK_TYPE_OAI_CHAIN_AUDIT,
        {"ids": [2001], "concurrency": 99},
        "chatgpt",
    )
    task = create_oai_chain_audit_task(account_ids)

    assert lane == {
        "lane": "oai_chain_audit",
        "capacity": MAX_OAI_CHAIN_AUDIT_CONCURRENCY,
        "weight": MAX_OAI_CHAIN_AUDIT_CONCURRENCY,
    }
    assert single == {
        "lane": "oai_chain_audit",
        "capacity": MAX_OAI_CHAIN_AUDIT_CONCURRENCY,
        "weight": 1,
    }
    with Session(engine) as session:
        stored = session.get(TaskModel, task["task_id"])
        assert stored is not None
        payload = stored.get_payload()
    assert payload["concurrency"] == MAX_OAI_CHAIN_AUDIT_CONCURRENCY


def test_oai_chain_audit_eleventh_single_account_task_waits_for_lane_capacity():
    task = create_oai_chain_audit_task([3001])

    claimed = claim_next_runnable_task(
        running_lane_usage={
            "oai_chain_audit": MAX_OAI_CHAIN_AUDIT_CONCURRENCY,
        },
        busy_account_keys={f"account:{account_id}" for account_id in range(2001, 2011)},
    )

    assert claimed is None
    with Session(engine) as session:
        stored = session.get(TaskModel, task["task_id"])
        assert stored is not None
        assert stored.status == "pending"


def test_explicit_codex_queue_concurrency_overrides_saved_capacity(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "3")

    codex = task_runtime_lane(
        TASK_TYPE_CODEX_OAUTH,
        {"ids": [111], "concurrency": 1, "queue_concurrency": 4},
        "chatgpt",
    )

    assert codex == {"lane": "codex_oauth", "capacity": 4, "weight": 1}


def test_codex_lane_and_task_payload_clamp_to_twenty(monkeypatch):
    from core.config_store import config_store

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "99")
    account_ids = list(range(100, 125))

    lane = task_runtime_lane(
        TASK_TYPE_CODEX_OAUTH,
        {"ids": account_ids, "concurrency": 99},
        "chatgpt",
    )
    task = create_codex_oauth_task(
        {"platform": "chatgpt", "ids": account_ids, "concurrency": 99}
    )

    assert lane == {
        "lane": "codex_oauth",
        "capacity": MAX_CODEX_OAUTH_CONCURRENCY,
        "weight": MAX_CODEX_OAUTH_CONCURRENCY,
    }
    with Session(engine) as session:
        stored = session.get(TaskModel, task["task_id"])
        assert stored is not None
        payload = stored.get_payload()
    assert payload["concurrency"] == MAX_CODEX_OAUTH_CONCURRENCY
    assert "queue_concurrency" not in payload


def test_codex_dedicated_lane_runs_when_general_pool_is_full(monkeypatch):
    from core.config_store import config_store
    from services import task_runtime as runtime_module

    monkeypatch.setattr(config_store, "get", lambda *_args, **_kwargs: "20")
    codex = create_codex_oauth_task(
        {"platform": "chatgpt", "ids": [199], "concurrency": 20}
    )
    runtime = runtime_module.TaskRuntime(max_parallel_tasks=1)
    runtime._running = True
    runtime._workers["general-task"] = runtime_module.TaskWorkerState(
        thread=threading.current_thread(),
        lane="link_payment",
        account_keys={"account:198"},
    )
    release = threading.Event()
    monkeypatch.setattr(runtime, "_run_task", lambda _task_id: release.wait(2))

    runtime._dispatch_available_tasks()

    assert codex["task_id"] in runtime._workers
    assert runtime._workers[codex["task_id"]].lane == "codex_oauth"
    release.set()
    runtime._workers[codex["task_id"]].thread.join(timeout=2)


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
