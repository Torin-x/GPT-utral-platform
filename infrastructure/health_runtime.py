from __future__ import annotations

from sqlalchemy import text
from sqlmodel import Session

from core.db import engine
from core.registry import list_platforms
from services.solver_manager import is_running


def _pool_metric(name: str) -> int | None:
    value = getattr(engine.pool, name, None)
    if not callable(value):
        return None
    try:
        return int(value())
    except Exception:
        return None


def _database_pool_status() -> dict[str, int | str | None]:
    return {
        "type": type(engine.pool).__name__,
        "size": _pool_metric("size"),
        "checked_in": _pool_metric("checkedin"),
        "checked_out": _pool_metric("checkedout"),
        "overflow": _pool_metric("overflow"),
    }


def _task_runtime_status() -> dict[str, object]:
    from services.task_runtime import task_runtime

    return task_runtime.status()


class HealthRuntime:
    def health(self) -> dict:
        runtime = _task_runtime_status()
        return {
            "ok": bool(runtime.get("healthy")),
            "service": "account-manager-v2",
            "task_runtime": runtime,
            "database_pool": _database_pool_status(),
        }

    def readiness(self) -> dict:
        db_ok = False
        db_error = ""
        registry_ok = False
        registry_error = ""
        try:
            with Session(engine) as session:
                session.exec(text("SELECT 1"))
            db_ok = True
        except Exception as exc:
            db_error = str(exc)

        try:
            platforms = list_platforms()
            platform_count = len(platforms)
            registry_ok = True
        except Exception as exc:
            platforms = []
            platform_count = 0
            registry_error = str(exc)

        runtime = _task_runtime_status()
        return {
            "ok": db_ok and registry_ok and bool(runtime.get("healthy")),
            "database": {"ok": db_ok, "error": db_error},
            "database_pool": _database_pool_status(),
            "registry": {"ok": registry_ok, "platform_count": platform_count, "error": registry_error},
            "solver": {"running": is_running()},
            "task_runtime": runtime,
        }
