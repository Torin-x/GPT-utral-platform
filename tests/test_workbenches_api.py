from __future__ import annotations

import base64
import io
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlmodel import SQLModel, create_engine

from application.workbenches import WorkbenchesService, _serialize_latest_upi_workflow
from core.base_platform import Account, AccountStatus
from core.db import (
    AccountCredentialModel,
    AccountModel,
    AccountOverviewModel,
    ExtractedLinkModel,
    TaskEventModel,
    TaskModel,
    WorkbenchRunItemModel,
    WorkbenchRunModel,
    engine,
    save_account,
)
from infrastructure.workbenches_repository import WorkbenchesRepository
from sqlmodel import Session, select
from workbenches.paypal_config import PAYPAL_GLOBAL_FLOW_BUILD


def _b64(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _token(email: str = "worker@example.com") -> str:
    return ".".join(
        [
            _b64({"alg": "none", "typ": "JWT"}),
            _b64(
                {
                    "sub": "user_1",
                    "exp": 4102444800,
                    "https://api.openai.com/profile": {"email": email, "name": "Worker"},
                    "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"},
                }
            ),
            "signature",
        ]
    )


def _save_chatgpt_account(
    email: str,
    *,
    status: AccountStatus = AccountStatus.REGISTERED,
) -> dict:
    save_account(
        Account(
            platform="chatgpt",
            email=email,
            password="pw",
            token=_token(email),
            status=status,
        )
    )
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel).where(AccountModel.email == email)
        ).one()
        return {"id": int(model.id or 0), "email": model.email}


def _record_workbench_attempt(
    account: dict,
    *,
    module_key: str,
    suffix: str,
    result: dict | None = None,
    error_message: str = "",
) -> int:
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id=f"run_{module_key}_inventory_{suffix}",
            task_id=f"task_{module_key}_inventory_{suffix}",
            module_key=module_key,
            entry_mode="existing_accounts",
            status="failed",
            stage="completed",
            total=1,
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            account_id=int(account["id"]),
            email=str(account["email"]),
            status="failed",
            stage="completed",
            error_code="test_failure",
            error_message=error_message,
        )
        item.set_result(result or {})
        session.add(run)
        session.add(item)
        session.commit()
        session.refresh(item)
        return int(item.id or 0)


def _record_upi_attempt(account: dict, *, suffix: str) -> int:
    return _record_workbench_attempt(account, module_key="upi", suffix=suffix)


def test_refresh_account_session_endpoint_uses_headless_refresh_service(client, monkeypatch):
    from api import workbenches as workbenches_api

    monkeypatch.setattr(
        workbenches_api.service,
        "queue_account_session_refresh",
        lambda account_id: {
            "ok": True,
            "accepted": True,
            "status": "started",
            "action_id": "refresh_session_test",
            "task_id": "task_session_refresh_test",
            "account_id": account_id,
            "email": "refresh@example.com",
        },
    )

    response = client.post("/api/workbenches/accounts/42/session/refresh")

    assert response.status_code == 202
    assert response.json()["account_id"] == 42
    assert response.json()["action_id"] == "refresh_session_test"
    assert response.json()["task_id"] == "task_session_refresh_test"
    assert "access_token" not in response.json()


def test_refresh_account_session_status_endpoint_returns_terminal_metadata(client, monkeypatch):
    from api import workbenches as workbenches_api

    monkeypatch.setattr(
        workbenches_api.service,
        "get_account_session_refresh_status",
        lambda account_id, action_id: {
            "ok": True,
            "account_id": account_id,
            "action_id": action_id,
            "status": "succeeded",
            "token_changed": True,
        },
    )

    response = client.get(
        "/api/workbenches/accounts/42/session/refresh/refresh_session_test"
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "account_id": 42,
        "action_id": "refresh_session_test",
        "status": "succeeded",
        "token_changed": True,
    }


def test_refresh_account_session_batch_endpoint_forwards_ids(client, monkeypatch):
    from api import workbenches as workbenches_api

    monkeypatch.setattr(
        workbenches_api.service,
        "queue_account_session_refresh_batch",
        lambda ids: {
            "ok": True,
            "total": len(ids),
            "items": [
                {
                    "account_id": value,
                    "status": "started",
                    "action_id": f"action-{value}",
                    "task_id": "task-session-refresh-batch",
                }
                for value in ids
            ],
        },
    )

    response = client.post(
        "/api/workbenches/accounts/session/refresh-batch",
        json={"ids": [42, 43]},
    )

    assert response.status_code == 202
    assert response.json()["total"] == 2
    assert [item["account_id"] for item in response.json()["items"]] == [42, 43]
    assert all(item["task_id"] == "task-session-refresh-batch" for item in response.json()["items"])


def test_repository_creates_run_parent_before_items_with_foreign_keys(monkeypatch, tmp_path):
    from infrastructure import workbenches_repository as repository_module

    foreign_key_engine = create_engine(
        f"sqlite:///{tmp_path / 'foreign-keys.db'}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(foreign_key_engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(foreign_key_engine)
    monkeypatch.setattr(repository_module, "engine", foreign_key_engine)
    try:
        with Session(foreign_key_engine) as session:
            account = AccountModel(platform="chatgpt", email="fk@example.com", password="pw")
            session.add(account)
            session.commit()
            session.refresh(account)

        run = WorkbenchRunModel(
            id="run_fk_order",
            task_id="task_fk_order",
            module_key="upi",
            entry_mode="existing_accounts",
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            account_id=int(account.id or 0),
            email=account.email,
        )
        stored = WorkbenchesRepository().create_run(run, [item])

        assert stored["id"] == run.id
        assert WorkbenchesRepository().list_items(run.id)[0]["account_id"] == account.id
    finally:
        foreign_key_engine.dispose()


def test_terminal_workbench_records_have_stable_finished_times():
    repository = WorkbenchesRepository()
    run = WorkbenchRunModel(
        id="run_terminal_time",
        task_id="task_terminal_time",
        module_key="pix",
        entry_mode="manual_token",
        status="running",
        started_at=datetime(2026, 7, 26, 1, 0, tzinfo=timezone.utc),
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        status="running",
        stage="extracting",
        started_at=datetime(2026, 7, 26, 1, 1, tzinfo=timezone.utc),
    )
    repository.create_run(run, [item])
    item_id = int(repository.list_items(run.id)[0]["id"])

    updated_item = repository.update_item(item_id, status="failed", stage="completed")
    updated_run = repository.update_run(run.id, status="interrupted", stage="completed")

    assert updated_item["finished_at"] is not None
    assert updated_run["finished_at"] is not None

    legacy_finished_at = datetime(2026, 7, 26, 2, 0, tzinfo=timezone.utc)
    with Session(engine) as session:
        stored_run = session.get(WorkbenchRunModel, run.id)
        stored_item = session.get(WorkbenchRunItemModel, item_id)
        stored_run.finished_at = None
        stored_run.updated_at = legacy_finished_at
        stored_item.finished_at = None
        stored_item.updated_at = legacy_finished_at
        session.add(stored_run)
        session.add(stored_item)
        session.commit()

    expected_legacy_finished_at = legacy_finished_at.replace(tzinfo=None)
    assert repository.get_run(run.id)["finished_at"] == expected_legacy_finished_at
    assert repository.list_items(run.id)[0]["finished_at"] == expected_legacy_finished_at


def test_workbench_api_serializes_naive_database_timestamps_as_utc(client):
    repository = WorkbenchesRepository()
    recorded_at = datetime(2026, 7, 31, 8, 13, 34, tzinfo=timezone.utc)
    run = WorkbenchRunModel(
        id="run_utc_api_timestamp",
        task_id="task_utc_api_timestamp",
        module_key="kakao",
        entry_mode="existing_accounts",
        status="succeeded",
        stage="completed",
        total=1,
        success_count=1,
        created_at=recorded_at,
        started_at=recorded_at,
        finished_at=recorded_at,
        updated_at=recorded_at,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        status="succeeded",
        stage="completed",
        started_at=recorded_at,
        finished_at=recorded_at,
        updated_at=recorded_at,
    )
    repository.create_run(run, [item])

    response = client.get(f"/api/workbenches/runs/{run.id}")

    assert response.status_code == 200
    payload = response.json()
    for field in ("created_at", "started_at", "finished_at", "updated_at"):
        assert payload["run"][field].endswith("Z")
    for field in ("started_at", "finished_at", "updated_at"):
        assert payload["items"][0][field].endswith("Z")
    assert payload["run"]["created_at"] == "2026-07-31T08:13:34Z"


def test_workbench_run_detail_can_omit_items_for_status_polling(client, monkeypatch):
    from api import workbenches as workbenches_api

    run = WorkbenchRunModel(
        id="run_status_poll_without_items",
        task_id="task_status_poll_without_items",
        module_key="kakao",
        entry_mode="existing_accounts",
        status="running",
        stage="payment",
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        status="running",
        stage="payment",
    )
    WorkbenchesRepository().create_run(run, [item])
    monkeypatch.setattr(
        workbenches_api.service,
        "_get_task",
        lambda task_id: {"id": task_id, "status": "running"},
    )

    response = client.get(
        f"/api/workbenches/runs/{run.id}?include_items=false"
    )

    assert response.status_code == 200
    payload = response.json()
    assert "items" not in payload
    assert payload["run"]["id"] == run.id
    assert payload["task"] == {"id": run.task_id, "status": "running"}


def test_workbench_run_detail_includes_items_by_default(client, monkeypatch):
    from api import workbenches as workbenches_api

    run = WorkbenchRunModel(
        id="run_detail_with_items",
        task_id="task_detail_with_items",
        module_key="register",
        entry_mode="auto_register",
        status="running",
        stage="registering",
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        status="running",
        stage="registering",
    )
    WorkbenchesRepository().create_run(run, [item])
    monkeypatch.setattr(workbenches_api.service, "_get_task", lambda _task_id: None)

    response = client.get(f"/api/workbenches/runs/{run.id}")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload["items"]) == 1
    assert payload["items"][0]["run_id"] == run.id


def test_upi_inventory_preparation_reuses_safe_failures_before_registration():
    service = WorkbenchesService()
    selected = _save_chatgpt_account("selected@example.com")
    _record_upi_attempt(selected, suffix="selected")
    attempted = _save_chatgpt_account("attempted@example.com")
    _record_upi_attempt(attempted, suffix="attempted")
    unused = _save_chatgpt_account("unused@example.com")
    _save_chatgpt_account("invalid@example.com", status=AccountStatus.INVALID)

    prepared = service._prepare_inputs(
        "upi",
        "existing_accounts",
        {
            "account_ids": [selected["id"], selected["id"]],
            "count": 1,
            "options": {
                "account_batch_target": 4,
                "account_inventory_target": 2,
                "smart_account_refill": True,
            },
        },
    )

    assert [item["account_id"] for item in prepared] == [
        selected["id"],
        unused["id"],
        attempted["id"],
        None,
    ]
    assert [item["credential"]["inventory_source"] for item in prepared] == [
        "selected",
        "not_run",
        "returned",
        "registration",
    ]
    assert [item["credential"]["needs_registration"] for item in prepared] == [
        False,
        False,
        False,
        True,
    ]


def test_kakao_manual_access_token_reuses_stored_account_session():
    from core.account_graph import patch_account_graph

    email = "manual-kakao-session@example.com"
    token = _token(email)
    account = _save_chatgpt_account(email)
    session_json = json.dumps(
        {"user": {"email": email}, "accessToken": token},
        separators=(",", ":"),
    )
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            primary_token=token,
            credential_updates={
                "access_token": token,
                "session": session_json,
            },
        )
        session.commit()

    prepared = WorkbenchesService()._prepare_inputs(
        "kakao",
        "manual_token",
        {"credential_text": token},
    )

    assert prepared[0]["account_id"] == account["id"]
    assert prepared[0]["email"] == email
    assert prepared[0]["credential"]["session"] == session_json


def test_kakao_customer_api_rejects_manual_token_without_session_before_creation():
    token = _token("manual-kakao-no-session@example.com")

    with pytest.raises(ValueError, match="Session Cookie 或 Session JSON"):
        WorkbenchesService().create_run(
            "kakao",
            {
                "entry_mode": "manual_token",
                "credential_text": token,
                "options": {
                    "api_payment": {
                        "enabled": True,
                        "cdk_pool": "TEST-CDK",
                    }
                },
            },
        )


