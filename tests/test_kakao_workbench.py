from __future__ import annotations

import base64
import importlib.util
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlmodel import Session

from application.workbenches import SubscriptionVerificationError, WorkbenchesService
from core import db as db_module
from core.account_graph import load_account_graphs, patch_account_graph
from core.db import AccountCredentialModel, AccountModel, AccountOverviewModel
from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from infrastructure.workbenches_repository import WorkbenchesRepository
from workbenches.kakao_config import canonical_kakao_config
from workbenches.kakao_proxy_allocator import reserve_kakao_proxy_assignments


ROOT = Path(__file__).resolve().parent.parent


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
                next_index=1,
            )
            for request in self.requests
        }


def _proxy(country: str, index: int) -> str:
    return f"http://user:pass@{country}{index}.example:8080"


def test_kakao_config_and_allocator_preserve_http_proxy_scheme():
    repository = FakeCursorRepository()
    config = canonical_kakao_config(
        {
            "kakao_kr_proxy_pool": "\n".join(_proxy("kr", index) for index in range(14)),
            "kakao_vn_proxy_pool": "\n".join(_proxy("vn", index) for index in range(4)),
            "kakao_approve_workers": 4,
            "api_payment": {
                "enabled": True,
                "code": "AAAA-BBBB-CCCC-DDDD",
                "api_key": "test-kakao-key",
            },
        }
    )

    assignments, usage = reserve_kakao_proxy_assignments(
        7,
        config,
        2,
        repository=repository,
    )

    assert repository.module_key == "kakao"
    assert len(assignments) == 2
    assert assignments[0]["kakao_kr_proxy_pool"].splitlines()[0] == _proxy("kr", 0)
    assert assignments[1]["kakao_kr_proxy_pool"].splitlines()[0] == _proxy("kr", 5)
    assert assignments[1]["kakao_vn_proxy_pool"].splitlines()[0] == _proxy("vn", 1)
    assert usage["channel"]["nodes_per_account"] == 5
    assert usage["promotion"]["nodes_per_account"] == 1
    assert config["api_payment"]["cdk_pool"] == "AAAA-BBBB-CCCC-DDDD"
    assert "api_key" not in config["api_payment"]
    assert config["api_payment"]["base_url"] == "https://customer.i7wap.xyz"
    assert config["api_payment"]["poll_interval"] == 15


def test_registration_proxy_pool_wraps_to_first_after_one_thousand_accounts():
    from application.workbench_pipeline import _kakao_at_verification_config

    proxies = [f"http://register-{index}.example:8080" for index in range(1000)]
    config, selected = _kakao_at_verification_config(
        {"registration_proxy_pool": "\n".join(proxies)},
        item_index=1000,
    )

    assert selected == proxies[0]
    assert config["registration_proxy_pool"].splitlines()[0] == proxies[0]
    assert config["registration_proxy_pool"].splitlines()[-1] == proxies[-1]


