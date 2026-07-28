from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from workbenches.upi_workflow_status import (
    classify_upi_workflow_status,
    is_upi_unauthorized_failure,
)


UPI_POOL_AVAILABLE = "available"
UPI_POOL_IN_USE = "in_use"
UPI_POOL_HOLDING_LINK = "holding_link"
UPI_POOL_RECONCILING = "reconciling"
UPI_POOL_COMPLETED = "completed"
UPI_POOL_BLOCKED = "blocked"

_ACTIVE_ITEM_STATUSES = {"pending", "queued", "claimed", "running", "cancel_requested"}
_REMOTE_FAILURE = {"cancelled", "canceled", "expired", "failed", "rejected"}
_REMOTE_SUCCESS = {"completed", "succeeded", "paid", "payment_verified"}
_REMOTE_ACTIVE = {"queued", "awaiting_checkout", "pending", "assigned", "processing"}
_AMBIGUOUS_PAYMENT_CODES = {
    "api_network_error",
    "api_payment_timeout",
    "api_queue_timeout",
    "api_payment_callback_missing",
    "api_payment_callback_mismatch",
    "api_payment_result_invalid",
    "api_payment_result_missing",
    "api_payment_terminal_unknown",
    "plus_not_confirmed",
    "plus_verification_unknown",
}


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower()


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            numeric = float(text)
        except (TypeError, ValueError):
            numeric = 0.0
        if numeric > 0:
            timestamp = numeric / 1000 if numeric >= 1e12 else numeric
            return datetime.fromtimestamp(timestamp, tz=timezone.utc)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _pool_result(
    status: str,
    *,
    workflow_status: str,
    reason: str,
    payment_risk: str = "none",
) -> dict[str, Any]:
    return {
        "status": status,
        "selectable": status == UPI_POOL_AVAILABLE,
        "workflow_status": workflow_status,
        "reason": reason,
        "payment_risk": payment_risk,
    }