def test_kakao_payment_link_api_accepts_manual_token_without_session():
    token = _token("manual-kakao-payment-link@example.com")
    service = WorkbenchesService()

    created = service.create_run(
        "kakao",
        {
            "entry_mode": "manual_token",
            "credential_text": token,
            "options": {
                "api_payment": {
                    "enabled": True,
                    "provider": "payment_link_api",
                    "payment_link_cdk_pool": "PAYMENT-CDK-1234",
                }
            },
        },
    )

    assert created["ok"] is True
    stored = service.repository.get_run(created["run"]["id"], include_secret=True)
    assert stored is not None
    payment = stored["config_snapshot"]["api_payment"]
    assert payment["provider"] == "payment_link_api"
    assert payment["payment_link_cdk_pool"] == "PAYMENT-CDK-1234"


def test_upi_account_queued_under_cancelled_run_returns_to_inventory():
    account = _save_chatgpt_account("cancelled-queue@example.com")
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="run_upi_cancelled_queue",
            task_id="task_upi_cancelled_queue",
            module_key="upi",
            entry_mode="existing_accounts",
            status="cancelled",
            stage="completed",
            total=1,
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            account_id=account["id"],
            email=account["email"],
            status="queued",
            stage="queued",
        )
        session.add(run)
        session.add(item)
        session.commit()

    repository = WorkbenchesRepository()

    assert repository.get_upi_account_pool_state(account["id"])["status"] == "available"
    assert account["id"] in {
        entry["account_id"]
        for entry in repository.list_never_run_upi_accounts(scan_limit=200, limit=100)
    }


def test_upi_account_with_pending_payment_is_not_returned_to_inventory():
    account = _save_chatgpt_account("pending-payment@example.com")
    _record_workbench_attempt(
        account,
        module_key="upi",
        suffix="pending-payment",
        result={
            "payment_task_id": "job-pending",
            "remote_status": "processing",
        },
    )
    repository = WorkbenchesRepository()

    pool_state = repository.get_upi_account_pool_state(account["id"])

    assert pool_state["status"] == "reconciling"
    assert pool_state["selectable"] is False
    assert account["id"] not in {
        entry["account_id"]
        for entry in repository.list_never_run_upi_accounts(scan_limit=200, limit=100)
    }


def test_upi_pending_payment_cannot_bypass_reconciliation_via_retry():
    account = _save_chatgpt_account("pending-payment-retry@example.com")
    item_id = _record_workbench_attempt(
        account,
        module_key="upi",
        suffix="pending-payment-retry",
        result={
            "payment_task_id": "job-pending-retry",
            "remote_status": "processing",
        },
    )

    with pytest.raises(ValueError, match="未决支付"):
        WorkbenchesService().retry_upi_item(item_id)


def test_clear_upi_failures_retains_payment_evidence_but_releases_safe_account():
    safe_account = _save_chatgpt_account("clear-safe-upi@example.com")
    pending_account = _save_chatgpt_account("clear-pending-upi@example.com")
    safe_item_id = _record_workbench_attempt(
        safe_account,
        module_key="upi",
        suffix="clear-safe",
    )
    pending_item_id = _record_workbench_attempt(
        pending_account,
        module_key="upi",
        suffix="clear-pending",
        result={
            "payment_task_id": "job-clear-pending",
            "remote_status": "processing",
        },
    )
    repository = WorkbenchesRepository()

    cleared = repository.clear_module_failed_results("upi")

    assert cleared == {"deleted_items": 1, "deleted_runs": 1, "retained_items": 1}
    with Session(engine) as session:
        assert session.get(WorkbenchRunItemModel, safe_item_id) is None
        assert session.get(WorkbenchRunItemModel, pending_item_id) is not None
    assert repository.get_upi_account_pool_state(safe_account["id"])["status"] == "available"
    assert repository.get_upi_account_pool_state(pending_account["id"])["status"] == "reconciling"


def test_upi_inventory_allows_empty_selection_and_stops_at_existing_stock_when_refill_off():
    service = WorkbenchesService()
    first = _save_chatgpt_account("first@example.com")
    second = _save_chatgpt_account("second@example.com")

    prepared = service._prepare_inputs(
        "upi",
        "existing_accounts",
        {
            "account_ids": [],
            "options": {
                "account_batch_target": 5,
                "account_inventory_target": 2,
                "smart_account_refill": False,
            },
        },
    )

    assert [item["account_id"] for item in prepared] == [second["id"], first["id"]]
    assert all(
        item["credential"]["inventory_source"] == "not_run" for item in prepared
    )
    assert all(not item["credential"]["needs_registration"] for item in prepared)


def test_upi_inventory_limits_newest_window_before_filtering_plus_accounts():
    from core.account_graph import patch_account_graph

    service = WorkbenchesService()
    oldest = _save_chatgpt_account("window-oldest@example.com")
    middle_plus = _save_chatgpt_account("window-plus@example.com")
    newest = _save_chatgpt_account("window-newest@example.com")
    with Session(engine) as session:
        plus_model = session.get(AccountModel, middle_plus["id"])
        patch_account_graph(
            session,
            plus_model,
            summary_updates={
                "valid": True,
                "plan_state": "subscribed",
                "plan_name": "Plus",
            },
        )
        session.commit()

    prepared = service._prepare_inputs(
        "upi",
        "existing_accounts",
        {
            "account_ids": [],
            "options": {
                "account_batch_target": 2,
                "account_scan_limit": 2,
                "smart_account_refill": True,
            },
        },
    )

    assert [item["account_id"] for item in prepared] == [newest["id"], None]
    assert oldest["id"] not in {item["account_id"] for item in prepared}
    assert prepared[1]["credential"]["inventory_source"] == "registration"


def test_legacy_migrated_free_account_is_rechecked_instead_of_forcing_registration():
    from core.account_graph import patch_account_graph

    account = _save_chatgpt_account("legacy-free-recheck@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            summary_updates={
                "valid": False,
                "plan_state": "free",
                "plan_name": "Free",
                "plan_check_source": "legacy_migration",
            },
        )
        session.commit()

    prepared = WorkbenchesService()._prepare_inputs(
        "kakao",
        "existing_accounts",
        {
            "account_ids": [],
            "options": {
                "account_batch_target": 1,
                "account_scan_limit": 200,
                "smart_account_refill": True,
            },
        },
    )

    assert prepared[0]["account_id"] == account["id"]
    assert prepared[0]["credential"]["inventory_source"] == "not_run"
    assert prepared[0]["credential"]["needs_registration"] is False


def test_invalid_free_without_hard_block_is_available_for_recheck():
    from core.account_graph import patch_account_graph

    account = _save_chatgpt_account("invalid-free-recheck@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            summary_updates={
                "valid": False,
                "plan_state": "free",
                "plan_name": "Free",
                "plan_check_source": "account_check",
            },
        )
        session.commit()

    summary = WorkbenchesRepository().get_upi_inventory_summary()

    assert summary["eligible_in_window"] == 1
    assert summary["unused_total"] == 1
    assert summary["unused_free"] == 1


@pytest.mark.parametrize(
    "summary_updates",
    [
        {
            "valid": False,
            "plan_state": "free",
            "plan_name": "Free",
            "subscription_check": {
                "status": "failed",
                "error_code": "unauthorized",
            },
        },
        {
            "valid": False,
            "plan_state": "free",
            "plan_name": "Free",
            "link_workbench_retry_blocked": True,
            "link_workbench_block_code": "account_blocked",
        },
    ],
)
def test_invalid_free_with_hard_block_stays_out_of_inventory(summary_updates):
    from core.account_graph import patch_account_graph

    account = _save_chatgpt_account("blocked-invalid-free@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(session, model, summary_updates=summary_updates)
        session.commit()

    summary = WorkbenchesRepository().get_upi_inventory_summary()

    assert summary["eligible_in_window"] == 0
    assert summary["unused_total"] == 0
    assert summary["unused_free"] == 0


def test_upi_401_history_is_reported_as_banned_and_cannot_be_selected():
    account = _save_chatgpt_account("banned-401@example.com")
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="run_banned_401",
            task_id="task_banned_401",
            module_key="upi",
            entry_mode="existing_accounts",
            status="failed",
            stage="completed",
            total=1,
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            account_id=account["id"],
            email=account["email"],
            status="failed",
            stage="completed",
            error_code="preflight_uncertain",
            error_message="账号 Access Token 已失效",
        )
        item.set_result(
            {
                "bridge_error": {
                    "error_code": "unauthorized",
                    "status_code": 401,
                    "message": "账号 Access Token 已失效",
                }
            }
        )
        session.add(run)
        session.add(item)
        session.commit()
        session.refresh(item)
        workflow = _serialize_latest_upi_workflow(item)

    repository = WorkbenchesRepository()
    summary = repository.get_upi_inventory_summary()

    assert workflow["status"] == "banned"
    assert workflow["banned"] is True
    assert summary["banned_total"] == 1
    assert summary["banned_items"][0]["account_id"] == account["id"]
    with pytest.raises(ValueError, match="401"):
        WorkbenchesService(repository)._prepare_inputs(
            "upi",
            "existing_accounts",
            {
                "account_ids": [account["id"]],
                "options": {"account_batch_target": 1},
            },
        )


def test_upi_inventory_summary_counts_only_confirmed_free_as_free_stock():
    from core.account_graph import patch_account_graph

    oldest = _save_chatgpt_account("old-free@example.com")
    newest = _save_chatgpt_account("new-unknown@example.com")
    used = _save_chatgpt_account("used-free@example.com")
    with Session(engine) as session:
        for account in (oldest, used):
            model = session.get(AccountModel, account["id"])
            patch_account_graph(
                session,
                model,
                summary_updates={"valid": True, "plan_state": "free", "plan_name": "Free"},
            )
        session.commit()
    _record_upi_attempt(used, suffix="summary-used")

    summary = WorkbenchesRepository().get_upi_inventory_summary()

    assert summary["unused_total"] == 3
    assert summary["unused_free"] == 2
    assert summary["unused_unknown"] == 1
    assert summary["scan_limit"] == 200
    assert summary["scanned_total"] == 3
    assert summary["eligible_in_window"] == 3
    assert summary["pool_status_counts"] == {"available": 3}
    assert summary["invalid_in_window"] == 0
    assert summary["subscribed_in_window"] == 0
    assert summary["invalid_free_in_window"] == 0
    assert summary["newest_account_id"] == used["id"]
    assert summary["selection_order"] == "created_at_desc"


def test_inventory_summary_limits_account_window_and_classifies_only_attempted_accounts(
    monkeypatch,
):
    import infrastructure.workbenches_repository as repository_module

    unattempted = [
        _save_chatgpt_account(f"inventory-unattempted-{index}@example.com")
        for index in range(5)
    ]
    attempted = _save_chatgpt_account("inventory-attempted@example.com")
    _record_workbench_attempt(
        attempted,
        module_key="upi",
        suffix="bounded-summary",
        result={"upi_state": {"terminal": "plus_confirmed"}},
    )

    classified_account_ids: list[list[int]] = []
    original = repository_module._upi_pool_states_for_accounts

    def capture_attempted_ids(session, account_ids):
        classified_account_ids.append(list(account_ids))
        return original(session, account_ids)

    monkeypatch.setattr(
        repository_module,
        "_upi_pool_states_for_accounts",
        capture_attempted_ids,
    )

    summary = WorkbenchesRepository().get_upi_inventory_summary(scan_limit=2)

    assert classified_account_ids == [[attempted["id"]]]
    assert summary["scanned_total"] == 2
    assert summary["newest_account_id"] == attempted["id"]
    assert summary["eligible_in_window"] == 1
    assert summary["unused_total"] == len(unattempted)


def test_workbench_inventory_reuses_mailbox_summary_within_short_ttl(monkeypatch):
    import application.account_tools as account_tools_module
    import application.workbenches as workbenches_module

    class InventoryRepository:
        def get_workbench_inventory_summary(self, module_key, *, scan_limit):
            return {
                "module_key": module_key,
                "scan_limit": scan_limit,
                "unused_total": 3,
            }

    calls: list[tuple[str, str, int]] = []

    def fake_list_email_pool(self, *, source, status, limit):
        calls.append((source, status, limit))
        return {
            "summary": {"available": 7, "total": 9},
            "source_summaries": {"outlook": {"available": 7, "total": 9}},
        }

    monkeypatch.setattr(
        account_tools_module.AccountToolsService,
        "list_email_pool",
        fake_list_email_pool,
    )
    monkeypatch.setattr(workbenches_module, "_WORKBENCH_MAILBOX_INVENTORY_CACHE", None)

    first = WorkbenchesService(InventoryRepository()).get_workbench_inventory("upi")
    second = WorkbenchesService(InventoryRepository()).get_workbench_inventory("kakao")

    assert calls == [("all", "available", 1)]
    assert first["mailboxes"]["available"] == 7
    assert second["mailboxes"] == first["mailboxes"]


