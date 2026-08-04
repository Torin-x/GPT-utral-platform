from __future__ import annotations

import json

import pytest
from sqlmodel import Session

from application.workbenches import WorkbenchesService
from core import db as db_module
from core.db import AccountCredentialModel, AccountModel
from infrastructure.workbenches_repository import WorkbenchesRepository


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
        '{"accessToken":"secret-access-token","expires":"2026-08-30"}',
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        cdk_key="AAAA-BBBB-CCCC-DDDD",
        api_base="http://legacy.example",
        session=Client(),
    )

    assert captured["url"] == "https://customer.i7wap.xyz/api/v1/customer/orders"
    assert captured["json"] == {
        "channel": "KAKAO_KK",
        "mode": "READY_LINK",
        "session_cookie": '{"accessToken":"secret-access-token","expires":"2026-08-30"}',
        "payment_url": "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        "payment_method": "kakao_pay",
    }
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


def test_customer_api_retries_502_after_confirming_no_order(monkeypatch):
    from workbenches import kakao_open_api

    class Response:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class Client:
        def __init__(self):
            self.posts = 0

        def post(self, *_args, **_kwargs):
            self.posts += 1
            if self.posts == 1:
                return Response(502, {})
            return Response(
                201,
                {
                    "data": {
                        "order": {"id": "order-retried", "status": "PENDING"},
                        "customerToken": "customer-token",
                    }
                },
            )

        def get(self, *_args, **_kwargs):
            return Response(200, {"data": {"items": []}})

    client = Client()
    monkeypatch.setattr(kakao_open_api.time, "sleep", lambda _seconds: None)
    result = kakao_open_api.submit_order(
        '{"accessToken":"AT"}',
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        cdk_key="AAAA-BBBB-CCCC-DDDD",
        account_email="retry@example.com",
        session=client,
    )

    assert client.posts == 2
    assert result["order_id"] == "order-retried"
    assert result["recovered"] is False


def test_customer_api_recovers_order_created_behind_502(monkeypatch):
    from workbenches import kakao_open_api

    class Response:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class Client:
        def post(self, *_args, **_kwargs):
            return Response(502, {})

        def get(self, *_args, **_kwargs):
            return Response(
                200,
                {
                    "data": {
                        "items": [
                            {
                                "id": "order-recovered",
                                "orderNo": "KK-RECOVERED",
                                "status": "ASSIGNED",
                                "channel": "KAKAO_KK",
                                "mode": "READY_LINK",
                                "email": "recover@example.com",
                                "createdAt": "2099-01-01T00:00:00.000Z",
                            }
                        ]
                    }
                },
            )

    monkeypatch.setattr(kakao_open_api.time, "sleep", lambda _seconds: None)
    result = kakao_open_api.submit_order(
        '{"accessToken":"AT"}',
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        cdk_key="AAAA-BBBB-CCCC-DDDD",
        account_email="recover@example.com",
        session=Client(),
    )

    assert result["order_id"] == "order-recovered"
    assert result["customer_token"] == ""
    assert result["recovered"] is True


