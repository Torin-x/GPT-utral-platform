from __future__ import annotations

import pytest

from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from workbenches.ideal_config import canonical_ideal_config
from workbenches.ideal_payment_api import integration_status
from workbenches.ideal_proxy_allocator import reserve_ideal_proxy_assignments


class FakeCursorRepository:
    def __init__(self) -> None:
        self.module_key = ""
        self.requests = []

    def reserve_many(self, profile_id, requests, *, module_key="upi"):
        self.module_key = module_key
        self.requests = list(requests)
        return {
            request.role: ProxyPoolReservation(
                role=request.role,
                fingerprint=f"fp-{request.role}",
                pool_size=len(str(request.pool).splitlines()),
                reserved=request.reserve_count,
                start=0,
                end=request.reserve_count,
                next_index=request.reserve_count,
            )
            for request in self.requests
        }


def _proxy(country: str, index: int) -> str:
    return f"http://user:pass@{country}{index}.example:8080"


def test_ideal_config_and_allocator_use_separate_nl_vn_pools():
    repository = FakeCursorRepository()
    config = canonical_ideal_config(
        {
            "ideal_nl_proxy_pool": "\n".join(_proxy("nl", index) for index in range(6)),
            "ideal_vn_proxy_pool": "\n".join(_proxy("vn", index) for index in range(6)),
            "ideal_max_attempts": 3,
            "ideal_approve_workers": 99,
            "ideal_approve_attempts": 99,
            "ideal_poll_seconds": 0,
            "api_payment": {
                "enabled": True,
                "base_url": "https://must-not-be-used.example",
                "credential": "must-not-be-used",
            },
        }
    )

    assignments, usage = reserve_ideal_proxy_assignments(
        17,
        config,
        2,
        repository=repository,
    )

    assert repository.module_key == "ideal"
    assert len(assignments) == 2
    assert assignments[0]["ideal_nl_proxy_pool"].splitlines()[0] == _proxy("nl", 0)
    assert assignments[1]["ideal_nl_proxy_pool"].splitlines()[0] == _proxy("nl", 3)
    assert assignments[0]["ideal_vn_proxy_pool"].splitlines()[0] == _proxy("vn", 0)
    assert assignments[1]["ideal_vn_proxy_pool"].splitlines()[0] == _proxy("vn", 3)
    assert usage["channel"]["nodes_per_account"] == 3
    assert usage["promotion"]["nodes_per_account"] == 3
    assert config["ideal_no_discount_attempts"] == 2
    assert config["ideal_approve_workers"] == 16
    assert config["ideal_approve_attempts"] == 32
    assert config["ideal_poll_seconds"] == 1
    assert config["api_payment"] == {
        "enabled": False,
        "configured": False,
        "provider": "pending_documentation",
        "base_url": "",
        "credential": "",
    }


def test_ideal_payment_api_is_an_offline_placeholder():
    assert integration_status() == {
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


def test_ideal_runtime_env_clamps_approve_controls():
    from vendor.turb_gpt_free_register.core.ideal_extract import rust_runtime_env

    high = rust_runtime_env(99, 99, 999)
    assert high["IDEAL_APPROVE_WORKERS"] == "16"
    assert high["IDEAL_APPROVE_ATTEMPTS"] == "32"
    assert high["IDEAL_POLL_SECONDS"] == "300"

    low = rust_runtime_env(0, 0, 0)
    assert low["IDEAL_APPROVE_WORKERS"] == "1"
    assert low["IDEAL_APPROVE_ATTEMPTS"] == "1"
    assert low["IDEAL_POLL_SECONDS"] == "1"


def test_no_discount_stops_account_without_trying_another_full_chain(monkeypatch):
    from vendor.turb_gpt_free_register.core import ideal_extract

    calls = []

    def fake_run_once(**kwargs):
        calls.append(kwargs)
        return {
            "ok": False,
            "link": "",
            "error": "amount policy failed after VN promotion update: amount=2600, allowed<= 50",
            "amount": "2600",
            "exit_code": 1,
        }

    monkeypatch.setattr(ideal_extract, "_run_once", fake_run_once)

    with pytest.raises(ideal_extract.IdealExtractError) as raised:
        ideal_extract.run_ideal_extract(
            token="test-access-token",
            nl_proxy_pool="\n".join(_proxy("nl", index) for index in range(3)),
            vn_proxy_pool="\n".join(_proxy("vn", index) for index in range(3)),
            max_attempts=3,
            approve_workers=9,
            approve_attempts=11,
            poll_seconds=55,
        )

    assert raised.value.error_code == "ideal_no_discount"
    assert raised.value.details["vn_attempts"] == 2
    assert len(calls) == 1
    assert calls[0]["approve_workers"] == 9
    assert calls[0]["approve_attempts"] == 11
    assert calls[0]["poll_seconds"] == 55


def test_post_approve_materialization_failure_stops_full_chain_retry(monkeypatch):
    from vendor.turb_gpt_free_register.core import ideal_extract

    calls = []

    def fake_run_once(**kwargs):
        calls.append(kwargs)
        return {
            "ok": False,
            "link": "",
            "error": (
                "stripe payment_pages poll: setup_intent.last_setup_error: "
                "code=setup_attempt_failed; decline_code=generic_decline"
            ),
            "amount": "0",
            "cs_id": "cs_test_materialization",
            "payment_method_id": "pm_test_ideal",
            "exit_code": 1,
        }

    monkeypatch.setattr(ideal_extract, "_run_once", fake_run_once)

    with pytest.raises(ideal_extract.IdealExtractError) as raised:
        ideal_extract.run_ideal_extract(
            token="test-access-token",
            nl_proxy_pool="\n".join(_proxy("nl", index) for index in range(3)),
            vn_proxy_pool="\n".join(_proxy("vn", index) for index in range(3)),
            max_attempts=3,
        )

    assert raised.value.error_code == "ideal_payment_materialization_failed"
    assert raised.value.details == {
        "attempt": 1,
        "amount": "0",
        "cs_id": "cs_test_materialization",
        "payment_method_id": "pm_test_ideal",
    }
    assert len(calls) == 1


def test_invalid_promotion_stops_full_chain_retry(monkeypatch):
    from vendor.turb_gpt_free_register.core import ideal_extract

    calls = []

    def fake_run_once(**kwargs):
        calls.append(kwargs)
        return {
            "ok": False,
            "link": "",
            "error": 'chatgpt approve unexpected result: {"result":"invalid_promotion"}',
            "exit_code": 1,
        }

    monkeypatch.setattr(ideal_extract, "_run_once", fake_run_once)

    with pytest.raises(ideal_extract.IdealExtractError) as raised:
        ideal_extract.run_ideal_extract(
            token="test-access-token",
            nl_proxy_pool="\n".join(_proxy("nl", index) for index in range(3)),
            vn_proxy_pool="\n".join(_proxy("vn", index) for index in range(3)),
            max_attempts=3,
        )

    assert raised.value.error_code == "ideal_invalid_promotion"
    assert raised.value.details == {"attempt": 1}
    assert len(calls) == 1
