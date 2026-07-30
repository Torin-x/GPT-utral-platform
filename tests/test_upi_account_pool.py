from __future__ import annotations

from datetime import datetime, timezone

from workbenches.upi_account_pool import classify_upi_account_pool_state


NOW = datetime(2026, 7, 29, 0, 0, tzinfo=timezone.utc)


def _classify(**changes):
    values = {
        "item_status": "failed",
        "item_stage": "completed",
        "result": {},
        "error_code": "test_failure",
        "updated_at": NOW,
        "now": NOW,
    }
    values.update(changes)
    return classify_upi_account_pool_state(**values)


def test_link_failure_without_payment_evidence_returns_immediately():
    state = _classify(error_code="upi_link_extraction_failed")

    assert state["status"] == "available"
    assert state["selectable"] is True
    assert state["payment_risk"] == "none"


def test_cancelled_foarge_reservation_is_safe_to_return():
    state = _classify(
        error_code="upi_link_extraction_failed",
        result={
            "upi_state": {
                "bridge_evidence": {
                    "payment_task_id": "job-cancelled",
                    "remote_status": "cancelled",
                    "terminal_payment_callback": {
                        "job_id": "job-cancelled",
                        "status": "cancelled",
                        "remote_status": "cancelled",
                    },
                }
            }
        },
    )

    assert state["status"] == "available"
    assert state["reason"] == "payment_closed_without_side_effect"


def test_pending_payment_task_requires_reconciliation():
    state = _classify(
        error_code="api_payment_timeout",
        result={
            "payment_task_id": "job-pending",
            "remote_status": "processing",
        },
    )

    assert state["status"] == "reconciling"
    assert state["selectable"] is False


def test_paid_without_plus_confirmation_requires_reconciliation():
    state = _classify(
        error_code="plus_not_confirmed",
        result={
            "payment_task_id": "job-paid",
            "payment": {
                "job_id": "job-paid",
                "status": "paid",
                "remote_status": "completed",
            },
        },
    )

    assert state["status"] == "reconciling"
    assert state["reason"] == "payment_succeeded_plus_unconfirmed"


def test_active_link_is_held_and_expired_link_returns():
    active = _classify(
        item_status="succeeded",
        error_code="",
        result={
            "link": "https://pay.example/active",
            "link_expires_at": "2026-07-29T00:05:00Z",
            "upi_state": {"terminal": "link_ready"},
        },
    )
    expired = _classify(
        item_status="succeeded",
        error_code="",
        result={
            "link": "https://pay.example/expired",
            "link_expires_at": "2026-07-28T23:59:00Z",
            "upi_state": {"terminal": "link_ready"},
        },
    )

    assert active["status"] == "holding_link"
    assert expired["status"] == "available"


def test_plus_and_unauthorized_are_never_selectable():
    completed = _classify(
        item_status="succeeded",
        error_code="",
        result={
            "postflight_plan": "plus",
            "upi_state": {"terminal": "plus_confirmed"},
        },
    )
    banned = _classify(error_code="account_banned_401")

    assert completed["status"] == "completed"
    assert banned["status"] == "blocked"
