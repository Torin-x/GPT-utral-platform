from __future__ import annotations

import re
from typing import Any


KAKAO_WORKFLOW_STATUSES = frozenset(
    {
        "not_run",
        "queued",
        "registering",
        "preflight",
        "extracting_link",
        "link_ready",
        "paying",
        "payment_failed",
        "plus_rechecking",
        "plus_recheck_failed",
        "cancelling_renewal",
        "cancellation_failed",
        "banned",
        "blocked",
        "not_eligible",
        "uncertain",
        "completed",
        "cancelled",
        "link_failed",
    }
)


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower()


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def is_kakao_unauthorized_failure(
    *,
    error_code: str = "",
    error_message: str = "",
    result: dict | None = None,
) -> bool:
    payload = _dict(result)
    payment = _dict(payload.get("payment"))
    remote_result = _dict(payment.get("remote_result"))
    account_banned = _dict(payload.get("account_banned"))
    if account_banned.get("banned") is True:
        return True

    codes = {
        _normalized(error_code),
        _normalized(account_banned.get("error_code") or account_banned.get("code")),
        _normalized(payment.get("error_code") or payment.get("code")),
        _normalized(remote_result.get("error_code") or remote_result.get("code")),
    }
    statuses: set[int] = set()
    for container in (account_banned, payment, remote_result):
        raw_status = container.get("status_code")
        try:
            if raw_status not in (None, ""):
                statuses.add(int(raw_status))
        except (TypeError, ValueError):
            pass
    text = " ".join(
        str(value or "")
        for value in (
            error_message,
            account_banned.get("message"),
            account_banned.get("reason"),
            payment.get("error"),
            payment.get("message"),
            remote_result.get("error"),
            remote_result.get("message"),
        )
    ).lower()
    return (
        401 in statuses
        or bool(codes & {"account_banned_401", "unauthorized", "http_401"})
        or re.search(r"(?<!\d)401(?!\d)", text) is not None
        or "unauthorized" in text
    )


def is_kakao_blocked_failure(
    *,
    error_code: str = "",
    error_message: str = "",
    result: dict | None = None,
) -> bool:
    """Return whether Kakao explicitly rejected this account as blocked."""

    payload = _dict(result)
    account_blocked = _dict(payload.get("account_blocked"))
    if account_blocked.get("blocked") is True:
        return True

    codes = {
        _normalized(error_code),
        _normalized(account_blocked.get("error_code") or account_blocked.get("code")),
    }
    if codes & {"account_blocked", "approve_blocked", "kakao_account_blocked"}:
        return True

    text = " ".join(
        str(value or "")
        for value in (
            error_message,
            account_blocked.get("message"),
            account_blocked.get("reason"),
        )
    ).lower()
    return (
        re.search(
            r"\bstates?\s*=\s*block(?:ed)?(?:\s*,\s*block(?:ed)?)*\b",
            text,
        )
        is not None
    )


def is_kakao_trial_unavailable_failure(
    *,
    error_code: str = "",
    error_message: str = "",
    result: dict | None = None,
) -> bool:
    """Return whether checkout permanently lost the zero-KRW Kakao trial."""

    payload = _dict(result)
    marker = _dict(payload.get("kakao_trial_unavailable"))
    if marker.get("unavailable") is True:
        return True
    text = " ".join(
        str(value or "")
        for value in (error_code, error_message, payload.get("error"))
    ).lower()
    if "checkout_not_kakao_trial" not in text:
        return False
    amount_match = re.search(r"\bamount\s*=\s*([0-9]+(?:\.[0-9]+)?)", text)
    currency_match = re.search(r"\bcurrency\s*=\s*([a-z]{3})\b", text)
    if not amount_match or not currency_match or currency_match.group(1) != "krw":
        return False
    try:
        return float(amount_match.group(1)) > 0
    except ValueError:
        return False


