from __future__ import annotations

from typing import Any, Iterable

from workbenches.kakao_workflow_status import (
    classify_kakao_workflow_status,
    is_kakao_blocked_failure,
    is_kakao_trial_unavailable_failure,
    is_kakao_unauthorized_failure,
)


KAKAO_POOL_AVAILABLE = "available"
KAKAO_POOL_IN_USE = "in_use"
KAKAO_POOL_HOLDING_LINK = "holding_link"
KAKAO_POOL_RECONCILING = "reconciling"
KAKAO_POOL_COMPLETED = "completed"
KAKAO_POOL_BLOCKED = "blocked"

_ACTIVE_ITEM_STATUSES = {"pending", "queued", "claimed", "running", "cancel_requested"}
_PAYMENT_SUCCESS_STATUSES = {"completed", "succeeded", "success", "paid", "done"}
_PAYMENT_FAILURE_STATUSES = {
    "error",
    "failed",
    "rejected",
    "expired",
    "cancelled",
    "canceled",
}


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower()


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _pool_result(
    status: str,
    *,
    workflow_status: str,
    reason: str,
    payment_risk: str = "none",
) -> dict[str, Any]:
    return {
        "status": status,
        # Automatic inventory accepts only AVAILABLE. Explicit history
        # selection may still override a RECONCILING state after operator review.
        "selectable": status
        in {
            KAKAO_POOL_AVAILABLE,
            KAKAO_POOL_HOLDING_LINK,
            KAKAO_POOL_RECONCILING,
        },
        "workflow_status": workflow_status,
        "reason": reason,
        "payment_risk": payment_risk,
    }


def classify_kakao_account_pool_state(
    *,
    item_status: str = "",
    item_stage: str = "",
    result: dict | None = None,
    error_code: str = "",
    error_message: str = "",
    updated_at: Any = None,
) -> dict[str, Any]:
    """Classify Kakao reuse by irreversible link and payment evidence."""

    del updated_at  # Kakao links do not have UPI's automatic expiry contract.
    payload = _dict(result)
    payment = _dict(payload.get("payment"))
    cancellation = _dict(payment.get("cancellation"))
    at_verification = _dict(payment.get("at_verification"))
    workflow_status = classify_kakao_workflow_status(
        item_status=item_status,
        item_stage=item_stage,
        result=payload,
        error_code=error_code,
        error_message=error_message,
    )

    if is_kakao_unauthorized_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return _pool_result(
            KAKAO_POOL_BLOCKED,
            workflow_status=workflow_status,
            reason="account_banned_401",
        )
    if is_kakao_blocked_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return _pool_result(
            KAKAO_POOL_AVAILABLE,
            workflow_status=workflow_status,
            reason="account_blocked",
        )
    if is_kakao_trial_unavailable_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return _pool_result(
            KAKAO_POOL_BLOCKED,
            workflow_status=workflow_status,
            reason="kakao_trial_unavailable",
        )
    if workflow_status == "not_eligible":
        return _pool_result(
            KAKAO_POOL_BLOCKED,
            workflow_status=workflow_status,
            reason="account_not_eligible",
        )

    normalized_item_status = _normalized(item_status)
    if normalized_item_status in _ACTIVE_ITEM_STATUSES:
        return _pool_result(
            KAKAO_POOL_IN_USE,
            workflow_status=workflow_status,
            reason="active_run_item",
        )

    plus_confirmed = bool(payment.get("plus_confirmed")) or any(
        _normalized(value) in {"plus", "team", "subscribed"}
        for value in (
            payment.get("remote_plan"),
            at_verification.get("plan"),
            payload.get("postflight_plan"),
            payload.get("plan"),
        )
    )
    cancellation_confirmed = bool(payment.get("cancellation_confirmed")) or (
        _normalized(cancellation.get("status")) == "cancelled"
        or cancellation.get("will_renew") is False
    )
    if plus_confirmed or cancellation_confirmed:
        return _pool_result(
            KAKAO_POOL_COMPLETED,
            workflow_status=workflow_status,
            reason="plus_confirmed" if plus_confirmed else "renewal_cancelled",
            payment_risk="payment_started",
        )

    payment_status = _normalized(payment.get("status"))
    payment_succeeded = bool(
        payment.get("remote_plus_confirmed")
        or payment.get("payment_callback_received")
        or payment_status in _PAYMENT_SUCCESS_STATUSES
    )
    if payment_succeeded:
        return _pool_result(
            KAKAO_POOL_COMPLETED,
            workflow_status=workflow_status,
            reason="payment_succeeded_plus_unconfirmed",
            payment_risk="payment_succeeded",
        )

    if payment_status in _PAYMENT_FAILURE_STATUSES:
        return _pool_result(
            KAKAO_POOL_AVAILABLE,
            workflow_status=workflow_status,
            reason="payment_failed_retryable",
        )

    link_present = bool(
        payload.get("link")
        or payload.get("url")
        or payload.get("long_link")
    )
    cdk_pool = _dict(payment.get("cdk_pool"))
    payment_side_effect = bool(
        payment
        and (
            payment.get("cancel_job_id")
            or payment.get("job_id")
            or payment.get("redeemed_at")
            or payment.get("provider")
            or payment.get("payment_callback_received")
            or int(cdk_pool.get("removed") or 0) > 0
            or _normalized(payment.get("status"))
        )
    )
    if payment_side_effect:
        return _pool_result(
            KAKAO_POOL_RECONCILING,
            workflow_status=workflow_status,
            reason="payment_side_effect_present",
            payment_risk="payment_started",
        )
    if link_present:
        return _pool_result(
            KAKAO_POOL_AVAILABLE,
            workflow_status=workflow_status,
            reason="link_generated_without_payment_success",
        )
    if workflow_status == "completed":
        return _pool_result(
            KAKAO_POOL_COMPLETED,
            workflow_status=workflow_status,
            reason="workflow_completed",
        )
    return _pool_result(
        KAKAO_POOL_AVAILABLE,
        workflow_status=workflow_status,
        reason="no_link_or_payment_side_effect",
    )


def aggregate_kakao_account_pool_states(states: Iterable[dict[str, Any]]) -> dict[str, Any]:
    items = [dict(item) for item in states]
    if not items:
        return _pool_result(
            KAKAO_POOL_AVAILABLE,
            workflow_status="not_run",
            reason="not_run",
        )
    for target in (
        KAKAO_POOL_BLOCKED,
        KAKAO_POOL_COMPLETED,
        KAKAO_POOL_IN_USE,
        KAKAO_POOL_RECONCILING,
        KAKAO_POOL_HOLDING_LINK,
        KAKAO_POOL_AVAILABLE,
    ):
        matched = next((item for item in items if item.get("status") == target), None)
        if matched is not None:
            return matched
    return _pool_result(
        KAKAO_POOL_BLOCKED,
        workflow_status="uncertain",
        reason="unclassified_pool_state",
        payment_risk="unknown",
    )
