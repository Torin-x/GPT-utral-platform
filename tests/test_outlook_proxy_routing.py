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
