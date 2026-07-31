"""Shared account validity result normalization."""
from __future__ import annotations

from typing import Any


VALIDITY_OUTCOMES = {"valid", "invalid_confirmed", "check_error"}


def run_validity_check(plugin: Any, account: Any, *, allow_direct: bool = False) -> dict[str, Any]:
    """Run a plugin check without collapsing transport errors into invalid.

    Newer plugins expose ``check_valid_result``. Legacy plugins retain their
    boolean contract and are treated as conclusive for backward compatibility.
    """
    checker = getattr(plugin, "check_valid_result", None)
    if callable(checker):
        try:
            result = checker(account, allow_direct=allow_direct)
        except Exception as exc:  # Defensive boundary for third-party plugins.
            return {
                "outcome": "check_error",
                "error_code": "check_exception",
                "error": str(exc)[:500],
            }
        if isinstance(result, dict):
            outcome = str(result.get("outcome") or "check_error").strip().lower()
            if outcome in VALIDITY_OUTCOMES:
                return {**result, "outcome": outcome}
        return {"outcome": "check_error", "error_code": "invalid_check_result"}

    try:
        valid = bool(plugin.check_valid(account))
    except Exception as exc:
        return {
            "outcome": "check_error",
            "error_code": "check_exception",
            "error": str(exc)[:500],
        }
    return {
        "outcome": "valid" if valid else "invalid_confirmed",
        "valid": valid,
        "error_code": "" if valid else "legacy_invalid",
    }
