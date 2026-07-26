from __future__ import annotations

from datetime import datetime
from functools import wraps
from inspect import signature
from typing import Any, Callable, TypeVar, cast


_F = TypeVar("_F", bound=Callable[..., Any])


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def timed_codex_result(func: _F) -> _F:
    """Attach wall-clock start/finish timestamps to structured Codex results."""

    @wraps(func)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        started_at = _now()
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            finished_at = _now()
            email = kwargs.get("email")
            if email is None:
                try:
                    email = signature(func).bind_partial(*args, **kwargs).arguments.get("email")
                except (TypeError, ValueError):
                    email = args[0] if args and isinstance(args[0], str) else None
            return {
                "status": "failed",
                "ok": False,
                "email": email,
                "message": f"{type(exc).__name__}: {str(exc)[:220]}",
                "started_at": started_at,
                "finished_at": finished_at,
            }
        finished_at = _now()
        if not isinstance(result, dict):
            return result
        timed_result = dict(result)
        timed_result["started_at"] = started_at
        timed_result["finished_at"] = finished_at
        return timed_result

    return cast(_F, wrapped)