def test_kakao_cdk_claims_reuse_first_live_code_across_concurrent_callers():
    repository = WorkbenchesRepository()
    codes = [f"CODE-{index:04d}" for index in range(6)]
    profile = repository.save_profile(
        "kakao",
        {
            "api_payment": {
                "enabled": True,
                "cdk_pool": "\n".join(codes),
            }
        },
    )
    profile_id = int(profile["id"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        claimed = list(pool.map(lambda _index: repository.claim_kakao_cdk(profile_id), range(6)))

    assert claimed == [codes[0]] * 6
    assert repository.claim_kakao_cdk(profile_id) == codes[0]

    for code in claimed:
        repository.release_kakao_cdk(profile_id, str(code or ""))
    assert repository.claim_kakao_cdk(profile_id) == codes[0]

    repository.consume_kakao_cdks(profile_id, [codes[0]])
    assert repository.claim_kakao_cdk(profile_id) == codes[1]


def test_kakao_cdk_usage_records_account_mapping():
    repository = WorkbenchesRepository()
    profile = repository.save_profile(
        "kakao",
        {"api_payment": {"enabled": True, "cdk_pool": "AAAA-BBBB-CCCC-DDDD"}},
    )
    profile_id = int(profile["id"])

    repository.record_kakao_cdk_usage(
        profile_id,
        "AAAA-BBBB-CCCC-DDDD",
        outcome="accepted",
        run_id="run-kakao-1",
        run_item_id=17,
        account_id=101,
        email="mapped@example.com",
        provider_job_id="job-1",
        message="accepted",
    )
    repository.record_kakao_cdk_usage(
        profile_id,
        "AAAA-BBBB-CCCC-DDDD",
        outcome="plus_confirmed",
        run_id="run-kakao-1",
        run_item_id=17,
        account_id=101,
        email="mapped@example.com",
        message="AT confirmed Plus",
    )

    saved = repository.get_profile_by_id(profile_id)
    records = saved["config"]["api_payment"]["cdk_usage_records"]
    assert len(records) == 1
    assert records[0]["code"] == "AAAA-BBBB-CCCC-DDDD"
    assert records[0]["outcome"] == "plus_confirmed"
    assert records[0]["account_id"] == 101
    assert records[0]["email"] == "mapped@example.com"
    assert records[0]["provider_job_id"] == "job-1"


def legacy_kakao_open_api_submits_session_without_exposing_token_in_result():
    from workbenches.kakao_open_api import submit_redeem

    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                "message": "accepted",
                "cancelJobId": "job-123",
                "redeemedAt": "2026-07-26T13:15:10.000Z",
            }

    class Client:
        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = submit_redeem(
        "AAAA-BBBB-CCCC-DDDD",
        "https://pay.nicepay.co.kr/demo",
        "secret-access-token",
        api_key="secret-api-key",
        session=Client(),
    )

    assert captured["url"].endswith("/api/redeem/open/redeem")
    assert json.loads(captured["json"]["session"]) == {
        "accessToken": "secret-access-token"
    }
    assert captured["headers"]["X-Api-Key"] == "secret-api-key"
    assert result["cancel_job_id"] == "job-123"
    assert "secret-access-token" not in json.dumps(result)
    assert "secret-api-key" not in json.dumps(result)


@pytest.mark.parametrize(
    ("status_code", "message"),
    [
        (400, "CDK 无效或已使用"),
        (409, "正在处理或已兑换"),
        (400, "CDK has been used"),
    ],
)
def legacy_kakao_open_api_identifies_used_cdk(status_code, message):
    from workbenches.kakao_open_api import KakaoOpenApiError, submit_redeem

    class Response:
        def __init__(self):
            self.status_code = status_code

        def json(self):
            return {"ok": False, "error": message}

    class Client:
        def post(self, *_args, **_kwargs):
            return Response()

    with pytest.raises(KakaoOpenApiError) as raised:
        submit_redeem(
            "AAAA-BBBB-CCCC-DDDD",
            "https://pay.nicepay.co.kr/demo",
            "AT",
            api_key="test-kakao-key",
            session=Client(),
        )

    assert raised.value.code == "cdk_already_used"
    assert raised.value.status_code == status_code


def legacy_kakao_open_api_accepts_documented_status_response_without_ok_flag():
    from workbenches.kakao_open_api import get_cancel_job

    class Response:
        status_code = 200

        def json(self):
            return {
                "id": "job-documented",
                "status": "timeout_released",
                "isDone": True,
                "result": {"ok": False, "message": "released"},
            }

    class Client:
        def get(self, *_args, **_kwargs):
            return Response()

    result = get_cancel_job("job-documented", session=Client())

    assert result["job_id"] == "job-documented"
    assert result["status"] == "timeout_released"
    assert result["result"] == {"ok": False, "message": "released"}


def legacy_failed_kakao_submit_does_not_move_cdk_to_used_pool(monkeypatch):
    from application.workbench_pipeline import _run_kakao_open_api_flow
    from workbenches import kakao_open_api

    class Repository:
        consumed = False

        def consume_kakao_cdks(self, *_args, **_kwargs):
            self.consumed = True
            return {}

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    repository = Repository()
    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            kakao_open_api.KakaoOpenApiError("redeem_failed", "not accepted")
        ),
    )

    with pytest.raises(kakao_open_api.KakaoOpenApiError, match="not accepted"):
        _run_kakao_open_api_flow(
            item_index=0,
            profile_id=1,
            run_item_id=1,
            account_id=None,
            token="AT",
            link="https://pay.nicepay.co.kr/demo",
            config={
                "registration_proxy_pool": "http://register.example:8080",
                "api_payment": {
                    "enabled": True,
                    "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
                },
            },
            registration=None,
            final_result={},
            repository=repository,
            logger=Logger(),
        )

    assert repository.consumed is False


def legacy_used_kakao_cdk_moves_to_used_pool_and_retries_next(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    class Repository:
        def __init__(self):
            self.consumed = []

        def consume_kakao_cdks(self, _profile_id, codes):
            self.consumed.append(list(codes))
            return {
                "removed": len(codes),
                "remaining": 2 - len(self.consumed),
                "used": len(self.consumed),
                "revision": len(self.consumed),
            }

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    submitted_codes = []

    def fake_submit(code, *_args, **_kwargs):
        submitted_codes.append(code)
        if len(submitted_codes) == 1:
            raise kakao_open_api.KakaoOpenApiError(
                "cdk_already_used",
                "CDK 无效或已使用",
                status_code=400,
            )
        return {
            "ok": True,
            "cancel_job_id": "job-after-retry",
            "message": "accepted",
            "redeemed_at": "2026-07-26T13:15:10Z",
        }

    monkeypatch.setattr(kakao_open_api, "submit_redeem", fake_submit)
    monkeypatch.setattr(
        kakao_open_api,
        "get_cancel_job",
        lambda *_args, **_kwargs: {
            "ok": True,
            "job_id": "job-after-retry",
            "status": "done",
            "plan": "plus",
            "result": {"ok": True, "message": "renewal cancelled"},
        },
    )
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **_kwargs: {"plan": "free", "source": "subscriptions"},
    )

    repository = Repository()
    final_result = {}
    result = pipeline._run_kakao_open_api_flow(
        item_index=0,
        profile_id=1,
        run_item_id=1,
        account_id=None,
        token="AT",
        link="https://pay.nicepay.co.kr/demo",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD\nEEEE-FFFF-GGGG-HHHH",
                "poll_interval": 0.1,
            },
        },
        registration=None,
        final_result=final_result,
        repository=repository,
        logger=Logger(),
    )

    assert submitted_codes == ["AAAA-BBBB-CCCC-DDDD", "EEEE-FFFF-GGGG-HHHH"]
    assert repository.consumed == [
        ["AAAA-BBBB-CCCC-DDDD"],
        ["EEEE-FFFF-GGGG-HHHH"],
    ]
    assert result["cdk_pool"]["removed"] == 2
    assert result["cdk_pool"]["used_rejected"] == 1
    assert result["cdk_pool"]["submit_attempts"] == 2
    assert result["cancellation_confirmed"] is True


