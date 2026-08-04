from __future__ import annotations

import base64
import json
import time
from contextlib import contextmanager

import pytest
from fastapi import HTTPException, Request

from extensions.direct_card.flow import validate_payload
from extensions.direct_card.service import DirectCardTaskService, safe_error


def _b64(payload: dict) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    ).decode("ascii").rstrip("=")


def token(email: str = "direct@example.com", account_id: str = "acct_direct") -> str:
    return ".".join(
        [
            _b64({"alg": "none", "typ": "JWT"}),
            _b64(
                {
                    "exp": 4102444800,
                    "https://api.openai.com/profile": {"email": email},
                    "https://api.openai.com/auth": {
                        "chatgpt_account_id": account_id
                    },
                }
            ),
            "signature",
        ]
    )


def link_only_payload(email: str = "direct@example.com") -> dict:
    return {
        "access_token": token(email),
        "flow_mode": "link_only",
        "promo_proxy_pool": ["127.0.0.2:8080"],
    }


def test_info_exposes_isolated_capabilities():
    info = DirectCardTaskService().info()

    assert info["isolated_runtime"] is True
    assert info["project_database"] is False
    assert info["raw_card_data_on_server"] is False
    assert info["aligned_batch_limit"] == 50
    assert info["max_active_tasks"] == 100
    assert info["proxy_regions"] == {
        "bind_payment": {
            "country": "US",
            "currency": "USD",
            "fingerprint_region": "US",
        },
        "link_extraction": {"country": "PH", "currency": "PHP"},
    }
    assert info["modes"] == ["full", "bind_only", "link_pay", "link_only"]


def test_safe_error_redacts_sensitive_values():
    error = safe_error(
        "access_token=secret-token payment_method=pm_secret cvc=123 "
        "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.signature "
        "http://proxy-user:proxy-pass@proxy.example:8080 failed "
        '{"client_secret": "seti_fixture_secret_value", "card_cvv": "456"} '
        "proxy=plain-user:plain-pass@proxy.example:8081 pm_brows…ture"
    )

    assert "secret-token" not in error
    assert "pm_secret" not in error
    assert "123" not in error
    assert "proxy-user" not in error
    assert "proxy-pass" not in error
    assert "seti_fixture_secret_value" not in error
    assert "456" not in error
    assert "plain-user" not in error
    assert "plain-pass" not in error
    assert "brows" not in error
    assert "ture" not in error
    assert "eyJ" not in error


@pytest.mark.parametrize("mode", ["full", "bind_only", "link_pay"])
def test_card_modes_require_both_proxy_pools_and_payment_method(mode):
    payload = {
        "access_token": token(),
        "flow_mode": mode,
        "bind_proxy_pool": ["bind.example:8080"],
        "promo_proxy_pool": ["promo.example:8081"],
        "payment_method_id": "pm_direct_fixture",
        "billing": {
            "name": "Direct Fixture",
            "line1": "1 Test Street",
            "city": "Wilmington",
            "state": "DE",
            "postal_code": "19801",
            "country": "US",
        },
    }

    validated = validate_payload(payload)

    assert validated["flow_mode"] == mode
    assert validated["payment_method_id"] == "pm_direct_fixture"
    assert validated["bind_pool"][0] == "http://bind.example:8080"
    assert validated["promo_pool"][0] == "http://promo.example:8081"


def test_link_only_does_not_require_card_or_bind_proxy():
    validated = validate_payload(link_only_payload())

    assert validated["flow_mode"] == "link_only"
    assert validated["payment_method_id"] == ""
    assert validated["bind_pool"] == []
    assert validated["promo_pool"] == ["http://127.0.0.2:8080"]


