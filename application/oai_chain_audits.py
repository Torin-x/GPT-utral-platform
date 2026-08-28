from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, select

from core.account_graph import patch_account_graph
from core.db import AccountCredentialModel, AccountModel, AccountOverviewModel, TaskModel, engine
from core.platform_accounts import resolve_primary_token
from core.task_limits import MAX_OAI_CHAIN_AUDIT_CONCURRENCY
from infrastructure.config_repository import ConfigRepository
from services.oai_chain_audit import audit_account, token_fingerprint


TASK_TYPE_OAI_CHAIN_AUDIT = "oai_chain_audit"
ACTIVE_STATUSES = {"pending", "claimed", "running", "cancel_requested"}
OAI_CHAIN_RESULT_STATUSES = {"oaics", "cs", "error"}


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ids(values: list[int] | None) -> list[int]:
    result: list[int] = []
    seen: set[int] = set()
    for raw in values or []:
        try:
            account_id = int(raw or 0)
        except (TypeError, ValueError):
            continue
        if account_id > 0 and account_id not in seen:
            seen.add(account_id)
            result.append(account_id)
    return result


def _task_account_ids(task: TaskModel) -> list[int]:
    payload = task.get_payload()
    return _ids(payload.get("ids") or ([payload.get("account_id")] if payload.get("account_id") else []))