def legacy_at_plus_does_not_wait_forever_for_refreshing_remote_job(monkeypatch):
    from application import workbench_pipeline as pipeline
    from services import legacy_engine_bridge as bridge_module
    from workbenches import kakao_open_api

    class Repository:
        def consume_kakao_cdks(self, *_args, **_kwargs):
            return {"removed": 1, "remaining": 0, "used": 1, "revision": 2}

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    operations = []
    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda *_args, **_kwargs: {
            "ok": True,
            "cancel_job_id": "stuck-refreshing-job",
            "message": "accepted",
            "redeemed_at": "2026-07-26T13:15:10Z",
        },
    )
    monkeypatch.setattr(
        kakao_open_api,
        "get_cancel_job",
        lambda *_args, **_kwargs: {
            "ok": True,
            "job_id": "stuck-refreshing-job",
            "status": "refreshing",
            "plan": "free",
            "result": {"ok": None, "message": ""},
        },
    )
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **_kwargs: {"plan": "plus", "source": "subscriptions"},
    )

    def fake_bridge(operation, **_kwargs):
        operations.append(operation)
        assert operation == "kakao.subscription_cancel"
        assert _kwargs["config"]["registration_proxy_pool"] == (
            "http://register.example:8080"
        )
        return {
            "ok": True,
            "already_cancelled": False,
            "route": "registration_proxy_via_local",
            "subscription": {
                "will_renew": False,
                "cancellation_outcome": "deactivate",
                "active_until": "2026-08-26T00:00:00Z",
            },
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    final_result = {}
    result = pipeline._run_kakao_open_api_flow(
        item_index=0,
        profile_id=1,
        run_item_id=1,
        account_id=None,
        token="AT",
        link="https://pay.nicepay.co.kr/demo",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
            },
        },
        registration=None,
        final_result=final_result,
        repository=Repository(),
        logger=Logger(),
    )

    assert operations == ["kakao.subscription_cancel"]
    assert result["plus_confirmed"] is True
    assert result["plus_sources"] == ["access_token"]
    assert result["cancellation_confirmed"] is True
    assert result["cancellation"]["route"] == "registration_proxy_via_local"


def legacy_local_cancel_http_500_retries_then_accepts_remote_success(monkeypatch):
    from application import workbench_pipeline as pipeline
    from services import legacy_engine_bridge as bridge_module
    from workbenches import kakao_open_api

    class Repository:
        def consume_kakao_cdks(self, *_args, **_kwargs):
            return {"removed": 1, "remaining": 0, "used": 1, "revision": 2}

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    remote_statuses = iter(["refreshing", "done"])
    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda *_args, **_kwargs: {
            "ok": True,
            "cancel_job_id": "eventually-done-job",
            "message": "accepted",
            "redeemed_at": "2026-07-27T04:25:03Z",
        },
    )

    def fake_get_cancel_job(*_args, **_kwargs):
        status = next(remote_statuses)
        return {
            "ok": True,
            "job_id": "eventually-done-job",
            "status": status,
            "plan": "free" if status == "refreshing" else "plus",
            "result": (
                {"ok": True, "message": "renewal cancelled"}
                if status == "done"
                else {"ok": None, "message": ""}
            ),
        }

    monkeypatch.setattr(kakao_open_api, "get_cancel_job", fake_get_cancel_job)
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **_kwargs: {"plan": "plus", "source": "subscriptions"},
    )
    attempted_pools = []

    def failing_local_cancel(operation, **kwargs):
        assert operation == "kakao.subscription_cancel"
        attempted_pools.append(kwargs["config"]["registration_proxy_pool"].splitlines())
        raise bridge_module.LegacyBridgeError("ChatGPT 订阅详情查询失败（HTTP 500）")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", failing_local_cancel)
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)

    result = pipeline._run_kakao_open_api_flow(
        item_index=0,
        profile_id=1,
        run_item_id=1,
        account_id=None,
        token="AT",
        link="https://pay.nicepay.co.kr/demo",
        config={
            "registration_proxy_pool": "\n".join(
                [
                    "http://register-1.example:8080",
                    "http://register-2.example:8080",
                    "http://register-3.example:8080",
                ]
            ),
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
                "poll_interval": 0.1,
            },
        },
        registration=None,
        final_result={},
        repository=Repository(),
        logger=Logger(),
    )

    assert [pool[0] for pool in attempted_pools] == [
        "http://register-1.example:8080",
        "http://register-2.example:8080",
        "http://register-3.example:8080",
    ]
    assert result["cancellation_confirmed"] is True
    assert result["cancellation"]["route"] == "kakao_open_api"
    assert result["cancellation"]["message"] == "renewal cancelled"


def legacy_expired_remote_job_keeps_waiting_for_at_plus(monkeypatch):
    from application import workbench_pipeline as pipeline
    from services import legacy_engine_bridge as bridge_module
    from workbenches import kakao_open_api

    class Repository:
        def consume_kakao_cdks(self, *_args, **_kwargs):
            return {"removed": 1, "remaining": 0, "used": 1, "revision": 2}

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    queries = 0

    def fake_get_cancel_job(*_args, **_kwargs):
        nonlocal queries
        queries += 1
        if queries == 1:
            return {
                "ok": True,
                "job_id": "expired-job",
                "status": "refreshing",
                "plan": "free",
                "result": {"ok": None, "message": ""},
            }
        raise kakao_open_api.KakaoOpenApiError(
            "status_http_404",
            "任务不存在或已过期",
            status_code=404,
            uncertain=True,
        )

    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda *_args, **_kwargs: {
            "ok": True,
            "cancel_job_id": "expired-job",
            "message": "accepted",
            "redeemed_at": "2026-07-26T13:15:10Z",
        },
    )
    monkeypatch.setattr(kakao_open_api, "get_cancel_job", fake_get_cancel_job)
    at_plans = iter(["free", "plus"])
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **_kwargs: {"plan": next(at_plans), "source": "subscriptions"},
    )
    ticks = iter(range(0, 1000, 10))
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: float(next(ticks)))
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        bridge_module.legacy_engine_bridge,
        "run",
        lambda operation, **_kwargs: {
            "ok": True,
            "route": "registration_proxy_via_local",
            "subscription": {"will_renew": False, "cancellation_outcome": "deactivate"},
        },
    )

    result = pipeline._run_kakao_open_api_flow(
        item_index=0,
        profile_id=1,
        run_item_id=1,
        account_id=None,
        token="AT",
        link="https://pay.nicepay.co.kr/demo",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
                "at_verify_interval": 1,
            },
        },
        registration=None,
        final_result={},
        repository=Repository(),
        logger=Logger(),
    )

    assert result["plus_confirmed"] is True
    assert result["plus_sources"] == ["access_token"]
    assert result["cancellation_confirmed"] is True
    assert queries == 2


