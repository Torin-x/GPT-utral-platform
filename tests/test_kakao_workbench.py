from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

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


def test_kakao_config_uses_customer_api_and_preserves_proxy_allocation():
    repository = FakeCursorRepository()
    config = canonical_kakao_config(
        {
            "kakao_kr_proxy_pool": "\n".join(_proxy("kr", index) for index in range(14)),
            "kakao_vn_proxy_pool": "\n".join(_proxy("vn", index) for index in range(4)),
            "kakao_approve_workers": 4,
            "api_payment": {
                "enabled": True,
                "code": "AAAA-BBBB-CCCC-DDDD",
                "api_key": "obsolete-key",
                "base_url": "http://kakao.sunny1023.tech",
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
    assert assignments[0]["kakao_kr_proxy_pool"].splitlines()[0] == _proxy("kr", 0)
    assert assignments[1]["kakao_kr_proxy_pool"].splitlines()[0] == _proxy("kr", 5)
    assert usage["channel"]["nodes_per_account"] == 5
    assert config["api_payment"]["cdk_pool"] == "AAAA-BBBB-CCCC-DDDD"
    assert config["api_payment"]["base_url"] == "https://upi.i7wap.xyz"
    assert "api_key" not in config["api_payment"]


def test_kakao_cdk_claims_are_unique_across_concurrent_callers():
    repository = WorkbenchesRepository()
    codes = [f"CODE-{index:04d}" for index in range(6)]
    profile = repository.save_profile(
        "kakao",
        {"api_payment": {"enabled": True, "cdk_pool": "\n".join(codes)}},
    )
    profile_id = int(profile["id"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        claimed = list(pool.map(lambda _index: repository.claim_kakao_cdk(profile_id), range(6)))

    assert set(claimed) == set(codes)
    assert repository.claim_kakao_cdk(profile_id) is None
    for code in claimed:
        repository.release_kakao_cdk(profile_id, str(code or ""))


def test_kakao_cdk_can_be_reused_after_remote_order_finishes():
    repository = WorkbenchesRepository()
    code = "REUSABLE-CDK"
    profile = repository.save_profile(
        "kakao",
        {"api_payment": {"enabled": True, "cdk_pool": code}},
    )
    profile_id = int(profile["id"])

    assert repository.claim_kakao_cdk(profile_id) == code
    assert repository.claim_kakao_cdk(profile_id) is None
    repository.release_kakao_cdk(profile_id, code)
    assert repository.claim_kakao_cdk(profile_id) == code
    repository.release_kakao_cdk(profile_id, code)


def test_service_routes_kr_pool_to_full_me_preflight(monkeypatch):
    WorkbenchesRepository().save_profile(
        "kakao",
        {"kakao_outer_proxy": "http://127.0.0.1:7890"},
    )
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="preflight@example.com",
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
                value="preflight-at",
                is_primary=True,
            )
        )
        session.commit()

    captured = {}

    def fake_preflight(pool, **kwargs):
        captured["pool"] = pool
        captured.update(kwargs)
        return {
            "ok": True,
            "total_pool": 2,
            "total": 2,
            "success_count": 2,
            "failure_count": 0,
            "removed_count": 0,
            "cleaned_proxy_pool": pool,
            "results": [],
        }

    monkeypatch.setattr(
        "workbenches.kakao_proxy_preflight.preflight_kakao_proxy_pool",
        fake_preflight,
    )

    result = WorkbenchesService().test_proxy_pool(
        {
            "proxy_pool": "kr-1\nkr-2",
            "kind": "kakao_kr",
            "full_scan": True,
            "concurrency": 32,
        }
    )

    assert captured["role"] == "checkout"
    assert captured["access_token"] == "preflight-at"
    assert captured["access_tokens"] == [("preflight-at", "preflight@example.com")]
    assert captured["outer_proxy"] == "http://127.0.0.1:7890"
    assert captured["sample_size"] is None
    assert captured["concurrency"] == 3
    assert result["token_account"] == "preflight@example.com"
    assert result["full_scan"] is True


def test_customer_api_submits_local_link_in_ready_link_mode():
    from workbenches.kakao_open_api import submit_order

    captured = {}

    class Response:
        status_code = 201

        def json(self):
            return {
                "data": {
                    "order": {
                        "id": "order-123",
                        "orderNo": "KK-123",
                        "status": "PENDING",
                    },
                    "customerToken": "customer-token",
                    "pollUrl": "/api/v1/customer/orders/order-123",
                }
            }

    class Client:
        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = submit_order(
        "secret-access-token",
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        cdk_key="AAAA-BBBB-CCCC-DDDD",
        api_base="http://kakao.sunny1023.tech",
        session=Client(),
    )

    assert captured["url"] == "https://upi.i7wap.xyz/api/v1/customer/orders"
    assert captured["json"] == {
        "channel": "KAKAO_KK",
        "mode": "READY_LINK",
        "access_token": "secret-access-token",
        "payment_url": "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        "payment_method": "kakao_pay",
    }
    assert "productType" not in captured["json"]
    assert captured["headers"]["X-CDK-Key"] == "AAAA-BBBB-CCCC-DDDD"
    assert result["order_id"] == "order-123"
    assert "secret-access-token" not in json.dumps(result)
    assert "AAAA-BBBB-CCCC-DDDD" not in json.dumps(result)


def test_customer_api_polls_with_customer_token():
    from workbenches.kakao_open_api import get_order

    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "data": {
                    "id": "order-123",
                    "status": "COMPLETED",
                    "subscription": {"status": "PLUS"},
                }
            }

    class Client:
        def get(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = get_order(
        "order-123",
        customer_token="customer-token",
        poll_url="/api/v1/customer/orders/order-123",
        session=Client(),
    )

    assert captured["headers"]["Authorization"] == "Bearer customer-token"
    assert result["subscription"]["status"] == "PLUS"


def test_local_link_is_paid_by_customer_api_and_cdk_is_released_after_plus(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    calls = []
    updates = []

    class Repository:
        def update_item(self, *_args, **kwargs):
            updates.append(kwargs)

        def record_kakao_cdk_usage(self, *_args, **kwargs):
            calls.append(("record", kwargs["outcome"]))

        def consume_kakao_cdks(self, _profile_id, codes):
            raise AssertionError("Plus success consumes one server-side use, not the whole CDK")

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    monkeypatch.setattr(
        kakao_open_api,
        "submit_order",
        lambda token, link, **kwargs: calls.append(
            ("submit", token, link, kwargs["cdk_key"])
        )
        or {
            "order_id": "order-1",
            "order_no": "KK-1",
            "status": "PENDING",
            "customer_token": "customer-token",
            "poll_url": "/api/v1/customer/orders/order-1",
        },
    )
    statuses = iter(
        [
            {"status": "PENDING", "subscription": {"status": "IDLE"}},
            {"status": "COMPLETED", "subscription": {"status": "PLUS"}},
        ]
    )
    monkeypatch.setattr(kakao_open_api, "get_order", lambda *_args, **_kwargs: next(statuses))
    monkeypatch.setattr(pipeline, "_mark_account_plus", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)

    released = []
    result = pipeline._run_kakao_customer_api_flow(
        profile_id=1,
        run_id="run-1",
        run_item_id=10,
        account_id=20,
        email="local-link@example.com",
        token="AT",
        link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        config={
            "api_payment": {
                "enabled": True,
                "cdk_pool": "AAAA-BBBB-CCCC-DDDD",
                "poll_interval": 1,
            }
        },
        final_result={},
        repository=Repository(),
        logger=Logger(),
        claim_cdk=lambda: "AAAA-BBBB-CCCC-DDDD",
        release_cdk=released.append,
    )

    assert calls[0] == (
        "submit",
        "AT",
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        "AAAA-BBBB-CCCC-DDDD",
    )
    assert released == ["AAAA-BBBB-CCCC-DDDD"]
    assert result["mode"] == "READY_LINK"
    assert result["plus_confirmed"] is True
    assert all(update.get("stage") != "subscription_cancel" for update in updates)


def test_failed_customer_order_releases_cdk_without_consuming(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    released = []

    class Repository:
        def update_item(self, *_args, **_kwargs):
            return None

        def record_kakao_cdk_usage(self, *_args, **_kwargs):
            return None

        def consume_kakao_cdks(self, *_args, **_kwargs):
            raise AssertionError("failed orders must not consume a CDK")

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    monkeypatch.setattr(
        kakao_open_api,
        "submit_order",
        lambda *_args, **_kwargs: {
            "order_id": "order-failed",
            "status": "PENDING",
            "customer_token": "customer-token",
            "poll_url": "/api/v1/customer/orders/order-failed",
        },
    )
    monkeypatch.setattr(
        kakao_open_api,
        "get_order",
        lambda *_args, **_kwargs: {
            "status": "FAILED",
            "problemReason": "payment rejected",
            "subscription": {"status": "IDLE"},
        },
    )

    with pytest.raises(RuntimeError, match="payment rejected"):
        pipeline._run_kakao_customer_api_flow(
            profile_id=1,
            run_item_id=10,
            account_id=None,
            token="AT",
            link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
            config={"api_payment": {"cdk_pool": "AAAA-BBBB-CCCC-DDDD"}},
            final_result={},
            repository=Repository(),
            logger=Logger(),
            claim_cdk=lambda: "AAAA-BBBB-CCCC-DDDD",
            release_cdk=released.append,
        )

    assert released == ["AAAA-BBBB-CCCC-DDDD"]


def test_customer_api_401_retires_rejected_cdk(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    calls = []

    class Repository:
        def update_item(self, *_args, **_kwargs):
            return None

        def record_kakao_cdk_usage(self, *_args, **kwargs):
            calls.append(("record", kwargs["outcome"]))

        def consume_kakao_cdks(self, _profile_id, codes):
            calls.append(("retire", list(codes)))
            return {"removed": 1, "remaining": 0, "used": 1, "revision": 2}

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    monkeypatch.setattr(
        kakao_open_api,
        "submit_order",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            kakao_open_api.KakaoOpenApiError(
                "unauthorized",
                "CDK rejected",
                status_code=401,
            )
        ),
    )

    with pytest.raises(kakao_open_api.KakaoOpenApiError, match="CDK rejected"):
        pipeline._run_kakao_customer_api_flow(
            profile_id=1,
            run_item_id=10,
            account_id=None,
            token="AT",
            link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
            config={"api_payment": {"cdk_pool": "AAAA-BBBB-CCCC-DDDD"}},
            final_result={},
            repository=Repository(),
            logger=Logger(),
            claim_cdk=lambda: "AAAA-BBBB-CCCC-DDDD",
        )

    assert ("retire", ["AAAA-BBBB-CCCC-DDDD"]) in calls
    assert ("record", "cdk_rejected") in calls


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
        action_history = overview.get_summary()["account_action_history"]
        assert [item["status"] for item in action_history] == ["started", "succeeded"]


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
