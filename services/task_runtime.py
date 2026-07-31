"""Persistent task runtime for single-process execution."""
from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time

from sqlalchemy.exc import SQLAlchemyError

from application.tasks import (
    claim_next_runnable_task,
    execute_task,
    mark_incomplete_tasks_interrupted,
    task_runtime_account_keys,
)


@dataclass(slots=True)
class TaskWorkerState:
    thread: threading.Thread
    lane: str = ""
    lane_weight: int = 1
    account_keys: set[str] = field(default_factory=set)


class TaskRuntime:
    def __init__(
        self,
        *,
        max_parallel_tasks: int = 12,
        max_parallel_per_platform: int = 1,
        poll_interval: float = 0.5,
    ):
        self.max_parallel_tasks = max_parallel_tasks
        self.max_parallel_per_platform = max_parallel_per_platform
        self.poll_interval = poll_interval
        self._running = False
        self._dispatcher: threading.Thread | None = None
        self._supervisor: threading.Thread | None = None
        self._workers: dict[str, TaskWorkerState] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._last_heartbeat_at = 0.0
        self._last_claim_at = 0.0
        self._last_error = ""
        self._last_error_at = 0.0
        self._consecutive_errors = 0

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            mark_incomplete_tasks_interrupted()
            from application.workbenches import reconcile_workbench_runs_after_restart

            reconcile_workbench_runs_after_restart()
            self._start_dispatcher_locked()
            self._supervisor = threading.Thread(
                target=self._supervise,
                daemon=True,
                name="task-runtime-supervisor",
            )
            self._supervisor.start()
            print("[TaskRuntime] started")

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_event.set()
            dispatcher = self._dispatcher
            supervisor = self._supervisor
        current = threading.current_thread()
        for thread in (dispatcher, supervisor):
            if thread and thread is not current and thread.is_alive():
                thread.join(timeout=max(2.0, self.poll_interval * 3))
        print("[TaskRuntime] stopping")

    def wake_up(self) -> None:
        # Polling loop wakes quickly already; this method exists as an explicit runtime hook.
        return

    def status(self) -> dict[str, object]:
        with self._lock:
            dispatcher_alive = bool(self._dispatcher and self._dispatcher.is_alive())
            return {
                "running": self._running,
                "dispatcher_alive": dispatcher_alive,
                "healthy": self._running and dispatcher_alive,
                "worker_count": len(self._workers),
                "last_heartbeat_at": self._last_heartbeat_at,
                "last_claim_at": self._last_claim_at,
                "last_error": self._last_error,
                "last_error_at": self._last_error_at,
                "consecutive_errors": self._consecutive_errors,
            }

    def _start_dispatcher_locked(self) -> None:
        self._dispatcher = threading.Thread(
            target=self._loop,
            daemon=True,
            name="task-runtime",
        )
        self._dispatcher.start()

    def _supervise(self) -> None:
        while self._running:
            with self._lock:
                if self._running and not (
                    self._dispatcher and self._dispatcher.is_alive()
                ):
                    print("[TaskRuntime] dispatcher stopped; restarting")
                    self._start_dispatcher_locked()
            if self._stop_event.wait(max(1.0, self.poll_interval * 2)):
                return

    def _loop(self) -> None:
        retry_delay = max(1.0, self.poll_interval)
        while self._running:
            with self._lock:
                self._last_heartbeat_at = time.time()
            try:
                self._dispatch_available_tasks()
            except SQLAlchemyError as exc:
                self._record_dispatch_error(exc)
                if self._stop_event.wait(retry_delay):
                    break
                retry_delay = min(30.0, retry_delay * 2)
                continue
            except Exception as exc:
                self._record_dispatch_error(exc)
                if self._stop_event.wait(retry_delay):
                    break
                retry_delay = min(30.0, retry_delay * 2)
                continue

            with self._lock:
                self._consecutive_errors = 0
            retry_delay = max(1.0, self.poll_interval)
            if self._stop_event.wait(self.poll_interval):
                break
        self._reap_workers()

    def _dispatch_available_tasks(self) -> None:
        self._reap_workers()
        with self._lock:
            workers = list(self._workers.items())
            available_general_slots = self.max_parallel_tasks - sum(
                1 for state in self._workers.values() if state.lane != "codex_oauth"
            )

        # Refresh item-level locks outside the runtime mutex. Workbench item
        # completion is persisted by its worker, so this observes terminal
        # accounts without blocking worker cleanup on a database round trip.
        for task_id, state in workers:
            refreshed_keys = task_runtime_account_keys(task_id, state.account_keys)
            with self._lock:
                current = self._workers.get(task_id)
                if current is state:
                    current.account_keys = refreshed_keys

        with self._lock:
            running_lane_usage: dict[str, int] = {}
            busy_account_keys: set[str] = set()
            for state in self._workers.values():
                if state.lane:
                    running_lane_usage[state.lane] = (
                        running_lane_usage.get(state.lane, 0)
                        + max(1, int(state.lane_weight or 1))
                    )
                busy_account_keys.update(state.account_keys)

        while self._running:
            # Codex has its own lane capacity and must remain runnable even when
            # the general task pool is full. Other lanes still share the
            # max_parallel_tasks budget.
            required_lane = (
                "codex_oauth" if available_general_slots <= 0 else None
            )
            task_info = claim_next_runnable_task(
                running_lane_usage=running_lane_usage,
                busy_account_keys=busy_account_keys,
                max_parallel_per_platform=self.max_parallel_per_platform,
                required_lane=required_lane,
            )
            if not task_info:
                break
            task_id = task_info["id"]
            worker = threading.Thread(
                target=self._run_task,
                args=(task_id,),
                daemon=True,
                name=f"task-worker-{task_id}",
            )
            with self._lock:
                self._last_claim_at = time.time()
                self._workers[task_id] = TaskWorkerState(
                    thread=worker,
                    lane=str(task_info.get("lane", "") or ""),
                    lane_weight=max(1, int(task_info.get("lane_weight") or 1)),
                    account_keys=set(task_info.get("account_keys") or []),
                )
                if task_info.get("lane"):
                    lane = str(task_info["lane"])
                    running_lane_usage[lane] = (
                        running_lane_usage.get(lane, 0)
                        + max(1, int(task_info.get("lane_weight") or 1))
                    )
                busy_account_keys.update(set(task_info.get("account_keys") or []))
            worker.start()
            if str(task_info.get("lane") or "") != "codex_oauth":
                available_general_slots -= 1

    def _record_dispatch_error(self, exc: Exception) -> None:
        message = f"{type(exc).__name__}: {exc}"
        with self._lock:
            self._last_error = message
            self._last_error_at = time.time()
            self._consecutive_errors += 1
            count = self._consecutive_errors
        print(f"[TaskRuntime] dispatch failed (attempt {count}); retrying: {message}")

    def _run_task(self, task_id: str) -> None:
        try:
            execute_task(task_id)
        finally:
            with self._lock:
                self._workers.pop(task_id, None)

    def _reap_workers(self) -> None:
        with self._lock:
            finished = [
                task_id
                for task_id, worker in self._workers.items()
                if not worker.thread.is_alive()
            ]
            for task_id in finished:
                self._workers.pop(task_id, None)


task_runtime = TaskRuntime()
