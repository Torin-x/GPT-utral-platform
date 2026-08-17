from __future__ import annotations

import sys
import importlib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = ROOT / "vendor" / "turb_gpt_free_register"


def _load_roxy_registration():
    original_path = list(sys.path)
    displaced = {
        key: value
        for key, value in list(sys.modules.items())
        if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config.")
    }
    try:
        for key in displaced:
            sys.modules.pop(key, None)
        sys.path.insert(0, str(VENDOR_ROOT))
        return importlib.import_module("core.roxy_registration")
    finally:
        for key in list(sys.modules):
            if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config."):
                sys.modules.pop(key, None)
        sys.modules.update(displaced)
        sys.path[:] = original_path


def test_roxy_registration_rotates_after_explicit_proxy_challenge(monkeypatch):
    module = _load_roxy_registration()
    calls: list[str] = []
    release_modes: list[bool] = []
    proxies = iter(["http://proxy-b.example:8080"])

    monkeypatch.setattr(module._cfg, "ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS", 3)
    monkeypatch.setattr(module._cfg, "ROXY_PROXY_COOLDOWN_SECONDS", 900)
    monkeypatch.setattr(module._proxy_cfg, "PROXY_POOL", [
        "http://proxy-a.example:8080",
        "http://proxy-b.example:8080",
    ])
    monkeypatch.setattr(module._proxy_cfg, "pick_proxy", lambda exclude=None, **_kwargs: next(proxies, ""))
    monkeypatch.setattr(module._proxy_cfg, "cooldown_proxy", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)

    def fake_run_once(**kwargs):
        calls.append(str(kwargs.get("proxy") or ""))
        release_modes.append(bool(kwargs.get("release_email_on_failure")))
        if len(calls) == 1:
            raise module.RoxyChallengeError("fixture challenge")
        return {"success": True, "email": kwargs["email"], "access_token": "TOKEN"}

    monkeypatch.setattr(module, "_run_roxy_registration_once", fake_run_once)

    result = module.run_roxy_registration(
        email="fixture@example.com",
        name="Fixture User",
        birthday="1990-01-01",
        proxy="http://proxy-a.example:8080",
        release_email_on_failure=False,
    )

    assert result["success"] is True
    assert calls == [
        "http://proxy-a.example:8080",
        "http://proxy-b.example:8080",
    ]
    assert release_modes == [False, False]


def test_roxy_registration_preserves_email_consumption_across_profile_failures(monkeypatch):
    module = _load_roxy_registration()
    proxies = iter(["http://proxy-b.example:8080"])
    calls = 0

    monkeypatch.setattr(module._cfg, "ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS", 2)
    monkeypatch.setattr(module._cfg, "ROXY_PROXY_COOLDOWN_SECONDS", 900)
    monkeypatch.setattr(module._proxy_cfg, "PROXY_POOL", [
        "http://proxy-a.example:8080",
        "http://proxy-b.example:8080",
    ])
    monkeypatch.setattr(module._proxy_cfg, "pick_proxy", lambda exclude=None, **_kwargs: next(proxies, ""))
    monkeypatch.setattr(module._proxy_cfg, "cooldown_proxy", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)

    def fake_run_once(**_kwargs):
        nonlocal calls
        calls += 1
        error = module.RoxyChallengeError("fixture challenge")
        error.email_consumed = calls == 1
        raise error

    monkeypatch.setattr(module, "_run_roxy_registration_once", fake_run_once)

    result = module.run_roxy_registration(
        email="fixture@example.com",
        name="Fixture User",
        birthday="1990-01-01",
        proxy="http://proxy-a.example:8080",
        release_email_on_failure=False,
    )

    assert result["success"] is False
    assert result["email_consumed"] is True
    assert calls == 2


def test_fetch_chatgpt_csrf_parses_same_origin_json():
    module = _load_roxy_registration()

    class Driver:
        def execute_async_script(self, _script):
            return {
                "status": 200,
                "url": "https://chatgpt.com/api/auth/csrf",
                "contentType": "application/json",
                "cfRay": "fixture-ray",
                "text": '{"csrfToken":"csrf-fixture"}',
            }

    assert module._fetch_chatgpt_csrf(Driver()) == "csrf-fixture"