def test_upi_inventory_rejects_selection_larger_than_fixed_batch_target():
    service = WorkbenchesService()
    first = _save_chatgpt_account("first@example.com")
    second = _save_chatgpt_account("second@example.com")

    with pytest.raises(ValueError, match="已选账号数量超过本次处理总数"):
        service._prepare_inputs(
            "upi",
            "existing_accounts",
            {
                "account_ids": [first["id"], second["id"]],
                "count": 1,
                "options": {"account_batch_target": 1},
            },
        )


def test_kakao_inventory_uses_the_same_account_library_dispatch_as_upi(client):
    service = WorkbenchesService()
    selected = _save_chatgpt_account("kakao-selected@example.com")
    _record_workbench_attempt(selected, module_key="kakao", suffix="selected")
    attempted = _save_chatgpt_account("kakao-attempted@example.com")
    _record_workbench_attempt(attempted, module_key="kakao", suffix="attempted")
    unused = _save_chatgpt_account("kakao-unused@example.com")
    _save_chatgpt_account("kakao-invalid@example.com", status=AccountStatus.INVALID)

    prepared = service._prepare_inputs(
        "kakao",
        "existing_accounts",
        {
            "account_ids": [selected["id"]],
            "options": {
                "account_batch_target": 4,
                "account_scan_limit": 200,
                "smart_account_refill": True,
            },
        },
    )

    assert [item["account_id"] for item in prepared] == [
        selected["id"],
        unused["id"],
        attempted["id"],
        None,
    ]
    assert [item["credential"]["inventory_source"] for item in prepared] == [
        "selected",
        "not_run",
        "returned",
        "registration",
    ]
    history = service.list_module_results("kakao", page=1, page_size=100)
    selected_history = next(
        item for item in history["items"] if item["account_id"] == selected["id"]
    )
    assert selected_history["account_pool"]["selectable"] is True

    response = client.get("/api/workbenches/kakao/inventory?scan_limit=200")
    assert response.status_code == 200
    body = response.json()
    assert body["selection_policy"] == "newest_available_after_skip_then_dynamic_refill"
    assert body["accounts"]["banned_total"] == 0
    assert body["dynamic_refill"] is True


def test_kakao_history_selection_allows_safe_link_only_account_marked_invalid():
    service = WorkbenchesService()
    account = _save_chatgpt_account(
        "kakao-history-invalid@example.com",
        status=AccountStatus.INVALID,
    )
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="history-invalid",
        result={"link": "https://pay.example/kakao-history-invalid"},
    )

    pool_state = WorkbenchesRepository().get_kakao_account_pool_state(account["id"])
    assert pool_state["status"] == "blocked"
    assert pool_state["reason"] == "account_ineligible"
    assert pool_state["selectable"] is True
    assert account["id"] not in {
        item["account_id"]
        for item in WorkbenchesRepository().list_never_run_workbench_accounts(
            "kakao",
            scan_limit=200,
            limit=100,
        )
    }

    prepared = service._prepare_inputs(
        "kakao",
        "existing_accounts",
        {
            "account_ids": [account["id"]],
            "count": 1,
            "options": {"account_batch_target": 1, "smart_account_refill": False},
        },
    )

    assert [item["account_id"] for item in prepared] == [account["id"]]


def test_kakao_payment_failure_returns_to_auto_inventory():
    service = WorkbenchesService()
    account = _save_chatgpt_account("kakao-payment-failed-manual@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="payment-failed-manual",
        result={
            "link": "https://pay.example/kakao-payment-failed-manual",
            "failed_stage": "api_payment",
            "payment": {
                "provider": "i7wap_customer_api",
                "status": "EXPIRED",
                "plus_confirmed": False,
            },
        },
        error_message="韩国支付订单结束",
    )

    repository = WorkbenchesRepository()
    pool_state = repository.get_kakao_account_pool_state(account["id"])
    assert pool_state["status"] == "available"
    assert pool_state["selectable"] is True
    assert account["id"] in {
        item["account_id"]
        for item in repository.list_never_run_workbench_accounts(
            "kakao",
            scan_limit=200,
            limit=100,
        )
    }

    prepared = service._prepare_inputs(
        "kakao",
        "existing_accounts",
        {
            "account_ids": [account["id"]],
            "count": 1,
            "options": {"account_batch_target": 1, "smart_account_refill": False},
        },
    )
    assert [item["account_id"] for item in prepared] == [account["id"]]


def test_kakao_uncertain_payment_remains_out_of_auto_inventory():
    account = _save_chatgpt_account("kakao-payment-uncertain@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="payment-uncertain",
        result={
            "link": "https://pay.example/kakao-payment-uncertain",
            "failed_stage": "api_payment",
            "payment": {
                "provider": "payment_link_api",
                "status": "timeout_released",
                "submission_id": "submission-uncertain",
                "plus_confirmed": False,
            },
        },
        error_message="payment status request timed out",
    )

    repository = WorkbenchesRepository()
    pool_state = repository.get_kakao_account_pool_state(account["id"])
    assert pool_state["status"] == "reconciling"
    assert account["id"] not in {
        item["account_id"]
        for item in repository.list_never_run_workbench_accounts(
            "kakao",
            scan_limit=200,
            limit=100,
        )
    }


def test_kakao_completed_payment_never_returns_to_auto_inventory():
    account = _save_chatgpt_account("kakao-payment-completed-no-plus@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="payment-completed-no-plus",
        result={
            "link": "https://pay.example/kakao-payment-completed-no-plus",
            "failed_stage": "plus_recheck",
            "payment": {
                "provider": "payment_link_api",
                "status": "completed",
                "plus_confirmed": False,
            },
        },
        error_message="payment completed but Plus verification failed",
    )

    repository = WorkbenchesRepository()
    pool_state = repository.get_kakao_account_pool_state(account["id"])
    assert pool_state["status"] == "completed"
    assert pool_state["selectable"] is False
    assert pool_state["reason"] == "payment_succeeded_plus_unconfirmed"
    assert account["id"] not in {
        item["account_id"]
        for item in repository.list_never_run_workbench_accounts(
            "kakao",
            scan_limit=200,
            limit=100,
        )
    }


def test_account_list_can_sort_by_latest_workbench_activity():
    older = _save_chatgpt_account("recently-active@example.com")
    _record_workbench_attempt(older, module_key="kakao", suffix="recent-activity")
    newer = _save_chatgpt_account("newer-registration@example.com")

    listed = WorkbenchesService().list_accounts(
        page=1,
        page_size=20,
        sort_by="recent_activity",
        activity_module="kakao",
    )

    assert listed["items"][0]["id"] == older["id"]
    assert listed["items"][0]["last_activity_at"] is not None
    assert listed["items"][0]["id"] != newer["id"]


def test_account_list_reports_two_factor_state():
    enabled = _save_chatgpt_account("workbench-2fa-enabled@example.com")
    disabled = _save_chatgpt_account("workbench-2fa-disabled@example.com")
    with Session(engine) as session:
        session.add(
            AccountCredentialModel(
                account_id=enabled["id"],
                scope="platform",
                provider_name="chatgpt",
                credential_type="secret",
                key="totp_secret",
                value="JBSWY3DPEHPK3PXP",
            )
        )
        session.commit()

    listed = WorkbenchesService().list_accounts(
        search="workbench-2fa-",
        page=1,
        page_size=20,
    )

    items = {item["id"]: item for item in listed["items"]}
    assert items[enabled["id"]]["two_factor_enabled"] is True
    assert items[disabled["id"]]["two_factor_enabled"] is False


def test_account_list_can_sort_by_plus_confirmation_time():
    older_plus = _save_chatgpt_account("older-plus-confirmation@example.com")
    newer_plus = _save_chatgpt_account("newer-plus-confirmation@example.com")
    newest_account_without_plus = _save_chatgpt_account("no-plus-confirmation@example.com")
    _record_workbench_attempt(
        older_plus,
        module_key="kakao",
        suffix="older-plus",
        result={
            "payment": {
                "plus_confirmed": True,
                "at_verification": {"checked_at": "2026-07-27T01:00:00Z"},
            }
        },
    )
    _record_workbench_attempt(
        newer_plus,
        module_key="kakao",
        suffix="newer-plus",
        result={
            "payment": {
                "plus_confirmed": True,
                "at_verification": {"checked_at": "2026-07-27T02:00:00Z"},
            }
        },
    )

    listed = WorkbenchesService().list_accounts(
        page=1,
        page_size=20,
        sort_by="recent_plus",
    )

    ids = [item["id"] for item in listed["items"]]
    assert ids.index(newer_plus["id"]) < ids.index(older_plus["id"])
    assert ids.index(older_plus["id"]) < ids.index(newest_account_without_plus["id"])
    newer_item = next(item for item in listed["items"] if item["id"] == newer_plus["id"])
    assert newer_item["plus_confirmed_at"] == "2026-07-27T02:00:00Z"


def test_account_list_supports_directory_column_sorting():
    accounts = {
        "plus": _save_chatgpt_account("column-sort-plus@example.com"),
        "team": _save_chatgpt_account("column-sort-team@example.com"),
        "free": _save_chatgpt_account("column-sort-free@example.com"),
        "unknown": _save_chatgpt_account("column-sort-unknown@example.com"),
    }
    subscription_times = {
        "plus": "2026-08-02T04:00:00Z",
        "team": "2026-08-02T03:00:00Z",
        "free": "2026-08-02T02:00:00Z",
        "unknown": "",
    }
    codex_export_times = {
        "plus": "2026-08-03T04:00:00Z",
        "team": "2026-08-03T03:00:00Z",
        "free": "2026-08-03T02:00:00Z",
        "unknown": "",
    }
    plan_values = {
        "plus": ("subscribed", "Plus"),
        "team": ("subscribed", "chatgptteamplan"),
        "free": ("free", "Free"),
        "unknown": ("unknown", ""),
    }
    validity_values = {"plus": "valid", "team": "invalid", "free": "unknown", "unknown": "unknown"}
    with Session(engine) as session:
        for key, account in accounts.items():
            overview = session.get(AccountOverviewModel, int(account["id"]))
            assert overview is not None
            overview.plan_state, overview.plan_name = plan_values[key]
            overview.validity_status = validity_values[key]
            # Startup graph reconciliation gives every overview a similar
            # persistence timestamp; it must not determine Updated sorting.
            overview.updated_at = datetime(2026, 8, 8, 2, 17, 30, tzinfo=timezone.utc)
            overview.set_summary(
                {
                    "subscription_check": {
                        "status": "succeeded" if subscription_times[key] else "",
                        "checked_at": subscription_times[key],
                    },
                    "codex_oauth": {"exported_at": codex_export_times[key]},
                }
            )
            model = session.get(AccountModel, int(account["id"]))
            assert model is not None
            model.updated_at = datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc)
            session.add(model)
            session.add(overview)
        session.commit()

    service = WorkbenchesService()

    def ids_for(sort_by: str, sort_order: str = "desc") -> list[int]:
        return [
            item["id"]
            for item in service.list_accounts(
                page=1,
                page_size=20,
                sort_by=sort_by,
                sort_order=sort_order,
            )["items"]
            if item["id"] in {entry["id"] for entry in accounts.values()}
        ]

    assert ids_for("id") == [accounts[key]["id"] for key in ("unknown", "free", "team", "plus")]
    assert ids_for("plan") == [accounts[key]["id"] for key in ("plus", "team", "free", "unknown")]
    assert ids_for("validity_status") == [accounts[key]["id"] for key in ("plus", "team", "unknown", "free")]
    assert ids_for("subscription_checked_at") == [accounts[key]["id"] for key in ("plus", "team", "free", "unknown")]
    assert ids_for("codex_exported_at") == [accounts[key]["id"] for key in ("plus", "team", "free", "unknown")]
    assert ids_for("updated_at") == [accounts[key]["id"] for key in ("plus", "team", "free", "unknown")]
    assert ids_for("plan", "asc") == [accounts[key]["id"] for key in ("unknown", "free", "team", "plus")]
    assert ids_for("subscription_checked_at", "asc") == [accounts[key]["id"] for key in ("free", "team", "plus", "unknown")]
    with pytest.raises(ValueError, match="sort order"):
        service.list_accounts(sort_by="id", sort_order="sideways")


