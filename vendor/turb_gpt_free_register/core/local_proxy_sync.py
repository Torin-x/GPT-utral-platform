# -*- coding: utf-8 -*-
"""Discover an active local mixed proxy and apply it to every workflow."""
from __future__ import annotations

import ipaddress
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests


_MIXED_PORT_RE = re.compile(r"^\s*mixed-port\s*:\s*['\"]?(\d+)", re.IGNORECASE)
_CONFIG_PROXY_KEYS = (
    "HEADLESS_BROWSER_PROXY_CHAIN_CLASH_URL",
    "CLOAK_PROXY_CHAIN_CLASH_URL",
    "ROXY_PROXY_CHAIN_CLASH_URL",
)
_SYNC_ENV_UPDATES = {
    "HEADLESS_BROWSER_PROXY_CHAIN_ENABLED": "True",
    "CLOAK_PROXY_CHAIN_ENABLED": "True",
    "ROXY_PROXY_CHAIN_ENABLED": "True",
}


def _read_mixed_port(path: Path) -> int | None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        match = _MIXED_PORT_RE.match(line)
        if not match:
            continue
        port = int(match.group(1))
        if 1 <= port <= 65535:
            return port
    return None


def _config_candidates() -> list[tuple[str, Path]]:
    candidates = [
        (
            "LLG Network",
            Path(tempfile.gettempdir()) / ".llg_network" / "config.yaml",
        ),
    ]
    appdata = Path(os.environ.get("APPDATA") or "")
    if str(appdata):
        verge_root = appdata / "io.github.clash-verge-rev.clash-verge-rev"
        candidates.extend([
            ("Clash Verge", verge_root / "clash-verge.yaml"),
            ("Clash Verge", verge_root / "config.yaml"),
        ])
    return candidates


def _candidate_specs() -> list[dict[str, str]]:
    from config.env_loader import env_str

    candidates: list[dict[str, str]] = []
    for source, path in _config_candidates():
        port = _read_mixed_port(path)
        if port:
            candidates.append({
                "source": source,
                "url": f"http://127.0.0.1:{port}",
                "config_path": str(path),
            })
    for key in _CONFIG_PROXY_KEYS:
        value = env_str(key, "")
        if value:
            candidates.append({"source": f"当前配置 {key}", "url": value, "config_path": ""})
    for port in (7897, 7890):
        candidates.append({
            "source": "常用端口",
            "url": f"http://127.0.0.1:{port}",
            "config_path": "",
        })

    unique = []
    seen = set()
    for candidate in candidates:
        url = str(candidate.get("url") or "").strip()
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            continue
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "localhost"} or not port:
            continue
        normalized = f"http://127.0.0.1:{port}"
        if normalized in seen:
            continue
        seen.add(normalized)
        unique.append({**candidate, "url": normalized})
    return unique


def _probe_local_proxy(proxy_url: str, timeout: float = 5.0) -> dict[str, object]:
    started = time.perf_counter()
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.get(
            "https://api.ipify.org",
            proxies={"http": proxy_url, "https": proxy_url},
            headers={"User-Agent": "local-proxy-sync/1.0"},
            timeout=(min(2.0, timeout), timeout),
        )
        response.raise_for_status()
        exit_ip = response.text.strip()
        ipaddress.ip_address(exit_ip)
    finally:
        session.close()
    return {
        "exit_ip": exit_ip,
        "latency_ms": round((time.perf_counter() - started) * 1000),
    }


def discover_local_proxy() -> dict[str, object]:
    attempts = []
    for candidate in _candidate_specs():
        try:
            probe = _probe_local_proxy(candidate["url"])
            return {**candidate, **probe, "attempts": attempts}
        except Exception as exc:
            attempts.append({
                "source": candidate["source"],
                "url": candidate["url"],
                "error": f"{type(exc).__name__}: {exc}",
            })
    summary = "；".join(f"{item['url']}: {item['error']}" for item in attempts)
    raise RuntimeError(f"未发现可用的本地 HTTP/mixed 代理。{summary}")


def configured_local_proxy() -> str:
    """Return the local proxy written by the one-click synchronization flow."""
    from core import pix_store

    config = pix_store.runtime_config()
    return str(config.get("local_proxy") or config.get("upi_local_proxy") or "").strip()


def sync_all_proxy_settings() -> dict[str, object]:
    from config.env_loader import write_env_values
    from core import pix_store
    import config as config_package

    detected = discover_local_proxy()
    proxy_url = str(detected["url"])
    env_updates = {
        **_SYNC_ENV_UPDATES,
        **{key: proxy_url for key in _CONFIG_PROXY_KEYS},
    }
    written = write_env_values(env_updates)
    pix_config = pix_store.save_config(
        local_proxy=proxy_url,
        upi_local_proxy=proxy_url,
    )
    reloaded = config_package.reload_all()
    return {
        "proxy": detected,
        "env_updated": written,
        "pix_updated": {
            "local_proxy": pix_config.get("local_proxy"),
            "upi_local_proxy": pix_config.get("upi_local_proxy"),
        },
        "reloaded": reloaded,
        "targets": [
            "Headless 注册",
            "CloakBrowser",
            "RoxyBrowser",
            "PIX 本地提链",
            "UPI 提链",
            "订阅验证",
        ],
    }
