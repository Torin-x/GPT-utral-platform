from __future__ import annotations

from sqlmodel import Session

from application.tasks import mark_incomplete_tasks_interrupted
from application.workbenches import reconcile_workbench_runs_after_restart
from core.db import TaskModel, WorkbenchRunItemModel, WorkbenchRunModel, engine


def _task(task_id: str, status: str) -> TaskModel:
    return TaskModel(id=task_id, type="workbench_pipeline", platform="chatgpt", status=status)


def test_restart_preserves_pending_and_projects_active_terminal_states():
    with Session(engine) as session:
        session.add(_task("task_pending", "pending"))
        session.add(_task("task_running", "running"))
        session.add(_task("task_cancel", "cancel_requested"))
        for suffix, task_id in (("running", "task_running"), ("cancel", "task_cancel")):
            run = WorkbenchRunModel(
                id=f"run_{suffix}",
                task_id=task_id,
                module_key="pix",
                entry_mode="manual_token",
                status="running",
                total=1,
            )
            session.add(run)
            session.add(
                WorkbenchRunItemModel(
                    run_id=run.id,
                    sequence=1,
                    status="running",
                    stage="extracting",
                )
            )
        session.commit()

    mark_incomplete_tasks_interrupted()
    reconcile_workbench_runs_after_restart()

    with Session(engine) as session:
        assert session.get(TaskModel, "task_pending").status == "pending"
        assert session.get(TaskModel, "task_running").status == "interrupted"
        assert session.get(TaskModel, "task_cancel").status == "cancelled"
        assert session.get(WorkbenchRunModel, "run_running").status == "interrupted"
        assert session.get(WorkbenchRunModel, "run_cancel").status == "cancelled"
