from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path

import pytest
from sqlmodel import Session

from application.workbenches import WorkbenchesService
from core import db as db_module
from core.account_graph import load_account_graphs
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
    assert config["api_payment"]["poll_interval"] == 15


def test_kakao_open_api_submits_session_without_exposing_token_in_result():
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
        session=Client(),
    )

    assert captured["url"].endswith("/api/redeem/open/redeem")
    assert json.loads(captured["json"]["session"]) == {
        "accessToken": "secret-access-token"
    }
    assert result["cancel_job_id"] == "job-123"
    assert "secret-access-token" not in json.dumps(result)


def test_failed_kakao_submit_does_not_move_cdk_to_used_pool(monkeypatch):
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


def test_kakao_waits_for_explicit_terminal_callback_without_total_timeout(monkeypatch):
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
        lambda **_kwargs: {"plan": "free", "source": "subscriptions"},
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
    assert result["cancellation_confirmed"] is True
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

    def fake_bridge_run(operation, **kwargs):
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
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        cancellation = overview.get_summary()["subscription_cancellation"]
        assert cancellation["status"] == "cancelled"
        assert cancellation["will_renew"] is False
    directory = WorkbenchesService().list_accounts(page=1, page_size=20)
    item = next(entry for entry in directory["items"] if entry["id"] == account_id)
    assert item["subscription_cancellation"]["will_renew"] is False


def test_manual_subscription_verification_persists_plan(monkeypatch):
    WorkbenchesRepository().save_profile(
        "kakao",
        {"registration_proxy_pool": "http://register.example:8080"},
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
            "http://register.example:8080"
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
