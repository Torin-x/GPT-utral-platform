from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from workbenches.upi_state_machine import (
    UpiBridgeEvidence,
    UpiStateRecorder,
    UpiWorkflowError,
    extract_link_window,
    poll_plus_subscription,
    reconcile_payment_and_subscription,
    require_free_subscription,
    should_poll_plus_subscription,
    validate_foarge_terminal,
)


NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def _paid_result(job_id: str = "job-1") -> dict:
    return {
        "job_id": job_id,
        "status": "paid",
        "provider": "foarge",
        "remote_status": "completed",
    }


def _paid_evidence(job_id: str = "job-1") -> UpiBridgeEvidence:
    evidence = UpiBridgeEvidence()
    evidence.record({"type": "payment", "update": _paid_result(job_id)})
    return evidence


def test_free_precheck_is_required():
    assert require_free_subscription({"plan": "free"})["plan"] == "free"
    with pytest.raises(UpiWorkflowError) as plus:
        require_free_subscription({"plan": "plus"})
    assert plus.value.code == "at_not_free"
    with pytest.raises(UpiWorkflowError) as unknown:
        require_free_subscription({"plan": "unknown"})
    assert unknown.value.code == "at_plan_unknown"
    assert unknown.value.terminal == "unknown"


def test_link_window_uses_earlier_source_expiry():
    window = extract_link_window(
        {
            "link": "https://payments.stripe.com/upi/instructions/example",
            "expires_at": (NOW + timedelta(seconds=80)).isoformat(),
            "expiry_source": "stripe_instructions",
        },
        now=NOW,
    )
    assert window["remaining_seconds"] == 80
    assert window["link_remaining_seconds"] == 80
    assert window["deadline_source"] == "stripe_instructions"
    assert window["expiry_source"] == "stripe_instructions"


def test_link_window_uses_five_minute_fallback_when_expiry_is_unavailable():
    window = extract_link_window(
        {"link": "https://payments.stripe.com/upi/instructions/example"},
        now=NOW,
    )
    assert window["remaining_seconds"] == 300
    assert window["link_remaining_seconds"] == 300
    assert window["link_expires_at"] == "2026-07-25T12:05:00Z"
    assert window["source_link_expires_at"] == ""
    assert window["expiry_source"] == "fallback_5m"
    assert window["deadline_source"] == "fallback_5m"


def test_link_window_uses_the_actual_source_expiry_without_a_local_cap():
    window = extract_link_window(
        {
            "link": "https://payments.stripe.com/upi/instructions/example",
            "expires_at": (NOW + timedelta(minutes=20)).isoformat(),
        },
        now=NOW,
    )
    assert window["link_expires_at"] == "2026-07-25T12:20:00Z"
    assert window["source_link_expires_at"] == "2026-07-25T12:20:00Z"
    assert window["deadline_source"] == "stripe_instructions"


def test_expired_link_is_a_timed_out_terminal():
    with pytest.raises(UpiWorkflowError) as raised:
        extract_link_window(
            {
                "link": "https://payments.stripe.com/upi/instructions/example",
                "expires_at": (NOW - timedelta(seconds=1)).isoformat(),
            },
            now=NOW,
        )
    assert raised.value.code == "upi_link_expired"
    assert raised.value.terminal == "timed_out"


def test_foarge_terminal_requires_matching_paid_callback():
    accepted = validate_foarge_terminal(_paid_result(), _paid_evidence())
    assert accepted["callback_valid"] is True

    with pytest.raises(UpiWorkflowError) as missing:
        validate_foarge_terminal(_paid_result(), UpiBridgeEvidence())
    assert missing.value.code == "api_payment_callback_missing"

    with pytest.raises(UpiWorkflowError) as mismatch:
        validate_foarge_terminal(_paid_result("result-job"), _paid_evidence("callback-job"))
    assert mismatch.value.code == "api_payment_callback_mismatch"


def test_unknown_remote_status_is_not_accepted_as_paid():
    payment = _paid_result()
    payment["remote_status"] = "processing"
    with pytest.raises(UpiWorkflowError) as raised:
        validate_foarge_terminal(payment, _paid_evidence())
    assert raised.value.code == "api_payment_terminal_unknown"
    assert raised.value.terminal == "unknown"


