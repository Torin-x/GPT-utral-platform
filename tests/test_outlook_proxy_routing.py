from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
LEGACY_ROOT = ROOT / "vendor" / "turb_gpt_free_register"


def _legacy_env(**updates: str) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.update(updates)
    return env


def _run_legacy(script: str, **env_updates: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=LEGACY_ROOT,
        env=_legacy_env(**env_updates),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        timeout=30,
    )


def test_outlook_http_sessions_use_configured_proxy():
    result = _run_legacy(
        """
import json
from config import email
email.OUTLOOK_PROXY = "127.0.0.1:7897"
from core import outlook_client
remote = outlook_client._http_session()
direct = outlook_client._ms_http()
try:
    print(json.dumps({"remote": remote.proxies, "direct": direct.proxies}, sort_keys=True))
finally:
    remote.close()
    direct.close()
"""
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    expected = {
        "http": "http://127.0.0.1:7897",
        "https": "http://127.0.0.1:7897",
    }
    assert payload == {"remote": expected, "direct": expected}


def test_bridge_uses_local_proxy_for_outlook(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner
from config import email
bridge_runner.configure_legacy_runtime({"local_proxy": "socks5h://127.0.0.1:7898"})
print(json.dumps({"proxy": email.OUTLOOK_PROXY}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "proxy": "socks5h://127.0.0.1:7898"
    }


def test_bridge_uses_local_proxy_for_sms(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner
from config import codex
bridge_runner.configure_legacy_runtime({"local_proxy": "socks5h://127.0.0.1:7898"})
print(json.dumps({"proxy": codex.SMS_PROXY}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "proxy": "socks5h://127.0.0.1:7898"
    }


def test_bridge_can_enable_cloak_headed_mode_per_run(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner
from config import cloakbrowser
bridge_runner.configure_legacy_runtime({"cloak_headless": False})
print(json.dumps({"headless": cloakbrowser.CLOAK_HEADLESS}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {"headless": False}


def test_codex_oauth_recognizes_multilingual_cloudflare_pages():
    result = _run_legacy(
        """
import json
from core.roxy_codex_oauth import _classify_oauth_page_state
print(json.dumps({
    "english": _classify_oauth_page_state({"url": "https://auth.openai.com/oauth/authorize", "title": "Just a moment...", "bodyText": "Checking your browser"}),
    "japanese": _classify_oauth_page_state({"url": "https://auth.openai.com/oauth/authorize", "title": "しばらくお待ちください", "bodyText": "セキュリティ検証の実行"}),
    "chinese": _classify_oauth_page_state({"url": "https://auth.openai.com/oauth/authorize", "title": "请稍候", "bodyText": "正在验证"}),
}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "english": "cloudflare_challenge",
        "japanese": "cloudflare_challenge",
        "chinese": "cloudflare_challenge",
    }


def test_codex_oauth_recognizes_login_password_page():
    result = _run_legacy(
        """
import json
from core.roxy_codex_oauth import _classify_oauth_page_state

print(json.dumps({
    "url": _classify_oauth_page_state({
        "url": "https://auth.openai.com/log-in/password",
        "title": "Enter your password",
        "bodyText": "Log in or use a one-time code",
        "inputs": [{"type": "password", "name": "password", "autocomplete": "current-password"}],
        "actions": ["Continue", "Use a one-time code"],
    }),
    "input": _classify_oauth_page_state({
        "url": "https://auth.openai.com/auth/continue",
        "title": "Password",
        "bodyText": "使用验证码登录",
        "inputs": [{"type": "password", "name": "password"}],
        "actions": ["使用验证码登录"],
    }),
}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "url": "login_password",
        "input": "login_password",
    }


def test_codex_oauth_password_page_switches_to_email_code_login():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth as oauth

calls = {"fill": 0, "submit": 0, "switch": 0}
oauth._fill_email_address_verified = lambda _driver, _email: calls.__setitem__("fill", calls["fill"] + 1)
oauth._submit_email_step = lambda _driver: calls.__setitem__("submit", calls["submit"] + 1)
oauth._wait_after_oauth_email_submit = lambda _driver, timeout=20: (
    "login_password",
    {"url": "https://auth.openai.com/log-in/password", "inputs": [{"type": "password"}], "actions": ["Use a one-time code"]},
)
def switch(_driver, timeout=25):
    calls["switch"] += 1
    return "email_otp", {"url": "https://auth.openai.com/email-verification"}
oauth._switch_login_password_to_email_otp = switch
oauth.human_delay = lambda _kind: None

state = oauth._prepare_oauth_email_login(object(), "member@example.com", max_attempts=2)
print(json.dumps({"state": state, "calls": calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "state": "email_otp",
        "calls": {"fill": 1, "submit": 1, "switch": 1},
    }


def test_codex_oauth_clicks_passwordless_login_and_confirms_otp_page():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth as oauth

calls = {"click": 0, "state": 0}
clock = [0.0]
states = [
    {"url": "https://auth.openai.com/log-in/password", "inputs": [{"type": "password"}], "actions": ["Use a one-time code"]},
    {"url": "https://auth.openai.com/log-in/password", "inputs": [{"type": "password"}], "actions": ["Use a one-time code"]},
    {"url": "https://auth.openai.com/log-in/password", "inputs": [], "actions": [], "bodyText": "Loading..."},
    {"url": "https://auth.openai.com/email-verification", "inputs": [], "actions": [], "bodyText": "Loading..."},
    {"url": "https://auth.openai.com/email-verification", "inputs": [{"name": "code", "autocomplete": "one-time-code"}], "actions": ["Continue"]},
]
def page_state(_driver):
    calls["state"] += 1
    return states.pop(0) if states else {"url": "https://auth.openai.com/email-verification", "inputs": [{"name": "code", "autocomplete": "one-time-code"}]}
oauth._phone_page_state = page_state
def click(_driver):
    calls["click"] += 1
    return {"ok": True, "reason": "clicked_passwordless_send_otp", "text": "Use a one-time code"}
oauth._click_passwordless_signup_if_present = click
oauth._raise_if_codex_cancelled = lambda: None
oauth._extract_callback_url_from_any_window = lambda _driver: ""
oauth.time.time = lambda: clock[0]
oauth.time.sleep = lambda seconds: clock.__setitem__(0, clock[0] + float(seconds))

classification, state = oauth._switch_login_password_to_email_otp(object(), timeout=25)
print(json.dumps({"classification": classification, "url": state["url"], "calls": calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "classification": "email_otp",
        "url": "https://auth.openai.com/email-verification",
        "calls": {"click": 1, "state": 5},
    }


def test_codex_oauth_cloudflare_wait_extends_short_page_timeout():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth as oauth

clock = [0.0]
states = [
    {"url": "https://auth.openai.com/oauth/authorize", "title": "Just a moment...", "bodyText": "Checking your browser", "inputs": [], "actions": []},
    {"url": "https://auth.openai.com/oauth/authorize", "title": "Just a moment...", "bodyText": "Checking your browser", "inputs": [], "actions": []},
]
email_state = {"url": "https://auth.openai.com/log-in", "title": "Welcome back - OpenAI", "bodyText": "", "inputs": [{"type": "email", "name": "email"}], "actions": ["Continue"]}

oauth._roxy_cfg.ROXY_CHALLENGE_WAIT_SECONDS = 8
oauth._raise_if_codex_cancelled = lambda: None
oauth._extract_callback_url_from_any_window = lambda _driver: ""
oauth._phone_page_state = lambda _driver: states.pop(0) if states else email_state
oauth.time.time = lambda: clock[0]
oauth.time.sleep = lambda seconds: clock.__setitem__(0, clock[0] + float(seconds))

classification, state = oauth._wait_for_oauth_page_state(object(), timeout=1)
print(json.dumps({"classification": classification, "elapsed": clock[0], "url": state.get("url")}))
"""
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["classification"] == "email_login"
    assert payload["elapsed"] >= 3.5
    assert payload["url"] == "https://auth.openai.com/log-in"


def test_codex_oauth_retries_incomplete_email_on_same_login_page():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth as oauth

calls = {"fill": 0, "submit": 0}
def fill(_driver, _email):
    calls["fill"] += 1
    if calls["fill"] == 1:
        raise RuntimeError("email_value_not_ready: value=m")
def submit(_driver):
    calls["submit"] += 1

oauth._fill_email_address_verified = fill
oauth._submit_email_step = submit
oauth._wait_for_oauth_page_state = lambda _driver, timeout=15: ("email_login", {"url": "https://auth.openai.com/log-in", "inputs": [{"type": "email", "value": "m"}], "actions": ["Continue"]})
oauth._wait_after_oauth_email_submit = lambda _driver, timeout=20: ("email_otp", {"url": "https://auth.openai.com/email-verification"})
oauth._email_input_value_state = lambda _driver: {"url": "https://auth.openai.com/log-in", "inputs": [{"value": "m"}]}
oauth.human_delay = lambda _kind: None
oauth.time.sleep = lambda _seconds: None

state = oauth._prepare_oauth_email_login(object(), "member@example.com", max_attempts=3)
print(json.dumps({"state": state, "calls": calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "state": "email_otp",
        "calls": {"fill": 2, "submit": 1},
    }


def test_codex_oauth_atomically_refills_truncated_email_value():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth as oauth

calls = {"type": 0, "verify": 0, "direct": 0}
def type_email(_driver, _email, timeout=None):
    calls["type"] += 1
def verify(_driver, email, timeout=1.5):
    calls["verify"] += 1
    if calls["verify"] == 1:
        return False, {"inputs": [{"value": "m"}]}
    return True, {"inputs": [{"value": email}]}
def direct(_driver, email):
    calls["direct"] += 1
    return {"ok": True, "value": email}

oauth._type_email_address = type_email
oauth._wait_for_expected_email_value = verify
oauth._set_email_value_with_native_events = direct
oauth._raise_if_codex_cancelled = lambda: None

oauth._fill_email_address_verified(object(), "member@example.com", attempts=3)
print(json.dumps(calls))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "type": 1,
        "verify": 2,
        "direct": 1,
    }


def test_email_submit_does_not_pass_element_handle_between_driver_calls():
    result = _run_legacy(
        """
import json
from core import roxy_registration as registration

class Driver:
    def __init__(self):
        self.calls = []
    def execute_script(self, script, *args):
        self.calls.append({"has_raw_buttons": "rawButtons" in script, "arg_types": [type(arg).__name__ for arg in args]})
        if "rawButtons" in script:
            return {"ok": True, "reason": "native_primary_submit", "targetAttrs": "type=submit", "primary": True}
        return True

driver = Driver()
registration._is_oauth_consent_like = lambda _driver: False
registration._assert_not_external_idp = lambda _driver, _stage: None
registration.time.sleep = lambda _seconds: None
ok = registration._submit_nearest_form_for_active_input(driver)
print(json.dumps({"ok": ok, "calls": driver.calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["ok"] is True
    assert len(payload["calls"]) == 2
    assert payload["calls"][0]["arg_types"] == ["str"]
    assert payload["calls"][1]["arg_types"] == ["str"]


def test_email_otp_is_written_atomically_and_verified_as_complete_value():
    result = _run_legacy(
        """
import json
from core import roxy_registration as registration

class Driver:
    current_url = "https://auth.openai.com/email-verification"
    def __init__(self):
        self.calls = []
        self.value = ""
    def execute_script(self, script, *args):
        self.calls.append({"atomic": "const expectedCode" in script, "arg_types": [type(arg).__name__ for arg in args]})
        if "const expectedCode" in script:
            self.value = str(args[0])
            return {"ok": True, "mode": "single", "count": 1, "values": [self.value], "aggregate": self.value}
        return {"url": self.current_url, "count": 1, "mode": "single", "values": [self.value], "aggregate": self.value}

driver = Driver()
registration.time.sleep = lambda _seconds: None
registration._type_otp(driver, "154645")
print(json.dumps({"value": driver.value, "calls": driver.calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["value"] == "154645"
    assert payload["calls"] == [
        {"atomic": True, "arg_types": ["str"]},
        {"atomic": False, "arg_types": []},
    ]


def test_resend_email_otp_clicks_inside_page_and_confirms_submit_event():
    result = _run_legacy(
        """
import json
from core import roxy_registration as registration

class Driver:
    current_url = "https://auth.openai.com/email-verification"
    def __init__(self):
        self.calls = []
    def execute_script(self, script, *args):
        self.calls.append({"click_script": "target.click()" in script, "arg_types": [type(arg).__name__ for arg in args]})
        if "target.click()" in script:
            return {"ok": True, "reason": "submit_event", "clickFired": True, "submitFired": True,
                    "text": "Resend email", "before": {"url": self.current_url, "timeOrigin": 1, "resourceCount": 0, "text": "Resend email"}}
        return {"ok": True, "reason": "submit_event", "submitFired": True}

driver = Driver()
registration.time.sleep = lambda _seconds: None
clicked = registration._click_resend_email_otp(driver, timeout=2)
print(json.dumps({"clicked": clicked, "calls": driver.calls}))
"""
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["clicked"] == {
        "ok": True,
        "text": "Resend email",
        "confirmation": "submit_event",
    }
    assert payload["calls"] == [
        {"click_script": True, "arg_types": []},
        {"click_script": False, "arg_types": ["dict"]},
    ]


def test_bridge_applies_codex_sms_overrides(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner
from config import codex
bridge_runner.configure_legacy_runtime({
    "legacy_sms_provider": "smsbower",
    "legacy_smsbower_api_base": "https://sms.example.test/handler",
    "legacy_sms_api_key": "secret",
    "legacy_sms_country": "48",
    "legacy_sms_country_pool": ["48"],
    "legacy_sms_service": "dr",
    "legacy_sms_min_price": "0.03",
    "legacy_sms_max_price": "0.12",
    "legacy_sms_max_retries": 18,
})
print(json.dumps({
    "provider": codex.SMS_PROVIDER,
    "base": codex.SMSBOWER_API_BASE,
    "key": codex.SMS_API_KEY,
    "country": codex.SMS_COUNTRY,
    "pool": codex.SMS_COUNTRY_POOL,
    "service": codex.SMS_SERVICE,
    "min_price": codex.SMS_MIN_PRICE,
    "max_price": codex.SMS_MAX_PRICE,
    "retries": codex.SMS_MAX_RETRIES,
}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "provider": "smsbower",
        "base": "https://sms.example.test/handler",
        "key": "secret",
        "country": "48",
        "pool": ["48"],
        "service": "dr",
        "min_price": "0.03",
        "max_price": "0.12",
        "retries": 18,
    }


def test_bridge_preserves_runtime_smsbower_max_price(tmp_path):
    runtime = tmp_path / "legacy" / "turb-gpt-free-register"
    runtime.mkdir(parents=True)
    (runtime / ".env").write_text(
        '\n'.join([
            'SMS_PROVIDER="smsbower"',
            'SMS_COUNTRY_POOL="48\\n95\\n143"',
            'SMS_COUNTRY="48"',
            'SMS_MAX_PRICE="0.06"',
        ]) + '\n',
        encoding="utf-8",
    )
    result = _run_legacy(
        """
import json
import bridge_runner
bridge_runner.configure_legacy_runtime({})
bridge_runner._apply_codex_sms_safety_defaults({})
from config import codex
print(json.dumps({"country": codex.SMS_COUNTRY, "pool": codex.SMS_COUNTRY_POOL, "max_price": codex.SMS_MAX_PRICE}))
""",
        APP_DATA_DIR=str(tmp_path),
        SMS_PROVIDER="",
        SMS_COUNTRY_POOL="",
        SMS_COUNTRY="",
        SMS_MAX_PRICE="",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "country": "48",
        "pool": ["48", "95", "143"],
        "max_price": "0.06",
    }


def test_codex_bridge_syncs_mailbox_and_installs_icloud_adapter(tmp_path):
    result = _run_legacy(
        """
import contextlib
import json
import sys
import types
import bridge_runner

calls = []
bridge_runner.configure_legacy_runtime = lambda _config: __import__("pathlib").Path(".")
bridge_runner.legacy_email_pool_lock = lambda _runtime: contextlib.nullcontext()
bridge_runner._upsert_email_pool_records = lambda _db, records, source: calls.append(
    {"event": "upsert", "source": source, "email": records[0]["email"], "has_key": bool(records[0].get("access_key"))}
) or (1, 0, 0)
bridge_runner._install_icloud_mailbox_adapter = lambda: calls.append({"event": "adapter"})

core = types.ModuleType("core")
core.__path__ = []
core.db = types.ModuleType("core.db")
codex = types.ModuleType("core.codex_oauth")
codex.run_codex_oauth = lambda email, force, cancel_event, **kwargs: {
    "ok": False,
    "status": "failed",
    "email": email,
    "message": "fixture",
}
sys.modules["core"] = core
sys.modules["core.db"] = core.db
sys.modules["core.codex_oauth"] = codex

response = bridge_runner.run_codex_oauth({
    "input": {
        "email": "mail@icloud.com",
        "mailbox": {
            "source": "icloud",
            "email": "mail@icloud.com",
            "access_key": "secret",
            "code_url": "https://icloud.example.test/code",
        },
    },
    "config": {},
})
print(json.dumps({"calls": calls, "status": response["status"]}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "calls": [
            {
                "event": "upsert",
                "source": "icloud",
                "email": "mail@icloud.com",
                "has_key": True,
            },
            {"event": "adapter"},
        ],
        "status": "failed",
    }


def test_bridge_explicit_mailbox_material_selects_icloud_and_preserves_outlook(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner
from workbenches import icloud_mailbox
from core import outlook_client

icloud_mailbox.wait_for_verification_code = lambda key, **kwargs: (
    "icloud:" + key + ":" + str(kwargs.get("after_ts"))
    + ":" + str(kwargs.get("base_url")) + ":" + str(kwargs.get("code_url"))
)
outlook_client.fetch_latest_otp = lambda email, **kwargs: (
    "outlook:" + email + ":" + str(kwargs.get("after_ts"))
)

icloud = bridge_runner._explicit_mailbox_otp_provider(
    {
        "source": "icloud",
        "email": "same@example.com",
        "access_key": "icloud-key",
        "base_url": "https://account.example.test/mail",
        "code_url": "https://account.example.test/mail/custom-code",
    },
    "same@example.com",
)
outlook = bridge_runner._explicit_mailbox_otp_provider(
    {
        "source": "outlook",
        "email": "same@example.com",
    },
    "same@example.com",
)
print(json.dumps({
    "icloud": icloud("same@example.com", after_ts=1),
    "outlook": outlook("same@example.com", after_ts=2),
}))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "icloud": (
            "icloud:icloud-key:1:https://account.example.test/mail:"
            "https://account.example.test/mail/custom-code"
        ),
        "outlook": "outlook:same@example.com:2",
    }


def test_roxy_registration_wait_for_otp_uses_existing_icloud_code_url(tmp_path):
    result = _run_legacy(
        """
import json
import bridge_runner

email = "existing-roxy@icloud.com"
base_url = "https://icloud.example.test/mail"
code_url = "https://icloud.example.test/mail/custom-verification-code"
bridge_runner.run_email_import({
    "input": {
        "source": "icloud",
        "records": [{
            "email": email,
            "base_url": base_url,
            "code_url": code_url,
            "access_key": "existing-icloud-key",
            "provider_type": "icloud",
            "original_line": email + "-existing-icloud-key",
        }],
    },
    "config": {},
})
bridge_runner.configure_legacy_runtime({})

from config import email as email_config
from workbenches import icloud_mailbox

email_config.USE_EMAIL_SERVICE = True
calls = []
icloud_mailbox.wait_for_verification_code = lambda key, **kwargs: calls.append({
    "key": key,
    "base_url": kwargs.get("base_url"),
    "code_url": kwargs.get("code_url"),
    "after_ts": kwargs.get("after_ts"),
}) or "654321"
bridge_runner._install_icloud_mailbox_adapter()

from core import roxy_registration

code = roxy_registration.wait_for_otp(email, after_ts=123.0)
print(json.dumps({"code": code, "calls": calls}, sort_keys=True))
""",
        APP_DATA_DIR=str(tmp_path),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "calls": [
            {
                "after_ts": 123.0,
                "base_url": "https://icloud.example.test/mail",
                "code_url": "https://icloud.example.test/mail/custom-verification-code",
                "key": "existing-icloud-key",
            }
        ],
        "code": "654321",
    }


def test_bridge_loads_local_codex_auth_source_before_importing_config(tmp_path):
    runtime = tmp_path / "legacy" / "turb-gpt-free-register"
    runtime.mkdir(parents=True)
    (runtime / ".env").write_text(
        'CODEX_AUTH_URL_SOURCE="local"\n',
        encoding="utf-8",
    )
    result = _run_legacy(
        """
import json
import bridge_runner
bridge_runner.configure_legacy_runtime({})
from core import codex_oauth
print(json.dumps({"auth_source": codex_oauth._codex_auth_url_source()}))
""",
        APP_DATA_DIR=str(tmp_path),
        CODEX_AUTH_URL_SOURCE="",
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {"auth_source": "local"}


def test_sms_http_session_uses_configured_proxy():
    result = _run_legacy(
        """
import json
from config import codex
codex.SMS_PROXY = "127.0.0.1:7897"
from core import sms_provider
session = sms_provider._http()
try:
    print(json.dumps(session.proxies, sort_keys=True))
finally:
    session.close()
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "http": "http://127.0.0.1:7897",
        "https": "http://127.0.0.1:7897",
    }


def test_phone_region_code_uses_e164_number_metadata():
    result = _run_legacy(
        """
import json
from core.roxy_codex_oauth import _phone_region_code
print(json.dumps({
    "tajikistan": _phone_region_code("+992926109948"),
    "thailand": _phone_region_code("+66812345678"),
    "united_states": _phone_region_code("+14155552671"),
}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "tajikistan": "TJ",
        "thailand": "TH",
        "united_states": "US",
    }


def test_smsbower_cancel_does_not_wait_for_grizzly_limit():
    result = _run_legacy(
        """
import json
import time
from core import sms_provider

calls = []
sms_provider._cfg.SMS_PROVIDER = "smsbower"
sms_provider._ACQUIRED_AT["activation-1"] = time.time()
sms_provider.time.sleep = lambda seconds: calls.append(["sleep", seconds])
sms_provider.set_status = lambda activation_id, status, http=None: calls.append(
    ["set_status", activation_id, status]
)

class Http:
    def close(self):
        calls.append(["close"])

sms_provider._do_cancel_sync("activation-1", Http)
print(json.dumps(calls))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == [
        ["set_status", "activation-1", 8],
        ["close"],
    ]


def test_whatsapp_failure_requires_checked_channel_radio():
    result = _run_legacy(
        """
import json
from core import roxy_codex_oauth
roxy_codex_oauth._is_phone_code_state = lambda _state: False
body_only = roxy_codex_oauth._classify_phone_page_failure({
    "bodyText": "SMS is the default. WhatsApp may also be available.",
    "radios": [],
})
checked = roxy_codex_oauth._classify_phone_page_failure({
    "bodyText": "Choose a channel",
    "radios": [{"value": "whatsapp", "checked": True}],
})
print(json.dumps({"body_only": body_only, "checked": checked}))
"""
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "body_only": "",
        "checked": "whatsapp_channel",
    }


def test_outlook_transport_failure_is_not_reported_as_otp_timeout():
    result = _run_legacy(
        """
from core import outlook_client
account = outlook_client.OutlookAccount("mail@example.com", "pw", "client", "refresh")
outlook_client._CONTEXT_CACHE[account.email] = account
def fail(*_args, **_kwargs):
    raise outlook_client.OutlookTransportError("network blocked")
outlook_client._fetch_via = fail
try:
    outlook_client.fetch_latest_otp(account.email, max_wait=30, poll_interval=1)
except Exception as exc:
    print(type(exc).__name__ + ":" + str(exc))
"""
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("OutlookTransportError:")
    assert "network blocked" in result.stdout
    assert "OTP" not in result.stdout


def test_proxy_cursor_is_process_safe(tmp_path):
    state_path = tmp_path / "proxy-state.json"
    script = """
import os
from pathlib import Path
from config import proxy
proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
proxy.PROXY_POOL = ["http://proxy-one.example:8080", "http://proxy-two.example:8080"]
print(proxy.pick_proxy())
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=LEGACY_ROOT,
            env=_legacy_env(PROXY_STATE_PATH=str(state_path)),
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(12)
    ]
    results = [process.communicate(timeout=30) for process in processes]

    for process, (stdout, stderr) in zip(processes, results):
        assert process.returncode == 0, stderr
        assert stdout.strip().startswith("http://proxy-")

    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cursor"] == len(processes)
    assert not list(tmp_path.glob("*.tmp"))


def test_proxy_cursor_retry_continues_after_concurrent_initial_claims(tmp_path):
    state_path = tmp_path / "proxy-state.json"
    pool = [f"http://proxy-{index}.example:8080" for index in range(1, 9)]
    script = f"""
import os
from pathlib import Path
from config import proxy
proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
proxy.PROXY_POOL = {pool!r}
print(proxy.pick_proxy())
"""
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=LEGACY_ROOT,
            env=_legacy_env(PROXY_STATE_PATH=str(state_path)),
            text=True,
            encoding="utf-8",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for _ in range(6)
    ]
    results = [process.communicate(timeout=30) for process in processes]

    initial_claims = []
    for process, (stdout, stderr) in zip(processes, results):
        assert process.returncode == 0, stderr
        initial_claims.append(stdout.strip())

    assert set(initial_claims) == set(pool[:6])
    retry = subprocess.run(
        [sys.executable, "-c", script],
        cwd=LEGACY_ROOT,
        env=_legacy_env(PROXY_STATE_PATH=str(state_path)),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert retry.returncode == 0, retry.stderr
    assert retry.stdout.strip() == pool[6]

    last_in_cycle = subprocess.run(
        [sys.executable, "-c", script],
        cwd=LEGACY_ROOT,
        env=_legacy_env(PROXY_STATE_PATH=str(state_path)),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert last_in_cycle.returncode == 0, last_in_cycle.stderr
    assert last_in_cycle.stdout.strip() == pool[7]

    next_cycle = subprocess.run(
        [sys.executable, "-c", script],
        cwd=LEGACY_ROOT,
        env=_legacy_env(PROXY_STATE_PATH=str(state_path)),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert next_cycle.returncode == 0, next_cycle.stderr
    assert next_cycle.stdout.strip() == pool[0]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["cursor"] == 9


def test_proxy_cursors_are_isolated_between_alternating_pools(tmp_path):
    result = _run_legacy(
        """
import json
import os
from pathlib import Path
from config import proxy

proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
pool_a = [
    "http://register-one.example:8080",
    "http://register-two.example:8080",
    "http://register-three.example:8080",
]
pool_b = [
    "http://oauth-one.example:8080",
    "http://oauth-two.example:8080",
]
claims = []
for pool in (pool_a, pool_a, pool_b, pool_a, pool_b, pool_a):
    proxy.PROXY_POOL = pool
    claims.append(proxy.pick_proxy())
state = json.loads(proxy._PROXY_STATE_FILE.read_text(encoding="utf-8"))
print(json.dumps({
    "claims": claims,
    "version": state.get("version"),
    "pool_count": len(state.get("pools") or {}),
    "cursor_a": state["pools"][proxy._pool_fingerprint(pool_a)]["cursor"],
    "cursor_b": state["pools"][proxy._pool_fingerprint(pool_b)]["cursor"],
}))
""",
        PROXY_STATE_PATH=str(tmp_path / "proxy-state.json"),
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload == {
        "claims": [
            "http://register-one.example:8080",
            "http://register-two.example:8080",
            "http://oauth-one.example:8080",
            "http://register-three.example:8080",
            "http://oauth-two.example:8080",
            "http://register-one.example:8080",
        ],
        "version": 3,
        "pool_count": 2,
        "cursor_a": 4,
        "cursor_b": 2,
    }


def test_scheme_less_proxy_uses_configured_default_scheme():
    result = _run_legacy(
        """
from config import proxy

print(proxy.normalize_proxy_url("user:pass@proxy.example:1080"))
""",
        PROXY_POOL_DEFAULT_SCHEME="socks5h",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "socks5h://user:pass@proxy.example:1080"


def test_runtime_resets_scheme_less_registration_pool_to_http():
    result = _run_legacy(
        """
from types import SimpleNamespace
import bridge_runner
from config import proxy

proxy.PROXY_POOL_DEFAULT_SCHEME = "socks5h"
bridge_runner.configure_legacy_runtime({
    "registration_proxy_pool": "user:pass@proxy.example:10000",
})
print(proxy.PROXY_POOL_DEFAULT_SCHEME)
print(proxy.PROXY)
""",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == [
        "http",
        "http://user:pass@proxy.example:10000",
    ]


def test_proxy_state_migrates_legacy_cursor_without_rewinding(tmp_path):
    result = _run_legacy(
        """
import json
import os
from pathlib import Path
from config import proxy

proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
pool_a = [
    "http://register-one.example:8080",
    "http://register-two.example:8080",
    "http://register-three.example:8080",
]
pool_b = ["http://oauth-one.example:8080"]
fingerprint_a = proxy._pool_fingerprint(pool_a)
proxy._PROXY_STATE_FILE.write_text(json.dumps({
    "cursor": 2,
    "pool_fingerprint": fingerprint_a,
    "cooldowns": {},
}), encoding="utf-8")

proxy.PROXY_POOL = pool_a
claim_a_before = proxy.pick_proxy()
proxy.PROXY_POOL = pool_b
claim_b = proxy.pick_proxy()
proxy.PROXY_POOL = pool_a
claim_a_after = proxy.pick_proxy()
state = json.loads(proxy._PROXY_STATE_FILE.read_text(encoding="utf-8"))
print(json.dumps({
    "claims": [claim_a_before, claim_b, claim_a_after],
    "version": state.get("version"),
    "cursor_a": state["pools"][fingerprint_a]["cursor"],
    "cursor_b": state["pools"][proxy._pool_fingerprint(pool_b)]["cursor"],
}))
""",
        PROXY_STATE_PATH=str(tmp_path / "proxy-state.json"),
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.strip()) == {
        "claims": [
            "http://register-three.example:8080",
            "http://oauth-one.example:8080",
            "http://register-one.example:8080",
        ],
        "version": 3,
        "cursor_a": 4,
        "cursor_b": 1,
    }


def test_roxy_proxy_selection_skips_excluded_and_cooled_nodes(tmp_path):
    result = _run_legacy(
        """
import json
import os
from pathlib import Path
from config import proxy

proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
proxy.PROXY_POOL = [
    "http://proxy-one.example:8080",
    "http://proxy-two.example:8080",
    "http://proxy-three.example:8080",
]
proxy.cooldown_proxy(proxy.PROXY_POOL[0], seconds=900)
selected = proxy.pick_proxy(exclude={proxy.PROXY_POOL[1]})
print(json.dumps({
    "selected": selected,
    "state": json.loads(proxy._PROXY_STATE_FILE.read_text(encoding="utf-8")),
}))
""",
        PROXY_STATE_PATH=str(tmp_path / "proxy-state.json"),
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["selected"] == "http://proxy-three.example:8080"
    assert len(payload["state"]["cooldowns"]) == 1
    assert "proxy-one" not in json.dumps(payload["state"])


def test_registration_proxy_claims_are_unique_within_run_scope(tmp_path):
    result = _run_legacy(
        """
import json
import os
from pathlib import Path
from config import proxy

proxy._PROXY_STATE_FILE = Path(os.environ["PROXY_STATE_PATH"])
proxy.PROXY_POOL = [
    "http://proxy-one.example:8080",
    "http://proxy-two.example:8080",
    "http://proxy-three.example:8080",
]
first = proxy.pick_proxy(allocation_scope="run-1", allocation_owner="account-1")
second = proxy.pick_proxy(allocation_scope="run-1", allocation_owner="account-2")
third = proxy.pick_proxy(
    exclude={first},
    allocation_scope="run-1",
    allocation_owner="account-1",
)
exhausted = proxy.pick_proxy(allocation_scope="run-1", allocation_owner="account-3")
next_run = proxy.pick_proxy(allocation_scope="run-2", allocation_owner="account-4")
state = json.loads(proxy._PROXY_STATE_FILE.read_text(encoding="utf-8"))
fingerprint = proxy._pool_fingerprint(proxy._normalized_pool())
print(json.dumps({
    "claims": [first, second, third, exhausted, next_run],
    "owners": state["pools"][fingerprint]["claim_scopes"]["run-1"]["owners"],
}))
""",
        PROXY_STATE_PATH=str(tmp_path / "proxy-state.json"),
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip())
    assert payload["claims"] == [
        "http://proxy-one.example:8080",
        "http://proxy-two.example:8080",
        "http://proxy-three.example:8080",
        "",
        "http://proxy-one.example:8080",
    ]
    assert set(payload["owners"].values()) == {"account-1", "account-2"}