def test_account_list_endpoint_applies_sort_order(client):
    first = _save_chatgpt_account("api-sort-first@example.com")
    second = _save_chatgpt_account("api-sort-second@example.com")

    response = client.get(
        "/api/workbenches/accounts",
        params={"sort_by": "id", "sort_order": "asc", "page_size": 20},
    )

    assert response.status_code == 200
    ids = [item["id"] for item in response.json()["items"]]
    assert ids[:2] == [first["id"], second["id"]]


def test_startup_graph_sync_does_not_touch_overview_updated_at():
    account = _save_chatgpt_account("graph-sync-timestamp@example.com")
    original = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, int(account["id"]))
        assert overview is not None
        overview.updated_at = original
        session.add(overview)
        session.commit()

    from core.account_graph import sync_all_account_graphs

    with Session(engine) as session:
        sync_all_account_graphs(session)
        session.commit()

    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, int(account["id"]))
        assert overview is not None
        assert overview.updated_at.replace(tzinfo=timezone.utc) == original


def test_account_list_page_does_not_reload_every_matching_account(monkeypatch):
    with Session(engine) as session:
        session.add_all(
            [
                AccountModel(
                    platform="chatgpt",
                    email=f"paged-account-{index:03d}@example.com",
                    password="pw",
                )
                for index in range(225)
            ]
        )
        session.commit()

    repository = WorkbenchesRepository()
    original_list_accounts = repository.list_accounts
    list_calls: list[tuple[int, int]] = []

    def counted_list_accounts(**kwargs):
        list_calls.append((int(kwargs["page"]), int(kwargs["page_size"])))
        return original_list_accounts(**kwargs)

    monkeypatch.setattr(repository, "list_accounts", counted_list_accounts)
    statements: list[str] = []

    def record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        listed = WorkbenchesService(repository).list_accounts(
            page=2,
            page_size=20,
            sort_by="recent_plus",
        )
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert listed["total"] == 225
    assert len(listed["items"]) == 20
    assert list_calls == [(2, 20)]
    recent_plus_sort_queries = [
        statement
        for statement in statements
        if "json_extract(workbench_run_items.result_json" in statement.lower()
    ]
    assert len(recent_plus_sort_queries) == 1


def test_kakao_module_results_return_newest_runs_first(client):
    from core.account_graph import patch_account_graph

    first = _save_chatgpt_account("history-first@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, first["id"])
        patch_account_graph(
            session,
            model,
            summary_updates={"valid": True, "plan_state": "free", "plan_name": "Free"},
        )
        session.commit()
    _record_workbench_attempt(first, module_key="kakao", suffix="history-first")
    second = _save_chatgpt_account("history-second@example.com")
    _record_workbench_attempt(second, module_key="kakao", suffix="history-second")

    response = client.get("/api/workbenches/kakao/results?page=1&page_size=1000")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [item["email"] for item in body["items"]] == [
        "history-second@example.com",
        "history-first@example.com",
    ]
    assert body["items"][1]["plan_state"] == "free"
    assert body["items"][0]["run_id"] != body["items"][1]["run_id"]


def test_kakao_run_results_include_account_plan_and_pool_state(client):
    from core.account_graph import patch_account_graph

    account = _save_chatgpt_account("current-plan-fields@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            summary_updates={
                "valid": True,
                "plan_state": "subscribed",
                "plan_name": "Plus",
            },
        )
        session.commit()
    item_id = _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="current-plan-fields",
    )
    item = WorkbenchesRepository().get_item_model(item_id)

    response = client.get(f"/api/workbenches/runs/{item.run_id}/results")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["plan_state"] == "subscribed"
    assert body["items"][0]["plan_name"] == "Plus"
    assert body["items"][0]["account_pool"]["status"] == "completed"


def test_kakao_latest_run_remains_available_after_module_history_exceeds_page_limit(client):
    older_created_at = datetime.now(timezone.utc) - timedelta(days=1)
    latest_created_at = datetime.now(timezone.utc)
    older_run_id = "run_kakao_history_overflow_older"
    latest_run_id = "run_kakao_history_overflow_latest"

    with Session(engine) as session:
        session.add(
            WorkbenchRunModel(
                id=older_run_id,
                task_id="task_kakao_history_overflow_older",
                module_key="kakao",
                entry_mode="existing_accounts",
                status="succeeded",
                stage="completed",
                total=1000,
                created_at=older_created_at,
            )
        )
        session.add(
            WorkbenchRunModel(
                id=latest_run_id,
                task_id="task_kakao_history_overflow_latest",
                module_key="kakao",
                entry_mode="existing_accounts",
                status="succeeded",
                stage="completed",
                total=1,
                created_at=latest_created_at,
            )
        )
        session.add_all(
            [
                WorkbenchRunItemModel(
                    run_id=older_run_id,
                    sequence=index + 1,
                    email=f"history-overflow-{index}@example.com",
                    status="succeeded",
                    stage="completed",
                )
                for index in range(1000)
            ]
        )
        session.add(
            WorkbenchRunItemModel(
                run_id=latest_run_id,
                sequence=1,
                email="history-overflow-latest@example.com",
                status="succeeded",
                stage="completed",
            )
        )
        session.commit()

    history_response = client.get("/api/workbenches/kakao/results?page=1&page_size=1000")
    current_response = client.get(
        f"/api/workbenches/runs/{latest_run_id}/results?page=1&page_size=200"
    )

    assert history_response.status_code == 200
    history = history_response.json()
    assert history["total"] == 1001
    assert history["items"][0]["run_id"] == latest_run_id
    assert any(item["run_id"] == latest_run_id for item in history["items"])

    assert current_response.status_code == 200
    current = current_response.json()
    assert current["total"] == 1
    assert [item["email"] for item in current["items"]] == [
        "history-overflow-latest@example.com"
    ]


def test_kakao_run_item_records_stage_timings_for_account_timeline():
    repository = WorkbenchesRepository()
    run_id = "run_kakao_stage_timings"
    repository.create_run(
        WorkbenchRunModel(
            id=run_id,
            task_id="task_kakao_stage_timings",
            module_key="kakao",
            entry_mode="existing_accounts",
            status="running",
            stage="running",
            total=1,
        ),
        [
            WorkbenchRunItemModel(
                run_id=run_id,
                sequence=1,
                email="stage-timing@example.com",
                status="pending",
                stage="pending",
            )
        ],
    )
    item_id = int(repository.list_items(run_id)[0]["id"])
    started_at = datetime.now(timezone.utc)

    repository.update_item(
        item_id,
        status="running",
        stage="preflight",
        started_at=started_at,
        result={"preflight_plan": "free"},
    )
    repository.update_item(item_id, stage="extracting", result={"preflight_plan": "free"})
    completed = repository.update_item(
        item_id,
        status="succeeded",
        stage="completed",
        finished_at=datetime.now(timezone.utc),
        result={"preflight_plan": "free", "link": "https://pay.example/timing"},
    )

    timings = completed["result"]["stage_timings"]
    assert set(timings) >= {"preflight", "extracting"}
    assert timings["preflight"]["attempts"] == 1
    assert timings["preflight"]["finished_at"]
    assert timings["preflight"]["elapsed_seconds"] >= 0
    assert timings["extracting"]["finished_at"]
    assert timings["extracting"]["elapsed_seconds"] >= 0


def test_kakao_run_item_stage_does_not_regress_from_bridge_events():
    repository = WorkbenchesRepository()
    run_id = "run_kakao_monotonic_stage"
    repository.create_run(
        WorkbenchRunModel(
            id=run_id,
            task_id="task_kakao_monotonic_stage",
            module_key="kakao",
            entry_mode="existing_accounts",
            status="running",
            stage="running",
            total=1,
        ),
        [
            WorkbenchRunItemModel(
                run_id=run_id,
                sequence=1,
                email="monotonic-stage@example.com",
                status="pending",
                stage="pending",
            )
        ],
    )
    item_id = int(repository.list_items(run_id)[0]["id"])

    repository.update_item(
        item_id,
        status="running",
        stage="preflight",
        started_at=datetime.now(timezone.utc),
    )
    extracting = repository.update_item(item_id, stage="extracting")
    assert extracting["stage"] == "extracting"
    assert extracting["result"]["workflow_status"] == "extracting_link"

    delayed_preflight = repository.update_item(item_id, stage="preflight")
    assert delayed_preflight["stage"] == "extracting"
    assert delayed_preflight["result"]["workflow_status"] == "extracting_link"

    for bridge_stage in ("checkout", "promotion", "provider", "approval", "redirect"):
        bridge_update = repository.update_item(item_id, stage=bridge_stage)
        assert bridge_update["stage"] == "extracting"
        assert bridge_update["result"]["workflow_status"] == "extracting_link"

    repository.update_item(item_id, stage="saving")
    paying = repository.update_item(item_id, stage="api_payment")
    assert paying["result"]["workflow_status"] == "paying"

    delayed_approval = repository.update_item(item_id, stage="approval")
    assert delayed_approval["stage"] == "api_payment"
    assert delayed_approval["result"]["workflow_status"] == "paying"

    unknown_bridge_stage = repository.update_item(item_id, stage="engine")
    assert unknown_bridge_stage["stage"] == "api_payment"
    assert unknown_bridge_stage["result"]["workflow_status"] == "paying"

    expected_later_stages = (
        ("plus_recheck", "preflight"),
        ("subscription_cancel", "provider"),
        ("codex_followup", "saving"),
        ("completed", "checkout"),
    )
    latest = unknown_bridge_stage
    for main_stage, delayed_bridge_stage in expected_later_stages:
        latest = repository.update_item(item_id, stage=main_stage)
        delayed_update = repository.update_item(item_id, stage=delayed_bridge_stage)
        assert delayed_update["stage"] == main_stage
        latest = delayed_update

    timings = latest["result"]["stage_timings"]
    assert timings["preflight"]["attempts"] == 1
    assert timings["extracting"]["attempts"] == 1
    assert timings["saving"]["attempts"] == 1
    assert timings["api_payment"]["attempts"] == 1
    assert timings["plus_recheck"]["attempts"] == 1
    assert timings["subscription_cancel"]["attempts"] == 1
    assert timings["codex_followup"]["attempts"] == 1


def test_clear_kakao_failed_results_retains_any_row_with_a_generated_link(client):
    repository = WorkbenchesRepository()
    run_id = "run_kakao_clear_mixed"
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id=run_id,
            task_id="task_kakao_clear_mixed",
            module_key="kakao",
            entry_mode="existing_accounts",
            status="partially_succeeded",
            stage="completed",
            total=2,
            success_count=1,
            error_count=1,
        )
        succeeded = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            email="clear-success@example.com",
            status="succeeded",
            stage="completed",
        )
        failed = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=2,
            email="clear-failed@example.com",
            status="failed",
            stage="completed",
        )
        session.add(run)
        session.add(succeeded)
        session.add(failed)
        session.commit()
        session.refresh(succeeded)
        session.refresh(failed)
        succeeded_id = int(succeeded.id or 0)
        failed_id = int(failed.id or 0)

    repository.save_link(
        module_key="kakao",
        run_id=run_id,
        run_item_id=succeeded_id,
        account_id=None,
        url="https://pay.example/success",
        details={},
    )
    repository.save_link(
        module_key="kakao",
        run_id=run_id,
        run_item_id=failed_id,
        account_id=None,
        url="https://pay.example/failed",
        details={},
    )

    response = client.post("/api/workbenches/kakao/results/clear-failed")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "deleted_items": 0,
        "deleted_runs": 0,
        "retained_items": 1,
    }
    with Session(engine) as session:
        stored_run = session.get(WorkbenchRunModel, run_id)
        assert stored_run is not None
        assert stored_run.status == "partially_succeeded"
        assert stored_run.total == 2
        assert stored_run.success_count == 1
        assert stored_run.error_count == 1
        remaining_items = session.exec(
            select(WorkbenchRunItemModel).where(WorkbenchRunItemModel.run_id == run_id)
        ).all()
        assert {item.id for item in remaining_items} == {succeeded_id, failed_id}
        remaining_links = session.exec(
            select(ExtractedLinkModel).where(ExtractedLinkModel.run_id == run_id)
        ).all()
        assert {link.run_item_id for link in remaining_links} == {succeeded_id, failed_id}
        assert {link.url for link in remaining_links} == {
            "https://pay.example/success",
            "https://pay.example/failed",
        }


