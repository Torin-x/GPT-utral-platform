from __future__ import annotations

import json
import os
import random
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue
from typing import Any, Callable, Iterator

from sqlmodel import Session, func, select

from application.account_exports import AccountExportsService, ExportArtifact
from core.account_graph import normalize_codex_status
from core.db import AccountCredentialModel, AccountModel, AccountOverviewModel, ProviderAccountModel, TaskEventModel, TaskModel, WorkbenchRunItemModel, WorkbenchRunModel, engine
from core.datetime_utils import ensure_utc_datetime
from core.platform_accounts import build_platform_account
from core.task_limits import MAX_CODEX_OAUTH_CONCURRENCY, MAX_WORKBENCH_CONCURRENCY
from domain.accounts import AccountExportSelection
from infrastructure.workbenches_repository import (
    WorkbenchesRepository,
    is_upi_unauthorized_failure,
)
from services.legacy_engine_bridge import LegacyBridgeError, legacy_engine_bridge
from workbenches.credential_parser import ParsedCredential, parse_credentials
from workbenches.gopay_config import canonical_gopay_config
from workbenches.icloud_mailbox import build_icloud_pickup_url
from workbenches.ideal_config import canonical_ideal_config
from workbenches.gcash_config import canonical_gcash_config
from workbenches.gcash_eligibility import (
    gcash_eligibility_from_summary,
    gcash_eligibility_check_pending,
    load_cached_gcash_eligibility,
    load_saved_gcash_eligibility,
    schedule_gcash_eligibility_checks,
)
from workbenches.paypal_config import canonical_paypal_config
from workbenches.kakao_account_pool import classify_kakao_account_pool_state
from workbenches.kakao_config import (
    KAKAO_PAYMENT_LINK_API,
    canonical_kakao_config,
    kakao_payment_provider,
)
from workbenches.kakao_workflow_status import classify_kakao_workflow_status
from workbenches.proxy_config import (
    canonical_upi_config,
    normalize_proxy_lines,
    normalize_upi_proxy_lines,
    normalized_paypal_proxy_pool,
)
from workbenches.registry import get_workbench, list_workbenches
from workbenches.upi_account_pool import classify_upi_account_pool_state
from workbenches.upi_workflow_status import (
    UPI_WORKFLOW_ALIASES,
    UPI_WORKFLOW_LABELS,
    UPI_WORKFLOW_STATUSES,
    classify_upi_workflow_status,
)


ENTRY_AUTO_REGISTER = "auto_register"
ENTRY_EXISTING_ACCOUNTS = "existing_accounts"
ENTRY_MANUAL_TOKEN = "manual_token"
TERMINAL_RUN_STATUSES = {
    "succeeded",
    "partially_succeeded",
    "failed",
    "cancelled",
    "interrupted",
}
CODEX_STATUSES = {
    "not_run",
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "interrupted",
    "skipped",
    "deactivated",
}
CODEX_LABELS = {
    "not_run": "未补跑",
    "queued": "等待补跑",
    "running": "补跑中",
    "succeeded": "补跑成功",
    "failed": "补跑失败",
    "cancelled": "已取消",
    "interrupted": "已中断",
    "skipped": "已跳过",
    "deactivated": "账号已废",
}
CODEX_STATUS_ALIASES = {
    "missing": "not_run",
    "never_run": "not_run",
    "pending": "queued",
    "retrying": "running",
    "stopping": "running",
    "cancel_requested": "running",
    "success": "succeeded",
    "stopped": "cancelled",
    "canceled": "cancelled",
}
_WORKBENCH_INVENTORY_CREATE_LOCK = threading.Lock()
_WORKBENCH_MAILBOX_INVENTORY_LOCK = threading.Lock()
_WORKBENCH_MAILBOX_INVENTORY_TTL_SECONDS = 15.0
_WORKBENCH_MAILBOX_INVENTORY_CACHE: tuple[float, dict[str, Any]] | None = None
_SESSION_REFRESH_CREATE_LOCK = threading.RLock()
_ACTIVE_WORKBENCH_STATUSES = {"pending", "claimed", "running", "cancel_requested"}
_TASK_TO_WORKBENCH_TERMINAL = {
    "succeeded": "succeeded",
    "failed": "failed",
    "interrupted": "interrupted",
    "cancelled": "cancelled",
}


def _chatgpt_session_credential(extra: dict[str, Any] | None) -> str:
    values = dict(extra or {})
    for key in ("session", "session_json", "session_cookie", "cookies"):
        value = values.get(key)
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        text = str(value or "").strip()
        if text:
            return text
    session_token = str(
        values.get("session_token") or values.get("sessionToken") or ""
    ).strip()
    if session_token:
        return f"__Secure-next-auth.session-token={session_token}"
    return ""


def _stored_chatgpt_credential(
    access_token: str,
    *,
    email: str = "",
) -> dict[str, Any]:
    token = str(access_token or "").strip()
    if not token:
        return {}
    with Session(engine) as session:
        statement = (
            select(AccountModel)
            .join(
                AccountCredentialModel,
                AccountCredentialModel.account_id == AccountModel.id,
            )
            .where(
                AccountModel.platform == "chatgpt",
                AccountCredentialModel.scope == "platform",
                AccountCredentialModel.key.in_(
                    ("access_token", "accessToken", "legacy_token")
                ),
                AccountCredentialModel.value == token,
            )
            .distinct()
            .order_by(AccountModel.updated_at.desc(), AccountModel.id.desc())
        )
        candidates = list(session.exec(statement).all())
        if not candidates:
            return {}
        normalized_email = str(email or "").strip().lower()
        model = next(
            (
                candidate
                for candidate in candidates
                if normalized_email and candidate.email.strip().lower() == normalized_email
            ),
            candidates[0],
        )
        account = build_platform_account(session, model)
        return {
            "account_id": int(model.id or 0) or None,
            "email": model.email,
            "session": _chatgpt_session_credential(account.extra),
        }


class SubscriptionVerificationError(ValueError):
    def __init__(self, message: str, *, error_code: str, attempts: int = 0):
        super().__init__(message)
        self.error_code = str(error_code or "subscription_verify_failed")
        self.attempts = max(0, int(attempts or 0))


def _subscription_verification_error_code(error: Exception) -> str:
    text = str(error or "").strip().lower()
    if "401" in text or "unauthorized" in text or "access token" in text and "失效" in text:
        return "unauthorized"
    if "429" in text or "rate_limited" in text or "频繁" in text:
        return "rate_limited"
    if "403" in text or "http_403" in text:
        return "http_403"
    if "timeout" in text or "超时" in text:
        return "timeout"
    if "proxy" in text or "代理" in text:
        return "proxy_unavailable"
    if any(token in text for token in ("network", "curl", "connection", "dns", "tls")):
        return "network_error"
    if "account_id" in text or "account id" in text:
        return "account_id_missing"
    if "unknown_plan" in text or "明确" in text:
        return "unknown_plan"
    return "subscription_verify_failed"


def _is_explicitly_deleted_account_error(error: Exception | str) -> bool:
    text = str(error or "").strip().lower()
    return any(
        marker in text
        for marker in (
            "you do not have an account because it has been deleted or deactivated",
            "account_deactivated",
            "account_deleted",
            "account_banned",
            "账号已删除",
            "账号已停用",
            "账号已封禁",
        )
    )


def _delete_account_after_terminal_session_refresh(
    account_id: int,
    error: Exception | str,
) -> bool:
    if not _is_explicitly_deleted_account_error(error):
        return False
    from infrastructure.accounts_repository import AccountsRepository

    return bool(AccountsRepository().delete(int(account_id or 0)))


def _subscription_proxy_candidates(
    account_proxy: str,
    proxy_pool: str,
    *,
    max_attempts: int,
) -> list[str]:
    """Normalize UPI proxy URLs, then prefer the account's previous proxy."""
    limit = max(1, min(int(max_attempts or 5), 10))
    candidates = normalize_upi_proxy_lines(account_proxy)[:limit]
    seen = set(candidates)
    pool = [
        candidate
        for candidate in normalize_upi_proxy_lines(proxy_pool)
        if candidate not in seen
    ]
    slots = max(0, limit - len(candidates))
    if slots and pool:
        pool = random.sample(pool, min(slots, len(pool)))
        candidates.extend(pool)
    return candidates[:limit]


def _project_terminal_task_to_run(
    session: Session,
    run: WorkbenchRunModel,
    task: TaskModel,
    *,
    now: datetime,
) -> bool:
    task_status = str(task.status or "").strip().lower()
    target = _TASK_TO_WORKBENCH_TERMINAL.get(task_status)
    if not target:
        return False

    error_code = {
        "failed": "task_failed",
        "interrupted": "service_restart",
        "cancelled": "task_cancelled",
    }.get(task_status, "")
    error_message = str(task.error or "").strip() or {
        "failed": "工作台任务失败",
        "interrupted": "服务重启结束了该运行",
        "cancelled": "工作台任务已取消",
    }.get(task_status, "")
    items = session.exec(
        select(WorkbenchRunItemModel).where(WorkbenchRunItemModel.run_id == run.id)
    ).all()
    normalized_module = str(run.module_key or "").strip().lower()
    for item in items:
        if str(item.status or "").strip().lower() not in _ACTIVE_WORKBENCH_STATUSES | {"queued"}:
            continue
        item.status = target
        item.stage = "completed"
        if error_code:
            item.error_code = error_code
            item.error_message = error_message
        result = item.get_result()
        if normalized_module == "upi":
            result["workflow_status"] = classify_upi_workflow_status(
                item_status=item.status,
                item_stage=item.stage,
                result=result,
                error_code=item.error_code,
                error_message=item.error_message,
                now=now,
            )
            item.set_result(result)
        elif normalized_module in {"kakao", "gcash"}:
            result["workflow_status"] = classify_kakao_workflow_status(
                item_status=item.status,
                item_stage=item.stage,
                result=result,
                error_code=item.error_code,
                error_message=item.error_message,
            )
            item.set_result(result)
        item.finished_at = item.finished_at or now
        item.updated_at = now
        session.add(item)

    run.success_count = sum(item.status == "succeeded" for item in items)
    run.error_count = sum(item.status == "failed" for item in items)
    run.status = (
        "partially_succeeded"
        if target == "failed" and run.success_count > 0
        else target
    )
    run.stage = "completed"
    run.finished_at = run.finished_at or now
    run.updated_at = now
    session.add(run)
    return True


def reconcile_workbench_run(run_id: str) -> bool:
    """Project a terminal Task state into one still-active workbench run."""
    with Session(engine) as session:
        run = session.get(WorkbenchRunModel, str(run_id or ""))
        if not run:
            return False
        if str(run.status or "").strip().lower() not in _ACTIVE_WORKBENCH_STATUSES:
            unfinished_item = session.exec(
                select(WorkbenchRunItemModel.id)
                .where(WorkbenchRunItemModel.run_id == run.id)
                .where(
                    WorkbenchRunItemModel.status.in_(
                        _ACTIVE_WORKBENCH_STATUSES | {"queued"}
                    )
                )
            ).first()
            if unfinished_item is None:
                return False
        task = session.get(TaskModel, run.task_id)
        if not task or not _project_terminal_task_to_run(session, run, task, now=_utcnow()):
            return False
        session.commit()
        return True


def reconcile_workbench_runs_after_restart() -> None:
    """Project terminal Task recovery into workbench run/item state."""
    with Session(engine) as session:
        runs = session.exec(
            select(WorkbenchRunModel).where(
                WorkbenchRunModel.status.in_(_ACTIVE_WORKBENCH_STATUSES)
            )
        ).all()
        now = _utcnow()
        for run in runs:
            task = session.get(TaskModel, run.task_id)
            if task:
                _project_terminal_task_to_run(session, run, task, now=now)
        session.commit()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _effective_account_updated_at(
    model: AccountModel,
    overview: AccountOverviewModel | None,
    summary: dict[str, Any],
) -> datetime | None:
    """Return the latest meaningful account activity timestamp.

    ``AccountOverviewModel.updated_at`` is a persistence timestamp and is
    rewritten by startup graph reconciliation. It must not drive the account
    directory's user-facing Updated column. Use the domain timestamps written
    by account/AT/subscription/Codex operations instead.
    """
    codex = summary.get("codex_oauth")
    codex = codex if isinstance(codex, dict) else {}
    subscription = summary.get("subscription_check")
    subscription = subscription if isinstance(subscription, dict) else {}
    candidates = (
        model.updated_at,
        getattr(overview, "checked_at", None),
        summary.get("checked_at"),
        subscription.get("checked_at"),
        summary.get("subscription_checked_at"),
        summary.get("plus_confirmed_at"),
        codex.get("updated_at"),
        codex.get("exported_at"),
    )
    normalized = [
        parsed
        for value in candidates
        if (parsed := ensure_utc_datetime(value)) is not None
    ]
    return max(normalized) if normalized else None


def _run_id(module_key: str) -> str:
    return f"run_{module_key}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def _normalized_module(module_key: str) -> str:
    key = str(module_key or "").strip().lower()
    try:
        get_workbench(key)
    except KeyError as exc:
        raise ValueError(f"未知工作台: {key or '-'}") from exc
    return key


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled", ""}:
        return False
    return default


def _public_credential(item: ParsedCredential) -> dict[str, Any]:
    return item.public()


def _canonical_followup_config(config: dict[str, Any]) -> dict[str, Any]:
    data = dict(config or {})
    followup = data.get("codex_followup")
    if not isinstance(followup, dict):
        for legacy_key in ("codex_oauth_followup", "sms_followup"):
            legacy = data.get(legacy_key)
            if isinstance(legacy, dict):
                followup = dict(legacy)
                break
    if not isinstance(followup, dict):
        legacy_enabled = data.get("enable_codex_auto", data.get("ENABLE_CODEX_AUTO"))
        if legacy_enabled is not None:
            followup = {"enabled": legacy_enabled}
    if isinstance(followup, dict):
        normalized = dict(followup)
        normalized.pop("phone_lines", None)
        normalized["concurrency"] = max(
            1,
            min(
                int(normalized.get("concurrency") or 1),
                MAX_CODEX_OAUTH_CONCURRENCY,
            ),
        )
        data["codex_followup"] = normalized
    for legacy_key in (
        "codex_oauth_followup",
        "sms_followup",
        "enable_codex_auto",
        "ENABLE_CODEX_AUTO",
    ):
        data.pop(legacy_key, None)
    return data


