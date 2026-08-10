from __future__ import annotations

import asyncio
from dataclasses import dataclass
from uuid import uuid4

from extensions.gopay_link_extractor.extractor import Extractor
from extensions.gopay_link_extractor.models import (
    ExtractionRequest,
    ExtractionResult,
    ProgressEvent,
    TaskSnapshot,
)
from extensions.gopay_link_extractor.provider import LocalFixtureProvider


TERMINAL_STATUSES = {"succeeded", "failed", "cancelled"}


@dataclass(slots=True)
class _TaskRecord:
    snapshot: TaskSnapshot
    cancel: asyncio.Event
    worker: asyncio.Task[None] | None = None


class GoPayLinkExtractionService:
    """Runs link extraction tasks without persisting raw credentials."""

    def __init__(
        self,
        extractor: Extractor | None = None,
        *,
        max_retained_tasks: int = 200,
    ) -> None:
        self.extractor = extractor or Extractor(LocalFixtureProvider(), max_retries=20)
        self.max_retained_tasks = max(1, max_retained_tasks)
        self._tasks: dict[str, _TaskRecord] = {}

    def create_task(self, request: ExtractionRequest) -> TaskSnapshot:
        self._prune_terminal_tasks()
        task_id = uuid4().hex
        record = _TaskRecord(
            snapshot=TaskSnapshot(id=task_id, status="queued"),
            cancel=asyncio.Event(),
        )
        self._tasks[task_id] = record
        record.worker = asyncio.create_task(self._run_task(record, request))
        return record.snapshot.model_copy(deep=True)

    def get_task(self, task_id: str) -> TaskSnapshot | None:
        record = self._tasks.get(task_id)
        return record.snapshot.model_copy(deep=True) if record else None

    def cancel_task(self, task_id: str) -> dict[str, str] | None:
        record = self._tasks.get(task_id)
        if not record:
            return None
        if record.snapshot.status not in TERMINAL_STATUSES:
            record.cancel.set()
            status = "cancelling"
        else:
            status = record.snapshot.status
        return {"id": task_id, "status": status}

    async def _run_task(self, record: _TaskRecord, request: ExtractionRequest) -> None:
        record.snapshot.status = "running"

        def progress(event: ProgressEvent) -> None:
            record.snapshot.progress.append(event)

        result: ExtractionResult
        try:
            result = await self.extractor.run(request, progress, record.cancel)
        except asyncio.CancelledError:
            result = ExtractionResult(
                ok=False,
                error_code="TASK_CANCELLED",
                error_message="任务已停止",
            )
        except Exception:  # noqa: BLE001 - prevent secrets from escaping through provider errors
            progress(
                ProgressEvent(
                    step="complete",
                    message="提链任务执行异常",
                    state="error",
                )
            )
            result = ExtractionResult(
                ok=False,
                error_code="INTERNAL_ERROR",
                error_message="提链任务执行异常",
            )
        finally:
            request.at = ""
            request.indonesia_proxy = ""
            request.thailand_proxy = ""
            record.worker = None

        record.snapshot.result = result
        if result.error_code == "TASK_CANCELLED":
            record.snapshot.status = "cancelled"
        elif result.ok:
            record.snapshot.status = "succeeded"
        else:
            record.snapshot.status = "failed"

    def _prune_terminal_tasks(self) -> None:
        if len(self._tasks) < self.max_retained_tasks:
            return
        for task_id, record in list(self._tasks.items()):
            if record.snapshot.status in TERMINAL_STATUSES:
                self._tasks.pop(task_id, None)
            if len(self._tasks) < self.max_retained_tasks:
                break


gopay_link_extraction_service = GoPayLinkExtractionService()
