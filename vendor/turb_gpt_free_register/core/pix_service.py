"""Batch orchestration for PIX extraction from registered accounts."""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from core import db, foarge_payment, pix_store, subscription_status, upi_worker
from core.foarge_client import FoargeClient, FoargeError
from core.pix_cdk import PixCdkError, check_cdk_status, run_extraction
from core.pix_payment import PixPaymentError, run_payment
from core.pix_trial import PixJobConfig, generate_pix_trial, parse_proxy_pool


_ROOT = Path(__file__).resolve().parent.parent
_RESULTS_FILE = _ROOT / "PIX提炼结果.json"
_LOCK = threading.RLock()
_BATCHES: dict[str, dict[str, Any]] = {}
_MAX_LOG_LINES = 400
_MAX_BATCHES = 100
# UPI preflight filters expired/paid accounts before they consume a full
# checkout. It uses the account's reserved Checkout proxy when available.
_UPI_PREFLIGHT_ENABLED = True


class _DynamicUpiGate:
    def __init__(self, limit: int) -> None:
        self._condition = threading.Condition()
        self._active = 0
        self._limit = upi_worker.normalize_max_workers(limit)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()

    def acquire(self) -> None:
        with self._condition:
            while self._active >= self._limit:
                self._condition.wait(timeout=0.5)
            self._active += 1

    def release(self) -> None:
        with self._condition:
            self._active = max(0, self._active - 1)
            self._condition.notify_all()

    def set_limit(self, limit: int) -> None:
        with self._condition:
            self._limit = upi_worker.normalize_max_workers(limit)
            self._condition.notify_all()

    @property
    def limit(self) -> int:
        with self._condition:
            return self._limit


_UPI_EXTRACTION_GATE = _DynamicUpiGate(upi_worker.HARD_MAX_WORKERS)
_FOARGE_FLOW_GATE = _DynamicUpiGate(upi_worker.HARD_MAX_WORKERS)
_CODEX_IN_FLIGHT: set[str] = set()
_CODEX_LOCK = threading.Lock()
_LOCAL_PROXY_ATTEMPTS = 5
_CODEX_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="pix-codex")


class _CdkQueue:
    """Keep extraction CDKs in memory and never persist their plaintext."""

    def __init__(self, cdks: list[str]) -> None:
        self._items = deque(cdks)
        self._lock = threading.Lock()

    def pop(self) -> str:
        with self._lock:
            return self._items.popleft() if self._items else ""


def _prepare_cdk_pool(cdks: list[str], required: int) -> tuple[list[str], dict[str, int]]:
    unique_cdks: list[str] = []
    seen: set[str] = set()
    for raw in cdks:
        value = str(raw or "").strip()
        if value and value not in seen:
            seen.add(value)
            unique_cdks.append(value)
    if not unique_cdks:
        raise ValueError("请填写至少一个提链 CDK")

    usable: list[dict[str, Any]] = []
    for index, cdk in enumerate(unique_cdks, start=1):
        try:
            body = check_cdk_status(cdk)
        except PixCdkError as exc:
            raise ValueError(f"第 {index} 个 CDK 余额查询失败：{exc.message}") from exc
        info = body.get("cdk") if isinstance(body.get("cdk"), dict) else {}
        if not info.get("valid"):
            continue
        balance = max(0, int(info.get("balance") or 0))
        if balance <= 0:
            continue
        usable.append({"cdk": cdk, "remaining": balance})

    total_balance = sum(int(entry["remaining"]) for entry in usable)
    if total_balance < required:
        raise ValueError(
            f"CDK 池可用额度不足：需要 {required} 次，当前 {len(usable)} 个可用 CDK 共剩 {total_balance} 次"
        )

    assignments: list[str] = []
    while len(assignments) < required:
        for entry in usable:
            if int(entry["remaining"]) <= 0:
                continue
            assignments.append(str(entry["cdk"]))
            entry["remaining"] = int(entry["remaining"]) - 1
            if len(assignments) >= required:
                break
    return assignments, {
        "input_codes": len(unique_cdks),
        "usable_codes": len(usable),
        "balance_total": total_balance,
        "assigned_jobs": required,
    }


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _public_batch(batch: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(batch, ensure_ascii=False))


def _save_locked() -> None:
    payload = list(_BATCHES.values())[-_MAX_BATCHES:]
    tmp = _RESULTS_FILE.with_suffix(_RESULTS_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_RESULTS_FILE)


def _load() -> None:
    if not _RESULTS_FILE.is_file():
        return
    try:
        payload = json.loads(_RESULTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, list):
        return
    for raw in payload[-_MAX_BATCHES:]:
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        batch = dict(raw)
        if batch.get("status") in {"queued", "running", "paying", "codex_retrying"}:
            batch["status"] = "interrupted"
            batch["finished_at"] = _now()
            for item in batch.get("items") or []:
                if item.get("status") in {
                    "queued", "prechecking", "running", "paying", "plus", "codex_retrying",
                }:
                    item["status"] = "interrupted"
                    item["error"] = "Web 服务重启，任务已中断"
                    item["finished_at"] = _now()
        _BATCHES[str(batch["id"])] = batch


_load()


