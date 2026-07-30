from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


UPI_WORKFLOW_STATUSES = frozenset(
    {
        "not_run",
        "queued",
        "registering",
        "free_preflight",
        "extracting_link",
        "link_ready",
        "waiting_payment",
        "paying",
        "link_expired",
        "link_failed",
        "payment_failed",
        "plus_rechecking",
        "plus_recheck_failed",
        "banned",
        "not_eligible",
        "uncertain",
        "completed",
        "cancelled",
    }
)

UPI_WORKFLOW_LABELS = {
    "not_run": "未运行",
    "queued": "排队中",
    "registering": "注册中",
    "free_preflight": "Free 预检",
    "extracting_link": "提链中",
    "link_ready": "链接已生成",
    "waiting_payment": "等待支付",
    "paying": "支付处理中",
    "link_expired": "链接已过期",
    "link_failed": "提链失败",
    "payment_failed": "支付失败",
    "plus_rechecking": "Plus 复检中",
    "plus_recheck_failed": "Plus 复检失败",
    "banned": "账号已封禁",
    "not_eligible": "不符合条件",
    "uncertain": "状态待确认",
    "completed": "已完成",
    "cancelled": "已取消",
}

UPI_WORKFLOW_ALIASES = {
    "never_run": "not_run",
    "free_precheck": "free_preflight",
    "extracting": "extracting_link",
    "awaiting_payment": "waiting_payment",
    "extraction_failed": "link_failed",
    "plus_verify_failed": "plus_recheck_failed",
}


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower()


def is_upi_unauthorized_failure(
    *,
    error_code: str = "",
    error_message: str = "",
    result: dict | None = None,
) -> bool:
    payload = dict(result or {})
    state = payload.get("upi_state") if isinstance(payload.get("upi_state"), dict) else {}
    evidence = state.get("bridge_evidence") if isinstance(state.get("bridge_evidence"), dict) else {}
    containers = [
        payload.get("account_banned"),
        payload.get("bridge_error"),
        evidence.get("bridge_error"),
        state.get("error"),
    ]
    codes = {_normalized(error_code)}
    status_codes: set[int] = set()
    messages = [str(error_message or "")]
    account_banned = payload.get("account_banned")
    if isinstance(account_banned, dict) and account_banned.get("banned") is True:
        return True
    for container in containers:
        if not isinstance(container, dict):
            continue
        codes.add(_normalized(container.get("error_code") or container.get("code")))
        raw_status = container.get("status_code")
        try:
            if raw_status not in (None, ""):
                status_codes.add(int(raw_status))
        except (TypeError, ValueError):
            pass
        messages.append(str(container.get("message") or container.get("error") or ""))
    normalized_text = " ".join(messages).lower()
    return (
        401 in status_codes
        or bool(codes & {"account_banned_401", "unauthorized", "http_401"})
        or "http 401" in normalized_text
        or "status_code=401" in normalized_text
    )


def _link_is_expired(value: Any, *, now: datetime) -> bool:
    raw = str(value or "").strip()
    if not raw:
        return False
    try:
        numeric = float(raw)
    except (TypeError, ValueError):
        numeric = 0.0
    if numeric > 0:
        timestamp = numeric / 1000 if numeric >= 1e12 else numeric
        return timestamp <= now.timestamp()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc) <= now


