from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from workbenches.kakao_proxy_preflight import preflight_kakao_proxy_pool
from vendor.turb_gpt_free_register.core import kakao_extract, kakao_proxy_bridge


class FakeKakaoExtract:
    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.lock = threading.Lock()

    @staticmethod
    def normalize_proxy_url(value: str) -> str:
        return value.strip()

    @staticmethod
    def proxy_chain_key(value: str) -> str:
        return value.strip().lower()

    @staticmethod
    def proxy_label(value: str) -> str:
        return value.rsplit("-", 1)[-1]

    def preflight_checkout_access(self, token, proxy, *, outer_proxy):
        assert token == "AT"
        assert outer_proxy == "http://127.0.0.1:7890"
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(0.02)
        with self.lock:
            self.active -= 1
        index = int(proxy.rsplit("-", 1)[-1])
        return (True, "KR") if index % 2 == 0 else (
            False,
            "ChatGPT /me failed 403: edge block",
        )

    def preflight_proxy(self, proxy, role, *, outer_proxy):
        assert role == "promotion"
        assert outer_proxy == ""
        index = int(proxy.rsplit("-", 1)[-1])
        return (True, "VN") if index < 3 else (False, "出口国家 US，要求 VN")


def test_kr_full_preflight_is_concurrent_and_keeps_original_order():
    fake = FakeKakaoExtract()
    pool = "\n".join(f"proxy-{index}" for index in range(10))

    result = preflight_kakao_proxy_pool(
        pool,
        role="checkout",
        access_token="AT",
        outer_proxy="http://127.0.0.1:7890",
        concurrency=5,
        kakao_extract=fake,
    )

    assert fake.max_active > 1
    assert result["concurrency"] == 5
    assert result["success_count"] == 5
    assert result["failure_count"] == 5
    assert result["cleaned_proxy_pool"].splitlines() == [
        "proxy-0",
        "proxy-2",
        "proxy-4",
        "proxy-6",
        "proxy-8",
    ]
    assert [item["status_code"] for item in result["results"] if not item["ok"]] == [
        403
    ] * 5
    assert {item["country"] for item in result["results"]} == {"KR"}


def test_proxy_preflight_caps_workers_at_twenty_and_reports_progress():
    fake = FakeKakaoExtract()
    progress = []
    pool = "\n".join(f"proxy-{index}" for index in range(25))

    result = preflight_kakao_proxy_pool(
        pool,
        role="checkout",
        access_token="AT",
        outer_proxy="http://127.0.0.1:7890",
        concurrency=50,
        kakao_extract=fake,
        on_progress=progress.append,
    )

    assert result["concurrency"] == 20
    assert fake.max_active == 20
    assert progress[0]["completed"] == 0
    assert progress[0]["total"] == 25
    assert progress[-1]["completed"] == 25
    assert progress[-1]["success_count"] == result["success_count"]
    assert progress[-1]["failure_count"] == result["failure_count"]


def test_vn_preflight_uses_country_check_and_prunes_failures():
    result = preflight_kakao_proxy_pool(
        "proxy-0\nproxy-1\nproxy-2\nproxy-3",
        role="promotion",
        concurrency=4,
        kakao_extract=FakeKakaoExtract(),
    )

    assert result["expected_country"] == "VN"
    assert result["cleaned_proxy_pool"].splitlines() == [
        "proxy-0",
        "proxy-1",
        "proxy-2",
    ]


def test_kr_preflight_requires_access_token():
    with pytest.raises(ValueError, match="Access Token"):
        preflight_kakao_proxy_pool(
            "proxy-0",
            role="checkout",
            kakao_extract=FakeKakaoExtract(),
        )


def test_sample_preflight_keeps_unchecked_nodes():
    result = preflight_kakao_proxy_pool(
        "proxy-0\nproxy-1\nproxy-2\nproxy-3\nproxy-4",
        role="promotion",
        concurrency=2,
        sample_size=2,
        kakao_extract=FakeKakaoExtract(),
    )

    assert result["total"] == 2
    assert result["cleaned_proxy_pool"].splitlines() == [
        "proxy-0",
        "proxy-1",
        "proxy-2",
        "proxy-3",
    ]


def test_all_401_is_treated_as_bad_token_instead_of_emptying_pool():
    fake = FakeKakaoExtract()
    fake.preflight_checkout_access = lambda *_args, **_kwargs: (
        False,
        "ChatGPT /me failed 401: unauthorized",
    )

    with pytest.raises(ValueError, match="代理池未修改"):
        preflight_kakao_proxy_pool(
            "proxy-0\nproxy-1",
            role="checkout",
            access_token="AT",
            concurrency=2,
            kakao_extract=fake,
        )