def test_clear_kakao_failed_results_removes_an_empty_failed_run(client):
    account = _save_chatgpt_account("clear-only-failed@example.com")
    _record_workbench_attempt(account, module_key="kakao", suffix="clear-only-failed")
    run_id = "run_kakao_inventory_clear-only-failed"

    response = client.post("/api/workbenches/kakao/results/clear-failed")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "deleted_items": 1,
        "deleted_runs": 1,
        "retained_items": 0,
    }
    with Session(engine) as session:
        assert session.get(WorkbenchRunModel, run_id) is None
        remaining = session.exec(
            select(WorkbenchRunItemModel).where(WorkbenchRunItemModel.run_id == run_id)
        ).all()
        assert remaining == []
        overview = session.get(AccountOverviewModel, int(account["id"]))
        assert overview is not None
        failure = overview.get_summary()["link_workbench_failures"]["kakao"]
        assert failure["failed"] is True
        assert failure["error_code"] == "test_failure"
        assert overview.get_summary()["workbench_log_task_ids"] == [
            "task_kakao_inventory_clear-only-failed"
        ]
    selectable = WorkbenchesRepository().list_never_run_workbench_accounts(
        "kakao",
        scan_limit=200,
        limit=100,
    )
    returned = {int(item["account_id"]): item for item in selectable}
    assert int(account["id"]) in returned
    assert returned[int(account["id"])]["inventory_source"] == "not_run"


def test_cleared_kakao_failure_keeps_persistent_account_logs():
    account = _save_chatgpt_account("persistent-kakao-log@example.com")
    item_id = _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="persistent-log",
        error_message="payment precheck failed",
    )
    with Session(engine) as session:
        event = TaskEventModel(
            task_id="task_kakao_inventory_persistent-log",
            type="log",
            level="error",
            message="persistent Kakao failure detail",
        )
        event.set_detail(
            {
                "run_item_id": item_id,
                "account_id": int(account["id"]),
                "email": account["email"],
            }
        )
        session.add(event)
        session.commit()

    cleared = WorkbenchesRepository().clear_module_failed_results("kakao")
    assert cleared["deleted_items"] == 1

    activity = WorkbenchesService().get_account_activity(int(account["id"]))
    assert any(
        item["message"] == "persistent Kakao failure detail"
        for item in activity["items"]
    )


def test_account_activity_appends_runs_with_the_same_email():
    account = _save_chatgpt_account("same-email-history@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="account-run",
    )
    with Session(engine) as session:
        manual_run = WorkbenchRunModel(
            id="run_kakao_same_email_manual",
            task_id="task_kakao_same_email_manual",
            module_key="kakao",
            entry_mode="manual_token",
            status="failed",
            stage="completed",
            total=1,
            error_count=1,
        )
        manual_item = WorkbenchRunItemModel(
            run_id=manual_run.id,
            sequence=1,
            account_id=None,
            email=account["email"],
            status="failed",
            stage="completed",
        )
        session.add(manual_run)
        session.add(manual_item)
        session.commit()
        session.refresh(manual_item)
        event = TaskEventModel(
            task_id=manual_run.task_id,
            type="log",
            level="error",
            message="same email manual retry detail",
        )
        event.set_detail(
            {
                "run_item_id": int(manual_item.id or 0),
                "subtask_label": account["email"],
            }
        )
        session.add(event)
        session.commit()

    activity = WorkbenchesService().get_account_activity(int(account["id"]))
    assert any(
        item["message"] == "same email manual retry detail"
        for item in activity["items"]
    )
def test_manifest_profile_and_credential_parse_api(client):
    response = client.get("/api/workbenches")
    assert response.status_code == 200
    assert [item["key"] for item in response.json()["items"]] == [
        "register",
        "pix",
        "upi",
        "kakao",
        "gopay",
        "ideal",
        "paypal",
        "gcash",
    ]

    saved = client.put(
        "/api/workbenches/upi/profile",
        json={
            "config": {
                "upi_checkout_proxy_pool": "in-one\nin-two",
                "upi_provider_proxy_pool": "in-one\nin-two",
                "upi_promotion_proxy_pool": "middle-one",
            },
            "expected_revision": 0,
        },
    )
    assert saved.status_code == 200
    profile = saved.json()["profile"]
    assert profile["revision"] == 1
    stored_channel = profile["config"]["upi_inout_proxy_pool"].splitlines()
    assert [line.rsplit("://", 1)[-1] for line in stored_channel] == ["in-one", "in-two"]
    assert "upi_checkout_proxy_pool" not in profile["config"]

    conflict = client.put(
        "/api/workbenches/upi/profile",
        json={"config": {}, "expected_revision": 0},
    )
    assert conflict.status_code == 409

    parsed = client.post(
        "/api/workbenches/credentials/parse",
        json={"value": json.dumps({"accessToken": _token()})},
    )
    assert parsed.status_code == 200
    body = parsed.json()
    assert body["total"] == 1
    assert body["items"][0]["email"] == "worker@example.com"
    assert "signature" not in body["items"][0]["token_preview"]

    payment_api = client.get("/api/workbenches/ideal/payment-api")
    assert payment_api.status_code == 200
    assert payment_api.json()["enabled"] is False
    assert payment_api.json()["configured"] is False
    assert payment_api.json()["capabilities"] == {
        "submit": False,
        "status": False,
        "callback": False,
    }


def test_foarge_pool_migrates_legacy_credential_and_never_returns_plaintext(client):
    secret = "PBK-LEGACY-FOARGE-SECRET"
    saved = client.put(
        "/api/workbenches/upi/profile",
        json={
            "config": {
                "api_payment": {
                    "enabled": True,
                    "credential": secret,
                    "auth_mode": "pbk",
                    "base_url": "https://foarge.com/api/publisher/v1",
                }
            },
            "expected_revision": 0,
        },
    )

    assert saved.status_code == 200
    assert secret not in saved.text
    pool = client.get("/api/workbenches/upi/foarge-credentials")
    assert pool.status_code == 200
    payload = pool.json()
    assert payload["total"] == 1
    assert payload["available"] == 1
    assert payload["items"][0]["auth_mode"] == "pbk"
    assert payload["items"][0]["masked"].startswith("PBK-L")
    assert secret not in pool.text
    assert "credential" not in payload["items"][0]

    profile = client.get("/api/workbenches/upi/profile")
    assert profile.status_code == 200
    assert secret not in profile.text
    assert "credential" not in profile.json()["profile"]["config"]["api_payment"]


def test_foarge_pool_deduplicates_resets_and_soft_deletes_credentials(client):
    saved = client.put(
        "/api/workbenches/upi/profile",
        json={"config": {"api_payment": {"enabled": False}}, "expected_revision": 0},
    )
    assert saved.status_code == 200

    added = client.post(
        "/api/workbenches/upi/foarge-credentials",
        json={
            "credentials": ["PBK-FIRST-SECRET", "PBK-FIRST-SECRET", "PBK-SECOND-SECRET"],
            "auth_mode": "pbk",
        },
    )
    assert added.status_code == 200
    pool = added.json()
    assert pool["total"] == 2
    first_id = pool["items"][0]["id"]
    second_id = pool["items"][1]["id"]

    repository = WorkbenchesRepository()
    repository.mark_foarge_credential(first_id, "cooldown", error="capacity exhausted")
    cooling = client.get("/api/workbenches/upi/foarge-credentials").json()
    assert cooling["cooldown"] == 1
    assert next(item for item in cooling["items"] if item["id"] == first_id)["last_error"] == "capacity exhausted"

    reset = client.post(f"/api/workbenches/upi/foarge-credentials/{first_id}/reset")
    assert reset.status_code == 200
    restored = next(item for item in reset.json()["items"] if item["id"] == first_id)
    assert restored["status"] == "ready"
    assert restored["failure_count"] == 0

    removed = client.delete(f"/api/workbenches/upi/foarge-credentials/{second_id}")
    assert removed.status_code == 200
    assert removed.json()["total"] == 1
    assert removed.json()["items"][0]["id"] == first_id


def test_foarge_pool_internal_records_are_bridge_json_serializable(client):
    secret = "PBK-BRIDGE-SERIALIZATION-SECRET"
    saved = client.put(
        "/api/workbenches/upi/profile",
        json={
            "config": {
                "api_payment": {
                    "enabled": True,
                    "credential": secret,
                    "auth_mode": "pbk",
                }
            },
            "expected_revision": 0,
        },
    )
    assert saved.status_code == 200

    profile_id = int(saved.json()["profile"]["id"])
    repository = WorkbenchesRepository()
    pool = repository.list_foarge_credentials(profile_id, include_secret=True)
    credential_id = pool["items"][0]["id"]
    repository.mark_foarge_credential(
        credential_id,
        "cooldown",
        error="capacity exhausted",
    )
    pool = repository.list_foarge_credentials(
        profile_id,
        include_secret=True,
        usable_only=True,
    )

    request = {"config": {"api_payment": {"credentials": pool["items"]}}}
    json.dumps(request, ensure_ascii=False)

    record = pool["items"][0]
    assert record["credential"] == secret
    for field in (
        "retry_after",
        "last_checked_at",
        "last_used_at",
        "created_at",
        "updated_at",
    ):
        assert record[field] is None or isinstance(record[field], str)
    assert record["retry_after"].endswith("Z")
    assert record["created_at"].endswith("Z")


def test_new_upi_run_uses_pool_metadata_without_persisting_foarge_plaintext():
    service = WorkbenchesService()
    secret = "PBK-RUN-SNAPSHOT-SECRET"
    saved = service.save_profile(
        "upi",
        {
            "api_payment": {
                "enabled": True,
                "credential": secret,
                "auth_mode": "pbk",
            }
        },
        expected_revision=0,
    )
    created = service.create_run(
        "upi",
        {
            "entry_mode": "manual_token",
            "profile_id": saved["profile"]["id"],
            "credential_text": _token("pool-run@example.com"),
        },
    )

    stored = service.repository.get_run(created["run"]["id"], include_secret=True)
    payment = stored["config_snapshot"]["api_payment"]
    assert payment["credential_pool_enabled"] is True
    assert payment["credential_pool_count"] == 1
    assert "credential" not in payment
    assert "credentials" not in payment
    assert secret not in repr(stored)


def test_create_manual_run_is_idempotent_and_cancel_pending():
    service = WorkbenchesService()
    request = {
        "entry_mode": "manual_token",
        "credential_text": _token(),
        "client_request_id": "manual-once",
        "concurrency": 3,
    }
    created = service.create_run("upi", request)
    assert created["ok"] is True
    assert created["idempotent"] is False
    assert created["run"]["total"] == 1
    assert created["run"]["concurrency"] == 1

    again = service.create_run("upi", request)
    assert again["idempotent"] is True
    assert again["run"]["id"] == created["run"]["id"]

    detail = service.get_run(created["run"]["id"])
    assert detail is not None
    assert detail["items"][0]["credential"]["fingerprint"]
    assert "access_token" not in detail["items"][0]["credential"]

    cancelled = service.cancel_run(created["run"]["id"])
    assert cancelled is not None
    assert cancelled["task"]["status"] == "cancelled"
    assert cancelled["run"]["status"] == "cancelled"


def test_prepared_paypal_run_preserves_thirty_concurrency():
    service = WorkbenchesService()
    prepared = [
        {
            "email": f"paypal-concurrency-{index}@example.com",
            "credential": {"access_token": _token(f"paypal-concurrency-{index}@example.com")},
        }
        for index in range(30)
    ]

    created = service._create_prepared_run(
        module_key="paypal",
        entry_mode="manual_token",
        profile=None,
        config_snapshot={},
        prepared=prepared,
        concurrency=30,
        client_request_id=None,
    )

    assert created["run"]["total"] == 30
    assert created["run"]["concurrency"] == 30
    with Session(engine) as session:
        task = session.get(TaskModel, created["task"]["id"])
        assert task is not None
        assert task.get_payload()["concurrency"] == 30