def legacy_kakao_waits_for_explicit_terminal_callback_without_total_timeout(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    class Repository:
        def consume_kakao_cdks(self, *_args, **_kwargs):
            return {"removed": 1, "remaining": 0, "used": 1, "revision": 2}

        def update_item(self, *_args, **_kwargs):
            return None

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    statuses = ["refreshing", "cancelling", "done"]
    calls = []
    sequence = []
    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda *_args, **_kwargs: {
            "ok": True,
            "cancel_job_id": "slow-job",
            "message": "accepted",
            "redeemed_at": "2026-07-26T13:15:10Z",
        },
    )

    def fake_get_cancel_job(*_args, **_kwargs):
        status = statuses.pop(0)
        calls.append(status)
        sequence.append(f"remote:{status}")
        return {
            "ok": True,
            "job_id": "slow-job",
            "status": status,
            "plan": "plus" if status != "refreshing" else "unknown",
            "result": (
                {"ok": True, "message": "renewal cancelled"}
                if status == "done"
                else {"ok": None, "message": ""}
            ),
        }

    monkeypatch.setattr(kakao_open_api, "get_cancel_job", fake_get_cancel_job)
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **_kwargs: sequence.append("at:verify")
        or {"plan": "free", "source": "subscriptions"},
    )
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)

    final_result = {}
    result = pipeline._run_kakao_open_api_flow(
        item_index=0,
        profile_id=1,
        run_item_id=1,
        account_id=None,
        token="AT",
        link="https://pay.nicepay.co.kr/demo",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
                "cancel_timeout": 1,
                "poll_interval": 15,
            },
        },
        registration=None,
        final_result=final_result,
        repository=Repository(),
        logger=Logger(),
    )

    assert calls == ["refreshing", "cancelling", "done"]
    assert sequence == [
        "remote:refreshing",
        "at:verify",
        "remote:cancelling",
        "at:verify",
        "remote:done",
    ]
    assert result["cancellation_confirmed"] is True
    assert result["payment_callback_received"] is True
    assert result["at_verification_attempted"] is True
    assert result["at_verification_attempts"] == 2
    assert result["callback_at_recheck_completed"] is True
    assert final_result["payment"]["status"] == "done"


def _load_subscription_module():
    target = (
        ROOT
        / "vendor"
        / "turb_gpt_free_register"
        / "core"
        / "subscription_status.py"
    )
    spec = importlib.util.spec_from_file_location("kakao_subscription_status_test", target)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _access_token(account_id: str) -> str:
    payload = {
        "exp": 4_102_444_800,
        "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def test_cancel_subscription_posts_har_shape_and_verifies_will_renew(monkeypatch):
    module = _load_subscription_module()
    account_id = "acct-test"
    get_payloads = [
        {"plan_type": "plus", "will_renew": True, "cancellation_outcome": None},
        {
            "plan_type": "plus",
            "will_renew": False,
            "cancellation_outcome": "deactivate",
            "active_until": "2030-01-01T00:00:00Z",
        },
    ]
    captured = {}

    class Response:
        status_code = 200

        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    def fake_get(url, **kwargs):
        assert url == module.SUBSCRIPTIONS_URL
        captured.setdefault("get", []).append(kwargs)
        return Response(get_payloads.pop(0))

    def fake_post(url, **kwargs):
        captured["post_url"] = url
        captured["post"] = kwargs
        return Response({"returned_amount": None})

    monkeypatch.setattr(module.curl_requests, "get", fake_get)
    monkeypatch.setattr(module.curl_requests, "post", fake_post)

    result = module.cancel_subscription(
        _access_token(account_id),
        session_token="browser-session-token",
    )

    assert captured["post_url"] == module.CANCEL_SUBSCRIPTION_URL
    assert captured["post"]["json"] == {"account_id": account_id}
    assert captured["post"]["headers"]["ChatGPT-Account-Id"] == account_id
    assert captured["post"]["headers"]["Cookie"] == (
        "__Secure-next-auth.session-token=browser-session-token"
    )
    assert result["after"]["will_renew"] is False
    assert result["after"]["cancellation_outcome"] == "deactivate"


def test_manual_account_cancellation_persists_directory_status(monkeypatch):
    WorkbenchesRepository().save_profile(
        "kakao",
        {"registration_proxy_pool": "http://register.example:8080"},
    )
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="cancel@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        session.add(
            AccountCredentialModel(
                account_id=int(account.id),
                scope="platform",
                provider_name="chatgpt",
                credential_type="token",
                key="access_token",
                value="access-token",
                is_primary=True,
            )
        )
        session.commit()
        account_id = int(account.id)

    bridge_calls = []

    def fake_bridge_run(operation, **kwargs):
        bridge_calls.append(operation)
        assert operation == "kakao.subscription_cancel"
        assert kwargs["input_data"]["access_token"] == "access-token"
        assert kwargs["config"]["registration_proxy_pool"] == (
            "http://register.example:8080"
        )
        return {
            "ok": True,
            "already_cancelled": False,
            "route": "kakao_kr_via_local",
            "subscription": {
                "plan_type": "plus",
                "active_until": "2030-01-01T00:00:00Z",
                "will_renew": False,
                "cancellation_outcome": "deactivate",
            },
        }

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    response = WorkbenchesService().cancel_account_subscription(account_id)

    assert response["ok"] is True
    assert response["subscription"]["will_renew"] is False
    repeated = WorkbenchesService().cancel_account_subscription(account_id)
    assert repeated["already_cancelled"] is True
    assert bridge_calls == ["kakao.subscription_cancel"]
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        summary = overview.get_summary()
        cancellation = summary["subscription_cancellation"]
        assert cancellation["status"] == "cancelled"
        assert cancellation["will_renew"] is False
        action_messages = [item["message"] for item in summary["account_action_history"]]
        assert "已手动提交取消订阅" in action_messages[0]
        assert "自动续订已取消并持久化" in action_messages[1]
        assert "取消订阅已确认，跳过重复执行" in action_messages[2]
    directory = WorkbenchesService().list_accounts(page=1, page_size=20)
    item = next(entry for entry in directory["items"] if entry["id"] == account_id)
    assert item["subscription_cancellation"]["will_renew"] is False
    activity = WorkbenchesService().get_account_activity(account_id)
    messages = [entry["message"] for entry in activity["items"]]
    assert "已手动提交取消订阅，正在使用注册代理关闭自动续订" in messages
    assert "自动续订已取消并持久化" in messages


