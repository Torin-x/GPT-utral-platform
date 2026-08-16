from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from threading import Lock

from sqlalchemy import Integer, String, and_, case, cast, literal, or_, update
from sqlmodel import Session, func, select

from core.db import (
    AccountCredentialModel,
    AccountModel,
    AccountOverviewModel,
    ExtractedLinkModel,
    FoargeCredentialModel,
    WorkbenchProfileModel,
    WorkbenchRunItemModel,
    WorkbenchRunModel,
    engine,
)
from core.datetime_utils import serialize_datetime
from workbenches.kakao_account_pool import (
    KAKAO_POOL_AVAILABLE,
    KAKAO_POOL_BLOCKED,
    KAKAO_POOL_COMPLETED,
    aggregate_kakao_account_pool_states,
    classify_kakao_account_pool_state,
)
from workbenches.kakao_workflow_status import classify_kakao_workflow_status
from workbenches.gcash_eligibility import gcash_eligibility_from_summary
from workbenches.upi_workflow_status import (
    classify_upi_workflow_status,
    is_upi_unauthorized_failure,
)
from workbenches.upi_account_pool import (
    UPI_POOL_AVAILABLE,
    UPI_POOL_BLOCKED,
    UPI_POOL_COMPLETED,
    aggregate_upi_account_pool_states,
    classify_upi_account_pool_state,
)


def _utcnow():
    return datetime.now(timezone.utc)


_OAI_TOKEN_KEYS = ("access_token", "accessToken", "legacy_token", "session_token", "sessionToken")


def _verified_oai_status(summary_json, account_id, validity_status):
    status = func.lower(
        func.coalesce(func.json_extract(summary_json, "$.oai_chain_audit.status"), "")
    )
    checkout_kind = func.lower(
        func.coalesce(func.json_extract(summary_json, "$.oai_chain_audit.checkout_kind"), "")
    )
    checkout_http = cast(
        func.coalesce(func.json_extract(summary_json, "$.oai_chain_audit.checkout_http"), 0),
        Integer,
    )
    task_status = func.lower(
        func.coalesce(func.json_extract(summary_json, "$.oai_chain_audit.task_status"), "")
    )
    checked_at = func.coalesce(
        func.json_extract(summary_json, "$.oai_chain_audit.checked_at"), ""
    )
    fingerprint = func.coalesce(
        func.json_extract(
            summary_json,
            "$.oai_chain_audit.access_token_fingerprint",
        ),
        "",
    )
    current_token_matches = (
        select(AccountCredentialModel.id)
        .where(AccountCredentialModel.account_id == account_id)
        .where(AccountCredentialModel.scope == "platform")
        .where(AccountCredentialModel.key.in_(_OAI_TOKEN_KEYS))
        .where(func.trim(AccountCredentialModel.value) != "")
        .where(func.oai_token_fingerprint(AccountCredentialModel.value) == fingerprint)
        .exists()
    )
    completed = and_(
        task_status == "succeeded",
        checked_at != "",
        fingerprint != "",
        current_token_matches,
    )
    account_is_current = func.lower(func.coalesce(validity_status, "unknown")) != "invalid"
    verified_oaics = and_(
        completed,
        account_is_current,
        status == "oaics",
        checkout_kind == "oaics",
        checkout_http >= 200,
        checkout_http < 300,
    )
    verified_cs = and_(
        completed,
        account_is_current,
        status.in_(["cs", "stripe"]),
        checkout_kind.in_(["cs", "stripe"]),
        checkout_http >= 200,
        checkout_http < 300,
    )
    completed_error = and_(completed, status == "error")
    return case(
        (verified_oaics, "oaics"),
        (verified_cs, "cs"),
        (completed_error, "error"),
        else_="unverified",
    )


def _trial_eligibility_status(summary_json):
    """Return the persisted Free-trial qualification without hiding new states."""

    status = func.lower(func.trim(
        func.coalesce(
            func.json_extract(summary_json, "$.trial_eligibility.status"),
            "",
        )
    ))
    eligible = func.json_extract(
        summary_json,
        "$.trial_eligibility.eligible",
    )
    legacy_eligible = func.json_extract(
        summary_json,
        "$.subscription_check.trial_eligible",
    )
    return case(
        (and_(status != "", status != "unknown"), status),
        (or_(eligible == 1, legacy_eligible == 1), "eligible"),
        (
            or_(eligible == 0, legacy_eligible == 0),
            "ineligible",
        ),
        else_="unknown",
    )


def _normalized_plan_filter(value: str) -> str:
    normalized = str(value or "").strip().lower()
    return {
        "free_trial": "free:eligible",
        "free_no_trial": "free:ineligible",
        "free_unverified": "free:unknown",
    }.get(normalized, normalized)


def _status_filter_value(value, *, default: str, aliases: dict[str, str] | None = None):
    normalized = func.lower(func.trim(func.coalesce(value, "")))
    alias_cases = [
        (normalized == source, target)
        for source, target in (aliases or {}).items()
    ]
    return case(
        *alias_cases,
        (normalized == "", default),
        else_=normalized,
    )


def _subscription_filter_value(summary_json):
    return _status_filter_value(
        func.json_extract(summary_json, "$.subscription_check.status"),
        default="unverified",
        aliases={"verified": "succeeded"},
    )


def _codex_filter_value(codex_status):
    return _status_filter_value(
        codex_status,
        default="not_run",
        aliases={
            "missing": "not_run",
            "never_run": "not_run",
            "pending": "queued",
            "retrying": "running",
            "stopping": "running",
            "cancel_requested": "running",
            "success": "succeeded",
            "stopped": "cancelled",
            "canceled": "cancelled",
        },
    )


def _plan_filter_value(plan_state, plan_name, summary_json):
    """Build the stable filter value for the plan data currently stored."""

    state = func.lower(func.trim(func.coalesce(plan_state, "")))
    name = func.lower(func.trim(func.coalesce(plan_name, "")))
    trial_status = _trial_eligibility_status(summary_json)
    return case(
        (or_(state == "subscribed", name == "plus"), "plus"),
        (state == "free", literal("free:") + trial_status),
        (
            ~state.in_(["", "unknown"]),
            literal("state:") + state,
        ),
        (
            ~name.in_(["", "unknown"]),
            literal("name:") + name,
        ),
        else_="unknown",
    )


_TERMINAL_ITEM_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
_TERMINAL_RUN_STATUSES = _TERMINAL_ITEM_STATUSES | {"partially_succeeded"}
_KAKAO_TIMED_STAGES = frozenset(
    {
        "preparing",
        "registering",
        "credential_ready",
        "parse_credentials",
        "select_accounts",
        "preflight",
        "extracting",
        "saving",
        "api_payment",
        "plus_recheck",
        "subscription_cancel",
        "codex_followup",
    }
)
_KAKAO_STAGE_ALIASES = {
    "registration_preparing": "registering",
    "registration_material": "registering",
    "registration_material_ready": "registering",
    "checkout": "extracting",
    "promotion": "extracting",
    "provider": "extracting",
    "approval": "extracting",
    "redirect": "extracting",
    "codex_oauth": "codex_followup",
}
_KAKAO_STAGE_ORDER = {
    **{stage: 0 for stage in ("pending", "queued", "created")},
    **{
        stage: 1
        for stage in (
            "preparing",
            "registering",
            "credential_ready",
            "parse_credentials",
            "select_accounts",
        )
    },
    "preflight": 2,
    "extracting": 3,
    "saving": 4,
    "api_payment": 5,
    "plus_recheck": 6,
    "plus_confirmed": 7,
    "subscription_cancel": 7,
    "codex_followup": 8,
    "completed": 9,
}
_KAKAO_CDK_LOCK = Lock()
_FOARGE_CREDENTIAL_LOCK = Lock()


def _foarge_credential_id(credential: str) -> str:
    digest = hashlib.sha256(str(credential or "").strip().encode("utf-8")).hexdigest()
    return f"fc_{digest[:20]}"


def _mask_foarge_credential(credential: str) -> str:
    value = str(credential or "").strip()
    if len(value) <= 10:
        return "*" * max(4, len(value))
    return f"{value[:5]}…{value[-5:]}"


def _foarge_auth_mode(credential: str, fallback: str = "api_key") -> str:
    if str(credential or "").strip().upper().startswith("PBK-"):
        return "pbk"
    return fallback if fallback in {"api_key", "pbk"} else "api_key"


def _foarge_credential_dict(item: FoargeCredentialModel, *, include_secret: bool = False) -> dict:
    value = {
        "id": item.id,
        "profile_id": item.profile_id,
        "masked": _mask_foarge_credential(item.credential),
        "auth_mode": item.auth_mode,
        "status": item.status,
        "failure_count": int(item.failure_count or 0),
        "retry_after": serialize_datetime(item.retry_after),
        "retry_after_epoch": item.retry_after.timestamp() if item.retry_after else 0.0,
        "last_error": item.last_error,
        "last_checked_at": serialize_datetime(item.last_checked_at),
        "last_used_at": serialize_datetime(item.last_used_at),
        "removed": bool(item.removed),
        "created_at": serialize_datetime(item.created_at),
        "updated_at": serialize_datetime(item.updated_at),
    }
    if include_secret:
        value["credential"] = item.credential
    return value


def _effective_finished_at(
    status: str,
    finished_at: datetime | None,
    updated_at: datetime | None,
) -> datetime | None:
    if finished_at is not None:
        return finished_at
    if str(status or "").strip().lower() in _TERMINAL_RUN_STATUSES:
        return updated_at
    return None


