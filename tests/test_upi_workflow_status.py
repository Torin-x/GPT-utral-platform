from __future__ import annotations

from sqlmodel import Session

from core.db import WorkbenchRunItemModel, WorkbenchRunModel, engine
from infrastructure.workbenches_repository import WorkbenchesRepository
from workbenches.upi_workflow_status import classify_upi_workflow_status


def test_payment_timeout_with_unknown_terminal_is_uncertain() -> None:
    status = classify_upi_workflow_status(
        item_status="failed",
        item_stage="api_payment",
        error_code="api_payment_timeout",
        result={
            "url": "https://pay.example.test/upi/1",
            "upi_state": {
                "current_stage": "payment_uncertain",
                "terminal": "unknown",
            },
        },
    )

    assert status == "uncertain"


def test_explicit_remote_payment_failure_is_payment_failed() -> None:
    status = classify_upi_workflow_status(
        item_status="failed",
        item_stage="api_payment",
        error_code="api_task_rejected",
        result={"remote_status": "rejected"},
    )

    assert status == "payment_failed"


def test_interrupted_item_uses_backend_link_failure_classification() -> None:
    status = classify_upi_workflow_status(
        item_status="interrupted",
        item_stage="completed",
        error_code="service_restart",
    )

    assert status == "link_failed"


def test_legacy_checkout_extraction_failure_is_not_exposed_as_paying() -> None:
    status = classify_upi_workflow_status(
        item_status="failed",
        item_stage="completed",
        error_code="api_checkout_extraction_failed",
        result={
            "remote_status": "awaiting_checkout",
            "failed_stage": "extracting",
            "bridge_error": {"error_code": "checkout_extraction_failed"},
            "upi_state": {
                "current_stage": "terminal_failed",
                "terminal": "failed",
                "bridge_evidence": {"checkout_received": False},
            },
        },
    )

    assert status == "link_failed"


def test_foarge_queue_before_checkout_remains_link_extraction() -> None:
    status = classify_upi_workflow_status(
        item_status="running",
        item_stage="api_payment",
        result={
            "payment_task_id": "job-queued",
            "remote_status": "awaiting_checkout",
            "upi_state": {
                "current_stage": "api_payment",
                "bridge_evidence": {"checkout_received": False},
            },
        },
    )

    assert status == "extracting_link"


def test_link_only_success_has_its_own_terminal_status() -> None:
    status = classify_upi_workflow_status(
        item_status="succeeded",
        item_stage="completed",
        result={
            "link": "https://pay.example.test/upi/link-only",
            "upi_state": {
                "current_stage": "terminal_link_ready",
                "terminal": "link_ready",
            },
        },
    )

    assert status == "link_ready"


def test_repository_persists_and_exposes_canonical_upi_workflow_status() -> None:
    repository = WorkbenchesRepository()
    run = WorkbenchRunModel(
        id="run_upi_status_source",
        task_id="task_upi_status_source",
        module_key="upi",
        entry_mode="existing_accounts",
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        email="status-source@example.com",
    )
    repository.create_run(run, [item])
    stored = repository.list_items(run.id)[0]

    assert stored["workflow_status"] == "queued"
    assert stored["result"]["workflow_status"] == "queued"

    updated = repository.update_item(
        int(stored["id"]),
        status="failed",
        stage="api_payment",
        error_code="api_payment_timeout",
        result={
            "url": "https://pay.example.test/upi/2",
            "upi_state": {
                "current_stage": "payment_uncertain",
                "terminal": "unknown",
            },
        },
    )

    assert updated is not None
    assert updated["workflow_status"] == "uncertain"
    assert updated["result"]["workflow_status"] == "uncertain"
    with Session(engine) as session:
        persisted = session.get(WorkbenchRunItemModel, int(stored["id"]))
        assert persisted is not None
        assert persisted.get_result()["workflow_status"] == "uncertain"


def test_repository_backfills_legacy_upi_status_on_read() -> None:
    run_id = "run_upi_legacy_status"
    run = WorkbenchRunModel(
        id=run_id,
        task_id="task_upi_legacy_status",
        module_key="upi",
        entry_mode="existing_accounts",
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        email="legacy-status@example.com",
        status="failed",
        stage="api_payment",
        error_code="api_payment_callback_missing",
    )
    item.set_result(
        {
            "upi_state": {
                "current_stage": "payment_uncertain",
                "terminal": "unknown",
            }
        }
    )
    with Session(engine) as session:
        session.add(run)
        session.add(item)
        session.commit()

    exposed = WorkbenchesRepository().list_items(run_id)[0]

    assert exposed["workflow_status"] == "uncertain"
    assert exposed["result"]["workflow_status"] == "uncertain"