def test_link_only_flow_returns_after_checkout_extraction(monkeypatch):
    from extensions.direct_card import flow

    checkout = {
        "ok": True,
        "checkout_id": "oaics_direct_fixture",
        "processor_entity": "openai_llc",
        "_publishable_key": "pk_test_direct",
        "url": "https://example.test/checkout/direct",
    }
    monkeypatch.setattr(flow, "_attach_fingerprint", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(flow, "_take_preflight", lambda _ctx: None)
    monkeypatch.setattr(flow, "_extract_checkout", lambda *_args, **_kwargs: checkout)

    def unexpected_payment(*_args, **_kwargs):
        raise AssertionError("link_only must not call the card payment flow")

    monkeypatch.setattr(flow, "run_card_payment", unexpected_payment)

    result = flow.run_flow(link_only_payload())

    assert result["ok"] is True
    assert result["payment_flow"] == "standalone-http-link-only"
    assert result["checkout_link"] == checkout["url"]


def test_card_flow_rotates_bind_proxy_after_transport_failure(monkeypatch):
    from extensions.direct_card import flow

    checkout = {
        "ok": True,
        "checkout_id": "oaics_direct_fixture",
        "processor_entity": "openai_llc",
        "_publishable_key": "pk_test_direct",
        "url": "https://example.test/checkout/direct",
    }
    calls: list[str] = []

    monkeypatch.setattr(flow, "_attach_fingerprint", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(flow, "_take_preflight", lambda _ctx: checkout)

    @contextmanager
    def passthrough_proxy(proxy, **_kwargs):
        yield proxy

    monkeypatch.setattr(flow, "routed_proxy", passthrough_proxy)

    def fake_payment(_config, *, proxy, **_kwargs):
        calls.append(proxy)
        if len(calls) == 1:
            raise RuntimeError("proxy connect failed")
        return {
            "ok": True,
            "checkout_id": "oaics_direct_fixture",
            "processor_entity": "openai_llc",
            "card_last4": "4242",
            "setup_status": "succeeded",
        }

    monkeypatch.setattr(flow, "run_card_payment", fake_payment)
    payload = {
        "access_token": token(),
        "flow_mode": "bind_only",
        "bind_proxy_pool": [
            "http://bind-one.example:8080",
            "http://bind-two.example:8080",
        ],
        "promo_proxy_pool": ["http://promo.example:8081"],
        "payment_method_id": "pm_direct_fixture",
        "card_last4": "4242",
        "billing": {
            "name": "Direct Fixture",
            "line1": "1 Test Street",
            "city": "Wilmington",
            "state": "DE",
            "postal_code": "19801",
            "country": "US",
        },
    }

    result = flow.run_flow(payload)

    assert result["ok"] is True
    assert calls == [
        "http://bind-one.example:8080",
        "http://bind-two.example:8080",
    ]


def test_remote_http_proxy_uses_kakao_compatible_bridge(monkeypatch):
    from extensions.direct_card import proxy_transport

    closed: list[str] = []

    class FakeServer:
        def shutdown(self):
            closed.append("shutdown")

        def server_close(self):
            closed.append("close")

    monkeypatch.setattr(proxy_transport, "_is_loopback_proxy", lambda _proxy: False)
    monkeypatch.setattr(
        proxy_transport,
        "_resolve_outer_proxy",
        lambda _value: "http://127.0.0.1:7897",
    )
    monkeypatch.setattr(
        proxy_transport,
        "_start_http1_bridge",
        lambda _proxy, _outer, _logger: (FakeServer(), "http://127.0.0.1:43123"),
    )

    with proxy_transport.routed_proxy("http://user:pass@proxy.example:10000") as runtime:
        assert runtime == "http://127.0.0.1:43123"

    assert closed == ["shutdown", "close"]


def test_configured_general_proxy_never_silently_falls_back_to_direct(monkeypatch):
    from extensions.direct_card import proxy_transport

    monkeypatch.setattr(proxy_transport, "local_proxy_is_listening", lambda _value: False)

    with pytest.raises(RuntimeError, match="通用代理未监听"):
        with proxy_transport.routed_proxy(
            "http://proxy.example:10000",
            outer_proxy="http://127.0.0.1:45120",
        ):
            pass


def test_direct_card_service_injects_complete_general_proxy(monkeypatch):
    from extensions.direct_card import service as service_module

    captured: list[dict] = []
    monkeypatch.setattr(
        service_module.ConfigRepository,
        "get_global_local_proxy_url",
        lambda _self: "http://user:pass@127.0.0.1:45120",
    )
    monkeypatch.setattr(
        service_module,
        "preflight",
        lambda payload: captured.append(dict(payload)) or {"ok": True},
    )

    result = DirectCardTaskService().preflight(
        {"access_token": token(), "outer_proxy": "http://ignored.example:9999"}
    )

    assert result == {"ok": True}
    assert captured[0]["outer_proxy"] == "http://user:pass@127.0.0.1:45120"


def test_fingerprint_is_sticky_and_stored_outside_source(tmp_path, monkeypatch):
    from extensions.direct_card.core import fingerprint_store
    from extensions.direct_card.core.register_profile import profile_to_json

    store = tmp_path / "direct-card" / "fingerprint_profiles.json"
    monkeypatch.setattr(fingerprint_store, "STORE_PATH", store)
    monkeypatch.setattr(fingerprint_store, "_STORE_CACHE", None)
    monkeypatch.setattr(fingerprint_store, "_STORE_CACHE_PATH", "")
    monkeypatch.setattr(fingerprint_store, "_STORE_CACHE_MTIME_NS", -1)

    first, first_device = fingerprint_store.get_account_fingerprint("acct-sticky")
    second, second_device = fingerprint_store.get_account_fingerprint("acct-sticky")

    assert store.exists()
    assert first_device == second_device
    assert profile_to_json(first) == profile_to_json(second)


def test_billing_adapter_uses_address_only_provider(monkeypatch):
    from extensions.direct_card import service as service_module

    monkeypatch.setattr(
        service_module,
        "fetch_protocol_billing_address",
        lambda _payload: {
            "ok": True,
            "source": "address_api",
            "billing": {
                "name": "Direct Fixture",
                "line1": "1 Test Street",
                "city": "Wilmington",
                "state": "DE",
                "postal_code": "19801",
                "country": "US",
            },
        },
    )

    result = DirectCardTaskService.fetch_billing_address(
        {"email": "direct@example.com"}
    )

    assert result["source"] == "address_api"
    assert result["billing"]["email"] == "direct@example.com"
    assert "card_number" not in result["billing"]
    assert "card_cvv" not in result["billing"]


def test_active_task_capacity_is_bounded():
    service = DirectCardTaskService()
    for index in range(100):
        service._set_task(f"active-{index}", status="queued", created_at=time.time())

    with pytest.raises(ValueError, match="active task limit"):
        service.submit(link_only_payload())


def test_remote_direct_card_access_requires_application_password(monkeypatch):
    from api.direct_card import _require_direct_card_access

    monkeypatch.delenv("APP_PASSWORD", raising=False)
    request = Request({
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "path": "/api/direct-card/info",
        "raw_path": b"/api/direct-card/info",
        "query_string": b"",
        "headers": [],
        "client": ("198.51.100.10", 43210),
        "server": ("127.0.0.1", 8000),
    })

    with pytest.raises(HTTPException) as caught:
        _require_direct_card_access(request)

    assert caught.value.status_code == 403


def test_aligned_batch_runs_in_memory_without_storing_inputs(monkeypatch):
    from extensions.direct_card import service as service_module

    started: list[float] = []

    def fake_run_flow(payload, logger):
        started.append(time.perf_counter())
        logger("FLOW_STEP:fingerprint:start:加载测试指纹")
        logger("FLOW_STEP:fingerprint:done:测试指纹已加载")
        logger("FLOW_STEP:first_link:start:开始测试提链")
        logger("FLOW_STEP:first_link:done:测试提链完成")
        return {
            "ok": True,
            "email": payload["access_token"][-9:],
            "checkout_link": "https://example.test/checkout",
        }

    monkeypatch.setattr(service_module, "run_flow", fake_run_flow)
    service = DirectCardTaskService()
    response = service.submit_batch(
        [
            {"client_id": "a", "payload": link_only_payload("a@example.com")},
            {"client_id": "b", "payload": link_only_payload("b@example.com")},
        ],
        start_delay_ms=100,
    )

    deadline = time.time() + 3
    tasks = []
    while time.time() < deadline:
        tasks = [service.get_task(item["task_id"]) for item in response["items"]]
        if all(task and task["status"] == "done" for task in tasks):
            break
        time.sleep(0.02)

    assert all(task and task["status"] == "done" for task in tasks)
    assert len(started) == 2
    assert (max(started) - min(started)) * 1000 < 75
    serialized = json.dumps(tasks, ensure_ascii=False)
    assert "access_token" not in serialized
    assert "127.0.0.2" not in serialized


def test_clear_tasks_keeps_active_tasks():
    service = DirectCardTaskService()
    service._set_task("active", status="running", created_at=time.time())
    service._set_task("done", status="done", created_at=time.time())

    result = service.clear_tasks()

    assert result == {"ok": True, "removed": 1, "active": 1}
    assert service.get_task("active") is not None
    assert service.get_task("done") is None


def test_direct_card_api_routes(client, monkeypatch):
    from api import direct_card as direct_card_api

    monkeypatch.setattr(
        direct_card_api.direct_card_service,
        "preflight",
        lambda payload: {
            "ok": True,
            "publishable_key": "pk_test_direct",
            "checkout_id": "oaics_direct",
            "email": payload.get("email", ""),
        },
    )
    info = client.get("/api/direct-card/info")
    preflight = client.post("/api/direct-card/preflight", json={"email": "api@example.com"})

    assert info.status_code == 200
    assert info.json()["service"] == "direct-card-extension"
    assert preflight.status_code == 200
    assert preflight.json()["publishable_key"] == "pk_test_direct"


def test_direct_card_profile_persists_page_configuration(client):
    saved = client.put(
        "/api/direct-card/profile",
        json={
            "config": {
                "bind_proxy_pool": "http://us-user:us-pass@us.example:8080",
                "promo_proxy_pool": "http://ph-user:ph-pass@ph.example:8080",
                "flow_mode": "link_pay",
                "concurrency": 12,
                "manual_access_tokens": ["must-not-be-persisted"],
                "card_number": "4242424242424242",
            },
            "expected_revision": 0,
        },
    )

    assert saved.status_code == 200
    profile = saved.json()["profile"]
    assert profile["module_key"] == "direct_card"
    assert profile["config"] == {
        "bind_proxy_pool": "http://us-user:us-pass@us.example:8080",
        "promo_proxy_pool": "http://ph-user:ph-pass@ph.example:8080",
        "flow_mode": "link_pay",
        "concurrency": 12,
    }

    loaded = client.get("/api/direct-card/profile")
    assert loaded.status_code == 200
    assert loaded.json()["profile"]["config"] == profile["config"]

    conflict = client.put(
        "/api/direct-card/profile",
        json={
            "config": profile["config"],
            "expected_revision": 0,
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"] == "profile_revision_conflict"


def test_batch_api_validates_limit(client):
    response = client.post(
        "/api/direct-card/tasks/batch",
        json={"tasks": [], "start_delay_ms": 250},
    )

    assert response.status_code == 422
