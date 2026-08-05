from __future__ import annotations

from sqlmodel import Session

from core.db import WorkbenchRunItemModel, WorkbenchRunModel, engine
from infrastructure.workbenches_repository import WorkbenchesRepository
from workbenches.kakao_workflow_status import (
    classify_kakao_workflow_status,
    is_kakao_trial_unavailable_failure,
)


def test_nonzero_krw_kakao_checkout_is_trial_unavailable() -> None:
    message = (
        "checkout_not_kakao_trial: stage=VN 更新后 KR amount=26364 "
        "currency=krw methods=['card', 'kakao_pay']"
    )
    assert is_kakao_trial_unavailable_failure(error_message=message) is True
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        error_message=message,
    ) == "not_eligible"


def test_zero_krw_checkout_shape_failure_remains_retryable() -> None:
    message = (
        "checkout_not_kakao_trial: stage=provider amount=0 "
        "currency=krw methods=['card']"
    )
    assert is_kakao_trial_unavailable_failure(error_message=message) is False


def test_kakao_blocked_is_distinct_from_account_banned() -> None:
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        error_message="approve failed: states=blocked,blocked",
    ) == "blocked"
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        error_message="ChatGPT /me failed with HTTP 401",
    ) == "banned"


def test_ready_link_plus_confirmation_does_not_wait_for_cancellation():
    assert classify_kakao_workflow_status(
        item_status="running",
        item_stage="codex_followup",
        result={
            "payment": {
                "provider": "i7wap_customer_api",
                "mode": "READY_LINK",
                "status": "COMPLETED",
                "plus_confirmed": True,
            }
        },
    ) == "completed"


def test_payment_link_plus_confirmation_does_not_wait_for_cancellation():
    assert classify_kakao_workflow_status(
        item_status="running",
        item_stage="codex_followup",
        result={
            "payment": {
                "provider": "payment_link_api",
                "mode": "PAYMENT_LINK",
                "status": "completed",
                "plus_confirmed": True,
            }
        },
    ) == "completed"


def test_running_kakao_stages_have_canonical_statuses() -> None:
    assert classify_kakao_workflow_status(
        item_status="running",
        item_stage="extracting",
    ) == "extracting_link"
    assert classify_kakao_workflow_status(
        item_status="running",
        item_stage="api_payment",
        result={"link": "https://pay.example/kakao"},
    ) == "paying"
    assert classify_kakao_workflow_status(
        item_status="running",
        item_stage="plus_recheck",
        result={"payment": {"status": "refreshing", "payment_callback_received": True}},
    ) == "plus_rechecking"


def test_kakao_link_only_success_is_link_ready() -> None:
    assert classify_kakao_workflow_status(
        item_status="succeeded",
        item_stage="completed",
        result={"link": "https://pay.example/kakao-link-only"},
    ) == "link_ready"


def test_kakao_payment_side_effect_failure_is_uncertain() -> None:
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        result={
            "link": "https://pay.example/kakao-uncertain",
            "payment": {
                "provider": "kakao_open_api",
                "status": "refreshing",
                "cancel_job_id": "cancel-job-1",
            },
        },
        error_code="service_restart",
    ) == "uncertain"


def test_kakao_failed_api_attempt_is_not_reported_as_plus_pending() -> None:
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        result={
            "link": "https://pay.example/kakao-api-failed",
            "failed_stage": "extracting",
            "stage_timings": {
                "api_payment": {
                    "started_at": "2026-07-31T02:30:00Z",
                    "finished_at": "2026-07-31T02:30:01Z",
                }
            },
        },
        error_code="KakaoOpenApiError",
    ) == "payment_failed"


def test_completed_payment_with_legacy_api_stage_is_plus_recheck_failed() -> None:
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        result={
            "link": "https://pay.example/kakao-paid-plus-unconfirmed",
            "last_stage": "api_payment",
            "failed_stage": "api_payment",
            "payment": {
                "provider": "payment_link_api",
                "mode": "PAYMENT_LINK",
                "status": "completed",
                "plus_confirmed": False,
            },
            "stage_timings": {
                "api_payment": {
                    "started_at": "2026-08-01T11:17:39Z",
                    "finished_at": "2026-08-01T11:19:32Z",
                },
                "plus_recheck": {
                    "started_at": "2026-08-01T11:19:32Z",
                    "finished_at": "2026-08-01T11:20:35Z",
                },
            },
        },
        error_code="LegacyBridgeError",
        error_message="Page.evaluate: TypeError: Failed to fetch",
    ) == "plus_recheck_failed"


def test_customer_payment_callback_failure_is_plus_recheck_failed() -> None:
    assert classify_kakao_workflow_status(
        item_status="failed",
        item_stage="completed",
        result={
            "link": "https://pay.example/kakao-callback-complete",
            "failed_stage": "api_payment",
            "payment": {
                "provider": "i7wap_customer_api",
                "mode": "READY_LINK",
                "status": "refreshing_session",
                "remote_plus_confirmed": True,
                "plus_confirmed": False,
            },
        },
    ) == "plus_recheck_failed"


def test_kakao_completed_requires_confirmed_post_processing() -> None:
    assert classify_kakao_workflow_status(
        item_status="succeeded",
        item_stage="completed",
        result={
            "link": "https://pay.example/kakao-complete",
            "payment": {
                "status": "done",
                "plus_confirmed": True,
                "cancellation_confirmed": True,
            },
        },
    ) == "completed"


def test_repository_persists_and_exposes_canonical_kakao_status() -> None:
    repository = WorkbenchesRepository()
    run = WorkbenchRunModel(
        id="run_kakao_status_source",
        task_id="task_kakao_status_source",
        module_key="kakao",
        entry_mode="existing_accounts",
        total=1,
    )
    item = WorkbenchRunItemModel(
        run_id=run.id,
        sequence=1,
        email="kakao-status-source@example.com",
    )
    repository.create_run(run, [item])
    stored = repository.list_items(run.id)[0]

    assert stored["workflow_status"] == "queued"
    assert stored["result"]["workflow_status"] == "queued"

    updated = repository.update_item(
        int(stored["id"]),
        status="running",
        stage="api_payment",
        result={
            "link": "https://pay.example/kakao-status",
            "payment": {"status": "refreshing", "cancel_job_id": "job-status"},
        },
    )

    assert updated is not None
    assert updated["workflow_status"] == "paying"
    assert updated["result"]["workflow_status"] == "paying"
    with Session(engine) as session:
        persisted = session.get(WorkbenchRunItemModel, int(stored["id"]))
        assert persisted is not None
        assert persisted.get_result()["workflow_status"] == "paying"
