from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from vendor.turb_gpt_free_register.core.gcash_source import core as gcash_core
from workbenches.gcash_config import canonical_gcash_config
from workbenches.gcash_proxy_allocator import reserve_gcash_proxy_assignments
from workbenches.registry import get_workbench, list_workbenches


class FakeCursorRepository:
    def __init__(self) -> None:
        self.module_key = ""
        self.requests = []

    def reserve_many(self, profile_id, requests, *, module_key="upi"):
        assert profile_id > 0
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


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None, url=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.headers = dict(headers or {})
        self.url = url

    def json(self):
        return self._payload


def _proxy(role: str, index: int) -> str:
    return f"http://user:pass@{role}{index}.example:8080"


def test_gcash_manifest_is_registered_for_existing_accounts_and_manual_tokens():
    manifest = get_workbench("gcash")

    assert manifest.route == "/workbench/gcash"
    assert manifest.entry_modes == ("existing_accounts", "manual_token")
    assert [item["key"] for item in list_workbenches()][-1] == "gcash"


def test_gcash_profile_api_canonicalizes_both_proxy_pools(client):
    response = client.put(
        "/api/workbenches/gcash/profile",
        json={
            "config": {
                "gcash_checkout_proxy_pool": "\n".join(
                    [_proxy("ph", 0), _proxy("ph", 0), _proxy("ph", 1)]
                ),
                "gcash_promotion_proxy_pool": _proxy("promo", 0),
                "gcash_max_attempts": 0,
            }
        },
    )

    assert response.status_code == 200
    profile = response.json()["profile"]
    assert profile["module_key"] == "gcash"
    assert profile["config"]["gcash_checkout_proxy_pool"].splitlines() == [
        _proxy("ph", 0),
        _proxy("ph", 1),
    ]
    assert profile["config"]["gcash_promotion_proxy_pool"] == _proxy("promo", 0)
    assert profile["config"]["gcash_max_attempts"] == 1


def test_gcash_config_and_allocator_rotate_separate_proxy_pools():
    repository = FakeCursorRepository()
    config = canonical_gcash_config(
        {
            "gcash_checkout_proxy_pool": "\n".join(
                _proxy("ph", index) for index in range(4)
            ),
            "gcash_promotion_proxy_pool": "\n".join(
                _proxy("promo", index) for index in range(4)
            ),
            "gcash_max_attempts": 99,
        }
    )

    assignments, usage = reserve_gcash_proxy_assignments(
        23,
        config,
        2,
        repository=repository,
    )

    assert repository.module_key == "gcash"
    assert [request.role for request in repository.requests] == ["channel", "promotion"]
    assert config["gcash_max_attempts"] == 10
    assert assignments[0]["gcash_checkout_proxy_pool"].splitlines()[0] == _proxy("ph", 0)
    assert assignments[1]["gcash_checkout_proxy_pool"].splitlines()[0] == _proxy("ph", 1)
    assert assignments[0]["gcash_promotion_proxy_pool"].splitlines()[0] == _proxy("promo", 0)
    assert assignments[1]["gcash_promotion_proxy_pool"].splitlines()[0] == _proxy("promo", 1)
    assert usage["channel"]["nodes_per_account"] == 1
    assert usage["promotion"]["nodes_per_account"] == 1