def test_manual_subscription_verification_persists_plan(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://auto-register.example:8080"},
    )
    WorkbenchesRepository().save_profile(
        "kakao",
        {"registration_proxy_pool": "http://kakao-refill.example:8080"},
    )
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="verify-plan@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        session.add(
            AccountCredentialModel(
                account_id=int(account.id),
                scope="platform",
                provider_name="chatgpt",
                credential_type="token",
                key="access_token",
                value="access-token",
                is_primary=True,
            )
        )
        session.commit()
        account_id = int(account.id)

    def fake_bridge_run(operation, **kwargs):
        assert operation == "upi.subscription"
        assert kwargs["input_data"]["access_token"] == "access-token"
        assert kwargs["config"]["upi_inout_proxy_pool"] == (
            "http://auto-register.example:8080"
        )
        return {
            "ok": True,
            "subscription": {
                "status": "plus",
                "source": "subscriptions",
                "account_id": "remote-account",
                "active": True,
                "route": "channel_via_local",
            },
        }

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    response = WorkbenchesService().verify_account_subscription(account_id)

    assert response["plan"] == "plus"
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.plan_state == "subscribed"
        assert overview.plan_name == "Plus"
        assert overview.validity_status == "valid"
        action_history = overview.get_summary()["account_action_history"]
        assert [item["status"] for item in action_history] == ["started", "succeeded"]
    activity = WorkbenchesService().get_account_activity(account_id)
    assert any(item["message"] == "订阅验证完成：Plus" for item in activity["items"])


def test_headless_session_refresh_persists_new_at_session_and_cookies(monkeypatch):
    from application.workbench_pipeline import _refresh_chatgpt_session_headless
    from services.legacy_engine_bridge import LegacyBridgeError

    old_token = _access_token("old-account")
    new_token = _access_token("new-account")
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="refresh-session@example.com",
            password="",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)
        patch_account_graph(
            session,
            account,
            primary_token=old_token,
            summary_updates={
                "legacy_extra": {"registration_password": "saved-password"}
            },
            provider_accounts=[
                {
                    "provider_type": "mailbox",
                    "provider_name": "generic_api",
                    "login_identifier": account.email,
                    "credentials": {"code_url": "https://mail.example/code"},
                }
            ],
        )
        session.commit()

    bridge_calls = []

    def fake_bridge_run(operation, **kwargs):
        bridge_calls.append((operation, kwargs))
        if kwargs["input_data"]["proxy"] == "http://broken.example:8080":
            raise LegacyBridgeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED")
        return {
            "ok": True,
            "session_refresh": {
                "access_token": new_token,
                "session": '{"accessToken":"new"}',
                "session_token": "new-session-token",
                "cookies": "cookie=new",
                "extra": {
                    "registration_driver": "headless_login",
                    "storage_state": {"cookies": [{"name": "cookie", "value": "new"}]},
                },
            },
        }

    monkeypatch.setattr(
        "application.workbench_pipeline.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    class Logger:
        @staticmethod
        def log(*_args, **_kwargs):
            return None

    refreshed = _refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-session@example.com",
        config={
            "registration_proxy_pool": (
                "http://broken.example:8080\nhttp://register.example:8080"
            )
        },
        run_item_id=0,
        logger=Logger(),
    )

    assert refreshed["access_token"] == new_token
    assert refreshed["token_changed"] is True
    assert [call[1]["input_data"]["proxy"] for call in bridge_calls] == [
        "http://broken.example:8080",
        "http://register.example:8080",
    ]
    operation, call = bridge_calls[-1]
    assert operation == "chatgpt.session.refresh_headless"
    assert call["input_data"]["password"] == "saved-password"
    assert call["input_data"]["proxy"] == "http://register.example:8080"
    assert call["config"]["headless"] is True
    assert call["config"]["low_traffic"] is True
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
        credentials = {
            item["key"]: item["value"]
            for item in graph["credentials"]
            if item["scope"] == "platform"
        }
        assert credentials["access_token"] == new_token
        assert credentials["session"] == '{"accessToken":"new"}'
        assert credentials["session_token"] == "new-session-token"
        assert credentials["cookies"] == "cookie=new"
        assert graph["overview"]["legacy_extra"]["session_refresh_driver"] == (
            "headless_low_traffic"
        )


