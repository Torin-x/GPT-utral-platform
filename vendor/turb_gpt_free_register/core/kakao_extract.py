"""
Kakao Pay / Nicepay 跳转链接提取。

本文件独立维护，不依赖主 iDEAL 或 BLIK 脚本：
  默认使用两个独立代理池：
  -> proxy_kr.txt：Checkout / Bootstrap Stripe init，以及 Stripe refresh / taxes / Kakao / approve / redirect
  -> proxy_vn.txt：checkout/update

也保留 proxy_seeds.txt 单 sticky Seed 派生多地区的兼容模式。

同一次任务中失败 Seed 不会再次尝试；跨任务状态保存在本目录的
proxy_state.json。成功会清零失败计数；明确代理错误会移除该 Seed。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event, RLock
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import requests

try:
    from curl_cffi.requests import Session as CurlCffiSession
except ImportError:
    CurlCffiSession = None


SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR = SCRIPT_DIR / "data"

TIMEOUT = max(5, min(120, int(os.environ.get("KAKAO_PAY_TIMEOUT", "30") or "30")))
POLL_TIMEOUT = max(15, min(300, int(os.environ.get("KAKAO_POLL_TIMEOUT", "45") or "45")))
APPROVE_LINK_WAIT_SECONDS = 10.0
APPROVE_RETRY_MAX = max(1, min(10, int(os.environ.get("KAKAO_APPROVE_RETRY_MAX", "1") or "1")))
STRIPE_VERSION = "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"
STRIPE_RUNTIME = "c00af4ce81"
STRIPE_PAYMENT_UA = f"stripe.js/{STRIPE_RUNTIME}; stripe-js-v3/{STRIPE_RUNTIME}; checkout"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"
)


def chatgpt_browser_headers(
    token: str,
    *,
    target_path: str = "",
    device_id: str = "",
) -> dict[str, str]:
    """Build the browser context used by the UPI ChatGPT API requests."""
    did = str(device_id or uuid.uuid4())
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "Oai-Language": "en-US",
        "User-Agent": USER_AGENT,
        "sec-ch-ua": '"Google Chrome";v="147", "Not.A/Brand";v="8", "Chromium";v="147"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "oai-device-id": did,
        "Cookie": f"oai-did={did}",
    }
    if target_path:
        headers["X-OpenAI-Target-Path"] = target_path
        headers["X-OpenAI-Target-Route"] = target_path
    return headers


def configured_country(name: str, default: str) -> str:
    value = str(os.environ.get(name, default) or default).strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", value):
        raise RuntimeError(f"{name} 必须是两位国家代码")
    return value


CHECKOUT_COUNTRY = configured_country("KAKAO_BOOTSTRAP_COUNTRY", "KR")
PROMOTION_COUNTRY = configured_country("KAKAO_PROMOTION_COUNTRY", "VN")
PROVIDER_COUNTRY = configured_country("KAKAO_PROVIDER_COUNTRY", "KR")
IP_CHECK_SOURCES = (
    ("ipinfo", "https://ipinfo.io/json"),
    ("ipapi", "https://ipapi.co/json/"),
    ("ipwho", "https://ipwho.is/"),
    ("myip", "https://api.myip.com/"),
)
_PROXY_COUNTRY_SELECTOR_RE = re.compile(
    r"(?i)(?P<name>country|region)(?P<separator>[-_=])(?P<value>[a-z]{2}(?:,[a-z]{2})*)"
)
_state_lock = RLock()
_file_lock = RLock()
_console_lock = RLock()
_proxy_redaction_lock = RLock()
_proxy_state: dict[str, Any] | None = None
_proxy_redaction_values: set[str] = set()
_log_context = threading.local()

KOREAN_FAMILY_NAMES = (
    "김", "이", "박", "최", "정", "강", "조", "윤", "장", "임", "한", "오", "서", "신", "권", "황",
)
KOREAN_GIVEN_NAMES = (
    "민준", "서준", "도윤", "예준", "시우", "주원", "하준", "지호", "지후", "준서", "서연", "서윤",
    "지우", "서현", "하은", "하윤", "민서", "지유", "윤서", "채원",
)
SEOUL_ADDRESS_SEEDS = (
    {"district": "강남구", "road": "테헤란로", "postal": "06164", "base": 87, "span": 40},
    {"district": "강남구", "road": "봉은사로", "postal": "06097", "base": 524, "span": 32},
    {"district": "서초구", "road": "서초대로", "postal": "06611", "base": 396, "span": 36},
    {"district": "송파구", "road": "올림픽로", "postal": "05510", "base": 300, "span": 36},
    {"district": "마포구", "road": "월드컵북로", "postal": "03925", "base": 396, "span": 36},
)
EMAIL_DOMAINS = ("gmail.com", "naver.com", "daum.net", "kakao.com")


class TaskStopped(RuntimeError):
    pass


def redact_log_text(text: str) -> str:
    text = str(text or "")
    with _proxy_redaction_lock:
        values = sorted(_proxy_redaction_values, key=len, reverse=True)
    for value in values:
        if value:
            try:
                label = proxy_label(value)
            except (TypeError, ValueError):
                label = f"proxy#{hashlib.sha256(value.encode()).hexdigest()[:10]}"
            if label == "direct":
                label = f"proxy#{hashlib.sha256(value.encode()).hexdigest()[:10]}"
            text = text.replace(value, label)
    return text


def log(message: str, prefix: str = "") -> None:
    thread_tag = str(getattr(_log_context, "tag", "") or "")
    line = redact_log_text(f"{thread_tag}{prefix}{message}")
    with _console_lock:
        print(line, flush=True)
    try:
        with _file_lock:
            with (LOG_DIR / "kakao_extract.log").open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def save_final_result(final_url: str) -> None:
    with _file_lock:
        RESULT_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "ok": True,
            "time": int(time.time()),
            "provider_redirect_url": str(final_url or ""),
        }
        for path, content in (
            (RESULT_DIR / "latest_link.txt", str(final_url or "") + "\n"),
            (RESULT_DIR / "last_result.json", json.dumps(payload, ensure_ascii=False, indent=2) + "\n"),
        ):
            temp = path.with_name(f".{path.name}.tmp")
            temp.write_text(content, encoding="utf-8")
            os.replace(temp, path)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, minimum: int = 1, maximum: int = 1000) -> int:
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        value = default
    return min(maximum, max(minimum, value))


PREFLIGHT_TIMEOUT = env_int(
    "KAKAO_PROXY_PREFLIGHT_TIMEOUT", 12, minimum=3, maximum=TIMEOUT
)


def default_proxy_scheme() -> str:
    raw = os.environ.get("KAKAO_PROXY_DEFAULT_SCHEME", "http").strip().lower().removesuffix("://")
    return "socks5h" if raw in {"socks5", "socks5h"} else "http"


def normalize_proxy_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if "://" not in text:
        if text.count(":") == 3 and "@" not in text:
            host, port, username, password = text.split(":", 3)
            text = f"{default_proxy_scheme()}://{username}:{password}@{host}:{port}"
        else:
            text = f"{default_proxy_scheme()}://{text}"
    try:
        parsed = urlsplit(text)
        if not parsed.scheme or not parsed.hostname:
            return ""
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        username = quote(unquote(parsed.username or ""), safe="-._~")
        auth = username
        if parsed.password is not None:
            auth = f"{auth}:{quote(unquote(parsed.password), safe='-._~')}"
        netloc = f"{auth}@{host}" if auth else host
        return urlunsplit((parsed.scheme.lower(), netloc, parsed.path, parsed.query, parsed.fragment))
    except (TypeError, ValueError):
        return ""


def register_proxy_for_redaction(proxy: str) -> None:
    raw = str(proxy or "").strip()
    if not raw:
        return
    normalized = normalize_proxy_url(raw)
    values = {raw}
    if normalized:
        values.add(normalized)
        decoded = unquote(normalized)
        values.add(decoded)
        parsed = urlsplit(decoded)
        if parsed.netloc:
            values.add(parsed.netloc)
        if parsed.hostname:
            host = parsed.hostname
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            try:
                port = parsed.port
            except ValueError:
                port = None
            values.add(f"{host}:{port}" if port else host)
    with _proxy_redaction_lock:
        _proxy_redaction_values.update(values)


def proxy_short(proxy: str) -> str:
    normalized = normalize_proxy_url(proxy)
    if not normalized:
        return "direct"
    digest = hashlib.sha256(normalized.encode()).hexdigest()[:10]
    return f"proxy#{digest}"


def proxy_label(proxy: str) -> str:
    return proxy_short(proxy)


def local_proxy_is_listening(proxy: str, timeout: float = 0.35) -> bool:
    text = str(proxy or "").strip()
    if not text:
        return False
    parsed = urlsplit(text if "://" in text else "http://" + text)
    if parsed.scheme.lower() != "http" or not parsed.hostname:
        return False
    try:
        with socket.create_connection(
            (parsed.hostname, parsed.port or 80), timeout=max(0.05, timeout)
        ):
            return True
    except OSError:
        return False


def resolve_outer_proxy() -> str:
    configured = str(os.environ.get("KAKAO_OUTER_PROXY", "auto") or "auto").strip()
    if configured.lower() in {"off", "none", "direct"}:
        return ""
    candidates: list[str] = []
    if configured.lower() not in {"", "auto"}:
        candidates.append(configured)
    for env_name in (
        "PROXY10_OUTER_PROXY",
        "OPENAI_PAY_OUTER_PROXY",
        "HTTPS_PROXY",
        "HTTP_PROXY",
    ):
        value = str(os.environ.get(env_name, "") or "").strip()
        if value.lower() not in {"", "auto", "off", "none", "direct"}:
            candidates.append(value)
    candidates.extend(
        (
            "http://127.0.0.1:45120",
            "http://127.0.0.1:7897",
            "http://127.0.0.1:7890",
        )
    )
    checked: set[str] = set()
    for raw in candidates:
        candidate = raw if "://" in raw else "http://" + raw
        if candidate in checked:
            continue
        checked.add(candidate)
        if local_proxy_is_listening(candidate):
            return candidate
    if configured.lower() not in {"", "auto"}:
        raise RuntimeError(f"外层代理未监听: {configured}")
    return ""


def start_chained_proxy_bridge(proxy: str, outer_proxy: str) -> tuple[Any, str]:
    try:
        from .kakao_proxy_bridge import BridgeHandler, ThreadingTCPServer, UpstreamProxy
    except ImportError:
        from core.kakao_proxy_bridge import BridgeHandler, ThreadingTCPServer, UpstreamProxy

    upstream = UpstreamProxy.parse(proxy)

    class Handler(BridgeHandler):
        pass

    Handler.upstream = upstream
    Handler.outer_proxy = outer_proxy
    Handler.passthrough_client_auth = True
    # Keep the callback unbound: BridgeHandler reads it through an instance.
    Handler.bridge_log = staticmethod(lambda message: log(message, "[WARN] "))
    server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local_port = int(server.server_address[1])
    username = quote(upstream.username, safe="")
    password = quote(upstream.password, safe="")
    local_proxy = f"http://{username}:{password}@127.0.0.1:{local_port}"
    register_proxy_for_redaction(local_proxy)
    log(
        f"代理桥: 127.0.0.1:{urlsplit(outer_proxy).port or 80} -> "
        f"{upstream.host}:{upstream.port}"
    )
    return server, local_proxy


def close_proxy_bridge(server: Any | None) -> None:
    if server is None:
        return
    try:
        server.shutdown()
    finally:
        server.server_close()


def proxy_chain_key(proxy: str) -> str:
    normalized = unquote(normalize_proxy_url(proxy))
    without_country = _PROXY_COUNTRY_SELECTOR_RE.sub(
        lambda match: f"{match.group('name')}{match.group('separator')}*", normalized
    )
    return hashlib.sha256(without_country.encode()).hexdigest()[:16] if without_country else ""


def proxy_for_country(proxy: str, country: str) -> str:
    """Only change country/region while preserving the sticky session fields."""
    normalized = normalize_proxy_url(proxy)
    if not normalized:
        raise RuntimeError("代理为空，无法派生地区链路")
    parsed = urlsplit(normalized)
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    target_country = str(country or "").strip().lower()
    replacements = 0

    def replace_country(match: re.Match[str]) -> str:
        nonlocal replacements
        replacements += 1
        current = match.group("value")
        value = target_country.upper() if current.isupper() else target_country
        return f"{match.group('name')}{match.group('separator')}{value}"

    username = _PROXY_COUNTRY_SELECTOR_RE.sub(replace_country, username)
    password = _PROXY_COUNTRY_SELECTOR_RE.sub(replace_country, password)
    if not replacements:
        raise RuntimeError(f"代理未包含可改写的 country/region 选择器: {proxy_label(proxy)}")
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    auth = quote(username, safe="-._~")
    if parsed.password is not None:
        auth = f"{auth}:{quote(password, safe='-._~')}"
    derived = urlunsplit((parsed.scheme, f"{auth}@{host}", parsed.path, parsed.query, parsed.fragment))
    register_proxy_for_redaction(derived)
    return derived


def kakao_proxy_chain(proxy_seed: str) -> tuple[str, str, str]:
    checkout_proxy = proxy_for_country(proxy_seed, CHECKOUT_COUNTRY)
    promotion_proxy = proxy_for_country(proxy_seed, PROMOTION_COUNTRY)
    provider_proxy = proxy_for_country(proxy_seed, PROVIDER_COUNTRY)
    key = proxy_chain_key(proxy_seed)
    if not key or any(
        proxy_chain_key(proxy) != key
        for proxy in (checkout_proxy, promotion_proxy, provider_proxy)
    ):
        raise RuntimeError("代理地区改写改变了 sticky Seed，已拒绝混用代理链")
    return checkout_proxy, promotion_proxy, provider_proxy


def role_country(role: str) -> str:
    if role == "promotion":
        return PROMOTION_COUNTRY
    return CHECKOUT_COUNTRY if role == "checkout" else PROVIDER_COUNTRY


def role_label(role: str) -> str:
    if role == "promotion":
        return f"{PROMOTION_COUNTRY} promotion"
    return (
        f"{CHECKOUT_COUNTRY} checkout"
        if role == "checkout"
        else f"{PROVIDER_COUNTRY} provider/approve"
    )


def proxy_seed_file() -> Path:
    raw = os.environ.get("KAKAO_PROXY_SEED_FILE", "").strip()
    return Path(raw).expanduser() if raw else SCRIPT_DIR / "proxy_seeds.txt"


def country_proxy_file(country: str) -> Path:
    normalized = str(country or "").strip().upper()
    env_name = f"KAKAO_{normalized}_PROXY_FILE"
    raw = os.environ.get(env_name, "").strip()
    return Path(raw).expanduser() if raw else SCRIPT_DIR / f"proxy_{normalized.lower()}.txt"


def proxy_state_file() -> Path:
    raw = os.environ.get("KAKAO_PROXY_STATE_FILE", "").strip()
    return Path(raw).expanduser() if raw else SCRIPT_DIR / "proxy_state.json"


def load_proxy_state() -> dict[str, Any]:
    global _proxy_state
    with _state_lock:
        if _proxy_state is not None:
            return _proxy_state
        path = proxy_state_file()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        _proxy_state = payload if isinstance(payload, dict) else {}
        _proxy_state.setdefault("seed", {})
        _proxy_state.setdefault("role", {})
        return _proxy_state


def save_proxy_state() -> None:
    with _state_lock:
        state = load_proxy_state()
        path = proxy_state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp, path)


def seed_record(proxy_seed: str) -> dict[str, Any]:
    key = proxy_chain_key(proxy_seed)
    if not key:
        return {}
    state = load_proxy_state()
    seeds = state.setdefault("seed", {})
    record = seeds.setdefault(key, {})
    if not isinstance(record, dict):
        seeds[key] = {}
        return seeds[key]
    return record


def role_seed_record(proxy_seed: str, role: str) -> dict[str, Any]:
    key = proxy_chain_key(proxy_seed)
    if not key:
        return {}
    normalized_role = "checkout" if role == "checkout" else "provider"
    state = load_proxy_state()
    roles = state.setdefault("role", {})
    records = roles.setdefault(normalized_role, {})
    record = records.setdefault(key, {})
    if not isinstance(record, dict):
        records[key] = {}
        return records[key]
    return record


def record_in_cooldown(record: dict[str, Any], now: int) -> bool:
    fail = int(record.get("fail") or 0)
    last_fail = int(record.get("last_fail") or 0)
    cooldown = env_int("KAKAO_PROXY_FAIL_COOLDOWN", 180, minimum=0, maximum=86_400)
    return fail > 0 and (cooldown == 0 or not last_fail or now - last_fail <= cooldown)


def role_seed_usable(proxy_seed: str, role: str, now: int) -> bool:
    seed = seed_record(proxy_seed)
    role_record = role_seed_record(proxy_seed, role)
    return not (
        seed.get("removed")
        or role_record.get("removed")
        or record_in_cooldown(seed, now)
        or record_in_cooldown(role_record, now)
    )


def remove_seed(proxy_seed: str, reason: str) -> bool:
    if not env_bool("KAKAO_PROXY_REMOVE_FAILED", True):
        return False
    path = proxy_seed_file()
    key = proxy_chain_key(proxy_seed)
    if not key or not path.is_file():
        return False
    with _file_lock:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines(keepends=True)
        removed = [line for line in lines if proxy_chain_key(line) == key]
        if not removed:
            return False
        kept = [line for line in lines if proxy_chain_key(line) != key]
        temp = path.with_name(f".{path.name}.tmp")
        temp.write_text("".join(kept), encoding="utf-8")
        os.replace(temp, path)
        audit = SCRIPT_DIR / "removed_proxies.jsonl"
        with audit.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(
                    {
                        "time": int(time.time()),
                        "proxy": proxy_label(proxy_seed),
                        "reason": redact_log_text(str(reason or ""))[:300],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    return True


def is_direct_proxy_error(reason: str) -> bool:
    text = str(reason or "").lower()
    return any(
        marker in text
        for marker in (
            "proxy authentication",
            "proxy auth",
            "invalid proxy",
            "malformed proxy",
            "unsupported proxy",
            "could not resolve proxy",
            "http 407",
            "status 407",
        )
    )


def is_proxy_health_error(reason: str) -> bool:
    text = str(reason or "").lower()
    return any(
        marker in text
        for marker in (
            "timed out",
            "timeout",
            "connection reset",
            "connection refused",
            "connection aborted",
            "proxy connect",
            "proxy tunnel",
            "proxy handshake",
            "ssl",
            "tls",
            "curl: (",
            "http 502",
            "http 503",
            "http 504",
        )
    )


def is_account_error(reason: str) -> bool:
    text = str(reason or "").lower()
    return any(
        marker in text
        for marker in (
            "invalid access token",
            "token_invalidated",
            "authentication token has been invalidated",
            "chatgpt /me failed 401",
            "checkout failed 401",
            "checkout/update failed 401",
            "checkout/taxes failed 401",
            "approve failed 401",
            "token expired",
            "already paid",
            "already subscribed",
            "already has plus",
            "active subscription",
            "no trial",
            "not trial",
        )
    )


def is_checkout_shape_error(reason: str) -> bool:
    return "checkout_not_kakao_trial" in str(reason or "").lower()


def record_seed_success(proxy_seed: str) -> None:
    if not proxy_chain_key(proxy_seed):
        return
    record = seed_record(proxy_seed)
    record["success"] = int(record.get("success") or 0) + 1
    record["fail"] = 0
    record["last_success"] = int(time.time())
    record["last_reason"] = "success"
    save_proxy_state()


def record_seed_failure(proxy_seed: str, reason: str) -> str:
    """Persist a failure without treating account or checkout-shape errors as proxy faults."""
    if not proxy_chain_key(proxy_seed) or is_account_error(reason) or is_checkout_shape_error(reason):
        return "kept"
    record = seed_record(proxy_seed)
    record["fail"] = int(record.get("fail") or 0) + 1
    record["last_fail"] = int(time.time())
    record["last_reason"] = redact_log_text(str(reason or "failed"))[:240]
    if is_direct_proxy_error(reason) or "出口国家" in reason:
        record["removed"] = True
        save_proxy_state()
        return "removed" if remove_seed(proxy_seed, reason) else "kept"
    remove_after = env_int("KAKAO_PROXY_REMOVE_AFTER_FAILS", 3, minimum=1, maximum=100)
    if is_proxy_health_error(reason) and int(record.get("fail") or 0) >= remove_after:
        record["removed"] = True
        save_proxy_state()
        return "removed" if remove_seed(proxy_seed, reason) else "kept"
    save_proxy_state()
    return "cooling"


def remove_seed_when_all_roles_removed(proxy_seed: str, reason: str) -> bool:
    checkout = role_seed_record(proxy_seed, "checkout")
    provider = role_seed_record(proxy_seed, "provider")
    if not checkout.get("removed") or not provider.get("removed"):
        return False
    record = seed_record(proxy_seed)
    record["removed"] = True
    record["last_reason"] = redact_log_text(str(reason or "failed"))[:240]
    save_proxy_state()
    return remove_seed(proxy_seed, reason)


def record_role_success(proxy_seed: str, role: str) -> None:
    if not proxy_chain_key(proxy_seed):
        return
    record = role_seed_record(proxy_seed, role)
    record["success"] = int(record.get("success") or 0) + 1
    record["fail"] = 0
    record["last_success"] = int(time.time())
    record["last_reason"] = "success"
    save_proxy_state()


def record_role_failure(proxy_seed: str, role: str, reason: str) -> str:
    """Legacy role-state helper retained for existing persisted state compatibility."""
    is_provider_no_method = role == "provider" and no_kakao_method_error(reason)
    if not proxy_chain_key(proxy_seed) or is_account_error(reason) or (
        is_checkout_shape_error(reason) and not is_provider_no_method
    ):
        return "kept"
    record = role_seed_record(proxy_seed, role)
    record["fail"] = int(record.get("fail") or 0) + 1
    record["last_fail"] = int(time.time())
    record["last_reason"] = redact_log_text(str(reason or "failed"))[:240]
    should_remove = is_direct_proxy_error(reason) or "出口国家" in reason
    remove_after = env_int("KAKAO_PROXY_REMOVE_AFTER_FAILS", 3, minimum=1, maximum=100)
    if (is_proxy_health_error(reason) or is_provider_no_method) and int(record.get("fail") or 0) >= remove_after:
        should_remove = True
    if should_remove:
        record["removed"] = True
        save_proxy_state()
        remove_seed_when_all_roles_removed(proxy_seed, reason)
        return "removed"
    save_proxy_state()
    return "cooling"


def load_proxy_seeds() -> list[str]:
    path = proxy_seed_file()
    if not path.is_file():
        raise RuntimeError("代理 Seed 文件不存在")
    unique: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        register_proxy_for_redaction(line)
        proxy = normalize_proxy_url(line)
        key = proxy_chain_key(proxy)
        if proxy and key and key not in seen:
            seen.add(key)
            unique.append(proxy)
    if not unique:
        raise RuntimeError("代理 Seed 为空")

    now = int(time.time())
    usable: list[str] = []
    skipped = 0
    for proxy in unique:
        record = seed_record(proxy)
        if record.get("removed") or record_in_cooldown(record, now):
            skipped += 1
            continue
        usable.append(proxy)
    if not usable:
        raise RuntimeError("代理 Seed 已全部处于失败冷却或已移除")
    random.shuffle(usable)
    usable.sort(
        key=lambda proxy: (
            int(seed_record(proxy).get("success") or 0),
            int(seed_record(proxy).get("last_success") or 0),
        ),
        reverse=True,
    )
    log(f"加载代理 Seed {len(usable)} 条，冷却/移除跳过 {skipped} 条")
    log(
        "地区链路: 一份 Seed 派生 "
        f"{CHECKOUT_COUNTRY} checkout/Bootstrap -> {PROMOTION_COUNTRY} checkout/update -> "
        f"{PROVIDER_COUNTRY} Stripe/Kakao/approve"
    )
    return usable


def load_country_proxies(country: str) -> list[str]:
    normalized_country = str(country or "").strip().upper()
    path = country_proxy_file(normalized_country)
    if not path.is_file():
        raise RuntimeError(f"{normalized_country} 代理文件不存在: {path.name}")
    unique: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        register_proxy_for_redaction(line)
        proxy = normalize_proxy_url(line)
        key = proxy_chain_key(proxy)
        if proxy and key and key not in seen:
            seen.add(key)
            unique.append(proxy)
    if not unique:
        raise RuntimeError(f"{normalized_country} 代理文件为空: {path.name}")
    random.shuffle(unique)
    log(f"加载 {normalized_country} 独立代理 {len(unique)} 条")
    return unique


def extract_access_token(text: str) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    if value.startswith("{") or value.startswith("["):
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            for name in ("accessToken", "access_token", "token", "bearerToken"):
                candidate = str(payload.get(name) or "").strip()
                if candidate:
                    return candidate.removeprefix("Bearer ").strip()
    first = value.splitlines()[0].strip()
    return first.removeprefix("Bearer ").strip()


def load_token() -> str:
    for name in ("KAKAO_TOKEN", "PP_TOKEN", "IDEAL_TOKEN"):
        token = extract_access_token(os.environ.get(name, ""))
        if token:
            return token
    path = SCRIPT_DIR / "token.txt"
    if path.is_file():
        return extract_access_token(path.read_text(encoding="utf-8", errors="ignore"))
    return ""


def token_account(token: str) -> str:
    digest = hashlib.sha256(token.encode()).hexdigest()[:10]
    return f"token#{digest}"


def random_kakao_billing(token: str) -> dict[str, str]:
    seed = hashlib.sha256(f"{token}:{uuid.uuid4()}".encode()).digest()
    rng = random.Random(seed)
    address = rng.choice(SEOUL_ADDRESS_SEEDS)
    name = f"{rng.choice(KOREAN_FAMILY_NAMES)}{rng.choice(KOREAN_GIVEN_NAMES)}"
    local_name = hashlib.sha256(name.encode()).hexdigest()[:10]
    return {
        "name": name,
        "email": f"{local_name}@{rng.choice(EMAIL_DOMAINS)}",
        "line1": f"{address['road']} {address['base'] + rng.randrange(address['span'])}",
        "line2": "",
        "city": "서울특별시",
        "state": str(address["district"]),
        "postal_code": str(address["postal"]),
        "country": PROVIDER_COUNTRY,
    }


def new_session(proxy: str) -> Any:
    register_proxy_for_redaction(proxy)
    if CurlCffiSession is not None:
        session: Any = CurlCffiSession(impersonate="chrome136")
    else:
        session = requests.Session()
    if hasattr(session, "trust_env"):
        session.trust_env = False
    session.proxies = {"http": proxy, "https": proxy}
    return session


def extract_ip_country(source: str, payload: dict[str, Any]) -> tuple[str, str]:
    if source == "ipinfo":
        return str(payload.get("ip") or ""), str(payload.get("country") or "").upper()
    if source == "ipapi":
        return (
            str(payload.get("ip") or ""),
            str(payload.get("country_code") or payload.get("country") or "").upper(),
        )
    if source == "ipwho":
        if payload.get("success") is False:
            return str(payload.get("ip") or ""), ""
        return str(payload.get("ip") or ""), str(payload.get("country_code") or "").upper()
    if source == "myip":
        return str(payload.get("ip") or ""), str(payload.get("cc") or payload.get("country") or "").upper()
    return "", ""


def ip_info(proxy: str) -> dict[str, str]:
    session = new_session(proxy)
    failures: list[str] = []
    for source, url in IP_CHECK_SOURCES:
        try:
            response = session.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=PREFLIGHT_TIMEOUT,
            )
            if int(getattr(response, "status_code", 599)) >= 400:
                failures.append(f"{source} HTTP {getattr(response, 'status_code', 599)}")
                continue
            payload = response.json() or {}
            if not isinstance(payload, dict):
                failures.append(f"{source} invalid response")
                continue
            ip, country = extract_ip_country(source, payload)
            if country:
                return {"ip": ip, "country": country}
            failures.append(f"{source} no country")
        except Exception as exc:
            failures.append(f"{source} {str(exc)[:80]}")
    raise RuntimeError("出口 IP 查询失败：" + "；".join(failures[:4]))


def preflight_proxy(
    proxy: str,
    role: str,
    *,
    outer_proxy: str | None = None,
) -> tuple[bool, str]:
    expected = role_country(role)
    bridge_server = None
    try:
        runtime_proxy = proxy
        resolved_outer = resolve_outer_proxy() if outer_proxy is None else outer_proxy
        if resolved_outer:
            bridge_server, runtime_proxy = start_chained_proxy_bridge(proxy, resolved_outer)
        country = str(ip_info(runtime_proxy).get("country") or "").upper()
    except Exception as exc:
        return False, str(exc)[:180]
    finally:
        close_proxy_bridge(bridge_server)
    if country != expected:
        return False, f"出口国家 {country or 'UNKNOWN'}，要求 {expected}"
    return True, country


def preflight_fixed_pair(
    checkout_proxy: str,
    promotion_proxy: str,
    *,
    outer_proxy: str,
    stop_event: Event | None = None,
) -> None:
    """Check the KR and promotion exits together to remove serial preflight latency."""
    ensure_running(stop_event)
    jobs = (
        ("checkout", checkout_proxy),
        ("promotion", promotion_proxy),
    )
    results: dict[str, tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="kakao-preflight") as pool:
        futures = {
            pool.submit(preflight_proxy, proxy, role, outer_proxy=outer_proxy): role
            for role, proxy in jobs
        }
        for future in as_completed(futures):
            role = futures[future]
            try:
                results[role] = future.result()
            except Exception as exc:
                results[role] = (False, str(exc)[:180])
    ensure_running(stop_event)
    failures: list[str] = []
    for role, proxy in jobs:
        ok, detail = results.get(role, (False, "未返回检测结果"))
        if ok:
            log(f"{role_label(role)} {proxy_label(proxy)} 出口预检通过：{detail}")
        else:
            failures.append(f"{role_label(role)} {proxy_label(proxy)}: {detail[:180]}")
    if failures:
        raise RuntimeError("代理出口预检失败：" + "；".join(failures))


def preflight_checkout_access(
    token: str,
    proxy: str,
    *,
    outer_proxy: str,
    device_id: str = "",
) -> tuple[bool, str]:
    """Verify KR geo and ChatGPT edge access without creating a Checkout Session."""
    bridge_server = None
    try:
        runtime_proxy = proxy
        if outer_proxy:
            bridge_server, runtime_proxy = start_chained_proxy_bridge(proxy, outer_proxy)
        country = str(ip_info(runtime_proxy).get("country") or "").upper()
        if country != CHECKOUT_COUNTRY:
            return False, f"出口国家 {country or 'UNKNOWN'}，要求 {CHECKOUT_COUNTRY}"
        session = new_session(runtime_proxy)
        response = session.get(
            "https://chatgpt.com/backend-api/me",
            headers=chatgpt_browser_headers(
                token,
                target_path="/backend-api/me",
                device_id=device_id,
            ),
            timeout=min(TIMEOUT, max(5, PREFLIGHT_TIMEOUT)),
        )
        if response.status_code != 200:
            return False, f"ChatGPT /me failed {response.status_code}: {response_error(response, 240)}"
        return True, country
    except Exception as exc:
        return False, str(exc)[:240]
    finally:
        close_proxy_bridge(bridge_server)


def verify_candidate_pair(
    token: str,
    checkout_proxy: str,
    promotion_proxy: str,
    *,
    outer_proxy: str,
    device_id: str = "",
    stop_event: Event | None = None,
) -> tuple[bool, str]:
    """Verify one KR/VN pair concurrently; this never creates a Checkout Session."""
    ensure_running(stop_event)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="kakao-candidate") as pool:
        checkout_future = pool.submit(
            preflight_checkout_access,
            token,
            checkout_proxy,
            outer_proxy=outer_proxy,
            device_id=device_id,
        )
        promotion_future = pool.submit(
            preflight_proxy,
            promotion_proxy,
            "promotion",
            outer_proxy=outer_proxy,
        )
        checkout_ok, checkout_detail = checkout_future.result()
        promotion_ok, promotion_detail = promotion_future.result()
    ensure_running(stop_event)
    if checkout_ok and promotion_ok:
        return True, f"KR={checkout_detail}; {PROMOTION_COUNTRY}={promotion_detail}"
    details: list[str] = []
    if not checkout_ok:
        details.append(f"KR checkout: {checkout_detail}")
    if not promotion_ok:
        details.append(f"{PROMOTION_COUNTRY} promotion: {promotion_detail}")
    return False, "；".join(details)


def select_verified_fixed_proxy(
    proxies: list[str],
    attempted_keys: set[str],
    role: str,
) -> str | None:
    """Select an already country-specific proxy without rewriting its credentials."""
    while True:
        candidates = [proxy for proxy in proxies if proxy_chain_key(proxy) not in attempted_keys]
        if not candidates:
            return None
        proxy = candidates[0]
        attempted_keys.add(proxy_chain_key(proxy))
        ok, detail = preflight_proxy(proxy, role)
        if ok:
            log(f"{role_label(role)} {proxy_label(proxy)} 出口预检通过：{detail}")
            return proxy
        log(
            f"{role_label(role)} {proxy_label(proxy)} 出口预检失败，本任务跳过: {detail[:180]}",
            "[WARN] ",
        )


def select_verified_proxy(
    role: str,
    proxy_seeds: list[str],
    attempted_keys: set[str],
) -> tuple[str, str] | None:
    """Return one verified role proxy; this role never reuses a failed Seed in one task."""
    now = int(time.time())
    while True:
        candidates = [
            seed
            for seed in proxy_seeds
            if proxy_chain_key(seed) not in attempted_keys and role_seed_usable(seed, role, now)
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda seed: (
                int(role_seed_record(seed, role).get("success") or 0),
                int(role_seed_record(seed, role).get("last_success") or 0),
            ),
            reverse=True,
        )
        proxy_seed = candidates[0]
        key = proxy_chain_key(proxy_seed)
        attempted_keys.add(key)
        try:
            proxy = proxy_for_country(proxy_seed, role_country(role))
        except Exception as exc:
            reason = str(exc)
            state = record_seed_failure(proxy_seed, reason)
            log(
                f"{role_label(role)} {proxy_label(proxy_seed)} 无法派生，"
                f"{'已移除' if state == 'removed' else '进入冷却'}: {reason[:180]}",
                "[WARN] ",
            )
            continue
        ok, detail = preflight_proxy(proxy, role)
        if ok:
            log(f"{role_label(role)} {proxy_label(proxy)} 出口预检通过：{detail}")
            return proxy_seed, proxy
        state = record_role_failure(proxy_seed, role, detail)
        state_text = "已移除" if state == "removed" else ("进入冷却" if state == "cooling" else "保留")
        log(
            f"{role_label(role)} {proxy_label(proxy)} 出口预检失败，{state_text}: {detail[:180]}",
            "[WARN] ",
        )


def select_verified_seed(
    proxy_seeds: list[str],
    attempted_keys: set[str],
) -> tuple[str, str, str, str] | None:
    """Select one Seed for the configured checkout -> promotion -> provider chain."""
    while True:
        now = int(time.time())
        candidates = [
            seed
            for seed in proxy_seeds
            if proxy_chain_key(seed) not in attempted_keys
            and not seed_record(seed).get("removed")
            and not record_in_cooldown(seed_record(seed), now)
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda seed: (
                int(seed_record(seed).get("success") or 0),
                int(seed_record(seed).get("last_success") or 0),
            ),
            reverse=True,
        )
        proxy_seed = candidates[0]
        attempted_keys.add(proxy_chain_key(proxy_seed))
        try:
            checkout_proxy, promotion_proxy, provider_proxy = kakao_proxy_chain(proxy_seed)
        except Exception as exc:
            reason = str(exc)
            state = record_seed_failure(proxy_seed, reason)
            state_text = "已移除" if state == "removed" else ("进入冷却" if state == "cooling" else "保留")
            log(f"Kakao Seed {proxy_label(proxy_seed)} 无法派生，{state_text}: {reason[:180]}", "[WARN] ")
            continue

        checked: set[str] = set()
        preflight_error = ""
        for role, proxy in (
            ("checkout", checkout_proxy),
            ("promotion", promotion_proxy),
            ("provider", provider_proxy),
        ):
            if proxy in checked:
                continue
            checked.add(proxy)
            ok, detail = preflight_proxy(proxy, role)
            if ok:
                log(f"{role_label(role)} {proxy_label(proxy)} 出口预检通过：{detail}")
                continue
            preflight_error = f"{role_label(role)} 出口预检失败: {detail}"
            break
        if not preflight_error:
            return proxy_seed, checkout_proxy, promotion_proxy, provider_proxy

        state = record_seed_failure(proxy_seed, preflight_error)
        state_text = "已移除" if state == "removed" else ("进入冷却" if state == "cooling" else "保留")
        log(f"Kakao Seed {proxy_label(proxy_seed)} {state_text}: {preflight_error[:180]}", "[WARN] ")


def response_error(response: Any, limit: int = 800) -> str:
    try:
        return redact_log_text(str(response.text or ""))[:limit]
    except Exception:
        return ""


def response_diagnostic(response: Any, limit: int = 320) -> str:
    """Return a compact, redacted HTTP failure summary without sensitive headers."""
    headers = getattr(response, "headers", {}) or {}
    parts: list[str] = []
    for label, name in (
        ("content_type", "content-type"),
        ("server", "server"),
        ("cf_ray", "cf-ray"),
    ):
        try:
            value = str(headers.get(name) or "").strip()
            if not value and hasattr(headers, "items"):
                value = next(
                    (
                        str(candidate_value).strip()
                        for candidate_name, candidate_value in headers.items()
                        if str(candidate_name).lower() == name
                    ),
                    "",
                )
        except Exception:
            value = ""
        if value:
            parts.append(f"{label}={value[:120]}")
    body = " ".join(response_error(response, limit).split())
    if body:
        parts.append(f"body={body[:limit]}")
    return "; ".join(parts)[:limit]


def stripe_headers(publishable_key: str, referer: str) -> dict[str, str]:
    origin = "https://checkout.stripe.com" if "checkout.stripe.com" in referer else "https://pay.openai.com"
    return {
        "Authorization": f"Bearer {publishable_key}",
        "Origin": origin,
        "Referer": referer,
        "Accept": "application/json",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
        "Sec-Fetch-Site": "same-site" if origin == "https://checkout.stripe.com" else "cross-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": USER_AGENT,
    }


def elements_params(stripe_js_id: str, session_id: str = "") -> dict[str, str]:
    params = {
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[stripe_js_id]": stripe_js_id,
        "elements_session_client[locale]": "ko",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "auto",
        "elements_options_client[saved_payment_method][enable_redisplay]": "auto",
    }
    if session_id:
        params["elements_session_client[session_id]"] = session_id
    return params


def create_checkout(
    session: Any,
    token: str,
    *,
    device_id: str = "",
) -> tuple[str, str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "plan_name": "chatgptplusplan",
        "billing_details": {"country": CHECKOUT_COUNTRY, "currency": "KRW"},
        "cancel_url": "https://chatgpt.com/#pricing",
        "checkout_ui_mode": "custom",
    }
    promo_mode = os.environ.get("KAKAO_PROMO_MODE", "campaign").strip().lower()
    promo_id = os.environ.get("KAKAO_PROMO_ID", "plus-1-month-free").strip()
    if promo_mode != "off" and promo_id:
        payload["promo_campaign"] = {
            "promo_campaign_id": promo_id,
            "is_coupon_from_query_param": False,
        }
    target_path = "/backend-api/payments/checkout"
    response = session.post(
        f"https://chatgpt.com{target_path}",
        headers=checkout_api_headers(
            token,
            "https://chatgpt.com/",
            target_path,
            device_id=device_id,
        ),
        json=payload,
        timeout=TIMEOUT,
    )
    if response.status_code != 200:
        raise RuntimeError(f"checkout failed {response.status_code}: {response_error(response)}")
    checkout = response.json() or {}
    checkout_session = str(checkout.get("checkout_session_id") or "")
    publishable_key = str(checkout.get("publishable_key") or "")
    if not checkout_session or not publishable_key:
        raise RuntimeError(f"checkout missing cs/pk: {list(checkout.keys())}")
    return checkout_session, publishable_key, checkout


def checkout_processor_entity(checkout: dict[str, Any]) -> str:
    return str(checkout.get("processor_entity") or "openai_llc")


def checkout_page_url(checkout_id: str, checkout: dict[str, Any]) -> str:
    return f"https://chatgpt.com/checkout/{checkout_processor_entity(checkout)}/{checkout_id}"


def checkout_api_headers(
    token: str,
    referer: str,
    target_path: str,
    *,
    device_id: str = "",
) -> dict[str, str]:
    headers = chatgpt_browser_headers(
        token,
        target_path=target_path,
        device_id=device_id,
    )
    headers.update(
        {
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
            "Oai-Language": "ko-KR",
            "Referer": referer,
        }
    )
    return headers


def update_checkout_promotion(
    session: Any,
    token: str,
    checkout_id: str,
    checkout: dict[str, Any],
    *,
    device_id: str = "",
) -> None:
    promo_mode = os.environ.get("KAKAO_PROMO_MODE", "campaign").strip().lower()
    promo_id = os.environ.get("KAKAO_PROMO_ID", "plus-1-month-free").strip()
    body: dict[str, Any] = {
        "checkout_session_id": checkout_id,
        "processor_entity": checkout_processor_entity(checkout),
        "plan_name": "chatgptplusplan",
        "price_interval": "month",
        "seat_quantity": 1,
    }
    if promo_mode != "off" and promo_id:
        body["promo_campaign"] = {
            "promo_campaign_id": promo_id,
            "is_coupon_from_query_param": False,
        }
    target_path = "/backend-api/payments/checkout/update"
    response = session.post(
        f"https://chatgpt.com{target_path}",
        headers=checkout_api_headers(
            token,
            checkout_page_url(checkout_id, checkout),
            target_path,
            device_id=device_id,
        ),
        json=body,
        timeout=TIMEOUT,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"checkout/update failed {response.status_code}: {response_error(response)}")
    try:
        payload = response.json() or {}
    except (TypeError, ValueError):
        payload = {}
    if isinstance(payload, dict) and payload.get("success") is False:
        raise RuntimeError(f"checkout/update rejected: {str(payload)[:500]}")
    log(f"{PROMOTION_COUNTRY} checkout/update 成功: promo={promo_id if 'promo_campaign' in body else 'off'}")


def update_kakao_checkout_taxes(
    session: Any,
    token: str,
    checkout_id: str,
    checkout: dict[str, Any],
    billing: dict[str, str],
    *,
    device_id: str = "",
) -> None:
    target_path = "/backend-api/payments/checkout/taxes"
    body = {
        "checkout_session_id": checkout_id,
        "checkout_email": billing["email"],
        "billing_country": PROVIDER_COUNTRY,
        "billing_name": billing["name"],
        "currency": "KRW",
        "tax_id": None,
        "processor_entity": checkout_processor_entity(checkout),
        "billing_address": {
            "line1": billing["line1"],
            "city": billing["city"],
            "country": PROVIDER_COUNTRY,
            "postal_code": billing["postal_code"],
            "state": billing["state"],
        },
    }
    response = session.post(
        f"https://chatgpt.com{target_path}",
        headers=checkout_api_headers(
            token,
            checkout_page_url(checkout_id, checkout),
            target_path,
            device_id=device_id,
        ),
        json=body,
        timeout=TIMEOUT,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"checkout/taxes failed {response.status_code}: {response_error(response)}")
    log(f"{PROVIDER_COUNTRY} checkout/taxes 同步成功")


def expected_amount(payload: dict[str, Any]) -> str:
    options = payload.get("elements_options") if isinstance(payload.get("elements_options"), dict) else {}
    if options.get("amount") is not None:
        return str(int(options["amount"]))
    total_summary = payload.get("total_summary") if isinstance(payload.get("total_summary"), dict) else {}
    if total_summary.get("due") is not None:
        return str(int(total_summary["due"]))
    invoice = payload.get("invoice") if isinstance(payload.get("invoice"), dict) else {}
    for name in ("amount_due", "total"):
        if invoice.get(name) is not None:
            return str(int(invoice[name]))
    line_items = payload.get("line_items")
    if isinstance(line_items, list):
        amounts = [item.get("amount") for item in line_items if isinstance(item, dict) and item.get("amount") is not None]
        if amounts:
            return str(sum(int(value) for value in amounts))
    return "unknown"


def activate_stripe_checkout(session: Any, checkout_id: str) -> str:
    checkout_page = f"https://checkout.stripe.com/c/pay/{checkout_id}"
    for url in (f"https://pay.openai.com/c/pay/{checkout_id}", checkout_page):
        session.get(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,*/*",
                "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
                "Referer": "https://chatgpt.com/",
            },
            timeout=TIMEOUT,
        )
    return checkout_page


def stripe_init(
    session: Any,
    checkout_id: str,
    publishable_key: str,
    checkout_page: str,
) -> tuple[dict[str, Any], str]:
    stripe_js_id = str(uuid.uuid4())
    init_body = {
        "key": publishable_key,
        "eid": "NA",
        "browser_locale": "ko-KR",
        "browser_timezone": "Asia/Seoul",
        "redirect_type": "url",
        "_stripe_version": STRIPE_VERSION,
        **elements_params(stripe_js_id),
    }
    response = session.post(
        f"https://api.stripe.com/v1/payment_pages/{checkout_id}/init",
        data=init_body,
        headers=stripe_headers(publishable_key, checkout_page),
        timeout=TIMEOUT,
    )
    if response.status_code != 200:
        raise RuntimeError(f"stripe init failed {response.status_code}: {response_error(response)}")
    payload = response.json() or {}
    if not isinstance(payload, dict):
        raise RuntimeError("stripe init returned invalid payload")
    return payload, stripe_js_id


def inspect_kakao_init(payload: dict[str, Any], stage: str, *, require_zero: bool) -> str:
    amount = expected_amount(payload)
    currency = str(payload.get("currency") or "").lower()
    methods = [str(item).lower() for item in (payload.get("payment_method_types") or [])]
    log(f"{stage} Stripe init: amount={amount}; currency={currency}; methods={','.join(methods) or 'none'}")
    if "kakao_pay" not in methods or (require_zero and (amount != "0" or currency != "krw")):
        raise RuntimeError(
            f"checkout_not_kakao_trial: stage={stage} amount={amount} currency={currency} methods={methods}"
        )
    return amount


def stripe_update_kakao_tax_region(
    session: Any,
    checkout_id: str,
    publishable_key: str,
    checkout_page: str,
    stripe_js_id: str,
    elements_session_id: str,
    billing: dict[str, str],
) -> None:
    body = {
        "key": publishable_key,
        "_stripe_version": STRIPE_VERSION,
        **elements_params(stripe_js_id, elements_session_id),
        "tax_region[country]": billing["country"],
        "tax_region[postal_code]": billing["postal_code"],
        "tax_region[line1]": billing["line1"],
        "tax_region[city]": billing["city"],
        "tax_region[state]": billing["state"],
    }
    response = session.post(
        f"https://api.stripe.com/v1/payment_pages/{checkout_id}",
        data=body,
        headers=stripe_headers(publishable_key, checkout_page),
        timeout=TIMEOUT,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"tax_region failed {response.status_code}: {response_error(response)}")
    log(f"{PROVIDER_COUNTRY} Stripe tax_region 同步成功: {billing['city']} {billing['postal_code']}")


def extract_redirect(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    action = payload.get("next_action")
    if isinstance(action, dict) and action.get("type") == "redirect_to_url":
        redirect = action.get("redirect_to_url") or {}
        if isinstance(redirect, dict) and redirect.get("url"):
            return str(redirect["url"])
    for name in ("setup_intent", "payment_intent"):
        redirect = extract_redirect(payload.get(name))
        if redirect:
            return redirect
    return ""


def is_kakao_provider_url(url: str) -> bool:
    host = urlsplit(str(url or "")).netloc.lower()
    return "nicepay" in host or "kakao" in host


def follow_redirect_chain(
    session: Any,
    url: str,
    *,
    stop_event: Event | None = None,
    max_hops: int = 8,
) -> str:
    current = str(url or "")
    for _ in range(max(1, max_hops)):
        ensure_running(stop_event)
        if not current or is_kakao_provider_url(current):
            break
        response = session.get(current, allow_redirects=False, timeout=TIMEOUT)
        location = str(response.headers.get("Location") or "")
        if response.status_code not in {301, 302, 303, 307, 308} or not location:
            break
        current = urljoin(current, location)
    return current


def ensure_running(stop_event: Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise TaskStopped("任务已停止")


def approve_checkout_once(
    token: str,
    checkout_id: str,
    processor_entity: str,
    proxy: str,
    *,
    outer_proxy: str,
    stop_event: Event | None,
    label: str,
    device_id: str = "",
    session: Any | None = None,
    preflight: bool = False,
) -> dict[str, Any]:
    """Fire one approve request with a stable browser identity and optional shared session."""
    ensure_running(stop_event)
    bridge_server = None
    runtime_proxy = proxy
    try:
        if session is None and outer_proxy:
            bridge_server, runtime_proxy = start_chained_proxy_bridge(proxy, outer_proxy)
        request_session = session or new_session(runtime_proxy)
        referer = f"https://chatgpt.com/checkout/{processor_entity}/{checkout_id}"
        if preflight:
            me_response = request_session.get(
                "https://chatgpt.com/backend-api/me",
                headers=checkout_api_headers(
                    token,
                    "https://chatgpt.com/",
                    "/backend-api/me",
                    device_id=device_id,
                ),
                timeout=min(TIMEOUT, max(5, PREFLIGHT_TIMEOUT)),
            )
            if me_response.status_code != 200:
                return {
                    "label": label,
                    "state": f"preflight_http_{me_response.status_code}",
                    "status_code": int(me_response.status_code),
                    "error": response_diagnostic(me_response),
                }
        target_path = "/backend-api/payments/checkout/approve"
        response = request_session.post(
            f"https://chatgpt.com{target_path}",
            headers=checkout_api_headers(
                token,
                referer,
                target_path,
                device_id=device_id,
            ),
            json={"checkout_session_id": checkout_id, "processor_entity": processor_entity},
            timeout=TIMEOUT,
        )
        try:
            payload = response.json() or {}
        except (TypeError, ValueError):
            payload = {}
        state = str(payload.get("result") or "").strip().lower()
        if response.status_code == 200 and state == "approved":
            outcome = "approved"
        elif response.status_code == 200 and state:
            outcome = state
        else:
            outcome = f"http_{response.status_code}"
        return {
            "label": label,
            "state": outcome,
            "status_code": int(response.status_code),
            "error": "" if outcome == "approved" else response_diagnostic(response, 500),
        }
    except TaskStopped:
        raise
    except Exception as exc:
        return {
            "label": label,
            "state": "error",
            "status_code": 0,
            "error": redact_log_text(str(exc))[:500],
        }
    finally:
        close_proxy_bridge(bridge_server)


def kakao_link(
    token: str,
    checkout_proxy: str,
    promotion_proxy: str,
    provider_proxy: str,
    *,
    stop_event: Event | None = None,
    approve_proxies: list[str] | None = None,
    approve_outer_proxy: str = "",
    token_prechecked: bool = False,
    device_id: str = "",
) -> dict[str, Any]:
    """Run checkout, promotion update, and payment-provider stages through the supplied proxies."""
    ensure_running(stop_event)
    device_id = str(device_id or uuid.uuid4())
    checkout_session = new_session(checkout_proxy)
    promotion_session = new_session(promotion_proxy)
    provider_session = (
        checkout_session
        if normalize_proxy_url(provider_proxy) == normalize_proxy_url(checkout_proxy)
        else new_session(provider_proxy)
    )

    if token_prechecked:
        log("ChatGPT Token / KR 边缘预检已通过")
    else:
        log("校验 ChatGPT Token")
        me = checkout_session.get(
            "https://chatgpt.com/backend-api/me",
            headers=checkout_api_headers(
                token,
                "https://chatgpt.com/",
                "/backend-api/me",
                device_id=device_id,
            ),
            timeout=TIMEOUT,
        )
        if me.status_code != 200:
            raise RuntimeError(f"ChatGPT /me failed {me.status_code}: {response_error(me, 500)}")

    ensure_running(stop_event)
    log(f"{CHECKOUT_COUNTRY} 创建 KRW Kakao trial checkout")
    checkout_id, publishable_key, checkout = create_checkout(
        checkout_session,
        token,
        device_id=device_id,
    )
    checkout_page = activate_stripe_checkout(checkout_session, checkout_id)

    log(f"{CHECKOUT_COUNTRY} Bootstrap Stripe init")
    bootstrap_payload, _ = stripe_init(checkout_session, checkout_id, publishable_key, checkout_page)
    inspect_kakao_init(bootstrap_payload, f"{CHECKOUT_COUNTRY} Bootstrap", require_zero=False)

    ensure_running(stop_event)
    log(f"{PROMOTION_COUNTRY} checkout/update")
    update_checkout_promotion(
        promotion_session,
        token,
        checkout_id,
        checkout,
        device_id=device_id,
    )

    ensure_running(stop_event)
    log(f"{PROMOTION_COUNTRY} checkout/update 后通过 {PROVIDER_COUNTRY} 刷新 Stripe")
    init_payload, stripe_js_id = stripe_init(provider_session, checkout_id, publishable_key, checkout_page)
    amount = inspect_kakao_init(
        init_payload, f"{PROMOTION_COUNTRY} 更新后 {PROVIDER_COUNTRY}", require_zero=True
    )

    billing = random_kakao_billing(token)
    tax_elements_session_id = f"elements_session_{uuid.uuid4().hex[:11]}"
    ensure_running(stop_event)
    log(f"同步 {PROVIDER_COUNTRY} checkout/taxes 与 Stripe tax_region")
    update_kakao_checkout_taxes(
        provider_session,
        token,
        checkout_id,
        checkout,
        billing,
        device_id=device_id,
    )
    stripe_update_kakao_tax_region(
        provider_session,
        checkout_id,
        publishable_key,
        checkout_page,
        stripe_js_id,
        tax_elements_session_id,
        billing,
    )

    ensure_running(stop_event)
    log(f"{PROVIDER_COUNTRY} 税务同步后刷新 Stripe")
    init_payload, stripe_js_id = stripe_init(provider_session, checkout_id, publishable_key, checkout_page)
    amount = inspect_kakao_init(init_payload, f"{PROVIDER_COUNTRY} 税务同步", require_zero=True)
    elements_session_id = f"elements_session_{uuid.uuid4().hex[:11]}"

    ensure_running(stop_event)
    log(f"{PROVIDER_COUNTRY} Stripe pre_confirm Kakao")
    pre_confirm = provider_session.post(
        f"https://api.stripe.com/v1/payment_pages/{checkout_id}/pre_confirm",
        data={
            "eid": str(uuid.uuid4()),
            "payment_method_type": "kakao_pay",
            "key": publishable_key,
            "_stripe_version": STRIPE_VERSION,
        },
        headers=stripe_headers(publishable_key, checkout_page),
        timeout=TIMEOUT,
    )
    if pre_confirm.status_code != 200:
        raise RuntimeError(f"pre_confirm failed {pre_confirm.status_code}: {response_error(pre_confirm)}")

    ensure_running(stop_event)
    log(f"{PROVIDER_COUNTRY} 创建 Kakao payment_method")
    client_session_id = str(uuid.uuid4())
    guid = f"{uuid.uuid4()}{os.urandom(3).hex()}"
    muid = f"{uuid.uuid4()}{os.urandom(3).hex()}"
    sid = f"{uuid.uuid4()}{os.urandom(3).hex()}"
    payment_method_body = {
        "type": "kakao_pay",
        "billing_details[name]": billing["name"],
        "billing_details[email]": billing["email"],
        "billing_details[address][country]": PROVIDER_COUNTRY,
        "billing_details[address][line1]": billing["line1"],
        "billing_details[address][line2]": billing["line2"],
        "billing_details[address][city]": billing["city"],
        "billing_details[address][postal_code]": billing["postal_code"],
        "billing_details[address][state]": billing["state"],
        "guid": guid,
        "muid": muid,
        "sid": sid,
        "_stripe_version": STRIPE_VERSION,
        "key": publishable_key,
        "payment_user_agent": STRIPE_PAYMENT_UA,
        "client_attribution_metadata[client_session_id]": client_session_id,
        "client_attribution_metadata[checkout_session_id]": checkout_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_version]": "custom_checkout",
        "client_attribution_metadata[payment_method_selection_flow]": "merchant_specified",
    }
    config_id = str(init_payload.get("config_id") or "")
    if config_id:
        payment_method_body["client_attribution_metadata[checkout_config_id]"] = config_id
    payment_method_response = provider_session.post(
        "https://api.stripe.com/v1/payment_methods",
        data=payment_method_body,
        headers=stripe_headers(publishable_key, checkout_page),
        timeout=TIMEOUT,
    )
    if payment_method_response.status_code != 200:
        raise RuntimeError(
            f"payment method failed {payment_method_response.status_code}: {response_error(payment_method_response, 1000)}"
        )
    payment_method_id = str((payment_method_response.json() or {}).get("id") or "")
    if not payment_method_id.startswith("pm_"):
        raise RuntimeError(f"payment method no id: {response_error(payment_method_response, 500)}")

    ensure_running(stop_event)
    log(f"{PROVIDER_COUNTRY} Stripe confirm")
    processor_entity = str(checkout.get("processor_entity") or "openai_llc")
    success_url = (
        f"https://chatgpt.com/backend-api/payments/checkout/{processor_entity}/{checkout_id}/success?"
        f"billing_country={PROVIDER_COUNTRY}"
    )
    return_url = (
        f"https://checkout.stripe.com/c/pay/{checkout_id}?returned_from_redirect=true&ui_mode=custom&"
        f"return_url={quote(success_url, safe='')}"
    )
    confirm_body = {
        "eid": "NA",
        "payment_method": payment_method_id,
        "expected_amount": amount,
        "tax_id_collection[purchasing_as_business]": "false",
        "expected_payment_method_type": "kakao_pay",
        "return_url": return_url,
        "_stripe_version": STRIPE_VERSION,
        "guid": guid,
        "muid": muid,
        "sid": sid,
        "key": publishable_key,
        "version": STRIPE_RUNTIME,
        "init_checksum": str(init_payload.get("init_checksum") or ""),
        "client_attribution_metadata[client_session_id]": client_session_id,
        "client_attribution_metadata[checkout_session_id]": checkout_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_version]": "custom_checkout",
        "client_attribution_metadata[payment_method_selection_flow]": "merchant_specified",
        "link_brand": "link",
        **elements_params(stripe_js_id, elements_session_id),
    }
    if config_id:
        confirm_body["client_attribution_metadata[checkout_config_id]"] = config_id
    confirm_response = provider_session.post(
        f"https://api.stripe.com/v1/payment_pages/{checkout_id}/confirm",
        data=confirm_body,
        headers=stripe_headers(publishable_key, checkout_page),
        timeout=TIMEOUT,
    )
    if confirm_response.status_code != 200:
        raise RuntimeError(f"confirm failed {confirm_response.status_code}: {response_error(confirm_response, 1000)}")
    confirm_payload = confirm_response.json() or {}
    last_redirect = extract_redirect(confirm_payload)
    provider_redirect = ""
    redirect = ""
    if last_redirect:
        try:
            provider_redirect = follow_redirect_chain(
                provider_session,
                last_redirect,
                stop_event=stop_event,
            )
        except Exception:
            provider_redirect = last_redirect
        if is_kakao_provider_url(provider_redirect):
            redirect = last_redirect
    submission = (
        confirm_payload.get("submission_attempt")
        if isinstance(confirm_payload.get("submission_attempt"), dict)
        else {}
    )

    requires_approval = not redirect and (
        submission.get("state") == "requires_approval" or checkout.get("requires_manual_approval")
    )
    approve_threads: list[threading.Thread] = []
    approve_results: list[dict[str, Any]] = []
    approve_lock = threading.Lock()
    approve_done = Event()
    approve_finished = Event()
    redirect_found = Event()
    approve_mode = str(os.environ.get("KAKAO_APPROVE_MODE", "classic") or "classic").strip().lower()
    poll_params = {"key": publishable_key, **elements_params(stripe_js_id, elements_session_id)}

    if requires_approval and approve_mode != "rage":
        log(f"{PROVIDER_COUNTRY} OpenAI approve：先复用主 Checkout Session")
        primary_item = approve_checkout_once(
            token,
            checkout_id,
            processor_entity,
            provider_proxy,
            outer_proxy="",
            stop_event=stop_event,
            label="primary",
            device_id=device_id,
            session=provider_session,
        )
        approve_results.append(primary_item)
        primary_state = str(primary_item.get("state") or "unknown")
        primary_error = str(primary_item.get("error") or "")
        log(
            f"approve result={primary_state}"
            + (f" detail={primary_error[:260]}" if primary_error else "")
        )
        if primary_state == "approved":
            approve_done.set()
            approve_finished.set()
        elif primary_state == "blocked":
            approve_finished.set()
        else:
            approve_limit = min(
                len(approve_proxies or []),
                env_int("KAKAO_APPROVE_WORKERS", 6, minimum=1, maximum=12),
            )
            candidates: list[str] = []
            seen_candidates: set[str] = {normalize_proxy_url(provider_proxy)}
            for proxy in approve_proxies or []:
                key = normalize_proxy_url(proxy)
                if not key or key in seen_candidates:
                    continue
                seen_candidates.add(key)
                candidates.append(proxy)
                if len(candidates) >= approve_limit:
                    break
            if not candidates:
                approve_finished.set()
            else:
                remaining = [len(candidates)]
                parent_tag = str(getattr(_log_context, "tag", "") or "")
                log(
                    f"{PROVIDER_COUNTRY} 主 Session approve 未通过；"
                    f"启用已配置备用出口 workers={len(candidates)}，每条先校验 /me"
                )

                def approve_worker(index: int, candidate_proxy: str) -> None:
                    _log_context.tag = f"{parent_tag}[p{index}] "
                    try:
                        if approve_done.is_set() or redirect_found.is_set():
                            item = {"label": f"p{index}", "state": "skipped", "error": ""}
                        else:
                            try:
                                item = approve_checkout_once(
                                    token,
                                    checkout_id,
                                    processor_entity,
                                    candidate_proxy,
                                    outer_proxy=approve_outer_proxy,
                                    stop_event=stop_event,
                                    label=f"p{index}",
                                    device_id=device_id,
                                    preflight=True,
                                )
                            except TaskStopped:
                                item = {"label": f"p{index}", "state": "stopped", "error": ""}
                        state = str(item.get("state") or "unknown")
                        error = str(item.get("error") or "")
                        with approve_lock:
                            approve_results.append(item)
                        log(
                            f"approve result={state}"
                            + (f" detail={error[:260]}" if error else "")
                        )
                        if state == "approved":
                            approve_done.set()
                    finally:
                        with approve_lock:
                            remaining[0] -= 1
                            if remaining[0] <= 0:
                                approve_finished.set()
                        _log_context.tag = ""

                for index, candidate_proxy in enumerate(candidates, start=1):
                    thread = threading.Thread(
                        target=approve_worker,
                        args=(index, candidate_proxy),
                        daemon=True,
                        name=f"kakao-approve-{index}",
                    )
                    approve_threads.append(thread)
                    thread.start()
                    if index < len(candidates) and not approve_done.is_set():
                        time.sleep(0.05)

    elif requires_approval:
        approve_limit = env_int("KAKAO_APPROVE_WORKERS", 6, minimum=1, maximum=12)
        candidates: list[str] = []
        seen_candidates: set[str] = set()
        for proxy in approve_proxies or []:
            key = normalize_proxy_url(proxy)
            if not key or key in seen_candidates:
                continue
            seen_candidates.add(key)
            candidates.append(proxy)
            if len(candidates) >= approve_limit:
                break
        if not candidates:
            candidates = [provider_proxy]

        remaining = [len(candidates)]
        ready = [0]
        launch_approve = Event()
        parent_tag = str(getattr(_log_context, "tag", "") or "")
        log(
            f"{PROVIDER_COUNTRY} OpenAI approve 狂暴模式并发出口={len(candidates)}；"
            f"各出口 approved 后独立等待链接 {APPROVE_LINK_WAIT_SECONDS:g}s，首个出链即停止"
        )

        def rage_worker(index: int, candidate_proxy: str) -> None:
            nonlocal redirect, provider_redirect, last_redirect
            label = f"p{index}"
            _log_context.tag = f"{parent_tag}[{label}] "
            bridge_server = None
            candidate_session = None
            item: dict[str, Any] | None = None
            marked_ready = False

            def mark_ready() -> None:
                nonlocal marked_ready
                if marked_ready:
                    return
                with approve_lock:
                    ready[0] += 1
                    marked_ready = True
                    if ready[0] >= len(candidates):
                        launch_approve.set()

            try:
                runtime_proxy = candidate_proxy
                if approve_outer_proxy:
                    bridge_server, runtime_proxy = start_chained_proxy_bridge(
                        candidate_proxy,
                        approve_outer_proxy,
                    )
                candidate_session = new_session(runtime_proxy)
                me_response = candidate_session.get(
                    "https://chatgpt.com/backend-api/me",
                    headers=checkout_api_headers(
                        token,
                        "https://chatgpt.com/",
                        "/backend-api/me",
                        device_id=device_id,
                    ),
                    timeout=min(TIMEOUT, max(5, PREFLIGHT_TIMEOUT)),
                )
                if me_response.status_code != 200:
                    item = {
                        "label": label,
                        "state": f"preflight_http_{me_response.status_code}",
                        "error": response_diagnostic(me_response),
                    }
                mark_ready()
                launch_approve.wait(timeout=max(TIMEOUT, PREFLIGHT_TIMEOUT) + 5)
                if item is None and not redirect_found.is_set():
                    item = approve_checkout_once(
                        token,
                        checkout_id,
                        processor_entity,
                        candidate_proxy,
                        outer_proxy="",
                        stop_event=stop_event,
                        label=label,
                        device_id=device_id,
                        session=candidate_session,
                    )
                    state = str(item.get("state") or "unknown")
                    error = str(item.get("error") or "")
                    log(
                        f"approve result={state}"
                        + (f" detail={error[:260]}" if error else "")
                    )
                    if state == "approved":
                        approve_done.set()
                        deadline = time.time() + APPROVE_LINK_WAIT_SECONDS
                        while not redirect_found.is_set() and time.time() < deadline:
                            ensure_running(stop_event)
                            try:
                                poll_response = candidate_session.get(
                                    f"https://api.stripe.com/v1/payment_pages/{checkout_id}",
                                    params=poll_params,
                                    headers=stripe_headers(publishable_key, checkout_page),
                                    timeout=min(8, max(1, int(APPROVE_LINK_WAIT_SECONDS))),
                                )
                            except Exception:
                                time.sleep(0.35)
                                continue
                            if poll_response.status_code == 200:
                                candidate = extract_redirect(poll_response.json() or {})
                                if candidate:
                                    try:
                                        resolved = follow_redirect_chain(
                                            candidate_session,
                                            candidate,
                                            stop_event=stop_event,
                                        )
                                    except Exception:
                                        resolved = candidate
                                    if is_kakao_provider_url(resolved):
                                        with approve_lock:
                                            if not redirect_found.is_set():
                                                last_redirect = candidate
                                                redirect = candidate
                                                provider_redirect = resolved
                                                redirect_found.set()
                                        break
                            time.sleep(0.35)
                        if not redirect_found.is_set():
                            item["state"] = "approved_no_redirect"
                            item["error"] = (
                                "approved but no provider link within "
                                f"{APPROVE_LINK_WAIT_SECONDS:g}s"
                            )
            except TaskStopped:
                item = {"label": label, "state": "stopped", "error": ""}
            except Exception as exc:
                item = {
                    "label": label,
                    "state": "error",
                    "error": redact_log_text(str(exc))[:500],
                }
            finally:
                mark_ready()
                with approve_lock:
                    approve_results.append(
                        item or {"label": label, "state": "error", "error": "empty result"}
                    )
                    remaining[0] -= 1
                    if remaining[0] <= 0:
                        approve_finished.set()
                close_proxy_bridge(bridge_server)
                _log_context.tag = ""

        for index, candidate_proxy in enumerate(candidates, start=1):
            thread = threading.Thread(
                target=rage_worker,
                args=(index, candidate_proxy),
                daemon=True,
                name=f"kakao-approve-rage-{index}",
            )
            approve_threads.append(thread)
            thread.start()

    log(f"{PROVIDER_COUNTRY} 轮询 Stripe redirect（最长 {POLL_TIMEOUT}s）")

    def poll_provider_redirect() -> bool:
        nonlocal redirect, provider_redirect, last_redirect
        try:
            poll_response = provider_session.get(
                f"https://api.stripe.com/v1/payment_pages/{checkout_id}",
                params=poll_params,
                headers=stripe_headers(publishable_key, checkout_page),
                timeout=8,
            )
        except Exception:
            return False
        if poll_response.status_code != 200:
            return False
        candidate = extract_redirect(poll_response.json() or {})
        if not candidate:
            return False
        last_redirect = candidate
        try:
            resolved = follow_redirect_chain(
                provider_session,
                candidate,
                stop_event=stop_event,
            )
        except Exception:
            resolved = candidate
        if not is_kakao_provider_url(resolved):
            return False
        redirect = candidate
        provider_redirect = resolved
        redirect_found.set()
        return True

    deadline = time.time() + POLL_TIMEOUT
    while not redirect and time.time() < deadline:
        ensure_running(stop_event)
        if approve_mode == "rage" and approve_finished.is_set():
            break
        if requires_approval and approve_finished.is_set() and not approve_done.is_set():
            break
        if approve_mode != "rage" and poll_provider_redirect():
            break
        time.sleep(0.35 if approve_done.is_set() else 0.6)

    for thread in approve_threads:
        thread.join(timeout=0.5 if redirect else 1.0)

    if not redirect and approve_done.is_set() and approve_mode != "rage":
        log(f"{PROVIDER_COUNTRY} approve 已成功，继续等待 Nicepay 链接物化（最多 12 轮）")
        for _ in range(12):
            ensure_running(stop_event)
            if poll_provider_redirect():
                break
            time.sleep(0.5)

    if not redirect:
        states = [str(item.get("state") or "unknown") for item in approve_results]
        if requires_approval and states and "approved" not in states:
            details = [
                f"{item.get('label') or '?'}:{item.get('state') or 'unknown'}:"
                f"{str(item.get('error') or '')[:180]}"
                for item in approve_results
                if item.get("error")
            ]
            detail_suffix = f" details={' | '.join(details)[:700]}" if details else ""
            raise RuntimeError(f"approve failed: states={','.join(states)}{detail_suffix}")
        suffix = f" last_redirect={last_redirect[:180]}" if last_redirect else ""
        raise RuntimeError(f"redirect url timeout{suffix}")

    return {
        "checkout_session_id": checkout_id,
        "payment_method_id": payment_method_id,
        "stripe_redirect_url": redirect,
        "provider_redirect_url": provider_redirect,
    }


def no_kakao_method_error(reason: str) -> bool:
    text = str(reason or "")
    return (
        "checkout_not_kakao_trial" in text.lower()
        and "amount=0" in text
        and "currency=krw" in text.lower()
        and "kakao_pay" not in text.lower()
    )


def terminal_checkout_shape_error(reason: str) -> bool:
    return is_checkout_shape_error(reason) and not no_kakao_method_error(reason)


def checkout_retry_error(reason: str) -> bool:
    text = str(reason or "").lower()
    if "chatgpt /me failed" in text:
        return not is_account_error(reason)
    return "checkout failed" in text and not is_account_error(reason)


def is_chatgpt_edge_block(reason: str) -> bool:
    text = str(reason or "").lower()
    return "chatgpt /me failed 403" in text and ("<html" in text or "cloudflare" in text)


def run_single_seed_mode(token: str, proxy_seeds: list[str]) -> int:
    seeds_per_round = env_int(
        "KAKAO_SEEDS_PER_ROUND",
        env_int("IDEAL_CHECKOUT_RETRY_MAX", 5, minimum=1, maximum=100),
        minimum=1,
        maximum=100,
    )
    max_rounds = env_int(
        "KAKAO_MAX_RETRY",
        env_int("IDEAL_MAX_RETRY", 5, minimum=1, maximum=100),
        minimum=1,
        maximum=100,
    )
    max_attempts = seeds_per_round * max_rounds
    attempted_keys: set[str] = set()
    stop_event = Event()
    last_error = ""
    attempt = 0

    log(
        "开始执行 Kakao 单 Seed 链路："
        f"{CHECKOUT_COUNTRY} checkout/Bootstrap Stripe init -> {PROMOTION_COUNTRY} checkout/update -> "
        f"{PROVIDER_COUNTRY} Stripe refresh/taxes/Kakao/approve/redirect；"
        f"每轮 Seed 尝试数={seeds_per_round}，重试轮数={max_rounds}，"
        f"最多完整链路={max_attempts}（{seeds_per_round} × {max_rounds}）。"
    )
    while attempt < max_attempts:
        candidate = select_verified_seed(proxy_seeds, attempted_keys)
        if candidate is None:
            last_error = (
                f"没有可用的 {CHECKOUT_COUNTRY} -> {PROMOTION_COUNTRY} -> "
                f"{PROVIDER_COUNTRY} 代理 Seed"
            )
            break
        proxy_seed, checkout_proxy, promotion_proxy, provider_proxy = candidate
        attempt += 1
        log(
            f"完整链路 {attempt}/{max_attempts}："
            f"{CHECKOUT_COUNTRY} checkout={proxy_label(checkout_proxy)}；"
            f"{PROMOTION_COUNTRY} promotion={proxy_label(promotion_proxy)}；"
            f"{PROVIDER_COUNTRY} provider/approve={proxy_label(provider_proxy)}"
        )
        try:
            result = kakao_link(
                token,
                checkout_proxy,
                promotion_proxy,
                provider_proxy,
                stop_event=stop_event,
            )
            final_url = str(result.get("provider_redirect_url") or "")
            host = urlsplit(final_url).netloc.lower()
            if "nicepay" not in host and "kakao" not in host:
                raise RuntimeError(f"not kakao/nicepay redirect: {final_url[:180]}")
            record_seed_success(proxy_seed)
            save_final_result(final_url)
            log("Kakao/Nicepay 跳转链接已获取")
            print("\nKakao/Nicepay 最终跳转 URL:", flush=True)
            print(final_url, flush=True)
            return 0
        except TaskStopped:
            log("任务已停止", "[WARN] ")
            return 1
        except Exception as exc:
            error = str(exc)
            last_error = error
            if is_account_error(error):
                log(f"账号不可继续：{error[:240]}", "[ERROR] ")
                return 1
            state = record_seed_failure(proxy_seed, error)
            state_text = "已移除" if state == "removed" else ("进入冷却" if state == "cooling" else "保留")
            if is_checkout_shape_error(error):
                log(
                    "当前 Seed 的 Kakao checkout 未保持支付方式或 0 KRW；"
                    "已废弃本次 Checkout 与 Seed，不计为代理故障，"
                    f"下一个 Seed 将重建完整 {CHECKOUT_COUNTRY} -> {PROMOTION_COUNTRY} -> "
                    f"{PROVIDER_COUNTRY} 链：{error[:260]}",
                    "[WARN] ",
                )
            else:
                log(
                    f"Kakao 单 Seed 链路失败，{state_text}；本任务不会重抽该 Seed: {error[:260]}",
                    "[WARN] ",
                )

    final_error = (
        "KR 出口均被 ChatGPT 边缘风控拦截（403 HTML）"
        if is_chatgpt_edge_block(last_error)
        else (last_error or "未获取 Kakao/Nicepay 跳转链接")
    )
    log(f"全部失败: {final_error}", "[ERROR] ")
    return 1


def run_split_proxy_mode(
    token: str,
    checkout_proxies: list[str],
    promotion_proxies: list[str],
    *,
    stop_event: Event | None = None,
) -> int:
    seeds_per_round = env_int(
        "KAKAO_SEEDS_PER_ROUND",
        env_int("IDEAL_CHECKOUT_RETRY_MAX", 5, minimum=1, maximum=100),
        minimum=1,
        maximum=100,
    )
    max_rounds = env_int(
        "KAKAO_MAX_RETRY",
        env_int("IDEAL_MAX_RETRY", 5, minimum=1, maximum=100),
        minimum=1,
        maximum=100,
    )
    max_attempts = min(seeds_per_round * max_rounds, len(checkout_proxies), len(promotion_proxies))
    legacy_workers = env_int("KAKAO_CHAIN_WORKERS", 3, minimum=1, maximum=8)
    preflight_workers = min(
        max_attempts,
        env_int("KAKAO_PREFLIGHT_WORKERS", legacy_workers, minimum=1, maximum=8),
    )
    approve_workers = env_int("KAKAO_APPROVE_WORKERS", 6, minimum=1, maximum=12)
    stop_event = stop_event or Event()
    # Reuse one synthetic browser identity across this task's /me preflight probes.
    device_id = str(uuid.uuid4())
    last_error = ""

    try:
        outer_proxy = resolve_outer_proxy()
    except Exception as exc:
        log(str(exc), "[ERROR] ")
        return 1

    block_size = approve_workers + 1

    def build_attempt_plan(attempt_index: int) -> tuple[str, str, list[str], int]:
        kr_start = ((attempt_index - 1) * block_size) % len(checkout_proxies)
        checkout_proxy = checkout_proxies[kr_start]
        promotion_proxy = promotion_proxies[(attempt_index - 1) % len(promotion_proxies)]
        approve_slice: list[str] = []
        seen: set[str] = {normalize_proxy_url(checkout_proxy)}
        for offset in range(1, len(checkout_proxies) + 1):
            candidate = checkout_proxies[(kr_start + offset) % len(checkout_proxies)]
            key = normalize_proxy_url(candidate)
            if not key or key in seen:
                continue
            seen.add(key)
            approve_slice.append(candidate)
            if len(approve_slice) >= approve_workers:
                break
        if not approve_slice:
            approve_slice = [checkout_proxy]
        return checkout_proxy, promotion_proxy, approve_slice, kr_start

    log(
        "开始执行 Kakao 双代理池安全并发链路："
        f"{CHECKOUT_COUNTRY} checkout/Bootstrap -> {PROMOTION_COUNTRY} checkout/update -> "
        f"{PROVIDER_COUNTRY} Stripe/Kakao/approve/redirect；"
        "单 Token 始终只保留一个活跃 Checkout；"
        f"最多完整链路={max_attempts}，候选代理并发筛选={preflight_workers}，"
        f"Confirm 后独立 approve 出口={approve_workers}。"
    )

    if len(checkout_proxies) < block_size:
        log(
            f"KR 代理池 {len(checkout_proxies)} 条，小于单次主链路 + approve 窗口建议值 "
            f"{block_size}；approve 可能复用主代理。",
            "[WARN] ",
        )

    plans = [
        (attempt_index, *build_attempt_plan(attempt_index))
        for attempt_index in range(1, max_attempts + 1)
    ]
    verified_queue: list[tuple[int, str, str, list[str], int]] = []
    plan_cursor = 0

    while plan_cursor < len(plans) or verified_queue:
        ensure_running(stop_event)
        if not verified_queue:
            batch = plans[plan_cursor : plan_cursor + preflight_workers]
            plan_cursor += len(batch)
            log(
                f"并发筛选候选代理 {batch[0][0]}–{batch[-1][0]} / {max_attempts}；"
                "仅检测出口与 ChatGPT /me，不创建 Checkout"
            )
            passed: list[tuple[int, str, str, list[str], int]] = []
            with ThreadPoolExecutor(
                max_workers=len(batch),
                thread_name_prefix="kakao-preflight-batch",
            ) as pool:
                future_map = {
                    pool.submit(
                        verify_candidate_pair,
                        token,
                        checkout_proxy,
                        promotion_proxy,
                        outer_proxy=outer_proxy,
                        device_id=device_id,
                        stop_event=stop_event,
                    ): (attempt_index, checkout_proxy, promotion_proxy, approve_slice, kr_start)
                    for attempt_index, checkout_proxy, promotion_proxy, approve_slice, kr_start in batch
                }
                for future in as_completed(future_map):
                    plan = future_map[future]
                    attempt_index, checkout_proxy, promotion_proxy, approve_slice, kr_start = plan
                    try:
                        ok, detail = future.result()
                    except TaskStopped:
                        raise
                    except Exception as exc:
                        ok, detail = False, str(exc)[:240]
                    if ok:
                        log(
                            f"候选 {attempt_index} 预检通过："
                            f"KR={proxy_label(checkout_proxy)}；"
                            f"{PROMOTION_COUNTRY}={proxy_label(promotion_proxy)}"
                        )
                        passed.append(plan)
                    else:
                        last_error = detail
                        log(f"候选 {attempt_index} 预检失败：{detail[:260]}", "[WARN] ")
            passed.sort(key=lambda item: item[0])
            verified_queue.extend(passed)
            if not verified_queue:
                continue

        attempt_index, checkout_proxy, promotion_proxy, approve_slice, kr_start = verified_queue.pop(0)
        _log_context.tag = f"[a{attempt_index}] "
        bridge_servers: list[Any] = []
        try:
            log(
                f"启动唯一活跃 Checkout {attempt_index}/{max_attempts}："
                f"{CHECKOUT_COUNTRY} checkout/provider={proxy_label(checkout_proxy)}；"
                f"{PROMOTION_COUNTRY} promotion={proxy_label(promotion_proxy)}；"
                f"approve_window=KR@{kr_start + 1}+{len(approve_slice)}"
            )
            runtime_checkout_proxy = checkout_proxy
            runtime_promotion_proxy = promotion_proxy
            if outer_proxy:
                checkout_server, runtime_checkout_proxy = start_chained_proxy_bridge(
                    checkout_proxy, outer_proxy
                )
                bridge_servers.append(checkout_server)
                promotion_server, runtime_promotion_proxy = start_chained_proxy_bridge(
                    promotion_proxy, outer_proxy
                )
                bridge_servers.append(promotion_server)
            result = kakao_link(
                token,
                runtime_checkout_proxy,
                runtime_promotion_proxy,
                runtime_checkout_proxy,
                stop_event=stop_event,
                approve_proxies=approve_slice,
                approve_outer_proxy=outer_proxy,
                token_prechecked=True,
                device_id=device_id,
            )
            final_url = str(result.get("provider_redirect_url") or "")
            if not is_kakao_provider_url(final_url):
                raise RuntimeError(f"not kakao/nicepay redirect: {final_url[:180]}")
            save_final_result(final_url)
            log("Kakao/Nicepay 跳转链接已获取")
            with _console_lock:
                print("\nKakao/Nicepay 最终跳转 URL:", flush=True)
                print(final_url, flush=True)
            return 0
        except TaskStopped:
            log("任务已停止", "[WARN] ")
            return 1
        except Exception as exc:
            error = str(exc)
            last_error = error
            if is_account_error(error):
                log(f"账号不可继续：{error[:240]}", "[ERROR] ")
                return 1
            if "checkout_not_active_session" in error:
                log(
                    "Checkout 意外失活；当前调度器未并发创建第二个 Checkout，"
                    "将换一组已预检代理重建。",
                    "[WARN] ",
                )
            elif is_checkout_shape_error(error):
                log(
                    "当前 checkout 未保持 Kakao/0 KRW，下一条已预检链路将重建："
                    f"{error[:260]}",
                    "[WARN] ",
                )
            else:
                log(f"Kakao 单 Checkout 链路失败：{error[:260]}", "[WARN] ")
        finally:
            for bridge_server in reversed(bridge_servers):
                close_proxy_bridge(bridge_server)
            _log_context.tag = ""

    final_error = (
        "KR 出口均被 ChatGPT 边缘风控拦截（403 HTML）"
        if last_error and is_chatgpt_edge_block(last_error)
        else (last_error or "未获取 Kakao/Nicepay 跳转链接")
    )
    log(f"全部失败: {final_error}", "[ERROR] ")
    return 1


def main() -> int:
    token = load_token()
    if not token:
        log("access_token 为空", "[ERROR] ")
        return 1
    log(f"使用 {token_account(token)}")
    checkout_pool_path = country_proxy_file(CHECKOUT_COUNTRY)
    promotion_pool_path = country_proxy_file(PROMOTION_COUNTRY)
    if checkout_pool_path.is_file() or promotion_pool_path.is_file():
        if CHECKOUT_COUNTRY != PROVIDER_COUNTRY:
            log("双代理池模式要求 checkout 与 provider 使用同一国家", "[ERROR] ")
            return 1
        try:
            checkout_proxies = load_country_proxies(CHECKOUT_COUNTRY)
            promotion_proxies = load_country_proxies(PROMOTION_COUNTRY)
        except Exception as exc:
            log(str(exc), "[ERROR] ")
            return 1
        return run_split_proxy_mode(token, checkout_proxies, promotion_proxies)

    try:
        proxy_seeds = load_proxy_seeds()
    except Exception as exc:
        log(str(exc), "[ERROR] ")
        return 1
    return run_single_seed_mode(token, proxy_seeds)


if __name__ == "__main__":
    raise SystemExit(main())