def test_gcash_pipeline_dispatches_source_flow_and_saves_link(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "manual_token", 1)
    operations = []

    def fake_bridge(operation, *, config, input_data=None, on_event=None, **_kwargs):
        operations.append(operation)
        assert config["gcash_checkout_proxy_pool"] == "http://ph.example:8080"
        assert config["gcash_promotion_proxy_pool"] == "http://promo.example:8080"
        assert "chatgpt_cookie" in dict(input_data or {})
        assert on_event is not None
        for stage, attempt in (
            ("preflight", 1),
            ("gcash_checkout", 1),
            ("gcash_promo", 1),
            ("gcash_billing", 1),
            ("gcash_action", 1),
            ("gcash_qr", 1),
            ("gcash_done", 1),
        ):
            on_event(
                {
                    "type": "progress",
                    "stage": stage,
                    "message": stage,
                    "detail": {"attempt": attempt, "max_attempts": 3},
                }
            )
        return {
            "ok": True,
            "link": "https://payments.gcash.com/qr/test",
            "checkout_id": "oaics_test",
            "gcash_qr_link": "https://payments.gcash.com/qr/test",
            "extraction": {
                "local_payment": "gcash",
                "billing_profile": {"country": "PH", "city": "Manila"},
            },
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    assert operations == ["gcash.extract"]
    assert logger.success == 1
    assert logger.finished == "succeeded"
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["result"]["checkout_id"] == "oaics_test"
    assert saved["result"]["last_stage"] == "gcash_done"
    assert saved["result"]["gcash_progress"] == {
        "stage": "gcash_done",
        "attempt": 1,
        "max_attempts": 3,
        "message": "gcash_done",
    }
    assert saved["result"]["link"] == "https://payments.gcash.com/qr/test"
    assert saved["result"]["gcash_qr_link"] == "https://payments.gcash.com/qr/test"


def test_gcash_bridge_chains_global_proxy_before_both_stage_proxies(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    chains = []
    calls = []

    class FakeProxyChainServer:
        def __init__(self, local_proxy, dynamic_proxy):
            self.local_proxy = local_proxy
            self.dynamic_proxy = dynamic_proxy
            self.url = f"http://127.0.0.1:{41000 + len(chains)}"

        def __enter__(self):
            chains.append((self.local_proxy, self.dynamic_proxy, self.url))
            return self

        def __exit__(self, *_args):
            return None

    def normalize_proxy_url(value, default_scheme="http"):
        value = str(value or "").strip()
        return value if "://" in value else f"{default_scheme}://{value}"

    def generate_link(_token, checkout_proxy, promotion_proxy, **_kwargs):
        calls.append((checkout_proxy, promotion_proxy))
        return {"long_url": "https://pay.example/gcash", "checkout_id": "oaics_test"}

    fake_core = SimpleNamespace(
        normalize_proxy_url=normalize_proxy_url,
        random=SimpleNamespace(choice=lambda values: values[0]),
        ProxyChainServer=FakeProxyChainServer,
        generate_opll_ph_gcash_link=generate_link,
    )
    fake_package = SimpleNamespace(core=fake_core)
    monkeypatch.setitem(sys.modules, "core.gcash_source", fake_package)
    monkeypatch.setitem(sys.modules, "core.gcash_source.core", fake_core)

    result = bridge_runner.run_gcash(
        {
            "input": {"access_token": "token"},
            "config": {
                "local_proxy": "http://127.0.0.1:7897",
                "gcash_checkout_proxy_pool": "ph.example:1080",
                "gcash_promotion_proxy_pool": "promo.example:1080",
                "gcash_max_attempts": 1,
            },
        }
    )

    assert result["link"] == "https://pay.example/gcash"
    assert chains == [
        (
            "http://127.0.0.1:7897",
            "socks5h://ph.example:1080",
            "http://127.0.0.1:41000",
        ),
        (
            "http://127.0.0.1:7897",
            "socks5h://promo.example:1080",
            "http://127.0.0.1:41001",
        ),
    ]
    assert calls == [("http://127.0.0.1:41000", "http://127.0.0.1:41001")]


def test_gcash_custom_method_finder_uses_gcash_sibling_metadata():
    payload = {
        "custom_payment_method_types": [
            {"id": "cpmt_other123", "display_name": "Other Wallet"},
            {
                "custom_payment_method_type_id": "cpmt_gcash456",
                "display_name": "GCash",
                "provider": "Adyen",
            },
        ]
    }

    assert gcash_core.opll_find_gcash_custom_payment_method_id(payload) == "cpmt_gcash456"
    assert gcash_core.opll_find_gcash_custom_payment_method_id(
        {"state": '{"wallet":{"name":"GCash","value":"cpmt_json789"}}'}
    ) == "cpmt_json789"


def test_gcash_qr_finder_prefers_explicit_gcash_deep_link():
    result = gcash_core.opll_find_gcash_qr_link(
        {
            "action": {
                "url": "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test",
                "qrCode": {"deepLink": "gcash://pay/merchant/qr-token"},
            }
        }
    )

    assert result["link"] == "gcash://pay/merchant/qr-token"
    assert result["score"] > 100


def test_gcash_qr_finder_prefers_merchant_auth_scan_url_and_preserves_query():
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&sellerName=OpenAI%20OpCo%2C%20LLC"
        "&state=KMPZBHNWW3WWL9G3&signature=abc%2Bdef%2Fghi%3D%3D"
    )
    result = gcash_core.opll_find_gcash_qr_link(
        {"deepLink": "gcash://pay/merchant/qr-token"},
        {"redirect": merchant_auth},
    )

    assert result["link"] == merchant_auth
    assert "signature=abc%2Bdef%2Fghi%3D%3D" in result["link"]


def test_gcash_qr_resolver_follows_adyen_location_to_merchant_auth():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&state=test&signature=signed%2Bvalue%3D"
    )
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.return_value = FakeResponse(
        status_code=302,
        headers={"Location": merchant_auth},
        url=action_url,
    )

    with patch.object(gcash_core, "opll_new_http_session", return_value=provider):
        result = gcash_core.opll_resolve_gcash_qr_link("", action_url)

    assert result["link"] == merchant_auth
    assert result["provider_final_url"] == merchant_auth
    assert provider.get.call_count == 1
    assert all(call.kwargs["allow_redirects"] is False for call in provider.get.call_args_list)