class OaiChainAuditsService:
    def __init__(self, *, config_repository: ConfigRepository | None = None):
        self.config_repository = config_repository or ConfigRepository()

    @staticmethod
    def _account_snapshot(account_ids: list[int]) -> dict[int, tuple[AccountModel, str, dict[str, Any]]]:
        if not account_ids:
            return {}
        with Session(engine) as session:
            models = session.exec(select(AccountModel).where(AccountModel.id.in_(account_ids))).all()
            overviews = {
                int(item.account_id): item
                for item in session.exec(
                    select(AccountOverviewModel).where(AccountOverviewModel.account_id.in_(account_ids))
                ).all()
            }
            credentials = session.exec(
                select(AccountCredentialModel)
                .where(AccountCredentialModel.account_id.in_(account_ids))
                .where(AccountCredentialModel.scope == "platform")
            ).all()
            by_id: dict[int, list[dict[str, Any]]] = {}
            for item in credentials:
                by_id.setdefault(int(item.account_id), []).append(
                    {
                        "scope": item.scope,
                        "key": item.key,
                        "value": item.value,
                        "credential_type": item.credential_type,
                        "is_primary": item.is_primary,
                    }
                )
            output: dict[int, tuple[AccountModel, str, dict[str, Any]]] = {}
            for model in models:
                account_id = int(model.id or 0)
                graph = {
                    "credentials": by_id.get(account_id, []),
                    "overview": overviews.get(account_id).get_summary() if overviews.get(account_id) else {},
                }
                output[account_id] = (model, resolve_primary_token(model, graph), graph["overview"])
            return output

    def _eligible_ids(
        self,
        account_ids: list[int],
        *,
        require_free: bool,
        allow_unknown_plan: bool,
    ) -> tuple[list[int], dict[int, str]]:
        snapshots = self._account_snapshot(account_ids)
        eligible: list[int] = []
        reasons: dict[int, str] = {}
        for account_id in account_ids:
            snapshot = snapshots.get(account_id)
            if not snapshot:
                reasons[account_id] = "missing"
                continue
            model, token, overview = snapshot
            if str(model.platform or "").strip().lower() != "chatgpt":
                reasons[account_id] = "platform"
                continue
            plan = str(
                overview.get("plan_state")
                or overview.get("plan")
                or overview.get("plan_name")
                or ""
            ).strip().lower()
            free_plans = {"free", "basic"}
            unknown_plans = {"", "unknown"}
            if require_free and plan not in free_plans and not (
                allow_unknown_plan and plan in unknown_plans
            ):
                reasons[account_id] = "not_free"
                continue
            if not token:
                reasons[account_id] = "missing_token"
                continue
            eligible.append(account_id)
        return eligible, reasons

    def queue(
        self,
        account_ids: list[int],
        *,
        force: bool = False,
        billing_country: str = "DE",
        require_free: bool = False,
        allow_unknown_plan: bool = False,
    ) -> dict[str, Any]:
        normalized_ids = _ids(account_ids)
        eligible_ids, skip_reasons = self._eligible_ids(
            normalized_ids,
            require_free=require_free,
            allow_unknown_plan=allow_unknown_plan,
        )
        if not eligible_ids:
            return {
                "task": None,
                "queued_ids": [],
                "skipped_ids": normalized_ids,
                "skip_reasons": {str(key): value for key, value in skip_reasons.items()},
                "reused": False,
            }

        snapshots = self._account_snapshot(eligible_ids)
        fingerprints = {account_id: token_fingerprint(item[1]) for account_id, item in snapshots.items()}
        active_by_account: dict[int, TaskModel] = {}
        with Session(engine) as session:
            active = session.exec(
                select(TaskModel)
                .where(TaskModel.type == TASK_TYPE_OAI_CHAIN_AUDIT)
                .where(TaskModel.status.in_(list(ACTIVE_STATUSES)))
                .order_by(TaskModel.created_at)
            ).all()
            for task in active:
                for account_id in _task_account_ids(task):
                    active_by_account[account_id] = task

            current_by_id: dict[int, dict[str, Any]] = {}
            for account_id in eligible_ids:
                overview = session.get(AccountOverviewModel, account_id)
                current_by_id[account_id] = overview.get_summary() if overview else {}

        queued_ids: list[int] = []
        skipped_ids: list[int] = []
        reused_task: TaskModel | None = None
        for account_id in eligible_ids:
            if account_id in active_by_account:
                skipped_ids.append(account_id)
                reused_task = reused_task or active_by_account[account_id]
                skip_reasons[account_id] = "active"
                continue
            existing = current_by_id.get(account_id, {}).get("oai_chain_audit")
            current_audit = sanitize_oai_chain_audit(
                existing if isinstance(existing, dict) else {},
                access_token=snapshots[account_id][1],
                account_validity_status=str(
                    snapshots[account_id][2].get("validity_status") or "unknown"
                ),
            )
            if not force and current_audit.get("status") in {"oaics", "cs"}:
                skipped_ids.append(account_id)
                skip_reasons[account_id] = "current"
                continue
            queued_ids.append(account_id)

        if not queued_ids and reused_task:
            from application.tasks import serialize_task

            response = serialize_task(reused_task)
            response["reused"] = True
            return {
                "task": response,
                "queued_ids": [],
                "skipped_ids": skipped_ids,
                "skip_reasons": {str(key): value for key, value in skip_reasons.items()},
                "reused": True,
            }
        if not queued_ids:
            return {
                "task": None,
                "queued_ids": [],
                "skipped_ids": skipped_ids,
                "skip_reasons": {str(key): value for key, value in skip_reasons.items()},
                "reused": False,
            }

        from application.tasks import create_oai_chain_audit_task

        task = create_oai_chain_audit_task(
            queued_ids,
            billing_country=billing_country,
        )
        task_id = str(task.get("task_id") or task.get("id") or "")
        with Session(engine) as session:
            for account_id in queued_ids:
                current = session.get(AccountModel, account_id)
                if not current:
                    continue
                queued = {
                    "status": "unverified",
                    "checkout_kind": "",
                    "payment_methods": [],
                    "access_token_fingerprint": fingerprints[account_id],
                    "error_code": "",
                    "error": "",
                    "task_status": "queued",
                    "task_id": task_id,
                }
                patch_account_graph(
                    session,
                    current,
                    summary_updates={"oai_chain_audit": queued},
                )
            session.commit()
        return {
            "task": task,
            "queued_ids": queued_ids,
            "skipped_ids": skipped_ids,
            "skip_reasons": {str(key): value for key, value in skip_reasons.items()},
            "reused": False,
        }

    def execute(self, payload: dict[str, Any], logger: Any) -> None:
        account_ids = _ids(payload.get("ids") or [])
        proxy = self.config_repository.get_global_local_proxy_url()
        billing_country = str(payload.get("billing_country") or "DE").strip().upper() or "DE"
        try:
            concurrency = max(
                1,
                min(
                    int(payload.get("concurrency") or MAX_OAI_CHAIN_AUDIT_CONCURRENCY),
                    MAX_OAI_CHAIN_AUDIT_CONCURRENCY,
                ),
            )
        except (TypeError, ValueError):
            concurrency = MAX_OAI_CHAIN_AUDIT_CONCURRENCY
        snapshots = self._account_snapshot(account_ids)
        logger.set_progress(0, len(account_ids))
        results: list[dict[str, Any] | None] = [None] * len(account_ids)

        def audit_one(index: int, account_id: int) -> tuple[int, dict[str, Any], dict[str, Any] | None]:
            snapshot = snapshots.get(account_id)
            if not snapshot:
                return index, {
                    "account_id": account_id,
                    "status": "error",
                    "error_code": "missing_account",
                }, None

            model, token, _overview = snapshot
            logger.set_subtask(f"account_{account_id}", model.email)
            try:
                if logger.is_cancel_requested():
                    cancelled_audit = sanitize_oai_chain_audit({
                        "status": "unverified",
                        "access_token_fingerprint": token_fingerprint(token),
                        "error_code": "cancelled",
                        "error": "audit cancelled",
                        "checked_at": _utcnow_iso(),
                    }, task_status="cancelled")
                    return index, {
                        "account_id": account_id,
                        **cancelled_audit,
                        "status": "cancelled",
                    }, cancelled_audit
                logger.set_current_email(model.email)
                if not token:
                    missing_token_audit = sanitize_oai_chain_audit({
                        "status": "error",
                        "error_code": "missing_token",
                        "error": "missing access token",
                        "checked_at": _utcnow_iso(),
                    }, task_status="succeeded")
                    return index, {
                        "account_id": account_id,
                        **missing_token_audit,
                    }, missing_token_audit

                audit = audit_account(
                    token,
                    proxy=proxy,
                    billing_country=billing_country,
                )
                sanitized = sanitize_oai_chain_audit(audit, task_status="succeeded")
                return index, {"account_id": account_id, **sanitized}, sanitized
            except Exception as exc:
                failed_audit = sanitize_oai_chain_audit({
                    "status": "error",
                    "access_token_fingerprint": token_fingerprint(token),
                    "error_code": "request_failed",
                    "error": f"{type(exc).__name__}: audit execution failed",
                    "checked_at": _utcnow_iso(),
                }, task_status="succeeded")
                return index, {
                    "account_id": account_id,
                    **failed_audit,
                }, failed_audit
            finally:
                logger.clear_current_email()
                logger.clear_subtask()

        cancelled = False
        with ThreadPoolExecutor(
            max_workers=min(concurrency, max(1, len(account_ids))),
            thread_name_prefix="oai-chain-audit",
        ) as pool:
            futures = {
                pool.submit(audit_one, index, account_id): (index, account_id)
                for index, account_id in enumerate(account_ids)
            }
            for completed, future in enumerate(as_completed(futures), start=1):
                index, account_id = futures[future]
                try:
                    result_index, item, sanitized = future.result()
                except Exception as exc:
                    result_index = index
                    sanitized = None
                    item = {
                        "account_id": account_id,
                        "status": "error",
                        "error_code": "request_failed",
                        "error": f"{type(exc).__name__}: audit worker failed",
                    }

                if sanitized is not None:
                    with Session(engine) as session:
                        current = session.get(AccountModel, account_id)
                        if current:
                            patch_account_graph(
                                session,
                                current,
                                summary_updates={"oai_chain_audit": sanitized},
                            )
                            session.commit()

                results[result_index] = item
                status = str(item.get("status") or "error")
                if status in {"oaics", "cs"}:
                    logger.record_success()
                elif status == "cancelled":
                    cancelled = True
                else:
                    logger.record_error(str(item.get("error_code") or "audit_failed"))
                logger.set_progress(completed, len(account_ids))
                logger.log(
                    f"OAI 链检测完成: account {account_id} ({status})",
                    level="success" if status in {"oaics", "cs"} else "error",
                )

        final_results = [item for item in results if item is not None]
        logger.set_result_data({"items": final_results, "total": len(final_results)})
        if cancelled or logger.is_cancel_requested():
            logger.finish("cancelled", error="audit task cancelled")
            return
        logger.finish("succeeded")


