from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from collections.abc import Iterator
from typing import Any

from sqlmodel import Session, select

from application.tasks import create_account_check_all_task, create_account_check_task
from application.workbenches import WorkbenchesService
from core.account_graph import patch_account_graph
from core.db import AccountModel, engine
from infrastructure.accounts_repository import AccountsRepository
from services.task_runtime import task_runtime


class AccountChecksService:
    def __init__(self, repository: AccountsRepository | None = None):
        self.repository = repository or AccountsRepository()

    def check_all_async(self, platform: str = "") -> dict:
        task = create_account_check_all_task(platform or "")
        task_runtime.wake_up()
        return task

    def check_one_async(self, account_id: int) -> dict | None:
        if not self.repository.get(account_id):
            return None
        task = create_account_check_task(account_id)
        task_runtime.wake_up()
        return task

    def refresh_plan_sync(
        self,
        platform: str = "",
        *,
        account_ids: list[int] | None = None,
        max_workers: int = 10,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Refresh all requested subscriptions with the authoritative verifier."""
        del timeout_seconds  # Per-route bridge timeouts are authoritative.
        final_result: dict[str, Any] | None = None
        for event in self.refresh_plan_events(
            platform,
            account_ids=account_ids,
            max_workers=max_workers,
        ):
            if event.get("type") == "completed":
                final_result = event.get("result")
        return final_result or self._empty_refresh_result()

    def refresh_plan_events(
        self,
        platform: str = "",
        *,
        account_ids: list[int] | None = None,
        max_workers: int = 10,
    ) -> Iterator[dict[str, Any]]:
        """Yield one start/progress/completion event for a bulk refresh.

        The generator owns the worker pool so a streaming HTTP response can
        forward each completed account without creating a second refresh job.
        """
        with Session(engine) as session:
            query = select(AccountModel)
            if platform:
                query = query.where(AccountModel.platform == platform)
            if account_ids is not None:
                wanted = {int(value) for value in account_ids if int(value or 0) > 0}
                if wanted:
                    query = query.where(AccountModel.id.in_(wanted))  # type: ignore[attr-defined]
                    query = query.order_by(AccountModel.id.desc())
                    resolved_ids = [int(model.id or 0) for model in session.exec(query).all() if model.id]
                else:
                    resolved_ids = []
            else:
                query = query.order_by(AccountModel.id.desc())
                resolved_ids = [int(model.id or 0) for model in session.exec(query).all() if model.id]

        if not resolved_ids:
            yield {"type": "started", "total": 0, "max_workers": 1}
            yield {"type": "completed", "result": self._empty_refresh_result()}
            return

        def refresh_one(account_id: int) -> dict[str, Any]:
            try:
                payload = WorkbenchesService().verify_account_subscription(account_id)
                return {
                    "account_id": account_id,
                    "email": payload.get("email", ""),
                    "ok": True,
                    "plan": payload.get("plan", "unknown"),
                    "checked_at": payload.get("checked_at"),
                    "source": payload.get("source", ""),
                    "route": payload.get("route", ""),
                    "attempt_count": int(payload.get("attempt_count") or 1),
                    "proxy_source": payload.get("proxy_source", ""),
                }
            except Exception as exc:
                error_code = str(
                    getattr(exc, "error_code", "") or "subscription_verify_failed"
                )
                if error_code == "unauthorized":
                    self._mark_account_unauthorized(account_id, str(exc))
                return {
                    "account_id": account_id,
                    "ok": False,
                    "error_code": error_code,
                    "error": str(exc)[:1000],
                    "attempt_count": int(getattr(exc, "attempts", 0) or 0),
                }

        worker_count = max(1, min(int(max_workers or 10), 10))
        results: list[dict[str, Any]] = []
        completed = 0
        success = 0
        failed = 0
        unauthorized = 0
        timed_out = 0
        yield {"type": "started", "total": len(resolved_ids), "max_workers": worker_count}
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {pool.submit(refresh_one, account_id): account_id for account_id in resolved_ids}
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as exc:
                    results.append(
                        {
                            "account_id": futures[future],
                            "ok": False,
                            "error_code": "subscription_verify_failed",
                            "error": str(exc)[:1000],
                            "attempt_count": 0,
                        }
                    )
                item = results[-1]
                completed += 1
                if item.get("ok"):
                    success += 1
                else:
                    failed += 1
                if item.get("error_code") == "unauthorized":
                    unauthorized += 1
                if item.get("error_code") == "timeout":
                    timed_out += 1
                yield {
                    "type": "progress",
                    "completed": completed,
                    "total": len(resolved_ids),
                    "success": success,
                    "failed": failed,
                    "unauthorized": unauthorized,
                    "timed_out": timed_out,
                    "item": item,
                }

        position = {account_id: index for index, account_id in enumerate(resolved_ids)}
        results.sort(
            key=lambda item: position.get(int(item.get("account_id") or 0), len(position))
        )
        updated = sum(bool(item.get("ok")) for item in results)
        failed = len(results) - updated
        unauthorized = sum(item.get("error_code") == "unauthorized" for item in results)
        timed_out = sum(item.get("error_code") == "timeout" for item in results)
        plans = {
            plan: sum(bool(item.get("ok")) and item.get("plan") == plan for item in results)
            for plan in ("free", "plus", "team")
        }
        yield {
            "type": "completed",
            "result": {
                "total": len(results),
                "updated": updated,
                "success": updated,
                "failed": failed,
                "unauthorized": unauthorized,
                "timed_out": timed_out,
                "plans": plans,
                "max_workers": worker_count,
                "items": results,
            },
        }

    @staticmethod
    def _empty_refresh_result() -> dict[str, Any]:
        return {
            "total": 0,
            "updated": 0,
            "success": 0,
            "failed": 0,
            "unauthorized": 0,
            "timed_out": 0,
            "plans": {"free": 0, "plus": 0, "team": 0},
            "max_workers": 10,
            "items": [],
        }

    @staticmethod
    def _mark_account_unauthorized(account_id: int, error: str) -> None:
        checked_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with Session(engine) as session:
            model = session.get(AccountModel, int(account_id or 0))
            if not model:
                return
            patch_account_graph(
                session,
                model,
                summary_updates={
                    "valid": False,
                    "checked_at": checked_at,
                    "subscription_check": {
                        "status": "failed",
                        "error_code": "unauthorized",
                        "error": str(error or "")[:1000],
                        "checked_at": checked_at,
                    },
                },
            )
            session.commit()