def test_gcash_qr_resolver_retries_adyen_proxy_failure_on_same_route():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.side_effect = [
        requests.exceptions.ProxyError("Unable to connect to proxy"),
        FakeResponse(
            status_code=302,
            headers={"Location": merchant_auth},
            url=action_url,
        ),
    ]

    with (
        patch.object(gcash_core, "opll_new_http_session", return_value=provider),
        patch.object(gcash_core.time, "sleep"),
    ):
        result = gcash_core.opll_resolve_gcash_qr_link(
            "http://127.0.0.1:41000", action_url
        )

    assert result["link"] == merchant_auth
    assert result["provider_final_url"] == merchant_auth
    assert result["provider_error"] == ""
    assert provider.get.call_count == 2


def test_gcash_qr_resolver_does_not_accept_adyen_intermediate_as_final_link():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.return_value = FakeResponse(status_code=200, url=action_url)

    with patch.object(gcash_core, "opll_new_http_session", return_value=provider):
        result = gcash_core.opll_resolve_gcash_qr_link("", action_url)

    assert result["link"] == ""
    assert result["provider_http_status"] == 200


def test_gcash_can_confirm_false_continues_confirm_approve_and_provider_start():
    session = MagicMock()
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&state=test&signature=signed%2Bvalue%3D"
    )

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(payload={"checkout_state": {"canConfirm": False}})
        return FakeResponse(text="<html>checkout</html>")

    confirm_calls = 0

    def post(url, **_kwargs):
        nonlocal confirm_calls
        if url.endswith("/checkout/confirm"):
            confirm_calls += 1
            if confirm_calls == 1:
                raise requests.exceptions.ProxyError(
                    "Unable to connect to proxy: tunnel connection closed"
                )
            return FakeResponse(status_code=409, payload={"result": "blocked"})
        if url.endswith("/sentinel/ping"):
            return FakeResponse(payload={"ok": True})
        if url.endswith("/checkout/approve"):
            return FakeResponse(payload={"result": "approved"})
        if url.endswith("/custom_payment_method/start"):
            return FakeResponse(payload={"action": {"url": "https://adyen.example/redirect"}})
        raise AssertionError(url)

    session.get.side_effect = get
    session.post.side_effect = post
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{
                "id": "cpmt_gcash_test",
                "display_name": "GCash",
            }],
        },
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
        patch.object(gcash_core.time, "sleep"),
        patch.object(
            gcash_core,
            "opll_resolve_gcash_qr_link",
            return_value={
                "link": merchant_auth,
                "source": "provider.location",
                "provider_final_url": merchant_auth,
                "provider_http_status": 302,
            },
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["qr_link"] == merchant_auth
    assert confirm_calls == 2
    approve_call = next(
        call for call in session.post.call_args_list
        if call.args[0].endswith("/checkout/approve")
    )
    assert approve_call.kwargs["headers"]["x-openai-target-path"] == (
        "/checkout/openai_llc/oaics_test"
    )
    assert approve_call.kwargs["headers"]["x-openai-target-route"] == (
        "/checkout/[processorEntity]/[checkoutSessionId]"
    )
    assert [item["name"] for item in result["trace"]] == [
        "checkout_preflight",
        "confirm",
        "approve",
        "custom_payment_method_start",
    ]
    assert result.get("requires_browser_confirm") is not True


def test_gcash_confirm_200_non_approval_result_starts_provider_directly():
    session = MagicMock()

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(payload={"checkout_state": {"canConfirm": False}})
        return FakeResponse(text="<html>checkout</html>")

    def post(url, **_kwargs):
        if url.endswith("/checkout/confirm"):
            return FakeResponse(payload={"status": "ready"})
        if url.endswith("/custom_payment_method/start"):
            return FakeResponse(payload={"action": {"url": "https://adyen.example/redirect"}})
        if url.endswith("/checkout/approve"):
            raise AssertionError("approve must not run after a successful non-blocked confirm")
        raise AssertionError(url)

    session.get.side_effect = get
    session.post.side_effect = post
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{
                "id": "cpmt_gcash_test",
                "display_name": "GCash",
            }],
        },
    }
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
        patch.object(
            gcash_core,
            "opll_resolve_gcash_qr_link",
            return_value={
                "link": merchant_auth,
                "source": "provider.location",
                "provider_final_url": merchant_auth,
                "provider_http_status": 302,
            },
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["qr_link"] == merchant_auth
    assert [item["name"] for item in result["trace"]] == [
        "checkout_preflight",
        "confirm",
        "custom_payment_method_start",
    ]


def test_gcash_cookie_session_refresh_reuses_checkout_proxy():
    with patch.object(
        gcash_core,
        "opll_session_from_cookie",
        return_value={"accessToken": "fresh-token"},
    ) as refresh:
        token = gcash_core.opll_access_token_with_cookie(
            "stale-token",
            "__Secure-next-auth.session-token=session",
            "http://ph.example:8080",
        )

    assert token == "fresh-token"
    refresh.assert_called_once_with(
        "__Secure-next-auth.session-token=session",
        proxy_url="http://ph.example:8080",
    )


def test_gcash_source_reuses_generated_ph_billing_through_checkout_and_sync():
    billing = {
        "name": "Juan Santos",
        "email": "gcash@example.com",
        "phone": "+639171234567",
        "country": "PH",
        "line1": "10 Ayala Avenue",
        "line2": "",
        "city": "Makati",
        "state": "Metro Manila",
        "postal_code": "1200",
    }
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "billing_country": "PH",
        "currency": "PHP",
        "raw_checkout": {},
    }
    promotion = {"checkout_id": "oaics_test", "amount_total": 0}
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    action = {
        "action_url": "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test",
        "verification_url": "",
        "qr_link": merchant_auth,
        "qr_source": "provider.location",
        "requires_browser_confirm": False,
        "trace": [],
    }

    with (
        patch.object(gcash_core, "opll_generate_ph_profile", return_value=billing),
        patch.object(gcash_core, "opll_create_checkout", return_value=dict(checkout)) as create,
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_update_promotion",
            return_value=promotion,
        ) as promote,
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_sync_billing",
            return_value={"success": True},
        ) as sync_billing,
        patch.object(gcash_core, "opll_submit_gcash_action", return_value=action),
        patch.object(gcash_core, "opll_checkout_expires_at", return_value=(0, "")),
    ):
        result = gcash_core.generate_opll_ph_gcash_link(
            "token",
            "http://ph.example:8080",
            "http://promo.example:8080",
            chatgpt_cookie="oai-sc=session",
            billing_email="gcash@example.com",
        )

    assert create.call_args.kwargs["billing_profile"] is billing
    assert promote.call_args.kwargs["billing_profile"] is billing
    assert promote.call_args.kwargs["include_full_profile"] is True
    assert sync_billing.call_args.kwargs["billing_profile"] is billing
    assert sync_billing.call_args.args[2] == "http://ph.example:8080"
    assert result["long_url"] == merchant_auth
    assert result["gcash_qr_link"] == merchant_auth
    assert result["billing_profile"] == billing
    assert result["local_payment_version"] == "gcash-qr-protocol-v2"