def test_at_plus_reconciles_an_api_error_as_success():
    evidence = UpiBridgeEvidence()
    evidence.record(
        {
            "type": "error",
            "error_code": "network_error",
            "task_id": "job-uncertain",
            "message": "response lost",
        }
    )
    result = reconcile_payment_and_subscription(
        payment=None,
        evidence=evidence,
        postcheck={"plan": "plus", "verified": True},
        bridge_error=RuntimeError("response lost"),
    )
    assert result["ok"] is True
    assert result["terminal"] == "plus_confirmed"
    assert result["api_terminal_valid"] is False
    assert result["reconciliation"] == "at_plus_authoritative_api_inconsistent"


def test_plus_poll_is_blocked_when_checkout_extraction_failed_before_checkout():
    evidence = UpiBridgeEvidence()
    evidence.record(
        {
            "type": "payment",
            "update": {
                "job_id": "job-cancelled",
                "status": "cancelled",
                "remote_status": "cancelled",
                "provider": "foarge",
            },
        }
    )
    evidence.record(
        {
            "type": "error",
            "error_code": "checkout_extraction_failed",
            "task_id": "job-cancelled",
        }
    )

    assert should_poll_plus_subscription(
        None,
        evidence,
        bridge_error=RuntimeError("UPI extraction failed"),
    ) is False


def test_plus_poll_is_allowed_for_ambiguous_error_after_checkout():
    evidence = UpiBridgeEvidence()
    evidence.record({"type": "checkout", "link": "https://pay.example/upi"})
    evidence.record(
        {
            "type": "error",
            "error_code": "network_error",
            "task_id": "job-uncertain",
        }
    )

    assert should_poll_plus_subscription(
        None,
        evidence,
        bridge_error=RuntimeError("submit response lost"),
    ) is True


def test_remote_paid_but_at_free_is_not_success():
    with pytest.raises(UpiWorkflowError) as raised:
        reconcile_payment_and_subscription(
            payment=_paid_result(),
            evidence=_paid_evidence(),
            postcheck={"plan": "free", "verified": False, "timed_out": True},
        )
    assert raised.value.code == "plus_not_confirmed"


def test_poll_plus_returns_unknown_when_every_check_errors():
    ticks = iter([0.0, 0.0, 1.0, 2.0, 3.0])

    def verifier():
        raise RuntimeError("transient")

    result = poll_plus_subscription(
        verifier,
        timeout_seconds=1,
        interval_seconds=1,
        clock=lambda: next(ticks),
        sleep=lambda _seconds: None,
    )
    assert result["verified"] is False
    assert result["plan"] == "unknown"
    assert result["errors"]


def test_state_recorder_flattens_ui_fields_and_persists_terminal():
    persisted: list[tuple[dict, str]] = []
    recorder = UpiStateRecorder(persist=lambda state, stage: persisted.append((state, stage)))
    recorder.set_evidence(
        "precheck",
        {"plan": "free"},
        stage="preflight_free",
        message="free",
    )
    recorder.set_evidence(
        "link_window",
        {"link_expires_at": "2026-07-25T12:05:00Z", "link_remaining_seconds": 300},
        stage="link_ready",
        message="link",
    )
    recorder.set_evidence(
        "bridge_evidence",
        {"payment_task_id": "job-1", "remote_status": "completed"},
        stage="paid_remote",
        message="paid",
    )
    recorder.set_evidence(
        "postcheck",
        {"plan": "plus", "verified": True},
        stage="plus_confirmed",
        message="plus",
    )
    recorder.transition("terminal_plus_confirmed", "done", terminal="plus_confirmed")

    state = recorder.snapshot()
    assert state["preflight_plan"] == "free"
    assert state["postflight_plan"] == "plus"
    assert state["payment_task_id"] == "job-1"
    assert state["remote_status"] == "completed"
    assert state["link_remaining_seconds"] == 300
    assert state["terminal"] == "plus_confirmed"
    assert len(persisted) == 5


def test_state_recorder_does_not_regress_after_terminal():
    recorder = UpiStateRecorder()
    recorder.transition("terminal_link_ready", "done", terminal="link_ready")

    unchanged = recorder.transition("extracting", "late event")

    assert unchanged["terminal"] == "link_ready"
    assert unchanged["current_stage"] == "terminal_link_ready"
    with pytest.raises(RuntimeError, match="terminal state is immutable"):
        recorder.transition("terminal_failed", "conflict", terminal="failed")


