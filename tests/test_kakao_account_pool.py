from __future__ import annotations

import pytest

from workbenches.kakao_account_pool import (
    aggregate_kakao_account_pool_states,
    classify_kakao_account_pool_state,
)


def _classify(**changes):
    values = {
        "item_status": "failed",
        "item_stage": "completed",
        "result": {},
        "error_code": "test_failure",
    }
    values.update(changes)
    return classify_kakao_account_pool_state(**values)


def test_kakao_pre_link_failure_returns_to_inventory() -> None:
    state = _classify(result={"failed_stage": "extracting"})

    assert state["status"] == "available"
    assert state["selectable"] is True
    assert state["payment_risk"] == "none"


def test_nonzero_krw_trial_failure_is_permanently_blocked() -> None:
    state = _classify(
        error_message=(
            "checkout_not_kakao_trial: stage=VN 更新后 KR amount=26364 "
            "currency=krw methods=['card', 'kakao_pay']"
        )
    )

    assert state["status"] == "blocked"
    assert state["selectable"] is False
    assert state["reason"] == "kakao_trial_unavailable"


def test_zero_krw_checkout_shape_failure_stays_available() -> None:
    state = _classify(
        error_message=(
            "checkout_not_kakao_trial: stage=provider amount=0 "
            "currency=krw methods=['card']"
        )
    )

    assert state["status"] == "available"
    assert state["selectable"] is True


def test_kakao_generated_link_returns_to_automatic_inventory() -> None:
    state = _classify(result={"link": "https://pay.example/kakao-held"})

    assert state["status"] == "available"
    assert state["selectable"] is True
    assert state["reason"] == "link_generated_without_payment_success"
    assert state["payment_risk"] == "none"


def test_cancelled_kakao_link_without_payment_success_returns_to_inventory() -> None:
    state = _classify(
        item_status="cancelled",
        result={"link": "https://pay.example/kakao-cancelled"},
    )

    assert state["status"] == "available"
    assert state["workflow_status"] == "cancelled"


@pytest.mark.parametrize(
    "payment_status",
    ["FAILED", "ERROR", "REJECTED", "EXPIRED", "CANCELLED", "CANCELED"],
)
def test_explicit_kakao_payment_failure_returns_to_automatic_inventory(
    payment_status: str,
) -> None:
    state = _classify(
        result={
            "link": "https://pay.example/kakao-payment-failed",
            "failed_stage": "api_payment",
            "payment": {
                "provider": "i7wap_customer_api",
                "status": payment_status,
                "plus_confirmed": False,
            },
        }
    )

    assert state["status"] == "available"
    assert state["selectable"] is True
    assert state["reason"] == "payment_failed_retryable"
    assert state["payment_risk"] == "none"


@pytest.mark.parametrize(
    "payment_status",
    ["pending", "processing", "refreshing", "undetermined", "timeout_released"],
)
def test_uncertain_kakao_payment_remains_out_of_automatic_inventory(
    payment_status: str,
) -> None:
    state = _classify(
        result={
            "link": "https://pay.example/kakao-payment",
            "payment": {
                "provider": "kakao_open_api",
                "status": payment_status,
                "cancel_job_id": "cancel-job-2",
                "cdk_pool": {"removed": 1},
            },
        }
    )

    assert state["status"] == "reconciling"
    assert state["selectable"] is True
    assert state["payment_risk"] == "payment_started"


@pytest.mark.parametrize("payment_status", ["completed", "succeeded", "success", "paid", "done"])
def test_explicit_kakao_payment_success_is_never_reused(payment_status: str) -> None:
    state = _classify(
        result={
            "link": "https://pay.example/kakao-paid",
            "payment": {
                "provider": "payment_link_api",
                "status": payment_status,
                "plus_confirmed": False,
            },
        }
    )

    assert state["status"] == "completed"
    assert state["selectable"] is False
    assert state["reason"] == "payment_succeeded_plus_unconfirmed"
    assert state["payment_risk"] == "payment_succeeded"


def test_kakao_payment_callback_is_explicit_success() -> None:
    state = _classify(
        result={
            "payment": {
                "provider": "kakao_open_api",
                "status": "refreshing",
                "payment_callback_received": True,
            }
        }
    )

    assert state["status"] == "completed"
    assert state["selectable"] is False
    assert state["reason"] == "payment_succeeded_plus_unconfirmed"


def test_kakao_history_aggregation_releases_only_safe_failures() -> None:
    available = _classify(
        result={
            "link": "https://pay.example/kakao-failed",
            "payment": {"provider": "payment_link_api", "status": "expired"},
        }
    )
    uncertain = _classify(
        result={
            "link": "https://pay.example/kakao-pending",
            "payment": {"provider": "payment_link_api", "status": "pending"},
        }
    )
    paid = _classify(
        result={
            "link": "https://pay.example/kakao-paid",
            "payment": {"provider": "payment_link_api", "status": "completed"},
        }
    )

    assert aggregate_kakao_account_pool_states([available])["status"] == "available"
    assert aggregate_kakao_account_pool_states([available, uncertain])["status"] == "reconciling"
    assert aggregate_kakao_account_pool_states([available, paid])["status"] == "completed"


def test_kakao_plus_and_unauthorized_are_never_selectable() -> None:
    completed = _classify(
        item_status="succeeded",
        error_code="",
        result={"payment": {"plus_confirmed": True}},
    )
    banned = _classify(error_code="account_banned_401")

    assert completed["status"] == "completed"
    assert banned["status"] == "blocked"


def test_kakao_401_is_blocked_but_explicit_block_returns_to_inventory() -> None:
    unauthorized = _classify(
        error_message="ChatGPT /me failed 401: token_invalidated",
    )
    blocked = _classify(
        error_message="approve failed: states=blocked,blocked,blocked",
    )
    short_block = _classify(error_message="approve failed: state=block")

    assert unauthorized["status"] == "blocked"
    assert unauthorized["reason"] == "account_banned_401"
    assert blocked["status"] == "available"
    assert blocked["selectable"] is True
    assert blocked["reason"] == "account_blocked"
    assert short_block["status"] == "available"
    assert short_block["selectable"] is True
    assert short_block["reason"] == "account_blocked"


def test_active_kakao_item_remains_in_use() -> None:
    state = _classify(item_status="running", item_stage="extracting")

    assert state["status"] == "in_use"
    assert state["selectable"] is False