def sanitize_oai_chain_audit(
    result: dict[str, Any] | None,
    *,
    task_status: str = "",
    access_token: str = "",
    account_validity_status: str = "",
) -> dict[str, Any]:
    allowed = {
        "status", "checkout_kind", "payment_methods", "trial_state", "trial_eligible",
        "trial_offers", "trial_http", "checkout_http", "access_token_fingerprint",
        "error_code", "error", "checked_at",
    }
    source = result if isinstance(result, dict) else {}
    output = {key: source.get(key) for key in allowed if key in source}
    normalized_status = str(output.get("status") or "").strip().lower()
    # Older audits called a ``cs_`` checkout a Stripe chain. Preserve those
    # completed results while exposing the actual link format everywhere.
    if normalized_status == "stripe":
        normalized_status = "cs"
    normalized_kind = str(output.get("checkout_kind") or "").strip().lower()
    if normalized_kind == "stripe":
        normalized_kind = "cs"
        output["checkout_kind"] = "cs"
    effective_task_status = str(task_status or source.get("task_status") or "").strip().lower()
    try:
        checkout_http = int(output.get("checkout_http") or 0)
    except (TypeError, ValueError):
        checkout_http = 0
    fingerprint = str(output.get("access_token_fingerprint") or "").strip()
    checked_at = str(output.get("checked_at") or "").strip()
    expected_fingerprint = token_fingerprint(access_token) if access_token else ""
    token_matches = not expected_fingerprint or fingerprint == expected_fingerprint
    account_is_current = str(account_validity_status or "").strip().lower() != "invalid"
    verified_link = (
        normalized_status in {"oaics", "cs"}
        and normalized_kind == normalized_status
        and 200 <= checkout_http < 300
        and bool(fingerprint and checked_at)
        and effective_task_status == "succeeded"
        and token_matches
        and account_is_current
    )
    completed_error = (
        normalized_status == "error"
        and bool(checked_at)
        and effective_task_status in {"succeeded", "failed"}
        and token_matches
    )
    output["status"] = normalized_status if verified_link or completed_error else "unverified"
    output["payment_methods"] = [str(item).strip().lower() for item in output.get("payment_methods") or [] if str(item).strip()]
    output["trial_offers"] = [str(item).strip() for item in output.get("trial_offers") or [] if str(item).strip()]
    output["error_code"] = str(output.get("error_code") or "")[:120]
    output["error"] = str(output.get("error") or "")[:500]
    if task_status:
        output["task_status"] = effective_task_status
    elif str(source.get("task_status") or "") in {
        "queued", "claimed", "running", "succeeded", "failed", "cancelled", "interrupted"
    }:
        output["task_status"] = str(source["task_status"])
    if str(source.get("task_id") or ""):
        output["task_id"] = str(source["task_id"])[:80]
    return output


