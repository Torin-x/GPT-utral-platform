from __future__ import annotations

import base64
import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Callable


FOARGE_REMOTE_SUCCESS = {"completed", "succeeded", "paid", "payment_verified"}
FOARGE_REMOTE_FAILURE = {"cancelled", "canceled", "expired", "failed", "rejected"}
FOARGE_LOCAL_SUCCESS = {"paid"}
FOARGE_LOCAL_FAILURE = {"cancelled", "canceled", "expired", "failed", "rejected"}


class UpiWorkflowError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        stage: str,
        terminal: str = "failed",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code or "upi_workflow_failed")
        self.stage = str(stage or "upi")
        self.terminal = str(terminal or "failed")
        self.details = dict(details or {})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _timestamp(value: Any) -> float | None:
    if isinstance(value, datetime):
        return _as_utc(value).timestamp()
    text = str(value or "").strip()
    if not text:
        return None
    try:
        numeric = float(text)
    except (TypeError, ValueError):
        numeric = math.nan
    if math.isfinite(numeric) and numeric > 0:
        return numeric / 1000 if numeric >= 1e12 else numeric
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _as_utc(parsed).timestamp()


def _nested_dict(value: Any, key: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    nested = value.get(key)
    return dict(nested) if isinstance(nested, dict) else {}


def _link_and_expiry(payload: dict[str, Any]) -> tuple[str, Any]:
    checkout = _nested_dict(payload, "checkout")
    extraction = _nested_dict(payload, "extraction")
    fields = _nested_dict(payload, "fields")
    checkout_fields = _nested_dict(checkout, "fields")
    extraction_fields = _nested_dict(extraction, "fields")
    for container in (payload, checkout, extraction):
        nested = _nested_dict(container, "extraction")
        if nested:
            extraction = nested
            extraction_fields = _nested_dict(nested, "fields")

    link = ""
    for candidate in (
        payload.get("link"),
        payload.get("url"),
        payload.get("upi_url"),
        fields.get("hosted_instructions_url"),
        checkout.get("link"),
        checkout_fields.get("hosted_instructions_url"),
        extraction.get("link"),
        extraction.get("upi_url"),
        extraction_fields.get("hosted_instructions_url"),
    ):
        text = str(candidate or "").strip()
        if text:
            link = text
            break

    expiry: Any = ""
    for candidate in (
        payload.get("expires_at"),
        payload.get("qr_expires_at"),
        fields.get("expires_at"),
        checkout.get("expires_at"),
        checkout_fields.get("expires_at"),
        extraction.get("expires_at"),
        extraction.get("qr_expires_at"),
        extraction_fields.get("expires_at"),
    ):
        if candidate not in (None, ""):
            expiry = candidate
            break
    return link, expiry


def extract_link_window(
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
    max_window_seconds: float = 300.0,
) -> dict[str, Any]:
    current = _as_utc(now or _utcnow())
    link, raw_expiry = _link_and_expiry(dict(payload or {}))
    if not link.startswith("https://"):
        raise UpiWorkflowError(
            "UPI 提链结果缺少有效 HTTPS 链接",
            code="upi_link_missing",
            stage="link_ready",
        )

    source_timestamp = _timestamp(raw_expiry)
    if source_timestamp is not None and source_timestamp <= current.timestamp():
        raise UpiWorkflowError(
            "UPI 链接在返回时已经过期",
            code="upi_link_expired",
            stage="link_ready",
            terminal="timed_out",
            details={"link_expires_at": raw_expiry},
        )
    window_seconds = max(1.0, float(max_window_seconds or 300.0))
    deadline_timestamp = (
        source_timestamp
        if source_timestamp is not None
        else current.timestamp() + window_seconds
    )
    deadline = datetime.fromtimestamp(deadline_timestamp, tz=timezone.utc)
    return {
        "link": link,
        "extracted_at": _iso(current),
        "source_link_expires_at": (
            _iso(datetime.fromtimestamp(source_timestamp, tz=timezone.utc))
            if source_timestamp is not None
            else ""
        ),
        "link_expires_at": _iso(deadline),
        "deadline_at": _iso(deadline),
        "deadline_source": "stripe_instructions" if source_timestamp is not None else "fallback_5m",
        "expiry_source": str(payload.get("expiry_source") or "").strip() or (
            "checkout_fields" if source_timestamp is not None else "fallback_5m"
        ),
        "max_window_seconds": int(window_seconds),
        "remaining_seconds": max(0, int(deadline_timestamp - current.timestamp())),
        "link_remaining_seconds": max(0, int(deadline_timestamp - current.timestamp())),
    }


def _normalized_status(value: Any) -> str:
    return str(value or "").strip().lower()


@dataclass(slots=True)
class UpiBridgeEvidence:
    payment_updates: list[dict[str, Any]] = field(default_factory=list)
    terminal_payment_callback: dict[str, Any] | None = None
    checkout_event: dict[str, Any] | None = None
    error_event: dict[str, Any] | None = None

    def record(self, event: dict[str, Any]) -> None:
        event_type = _normalized_status(event.get("type"))
        if event_type == "checkout":
            self.checkout_event = dict(event)
            return
        if event_type == "error":
            self.error_event = {
                "error_type": str(event.get("error_type") or ""),
                "error_code": str(event.get("error_code") or ""),
                "status_code": event.get("status_code"),
                "task_id": str(event.get("task_id") or ""),
                "task": dict(event.get("task") or {}) if isinstance(event.get("task"), dict) else {},
                "message": str(event.get("message") or "")[:1000],
            }
            return
        if event_type != "payment":
            return
        update = event.get("update")
        if not isinstance(update, dict):
            return
        public = {
            "job_id": str(update.get("job_id") or ""),
            "status": _normalized_status(update.get("status")),
            "remote_status": _normalized_status(update.get("remote_status")),
            "provider": _normalized_status(update.get("provider")),
            "message": str(update.get("message") or "")[:500],
        }
        self.payment_updates.append(public)
        self.payment_updates = self.payment_updates[-50:]
        if (
            public["status"] in FOARGE_LOCAL_SUCCESS | FOARGE_LOCAL_FAILURE
            or public["remote_status"] in FOARGE_REMOTE_SUCCESS | FOARGE_REMOTE_FAILURE
        ):
            self.terminal_payment_callback = public

    def serialize(self) -> dict[str, Any]:
        latest = dict(self.payment_updates[-1]) if self.payment_updates else {}
        terminal = dict(self.terminal_payment_callback or {})
        return {
            "payment_update_count": len(self.payment_updates),
            "latest_payment_update": latest,
            "terminal_payment_callback": terminal,
            "payment_task_id": str(
                terminal.get("job_id")
                or latest.get("job_id")
                or (self.error_event or {}).get("task_id")
                or ""
            ),
            "remote_status": str(
                terminal.get("remote_status") or latest.get("remote_status") or ""
            ),
            "checkout_received": bool(self.checkout_event),
            "bridge_error": dict(self.error_event or {}),
        }


_AMBIGUOUS_POST_CHECK_CODES = {
    "network_error",
    "payment_timeout",
    "api_payment_callback_missing",
    "api_payment_callback_mismatch",
    "api_payment_result_invalid",
    "api_payment_result_missing",
    "api_payment_terminal_unknown",
}


def should_poll_plus_subscription(
    payment: Any,
    evidence: UpiBridgeEvidence,
    *,
    bridge_error: Exception | None = None,
) -> bool:
    """Only poll AT Plus when payment succeeded or may have been submitted."""
    terminal = dict(evidence.terminal_payment_callback or {})
    terminal_status = _normalized_status(terminal.get("status"))
    terminal_remote = _normalized_status(terminal.get("remote_status"))
    if terminal_status in FOARGE_LOCAL_FAILURE or terminal_remote in FOARGE_REMOTE_FAILURE:
        return False
    if terminal_status in FOARGE_LOCAL_SUCCESS or terminal_remote in FOARGE_REMOTE_SUCCESS:
        return True

    payment_data = dict(payment or {}) if isinstance(payment, dict) else {}
    payment_status = _normalized_status(payment_data.get("status"))
    payment_remote = _normalized_status(payment_data.get("remote_status"))
    if payment_status in FOARGE_LOCAL_FAILURE or payment_remote in FOARGE_REMOTE_FAILURE:
        return False
    if payment_status in FOARGE_LOCAL_SUCCESS or payment_remote in FOARGE_REMOTE_SUCCESS:
        return True

    if bridge_error is None or not evidence.checkout_event:
        return False
    error_code = _normalized_status((evidence.error_event or {}).get("error_code"))
    return error_code in _AMBIGUOUS_POST_CHECK_CODES


def validate_foarge_terminal(
    payment: Any,
    evidence: UpiBridgeEvidence,
) -> dict[str, Any]:
    if not isinstance(payment, dict):
        raise UpiWorkflowError(
            "Foarge 支付结果缺失",
            code="api_payment_result_missing",
            stage="api_payment",
            terminal="unknown",
        )
    job_id = str(payment.get("job_id") or payment.get("task_id") or "").strip()
    local_status = _normalized_status(payment.get("status"))
    remote_status = _normalized_status(payment.get("remote_status"))
    provider = _normalized_status(payment.get("provider"))
    summary = {
        "job_id": job_id,
        "status": local_status,
        "remote_status": remote_status,
        "provider": provider,
    }
    if local_status in FOARGE_LOCAL_FAILURE or remote_status in FOARGE_REMOTE_FAILURE:
        raise UpiWorkflowError(
            f"Foarge 支付终态为 {remote_status or local_status}",
            code=f"api_payment_{remote_status or local_status or 'failed'}",
            stage="api_payment",
            details=summary,
        )
    if not job_id or provider != "foarge":
        raise UpiWorkflowError(
            "Foarge 支付结果缺少任务标识或 provider",
            code="api_payment_result_invalid",
            stage="api_payment",
            terminal="unknown",
            details=summary,
        )
    if local_status not in FOARGE_LOCAL_SUCCESS or remote_status not in FOARGE_REMOTE_SUCCESS:
        raise UpiWorkflowError(
            f"Foarge 支付没有进入可接受终态：{remote_status or local_status or 'unknown'}",
            code="api_payment_terminal_unknown",
            stage="api_payment",
            terminal="unknown",
            details=summary,
        )

    callback = dict(evidence.terminal_payment_callback or {})
    if not callback:
        raise UpiWorkflowError(
            "Foarge 支付缺少终态回调",
            code="api_payment_callback_missing",
            stage="api_payment_callback",
            terminal="unknown",
            details=summary,
        )
    if (
        callback.get("job_id") != job_id
        or callback.get("status") not in FOARGE_LOCAL_SUCCESS
        or callback.get("remote_status") not in FOARGE_REMOTE_SUCCESS
        or callback.get("provider") != "foarge"
    ):
        raise UpiWorkflowError(
            "Foarge 返回终态与回调终态不一致",
            code="api_payment_callback_mismatch",
            stage="api_payment_callback",
            terminal="unknown",
            details={"result": summary, "callback": callback},
        )
    return {**summary, "callback_valid": True, "callback": callback}


def _jwt_account_id(token: str) -> str:
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return ""
    encoded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except Exception:
        return ""
    auth = payload.get("https://api.openai.com/auth") if isinstance(payload, dict) else {}
    if not isinstance(auth, dict):
        return ""
    return str(auth.get("chatgpt_account_id") or "").strip()


def verify_at_subscription(
    access_token: str,
    *,
    proxy: str = "",
    fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if fetcher is None:
        from platforms.chatgpt.payment import fetch_subscription_status_details

        fetcher = fetch_subscription_status_details
    account_id = _jwt_account_id(access_token)
    account = SimpleNamespace(
        access_token=str(access_token or "").strip(),
        chatgpt_account_id=account_id,
        id_token="",
        extra={"chatgpt_account_id": account_id} if account_id else {},
    )
    checked = fetcher(account, proxy=str(proxy or "").strip() or None)
    if not isinstance(checked, dict):
        raise UpiWorkflowError(
            "AT 套餐校验返回格式无效",
            code="subscription_check_invalid",
            stage="subscription_check",
            terminal="unknown",
        )
    plan = _normalized_status(checked.get("status"))
    if plan not in {"free", "plus", "team"}:
        plan = "unknown"
    return {
        "plan": plan,
        "source": str(checked.get("source") or ""),
        "account_id": account_id,
        "checked_at": _iso(_utcnow()),
    }


def require_free_subscription(check: dict[str, Any]) -> dict[str, Any]:
    plan = _normalized_status(check.get("plan"))
    if plan == "free":
        return dict(check)
    if plan in {"plus", "team"}:
        raise UpiWorkflowError(
            f"AT 当前套餐为 {plan}，只处理 Free 账号",
            code="at_not_free",
            stage="precheck_free",
            details=dict(check),
        )
    raise UpiWorkflowError(
        "AT 当前套餐无法确认，已停止提链",
        code="at_plan_unknown",
        stage="precheck_free",
        terminal="unknown",
        details=dict(check),
    )


def poll_plus_subscription(
    verifier: Callable[[], dict[str, Any]],
    *,
    timeout_seconds: float = 90.0,
    interval_seconds: float = 5.0,
    absolute_deadline: Any = "",
    should_cancel: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    started = clock()
    timeout_at = started + max(0.0, float(timeout_seconds or 0.0))
    absolute = _timestamp(absolute_deadline)
    deadline = min(timeout_at, absolute) if absolute is not None else timeout_at
    attempts = 0
    errors: list[str] = []
    last: dict[str, Any] = {"plan": "unknown", "source": ""}
    while True:
        if should_cancel and should_cancel():
            raise UpiWorkflowError(
                "任务在 Plus 复检阶段被取消",
                code="user_cancelled",
                stage="postcheck_plus",
                terminal="cancelled",
            )
        attempts += 1
        try:
            checked = verifier()
            last = dict(checked or {})
            if _normalized_status(last.get("plan")) == "plus":
                return {**last, "verified": True, "attempts": attempts, "errors": errors[-3:]}
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}"[:500])
            last = {"plan": "unknown", "source": "", "error": errors[-1]}
        now = clock()
        if now >= deadline:
            break
        wait_seconds = min(max(0.0, float(interval_seconds or 0.0)), max(0.0, deadline - now))
        if wait_seconds <= 0:
            break
        sleep(wait_seconds)

    plan = _normalized_status(last.get("plan"))
    return {
        **last,
        "plan": plan if plan in {"free", "plus", "team"} else "unknown",
        "verified": False,
        "attempts": attempts,
        "errors": errors[-3:],
        "timed_out": True,
    }


def reconcile_payment_and_subscription(
    *,
    payment: Any,
    evidence: UpiBridgeEvidence,
    postcheck: dict[str, Any],
    bridge_error: Exception | None = None,
) -> dict[str, Any]:
    api_validation: dict[str, Any] | None = None
    api_error: UpiWorkflowError | None = None
    if bridge_error is not None:
        text = str(bridge_error or "")
        bridge_detail = dict(evidence.error_event or {})
        bridge_code = str(bridge_detail.get("error_code") or "").strip()
        timed_out = "超时" in text or "timeout" in text.lower() or bridge_code.endswith("_timeout")
        uncertain = bridge_code in {"network_error", "payment_timeout", "queue_timeout"}
        api_error = UpiWorkflowError(
            f"Foarge 支付流程异常：{text}",
            code=(
                f"api_{bridge_code}"
                if bridge_code
                else "api_payment_timeout"
                if timed_out
                else "api_payment_bridge_failed"
            ),
            stage="api_payment",
            terminal="timed_out" if timed_out else "unknown" if uncertain else "failed",
            details={"bridge_error": bridge_detail},
        )
    else:
        try:
            api_validation = validate_foarge_terminal(payment, evidence)
        except UpiWorkflowError as exc:
            api_error = exc

    plus_verified = bool(postcheck.get("verified")) and _normalized_status(postcheck.get("plan")) == "plus"
    if plus_verified:
        return {
            "ok": True,
            "terminal": "plus_confirmed",
            "payment_state": "paid_remote" if api_validation is not None else "api_inconsistent",
            "subscription_state": "plus_confirmed",
            "api_terminal_valid": api_validation is not None,
            "api": api_validation or {
                "error_code": api_error.code if api_error else "api_payment_unknown",
                "error": str(api_error or "Foarge 状态未知"),
            },
            "postcheck": dict(postcheck),
            "reconciliation": (
                "api_and_at_plus_confirmed"
                if api_validation is not None
                else "at_plus_authoritative_api_inconsistent"
            ),
        }
    if _normalized_status(postcheck.get("plan")) == "free":
        if api_error is not None:
            raise api_error
        raise UpiWorkflowError(
            "Foarge 已返回支付成功，但 AT 复检仍为 Free",
            code="plus_not_confirmed",
            stage="postcheck_plus",
            terminal="timed_out" if postcheck.get("timed_out") else "failed",
            details={"api": api_validation or {}, "postcheck": dict(postcheck)},
        )
    raise UpiWorkflowError(
        "支付结束后无法确认 AT 是否已变为 Plus",
        code="plus_verification_unknown",
        stage="postcheck_plus",
        terminal="unknown",
        details={
            "api": api_validation or {
                "error_code": api_error.code if api_error else "api_payment_unknown"
            },
            "postcheck": dict(postcheck),
        },
    )


class UpiStateRecorder:
    def __init__(
        self,
        *,
        persist: Callable[[dict[str, Any], str], None] | None = None,
        emit: Callable[[str, str, dict[str, Any]], None] | None = None,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.persist = persist or (lambda _state, _stage: None)
        self.emit = emit or (lambda _stage, _message, _detail: None)
        self.now = now
        self.state: dict[str, Any] = {
            "version": 1,
            "current_stage": "created",
            "terminal": "",
            "history": [],
            "precheck": {},
            "link_window": {},
            "bridge_evidence": {},
            "payment_verification": {},
            "postcheck": {},
            "payment_task_id": "",
            "remote_status": "",
            "link_expires_at": "",
            "link_remaining_seconds": 0,
            "preflight_plan": "",
            "postflight_plan": "",
        }

    def _sync_summary_fields(self) -> None:
        precheck = dict(self.state.get("precheck") or {})
        postcheck = dict(self.state.get("postcheck") or {})
        link_window = dict(self.state.get("link_window") or {})
        bridge = dict(self.state.get("bridge_evidence") or {})
        self.state["preflight_plan"] = str(
            precheck.get("plan") or self.state.get("preflight_plan") or ""
        )
        self.state["postflight_plan"] = str(
            postcheck.get("plan") or self.state.get("postflight_plan") or ""
        )
        self.state["link_expires_at"] = str(
            link_window.get("link_expires_at") or self.state.get("link_expires_at") or ""
        )
        self.state["link_remaining_seconds"] = int(
            link_window.get("link_remaining_seconds")
            or link_window.get("remaining_seconds")
            or self.state.get("link_remaining_seconds")
            or 0
        )
        self.state["payment_task_id"] = str(
            bridge.get("payment_task_id") or self.state.get("payment_task_id") or ""
        )
        self.state["remote_status"] = str(
            bridge.get("remote_status") or self.state.get("remote_status") or ""
        )

    def transition(
        self,
        stage: str,
        message: str,
        *,
        detail: dict[str, Any] | None = None,
        terminal: str = "",
    ) -> dict[str, Any]:
        existing_terminal = str(self.state.get("terminal") or "")
        if existing_terminal:
            if terminal and str(terminal) != existing_terminal:
                raise RuntimeError(
                    f"UPI terminal state is immutable: {existing_terminal} -> {terminal}"
                )
            return self.snapshot()
        timestamp = _iso(self.now())
        normalized_stage = str(stage or "upi")
        entry = {"stage": normalized_stage, "at": timestamp, "message": str(message or "")}
        if detail:
            entry["detail"] = dict(detail)
        self.state["current_stage"] = normalized_stage
        self.state["updated_at"] = timestamp
        if terminal:
            self.state["terminal"] = str(terminal)
        history = list(self.state.get("history") or [])
        history.append(entry)
        self.state["history"] = history[-80:]
        self._sync_summary_fields()
        snapshot = self.snapshot()
        self.persist(snapshot, normalized_stage)
        self.emit(normalized_stage, str(message or ""), dict(detail or {}))
        return snapshot

    def set_evidence(self, key: str, value: dict[str, Any], *, stage: str, message: str) -> None:
        self.state[str(key)] = dict(value or {})
        self.transition(stage, message, detail=dict(value or {}))

    def fail(self, error: UpiWorkflowError) -> None:
        self.state["error"] = {
            "code": error.code,
            "message": str(error),
            "stage": error.stage,
            "terminal": error.terminal,
            "details": dict(error.details),
        }
        self.transition(
            f"terminal_{error.terminal}",
            str(error),
            detail=self.state["error"],
            terminal=error.terminal,
        )

    def snapshot(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.state, ensure_ascii=False, default=str))