def test_signin_cloudflare_waits_and_retries_in_same_profile(monkeypatch):
    module = _load_roxy_registration()
    calls = []
    recoveries = []

    class Driver:
        current_url = "https://chatgpt.com/"

        def get(self, url):
            self.current_url = url

    driver = Driver()
    responses = iter([
        {
            "status": 403,
            "url": "https://chatgpt.com/api/auth/signin/openai",
            "contentType": "text/html; charset=UTF-8",
            "cfRay": "fixture-ray",
            "text": "<html>challenges.cloudflare.com</html>",
        },
        {
            "status": 200,
            "url": "https://chatgpt.com/api/auth/signin/openai",
            "contentType": "application/json",
            "text": '{"url":"https://auth.openai.com/email-verification"}',
        },
    ])

    monkeypatch.setattr(module._cfg, "ROXY_SIGNIN_CF_RETRIES", 2, raising=False)
    monkeypatch.setattr(module, "_wait_for_cloudflare_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_ensure_chatgpt_device_id", lambda *_args: "did-fixture")
    monkeypatch.setattr(module, "_fetch_chatgpt_csrf", lambda *_args: "csrf-fixture")

    def fake_post(*_args):
        calls.append(_args[0])
        return next(responses)

    monkeypatch.setattr(module, "_post_chatgpt_signin", fake_post)
    monkeypatch.setattr(
        module,
        "_recover_chatgpt_signin_cloudflare",
        lambda current_driver, response: recoveries.append((current_driver, response["status"])) or True,
    )
    monkeypatch.setattr(module, "_cookie_value", lambda *_args: "did-fixture")

    result = module._open_chatgpt_signup_entry(driver, "fixture@example.com")

    assert result["signin_status"] == 200
    assert calls == [driver, driver]
    assert recoveries == [(driver, 403)]


def test_roxy_signup_entry_defaults_to_k12_and_visible_ui_is_explicit(monkeypatch):
    module = _load_roxy_registration()

    monkeypatch.setattr(module._cfg, "ROXY_SIGNUP_ENTRY_MODE", "k12_bootstrap", raising=False)
    assert module._roxy_signup_entry_mode() == "k12_bootstrap"
    monkeypatch.setattr(module._cfg, "ROXY_SIGNUP_ENTRY_MODE", "ui", raising=False)
    assert module._roxy_signup_entry_mode() == "ui"