def test_gcash_missing_api_method_preserves_browser_checkout_handoff():
    session = MagicMock()

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(
                payload={
                    "checkout_state": {"canConfirm": True},
                    "available_wallet": "GCash",
                }
            )
        return FakeResponse(text="<html>checkout</html>")

    session.get.side_effect = get
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {},
        "_gcash_promotion_response": {},
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(
            gcash_core,
            "opll_stripe_init",
            return_value={"payment_method_types": ["card", "link"]},
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["requires_browser_confirm"] is True
    assert result["verification_url"] == (
        "https://chatgpt.com/checkout/openai_llc/oaics_test"
    )
    assert result["confirm_payload"]["reason"] == "gcash_method_id_not_exposed_to_api"
    assert result["trace"][0]["stripe_payment_methods"] == ["card", "link"]


def test_gcash_account_pool_is_isolated_from_kakao_history():
    from infrastructure.workbenches_repository import WorkbenchesRepository
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    account = _save_chatgpt_account("gcash-isolated@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="gcash-isolation",
        result={"payment": {"plus_confirmed": True, "status": "succeeded"}},
    )

    repository = WorkbenchesRepository()
    assert repository.get_kakao_account_pool_state(account["id"])["status"] == "completed"
    gcash_state = repository.get_gcash_account_pool_state(account["id"])
    assert gcash_state["status"] == "available"
    assert gcash_state["reason"] == "not_run"


def test_gcash_inventory_uses_kakao_dispatch_and_refill_rules(client):
    from application.workbenches import WorkbenchesService
    from core.base_platform import AccountStatus
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    service = WorkbenchesService()
    selected = _save_chatgpt_account("gcash-selected@example.com")
    _record_workbench_attempt(selected, module_key="gcash", suffix="selected")
    returned = _save_chatgpt_account("gcash-returned@example.com")
    _record_workbench_attempt(returned, module_key="gcash", suffix="returned")
    unused = _save_chatgpt_account("gcash-unused@example.com")
    _save_chatgpt_account("gcash-invalid@example.com", status=AccountStatus.INVALID)
    _save_chatgpt_account("gcash-plus@example.com", status=AccountStatus.SUBSCRIBED)

    prepared = service._prepare_inputs(
        "gcash",
        "existing_accounts",
        {
            "account_ids": [selected["id"]],
            "options": {
                "account_batch_target": 4,
                "account_scan_limit": 200,
                "smart_account_refill": True,
            },
        },
    )

    assert [item["account_id"] for item in prepared] == [
        selected["id"],
        unused["id"],
        returned["id"],
        None,
    ]
    assert [item["credential"]["inventory_source"] for item in prepared] == [
        "selected",
        "not_run",
        "returned",
        "registration",
    ]
    without_refill = service._prepare_inputs(
        "gcash",
        "existing_accounts",
        {
            "account_ids": [selected["id"]],
            "options": {
                "account_batch_target": 4,
                "account_scan_limit": 200,
                "smart_account_refill": False,
            },
        },
    )
    assert [item["account_id"] for item in without_refill] == [
        selected["id"],
        unused["id"],
        returned["id"],
    ]

    response = client.get("/api/workbenches/gcash/inventory?scan_limit=200")
    assert response.status_code == 200
    body = response.json()
    assert body["accounts"]["selection_order"] == "created_at_desc"
    assert body["selection_policy"] == "newest_available_after_skip_then_dynamic_refill"
    assert body["dynamic_refill"] is True


def test_gcash_results_include_module_specific_pool_state():
    from application.workbenches import WorkbenchesService
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    account = _save_chatgpt_account("gcash-result-pool@example.com")
    _record_workbench_attempt(
        account,
        module_key="gcash",
        suffix="result-pool",
        result={"link": "https://pay.example/gcash-result-pool"},
    )

    history = WorkbenchesService().list_module_results("gcash", page=1, page_size=100)
    item = next(entry for entry in history["items"] if entry["account_id"] == account["id"])
    assert item["account_pool"]["status"] == "available"
    assert item["account_pool"]["selectable"] is True
    assert item["account_pool"]["reason"] == "link_generated_without_payment_success"