def test_headless_session_refresh_limits_proxy_attempts(monkeypatch):
    from application.workbench_pipeline import _refresh_chatgpt_session_headless
    from services.legacy_engine_bridge import LegacyBridgeError

    proxies = "\n".join(
        f"http://proxy-{index}.example:8080" for index in range(20)
    )
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append(kwargs["input_data"]["proxy"])
        raise LegacyBridgeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED")

    monkeypatch.setattr(
        "application.workbench_pipeline.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    class Logger:
        @staticmethod
        def log(*_args, **_kwargs):
            return None

    with pytest.raises(RuntimeError, match="3/3"):
        _refresh_chatgpt_session_headless(
            account_id=None,
            email="proxy-limit@example.com",
            config={
                "registration_proxy_pool": proxies,
                "session_refresh_proxy_attempts": 3,
            },
            registration={"password": "password"},
            run_item_id=0,
            logger=Logger(),
        )

    assert calls == [
        "http://proxy-0.example:8080",
        "http://proxy-1.example:8080",
        "http://proxy-2.example:8080",
    ]


def test_headless_session_refresh_stops_on_deleted_account_error(monkeypatch):
    from application.workbench_pipeline import _refresh_chatgpt_session_headless
    from services.legacy_engine_bridge import LegacyBridgeError

    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append(kwargs["input_data"]["proxy"])
        raise LegacyBridgeError(
            "RuntimeError: Email OTP validation failed: HTTP 403 "
            '{"message":"You do not have an account because it has been deleted or deactivated."}'
        )

    monkeypatch.setattr(
        "application.workbench_pipeline.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    class Logger:
        @staticmethod
        def log(*_args, **_kwargs):
            return None

    with pytest.raises(LegacyBridgeError, match="deleted or deactivated"):
        _refresh_chatgpt_session_headless(
            account_id=None,
            email="deleted-account@example.com",
            config={
                "registration_proxy_pool": (
                    "http://proxy-0.example:8080\nhttp://proxy-1.example:8080"
                )
            },
            registration={"password": "password"},
            run_item_id=0,
            logger=Logger(),
        )

    assert calls == ["http://proxy-0.example:8080"]


def test_session_refresh_prefers_saved_session_token_before_login(monkeypatch):
    from application.workbench_pipeline import _refresh_chatgpt_session_headless

    old_token = _access_token("same-account")
    new_token = _access_token("same-account")
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="refresh-token@example.com",
            password="",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)
        patch_account_graph(
            session,
            account,
            primary_token=old_token,
            credential_updates={
                "session_token": "saved-session-token",
                "cookies": "oai-did=saved-device",
                "session": '{"accessToken":"old"}',
            },
            summary_updates={"legacy_extra": {}},
        )
        session.commit()

    bridge_calls = []

    def fake_bridge_run(operation, **kwargs):
        bridge_calls.append((operation, kwargs))
        assert operation == "chatgpt.session.refresh_http"
        assert kwargs["input_data"]["strategy"] == "session_token_http"
        assert kwargs["input_data"]["session_token"] == "saved-session-token"
        assert kwargs["input_data"]["cookies"] == "oai-did=saved-device"
        return {
            "ok": True,
            "session_refresh": {
                "success": True,
                "access_token": new_token,
                "session": '{"accessToken":"new"}',
                "session_token": "renewed-session-token",
                "cookies": "oai-did=renewed-device",
                "driver": "session_token_http",
                "extra": {
                    "registration_driver": "session_token_http",
                },
            },
        }

    monkeypatch.setattr(
        "application.workbench_pipeline.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    class Logger:
        @staticmethod
        def log(*_args, **_kwargs):
            return None

    refreshed = _refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-token@example.com",
        config={"registration_proxy_pool": "http://register.example:8080"},
        run_item_id=0,
        logger=Logger(),
    )

    assert [item[0] for item in bridge_calls] == [
        "chatgpt.session.refresh_http"
    ]
    assert refreshed["driver"] == "session_token_http"
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
        credentials = {
            item["key"]: item["value"]
            for item in graph["credentials"]
            if item["scope"] == "platform"
        }
        assert credentials["session_token"] == "renewed-session-token"
        assert graph["overview"]["legacy_extra"]["session_refresh_driver"] == (
            "session_token_http"
        )


def test_subscription_401_fails_without_refreshing_at(monkeypatch):
    from services.legacy_engine_bridge import LegacyBridgeError

    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://auto-register.example:8080"},
    )
    WorkbenchesRepository().save_profile(
        "kakao",
        {"registration_proxy_pool": "http://kakao-refill.example:8080"},
    )
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="verify-refresh@example.com",
            password="",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)
        patch_account_graph(
            session,
            account,
            primary_token="expired-token",
            credential_updates={"session_token": "saved-session-token"},
        )
        session.commit()

    checked_tokens = []

    def fake_bridge_run(operation, **kwargs):
        assert operation == "upi.subscription"
        checked_tokens.append(kwargs["input_data"]["access_token"])
        if len(checked_tokens) == 1:
            raise LegacyBridgeError("HTTP 401 unauthorized")
        return {
            "ok": True,
            "subscription": {
                "status": "plus",
                "source": "subscriptions",
                "account_id": "same-account",
                "active": True,
                "route": "channel_via_local",
            },
        }

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        fake_bridge_run,
    )
    refresh_calls = []
    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        lambda **kwargs: refresh_calls.append(kwargs),
    )

    with pytest.raises(SubscriptionVerificationError) as caught:
        WorkbenchesService().verify_account_subscription(account_id)

    assert caught.value.error_code == "unauthorized"
    assert checked_tokens == ["expired-token"]
    assert refresh_calls == []


