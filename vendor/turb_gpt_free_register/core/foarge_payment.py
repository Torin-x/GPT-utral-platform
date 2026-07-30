"""Polling payment state machine for Foarge-backed UPI tasks."""

from __future__ import annotations

import math
import time
from typing import Any, Callable

from .foarge_client import FoargeClient, FoargeError
from .upi_status import timestamp_ms


_SUCCESS = {"completed", "succeeded", "paid", "payment_verified"}
_TERMINAL_FAILURE = {"cancelled", "canceled", "expired", "failed", "rejected"}
_READY_FOR_CHECKOUT = {"awaiting_checkout", "pending", "assigned"}
_CANONICAL_BY_REMOTE = {
    "queued": "queued",
    "awaiting_checkout": "awaiting_checkout",
    "pending": "pending",
    "assigned": "assigned",
    "completed": "paid",
    "succeeded": "paid",
    "paid": "paid",
    "payment_verified": "paid",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "expired": "expired",
    "failed": "failed",
    "rejected": "failed",
    "refresh_required": "refresh_required",
    "refreshing": "refreshing",
    "uncertain": "uncertain",
}


def _task_status(task: dict[str, Any]) -> str:
    return str(task.get("status") or "unknown").strip().lower()


def payment_link_is_expired(
    expires_at: Any,
    *,
    now_ms: float | None = None,
) -> bool:
    """Check a stored UPI link expiry without waiting for Foarge to recycle it."""
    expires_ms = timestamp_ms(expires_at)
    if not math.isfinite(expires_ms):
        return False
    effective_now_ms = float(now_ms) if now_ms is not None else time.time() * 1000
    return expires_ms <= effective_now_ms


def payment_link_release_due(
    expires_at: Any,
    *,
    grace_seconds: float = 60.0,
    now_ms: float | None = None,
) -> bool:
    """Return true after the link has been expired for the release grace period."""
    expires_ms = timestamp_ms(expires_at)
    if not math.isfinite(expires_ms):
        return False
    effective_now_ms = float(now_ms) if now_ms is not None else time.time() * 1000
    return effective_now_ms >= expires_ms + max(0.0, float(grace_seconds)) * 1000


def account_payment_status(
    task: dict[str, Any],
    *,
    expires_at: Any = "",
    now_ms: float | None = None,
) -> str:
    """Map every remote task shape into the single local UPI status vocabulary."""
    remote_status = _task_status(task)
    if remote_status in _SUCCESS:
        return "paid"
    if task.get("qr_needs_refresh") or task.get("qr_expired"):
        return "expired"
    if remote_status in _TERMINAL_FAILURE:
        return _CANONICAL_BY_REMOTE.get(remote_status, "failed")
    if payment_link_is_expired(expires_at, now_ms=now_ms):
        return "expired"
    return _CANONICAL_BY_REMOTE.get(remote_status, "uncertain")


def _public_update(
    task: dict[str, Any],
    *,
    status: str | None = None,
    message: str | None = None,
    attempts: int | None = None,
) -> dict[str, Any]:
    update: dict[str, Any] = {
        "job_id": str(task.get("task_id") or task.get("id") or ""),
        "status": str(status or account_payment_status(task)),
        "provider": "foarge",
        "remote_status": _task_status(task),
    }
    if message or task.get("message") or task.get("hint"):
        update["message"] = str(message or task.get("message") or task.get("hint"))
    if attempts is not None:
        update["attempts"] = int(attempts)
    return update


def _raise_terminal(task: dict[str, Any]) -> None:
    status = _task_status(task)
    message = str(task.get("message") or task.get("hint") or f"Foarge 任务已终止：{status}")
    raise FoargeError(
        message,
        error_code=f"task_{status}",
        task=task,
    )


def _link_is_expired(task: dict[str, Any]) -> bool:
    return bool(
        task.get("qr_needs_refresh")
        or task.get("qr_expired")
        or _task_status(task) == "expired"
    )