def classify_kakao_workflow_status(
    *,
    item_status: str = "",
    item_stage: str = "",
    result: dict | None = None,
    error_code: str = "",
    error_message: str = "",
) -> str:
    """Return the canonical business status for one Kakao run item."""

    payload = _dict(result)
    payment = _dict(payload.get("payment"))
    cancellation = _dict(payment.get("cancellation"))
    remote_result = _dict(payment.get("remote_result"))
    at_verification = _dict(payment.get("at_verification"))
    status = _normalized(item_status)
    stage = _normalized(item_stage)
    failed_stage = _normalized(payload.get("failed_stage") or payload.get("last_stage"))
    code = _normalized(error_code or payment.get("error_code"))
    payment_status = _normalized(payment.get("status"))
    remote_plan = _normalized(payment.get("remote_plan"))
    at_plan = _normalized(at_verification.get("plan"))
    plan = _normalized(
        payload.get("postflight_plan")
        or payload.get("preflight_plan")
        or payload.get("plan")
    )
    link_present = bool(
        payload.get("link")
        or payload.get("url")
        or payload.get("long_link")
    )
    payment_present = bool(payment)
    stage_timings = _dict(payload.get("stage_timings"))
    api_payment_attempted = failed_stage == "api_payment" or bool(
        _dict(stage_timings.get("api_payment"))
    )
    api_payment_without_auto_cancel = (
        _normalized(payment.get("provider"))
        in {"i7wap_customer_api", "payment_link_api"}
        or _normalized(payment.get("mode")) in {"ready_link", "payment_link"}
    )
    plus_confirmed = bool(payment.get("plus_confirmed")) or any(
        value in {"plus", "team", "subscribed"}
        for value in (remote_plan, at_plan, plan)
    )
    payment_succeeded = bool(
        payment.get("remote_plus_confirmed")
        or payment.get("payment_callback_received")
        or payment_status in {"completed", "succeeded", "success", "paid"}
    )
    cancellation_confirmed = bool(payment.get("cancellation_confirmed")) or (
        _normalized(cancellation.get("status")) == "cancelled"
        or cancellation.get("will_renew") is False
    )

    if is_kakao_unauthorized_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return "banned"
    if is_kakao_blocked_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return "blocked"
    if is_kakao_trial_unavailable_failure(
        error_code=error_code,
        error_message=error_message,
        result=payload,
    ):
        return "not_eligible"
    if code in {"at_not_free", "not_eligible", "account_not_eligible"}:
        return "not_eligible"
    if status == "cancelled":
        return "cancelled"
    if plus_confirmed and api_payment_without_auto_cancel:
        return "completed"

    active = status in {"pending", "queued", "claimed", "running", "cancel_requested"}
    if active:
        if stage in {"pending", "queued", "created"}:
            return "queued"
        if stage in {
            "preparing",
            "registering",
            "credential_ready",
            "parse_credentials",
            "select_accounts",
        }:
            return "registering"
        if stage == "preflight":
            return "preflight"
        if stage in {"extracting", "saving"}:
            return "extracting_link"
        if stage == "api_payment":
            return "paying"
        if stage == "plus_recheck":
            return "plus_rechecking"
        if stage == "subscription_cancel":
            return "cancelling_renewal"

    if cancellation_confirmed:
        return "completed"

    payment_failed = payment_status in {
        "error",
        "failed",
        "rejected",
        "expired",
        "timeout_released",
        "undetermined",
    } or remote_result.get("ok") is False
    if status in {"failed", "interrupted"}:
        if plus_confirmed and payment_present:
            return "cancellation_failed"
        if failed_stage == "plus_recheck" or payment_succeeded:
            return "plus_recheck_failed"
        if api_payment_attempted:
            return "payment_failed"
        if payment_present:
            if payment.get("payment_callback_received") or failed_stage == "plus_recheck":
                return "plus_recheck_failed"
            if payment_failed:
                return "payment_failed"
            return "uncertain"
        if link_present:
            return "uncertain"
        return "link_failed"

    if plus_confirmed:
        return "cancelling_renewal"
    if payment_present:
        if payment_failed:
            return "payment_failed"
        if payment.get("payment_callback_received"):
            return "plus_rechecking"
        return "paying"
    if link_present:
        return "link_ready"
    if status == "succeeded":
        return "uncertain"
    if status in {"pending", "queued", "claimed"}:
        return "queued"
    return "not_run"
