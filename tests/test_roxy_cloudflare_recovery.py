from __future__ import annotations

import sys
import importlib
from pathlib import Path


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
    proxies = iter(["http://proxy-b.example:8080"])

    monkeypatch.setattr(module._cfg, "ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS", 3)
    monkeypatch.setattr(module._cfg, "ROXY_PROXY_COOLDOWN_SECONDS", 900)
    monkeypatch.setattr(module._proxy_cfg, "PROXY_POOL", [
        "http://proxy-a.example:8080",
        "http://proxy-b.example:8080",
    ])
    monkeypatch.setattr(module._proxy_cfg, "pick_proxy", lambda exclude=None: next(proxies, ""))
    monkeypatch.setattr(module._proxy_cfg, "cooldown_proxy", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "human_delay", lambda *_args, **_kwargs: None)

    def fake_run_once(**kwargs):
        calls.append(str(kwargs.get("proxy") or ""))
        if len(calls) == 1:
            raise module.RoxyChallengeError("fixture challenge")
        return {"success": True, "email": kwargs["email"], "access_token": "TOKEN"}

    monkeypatch.setattr(module, "_run_roxy_registration_once", fake_run_once)

    result = module.run_roxy_registration(
        email="fixture@example.com",
        name="Fixture User",
        birthday="1990-01-01",
        proxy="http://proxy-a.example:8080",
    )

    assert result["success"] is True
    assert calls == [
        "http://proxy-a.example:8080",
        "http://proxy-b.example:8080",
    ]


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

    monkeypatch.setattr(module, "_open_chatgpt_signup_entry", lambda *_args: {})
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


def test_renderer_timeout_is_treated_as_retryable_profile_loss():
    module = _load_roxy_registration()

    error = RuntimeError(
        "TimeoutException: Message: timeout: Timed out receiving message from renderer: 90.000"
    )

    assert module._is_browser_session_lost(error) is True