def test_cancel_run_reconciles_an_already_failed_task():
    service = WorkbenchesService()
    created = service.create_run(
        "kakao",
        {
            "entry_mode": "manual_token",
            "credential_text": _token("failed-before-stop@example.com"),
        },
    )
    run_id = created["run"]["id"]
    task_id = created["task"]["id"]
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        task.status = "failed"
        task.error = "Kakao startup validation failed"
        session.add(task)
        session.commit()

    cancelled = service.cancel_run(run_id)

    assert cancelled is not None
    assert cancelled["task"]["status"] == "failed"
    assert cancelled["run"]["status"] == "failed"
    detail = service.get_run(run_id)
    assert detail is not None
    assert detail["items"][0]["status"] == "failed"
    assert detail["items"][0]["error_code"] == "task_failed"


def test_get_run_reconciles_queued_items_after_run_was_already_marked_failed():
    service = WorkbenchesService()
    created = service.create_run(
        "kakao",
        {
            "entry_mode": "manual_token",
            "credential_text": _token("failed-before-detail@example.com"),
        },
    )
    run_id = created["run"]["id"]
    task_id = created["task"]["id"]
    service.repository.update_run(
        run_id,
        status="failed",
        stage="completed",
        error_count=1,
        finished_at=datetime.now(timezone.utc),
    )
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        task.status = "failed"
        task.error = "startup validation failed"
        session.add(task)
        session.commit()

    detail = service.get_run(run_id)

    assert detail is not None
    assert detail["run"]["status"] == "failed"
    assert detail["items"][0]["status"] == "failed"
    assert detail["items"][0]["error_code"] == "task_failed"
    assert detail["items"][0]["error_message"] == "startup validation failed"


def test_cancel_running_kakao_run_only_stops_future_items():
    service = WorkbenchesService()
    created = service.create_run(
        "kakao",
        {
            "entry_mode": "manual_token",
            "credential_text": "\n".join(
                [
                    _token("kakao-running@example.com"),
                    _token("kakao-pending@example.com"),
                ]
            ),
            "concurrency": 1,
        },
    )
    run_id = created["run"]["id"]
    task_id = created["task"]["id"]
    items = service.repository.list_items(run_id, include_secret=True)
    service.repository.update_run(run_id, status="running", stage="running")
    service.repository.update_item(
        int(items[0]["id"]),
        status="running",
        stage="extracting",
    )
    with Session(engine) as session:
        task = session.get(TaskModel, task_id)
        assert task is not None
        task.status = "running"
        session.add(task)
        session.commit()

    stopped = service.cancel_run(run_id)

    assert stopped is not None
    assert stopped["ok"] is True
    assert stopped["stop_mode"] == "drain_running_items"
    assert stopped["task"]["status"] == "running"
    assert stopped["run"]["status"] == "cancel_requested"
    persisted = service.repository.list_items(run_id, include_secret=True)
    assert persisted[0]["status"] == "running"
    assert persisted[1]["status"] == "queued"
    with Session(engine) as session:
        events = session.exec(
            select(TaskEventModel).where(TaskEventModel.task_id == task_id)
        ).all()
    assert any(
        event.get_detail().get("stop_mode") == "drain_running_items"
        for event in events
    )


def test_retry_failed_creates_a_new_run():
    service = WorkbenchesService()
    created = service.create_run(
        "pix",
        {
            "entry_mode": "manual_token",
            "credential_text": _token("retry@example.com"),
        },
    )
    run_id = created["run"]["id"]
    secret_items = service.repository.list_items(run_id, include_secret=True)
    item_id = int(secret_items[0]["id"])
    service.repository.update_item(
        item_id,
        status="failed",
        stage="extracting",
        error_code="test_error",
        error_message="failed",
    )
    with Session(engine) as session:
        source_run = session.get(WorkbenchRunModel, run_id)
        source_run.set_config_snapshot(
            {
                "upi_inout_proxy_pool": "proxy.example.test:10000",
                "foarge_credential": "PBK-RETRY-SECRET",
            }
        )
        session.add(source_run)
        session.commit()
    service.repository.summarize_run(run_id)
    results = service.list_results(run_id)
    assert results is not None
    assert results["total"] == 1
    assert results["items"][0]["status"] == "failed"
    assert results["items"][0]["entry_mode"] == "manual_token"

    retried = service.retry_failed(run_id)
    assert retried is not None
    assert retried["source_run_id"] == run_id
    assert retried["run"]["id"] != run_id
    assert retried["run"]["total"] == 1

    retry_secret = WorkbenchesRepository().list_items(
        retried["run"]["id"], include_secret=True
    )
    assert retry_secret[0]["credential"]["access_token"] == _token("retry@example.com")
    retry_run = WorkbenchesRepository().get_run(
        retried["run"]["id"], include_secret=True
    )
    assert retry_run["config_snapshot"]["upi_inout_proxy_pool"] == "proxy.example.test:10000"
    assert retry_run["config_snapshot"]["foarge_credential"] == "PBK-RETRY-SECRET"
    public_retry_run = WorkbenchesRepository().get_run(retried["run"]["id"])
    assert "upi_inout_proxy_pool" not in public_retry_run["config_snapshot"]
    assert "foarge_credential" not in public_retry_run["config_snapshot"]


def test_retry_failed_paypal_run_uses_current_profile_instead_of_old_country():
    service = WorkbenchesService()
    saved = service.save_profile(
        "paypal",
        {
            "paypal_main_proxy_pool": "http://us-current.example:10000",
            "paypal_promotion_proxy_pool": "http://tr-current.example:10000",
            "paypal_billing_country": "US",
            "paypal_payment_locale": "en",
            "paypal_max_attempts": 3,
            "paypal_extraction_mode": "global_rotation",
        },
        expected_revision=0,
    )
    source_run_id = "run_paypal_legacy_retry"
    with Session(engine) as session:
        source_run = WorkbenchRunModel(
            id=source_run_id,
            task_id=source_run_id,
            module_key="paypal",
            entry_mode="manual_token",
            profile_id=saved["profile"]["id"],
            status="failed",
            stage="completed",
            total=1,
            error_count=1,
        )
        source_run.set_config_snapshot(
            {
                "paypal_main_proxy_pool": "http://gb-old.example:10000",
                "paypal_promotion_proxy_pool": "http://jp-old.example:10000",
                "paypal_billing_country": "GB",
                "paypal_flow_build": PAYPAL_GLOBAL_FLOW_BUILD,
            }
        )
        source_item = WorkbenchRunItemModel(
            run_id=source_run_id,
            sequence=1,
            email="legacy-paypal@example.com",
            status="failed",
            stage="extracting",
            error_code="paypal_extract_failed",
            error_message="Proxy CONNECT aborted",
        )
        source_item.set_credential(
            {"access_token": _token("legacy-paypal@example.com")}
        )
        session.add(source_run)
        session.flush()
        session.add(source_item)
        session.commit()
        session.refresh(source_item)
        source_item_id = int(source_item.id or 0)

    retried = service.retry_failed(source_run_id)

    assert retried is not None
    assert retried["source_run_id"] == source_run_id
    retry_run = service.repository.get_run(
        retried["run"]["id"], include_secret=True
    )
    assert retry_run is not None
    assert retry_run["profile_id"] == saved["profile"]["id"]
    assert retry_run["config_snapshot"]["paypal_main_proxy_pool"] == (
        "http://us-current.example:10000"
    )
    assert retry_run["config_snapshot"]["paypal_promotion_proxy_pool"] == (
        "http://tr-current.example:10000"
    )
    assert retry_run["config_snapshot"]["paypal_billing_country"] == "US"
    assert "paypal_promotion_country" not in retry_run["config_snapshot"]
    assert retry_run["config_snapshot"]["paypal_max_attempts"] == 3
    assert retry_run["config_snapshot"]["paypal_extraction_mode"] == "global_rotation"
    assert retry_run["config_snapshot"]["paypal_flow_build"] == PAYPAL_GLOBAL_FLOW_BUILD
    retry_items = service.repository.list_items(
        retried["run"]["id"], include_secret=True
    )
    assert retry_items[0]["credential"]["access_token"] == _token(
        "legacy-paypal@example.com"
    )
    assert retry_items[0]["attempt_no"] == 2
    assert retry_items[0]["retry_of_item_id"] == source_item_id
    source_run = service.repository.get_run(source_run_id, include_secret=True)
    assert source_run is not None
    assert source_run["config_snapshot"]["paypal_billing_country"] == "GB"


def test_retry_single_upi_item_creates_a_new_run():
    service = WorkbenchesService()
    created = service.create_run(
        "upi",
        {
            "entry_mode": "manual_token",
            "credential_text": _token("retry-one@example.com"),
        },
    )
    source_run_id = created["run"]["id"]
    item = service.repository.list_items(source_run_id, include_secret=True)[0]
    service.repository.update_item(
        int(item["id"]),
        status="interrupted",
        stage="completed",
        error_code="service_restart",
        error_message="restart",
    )

    retried = service.retry_upi_item(int(item["id"]))

    assert retried["source_run_id"] == source_run_id
    assert retried["source_item_id"] == int(item["id"])
    assert retried["run"]["id"] != source_run_id
    retry_items = service.repository.list_items(retried["run"]["id"], include_secret=True)
    assert len(retry_items) == 1
    assert retry_items[0]["credential"]["access_token"] == _token("retry-one@example.com")


def test_retry_single_kakao_item_creates_a_new_run_when_safe(client):
    service = WorkbenchesService()
    created = service.create_run(
        "kakao",
        {
            "entry_mode": "manual_token",
            "credential_text": _token("retry-one-kakao@example.com"),
        },
    )
    source_run_id = created["run"]["id"]
    item = service.repository.list_items(source_run_id, include_secret=True)[0]
    service.repository.update_item(
        int(item["id"]),
        status="interrupted",
        stage="completed",
        error_code="service_restart",
        error_message="restart",
        result={"failed_stage": "extracting"},
    )

    response = client.post(f"/api/workbenches/kakao/items/{int(item['id'])}/retry")

    assert response.status_code == 202
    retried = response.json()
    assert retried["source_run_id"] == source_run_id
    assert retried["source_item_id"] == int(item["id"])
    assert retried["run"]["id"] != source_run_id
    retry_items = service.repository.list_items(retried["run"]["id"], include_secret=True)
    assert len(retry_items) == 1
    assert retry_items[0]["credential"]["access_token"] == _token("retry-one-kakao@example.com")


def test_retry_single_kakao_item_rejects_generated_link():
    account = _save_chatgpt_account("retry-held-kakao@example.com")
    item_id = _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="retry-held-link",
        result={"link": "https://pay.example/kakao-held-retry"},
    )

    with pytest.raises(ValueError, match="generated link or payment side effect"):
        WorkbenchesService().retry_kakao_item(item_id)


def test_retry_single_kakao_item_rejects_banned_account():
    account = _save_chatgpt_account("retry-account-banned-401@example.com")
    item_id = _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="retry-account-banned-401",
        error_message="ChatGPT /me failed 401: token_invalidated",
    )

    with pytest.raises(ValueError, match="account_banned_401"):
        WorkbenchesService().retry_kakao_item(item_id)


def test_kakao_account_blocked_returns_to_inventory():
    account = _save_chatgpt_account("retry-account-blocked@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="retry-account-blocked",
        error_message="approve failed: states=blocked,blocked",
    )

    repository = WorkbenchesRepository()
    pool_state = repository.get_kakao_account_pool_state(account["id"])
    candidates = repository.list_never_run_workbench_accounts(
        "kakao",
        scan_limit=200,
        limit=100,
    )

    assert pool_state["status"] == "available"
    assert pool_state["selectable"] is True
    assert account["id"] in {item["account_id"] for item in candidates}


def test_legacy_kakao_account_blocked_marker_returns_to_inventory():
    from core.account_graph import patch_account_graph

    account = _save_chatgpt_account("legacy-account-blocked@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="legacy-account-blocked",
        error_message="approve failed: states=blocked,blocked",
    )
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            lifecycle_status="invalid",
            summary_updates={
                "valid": False,
                "kakao_blocked": True,
                "kakao_eligible": False,
                "link_workbench_retry_blocked": True,
                "link_workbench_block_code": "account_blocked",
            },
        )
        session.commit()

    repository = WorkbenchesRepository()
    pool_state = repository.get_kakao_account_pool_state(account["id"])
    candidates = repository.list_never_run_workbench_accounts(
        "kakao",
        scan_limit=200,
        limit=100,
    )

    assert pool_state["status"] == "available"
    assert pool_state["selectable"] is True
    assert account["id"] in {item["account_id"] for item in candidates}