def test_vendored_extract_loads_its_package_local_proxy_bridge(monkeypatch):
    class FakeServer:
        server_address = ("127.0.0.1", 43210)

        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 0)
            self.handler = handler

        def serve_forever(self):
            return None

    class FakeThread:
        def __init__(self, *, target, daemon):
            assert daemon is True
            self.target = target

        def start(self):
            return None

    messages = []
    monkeypatch.setattr(kakao_extract, "log", lambda message, *_args: messages.append(message))
    monkeypatch.setattr(
        kakao_proxy_bridge.UpstreamProxy,
        "parse",
        lambda _proxy: SimpleNamespace(
            username="user",
            password="pass",
            host="proxy.example",
            port=1080,
        ),
    )
    monkeypatch.setattr(kakao_proxy_bridge, "ThreadingTCPServer", FakeServer)
    monkeypatch.setattr(kakao_extract.threading, "Thread", FakeThread)

    server, local_proxy = kakao_extract.start_chained_proxy_bridge(
        "socks5://user:pass@proxy.example:1080",
        "http://127.0.0.1:7890",
    )

    assert isinstance(server, FakeServer)
    assert local_proxy == "http://user:pass@127.0.0.1:43210"
    assert callable(server.handler.bridge_log)
    server.handler.bridge_log("bridge diagnostic")
    assert messages[-1] == "bridge diagnostic"
    assert "127.0.0.1:7890 -> proxy.example:1080" in messages[0]


@pytest.mark.parametrize("error_type", [ModuleNotFoundError, ImportError])
def test_import_error_aborts_cleaning_and_preserves_pool(error_type):
    fake = FakeKakaoExtract()

    def fail_import(*_args, **_kwargs):
        raise error_type("missing local bridge")

    fake.preflight_proxy = fail_import

    with pytest.raises(RuntimeError, match="代理池未修改"):
        preflight_kakao_proxy_pool(
            "proxy-0\nproxy-1\nproxy-2",
            role="promotion",
            concurrency=3,
            kakao_extract=fake,
        )


def test_identical_worker_exceptions_abort_cleaning():
    fake = FakeKakaoExtract()

    def fail_locally(*_args, **_kwargs):
        raise RuntimeError("local setup failed")

    fake.preflight_proxy = fail_locally

    with pytest.raises(RuntimeError, match="代理池未修改"):
        preflight_kakao_proxy_pool(
            "proxy-0\nproxy-1",
            role="promotion",
            concurrency=2,
            kakao_extract=fake,
        )


def test_kr_preflight_rotates_to_next_token_after_401():
    fake = FakeKakaoExtract()
    attempted_tokens = []

    def check_token(token, _proxy, *, outer_proxy):
        assert outer_proxy == ""
        attempted_tokens.append(token)
        if token == "expired-at":
            return False, "ChatGPT /me failed 401: unauthorized"
        return True, "KR"

    fake.preflight_checkout_access = check_token

    result = preflight_kakao_proxy_pool(
        "proxy-0",
        role="checkout",
        access_tokens=[
            ("expired-at", "expired@example.com"),
            ("valid-at", "valid@example.com"),
        ],
        concurrency=1,
        kakao_extract=fake,
    )

    assert attempted_tokens == ["expired-at", "valid-at"]
    assert result["success_count"] == 1
    assert result["token_account"] == "valid@example.com"
    assert result["token_candidate_count"] == 2
    assert result["results"][0]["tokens_tried"] == 2


def test_kr_preflight_distributes_proxies_across_account_tokens():
    fake = FakeKakaoExtract()
    attempted = []

    def check_token(token, proxy, *, outer_proxy):
        assert outer_proxy == ""
        attempted.append((proxy, token))
        return True, "KR"

    fake.preflight_checkout_access = check_token

    result = preflight_kakao_proxy_pool(
        "proxy-0\nproxy-1\nproxy-2",
        role="checkout",
        access_tokens=[
            ("at-0", "zero@example.com"),
            ("at-1", "one@example.com"),
            ("at-2", "two@example.com"),
        ],
        concurrency=1,
        kakao_extract=fake,
    )

    assert attempted == [
        ("proxy-0", "at-0"),
        ("proxy-1", "at-1"),
        ("proxy-2", "at-2"),
    ]
    assert result["success_count"] == 3
    assert result["token_accounts"] == [
        "zero@example.com",
        "one@example.com",
        "two@example.com",
    ]