def test_session_refresh_deletes_explicitly_deactivated_account(monkeypatch):
    from services.legacy_engine_bridge import LegacyBridgeError

    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="deleted-refresh@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)

    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        lambda **_kwargs: (_ for _ in ()).throw(
            LegacyBridgeError(
                "RuntimeError: Email OTP validation failed: HTTP 403 "
                "You do not have an account because it has been deleted or deactivated."
            )
        ),
    )

    result = WorkbenchesService().run_account_session_refresh_task(
        account_id,
        action_id="refresh_session_deleted_test",
    )

    assert result["ok"] is False
    assert result["deleted"] is True
    with Session(db_module.engine) as session:
        assert session.get(AccountModel, account_id) is None


def test_manual_session_refresh_returns_safe_metadata(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {
            "registration_proxy_pool": "http://auto-register.example:8080",
            "local_proxy": "http://127.0.0.1:7897",
        },
    )
    WorkbenchesRepository().save_profile(
        "kakao",
        {"registration_proxy_pool": "http://kakao-refill.example:8080"},
    )
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="manual-refresh@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)

    refresh_calls = []

    def fake_refresh(**kwargs):
        refresh_calls.append(kwargs)
        return {
            "access_token": "secret-at",
            "session": "secret-session",
            "session_token": "secret-session-token",
            "cookies": "secret-cookie",
            "driver": "headless_low_traffic",
            "refreshed_at": "2026-08-01T00:00:00Z",
            "token_changed": True,
        }

    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        fake_refresh,
    )
    verification_calls = []

    def fake_verify(_self, verified_account_id):
        verification_calls.append(int(verified_account_id))
        return {
            "ok": True,
            "account_id": int(verified_account_id),
            "email": "manual-refresh@example.com",
            "plan": "plus",
            "plan_name": "Plus",
            "checked_at": "2026-08-01T00:00:01Z",
        }

    monkeypatch.setattr(
        WorkbenchesService,
        "verify_account_subscription",
        fake_verify,
    )

    service = WorkbenchesService()
    response = service.queue_account_session_refresh(account_id)
    from application.tasks import execute_task, get_task

    execute_task(response["task_id"])
    task = get_task(response["task_id"])

    assert response["ok"] is True
    assert response["accepted"] is True
    assert response["account_id"] == account_id
    assert response["email"] == "manual-refresh@example.com"
    assert response["status"] == "started"
    assert task is not None
    assert task["status"] == "succeeded"
    assert task["progress_detail"] == {"current": 1, "total": 1, "label": "1/1"}
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["config"]["registration_proxy_pool"] == (
        "http://auto-register.example:8080"
    )
    assert refresh_calls[0]["config"]["local_proxy"] == "http://127.0.0.1:7897"
    assert verification_calls == [account_id]
    assert task["data"]["items"] == [
        {
            "ok": True,
            "account_id": account_id,
            "email": "manual-refresh@example.com",
            "action_id": response["action_id"],
            "driver": "headless_low_traffic",
            "refreshed_at": "2026-08-01T00:00:00Z",
            "token_changed": True,
            "subscription_verified": True,
            "subscription_error": "",
            "subscription_error_code": "",
            "subscription_checked_at": "2026-08-01T00:00:01Z",
            "plan": "plus",
            "plan_name": "Plus",
            "checked_at": "2026-08-01T00:00:01Z",
            "deleted": False,
        }
    ]
    assert task["data"]["subscription_success"] == 1
    assert task["data"]["subscription_failed"] == 0
    assert task["data"]["plans"] == {"free": 0, "plus": 1, "team": 0}
    status = service.get_account_session_refresh_status(account_id, response["action_id"])
    for _ in range(100):
        if status["status"] in {"succeeded", "failed"}:
            break
        time.sleep(0.01)
        status = service.get_account_session_refresh_status(account_id, response["action_id"])
    assert status == {
        "ok": True,
        "account_id": account_id,
        "email": "manual-refresh@example.com",
        "action_id": response["action_id"],
        "status": "succeeded",
        "message": "Access token/session refreshed; subscription verified: Plus",
        "created_at": status["created_at"],
        "driver": "headless_low_traffic",
        "refreshed_at": "2026-08-01T00:00:00Z",
        "token_changed": True,
        "error_type": "",
        "subscription_verified": True,
        "subscription_error": "",
        "subscription_error_code": "",
        "subscription_checked_at": "2026-08-01T00:00:01Z",
        "plan": "plus",
        "plan_name": "Plus",
    }
    activity = WorkbenchesService().get_account_activity(account_id)
    session_actions = [
        item for item in activity["items"] if item["detail"].get("stage") == "session_refresh"
    ]
    assert [item["level"] for item in session_actions] == ["info", "success"]