def test_reconcile_upi_item_refreshes_foarge_and_confirms_plus(monkeypatch):
    service = WorkbenchesService()
    account = _save_chatgpt_account("reconcile@example.com")
    run = WorkbenchRunModel(
        id="run_upi_reconcile",
        task_id="task_upi_reconcile",
        module_key="upi",
        entry_mode="existing_accounts",
        status="interrupted",
        stage="completed",
        total=1,
    )
    run.set_config_snapshot(
        {
            "upi_inout_proxy_pool": "http://proxy.example:8080",
            "api_payment": {
                "enabled": True,
                "credential": "foarge-secret",
                "base_url": "https://foarge.example/api",
            },
            "codex_followup": {"enabled": True},
        }
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        account_id=account["id"],
        email=account["email"],
        status="interrupted",
        stage="completed",
        error_code="service_restart",
        error_message="restart",
    )
    item.set_credential({"access_token": _token(account["email"])})
    item.set_result(
        {
            "account_id": account["id"],
            "payment_task_id": "foarge-task-1",
            "upi_state": {"current_stage": "api_payment", "history": []},
        }
    )
    service.repository.create_run(run, [item])
    stored_item = service.repository.list_items(run.id, include_secret=True)[0]
    calls = []

    def fake_bridge(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "upi.payment_status":
            return {
                "payment": {
                    "job_id": "foarge-task-1",
                    "provider": "foarge",
                    "status": "paid",
                    "remote_status": "completed",
                }
            }
        if operation == "upi.subscription":
            return {
                "subscription": {
                    "status": "plus",
                    "source": "test",
                    "active": True,
                    "route": "channel",
                }
            }
        raise AssertionError(operation)

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr("application.workbench_pipeline._resolve_local_proxy", lambda _config: "")
    monkeypatch.setattr(
        "application.workbench_pipeline._schedule_codex_oauth_followup",
        lambda *_args, **_kwargs: {"queued": True, "task_id": "codex-task-1"},
    )

    reconciled = service.reconcile_upi_item(int(stored_item["id"]))

    assert reconciled["ok"] is True
    assert reconciled["payment"]["remote_status"] == "completed"
    assert reconciled["subscription"]["plan"] == "plus"
    updated = service.repository.list_items(run.id, include_secret=True)[0]
    assert updated["status"] == "succeeded"
    assert updated["result"]["upi_state"]["terminal"] == "plus_confirmed"
    assert updated["result"]["codex_followup"]["task_id"] == "codex-task-1"
    assert [call[0] for call in calls] == ["upi.payment_status", "upi.subscription"]


def test_manual_run_honors_selected_fingerprints():
    service = WorkbenchesService()
    first = _token("first@example.com")
    second = _token("second@example.com")
    parsed = service.parse_credentials(first + "\n" + second)["items"]
    created = service.create_run(
        "pix",
        {
            "entry_mode": "manual_token",
            "credential_text": first + "\n" + second,
            "inputs": [{"fingerprint": parsed[1]["fingerprint"]}],
        },
    )
    secret_items = service.repository.list_items(created["run"]["id"], include_secret=True)
    assert len(secret_items) == 1
    assert secret_items[0]["email"] == "second@example.com"


def test_upi_test_services_map_requests_to_the_isolated_bridge(monkeypatch):
    service = WorkbenchesService()
    calls = []

    def fake_bridge(operation, *, run_item_id, input_data, config, timeout, **_kwargs):
        calls.append(
            {
                "operation": operation,
                "run_item_id": run_item_id,
                "input": input_data,
                "config": config,
                "timeout": timeout,
            }
        )
        if operation == "upi.proxy_test":
            return {"ok": True, "total": 1, "success_count": 1, "results": []}
        return {"ok": True, "provider": "foarge", "capacity": {"available": 3}}

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7899",
    )

    proxy = service.test_proxy_pool(
        {
            "proxy_pool": "socks5h://user:pass@india.example:1080",
            "local_proxy": "http://127.0.0.1:7890",
            "sample_size": 99,
        }
    )
    registration_proxy = service.test_proxy_pool(
        {
            "proxy_pool": "http://user:pass@register.example:8080",
            "kind": "registration",
            "sample_size": 2,
        }
    )
    promotion_proxy = service.test_proxy_pool(
        {
            "proxy_pool": "socks5h://user:pass@promotion.example:1080",
            "kind": "promotion",
            "sample_size": 2,
        }
    )
    kakao_proxy = service.test_proxy_pool(
        {
            "proxy_pool": "http://user:pass@kr.example:8080",
            "kind": "kakao",
            "sample_size": 2,
        }
    )
    foarge = service.test_foarge({"credential": "publisher-token"})

    assert proxy["success_count"] == 1
    assert registration_proxy["success_count"] == 1
    assert promotion_proxy["success_count"] == 1
    assert kakao_proxy["success_count"] == 1
    assert foarge["provider"] == "foarge"
    assert calls[0]["operation"] == "upi.proxy_test"
    assert calls[0]["run_item_id"] == 0
    assert calls[0]["input"]["sample_size"] == 10
    assert calls[0]["config"]["local_proxy"] == "http://127.0.0.1:7890"
    assert calls[1]["operation"] == "upi.proxy_test"
    assert calls[1]["input"]["kind"] == "registration"
    assert calls[1]["input"]["local_proxy"] == "http://127.0.0.1:7899"
    assert calls[2]["operation"] == "upi.proxy_test"
    assert calls[2]["input"]["kind"] == "promotion"
    assert calls[2]["input"]["local_proxy"] == "http://127.0.0.1:7899"
    assert calls[3]["operation"] == "upi.proxy_test"
    assert calls[3]["input"]["kind"] == "kakao"
    assert calls[3]["input"]["local_proxy"] == "http://127.0.0.1:7899"
    assert calls[4]["operation"] == "upi.foarge_test"
    assert calls[4]["input"]["credential"] == "publisher-token"
    assert calls[4]["input"]["local_proxy"] == "http://127.0.0.1:7899"
    assert calls[4]["config"]["local_proxy"] == "http://127.0.0.1:7899"


def test_upi_test_services_reject_empty_required_values():
    service = WorkbenchesService()
    try:
        service.test_proxy_pool({"proxy_pool": ""})
    except ValueError as exc:
        assert "代理池" in str(exc)
    else:
        raise AssertionError("empty UPI proxy pool was accepted")
    try:
        service.test_foarge({"credential": ""})
    except ValueError as exc:
        assert "凭证" in str(exc)
    else:
        raise AssertionError("empty Foarge credential was accepted")


def test_profile_migrates_legacy_sms_followup_to_canonical_codex_followup():
    service = WorkbenchesService()
    saved = service.save_profile(
        "upi",
        {
            "upi_inout_proxy_pool": "in.example:1080",
            "upi_promotion_proxy_pool": "mid.example:1080",
            "sms_followup": {
                "enabled": True,
                "phone_lines": "legacy-value",
                "browser_mode": "bitbrowser_hidden",
                "concurrency": 99,
            },
        },
        expected_revision=0,
    )
    config = saved["profile"]["config"]
    assert "sms_followup" not in config
    assert config["codex_followup"] == {
        "enabled": True,
        "browser_mode": "bitbrowser_hidden",
        "concurrency": 20,
    }


def test_account_list_exposes_and_filters_latest_upi_workflow():
    service = WorkbenchesService()
    with Session(engine) as session:
        completed = AccountModel(
            platform="chatgpt",
            email="completed@example.com",
            password="pw",
        )
        untouched = AccountModel(
            platform="chatgpt",
            email="untouched@example.com",
            password="pw",
        )
        uncertain = AccountModel(
            platform="chatgpt",
            email="uncertain@example.com",
            password="pw",
        )
        session.add(completed)
        session.add(untouched)
        session.add(uncertain)
        session.commit()
        session.refresh(completed)
        run = WorkbenchRunModel(
            id="run_upi_latest",
            task_id="task_upi_latest",
            module_key="upi",
            entry_mode="existing_accounts",
            status="succeeded",
            stage="completed",
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            account_id=int(completed.id or 0),
            email=completed.email,
            status="succeeded",
            stage="completed",
        )
        item.set_result(
            {
                "postflight_plan": "plus",
                "upi_state": {
                    "terminal": "plus_confirmed",
                    "current_stage": "terminal_plus_confirmed",
                    "history": [
                        {"stage": "terminal_plus_confirmed", "message": "AT Plus 强复验通过"}
                    ],
                },
            }
        )
        session.add(run)
        session.add(item)
        uncertain_item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=2,
            account_id=int(uncertain.id or 0),
            email=uncertain.email,
            status="failed",
            stage="completed",
            error_code="api_payment_callback_missing",
            error_message="Foarge 支付缺少终态回调",
        )
        uncertain_item.set_result(
            {
                "upi_state": {
                    "terminal": "unknown",
                    "current_stage": "bridge_uncertain",
                }
            }
        )
        session.add(uncertain_item)
        session.commit()

    listed = service.list_accounts(page=1, page_size=50)
    by_email = {entry["email"]: entry for entry in listed["items"]}
    assert by_email["completed@example.com"]["latest_workflow"]["status"] == "completed"
    assert by_email["completed@example.com"]["latest_workflow"]["message"] == "AT Plus 强复验通过"
    assert by_email["untouched@example.com"]["latest_workflow"]["status"] == "not_run"
    assert by_email["uncertain@example.com"]["latest_workflow"] == {
        "status": "uncertain",
        "label": "状态待确认",
        "message": "Foarge 支付缺少终态回调",
        "updated_at": by_email["uncertain@example.com"]["latest_workflow"]["updated_at"],
        "run_id": "run_upi_latest",
        "banned": False,
        "ban_reason": "",
    }

    filtered = service.list_accounts(workflow_status="completed", page=1, page_size=50)
    assert filtered["total"] == 1
    assert [entry["email"] for entry in filtered["items"]] == ["completed@example.com"]


def test_account_api_accepts_workflow_status_query(client):
    response = client.get("/api/workbenches/accounts?workflow_status=not_run")
    assert response.status_code == 200
    assert response.json()["total"] == 0


def test_account_api_rejects_unknown_workflow_status(client):
    response = client.get("/api/workbenches/accounts?workflow_status=failed")
    assert response.status_code == 400
    assert "failed" in response.json()["detail"]


def test_account_list_exposes_and_filters_codex_followup():
    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        succeeded = AccountModel(platform="chatgpt", email="codex-ok@example.com", password="pw")
        failed = AccountModel(platform="chatgpt", email="codex-failed@example.com", password="pw")
        untouched = AccountModel(platform="chatgpt", email="codex-new@example.com", password="pw")
        session.add(succeeded)
        session.add(failed)
        session.add(untouched)
        session.commit()
        session.refresh(succeeded)
        session.refresh(failed)
        patch_account_graph(
            session,
            succeeded,
            summary_updates={
                "codex_oauth": {
                    "status": "success",
                    "task_id": "task-ok",
                    "attempt_count": 2,
                    "finished_at": "2026-07-25T08:00:00Z",
                }
            },
        )
        patch_account_graph(
            session,
            failed,
            summary_updates={
                "codex_oauth": {
                    "status": "failed",
                    "task_id": "task-failed",
                    "error": "sms timeout",
                    "finished_at": "2026-07-25T08:01:00Z",
                }
            },
        )
        session.commit()

    listed = WorkbenchesService().list_accounts(codex_status="succeeded", page=1, page_size=50)

    assert listed["total"] == 1
    assert listed["summary"]["codex_succeeded"] == 1
    assert [item["email"] for item in listed["items"]] == ["codex-ok@example.com"]
    assert listed["items"][0]["latest_codex"]["status"] == "succeeded"
    assert listed["items"][0]["latest_codex"]["attempt_count"] == 2


