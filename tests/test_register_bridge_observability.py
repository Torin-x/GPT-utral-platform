from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import base64
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_vendor_roxy_registration():
    vendor_root = Path(__file__).resolve().parents[1] / "vendor" / "turb_gpt_free_register"
    original_path = list(sys.path)
    displaced = {
        key: value
        for key, value in list(sys.modules.items())
        if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config.")
    }
    try:
        for key in displaced:
            sys.modules.pop(key, None)
        sys.path.insert(0, str(vendor_root))
        return importlib.import_module("core.roxy_registration")
    finally:
        for key in list(sys.modules):
            if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config."):
                sys.modules.pop(key, None)
        sys.modules.update(displaced)
        sys.path[:] = original_path


def _load_vendor_roxy_codex_oauth():
    vendor_root = Path(__file__).resolve().parents[1] / "vendor" / "turb_gpt_free_register"
    original_path = list(sys.path)
    displaced = {
        key: value
        for key, value in list(sys.modules.items())
        if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config.")
    }
    try:
        for key in displaced:
            sys.modules.pop(key, None)
        sys.path.insert(0, str(vendor_root))
        return importlib.import_module("core.roxy_codex_oauth")
    finally:
        for key in list(sys.modules):
            if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config."):
                sys.modules.pop(key, None)
        sys.modules.update(displaced)
        sys.path[:] = original_path