def test_session_refresh_keeps_new_at_when_subscription_verification_fails(monkeypatch):
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="refresh-subscription-failed@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)

    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        lambda **_kwargs: {
            "driver": "headless_low_traffic",
            "refreshed_at": "2026-08-01T00:00:00Z",
            "token_changed": True,
        },
    )
    monkeypatch.setattr(
        WorkbenchesService,
        "verify_account_subscription",
        lambda _self, _account_id: (_ for _ in ()).throw(
            SubscriptionVerificationError(
                "ChatGPT rejected the subscription query",
                error_code="forbidden",
            )
        ),
    )

    service = WorkbenchesService()
    response = service.queue_account_session_refresh(account_id)
    from application.tasks import execute_task, get_task

    execute_task(response["task_id"])
    task = get_task(response["task_id"])

    assert task is not None
    assert task["status"] == "succeeded"
    assert task["success"] == 1
    assert task["error_count"] == 1
    assert task["data"]["success"] == 1
    assert task["data"]["failed"] == 0
    assert task["data"]["subscription_success"] == 0
    assert task["data"]["subscription_failed"] == 1
    item = task["data"]["items"][0]
    assert item["ok"] is True
    assert item["subscription_verified"] is False
    assert item["subscription_error_code"] == "forbidden"
    assert "rejected the subscription query" in item["subscription_error"]

    status = service.get_account_session_refresh_status(
        account_id,
        response["action_id"],
    )
    assert status["status"] == "succeeded"
    assert status["subscription_verified"] is False
    assert status["subscription_error_code"] == "forbidden"
    assert status["message"] == (
        "Access token/session refreshed; subscription verification failed"
    )


def test_manual_session_refresh_batch_deduplicates_and_preserves_failures(monkeypatch):
    service = WorkbenchesService()
    with Session(db_module.engine) as session:
        accounts = [
            AccountModel(platform="chatgpt", email=f"batch-refresh-{index}@example.com", password="password")
            for index in range(2)
        ]
        session.add_all(accounts)
        session.commit()
        account_ids = [int(account.id) for account in accounts]

    response = service.queue_account_session_refresh_batch([account_ids[0], account_ids[1], account_ids[0], 0, 999999])

    assert response["total"] == 3
    assert response["accepted"] == 2
    assert response["already_running"] == 0
    assert response["failed"] == 1
    assert [item["account_id"] for item in response["items"]] == [*account_ids, 999999]
    assert response["items"][-1]["status"] == "failed"


def test_manual_session_refresh_runs_multiple_accounts_concurrently(monkeypatch):
    with Session(db_module.engine) as session:
        accounts = [
            AccountModel(platform="chatgpt", email=f"parallel-{index}@example.com", password="password")
            for index in range(2)
        ]
        session.add_all(accounts)
        session.commit()
        account_ids = [int(account.id) for account in accounts]

    barrier = threading.Barrier(2, timeout=3)
    started: list[int] = []
    started_lock = threading.Lock()

    def fake_refresh(**kwargs):
        with started_lock:
            started.append(int(kwargs["account_id"]))
        barrier.wait()
        return {
            "driver": "headless_low_traffic",
            "refreshed_at": "2026-08-01T00:00:00Z",
            "token_changed": True,
        }

    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        fake_refresh,
    )
    monkeypatch.setattr(
        WorkbenchesService,
        "verify_account_subscription",
        lambda _self, verified_account_id: {
            "ok": True,
            "account_id": int(verified_account_id),
            "plan": "free",
            "plan_name": "Free",
            "checked_at": "2026-08-01T00:00:01Z",
        },
    )

    service = WorkbenchesService()
    first = service.queue_account_session_refresh_batch(account_ids)
    first_items = {int(item["account_id"]): item for item in first["items"]}
    duplicate = service.queue_account_session_refresh(account_ids[0])

    assert duplicate["already_running"] is True
    assert duplicate["action_id"] == first_items[account_ids[0]]["action_id"]
    from application.tasks import execute_task

    execute_task(first_items[account_ids[0]]["task_id"])
    terminal = {}
    for _ in range(200):
        terminal = {
            account_id: service.get_account_session_refresh_status(account_id, first_items[account_id]["action_id"])
            for account_id in account_ids
        }
        if all(item["status"] in {"succeeded", "failed"} for item in terminal.values()):
            break
        time.sleep(0.01)

    assert set(started) == set(account_ids)
    assert all(item["status"] == "succeeded" for item in terminal.values())


def test_export_line_backfills_mailbox_material_and_uses_five_field_order(monkeypatch):
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="export-line@outlook.com",
            password="chatgpt-password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        session.add(
            AccountCredentialModel(
                account_id=int(account.id),
                scope="platform",
                provider_name="chatgpt",
                credential_type="token",
                key="access_token",
                value="chatgpt-access-token",
                is_primary=True,
            )
        )
        session.commit()
        account_id = int(account.id)

    def fake_bridge_run(operation, **kwargs):
        assert operation == "email.pool-material"
        assert kwargs["input_data"]["email"] == "export-line@outlook.com"
        return {
            "ok": True,
            "material": {
                "source": "outlook",
                "email": "export-line@outlook.com",
                "password": "mail-password",
                "client_id": "client-id",
                "refresh_token": "mail-refresh-token",
            },
        }

    monkeypatch.setattr(
        "application.workbench_pipeline.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    response = WorkbenchesService().get_account_export_line(account_id)

    assert response["field_count"] == 5
    assert response["line"].split("----") == [
        "export-line@outlook.com",
        "mail-password",
        "client-id",
        "mail-refresh-token",
        "chatgpt-access-token",
    ]
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
        mailbox = next(
            item
            for item in graph["provider_accounts"]
            if item["provider_type"] == "mailbox"
        )
        assert mailbox["credentials"]["refresh_token"] == "mail-refresh-token"