def payment_link_expiry(task: dict[str, Any], fallback: Any = "") -> str:
    """Return the best known expiry timestamp for one submitted payment link."""
    for value in (
        fallback,
        task.get("qr_expires_at"),
        task.get("code_expires_at"),
        task.get("checkout_expires_at"),
        task.get("qr_expired_at"),
        task.get("expired_at"),
    ):
        normalized = str(value or "").strip()
        if normalized:
            return normalized
    return ""


def _release_expired_task(
    client: FoargeClient,
    task_id: str,
    task: dict[str, Any],
    *,
    emit: Callable[[dict[str, Any]], None],
    write_log: Callable[[str], None],
) -> bool:
    emit(_public_update(task, status="expired", message="UPI 链接已过期满一分钟，正在智能释放次数"))
    try:
        client.smart_release_task(task_id)
        write_log(f"UPI 链接已过期满一分钟，Foarge 任务 {task_id} 已智能释放")
    except Exception as exc:
        write_log(f"UPI 链接智能释放失败：{type(exc).__name__}: {exc}")
        emit(_public_update(
            task,
            status="expired",
            message="UPI 链接已过期，智能释放暂时失败，将自动重试",
        ))
        return False
    raise FoargeError(
        "UPI 链接已过期，Foarge 次数已请求智能释放",
        error_code="link_expired",
        task=task,
    )


def _checkout_link(result: dict[str, Any]) -> str:
    fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
    link = str(fields.get("hosted_instructions_url") or "").strip()
    if not link.startswith("https://"):
        raise FoargeError(
            "UPI 提链结果缺少有效 HTTPS 支付长链接",
            error_code="missing_pay_link",
        )
    return link


def _recover_created_task(
    client: FoargeClient,
    external_ref: str,
    *,
    sleep: Callable[[float], None],
    write_log: Callable[[str], None],
) -> dict[str, Any] | None:
    """Recover a task whose POST response timed out without creating a duplicate."""
    for attempt in range(1, 4):
        try:
            task = client.find_task_by_external_ref(external_ref)
        except FoargeError as exc:
            write_log(f"Foarge 创建结果查询失败（{attempt}/3）：{exc}")
            task = None
        if task:
            write_log(
                f"Foarge 创建请求虽超时，但已按 external_ref 找回任务 "
                f"{task.get('task_id') or task.get('id') or ''}"
            )
            return task
        if attempt < 3:
            sleep(float(attempt))
    return None


def _recover_submitted_task(
    client: FoargeClient,
    task_id: str,
    access_token: str,
    pay_link: str,
    *,
    write_log: Callable[[str], None],
) -> dict[str, Any]:
    """Reconcile an ambiguous submit timeout before deciding whether to retry."""
    task = client.get_task(task_id)
    status = _task_status(task)
    if status != "awaiting_checkout":
        write_log(f"Foarge 提交响应超时，但远端任务已进入 {status}，继续跟踪")
        return task

    write_log("Foarge 提交响应超时且任务仍等待 checkout，安全重试提交一次")
    return client.submit_checkout(task_id, access_token, pay_link)