def schedule_registered_account_audit(account_id: int) -> dict[str, Any]:
    """Queue a non-blocking audit after ChatGPT registration.

    Newly registered accounts may not have a persisted plan yet, so unknown is
    accepted here. The token fingerprint and active-task checks keep this
    idempotent when subscription verification schedules the same account later.
    """

    result = OaiChainAuditsService().queue(
        [int(account_id or 0)],
        require_free=True,
        allow_unknown_plan=True,
    )
    if result.get("task"):
        from services.task_runtime import task_runtime

        task_runtime.wake_up()
    return result


def schedule_registered_account_audit_by_email(email: str) -> dict[str, Any]:
    normalized_email = str(email or "").strip()
    if not normalized_email:
        return {
            "task": None,
            "queued_ids": [],
            "skipped_ids": [],
            "skip_reasons": {},
            "reused": False,
        }
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "chatgpt")
            .where(AccountModel.email == normalized_email)
        ).first()
        account_id = int(model.id or 0) if model else 0
    return schedule_registered_account_audit(account_id)


def schedule_verified_free_account_audit(account_id: int) -> dict[str, Any]:
    result = OaiChainAuditsService().queue(
        [int(account_id or 0)],
        require_free=True,
        allow_unknown_plan=False,
    )
    if result.get("task"):
        from services.task_runtime import task_runtime

        task_runtime.wake_up()
    return result