def test_customer_api_polls_recovered_order_with_cdk():
    from workbenches.kakao_open_api import get_order_by_cdk

    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "data": {
                    "items": [
                        {
                            "id": "order-recovered",
                            "status": "COMPLETED",
                            "subscription": {"status": "VERIFIED", "plan": "plus"},
                        }
                    ]
                }
            }

    class Client:
        def get(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = get_order_by_cdk(
        "order-recovered",
        cdk_key="AAAA-BBBB-CCCC-DDDD",
        session=Client(),
    )

    assert captured["headers"]["X-CDK-Key"] == "AAAA-BBBB-CCCC-DDDD"
    assert result["subscription"] == {"status": "VERIFIED", "plan": "plus"}


def test_cdk_usage_keeps_separate_records_for_reused_key():
    repository = WorkbenchesRepository()
    profile = repository.save_profile(
        "kakao",
        {"api_payment": {"enabled": True, "cdk_pool": "REUSABLE-CDK"}},
    )
    profile_id = int(profile["id"])

    for run_item_id in (101, 102):
        repository.record_kakao_cdk_usage(
            profile_id,
            "REUSABLE-CDK",
            outcome="plus_confirmed",
            run_id="run-ready-link",
            run_item_id=run_item_id,
            account_id=run_item_id,
            email=f"account-{run_item_id}@example.com",
        )

    saved = repository.get_profile_by_id(profile_id)
    records = saved["config"]["api_payment"]["cdk_usage_records"]
    assert [record["run_item_id"] for record in records] == [101, 102]


def test_local_link_is_paid_and_cdk_is_released_after_plus(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    calls = []
    updates = []

    class Repository:
        def update_item(self, *_args, **kwargs):
            updates.append(kwargs)

        def record_kakao_cdk_usage(self, *_args, **kwargs):
            calls.append(("record", kwargs["outcome"]))

        def consume_kakao_cdks(self, _profile_id, _codes):
            raise AssertionError("successful orders must not retire a reusable CDK")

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
    flow_order = []
    monkeypatch.setattr(
        pipeline,
        "_refresh_chatgpt_session_headless",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("weak recheck must not refresh the ChatGPT session")
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "_verify_upi_subscription",
        lambda **kwargs: flow_order.append(f"verify:{kwargs['token']}") or {
            "plan": "plus",
            "source": "access_token",
        },
    )

    released = []
    result = pipeline._run_kakao_customer_api_flow(
        profile_id=1,
        run_id="run-1",
        run_item_id=10,
        account_id=20,
        email="local-link@example.com",
        session_cookie='{"accessToken":"AT"}',
        link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {"cdk_pool": "AAAA-BBBB-CCCC-DDDD", "poll_interval": 1},
        },
        final_result={},
        repository=Repository(),
        logger=Logger(),
        claim_cdk=lambda: "AAAA-BBBB-CCCC-DDDD",
        release_cdk=released.append,
    )

    assert calls[0] == (
        "submit",
        '{"accessToken":"AT"}',
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        "AAAA-BBBB-CCCC-DDDD",
    )
    assert released == ["AAAA-BBBB-CCCC-DDDD"]
    assert result["mode"] == "READY_LINK"
    assert result["plus_confirmed"] is True
    assert result["recheck_mode"] == "weak"
    assert result["plus_sources"] == ["customer_api", "access_token"]
    assert "session_refresh" not in result
    assert flow_order == ["verify:AT"]
    assert all(update.get("stage") != "subscription_cancel" for update in updates)


def test_failed_customer_order_releases_cdk_without_retiring(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_open_api

    released = []

    class Repository:
        def update_item(self, *_args, **_kwargs):
            return None

        def record_kakao_cdk_usage(self, *_args, **_kwargs):
            return None

        def consume_kakao_cdks(self, *_args, **_kwargs):
            raise AssertionError("failed orders must not retire a CDK")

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
            session_cookie='{"accessToken":"AT"}',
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
            session_cookie='{"accessToken":"AT"}',
            link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
            config={"api_payment": {"cdk_pool": "AAAA-BBBB-CCCC-DDDD"}},
            final_result={},
            repository=Repository(),
            logger=Logger(),
            claim_cdk=lambda: "AAAA-BBBB-CCCC-DDDD",
        )

    assert ("retire", ["AAAA-BBBB-CCCC-DDDD"]) in calls
    assert ("record", "cdk_rejected") in calls


def test_service_routes_kr_pool_to_me_preflight(monkeypatch):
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
    assert captured["access_tokens"] == [("preflight-at", "preflight@example.com")]
    assert captured["outer_proxy"] == "http://127.0.0.1:7890"
    assert captured["sample_size"] is None
    assert captured["concurrency"] == 20
    assert result["token_account"] == "preflight@example.com"
    assert result["full_scan"] is True


@pytest.mark.parametrize(
    ("kind", "expected_country"),
    [("direct_card_us", "US"), ("direct_card_ph", "PH")],
)
def test_service_routes_direct_card_pool_to_country_preflight(
    monkeypatch,
    kind,
    expected_country,
):
    captured = {}

    def fake_preflight(pool, **kwargs):
        captured["pool"] = pool
        captured.update(kwargs)
        return {
            "ok": True,
            "total": 1,
            "success_count": 1,
            "failure_count": 0,
            "results": [],
        }

    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )
    monkeypatch.setattr(
        "workbenches.kakao_proxy_preflight.preflight_kakao_proxy_pool",
        fake_preflight,
    )

    result = WorkbenchesService().test_proxy_pool(
        {
            "proxy_pool": "http://user:pass@proxy.example:8080",
            "kind": kind,
            "full_scan": True,
        }
    )

    assert result["ok"] is True
    assert captured["role"] == "promotion"
    assert captured["expected_country"] == expected_country
    assert captured["access_token"] == ""
    assert captured["access_tokens"] == []
    assert captured["outer_proxy"] == "http://127.0.0.1:7890"


def test_proxy_pool_event_stream_reports_progress_before_completion(monkeypatch):
    service = WorkbenchesService()

    def fake_test_proxy_pool(_payload, *, progress_callback=None):
        assert progress_callback is not None
        progress_callback(
            {
                "completed": 1,
                "total": 2,
                "success_count": 1,
                "failure_count": 0,
                "concurrency": 20,
                "elapsed_ms": 25,
            }
        )
        progress_callback(
            {
                "completed": 2,
                "total": 2,
                "success_count": 1,
                "failure_count": 1,
                "concurrency": 20,
                "elapsed_ms": 50,
            }
        )
        return {"ok": False, "total": 2, "success_count": 1, "failure_count": 1}

    monkeypatch.setattr(service, "test_proxy_pool", fake_test_proxy_pool)

    events = list(service.test_proxy_pool_events({"kind": "kakao_vn"}))

    assert [event["type"] for event in events] == [
        "progress",
        "progress",
        "completed",
    ]
    assert events[0]["completed"] == 1
    assert events[1]["completed"] == 2
    assert events[2]["result"]["failure_count"] == 1


def test_proxy_pool_progress_endpoint_streams_ndjson(client, monkeypatch):
    from api import workbenches as workbenches_api

    monkeypatch.setattr(
        workbenches_api.service,
        "test_proxy_pool_events",
        lambda _payload: iter(
            [
                {
                    "type": "progress",
                    "completed": 1,
                    "total": 2,
                    "success_count": 1,
                    "failure_count": 0,
                    "concurrency": 20,
                    "elapsed_ms": 25,
                },
                {
                    "type": "completed",
                    "result": {
                        "ok": True,
                        "total": 2,
                        "success_count": 2,
                        "failure_count": 0,
                    },
                },
            ]
        ),
    )

    response = client.post(
        "/api/workbenches/upi/proxy-test/stream",
        json={
            "proxy_pool": "proxy-1\nproxy-2",
            "kind": "kakao_vn",
            "full_scan": True,
            "concurrency": 20,
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in response.text.splitlines() if line]
    assert [event["type"] for event in events] == ["progress", "completed"]
    assert events[0]["concurrency"] == 20
    assert events[1]["result"]["success_count"] == 2