def run_upi_payment(
    client: FoargeClient,
    *,
    account_email: str,
    access_token: str,
    external_ref: str,
    extract_checkout: Callable[[], dict[str, Any]],
    markup_cny: float = 0.0,
    on_update: Callable[[dict[str, Any]], None] | None = None,
    on_checkout: Callable[[dict[str, Any]], None] | None = None,
    log: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    poll_interval: float = 10.0,
    queue_timeout: float = 1800.0,
    payment_timeout: float = 1800.0,
    max_refreshes: int = 10,
    existing_task_id: str = "",
    should_cancel: Callable[[], bool] | None = None,
    release_grace_seconds: float = 60.0,
    max_status_poll_errors: int = 3,
    max_release_errors: int = 3,
) -> dict[str, Any]:
    emit = on_update or (lambda _update: None)
    write_log = log or (lambda _message: None)
    interval = max(0.0, float(poll_interval))

    def cancel_if_requested(task_id: str = "", task: dict[str, Any] | None = None) -> None:
        if not should_cancel or not should_cancel():
            return
        current_task = dict(task or {})
        if task_id:
            try:
                current_task = client.cancel_task(task_id)
            except Exception as exc:
                write_log(f"用户请求取消，Foarge 取消调用返回异常：{type(exc).__name__}: {exc}")
        update = _public_update(
            current_task,
            status="cancelled",
            message="用户已取消排队中的 Foarge 任务",
        )
        if task_id and not update.get("job_id"):
            update["job_id"] = task_id
        emit(update)
        raise FoargeError(
            "用户已取消排队中的 Foarge 任务",
            error_code="user_cancelled",
            task=current_task,
        )

    write_log("先创建 Foarge 任务并等待 awaiting_checkout；确认有支付空位后再执行 UPI 提链")
    task: dict[str, Any] | None = None
    reused_task = False
    previous_task_id = str(existing_task_id or "").strip()
    if previous_task_id:
        try:
            previous_task = client.get_task(previous_task_id)
        except FoargeError as exc:
            if exc.status_code != 404:
                raise
            write_log(f"原 Foarge 任务 {previous_task_id} 已不存在，将创建新任务")
        else:
            previous_status = _task_status(previous_task)
            if previous_status in _SUCCESS:
                update = _public_update(
                    previous_task,
                    status="paid",
                    message="原 Foarge 任务已确认付款",
                )
                emit(update)
                return update
            if previous_status not in _TERMINAL_FAILURE:
                task = previous_task
                reused_task = True
                write_log(
                    f"复用原 Foarge 任务 {previous_task_id}（{previous_status}），"
                    "提交本次新提取的 UPI 链接"
                )
            else:
                write_log(
                    f"原 Foarge 任务 {previous_task_id} 已处于 {previous_status}，将创建新任务"
                )

    if task is None:
        write_log("开始创建 Foarge 支付任务；排到支付空位后再即时提取 UPI 链接")
        try:
            task = client.create_task(
                account_email=account_email,
                markup_cny=markup_cny,
                external_ref=external_ref,
            )
        except FoargeError as exc:
            if exc.error_code != "network_error" or not external_ref:
                raise
            write_log("Foarge 创建任务响应超时，先按 external_ref 查询远端结果，避免重复开单")
            task = _recover_created_task(
                client,
                external_ref,
                sleep=sleep,
                write_log=write_log,
            )
            if not task:
                raise exc
    task_id = str(task.get("task_id") or "")
    if reused_task:
        emit(_public_update(task, message="正在复用原 Foarge 任务刷新支付链接"))
    else:
        emit(_public_update(task, status="queued", message="Foarge 任务已创建，等待支付空位"))
        write_log(f"Foarge 支付任务 {task_id} 已创建，等待 awaiting_checkout")

    cancel_if_requested(task_id, task)

    consecutive_status_errors = 0

    def poll_task(current_task: dict[str, Any]) -> dict[str, Any]:
        nonlocal consecutive_status_errors
        try:
            refreshed = client.get_task(task_id)
        except FoargeError as exc:
            if exc.error_code != "network_error":
                raise
            consecutive_status_errors += 1
            error_budget = max(1, int(max_status_poll_errors or 1))
            write_log(
                "Foarge 状态查询短暂失败，"
                f"将在下个轮询周期重试（{consecutive_status_errors}/{error_budget}）：{exc}"
            )
            emit(_public_update(
                current_task,
                message=(
                    "Foarge 状态查询超时，正在自动重试 "
                    f"({consecutive_status_errors}/{error_budget})"
                ),
                attempts=1,
            ))
            if consecutive_status_errors >= error_budget:
                raise FoargeError(
                    f"Foarge 状态查询连续失败 {consecutive_status_errors} 次，任务保留待确认",
                    error_code="network_error",
                    task=current_task,
                ) from exc
            return current_task
        consecutive_status_errors = 0
        return refreshed

    queue_deadline = time.monotonic() + max(1.0, float(queue_timeout))
    reusable_ready = {"refresh_required", "refreshing"} if reused_task else set()
    while (
        _task_status(task) not in _READY_FOR_CHECKOUT | _SUCCESS | reusable_ready
        and not (reused_task and _link_is_expired(task))
    ):
        cancel_if_requested(task_id, task)
        if _task_status(task) in _TERMINAL_FAILURE:
            _raise_terminal(task)
        if time.monotonic() >= queue_deadline:
            try:
                client.cancel_task(task_id)
            except Exception:
                pass
            raise FoargeError(
                "等待 Foarge 支付空位超时",
                error_code="queue_timeout",
                task=task,
            )
        sleep(interval)
        task = poll_task(task)
        emit(_public_update(task))

    if _task_status(task) in _SUCCESS:
        update = _public_update(task, status="paid", message="Foarge 已确认付款")
        emit(update)
        return update

    cancel_if_requested(task_id, task)
    write_log("Foarge 已确认支付空位，立即开始 UPI 协议提链")
    try:
        checkout = extract_checkout()
        pay_link = _checkout_link(checkout)
        checkout_fields = (
            checkout.get("fields")
            if isinstance(checkout.get("fields"), dict)
            else {}
        )
        checkout_expires_at = checkout_fields.get("expires_at") or ""
        if payment_link_is_expired(checkout_expires_at):
            raise FoargeError(
                "新提取的 UPI 链接已过期",
                error_code="checkout_expired",
                task=task,
            )
        if on_checkout:
            on_checkout(checkout)
    except Exception as exc:
        cancel_error = ""
        try:
            task = client.cancel_task(task_id)
            cancelled_status = _task_status(task)
            if cancelled_status not in _TERMINAL_FAILURE:
                task = client.get_task(task_id)
                cancelled_status = _task_status(task)
            if cancelled_status not in _TERMINAL_FAILURE:
                cancel_error = f"; Foarge cancellation not confirmed: {cancelled_status}"
                write_log(f"UPI 提链失败，Foarge 取消后状态仍为 {cancelled_status}")
            else:
                write_log("UPI 提链失败，Foarge 任务已确认取消并释放占用")
        except Exception as cancel_exc:
            cancel_error = f"；Foarge 取消失败：{type(cancel_exc).__name__}: {cancel_exc}"
            write_log(f"UPI 提链失败，Foarge 取消调用返回异常：{type(cancel_exc).__name__}: {cancel_exc}")
        emit(_public_update(
            task,
            message=(
                "UPI 提链失败，Foarge 任务已确认取消"
                if _task_status(task) in _TERMINAL_FAILURE
                else "UPI 提链失败，Foarge 任务取消状态待确认"
            ),
        ))
        raise FoargeError(
            f"UPI 提链失败：{type(exc).__name__}: {exc}{cancel_error}",
            error_code="checkout_extraction_failed",
            task=task,
        ) from exc

    expired_observed_at: float | None = None
    release_errors = 0

    def link_is_expired(current_task: dict[str, Any]) -> bool:
        return _link_is_expired(current_task) or payment_link_is_expired(checkout_expires_at)

    def release_expired_if_due(task_id: str, current_task: dict[str, Any]) -> None:
        nonlocal expired_observed_at, release_errors
        now = time.time()
        if expired_observed_at is None:
            expired_observed_at = now
        expires_ms = timestamp_ms(payment_link_expiry(current_task, checkout_expires_at))
        due_at = (
            expires_ms / 1000 + max(0.0, float(release_grace_seconds))
            if math.isfinite(expires_ms)
            else expired_observed_at + max(0.0, float(release_grace_seconds))
        )
        remaining = max(0, int(math.ceil(due_at - now)))
        if remaining > 0:
            emit(_public_update(
                current_task,
                status="expired",
                message=f"UPI 链接已过期，{remaining} 秒后智能释放次数",
            ))
            return
        released = _release_expired_task(
            client,
            task_id,
            current_task,
            emit=emit,
            write_log=write_log,
        )
        if released is False:
            release_errors += 1
            error_budget = max(1, int(max_release_errors or 1))
            if release_errors >= error_budget:
                raise FoargeError(
                    f"UPI 链接已过期，但智能释放连续失败 {release_errors} 次",
                    error_code="release_failed",
                    task=current_task,
                )

    should_refresh = reused_task and (
        _link_is_expired(task)
        or _task_status(task) in {"pending", "assigned", "refresh_required", "refreshing"}
    )
    write_log(
        "UPI 提链成功，立即刷新到原 Foarge 任务"
        if should_refresh
        else "UPI 提链成功，立即提交到 Foarge 支付空位"
    )
    cancel_if_requested(task_id, task)
    try:
        task = (
            client.refresh_checkout(task_id, access_token, pay_link)
            if should_refresh
            else client.submit_checkout(task_id, access_token, pay_link)
        )
    except FoargeError as exc:
        if exc.error_code == "network_error":
            write_log("UPI 长链接提交响应超时，正在查询远端任务状态")
            if should_refresh:
                task = client.get_task(task_id)
                if _task_status(task) in {"refresh_required", "refreshing"} or _link_is_expired(task):
                    write_log("Foarge 原任务仍在等待刷新，安全重试刷新一次")
                    task = client.refresh_checkout(task_id, access_token, pay_link)
            else:
                task = _recover_submitted_task(
                    client,
                    task_id,
                    access_token,
                    pay_link,
                    write_log=write_log,
                )
        elif should_refresh:
            raise
        else:
            try:
                client.cancel_task(task_id)
                write_log("UPI 长链接提交失败，Foarge 任务已取消")
            except Exception:
                write_log("UPI 长链接提交失败，Foarge 任务取消请求也失败")
            raise
    except Exception:
        try:
            client.cancel_task(task_id)
            write_log("UPI 长链接提交失败，Foarge 任务已取消")
        except Exception:
            write_log("UPI 长链接提交失败，Foarge 任务取消请求也失败")
        raise
    update_message = "UPI 长链接已刷新到原 Foarge 任务" if should_refresh else "UPI 长链接已提交 Foarge"
    emit(_public_update(task, message=update_message))
    write_log(f"{update_message}，等待支付和 Plus 验证")

    payment_deadline = time.monotonic() + max(1.0, float(payment_timeout))
    while True:
        cancel_if_requested(task_id, task)
        status = _task_status(task)
        if status in _SUCCESS:
            update = _public_update(
                task,
                status="paid",
                message="Foarge 已确认付款并验证 Plus",
                attempts=1,
            )
            emit(update)
            return update
        expired = link_is_expired(task)
        if expired and status == "cancelled" and release_errors:
            raise FoargeError(
                "UPI 链接已过期，Foarge 任务已确认取消释放",
                error_code="link_expired",
                task=task,
            )
        if expired:
            release_expired_if_due(task_id, task)
        if status in _TERMINAL_FAILURE and not (expired and status == "expired"):
            _raise_terminal(task)
        if expired:
            sleep(interval)
            task = poll_task(task)
            emit(_public_update(task, attempts=1))
            continue
        if time.monotonic() >= payment_deadline:
            raise FoargeError(
                "等待 Foarge 付款结果超时，任务仍可在平台继续处理",
                error_code="payment_timeout",
                task=task,
            )

        sleep(interval)
        task = poll_task(task)
        emit(_public_update(task, attempts=1))