def test_kakao_me_preflight_uses_upi_browser_context(monkeypatch):
    captured = {}

    class Response:
        status_code = 200

    class Session:
        def get(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    monkeypatch.setattr(kakao_extract, "ip_info", lambda _proxy: {"country": "KR"})
    monkeypatch.setattr(kakao_extract, "new_session", lambda _proxy: Session())

    ok, country = kakao_extract.preflight_checkout_access(
        "access-token",
        "http://kr-proxy.example:8080",
        outer_proxy="",
        device_id="task-device-id",
    )

    assert (ok, country) == (True, "KR")
    headers = captured["headers"]
    assert captured["url"] == "https://chatgpt.com/backend-api/me"
    assert headers["Origin"] == "https://chatgpt.com"
    assert headers["Referer"] == "https://chatgpt.com/"
    assert headers["sec-ch-ua"] == '"Google Chrome";v="147", "Not.A/Brand";v="8", "Chromium";v="147"'
    assert headers["sec-fetch-site"] == "same-origin"
    assert headers["oai-device-id"] == "task-device-id"
    assert headers["Cookie"] == "oai-did=task-device-id"
    assert headers["X-OpenAI-Target-Path"] == "/backend-api/me"
    assert headers["X-OpenAI-Target-Route"] == "/backend-api/me"


def test_kakao_split_mode_reuses_one_device_id_for_all_me_preflights(monkeypatch):
    device_ids = []

    def fake_candidate_pair(*_args, device_id, **_kwargs):
        device_ids.append(device_id)
        return False, "ChatGPT /me failed 403: edge block"

    monkeypatch.setenv("KAKAO_SEEDS_PER_ROUND", "2")
    monkeypatch.setenv("KAKAO_MAX_RETRY", "1")
    monkeypatch.setenv("KAKAO_PREFLIGHT_WORKERS", "2")
    monkeypatch.setattr(kakao_extract, "resolve_outer_proxy", lambda: "")
    monkeypatch.setattr(kakao_extract, "verify_candidate_pair", fake_candidate_pair)

    result = kakao_extract.run_split_proxy_mode(
        "access-token",
        ["kr-1", "kr-2"],
        ["vn-1", "vn-2"],
    )

    assert result == 1
    assert len(device_ids) == 2
    assert device_ids[0]
    assert device_ids[0] == device_ids[1]


def test_kakao_checkout_headers_keep_stable_browser_context():
    headers = kakao_extract.checkout_api_headers(
        "access-token",
        "https://chatgpt.com/checkout/openai_llc/cs_test",
        "/backend-api/payments/checkout/approve",
        device_id="attempt-device-id",
    )

    assert headers["Origin"] == "https://chatgpt.com"
    assert headers["Referer"].endswith("/checkout/openai_llc/cs_test")
    assert headers["oai-device-id"] == "attempt-device-id"
    assert headers["Cookie"] == "oai-did=attempt-device-id"
    assert headers["Oai-Language"] == "ko-KR"
    assert headers["X-OpenAI-Target-Path"] == "/backend-api/payments/checkout/approve"
    assert headers["X-OpenAI-Target-Route"] == "/backend-api/payments/checkout/approve"


def test_kakao_approve_reuses_supplied_session_and_reports_edge_details(monkeypatch):
    captured = {}

    class Response:
        status_code = 403
        text = "<html>request denied</html>"
        headers = {
            "Content-Type": "text/html; charset=UTF-8",
            "Server": "cloudflare",
            "CF-Ray": "test-ray-ICN",
        }

        @staticmethod
        def json():
            raise ValueError("not json")

    class Session:
        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return Response()

    monkeypatch.setattr(
        kakao_extract,
        "new_session",
        lambda _proxy: pytest.fail("shared approve session should be reused"),
    )

    result = kakao_extract.approve_checkout_once(
        "access-token",
        "cs_test",
        "openai_llc",
        "http://kr-proxy.example:8080",
        outer_proxy="",
        stop_event=None,
        label="primary",
        device_id="attempt-device-id",
        session=Session(),
    )

    assert result["state"] == "http_403"
    assert captured["url"].endswith("/backend-api/payments/checkout/approve")
    assert captured["headers"]["oai-device-id"] == "attempt-device-id"
    assert captured["headers"]["Cookie"] == "oai-did=attempt-device-id"
    assert captured["headers"]["X-OpenAI-Target-Route"].endswith("/checkout/approve")
    assert "content_type=text/html" in result["error"]
    assert "server=cloudflare" in result["error"]
    assert "cf_ray=test-ray-ICN" in result["error"]
    assert "body=<html>request denied</html>" in result["error"]


def test_kakao_approve_modes_preserve_classic_and_rage_behavior(monkeypatch):
    approve_labels = []
    approved = threading.Event()
    approve_barrier = threading.Barrier(2)

    class Response:
        def __init__(self, payload):
            self.status_code = 200
            self.headers = {"Content-Type": "application/json"}
            self.text = ""
            self._payload = payload

        def json(self):
            return self._payload

    class Session:
        def get(self, url, **_kwargs):
            if "api.stripe.com/v1/payment_pages/" in url and approved.is_set():
                return Response(
                    {
                        "next_action": {
                            "type": "redirect_to_url",
                            "redirect_to_url": {"url": "https://pay.nicepay.co.kr/test"},
                        }
                    }
                )
            return Response({})

        def post(self, url, **_kwargs):
            if url.endswith("/pre_confirm"):
                return Response({})
            if url.endswith("/v1/payment_methods"):
                return Response({"id": "pm_test"})
            if url.endswith("/confirm"):
                return Response({"submission_attempt": {"state": "requires_approval"}})
            return Response({})

    sessions = {}

    def fake_new_session(proxy):
        return sessions.setdefault(proxy, Session())

    def fake_approve(*_args, label, **_kwargs):
        approve_labels.append(label)
        approve_barrier.wait(timeout=1)
        if label == "p2":
            approved.set()
        return {"label": label, "state": "approved", "error": ""}

    monkeypatch.setenv("KAKAO_APPROVE_WORKERS", "2")
    monkeypatch.setenv("KAKAO_APPROVE_MODE", "rage")
    monkeypatch.setattr(kakao_extract, "POLL_TIMEOUT", 1)
    monkeypatch.setattr(kakao_extract, "new_session", fake_new_session)
    monkeypatch.setattr(
        kakao_extract,
        "create_checkout",
        lambda *_args, **_kwargs: (
            "cs_test",
            "pk_test",
            {"processor_entity": "openai_llc", "requires_manual_approval": True},
        ),
    )
    monkeypatch.setattr(kakao_extract, "activate_stripe_checkout", lambda *_args: "https://checkout.stripe.com/test")
    monkeypatch.setattr(kakao_extract, "stripe_init", lambda *_args: ({"init_checksum": "sum"}, "sjs_test"))
    monkeypatch.setattr(kakao_extract, "inspect_kakao_init", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(kakao_extract, "update_checkout_promotion", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(kakao_extract, "update_kakao_checkout_taxes", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(kakao_extract, "stripe_update_kakao_tax_region", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        kakao_extract,
        "random_kakao_billing",
        lambda *_args: {
            "name": "Test User",
            "email": "test@example.com",
            "country": "KR",
            "line1": "1 Test-ro",
            "line2": "",
            "city": "Seoul",
            "postal_code": "04524",
            "state": "Seoul",
        },
    )
    monkeypatch.setattr(kakao_extract, "approve_checkout_once", fake_approve)

    result = kakao_extract.kakao_link(
        "access-token",
        "kr-main",
        "vn-main",
        "kr-main",
        approve_proxies=["kr-fallback-1", "kr-fallback-2"],
        token_prechecked=True,
    )

    assert sorted(approve_labels) == ["p1", "p2"]
    assert result["provider_redirect_url"] == "https://pay.nicepay.co.kr/test"

    classic_labels = []

    def fake_classic_approve(*_args, label, **_kwargs):
        classic_labels.append(label)
        return {"label": label, "state": "approved", "error": ""}

    monkeypatch.setenv("KAKAO_APPROVE_MODE", "classic")
    monkeypatch.setattr(kakao_extract, "approve_checkout_once", fake_classic_approve)

    classic_result = kakao_extract.kakao_link(
        "access-token",
        "kr-main",
        "vn-main",
        "kr-main",
        approve_proxies=["kr-fallback-1", "kr-fallback-2"],
        token_prechecked=True,
    )

    assert classic_labels == ["primary"]
    assert classic_result["provider_redirect_url"] == "https://pay.nicepay.co.kr/test"


def test_kakao_split_mode_passes_preflight_device_id_to_link(monkeypatch):
    captured = {}

    def fake_candidate_pair(*_args, device_id, **_kwargs):
        captured["preflight_device_id"] = device_id
        return True, "KR/VN ready"

    def fake_kakao_link(*_args, device_id, **_kwargs):
        captured["link_device_id"] = device_id
        return {"provider_redirect_url": "https://nicepay.example/redirect"}

    monkeypatch.setenv("KAKAO_SEEDS_PER_ROUND", "1")
    monkeypatch.setenv("KAKAO_MAX_RETRY", "1")
    monkeypatch.setenv("KAKAO_PREFLIGHT_WORKERS", "1")
    monkeypatch.setenv("KAKAO_APPROVE_WORKERS", "1")
    monkeypatch.setattr(kakao_extract, "resolve_outer_proxy", lambda: "")
    monkeypatch.setattr(kakao_extract, "verify_candidate_pair", fake_candidate_pair)
    monkeypatch.setattr(kakao_extract, "kakao_link", fake_kakao_link)
    monkeypatch.setattr(kakao_extract, "save_final_result", lambda _url: None)
    monkeypatch.setattr(kakao_extract, "log", lambda *_args, **_kwargs: None)

    result = kakao_extract.run_split_proxy_mode(
        "access-token",
        ["kr-main", "kr-approve"],
        ["vn-main"],
    )

    assert result == 0
    assert captured["preflight_device_id"]
    assert captured["link_device_id"] == captured["preflight_device_id"]