def _parse_stage_timestamp(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _stage_timestamp(value: datetime) -> str:
    normalized = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return normalized.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_kakao_stage(value) -> str:
    stage = str(value or "").strip().lower()
    return _KAKAO_STAGE_ALIASES.get(stage, stage)


def _normalize_kakao_stage_change(
    item: WorkbenchRunItemModel,
    run: WorkbenchRunModel | None,
    changes: dict,
) -> None:
    if (
        run is None
        or str(run.module_key or "").strip().lower() != "kakao"
        or "stage" not in changes
    ):
        return

    previous_stage = _canonical_kakao_stage(item.stage)
    next_stage = _canonical_kakao_stage(changes.get("stage"))
    previous_order = _KAKAO_STAGE_ORDER.get(previous_stage)
    next_order = _KAKAO_STAGE_ORDER.get(next_stage)

    if previous_order is not None and (
        next_order is None or next_order < previous_order
    ):
        changes["stage"] = previous_stage
        return
    changes["stage"] = next_stage


def _merge_kakao_stage_timings(
    item: WorkbenchRunItemModel,
    run: WorkbenchRunModel | None,
    result: dict | None,
    changes: dict,
    now: datetime,
) -> dict | None:
    if run is None or str(run.module_key or "").strip().lower() != "kakao":
        return result

    stored_result = item.get_result()
    payload = dict(stored_result)
    if isinstance(result, dict):
        payload.update(result)

    stored_timings = stored_result.get("stage_timings")
    incoming_timings = payload.get("stage_timings")
    timings: dict[str, dict] = {}
    for source in (stored_timings, incoming_timings):
        if not isinstance(source, dict):
            continue
        for raw_stage, raw_entry in source.items():
            if not isinstance(raw_entry, dict):
                continue
            stage = str(raw_stage or "").strip().lower()
            timings[stage] = {**timings.get(stage, {}), **dict(raw_entry)}

    previous_stage = _canonical_kakao_stage(item.stage)
    next_stage = _canonical_kakao_stage(changes.get("stage", previous_stage))
    next_status = str(changes.get("status", item.status) or "").strip().lower()
    transition_at = changes.get("started_at")
    transition_time = transition_at if isinstance(transition_at, datetime) else now
    finish_at = changes.get("finished_at")
    finish_time = finish_at if isinstance(finish_at, datetime) else now

    def start_stage(stage: str, started_at: datetime) -> None:
        if stage not in _KAKAO_TIMED_STAGES:
            return
        entry = dict(timings.get(stage) or {})
        if entry.get("started_at") and not entry.get("finished_at"):
            timings[stage] = entry
            return
        entry["started_at"] = _stage_timestamp(started_at)
        entry["finished_at"] = None
        entry["elapsed_seconds"] = float(entry.get("elapsed_seconds") or 0)
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        timings[stage] = entry

    def finish_stage(stage: str, finished_at: datetime) -> None:
        if stage not in _KAKAO_TIMED_STAGES:
            return
        normalized_finished_at = _parse_stage_timestamp(finished_at) or now
        entry = dict(timings.get(stage) or {})
        started_at = _parse_stage_timestamp(entry.get("started_at"))
        if started_at is None:
            started_at = _parse_stage_timestamp(item.started_at) or normalized_finished_at
            entry["started_at"] = _stage_timestamp(started_at)
            entry["attempts"] = max(1, int(entry.get("attempts") or 0))
        if not entry.get("finished_at"):
            elapsed = max(0.0, (normalized_finished_at - started_at).total_seconds())
            entry["elapsed_seconds"] = float(entry.get("elapsed_seconds") or 0) + elapsed
            entry["finished_at"] = _stage_timestamp(normalized_finished_at)
        timings[stage] = entry

    if previous_stage != next_stage:
        finish_stage(previous_stage, now)
        start_stage(next_stage, transition_time)
    else:
        start_stage(next_stage, item.started_at or transition_time)

    if next_status in _TERMINAL_ITEM_STATUSES:
        terminal_stage = next_stage if next_stage in _KAKAO_TIMED_STAGES else previous_stage
        finish_stage(terminal_stage, finish_time)

    payload["stage_timings"] = timings
    if isinstance(result, dict):
        result["stage_timings"] = timings
    return payload


def _link_workbench_failure(
    overview: AccountOverviewModel | None,
    module_key: str,
) -> dict:
    if overview is None:
        return {}
    summary = overview.get_summary()
    failures = summary.get("link_workbench_failures")
    if not isinstance(failures, dict):
        return {}
    failure = failures.get(str(module_key or "").strip().lower())
    return dict(failure) if isinstance(failure, dict) else {}


def _is_claimable_upi_overview(
    overview: AccountOverviewModel | None,
    module_key: str = "",
) -> bool:
    if overview is None:
        return True
    normalized_module = str(module_key or "").strip().lower()
    summary = overview.get_summary()
    # Link-workbench failures are audit history. Reusability is decided from
    # the module-specific side-effect evidence for every previous attempt.
    validity = str(overview.validity_status or "").strip().lower()
    lifecycle = str(overview.lifecycle_status or "").strip().lower()
    plan_state = str(overview.plan_state or "").strip().lower()
    plan_name = str(overview.plan_name or "").strip().lower()
    retryable_kakao_block = False
    if validity == "invalid":
        # A stale validity check must not hide every known-Free account. The
        # actual workbench pool classifier still rejects historical 401 and
        # not-eligible attempts; overview-level hard blocks are kept here for
        # accounts without a run history yet. Legacy Kakao states=blocked
        # markers are retryable and are handled below.
        failure = _link_workbench_failure(overview, normalized_module)
        subscription_check = summary.get("subscription_check")
        subscription_check = (
            dict(subscription_check) if isinstance(subscription_check, dict) else {}
        )
        error_code = str(
            failure.get("error_code")
            or subscription_check.get("error_code")
            or summary.get("link_workbench_block_code")
            or ""
        ).strip().lower()
        error_text = str(
            failure.get("error")
            or subscription_check.get("error")
            or summary.get("link_workbench_block_reason")
            or ""
        ).strip().lower()
        try:
            ban_status_code = int(summary.get("ban_status_code") or 0)
        except (TypeError, ValueError):
            ban_status_code = 0
        retryable_kakao_block = bool(
            normalized_module == "kakao"
            and error_code == "account_blocked"
            and not summary.get("kakao_banned")
            and ban_status_code != 401
        )
        if plan_state != "free" and not retryable_kakao_block:
            return False
        hard_blocked = bool(
            not retryable_kakao_block
            and (
                summary.get("link_workbench_retry_blocked")
                or summary.get(f"{normalized_module}_banned")
                or ban_status_code == 401
                or error_code in {"account_banned_401", "unauthorized", "http_401", "account_blocked"}
                or "401" in error_code
                or "unauthorized" in error_code
                or "account banned" in error_text
                or "account blocked" in error_text
                or "unauthorized" in error_text
                or "http 401" in error_text
            )
        )
        if hard_blocked:
            return False
    if lifecycle in {"invalid", "expired", "subscribed", "trial"} and not retryable_kakao_block:
        return False
    if plan_state in {"expired", "subscribed", "trial", "plus", "team"}:
        return False
    return plan_name not in {"plus", "team"}


def _upi_pool_states_for_accounts(
    session: Session,
    account_ids: list[int],
) -> dict[int, dict]:
    normalized_ids = sorted({int(value) for value in account_ids if int(value or 0) > 0})
    if not normalized_ids:
        return {}
    rows: list[tuple[WorkbenchRunItemModel, str]] = []
    for offset in range(0, len(normalized_ids), 500):
        chunk = normalized_ids[offset : offset + 500]
        rows.extend(
            session.exec(
                select(WorkbenchRunItemModel, WorkbenchRunModel.status)
                .join(WorkbenchRunModel, WorkbenchRunItemModel.run_id == WorkbenchRunModel.id)
                .where(WorkbenchRunModel.module_key == "upi")
                .where(WorkbenchRunItemModel.account_id.in_(chunk))
                .order_by(
                    WorkbenchRunItemModel.updated_at.desc(),
                    WorkbenchRunItemModel.id.desc(),
                )
            ).all()
        )
    attempts_by_account: dict[int, list[dict]] = {account_id: [] for account_id in normalized_ids}
    for item, run_status in rows:
        account_id = int(item.account_id or 0)
        if account_id not in attempts_by_account:
            continue
        effective_status = str(item.status or "").strip().lower()
        normalized_run_status = str(run_status or "").strip().lower()
        if effective_status in {"pending", "queued", "claimed", "running", "cancel_requested"}:
            if normalized_run_status == "cancelled":
                effective_status = "cancelled"
            elif normalized_run_status in {
                "failed",
                "interrupted",
                "succeeded",
                "partially_succeeded",
            }:
                effective_status = "interrupted"
        attempts_by_account[account_id].append(
            classify_upi_account_pool_state(
                item_status=effective_status,
                item_stage=item.stage,
                result=item.get_result(),
                error_code=item.error_code,
                error_message=item.error_message,
                updated_at=item.updated_at,
            )
        )
    return {
        account_id: aggregate_upi_account_pool_states(attempts)
        for account_id, attempts in attempts_by_account.items()
    }


def _kakao_pool_states_for_accounts(
    session: Session,
    account_ids: list[int],
    *,
    module_key: str = "kakao",
) -> dict[int, dict]:
    normalized_module = str(module_key or "").strip().lower()
    if normalized_module not in {"kakao", "gcash"}:
        raise ValueError(f"unsupported Kakao-style pool workbench: {normalized_module}")
    normalized_ids = sorted({int(value) for value in account_ids if int(value or 0) > 0})
    if not normalized_ids:
        return {}
    rows: list[tuple[WorkbenchRunItemModel, str]] = []
    for offset in range(0, len(normalized_ids), 500):
        chunk = normalized_ids[offset : offset + 500]
        rows.extend(
            session.exec(
                select(WorkbenchRunItemModel, WorkbenchRunModel.status)
                .join(WorkbenchRunModel, WorkbenchRunItemModel.run_id == WorkbenchRunModel.id)
                .where(WorkbenchRunModel.module_key == normalized_module)
                .where(WorkbenchRunItemModel.account_id.in_(chunk))
                .order_by(
                    WorkbenchRunItemModel.updated_at.desc(),
                    WorkbenchRunItemModel.id.desc(),
                )
            ).all()
        )
    item_ids = [int(item.id or 0) for item, _run_status in rows if int(item.id or 0) > 0]
    linked_item_ids = {
        int(value)
        for value in (
            session.exec(
                select(ExtractedLinkModel.run_item_id).where(
                    ExtractedLinkModel.run_item_id.in_(item_ids)
                )
            ).all()
            if item_ids
            else []
        )
        if int(value or 0) > 0
    }
    attempts_by_account: dict[int, list[dict]] = {account_id: [] for account_id in normalized_ids}
    for item, run_status in rows:
        account_id = int(item.account_id or 0)
        if account_id not in attempts_by_account:
            continue
        effective_status = str(item.status or "").strip().lower()
        normalized_run_status = str(run_status or "").strip().lower()
        if effective_status in {"pending", "queued", "claimed", "running", "cancel_requested"}:
            if normalized_run_status == "cancelled":
                effective_status = "cancelled"
            elif normalized_run_status in {
                "failed",
                "interrupted",
                "succeeded",
                "partially_succeeded",
            }:
                effective_status = "interrupted"
        result = item.get_result()
        if int(item.id or 0) in linked_item_ids and not any(
            result.get(key) for key in ("link", "url", "long_link")
        ):
            result = {**result, "link": "persisted://extracted-link"}
        attempts_by_account[account_id].append(
            classify_kakao_account_pool_state(
                item_status=effective_status,
                item_stage=item.stage,
                result=result,
                error_code=item.error_code,
                error_message=item.error_message,
                updated_at=item.updated_at,
            )
        )
    return {
        account_id: aggregate_kakao_account_pool_states(attempts)
        for account_id, attempts in attempts_by_account.items()
    }


def _apply_gcash_eligibility_overrides(
    states: dict[int, dict],
    account_rows,
) -> dict[int, dict]:
    for account, overview in account_rows:
        account_id = int(account.id or 0)
        if account_id <= 0 or overview is None:
            continue
        eligibility = gcash_eligibility_from_summary(overview.get_summary())
        if eligibility is None:
            continue
        current = dict(states.get(account_id) or {})
        current["gcash_eligibility"] = eligibility
        if eligibility.get("status") == "ineligible":
            current.update(
                {
                    "status": KAKAO_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": current.get("workflow_status", "not_run"),
                    "reason": "gcash_ineligible",
                    "payment_risk": "none",
                }
            )
        states[account_id] = current
    return states


def _persist_workbench_log_task_id(
    session: Session,
    item: WorkbenchRunItemModel,
) -> None:
    account_id = int(item.account_id or 0)
    if account_id <= 0:
        return
    overview = session.get(AccountOverviewModel, account_id)
    if overview is None:
        overview = AccountOverviewModel(account_id=account_id)
    summary = overview.get_summary()
    run = session.get(WorkbenchRunModel, str(item.run_id or ""))
    stored_log_task_ids = summary.get("workbench_log_task_ids")
    if not isinstance(stored_log_task_ids, list):
        stored_log_task_ids = []
    log_task_ids = [
        str(value)
        for value in stored_log_task_ids
        if str(value or "").strip()
    ]
    if run and str(run.task_id or "").strip() and str(run.task_id) not in log_task_ids:
        log_task_ids.append(str(run.task_id))
    summary["workbench_log_task_ids"] = log_task_ids[-500:]
    overview.set_summary(summary)
    overview.updated_at = _utcnow()
    session.add(overview)


def _persist_cleared_link_failure(
    session: Session,
    module_key: str,
    item: WorkbenchRunItemModel,
) -> None:
    account_id = int(item.account_id or 0)
    if account_id <= 0 or module_key not in {"upi", "kakao", "gcash"}:
        return
    overview = session.get(AccountOverviewModel, account_id)
    if overview is None:
        overview = AccountOverviewModel(account_id=account_id)
    summary = overview.get_summary()
    failures = dict(summary.get("link_workbench_failures") or {})
    result = item.get_result()
    failed_at = item.finished_at or item.updated_at or _utcnow()
    failures[module_key] = {
        "failed": True,
        "module_key": module_key,
        "run_id": str(item.run_id or ""),
        "run_item_id": int(item.id or 0),
        "stage": str(
            result.get("failed_stage")
            or result.get("last_stage")
            or item.stage
            or "completed"
        ),
        "error_code": str(item.error_code or "workflow_failed")[:200],
        "error": str(item.error_message or "提链失败")[:1000],
        "failed_at": serialize_datetime(failed_at),
    }
    summary.update(
        {
            "link_workbench_failures": failures,
            "link_workbench_status": "failed",
            "link_workbench_failed_module": module_key,
            "link_workbench_failed_at": serialize_datetime(failed_at),
        }
    )
    overview.set_summary(summary)
    overview.updated_at = _utcnow()
    session.add(overview)


def _profile_dict(item: WorkbenchProfileModel) -> dict:
    return {
        "id": item.id,
        "module_key": item.module_key,
        "name": item.name,
        "is_default": item.is_default,
        "revision": item.revision,
        "config": item.get_config(),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _public_run_config(value):
    if isinstance(value, dict):
        public = {}
        for key, item in value.items():
            normalized = str(key).lower()
            if normalized in {
                "credential",
                "cdk",
                "cdk_pool",
                "token",
                "password",
                "secret",
                "api_key",
                "cookie",
                "cookies",
            }:
                continue
            if normalized.endswith(
                (
                    "_credential",
                    "_cdk",
                    "_cdk_pool",
                    "_token",
                    "_password",
                    "_secret",
                    "_api_key",
                    "_cookie",
                    "_cookies",
                )
            ):
                continue
            if normalized.endswith("_proxy_pool") or normalized in {"proxy_pool", "local_proxy"}:
                continue
            if normalized in {"extraction_cdks", "payment_cdks", "used_payment_cdks"}:
                public[f"{key}_count"] = len(item) if isinstance(item, list) else 0
                continue
            if normalized == "cdk_usage_records":
                public[f"{key}_count"] = len(item) if isinstance(item, list) else 0
                continue
            public[key] = _public_run_config(item)
        return public
    if isinstance(value, list):
        return [_public_run_config(item) for item in value]
    return value


def _run_dict(item: WorkbenchRunModel, *, include_secret: bool = False) -> dict:
    return {
        "id": item.id,
        "task_id": item.task_id,
        "client_request_id": item.client_request_id,
        "module_key": item.module_key,
        "entry_mode": item.entry_mode,
        "profile_id": item.profile_id,
        "status": item.status,
        "stage": item.stage,
        "concurrency": item.concurrency,
        "total": item.total,
        "success_count": item.success_count,
        "error_count": item.error_count,
        "config_snapshot": (
            item.get_config_snapshot()
            if include_secret
            else _public_run_config(item.get_config_snapshot())
        ),
        "created_at": item.created_at,
        "started_at": item.started_at,
        "finished_at": _effective_finished_at(item.status, item.finished_at, item.updated_at),
        "updated_at": item.updated_at,
    }


_SECRET_KEYS = {
    "token",
    "access_token",
    "accessToken",
    "refresh_token",
    "refreshToken",
    "session",
    "session_json",
    "session_cookie",
    "session_token",
    "sessionToken",
    "cookies",
    "password",
    "credential",
    "proxy",
    "proxy_used",
    "storage_state",
}


def _public_json(value):
    if isinstance(value, dict):
        return {
            key: _public_json(item)
            for key, item in value.items()
            if key not in _SECRET_KEYS
        }
    if isinstance(value, list):
        return [_public_json(item) for item in value]
    return value


def _item_dict(
    item: WorkbenchRunItemModel,
    *,
    include_secret: bool = False,
    module_key: str = "",
    link_url: str = "",
) -> dict:
    credential = item.get_credential()
    result = item.get_result()
    if link_url and not any(result.get(key) for key in ("link", "url", "long_link")):
        result = {**result, "link": link_url}
    normalized_module = str(module_key or "").strip().lower()
    workflow_status = ""
    if normalized_module == "upi":
        workflow_status = classify_upi_workflow_status(
            item_status=item.status,
            item_stage=item.stage,
            result=result,
            error_code=item.error_code,
            error_message=item.error_message,
        )
        result = {**result, "workflow_status": workflow_status}
    elif normalized_module in {"kakao", "gcash"}:
        workflow_status = classify_kakao_workflow_status(
            item_status=item.status,
            item_stage=item.stage,
            result=result,
            error_code=item.error_code,
            error_message=item.error_message,
        )
        result = {**result, "workflow_status": workflow_status}
    public_credential = credential if include_secret else _public_json(credential)
    return {
        "id": item.id,
        "run_id": item.run_id,
        "sequence": item.sequence,
        "attempt_no": item.attempt_no,
        "retry_of_item_id": item.retry_of_item_id,
        "account_id": item.account_id,
        "email": item.email,
        "credential": public_credential,
        "status": item.status,
        "stage": item.stage,
        "workflow_status": workflow_status,
        "result": result if include_secret else _public_json(result),
        "error_code": item.error_code,
        "error_message": item.error_message,
        "started_at": item.started_at,
        "finished_at": _effective_finished_at(item.status, item.finished_at, item.updated_at),
        "updated_at": item.updated_at,
    }


class WorkbenchesRepository:
    def get_profile(self, module_key: str) -> dict | None:
        with Session(engine) as session:
            item = session.exec(
                select(WorkbenchProfileModel)
                .where(WorkbenchProfileModel.module_key == module_key)
                .where(WorkbenchProfileModel.is_default == True)  # noqa: E712
            ).first()
            return _profile_dict(item) if item else None

    def get_profile_by_id(self, profile_id: int) -> dict | None:
        with Session(engine) as session:
            item = session.get(WorkbenchProfileModel, int(profile_id))
            return _profile_dict(item) if item else None

    def list_profiles(self, module_key: str) -> list[dict]:
        with Session(engine) as session:
            items = session.exec(
                select(WorkbenchProfileModel)
                .where(WorkbenchProfileModel.module_key == module_key)
                .order_by(
                    WorkbenchProfileModel.is_default.desc(),
                    WorkbenchProfileModel.updated_at.desc(),
                )
            ).all()
            return [_profile_dict(item) for item in items]

    def save_profile(
        self,
        module_key: str,
        config: dict,
        *,
        expected_revision: int | None = None,
    ) -> dict:
        with Session(engine) as session:
            item = session.exec(
                select(WorkbenchProfileModel)
                .where(WorkbenchProfileModel.module_key == module_key)
                .where(WorkbenchProfileModel.is_default == True)  # noqa: E712
            ).first()
            if item is None:
                if expected_revision not in (None, 0):
                    raise RuntimeError("profile_revision_conflict")
                item = WorkbenchProfileModel(module_key=module_key, name="default")
            elif expected_revision is not None and int(item.revision) != int(expected_revision):
                raise RuntimeError("profile_revision_conflict")
            item.set_config(config)
            item.revision = int(item.revision or 0) + (0 if item.id is None else 1)
            item.updated_at = _utcnow()
            session.add(item)
            session.commit()
            session.refresh(item)
            return _profile_dict(item)

    def _resolve_upi_profile_id(self, profile_id: int | None = None) -> int:
        normalized = int(profile_id or 0)
        with Session(engine) as session:
            item = session.get(WorkbenchProfileModel, normalized) if normalized else session.exec(
                select(WorkbenchProfileModel)
                .where(WorkbenchProfileModel.module_key == "upi")
                .where(WorkbenchProfileModel.is_default == True)  # noqa: E712
            ).first()
            if item is None or str(item.module_key or "").strip().lower() != "upi":
                raise RuntimeError("upi_profile_missing")
            return int(item.id or 0)

    def import_legacy_foarge_credential(self, profile_id: int | None = None) -> dict:
        normalized_profile_id = self._resolve_upi_profile_id(profile_id)
        with Session(engine) as session:
            profile = session.get(WorkbenchProfileModel, normalized_profile_id)
            config = dict(profile.get_config() or {}) if profile else {}
        payment = dict(config.get("api_payment") or {})
        credential = str(payment.get("credential") or "").strip()
        if credential:
            self.add_foarge_credentials(
                normalized_profile_id,
                [credential],
                auth_mode=str(payment.get("auth_mode") or "api_key"),
            )
        return self.list_foarge_credentials(normalized_profile_id)

    def add_foarge_credentials(
        self,
        profile_id: int | None,
        credentials: list[str],
        *,
        auth_mode: str = "api_key",
    ) -> dict:
        normalized_profile_id = self._resolve_upi_profile_id(profile_id)
        mode = str(auth_mode or "api_key").strip().lower()
        if mode not in {"api_key", "pbk"}:
            raise ValueError("Foarge authentication mode must be api_key or pbk")
        unique: list[str] = []
        seen: set[str] = set()
        for raw in credentials or []:
            credential = str(raw or "").strip()
            credential_id = _foarge_credential_id(credential) if credential else ""
            if credential_id and credential_id not in seen:
                seen.add(credential_id)
                unique.append(credential)
        if not unique:
            return self.list_foarge_credentials(normalized_profile_id)
        now = _utcnow()
        with _FOARGE_CREDENTIAL_LOCK, Session(engine) as session:
            for credential in unique:
                credential_id = _foarge_credential_id(credential)
                item = session.get(FoargeCredentialModel, credential_id)
                if item is None:
                    item = FoargeCredentialModel(
                        id=credential_id,
                        profile_id=normalized_profile_id,
                        credential=credential,
                    )
                elif int(item.profile_id or 0) != normalized_profile_id:
                    raise ValueError("Foarge credential already belongs to another profile")
                item.credential = credential
                item.auth_mode = _foarge_auth_mode(credential, mode)
                item.status = "ready"
                item.failure_count = 0
                item.retry_after = None
                item.last_error = ""
                item.removed = False
                item.updated_at = now
                session.add(item)
            session.commit()
        return self.list_foarge_credentials(normalized_profile_id)

    def list_foarge_credentials(
        self,
        profile_id: int | None = None,
        *,
        include_secret: bool = False,
        usable_only: bool = False,
    ) -> dict:
        normalized_profile_id = self._resolve_upi_profile_id(profile_id)
        with Session(engine) as session:
            query = (
                select(FoargeCredentialModel)
                .where(FoargeCredentialModel.profile_id == normalized_profile_id)
                .where(FoargeCredentialModel.removed == False)  # noqa: E712
            )
            if usable_only:
                query = query.where(FoargeCredentialModel.status != "invalid")
            items = session.exec(
                query.order_by(
                    case(
                        (FoargeCredentialModel.status == "ready", 0),
                        (FoargeCredentialModel.status == "error", 1),
                        (FoargeCredentialModel.status == "cooldown", 2),
                        else_=3,
                    ),
                    FoargeCredentialModel.last_used_at.asc(),
                    FoargeCredentialModel.created_at.asc(),
                )
            ).all()
        public_items = [
            _foarge_credential_dict(item, include_secret=include_secret)
            for item in items
        ]
        available = sum(item["status"] in {"ready", "error"} for item in public_items)
        cooldown = sum(item["status"] == "cooldown" for item in public_items)
        invalid = sum(item["status"] == "invalid" for item in public_items)
        return {
            "profile_id": normalized_profile_id,
            "total": len(public_items),
            "available": available,
            "cooldown": cooldown,
            "invalid": invalid,
            "usable": available + cooldown,
            "items": public_items,
        }

    def get_foarge_credential(self, credential_id: str, *, include_secret: bool = False) -> dict | None:
        normalized_id = str(credential_id or "").strip()
        if not normalized_id:
            return None
        with Session(engine) as session:
            item = session.get(FoargeCredentialModel, normalized_id)
            if item is None or item.removed:
                return None
            return _foarge_credential_dict(item, include_secret=include_secret)

    def remove_foarge_credential(self, credential_id: str) -> dict:
        normalized_id = str(credential_id or "").strip()
        with _FOARGE_CREDENTIAL_LOCK, Session(engine) as session:
            item = session.get(FoargeCredentialModel, normalized_id)
            if item is None or item.removed:
                raise ValueError("Foarge CDK does not exist")
            profile_id = int(item.profile_id)
            item.removed = True
            item.updated_at = _utcnow()
            session.add(item)
            session.commit()
        return self.list_foarge_credentials(profile_id)

    def reset_foarge_credential(self, credential_id: str) -> dict:
        normalized_id = str(credential_id or "").strip()
        with _FOARGE_CREDENTIAL_LOCK, Session(engine) as session:
            item = session.get(FoargeCredentialModel, normalized_id)
            if item is None or item.removed:
                raise ValueError("Foarge CDK does not exist")
            profile_id = int(item.profile_id)
            item.status = "ready"
            item.failure_count = 0
            item.retry_after = None
            item.probe_locked_until = None
            item.last_error = ""
            item.last_checked_at = _utcnow()
            item.updated_at = _utcnow()
            session.add(item)
            session.commit()
        return self.list_foarge_credentials(profile_id)

    def mark_foarge_credential(
        self,
        credential_id: str,
        status: str,
        *,
        error: str = "",
        retry_after_epoch: float = 0.0,
        used: bool = False,
    ) -> dict | None:
        normalized_id = str(credential_id or "").strip()
        normalized_status = str(status or "error").strip().lower()
        if normalized_status == "exhausted":
            normalized_status = "cooldown"
        if normalized_status not in {"ready", "cooldown", "invalid", "error"}:
            normalized_status = "error"
        with _FOARGE_CREDENTIAL_LOCK, Session(engine) as session:
            item = session.get(FoargeCredentialModel, normalized_id)
            if item is None or item.removed:
                return None
            now = _utcnow()
            item.status = normalized_status
            if normalized_status == "ready":
                item.failure_count = 0
                item.retry_after = None
                item.probe_locked_until = None
                item.last_error = ""
            elif normalized_status == "cooldown":
                item.failure_count = max(0, int(item.failure_count or 0)) + 1
                delay = min(300.0, 15.0 * (2 ** min(item.failure_count - 1, 5)))
                if retry_after_epoch > 0:
                    item.retry_after = datetime.fromtimestamp(retry_after_epoch, tz=timezone.utc)
                else:
                    item.retry_after = now + timedelta(seconds=delay)
                item.last_error = str(error or "")[:1000]
            else:
                item.last_error = str(error or "")[:1000]
            item.last_checked_at = now
            if used:
                item.last_used_at = now
            item.updated_at = now
            session.add(item)
            session.commit()
            session.refresh(item)
            return _foarge_credential_dict(item)

    def consume_kakao_cdks(
        self,
        profile_id: int,
        codes: list[str],
    ) -> dict:
        """Atomically retire CDKs that the Customer API explicitly rejects."""

        consumed = {
            str(code or "").strip()
            for code in codes
            if str(code or "").strip()
        }
        if not consumed:
            return {"removed": 0, "remaining": 0, "used": 0, "revision": 0}
        normalized_profile_id = int(profile_id or 0)
        with _KAKAO_CDK_LOCK:
            with Session(engine) as session:
                item = session.get(WorkbenchProfileModel, normalized_profile_id)
                if item is None or str(item.module_key or "").strip().lower() != "kakao":
                    raise RuntimeError("kakao_profile_missing")
                config = dict(item.get_config() or {})
                payment = (
                    dict(config.get("api_payment") or {})
                    if isinstance(config.get("api_payment"), dict)
                    else {}
                )
                current = [
                    line.strip()
                    for line in str(payment.get("cdk_pool") or "").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                ]
                used = [
                    line.strip()
                    for line in str(payment.get("used_cdk_pool") or "").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                ]
                remaining = [code for code in current if code not in consumed]
                removed = len(current) - len(remaining)
                if removed:
                    used_set = set(used)
                    for code in current:
                        if code in consumed and code not in used_set:
                            used.append(code)
                            used_set.add(code)
                    payment["cdk_pool"] = "\n".join(remaining)
                    payment["used_cdk_pool"] = "\n".join(used)
                    config["api_payment"] = payment
                    item.set_config(config)
                    item.revision = int(item.revision or 0) + 1
                    item.updated_at = _utcnow()
                    session.add(item)
                    session.commit()
                    session.refresh(item)
                return {
                    "removed": removed,
                    "remaining": len(remaining),
                    "used": len(used),
                    "revision": int(item.revision or 0),
                }

    def claim_kakao_cdk(
        self,
        profile_id: int,
        *,
        provider: str = "customer_api",
    ) -> str | None:
        """Return a live Kakao CDK; each key may back multiple concurrent orders."""

        normalized_profile_id = int(profile_id or 0)
        with _KAKAO_CDK_LOCK:
            with Session(engine) as session:
                item = session.get(WorkbenchProfileModel, normalized_profile_id)
                if item is None or str(item.module_key or "").strip().lower() != "kakao":
                    raise RuntimeError("kakao_profile_missing")
                config = dict(item.get_config() or {})
                payment = (
                    dict(config.get("api_payment") or {})
                    if isinstance(config.get("api_payment"), dict)
                    else {}
                )
                pool_key = (
                    "payment_link_cdk_pool"
                    if str(provider or "").strip().lower() == "payment_link_api"
                    else "cdk_pool"
                )
                current = [
                    line.strip()
                    for line in str(payment.get(pool_key) or "").splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                ]
            return current[0] if current else None

    def release_kakao_cdk(self, profile_id: int, code: str) -> None:
        """Compatibility no-op: reusable Kakao CDKs are never reserved per order."""

    def record_kakao_cdk_usage(
        self,
        profile_id: int,
        code: str,
        *,
        outcome: str,
        run_id: str = "",
        run_item_id: int = 0,
        account_id: int | None = None,
        email: str = "",
        provider_job_id: str = "",
        provider: str = "customer_api",
        message: str = "",
        source: str = "runtime",
    ) -> dict:
        """Persist the CDK-to-account audit trail inside the Kakao profile."""

        normalized_profile_id = int(profile_id or 0)
        normalized_code = str(code or "").strip().upper()
        if not normalized_code:
            return {}
        now = _utcnow().isoformat().replace("+00:00", "Z")
        with _KAKAO_CDK_LOCK:
            with Session(engine) as session:
                item = session.get(WorkbenchProfileModel, normalized_profile_id)
                if item is None or str(item.module_key or "").strip().lower() != "kakao":
                    raise RuntimeError("kakao_profile_missing")
                config = dict(item.get_config() or {})
                payment = (
                    dict(config.get("api_payment") or {})
                    if isinstance(config.get("api_payment"), dict)
                    else {}
                )
                records = [
                    dict(record)
                    for record in payment.get("cdk_usage_records") or []
                    if isinstance(record, dict)
                ]
                existing = next(
                    (
                        record
                        for record in reversed(records)
                        if str(record.get("code") or "").strip().upper() == normalized_code
                        and int(record.get("run_item_id") or 0) == int(run_item_id or 0)
                    ),
                    None,
                )
                if existing is None:
                    existing = {"code": normalized_code, "created_at": now}
                    records.append(existing)
                existing.update(
                    {
                        "code": normalized_code,
                        "outcome": str(outcome or "unknown").strip().lower(),
                        "run_id": str(run_id or existing.get("run_id") or ""),
                        "run_item_id": int(run_item_id or existing.get("run_item_id") or 0),
                        "account_id": int(account_id or existing.get("account_id") or 0),
                        "email": str(email or existing.get("email") or ""),
                        "provider_job_id": str(
                            provider_job_id or existing.get("provider_job_id") or ""
                        ),
                        "provider": str(
                            provider or existing.get("provider") or "customer_api"
                        ),
                        "message": str(message or existing.get("message") or "")[:1000],
                        "source": str(source or existing.get("source") or "runtime"),
                        "updated_at": now,
                    }
                )
                payment["cdk_usage_records"] = records[-5000:]
                config["api_payment"] = payment
                item.set_config(config)
                item.revision = int(item.revision or 0) + 1
                item.updated_at = _utcnow()
                session.add(item)
                session.commit()
                return dict(existing)

    def get_run_by_client_request(self, client_request_id: str) -> dict | None:
        if not client_request_id:
            return None
        with Session(engine) as session:
            item = session.exec(
                select(WorkbenchRunModel).where(
                    WorkbenchRunModel.client_request_id == client_request_id
                )
            ).first()
            return _run_dict(item) if item else None

    def create_run(self, run: WorkbenchRunModel, items: list[WorkbenchRunItemModel]) -> dict:
        with Session(engine) as session:
            session.add(run)
            # The models use scalar foreign keys without ORM relationships, so
            # SQLAlchemy cannot infer that the parent must be inserted first.
            session.flush()
            normalized_module = str(run.module_key or "").strip().lower()
            for item in items:
                if normalized_module == "upi":
                    result = item.get_result()
                    result["workflow_status"] = classify_upi_workflow_status(
                        item_status=item.status,
                        item_stage=item.stage,
                        result=result,
                        error_code=item.error_code,
                        error_message=item.error_message,
                    )
                    item.set_result(result)
                elif normalized_module in {"kakao", "gcash"}:
                    result = item.get_result()
                    result["workflow_status"] = classify_kakao_workflow_status(
                        item_status=item.status,
                        item_stage=item.stage,
                        result=result,
                        error_code=item.error_code,
                        error_message=item.error_message,
                    )
                    item.set_result(result)
                session.add(item)
            session.commit()
            session.refresh(run)
            return _run_dict(run)

    def get_run(self, run_id: str, *, include_secret: bool = False) -> dict | None:
        with Session(engine) as session:
            item = session.get(WorkbenchRunModel, run_id)
            return _run_dict(item, include_secret=include_secret) if item else None

    def list_runs(
        self,
        module_key: str = "",
        *,
        status: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> tuple[int, list[dict]]:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 30), 200))
        with Session(engine) as session:
            query = select(WorkbenchRunModel)
            total_query = select(func.count()).select_from(WorkbenchRunModel)
            if module_key:
                query = query.where(WorkbenchRunModel.module_key == module_key)
                total_query = total_query.where(WorkbenchRunModel.module_key == module_key)
            if status:
                query = query.where(WorkbenchRunModel.status == status)
                total_query = total_query.where(WorkbenchRunModel.status == status)
            total = int(session.exec(total_query).one() or 0)
            items = session.exec(
                query.order_by(WorkbenchRunModel.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            return total, [_run_dict(item) for item in items]

    def get_active_run(self, module_key: str) -> dict | None:
        with Session(engine) as session:
            item = session.exec(
                select(WorkbenchRunModel)
                .where(WorkbenchRunModel.module_key == module_key)
                .where(
                    WorkbenchRunModel.status.in_(
                        ["pending", "claimed", "running", "cancel_requested"]
                    )
                )
                .order_by(WorkbenchRunModel.created_at.desc())
            ).first()
            return _run_dict(item) if item else None

    def list_items(self, run_id: str, *, include_secret: bool = False) -> list[dict]:
        with Session(engine) as session:
            run = session.get(WorkbenchRunModel, run_id)
            items = session.exec(
                select(WorkbenchRunItemModel)
                .where(WorkbenchRunItemModel.run_id == run_id)
                .order_by(WorkbenchRunItemModel.sequence, WorkbenchRunItemModel.attempt_no)
            ).all()
            module_key = str(run.module_key or "") if run else ""
            return [
                _item_dict(item, include_secret=include_secret, module_key=module_key)
                for item in items
            ]

    def list_failed_items(self, run_id: str, *, include_secret: bool = False) -> list[dict]:
        with Session(engine) as session:
            run = session.get(WorkbenchRunModel, run_id)
            items = session.exec(
                select(WorkbenchRunItemModel)
                .where(WorkbenchRunItemModel.run_id == run_id)
                .where(WorkbenchRunItemModel.status.in_(["failed", "interrupted"]))
                .order_by(WorkbenchRunItemModel.sequence, WorkbenchRunItemModel.attempt_no)
            ).all()
            module_key = str(run.module_key or "") if run else ""
            return [
                _item_dict(item, include_secret=include_secret, module_key=module_key)
                for item in items
            ]

    def list_recent_successful_items(
        self,
        module_key: str,
        *,
        limit: int = 20,
    ) -> list[dict]:
        safe_limit = max(1, min(int(limit or 20), 100))
        with Session(engine) as session:
            run_ids = select(WorkbenchRunModel.id).where(
                WorkbenchRunModel.module_key == str(module_key or "").strip().lower()
            )
            items = session.exec(
                select(WorkbenchRunItemModel)
                .where(WorkbenchRunItemModel.run_id.in_(run_ids))
                .where(WorkbenchRunItemModel.status == "succeeded")
                .order_by(
                    WorkbenchRunItemModel.finished_at.desc(),
                    WorkbenchRunItemModel.updated_at.desc(),
                    WorkbenchRunItemModel.id.desc(),
                )
                .limit(safe_limit)
            ).all()
            return [_item_dict(item, module_key=module_key) for item in items]

    def get_item_model(self, item_id: int) -> WorkbenchRunItemModel | None:
        with Session(engine) as session:
            item = session.get(WorkbenchRunItemModel, item_id)
            if not item:
                return None
            session.expunge(item)
            return item

    def get_item_link_url(self, item_id: int) -> str:
        normalized_item_id = int(item_id or 0)
        if normalized_item_id <= 0:
            return ""
        with Session(engine) as session:
            link = session.exec(
                select(ExtractedLinkModel)
                .where(ExtractedLinkModel.run_item_id == normalized_item_id)
                .order_by(ExtractedLinkModel.created_at.desc())
            ).first()
            return str(link.url or "") if link else ""

    def update_run(self, run_id: str, **changes) -> dict | None:
        with Session(engine) as session:
            item = session.get(WorkbenchRunModel, run_id)
            if not item:
                return None
            now = _utcnow()
            for key, value in changes.items():
                if hasattr(item, key):
                    setattr(item, key, value)
            if item.finished_at is None and str(item.status or "").strip().lower() in _TERMINAL_RUN_STATUSES:
                item.finished_at = now
            item.updated_at = now
            session.add(item)
            session.commit()
            session.refresh(item)
            return _run_dict(item)

    def mark_run_started(
        self,
        run_id: str,
        *,
        preserve_cancel_requested: bool = False,
    ) -> dict | None:
        """Mark a run started without racing over an already persisted drain request."""
        now = _utcnow()
        status_value = (
            case(
                (
                    WorkbenchRunModel.status == "cancel_requested",
                    "cancel_requested",
                ),
                else_="running",
            )
            if preserve_cancel_requested
            else "running"
        )
        with Session(engine) as session:
            session.exec(
                update(WorkbenchRunModel)
                .where(WorkbenchRunModel.id == str(run_id or ""))
                .values(
                    status=status_value,
                    stage="running",
                    started_at=now,
                    updated_at=now,
                )
            )
            session.commit()
            item = session.get(WorkbenchRunModel, str(run_id or ""))
            return _run_dict(item) if item else None

    def update_item(
        self,
        item_id: int,
        *,
        result: dict | None = None,
        credential: dict | None = None,
        **changes,
    ) -> dict | None:
        with Session(engine) as session:
            item = session.get(WorkbenchRunItemModel, item_id)
            if not item:
                return None
            now = _utcnow()
            run = session.get(WorkbenchRunModel, item.run_id)
            _normalize_kakao_stage_change(item, run, changes)
            merged_result = _merge_kakao_stage_timings(item, run, result, changes, now)
            for key, value in changes.items():
                if hasattr(item, key):
                    setattr(item, key, value)
            normalized_module = str(run.module_key or "").strip().lower() if run is not None else ""
            if normalized_module == "upi":
                upi_result = dict(merged_result) if isinstance(merged_result, dict) else item.get_result()
                upi_result["workflow_status"] = classify_upi_workflow_status(
                    item_status=item.status,
                    item_stage=item.stage,
                    result=upi_result,
                    error_code=item.error_code,
                    error_message=item.error_message,
                    now=now,
                )
                merged_result = upi_result
            elif normalized_module in {"kakao", "gcash"}:
                kakao_result = dict(merged_result) if isinstance(merged_result, dict) else item.get_result()
                kakao_result["workflow_status"] = classify_kakao_workflow_status(
                    item_status=item.status,
                    item_stage=item.stage,
                    result=kakao_result,
                    error_code=item.error_code,
                    error_message=item.error_message,
                )
                merged_result = kakao_result
            if merged_result is not None:
                item.set_result(merged_result)
            if credential is not None:
                item.set_credential(credential)
            if item.finished_at is None and str(item.status or "").strip().lower() in _TERMINAL_RUN_STATUSES:
                item.finished_at = now
            item.updated_at = now
            session.add(item)
            session.commit()
            session.refresh(item)
            return _item_dict(item, module_key=str(run.module_key or "") if run else "")

    def summarize_run(self, run_id: str) -> dict | None:
        with Session(engine) as session:
            run = session.get(WorkbenchRunModel, run_id)
            if not run:
                return None
            items = session.exec(
                select(WorkbenchRunItemModel).where(WorkbenchRunItemModel.run_id == run_id)
            ).all()
            run.success_count = sum(1 for item in items if item.status == "succeeded")
            run.error_count = sum(1 for item in items if item.status == "failed")
            if items and all(item.status in _TERMINAL_ITEM_STATUSES for item in items):
                run.finished_at = run.finished_at or _utcnow()
                if run.success_count and run.error_count:
                    run.status = "partially_succeeded"
                elif run.success_count:
                    run.status = "succeeded"
                elif all(item.status == "cancelled" for item in items):
                    run.status = "cancelled"
                else:
                    run.status = "failed"
                run.stage = "completed"
            run.updated_at = _utcnow()
            session.add(run)
            session.commit()
            session.refresh(run)
            return _run_dict(run)

    def list_results(
        self,
        run_id: str,
        *,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[int, list[dict]]:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), 200))
        with Session(engine) as session:
            run = session.get(WorkbenchRunModel, run_id)
            if not run:
                return 0, []
            total = int(
                session.exec(
                    select(func.count())
                    .select_from(WorkbenchRunItemModel)
                    .where(WorkbenchRunItemModel.run_id == run_id)
                ).one()
                or 0
            )
            items = session.exec(
                select(WorkbenchRunItemModel)
                .where(WorkbenchRunItemModel.run_id == run_id)
                .order_by(WorkbenchRunItemModel.sequence, WorkbenchRunItemModel.attempt_no)
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            item_ids = [int(item.id or 0) for item in items if int(item.id or 0) > 0]
            account_ids = [
                int(item.account_id or 0)
                for item in items
                if int(item.account_id or 0) > 0
            ]
            links = (
                session.exec(
                    select(ExtractedLinkModel)
                    .where(ExtractedLinkModel.run_item_id.in_(item_ids))
                    .order_by(ExtractedLinkModel.created_at.desc())
                ).all()
                if item_ids
                else []
            )
            overviews = (
                session.exec(
                    select(AccountOverviewModel).where(
                        AccountOverviewModel.account_id.in_(account_ids)
                    )
                ).all()
                if account_ids
                else []
            )
            link_by_item: dict[int, ExtractedLinkModel] = {}
            for link in links:
                link_by_item.setdefault(int(link.run_item_id), link)
            overview_by_account = {
                int(overview.account_id): overview for overview in overviews
            }
            results: list[dict] = []
            for item in items:
                link = link_by_item.get(int(item.id or 0))
                serialized = _item_dict(
                    item,
                    module_key=run.module_key,
                    link_url=link.url if link else "",
                )
                overview = overview_by_account.get(int(item.account_id or 0))
                overview_summary = overview.get_summary() if overview else {}
                cancellation = overview_summary.get("subscription_cancellation")
                if not isinstance(cancellation, dict):
                    cancellation = {}
                item_result = item.get_result()
                result_plan = str(
                    item_result.get("preflight_plan")
                    or item_result.get("plan")
                    or ""
                ).strip().lower()
                plan_state = str(
                    getattr(overview, "plan_state", "") or result_plan or "unknown"
                ).strip().lower()
                serialized.update(
                    {
                        "run_item_id": item.id,
                        "module_key": run.module_key,
                        "entry_mode": run.entry_mode,
                        "run_status": run.status,
                        "run_created_at": run.created_at,
                        "url": link.url if link else "",
                        "link_type": link.link_type if link else "",
                        "url_fingerprint": link.url_fingerprint if link else "",
                        "details": link.get_details() if link else {},
                        "plan_state": plan_state,
                        "plan_name": str(
                            getattr(overview, "plan_name", "")
                            or (plan_state.title() if plan_state != "unknown" else "")
                        ),
                        "plan_checked_at": getattr(overview, "checked_at", None),
                        "subscription_cancellation": dict(cancellation),
                    }
                )
                results.append(serialized)
            return total, results

    def list_module_results(
        self,
        module_key: str,
        *,
        page: int = 1,
        page_size: int = 200,
    ) -> tuple[int, list[dict]]:
        normalized_module = str(module_key or "").strip().lower()
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 200), 1000))
        with Session(engine) as session:
            total = int(
                session.exec(
                    select(func.count())
                    .select_from(WorkbenchRunItemModel)
                    .join(
                        WorkbenchRunModel,
                        WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                    )
                    .where(WorkbenchRunModel.module_key == normalized_module)
                ).one()
                or 0
            )
            page_rows = session.exec(
                select(WorkbenchRunItemModel.id, WorkbenchRunItemModel.run_id)
                .join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                )
                .where(WorkbenchRunModel.module_key == normalized_module)
                .order_by(
                    WorkbenchRunModel.created_at.desc(),
                    WorkbenchRunItemModel.sequence.asc(),
                    WorkbenchRunItemModel.attempt_no.asc(),
                    WorkbenchRunItemModel.id.asc(),
                )
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            item_ids = [int(item_id) for item_id, _run_id in page_rows]
            run_ids = list(dict.fromkeys(str(run_id) for _item_id, run_id in page_rows))
            items = (
                session.exec(
                    select(WorkbenchRunItemModel).where(
                        WorkbenchRunItemModel.id.in_(item_ids)
                    )
                ).all()
                if item_ids
                else []
            )
            runs = (
                session.exec(
                    select(WorkbenchRunModel).where(WorkbenchRunModel.id.in_(run_ids))
                ).all()
                if run_ids
                else []
            )
            item_by_id = {int(item.id or 0): item for item in items}
            run_by_id = {str(run.id): run for run in runs}
            rows = [
                (item_by_id[item_id], run_by_id[str(run_id)])
                for item_id, run_id in page_rows
            ]
            account_ids = [
                int(item.account_id or 0)
                for item in items
                if int(item.account_id or 0) > 0
            ]
            links = (
                session.exec(
                    select(ExtractedLinkModel)
                    .where(ExtractedLinkModel.run_item_id.in_(item_ids))
                    .order_by(ExtractedLinkModel.created_at.desc())
                ).all()
                if item_ids
                else []
            )
            overviews = (
                session.exec(
                    select(AccountOverviewModel).where(
                        AccountOverviewModel.account_id.in_(account_ids)
                    )
                ).all()
                if account_ids
                else []
            )
            link_by_item: dict[int, ExtractedLinkModel] = {}
            for link in links:
                link_by_item.setdefault(int(link.run_item_id), link)
            overview_by_account = {
                int(overview.account_id): overview for overview in overviews
            }
            results: list[dict] = []
            for item, run in rows:
                link = link_by_item.get(int(item.id or 0))
                serialized = _item_dict(
                    item,
                    module_key=run.module_key,
                    link_url=link.url if link else "",
                )
                overview = overview_by_account.get(int(item.account_id or 0))
                overview_summary = overview.get_summary() if overview else {}
                cancellation = overview_summary.get("subscription_cancellation")
                if not isinstance(cancellation, dict):
                    cancellation = {}
                item_result = item.get_result()
                result_plan = str(
                    item_result.get("preflight_plan")
                    or item_result.get("plan")
                    or ""
                ).strip().lower()
                plan_state = str(
                    getattr(overview, "plan_state", "") or result_plan or "unknown"
                ).strip().lower()
                serialized.update(
                    {
                        "run_item_id": item.id,
                        "module_key": run.module_key,
                        "entry_mode": run.entry_mode,
                        "run_status": run.status,
                        "run_created_at": run.created_at,
                        "url": link.url if link else "",
                        "link_type": link.link_type if link else "",
                        "url_fingerprint": link.url_fingerprint if link else "",
                        "details": link.get_details() if link else {},
                        "plan_state": plan_state,
                        "plan_name": str(
                            getattr(overview, "plan_name", "")
                            or (plan_state.title() if plan_state != "unknown" else "")
                        ),
                        "plan_checked_at": getattr(overview, "checked_at", None),
                        "subscription_cancellation": dict(cancellation),
                    }
                )
                results.append(serialized)
            return total, results

    def clear_module_failed_results(self, module_key: str) -> dict[str, int]:
        normalized_module = str(module_key or "").strip().lower()
        terminal_failures = {"failed", "cancelled", "interrupted"}
        with Session(engine) as session:
            rows = session.exec(
                select(WorkbenchRunItemModel, WorkbenchRunModel)
                .join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                )
                .where(WorkbenchRunModel.module_key == normalized_module)
            ).all()
            failed_rows = [
                (item, run)
                for item, run in rows
                if str(item.status or "").strip().lower() in terminal_failures
                or (
                    str(run.status or "").strip().lower() in terminal_failures
                    and str(item.status or "").strip().lower() != "succeeded"
                )
            ]
            retained_items = 0
            if normalized_module in {"upi", "kakao", "gopay", "gcash"}:
                failed_item_ids = [
                    int(item.id or 0) for item, _run in failed_rows if int(item.id or 0) > 0
                ]
                linked_item_ids = (
                    {
                        int(value)
                        for value in session.exec(
                            select(ExtractedLinkModel.run_item_id).where(
                                ExtractedLinkModel.run_item_id.in_(failed_item_ids)
                            )
                        ).all()
                        if int(value or 0) > 0
                    }
                    if normalized_module in {"kakao", "gopay", "gcash"}
                    and failed_item_ids
                    else set()
                )
                deletable_rows: list[tuple[WorkbenchRunItemModel, WorkbenchRunModel]] = []
                for item, run in failed_rows:
                    effective_status = str(item.status or "").strip().lower()
                    run_status = str(run.status or "").strip().lower()
                    if effective_status in {
                        "pending",
                        "queued",
                        "claimed",
                        "running",
                        "cancel_requested",
                    }:
                        effective_status = (
                            "cancelled" if run_status == "cancelled" else "interrupted"
                        )
                    classifier = (
                        classify_upi_account_pool_state
                        if normalized_module == "upi"
                        else classify_kakao_account_pool_state
                    )
                    item_result = item.get_result()
                    link_present = int(item.id or 0) in linked_item_ids or any(
                        item_result.get(key) for key in ("link", "url", "long_link")
                    )
                    if normalized_module in {"kakao", "gopay", "gcash"} and link_present:
                        # Returning the account to automatic inventory must not
                        # make a successfully extracted link eligible for the
                        # destructive "clear failed results" action.
                        retained_items += 1
                        continue
                    if normalized_module == "gopay":
                        deletable_rows.append((item, run))
                        continue
                    pool_state = classifier(
                        item_status=effective_status,
                        item_stage=item.stage,
                        result=item_result,
                        error_code=item.error_code,
                        error_message=item.error_message,
                        updated_at=item.updated_at,
                    )
                    available_status = (
                        UPI_POOL_AVAILABLE
                        if normalized_module == "upi"
                        else KAKAO_POOL_AVAILABLE
                    )
                    if pool_state.get("status") == available_status:
                        deletable_rows.append((item, run))
                    else:
                        retained_items += 1
                failed_rows = deletable_rows
            failed_items = [item for item, _run in failed_rows]
            failed_ids = [
                int(item.id or 0) for item in failed_items if int(item.id or 0) > 0
            ]
            affected_run_ids = {str(item.run_id) for item in failed_items}
            if not failed_ids:
                result = {"deleted_items": 0, "deleted_runs": 0}
                if normalized_module in {"upi", "kakao", "gopay", "gcash"}:
                    result["retained_items"] = retained_items
                return result

            for item, run in failed_rows:
                _persist_workbench_log_task_id(session, item)
                item_status = str(item.status or "").strip().lower()
                run_status = str(run.status or "").strip().lower()
                if item_status == "failed" or (
                    run_status == "failed"
                    and item_status not in {"succeeded", "cancelled", "interrupted"}
                ):
                    _persist_cleared_link_failure(
                        session,
                        normalized_module,
                        item,
                    )

            referenced_items = session.exec(
                select(WorkbenchRunItemModel).where(
                    WorkbenchRunItemModel.retry_of_item_id.in_(failed_ids)
                )
            ).all()
            for item in referenced_items:
                item.retry_of_item_id = None
                session.add(item)
            for link in session.exec(
                select(ExtractedLinkModel).where(
                    ExtractedLinkModel.run_item_id.in_(failed_ids)
                )
            ).all():
                session.delete(link)
            for item in failed_items:
                session.delete(item)
            session.flush()

            deleted_runs = 0
            for run_id in affected_run_ids:
                run = session.get(WorkbenchRunModel, run_id)
                if not run:
                    continue
                remaining = session.exec(
                    select(WorkbenchRunItemModel).where(
                        WorkbenchRunItemModel.run_id == run_id
                    )
                ).all()
                if not remaining:
                    session.delete(run)
                    deleted_runs += 1
                    continue
                run.total = len(remaining)
                run.success_count = sum(
                    1 for item in remaining if item.status == "succeeded"
                )
                run.error_count = sum(
                    1 for item in remaining if item.status == "failed"
                )
                if all(item.status in _TERMINAL_ITEM_STATUSES for item in remaining):
                    run.status = (
                        "partially_succeeded"
                        if run.success_count and run.error_count
                        else "succeeded"
                        if run.success_count
                        else "cancelled"
                        if all(item.status == "cancelled" for item in remaining)
                        else "failed"
                    )
                    run.stage = "completed"
                run.updated_at = _utcnow()
                session.add(run)
            session.commit()
            result = {
                "deleted_items": len(failed_ids),
                "deleted_runs": deleted_runs,
            }
            if normalized_module in {"upi", "kakao", "gcash"}:
                result["retained_items"] = retained_items
            return result

    def list_accounts(
        self,
        *,
        search: str = "",
        page: int = 1,
        page_size: int = 50,
        platform: str = "chatgpt",
        plan: str = "",
        validity_status: str = "",
        display_status: str = "",
        subscription_status: str = "",
        oai_chain_status: str = "",
        codex_status: str = "",
        codex_export_status: str = "",
        sort_by: str = "created_at",
        sort_order: str = "desc",
        activity_module: str = "",
    ) -> tuple[int, list[AccountModel]]:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size or 50), 200))
        sort_aliases = {
            "account": "id",
            "account_id": "id",
            "id": "id",
            "plan": "plan",
            "plan_name": "plan",
            "plan_state": "plan",
            "validity": "validity_status",
            "validity_status": "validity_status",
            "at_validity": "validity_status",
            "subscription": "subscription_checked_at",
            "subscription_checked_at": "subscription_checked_at",
            "subscription_check": "subscription_checked_at",
            "checked_at": "subscription_checked_at",
            "codex": "codex_exported_at",
            "codex_export": "codex_exported_at",
            "codex_exported": "codex_exported_at",
            "codex_exported_at": "codex_exported_at",
            "updated": "updated_at",
            "updated_at": "updated_at",
            # Keep the historical query values working for bookmarked URLs
            # and older clients.
            "created_at": "created_at",
            "recent_activity": "recent_activity",
            "recent_plus": "recent_plus",
        }
        raw_sort = str(sort_by or "created_at").strip().lower()
        normalized_sort = sort_aliases.get(raw_sort, raw_sort)
        if normalized_sort not in {
            "id",
            "plan",
            "validity_status",
            "subscription_checked_at",
            "codex_exported_at",
            "updated_at",
            "created_at",
            "recent_activity",
            "recent_plus",
        }:
            raise ValueError(f"unsupported account sort: {normalized_sort}")
        normalized_order = str(sort_order or "desc").strip().lower()
        if normalized_order not in {"asc", "desc"}:
            raise ValueError(f"unsupported account sort order: {normalized_order}")
        descending = normalized_order == "desc"
        normalized_activity_module = str(activity_module or "").strip().lower()
        if normalized_activity_module not in {
            "", "register", "pix", "upi", "kakao", "gopay", "ideal", "gcash", "paypal"
        }:
            raise ValueError(f"unsupported activity module: {normalized_activity_module}")
        with Session(engine) as session:
            query = select(AccountModel).join(
                AccountOverviewModel,
                AccountOverviewModel.account_id == AccountModel.id,
                isouter=True,
            )
            total_query = select(func.count()).select_from(AccountModel).join(
                AccountOverviewModel,
                AccountOverviewModel.account_id == AccountModel.id,
                isouter=True,
            )
            canonical_ids_query = select(func.min(AccountModel.id).label("account_id"))
            if platform:
                canonical_ids_query = canonical_ids_query.where(
                    AccountModel.platform == platform
                ).group_by(func.lower(AccountModel.email))
            else:
                canonical_ids_query = canonical_ids_query.group_by(
                    AccountModel.platform,
                    func.lower(AccountModel.email),
                )
            canonical_ids = canonical_ids_query.subquery()
            canonical_condition = AccountModel.id.in_(select(canonical_ids.c.account_id))
            query = query.where(canonical_condition)
            total_query = total_query.where(canonical_condition)
            if platform:
                query = query.where(AccountModel.platform == platform)
                total_query = total_query.where(AccountModel.platform == platform)
            normalized_search = str(search or "").strip()
            if normalized_search:
                pattern = f"%{normalized_search}%"
                search_condition = AccountModel.email.ilike(pattern)
                if normalized_search.isdigit():
                    search_condition = or_(
                        search_condition,
                        AccountModel.id == int(normalized_search),
                    )
                query = query.where(search_condition)
                total_query = total_query.where(search_condition)

            normalized_plan = _normalized_plan_filter(plan)
            plan_filter_value = _plan_filter_value(
                AccountOverviewModel.plan_state,
                AccountOverviewModel.plan_name,
                AccountOverviewModel.summary_json,
            )
            if normalized_plan == "plus":
                condition = plan_filter_value == "plus"
                query = query.where(condition)
                total_query = total_query.where(condition)
            elif normalized_plan == "free":
                condition = plan_filter_value.like("free:%")
                query = query.where(condition)
                total_query = total_query.where(condition)
            elif normalized_plan.startswith(("free:", "state:", "name:")):
                condition = plan_filter_value == normalized_plan
                query = query.where(condition)
                total_query = total_query.where(condition)
            elif normalized_plan == "unknown":
                condition = plan_filter_value == "unknown"
                query = query.where(condition)
                total_query = total_query.where(condition)
            elif normalized_plan:
                query = query.where(func.lower(AccountOverviewModel.plan_name) == normalized_plan)
                total_query = total_query.where(func.lower(AccountOverviewModel.plan_name) == normalized_plan)

            normalized_validity = str(validity_status or "").strip().lower()
            validity_state = _status_filter_value(
                AccountOverviewModel.validity_status,
                default="unknown",
            )
            if normalized_validity:
                query = query.where(validity_state == normalized_validity)
                total_query = total_query.where(validity_state == normalized_validity)

            normalized_display = str(display_status or "").strip().lower()
            if normalized_display:
                query = query.where(AccountOverviewModel.display_status == normalized_display)
                total_query = total_query.where(AccountOverviewModel.display_status == normalized_display)

            normalized_subscription = str(subscription_status or "").strip().lower()
            if normalized_subscription == "verified":
                normalized_subscription = "succeeded"
            if normalized_subscription == "all":
                normalized_subscription = ""
            subscription_state = _subscription_filter_value(
                AccountOverviewModel.summary_json
            )
            if normalized_subscription:
                subscription_condition = subscription_state == normalized_subscription
                query = query.where(subscription_condition)
                total_query = total_query.where(subscription_condition)

            normalized_oai = str(oai_chain_status or "").strip().lower()
            if normalized_oai not in {"", "all", "oaics", "cs", "error", "unverified"}:
                raise ValueError(f"unsupported OAI chain status: {normalized_oai}")
            if normalized_oai == "all":
                normalized_oai = ""
            oai_state = _verified_oai_status(
                AccountOverviewModel.summary_json,
                AccountModel.id,
                AccountOverviewModel.validity_status,
            )
            if normalized_oai in {"oaics", "cs", "error"}:
                oai_condition = oai_state == normalized_oai
                query = query.where(oai_condition)
                total_query = total_query.where(oai_condition)
            elif normalized_oai == "unverified":
                oai_condition = oai_state == "unverified"
                query = query.where(oai_condition)
                total_query = total_query.where(oai_condition)

            normalized_codex = str(codex_status or "").strip().lower()
            codex_state = _codex_filter_value(AccountOverviewModel.codex_status)
            if normalized_codex == "not_run":
                condition = codex_state == "not_run"
                query = query.where(condition)
                total_query = total_query.where(condition)
            elif normalized_codex:
                query = query.where(codex_state == normalized_codex)
                total_query = total_query.where(codex_state == normalized_codex)
            normalized_export = str(codex_export_status or "").strip().lower()
            if normalized_export:
                exported_count = func.coalesce(
                    cast(
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.codex_oauth.exported_count",
                        ),
                        Integer,
                    ),
                    0,
                )
                export_condition = exported_count > 0
                if normalized_export == "unexported":
                    export_condition = exported_count <= 0
                elif normalized_export != "exported":
                    raise ValueError(f"unsupported Codex export status: {normalized_export}")
                query = query.where(export_condition)
                total_query = total_query.where(export_condition)
            total = int(session.exec(total_query).one() or 0)
            id_direction = AccountModel.id.desc() if descending else AccountModel.id.asc()

            def _ordered_value(expression, *, nulls_last: bool = True):
                direction = expression.desc() if descending else expression.asc()
                if nulls_last:
                    return (expression.is_(None), direction, id_direction)
                return (direction, id_direction)

            def _timestamp_text(expression):
                # JSON timestamps are ISO strings while SQLite serializes
                # DateTime columns with a space separator. Normalize both to
                # the same lexical form before comparing them.
                return func.nullif(
                    func.replace(cast(expression, String), " ", "T"),
                    "",
                )

            def _latest_timestamp(expressions):
                normalized = [func.coalesce(expression, "") for expression in expressions]
                if getattr(engine.dialect, "name", "") == "sqlite":
                    # SQLite exposes a scalar multi-argument max(), whereas
                    # PostgreSQL/MySQL use GREATEST for the same operation.
                    return func.nullif(func.max(*normalized), "")
                return func.nullif(func.greatest(*normalized), "")

            if normalized_sort == "id":
                order_by = (id_direction,)
            elif normalized_sort == "plan":
                plan_state_value = func.lower(
                    func.trim(func.coalesce(AccountOverviewModel.plan_state, ""))
                )
                plan_name_value = func.lower(
                    func.trim(func.coalesce(AccountOverviewModel.plan_name, ""))
                )
                # Keep the order explicit instead of relying on plan labels
                # being alphabetically comparable. Team may also use the
                # generic ``subscribed`` state, so its explicit name wins.
                plan_rank = case(
                    (
                        or_(
                            plan_state_value.in_(["team", "business", "enterprise"]),
                            plan_name_value.in_(["team", "business", "enterprise"]),
                            plan_name_value.like("%team%"),
                            plan_name_value.like("%business%"),
                            plan_name_value.like("%enterprise%"),
                        ),
                        3,
                    ),
                    (
                        or_(
                            plan_state_value.in_(["subscribed", "plus"]),
                            plan_name_value == "plus",
                        ),
                        4,
                    ),
                    (
                        or_(
                            plan_state_value.in_(["free", "trial"]),
                            plan_name_value.in_(["free", "trial"]),
                        ),
                        2,
                    ),
                    (
                        or_(
                            plan_state_value == "expired",
                            plan_name_value == "expired",
                        ),
                        1,
                    ),
                    else_=0,
                )
                order_by = (plan_rank.desc() if descending else plan_rank.asc(), id_direction)
            elif normalized_sort == "validity_status":
                validity_value = func.lower(
                    func.trim(func.coalesce(AccountOverviewModel.validity_status, ""))
                )
                validity_rank = case(
                    (validity_value == "valid", 2),
                    (validity_value == "invalid", 1),
                    else_=0,
                )
                order_by = (
                    validity_rank.desc() if descending else validity_rank.asc(),
                    id_direction,
                )
            elif normalized_sort == "subscription_checked_at":
                subscription_checked_at = func.nullif(
                    func.coalesce(
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.subscription_check.checked_at",
                        ),
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.subscription_checked_at",
                        ),
                    ),
                    "",
                )
                order_by = _ordered_value(subscription_checked_at)
            elif normalized_sort == "codex_exported_at":
                codex_exported_at = func.nullif(
                    func.coalesce(
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.codex_oauth.exported_at",
                        ),
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.exported_at",
                        ),
                    ),
                    "",
                )
                order_by = _ordered_value(codex_exported_at)
            elif normalized_sort == "updated_at":
                # ``account_overviews.updated_at`` is also touched by the
                # startup graph reconciliation, so it is not a user-visible
                # activity time. Use persisted domain timestamps instead.
                updated_value = _latest_timestamp(
                    [
                        _timestamp_text(AccountModel.updated_at),
                        _timestamp_text(AccountOverviewModel.checked_at),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.checked_at",
                            )
                        ),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.subscription_check.checked_at",
                            )
                        ),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.subscription_checked_at",
                            )
                        ),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.plus_confirmed_at",
                            )
                        ),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.codex_oauth.updated_at",
                            )
                        ),
                        _timestamp_text(
                            func.json_extract(
                                AccountOverviewModel.summary_json,
                                "$.codex_oauth.exported_at",
                            )
                        ),
                    ]
                )
                order_by = _ordered_value(updated_value)
            elif normalized_sort == "recent_plus":
                kakao_plus_time = func.json_extract(
                    WorkbenchRunItemModel.result_json,
                    "$.payment.at_verification.checked_at",
                )
                upi_plus_time = func.coalesce(
                    func.json_extract(
                        WorkbenchRunItemModel.result_json,
                        "$.reconciliation.postcheck.checked_at",
                    ),
                    func.json_extract(
                        WorkbenchRunItemModel.result_json,
                        "$.upi_state.postcheck.checked_at",
                    ),
                )
                plus_activity = (
                    select(
                        WorkbenchRunItemModel.account_id.label("account_id"),
                        func.max(
                            func.coalesce(kakao_plus_time, upi_plus_time)
                        ).label("plus_confirmed_at"),
                    )
                    .where(WorkbenchRunItemModel.account_id.is_not(None))
                    .where(
                        or_(
                            func.json_extract(
                                WorkbenchRunItemModel.result_json,
                                "$.payment.plus_confirmed",
                            )
                            == 1,
                            func.json_extract(
                                WorkbenchRunItemModel.result_json,
                                "$.reconciliation.terminal",
                            )
                            == "plus_confirmed",
                            func.json_extract(
                                WorkbenchRunItemModel.result_json,
                                "$.upi_state.terminal",
                            )
                            == "plus_confirmed",
                        )
                    )
                    .group_by(WorkbenchRunItemModel.account_id)
                    .subquery()
                )
                query = query.join(
                    plus_activity,
                    plus_activity.c.account_id == AccountModel.id,
                    isouter=True,
                )
                stored_plus_time = func.json_extract(
                    AccountOverviewModel.summary_json,
                    "$.plus_confirmed_at",
                )
                legacy_plan = func.lower(
                    func.json_extract(
                        AccountOverviewModel.summary_json,
                        "$.legacy_extra.plan_type",
                    )
                )
                legacy_plus_time = case(
                    (
                        legacy_plan == "plus",
                        func.json_extract(
                            AccountOverviewModel.summary_json,
                            "$.legacy_extra.legacy_updated_at",
                        ),
                    ),
                    else_=None,
                )
                effective_plus_time = func.coalesce(
                    stored_plus_time,
                    plus_activity.c.plus_confirmed_at,
                    legacy_plus_time,
                )
                order_by = _ordered_value(effective_plus_time)
            elif normalized_sort == "recent_activity":
                activity_query = (
                    select(
                        WorkbenchRunItemModel.account_id.label("account_id"),
                        func.max(WorkbenchRunItemModel.updated_at).label("last_activity_at"),
                    )
                    .where(WorkbenchRunItemModel.account_id.is_not(None))
                    .group_by(WorkbenchRunItemModel.account_id)
                )
                if normalized_activity_module:
                    activity_query = activity_query.join(
                        WorkbenchRunModel,
                        WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                    ).where(WorkbenchRunModel.module_key == normalized_activity_module)
                activity = activity_query.subquery()
                query = query.join(
                    activity,
                    activity.c.account_id == AccountModel.id,
                    isouter=True,
                )
                if normalized_activity_module:
                    order_by = _ordered_value(activity.c.last_activity_at)
                else:
                    order_by = _ordered_value(
                        func.coalesce(
                            activity.c.last_activity_at,
                            AccountModel.updated_at,
                            AccountModel.created_at,
                        ),
                        nulls_last=False,
                    )
            else:
                order_by = _ordered_value(AccountModel.created_at, nulls_last=False)
            items = session.exec(
                query.order_by(*order_by)
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).all()
            for item in items:
                session.expunge(item)
            return total, list(items)

    def get_account_filter_options(
        self,
        *,
        platform: str = "chatgpt",
    ) -> dict[str, list[dict[str, object]]]:
        """Return only filter categories that exist in the canonical inventory."""

        canonical_ids_query = select(func.min(AccountModel.id).label("account_id"))
        if platform:
            canonical_ids_query = canonical_ids_query.where(
                AccountModel.platform == platform
            ).group_by(func.lower(AccountModel.email))
        else:
            canonical_ids_query = canonical_ids_query.group_by(
                AccountModel.platform,
                func.lower(AccountModel.email),
            )
        canonical_ids = canonical_ids_query.subquery()
        canonical_condition = AccountModel.id.in_(select(canonical_ids.c.account_id))

        plan_value = _plan_filter_value(
            AccountOverviewModel.plan_state,
            AccountOverviewModel.plan_name,
            AccountOverviewModel.summary_json,
        )
        validity_value = _status_filter_value(
            AccountOverviewModel.validity_status,
            default="unknown",
        )
        subscription_value = _subscription_filter_value(
            AccountOverviewModel.summary_json
        )
        oai_value = _verified_oai_status(
            AccountOverviewModel.summary_json,
            AccountModel.id,
            AccountOverviewModel.validity_status,
        )
        codex_value = _codex_filter_value(AccountOverviewModel.codex_status)

        base = (
            select(
                plan_value.label("plan"),
                validity_value.label("validity_status"),
                subscription_value.label("subscription_status"),
                oai_value.label("oai_chain_status"),
                codex_value.label("codex_status"),
            )
            .select_from(AccountModel)
            .join(
                AccountOverviewModel,
                AccountOverviewModel.account_id == AccountModel.id,
                isouter=True,
            )
            .where(canonical_condition)
        )
        if platform:
            base = base.where(AccountModel.platform == platform)

        counts: dict[str, dict[str, int]] = {
            "plan": {},
            "validity_status": {},
            "subscription_status": {},
            "oai_chain_status": {},
            "codex_status": {},
        }
        with Session(engine) as session:
            for row in session.exec(base).all():
                values = row._mapping
                for key in counts:
                    value = str(values.get(key) or "").strip().lower()
                    if not value:
                        continue
                    counts[key][value] = counts[key].get(value, 0) + 1

        priorities = {
            "plan": [
                "plus",
                "free:eligible",
                "free:ineligible",
                "free:unknown",
                "unknown",
            ],
            "validity_status": ["valid", "invalid", "unknown"],
            "subscription_status": ["succeeded", "failed", "unverified"],
            "oai_chain_status": ["oaics", "cs", "error", "unverified"],
            "codex_status": [
                "succeeded",
                "failed",
                "running",
                "queued",
                "not_run",
                "cancelled",
                "interrupted",
                "skipped",
                "deactivated",
            ],
        }

        def option_sort(key: str, value: str) -> tuple[int, str]:
            preferred = priorities[key]
            try:
                return preferred.index(value), value
            except ValueError:
                if key == "plan" and value.startswith("free:"):
                    return len(preferred), value
                return len(preferred) + 1, value

        return {
            key: [
                {"value": value, "label": value, "count": values[value]}
                for value in sorted(values, key=lambda item: option_sort(key, item))
            ]
            for key, values in counts.items()
        }

    def get_account_list_summary(
        self,
        *,
        search: str = "",
        platform: str = "chatgpt",
        plan: str = "",
        validity_status: str = "",
        display_status: str = "",
        subscription_status: str = "",
        oai_chain_status: str = "",
        codex_status: str = "",
        account_ids: list[int] | None = None,
    ) -> dict[str, int]:
        """Aggregate account-directory counters without materializing accounts.

        ``account_ids`` is used by the workflow-status filter, whose status is
        derived in Python.  All ordinary directory filters stay in SQL.
        """

        canonical_ids_query = select(func.min(AccountModel.id).label("account_id"))
        if platform:
            canonical_ids_query = canonical_ids_query.where(
                AccountModel.platform == platform
            ).group_by(func.lower(AccountModel.email))
        else:
            canonical_ids_query = canonical_ids_query.group_by(
                AccountModel.platform,
                func.lower(AccountModel.email),
            )
        canonical_ids = canonical_ids_query.subquery()
        canonical_condition = AccountModel.id.in_(select(canonical_ids.c.account_id))

        filtered = (
            select(
                AccountModel.id.label("account_id"),
                AccountOverviewModel.plan_state.label("plan_state"),
                AccountOverviewModel.plan_name.label("plan_name"),
                AccountOverviewModel.validity_status.label("validity_status"),
                AccountOverviewModel.codex_status.label("codex_status"),
                AccountOverviewModel.summary_json.label("summary_json"),
            )
            .join(
                AccountOverviewModel,
                AccountOverviewModel.account_id == AccountModel.id,
                isouter=True,
            )
            .where(canonical_condition)
        )
        if platform:
            filtered = filtered.where(AccountModel.platform == platform)
        normalized_ids = sorted(
            {int(value) for value in (account_ids or []) if int(value or 0) > 0}
        )
        if account_ids is not None:
            if normalized_ids:
                filtered = filtered.where(AccountModel.id.in_(normalized_ids))
            else:
                filtered = filtered.where(AccountModel.id < 0)

        normalized_search = str(search or "").strip()
        if normalized_search:
            pattern = f"%{normalized_search}%"
            search_condition = AccountModel.email.ilike(pattern)
            if normalized_search.isdigit():
                search_condition = or_(
                    search_condition,
                    AccountModel.id == int(normalized_search),
                )
            filtered = filtered.where(search_condition)

        normalized_plan = _normalized_plan_filter(plan)
        plan_filter_value = _plan_filter_value(
            AccountOverviewModel.plan_state,
            AccountOverviewModel.plan_name,
            AccountOverviewModel.summary_json,
        )
        if normalized_plan == "plus":
            filtered = filtered.where(plan_filter_value == "plus")
        elif normalized_plan == "free":
            filtered = filtered.where(plan_filter_value.like("free:%"))
        elif normalized_plan.startswith(("free:", "state:", "name:")):
            filtered = filtered.where(plan_filter_value == normalized_plan)
        elif normalized_plan == "unknown":
            filtered = filtered.where(plan_filter_value == "unknown")
        elif normalized_plan:
            filtered = filtered.where(
                func.lower(AccountOverviewModel.plan_name) == normalized_plan
            )

        normalized_validity = str(validity_status or "").strip().lower()
        validity_state = _status_filter_value(
            AccountOverviewModel.validity_status,
            default="unknown",
        )
        if normalized_validity:
            filtered = filtered.where(validity_state == normalized_validity)
        normalized_display = str(display_status or "").strip().lower()
        if normalized_display:
            filtered = filtered.where(
                AccountOverviewModel.display_status == normalized_display
            )
        normalized_subscription = str(subscription_status or "").strip().lower()
        if normalized_subscription == "verified":
            normalized_subscription = "succeeded"
        if normalized_subscription == "all":
            normalized_subscription = ""
        subscription_state = _subscription_filter_value(
            AccountOverviewModel.summary_json
        )
        if normalized_subscription:
            filtered = filtered.where(subscription_state == normalized_subscription)
        normalized_oai = str(oai_chain_status or "").strip().lower()
        if normalized_oai not in {"", "all", "oaics", "cs", "error", "unverified"}:
            raise ValueError(f"unsupported OAI chain status: {normalized_oai}")
        if normalized_oai == "all":
            normalized_oai = ""
        oai_state = _verified_oai_status(
            AccountOverviewModel.summary_json,
            AccountModel.id,
            AccountOverviewModel.validity_status,
        )
        if normalized_oai in {"oaics", "cs", "error"}:
            filtered = filtered.where(oai_state == normalized_oai)
        elif normalized_oai == "unverified":
            filtered = filtered.where(oai_state == "unverified")
        normalized_codex = str(codex_status or "").strip().lower()
        codex_state = _codex_filter_value(AccountOverviewModel.codex_status)
        if normalized_codex == "not_run":
            filtered = filtered.where(codex_state == "not_run")
        elif normalized_codex:
            filtered = filtered.where(codex_state == normalized_codex)
        filtered_rows = filtered.subquery()

        required_keys = ("access_token", "id_token", "account_id")
        credential_counts = (
            select(
                AccountCredentialModel.account_id.label("account_id"),
                func.count(func.distinct(AccountCredentialModel.key)).label(
                    "required_key_count"
                ),
            )
            .where(AccountCredentialModel.scope == "platform")
            .where(func.trim(AccountCredentialModel.value) != "")
            .where(AccountCredentialModel.key.in_(required_keys))
            .group_by(AccountCredentialModel.account_id)
            .subquery()
        )
        plan_state = func.lower(func.coalesce(filtered_rows.c.plan_state, "unknown"))
        plan_name = func.lower(func.coalesce(filtered_rows.c.plan_name, ""))
        validity = _status_filter_value(
            filtered_rows.c.validity_status,
            default="unknown",
        )
        codex = _codex_filter_value(filtered_rows.c.codex_status)
        exported_count = func.coalesce(
            cast(
                func.json_extract(
                    filtered_rows.c.summary_json,
                    "$.codex_oauth.exported_count",
                ),
                Integer,
            ),
            0,
        )
        exportable = func.coalesce(credential_counts.c.required_key_count, 0) >= len(
            required_keys
        )
        is_plus = or_(plan_state == "subscribed", plan_name == "plus")
        trial_eligibility = _trial_eligibility_status(filtered_rows.c.summary_json)
        is_free = and_(~is_plus, plan_state == "free")
        oai_status = _verified_oai_status(
            filtered_rows.c.summary_json,
            filtered_rows.c.account_id,
            filtered_rows.c.validity_status,
        )
        total_accounts = (
            select(func.count()).select_from(canonical_ids).scalar_subquery()
        )
        count_if = lambda condition: func.coalesce(  # noqa: E731
            func.sum(case((condition, 1), else_=0)),
            0,
        )
        statement = select(
            total_accounts.label("total"),
            func.count(filtered_rows.c.account_id).label("matched"),
            count_if(is_plus).label("plus"),
            count_if(is_free).label("free"),
            count_if(and_(is_free, trial_eligibility == "eligible")).label(
                "free_trial"
            ),
            count_if(and_(is_free, trial_eligibility == "ineligible")).label(
                "free_no_trial"
            ),
            count_if(and_(is_free, trial_eligibility == "unknown")).label(
                "free_unverified"
            ),
            count_if(and_(~is_plus, plan_state != "free")).label("unknown"),
            count_if(validity == "valid").label("valid"),
            count_if(validity == "invalid").label("invalid"),
            count_if(oai_status == "oaics").label("oai_oaics"),
            count_if(oai_status == "cs").label("oai_cs"),
            count_if(oai_status == "error").label("oai_error"),
            count_if(oai_status == "unverified").label("oai_unverified"),
            count_if(exported_count > 0).label("exported"),
            count_if(exported_count <= 0).label("unexported"),
            count_if(and_(codex == "succeeded", exportable)).label(
                "codex_exportable"
            ),
            count_if(and_(codex == "succeeded", ~exportable)).label(
                "codex_incomplete"
            ),
            count_if(
                and_(codex == "succeeded", exportable, exported_count > 0)
            ).label("codex_exported"),
            count_if(
                and_(codex == "succeeded", exportable, exported_count <= 0)
            ).label("codex_unexported"),
            *[
                count_if(codex == status).label(f"codex_{status}")
                for status in (
                    "not_run",
                    "queued",
                    "running",
                    "succeeded",
                    "failed",
                    "cancelled",
                    "interrupted",
                    "skipped",
                    "deactivated",
                )
            ],
        ).select_from(
            filtered_rows.outerjoin(
                credential_counts,
                credential_counts.c.account_id == filtered_rows.c.account_id,
            )
        )
        with Session(engine) as session:
            row = session.exec(statement).one()
        return {key: int(value or 0) for key, value in row._mapping.items()}

    def filter_account_ids_by_codex_export_status(
        self,
        account_ids: list[int],
        export_status: str,
    ) -> set[int]:
        normalized_ids = sorted(
            {int(value) for value in account_ids if int(value or 0) > 0}
        )
        if not normalized_ids:
            return set()
        normalized_status = str(export_status or "").strip().lower()
        exported_count = func.coalesce(
            cast(
                func.json_extract(
                    AccountOverviewModel.summary_json,
                    "$.codex_oauth.exported_count",
                ),
                Integer,
            ),
            0,
        )
        condition = exported_count > 0
        if normalized_status == "unexported":
            condition = or_(
                AccountOverviewModel.account_id.is_(None),
                exported_count <= 0,
            )
        elif normalized_status != "exported":
            raise ValueError(f"unsupported Codex export status: {normalized_status}")
        with Session(engine) as session:
            return {
                int(value)
                for value in session.exec(
                    select(AccountModel.id)
                    .join(
                        AccountOverviewModel,
                        AccountOverviewModel.account_id == AccountModel.id,
                        isouter=True,
                    )
                    .where(AccountModel.id.in_(normalized_ids))
                    .where(condition)
                ).all()
            }

    def list_never_run_workbench_accounts(
        self,
        module_key: str,
        *,
        exclude_account_ids: list[int] | None = None,
        scan_limit: int = 200,
        limit: int = 100,
    ) -> list[dict]:
        """Return eligible accounts from a module's newest inventory window.

        Accounts whose module-specific pool state is AVAILABLE can return to
        inventory. The newest window is still cut before eligibility filtering,
        preserving account ordering and scan limits.
        """

        normalized_module = str(module_key or "").strip().lower()
        if normalized_module not in {"upi", "kakao", "gcash"}:
            raise ValueError(f"unsupported inventory workbench: {normalized_module}")

        excluded = sorted(
            {
                int(account_id)
                for account_id in (exclude_account_ids or [])
                if int(account_id or 0) > 0
            }
        )
        normalized_limit = max(1, min(int(limit or 1), 1000))
        normalized_scan_limit = max(1, min(int(scan_limit or 200), 1_000_000))
        token_exists = (
            select(AccountCredentialModel.id)
            .where(AccountCredentialModel.account_id == AccountModel.id)
            .where(AccountCredentialModel.scope == "platform")
            .where(
                AccountCredentialModel.key.in_(
                    [
                        "access_token",
                        "accessToken",
                        "legacy_token",
                        "session_token",
                        "sessionToken",
                    ]
                )
            )
            .where(AccountCredentialModel.value != "")
            .exists()
        )
        with Session(engine) as session:
            query = (
                select(AccountModel, AccountOverviewModel)
                .join(
                    AccountOverviewModel,
                    AccountOverviewModel.account_id == AccountModel.id,
                    isouter=True,
                )
                .where(AccountModel.platform == "chatgpt")
                .where(token_exists)
            )
            if excluded:
                query = query.where(~AccountModel.id.in_(excluded))
            window_rows = session.exec(
                query.order_by(AccountModel.created_at.desc(), AccountModel.id.desc())
                .limit(normalized_scan_limit)
            ).all()
            account_ids_in_window = [
                int(account.id or 0)
                for account, _overview in window_rows
                if int(account.id or 0) > 0
            ]
            pool_states = (
                _upi_pool_states_for_accounts(session, account_ids_in_window)
                if normalized_module == "upi"
                else _kakao_pool_states_for_accounts(
                    session,
                    account_ids_in_window,
                    module_key=normalized_module,
                )
            )
            if normalized_module == "gcash":
                _apply_gcash_eligibility_overrides(pool_states, window_rows)
            available_status = (
                UPI_POOL_AVAILABLE if normalized_module == "upi" else KAKAO_POOL_AVAILABLE
            )
            items = [
                account
                for account, overview in window_rows
                if _is_claimable_upi_overview(overview, normalized_module)
                and pool_states.get(int(account.id or 0), {}).get("status")
                == available_status
            ][:normalized_limit]
            account_ids = [int(item.id or 0) for item in items if int(item.id or 0) > 0]
            credentials = (
                session.exec(
                    select(AccountCredentialModel)
                    .where(AccountCredentialModel.account_id.in_(account_ids))
                    .where(AccountCredentialModel.scope == "platform")
                    .where(
                        AccountCredentialModel.key.in_(
                            [
                                "access_token",
                                "accessToken",
                                "legacy_token",
                                "session_token",
                                "sessionToken",
                                "session",
                                "session_json",
                                "session_cookie",
                                "cookies",
                            ]
                        )
                    )
                ).all()
                if account_ids
                else []
            )
            priority = {
                key: index
                for index, key in enumerate(
                    [
                        "access_token",
                        "accessToken",
                        "legacy_token",
                        "session_token",
                        "sessionToken",
                    ]
                )
            }
            token_by_account: dict[int, tuple[int, str]] = {}
            session_priority = {
                key: index
                for index, key in enumerate(
                    [
                        "session",
                        "session_json",
                        "session_cookie",
                        "cookies",
                        "session_token",
                        "sessionToken",
                    ]
                )
            }
            session_by_account: dict[int, tuple[int, str]] = {}
            for credential in credentials:
                value = str(credential.value or "").strip()
                if not value:
                    continue
                account_id = int(credential.account_id)
                rank = priority.get(str(credential.key or ""))
                if rank is not None:
                    current = token_by_account.get(account_id)
                    if current is None or rank < current[0]:
                        token_by_account[account_id] = (rank, value)
                session_rank = session_priority.get(str(credential.key or ""))
                if session_rank is not None:
                    session_value = value
                    if str(credential.key or "") in {"session_token", "sessionToken"}:
                        session_value = f"__Secure-next-auth.session-token={value}"
                    current_session = session_by_account.get(account_id)
                    if current_session is None or session_rank < current_session[0]:
                        session_by_account[account_id] = (session_rank, session_value)
            return [
                {
                    "account_id": int(item.id or 0),
                    "email": item.email,
                    "access_token": token_by_account[int(item.id or 0)][1],
                    "session": session_by_account.get(int(item.id or 0), (0, ""))[1],
                    "inventory_source": (
                        "returned"
                        if pool_states.get(int(item.id or 0), {}).get("workflow_status")
                        != "not_run"
                        else "not_run"
                    ),
                    "pool_state": pool_states.get(int(item.id or 0), {}),
                }
                for item in items
                if int(item.id or 0) in token_by_account
            ]

    def list_never_run_upi_accounts(
        self,
        *,
        exclude_account_ids: list[int] | None = None,
        scan_limit: int = 200,
        limit: int = 100,
    ) -> list[dict]:
        return self.list_never_run_workbench_accounts(
            "upi",
            exclude_account_ids=exclude_account_ids,
            scan_limit=scan_limit,
            limit=limit,
        )

    def get_upi_account_pool_states(self, account_ids: list[int]) -> dict[int, dict]:
        normalized_ids = sorted(
            {int(value) for value in account_ids if int(value or 0) > 0}
        )
        if not normalized_ids:
            return {}
        token_exists = (
            select(AccountCredentialModel.account_id)
            .where(AccountCredentialModel.account_id.in_(normalized_ids))
            .where(AccountCredentialModel.scope == "platform")
            .where(
                AccountCredentialModel.key.in_(
                    [
                        "access_token",
                        "accessToken",
                        "legacy_token",
                        "session_token",
                        "sessionToken",
                    ]
                )
            )
            .where(AccountCredentialModel.value != "")
        )
        with Session(engine) as session:
            accounts = {
                int(account.id or 0): (account, overview)
                for account, overview in session.exec(
                    select(AccountModel, AccountOverviewModel)
                    .join(
                        AccountOverviewModel,
                        AccountOverviewModel.account_id == AccountModel.id,
                        isouter=True,
                    )
                    .where(AccountModel.id.in_(normalized_ids))
                ).all()
            }
            token_account_ids = {
                int(value) for value in session.exec(token_exists).all() if int(value or 0) > 0
            }
            states = _upi_pool_states_for_accounts(session, normalized_ids)

        for account_id in normalized_ids:
            account_row = accounts.get(account_id)
            if account_row is None:
                states[account_id] = {
                    "status": UPI_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": "not_run",
                    "reason": "account_missing",
                    "payment_risk": "none",
                }
                continue
            account, overview = account_row
            if account.platform != "chatgpt":
                states[account_id] = {
                    "status": UPI_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "unsupported_platform",
                    "payment_risk": "none",
                }
                continue
            if account_id not in token_account_ids:
                states[account_id] = {
                    "status": UPI_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "missing_access_token",
                    "payment_risk": "none",
                }
                continue
            if not _is_claimable_upi_overview(overview, "upi"):
                plan = str(getattr(overview, "plan_state", "") or "").strip().lower()
                plan_name = str(getattr(overview, "plan_name", "") or "").strip().lower()
                completed = plan in {"subscribed", "trial", "plus", "team"} or plan_name in {
                    "plus",
                    "team",
                }
                states[account_id] = {
                    "status": UPI_POOL_COMPLETED if completed else UPI_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "account_subscribed" if completed else "account_ineligible",
                    "payment_risk": "none",
                }
        return states

    def get_upi_account_pool_state(self, account_id: int) -> dict:
        normalized = int(account_id or 0)
        return self.get_upi_account_pool_states([normalized]).get(
            normalized,
            {
                "status": UPI_POOL_BLOCKED,
                "selectable": False,
                "workflow_status": "not_run",
                "reason": "account_missing",
                "payment_risk": "none",
            },
        )

    def get_kakao_account_pool_states(self, account_ids: list[int]) -> dict[int, dict]:
        return self._get_kakao_style_account_pool_states("kakao", account_ids)

    def get_gcash_account_pool_states(self, account_ids: list[int]) -> dict[int, dict]:
        return self._get_kakao_style_account_pool_states("gcash", account_ids)

    def _get_kakao_style_account_pool_states(
        self,
        module_key: str,
        account_ids: list[int],
    ) -> dict[int, dict]:
        normalized_module = str(module_key or "").strip().lower()
        if normalized_module not in {"kakao", "gcash"}:
            raise ValueError(f"unsupported Kakao-style pool workbench: {normalized_module}")
        normalized_ids = sorted(
            {int(value) for value in account_ids if int(value or 0) > 0}
        )
        if not normalized_ids:
            return {}
        token_exists = (
            select(AccountCredentialModel.account_id)
            .where(AccountCredentialModel.account_id.in_(normalized_ids))
            .where(AccountCredentialModel.scope == "platform")
            .where(
                AccountCredentialModel.key.in_(
                    [
                        "access_token",
                        "accessToken",
                        "legacy_token",
                        "session_token",
                        "sessionToken",
                    ]
                )
            )
            .where(AccountCredentialModel.value != "")
        )
        with Session(engine) as session:
            accounts = {
                int(account.id or 0): (account, overview)
                for account, overview in session.exec(
                    select(AccountModel, AccountOverviewModel)
                    .join(
                        AccountOverviewModel,
                        AccountOverviewModel.account_id == AccountModel.id,
                        isouter=True,
                    )
                    .where(AccountModel.id.in_(normalized_ids))
                ).all()
            }
            token_account_ids = {
                int(value) for value in session.exec(token_exists).all() if int(value or 0) > 0
            }
            states = _kakao_pool_states_for_accounts(
                session,
                normalized_ids,
                module_key=normalized_module,
            )

        if normalized_module == "gcash":
            _apply_gcash_eligibility_overrides(states, accounts.values())

        for account_id in normalized_ids:
            account_row = accounts.get(account_id)
            if account_row is None:
                states[account_id] = {
                    "status": KAKAO_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": "not_run",
                    "reason": "account_missing",
                    "payment_risk": "none",
                }
                continue
            account, overview = account_row
            if account.platform != "chatgpt":
                states[account_id] = {
                    "status": KAKAO_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "unsupported_platform",
                    "payment_risk": "none",
                }
                continue
            if account_id not in token_account_ids:
                states[account_id] = {
                    "status": KAKAO_POOL_BLOCKED,
                    "selectable": False,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "missing_access_token",
                    "payment_risk": "none",
                }
                continue
            if not _is_claimable_upi_overview(overview, normalized_module):
                plan = str(getattr(overview, "plan_state", "") or "").strip().lower()
                plan_name = str(getattr(overview, "plan_name", "") or "").strip().lower()
                completed = plan in {"subscribed", "trial", "plus", "team"} or plan_name in {
                    "plus",
                    "team",
                }
                # An invalid subscription probe excludes the account from
                # automatic inventory, but must not erase the separate
                # history-selection decision. Explicit selections remain safe
                # when there is no successful or unresolved payment evidence.
                manual_selectable = not completed and bool(
                    states.get(account_id, {}).get("selectable")
                )
                states[account_id] = {
                    "status": KAKAO_POOL_COMPLETED if completed else KAKAO_POOL_BLOCKED,
                    "selectable": manual_selectable,
                    "workflow_status": states.get(account_id, {}).get("workflow_status", "not_run"),
                    "reason": "account_subscribed" if completed else "account_ineligible",
                    "payment_risk": "none",
                }
        return states

    def get_kakao_account_pool_state(self, account_id: int) -> dict:
        normalized = int(account_id or 0)
        return self.get_kakao_account_pool_states([normalized]).get(
            normalized,
            {
                "status": KAKAO_POOL_BLOCKED,
                "selectable": False,
                "workflow_status": "not_run",
                "reason": "account_missing",
                "payment_risk": "none",
            },
        )

    def get_gcash_account_pool_state(self, account_id: int) -> dict:
        normalized = int(account_id or 0)
        return self.get_gcash_account_pool_states([normalized]).get(
            normalized,
            {
                "status": KAKAO_POOL_BLOCKED,
                "selectable": False,
                "workflow_status": "not_run",
                "reason": "account_missing",
                "payment_risk": "none",
            },
        )

    def get_upi_banned_account_ids(self) -> set[int]:
        with Session(engine) as session:
            items = session.exec(
                select(WorkbenchRunItemModel)
                .join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                )
                .where(WorkbenchRunModel.module_key == "upi")
                .where(WorkbenchRunItemModel.account_id.is_not(None))
            ).all()
        return {
            int(item.account_id or 0)
            for item in items
            if int(item.account_id or 0) > 0
            and is_upi_unauthorized_failure(
                error_code=item.error_code,
                error_message=item.error_message,
                result=item.get_result(),
            )
        }

    def list_upi_banned_accounts(self, *, limit: int = 200) -> list[dict]:
        safe_limit = max(1, min(int(limit or 200), 1000))
        with Session(engine) as session:
            rows = session.exec(
                select(WorkbenchRunItemModel, AccountModel)
                .join(AccountModel, WorkbenchRunItemModel.account_id == AccountModel.id)
                .join(
                    WorkbenchRunModel,
                    WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
                )
                .where(WorkbenchRunModel.module_key == "upi")
                .order_by(WorkbenchRunItemModel.updated_at.desc(), WorkbenchRunItemModel.id.desc())
            ).all()
        banned: list[dict] = []
        seen: set[int] = set()
        for item, account in rows:
            account_id = int(account.id or 0)
            if account_id <= 0 or account_id in seen:
                continue
            if not is_upi_unauthorized_failure(
                error_code=item.error_code,
                error_message=item.error_message,
                result=item.get_result(),
            ):
                continue
            seen.add(account_id)
            banned.append(
                {
                    "account_id": account_id,
                    "email": account.email,
                    "run_id": item.run_id,
                    "run_item_id": item.id,
                    "reason": "HTTP 401 / unauthorized",
                    "banned_at": item.finished_at or item.updated_at,
                }
            )
            if len(banned) >= safe_limit:
                break
        return banned

    def is_upi_account_banned(self, account_id: int) -> bool:
        normalized = int(account_id or 0)
        return normalized > 0 and normalized in self.get_upi_banned_account_ids()

    def is_workbench_account_failed(self, module_key: str, account_id: int) -> bool:
        normalized_module = str(module_key or "").strip().lower()
        normalized_account_id = int(account_id or 0)
        if normalized_module not in {"upi", "kakao", "gcash"} or normalized_account_id <= 0:
            return False
        with Session(engine) as session:
            overview = session.get(AccountOverviewModel, normalized_account_id)
            if overview is None:
                return False
        failure = _link_workbench_failure(overview, normalized_module)
        return failure.get("failed") is True

    def get_workbench_inventory_summary(
        self,
        module_key: str,
        *,
        scan_limit: int = 200,
    ) -> dict:
        """Summarize a module's newest bounded account inventory window."""

        normalized_module = str(module_key or "").strip().lower()
        if normalized_module not in {"upi", "kakao", "gcash"}:
            raise ValueError(f"unsupported inventory workbench: {normalized_module}")

        normalized_scan_limit = max(1, min(int(scan_limit or 200), 1_000_000))

        token_exists = (
            select(AccountCredentialModel.id)
            .where(AccountCredentialModel.account_id == AccountModel.id)
            .where(AccountCredentialModel.scope == "platform")
            .where(
                AccountCredentialModel.key.in_(
                    [
                        "access_token",
                        "accessToken",
                        "legacy_token",
                        "session_token",
                        "sessionToken",
                    ]
                )
            )
            .where(AccountCredentialModel.value != "")
            .exists()
        )
        lifecycle = func.lower(
            func.trim(func.coalesce(AccountOverviewModel.lifecycle_status, ""))
        )
        validity = func.lower(
            func.trim(func.coalesce(AccountOverviewModel.validity_status, ""))
        )
        plan_state = func.lower(
            func.trim(func.coalesce(AccountOverviewModel.plan_state, ""))
        )
        plan_name = func.lower(
            func.trim(func.coalesce(AccountOverviewModel.plan_name, ""))
        )
        structured_claimable = and_(
            ~lifecycle.in_(["invalid", "expired", "subscribed", "trial"]),
            ~plan_state.in_(["expired", "subscribed", "trial", "plus", "team"]),
            ~plan_name.in_(["plus", "team"]),
            or_(validity != "invalid", plan_state == "free"),
        )
        module_attempt_exists = (
            select(WorkbenchRunItemModel.id)
            .join(
                WorkbenchRunModel,
                WorkbenchRunItemModel.run_id == WorkbenchRunModel.id,
            )
            .where(WorkbenchRunModel.module_key == normalized_module)
            .where(WorkbenchRunItemModel.account_id == AccountModel.id)
            .exists()
        )
        with Session(engine) as session:
            base_query = (
                select(AccountModel, AccountOverviewModel)
                .join(
                    AccountOverviewModel,
                    AccountOverviewModel.account_id == AccountModel.id,
                    isouter=True,
                )
                .where(AccountModel.platform == "chatgpt")
                .where(token_exists)
            )
            window_rows = session.exec(
                base_query.order_by(
                    AccountModel.created_at.desc(),
                    AccountModel.id.desc(),
                ).limit(normalized_scan_limit)
            ).all()

            structured_claimable_total = int(
                session.exec(
                    select(func.count(AccountModel.id))
                    .join(
                        AccountOverviewModel,
                        AccountOverviewModel.account_id == AccountModel.id,
                        isouter=True,
                    )
                    .where(AccountModel.platform == "chatgpt")
                    .where(token_exists)
                    .where(structured_claimable)
                ).one()
                or 0
            )
            invalid_free_overviews = session.exec(
                select(AccountOverviewModel)
                .join(AccountModel, AccountOverviewModel.account_id == AccountModel.id)
                .where(AccountModel.platform == "chatgpt")
                .where(token_exists)
                .where(structured_claimable)
                .where(validity == "invalid")
            ).all()
            hard_blocked_invalid_total = sum(
                1
                for overview in invalid_free_overviews
                if not _is_claimable_upi_overview(overview, normalized_module)
            )

            # Never-run candidates have the default AVAILABLE pool state. Keep
            # their global total in SQL and deserialize workbench history only
            # for accounts that actually have module attempts.
            attempted_rows = session.exec(
                base_query.where(structured_claimable).where(module_attempt_exists)
            ).all()
            attempted_eligible_ids = [
                int(account.id or 0)
                for account, overview in attempted_rows
                if int(account.id or 0) > 0
                and _is_claimable_upi_overview(overview, normalized_module)
            ]
            attempted_pool_states = (
                _upi_pool_states_for_accounts(
                    session,
                    attempted_eligible_ids,
                )
                if normalized_module == "upi"
                else _kakao_pool_states_for_accounts(
                    session,
                    attempted_eligible_ids,
                    module_key=normalized_module,
                )
            )
        available_status = UPI_POOL_AVAILABLE if normalized_module == "upi" else KAKAO_POOL_AVAILABLE
        completed_status = UPI_POOL_COMPLETED if normalized_module == "upi" else KAKAO_POOL_COMPLETED
        blocked_status = UPI_POOL_BLOCKED if normalized_module == "upi" else KAKAO_POOL_BLOCKED
        pool_states = {
            int(account.id or 0): dict(
                attempted_pool_states.get(
                    int(account.id or 0),
                    {
                        "status": available_status,
                        "selectable": True,
                        "workflow_status": "not_run",
                        "reason": "not_run",
                        "payment_risk": "none",
                    },
                )
            )
            for account, _overview in window_rows
            if int(account.id or 0) > 0
        }
        if normalized_module == "gcash":
            _apply_gcash_eligibility_overrides(pool_states, window_rows)
        for account, overview in window_rows:
            if _is_claimable_upi_overview(overview, normalized_module):
                continue
            account_id = int(account.id or 0)
            plan = str(getattr(overview, "plan_state", "") or "").strip().lower()
            plan_name = str(getattr(overview, "plan_name", "") or "").strip().lower()
            completed = plan in {"subscribed", "trial", "plus", "team"} or plan_name in {
                "plus",
                "team",
            }
            pool_states[account_id] = {
                "status": completed_status if completed else blocked_status,
                "selectable": False,
                "workflow_status": pool_states.get(account_id, {}).get(
                    "workflow_status", "not_run"
                ),
                "reason": "account_subscribed" if completed else "account_ineligible",
                "payment_risk": "none",
            }
        eligible_rows = [
            (account, overview)
            for account, overview in window_rows
            if _is_claimable_upi_overview(overview, normalized_module)
            and pool_states.get(int(account.id or 0), {}).get("status") == available_status
        ]
        unavailable_attempted_total = sum(
            1
            for state in attempted_pool_states.values()
            if state.get("status") != available_status
        )
        unused_total = max(
            0,
            structured_claimable_total
            - hard_blocked_invalid_total
            - unavailable_attempted_total,
        )
        unused_free = sum(
            1
            for _account, overview in eligible_rows
            if str(getattr(overview, "plan_state", "") or "unknown").lower() == "free"
        )
        invalid_in_window = sum(
            1
            for _account, overview in window_rows
            if overview is not None
            and not _is_claimable_upi_overview(overview, normalized_module)
            and (
                str(overview.validity_status or "").strip().lower() == "invalid"
                or str(overview.lifecycle_status or "").strip().lower()
                in {"invalid", "expired"}
                or str(overview.plan_state or "").strip().lower() == "expired"
            )
        )
        subscribed_in_window = sum(
            1
            for _account, overview in window_rows
            if overview is not None
            and (
                str(overview.lifecycle_status or "").strip().lower()
                in {"subscribed", "trial"}
                or str(overview.plan_state or "").strip().lower()
                in {"subscribed", "trial", "plus", "team"}
                or str(overview.plan_name or "").strip().lower() in {"plus", "team"}
            )
        )
        invalid_free_in_window = sum(
            1
            for _account, overview in window_rows
            if overview is not None
            and not _is_claimable_upi_overview(overview, normalized_module)
            and str(overview.validity_status or "").strip().lower() == "invalid"
            and str(overview.plan_state or "").strip().lower() == "free"
        )
        failed_in_window = sum(
            1
            for _account, overview in window_rows
            if _link_workbench_failure(overview, normalized_module).get("failed") is True
        )
        gcash_ineligible_in_window = (
            sum(
                1
                for account, _overview in window_rows
                if pool_states.get(int(account.id or 0), {}).get("reason")
                == "gcash_ineligible"
            )
            if normalized_module == "gcash"
            else 0
        )
        newest = window_rows[0][0] if window_rows else None
        oldest = window_rows[-1][0] if window_rows else None
        pool_status_counts: dict[str, int] = {}
        for account, _overview in window_rows:
            status = str(
                pool_states.get(int(account.id or 0), {}).get("status")
                or available_status
            )
            pool_status_counts[status] = pool_status_counts.get(status, 0) + 1
        banned_items = self.list_upi_banned_accounts(limit=200) if normalized_module == "upi" else []
        banned_total = sum(
            1
            for state in attempted_pool_states.values()
            if state.get("reason") == "account_banned_401"
        )
        return {
            "unused_total": unused_total,
            "scan_limit": normalized_scan_limit,
            "scanned_total": len(window_rows),
            "eligible_in_window": len(eligible_rows),
            "skipped_in_window": len(window_rows) - len(eligible_rows),
            "invalid_in_window": invalid_in_window,
            "subscribed_in_window": subscribed_in_window,
            "invalid_free_in_window": invalid_free_in_window,
            "failed_in_window": failed_in_window,
            "gcash_ineligible_in_window": gcash_ineligible_in_window,
            "pool_status_counts": pool_status_counts,
            "unused_free": unused_free,
            "unused_unknown": len(eligible_rows) - unused_free,
            "banned_total": banned_total,
            "banned_items": banned_items,
            "newest_account_id": int(newest.id or 0) if newest else 0,
            "newest_registered_at": newest.created_at if newest else None,
            "oldest_scanned_account_id": int(oldest.id or 0) if oldest else 0,
            "oldest_scanned_registered_at": oldest.created_at if oldest else None,
            "selection_order": "created_at_desc",
        }

    def get_upi_inventory_summary(self, *, scan_limit: int = 200) -> dict:
        return self.get_workbench_inventory_summary("upi", scan_limit=scan_limit)

    def save_link(
        self,
        *,
        module_key: str,
        run_id: str,
        run_item_id: int,
        account_id: int | None,
        url: str,
        details: dict,
    ) -> dict:
        fingerprint = hashlib.sha256(url.encode("utf-8")).hexdigest()
        link_type = str(module_key or "link").strip().lower() or "link"
        with Session(engine) as session:
            existing = session.exec(
                select(ExtractedLinkModel)
                .where(ExtractedLinkModel.run_item_id == run_item_id)
                .where(ExtractedLinkModel.link_type == link_type)
                .where(ExtractedLinkModel.url_fingerprint == fingerprint)
            ).first()
            item = existing or ExtractedLinkModel(
                module_key=module_key,
                run_id=run_id,
                run_item_id=run_item_id,
                account_id=account_id,
                link_type=link_type,
                url=url,
                url_fingerprint=fingerprint,
            )
            item.set_details(details)
            item.updated_at = _utcnow()
            session.add(item)
            session.commit()
            session.refresh(item)
            return {
                "id": item.id,
                "link_type": item.link_type,
                "url": item.url,
                "status": item.status,
                "details": item.get_details(),
            }