def test_bridge_shim_strict_validator_accepts_existing_paid_without_link():
    import sys

    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register.bridge_runner import _validate_foarge_payment_result
    finally:
        sys.path[:] = original_path

    validated = _validate_foarge_payment_result(_paid_result(), [_paid_result()])
    assert validated["callback_valid"] is True
    assert validated["job_id"] == "job-1"


def test_bridge_shim_registers_upi_test_operations_and_redacts_foarge_fields():
    import sys

    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register.bridge_runner import (
            OPERATIONS,
            _public_foarge_payload,
            _uniform_proxy_sample,
        )
    finally:
        sys.path[:] = original_path

    assert "upi.proxy_test" in OPERATIONS
    assert "upi.foarge_test" in OPERATIONS
    assert _public_foarge_payload(
        {
            "credential": "hidden",
            "capacity": {"available": 2, "api_key": "hidden", "future_secret": "hidden"},
        }
    ) == {"capacity": {"available": 2}}
    sampled = _uniform_proxy_sample([f"proxy-{index}" for index in range(100)], 10)
    assert [index for index, _proxy in sampled] == [0, 11, 22, 33, 44, 55, 66, 77, 88, 99]


def test_bridge_process_exits_cleanly_after_successful_result():
    from services.legacy_engine_bridge import legacy_engine_bridge

    result = legacy_engine_bridge.run(
        "bridge.ping",
        run_item_id=0,
        input_data={},
        config={},
        timeout=10,
    )

    assert result == {"ok": True, "protocol_version": 1}


def test_checkout_and_payment_events_incrementally_persist_structured_fields():
    from application.workbench_pipeline import _handle_bridge_event

    class Repository:
        def __init__(self):
            self.updates = []

        def update_item(self, item_id, **changes):
            self.updates.append((item_id, changes))

    class Logger:
        def log(self, *_args, **_kwargs):
            pass

    repository = Repository()
    result: dict = {}
    evidence = UpiBridgeEvidence()
    persisted: list[dict] = []
    recorder = UpiStateRecorder(persist=lambda state, _stage: persisted.append(state))
    link = "https://payments.stripe.com/upi/instructions/example"

    _handle_bridge_event(
        repository,
        17,
        Logger(),
        {
            "type": "checkout",
            "stage": "link_ready",
            "link": link,
            "expires_at": "2099-07-25T12:05:00Z",
            "expiry_source": "checkout_fields",
        },
        final_result=result,
        upi_evidence=evidence,
        upi_recorder=recorder,
    )
    _handle_bridge_event(
        repository,
        17,
        Logger(),
        {"type": "payment", "update": _paid_result()},
        final_result=result,
        upi_evidence=evidence,
        upi_recorder=recorder,
    )

    assert result["link"] == link
    assert result["link_expires_at"] == "2099-07-25T12:05:00Z"
    assert result["link_remaining_seconds"] > 0
    assert result["payment_task_id"] == "job-1"
    assert result["remote_status"] == "completed"
    assert persisted[-1]["payment_task_id"] == "job-1"
    assert persisted[0]["link_window"]["source_link_expires_at"] == "2099-07-25T12:05:00Z"
    assert repository.updates[-1][1]["result"]["remote_status"] == "completed"


def test_precheckout_foarge_updates_do_not_advance_to_api_payment():
    from application.workbench_pipeline import _handle_bridge_event

    class Repository:
        def __init__(self):
            self.updates = []

        def update_item(self, item_id, **changes):
            self.updates.append((item_id, changes))

    class Logger:
        def log(self, *_args, **_kwargs):
            pass

    repository = Repository()
    result: dict = {}
    evidence = UpiBridgeEvidence()
    recorder = UpiStateRecorder()

    _handle_bridge_event(
        repository,
        18,
        Logger(),
        {
            "type": "payment",
            "stage": "api_payment",
            "update": {
                "job_id": "job-queued",
                "status": "awaiting_checkout",
                "remote_status": "awaiting_checkout",
                "provider": "foarge",
            },
        },
        final_result=result,
        upi_evidence=evidence,
        upi_recorder=recorder,
    )

    assert recorder.state["current_stage"] == "extracting"
    assert recorder.state["bridge_evidence"]["checkout_received"] is False
    assert repository.updates[-1][1]["stage"] == "extracting"
