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