def test_visible_ui_entry_only_navigates_browser(monkeypatch):
    module = _load_roxy_registration()
    navigations = []

    class Driver:
        current_url = ""

        def get(self, url):
            navigations.append(url)
            self.current_url = url

        def execute_async_script(self, *_args):
            raise AssertionError("visible UI entry must not synthesize auth requests")

    monkeypatch.setattr(module, "_wait_for_cloudflare_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)

    state = module._open_chatgpt_signup_ui(Driver())

    assert navigations == ["https://chatgpt.com/auth/login"]
    assert state["entry"] == "visible_ui"


def test_resend_click_without_toast_is_not_treated_as_fatal(monkeypatch):
    module = _load_roxy_registration()
    clock = [0.0]

    class Driver:
        current_url = "https://auth.openai.com/email-verification"

        def execute_script(self, script, *_args):
            if "target.scrollIntoView" in script:
                return {
                    "ok": True,
                    "clickFired": True,
                    "submitFired": False,
                    "text": "メールを再送信する",
                    "before": {
                        "url": "https://auth.openai.com/email-verification",
                        "timeOrigin": 1,
                        "resourceCount": 10,
                        "text": "メールを再送信する",
                        "bodyText": "受信箱を確認してください",
                    },
                }
            return {
                "ok": False,
                "reason": "unconfirmed",
                "navigation": False,
                "stateChanged": False,
                "message": False,
                "network": False,
                "submitFired": False,
                "currentText": "メールを再送信する",
            }

    monkeypatch.setattr(module.time, "time", lambda: clock[0])
    monkeypatch.setattr(module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    result = module._click_resend_email_otp(Driver(), timeout=10)

    assert result == {
        "ok": True,
        "text": "メールを再送信する",
        "confirmation": "click_event_unconfirmed",
    }


def test_resend_treats_about_you_transition_as_completed(monkeypatch):
    module = _load_roxy_registration()

    class Driver:
        current_url = "https://auth.openai.com/about-you"

        def execute_script(self, *_args):
            raise AssertionError("resend must not be clicked after OTP validation completed")

    result = module._click_resend_email_otp(Driver(), timeout=10)

    assert result == {
        "ok": True,
        "reason": "verification_already_completed",
        "confirmation": "page_left_email_verification",
    }


def test_registration_continues_when_page_advances_during_resend(monkeypatch):
    module = _load_roxy_registration()
    wait_calls = []
    outcomes = iter(["pending", "pending"])

    monkeypatch.setattr(module._cfg, "ROXY_SIGNUP_ENTRY_MODE", "k12_bootstrap", raising=False)
    monkeypatch.setattr(module, "_open_chatgpt_signup_entry", lambda *_args: {})
    monkeypatch.setattr(
        module,
        "_open_chatgpt_signup_ui",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("default K12 flow must not call the visible UI entry")
        ),
    )
    monkeypatch.setattr(module, "_maybe_accept", lambda *_args: None)
    monkeypatch.setattr(module, "_check_manual_stop", lambda: None)
    monkeypatch.setattr(module, "_is_email_verification_page", lambda _driver: True)
    monkeypatch.setattr(module, "_wait_for_cloudflare_exit", lambda *_args: None)
    monkeypatch.setattr(module, "_install_email_otp_response_hook", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_email_otp_validate_responses", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_otp_inputs", lambda *_args: None)
    monkeypatch.setattr(module, "_type_otp", lambda *_args: None)
    monkeypatch.setattr(module, "_click_continue", lambda *_args: None)
    monkeypatch.setattr(module, "_email_otp_page_state", lambda *_args: {"url": "email-verification"})
    monkeypatch.setattr(module, "human_delay", lambda *_args: None)
    monkeypatch.setattr(
        module,
        "wait_for_otp",
        lambda email, **_kwargs: wait_calls.append(email) or "696956",
    )
    monkeypatch.setattr(
        module,
        "_wait_after_email_otp_submit",
        lambda *_args, **_kwargs: next(outcomes),
    )
    monkeypatch.setattr(
        module,
        "_click_resend_email_otp",
        lambda *_args, **_kwargs: {
            "ok": True,
            "reason": "verification_already_completed",
            "confirmation": "page_left_email_verification",
        },
    )

    result = module._run_direct_roxy_email_otp(object(), "race@example.com", None)

    assert result is None
    assert wait_calls == ["race@example.com"]


def test_visible_ui_otp_landing_stays_on_otp_branch(monkeypatch):
    module = _load_roxy_registration()
    calls = []
    outcomes = iter(["accepted"])

    monkeypatch.setattr(module._cfg, "ROXY_SIGNUP_ENTRY_MODE", "ui", raising=False)
    monkeypatch.setattr(module, "_open_chatgpt_signup_ui", lambda *_args: {})
    monkeypatch.setattr(module, "_maybe_accept", lambda *_args: None)
    monkeypatch.setattr(module, "_check_manual_stop", lambda: None)
    monkeypatch.setattr(module, "_is_email_verification_page", lambda _driver: False)
    monkeypatch.setattr(module, "_is_signup_password_page", lambda _driver: False)
    monkeypatch.setattr(module, "_submit_email_and_wait_next", lambda *_args, **_kwargs: "otp")
    monkeypatch.setattr(
        module,
        "_click_signup_password_link_if_present",
        lambda _driver: calls.append("switch_to_password") or True,
    )
    monkeypatch.setattr(
        module,
        "_fill_password_page_if_present",
        lambda *_args, **_kwargs: calls.append("fill_password") or "Fixed-Password1!",
    )
    monkeypatch.setattr(module, "_wait_for_cloudflare_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_install_email_otp_response_hook", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_email_otp_validate_responses", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_otp_inputs", lambda *_args: None)
    monkeypatch.setattr(module, "_type_otp", lambda *_args: calls.append("type_otp"))
    monkeypatch.setattr(module, "_wait_after_email_otp_submit", lambda *_args, **_kwargs: next(outcomes))
    monkeypatch.setattr(module, "human_delay", lambda *_args: None)

    result = module._run_direct_roxy_email_otp(
        object(),
        "password-branch@example.com",
        "123456",
    )

    assert result is None
    assert calls == ["type_otp"]


def test_post_otp_failure_is_marked_as_email_consumed(monkeypatch):
    module = _load_roxy_registration()

    monkeypatch.setattr(
        module,
        "_finish_signup_password_after_otp",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("password page failed after OTP")
        ),
    )

    with pytest.raises(RuntimeError, match="password page failed") as caught:
        module._finish_verified_email_signup(
            object(),
            "fixture@example.com",
            "Fixed-Password1!",
        )

    assert caught.value.email_consumed is True