def test_codex_status_api_returns_live_status_and_failure_reason(client):
    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        queued = AccountModel(platform="chatgpt", email="codex-queued@example.com", password="pw")
        failed = AccountModel(platform="chatgpt", email="codex-status-failed@example.com", password="pw")
        session.add(queued)
        session.add(failed)
        session.commit()
        session.refresh(queued)
        session.refresh(failed)
        patch_account_graph(
            session,
            queued,
            summary_updates={
                "codex_oauth": {
                    "status": "queued",
                    "task_id": "task-queued",
                    "queued_at": "2026-07-26T08:00:00Z",
                }
            },
        )
        patch_account_graph(
            session,
            failed,
            summary_updates={
                "codex_oauth": {
                    "status": "failed",
                    "task_id": "task-failed",
                    "error": "短信验证超时",
                    "finished_at": "2026-07-26T08:01:00Z",
                }
            },
        )
        session.commit()
        queued_id = int(queued.id or 0)
        failed_id = int(failed.id or 0)

    response = client.post(
        "/api/workbenches/accounts/codex-status",
        json={"ids": [queued_id, failed_id, 999999, queued_id]},
    )

    assert response.status_code == 200
    items = {item["account_id"]: item["latest_codex"] for item in response.json()["items"]}
    assert list(items) == [queued_id, failed_id]
    assert items[queued_id]["status"] == "queued"
    assert items[queued_id]["task_id"] == "task-queued"
    assert items[failed_id]["status"] == "failed"
    assert items[failed_id]["error"] == "短信验证超时"


def test_account_list_summary_tracks_current_plan_search_and_codex_filters():
    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        plus_success = AccountModel(
            platform="chatgpt",
            email="summary-target@example.com",
            password="pw",
            user_id="acct-summary-target",
        )
        free_failed = AccountModel(
            platform="chatgpt",
            email="summary-free@example.com",
            password="pw",
            user_id="acct-summary-free",
        )
        plus_failed = AccountModel(
            platform="chatgpt",
            email="summary-plus-failed@example.com",
            password="pw",
            user_id="acct-summary-plus-failed",
        )
        session.add(plus_success)
        session.add(free_failed)
        session.add(plus_failed)
        session.commit()
        for model, plan_state, plan_name, codex_status in (
            (plus_success, "subscribed", "Plus", "succeeded"),
            (free_failed, "free", "Free", "failed"),
            (plus_failed, "subscribed", "Plus", "failed"),
        ):
            session.refresh(model)
            credentials = {}
            if codex_status == "succeeded":
                credentials = {
                    "access_token": _token(model.email),
                    "id_token": _token(model.email),
                    "account_id": model.user_id,
                }
            patch_account_graph(
                session,
                model,
                credential_updates=credentials,
                summary_updates={
                    "valid": True,
                    "plan_state": plan_state,
                    "plan_name": plan_name,
                    "codex_oauth": {"status": codex_status},
                },
            )
        session.commit()

    listed = WorkbenchesService().list_accounts(
        search="summary-target",
        plan="plus",
        codex_status="succeeded",
        page=1,
        page_size=50,
    )

    assert listed["total"] == 1
    assert [item["email"] for item in listed["items"]] == ["summary-target@example.com"]
    assert listed["summary"]["total"] == 3
    assert listed["summary"]["matched"] == 1
    assert listed["summary"]["plus"] == 1
    assert listed["summary"]["free"] == 0
    assert listed["summary"]["valid"] == 1
    assert listed["summary"]["codex_succeeded"] == 1
    assert listed["summary"]["codex_failed"] == 0
    assert listed["summary"]["codex_exportable"] == 1
    assert listed["summary"]["codex_incomplete"] == 0


def test_account_api_rejects_unknown_codex_status(client):
    response = client.get("/api/workbenches/accounts?codex_status=made_up")

    assert response.status_code == 400
    assert "made_up" in response.json()["detail"]


def test_codex_export_only_contains_succeeded_accounts(client):
    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        succeeded = AccountModel(
            platform="chatgpt",
            email="export-ok@example.com",
            password="pw",
            user_id="acct-ok",
        )
        failed = AccountModel(
            platform="chatgpt",
            email="export-failed@example.com",
            password="pw",
            user_id="acct-failed",
        )
        session.add(succeeded)
        session.add(failed)
        session.commit()
        session.refresh(succeeded)
        session.refresh(failed)
        for model, status in ((succeeded, "success"), (failed, "failed")):
            patch_account_graph(
                session,
                model,
                primary_token=f"access-{model.id}",
                credential_updates={
                    "access_token": f"access-{model.id}",
                    "refresh_token": f"refresh-{model.id}",
                    "id_token": f"id-{model.id}",
                    "account_id": model.user_id,
                },
                summary_updates={"codex_oauth": {"status": status}},
            )
        session.commit()
        succeeded_id = int(succeeded.id or 0)
        failed_id = int(failed.id or 0)

    response = client.post(
        "/api/workbenches/accounts/codex-export",
        json={
            "format": "cpa",
            "ids": [succeeded_id, failed_id],
        },
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.namelist() == ["codex-export-ok@example.com.json"]
        payload = json.loads(archive.read(archive.namelist()[0]))
    assert payload["email"] == "export-ok@example.com"
    assert b"export-failed@example.com" not in response.content


def test_latest_workflow_maps_submitted_remote_expiry_to_link_expired():
    item = WorkbenchRunItemModel(
        run_id="run_expired",
        sequence=1,
        account_id=1,
        email="expired@example.com",
        status="failed",
        stage="completed",
        error_code="api_payment_expired",
    )
    item.set_result(
        {
            "remote_status": "expired",
            "upi_state": {
                "terminal": "failed",
                "current_stage": "terminal_failed",
            },
        }
    )
    workflow = _serialize_latest_upi_workflow(item)
    assert workflow["status"] == "link_expired"
    assert workflow["message"] == "已提交支付但链接过期"


def test_register_recent_successes_only_returns_successful_items_newest_first(client):
    with Session(engine) as session:
        older_run = WorkbenchRunModel(
            id="register-older",
            task_id="task-register-older",
            module_key="register",
            entry_mode="auto_register",
            status="succeeded",
            stage="completed",
        )
        newer_run = WorkbenchRunModel(
            id="register-newer",
            task_id="task-register-newer",
            module_key="register",
            entry_mode="auto_register",
            status="partially_succeeded",
            stage="completed",
        )
        session.add(older_run)
        session.add(newer_run)
        session.commit()
        older = WorkbenchRunItemModel(
            run_id=older_run.id,
            sequence=1,
            email="older-success@example.com",
            status="succeeded",
            stage="completed",
        )
        newer = WorkbenchRunItemModel(
            run_id=newer_run.id,
            sequence=1,
            email="newer-success@example.com",
            status="succeeded",
            stage="completed",
        )
        newer.set_result(
            {
                "registration": {
                    "proxy_used": "http://user:secret@example.test:10000",
                    "extra": {"storage_state": {"cookies": [{"value": "secret"}]}},
                }
            }
        )
        failed = WorkbenchRunItemModel(
            run_id=newer_run.id,
            sequence=2,
            email="failed-hidden@example.com",
            status="failed",
            stage="completed",
        )
        from datetime import datetime, timedelta, timezone
        older.finished_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        newer.finished_at = datetime.now(timezone.utc)
        failed.finished_at = datetime.now(timezone.utc) + timedelta(minutes=1)
        session.add(older)
        session.add(newer)
        session.add(failed)
        session.commit()

    response = client.get("/api/workbenches/register/recent-successes?limit=20")

    assert response.status_code == 200
    emails = [item["email"] for item in response.json()["items"]]
    assert emails[:2] == ["newer-success@example.com", "older-success@example.com"]
    assert "failed-hidden@example.com" not in emails
    assert "result" not in response.json()["items"][0]
    assert "credential" not in response.json()["items"][0]


def test_register_run_item_activity_persists_before_account_is_created(client):
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="register-live-activity",
            task_id="task-register-live-activity",
            module_key="register",
            entry_mode="auto_register",
            status="running",
            stage="registering",
            total=2,
        )
        selected = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            email="running-register@example.com",
            status="running",
            stage="registering",
        )
        other = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=2,
            email="other-register@example.com",
            status="pending",
            stage="preparing",
        )
        session.add(run)
        session.add(selected)
        session.add(other)
        session.commit()
        session.refresh(selected)
        session.refresh(other)

        selected_event = TaskEventModel(
            task_id=run.task_id,
            type="log",
            level="info",
            message="registration browser started",
        )
        selected_event.set_detail(
            {
                "run_item_id": int(selected.id or 0),
                "subtask_id": f"workbench_item_{int(selected.id or 0)}",
                "subtask_label": selected.email,
                "stage": "registering",
            }
        )
        other_event = TaskEventModel(
            task_id=run.task_id,
            type="log",
            level="info",
            message="other account event",
        )
        other_event.set_detail(
            {
                "run_item_id": int(other.id or 0),
                "subtask_id": f"workbench_item_{int(other.id or 0)}",
                "subtask_label": other.email,
            }
        )
        session.add(selected_event)
        session.add(other_event)
        session.commit()
        selected_id = int(selected.id or 0)

    response = client.get(
        f"/api/workbenches/run-items/{selected_id}/activity?limit=100"
    )

    assert response.status_code == 200
    body = response.json()
    assert body["run_item_id"] == selected_id
    assert body["account_id"] is None
    messages = [entry["message"] for entry in body["items"]]
    assert "registration browser started" in messages
    assert "other account event" not in messages
    assert any(entry["type"] == "summary" for entry in body["items"])


def test_workbench_run_config_hides_suffixed_credentials(client):
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="upi-secret-config",
            task_id="task-upi-secret-config",
            module_key="upi",
            entry_mode="existing_accounts",
            status="succeeded",
            stage="completed",
        )
        run.set_config_snapshot(
            {
                "foarge_credential": "PBK-SECRET",
                "provider_api_key": "API-SECRET",
                "paypal_chatgpt_cookie": "session=SECRET",
                "api_payment": {"enabled": True, "auth_mode": "pbk"},
            }
        )
        session.add(run)
        session.commit()

    response = client.get("/api/workbenches/runs/upi-secret-config")

    assert response.status_code == 200
    config = response.json()["run"]["config_snapshot"]
    assert "foarge_credential" not in config
    assert "provider_api_key" not in config
    assert "paypal_chatgpt_cookie" not in config
    assert config["api_payment"] == {"enabled": True, "auth_mode": "pbk"}


def test_gcash_qr_image_endpoint_serves_only_recorded_item_png(client):
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="gcash-qr-image",
            task_id="task-gcash-qr-image",
            module_key="gcash",
            entry_mode="existing_accounts",
            status="running",
            stage="gcash_payment_wait",
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            email="gcash-qr@example.com",
            status="running",
            stage="gcash_payment_wait",
        )
        session.add(run)
        session.add(item)
        session.commit()
        session.refresh(item)
        item_id = int(item.id or 0)
        item.set_result(
            {
                "gcash_qr_image": {
                    "available": True,
                    "url": f"/api/workbenches/gcash/items/{item_id}/qr-image",
                    "filename": f"gcash-qr-{item_id}.png",
                    "width": 913,
                    "height": 734,
                }
            }
        )
        session.add(item)
        session.commit()

    payload = b"\x89PNG\r\n\x1a\n" + b"qr-image"
    target = (
        Path(os.environ["APP_DATA_DIR"])
        / "runtime-artifacts"
        / str(item_id)
        / "gcash-qr.png"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)

    response = client.get(f"/api/workbenches/gcash/items/{item_id}/qr-image")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["content-disposition"].startswith("inline")
    assert response.content == payload


@pytest.mark.parametrize("headless", [False, True])
def test_gcash_show_browser_endpoint_focuses_active_profile(client, monkeypatch, headless):
    import application.workbenches as workbenches_module

    calls = []
    monkeypatch.setattr(
        workbenches_module.legacy_engine_bridge,
        "run",
        lambda operation, **kwargs: calls.append((operation, kwargs)) or {"ok": True},
    )
    with Session(engine) as session:
        run = WorkbenchRunModel(
            id="gcash-show-browser",
            task_id="task-gcash-show-browser",
            module_key="gcash",
            entry_mode="existing_accounts",
            status="running",
            stage="gcash_payment_wait",
        )
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=1,
            email="gcash-show@example.com",
            status="running",
            stage="gcash_payment_wait",
        )
        item.set_result(
            {
                "gcash_browser_control": {
                    "headless": headless,
                    "visible": True,
                    "can_show": True,
                    "requested": False,
                    "profile_id": "roxy-profile-test",
                }
            }
        )
        session.add(run)
        session.add(item)
        session.commit()
        session.refresh(item)
        item_id = int(item.id or 0)

    response = client.post(f"/api/workbenches/gcash/items/{item_id}/show-browser")

    assert response.status_code == 200
    assert response.json()["status"] == "visible"
    assert response.json()["already_visible"] is True
    assert response.json()["page"] == "chatgpt_logged_in"
    assert calls == []