def _load_vendor_subscription_status():
    path = (
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "turb_gpt_free_register"
        / "core"
        / "subscription_status.py"
    )
    spec = importlib.util.spec_from_file_location("vendor_subscription_status", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _test_access_token() -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps(
            {
                "exp": 4102444800,
                "https://api.openai.com/auth": {
                    "chatgpt_account_id": "account-test",
                },
            }
        ).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"header.{payload}.signature"


def test_roxy_driver_prefers_remote_webdriver_endpoint(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()

    class FakeRemoteDriver:
        def __init__(self, command_executor, options):
            self.command_executor = command_executor
            self.options = options

    import selenium.webdriver.remote.webdriver as remote_webdriver

    monkeypatch.setattr(remote_webdriver, "WebDriver", FakeRemoteDriver)
    opened = SimpleNamespace(
        webdriver_url="http://127.0.0.1:4444/wd/hub",
        debugger_address="127.0.0.1:9222",
        raw={},
    )

    driver = roxy_registration._build_driver(opened)

    assert driver.command_executor == "http://127.0.0.1:4444/wd/hub"


def test_roxy_human_typing_sends_one_character_with_variable_delays(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    sent = []
    sleeps = []
    random_values = iter([0.05, 0.11, 0.07, 0.19])
    element = SimpleNamespace(send_keys=lambda value: sent.append(value))

    monkeypatch.setattr(
        roxy_registration.random,
        "uniform",
        lambda _minimum, _maximum: next(random_values),
    )
    monkeypatch.setattr(roxy_registration.random, "random", lambda: 1.0)
    monkeypatch.setattr(roxy_registration.time, "sleep", lambda value: sleeps.append(value))

    roxy_registration._send_keys_humanly(element, "abc")

    assert sent == ["a", "b", "c"]
    assert sleeps == [0.05, 0.11, 0.07, 0.19]
    assert len(set(sleeps[:3])) == 3


def test_trial_eligibility_collects_eligible_coupon_and_proxy(monkeypatch):
    subscription_status = _load_vendor_subscription_status()
    calls = []

    class Response:
        status_code = 200

        def __init__(self, state):
            self.state = state

        def json(self):
            return {"state": self.state}

    def fake_get(_url, **kwargs):
        calls.append(kwargs)
        coupon = kwargs["params"]["coupon"]
        return Response("eligible" if coupon == "plus-1-month-free" else "ineligible")

    monkeypatch.setattr(subscription_status.curl_requests, "get", fake_get)

    result = subscription_status.probe_trial_eligibility(
        _test_access_token(),
        proxy="socks5h://proxy.example:10000",
        session_token="session-token",
        cookies="oai-did=device; cf_clearance=clearance",
    )

    assert result["ok"] is True
    assert result["eligible"] is True
    assert result["offers"] == ["plus-1-month-free"]
    assert len(result["probes"]) == 3
    assert all(call["proxy"] == "socks5h://proxy.example:10000" for call in calls)
    assert all(call["headers"]["Cookie"] == "oai-did=device; cf_clearance=clearance" for call in calls)
    assert all(call["headers"]["ChatGPT-Account-Id"] == "account-test" for call in calls)


def test_roxy_registration_captures_session_token_and_cookie_jar():
    # The helper under test does not need TOTP; keep this unit test independent
    # from the optional registration-time pyotp dependency.
    sys.modules.setdefault("pyotp", SimpleNamespace())
    roxy_registration = _load_vendor_roxy_registration()

    class Driver:
        @staticmethod
        def get_cookies():
            return [
                {
                    "name": "__Secure-next-auth.session-token.1",
                    "value": "PART_B",
                    "domain": ".chatgpt.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                },
                {
                    "name": "__Secure-next-auth.session-token.0",
                    "value": "PART_A",
                    "domain": ".chatgpt.com",
                    "path": "/",
                    "secure": True,
                    "httpOnly": True,
                },
                {
                    "name": "oai-did",
                    "value": "device-id",
                    "domain": ".chatgpt.com",
                    "path": "/",
                },
            ]

    material = roxy_registration._chatgpt_session_material(Driver())

    assert material["session_token"] == "PART_APART_B"
    assert "oai-did=device-id" in material["cookies"]
    assert len(material["storage_state"]["cookies"]) == 3


def test_roxy_two_factor_uses_live_browser_for_captured_protocol(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    account_export_globals = roxy_registration.setup_2fa_from_selenium.__globals__
    calls = []

    class Driver:
        def execute_async_script(self, _script, path, payload):
            calls.append((path, payload))
            if path.endswith("/enroll"):
                return {
                    "status": 200,
                    "email": "fixture@example.invalid",
                    "body": {
                        "secret": "JBSWY3DPEHPK3PXP",
                        "session_id": "enrollment-session",
                    },
                }
            return {"status": 200, "body": {"success": True}}

    class FixedTotp:
        def __init__(self, secret):
            assert secret == "JBSWY3DPEHPK3PXP"

        @staticmethod
        def now():
            return "123456"

    monkeypatch.setattr(account_export_globals["pyotp"], "TOTP", FixedTotp)

    secret = roxy_registration.setup_2fa_from_selenium(
        Driver(),
        "fixture@example.invalid",
        proxy="http://proxy.example:8080",
    )

    assert secret == "JBSWY3DPEHPK3PXP"
    assert calls == [
        ("/backend-api/accounts/mfa/enroll", {"factor_type": "totp"}),
        (
            "/backend-api/accounts/mfa/user/activate_enrollment",
            {
                "code": "123456",
                "factor_type": "totp",
                "session_id": "enrollment-session",
            },
        ),
    ]


def test_roxy_two_factor_rejects_wrong_browser_account():
    roxy_registration = _load_vendor_roxy_registration()

    class Driver:
        @staticmethod
        def execute_async_script(_script, _path, _payload):
            return {
                "status": 200,
                "email": "other@example.invalid",
                "body": {
                    "secret": "JBSWY3DPEHPK3PXP",
                    "session_id": "enrollment-session",
                },
            }

    with pytest.raises(RuntimeError, match="different account"):
        roxy_registration.setup_2fa_from_selenium(
            Driver(),
            "fixture@example.invalid",
        )


def test_roxy_two_factor_reuses_existing_access_token(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    account_export_globals = roxy_registration.setup_2fa_from_selenium.__globals__
    calls = []

    class Driver:
        def execute_async_script(self, _script, path, payload, access_token):
            calls.append((path, payload, access_token))
            if path.endswith("/enroll"):
                return {
                    "status": 200,
                    "email": "",
                    "body": {
                        "secret": "JBSWY3DPEHPK3PXP",
                        "session_id": "enrollment-session",
                    },
                }
            return {"status": 200, "body": {"success": True}}

    class FixedTotp:
        def __init__(self, _secret):
            pass

        @staticmethod
        def now():
            return "123456"

    monkeypatch.setattr(account_export_globals["pyotp"], "TOTP", FixedTotp)

    secret = roxy_registration.setup_2fa_from_selenium(
        Driver(),
        "fixture@example.invalid",
        access_token="existing-access-token",
        authenticated_email="fixture@example.invalid",
    )

    assert secret == "JBSWY3DPEHPK3PXP"
    assert len(calls) == 2
    assert all(call[2] == "existing-access-token" for call in calls)


def test_roxy_two_factor_rejects_known_wrong_account_without_network():
    roxy_registration = _load_vendor_roxy_registration()

    class Driver:
        @staticmethod
        def execute_async_script(*_args):
            raise AssertionError("network should not run for a mismatched session")

    with pytest.raises(RuntimeError, match="different account"):
        roxy_registration.setup_2fa_from_selenium(
            Driver(),
            "fixture@example.invalid",
            access_token="existing-access-token",
            authenticated_email="other@example.invalid",
        )


def test_roxy_profile_submit_installs_post_auth_filter_before_click(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    calls = []

    class Driver:
        current_url = "https://auth.openai.com/about-you"

    driver = Driver()

    monkeypatch.setattr(roxy_registration, "_reset_create_account_activity", lambda _driver: None)
    monkeypatch.setattr(roxy_registration, "_check_manual_stop", lambda: None)
    monkeypatch.setattr(roxy_registration.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        roxy_registration,
        "_enable_roxy_post_auth_low_traffic",
        lambda _driver: calls.append("filter") or {"enabled": True},
    )

    def click(_driver):
        calls.append("click")
        return True

    def activity(_driver):
        if "click" in calls:
            return {
                "requests": 1,
                "responses": [{"status": 200, "contentType": "application/json", "body": "{}"}],
                "failures": [],
            }
        return {"requests": 0, "responses": [], "failures": []}

    monkeypatch.setattr(roxy_registration, "_click_if_enabled_submit", click)
    monkeypatch.setattr(roxy_registration, "_read_create_account_activity", activity)

    assert roxy_registration._submit_profile_and_wait(driver, timeout=10) is True
    assert calls[:2] == ["filter", "click"]


def test_roxy_signup_password_is_preferred_over_passwordless(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    verification_states = iter([False, True])
    passwordless_calls = []

    monkeypatch.setattr(
        roxy_registration,
        "_is_email_verification_page",
        lambda _driver: next(verification_states),
    )
    monkeypatch.setattr(roxy_registration, "_has_access_token", lambda _driver: False)
    monkeypatch.setattr(roxy_registration, "_password_page_state", lambda _driver: {})
    monkeypatch.setattr(roxy_registration, "_is_signup_password_page", lambda _driver: True)
    monkeypatch.setattr(roxy_registration, "_is_login_password_page", lambda _driver: False)
    monkeypatch.setattr(roxy_registration, "_registration_password", lambda: "Fixed-Password1!")
    monkeypatch.setattr(
        roxy_registration,
        "_click_passwordless_signup_if_present",
        lambda _driver: passwordless_calls.append(True) or {"ok": False},
    )

    class Driver:
        submitted_password = ""

        def execute_script(self, _script, password):
            self.submitted_password = password
            return {"ok": True, "reason": "submitted_password"}

    driver = Driver()
    result = roxy_registration._fill_password_page_if_present(
        driver,
        "fixture@example.invalid",
    )

    assert result == "Fixed-Password1!"
    assert driver.submitted_password == "Fixed-Password1!"
    assert passwordless_calls == []


def test_roxy_clicks_signup_password_link_from_email_verification(monkeypatch):
    roxy_registration = _load_vendor_roxy_registration()
    states = iter([False, True])

    monkeypatch.setattr(roxy_registration, "_is_email_verification_page", lambda _driver: True)
    monkeypatch.setattr(
        roxy_registration,
        "_is_signup_password_page",
        lambda _driver: next(states),
    )
    monkeypatch.setattr(roxy_registration.time, "sleep", lambda _seconds: None)

    class Driver:
        @staticmethod
        def execute_script(script):
            assert "/create-account/password" in script
            return True

    assert roxy_registration._click_signup_password_link_if_present(Driver()) is True


def test_roxy_retries_profile_failed_fetch_shell():
    roxy_registration = _load_vendor_roxy_registration()

    class Driver:
        @staticmethod
        def execute_script(script):
            assert "failed to fetch" in script
            assert "buttons.length === 1" in script
            return True

    assert roxy_registration._retry_profile_failed_fetch_if_present(Driver()) is True


def test_codex_switches_email_otp_to_exact_password_login(monkeypatch):
    roxy_codex = _load_vendor_roxy_codex_oauth()
    email_state = {"url": "https://auth.openai.com/email-verification", "inputs": []}
    password_state = {"url": "https://auth.openai.com/log-in/password", "inputs": []}

    monkeypatch.setattr(roxy_codex, "_phone_page_state", lambda _driver: email_state)
    monkeypatch.setattr(
        roxy_codex,
        "_wait_for_oauth_page_state",
        lambda _driver, timeout: ("login_password", password_state),
    )

    class Driver:
        @staticmethod
        def execute_script(script):
            assert "/log-in/password" in script
            return True

    classification, state = roxy_codex._switch_email_otp_to_login_password(Driver())

    assert classification == "login_password"
    assert state == password_state


def test_codex_waits_past_stale_password_dom(monkeypatch):
    roxy_codex = _load_vendor_roxy_codex_oauth()
    states = iter(
        [
            {"url": "https://auth.openai.com/log-in/password", "inputs": []},
            {"url": "https://auth.openai.com/mfa-challenge/session", "inputs": [{"name": "code", "autocomplete": "one-time-code"}]},
        ]
    )

    monkeypatch.setattr(roxy_codex, "_phone_page_state", lambda _driver: next(states))
    monkeypatch.setattr(roxy_codex, "_extract_callback_url_from_any_window", lambda _driver: "")
    monkeypatch.setattr(roxy_codex, "_raise_if_codex_cancelled", lambda: None)
    monkeypatch.setattr(roxy_codex.time, "sleep", lambda _seconds: None)

    classification, state = roxy_codex._wait_after_auth_form_submit(
        object(),
        "login_password",
        timeout=5,
    )

    assert classification == "totp_otp"
    assert "/mfa-challenge/" in state["url"]


def test_codex_password_login_falls_back_to_email_otp(monkeypatch):
    roxy_codex = _load_vendor_roxy_codex_oauth()
    email_state = {
        "url": "https://auth.openai.com/email-verification",
        "inputs": [{"name": "code", "autocomplete": "one-time-code"}],
    }
    monkeypatch.setattr(roxy_codex, "_type_any", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_click_if_present", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        roxy_codex,
        "_wait_after_auth_form_submit",
        lambda *_args, **_kwargs: ("email_otp", email_state),
    )

    classification, state = roxy_codex._submit_password_and_totp_login(
        object(),
        "password",
        "JBSWY3DPEHPK3PXP",
    )

    assert classification == "email_otp"
    assert state == email_state


def test_codex_totp_login_falls_back_to_email_otp(monkeypatch):
    roxy_codex = _load_vendor_roxy_codex_oauth()
    totp_state = {
        "url": "https://auth.openai.com/mfa-challenge/session",
        "inputs": [{"name": "code", "autocomplete": "one-time-code"}],
    }
    email_state = {
        "url": "https://auth.openai.com/email-verification",
        "inputs": [{"name": "code", "autocomplete": "one-time-code"}],
    }
    states = iter((("totp_otp", totp_state), ("email_otp", email_state)))
    monkeypatch.setattr(roxy_codex, "_type_any", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_type_otp", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_clear_otp_inputs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_click_if_present", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        roxy_codex,
        "_wait_after_auth_form_submit",
        lambda *_args, **_kwargs: next(states),
    )

    classification, state = roxy_codex._submit_password_and_totp_login(
        object(),
        "password",
        "JBSWY3DPEHPK3PXP",
    )

    assert classification == "email_otp"
    assert state == email_state


def test_chatgpt_web_login_accepts_home_after_totp(monkeypatch):
    roxy_codex = _load_vendor_roxy_codex_oauth()
    totp_state = {
        "url": "https://auth.openai.com/mfa-challenge/session",
        "inputs": [{"name": "code", "autocomplete": "one-time-code"}],
    }
    home_state = {
        "url": "https://chatgpt.com/",
        "title": "ChatGPT",
        "inputs": [{"type": "file"}],
        "actions": ["ChatGPT"],
    }
    states = iter((("totp_otp", totp_state), ("unknown", home_state)))
    monkeypatch.setattr(roxy_codex, "_type_any", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_type_otp", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_clear_otp_inputs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(roxy_codex, "_click_if_present", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        roxy_codex,
        "_wait_after_auth_form_submit",
        lambda *_args, **_kwargs: next(states),
    )

    classification, state = roxy_codex._submit_password_and_totp_login(
        object(),
        "password",
        "JBSWY3DPEHPK3PXP",
        allow_chatgpt_home=True,
    )

    assert classification == "chatgpt_home"
    assert state == home_state


def test_registration_session_material_accepts_direct_roxy_fields():
    from vendor.turb_gpt_free_register import bridge_runner

    material = bridge_runner._registration_session_material(
        {"accessToken": "AT", "sessionToken": "SESSION_FROM_PAYLOAD"},
        {
            "session_token": "SESSION_DIRECT",
            "cookies": "oai-did=device; cf_clearance=clearance",
        },
    )

    assert material["session_token"] == "SESSION_DIRECT"
    assert material["cookies"] == "oai-did=device; cf_clearance=clearance"
    assert '"accessToken":"AT"' in material["session"]


def test_session_refresh_cookie_normalizer_reconstructs_chunked_token():
    from vendor.turb_gpt_free_register import bridge_runner

    assert "chatgpt.session.refresh_http" in bridge_runner.OPERATIONS
    assert "chatgpt.session.refresh_from_token" in bridge_runner.OPERATIONS
    cookies = bridge_runner._session_refresh_browser_cookies(
        {
            "cookies": (
                "__Secure-next-auth.session-token.1=part-b; "
                "__Secure-next-auth.session-token.0=part-a; oai-did=device"
            )
        }
    )

    assert {item["name"] for item in cookies} == {
        "__Secure-next-auth.session-token.0",
        "__Secure-next-auth.session-token.1",
        "oai-did",
    }


def test_http_session_refresh_uses_unified_proxy_chain(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    calls = []

    class Chain:
        def __init__(self, upstream_proxy, clash_proxy):
            calls.append(("chain", upstream_proxy, clash_proxy))

        @staticmethod
        def start():
            calls.append(("start",))
            return "http://127.0.0.1:32100"

        @staticmethod
        def close():
            calls.append(("close",))

    class Manager:
        def __init__(self, proxy_url=None):
            calls.append(("manager", proxy_url))

        def refresh_by_oauth_token(
            self,
            refresh_token,
            client_id=None,
            *,
            timeout_seconds=30,
        ):
            calls.append(("oauth", refresh_token, client_id, timeout_seconds))
            from platforms.chatgpt.token_refresh import TokenRefreshResult

            return TokenRefreshResult(
                success=True,
                access_token="fresh-at",
                refresh_token="rotated-rt",
                driver="oauth_refresh_token",
            )

    import platforms.chatgpt.token_refresh as token_refresh

    monkeypatch.setitem(
        sys.modules,
        "core.proxy_chain",
        SimpleNamespace(BrowserProxyChain=Chain),
    )
    monkeypatch.setattr(token_refresh, "TokenRefreshManager", Manager)
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)

    result = bridge_runner.run_http_session_refresh(
        {
            "input": {
                "strategy": "oauth_refresh_token",
                "refresh_token": "saved-rt",
                "client_id": "client-id",
                "proxy": "http://account-proxy.example:8080",
                "timeout_seconds": 12,
            },
            "config": {"local_proxy": "http://127.0.0.1:7897"},
        }
    )

    assert result["session_refresh"]["access_token"] == "fresh-at"
    assert calls == [
        (
            "chain",
            "http://account-proxy.example:8080",
            "http://127.0.0.1:7897",
        ),
        ("start",),
        ("manager", "http://127.0.0.1:32100"),
        ("oauth", "saved-rt", "client-id", 12.0),
        ("close",),
    ]


def test_http_session_refresh_rejects_missing_expected_identity(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    class Chain:
        @staticmethod
        def start():
            return "http://127.0.0.1:32100"

        @staticmethod
        def close():
            return None

        def __init__(self, *_args, **_kwargs):
            pass

    class Manager:
        def __init__(self, proxy_url=None):
            self.proxy_url = proxy_url

        @staticmethod
        def refresh_by_session_token(
            session_token,
            cookies="",
            *,
            timeout_seconds=30,
        ):
            from platforms.chatgpt.token_refresh import TokenRefreshResult

            return TokenRefreshResult(
                success=True,
                access_token="opaque-at-without-identity",
                session_token=session_token,
                cookies=cookies,
                driver="session_token_http",
            )

    import platforms.chatgpt.token_refresh as token_refresh

    monkeypatch.setitem(
        sys.modules,
        "core.proxy_chain",
        SimpleNamespace(BrowserProxyChain=Chain),
    )
    monkeypatch.setattr(token_refresh, "TokenRefreshManager", Manager)
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)

    result = bridge_runner.run_http_session_refresh(
        {
            "input": {
                "strategy": "session_token_http",
                "session_token": "saved-session",
                "cookies": "oai-did=device",
                "expected_email": "expected@example.com",
                "expected_account_id": "acct-expected",
                "proxy": "http://account-proxy.example:8080",
            },
            "config": {"local_proxy": "http://127.0.0.1:7897"},
        }
    )

    assert result["ok"] is False
    assert result["session_refresh"]["access_token"] == ""
    assert result["session_refresh"]["error_code"] == "identity_mismatch"


def test_register_bridge_instrumentation_emits_core_phases_and_restores(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    events: list[dict] = []
    monkeypatch.setattr(
        bridge_runner,
        "emit",
        lambda event_type, **payload: events.append({"type": event_type, **payload}),
    )

    class Chain:
        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            return "http://127.0.0.1:12345"

    ui = SimpleNamespace(
        _is_password_page=lambda *_args, **_kwargs: True,
        _fill_password_if_present=lambda *_args, **_kwargs: "PASSWORD",
        _is_email_verification_page=lambda *_args, **_kwargs: True,
        _complete_profile_page=lambda *_args, **_kwargs: None,
    )
    source_wait_for_otp = lambda *_args, **_kwargs: "000000"
    source = SimpleNamespace(
        BrowserProxyChain=Chain,
        _create_signin_url=lambda *_args, **_kwargs: "https://auth.invalid",
        _browser_session=lambda *_args, **_kwargs: (None, None),
        _fill_email_if_visible=lambda *_args, **_kwargs: True,
        _ui=ui,
        wait_for_otp=source_wait_for_otp,
        _submit_otp_in_browser=lambda *_args, **_kwargs: "",
        _looks_like_profile_page=lambda *_args, **_kwargs: True,
        _fetch_browser_session=lambda *_args, **_kwargs: ({"accessToken": "TOKEN"}, object()),
        _verify_token_health=lambda *_args, **_kwargs: [{}],
        _codex_after_registration=lambda *_args, **_kwargs: {},
    )
    reporter = bridge_runner._RegistrationProgress(attempt=1, attempts=1, heartbeat_seconds=60)

    with bridge_runner._instrument_headless_registration(source, reporter):
        source.BrowserProxyChain("proxy").start()
        source._create_signin_url(None, None, "fixture@example.invalid", "en-US")
        source._browser_session(None, None)
        source._fill_email_if_visible(None, "fixture@example.invalid")
        source._ui._is_password_page(None)
        source._ui._fill_password_if_present(None, "fixture@example.invalid")
        source._ui._is_email_verification_page(None)
        source.wait_for_otp("fixture@example.invalid", after_ts=0)
        source._submit_otp_in_browser(None, "000000")
        source._looks_like_profile_page(None)
        source._ui._complete_profile_page(None, "Fixture", "1995-05-15")
        source._fetch_browser_session(None)
        source._verify_token_health(None, "TOKEN", "fixture@example.invalid")
        source._codex_after_registration("fixture@example.invalid", "proxy")

    stages = [str(event.get("stage") or "") for event in events]
    assert source.wait_for_otp is source_wait_for_otp
    assert stages == [
        "registration_proxy_starting",
        "registration_proxy_ready",
        "auth_bootstrap",
        "auth_page_loading",
        "auth_page_ready",
        "email_submitted",
        "password_page",
        "password_submitting",
        "password_submitted",
        "otp_page",
        "otp_waiting",
        "otp_received",
        "otp_submitting",
        "otp_submitted",
        "profile_page",
        "profile_submitting",
        "profile_submitted",
        "session_fetching",
        "session_ready",
        "token_verifying",
        "token_verified",
        "codex_followup",
        "codex_followup_completed",
    ]


def test_registration_progress_heartbeat_keeps_current_stage(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    events: list[dict] = []
    monkeypatch.setattr(
        bridge_runner,
        "emit",
        lambda event_type, **payload: events.append({"type": event_type, **payload}),
    )
    reporter = bridge_runner._RegistrationProgress(attempt=2, attempts=3, heartbeat_seconds=5)
    reporter.transition("otp_waiting", "waiting")
    reporter.once("otp", "otp_waiting", "duplicate")
    reporter.once("otp", "otp_waiting", "duplicate")

    assert reporter.current_stage == "otp_waiting"
    assert [event["message"] for event in events] == ["waiting", "duplicate"]
    assert all(event["data"]["attempt"] == 2 for event in events)


def test_runtime_env_is_applied_for_legacy_config_modules(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    monkeypatch.delenv("CODEX_OAUTH_DRIVER", raising=False)
    monkeypatch.delenv("CODEX_AUTH_URL_SOURCE", raising=False)
    bridge_runner._apply_runtime_env(
        {
            "CODEX_OAUTH_DRIVER": "cloak",
            "CODEX_AUTH_URL_SOURCE": "local",
        }
    )

    assert os.environ["CODEX_OAUTH_DRIVER"] == "cloak"
    assert os.environ["CODEX_AUTH_URL_SOURCE"] == "local"


def test_roxy_registration_runtime_config_is_mapped_from_workbench_profile():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    roxy_config = SimpleNamespace(
        ROXY_API_BASE="http://127.0.0.1:50000",
        ROXY_API_TOKEN="legacy-token",
        ROXY_PROFILE_ID="",
        ROXY_WORKSPACE_ID="",
        ROXY_PROJECT_ID="",
        ROXY_DEFAULT_OS="macOS",
        ROXY_DEFAULT_OS_VERSION="",
        ROXY_PROXY_CHECK_CHANNEL="IPRust.io",
        ROXY_ONE_PROFILE_PER_ACCOUNT=True,
        ROXY_DELETE_PROFILE_AFTER_RUN=True,
        ROXY_KEEP_BROWSER_OPEN=False,
        ROXY_LOW_TRAFFIC=False,
        ROXY_STATIC_CACHE=False,
        ROXY_VERIFY_PROXY_EXIT=True,
        ROXY_SIGNUP_ENTRY_MODE="k12_bootstrap",
        ROXY_USE_K12_OTP_PRELUDE=True,
        ROXY_PROXY_CHAIN_ENABLED=False,
        ROXY_SELENIUM_TIMEOUT=90,
        ROXY_API_RETRIES=3,
        ROXY_CREATE_WAIT_TIMEOUT=900,
        ROXY_CREATE_RETRY_DELAY=5,
        ROXY_OPEN_HEADLESS=False,
        ROXY_PROXY_CHAIN_CLASH_URL="http://127.0.0.1:7897",
        ROXY_PROFILE_CREATE_PAYLOAD={"name": "legacy"},
    )

    bridge_runner._configure_roxy_registration(
        {
            "roxy_api_base": "http://127.0.0.1:50100",
            "roxy_api_token": "profile-token",
            "roxy_workspace_id": "workspace-1",
            "roxy_project_id": "project-1",
            "roxy_one_profile_per_account": True,
            "roxy_delete_profile_after_run": False,
            "roxy_selenium_timeout": 150,
            "roxy_create_wait_timeout": 1200,
            "roxy_create_retry_delay": 7,
            "headless": True,
            "low_traffic": True,
            "static_cache": True,
            "local_proxy": "http://127.0.0.1:8899",
        },
        roxy_config,
    )

    assert roxy_config.ROXY_API_BASE == "http://127.0.0.1:50100"
    assert roxy_config.ROXY_API_TOKEN == "profile-token"
    assert roxy_config.ROXY_WORKSPACE_ID == "workspace-1"
    assert roxy_config.ROXY_PROJECT_ID == "project-1"
    assert roxy_config.ROXY_ONE_PROFILE_PER_ACCOUNT is True
    assert roxy_config.ROXY_DELETE_PROFILE_AFTER_RUN is False
    assert roxy_config.ROXY_SELENIUM_TIMEOUT == 150
    assert roxy_config.ROXY_CREATE_WAIT_TIMEOUT == 1200
    assert roxy_config.ROXY_CREATE_RETRY_DELAY == 7
    assert roxy_config.ROXY_OPEN_HEADLESS is True
    assert roxy_config.ROXY_LOW_TRAFFIC is True
    assert roxy_config.ROXY_STATIC_CACHE is True
    assert roxy_config.ROXY_VERIFY_PROXY_EXIT is False
    assert roxy_config.ROXY_SIGNUP_ENTRY_MODE == "k12_bootstrap"
    assert roxy_config.ROXY_USE_K12_OTP_PRELUDE is False
    assert roxy_config.ROXY_PROXY_CHAIN_CLASH_URL == "http://127.0.0.1:8899"
    # The shared workbench local proxy must not implicitly add a second hop
    # to Roxy; only an explicit per-profile flag enables the legacy chain.
    assert roxy_config.ROXY_PROXY_CHAIN_ENABLED is False
    assert bridge_runner.OPERATIONS["register.roxy"] is bridge_runner.run_register


def test_roxy_registration_allows_explicit_local_proxy_chain_opt_out():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    roxy_config = SimpleNamespace(
        ROXY_PROXY_CHAIN_ENABLED=True,
        ROXY_PROXY_CHAIN_CLASH_URL="http://127.0.0.1:7897",
    )

    bridge_runner._configure_roxy_registration(
        {
            "local_proxy": "http://127.0.0.1:45120",
            "roxy_proxy_chain_enabled": False,
        },
        roxy_config,
    )

    assert roxy_config.ROXY_PROXY_CHAIN_CLASH_URL == "http://127.0.0.1:45120"
    assert roxy_config.ROXY_PROXY_CHAIN_ENABLED is False


def test_roxy_registration_allows_explicit_proxy_exit_verification():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    roxy_config = SimpleNamespace(
        ROXY_VERIFY_PROXY_EXIT=False,
        ROXY_PROXY_CHAIN_ENABLED=False,
        ROXY_PROXY_CHAIN_CLASH_URL="",
    )

    bridge_runner._configure_roxy_registration(
        {"roxy_verify_proxy_exit": True},
        roxy_config,
    )

    assert roxy_config.ROXY_VERIFY_PROXY_EXIT is True


def test_roxy_profile_create_waits_for_capacity_and_retries(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "workspace-1")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROJECT_ID", "project-1")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROFILE_CREATE_PAYLOAD", {"name": "test"})
    monkeypatch.setattr(client_module._cfg, "ROXY_CREATE_WAIT_TIMEOUT", 30)
    monkeypatch.setattr(client_module._cfg, "ROXY_CREATE_RETRY_DELAY", 2)

    responses = iter(
        [
            RuntimeError("Roxy API 返回失败 POST /browser/create: 正在创建中，请稍等！"),
            RuntimeError("Roxy API 返回失败 POST /browser/create: 窗口额度不足"),
            {"code": 0, "data": {"dirId": "profile-3"}},
        ]
    )
    sleeps: list[float] = []
    client = client_module.RoxyBrowserClient()

    def fake_request(*_args, **_kwargs):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(client, "request", fake_request)
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert client.create_profile() == "profile-3"
    assert sleeps == [2.0, 2.0]


def test_roxy_proxy_parser_accepts_scheme_less_authenticated_http_proxy():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    info = client_module._proxy_url_to_roxy_info(
        "USER000000-zone-custom-region-JP-session-76877611-sessTime-180-sessAuto-1:secret@proxy.example:10000"
    )

    assert info["protocol"] == "HTTP"
    assert info["proxyCategory"] == "HTTP"
    assert info["host"] == "proxy.example"
    assert info["port"] == "10000"
    assert info["proxyUserName"] == (
        "USER000000-zone-custom-region-JP-session-76877611-sessTime-180-sessAuto-1"
    )
    assert info["proxyPassword"] == "secret"


def test_roxy_proxy_parser_keeps_socks5_category():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    info = client_module._proxy_url_to_roxy_info(
        "socks5h://proxy-user:proxy-secret@proxy.example:10000"
    )

    assert info["protocol"] == "SOCKS5"
    assert info["proxyCategory"] == "SOCKS5"


def test_roxy_proxy_latency_uses_detect_endpoint_without_opening_browser(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "138324")
    client = client_module.RoxyBrowserClient(api_base="http://127.0.0.1:50000")
    requests = []

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"code": 0, "data": {"checkStatus": 1, "lastIp": "203.0.113.7"}}

    def fake_request(method, url, **kwargs):
        requests.append((method, url, kwargs))
        return Response()

    monkeypatch.setattr(client.http, "request", fake_request)
    monkeypatch.setattr(
        client,
        "open_profile",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("latency detection must not open a browser")
        ),
    )
    times = iter([10.0, 10.125])
    monkeypatch.setattr(client_module.time, "perf_counter", lambda: next(times))

    result = client.detect_proxy_latency(
        "http://proxy-user:proxy-secret@proxy.example:10000",
        timeout=25,
    )

    assert result == {
        "reachable": True,
        "latency_ms": 125.0,
        "check_status": 1,
        "error_type": "",
    }
    assert len(requests) == 1
    method, url, kwargs = requests[0]
    assert method == "POST"
    assert url == "http://127.0.0.1:50000/proxy/detect"
    assert kwargs["timeout"] == 25.0
    assert kwargs["json"] == {
        "workspaceId": 138324,
        "moduleId": 0,
        "proxyMethod": "custom",
        "proxyCategory": "HTTP",
        "ipType": "IPV4",
        "protocol": "HTTP",
        "host": "proxy.example",
        "port": "10000",
        "proxyUserName": "proxy-user",
        "proxyPassword": "proxy-secret",
        "checkChannel": "IPRust.io",
    }
    assert "proxy-secret" not in repr(result)


def test_roxy_proxy_latency_reports_roxy_detection_failure(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "138324")
    client = client_module.RoxyBrowserClient(api_base="http://127.0.0.1:50000")

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"code": 101, "msg": "proxy detection failed", "data": None}

    monkeypatch.setattr(client.http, "request", lambda *_args, **_kwargs: Response())
    times = iter([20.0, 41.0])
    monkeypatch.setattr(client_module.time, "perf_counter", lambda: next(times))

    assert client.detect_proxy_latency(
        "http://proxy-user:proxy-secret@proxy.example:10000"
    ) == {
        "reachable": False,
        "latency_ms": 21000.0,
        "check_status": None,
        "error_type": "RoxyProxyDetectionError",
    }


def test_roxy_profile_payload_enables_random_fingerprint(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "workspace-1")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROJECT_ID", "")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROFILE_CREATE_PAYLOAD", {})
    monkeypatch.setattr(client_module._cfg, "ROXY_RANDOM_FINGERPRINT", True)
    captured = {}
    client = client_module.RoxyBrowserClient()

    def fake_request(*_args, **kwargs):
        captured.update(kwargs["json_body"])
        return {"code": 0, "data": {"dirId": "profile-random"}}

    monkeypatch.setattr(client, "request", fake_request)

    assert client.create_profile(use_configured_proxy_pool=False) == "profile-random"
    assert captured["randomFingerprint"] is True


def test_roxy_fingerprint_summary_separates_profile_id_from_page_surface():
    registration_module = _load_vendor_roxy_registration()

    surface = {
        "userAgent": "Mozilla/5.0 Chrome/150.0.0.0 Safari/537.36",
        "uaBrands": [{"brand": "Chromium", "version": "150"}],
        "uaMobile": False,
        "uaPlatform": "Windows",
        "platform": "Win32",
        "vendor": "Google Inc.",
        "language": "en-US",
        "languages": ["en-US", "en"],
        "timezone": "Asia/Tokyo",
        "hardwareConcurrency": 12,
        "deviceMemory": 8,
        "maxTouchPoints": 0,
        "screen": {"width": 1536, "height": 864},
        "viewport": {"width": 1536, "height": 776},
        "devicePixelRatio": 1,
        "canvasValue": "data:image/png;base64,surface-a",
        "webglVendor": "Google Inc.",
        "webglRenderer": "ANGLE renderer a",
    }

    class Driver:
        def execute_script(self, _script):
            return dict(surface)

    first = registration_module._collect_roxy_fingerprint_summary(Driver(), "profile-a")
    second = registration_module._collect_roxy_fingerprint_summary(Driver(), "profile-b")

    assert first["fingerprint_hash"] == second["fingerprint_hash"]
    assert first["profile_hash"] != second["profile_hash"]
    assert first["ua_major"] == "150"
    assert "canvasValue" not in first


def test_roxy_fingerprint_summary_changes_with_page_surface():
    registration_module = _load_vendor_roxy_registration()

    class Driver:
        def __init__(self, canvas_value):
            self.canvas_value = canvas_value

        def execute_script(self, _script):
            return {
                "userAgent": "Mozilla/5.0 Chrome/150.0.0.0 Safari/537.36",
                "platform": "Win32",
                "screen": {"width": 1440, "height": 900},
                "viewport": {"width": 1440, "height": 812},
                "hardwareConcurrency": 8,
                "deviceMemory": 8,
                "timezone": "Asia/Tokyo",
                "canvasValue": self.canvas_value,
                "webglVendor": "Google Inc.",
                "webglRenderer": "ANGLE renderer",
            }

    first = registration_module._collect_roxy_fingerprint_summary(Driver("surface-a"), "profile-a")
    second = registration_module._collect_roxy_fingerprint_summary(Driver("surface-b"), "profile-a")

    assert first["canvas_hash"] != second["canvas_hash"]
    assert first["fingerprint_hash"] != second["fingerprint_hash"]


def test_gcash_request_proxy_reuses_registration_roxy_chain(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    events = []

    class FakeChain:
        def __init__(self, upstream_proxy, clash_proxy):
            events.append(("chain_init", upstream_proxy, clash_proxy))

        def start(self):
            events.append(("chain_start",))
            return "http://127.0.0.1:34567"

        def close(self):
            events.append(("chain_close",))

    monkeypatch.setitem(
        sys.modules,
        "core.proxy_chain",
        SimpleNamespace(BrowserProxyChain=FakeChain),
    )
    roxy_config = SimpleNamespace(
        ROXY_PROXY_CHAIN_ENABLED=True,
        ROXY_PROXY_CHAIN_CLASH_URL="http://127.0.0.1:7897",
    )

    with bridge_runner._gcash_request_proxy(
        "http://provider-user:provider-pass@proxy.example:10000",
        roxy_config,
    ) as request_proxy:
        assert request_proxy == "http://127.0.0.1:34567"

    assert events == [
        (
            "chain_init",
            "http://provider-user:provider-pass@proxy.example:10000",
            "http://127.0.0.1:7897",
        ),
        ("chain_start",),
        ("chain_close",),
    ]


def test_roxy_registration_closes_proxy_chain_when_browser_exit_mismatches(monkeypatch):
    registration_module = _load_vendor_roxy_registration()

    events = []

    class FakeChain:
        def __init__(self, upstream_proxy, clash_proxy, **kwargs):
            events.append(("chain_init", upstream_proxy, clash_proxy, kwargs))

        def start(self):
            events.append(("chain_start",))
            return "http://127.0.0.1:34567"

        def close(self):
            events.append(("chain_close",))

    class FakeClient:
        def open_profile(self, proxy_url=None, profile_payload=None):
            events.append(("open_profile", proxy_url, profile_payload))
            return SimpleNamespace(profile_id="profile-1", raw={}, created_by_run=True)

        def cleanup_profile(self, opened):
            events.append(("cleanup_profile", opened.profile_id))

    class FakeDriver:
        def set_page_load_timeout(self, timeout):
            events.append(("timeout", timeout))

        def quit(self):
            events.append(("driver_quit",))

    monkeypatch.setitem(
        sys.modules,
        "core.proxy_chain",
        SimpleNamespace(BrowserProxyChain=FakeChain),
    )
    monkeypatch.setattr(registration_module, "RoxyBrowserClient", FakeClient)
    monkeypatch.setattr(registration_module, "_roxy_proxy_advertise_host", lambda: "192.0.2.10")
    monkeypatch.setattr(registration_module, "_build_driver", lambda _opened: FakeDriver())
    monkeypatch.setattr(registration_module, "_center_browser_window", lambda _driver: None)
    def fake_preflight(proxy):
        events.append(("preflight", proxy))
        return {"ip": "203.0.113.10", "country": "KR"}

    monkeypatch.setattr(registration_module, "_preflight_proxy_exit", fake_preflight)
    monkeypatch.setattr(
        registration_module,
        "_verify_roxy_proxy_exit",
        lambda _driver, _expected: (_ for _ in ()).throw(
            registration_module.RoxyChallengeError("browser exit mismatch")
        ),
    )
    monkeypatch.setattr(registration_module._cfg, "ROXY_PROXY_CHAIN_ENABLED", True)
    monkeypatch.setattr(registration_module._cfg, "ROXY_PROXY_CHAIN_CLASH_URL", "http://127.0.0.1:7897")
    monkeypatch.setattr(registration_module._cfg, "ROXY_VERIFY_PROXY_EXIT", True)
    monkeypatch.setattr(registration_module._cfg, "ROXY_USE_K12_OTP_PRELUDE", False)
    monkeypatch.setattr(registration_module._cfg, "ROXY_KEEP_BROWSER_OPEN", False)
    monkeypatch.setattr(registration_module._cfg, "ROXY_SELENIUM_TIMEOUT", 90)

    with pytest.raises(registration_module.RoxyChallengeError, match="browser exit mismatch"):
        registration_module._run_roxy_registration_once(
            "fixture@example.invalid",
            "Fixture",
            "1995-05-15",
            proxy="socks5h://provider-user:provider-pass@proxy.example:10000",
        )

    assert (
        "chain_init",
        "socks5h://provider-user:provider-pass@proxy.example:10000",
        "http://127.0.0.1:7897",
        {"listen_host": "192.0.2.10", "advertise_host": "192.0.2.10"},
    ) in events
    assert ("open_profile", "http://127.0.0.1:34567", None) in events
    assert ("preflight", "http://127.0.0.1:34567") in events
    assert ("driver_quit",) in events
    assert ("cleanup_profile", "profile-1") in events
    assert events[-1] == ("chain_close",)


def test_roxy_proxy_exit_accepts_gcash_rotating_ip_in_same_network(monkeypatch):
    registration_module = _load_vendor_roxy_registration()
    monkeypatch.setattr(
        registration_module,
        "_browser_proxy_exit",
        lambda _driver: {"ip": "139.135.241.182", "country": "PH"},
    )

    actual = registration_module._verify_roxy_proxy_exit(
        object(),
        {"ip": "139.135.241.82", "country": "PH"},
        allow_rotating_network=True,
    )

    assert actual["ip"] == "139.135.241.182"
    with pytest.raises(registration_module.RoxyChallengeError):
        registration_module._verify_roxy_proxy_exit(
            object(),
            {"ip": "139.135.241.82", "country": "PH"},
        )


def test_roxy_proxy_exit_parser_accepts_plain_text_ip():
    registration_module = _load_vendor_roxy_registration()

    assert registration_module._parse_proxy_exit_body("203.0.113.10\n") == {
        "ip": "203.0.113.10",
        "country": "",
    }


def test_roxy_preflight_proxy_exit_falls_back_to_plain_text_endpoint(monkeypatch):
    registration_module = _load_vendor_roxy_registration()
    monkeypatch.setattr(
        registration_module,
        "_proxy_exit_check_urls",
        lambda: ["https://first.invalid/json", "https://second.invalid/ip"],
    )

    class Response:
        text = "203.0.113.10\n"

        @staticmethod
        def raise_for_status():
            return None

    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if url.startswith("https://first"):
            raise RuntimeError("reset")
        return Response()

    monkeypatch.setattr(registration_module.requests, "get", fake_get)

    assert registration_module._preflight_proxy_exit("http://proxy.invalid:1") == {
        "ip": "203.0.113.10",
        "country": "",
    }
    assert [item[0] for item in calls] == [
        "https://first.invalid/json",
        "https://second.invalid/ip",
    ]


def test_roxy_proxy_mask_hides_scheme_less_credentials():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    masked = client_module._mask_proxy("proxy-user:proxy-secret@proxy.example:10000")

    assert masked == "http://***:***@proxy.example:10000"


def test_roxy_profile_create_retries_local_api_upstream_503(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "workspace-1")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROFILE_CREATE_PAYLOAD", {"name": "test"})
    monkeypatch.setattr(client_module._cfg, "ROXY_CREATE_WAIT_TIMEOUT", 30)
    monkeypatch.setattr(client_module._cfg, "ROXY_CREATE_RETRY_DELAY", 2)
    responses = iter([
        RuntimeError("Roxy API 返回失败 POST /browser/create: Request failed with status code 503"),
        {"code": 0, "data": {"dirId": "profile-after-503"}},
    ])
    sleeps = []
    client = client_module.RoxyBrowserClient()

    def fake_request(*_args, **_kwargs):
        result = next(responses)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(client, "request", fake_request)
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: sleeps.append(seconds))

    assert client.create_profile() == "profile-after-503"
    assert sleeps == [2.0]


def test_roxy_profile_create_does_not_retry_ambiguous_transport_timeout(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
        sys.path.insert(0, str(bridge_runner.ROOT))
        from vendor.turb_gpt_free_register.core import roxybrowser_client as client_module
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(client_module._cfg, "ROXY_WORKSPACE_ID", "workspace-1")
    monkeypatch.setattr(client_module._cfg, "ROXY_PROFILE_CREATE_PAYLOAD", {"name": "test"})
    client = client_module.RoxyBrowserClient()
    calls = 0

    def fail_request(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("Roxy API request timed out")

    monkeypatch.setattr(client, "request", fail_request)

    with pytest.raises(RuntimeError, match="timed out"):
        client.create_profile()
    assert calls == 1