def _profile_with_canonical_followup(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    if not profile:
        return profile
    result = dict(profile)
    result["config"] = _canonical_followup_config(dict(profile.get("config") or {}))
    return result


def _workflow_message(
    status: str,
    *,
    item: WorkbenchRunItemModel | None = None,
    state: dict[str, Any] | None = None,
    remote_status: str = "",
) -> str:
    if item and str(item.error_message or "").strip():
        return str(item.error_message).strip()[:500]
    error = dict((state or {}).get("error") or {})
    if str(error.get("message") or "").strip():
        return str(error["message"]).strip()[:500]
    history = (state or {}).get("history")
    if isinstance(history, list) and history:
        latest = history[-1] if isinstance(history[-1], dict) else {}
        if str(latest.get("message") or "").strip():
            return str(latest["message"]).strip()[:500]
    if remote_status:
        if status == "link_expired" and remote_status == "expired":
            return "已提交支付但链接过期"
        return f"Foarge: {remote_status}"
    defaults = {
        "not_run": "该账号还没有 UPI 工作台记录",
        "queued": "等待 UPI 工作台分配执行槽",
        "registering": "正在完成账号注册",
        "free_preflight": "正在准备 UPI 提链",
        "extracting_link": "正在生成 UPI 支付链接",
        "link_ready": "UPI 支付链接已生成",
        "waiting_payment": "UPI 链接已生成，等待支付",
        "paying": "正在等待支付终态或 Plus 复检",
        "link_expired": "本次 UPI 链接已经过期",
        "link_failed": "本次 UPI 提链未完成",
        "payment_failed": "本次 Foarge 支付未完成",
        "plus_rechecking": "正在确认账号是否已经升级为 Plus",
        "plus_recheck_failed": "支付后没有确认到 Plus",
        "banned": "账号返回 HTTP 401，已标记封禁并禁止再次提链",
        "not_eligible": "账号不是可继续提链的 Free 套餐",
        "uncertain": "远端任务状态或 Plus 结果仍待确认",
        "completed": "AT Plus 复检已完成",
        "cancelled": "本次 UPI 工作流已取消",
    }
    return defaults.get(status, "")


def _serialize_latest_upi_workflow(item: WorkbenchRunItemModel | None) -> dict[str, Any]:
    if item is None:
        status = "not_run"
        return {
            "status": status,
            "label": UPI_WORKFLOW_LABELS[status],
            "message": _workflow_message(status),
            "updated_at": None,
            "run_id": "",
        }

    result = item.get_result()
    state = dict(result.get("upi_state") or {}) if isinstance(result.get("upi_state"), dict) else {}
    error_code = str(item.error_code or (state.get("error") or {}).get("code") or "").strip().lower()
    remote_status = str(result.get("remote_status") or state.get("remote_status") or "").strip().lower()
    banned = is_upi_unauthorized_failure(
        error_code=error_code,
        error_message=item.error_message,
        result=result,
    )
    status = classify_upi_workflow_status(
        item_status=item.status,
        item_stage=item.stage,
        result=result,
        error_code=error_code,
        error_message=item.error_message,
    )
    return {
        "status": status,
        "label": UPI_WORKFLOW_LABELS[status],
        "message": _workflow_message(
            status,
            item=item,
            state=state,
            remote_status=remote_status,
        ),
        "updated_at": item.updated_at,
        "run_id": item.run_id,
        "banned": banned,
        "ban_reason": "HTTP 401 / unauthorized" if banned else "",
    }


def _serialize_latest_codex(
    overview: AccountOverviewModel | None,
    *,
    exportable: bool = False,
) -> dict[str, Any]:
    if overview is None:
        return {
            "status": "not_run",
            "label": CODEX_LABELS["not_run"],
            "message": "该账号还没有 Codex 补跑记录",
            "error": "",
            "task_id": "",
            "attempt_count": 0,
            "queued_at": None,
            "started_at": None,
            "finished_at": None,
            "updated_at": None,
            "exportable": False,
        }
    summary = overview.get_summary()
    codex = dict(summary.get("codex_oauth") or {})
    status = normalize_codex_status(overview.codex_status or codex.get("status"))
    error = str(codex.get("error") or "").strip()[:1000]
    message = error or {
        "not_run": "该账号还没有 Codex 补跑记录",
        "queued": "等待任务运行槽",
        "running": "正在执行邮箱 OTP 与短信验证",
        "succeeded": "OAuth 凭证已保存，可批量导出",
        "failed": "最近一次 Codex 补跑未完成",
        "cancelled": "最近一次补跑已取消",
        "interrupted": "服务重启中断了最近一次补跑",
        "skipped": "最近一次补跑已跳过",
        "deactivated": "账号已标记为不可继续补跑",
    }.get(status, "")
    if status == "succeeded" and not exportable:
        message = "补跑状态成功，但本地凭证字段不完整，暂不计入批量导出"
    exported_count = int(codex.get("exported_count") or 0)
    ready_to_export = bool(status == "succeeded" and exportable)
    return {
        "status": status,
        "label": CODEX_LABELS.get(status, status),
        "message": message,
        "error": error,
        "task_id": str(overview.codex_task_id or codex.get("task_id") or ""),
        "attempt_count": int(codex.get("attempt_count") or 0),
        "queued_at": codex.get("queued_at"),
        "started_at": codex.get("started_at"),
        "finished_at": codex.get("finished_at"),
        "updated_at": codex.get("updated_at") or overview.codex_updated_at,
        "exported_at": codex.get("exported_at"),
        "exported_count": exported_count,
        "export_status": (
            "exported"
            if exported_count > 0
            else "unexported"
            if ready_to_export
            else "incomplete"
            if status == "succeeded"
            else "not_ready"
        ),
        "exportable": ready_to_export,
    }


def _plus_confirmation_from_result(result: dict[str, Any]) -> str:
    payment = dict(result.get("payment") or {})
    if payment.get("plus_confirmed") is True:
        verification = dict(payment.get("at_verification") or {})
        checked_at = str(verification.get("checked_at") or "").strip()
        if checked_at:
            return checked_at
    reconciliation = dict(result.get("reconciliation") or {})
    upi_state = dict(result.get("upi_state") or {})
    if (
        str(reconciliation.get("terminal") or "") == "plus_confirmed"
        or str(upi_state.get("terminal") or "") == "plus_confirmed"
    ):
        postcheck = dict(reconciliation.get("postcheck") or upi_state.get("postcheck") or {})
        return str(postcheck.get("checked_at") or "").strip()
    return ""


def _latest_upi_workflows(account_ids: list[int]) -> dict[int, dict[str, Any]]:
    normalized_ids = sorted({int(item) for item in account_ids if int(item or 0) > 0})
    if not normalized_ids:
        return {}
    with Session(engine) as session:
        items = session.exec(
            select(WorkbenchRunItemModel)
            .join(WorkbenchRunModel, WorkbenchRunItemModel.run_id == WorkbenchRunModel.id)
            .where(WorkbenchRunModel.module_key == "upi")
            .where(WorkbenchRunItemModel.account_id.in_(normalized_ids))
            .order_by(
                WorkbenchRunItemModel.updated_at.desc(),
                WorkbenchRunItemModel.id.desc(),
            )
        ).all()
    latest: dict[int, dict[str, Any]] = {}
    for item in items:
        account_id = int(item.account_id or 0)
        if account_id > 0 and account_id not in latest:
            latest[account_id] = _serialize_latest_upi_workflow(item)
    return latest


def _mailbox_inventory_summary() -> dict[str, Any]:
    """Reuse the legacy three-source mailbox summary across inventory polls."""

    from application.account_tools import AccountToolsService

    global _WORKBENCH_MAILBOX_INVENTORY_CACHE
    now = time.monotonic()
    with _WORKBENCH_MAILBOX_INVENTORY_LOCK:
        cached = _WORKBENCH_MAILBOX_INVENTORY_CACHE
        if cached is not None and now - cached[0] < _WORKBENCH_MAILBOX_INVENTORY_TTL_SECONDS:
            return {
                **cached[1],
                "sources": dict(cached[1].get("sources") or {}),
            }
        try:
            mailbox_pool = AccountToolsService().list_email_pool(
                source="all",
                status="available",
                limit=1,
            )
            mailboxes = {
                **dict(mailbox_pool.get("summary") or {}),
                "sources": dict(mailbox_pool.get("source_summaries") or {}),
            }
        except (ValueError, LegacyBridgeError) as exc:
            mailboxes = {
                "available": 0,
                "total": 0,
                "sources": {},
                "error": f"{type(exc).__name__}: {exc}",
            }
        _WORKBENCH_MAILBOX_INVENTORY_CACHE = (time.monotonic(), mailboxes)
        return {
            **mailboxes,
            "sources": dict(mailboxes.get("sources") or {}),
        }


class WorkbenchesService:
    def __init__(self, repository: WorkbenchesRepository | None = None):
        self.repository = repository or WorkbenchesRepository()

    def list_workbenches(self) -> dict:
        return {"items": list_workbenches()}

    def get_workbench_inventory(
        self,
        module_key: str,
        *,
        scan_limit: int = 200,
    ) -> dict[str, Any]:
        key = _normalized_module(module_key)
        if key not in {"upi", "kakao", "gcash"}:
            raise ValueError("该工作台不支持账号库存调度")
        accounts = self.repository.get_workbench_inventory_summary(
            key,
            scan_limit=scan_limit,
        )
        mailboxes = _mailbox_inventory_summary()
        return {
            "accounts": accounts,
            "mailboxes": mailboxes,
            "selection_policy": (
                "newest_available_after_skip_then_dynamic_refill"
                if key in {"upi", "kakao", "gcash"}
                else "newest_never_run_after_skip_then_dynamic_refill"
            ),
            "dynamic_refill": True,
        }

    def get_upi_inventory(self, *, scan_limit: int = 200) -> dict[str, Any]:
        return self.get_workbench_inventory("upi", scan_limit=scan_limit)

    def get_profile(self, module_key: str) -> dict:
        key = _normalized_module(module_key)
        profile = _profile_with_canonical_followup(self.repository.get_profile(key))
        if key == "upi" and profile:
            pool = self.repository.import_legacy_foarge_credential(int(profile.get("id") or 0))
            config = dict(profile.get("config") or {})
            payment = dict(config.get("api_payment") or {})
            payment.pop("credential", None)
            payment["credential_pool_count"] = int(pool.get("total") or 0)
            config["api_payment"] = payment
            profile["config"] = config
        elif key == "paypal" and profile:
            profile["config"] = canonical_paypal_config(
                dict(profile.get("config") or {})
            )
        elif key == "gcash" and profile:
            # Return the same typed values used by run creation so legacy
            # profiles containing strings such as "false" do not render the
            # browser switch as enabled in the workbench UI.
            profile["config"] = canonical_gcash_config(
                dict(profile.get("config") or {})
            )
        return {"profile": profile}

    def list_profiles(self, module_key: str) -> dict:
        key = _normalized_module(module_key)
        items = [
            _profile_with_canonical_followup(profile)
            for profile in self.repository.list_profiles(key)
        ]
        if key == "upi":
            for profile in items:
                if not profile:
                    continue
                pool = self.repository.import_legacy_foarge_credential(int(profile.get("id") or 0))
                config = dict(profile.get("config") or {})
                payment = dict(config.get("api_payment") or {})
                payment.pop("credential", None)
                payment["credential_pool_count"] = int(pool.get("total") or 0)
                config["api_payment"] = payment
                profile["config"] = config
        elif key == "paypal":
            for profile in items:
                if profile:
                    profile["config"] = canonical_paypal_config(
                        dict(profile.get("config") or {})
                    )
        elif key == "gcash":
            for profile in items:
                if profile:
                    profile["config"] = canonical_gcash_config(
                        dict(profile.get("config") or {})
                    )
        return {"items": items}

    def list_recent_successes(self, module_key: str, *, limit: int = 20) -> dict[str, Any]:
        key = _normalized_module(module_key)
        items = self.repository.list_recent_successful_items(key, limit=limit)
        # This endpoint feeds a compact customer-facing registration history.
        # Do not expose the full workbench result here: registration results can
        # contain browser storage, proxy credentials and other runtime details
        # that the table neither displays nor needs.
        public_items = [
            {
                "id": item.get("id"),
                "run_id": item.get("run_id"),
                "account_id": item.get("account_id"),
                "email": item.get("email"),
                "status": item.get("status"),
                "stage": item.get("stage"),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
                "updated_at": item.get("updated_at"),
            }
            for item in items
        ]
        return {"items": public_items, "total": len(public_items)}

    def save_profile(
        self,
        module_key: str,
        config: dict,
        *,
        expected_revision: int | None = None,
    ) -> dict:
        key = _normalized_module(module_key)
        normalized_config = _canonical_followup_config(dict(config or {}))
        legacy_credential = ""
        legacy_auth_mode = "api_key"
        if key == "upi":
            normalized_config = canonical_upi_config(normalized_config)
            payment = dict(normalized_config.get("api_payment") or {})
            legacy_credential = str(payment.pop("credential", "") or "").strip()
            legacy_auth_mode = str(payment.get("auth_mode") or "api_key")
            normalized_config["api_payment"] = payment
        elif key == "kakao":
            normalized_config = canonical_kakao_config(normalized_config)
        elif key == "gopay":
            normalized_config = canonical_gopay_config(normalized_config)
        elif key == "ideal":
            normalized_config = canonical_ideal_config(normalized_config)
        elif key == "gcash":
            normalized_config = canonical_gcash_config(normalized_config)
        elif key == "paypal":
            normalized_config = canonical_paypal_config(normalized_config)
        try:
            profile = self.repository.save_profile(
                key,
                normalized_config,
                expected_revision=expected_revision,
            )
        except RuntimeError as exc:
            if str(exc) == "profile_revision_conflict":
                raise ValueError("profile_revision_conflict") from exc
            raise
        from services.workbench_backup import workbench_backup

        workbench_backup.request_snapshot("profile_saved")
        if key == "upi" and legacy_credential:
            self.repository.add_foarge_credentials(
                int(profile.get("id") or 0),
                [legacy_credential],
                auth_mode=legacy_auth_mode,
            )
        return {"ok": True, "profile": profile}

    def parse_credentials(self, value: str) -> dict:
        parsed = parse_credentials(str(value or ""), now=int(time.time()))
        return {
            "total": len(parsed),
            "valid_count": sum(not item.expired for item in parsed),
            "expired_count": sum(item.expired for item in parsed),
            "items": [_public_credential(item) for item in parsed],
        }

    def _record_account_action(
        self,
        account_id: int,
        *,
        action_id: str,
        action: str,
        status: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        from core.account_graph import patch_account_graph

        with Session(engine) as session:
            model = session.get(AccountModel, int(account_id))
            if not model:
                return
            overview = session.get(AccountOverviewModel, int(account_id))
            summary = overview.get_summary() if overview else {}
            history = [
                dict(item)
                for item in summary.get("account_action_history") or []
                if isinstance(item, dict)
            ]
            history.append(
                {
                    "id": f"{action_id}:{status}:{len(history) + 1}",
                    "action_id": action_id,
                    "action": str(action or "manual_action"),
                    "status": str(status or "info"),
                    "message": str(message or "")[:1000],
                    "details": dict(details or {}),
                    "created_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
            )
            patch_account_graph(
                session,
                model,
                summary_updates={"account_action_history": history[-500:]},
            )
            session.commit()

    def get_run_item_activity(
        self,
        run_item_id: int,
        *,
        limit: int = 1000,
    ) -> dict[str, Any]:
        normalized_run_item_id = int(run_item_id or 0)
        if normalized_run_item_id <= 0:
            raise ValueError("运行账号 ID 无效")
        normalized_limit = max(1, min(int(limit or 1000), 5000))
        with Session(engine) as session:
            item = session.get(WorkbenchRunItemModel, normalized_run_item_id)
            if not item:
                raise ValueError("运行账号不存在")
            run = session.get(WorkbenchRunModel, item.run_id)
            if not run:
                raise ValueError("工作台运行不存在")
            task_events = session.exec(
                select(TaskEventModel)
                .where(TaskEventModel.task_id == run.task_id)
                .order_by(TaskEventModel.created_at, TaskEventModel.id)
            ).all()

        email = str(item.email or "").strip()
        account_id = int(item.account_id or 0)
        expected_subtask_id = f"workbench_item_{normalized_run_item_id}"
        events: list[dict[str, Any]] = []
        for event in task_events:
            detail = event.get_detail()
            try:
                event_run_item_id = int(detail.get("run_item_id") or 0)
            except (TypeError, ValueError):
                event_run_item_id = 0
            event_subtask_id = str(detail.get("subtask_id") or "")
            event_label = str(
                detail.get("subtask_label")
                or detail.get("email")
                or detail.get("account")
                or ""
            ).strip()
            belongs = (
                event_run_item_id == normalized_run_item_id
                or event_subtask_id == expected_subtask_id
                or (
                    event_run_item_id <= 0
                    and not event_subtask_id
                    and email
                    and event_label.casefold() == email.casefold()
                )
            )
            if not belongs:
                continue
            events.append(
                {
                    "id": f"task-event-{event.id}",
                    "task_id": event.task_id,
                    "type": event.type,
                    "level": event.level,
                    "message": str(event.message or ""),
                    "line": str(event.message or ""),
                    "detail": {
                        **detail,
                        "run_item_id": normalized_run_item_id,
                        "account_id": account_id or None,
                        "email": email,
                    },
                    "created_at": event.created_at,
                }
            )

        events.append(
            {
                "id": f"workbench-item-{normalized_run_item_id}",
                "task_id": run.task_id,
                "type": "summary",
                "level": (
                    "error"
                    if item.status == "failed"
                    else "warning"
                    if item.status in {"cancelled", "interrupted"}
                    else "success"
                    if item.status == "succeeded"
                    else "info"
                ),
                "message": (
                    f"{run.module_key.upper()} 账号流程状态：{item.status}"
                    f"{f'；{item.error_message}' if item.error_message else ''}"
                ),
                "line": "",
                "detail": {
                    "stage": item.stage,
                    "run_item_id": normalized_run_item_id,
                    "account_id": account_id or None,
                    "email": email,
                    "source": "workbench_summary",
                },
                "created_at": item.finished_at or item.updated_at,
            }
        )
        events.sort(key=lambda entry: str(entry.get("created_at") or ""))
        return {
            "run_item_id": normalized_run_item_id,
            "run_id": str(item.run_id or ""),
            "task_id": str(run.task_id or ""),
            "account_id": account_id or None,
            "email": email,
            "items": events[-normalized_limit:],
        }

    def get_account_activity(self, account_id: int, *, limit: int = 1000) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("账号 ID 无效")
        normalized_limit = max(1, min(int(limit or 1000), 5000))
        with Session(engine) as session:
            account = session.get(AccountModel, normalized_account_id)
            if not account:
                raise ValueError("账号不存在")
            overview = session.get(AccountOverviewModel, normalized_account_id)
            summary = overview.get_summary() if overview else {}
            account_email = str(account.email or "").strip()
            account_match = WorkbenchRunItemModel.account_id == normalized_account_id
            if account_email:
                account_match = account_match | (
                    func.lower(WorkbenchRunItemModel.email) == account_email.casefold()
                )
            rows = session.exec(
                select(WorkbenchRunItemModel, WorkbenchRunModel)
                .join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                )
                .where(account_match)
            ).all()
            run_item_ids = {int(item.id or 0) for item, _run in rows if int(item.id or 0) > 0}
            related_account_ids = {normalized_account_id} | {
                int(item.account_id or 0)
                for item, _run in rows
                if int(item.account_id or 0) > 0
            }
            run_task_ids = {str(run.task_id or "") for _item, run in rows if str(run.task_id or "")}
            codex_tasks: list[TaskModel] = []
            for task in session.exec(
                select(TaskModel).where(TaskModel.type == "codex_oauth")
            ).all():
                payload = task.get_payload()
                ids = {
                    int(raw or 0)
                    for raw in list(payload.get("ids") or []) + [payload.get("account_id")]
                    if int(raw or 0) > 0
                }
                if related_account_ids.intersection(ids):
                    codex_tasks.append(task)
            stored_log_task_ids = summary.get("workbench_log_task_ids")
            if not isinstance(stored_log_task_ids, list):
                stored_log_task_ids = []
            archived_task_ids = {
                str(value)
                for value in stored_log_task_ids
                if str(value or "").strip()
            }
            all_task_ids = run_task_ids | archived_task_ids | {str(task.id) for task in codex_tasks}
            task_events = (
                session.exec(
                    select(TaskEventModel)
                    .where(TaskEventModel.task_id.in_(all_task_ids))
                    .order_by(TaskEventModel.created_at, TaskEventModel.id)
                ).all()
                if all_task_ids
                else []
            )

        email = str(account.email or "")
        events: list[dict[str, Any]] = []
        for event in task_events:
            detail = event.get_detail()
            event_run_item_id = int(detail.get("run_item_id") or 0)
            label = str(detail.get("subtask_label") or detail.get("email") or "")
            event_account_id = int(detail.get("account_id") or 0)
            message = str(event.message or "")
            belongs = (
                event_run_item_id in run_item_ids
                or event_account_id in related_account_ids
                or (email and label.casefold() == email.casefold())
                or (
                    event.task_id in {str(task.id) for task in codex_tasks}
                    and (str(normalized_account_id) in label or str(normalized_account_id) in message or email in message)
                )
            )
            if not belongs:
                continue
            events.append(
                {
                    "id": f"task-event-{event.id}",
                    "task_id": event.task_id,
                    "type": event.type,
                    "level": event.level,
                    "message": message,
                    "line": message,
                    "detail": {**detail, "account_id": normalized_account_id, "email": email},
                    "created_at": event.created_at,
                }
            )
        for item, run in rows:
            events.append(
                {
                    "id": f"workbench-item-{item.id}",
                    "task_id": run.task_id,
                    "type": "summary",
                    "level": "error" if item.status == "failed" else "warning" if item.status in {"cancelled", "interrupted"} else "success" if item.status == "succeeded" else "info",
                    "message": f"{run.module_key.upper()} 账号流程状态：{item.status}{f'；{item.error_message}' if item.error_message else ''}",
                    "line": "",
                    "detail": {"stage": item.stage, "run_item_id": item.id, "account_id": normalized_account_id, "email": email, "source": "workbench_summary"},
                    "created_at": item.finished_at or item.updated_at,
                }
            )
        for task in codex_tasks:
            events.append(
                {
                    "id": f"codex-task-{task.id}",
                    "task_id": task.id,
                    "type": "summary",
                    "level": "success" if task.status == "succeeded" else "error" if task.status == "failed" else "warning" if task.status in {"cancelled", "interrupted"} else "info",
                    "message": f"Codex 补跑状态：{task.status}{f'；{task.error}' if task.error else ''}",
                    "line": "",
                    "detail": {"stage": "codex_followup", "account_id": normalized_account_id, "email": email, "source": "codex_summary"},
                    "created_at": task.finished_at or task.updated_at,
                }
            )
        for action in summary.get("account_action_history") or []:
            if not isinstance(action, dict):
                continue
            status = str(action.get("status") or "info")
            action_name = str(action.get("action") or "manual_action")
            events.append(
                {
                    "id": f"account-action-{action.get('id') or uuid.uuid4().hex}",
                    "task_id": str(action.get("action_id") or ""),
                    "type": "account_action",
                    "level": "success" if status == "succeeded" else "error" if status == "failed" else "info",
                    "message": str(action.get("message") or action_name),
                    "line": "",
                    "detail": {"stage": action_name, "account_id": normalized_account_id, "email": email, "source": "manual_action", **dict(action.get("details") or {})},
                    "created_at": action.get("created_at"),
                }
            )
        events.sort(key=lambda item: str(item.get("created_at") or ""))
        return {
            "account_id": normalized_account_id,
            "email": email,
            "total": len(events),
            "items": events[-normalized_limit:],
        }

    def _refresh_account_session_sync_legacy(self, account_id: int) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("账号 ID 无效")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("账号不存在")
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise ValueError("仅支持重新登录 ChatGPT 账号")
            email = str(model.email or "").strip()

        action_id = f"refresh_session_{uuid.uuid4().hex[:12]}"
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="session_refresh",
            status="started",
            message="已提交省流无头重新登录，正在获取新的 AT 和 Session",
        )
        profile = self.repository.get_profile("register")
        config = dict((profile or {}).get("config") or {})

        class ActionLogger:
            @staticmethod
            def log(*_args, **_kwargs):
                return None

            @staticmethod
            def is_cancel_requested() -> bool:
                return False

        try:
            from application.workbench_pipeline import _refresh_chatgpt_session_headless

            refreshed = _refresh_chatgpt_session_headless(
                account_id=normalized_account_id,
                email=email,
                config=config,
                run_item_id=0,
                logger=ActionLogger(),
            )
        except Exception as exc:
            deleted = _delete_account_after_terminal_session_refresh(
                normalized_account_id,
                exc,
            )
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="session_refresh",
                status="failed",
                message=f"重新获取 AT/Session 失败：{exc}",
                details={"error_type": type(exc).__name__, "deleted": deleted},
            )
            raise ValueError(f"重新获取 AT/Session 失败：{exc}") from exc

        subscription_result = self._verify_subscription_after_session_refresh(
            normalized_account_id,
        )
        details = {
            "driver": str(refreshed.get("driver") or "headless_low_traffic"),
            "refreshed_at": str(refreshed.get("refreshed_at") or ""),
            "token_changed": bool(refreshed.get("token_changed")),
            **subscription_result,
        }
        if details.get("deleted"):
            return {
                "ok": False,
                "account_id": normalized_account_id,
                "email": email,
                "error": str(details.get("subscription_error") or "账号已删除"),
                "error_type": "SubscriptionVerificationError",
                "at_refreshed": True,
                **details,
            }
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="session_refresh",
            status="succeeded",
            message="AT/Session 刷新完成，新的凭证已入库",
            details=details,
        )
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "email": email,
            **details,
        }

    def _verify_subscription_after_session_refresh(
        self,
        account_id: int,
        *,
        task_logger: Any = None,
    ) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if task_logger:
            task_logger.log(
                "新的 AT 已入库，正在继续验证 Free / Plus / Team 订阅",
                event_type="state",
                detail={
                    "stage": "session_refresh_subscription_verify",
                    "account_id": normalized_account_id,
                },
            )
        try:
            verified = self.verify_account_subscription(normalized_account_id)
        except Exception as exc:
            error_code = str(
                getattr(exc, "error_code", "") or "subscription_verify_failed"
            )
            error_text = str(exc)[:1000]
            if task_logger:
                task_logger.log(
                    f"新 AT 已获取，但订阅验证失败：{error_text}",
                    level="warning",
                    event_type="state",
                    detail={
                        "stage": "session_refresh_subscription_failed",
                        "account_id": normalized_account_id,
                        "error_code": error_code,
                    },
                )
            return {
                "subscription_verified": False,
                "subscription_error": error_text,
                "subscription_error_code": error_code,
                "subscription_checked_at": "",
                "plan": "",
                "plan_name": "",
                "deleted": error_code == "account_deleted",
            }

        plan = str(verified.get("plan") or "").strip().lower()
        plan_name = str(verified.get("plan_name") or plan.title()).strip()
        checked_at = str(verified.get("checked_at") or "")
        if task_logger:
            task_logger.log(
                f"新 AT 订阅验证完成：{plan_name or plan or 'Unknown'}",
                level="success",
                event_type="state",
                detail={
                    "stage": "session_refresh_subscription_ready",
                    "account_id": normalized_account_id,
                    "plan": plan,
                    "checked_at": checked_at,
                },
            )
        return {
            "subscription_verified": True,
            "subscription_error": "",
            "subscription_error_code": "",
            "subscription_checked_at": checked_at,
            "plan": plan,
            "plan_name": plan_name,
            "checked_at": checked_at,
            "deleted": False,
        }

    def run_account_session_refresh_task(
        self,
        account_id: int,
        *,
        action_id: str,
        task_logger: Any = None,
    ) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("Invalid account ID")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("Account does not exist")
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise ValueError("Only ChatGPT accounts support session refresh")
            email = str(model.email or "").strip()

        profile = self.repository.get_profile("register")
        config = dict((profile or {}).get("config") or {})
        if task_logger:
            task_logger.set_subtask(f"account_{normalized_account_id}", email)
            task_logger.set_current_email(email)

        class ActionLogger:
            @staticmethod
            def log(message: str, *args, **kwargs):
                if task_logger:
                    task_logger.log(str(message), *args, **kwargs)

            @staticmethod
            def is_cancel_requested() -> bool:
                return bool(task_logger and task_logger.is_cancel_requested())

        try:
            from application.workbench_pipeline import _refresh_chatgpt_session_headless

            refreshed = _refresh_chatgpt_session_headless(
                account_id=normalized_account_id,
                email=email,
                config=config,
                run_item_id=0,
                logger=ActionLogger(),
            )
        except Exception as exc:
            deleted = _delete_account_after_terminal_session_refresh(
                normalized_account_id,
                exc,
            )
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="session_refresh",
                status="failed",
                message=f"Refresh AT/Session failed: {exc}",
                details={
                    "error_type": type(exc).__name__,
                    "deleted": deleted,
                },
            )
            result = {
                "ok": False,
                "account_id": normalized_account_id,
                "email": email,
                "action_id": action_id,
                "error": str(exc)[:1000],
                "error_type": type(exc).__name__,
                "deleted": deleted,
            }
            if task_logger:
                task_logger.clear_current_email()
                task_logger.clear_subtask()
            return result

        subscription_result = self._verify_subscription_after_session_refresh(
            normalized_account_id,
            task_logger=task_logger,
        )
        if task_logger:
            task_logger.clear_current_email()
            task_logger.clear_subtask()
        details = {
            "driver": str(refreshed.get("driver") or "headless_low_traffic"),
            "refreshed_at": str(refreshed.get("refreshed_at") or ""),
            "token_changed": bool(refreshed.get("token_changed")),
            **subscription_result,
        }
        if details.get("deleted"):
            return {
                "ok": False,
                "account_id": normalized_account_id,
                "email": email,
                "action_id": action_id,
                "error": str(details.get("subscription_error") or "Account deleted"),
                "error_type": "SubscriptionVerificationError",
                "at_refreshed": True,
                **details,
            }
        action_message = (
            "Access token/session refreshed; subscription verified: "
            f"{details.get('plan_name') or details.get('plan')}"
            if details.get("subscription_verified")
            else "Access token/session refreshed; subscription verification failed"
        )
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="session_refresh",
            status="succeeded",
            message=action_message,
            details=details,
        )
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "email": email,
            "action_id": action_id,
            **details,
        }

    def queue_account_session_refresh(self, account_id: int) -> dict[str, Any]:
        result = self.queue_account_session_refresh_batch([account_id])
        items = list(result.get("items") or [])
        if not items:
            raise ValueError("Invalid account ID")
        item = items[0]
        if not item.get("ok"):
            raise ValueError(str(item.get("error") or "Unable to queue session refresh"))
        return item

    def queue_account_session_refresh_batch(self, account_ids: list[int]) -> dict[str, Any]:
        with _SESSION_REFRESH_CREATE_LOCK:
            return self._queue_account_session_refresh_batch(account_ids)

    def _queue_account_session_refresh_batch(self, account_ids: list[int]) -> dict[str, Any]:
        """Queue headless AT/session refreshes for a deduplicated account list."""
        normalized_ids: list[int] = []
        seen: set[int] = set()
        for value in account_ids or []:
            try:
                account_id = int(value or 0)
            except (TypeError, ValueError):
                continue
            if account_id > 0 and account_id not in seen:
                seen.add(account_id)
                normalized_ids.append(account_id)

        items: list[dict[str, Any]] = []
        valid_emails: dict[int, str] = {}
        active_by_account: dict[int, tuple[str, str]] = {}
        with Session(engine) as session:
            for account_id in normalized_ids:
                model = session.get(AccountModel, account_id)
                if model and str(model.platform or "").strip().lower() == "chatgpt":
                    valid_emails[account_id] = str(model.email or "").strip()
            active_tasks = session.exec(
                select(TaskModel).where(
                    TaskModel.type == "session_refresh",
                    TaskModel.status.in_(
                        ["pending", "claimed", "running", "cancel_requested"]
                    ),
                )
            ).all()
            for task in active_tasks:
                payload = task.get_payload()
                payload_ids = [
                    int(value)
                    for value in payload.get("ids") or []
                    if int(value or 0) > 0
                ]
                action_map = dict(payload.get("action_ids") or {})
                for account_id in payload_ids:
                    action_id = str(
                        action_map.get(str(account_id))
                        or action_map.get(account_id)
                        or ""
                    )
                    if account_id in normalized_ids and action_id:
                        active_by_account[account_id] = (
                            action_id,
                            str(task.id or ""),
                        )

        queued_ids: list[int] = []
        action_ids: dict[int, str] = {}
        task_id = ""
        for account_id in normalized_ids:
            email = valid_emails.get(account_id)
            if not email:
                message = "Account does not exist or is not a ChatGPT account"
                items.append(
                    {
                        "ok": False,
                        "accepted": False,
                        "account_id": account_id,
                        "status": "failed",
                        "message": message,
                        "error": message,
                    }
                )
                continue
            if account_id in active_by_account:
                active_action_id, active_task_id = active_by_account[account_id]
                items.append(
                    {
                        "ok": True,
                        "accepted": True,
                        "already_running": True,
                        "status": "started",
                        "account_id": account_id,
                        "email": email,
                        "action_id": active_action_id,
                        "task_id": active_task_id,
                    }
                )
                continue
            action_id = f"refresh_session_{uuid.uuid4().hex[:12]}"
            queued_ids.append(account_id)
            action_ids[account_id] = action_id
            self._record_account_action(
                account_id,
                action_id=action_id,
                action="session_refresh",
                status="started",
                message="Refresh AT/Session queued as a persistent background task",
            )

        if queued_ids:
            from application.tasks import create_session_refresh_task
            from services.task_runtime import task_runtime

            task = create_session_refresh_task(queued_ids, action_ids, concurrency=4)
            task_id = str(task.get("task_id") or task.get("id") or "")
            for account_id in queued_ids:
                items.append(
                    {
                        "ok": True,
                        "accepted": True,
                        "already_running": False,
                        "status": "started",
                        "account_id": account_id,
                        "email": valid_emails[account_id],
                        "action_id": action_ids[account_id],
                        "task_id": task_id,
                    }
                )
            task_runtime.wake_up()

        order = {account_id: index for index, account_id in enumerate(normalized_ids)}
        items.sort(
            key=lambda item: order.get(
                int(item.get("account_id") or 0), len(order)
            )
        )

        return {
            "ok": True,
            "total": len(normalized_ids),
            "accepted": sum(bool(item.get("accepted")) and not item.get("already_running") for item in items),
            "already_running": sum(bool(item.get("already_running")) for item in items),
            "failed": sum(not bool(item.get("ok")) for item in items),
            "items": items,
        }

    def get_account_session_refresh_status(
        self,
        account_id: int,
        action_id: str,
    ) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        normalized_action_id = str(action_id or "").strip()
        if normalized_account_id <= 0 or not normalized_action_id:
            raise ValueError("Invalid account refresh action")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("Account does not exist")
            email = str(model.email or "")
            overview = session.get(AccountOverviewModel, normalized_account_id)
            summary = overview.get_summary() if overview else {}
        matching = [
            dict(item)
            for item in summary.get("account_action_history") or []
            if isinstance(item, dict)
            and str(item.get("action") or "") == "session_refresh"
            and str(item.get("action_id") or "") == normalized_action_id
        ]
        if not matching:
            raise ValueError("Account refresh action does not exist")
        latest = matching[-1]
        details = dict(latest.get("details") or {})
        return {
            "ok": str(latest.get("status") or "") == "succeeded",
            "account_id": normalized_account_id,
            "email": email,
            "action_id": normalized_action_id,
            "status": str(latest.get("status") or "started"),
            "message": str(latest.get("message") or ""),
            "created_at": str(latest.get("created_at") or ""),
            "driver": str(details.get("driver") or ""),
            "refreshed_at": str(details.get("refreshed_at") or ""),
            "token_changed": bool(details.get("token_changed")),
            "error_type": str(details.get("error_type") or ""),
            "subscription_verified": details.get("subscription_verified"),
            "subscription_error": str(details.get("subscription_error") or ""),
            "subscription_error_code": str(
                details.get("subscription_error_code") or ""
            ),
            "subscription_checked_at": str(
                details.get("subscription_checked_at") or ""
            ),
            "plan": str(details.get("plan") or ""),
            "plan_name": str(details.get("plan_name") or ""),
        }

    @staticmethod
    def _mark_subscription_verification_failure(
        account_id: int,
        *,
        error_code: str,
        error: str,
        attempts: int = 0,
    ) -> str:
        checked_at = _utcnow().isoformat().replace("+00:00", "Z")
        with Session(engine) as session:
            model = session.get(AccountModel, int(account_id or 0))
            if not model:
                return checked_at
            from core.account_graph import patch_account_graph

            patch_account_graph(
                session,
                model,
                summary_updates={
                    "checked_at": checked_at,
                    "subscription_check": {
                        "status": "failed",
                        "ok": False,
                        "error_code": str(error_code or "subscription_verify_failed"),
                        "error": str(error or "")[:1000],
                        "attempt_count": max(0, int(attempts or 0)),
                        "checked_at": checked_at,
                    },
                },
            )
            session.commit()
        return checked_at

    def verify_account_subscription(self, account_id: int) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise SubscriptionVerificationError(
                "账号 ID 无效",
                error_code="account_id_invalid",
            )
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise SubscriptionVerificationError(
                    "账号不存在",
                    error_code="account_missing",
                )
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise SubscriptionVerificationError(
                    "仅支持验证 ChatGPT 账号订阅",
                    error_code="unsupported_platform",
                )
            account = build_platform_account(session, model)
            token = str(account.token or "").strip()
            email = str(model.email or "").strip()
            overview = session.get(AccountOverviewModel, normalized_account_id)
            overview_summary = overview.get_summary() if overview else {}
            legacy_extra = (
                dict(overview_summary.get("legacy_extra") or {})
                if isinstance(overview_summary.get("legacy_extra"), dict)
                else {}
            )
            account_extra = dict(account.extra or {}) if isinstance(account.extra, dict) else {}
            account_overview_extra = dict(account_extra.get("account_overview") or {}) if isinstance(account_extra.get("account_overview"), dict) else {}
            account_overview_legacy_extra = dict(account_overview_extra.get("legacy_extra") or {}) if isinstance(account_overview_extra.get("legacy_extra"), dict) else {}
            verification_session_token = str(
                account_extra.get("session_token")
                or account_extra.get("sessionToken")
                or account_overview_legacy_extra.get("session_token")
                or legacy_extra.get("session_token")
                or ""
            ).strip()
            verification_cookies = str(
                account_extra.get("cookies")
                or account_overview_legacy_extra.get("cookies")
                or legacy_extra.get("cookies")
                or ""
            ).strip()
        action_id = f"verify_subscription_{uuid.uuid4().hex[:12]}"
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="subscription_verify",
            status="started",
            message="已提交订阅验证，正在通过账号代理和注册代理池检查 Free / Plus",
        )
        if not token:
            self._mark_subscription_verification_failure(
                normalized_account_id,
                error_code="missing_access_token",
                error=f"账号缺少 Access Token: {email}",
            )
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_verify",
                status="failed",
                message=f"订阅验证失败：账号缺少 Access Token: {email}",
            )
            raise SubscriptionVerificationError(
                f"账号缺少 Access Token: {email}",
                error_code="missing_access_token",
            )

        profile = self.repository.get_profile("register")
        config = dict((profile or {}).get("config") or {})
        from application.workbench_pipeline import _mark_account_subscription, _resolve_local_proxy

        account_overview = (
            dict(account.extra.get("account_overview") or {})
            if isinstance(account.extra.get("account_overview"), dict)
            else {}
        )
        nested_legacy_extra = (
            dict(account_overview.get("legacy_extra") or {})
            if isinstance(account_overview.get("legacy_extra"), dict)
            else {}
        )
        proxy_used = str(
            account.extra.get("proxy_used")
            or nested_legacy_extra.get("proxy_used")
            or legacy_extra.get("proxy_used")
            or ""
        ).strip()
        trial_proxy_pool = str(config.get("trial_proxy_pool") or "").strip()
        proxy_pool = trial_proxy_pool or str(config.get("registration_proxy_pool") or "")
        preferred_account_proxy = "" if trial_proxy_pool else proxy_used
        if not normalize_proxy_lines(preferred_account_proxy) and not normalize_proxy_lines(proxy_pool):
            self._mark_subscription_verification_failure(
                normalized_account_id,
                error_code="proxy_pool_empty",
                error="账号代理和注册代理池均为空",
            )
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_verify",
                status="failed",
                message="订阅验证失败：账号代理和注册代理池均为空，已禁止本地 IP 直连",
            )
            raise SubscriptionVerificationError(
                "订阅验证需要账号代理或注册代理池，禁止使用本地 IP 直连",
                error_code="proxy_pool_empty",
            )
        config["local_proxy"] = _resolve_local_proxy(config)
        configured_attempts = config.get("subscription_proxy_attempts") or 5
        try:
            max_attempts = max(1, min(int(configured_attempts), 10))
        except (TypeError, ValueError):
            max_attempts = 5
        account_proxy_candidates = set(normalize_upi_proxy_lines(preferred_account_proxy))
        proxy_candidates = _subscription_proxy_candidates(
            preferred_account_proxy,
            proxy_pool,
            max_attempts=max_attempts,
        )
        if trial_proxy_pool:
            random.shuffle(proxy_candidates)
        attempts: list[dict[str, Any]] = []
        successful_proxy = ""
        result: dict[str, Any] = {}
        subscription: dict[str, Any] = {}
        plan = "unknown"
        terminal_error: Exception | None = None
        terminal_error_code = "subscription_verify_failed"

        for attempt_index, candidate in enumerate(proxy_candidates, start=1):
            attempt_config = dict(config)
            attempt_config["registration_proxy_pool"] = candidate
            attempt_config["upi_inout_proxy_pool"] = candidate
            try:
                result = legacy_engine_bridge.run(
                    "upi.subscription",
                    run_item_id=0,
                    input_data={
                        "access_token": token,
                        "session_token": verification_session_token,
                        "cookies": verification_cookies,
                    },
                    config=attempt_config,
                    timeout=max(
                        35.0,
                        float(attempt_config.get("subscription_check_timeout") or 25.0) + 10.0,
                    ),
                )
                subscription = (
                    dict(result.get("subscription") or {})
                    if isinstance(result.get("subscription"), dict)
                    else {}
                )
                plan = str(subscription.get("status") or "unknown").strip().lower()
                if plan not in {"free", "plus", "team"}:
                    raise SubscriptionVerificationError(
                        "订阅验证未返回明确的 Free / Plus / Team 状态",
                        error_code="unknown_plan",
                        attempts=attempt_index,
                    )
                successful_proxy = candidate
                attempts.append({"attempt": attempt_index, "status": "succeeded"})
                break
            except (LegacyBridgeError, SubscriptionVerificationError) as exc:
                error_code = (
                    exc.error_code
                    if isinstance(exc, SubscriptionVerificationError)
                    else _subscription_verification_error_code(exc)
                )
                terminal_error = exc
                terminal_error_code = error_code
                attempts.append(
                    {
                        "attempt": attempt_index,
                        "status": "failed",
                        "error_code": error_code,
                    }
                )
                if _is_explicitly_deleted_account_error(exc):
                    from infrastructure.accounts_repository import AccountsRepository

                    deleted = AccountsRepository().delete(normalized_account_id)
                    if deleted:
                        attempts.append(
                            {
                                "attempt": attempt_index,
                                "status": "account_deleted",
                                "reason": "remote_account_deleted_or_deactivated",
                            }
                        )
                        terminal_error = SubscriptionVerificationError(
                            "账号已被服务端明确标记为删除、停用或封禁，已从账号库删除",
                            error_code="account_deleted",
                            attempts=len(attempts),
                        )
                        terminal_error_code = "account_deleted"
                if error_code in {
                    "unauthorized",
                    "missing_access_token",
                    "account_id_missing",
                    "account_deleted",
                }:
                    break
                if error_code in {
                    "network_error",
                    "proxy_unavailable",
                    "timeout",
                    "http_403",
                    "rate_limited",
                    "http_429",
                    "http_500",
                    "http_502",
                    "http_503",
                    "http_504",
                } and attempt_index < len(proxy_candidates):
                    time.sleep(min(8.0, 1.5 * attempt_index))
                    continue
                break

        if not successful_proxy:
            error_text = str(terminal_error or "所有订阅验证代理均不可用")
            failed_at = self._mark_subscription_verification_failure(
                normalized_account_id,
                error_code=terminal_error_code,
                error=error_text,
                attempts=len(attempts),
            )
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_verify",
                status="failed",
                message=f"订阅验证失败：{error_text}",
                details={
                    "error_code": terminal_error_code,
                    "attempts": attempts,
                    "checked_at": failed_at,
                },
            )
            raise SubscriptionVerificationError(
                error_text,
                error_code=terminal_error_code,
                attempts=len(attempts),
            ) from terminal_error

        checked_at = _utcnow().isoformat().replace("+00:00", "Z")
        checked = {
            "plan": plan,
            "source": str(subscription.get("source") or ""),
            "account_id": str(subscription.get("account_id") or ""),
            "active": subscription.get("active"),
            "route": str(subscription.get("route") or result.get("route") or ""),
            "trial_eligible": subscription.get("trial_eligible"),
            "trial_state": str(subscription.get("trial_state") or ""),
            "trial_offers": list(subscription.get("trial_offers") or []),
            "checked_at": checked_at,
        }
        _mark_account_subscription(normalized_account_id, checked)
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if model:
                overview = session.get(AccountOverviewModel, normalized_account_id)
                summary = overview.get_summary() if overview else {}
                refreshed_legacy_extra = (
                    dict(summary.get("legacy_extra") or {})
                    if isinstance(summary.get("legacy_extra"), dict)
                    else {}
                )
                refreshed_legacy_extra["trial_proxy_used"] = successful_proxy
                from core.account_graph import patch_account_graph

                patch_account_graph(
                    session,
                    model,
                    summary_updates={"legacy_extra": refreshed_legacy_extra},
                )
                session.commit()
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="subscription_verify",
            status="succeeded",
            message=f"订阅验证完成：{plan.title()}",
            details={
                "plan": plan,
                "source": checked["source"],
                "route": checked["route"],
                "attempt_count": len(attempts),
                "proxy_source": (
                    "trial_pool"
                    if trial_proxy_pool
                    else "account"
                    if successful_proxy in account_proxy_candidates
                    else "pool"
                ),
            },
        )
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "email": email,
            "plan": plan,
            "plan_name": plan.title(),
            "checked_at": checked_at,
            "source": checked["source"],
            "route": checked["route"],
            "trial_eligible": checked.get("trial_eligible"),
            "trial_state": checked.get("trial_state"),
            "trial_offers": checked.get("trial_offers"),
            "attempt_count": len(attempts),
            "attempts": attempts,
            "proxy_source": (
                "trial_pool"
                if trial_proxy_pool
                else "account"
                if successful_proxy in account_proxy_candidates
                else "pool"
            ),
        }

    def get_account_export_line(self, account_id: int) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("账号 ID 无效")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("账号不存在")
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise ValueError("仅支持导出 ChatGPT 账号")
            account = build_platform_account(session, model)
            token = str(account.token or "").strip()
            email = str(model.email or "").strip()

        from application.workbench_pipeline import _ensure_account_mailbox_material

        try:
            material = _ensure_account_mailbox_material(normalized_account_id, email)
        except (LegacyBridgeError, ValueError) as exc:
            raise ValueError(f"读取邮箱凭证失败：{exc}") from exc
        source = str(material.get("source") or "").strip().lower()
        if source == "icloud":
            access_key = str(material.get("access_key") or "").strip()
            if not access_key:
                raise ValueError("iCloud 邮箱凭证不完整，缺少取件密钥")
            pickup_url = build_icloud_pickup_url(
                material.get("base_url"),
                code_url=material.get("code_url"),
            )
            totp_secret = str(account.extra.get("totp_secret") or "").strip()
            if totp_secret:
                # 开启过 2FA：账号-密码-2fa-密钥-取码地址
                parts = [
                    email,
                    str(account.password or "").strip(),
                    totp_secret,
                    access_key,
                    pickup_url,
                ]
            else:
                # 未开启 2FA：账号-密钥-取码地址
                parts = [email, access_key, pickup_url]
            line = "---".join(parts)
        elif source == "outlook":
            if not token:
                raise ValueError(f"账号缺少 Access Token: {email}")
            parts = [
                email,
                str(material.get("password") or "").strip(),
                str(material.get("client_id") or "").strip(),
                str(material.get("refresh_token") or "").strip(),
                token,
            ]
            if not all(parts):
                raise ValueError("Outlook 邮箱凭证不完整，缺少密码、Client ID 或 Refresh Token")
            line = "----".join(parts)
        elif source == "generic_api":
            if not token:
                raise ValueError(f"账号缺少 Access Token: {email}")
            parts = [email, str(material.get("code_url") or "").strip(), token]
            if not all(parts):
                raise ValueError("通用 API 邮箱凭证不完整，缺少取码地址")
            line = "----".join(parts)
        else:
            raise ValueError("未找到该账号对应的邮箱管理器凭证")
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "source": source,
            "field_count": len(parts),
            "line": line,
        }

    def export_icloud_accounts(self, account_ids: list[int]) -> ExportArtifact:
        normalized_ids: list[int] = []
        seen: set[int] = set()
        for raw in account_ids or []:
            account_id = int(raw or 0)
            if account_id > 0 and account_id not in seen:
                seen.add(account_id)
                normalized_ids.append(account_id)
        if not normalized_ids:
            raise ValueError("请先选择要导出的 iCloud 账号")

        lines: list[str] = []
        exported_ids: list[int] = []
        for account_id in normalized_ids:
            try:
                result = self.get_account_export_line(account_id)
            except ValueError:
                continue
            if result.get("source") != "icloud":
                continue
            line = str(result.get("line") or "").strip()
            if line:
                lines.append(line)
                exported_ids.append(account_id)
        if not lines:
            raise ValueError("所选账号中没有包含取件密钥的 iCloud 邮箱")

        for account_id in exported_ids:
            self.confirm_account_exported(account_id, export_format="icloud_mailbox_txt")
        timestamp = _utcnow().strftime("%Y%m%d-%H%M%S")
        return ExportArtifact(
            filename=f"icloud-mailboxes-{timestamp}.txt",
            media_type="text/plain; charset=utf-8",
            content="\r\n".join(lines) + "\r\n",
            exported_ids=exported_ids,
        )

    def confirm_account_exported(
        self,
        account_id: int,
        *,
        export_format: str = "manual_mailbox_line",
    ) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("账号 ID 无效")
        from core.account_graph import patch_account_graph

        now = _utcnow()
        now_iso = now.isoformat().replace("+00:00", "Z")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("账号不存在")
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise ValueError("仅支持确认 ChatGPT 账号导出状态")
            overview = session.get(AccountOverviewModel, normalized_account_id)
            summary = overview.get_summary() if overview else {}
            codex = dict(summary.get("codex_oauth") or {})
            previous_count = int(codex.get("exported_count") or 0)
            already_exported = previous_count > 0
            if not already_exported:
                codex["exported_at"] = now_iso
                codex["exported_count"] = 1
                codex["export_format"] = str(export_format or "manual_mailbox_line")
                codex["manual_export_confirmed"] = True
                codex["manual_export_confirmed_at"] = now_iso
                patch_account_graph(
                    session,
                    model,
                    summary_updates={"codex_oauth": codex},
                )
                session.commit()
            email = str(model.email or "").strip()

        self._record_account_action(
            normalized_account_id,
            action_id=f"confirm_export_{uuid.uuid4().hex[:12]}",
            action="manual_export_confirmed",
            status="succeeded",
            message="账号已手动确认导出，后续不再进入未导出列表",
            details={
                "already_exported": already_exported,
                "export_format": str(export_format or "manual_mailbox_line"),
            },
        )
        try:
            from services.workbench_backup import workbench_backup

            workbench_backup.request_snapshot("account_export_manually_confirmed")
        except Exception:
            pass
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "email": email,
            "already_exported": already_exported,
            "exported": True,
            "exported_count": max(1, previous_count),
            "exported_at": str(codex.get("exported_at") or now_iso),
            "export_format": str(codex.get("export_format") or "manual_mailbox_line"),
        }

    def cancel_account_subscription(self, account_id: int) -> dict[str, Any]:
        normalized_account_id = int(account_id or 0)
        if normalized_account_id <= 0:
            raise ValueError("账号 ID 无效")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise ValueError("账号不存在")
            if str(model.platform or "").strip().lower() != "chatgpt":
                raise ValueError("仅支持取消 ChatGPT 账号订阅")
            account = build_platform_account(session, model)
            overview = session.get(AccountOverviewModel, normalized_account_id)
            overview_summary = overview.get_summary() if overview else {}
            existing_cancellation = overview_summary.get("subscription_cancellation")
            if not isinstance(existing_cancellation, dict):
                existing_cancellation = {}
            token = str(account.token or "").strip()
            remote_account_id = str(
                account.extra.get("account_id")
                or account.extra.get("chatgpt_account_id")
                or ""
            ).strip()
            session_token = str(
                account.extra.get("session_token")
                or account.extra.get("sessionToken")
                or ""
            ).strip()
            email = str(model.email or "").strip()
        action_id = f"cancel_subscription_{uuid.uuid4().hex[:12]}"
        if existing_cancellation.get("status") == "cancelled" or existing_cancellation.get("will_renew") is False:
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_cancel",
                status="succeeded",
                message="取消订阅已确认，跳过重复执行",
                details={"already_cancelled": True},
            )
            return {
                **dict(existing_cancellation),
                "ok": True,
                "account_id": normalized_account_id,
                "email": email,
                "already_cancelled": True,
                "will_renew": False,
            }
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="subscription_cancel",
            status="started",
            message="已手动提交取消订阅，正在使用注册代理关闭自动续订",
        )
        if not token:
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_cancel",
                status="failed",
                message=f"取消订阅失败：账号缺少 Access Token: {email}",
            )
            raise ValueError(f"账号缺少 Access Token: {email}")

        profile = self.repository.get_profile("kakao")
        config = canonical_kakao_config(dict((profile or {}).get("config") or {}))
        from application.workbench_pipeline import _resolve_local_proxy

        registration_proxies = normalize_proxy_lines(
            str(account.extra.get("proxy_used") or config.get("registration_proxy_pool") or "")
        )
        if not registration_proxies:
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_cancel",
                status="failed",
                message="取消订阅失败：注册代理池为空，已禁止本地 IP 直连",
            )
            raise ValueError("取消订阅需要注册代理池，禁止使用本地 IP 直连")
        config["local_proxy"] = _resolve_local_proxy(config)
        config["registration_proxy_pool"] = registration_proxies[0]
        try:
            result = legacy_engine_bridge.run(
                "kakao.subscription_cancel",
                run_item_id=0,
                input_data={
                    "access_token": token,
                    "account_id": remote_account_id,
                    "session_token": session_token,
                },
                config=config,
                timeout=max(
                    90.0,
                    float(config.get("subscription_cancel_timeout") or 25.0) * 5 + 15.0,
                ),
            )
        except LegacyBridgeError as exc:
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_cancel",
                status="failed",
                message=f"取消订阅失败：{exc}",
            )
            raise ValueError(f"取消订阅失败：{exc}") from exc

        subscription = (
            dict(result.get("subscription") or {})
            if isinstance(result.get("subscription"), dict)
            else {}
        )
        if not result.get("ok") or subscription.get("will_renew") is not False:
            self._record_account_action(
                normalized_account_id,
                action_id=action_id,
                action="subscription_cancel",
                status="failed",
                message="取消请求未确认成功，请稍后刷新订阅状态再试",
            )
            raise ValueError("取消请求未确认成功，请稍后刷新订阅状态再试")
        cancelled_at = _utcnow().isoformat().replace("+00:00", "Z")
        from core.account_graph import patch_account_graph

        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if model:
                patch_account_graph(
                    session,
                    model,
                    summary_updates={
                        "subscription_will_renew": False,
                        "subscription_cancellation": {
                            "status": "cancelled",
                            "already_cancelled": bool(result.get("already_cancelled")),
                            "will_renew": False,
                            "cancellation_outcome": str(
                                subscription.get("cancellation_outcome") or "deactivate"
                            ),
                            "active_until": subscription.get("active_until"),
                            "route": str(result.get("route") or ""),
                            "cancelled_at": cancelled_at,
                        },
                    },
                )
                session.commit()
        self._record_account_action(
            normalized_account_id,
            action_id=action_id,
            action="subscription_cancel",
            status="succeeded",
            message="自动续订已取消并持久化",
            details={
                "already_cancelled": bool(result.get("already_cancelled")),
                "will_renew": False,
                "route": str(result.get("route") or ""),
                "cancelled_at": cancelled_at,
            },
        )
        return {
            "ok": True,
            "account_id": normalized_account_id,
            "email": email,
            "already_cancelled": bool(result.get("already_cancelled")),
            "route": str(result.get("route") or ""),
            "subscription": subscription,
            "cancelled_at": cancelled_at,
        }

    def test_proxy_pool(
        self,
        payload: dict[str, Any],
        *,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict:
        data = dict(payload or {})
        proxy_pool = str(data.get("proxy_pool") or "").strip()
        if not proxy_pool:
            raise ValueError("代理池不能为空")
        kind = str(data.get("kind") or "upi").strip().lower()
        if kind not in {
            "registration",
            "upi",
            "inout",
            "promotion",
            "kakao",
            "kakao_kr",
            "kakao_vn",
            "gopay_id",
            "gopay_th",
            "ideal_nl",
            "ideal_vn",
            "paypal_main",
            "paypal_auto_main",
            "paypal_oaics_main",
            "paypal_promotion",
            "paypal_gb",
            "paypal_jp",
            "direct_card_us",
            "direct_card_ph",
        }:
            raise ValueError("代理测试类型无效")
        local_proxy = str(data.get("local_proxy") or "").strip()
        if kind.startswith("paypal"):
            proxy_pool = normalized_paypal_proxy_pool(proxy_pool)
        if not local_proxy:
            from application.workbench_pipeline import _resolve_local_proxy

            local_proxy = _resolve_local_proxy({})
        if kind in {
            "kakao_kr",
            "kakao_vn",
            "gopay_id",
            "gopay_th",
            "ideal_nl",
            "ideal_vn",
            "paypal_main",
            "paypal_auto_main",
            "paypal_oaics_main",
            "paypal_promotion",
            "paypal_gb",
            "paypal_jp",
            "direct_card_us",
            "direct_card_ph",
        }:
            from application.workbench_pipeline import _resolve_local_proxy
            from workbenches.kakao_proxy_preflight import preflight_kakao_proxy_pool

            module_key = (
                "ideal"
                if kind.startswith("ideal_")
                else "paypal"
                if kind.startswith("paypal_")
                else "kakao"
                if kind.startswith("kakao_")
                else "gopay"
                if kind.startswith("gopay_")
                else ""
            )
            profile = (self.repository.get_profile(module_key) or {}) if module_key else {}
            config = (
                canonical_ideal_config(dict(profile.get("config") or {}))
                if module_key == "ideal"
                else canonical_paypal_config(dict(profile.get("config") or {}))
                if module_key == "paypal"
                else canonical_kakao_config(dict(profile.get("config") or {}))
                if module_key == "kakao"
                else canonical_gopay_config(dict(profile.get("config") or {}))
                if module_key == "gopay"
                else {}
            )
            outer_proxy = str(
                config.get("ideal_outer_proxy")
                or config.get("kakao_outer_proxy")
                or local_proxy
                or _resolve_local_proxy(config)
                or ""
            ).strip()
            access_token = ""
            token_account = ""
            access_tokens: list[tuple[str, str]] = []
            if kind in {
                "kakao_kr",
                "gopay_id",
                "ideal_nl",
                "paypal_main",
                "paypal_auto_main",
                "paypal_oaics_main",
                "paypal_gb",
            }:
                with Session(engine) as session:
                    credentials = session.exec(
                        select(AccountCredentialModel, AccountModel)
                        .join(
                            AccountModel,
                            AccountCredentialModel.account_id == AccountModel.id,
                        )
                        .where(AccountModel.platform == "chatgpt")
                        .where(AccountCredentialModel.scope == "platform")
                        .where(
                            AccountCredentialModel.key.in_(
                                ["access_token", "accessToken", "legacy_token"]
                            )
                        )
                        .where(AccountCredentialModel.value != "")
                        .order_by(
                            AccountCredentialModel.is_primary.desc(),
                            AccountModel.created_at.desc(),
                            AccountCredentialModel.id.desc(),
                        )
                        .limit(100)
                    ).all()
                for credential, account in credentials:
                    candidate = str(credential.value or "").strip()
                    if not candidate or any(item[0] == candidate for item in access_tokens):
                        continue
                    access_tokens.append((candidate, str(account.email or account.id or "")))
                if access_tokens:
                    access_token, token_account = access_tokens[0]
                if not access_token:
                    target_label = (
                        "PayPal main proxy preflight"
                        if kind
                        in {
                            "paypal_main",
                            "paypal_auto_main",
                            "paypal_oaics_main",
                            "paypal_gb",
                        }
                        else "GoPay checkout proxy preflight"
                        if kind == "gopay_id"
                        else "GoPay promotion proxy preflight"
                        if kind == "gopay_th"
                        else "checkout proxy preflight"
                    )
                    raise ValueError(
                        f"{target_label} requires at least one ChatGPT Access Token"
                    )
            try:
                requested_concurrency = int(data.get("concurrency") or 20)
                concurrency = max(1, min(requested_concurrency, 20))
                sample_size = max(1, min(int(data.get("sample_size") or 10), 100))
            except (TypeError, ValueError) as exc:
                raise ValueError("代理预检并发数或抽样数必须是数字") from exc
            result = preflight_kakao_proxy_pool(
                proxy_pool,
                role="checkout"
                if kind
                in {
                    "kakao_kr",
                    "gopay_id",
                    "ideal_nl",
                    "paypal_main",
                    "paypal_auto_main",
                    "paypal_oaics_main",
                    "paypal_gb",
                }
                else "promotion",
                access_token=access_token,
                access_tokens=access_tokens,
                outer_proxy=outer_proxy,
                concurrency=concurrency,
                sample_size=None if bool(data.get("full_scan")) else sample_size,
                expected_country=(
                    "NL"
                    if kind == "ideal_nl"
                    else "VN"
                    if kind == "ideal_vn"
                    else ""
                    if kind in {"paypal_auto_main", "paypal_oaics_main"}
                    else str(config.get("paypal_billing_country") or "JP")
                    if kind in {"paypal_main", "paypal_gb"}
                    else ""
                    if kind in {"paypal_promotion", "paypal_jp"}
                    else "KR"
                    if kind == "kakao_kr"
                    else "ID"
                    if kind == "gopay_id"
                    else "TH"
                    if kind == "gopay_th"
                    else "US"
                    if kind == "direct_card_us"
                    else "PH"
                    if kind == "direct_card_ph"
                    else "VN"
                ),
                allow_any_country=kind
                in {
                    "paypal_main",
                    "paypal_auto_main",
                    "paypal_oaics_main",
                    "paypal_promotion",
                    "paypal_gb",
                    "paypal_jp",
                },
                on_progress=progress_callback,
            )
            result["token_account"] = str(result.get("token_account") or token_account)
            result["full_scan"] = bool(data.get("full_scan"))
            return result
        try:
            sample_size = max(1, min(int(data.get("sample_size") or 10), 10))
        except (TypeError, ValueError) as exc:
            raise ValueError("代理测试数量必须是数字") from exc
        try:
            result = legacy_engine_bridge.run(
                "upi.proxy_test",
                run_item_id=0,
                input_data={
                    "proxy_pool": proxy_pool,
                    "local_proxy": local_proxy,
                    "kind": kind,
                    "sample_size": sample_size,
                },
                config={"local_proxy": local_proxy},
                timeout=max(30.0, min(90.0, 20.0 + ((sample_size + 4) // 5) * 15.0)),
            )
        except LegacyBridgeError as exc:
            raise ValueError(f"代理测试未能完成：{exc}") from exc
        return dict(result or {})

    def test_proxy_pool_events(
        self,
        payload: dict[str, Any],
    ) -> Iterator[dict[str, Any]]:
        events: Queue[dict[str, Any] | object] = Queue()
        finished = object()

        def progress(detail: dict[str, Any]) -> None:
            events.put({"type": "progress", **dict(detail or {})})

        def run() -> None:
            try:
                result = self.test_proxy_pool(
                    payload,
                    progress_callback=progress,
                )
                events.put({"type": "completed", "result": result})
            except Exception as exc:
                events.put(
                    {
                        "type": "error",
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                )
            finally:
                events.put(finished)

        threading.Thread(
            target=run,
            name="kakao-proxy-preflight-stream",
            daemon=True,
        ).start()
        while True:
            event = events.get()
            if event is finished:
                break
            yield event

    def test_foarge(self, payload: dict[str, Any]) -> dict:
        data = dict(payload or {})
        local_proxy = str(data.get("local_proxy") or "").strip()
        if not local_proxy:
            from application.workbench_pipeline import _resolve_local_proxy

            local_proxy = _resolve_local_proxy({})
        credential = str(data.get("credential") or "").strip()
        if not credential:
            raise ValueError("Foarge API 凭证不能为空")
        try:
            result = legacy_engine_bridge.run(
                "upi.foarge_test",
                run_item_id=0,
                input_data={
                    "credential": credential,
                    "base_url": str(
                        data.get("base_url") or "https://foarge.com/api/publisher/v1"
                    ).strip(),
                    "local_proxy": local_proxy,
                },
                config={"local_proxy": local_proxy},
                timeout=20.0,
            )
        except LegacyBridgeError as exc:
            raise ValueError(f"Foarge 连通性测试未能完成：{exc}") from exc
        return dict(result or {})

    def list_foarge_credentials(self, profile_id: int | None = None) -> dict[str, Any]:
        return self.repository.import_legacy_foarge_credential(profile_id)

    def add_foarge_credentials(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        credentials = [
            str(value or "").strip()
            for value in data.get("credentials") or []
            if str(value or "").strip()
        ]
        if not credentials:
            raise ValueError("Please add at least one Foarge CDK")
        return self.repository.add_foarge_credentials(
            data.get("profile_id"),
            credentials,
            auth_mode=str(data.get("auth_mode") or "api_key"),
        )

    def remove_foarge_credential(self, credential_id: str) -> dict[str, Any]:
        return self.repository.remove_foarge_credential(credential_id)

    def reset_foarge_credential(self, credential_id: str) -> dict[str, Any]:
        return self.repository.reset_foarge_credential(credential_id)

    def test_foarge_credential(self, credential_id: str) -> dict[str, Any]:
        record = self.repository.get_foarge_credential(credential_id, include_secret=True)
        if not record:
            raise ValueError("Foarge CDK does not exist")
        profile = self.repository.get_profile_by_id(int(record.get("profile_id") or 0)) or {}
        payment = dict(dict(profile.get("config") or {}).get("api_payment") or {})
        try:
            result = self.test_foarge(
                {
                    "credential": record.get("credential"),
                    "base_url": payment.get("base_url") or "https://foarge.com/api/publisher/v1",
                }
            )
        except ValueError as exc:
            message = str(exc)
            lowered = message.lower()
            status = "invalid" if any(value in lowered for value in ("401", "403", "404", "invalid")) else "error"
            self.repository.mark_foarge_credential(credential_id, status, error=message)
            raise
        self.repository.mark_foarge_credential(credential_id, "ready", used=True)
        return {"ok": True, "credential_id": credential_id, "result": result}

    def list_accounts(
        self,
        *,
        search: str = "",
        page: int = 1,
        page_size: int = 50,
        platform: str = "chatgpt",
        plan: str = "",
        validity_status: str = "",
        subscription_status: str = "",
        oai_chain_status: str = "",
        display_status: str = "",
        workflow_status: str = "",
        upi_status: str = "",
        codex_status: str = "",
        codex_export_status: str = "",
        sort_by: str = "created_at",
        sort_order: str = "desc",
        activity_module: str = "",
        include_filter_options: bool = False,
    ) -> dict:
        normalized_upi_status = str(workflow_status or upi_status or "").strip().lower()
        normalized_upi_status = UPI_WORKFLOW_ALIASES.get(normalized_upi_status, normalized_upi_status)
        if normalized_upi_status and normalized_upi_status not in UPI_WORKFLOW_STATUSES:
            raise ValueError(f"未知 UPI 工作流状态: {normalized_upi_status}")
        raw_codex_status = str(codex_status or "").strip().lower()
        normalized_codex_status = CODEX_STATUS_ALIASES.get(
            raw_codex_status,
            raw_codex_status,
        )
        if raw_codex_status and normalized_codex_status not in CODEX_STATUSES:
            raise ValueError(f"未知 Codex 补跑状态: {raw_codex_status}")
        normalized_export_status = str(codex_export_status or "").strip().lower()
        if normalized_export_status not in {"", "all", "exported", "unexported"}:
            raise ValueError(f"未知 Codex 导出状态: {codex_export_status}")
        if normalized_export_status == "all":
            normalized_export_status = ""
        repository_page = 1 if normalized_upi_status else page
        repository_page_size = 200 if normalized_upi_status else page_size
        total, models = self.repository.list_accounts(
            search=search,
            page=repository_page,
            page_size=repository_page_size,
            platform=platform,
            plan=plan,
            validity_status=validity_status,
            subscription_status=subscription_status,
            oai_chain_status=oai_chain_status,
            display_status=display_status,
            codex_status=normalized_codex_status,
            codex_export_status=(
                "" if normalized_upi_status else normalized_export_status
            ),
            sort_by=sort_by,
            sort_order=sort_order,
            activity_module=activity_module,
        )

        if normalized_upi_status and total > len(models):
            all_models = list(models)
            source_page = 2
            while len(all_models) < total:
                _ignored, page_models = self.repository.list_accounts(
                    search=search,
                    page=source_page,
                    page_size=200,
                    platform=platform,
                    plan=plan,
                    validity_status=validity_status,
                    subscription_status=subscription_status,
                    oai_chain_status=oai_chain_status,
                    display_status=display_status,
                    codex_status=normalized_codex_status,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    activity_module=activity_module,
                )
                if not page_models:
                    break
                all_models.extend(page_models)
                source_page += 1
            models = all_models
        workflow_by_id = _latest_upi_workflows(
            [int(model.id or 0) for model in models]
        )
        summary_account_ids: list[int] | None = None
        if normalized_upi_status:
            workflow_models = [
                model
                for model in models
                if workflow_by_id.get(
                    int(model.id or 0),
                    _serialize_latest_upi_workflow(None),
                )["status"]
                == normalized_upi_status
            ]
            summary_account_ids = [int(model.id or 0) for model in workflow_models]
            matched_models = workflow_models
            if normalized_export_status:
                exported_ids = self.repository.filter_account_ids_by_codex_export_status(
                    summary_account_ids,
                    normalized_export_status,
                )
                matched_models = [
                    model
                    for model in workflow_models
                    if int(model.id or 0) in exported_ids
                ]
            total = len(matched_models)
            start = (max(1, int(page or 1)) - 1) * max(1, min(int(page_size or 50), 200))
            models = matched_models[start : start + max(1, min(int(page_size or 50), 200))]
        items: list[dict[str, Any]] = []
        summary = self.repository.get_account_list_summary(
            search=search,
            platform=platform,
            plan=plan,
            validity_status=validity_status,
            subscription_status=subscription_status,
            oai_chain_status=oai_chain_status,
            display_status=display_status,
            codex_status=normalized_codex_status,
            account_ids=summary_account_ids,
        )
        summary["matched"] = total
        page_account_ids = [int(model.id or 0) for model in models if int(model.id or 0) > 0]
        upi_pool_by_id = self.repository.get_upi_account_pool_states(page_account_ids)
        with Session(engine) as session:
            overview_by_id = {
                int(item.account_id): item
                for item in (
                    session.exec(
                        select(AccountOverviewModel).where(
                            AccountOverviewModel.account_id.in_(page_account_ids)
                        )
                    ).all()
                    if page_account_ids
                    else []
                )
            }
            plus_confirmation_by_id: dict[int, str] = {}
            if page_account_ids:
                for run_item in session.exec(
                    select(WorkbenchRunItemModel).where(
                        WorkbenchRunItemModel.account_id.in_(page_account_ids)
                    )
                ).all():
                    confirmed_at = _plus_confirmation_from_result(run_item.get_result())
                    account_id = int(run_item.account_id or 0)
                    if confirmed_at and confirmed_at > plus_confirmation_by_id.get(account_id, ""):
                        plus_confirmation_by_id[account_id] = confirmed_at
            activity_query = (
                select(
                    WorkbenchRunItemModel.account_id.label("account_id"),
                    func.max(WorkbenchRunItemModel.updated_at).label("last_activity_at"),
                )
                .where(WorkbenchRunItemModel.account_id.in_(page_account_ids))
                .group_by(WorkbenchRunItemModel.account_id)
            )
            normalized_activity_module = str(activity_module or "").strip().lower()
            activity_query = (
                select(
                    WorkbenchRunItemModel.account_id.label("account_id"),
                    func.max(WorkbenchRunItemModel.updated_at).label("last_activity_at"),
                )
                .where(WorkbenchRunItemModel.account_id.in_(page_account_ids))
                .group_by(WorkbenchRunItemModel.account_id)
            )
            if normalized_activity_module:
                activity_query = activity_query.join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                ).where(WorkbenchRunModel.module_key == normalized_activity_module)
            latest_activity_by_id = {
                int(account_id): activity_at
                for account_id, activity_at in session.exec(activity_query).all()
                if account_id is not None
            } if page_account_ids else {}
            credential_keys_by_id: dict[int, set[str]] = {}
            platform_credentials_by_id: dict[int, list[dict[str, Any]]] = {}
            has_token_by_id: set[int] = set()
            credential_rows = (
                session.exec(
                    select(AccountCredentialModel)
                    .where(AccountCredentialModel.scope == "platform")
                    .where(AccountCredentialModel.account_id.in_(page_account_ids))
                ).all()
                if page_account_ids
                else []
            )
            for credential in credential_rows:
                platform_credentials_by_id.setdefault(int(credential.account_id), []).append(
                    {
                        "scope": credential.scope,
                        "key": credential.key,
                        "value": credential.value,
                        "credential_type": credential.credential_type,
                        "is_primary": credential.is_primary,
                    }
                )
                if str(credential.value or "").strip():
                    credential_keys_by_id.setdefault(int(credential.account_id), set()).add(
                        str(credential.key or "")
                    )
                    if credential.is_primary or credential.credential_type == "token":
                        has_token_by_id.add(int(credential.account_id))
            mailbox_by_id: dict[int, tuple[str, bool]] = {}
            if page_account_ids:
                mailbox_rows = session.exec(
                    select(ProviderAccountModel)
                    .where(ProviderAccountModel.account_id.in_(page_account_ids))
                    .where(ProviderAccountModel.provider_type == "mailbox")
                    .order_by(
                        ProviderAccountModel.updated_at.desc(),
                        ProviderAccountModel.id.desc(),
                    )
                ).all()
                for mailbox in mailbox_rows:
                    account_id = int(mailbox.account_id)
                    if account_id in mailbox_by_id:
                        continue
                    source = str(mailbox.provider_name or "").strip().lower()
                    credentials = mailbox.get_credentials()
                    if source == "icloud":
                        exportable = bool(str(credentials.get("access_key") or "").strip())
                    elif source == "outlook":
                        exportable = account_id in has_token_by_id and all(
                            str(credentials.get(key) or "").strip()
                            for key in ("password", "client_id", "refresh_token")
                        )
                    elif source == "generic_api":
                        exportable = account_id in has_token_by_id and bool(
                            str(credentials.get("code_url") or "").strip()
                        )
                    else:
                        exportable = False
                    mailbox_by_id[account_id] = (source, exportable)
            required_export_keys = {"access_token", "id_token", "account_id"}
            for detached in models:
                model = detached
                overview = overview_by_id.get(int(model.id or 0))
                overview_summary = overview.get_summary() if overview else {}
                effective_updated_at = _effective_account_updated_at(
                    model,
                    overview,
                    overview_summary,
                )
                legacy_extra = dict(overview_summary.get("legacy_extra") or {})
                plus_confirmed_at = str(
                    overview_summary.get("plus_confirmed_at")
                    or plus_confirmation_by_id.get(int(model.id or 0))
                    or (
                        legacy_extra.get("legacy_updated_at")
                        if str(legacy_extra.get("plan_type") or "").strip().lower() == "plus"
                        else ""
                    )
                    or ""
                ).strip()
                cancellation = overview_summary.get("subscription_cancellation")
                if not isinstance(cancellation, dict):
                    cancellation = {}
                subscription_check = overview_summary.get("subscription_check")
                if not isinstance(subscription_check, dict):
                    subscription_check = {}
                trial_eligibility = overview_summary.get("trial_eligibility")
                if not isinstance(trial_eligibility, dict):
                    trial_eligibility = {}
                from application.oai_chain_audits import sanitize_oai_chain_audit
                from core.platform_accounts import resolve_primary_token

                oai_chain_audit = sanitize_oai_chain_audit(
                    overview_summary.get("oai_chain_audit"),
                    access_token=resolve_primary_token(
                        model,
                        {"credentials": platform_credentials_by_id.get(int(model.id or 0), [])},
                    ),
                    account_validity_status=str(
                        getattr(overview, "validity_status", "") or "unknown"
                    ),
                )
                gcash_eligibility_state = gcash_eligibility_from_summary(
                    overview_summary,
                    allow_expired=True,
                )
                if gcash_eligibility_state is None and isinstance(
                    overview_summary.get("gcash_eligibility"), dict
                ):
                    gcash_eligibility_state = {
                        "status": "unknown",
                        "reason": "eligibility_rule_changed",
                        "message": "资格检测规则已更新，请重新检测 GCash 支付方式",
                        "retryable": True,
                    }
                items.append(
                    {
                        "id": int(model.id or 0),
                        "platform": model.platform,
                        "email": model.email,
                        "display_status": str(getattr(overview, "display_status", "") or "registered"),
                        "validity_status": str(getattr(overview, "validity_status", "") or "unknown"),
                        "plan_state": str(getattr(overview, "plan_state", "") or "unknown"),
                        "plan_name": str(getattr(overview, "plan_name", "") or ""),
                        "two_factor_enabled": bool(str(model.password or "").strip())
                        and any(
                            str(key or "").strip().lower() in {"totp", "totp_secret"}
                            for key in credential_keys_by_id.get(int(model.id or 0), set())
                        ),
                        "checked_at": getattr(overview, "checked_at", None),
                        "subscription_check": dict(subscription_check),
                        "trial_eligibility": dict(trial_eligibility),
                        # Keep expired unknown/error probes visible in the directory.
                        # They are not treated as eligible; the UI labels them as
                        # "GCash unknown" and shows the last failure reason.
                        "gcash_eligibility": gcash_eligibility_state,
                        "oai_chain_audit": oai_chain_audit,
                        "plus_confirmed_at": plus_confirmed_at or None,
                        "has_token": int(model.id or 0) in has_token_by_id,
                        "mailbox_source": mailbox_by_id.get(int(model.id or 0), ("", False))[0],
                        "mailbox_exportable": mailbox_by_id.get(int(model.id or 0), ("", False))[1],
                        "latest_workflow": workflow_by_id.get(
                            int(model.id or 0),
                            _serialize_latest_upi_workflow(None),
                        ),
                        "upi_pool": upi_pool_by_id.get(int(model.id or 0), {}),
                        "latest_codex": _serialize_latest_codex(
                            overview,
                            exportable=required_export_keys.issubset(
                                credential_keys_by_id.get(int(model.id or 0), set())
                            ),
                        ),
                        "link_workbench_failures": dict(
                            overview_summary.get("link_workbench_failures") or {}
                        ),
                        "subscription_cancellation": dict(cancellation),
                        "last_activity_at": latest_activity_by_id.get(int(model.id or 0))
                        or effective_updated_at
                        or model.created_at,
                        "created_at": model.created_at,
                        "updated_at": effective_updated_at,
                    }
                )
        result = {
            "total": total,
            "page": max(1, int(page or 1)),
            "summary": summary,
            "items": items,
        }
        if include_filter_options:
            result["filter_options"] = self.repository.get_account_filter_options(
                platform=platform
            )
        return result

    def _gcash_eligibility_targets(self, account_ids: list[int]) -> list[dict[str, Any]]:
        normalized_ids: list[int] = []
        seen: set[int] = set()
        for raw in account_ids or []:
            try:
                account_id = int(raw or 0)
            except (TypeError, ValueError):
                continue
            if account_id > 0 and account_id not in seen:
                seen.add(account_id)
                normalized_ids.append(account_id)
        if not normalized_ids:
            raise ValueError("请至少选择一个账号")

        priority = ("access_token", "accessToken", "legacy_token", "session_token", "sessionToken")
        credentials_by_id: dict[int, list[AccountCredentialModel]] = {}
        models_by_id: dict[int, AccountModel] = {}
        with Session(engine) as session:
            for model in session.exec(
                select(AccountModel).where(
                    AccountModel.id.in_(normalized_ids),
                    AccountModel.platform == "chatgpt",
                )
            ).all():
                models_by_id[int(model.id or 0)] = model
            if models_by_id:
                for credential in session.exec(
                    select(AccountCredentialModel)
                    .where(AccountCredentialModel.account_id.in_(list(models_by_id)))
                    .where(AccountCredentialModel.scope == "platform")
                ).all():
                    credentials_by_id.setdefault(int(credential.account_id), []).append(credential)

        targets: list[dict[str, Any]] = []
        for account_id in normalized_ids:
            model = models_by_id.get(account_id)
            if model is None:
                continue
            credentials = credentials_by_id.get(account_id, [])
            token = ""
            for key in priority:
                token = next(
                    (
                        str(item.value or "").strip()
                        for item in credentials
                        if str(item.key or "") == key and str(item.value or "").strip()
                    ),
                    "",
                )
                if token:
                    break
            if not token:
                token = next(
                    (
                        str(item.value or "").strip()
                        for item in credentials
                        if str(item.credential_type or "") == "token" and str(item.value or "").strip()
                    ),
                    "",
                )
            targets.append({
                "account_id": account_id,
                "email": str(model.email or "").strip(),
                "access_token": token,
            })
        return targets

    def get_gcash_eligibility_status(self, account_ids: list[int]) -> dict[str, Any]:
        targets = self._gcash_eligibility_targets(account_ids)
        items: list[dict[str, Any]] = []
        for target in targets:
            account_id = int(target["account_id"])
            token = str(target.get("access_token") or "")
            state = load_cached_gcash_eligibility(account_id, token) if token else None
            if state is None and token:
                saved_state = load_saved_gcash_eligibility(account_id, token)
                if saved_state is not None and saved_state.get("status") in {
                    "eligible",
                    "ineligible",
                }:
                    state = saved_state
            if state is not None:
                status = dict(state)
            elif token and gcash_eligibility_check_pending(account_id, token):
                status = {"status": "checking", "reason": "probe_in_progress"}
            elif not token:
                status = {"status": "unknown", "reason": "access_token_missing"}
            else:
                status = {"status": "unknown", "reason": "not_checked"}
            items.append({"account_id": account_id, "email": target["email"], **status})
        return {"items": items, "pending": sum(item.get("status") == "checking" for item in items)}

    def queue_gcash_eligibility_batch(self, account_ids: list[int], *, force: bool = False) -> dict[str, Any]:
        targets = self._gcash_eligibility_targets(account_ids)
        profile = self.repository.get_profile("gcash") or {}
        config = canonical_gcash_config(dict(profile.get("config") or {}))
        eligible_targets = [item for item in targets if str(item.get("access_token") or "").strip()]
        result = schedule_gcash_eligibility_checks(
            eligible_targets,
            config=config,
            max_new=len(eligible_targets),
            force=force,
        )
        status = self.get_gcash_eligibility_status(account_ids)
        status.update({"requested": len(targets), "missing_token": len(targets) - len(eligible_targets), **result})
        return status

    def get_codex_account_statuses(self, account_ids: list[int]) -> dict[str, Any]:
        normalized_ids: list[int] = []
        seen: set[int] = set()
        for raw in account_ids or []:
            account_id = int(raw or 0)
            if account_id > 0 and account_id not in seen:
                seen.add(account_id)
                normalized_ids.append(account_id)
        if not normalized_ids:
            return {"items": []}

        with Session(engine) as session:
            existing_ids = {
                int(item)
                for item in session.exec(
                    select(AccountModel.id).where(AccountModel.id.in_(normalized_ids))
                ).all()
                if int(item or 0) > 0
            }
            overview_by_id = {
                int(item.account_id): item
                for item in session.exec(
                    select(AccountOverviewModel).where(
                        AccountOverviewModel.account_id.in_(normalized_ids)
                    )
                ).all()
            }
            credential_keys_by_id: dict[int, set[str]] = {}
            for credential in session.exec(
                select(AccountCredentialModel)
                .where(AccountCredentialModel.account_id.in_(normalized_ids))
                .where(AccountCredentialModel.scope == "platform")
            ).all():
                if str(credential.value or "").strip():
                    credential_keys_by_id.setdefault(
                        int(credential.account_id), set()
                    ).add(str(credential.key or ""))

        required_export_keys = {"access_token", "id_token", "account_id"}
        return {
            "items": [
                {
                    "account_id": account_id,
                    "latest_codex": _serialize_latest_codex(
                        overview_by_id.get(account_id),
                        exportable=required_export_keys.issubset(
                            credential_keys_by_id.get(account_id, set())
                        ),
                    ),
                }
                for account_id in normalized_ids
                if account_id in existing_ids
            ]
        }

    def export_codex_accounts(self, payload: dict[str, Any]) -> ExportArtifact:
        data = dict(payload or {})
        export_format = str(data.get("format") or "cpa").strip().lower()
        if export_format not in {"cpa", "sub2api", "json"}:
            raise ValueError(f"不支持的 Codex 导出格式: {export_format}")

        ids: list[int] = []
        normalized_export_status = str(data.get("codex_export_status") or "").strip().lower()
        if normalized_export_status not in {"", "all", "exported", "unexported"}:
            raise ValueError(f"未知 Codex 导出状态: {normalized_export_status}")
        if normalized_export_status == "all":
            normalized_export_status = ""
        if bool(data.get("select_all_filtered")):
            page = 1
            while True:
                total, models = self.repository.list_accounts(
                    search=str(data.get("search") or ""),
                    page=page,
                    page_size=200,
                    platform="chatgpt",
                    plan=str(data.get("plan") or ""),
                    validity_status=str(data.get("validity_status") or ""),
                    subscription_status=str(data.get("subscription_status") or ""),
                    display_status=str(data.get("display_status") or ""),
                    codex_status="succeeded",
                )
                ids.extend(int(model.id or 0) for model in models if int(model.id or 0) > 0)
                if len(ids) >= total or not models:
                    break
                page += 1
        else:
            seen: set[int] = set()
            for raw in data.get("ids") or []:
                account_id = int(raw or 0)
                if account_id > 0 and account_id not in seen:
                    seen.add(account_id)
                    ids.append(account_id)

        if not ids:
            raise ValueError("没有选择可导出的补跑成功账号")
        with Session(engine) as session:
            successful_overviews = session.exec(
                select(AccountOverviewModel)
                .where(AccountOverviewModel.account_id.in_(ids))
                .where(AccountOverviewModel.codex_status == "succeeded")
            ).all()
            successful_ids = {int(item.account_id) for item in successful_overviews}
            exported_by_id = {
                int(item.account_id): int(
                    (item.get_summary().get("codex_oauth") or {}).get("exported_count") or 0
                ) > 0
                for item in successful_overviews
            }
            credential_rows = session.exec(
                select(AccountCredentialModel)
                .where(AccountCredentialModel.account_id.in_(ids))
                .where(AccountCredentialModel.scope == "platform")
            ).all()
            keys_by_account: dict[int, set[str]] = {}
            for row in credential_rows:
                if str(row.value or "").strip():
                    keys_by_account.setdefault(int(row.account_id), set()).add(str(row.key or ""))
        required_keys = {"access_token", "id_token", "account_id"}
        export_ids = [
            account_id
            for account_id in ids
            if account_id in successful_ids
            and required_keys.issubset(keys_by_account.get(account_id, set()))
            and (
                not normalized_export_status
                or exported_by_id.get(account_id, False)
                == (normalized_export_status == "exported")
            )
        ]
        if not export_ids:
            raise ValueError("所选账号中没有补跑成功且凭证完整的账号")

        selection = AccountExportSelection(platform="chatgpt", ids=export_ids)
        exports = AccountExportsService()
        if export_format == "cpa":
            artifact = exports.export_codex_cpa(selection)
        elif export_format == "sub2api":
            artifact = exports.export_codex_sub2api(selection)
        else:
            artifact = exports.export_codex_backup_json(selection)
        exported_ids = artifact.exported_ids or export_ids
        now = _utcnow()
        now_iso = now.isoformat().replace("+00:00", "Z")
        with Session(engine) as session:
            overviews = session.exec(
                select(AccountOverviewModel).where(AccountOverviewModel.account_id.in_(exported_ids))
            ).all()
            for overview in overviews:
                summary = overview.get_summary()
                codex = dict(summary.get("codex_oauth") or {})
                codex["exported_at"] = now_iso
                codex["exported_count"] = int(codex.get("exported_count") or 0) + 1
                codex["export_format"] = export_format
                summary["codex_oauth"] = codex
                overview.set_summary(summary)
                overview.updated_at = now
                session.add(overview)
            session.commit()
        try:
            from services.workbench_backup import workbench_backup

            workbench_backup.request_snapshot("codex_accounts_exported")
        except Exception:
            pass
        return artifact

    def create_run(self, module_key: str, payload: dict) -> dict:
        key = _normalized_module(module_key)
        manifest = get_workbench(key)
        entry_mode = str(payload.get("entry_mode") or ENTRY_AUTO_REGISTER).strip().lower()
        if entry_mode not in manifest.entry_modes:
            raise ValueError(f"{key} 不支持入口模式: {entry_mode}")

        client_request_id = str(payload.get("client_request_id") or "").strip() or None
        if client_request_id:
            existing = self.repository.get_run_by_client_request(client_request_id)
            if existing:
                if existing["module_key"] != key:
                    raise ValueError("client_request_id 已被其他工作台使用")
                return {
                    "ok": True,
                    "idempotent": True,
                    "run": existing,
                    "task": self._get_task(existing["task_id"]),
                }

        profile = self._resolve_profile(key, payload.get("profile_id"))
        config_snapshot = dict((profile or {}).get("config") or {})
        config_snapshot.update(dict(payload.get("options") or {}))
        config_snapshot = _canonical_followup_config(config_snapshot)
        if key == "upi":
            config_snapshot = canonical_upi_config(config_snapshot)
            payment = dict(config_snapshot.get("api_payment") or {})
            if payment.get("enabled"):
                pool = self.repository.import_legacy_foarge_credential(
                    int((profile or {}).get("id") or 0)
                )
                if int(pool.get("usable") or 0) <= 0:
                    raise ValueError("Foarge is enabled but the CDK pool has no usable credential")
                payment.pop("credential", None)
                payment["credential_pool_enabled"] = True
                payment["credential_pool_count"] = int(pool.get("total") or 0)
                config_snapshot["api_payment"] = payment
        elif key == "kakao":
            config_snapshot = canonical_kakao_config(config_snapshot)
        elif key == "gopay":
            config_snapshot = canonical_gopay_config(config_snapshot)
            if not str(config_snapshot.get("gopay_id_proxy_pool") or "").strip():
                raise ValueError("GoPay Indonesia ID proxy pool is required")
            if not str(config_snapshot.get("gopay_th_proxy_pool") or "").strip():
                raise ValueError("GoPay Thailand TH proxy pool is required")
        elif key == "ideal":
            config_snapshot = canonical_ideal_config(config_snapshot)
            if not str(config_snapshot.get("ideal_nl_proxy_pool") or "").strip():
                raise ValueError("iDEAL Netherlands NL proxy pool is required")
            if not str(config_snapshot.get("ideal_vn_proxy_pool") or "").strip():
                raise ValueError("iDEAL Vietnam VN promotion proxy pool is required")
        elif key == "gcash":
            config_snapshot = canonical_gcash_config(config_snapshot)
            if not str(config_snapshot.get("gcash_checkout_proxy_pool") or "").strip():
                raise ValueError("GCash Philippines checkout proxy pool is required")
            if not str(config_snapshot.get("gcash_promotion_proxy_pool") or "").strip():
                raise ValueError("GCash promotion proxy pool is required")
        elif key == "paypal":
            config_snapshot = canonical_paypal_config(config_snapshot)
            if not str(config_snapshot.get("paypal_main_proxy_pool") or "").strip():
                raise ValueError("PayPal main proxy pool is required")

        def prepare_and_create() -> dict:
            if client_request_id:
                existing_run = self.repository.get_run_by_client_request(client_request_id)
                if existing_run:
                    if existing_run["module_key"] != key:
                        raise ValueError("client_request_id 已被其他工作台使用")
                    return {
                        "ok": True,
                        "idempotent": True,
                        "run": existing_run,
                        "task": self._get_task(existing_run["task_id"]),
                    }
            prepared = self._prepare_inputs(key, entry_mode, payload)
            if key == "kakao" and dict(config_snapshot.get("api_payment") or {}).get(
                "enabled"
            ):
                payment = dict(config_snapshot.get("api_payment") or {})
                provider = kakao_payment_provider(payment.get("provider"))
                pool_key = (
                    "payment_link_cdk_pool"
                    if provider == KAKAO_PAYMENT_LINK_API
                    else "cdk_pool"
                )
                if not str(payment.get(pool_key) or "").strip():
                    raise ValueError(
                        "韩国支付已启用，但当前支付方式的 CDK 池为空"
                    )
                missing_session = [
                    item
                    for item in prepared
                    if provider != KAKAO_PAYMENT_LINK_API
                    and not bool(
                        dict(item.get("credential") or {}).get("needs_registration")
                    )
                    and not _chatgpt_session_credential(
                        dict(item.get("credential") or {})
                    )
                ]
                if missing_session:
                    labels = ", ".join(
                        str(item.get("email") or f"#{index + 1}")
                        for index, item in enumerate(missing_session[:5])
                    )
                    raise ValueError(
                        "韩国 Customer API 支付需要 ChatGPT Session Cookie 或 Session JSON。"
                        "只粘贴 AT 时，请使用账号库中已保存 Session 的同一账号，"
                        f"或同时粘贴 Session JSON（缺少 Session: {labels}）"
                    )
            return self._create_prepared_run(
                module_key=key,
                entry_mode=entry_mode,
                profile=profile,
                config_snapshot=config_snapshot,
                prepared=prepared,
                concurrency=payload.get("concurrency"),
                client_request_id=client_request_id,
            )

        if key in {"upi", "kakao", "gcash"} and entry_mode == ENTRY_EXISTING_ACCOUNTS:
            with _WORKBENCH_INVENTORY_CREATE_LOCK:
                return prepare_and_create()
        return prepare_and_create()

    def list_runs(
        self,
        module_key: str,
        *,
        status: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> dict:
        key = _normalized_module(module_key)
        total, items = self.repository.list_runs(
            key,
            status=str(status or "").strip(),
            page=page,
            page_size=page_size,
        )
        return {"total": total, "page": max(1, int(page or 1)), "items": items}

    def get_active_run(self, module_key: str) -> dict:
        key = _normalized_module(module_key)
        return {"run": self.repository.get_active_run(key)}

    def get_run(self, run_id: str, *, include_items: bool = True) -> dict | None:
        run = self.repository.get_run(str(run_id or ""))
        if not run:
            return None
        reconcile_workbench_run(run["id"])
        run = self.repository.get_run(run["id"])
        result = {
            "run": run,
            "task": self._get_task(run["task_id"]),
        }
        if include_items:
            result["items"] = self.repository.list_items(run["id"])
        return result

    def list_results(self, run_id: str, *, page: int = 1, page_size: int = 50) -> dict | None:
        run = self.repository.get_run(str(run_id or ""))
        if not run:
            return None
        total, items = self.repository.list_results(run["id"], page=page, page_size=page_size)
        key = str(run.get("module_key") or "").strip().lower()
        if key in {"upi", "kakao", "gcash"}:
            account_ids = [
                int(item.get("account_id") or 0)
                for item in items
                if int(item.get("account_id") or 0) > 0
            ]
            if key == "upi":
                pool_states = self.repository.get_upi_account_pool_states(account_ids)
            elif key == "kakao":
                pool_states = self.repository.get_kakao_account_pool_states(account_ids)
            else:
                pool_states = self.repository.get_gcash_account_pool_states(account_ids)
            for item in items:
                account_id = int(item.get("account_id") or 0)
                item["account_pool"] = dict(pool_states.get(account_id) or {})
        return {"total": total, "page": max(1, int(page or 1)), "items": items}

    def list_module_results(
        self,
        module_key: str,
        *,
        page: int = 1,
        page_size: int = 200,
    ) -> dict[str, Any]:
        key = _normalized_module(module_key)
        total, items = self.repository.list_module_results(
            key,
            page=page,
            page_size=page_size,
        )
        if key in {"upi", "kakao", "gcash"}:
            account_ids = [
                int(item.get("account_id") or 0)
                for item in items
                if int(item.get("account_id") or 0) > 0
            ]
            if key == "upi":
                pool_states = self.repository.get_upi_account_pool_states(account_ids)
            elif key == "kakao":
                pool_states = self.repository.get_kakao_account_pool_states(account_ids)
            else:
                pool_states = self.repository.get_gcash_account_pool_states(account_ids)
            for item in items:
                account_id = int(item.get("account_id") or 0)
                item["account_pool"] = dict(pool_states.get(account_id) or {})
        return {"total": total, "page": max(1, int(page or 1)), "items": items}

    def get_gcash_qr_image(self, item_id: int) -> Path:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("GCash result item does not exist")
        run = self.repository.get_run(str(item.run_id or "")) or {}
        if str(run.get("module_key") or "").strip().lower() != "gcash":
            raise ValueError("Result item is not a GCash item")
        result = item.get_result()
        image = (
            dict(result.get("gcash_qr_image") or {})
            if isinstance(result.get("gcash_qr_image"), dict)
            else {}
        )
        if not image.get("available"):
            raise ValueError("GCash QR image is not available")
        data_dir = Path(
            os.getenv("APP_DATA_DIR")
            or (Path(__file__).resolve().parent.parent / "data")
        ).expanduser().resolve()
        expected_root = (
            data_dir / "runtime-artifacts" / str(normalized_item_id)
        ).resolve()
        target = (expected_root / "gcash-qr.png").resolve()
        if target.parent != expected_root or not target.is_file():
            raise ValueError("GCash QR image file is missing")
        return target

    def mark_gcash_qr_image_copied(self, item_id: int) -> dict[str, Any]:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("GCash result item does not exist")
        run = self.repository.get_run(str(item.run_id or "")) or {}
        if str(run.get("module_key") or "").strip().lower() != "gcash":
            raise ValueError("Result item is not a GCash item")
        result = item.get_result()
        image = result.get("gcash_qr_image")
        if not isinstance(image, dict) or not image.get("available"):
            raise ValueError("GCash QR image is not available")
        copied_at = _utcnow().isoformat().replace("+00:00", "Z")
        result["gcash_qr_image"] = {
            **image,
            "copied": True,
            "copied_at": copied_at,
            "copy_status": "success",
        }
        updated = self.repository.update_item(normalized_item_id, result=result) or {}
        updated_result = updated.get("result") if isinstance(updated, dict) else result
        updated_image = dict((updated_result or {}).get("gcash_qr_image") or result["gcash_qr_image"])
        return {"ok": True, "item_id": normalized_item_id, "gcash_qr_image": updated_image}

    def show_gcash_browser(self, item_id: int) -> dict[str, Any]:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("GCash result item does not exist")
        run = self.repository.get_run(
            str(item.run_id or ""), include_secret=True
        ) or {}
        if str(run.get("module_key") or "").strip().lower() != "gcash":
            raise ValueError("Result item is not a GCash item")
        if str(item.status or "").strip().lower() not in {
            "pending",
            "claimed",
            "queued",
            "running",
            "extracting",
        }:
            raise ValueError("GCash browser is no longer running")
        result = item.get_result()
        control = (
            dict(result.get("gcash_browser_control") or {})
            if isinstance(result.get("gcash_browser_control"), dict)
            else {}
        )
        if not control.get("can_show"):
            raise ValueError("GCash 浏览器 profile 尚未创建或已经关闭")
        profile_id = str(control.get("profile_id") or "").strip()
        if not profile_id:
            raise ValueError("GCash 运行记录缺少 Roxy profile id")
        if control.get("visible"):
            control.update(
                {
                    "requested": False,
                    "viewed_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
            )
            latest = self.repository.get_item_model(normalized_item_id)
            latest_result = latest.get_result() if latest else result
            latest_result["gcash_browser_control"] = control
            self.repository.update_item(normalized_item_id, result=latest_result)
            return {
                "ok": True,
                "status": "visible",
                "already_visible": True,
                "page": "chatgpt_logged_in",
            }
        register_profile = self.repository.get_profile("register") or {}
        config = {
            **dict(register_profile.get("config") or {}),
            **dict(run.get("config_snapshot") or {}),
        }
        control["requested"] = True
        result["gcash_browser_control"] = control
        self.repository.update_item(normalized_item_id, result=result)
        try:
            legacy_engine_bridge.run(
                "gcash.show_browser",
                run_item_id=normalized_item_id,
                input_data={"profile_id": profile_id},
                config=config,
                timeout=120,
            )
        except Exception as exc:
            control["requested"] = False
            control["error"] = str(exc)[:500]
            result["gcash_browser_control"] = control
            self.repository.update_item(normalized_item_id, result=result)
            raise ValueError(f"打开 GCash 账号窗口失败: {exc}") from exc
        control.update(
            {
                "visible": True,
                "requested": False,
                "viewed_at": _utcnow().isoformat().replace("+00:00", "Z"),
            }
        )
        latest = self.repository.get_item_model(normalized_item_id)
        latest_result = latest.get_result() if latest else result
        latest_result["gcash_browser_control"] = control
        self.repository.update_item(normalized_item_id, result=latest_result)
        return {"ok": True, "status": "visible"}

    def clear_module_failed_results(self, module_key: str) -> dict[str, Any]:
        key = _normalized_module(module_key)
        result = self.repository.clear_module_failed_results(key)
        from services.workbench_backup import workbench_backup

        workbench_backup.request_snapshot("workbench_failed_results_cleared")
        return {"ok": True, **result}

    def reconcile_upi_item(self, item_id: int) -> dict[str, Any]:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("UPI 账号记录不存在")
        source = self.repository.get_run(str(item.run_id or ""), include_secret=True)
        if not source or str(source.get("module_key") or "") != "upi":
            raise ValueError("该记录不属于 UPI 工作台")

        result = dict(item.get_result() or {})
        credential = dict(item.get_credential() or {})
        account_id = int(item.account_id or result.get("account_id") or 0)
        email = str(item.email or result.get("email") or "").strip()
        token = str(
            credential.get("access_token")
            or credential.get("accessToken")
            or credential.get("token")
            or ""
        ).strip()
        if account_id and not token:
            with Session(engine) as session:
                account_model = session.get(AccountModel, account_id)
                if account_model:
                    account = build_platform_account(session, account_model)
                    token = str(account.token or "").strip()
                    email = email or str(account_model.email or "").strip()
        if not token:
            raise ValueError("该账号缺少 Access Token，无法重新检查套餐")

        config = canonical_upi_config(dict(source.get("config_snapshot") or {}))
        from application.workbench_pipeline import (
            _mark_account_plus,
            _mark_account_subscription,
            _resolve_local_proxy,
            _schedule_codex_oauth_followup,
        )

        config["local_proxy"] = _resolve_local_proxy(config)
        checked_at = _utcnow().isoformat().replace("+00:00", "Z")
        payment_task_id = str(
            result.get("payment_task_id")
            or dict(result.get("upi_state") or {}).get("payment_task_id")
            or dict(result.get("payment") or {}).get("job_id")
            or ""
        ).strip()
        payment_config = dict(config.get("api_payment") or {})
        payment_result: dict[str, Any] = {}
        payment_error = ""
        if payment_task_id and payment_config.get("enabled"):
            preferred_id = str(
                result.get("foarge_credential_id")
                or dict(result.get("payment") or {}).get("credential_id")
                or ""
            ).strip()
            try:
                pool = self.repository.list_foarge_credentials(
                    int(source.get("profile_id") or 0),
                    include_secret=True,
                    usable_only=True,
                )
            except RuntimeError:
                pool = {"items": []}
            candidates = [dict(entry) for entry in pool.get("items") or []]
            candidates.sort(key=lambda entry: str(entry.get("id") or "") != preferred_id)
            legacy = str(payment_config.get("credential") or "").strip()
            if legacy and not candidates:
                candidates = [{"id": "legacy_single", "credential": legacy}]
            errors: list[str] = []
            for candidate in candidates:
                candidate_config = dict(config)
                candidate_payment = dict(payment_config)
                candidate_payment["credential"] = str(candidate.get("credential") or "")
                candidate_payment.pop("credentials", None)
                candidate_config["api_payment"] = candidate_payment
                try:
                    payment_response = legacy_engine_bridge.run(
                        "upi.payment_status",
                        run_item_id=normalized_item_id,
                        input_data={
                            "task_id": payment_task_id,
                            "link_expires_at": result.get("link_expires_at") or "",
                        },
                        config=candidate_config,
                        timeout=max(20.0, float(payment_config.get("status_timeout") or 15.0) + 10.0),
                    )
                    payment_result = dict(payment_response.get("payment") or {})
                    matched_id = str(candidate.get("id") or "")
                    if matched_id:
                        payment_result["credential_id"] = matched_id
                        result["foarge_credential_id"] = matched_id
                        if matched_id != "legacy_single":
                            self.repository.mark_foarge_credential(matched_id, "ready", used=True)
                    break
                except Exception as exc:
                    errors.append(f"{candidate.get('id') or 'credential'}: {type(exc).__name__}: {exc}")
            if not payment_result and errors:
                payment_error = "; ".join(errors)[-2000:]

        subscription_error = ""
        subscription: dict[str, Any] = {}
        try:
            response = legacy_engine_bridge.run(
                "upi.subscription",
                run_item_id=normalized_item_id,
                input_data={"access_token": token},
                config=config,
                timeout=max(35.0, float(config.get("subscription_check_timeout") or 25.0) + 10.0),
            )
            raw_subscription = dict(response.get("subscription") or {})
            plan = str(raw_subscription.get("status") or "unknown").strip().lower()
            subscription = {
                "plan": plan if plan in {"free", "plus", "team"} else "unknown",
                "source": str(raw_subscription.get("source") or ""),
                "account_id": str(raw_subscription.get("account_id") or ""),
                "active": raw_subscription.get("active"),
                "route": str(raw_subscription.get("route") or ""),
                "checked_at": checked_at,
            }
        except Exception as exc:
            subscription_error = f"{type(exc).__name__}: {exc}"

        if not subscription and payment_error:
            raise ValueError(f"支付状态与套餐状态均刷新失败：{payment_error}; {subscription_error}")

        plan = str(subscription.get("plan") or "unknown")
        if subscription:
            _mark_account_subscription(account_id, subscription)
        if payment_result:
            result["payment"] = {**dict(result.get("payment") or {}), **payment_result}
            result["payment_task_id"] = str(payment_result.get("job_id") or payment_task_id)
            result["payment_status"] = str(payment_result.get("status") or "")
            result["remote_status"] = str(payment_result.get("remote_status") or "")
            if payment_result.get("link_expires_at"):
                result["link_expires_at"] = payment_result["link_expires_at"]
        if subscription:
            result["postflight_plan"] = plan

        reconciliation = {
            "checked_at": checked_at,
            "payment": payment_result,
            "payment_error": payment_error,
            "postcheck": subscription,
            "subscription_error": subscription_error,
            "terminal": "plus_confirmed" if plan in {"plus", "team"} else "not_confirmed",
            "source": "manual_reconciliation",
        }
        result["manual_reconciliation"] = reconciliation
        result["reconciliation"] = {**dict(result.get("reconciliation") or {}), **reconciliation}
        upi_state = dict(result.get("upi_state") or {})
        history = [dict(entry) for entry in upi_state.get("history") or [] if isinstance(entry, dict)]
        history.append(
            {
                "stage": "terminal_plus_confirmed" if plan in {"plus", "team"} else "plus_recheck",
                "at": checked_at,
                "message": "手动对账确认 Plus" if plan in {"plus", "team"} else "手动对账完成，尚未确认 Plus",
            }
        )
        upi_state.update(
            {
                "current_stage": "terminal_plus_confirmed" if plan in {"plus", "team"} else "plus_recheck",
                "terminal": "plus_confirmed" if plan in {"plus", "team"} else upi_state.get("terminal"),
                "postflight_plan": plan,
                "postcheck": subscription,
                "payment_task_id": str(result.get("payment_task_id") or payment_task_id),
                "remote_status": str(result.get("remote_status") or ""),
                "history": history[-200:],
            }
        )
        result["upi_state"] = upi_state

        followup: dict[str, Any] = dict(result.get("codex_followup") or {})
        status_changes: dict[str, Any] = {
            "result": result,
            "stage": "plus_recheck",
        }
        if plan in {"plus", "team"}:
            _mark_account_plus(account_id, subscription)

            class _RecoveryLogger:
                def log(_self, message: str, **kwargs: Any) -> None:
                    self._record_account_action(
                        account_id,
                        action_id=f"upi_reconcile_{normalized_item_id}",
                        action="codex_followup",
                        status="info",
                        message=message,
                        details=dict(kwargs.get("detail") or {}),
                    )

            live_codex = self.get_codex_account_statuses([account_id]).get("items") or []
            latest_codex = dict(live_codex[0].get("latest_codex") or {}) if live_codex else {}
            if str(latest_codex.get("status") or "") != "succeeded":
                followup = _schedule_codex_oauth_followup(
                    config,
                    account_id,
                    _RecoveryLogger(),
                    registration=(result.get("registration") if isinstance(result.get("registration"), dict) else None),
                )
                result["codex_followup"] = followup
            status_changes.update(
                status="succeeded",
                stage="completed",
                error_code="",
                error_message="",
                finished_at=_utcnow(),
            )

        updated = self.repository.update_item(normalized_item_id, **status_changes)
        self.repository.summarize_run(str(item.run_id or ""))
        self._record_account_action(
            account_id,
            action_id=f"upi_reconcile_{normalized_item_id}_{uuid.uuid4().hex[:8]}",
            action="upi_payment_reconcile",
            status="succeeded" if subscription else "failed",
            message=(
                f"UPI 支付与套餐状态已刷新：{plan}"
                if subscription
                else f"UPI 支付状态已刷新，但套餐检查失败：{subscription_error}"
            ),
            details=reconciliation,
        )
        from services.workbench_backup import workbench_backup

        workbench_backup.request_snapshot("upi_payment_reconciled")
        return {
            "ok": True,
            "item": updated,
            "payment": payment_result,
            "subscription": subscription,
            "codex_followup": followup,
            "warnings": [message for message in (payment_error, subscription_error) if message],
        }

    def retry_upi_item(self, item_id: int) -> dict[str, Any]:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("UPI 账号记录不存在")
        source = self.repository.get_run(str(item.run_id or ""), include_secret=True)
        if not source or str(source.get("module_key") or "") != "upi":
            raise ValueError("该记录不属于 UPI 工作台")
        if str(item.status or "").strip().lower() not in {"failed", "interrupted", "cancelled"}:
            raise ValueError("只有失败、中断或取消的账号可以创建补跑任务")
        if item.account_id:
            pool_state = self.repository.get_upi_account_pool_state(int(item.account_id))
        else:
            pool_state = classify_upi_account_pool_state(
                item_status=item.status,
                item_stage=item.stage,
                result=item.get_result(),
                error_code=item.error_code,
                error_message=item.error_message,
                updated_at=item.updated_at,
            )
        if not pool_state.get("selectable"):
            raise ValueError(
                "该账号存在有效链接或未决支付，不能直接补跑："
                f"{pool_state.get('status')} ({pool_state.get('reason')})"
            )
        credential = dict(item.get_credential() or {})
        if not credential:
            raise ValueError("该账号缺少原始运行凭证，无法创建补跑任务")
        profile = (
            self.repository.get_profile_by_id(int(source["profile_id"]))
            if source.get("profile_id")
            else None
        )
        response = self._create_prepared_run(
            module_key="upi",
            entry_mode=str(source.get("entry_mode") or ENTRY_EXISTING_ACCOUNTS),
            profile=profile,
            config_snapshot=dict(source.get("config_snapshot") or {}),
            prepared=[
                {
                    "account_id": item.account_id,
                    "email": str(item.email or ""),
                    "credential": credential,
                }
            ],
            concurrency=1,
            client_request_id=None,
        )
        response["source_run_id"] = str(item.run_id or "")
        response["source_item_id"] = normalized_item_id
        return response

    def retry_kakao_item(self, item_id: int) -> dict[str, Any]:
        normalized_item_id = int(item_id or 0)
        item = self.repository.get_item_model(normalized_item_id)
        if not item:
            raise ValueError("Kakao run item does not exist")
        source = self.repository.get_run(str(item.run_id or ""), include_secret=True)
        if not source or str(source.get("module_key") or "") != "kakao":
            raise ValueError("The run item does not belong to the Kakao workbench")
        if str(item.status or "").strip().lower() not in {"failed", "interrupted", "cancelled"}:
            raise ValueError("Only failed, interrupted, or cancelled accounts can be retried")
        item_result = item.get_result()
        persisted_link = self.repository.get_item_link_url(normalized_item_id)
        if persisted_link and not any(
            item_result.get(key) for key in ("link", "url", "long_link")
        ):
            item_result = {**item_result, "link": persisted_link}
        if any(
            str(item_result.get(key) or "").strip()
            for key in ("link", "url", "long_link")
        ):
            raise ValueError(
                "The account has a generated link or payment side effect and cannot be retried: "
                "holding_link (generated_link)"
            )
        if item.account_id:
            pool_state = self.repository.get_kakao_account_pool_state(int(item.account_id))
        else:
            pool_state = classify_kakao_account_pool_state(
                item_status=item.status,
                item_stage=item.stage,
                result=item_result,
                error_code=item.error_code,
                error_message=item.error_message,
                updated_at=item.updated_at,
            )
        # Batch selection can explicitly reuse link-only accounts, while the
        # per-item retry endpoint retains its stricter no-link policy.
        if pool_state.get("status") != "available":
            raise ValueError(
                "The account has a generated link or payment side effect and cannot be retried: "
                f"{pool_state.get('status')} ({pool_state.get('reason')})"
            )
        credential = dict(item.get_credential() or {})
        if not credential:
            raise ValueError("The original run credential is missing")
        profile = (
            self.repository.get_profile_by_id(int(source["profile_id"]))
            if source.get("profile_id")
            else None
        )
        response = self._create_prepared_run(
            module_key="kakao",
            entry_mode=str(source.get("entry_mode") or ENTRY_EXISTING_ACCOUNTS),
            profile=profile,
            config_snapshot=dict(source.get("config_snapshot") or {}),
            prepared=[
                {
                    "account_id": item.account_id,
                    "email": str(item.email or ""),
                    "credential": credential,
                }
            ],
            concurrency=1,
            client_request_id=None,
        )
        response["source_run_id"] = str(item.run_id or "")
        response["source_item_id"] = normalized_item_id
        return response

    def cancel_run(self, run_id: str) -> dict | None:
        run = self.repository.get_run(str(run_id or ""))
        if not run:
            return None
        if str(run.get("status") or "") in TERMINAL_RUN_STATUSES:
            return {
                "ok": True,
                "run": run,
                "task": self._get_task(run["task_id"]),
            }
        from application.tasks import append_task_event, request_cancel
        from services.task_runtime import task_runtime

        current_task = self._get_task(run["task_id"])
        if current_task and str(current_task.get("status") or "") in _TASK_TO_WORKBENCH_TERMINAL:
            reconcile_workbench_run(run["id"])
            return {
                "ok": True,
                "run": self.repository.get_run(run["id"]),
                "task": current_task,
            }

        task_status = str((current_task or {}).get("status") or "").strip().lower()
        if str(run.get("module_key") or "").strip().lower() == "kakao" and task_status in {
            "claimed",
            "running",
            "cancel_requested",
        }:
            already_requested = str(run.get("status") or "").strip().lower() == "cancel_requested"
            if not already_requested:
                self.repository.update_run(
                    run["id"],
                    status="cancel_requested",
                    stage=run.get("stage", ""),
                )
                append_task_event(
                    run["task_id"],
                    "已停止投放未开始的韩国提链账号；正在提链或支付的账号会继续运行至结束",
                    event_type="state",
                    level="warning",
                    detail={
                        "run_id": run["id"],
                        "stop_mode": "drain_running_items",
                    },
                )
            return {
                "ok": True,
                "run": self.repository.get_run(run["id"]),
                "task": current_task,
                "stop_mode": "drain_running_items",
            }

        task = request_cancel(run["task_id"])
        if task:
            task_runtime.wake_up()
            status = str(task.get("status") or "cancel_requested")
            if status in _TASK_TO_WORKBENCH_TERMINAL:
                reconcile_workbench_run(run["id"])
            else:
                self.repository.update_run(
                    run["id"],
                    status="cancel_requested",
                    stage=run.get("stage", ""),
                )
        return {
            "ok": bool(task),
            "run": self.repository.get_run(run["id"]),
            "task": task,
        }

    def retry_failed(self, run_id: str, *, concurrency: int | None = None) -> dict | None:
        # Retry needs the original runtime configuration (proxy pools, provider
        # credential, CDKs). Public API responses are intentionally redacted,
        # so use the repository's explicit internal view here.
        source = self.repository.get_run(str(run_id or ""), include_secret=True)
        if not source:
            return None
        failed = self.repository.list_failed_items(source["id"], include_secret=True)
        if not failed:
            raise ValueError("该运行没有可重试的失败项")
        skipped_items: list[dict[str, Any]] = []
        source_module = str(source.get("module_key") or "").strip().lower()
        if source_module in {"upi", "kakao"}:
            retryable: list[dict[str, Any]] = []
            for item in failed:
                account_id = int(item.get("account_id") or 0)
                if account_id > 0:
                    pool_state = (
                        self.repository.get_upi_account_pool_state(account_id)
                        if source_module == "upi"
                        else self.repository.get_kakao_account_pool_state(account_id)
                    )
                else:
                    classifier = (
                        classify_upi_account_pool_state
                        if source_module == "upi"
                        else classify_kakao_account_pool_state
                    )
                    item_result = dict(item.get("result") or {})
                    if source_module == "kakao":
                        persisted_link = self.repository.get_item_link_url(
                            int(item.get("id") or 0)
                        )
                        if persisted_link and not any(
                            item_result.get(key) for key in ("link", "url", "long_link")
                        ):
                            item_result = {**item_result, "link": persisted_link}
                    pool_state = classifier(
                        item_status=str(item.get("status") or ""),
                        item_stage=str(item.get("stage") or ""),
                        result=item_result,
                        error_code=str(item.get("error_code") or ""),
                        error_message=str(item.get("error_message") or ""),
                        updated_at=item.get("updated_at"),
                    )
                if pool_state.get("selectable"):
                    retryable.append(item)
                else:
                    skipped_items.append(
                        {
                            "item_id": int(item.get("id") or 0),
                            "account_id": account_id or None,
                            "pool_state": pool_state,
                        }
                    )
            failed = retryable
            if not failed:
                raise ValueError("失败项均存在有效链接或未决支付，必须先完成状态核对")
        prepared = [
            {
                "account_id": item.get("account_id"),
                "email": item.get("email") or "",
                "credential": dict(item.get("credential") or {}),
                "attempt_no": max(1, int(item.get("attempt_no") or 1)) + 1,
                "retry_of_item_id": int(item.get("id") or 0) or None,
            }
            for item in failed
        ]
        profile = (
            self.repository.get_profile_by_id(int(source["profile_id"]))
            if source.get("profile_id")
            else None
        )
        config_snapshot = dict(source.get("config_snapshot") or {})
        if source_module == "paypal":
            # The standalone source submits the country currently selected in
            # the UI. A retry must therefore use the current PayPal profile,
            # not the immutable country snapshot from the failed run.
            if (
                not profile
                or str(profile.get("module_key") or "").strip().lower() != "paypal"
            ):
                profile = self.repository.get_profile("paypal")
            if not profile:
                raise ValueError(
                    "Save the current PayPal profile before retrying."
                )
            config_snapshot = dict(profile.get("config") or {})
            config_snapshot = canonical_paypal_config(config_snapshot)
            if not str(config_snapshot.get("paypal_main_proxy_pool") or "").strip():
                raise ValueError("PayPal main proxy pool is required before retrying")
        response = self._create_prepared_run(
            module_key=source["module_key"],
            entry_mode=source["entry_mode"],
            profile=profile,
            config_snapshot=config_snapshot,
            prepared=prepared,
            concurrency=concurrency or source.get("concurrency") or 1,
            client_request_id=None,
        )
        response["source_run_id"] = source["id"]
        if skipped_items:
            response["skipped_items"] = skipped_items
        return response

    def _resolve_profile(self, module_key: str, profile_id: Any) -> dict | None:
        if profile_id not in (None, "", 0, "0"):
            profile = self.repository.get_profile_by_id(int(profile_id))
            if not profile:
                raise ValueError("工作台配置不存在")
            if profile["module_key"] != module_key:
                raise ValueError("工作台配置与当前模块不匹配")
            return profile
        return self.repository.get_profile(module_key)

    def _prepare_inputs(self, module_key: str, entry_mode: str, payload: dict) -> list[dict]:
        if entry_mode == ENTRY_MANUAL_TOKEN:
            parsed = parse_credentials(
                str(payload.get("credential_text") or payload.get("value") or ""),
                now=int(time.time()),
            )
            selected_fingerprints = {
                str(item.get("fingerprint") or "").strip()
                for item in payload.get("inputs") or []
                if isinstance(item, dict) and str(item.get("fingerprint") or "").strip()
            }
            if selected_fingerprints:
                parsed = [item for item in parsed if item.fingerprint in selected_fingerprints]
            if not parsed:
                raise ValueError("未解析到有效的 Access Token 或 Session JSON")
            prepared: list[dict[str, Any]] = []
            for item in parsed:
                stored = _stored_chatgpt_credential(item.token, email=item.email)
                resolved_email = str(item.email or stored.get("email") or "").strip()
                prepared.append(
                    {
                        "account_id": stored.get("account_id"),
                        "email": resolved_email,
                        "credential": {
                            "access_token": item.token,
                            "session": item.session or str(stored.get("session") or ""),
                            "fingerprint": item.fingerprint,
                            "email": resolved_email,
                            "name": item.name,
                            "subject": item.subject,
                            "remote_account_id": item.account_id,
                            "expires_at": item.expires_at,
                        },
                    }
                )
            return prepared

        if entry_mode == ENTRY_EXISTING_ACCOUNTS:
            account_ids = []
            seen: set[int] = set()
            for raw in payload.get("account_ids") or []:
                account_id = int(raw or 0)
                if account_id > 0 and account_id not in seen:
                    seen.add(account_id)
                    account_ids.append(account_id)
            if module_key in {"upi", "kakao"}:
                return self._prepare_inventory_inputs(module_key, account_ids, payload)
            if not account_ids:
                raise ValueError("请选择至少一个已有账号")
            prepared: list[dict] = []
            with Session(engine) as session:
                for account_id in account_ids:
                    model = session.get(AccountModel, account_id)
                    if not model:
                        raise ValueError(f"账号不存在: {account_id}")
                    account = build_platform_account(session, model)
                    token = str(account.token or "").strip()
                    if not token:
                        raise ValueError(f"账号缺少 Access Token: {model.email}")
                    prepared.append(
                        {
                            "account_id": account_id,
                            "email": model.email,
                            "credential": {
                                "access_token": token,
                                "email": model.email,
                            },
                        }
                    )
            return prepared

        raw_inputs = [dict(item) for item in payload.get("inputs") or [] if isinstance(item, dict)]
        if len(raw_inputs) > 1000:
            raise ValueError("单次最多选择 1000 个邮箱")
        seen_mailboxes: set[tuple[str, int, str]] = set()
        for source in raw_inputs:
            mailbox_source = str(source.get("mailbox_source") or "").strip().lower()
            mailbox_id = int(source.get("mailbox_id") or 0)
            mailbox_email = str(source.get("email") or "").strip()
            has_mailbox_identity = bool(mailbox_source or mailbox_id)
            if not has_mailbox_identity:
                continue
            if mailbox_source not in {"outlook", "generic_api", "icloud"}:
                raise ValueError("所选邮箱来源无效，请刷新邮箱列表后重试")
            if mailbox_id <= 0 or not mailbox_email:
                raise ValueError("所选邮箱信息不完整，请刷新邮箱列表后重试")
            mailbox_key = (mailbox_source, mailbox_id, mailbox_email.casefold())
            if mailbox_key in seen_mailboxes:
                raise ValueError(f"所选邮箱重复: {mailbox_email}")
            seen_mailboxes.add(mailbox_key)
        count = max(int(payload.get("count") or len(raw_inputs) or 1), 1)
        if raw_inputs and len(raw_inputs) > count:
            count = len(raw_inputs)
        prepared = []
        for index in range(count):
            source = raw_inputs[index] if index < len(raw_inputs) else {}
            credential = {
                key: value
                for key, value in source.items()
                if value not in (None, "")
            }
            if module_key in {"upi", "kakao"}:
                credential.setdefault("inventory_source", "registration")
                credential.setdefault("needs_registration", True)
            prepared.append(
                {
                    "account_id": None,
                    "email": str(source.get("email") or "").strip(),
                    "credential": credential,
                }
            )
        return prepared

    def _prepare_inventory_inputs(
        self,
        module_key: str,
        selected_account_ids: list[int],
        payload: dict,
    ) -> list[dict]:
        options = payload.get("options") if isinstance(payload.get("options"), dict) else {}
        target_value = payload.get("account_batch_target")
        if target_value in (None, ""):
            target_value = options.get("account_batch_target")
        if target_value in (None, ""):
            target_value = payload.get("count") or len(selected_account_ids) or 1
        target = max(1, min(int(target_value), 1000))
        if len(selected_account_ids) > target:
            raise ValueError("已选账号数量超过本次处理总数")
        smart_refill_value = payload.get("smart_account_refill")
        if smart_refill_value is None:
            smart_refill_value = options.get("smart_account_refill")
        smart_refill = _as_bool(smart_refill_value, default=True)
        scan_limit_value = payload.get("account_scan_limit")
        if scan_limit_value in (None, ""):
            scan_limit_value = options.get("account_scan_limit")
        scan_limit = max(1, min(int(scan_limit_value or 200), 1_000_000))

        prepared: list[dict] = []
        with Session(engine) as session:
            for account_id in selected_account_ids:
                if module_key in {"upi", "kakao", "gcash"}:
                    if module_key == "upi":
                        pool_state = self.repository.get_upi_account_pool_state(account_id)
                    elif module_key == "kakao":
                        pool_state = self.repository.get_kakao_account_pool_state(account_id)
                    else:
                        pool_state = self.repository.get_gcash_account_pool_state(account_id)
                    if not pool_state.get("selectable"):
                        reason = str(
                            pool_state.get("reason")
                            or pool_state.get("status")
                            or "unavailable"
                        )
                        if module_key == "gcash" and reason == "gcash_ineligible":
                            continue
                        if reason == "account_banned_401":
                            raise ValueError(
                                f"账号已因 HTTP 401 标记封禁，不能继续提链: {account_id}"
                            )
                        raise ValueError(
                            f"账号当前不能进入 {module_key.upper()} 任务: {account_id} "
                            f"({pool_state.get('status')}: {reason})"
                        )
                model = session.get(AccountModel, account_id)
                if not model:
                    raise ValueError(f"账号不存在: {account_id}")
                if model.platform != "chatgpt":
                    raise ValueError(f"{module_key.upper()} 仅支持 ChatGPT 账号: {model.email}")
                account = build_platform_account(session, model)
                token = str(account.token or "").strip()
                if not token:
                    raise ValueError(f"账号缺少 Access Token: {model.email}")
                prepared.append(
                    {
                        "account_id": account_id,
                        "email": model.email,
                        "credential": {
                            "access_token": token,
                            "session": _chatgpt_session_credential(account.extra),
                            "email": model.email,
                            "inventory_source": "selected",
                            "needs_registration": False,
                        },
                    }
                )

        inventory_needed = max(0, target - len(prepared))
        if inventory_needed:
            inventory = self.repository.list_never_run_workbench_accounts(
                module_key,
                exclude_account_ids=selected_account_ids,
                scan_limit=scan_limit,
                limit=inventory_needed,
            )
            for item in inventory:
                prepared.append(
                    {
                        "account_id": int(item["account_id"]),
                        "email": str(item.get("email") or ""),
                        "credential": {
                            "access_token": str(item.get("access_token") or ""),
                            "session": str(item.get("session") or ""),
                            "email": str(item.get("email") or ""),
                            "inventory_source": str(
                                item.get("inventory_source") or "not_run"
                            ),
                            "needs_registration": False,
                        },
                    }
                )

        deficit = max(0, target - len(prepared))
        if smart_refill:
            for _index in range(deficit):
                prepared.append(
                    {
                        "account_id": None,
                        "email": "",
                        "credential": {
                            "inventory_source": "registration",
                            "needs_registration": True,
                        },
                    }
                )
        if not prepared:
            raise ValueError("没有可用的未运行账号，且智能补号已关闭")
        return prepared

    def _create_prepared_run(
        self,
        *,
        module_key: str,
        entry_mode: str,
        profile: dict | None,
        config_snapshot: dict,
        prepared: list[dict],
        concurrency: Any,
        client_request_id: str | None,
    ) -> dict:
        total = len(prepared)
        if total <= 0:
            raise ValueError("运行输入为空")
        concurrency_limit = (
            MAX_WORKBENCH_CONCURRENCY if module_key == "paypal" else 10
        )
        normalized_concurrency = max(
            1,
            min(int(concurrency or 1), total, concurrency_limit),
        )
        run_id = _run_id(module_key)
        run_model = WorkbenchRunModel(
            id=run_id,
            task_id=run_id,
            client_request_id=client_request_id,
            module_key=module_key,
            entry_mode=entry_mode,
            profile_id=(profile or {}).get("id"),
            status="pending",
            stage="queued",
            concurrency=normalized_concurrency,
            total=total,
        )
        run_model.set_config_snapshot(config_snapshot)
        item_models: list[WorkbenchRunItemModel] = []
        for index, item in enumerate(prepared, start=1):
            model = WorkbenchRunItemModel(
                run_id=run_id,
                sequence=index,
                attempt_no=max(1, int(item.get("attempt_no") or 1)),
                retry_of_item_id=item.get("retry_of_item_id"),
                account_id=item.get("account_id"),
                email=str(item.get("email") or ""),
                status="queued",
                stage="queued",
            )
            model.set_credential(dict(item.get("credential") or {}))
            item_models.append(model)
        self.repository.create_run(run_model, item_models)
        try:
            from services.workbench_backup import workbench_backup

            workbench_backup.request_snapshot("workbench_run_created")
        except Exception:
            pass
        stored_items = self.repository.list_items(run_id, include_secret=True)
        task_payload = {
            "run_id": run_id,
            "module_key": module_key,
            "entry_mode": entry_mode,
            "profile_id": (profile or {}).get("id"),
            "config_snapshot": dict(config_snapshot),
            "concurrency": normalized_concurrency,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "account_id": item.get("account_id"),
                    "email": item.get("email") or "",
                    **dict(item.get("credential") or {}),
                }
                for item in stored_items
            ],
        }
        try:
            from application.tasks import create_workbench_pipeline_task
            from services.task_runtime import task_runtime

            task = create_workbench_pipeline_task(task_payload)
            updated = self.repository.update_run(run_id, task_id=task["task_id"])
            task_runtime.wake_up()
        except Exception as exc:
            self.repository.update_run(
                run_id,
                status="failed",
                stage="create_task_failed",
                error_count=total,
                finished_at=_utcnow(),
            )
            for item in stored_items:
                self.repository.update_item(
                    int(item["id"]),
                    status="failed",
                    stage="create_task_failed",
                    error_code="create_task_failed",
                    error_message=str(exc),
                    finished_at=_utcnow(),
                )
            raise
        return {"ok": True, "idempotent": False, "run": updated, "task": task}

    @staticmethod
    def _get_task(task_id: str) -> dict | None:
        if not task_id:
            return None
        from application.tasks import get_task

        return get_task(task_id)