def test_renderer_timeout_is_treated_as_retryable_profile_loss():
    module = _load_roxy_registration()

    error = RuntimeError(
        "TimeoutException: Message: timeout: Timed out receiving message from renderer: 90.000"
    )

    assert module._is_browser_session_lost(error) is True


def test_japanese_operation_timeout_is_a_retryable_auth_error():
    module = _load_roxy_registration()

    snapshot = {
        "title": "不明なエラーが発生しました - OpenAI",
        "text": "不明なエラーが発生しました\nOperation timed out\nもう一度試す",
        "url": "https://auth.openai.com/create-account/password",
    }

    assert module._auth_transient_error_kind(snapshot) == "operation_timed_out"
    assert module._auth_transient_error_kind(
        {"title": "自己紹介", "text": "氏名 年齢"}
    ) == ""


def test_profile_wait_retries_operation_timeout_then_rotates_profile(monkeypatch):
    module = _load_roxy_registration()
    snapshot = {
        "title": "不明なエラーが発生しました - OpenAI",
        "text": "不明なエラーが発生しました\nOperation timed out\nもう一度試す",
        "url": "https://auth.openai.com/create-account/password",
        "inputs": [],
        "buttons": [{"text": "もう一度試す", "visible": True}],
        "widgets": [],
    }
    retries = []

    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(module, "_has_access_token", lambda _driver: False)
    monkeypatch.setattr(module, "_page_snapshot", lambda _driver: snapshot)
    monkeypatch.setattr(
        module,
        "_retry_profile_failed_fetch_if_present",
        lambda _driver: retries.append("clicked") or True,
    )

    with pytest.raises(module.RoxyChallengeError, match="operation_timed_out"):
        module._complete_profile_page(object(), "Fixture User", "1990-01-01", timeout=5)

    assert retries == ["clicked", "clicked"]


