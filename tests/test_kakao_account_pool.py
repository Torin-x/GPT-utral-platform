from __future__ import annotations

from workbenches.kakao_account_pool import classify_kakao_account_pool_state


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


def test_kakao_generated_link_can_be_manually_selected_but_is_not_automatic_inventory() -> None:
    state = _classify(result={"link": "https://pay.example/kakao-held"})

    assert state["status"] == "holding_link"
    assert state["selectable"] is True
    assert state["payment_risk"] == "link_only"


def test_kakao_payment_submission_can_be_manually_selected() -> None:
    state = _classify(
        result={
            "link": "https://pay.example/kakao-payment",
            "payment": {
                "provider": "kakao_open_api",
                "status": "refreshing",
                "cancel_job_id": "cancel-job-2",
                "cdk_pool": {"removed": 1},
            },
        }
    )

    assert state["status"] == "reconciling"
    assert state["selectable"] is True
    assert state["payment_risk"] == "payment_started"


def test_kakao_plus_and_unauthorized_are_never_selectable() -> None:
    completed = _classify(
        item_status="succeeded",
        error_code="",
        result={"payment": {"plus_confirmed": True}},
    )
    banned = _classify(error_code="account_banned_401")

    assert completed["status"] == "completed"
    assert banned["status"] == "blocked"


def test_kakao_single_401_or_explicit_block_is_never_selectable() -> None:
    unauthorized = _classify(
        error_message="ChatGPT /me failed 401: token_invalidated",
    )
    blocked = _classify(
        error_message="approve failed: states=blocked,blocked,blocked",
    )
    short_block = _classify(error_message="approve failed: state=block")

    assert unauthorized["status"] == "blocked"
    assert unauthorized["reason"] == "account_banned_401"
    assert blocked["status"] == "blocked"
    assert blocked["reason"] == "account_blocked"
    assert short_block["status"] == "blocked"
    assert short_block["reason"] == "account_blocked"


def test_active_kakao_item_remains_in_use() -> None:
    state = _classify(item_status="running", item_stage="extracting")

    assert state["status"] == "in_use"
    assert state["selectable"] is False