def classify_upi_account_pool_state(
    *,
    item_status: str = "",
    item_stage: str = "",
    result: dict | None = None,
    error_code: str = "",
    error_message: str = "",
    updated_at: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify one UPI attempt by side-effect safety, not by failure alone."""

    payload = _dict(result)
    state = _dict(payload.get("upi_state"))
    bridge = _dict(state.get("bridge_evidence"))
    bridge_error = _dict(payload.get("bridge_error")) or _dict(bridge.get("bridge_error"))
    bridge_task = _dict(bridge_error.get("task"))
    payment = _dict(payload.get("payment"))
    payment_verification = _dict(state.get("payment_verification"))
    reconciliation = _dict(payload.get("reconciliation"))
    manual_reconciliation = _dict(payload.get("manual_reconciliation"))
    state_error = _dict(state.get("error"))
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    else:
        current = current.astimezone(timezone.utc)

    workflow_status = classify_upi_workflow_status(
        item_status=item_status,
        item_stage=item_stage,
        result=payload,
        error_code=error_code,
        error_message=error_message,
        now=current,
    )
    if is_upi_unauthorized_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return _pool_result(
            UPI_POOL_BLOCKED,
            workflow_status=workflow_status,
            reason="account_banned_401",
        )

    postflight_plan = _normalized(
        payload.get("postflight_plan")
        or state.get("postflight_plan")
        or _dict(state.get("postcheck")).get("plan")
        or _dict(reconciliation.get("postcheck")).get("plan")
        or _dict(manual_reconciliation.get("postcheck")).get("plan")
    )
    plus_confirmed = (
        _normalized(state.get("terminal")) == "plus_confirmed"
        or _normalized(reconciliation.get("terminal")) == "plus_confirmed"
        or _normalized(manual_reconciliation.get("terminal")) == "plus_confirmed"
        or postflight_plan in {"plus", "team"}
    )
    if plus_confirmed:
        return _pool_result(
            UPI_POOL_COMPLETED,
            workflow_status=workflow_status,
            reason="plus_confirmed",
        )

    normalized_item_status = _normalized(item_status)
    if normalized_item_status in _ACTIVE_ITEM_STATUSES:
        return _pool_result(
            UPI_POOL_IN_USE,
            workflow_status=workflow_status,
            reason="active_run_item",
        )

    payment_updates = [
        _dict(entry) for entry in bridge.get("payment_updates") or [] if isinstance(entry, dict)
    ]
    latest_payment = _dict(bridge.get("latest_payment_update"))
    terminal_payment = _dict(bridge.get("terminal_payment_callback"))
    remote_statuses = {
        _normalized(value)
        for value in (
            payload.get("remote_status"),
            payload.get("payment_status"),
            state.get("remote_status"),
            payment.get("status"),
            payment.get("remote_status"),
            latest_payment.get("status"),
            latest_payment.get("remote_status"),
            terminal_payment.get("status"),
            terminal_payment.get("remote_status"),
            bridge_task.get("status"),
        )
        if _normalized(value)
    }
    payment_task_id = str(
        payload.get("payment_task_id")
        or state.get("payment_task_id")
        or bridge.get("payment_task_id")
        or payment.get("job_id")
        or payment.get("task_id")
        or latest_payment.get("job_id")
        or terminal_payment.get("job_id")
        or bridge_error.get("task_id")
        or bridge_task.get("task_id")
        or ""
    ).strip()
    checkout_received = bool(
        payload.get("checkout_received")
        or bridge.get("checkout_received")
        or _dict(bridge.get("checkout_event"))
    )
    link = str(
        payload.get("link")
        or payload.get("url")
        or payload.get("long_link")
        or _dict(state.get("link_window")).get("link")
        or ""
    ).strip()
    link_expires_at = _as_utc(
        payload.get("link_expires_at")
        or state.get("link_expires_at")
        or _dict(state.get("link_window")).get("link_expires_at")
    )
    if link and link_expires_at is None:
        last_update = _as_utc(updated_at)
        if last_update is not None:
            link_expires_at = last_update + timedelta(minutes=5)
    link_active = bool(link or checkout_received) and (
        link_expires_at is None or link_expires_at > current
    )

    codes = {
        _normalized(value)
        for value in (
            error_code,
            state_error.get("code"),
            bridge_error.get("error_code"),
            bridge_error.get("code"),
            payment_verification.get("error_code"),
        )
        if _normalized(value)
    }
    remote_failed = bool(remote_statuses & _REMOTE_FAILURE)
    remote_succeeded = bool(remote_statuses & _REMOTE_SUCCESS)
    remote_active = bool(remote_statuses & _REMOTE_ACTIVE)
    payment_evidence = bool(
        payment_task_id
        or payment_updates
        or latest_payment
        or terminal_payment
        or payment.get("job_id")
        or payment_verification
    )
    ambiguous_payment = bool(codes & _AMBIGUOUS_PAYMENT_CODES) or any(
        "uncertain" in code for code in codes
    )

    if remote_succeeded:
        return _pool_result(
            UPI_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="payment_succeeded_plus_unconfirmed",
            payment_risk="payment_started",
        )
    if remote_active:
        return _pool_result(
            UPI_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="payment_task_active",
            payment_risk="payment_started",
        )
    if workflow_status in {"plus_rechecking", "plus_recheck_failed"}:
        return _pool_result(
            UPI_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="plus_confirmation_required",
            payment_risk="payment_started",
        )
    if remote_failed:
        if link_active:
            return _pool_result(
                UPI_POOL_HOLDING_LINK,
                workflow_status=workflow_status,
                reason="payment_closed_link_still_active",
                payment_risk="link_only",
            )
        return _pool_result(
            UPI_POOL_AVAILABLE,
            workflow_status=workflow_status,
            reason="payment_closed_without_side_effect",
        )
    if payment_task_id or (checkout_received and ambiguous_payment):
        return _pool_result(
            UPI_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="payment_result_unknown",
            payment_risk="unknown",
        )
    if workflow_status == "payment_failed" and payment_evidence:
        return _pool_result(
            UPI_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="payment_failure_not_terminal",
            payment_risk="unknown",
        )
    if link_active:
        return _pool_result(
            UPI_POOL_HOLDING_LINK,
            workflow_status=workflow_status,
            reason="link_still_active",
            payment_risk="link_only",
        )
    if workflow_status == "not_eligible":
        return _pool_result(
            UPI_POOL_BLOCKED,
            workflow_status=workflow_status,
            reason="account_not_eligible",
        )
    if workflow_status == "completed":
        return _pool_result(
            UPI_POOL_COMPLETED,
            workflow_status=workflow_status,
            reason="workflow_completed",
        )
    return _pool_result(
        UPI_POOL_AVAILABLE,
        workflow_status=workflow_status,
        reason="no_payment_side_effect",
    )


def aggregate_upi_account_pool_states(states: Iterable[dict[str, Any]]) -> dict[str, Any]:
    items = [dict(item) for item in states]
    if not items:
        return _pool_result(
            UPI_POOL_AVAILABLE,
            workflow_status="not_run",
            reason="not_run",
        )
    for target in (
        UPI_POOL_BLOCKED,
        UPI_POOL_COMPLETED,
        UPI_POOL_IN_USE,
        UPI_POOL_RECONCILING,
        UPI_POOL_HOLDING_LINK,
        UPI_POOL_AVAILABLE,
    ):
        matched = next((item for item in items if item.get("status") == target), None)
        if matched is not None:
            return matched
    return _pool_result(
        UPI_POOL_BLOCKED,
        workflow_status="uncertain",
        reason="unclassified_pool_state",
        payment_risk="unknown",
    )
