from __future__ import annotations


def test_payment_link_api_submits_documented_payload():
    from workbenches.kakao_payment_link_api import submit_payment_link

    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "ok": True,
                "submitted_count": 1,
                "submissions": [{"id": "submission-123", "state": "queued"}],
                "remaining": 9,
                "capacity": 10,
                "queued_count": 1,
            }

    class Client:
        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = submit_payment_link(
        "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        submit_cdk="PAYMENT-CDK-1234",
        api_base="https://ignored.example",
        session=Client(),
    )

    assert captured["url"] == (
        "https://kakao.546789.shop/api/v1/payment-links/submit"
    )
    assert captured["json"] == {
        "submit_cdk": "PAYMENT-CDK-1234",
        "payment_url": "https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
    }
    assert result["submission_id"] == "submission-123"
    assert result["state"] == "queued"


def test_payment_link_api_reads_documented_terminal_state():
    from workbenches.kakao_payment_link_api import get_submission_status

    captured = {}

    class Response:
        status_code = 200

        def json(self):
            return {
                "items": [
                    {
                        "id": "submission-123",
                        "state": "completed",
                        "workstation_id": "kakao7",
                        "completed_at": 1785430100,
                    }
                ]
            }

    class Client:
        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    result = get_submission_status("submission-123", session=Client())

    assert captured["url"] == (
        "https://kakao.546789.shop/api/payment-submissions/status"
    )
    assert captured["json"] == {"ids": ["submission-123"]}
    assert result["state"] == "completed"
    assert result["workstation_id"] == "kakao7"


def test_kakao_config_keeps_provider_cdk_pools_separate():
    from workbenches.kakao_config import canonical_kakao_config

    config = canonical_kakao_config(
        {
            "api_payment": {
                "enabled": True,
                "provider": "payment_link_api",
                "cdk_pool": "CUSTOMER-CDK",
                "payment_link_cdk_pool": "PAYMENT-CDK",
            }
        }
    )

    payment = config["api_payment"]
    assert payment["provider"] == "payment_link_api"
    assert payment["cdk_pool"] == "CUSTOMER-CDK"
    assert payment["payment_link_cdk_pool"] == "PAYMENT-CDK"
    assert payment["base_url"] == "https://customer.i7wap.xyz"
    assert payment["payment_link_base_url"] == "https://kakao.546789.shop"
    assert payment["plus_recheck_mode"] == "weak"

    strong = canonical_kakao_config(
        {"api_payment": {"plus_recheck_mode": "strong"}}
    )
    assert strong["api_payment"]["plus_recheck_mode"] == "strong"


def test_repository_claims_cdk_from_selected_provider_pool():
    from infrastructure.workbenches_repository import WorkbenchesRepository

    repository = WorkbenchesRepository()
    profile = repository.save_profile(
        "kakao",
        {
            "api_payment": {
                "cdk_pool": "CUSTOMER-CDK",
                "payment_link_cdk_pool": "PAYMENT-CDK",
            }
        },
    )

    assert repository.claim_kakao_cdk(profile["id"]) == "CUSTOMER-CDK"
    assert (
        repository.claim_kakao_cdk(profile["id"], provider="payment_link_api")
        == "PAYMENT-CDK"
    )


def test_payment_link_flow_uses_non_blocking_weak_recheck_after_completed(monkeypatch):
    from application import workbench_pipeline as pipeline
    from workbenches import kakao_payment_link_api

    statuses = iter(
        [
            {
                "id": "submission-123",
                "state": "queued",
                "queue_position": 2,
            },
            {
                "id": "submission-123",
                "state": "completed",
                "workstation_id": "kakao7",
                "completed_at": 1785430100,
            },
        ]
    )
    monkeypatch.setattr(
        kakao_payment_link_api,
        "submit_payment_link",
        lambda *_args, **_kwargs: {
            "submission_id": "submission-123",
            "state": "queued",
            "queue_position": 2,
        },
    )
    monkeypatch.setattr(
        kakao_payment_link_api,
        "get_submission_status",
        lambda *_args, **_kwargs: next(statuses),
    )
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
            "plan": "free",
            "source": "access_token",
            "checked_at": "2026-08-01T08:00:00Z",
        },
    )
    monkeypatch.setattr(pipeline.time, "sleep", lambda _seconds: None)

    class Repository:
        def __init__(self):
            self.updates = []
            self.records = []

        def update_item(self, item_id, **kwargs):
            self.updates.append((item_id, kwargs))

        def record_kakao_cdk_usage(self, _profile_id, code, **kwargs):
            self.records.append((code, kwargs))

    class Logger:
        def log(self, *_args, **_kwargs):
            return None

        def is_cancel_requested(self):
            return False

    repository = Repository()
    final_result = {}
    state = pipeline._run_kakao_payment_link_api_flow(
        profile_id=7,
        run_id="run-1",
        run_item_id=11,
        account_id=42,
        email="account@example.com",
        token="access-token",
        link="https://pay.nicepay.co.kr/v1/checkout/pay/local-link",
        config={
            "registration_proxy_pool": "http://register.example:8080",
            "api_payment": {
                "provider": "payment_link_api",
                "payment_link_cdk_pool": "PAYMENT-CDK-1234",
                "payment_link_poll_interval": 1,
                "plus_verify_timeout": 5,
                "plus_verify_interval": 1,
            }
        },
        final_result=final_result,
        repository=repository,
        logger=Logger(),
    )

    assert state["provider"] == "payment_link_api"
    assert state["status"] == "completed"
    assert state["plus_confirmed"] is True
    assert state["recheck_mode"] == "weak"
    assert state["plus_sources"] == ["payment_link_api"]
    assert "session_refresh" not in state
    assert state["postcheck"]["verified"] is False
    assert state["postcheck"]["plan"] == "free"
    assert flow_order == ["verify:access-token"]
    assert repository.records[-1][1]["outcome"] == "plus_confirmed"
    assert repository.records[-1][1]["provider"] == "payment_link_api"
    assert any(update.get("stage") == "plus_recheck" for _, update in repository.updates)
