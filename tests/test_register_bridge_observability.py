from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest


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
    assert roxy_config.ROXY_PROXY_CHAIN_CLASH_URL == "http://127.0.0.1:8899"
    assert bridge_runner.OPERATIONS["register.roxy"] is bridge_runner.run_register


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
    assert info["host"] == "proxy.example"
    assert info["port"] == "10000"
    assert info["proxyUserName"] == (
        "USER000000-zone-custom-region-JP-session-76877611-sessTime-180-sessAuto-1"
    )
    assert info["proxyPassword"] == "secret"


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