def _append_log(batch_id: str, account_id: int, message: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {message}"
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        item = next((x for x in batch["items"] if x["account_id"] == account_id), None)
        if not item:
            return
        item["logs"].append(line)
        if len(item["logs"]) > _MAX_LOG_LINES:
            item["logs"] = item["logs"][-_MAX_LOG_LINES:]


def _upi_terminal_status(exc: Exception | str, logs: list[str] | None = None) -> str:
    evidence = "\n".join([str(exc or ""), *[str(line or "") for line in (logs or [])]]).lower()
    if any(marker in evidence for marker in (
        "[auth_invalidated]",
        "token_invalidated",
        "token_revoked",
        "authentication token has been invalidated",
        "invalidated oauth token",
    )):
        return "banned"
    if "[already_paid]" in evidence or "user is already paid" in evidence:
        return "already_paid"
    if (
        "[promotion_ineligible]" in evidence
        or "金额不符合要求" in evidence
        and "allowed=0" in evidence
    ):
        return "promo_ineligible"
    if any(marker in evidence for marker in (
        "[promotion_invalidated]",
        "invalid_promotion",
    )):
        return "promo_invalid"
    if "[trial_declined]" in evidence:
        return "trial_declined"
    if "[risk_blocked]" in evidence:
        return "risk_blocked"
    return ""


def _account_upi_attempt_block(account: dict[str, Any]) -> str:
    retryable_payment_statuses = {
        "expired", "cancelled", "canceled", "failed", "rejected",
    }
    workflow_status = str(account.get("upi_status_override") or "").strip().lower()
    if workflow_status in {"banned", "already_paid"}:
        return f"账号已有 UPI 终态 {workflow_status}，请先人工检查并清除状态"

    payment_status = str(account.get("upi_payment_status") or "").strip().lower()
    payment_url = str(account.get("upi_payment_url") or "").strip()
    # A stale link is expected after an expired/cancelled payment. It must not
    # prevent a fresh checkout from being extracted for the same account.
    if (payment_url and payment_status not in retryable_payment_statuses) or payment_status in {
        "extracted", "awaiting_payment", "processing", "paid", "succeeded",
        "queued", "pending", "assigned", "refresh_required", "refreshing",
    }:
        return "账号已有 UPI 提链或支付记录，不再创建新 Checkout"

    account_id = int(account.get("id") or 0)
    with _LOCK:
        for batch in _BATCHES.values():
            if str(batch.get("extract_mode") or "") != "upi":
                continue
            item = next(
                (
                    entry for entry in (batch.get("items") or [])
                    if int(entry.get("account_id") or 0) == account_id
                ),
                None,
            )
            if not item:
                continue
            status = str(item.get("status") or "").strip().lower()
            if status in {
                "queued", "prechecking", "running", "paying", "plus",
                "codex_retrying", "extracted", "success", "awaiting_cdk",
            } or (
                _payment_link(item)
                and status not in {
                    "error", "interrupted", "payment_failed", "payment_uncertain",
                    "cancelled", "expired", "failed",
                }
            ):
                return f"账号已存在 UPI 批次 {batch.get('id')}，不再重复提链"
    return ""


def _preflight_upi_account(
    batch_id: str,
    account: dict[str, Any],
    checkout_proxy: str = "",
    remote_check: bool = True,
) -> dict[str, Any]:
    account_id = int(account["id"])
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        item = next(
            (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
            None,
        )
        if item is None:
            return {"should_run": False, "subscription_update": None}
        if item.get("cancel_requested") or item.get("status") == "cancelled":
            _mark_item_cancelled_locked(item, "用户已取消排队中的提链任务")
            _save_locked()
            return {"should_run": False, "subscription_update": None}
        item["status"] = "prechecking"
        item["error"] = None
        _save_locked()
    _append_log(batch_id, account_id, "提链前检查 Access Token 和当前订阅")

    try:
        if not remote_check:
            subscription_status.validate_access_token(
                str(account.get("access_token") or "").strip()
            )
            local_plan = str(account.get("plan_type") or "free").strip().lower()
            local_active = local_plan not in {"", "free"}
            subscription_update = {
                "account_id": account_id,
                "plan_type": local_plan or "free",
                "raw_plan": local_plan or "free",
                "active": local_active,
            }
            if local_active:
                db.update_account_workflow_status(account_id, "upi", "already_paid")
                with _LOCK:
                    item["status"] = "already_paid"
                    item["error"] = f"账号已有有效订阅：{local_plan}"
                    item["finished_at"] = _now()
                    _save_locked()
                _append_log(batch_id, account_id, "本地订阅记录显示账号已付费，跳过 UPI 提链")
                return {"should_run": False, "subscription_update": subscription_update}
            _append_log(batch_id, account_id, "Token 本地有效期预检通过；代理链模式下跳过直连订阅请求")
            with _LOCK:
                item["status"] = "queued"
                item["error"] = None
                _save_locked()
            return {"should_run": True, "subscription_update": subscription_update}

        result = subscription_status.verify_subscription(
            str(account.get("access_token") or "").strip(),
            timeout=10.0,
            proxy=str(checkout_proxy or "").strip(),
        )
        subscription_update = {
            "account_id": account_id,
            "plan_type": str(result.get("plan_type") or ""),
            "raw_plan": str(result.get("raw_plan") or ""),
            "active": bool(result.get("active")),
        }
        active = bool(result.get("active"))
        plan_type = str(result.get("plan_type") or "").strip().lower()
        if active or plan_type not in {"", "free"}:
            db.update_account_workflow_status(account_id, "upi", "already_paid")
            with _LOCK:
                item["status"] = "already_paid"
                item["error"] = f"账号已有有效订阅：{plan_type or 'active'}"
                item["finished_at"] = _now()
                _save_locked()
            _append_log(batch_id, account_id, "订阅检查显示账号已有有效订阅，跳过 UPI 提链")
            return {"should_run": False, "subscription_update": subscription_update}
        if str(account.get("upi_status_override") or "").strip().lower() == "already_paid":
            db.update_account_workflow_status(account_id, "upi", "")
        _append_log(batch_id, account_id, "订阅检查通过：当前为 Free，可继续提链")
    except subscription_status.SubscriptionStatusError as exc:
        subscription_update = {"account_id": account_id, "error": str(exc)}
        if exc.error_code in {"unauthorized", "token_expired", "invalid_token"}:
            db.update_account_workflow_status(account_id, "upi", "banned")
            with _LOCK:
                item["status"] = "banned"
                item["error"] = str(exc)
                item["finished_at"] = _now()
                _save_locked()
            _append_log(batch_id, account_id, "Access Token 已失效，账号已标记为被封禁")
            return {"should_run": False, "subscription_update": subscription_update}
        _append_log(batch_id, account_id, f"订阅预检暂时失败，继续提链：[{exc.error_code}] {exc}")

    with _LOCK:
        item["status"] = "queued"
        item["error"] = None
        _save_locked()
    return {"should_run": True, "subscription_update": subscription_update}


def _payment_link(item: dict[str, Any]) -> str:
    result = item.get("result") if isinstance(item.get("result"), dict) else {}
    fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
    return str(fields.get("hosted_instructions_url") or "").strip()


def _payment_blocks_new_attempt(item: dict[str, Any]) -> bool:
    payment = item.get("payment") if isinstance(item.get("payment"), dict) else {}
    status = str(payment.get("status") or "").strip().lower()
    return (
        item.get("status") == "paying"
        or bool(payment.get("uncertain"))
        or status in {"reserved", "submitting", "queued", "processing", "uncertain", "succeeded"}
    )


def _mark_awaiting_cdk(item: dict[str, Any]) -> None:
    already_waiting = (
        item.get("status") == "awaiting_cdk"
        and str((item.get("payment") or {}).get("status") or "") == "awaiting_cdk"
    )
    previous_finished_at = item.get("finished_at")
    item["status"] = "awaiting_cdk"
    item["payment"] = {
        "status": "awaiting_cdk",
        "message": "提链成功，等待可用支付 CDK",
    }
    item["error"] = None
    item["finished_at"] = previous_finished_at if already_waiting and previous_finished_at else _now()


def _refresh_batch_summary_locked(batch: dict[str, Any]) -> None:
    """Refresh counters without marking a batch complete while any item is active."""
    items = batch.get("items") or []
    statuses = [str(item.get("status") or "") for item in items]
    active_statuses = {
        "queued", "prechecking", "running", "cancelling", "paying", "plus", "codex_retrying",
    }
    good_statuses = {"extracted", "success"}
    non_error_terminal_statuses = {"already_paid"}
    pending_count = sum(
        status == "awaiting_cdk"
        or str((item.get("payment") or {}).get("status") or "") == "awaiting_cdk"
        for status, item in zip(statuses, items)
    )
    error_count = sum(
        status not in active_statuses | good_statuses | non_error_terminal_statuses | {"awaiting_cdk"}
        for status in statuses
    )

    batch["success_count"] = sum(status in good_statuses for status in statuses)
    batch["extraction_success_count"] = sum(bool(_payment_link(item)) for item in items)
    batch["payment_success_count"] = sum(
        (item.get("payment") or {}).get("status") in {"succeeded", "paid"}
        for item in items
    )
    batch["payment_pending_count"] = pending_count
    batch["codex_success_count"] = sum(
        (item.get("codex") or {}).get("status") == "success"
        for item in items
    )
    batch["cancelled_count"] = sum(status == "cancelled" for status in statuses)
    batch["error_count"] = error_count

    active = set(statuses) & active_statuses
    if active:
        if active & {"paying", "plus"}:
            batch["status"] = "paying"
        elif "codex_retrying" in active:
            batch["status"] = "codex_retrying"
        elif active & {"running", "cancelling"}:
            batch["status"] = "running"
        else:
            batch["status"] = "queued"
        batch["finished_at"] = None
    else:
        if statuses and all(status == "cancelled" for status in statuses):
            terminal_status = "cancelled"
        elif error_count:
            terminal_status = "completed_with_errors"
        elif pending_count:
            terminal_status = "completed_with_pending"
        else:
            terminal_status = "success"
        if batch.get("status") != terminal_status or not batch.get("finished_at"):
            batch["finished_at"] = _now()
        batch["status"] = terminal_status


def _item_cancel_requested(batch_id: str, account_id: int) -> bool:
    with _LOCK:
        batch = _BATCHES.get(str(batch_id))
        item = next(
            (
                entry
                for entry in (batch or {}).get("items", [])
                if int(entry.get("account_id") or 0) == int(account_id)
            ),
            None,
        )
        return bool(item and item.get("cancel_requested"))


def _mark_item_cancelled_locked(item: dict[str, Any], message: str) -> None:
    item["cancel_requested"] = True
    item["cancel_requested_at"] = item.get("cancel_requested_at") or _now()
    item["status"] = "cancelled"
    item["finished_at"] = _now()
    item["error"] = None
    item["cancel_message"] = str(message or "用户已取消排队任务")
    payment = item.get("payment") if isinstance(item.get("payment"), dict) else None
    if payment is not None and str(payment.get("status") or "") in {
        "queued", "awaiting_checkout", "cancelling",
    }:
        item["payment"] = {
            **payment,
            "status": "cancelled",
            "message": str(message or "用户已取消排队任务"),
            "finished_at": _now(),
        }
    remote_job = item.get("remote_job") if isinstance(item.get("remote_job"), dict) else None
    if remote_job is not None and str(remote_job.get("status") or "") in {
        "created", "queued", "pending", "cancelling",
    }:
        item["remote_job"] = {**remote_job, "status": "cancelled", "finished_at": _now()}


def _finish_item_cancelled(batch_id: str, account_id: int, message: str) -> None:
    with _LOCK:
        batch = _BATCHES.get(str(batch_id))
        if not batch:
            return
        item = next(
            (
                entry
                for entry in batch.get("items", [])
                if int(entry.get("account_id") or 0) == int(account_id)
            ),
            None,
        )
        if not item:
            return
        _mark_item_cancelled_locked(item, message)
        _refresh_batch_summary_locked(batch)
        _save_locked()


def _set_payment_update(batch_id: str, account_id: int, payment: dict[str, Any]) -> None:
    safe_payment = {
        key: payment.get(key)
        for key in (
            "job_id", "status", "error_code", "message", "attempts",
            "created_at", "updated_at", "finished_at", "uncertain", "provider", "remote_status",
        )
        if payment.get(key) is not None
    }
    # The remote service reports terminal success before _pay_item has persisted
    # the local Plus marker. Publish that terminal state only from _pay_item so
    # the UI cannot observe "paid" while the account record still says Free.
    if str(safe_payment.get("status") or "").strip().lower() in {"succeeded", "paid"}:
        return
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        item = next((x for x in batch["items"] if x["account_id"] == account_id), None)
        if not item:
            return
        cdk_sequence = (item.get("payment") or {}).get("cdk_sequence")
        if cdk_sequence is not None:
            safe_payment["cdk_sequence"] = cdk_sequence
        item["payment"] = safe_payment
        _save_locked()


def _set_extraction_update(batch_id: str, account_id: int, remote_job: dict[str, Any]) -> None:
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        item = next((x for x in batch["items"] if x["account_id"] == account_id), None)
        if not item:
            return
        item["remote_job"] = dict(remote_job)
        _save_locked()


def _set_codex_state(
    batch_id: str,
    account_id: int,
    *,
    status: str,
    message: str = "",
    result: dict[str, Any] | None = None,
) -> None:
    safe_result = None
    if isinstance(result, dict):
        safe_result = {
            key: result.get(key)
            for key in ("ok", "status", "message", "file_path", "callback_url")
            if result.get(key) is not None
        }
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        item = next((x for x in batch["items"] if x["account_id"] == account_id), None)
        if not item:
            return
        now = _now()
        previous = item.get("codex") if isinstance(item.get("codex"), dict) else {}
        started_at = previous.get("started_at")
        if status == "running":
            if previous.get("status") != "running":
                started_at = now
            finished_at = None
        else:
            finished_at = now if started_at else None
        item["codex"] = {
            "status": status,
            "message": message,
            "result": safe_result,
            "started_at": started_at,
            "finished_at": finished_at,
            "updated_at": now,
        }
        _save_locked()


def _run_codex_after_plus(batch_id: str, account_id: int, email: str) -> None:
    """Run a fresh Codex OAuth after the local account visibly becomes Plus."""
    normalized_email = str(email or "").strip()
    if not normalized_email:
        _set_codex_state(batch_id, account_id, status="failed", message="账号邮箱为空")
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = "codex_failed"
                item["error"] = "Plus 已成功，但账号邮箱为空，无法补跑 Codex"
                _save_locked()
        return

    with _CODEX_LOCK:
        if normalized_email in _CODEX_IN_FLIGHT:
            _set_codex_state(
                batch_id,
                account_id,
                status="skipped",
                message="该账号已有 Codex 补跑任务正在执行",
            )
            with _LOCK:
                batch = _BATCHES.get(batch_id)
                item = next(
                    (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
                    None,
                )
                if item:
                    item["status"] = "success"
                    _save_locked()
            return
        _CODEX_IN_FLIGHT.add(normalized_email)

    with _LOCK:
        batch = _BATCHES.get(batch_id)
        item = next(
            (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
            None,
        )
        if item:
            item["status"] = "codex_retrying"
            _save_locked()
    _set_codex_state(batch_id, account_id, status="running", message="Plus 已生效，正在补跑 Codex")
    _append_log(batch_id, account_id, "账号已显示 Plus，开始自动补跑 Codex")
    db.update_account_codex_status(normalized_email, "retrying", None)

    try:
        from core.codex_oauth import run_codex_oauth

        result = run_codex_oauth(normalized_email, force=True)
        result_status = str(result.get("status") or "failed")
        if result.get("ok"):
            db.update_account_codex_status(normalized_email, "success", None)
            _set_codex_state(
                batch_id,
                account_id,
                status="success",
                message=str(result.get("message") or "Codex 补跑成功"),
                result=result,
            )
            with _LOCK:
                batch = _BATCHES.get(batch_id)
                item = next(
                    (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
                    None,
                )
                if item:
                    item["status"] = "success"
                    _save_locked()
            _append_log(batch_id, account_id, "Codex 自动补跑成功")
            return

        message = str(result.get("message") or "Codex 补跑失败")
        db.update_account_codex_status(normalized_email, result_status, message)
        _set_codex_state(
            batch_id,
            account_id,
            status=result_status,
            message=message,
            result=result,
        )
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = "codex_failed"
                item["error"] = f"Plus 已成功，Codex 补跑失败：{message}"
                _save_locked()
        _append_log(batch_id, account_id, f"Codex 自动补跑失败：{message}")
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        db.update_account_codex_status(normalized_email, "failed", message)
        _set_codex_state(batch_id, account_id, status="failed", message=message)
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (x for x in (batch or {}).get("items", []) if x["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = "codex_failed"
                item["error"] = f"Plus 已成功，Codex 补跑异常：{message}"
                _save_locked()
        _append_log(batch_id, account_id, f"Codex 自动补跑异常：{message}")
    finally:
        with _CODEX_LOCK:
            _CODEX_IN_FLIGHT.discard(normalized_email)


def _refresh_async_batch(batch_id: str) -> None:
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        _refresh_batch_summary_locked(batch)
        _save_locked()


def _run_scheduled_codex(batch_id: str, account_id: int, email: str) -> None:
    try:
        _run_codex_after_plus(batch_id, account_id, email)
    finally:
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
                None,
            )
            if item and item.get("status") not in {"codex_retrying", "running"}:
                item["finished_at"] = item.get("finished_at") or _now()
        _refresh_async_batch(batch_id)


def _schedule_codex_after_plus(batch_id: str, account_id: int, email: str) -> None:
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        item = next(
            (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
            None,
        )
        if item:
            item["status"] = "codex_retrying"
            item["finished_at"] = None
            _save_locked()
    _CODEX_EXECUTOR.submit(_run_scheduled_codex, batch_id, account_id, email)


def _run_foarge_after_extraction(
    batch_id: str,
    account: dict[str, Any],
    checkout: dict[str, Any] | Callable[[], dict[str, Any]],
    settings: dict[str, Any],
    auto_codex: bool,
) -> None:
    account_id = int(account["id"])
    task_id = ""

    def log(message: str) -> None:
        _append_log(batch_id, account_id, message)

    def finish_cancelled(message: str) -> None:
        _finish_item_cancelled(batch_id, account_id, message)
        db.update_account_upi_result(
            account_id,
            status="cancelled",
            batch_id=batch_id,
            provider="foarge",
            payment_task_id=task_id or None,
            error=None,
        )
        log(message)

    def update_payment(payment: dict[str, Any]) -> None:
        nonlocal task_id
        task_id = str(payment.get("job_id") or task_id)
        _set_payment_update(batch_id, account_id, payment)
        db.update_account_upi_result(
            account_id,
            status=str(payment.get("status") or "processing"),
            batch_id=batch_id,
            provider="foarge",
            payment_task_id=task_id or None,
            error=None,
        )

    extract_checkout = checkout if callable(checkout) else lambda: dict(checkout)
    try:
        if _item_cancel_requested(batch_id, account_id):
            finish_cancelled("排队中的 Foarge 任务已取消")
            return
        client = FoargeClient(
            str(settings.get("foarge_credential") or ""),
            base_url=str(settings.get("foarge_api_base") or ""),
            timeout=5.0,
            max_retries=0,
            local_proxy=str(
                settings.get("local_proxy") or settings.get("upi_local_proxy") or ""
            ).strip(),
        )
        payment = foarge_payment.run_upi_payment(
            client,
            account_email=str(account.get("email") or "").strip(),
            access_token=str(account.get("access_token") or "").strip(),
            external_ref=f"{batch_id}-{account_id}",
            markup_cny=float(settings.get("foarge_markup_cny") or 0),
            extract_checkout=extract_checkout,
            on_checkout=lambda _checkout: None,
            on_update=update_payment,
            log=log,
            poll_interval=float(settings.get("foarge_poll_interval") or 10),
            queue_timeout=float(settings.get("foarge_queue_timeout") or 1800),
            payment_timeout=float(settings.get("foarge_payment_timeout") or 1800),
            existing_task_id=str(account.get("upi_payment_task_id") or "").strip(),
            should_cancel=lambda: _item_cancel_requested(batch_id, account_id),
        )
        task_id = str(payment.get("job_id") or task_id)
        # Foarge only reports a successful terminal state after its own payment
        # and Plus verification completes. Treat that server result as the
        # authoritative success signal; AT subscription checks remain an
        # independent/manual capability and must not downgrade a paid task.
        db.update_account_subscription_status(
            account_id,
            plan_type="plus",
            raw_plan="foarge_verified_plus",
            active=True,
        )
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = "success"
                item["payment"] = payment
                item["error"] = None
                item["finished_at"] = _now()
                _save_locked()
        db.update_account_upi_result(
            account_id,
            status="paid",
            batch_id=batch_id,
            provider="foarge",
            payment_task_id=task_id or None,
            error=None,
        )
        db.update_account_plan_status(account_id, "plus", payment_job_id=task_id or None)
        log("Foarge 已确认付款，账号已同步为 Plus")
        if auto_codex:
            _schedule_codex_after_plus(
                batch_id,
                account_id,
                str(account.get("email") or "").strip(),
            )
    except FoargeError as exc:
        if exc.error_code == "user_cancelled" or _item_cancel_requested(batch_id, account_id):
            finish_cancelled("排队中的 Foarge 任务已取消")
            return
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            current_item = next(
                (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
                None,
            )
            extraction_terminal_status = str(
                (current_item or {}).get("extraction_terminal_status") or ""
            )
        uncertain = exc.error_code in {"payment_timeout", "network_error"} and bool(task_id)
        status = (
            "uncertain"
            if uncertain
            else extraction_terminal_status
            if exc.error_code == "checkout_extraction_failed" and extraction_terminal_status
            else "expired"
            if exc.error_code in {"task_expired", "link_expired", "release_failed"}
            else "failed"
        )
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = (
                    "payment_uncertain"
                    if uncertain
                    else extraction_terminal_status
                    if exc.error_code == "checkout_extraction_failed" and extraction_terminal_status
                    else "expired"
                    if exc.error_code in {"task_expired", "link_expired", "release_failed"}
                    else "payment_failed"
                )
                item["payment"] = {
                    "job_id": task_id,
                    "status": status,
                    "provider": "foarge",
                    "error_code": exc.error_code,
                    "message": str(exc),
                    "uncertain": uncertain,
                }
                item["error"] = f"[{exc.error_code}] {exc}"
                item["finished_at"] = _now()
                _save_locked()
        db.update_account_upi_result(
            account_id,
            status=status,
            batch_id=batch_id,
            provider="foarge",
            payment_task_id=task_id or None,
            error=str(exc),
        )
        log(f"Foarge UPI 支付失败：{exc}")
    except Exception as exc:
        if _item_cancel_requested(batch_id, account_id):
            finish_cancelled("排队中的 Foarge 任务已取消")
            return
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            item = next(
                (entry for entry in (batch or {}).get("items", []) if entry["account_id"] == account_id),
                None,
            )
            if item:
                item["status"] = "payment_failed"
                item["payment"] = {
                    "job_id": task_id,
                    "status": "failed",
                    "provider": "foarge",
                    "error_code": "client_error",
                    "message": str(exc),
                    "uncertain": False,
                }
                item["error"] = f"Foarge 后台任务异常：{type(exc).__name__}: {exc}"
                item["finished_at"] = _now()
                _save_locked()
        db.update_account_upi_result(
            account_id,
            status="failed",
            batch_id=batch_id,
            provider="foarge",
            payment_task_id=task_id or None,
            error=str(exc),
        )
        log(f"Foarge 后台任务异常：{type(exc).__name__}: {exc}")
    finally:
        _refresh_async_batch(batch_id)


def _pay_item(
    batch_id: str,
    account_id: int,
    cdk: str,
    cdk_sequence: int | None = None,
    *,
    reservation_id: str | None = None,
    auto_codex: bool = False,
) -> None:
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        item = next((x for x in batch["items"] if x["account_id"] == account_id), None)
        if not item:
            return
        link = _payment_link(item)
        if not link.startswith("https://payments.stripe.com/qr/instructions/"):
            item["status"] = "error"
            item["error"] = "提链结果缺少有效 Stripe PIX 支付链接，CDK 未提交"
            item["finished_at"] = _now()
            _save_locked()
            if reservation_id:
                pix_store.release_payment_cdk(reservation_id)
            return
        item["status"] = "paying"
        item["payment"] = {"status": "submitting", "message": "正在提交 CDK 支付"}
        if cdk_sequence is not None:
            item["payment"]["cdk_sequence"] = cdk_sequence
        item["error"] = None
        batch["status"] = "paying"
        _save_locked()

    def log(message: str) -> None:
        _append_log(batch_id, account_id, message)

    payment_outcome = "uncertain"
    plan_updated = True
    release_reserved_cdk = False
    reservation_finalized = False
    try:
        payment = run_payment(
            cdk,
            link,
            log=log,
            on_update=lambda update: _set_payment_update(batch_id, account_id, update),
        )
        with _LOCK:
            if cdk_sequence is not None:
                payment["cdk_sequence"] = cdk_sequence
            item["payment"] = payment
            if payment.get("status") == "succeeded":
                payment_outcome = "succeeded"
                item["status"] = "plus"
                item["error"] = None
                if account_id > 0:
                    plan_updated = db.update_account_plan_status(
                        account_id,
                        "plus",
                        payment_job_id=str(payment.get("job_id") or "") or None,
                    )
                log("CDK 支付成功")
            else:
                payment_outcome = str(payment.get("status") or "failed")
                release_reserved_cdk = payment_outcome in {"failed", "rejected_amount"}
                item["status"] = "payment_failed"
                item["error"] = (
                    f"[{payment.get('error_code') or payment.get('status')}] "
                    f"{payment.get('message') or '支付失败'}"
                )
            item["finished_at"] = _now()
            _save_locked()
        if reservation_id:
            if release_reserved_cdk:
                reservation_finalized = pix_store.release_payment_cdk(reservation_id)
                if reservation_finalized:
                    log("支付未成功，CDK 已返回可用池")
            else:
                reservation_finalized = pix_store.consume_payment_cdk(
                    reservation_id,
                    payment_outcome,
                )
        if payment.get("status") == "succeeded":
            account = db.get_account(account_id) if account_id > 0 else None
            is_plus = bool(plan_updated) and (
                account is None
                or str(account.get("plan_type") or "plus").strip().lower() == "plus"
            )
            if not is_plus:
                with _LOCK:
                    item["status"] = "payment_failed"
                    item["error"] = "支付已成功，但本地账号状态未能更新为 Plus"
                    _save_locked()
                return
            if auto_codex:
                _schedule_codex_after_plus(
                    batch_id,
                    account_id,
                    str((account or {}).get("email") or item.get("email") or ""),
                )
            else:
                with _LOCK:
                    item["status"] = "success"
                    _save_locked()
    except PixPaymentError as exc:
        payment_outcome = "uncertain" if exc.uncertain else exc.code
        release_reserved_cdk = not exc.uncertain
        with _LOCK:
            item["status"] = "payment_failed"
            item["payment"] = {
                "status": "uncertain" if exc.uncertain else "failed",
                "error_code": exc.code,
                "message": exc.message,
                "uncertain": exc.uncertain,
            }
            if cdk_sequence is not None:
                item["payment"]["cdk_sequence"] = cdk_sequence
            item["error"] = str(exc)
            item["finished_at"] = _now()
            _save_locked()
        log(f"CDK 支付失败：{exc}")
    except Exception as exc:
        with _LOCK:
            item["status"] = "payment_failed"
            if payment_outcome == "succeeded":
                payment_state = dict(item.get("payment") or {})
                payment_state["status"] = "succeeded"
                payment_state["local_error"] = str(exc)
                item["payment"] = payment_state
                item["error"] = f"支付已成功，但本地后处理异常：{type(exc).__name__}: {exc}"
            elif release_reserved_cdk:
                payment_state = dict(item.get("payment") or {})
                payment_state.setdefault("status", payment_outcome)
                payment_state["local_error"] = str(exc)
                item["payment"] = payment_state
                item["error"] = f"支付未成功，且本地记录异常：{type(exc).__name__}: {exc}"
            else:
                payment_outcome = "uncertain"
                item["payment"] = {
                    "status": "uncertain",
                    "error_code": "client_error",
                    "message": str(exc),
                    "uncertain": True,
                }
                item["error"] = f"支付结果不确定：{type(exc).__name__}: {exc}"
            if cdk_sequence is not None:
                item["payment"]["cdk_sequence"] = cdk_sequence
            item["finished_at"] = _now()
            _save_locked()
        log(f"CDK 支付失败：{exc}")
    finally:
        if reservation_id and not reservation_finalized:
            if release_reserved_cdk:
                if pix_store.release_payment_cdk(reservation_id):
                    log("支付未成功，CDK 已返回可用池")
            else:
                pix_store.consume_payment_cdk(reservation_id, payment_outcome)


def _claim_cdk(
    batch_id: str,
    account_id: int,
    cdk_queue: _CdkQueue,
) -> tuple[str, int | None]:
    cdk = cdk_queue.pop()
    if not cdk:
        return "", None
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return "", None
        sequence = int(batch.get("cdk_submitted_count") or 0) + 1
        batch["cdk_submitted_count"] = sequence
        _save_locked()
    _append_log(batch_id, account_id, f"已领取第 {sequence} 个 CDK，开始远程提链")
    return cdk, sequence


def _run_account(
    batch_id: str,
    account: dict[str, Any],
    cdk_queue: _CdkQueue | None,
    extract_mode: str = "cdk_api",
    local_proxy: str = "",
    proxy_pool: str = "",
    auto_pay: bool = False,
    auto_codex: bool = False,
    proxy_indices: list[int] | None = None,
    proxy_pool_size: int = 0,
    upi_settings: dict[str, Any] | None = None,
) -> None:
    account_id = int(account["id"])
    foarge_slot_acquired = False
    if extract_mode == "upi" and auto_pay:
        _FOARGE_FLOW_GATE.acquire()
        foarge_slot_acquired = True
    with _LOCK:
        batch = _BATCHES[batch_id]
        item = next(x for x in batch["items"] if x["account_id"] == account_id)
        if item.get("cancel_requested") or item.get("status") == "cancelled":
            _mark_item_cancelled_locked(item, "用户已取消排队中的提链任务")
            _refresh_batch_summary_locked(batch)
            _save_locked()
            if foarge_slot_acquired:
                _FOARGE_FLOW_GATE.release()
            return
        item.setdefault("upi_stage", "queued" if extract_mode == "upi" else "")
        item.setdefault("upi_stage_history", [])
        item.setdefault("upi_failure_stage", "")
        item["status"] = "running"
        item["started_at"] = _now()
        batch["status"] = "running"
        _save_locked()

    def log(message: str) -> None:
        _append_log(batch_id, account_id, message)

    def upi_progress(stage: str, message: str) -> None:
        normalized_stage = str(stage or "upi_protocol").strip() or "upi_protocol"
        with _LOCK:
            if item.get("upi_stage") != normalized_stage:
                item["upi_stage"] = normalized_stage
                history = item.setdefault("upi_stage_history", [])
                history.append({"stage": normalized_stage, "at": _now()})
                item["upi_stage_history"] = history[-30:]
                _save_locked()

    def extract_upi() -> dict[str, Any]:
        settings = upi_settings or {}
        log("开始 UPI 协议提链：ChatGPT checkout → Stripe UPI → protocol confirm → approve")
        pools = {
            "checkout": str(settings.get("upi_checkout_proxy_pool") or "").strip(),
            "promotion": str(settings.get("upi_promotion_proxy_pool") or "").strip(),
            "provider": str(settings.get("upi_provider_proxy_pool") or "").strip(),
        }
        return upi_worker.run(
            {
                "account_id": account_id,
                "access_token": str(account.get("access_token") or "").strip(),
                "checkout_proxy": next(iter(pools["checkout"].splitlines()), ""),
                "promotion_proxy": next(iter(pools["promotion"].splitlines()), ""),
                "provider_proxy": next(iter(pools["provider"].splitlines()), ""),
                "checkout_proxy_pool": pools["checkout"],
                "promotion_proxy_pool": pools["promotion"],
                "provider_proxy_pool": pools["provider"],
                "local_proxy": str(settings.get("upi_local_proxy") or "").strip(),
                "billing_mode": str(settings.get("upi_billing_mode") or "trial"),
                "reuse_checkout_for_provider": bool(
                    settings.get("reuse_checkout_for_provider")
                ),
            },
            log=log,
            progress=upi_progress,
        )

    def mark_terminal_account_status(exc: Exception) -> str:
        status = _upi_terminal_status(exc, item.get("logs") or []) if extract_mode == "upi" else ""
        if not status and extract_mode != "upi":
            evidence = str(exc or "").lower()
            if any(marker in evidence for marker in ("token_invalidated", "token_revoked")):
                status = "banned"
        if not status:
            return ""
        status_kind = "upi" if extract_mode == "upi" else "pix"
        db.update_account_workflow_status(account_id, status_kind, status)
        labels = {
            "banned": "授权 Token 已失效，账号已标记为被封禁",
            "already_paid": "账号已有有效订阅，已标记为已有订阅",
            "promo_ineligible": "零元优惠未生效，账号已标记为优惠不可用",
            "promo_invalid": "零元优惠已失效，账号已停止继续提链",
            "trial_declined": "Stripe 已拒绝本次零元试用 mandate，账号已停止继续提链",
            "risk_blocked": "Approve 已连续 blocked，账号已停止继续提链",
        }
        log(labels.get(status, f"账号已标记为 {status}"))
        return status

    def persist_upi_checkout(result: dict[str, Any], status: str = "processing") -> None:
        fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
        qr_url = str(fields.get("image_url_png") or fields.get("image_url_svg") or "").strip()
        with _LOCK:
            item["result"] = result
            _save_locked()
        persist_kwargs: dict[str, Any] = {
            "status": status,
            "payment_url": str(fields.get("hosted_instructions_url") or "").strip(),
            "checkout_url": str(fields.get("chatgpt_checkout_url") or "").strip(),
            "qr_url": qr_url,
            "expires_at": str(fields.get("expires_at") or "").strip(),
            "batch_id": batch_id,
            "error": None,
        }
        if auto_pay:
            persist_kwargs["provider"] = "foarge"
        db.update_account_upi_result(account_id, **persist_kwargs)

    def extract_upi_for_foarge() -> dict[str, Any]:
        log(f"Foarge 已确认支付空位，等待 UPI 并发槽位（全局上限 {upi_worker.HARD_MAX_WORKERS}）")
        try:
            with _UPI_EXTRACTION_GATE:
                log("已获得 UPI 并发槽位，开始即时提链")
                result = extract_upi()
        except Exception as exc:
            terminal_status = mark_terminal_account_status(exc)
            with _LOCK:
                item["upi_failure_stage"] = str(item.get("upi_stage") or "upi_protocol")
                item["extraction_terminal_status"] = terminal_status
                if terminal_status:
                    item["error"] = str(exc)
                _save_locked()
            raise
        with _LOCK:
            item["result"] = result
            item["extraction_finished_at"] = _now()
            item["upi_stage"] = "completed"
            item["upi_failure_stage"] = ""
            _save_locked()
        persist_upi_checkout(result, "extracted")
        log("UPI 提链完成，正在立即提交 Foarge")
        return result

    cdk_sequence = None
    try:
        if extract_mode == "upi" and auto_pay:
            with _LOCK:
                item["status"] = "paying"
                item["payment"] = {
                    "status": "queued",
                    "provider": "foarge",
                    "message": "正在创建 Foarge 任务并等待支付空位，尚未开始提链",
                }
                item["finished_at"] = None
                batch["status"] = "paying"
                _save_locked()
            log(
                f"已获得 Foarge 流程并发槽位（全局上限 {_FOARGE_FLOW_GATE.limit}），"
                "开始创建任务"
            )
            _run_foarge_after_extraction(
                batch_id,
                dict(account),
                extract_upi_for_foarge,
                dict(upi_settings or {}),
                bool(auto_codex),
            )
            return

        if extract_mode == "cdk_api":
            cdk, cdk_sequence = _claim_cdk(batch_id, account_id, cdk_queue or _CdkQueue([]))
            if not cdk:
                raise RuntimeError("没有可用的提链 CDK")
            result = run_extraction(
                str(account.get("access_token") or "").strip(),
                cdk,
                log=log,
                on_update=lambda update: _set_extraction_update(batch_id, account_id, update),
                should_cancel=lambda: _item_cancel_requested(batch_id, account_id),
            )
        elif extract_mode == "local":
            log("开始本地提链：本机创建 ChatGPT checkout 并提取 Stripe PIX 链接")
            if proxy_indices:
                display_indices = ", ".join(str(index + 1) for index in proxy_indices)
                log(
                    f"代理游标分配：池内第 {display_indices} 条（代理池共 {proxy_pool_size} 条）；"
                    "本账号与同批其他账号不重复"
                )
            result = generate_pix_trial(
                PixJobConfig(
                    access_token=str(account.get("access_token") or "").strip(),
                    local_proxy=local_proxy,
                    proxy_pool=proxy_pool,
                ),
                log=log,
            )
            result = dict(result)
            result.setdefault("source", "local")
        else:
            log(f"等待 UPI 并发槽位（全局上限 {upi_worker.HARD_MAX_WORKERS}）")
            with _UPI_EXTRACTION_GATE:
                log("已获得 UPI 并发槽位")
                result = extract_upi()
        with _LOCK:
            item["status"] = "extracted"
            item["result"] = result
            item["cdk_sequence"] = cdk_sequence
            item["finished_at"] = _now()
            _save_locked()
        if extract_mode == "upi":
            persist_upi_checkout(result, "extracted" if auto_pay else "awaiting_payment")
            with _LOCK:
                item["upi_stage"] = "completed"
                item["upi_failure_stage"] = ""
                _save_locked()
        log(f"账号 {'UPI' if extract_mode == 'upi' else 'PIX'} 提链完成")

        if auto_pay:
            if not _payment_link(item).startswith("https://payments.stripe.com/qr/instructions/"):
                with _LOCK:
                    item["status"] = "payment_failed"
                    item["error"] = "提链结果缺少有效 Stripe PIX 支付链接，未领取支付 CDK"
                    item["finished_at"] = _now()
                    _save_locked()
                return
            payment_already_started = False
            with _LOCK:
                if _payment_blocks_new_attempt(item):
                    payment_already_started = True
                    reservation = None
                else:
                    reservation = pix_store.claim_payment_cdk(batch_id, account_id)
                if reservation:
                    sequence = int(batch.get("payment_cdk_submitted_count") or 0) + 1
                    batch["payment_cdk_submitted_count"] = sequence
                    batch["status"] = "paying"
                    item["status"] = "paying"
                    item["payment"] = {
                        "status": "reserved",
                        "message": "支付 CDK 已预留，等待提交",
                        "cdk_sequence": sequence,
                    }
                    item["error"] = None
                elif not payment_already_started:
                    _mark_awaiting_cdk(item)
                _save_locked()
            if payment_already_started:
                log("自动支付未启动：该账号已有支付任务")
                return
            if not reservation:
                log("自动支付未启动：支付 CDK 池已为空")
                return
            log(f"已领取一次性支付 CDK #{sequence}，提链成功后自动支付")
            _pay_item(
                batch_id,
                account_id,
                str(reservation["code"]),
                sequence,
                reservation_id=str(reservation["id"]),
                auto_codex=auto_codex,
            )
    except PixCdkError as exc:
        if exc.code == "cancelled" and _item_cancel_requested(batch_id, account_id):
            _finish_item_cancelled(batch_id, account_id, "用户已取消排队中的 CDK 提链任务")
            log("排队中的 CDK 提链任务已取消")
            return
        terminal_status = mark_terminal_account_status(exc)
        with _LOCK:
            item["status"] = terminal_status or "error"
            item["error"] = str(exc)
            item["cdk_sequence"] = cdk_sequence
            item["cdk_uncertain"] = bool(exc.uncertain)
            item["finished_at"] = _now()
            _save_locked()
        log(f"CDK 远程提链失败：{exc}")
    except Exception as exc:
        if _item_cancel_requested(batch_id, account_id):
            _finish_item_cancelled(batch_id, account_id, "用户已取消排队中的提链任务")
            log("排队中的提链任务已取消")
            return
        terminal_status = mark_terminal_account_status(exc)
        if (
            extract_mode == "upi"
            and not terminal_status
            and any(
                marker in "\n".join(item.get("logs") or [])
                for marker in ("Checkout 创建成功", "Stripe confirm 成功", "approve 第")
            )
        ):
            terminal_status = "review_required"
            db.update_account_workflow_status(account_id, "upi", terminal_status)
            log("本账号已创建过有效 Checkout，失败后已停止自动重复提链")
        with _LOCK:
            item["status"] = terminal_status or "error"
            item["error"] = f"{type(exc).__name__}: {exc}"
            if extract_mode == "upi":
                item["upi_failure_stage"] = str(item.get("upi_stage") or "upi_protocol")
            item["cdk_sequence"] = cdk_sequence
            item["finished_at"] = _now()
            _save_locked()
        label = (
            "CDK 远程提链"
            if extract_mode == "cdk_api"
            else "UPI 协议提链"
            if extract_mode == "upi"
            else "本地提链"
        )
        log(f"{label}失败：{exc}")
    finally:
        if foarge_slot_acquired:
            _FOARGE_FLOW_GATE.release()


def _allocate_proxy_segments(
    proxy_pool: str,
    start_cursor: int,
    account_count: int,
    attempts_per_account: int = _LOCAL_PROXY_ATTEMPTS,
) -> list[tuple[str, list[int]]]:
    """Allocate a persistent, non-overlapping proxy segment to every account."""
    entries = parse_proxy_pool(proxy_pool)
    if not entries:
        return []
    assignments: list[tuple[str, list[int]]] = []
    for account_index in range(max(0, int(account_count))):
        base = int(start_cursor) + account_index * int(attempts_per_account)
        indices = [
            (base + attempt_index) % len(entries)
            for attempt_index in range(int(attempts_per_account))
        ]
        assignments.append(("\n".join(entries[index] for index in indices), indices))
    return assignments


def _allocate_upi_proxy_assignments(
    settings: dict[str, Any],
    account_count: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Reserve reference-sized IN and BR windows for every account."""
    stage_specs = (
        ("checkout", "upi_checkout_proxy_pool", upi_worker.CHECKOUT_PROXY_NODES),
        ("promotion", "upi_promotion_proxy_pool", upi_worker.PROMOTION_PROXY_NODES),
    )
    stage_assignments: dict[str, list[str]] = {}
    usage: dict[str, Any] = {}
    for stage, key, target_nodes in stage_specs:
        raw_pool = str(settings.get(key) or "")
        _preview, preview = upi_worker.allocate_proxy_slices(
            raw_pool,
            account_count,
            target_nodes=target_nodes,
        )
        reservation = pix_store.reserve_upi_proxy_records(
            stage,
            int(preview["pool_size"]),
            int(preview["reserved"]),
        )
        assignments, details = upi_worker.allocate_proxy_slices(
            raw_pool,
            account_count,
            target_nodes=target_nodes,
            start_cursor=int(reservation["start"]),
        )
        cursor_before = int(reservation["start"])
        cursor_after = int(reservation["end"])
        next_index = int(reservation["next_index"]) + 1
        stage_assignments[stage] = assignments
        usage[stage] = {
            **details,
            "cursor_before": cursor_before,
            "cursor_after": cursor_after,
            "next_index": next_index,
        }

    stage_assignments["provider"] = list(stage_assignments["checkout"])
    usage["provider"] = {
        **usage["checkout"],
        "reserved": 0,
        "reuses_checkout_session": True,
        "reference_role": "shared_in_pool",
    }

    assignments_by_account: list[dict[str, Any]] = []
    for account_index in range(max(0, int(account_count))):
        account_settings = dict(settings)
        account_settings["upi_checkout_proxy_pool"] = stage_assignments["checkout"][account_index]
        account_settings["upi_promotion_proxy_pool"] = stage_assignments["promotion"][account_index]
        account_settings["upi_provider_proxy_pool"] = stage_assignments["provider"][account_index]
        account_settings["reuse_checkout_for_provider"] = True
        assignments_by_account.append(account_settings)
    return assignments_by_account, usage


def _run_batch(
    batch_id: str,
    accounts: list[dict[str, Any]],
    workers: int,
    cdks: list[str],
    extract_mode: str,
    local_proxy: str,
    proxy_pool: str,
    proxy_assignments: list[tuple[str, list[int]]],
    auto_pay: bool,
    auto_codex: bool,
    upi_settings: dict[str, Any] | None = None,
    upi_proxy_assignments: list[dict[str, Any]] | None = None,
) -> None:
    cdk_queue = _CdkQueue(cdks) if extract_mode == "cdk_api" else None
    proxy_pool_size = len(parse_proxy_pool(proxy_pool)) if extract_mode == "local" else 0
    if extract_mode == "upi" and auto_pay:
        _FOARGE_FLOW_GATE.set_limit(workers)

    def run_account(account_index: int, account: dict[str, Any]) -> None:
        account_proxy_pool = proxy_pool
        proxy_indices: list[int] | None = None
        if account_index < len(proxy_assignments):
            account_proxy_pool, proxy_indices = proxy_assignments[account_index]
        account_upi_settings = upi_settings
        if upi_proxy_assignments and account_index < len(upi_proxy_assignments):
            account_upi_settings = upi_proxy_assignments[account_index]
        _run_account(
            batch_id,
            account,
            cdk_queue,
            extract_mode,
            local_proxy,
            account_proxy_pool,
            auto_pay,
            auto_codex,
            proxy_indices,
            proxy_pool_size,
            account_upi_settings,
        )

    extraction_futures = []
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix=f"pix-{batch_id}",
    ) as extraction_executor:
        if _UPI_PREFLIGHT_ENABLED and extract_mode == "upi" and accounts:
            with _LOCK:
                batch = _BATCHES.get(batch_id)
                if batch:
                    batch["status"] = "running"
                    _save_locked()
            runnable_accounts: list[tuple[int, dict[str, Any]]] = []
            with ThreadPoolExecutor(
                max_workers=max(1, min(10, len(accounts))),
                thread_name_prefix=f"upi-preflight-{batch_id}",
            ) as preflight_executor:
                subscription_updates: list[dict[str, Any]] = []
                preflight_futures = {
                    preflight_executor.submit(
                        _preflight_upi_account,
                        batch_id,
                        account,
                        next(
                            iter(
                                str(
                                    (
                                        upi_proxy_assignments[account_index]
                                        if upi_proxy_assignments
                                        and account_index < len(upi_proxy_assignments)
                                        else upi_settings or {}
                                    ).get("upi_checkout_proxy_pool")
                                    or ""
                                ).splitlines()
                            ),
                            "",
                        ),
                        not bool(str((upi_settings or {}).get("upi_local_proxy") or "").strip()),
                    ): (
                        account_index,
                        account,
                    )
                    for account_index, account in enumerate(accounts)
                }
                for future in as_completed(preflight_futures):
                    account_index, account = preflight_futures[future]
                    try:
                        preflight = dict(future.result() or {})
                        should_run = bool(preflight.get("should_run"))
                        subscription_update = preflight.get("subscription_update")
                        if isinstance(subscription_update, dict):
                            if auto_pay:
                                db.update_accounts_subscription_status([subscription_update])
                            else:
                                subscription_updates.append(subscription_update)
                    except Exception as exc:
                        should_run = True
                        _append_log(
                            batch_id,
                            int(account["id"]),
                            f"提链预检内部异常，继续执行提链：{type(exc).__name__}: {exc}",
                        )
                    if should_run:
                        runnable_accounts.append((account_index, account))
                        if auto_pay:
                            extraction_futures.append(
                                extraction_executor.submit(run_account, account_index, account)
                            )
                if subscription_updates:
                    db.update_accounts_subscription_status(subscription_updates)
            if not auto_pay:
                extraction_futures = [
                    extraction_executor.submit(run_account, account_index, account)
                    for account_index, account in runnable_accounts
                ]
        else:
            extraction_futures = [
                extraction_executor.submit(run_account, account_index, account)
                for account_index, account in enumerate(accounts)
            ]

        for future in as_completed(extraction_futures):
            try:
                future.result()
            except Exception:
                # _run_account records account-level errors; keep the dispatcher alive.
                pass

    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        _refresh_batch_summary_locked(batch)
        _save_locked()


def create_batch(
    account_ids: list[int],
    *,
    workers: int,
    cdks: list[str] | None = None,
    payment_cdks: list[str] | None = None,
    extract_mode: str = "cdk_api",
    local_proxy: str | None = None,
    proxy_pool: str | None = None,
    auto_pay: bool = False,
    auto_codex: bool = False,
    upi_local_proxy: str | None = None,
    upi_checkout_proxy_pool: str | None = None,
    upi_promotion_proxy_pool: str | None = None,
    upi_provider_proxy_pool: str | None = None,
    upi_billing_mode: str | None = None,
    upi_delivery_mode: str | None = None,
    foarge_auth_mode: str | None = None,
    foarge_credential: str | None = None,
    foarge_markup_cny: float | None = None,
    foarge_poll_interval: float | None = None,
    foarge_queue_timeout: float | None = None,
    foarge_payment_timeout: float | None = None,
) -> dict[str, Any]:
    if not account_ids:
        raise ValueError("请先选择账号")
    if len(account_ids) > 200:
        raise ValueError("单批最多提炼 200 个账号")
    mode = str(extract_mode or "cdk_api").strip().lower()
    if mode not in {"cdk_api", "local", "upi"}:
        raise ValueError("提链模式仅支持 cdk_api/local/upi")
    delivery_mode = ""
    if mode == "upi":
        delivery_mode = str(upi_delivery_mode or "").strip().lower()
        if delivery_mode and delivery_mode not in {"link_only", "foarge_api"}:
            raise ValueError("UPI 提链结果处理仅支持 link_only/foarge_api")
        if not delivery_mode:
            delivery_mode = "foarge_api" if auto_pay else "link_only"
        auto_pay = delivery_mode == "foarge_api"
    accounts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: set[int] = set()
    for raw_id in account_ids:
        account_id = int(raw_id)
        if account_id in seen:
            continue
        seen.add(account_id)
        account = db.get_account(account_id)
        if not account:
            skipped.append({"account_id": account_id, "reason": "账号不存在"})
        elif not str(account.get("access_token") or "").strip():
            skipped.append({"account_id": account_id, "email": account.get("email"), "reason": "没有 access_token"})
        else:
            accounts.append(account)
    if not accounts:
        raise ValueError("选中的账号都没有可用 access_token")

    if mode == "upi":
        runnable_accounts: list[dict[str, Any]] = []
        for account in accounts:
            reason = _account_upi_attempt_block(account)
            if reason:
                skipped.append({
                    "account_id": int(account["id"]),
                    "email": account.get("email") or "",
                    "reason": reason,
                })
            else:
                runnable_accounts.append(account)
        accounts = runnable_accounts
        if not accounts:
            raise ValueError("选中的账号都已有 UPI 终态、提链记录或正在运行的任务")

    pix_store.save_config(
        extraction_cdks=cdks,
        payment_cdks=payment_cdks,
        local_proxy=local_proxy,
        proxy_pool=proxy_pool,
        auto_codex=auto_codex,
        upi_local_proxy=upi_local_proxy,
        upi_checkout_proxy_pool=upi_checkout_proxy_pool,
        upi_promotion_proxy_pool=upi_promotion_proxy_pool,
        upi_provider_proxy_pool=upi_provider_proxy_pool,
        upi_billing_mode=upi_billing_mode,
        foarge_auth_mode=foarge_auth_mode,
        foarge_credential=foarge_credential,
        foarge_markup_cny=foarge_markup_cny,
        foarge_poll_interval=foarge_poll_interval,
        foarge_queue_timeout=foarge_queue_timeout,
        foarge_payment_timeout=foarge_payment_timeout,
    )
    runtime = pix_store.runtime_config()
    effective_local_proxy = str(runtime.get("local_proxy") or "").strip()
    effective_proxy_pool = str(runtime.get("proxy_pool") or "").strip()
    extraction_cdks: list[str] = []
    cdk_pool = None
    if mode == "cdk_api":
        extraction_cdks, cdk_pool = _prepare_cdk_pool(
            runtime.get("extraction_cdks") or [],
            len(accounts),
        )
    elif mode == "local" and not effective_proxy_pool:
        raise ValueError("本地提链需要填写并保存 PIX 巴西代理池")

    upi_settings = {
        key: str(runtime.get(key) or "").strip()
        for key in (
            "upi_local_proxy",
            "upi_checkout_proxy_pool",
            "upi_promotion_proxy_pool",
            "upi_provider_proxy_pool",
            "upi_billing_mode",
            "foarge_auth_mode",
            "foarge_credential",
            "foarge_api_base",
            "foarge_markup_cny",
            "foarge_poll_interval",
            "foarge_queue_timeout",
            "foarge_payment_timeout",
        )
    }
    if mode == "upi":
        reference_in_pool: list[str] = []
        seen_in_proxies: set[str] = set()
        for key in ("upi_checkout_proxy_pool", "upi_provider_proxy_pool"):
            for proxy in upi_worker.parse_proxy_lines(upi_settings[key]):
                if proxy not in seen_in_proxies:
                    seen_in_proxies.add(proxy)
                    reference_in_pool.append(proxy)
        shared_in_pool = "\n".join(reference_in_pool)
        upi_settings["upi_checkout_proxy_pool"] = shared_in_pool
        upi_settings["upi_provider_proxy_pool"] = shared_in_pool
        upi_settings["upi_billing_mode"] = "trial"
        if not shared_in_pool or not upi_settings["upi_promotion_proxy_pool"]:
            raise ValueError("参考 UPI 提链需要填写 IN 渠道代理池和 BR Promotion 代理池")
    if mode == "upi" and auto_pay and not upi_settings.get("foarge_credential"):
        raise ValueError("UPI 自动支付需要先配置 Foarge API Key 或 PBK")

    worker_count = (
        min(
            upi_worker.normalize_max_workers(runtime.get("upi_max_workers")),
            upi_worker.normalize_max_workers(workers),
        )
        if mode == "upi"
        else max(1, min(8, int(workers)))
    )
    proxy_assignments: list[tuple[str, list[int]]] = []
    upi_proxy_assignments: list[dict[str, Any]] = []
    proxy_usage = None
    if mode == "local":
        proxy_entries = parse_proxy_pool(effective_proxy_pool)
        reserved_count = len(accounts) * _LOCAL_PROXY_ATTEMPTS
        reservation = pix_store.reserve_proxy_records(len(proxy_entries), reserved_count)
        proxy_assignments = _allocate_proxy_segments(
            effective_proxy_pool,
            reservation["start"],
            len(accounts),
        )
        proxy_usage = {
            "pool_size": len(proxy_entries),
            "cursor_before": reservation["start"],
            "cursor_after": reservation["end"],
            "reserved": reservation["reserved"],
            "next_index": reservation["next_index"] + 1,
        }
    elif mode == "upi":
        upi_proxy_assignments, proxy_usage = _allocate_upi_proxy_assignments(
            upi_settings,
            len(accounts),
        )
        checkout_entries = {
            line.strip()
            for line in upi_settings["upi_checkout_proxy_pool"].splitlines()
            if line.strip()
        }
        provider_entries = {
            line.strip()
            for line in upi_settings["upi_provider_proxy_pool"].splitlines()
            if line.strip()
        }
        proxy_usage["checkout_provider_overlap_count"] = len(
            checkout_entries & provider_entries
        )
    batch_id = uuid.uuid4().hex[:12]
    batch = {
        "id": batch_id,
        "status": "queued",
        "workers": worker_count,
        "created_at": _now(),
        "finished_at": None,
        "success_count": 0,
        "extraction_success_count": 0,
        "payment_success_count": 0,
        "payment_pending_count": 0,
        "codex_success_count": 0,
        "cdk_submitted_count": 0,
        "payment_cdk_submitted_count": 0,
        "error_count": 0,
        "extract_mode": mode,
        "upi_delivery_mode": delivery_mode,
        "proxy_usage": proxy_usage,
        "cdk_pool": cdk_pool,
        "payment_pool": {
            "available_before": len(runtime.get("payment_cdks") or []),
            "required": len(accounts) if auto_pay and mode != "upi" else 0,
        },
        "auto_pay": bool(auto_pay),
        "auto_codex": bool(auto_codex and auto_pay),
        "skipped": skipped,
        "items": [
            {
                "account_id": int(account["id"]),
                "email": account.get("email") or "",
                "status": "queued",
                "started_at": None,
                "finished_at": None,
                "logs": [],
                "result": None,
                "remote_job": None,
                "cdk_sequence": None,
                "cdk_uncertain": False,
                "payment": None,
                "codex": None,
                "error": None,
                "upi_stage": "queued" if mode == "upi" else "",
                "upi_stage_history": [],
                "upi_failure_stage": "",
                "extraction_terminal_status": "",
                "cancel_requested": False,
                "cancel_requested_at": None,
                "cancel_message": "",
            }
            for account in accounts
        ],
    }
    with _LOCK:
        _BATCHES[batch_id] = batch
        while len(_BATCHES) > _MAX_BATCHES:
            _BATCHES.pop(next(iter(_BATCHES)))
        _save_locked()

    threading.Thread(
        target=_run_batch,
        args=(
            batch_id,
            accounts,
            worker_count,
            extraction_cdks,
            mode,
            effective_local_proxy,
            effective_proxy_pool,
            proxy_assignments,
            bool(auto_pay),
            bool(auto_codex and auto_pay),
            upi_settings,
            upi_proxy_assignments,
        ),
        daemon=True,
        name=f"pix-batch-{batch_id}",
    ).start()
    return _public_batch(batch)


def _run_payment_batch(
    batch_id: str,
    assignments: list[tuple[int, str, int, str | None]],
    workers: int,
    auto_codex: bool = False,
) -> None:
    submitted_count = 0
    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix=f"pix-pay-{batch_id}") as executor:
            futures = []
            for account_id, cdk, cdk_sequence, reservation_id in assignments:
                futures.append(executor.submit(
                    _pay_item,
                    batch_id,
                    account_id,
                    cdk,
                    cdk_sequence,
                    reservation_id=reservation_id,
                    auto_codex=auto_codex,
                ))
                submitted_count += 1
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:
                    pass
    except Exception:
        unsubmitted = assignments[submitted_count:]
        with _LOCK:
            batch = _BATCHES.get(batch_id)
            if batch:
                for account_id, _cdk, _sequence, reservation_id in unsubmitted:
                    if reservation_id:
                        pix_store.release_payment_cdk(reservation_id)
                    item = next(
                        (entry for entry in batch["items"] if int(entry["account_id"]) == account_id),
                        None,
                    )
                    payment_status = str((((item or {}).get("payment") or {}).get("status")) or "")
                    if item and item.get("status") == "paying" and payment_status == "reserved":
                        _mark_awaiting_cdk(item)
                        item["payment"]["message"] = "支付任务未启动，CDK 已返回可用池"
                if unsubmitted:
                    current_count = int(batch.get("payment_cdk_submitted_count") or 0)
                    last_sequence = int(unsubmitted[-1][2])
                    if current_count == last_sequence:
                        batch["payment_cdk_submitted_count"] = max(
                            0,
                            current_count - len(unsubmitted),
                        )
                _refresh_batch_summary_locked(batch)
                _save_locked()
        return
    with _LOCK:
        batch = _BATCHES.get(batch_id)
        if not batch:
            return
        _refresh_batch_summary_locked(batch)
        _save_locked()


def pay_batch(
    batch_id: str,
    *,
    account_ids: list[int] | None,
    cdks: list[str],
    workers: int = 1,
    auto_codex: bool | None = None,
) -> dict[str, Any]:
    entered_cdks: list[str] = []
    seen_cdks: set[str] = set()
    for raw_cdk in cdks or []:
        cdk = str(raw_cdk or "").strip()
        if cdk and cdk not in seen_cdks:
            entered_cdks.append(cdk)
            seen_cdks.add(cdk)
    pix_store.save_config(payment_cdks=entered_cdks)
    selected = {int(account_id) for account_id in (account_ids or [])}
    previous_states: dict[int, dict[str, Any]] = {}
    with _LOCK:
        batch = _BATCHES.get(str(batch_id))
        if not batch:
            raise ValueError("PIX 提炼批次不存在")
        effective_auto_codex = (
            bool(batch.get("auto_codex"))
            if auto_codex is None
            else bool(auto_codex)
        )
        candidates = []
        uncertain_count = 0
        for item in batch["items"]:
            if selected and int(item["account_id"]) not in selected:
                continue
            if not _payment_link(item).startswith("https://payments.stripe.com/qr/instructions/"):
                continue
            if (item.get("payment") or {}).get("uncertain"):
                uncertain_count += 1
                continue
            if _payment_blocks_new_attempt(item):
                continue
            candidates.append(item)
        if not candidates:
            if uncertain_count:
                raise ValueError("支付提交结果不确定，请先联系支付服务核对原 CDK，不能直接重复提交")
            raise ValueError("没有可提交支付的 PIX 链接")
        first_sequence = int(batch.get("payment_cdk_submitted_count") or 0) + 1
        assignments: list[tuple[int, str, int, str | None]] = []
        try:
            for index, item in enumerate(candidates):
                account_id = int(item["account_id"])
                reservation = (
                    pix_store.claim_specific_payment_cdk(
                        entered_cdks[index],
                        str(batch_id),
                        account_id,
                    )
                    if index < len(entered_cdks)
                    else pix_store.claim_payment_cdk(str(batch_id), account_id)
                )
                if not reservation:
                    break
                assignments.append((
                    account_id,
                    str(reservation["code"]),
                    first_sequence + len(assignments),
                    str(reservation["id"]),
                ))
        except Exception:
            for _account_id, _cdk, _sequence, reservation_id in assignments:
                if reservation_id:
                    pix_store.release_payment_cdk(reservation_id)
            raise

        assigned_ids = {account_id for account_id, *_rest in assignments}
        for item in candidates:
            account_id = int(item["account_id"])
            if account_id in assigned_ids:
                previous_states[account_id] = {
                    "status": item.get("status"),
                    "payment": dict(item.get("payment") or {}) if item.get("payment") else None,
                    "error": item.get("error"),
                    "finished_at": item.get("finished_at"),
                }
            elif item.get("status") in {"extracted", "awaiting_cdk"}:
                _mark_awaiting_cdk(item)

        if assignments:
            batch["payment_cdk_submitted_count"] = first_sequence + len(assignments) - 1
            batch["auto_codex"] = effective_auto_codex
        for account_id, _cdk, sequence, _reservation_id in assignments:
            item = next(x for x in batch["items"] if int(x["account_id"]) == account_id)
            item["status"] = "paying"
            item["payment"] = {
                "status": "reserved",
                "message": "支付 CDK 已预留，等待提交",
                "cdk_sequence": sequence,
            }
            item["error"] = None
            item["finished_at"] = None
        _refresh_batch_summary_locked(batch)
        _save_locked()

    if not assignments:
        result = get_batch(str(batch_id)) or {}
        result["payment_queued_count"] = 0
        return result

    worker_count = max(1, min(8, int(workers)))
    thread = threading.Thread(
        target=_run_payment_batch,
        args=(str(batch_id), assignments, worker_count, effective_auto_codex),
        daemon=True,
        name=f"pix-pay-batch-{batch_id}",
    )
    try:
        thread.start()
    except Exception:
        with _LOCK:
            batch = _BATCHES.get(str(batch_id))
            if batch:
                for account_id, _cdk, _sequence, reservation_id in assignments:
                    if reservation_id:
                        pix_store.release_payment_cdk(reservation_id)
                    item = next(
                        (entry for entry in batch["items"] if int(entry["account_id"]) == account_id),
                        None,
                    )
                    if not item:
                        continue
                    previous = previous_states.get(account_id) or {}
                    if previous.get("status") == "payment_failed":
                        item.update(previous)
                    else:
                        _mark_awaiting_cdk(item)
                last_sequence = assignments[-1][2]
                if int(batch.get("payment_cdk_submitted_count") or 0) == last_sequence:
                    batch["payment_cdk_submitted_count"] = first_sequence - 1
                _refresh_batch_summary_locked(batch)
                _save_locked()
        raise
    result = get_batch(str(batch_id)) or {}
    result["payment_queued_count"] = len(assignments)
    return result


def create_manual_payment(
    account_id: int,
    link: str,
    cdk: str,
    *,
    auto_codex: bool = False,
) -> dict[str, Any]:
    """Pay an already extracted Stripe PIX link for one local account."""
    payment_link = str(link or "").strip()
    payment_cdk = str(cdk or "").strip()
    if payment_cdk:
        pix_store.save_config(payment_cdks=[payment_cdk])
    if not payment_link.startswith("https://payments.stripe.com/qr/instructions/"):
        raise ValueError("请输入有效的 Stripe PIX 支付链接")
    selected_account_id = int(account_id)
    if selected_account_id <= 0:
        raise ValueError("请选择要支付的账号")
    account = db.get_account(selected_account_id)
    if not account:
        raise ValueError("选择的账号不存在")
    batch_id = uuid.uuid4().hex[:12]
    reservation = (
        pix_store.claim_specific_payment_cdk(payment_cdk, batch_id, selected_account_id)
        if payment_cdk
        else pix_store.claim_payment_cdk(batch_id, selected_account_id)
    )
    if not reservation:
        raise ValueError("请填写新的支付 CDK，或先在自动化设置中保存可用支付 CDK")

    batch = {
        "id": batch_id,
        "status": "paying",
        "workers": 1,
        "created_at": _now(),
        "finished_at": None,
        "success_count": 0,
        "extraction_success_count": 1,
        "payment_success_count": 0,
        "payment_pending_count": 0,
        "codex_success_count": 0,
        "cdk_submitted_count": 1,
        "payment_cdk_submitted_count": 1,
        "error_count": 0,
        "auto_pay": True,
        "auto_codex": bool(auto_codex),
        "manual_payment": True,
        "skipped": [],
        "items": [{
            "account_id": selected_account_id,
            "email": str(account.get("email") or ""),
            "status": "paying",
            "started_at": _now(),
            "finished_at": None,
            "logs": [],
            "result": {"fields": {"hosted_instructions_url": payment_link}},
            "payment": {
                "status": "submitting",
                "message": "正在提交 CDK 支付",
                "cdk_sequence": 1,
            },
            "codex": None,
            "error": None,
        }],
    }
    with _LOCK:
        _BATCHES[batch_id] = batch
        while len(_BATCHES) > _MAX_BATCHES:
            _BATCHES.pop(next(iter(_BATCHES)))
        _save_locked()

    threading.Thread(
        target=_run_payment_batch,
        args=(
            batch_id,
            [(selected_account_id, str(reservation["code"]), 1, str(reservation["id"]))],
            1,
            bool(auto_codex),
        ),
        daemon=True,
        name=f"pix-pay-manual-{batch_id}",
    ).start()
    return get_batch(batch_id) or {}


def cancel_queued_batch(batch_id: str) -> dict[str, Any]:
    """Cancel local executor entries and remote jobs that are still queued."""
    remote_foarge_tasks: list[tuple[int, str]] = []
    requested_count = 0
    with _LOCK:
        batch = _BATCHES.get(str(batch_id))
        if not batch:
            raise ValueError("PIX 提链批次不存在")

        for item in batch.get("items", []):
            if item.get("cancel_requested") or item.get("status") == "cancelled":
                continue
            item_status = str(item.get("status") or "").strip().lower()
            remote_job = item.get("remote_job") if isinstance(item.get("remote_job"), dict) else {}
            remote_status = str(remote_job.get("status") or "").strip().lower()
            payment = item.get("payment") if isinstance(item.get("payment"), dict) else {}
            payment_status = str(payment.get("status") or "").strip().lower()
            provider = str(payment.get("provider") or "").strip().lower()
            payment_task_id = str(payment.get("job_id") or "").strip()

            local_queued = item_status == "queued"
            extraction_queued = (
                item_status == "running"
                and remote_status in {"created", "queued", "pending"}
            )
            foarge_queued = (
                item_status == "paying"
                and provider == "foarge"
                and payment_status in {"queued", "awaiting_checkout"}
            )
            if not (local_queued or extraction_queued or foarge_queued):
                continue

            requested_count += 1
            item["cancel_requested"] = True
            item["cancel_requested_at"] = _now()
            if local_queued or (foarge_queued and not payment_task_id):
                _mark_item_cancelled_locked(item, "用户已取消排队中的提链任务")
            else:
                item["status"] = "cancelling"
                item["finished_at"] = None
                item["error"] = None
                item["cancel_message"] = "正在取消排队中的远端任务"
                if extraction_queued:
                    item["remote_job"] = {
                        **remote_job,
                        "status": "cancelling",
                    }
                if foarge_queued:
                    item["payment"] = {
                        **payment,
                        "status": "cancelling",
                        "message": "正在取消排队中的 Foarge 任务",
                    }
                    if payment_task_id:
                        remote_foarge_tasks.append((int(item.get("account_id") or 0), payment_task_id))

        _refresh_batch_summary_locked(batch)
        _save_locked()

    remote_cancelled_count = 0
    remote_failures: list[dict[str, Any]] = []
    if remote_foarge_tasks:
        runtime = pix_store.runtime_config()

        def cancel_remote(entry: tuple[int, str]) -> tuple[int, str, str]:
            account_id, task_id = entry
            try:
                client = FoargeClient(
                    str(runtime.get("foarge_credential") or ""),
                    base_url=str(runtime.get("foarge_api_base") or ""),
                    timeout=5.0,
                    max_retries=0,
                    local_proxy=str(
                        runtime.get("local_proxy") or runtime.get("upi_local_proxy") or ""
                    ).strip(),
                )
                client.cancel_task(task_id)
                return account_id, task_id, ""
            except Exception as exc:
                return account_id, task_id, f"{type(exc).__name__}: {exc}"[:240]

        with ThreadPoolExecutor(
            max_workers=min(8, len(remote_foarge_tasks)),
            thread_name_prefix=f"pix-cancel-{batch_id}",
        ) as executor:
            for account_id, task_id, error in executor.map(cancel_remote, remote_foarge_tasks):
                if error:
                    remote_failures.append({
                        "account_id": account_id,
                        "task_id": task_id,
                        "error": error,
                    })
                    continue
                remote_cancelled_count += 1
                _finish_item_cancelled(
                    str(batch_id),
                    account_id,
                    "排队中的 Foarge 任务已取消",
                )

    batch = get_batch(str(batch_id))
    return {
        "batch": batch,
        "requested_count": requested_count,
        "remote_cancelled_count": remote_cancelled_count,
        "remote_failures": remote_failures,
    }


def get_batch(batch_id: str) -> dict[str, Any] | None:
    with _LOCK:
        batch = _BATCHES.get(str(batch_id))
        return _public_batch(batch) if batch else None


def list_batches(limit: int = 20) -> list[dict[str, Any]]:
    with _LOCK:
        values = list(_BATCHES.values())[-max(1, min(100, int(limit))):]
        return [_public_batch(batch) for batch in reversed(values)]
