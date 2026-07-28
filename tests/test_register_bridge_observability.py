from __future__ import annotations

import logging
import os
import sys
from types import SimpleNamespace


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


def test_source_registration_logs_are_forwarded_without_patching_source(monkeypatch):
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

    with bridge_runner.forward_source_registration_logs():
        logging.getLogger("core.headless_registration").info(
            "[Headless注册] 填写邮箱，url=https://auth.openai.com"
        )
        logging.getLogger("core.headless_registration").error(
            "[Headless注册] 失败：验证码过期"
        )
        logging.getLogger("unrelated.logger").info("must not be forwarded")

    assert [(event["level"], event["stage"]) for event in events] == [
        ("info", "email_submitted"),
        ("error", "otp_waiting"),
    ]
    assert "填写邮箱" in events[0]["message"]
