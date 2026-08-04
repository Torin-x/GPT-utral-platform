from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class IdealPaymentApiError(RuntimeError):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


def integration_status() -> dict[str, Any]:
    return {
        "configured": False,
        "enabled": False,
        "provider": "pending_documentation",
        "base_url": "",
        "capabilities": {
            "submit": False,
            "status": False,
            "callback": False,
        },
        "message": "iDEAL payment API is waiting for provider documentation",
    }


def submit_payment_link(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    raise IdealPaymentApiError(
        "ideal_payment_api_not_configured",
        "iDEAL payment API is not configured; provider documentation is required",
    )


def get_payment_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
    raise IdealPaymentApiError(
        "ideal_payment_api_not_configured",
        "iDEAL payment API is not configured; provider documentation is required",
    )