def classify_upi_workflow_status(
    *,
    item_status: str = "",
    item_stage: str = "",
    result: dict | None = None,
    error_code: str = "",
    error_message: str = "",
    now: datetime | None = None,
) -> str:
    """Return the single canonical business status for one UPI run item."""

    payload = dict(result or {})
    state = dict(payload.get("upi_state") or {}) if isinstance(payload.get("upi_state"), dict) else {}
    state_error = dict(state.get("error") or {})
    normalized_now = now or datetime.now(timezone.utc)
    if normalized_now.tzinfo is None:
        normalized_now = normalized_now.replace(tzinfo=timezone.utc)

    status = _normalized(item_status)
    stage = _normalized(state.get("current_stage") or item_stage)
    terminal = _normalized(state.get("terminal"))
    bridge_error = payload.get("bridge_error") if isinstance(payload.get("bridge_error"), dict) else {}
    bridge_code = _normalized(bridge_error.get("error_code") or bridge_error.get("code"))
    code = _normalized(error_code or state_error.get("code") or bridge_error.get("error_code"))
    remote_status = _normalized(payload.get("remote_status") or state.get("remote_status"))
    postflight_plan = _normalized(
        payload.get("postflight_plan")
        or state.get("postflight_plan")
        or (state.get("postcheck") or {}).get("plan")
    )
    error_stage = _normalized(state_error.get("stage") or payload.get("failed_stage"))
    bridge_evidence = (
        dict(state.get("bridge_evidence") or {})
        if isinstance(state.get("bridge_evidence"), dict)
        else {}
    )
    checkout_received = bool(
        bridge_evidence.get("checkout_received")
        or payload.get("checkout_received")
    )
    link_present = bool(
        payload.get("link")
        or payload.get("url")
        or payload.get("long_link")
        or (state.get("link_window") or {}).get("link")
    )
    link_expires_at = (
        payload.get("link_expires_at")
        or state.get("link_expires_at")
        or (state.get("link_window") or {}).get("link_expires_at")
    )

    if is_upi_unauthorized_failure(
        error_code=code,
        error_message=error_message,
        result=payload,
    ):
        return "banned"
    if terminal == "plus_confirmed" or (status == "succeeded" and postflight_plan in {"plus", "team"}):
        return "completed"
    if code in {"plus_not_confirmed", "plus_verification_unknown"} or (
        error_stage == "postcheck_plus" and terminal != "plus_confirmed"
    ):
        return "plus_recheck_failed"
    if (
        code.startswith("api_task_")
        and any(value in code for value in ("failed", "rejected", "cancelled", "canceled"))
    ) or code in {
        "api_payment_failed",
        "api_payment_rejected",
        "api_payment_cancelled",
        "api_payment_canceled",
    }:
        return "payment_failed"
    if (
        code in {"api_payment_expired", "api_task_expired"}
        or "link_expired" in code
        or (terminal == "timed_out" and "link" in code)
        or (remote_status == "expired" and terminal != "plus_confirmed")
        or _link_is_expired(link_expires_at, now=normalized_now)
    ):
        return "link_expired"
    if code in {
        "api_checkout_extraction_failed",
        "upi_link_extraction_failed",
        "checkout_extraction_failed",
    } or bridge_code in {
        "api_checkout_extraction_failed",
        "upi_link_extraction_failed",
        "checkout_extraction_failed",
    }:
        # Legacy runs may retain a Foarge ``awaiting_checkout`` status even
        # though checkout generation failed and no payment link ever existed.
        # The extraction failure is stronger evidence than that stale remote
        # queue status, so it must not be exposed as ``paying``.
        return "link_failed"
    if (
        terminal in {"unknown", "uncertain"}
        or stage in {"payment_uncertain", "bridge_uncertain", "terminal_unknown"}
        or code in {
            "api_network_error",
            "api_payment_timeout",
            "api_queue_timeout",
            "api_payment_callback_missing",
            "api_payment_callback_mismatch",
            "api_payment_terminal_unknown",
            "at_plan_unknown",
            "preflight_uncertain",
        }
        or "uncertain" in code
    ):
        return "uncertain"
    if status == "cancelled" or terminal == "cancelled":
        return "cancelled"
    if terminal == "not_eligible" or code == "at_not_free" or "not_eligible" in code or "not_free" in code:
        return "not_eligible"
    if terminal == "link_ready" and status == "succeeded":
        return "link_ready"
    if terminal == "link_ready" or stage in {
        "link_ready",
        "terminal_link_ready",
        "countdown",
        "waiting_payment",
    }:
        return "waiting_payment"
    if status in {"queued", "pending", "claimed"} or stage in {"created", "queued"}:
        return "queued"
    if stage in {"registering", "credential_ready"}:
        return "registering"
    if stage.startswith("preflight") or stage in {"free_precheck", "precheck_free", "free_preflight"}:
        return "free_preflight"
    if stage in {"extracting", "extracting_link", "checkout", "promotion", "provider", "generate_link"}:
        return "extracting_link"
    # Foarge reserves a payment slot before checkout extraction starts.  A
    # queued/awaiting_checkout task is therefore evidence of orchestration,
    # not evidence that the UPI link has reached the payment step.
    if (
        not checkout_received
        and not link_present
        and remote_status in {"queued", "awaiting_checkout", "pending", "assigned"}
    ):
        return "extracting_link"
    if stage in {"postflight_checking", "postcheck_plus", "plus_rechecking", "plus_confirmed"}:
        return "plus_rechecking"
    if stage in {
        "api_payment",
        "paid_remote",
        "payment_uncertain",
        "bridge_terminal",
        "bridge_uncertain",
    } or remote_status in {"queued", "awaiting_checkout", "pending", "assigned", "processing"}:
        return "paying"
    if status == "succeeded":
        return "completed"
    if status in {"failed", "interrupted"}:
        return "link_failed"
    return "queued"
