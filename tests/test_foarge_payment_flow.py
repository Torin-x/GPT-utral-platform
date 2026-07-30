from __future__ import annotations

import pytest

from vendor.turb_gpt_free_register.core.foarge_client import FoargeError
from vendor.turb_gpt_free_register.core.foarge_payment import run_upi_payment


class _Client:
    def __init__(self) -> None:
        self.cancel_calls: list[str] = []

    @staticmethod
    def create_task(**_kwargs):
        return {"task_id": "job-1", "status": "awaiting_checkout"}

    def cancel_task(self, task_id: str):
        self.cancel_calls.append(task_id)
        return {"task_id": task_id, "status": "cancelled"}

    @staticmethod
    def get_task(_task_id: str):
        raise AssertionError("confirmed cancellation must not be polled again")


def test_checkout_extraction_failure_emits_confirmed_remote_cancellation():
    client = _Client()
    updates: list[dict[str, object]] = []

    with pytest.raises(FoargeError) as raised:
        run_upi_payment(
            client,
            account_email="account@example.com",
            access_token="token",
            external_ref="item-1",
            extract_checkout=lambda: (_ for _ in ()).throw(RuntimeError("link failed")),
            on_update=updates.append,
            poll_interval=0,
            queue_timeout=1,
            payment_timeout=1,
        )

    assert raised.value.error_code == "checkout_extraction_failed"
    assert raised.value.task["status"] == "cancelled"
    assert client.cancel_calls == ["job-1"]
    assert updates[-1]["status"] == "cancelled"
    assert updates[-1]["remote_status"] == "cancelled"