def test_profile_wait_recovers_password_page_after_retry(monkeypatch):
    module = _load_roxy_registration()
    snapshots = iter([
        {
            "title": "Unknown error",
            "text": "Operation timed out\nTry again",
            "url": "https://auth.openai.com/create-account/password",
            "inputs": [],
        },
        {
            "title": "Create a password",
            "text": "Create a password",
            "url": "https://auth.openai.com/create-account/password",
            "inputs": [{"type": "password", "visible": True}],
        },
        {
            "title": "Tell us about you",
            "text": "Full name Birthday",
            "url": "https://auth.openai.com/about-you",
            "inputs": [{"name": "name", "visible": True}],
        },
    ])
    current = {}
    calls = []

    def next_snapshot(_driver):
        current.clear()
        current.update(next(snapshots))
        return dict(current)

    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(module, "_has_access_token", lambda _driver: False)
    monkeypatch.setattr(module, "_page_snapshot", next_snapshot)
    monkeypatch.setattr(
        module,
        "_retry_profile_failed_fetch_if_present",
        lambda _driver: calls.append("retry") or True,
    )
    monkeypatch.setattr(
        module,
        "_is_signup_password_page",
        lambda _driver: current.get("url", "").endswith("/create-account/password"),
    )
    monkeypatch.setattr(
        module,
        "_fill_password_page_if_present",
        lambda _driver, email, timeout, password: calls.append(
            ("password", email, password)
        )
        or password,
    )
    monkeypatch.setattr(
        module,
        "_is_profile_like",
        lambda snapshot: snapshot.get("url", "").endswith("/about-you"),
    )
    monkeypatch.setattr(module, "_select_or_type", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(module, "_fill_birthday_or_age", lambda *_args: "birthday")
    monkeypatch.setattr(module, "_accept_profile_consents", lambda _driver: 0)
    monkeypatch.setattr(module, "human_delay", lambda *_args: None)
    monkeypatch.setattr(module, "_submit_profile_and_wait", lambda *_args, **_kwargs: True)

    assert module._complete_profile_page(
        object(),
        "Fixture User",
        "1990-01-01",
        timeout=5,
        email="fixture@example.com",
        password="Fixed-Password1!",
    ) is True
    assert calls == [
        "retry",
        ("password", "fixture@example.com", "Fixed-Password1!"),
    ]


def test_password_recovery_email_page_uses_a_fresh_otp(monkeypatch):
    module = _load_roxy_registration()
    calls = []

    class Driver:
        current_url = "https://auth.openai.com/email-verification"

    driver = Driver()
    monkeypatch.setattr(module, "_wait_for_cloudflare_exit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module,
        "_is_email_verification_page",
        lambda _driver: _driver.current_url.endswith("/email-verification"),
    )
    monkeypatch.setattr(
        module,
        "_click_resend_email_otp",
        lambda *_args, **_kwargs: calls.append("resend") or {"ok": True},
    )
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "_install_email_otp_response_hook", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_email_otp_validate_responses", lambda *_args: None)
    monkeypatch.setattr(module, "_clear_otp_inputs", lambda *_args: None)
    monkeypatch.setattr(
        module,
        "wait_for_otp",
        lambda email, **_kwargs: calls.append(("wait", email)) or "654321",
    )
    monkeypatch.setattr(module, "_type_otp", lambda _driver, otp: calls.append(("type", otp)))

    def accept_otp(_driver, timeout):
        calls.append(("outcome", timeout))
        driver.current_url = "https://auth.openai.com/about-you"
        return "accepted"

    monkeypatch.setattr(module, "_wait_after_email_otp_submit", accept_otp)

    module._recover_email_otp_after_password(driver, "fixture@example.com")

    assert calls == [
        "resend",
        ("wait", "fixture@example.com"),
        ("type", "654321"),
        ("outcome", 3),
    ]


def test_profile_wait_detects_email_otp_return_after_password(monkeypatch):
    module = _load_roxy_registration()
    calls = []

    class Driver:
        state = "email_otp"

    driver = Driver()
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(module, "_has_access_token", lambda _driver: _driver.state == "authenticated")
    monkeypatch.setattr(
        module,
        "_page_snapshot",
        lambda _driver: {
            "url": "https://auth.openai.com/email-verification",
            "inputs": [{"name": "code", "visible": True}],
        },
    )
    monkeypatch.setattr(module, "_auth_transient_error_kind", lambda _snapshot: "")
    monkeypatch.setattr(
        module,
        "_is_email_verification_page",
        lambda _driver: _driver.state == "email_otp",
    )

    def recover(_driver, email):
        calls.append(email)
        _driver.state = "authenticated"

    monkeypatch.setattr(module, "_recover_email_otp_after_password", recover)
    monkeypatch.setattr(module, "_check_manual_stop", lambda: None)

    assert module._complete_profile_page(
        driver,
        "Fixture User",
        "1990-01-01",
        timeout=5,
        email="fixture@example.com",
        password="Fixed-Password1!",
    ) is False
    assert calls == ["fixture@example.com"]


def test_otp_returning_to_password_form_reuses_original_password(monkeypatch):
    module = _load_roxy_registration()
    calls = []

    monkeypatch.setattr(
        module,
        "_password_page_state",
        lambda _driver: {
            "url": "https://auth.openai.com/create-account/password",
            "inputs": [
                {
                    "visible": True,
                    "type": "password",
                    "name": "new-password",
                    "autocomplete": "new-password",
                }
            ],
        },
    )
    monkeypatch.setattr(module, "_is_login_password_page", lambda _driver: False)
    monkeypatch.setattr(
        module,
        "_fill_password_page_if_present",
        lambda _driver, email, timeout, password: calls.append(
            (email, timeout, password)
        )
        or password,
    )

    result = module._finish_signup_password_after_otp(
        object(),
        "fixture@example.com",
        "Fixed-Password1!",
    )

    assert result == "Fixed-Password1!"
    assert calls == [("fixture@example.com", 20, "Fixed-Password1!")]
