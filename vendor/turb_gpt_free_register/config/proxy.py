# -*- coding: utf-8 -*-
"""
代理池配置

每次注册按持久游标顺序领取一个代理，并发任务不会在池循环前重复。
游标保存在项目根目录的 ``注册代理状态.json``，服务重启后继续。

协议说明：
    - http:// / https://   HTTP(S) 代理
    - socks5://            SOCKS5（DNS 本地解析，可能泄漏）
    - socks5h://           SOCKS5（DNS 在代理端解析，推荐，避免 DNS-IP 错配）
"""
from config.env_loader import apply_env_overrides, env_str
from contextlib import contextmanager
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlsplit


_SUPPORTED_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h"}
_PROXY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_INVALID_PROXY_HOSTS = {"null", "none", "undefined"}
_PROVIDER_SOCKS_PORTS = {
    ".cliproxy.io": {443},
    ".stormip.cn": {1000},
}
_PROXY_STATE_FILE = Path(__file__).resolve().parent.parent / "注册代理状态.json"
_PROXY_LOCK = threading.RLock()
logger = logging.getLogger(__name__)


# 本地代理入口；实际出口地区以代理/分流规则为准。
# 推荐使用 socks5h://（DNS 在代理端解析），避免本地 DNS 与出口 IP 地区错配。
PROXY_POOL = [
    "socks5://127.0.0.1:7897",
]
PROXY_POOL_DEFAULT_SCHEME = env_str("PROXY_POOL_DEFAULT_SCHEME", "http").strip().lower() or "http"


def normalize_proxy_url(value: str | None, default_scheme: str | None = None) -> str:
    """Normalize proxy input to a URL accepted by HTTP/browser clients.

    Besides standard proxy URLs, accepts provider exports such as
    ``user:password@host:port`` and local endpoints such as ``host:port``.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    resolved_default_scheme = str(
        default_scheme or PROXY_POOL_DEFAULT_SCHEME or "http"
    ).strip().lower()
    if resolved_default_scheme not in _SUPPORTED_PROXY_SCHEMES:
        raise ValueError(
            f"不支持的默认代理协议: {resolved_default_scheme or '-'}，可选 http / https / socks5 / socks5h"
        )

    if not _PROXY_SCHEME_RE.match(text):
        # Some providers export host:port:user:password instead of URL syntax.
        # Split at most three times so a password containing ':' is preserved.
        legacy_parts = text.split(":", 3)
        if (
            "@" not in text
            and len(legacy_parts) == 4
            and legacy_parts[1].isdigit()
        ):
            host, port, username, password = legacy_parts
            text = (
                f"{quote(username, safe='')}:{quote(password, safe='')}"
                f"@{host}:{port}"
            )
        text = f"{resolved_default_scheme}://{text}"

    parsed = urlsplit(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _SUPPORTED_PROXY_SCHEMES:
        raise ValueError(
            f"不支持的代理协议: {scheme or '-'}，可选 http / https / socks5 / socks5h"
        )
    if not parsed.hostname:
        raise ValueError("代理格式缺少主机名")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"代理端口无效: {exc}") from exc
    if port is None:
        raise ValueError("代理格式缺少端口")

    host = (parsed.hostname or "").lower().rstrip(".")
    if host in _INVALID_PROXY_HOSTS:
        raise ValueError(
            f"代理主机名无效: {parsed.hostname!r}（代理平台可能未返回网关地址）"
        )

    # These provider endpoints are SOCKS-only. Do not infer a protocol for
    # gateways such as 1024Proxy that expose HTTP and SOCKS5 on the same
    # host/port; scheme-less exports from those providers must keep the normal
    # HTTP default, while an explicit socks5/socks5h scheme remains supported.
    provider_requires_socks = any(
        host.endswith(suffix) and port in ports
        for suffix, ports in _PROVIDER_SOCKS_PORTS.items()
    )
    if provider_requires_socks and scheme in {"http", "https"}:
        text = "socks5h://" + text.split("://", 1)[1]
    return text


def mask_proxy_url(value: str | None) -> str:
    """Return a log-safe proxy URL without credentials."""
    try:
        text = normalize_proxy_url(value)
        if not text:
            return "无"
        parsed = urlsplit(text)
        auth = "***:***@" if parsed.username is not None or parsed.password is not None else ""
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{parsed.scheme}://{auth}{host}:{parsed.port}"
    except Exception:
        return "已配置（格式待校验）"


def _normalized_pool() -> list[str]:
    pool = []
    for line_number, value in enumerate(PROXY_POOL, start=1):
        if not str(value or "").strip():
            continue
        try:
            pool.append(normalize_proxy_url(value))
        except ValueError as exc:
            raise ValueError(f"代理池第 {line_number} 行无效: {exc}") from exc
    return pool


def _pool_fingerprint(pool: list[str]) -> str:
    return hashlib.sha256("\n".join(pool).encode("utf-8")).hexdigest()


def _proxy_key(value: str | None) -> str:
    normalized = normalize_proxy_url(value)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else ""


def _active_cooldowns(value) -> dict[str, float]:
    now = time.time()
    raw = value if isinstance(value, dict) else {}
    active: dict[str, float] = {}
    for key, expires_at in raw.items():
        try:
            expiry = float(expires_at)
        except (TypeError, ValueError):
            continue
        if str(key or "").strip() and expiry > now:
            active[str(key)] = expiry
    return active


def _active_claim_scopes(value) -> dict[str, dict]:
    now = time.time()
    raw = value if isinstance(value, dict) else {}
    active: dict[str, dict] = {}
    for raw_scope, raw_claims in raw.items():
        scope = str(raw_scope or "").strip()
        claims = raw_claims if isinstance(raw_claims, dict) else {}
        try:
            updated_at_epoch = float(claims.get("updated_at_epoch") or 0.0)
        except (TypeError, ValueError):
            updated_at_epoch = 0.0
        if not scope or updated_at_epoch <= now - 7 * 86400:
            continue
        owners = {
            str(key): str(owner or "")
            for key, owner in (claims.get("owners") or {}).items()
            if str(key or "").strip()
        }
        active[scope] = {
            "updated_at_epoch": updated_at_epoch,
            "owners": owners,
        }
    return active


def _normalized_cursor_state(value) -> dict:
    raw = value if isinstance(value, dict) else {}
    try:
        cursor = max(0, int(raw.get("cursor") or 0))
    except (TypeError, ValueError):
        cursor = 0
    try:
        updated_at_epoch = max(0.0, float(raw.get("updated_at_epoch") or 0.0))
    except (TypeError, ValueError):
        updated_at_epoch = 0.0
    return {
        "cursor": cursor,
        "cooldowns": _active_cooldowns(raw.get("cooldowns")),
        "claim_scopes": _active_claim_scopes(raw.get("claim_scopes")),
        "updated_at_epoch": updated_at_epoch,
    }


def _empty_proxy_state() -> dict:
    return {
        "version": 3,
        # Keep the top-level fields as a backwards-compatible view of the
        # most recently touched pool.  The authoritative values live in
        # ``pools[fingerprint]``.
        "cursor": 0,
        "pool_fingerprint": "",
        "cooldowns": {},
        "claim_scopes": {},
        "pools": {},
    }


def _load_proxy_state() -> dict:
    if not _PROXY_STATE_FILE.is_file():
        return _empty_proxy_state()
    try:
        data = json.loads(_PROXY_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid proxy state")
    except (OSError, ValueError):
        return _empty_proxy_state()

    pools: dict[str, dict] = {}
    raw_pools = data.get("pools") if isinstance(data.get("pools"), dict) else {}
    for raw_fingerprint, raw_state in raw_pools.items():
        fingerprint = str(raw_fingerprint or "").strip()
        if fingerprint:
            pools[fingerprint] = _normalized_cursor_state(raw_state)

    # Version-1 files held only one pool at the top level.  Import that entry
    # once so deploying this change continues from the existing cursor rather
    # than starting the active registration pool from zero.
    active_fingerprint = str(data.get("pool_fingerprint") or "").strip()
    if active_fingerprint and active_fingerprint not in pools:
        pools[active_fingerprint] = _normalized_cursor_state(data)

    active = pools.get(active_fingerprint, _normalized_cursor_state({}))
    return {
        "version": 3,
        "cursor": active["cursor"],
        "pool_fingerprint": active_fingerprint,
        "cooldowns": active["cooldowns"],
        "claim_scopes": active["claim_scopes"],
        "pools": pools,
    }


def _state_for_pool(document: dict, fingerprint: str) -> dict:
    pools = document.get("pools") if isinstance(document.get("pools"), dict) else {}
    return _normalized_cursor_state(pools.get(fingerprint))


def _set_state_for_pool(document: dict, fingerprint: str, state: dict) -> None:
    normalized = _normalized_cursor_state(state)
    normalized["updated_at_epoch"] = time.time()
    pools = document.setdefault("pools", {})
    pools[fingerprint] = normalized
    document["version"] = 3
    document["pool_fingerprint"] = fingerprint
    document["cursor"] = normalized["cursor"]
    document["cooldowns"] = normalized["cooldowns"]
    document["claim_scopes"] = normalized["claim_scopes"]


@contextmanager
def _proxy_state_process_lock(timeout: float = 15.0):
    """Serialize proxy cursor reads/writes across isolated worker processes."""
    lock_path = _PROXY_STATE_FILE.with_suffix(_PROXY_STATE_FILE.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + max(1.0, float(timeout))
    acquired = False
    try:
        while not acquired:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("registration proxy state lock timed out")
                time.sleep(0.02)
        yield
    finally:
        if acquired:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _save_proxy_state(state: dict) -> None:
    raw_pools = state.get("pools") if isinstance(state.get("pools"), dict) else {}
    pools = {
        str(fingerprint): _normalized_cursor_state(pool_state)
        for fingerprint, pool_state in raw_pools.items()
        if str(fingerprint or "").strip()
    }
    active_fingerprint = str(state.get("pool_fingerprint") or "").strip()
    active = pools.get(active_fingerprint, _normalized_cursor_state({}))
    payload = {
        "version": 3,
        "cursor": active["cursor"],
        "pool_fingerprint": active_fingerprint,
        "cooldowns": active["cooldowns"],
        "claim_scopes": active["claim_scopes"],
        "pools": pools,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _PROXY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _PROXY_STATE_FILE.with_name(
        f"{_PROXY_STATE_FILE.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp"
    )
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _PROXY_STATE_FILE)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def pick_proxy(
    exclude: set[str] | None = None,
    *,
    allocation_scope: str = "",
    allocation_owner: str = "",
) -> str:
    """Atomically claim the next available proxy across restarts.

    ``exclude`` is request-local, while ``cooldown_proxy`` persists temporary
    challenge failures without storing proxy credentials in the state file.
    """
    pool = _normalized_pool()
    if not pool:
        return ""
    excluded = {
        normalize_proxy_url(value)
        for value in (exclude or set())
        if str(value or "").strip()
    }
    fingerprint = _pool_fingerprint(pool)
    scope = str(allocation_scope or "").strip()
    owner = str(allocation_owner or "").strip()
    with _PROXY_LOCK:
        with _proxy_state_process_lock():
            document = _load_proxy_state()
            state = _state_for_pool(document, fingerprint)
            cooldowns = _active_cooldowns(state.get("cooldowns"))
            claim_scopes = _active_claim_scopes(state.get("claim_scopes"))
            claimed = set(
                (claim_scopes.get(scope) or {}).get("owners") or {}
            ) if scope else set()
            start = state["cursor"] % len(pool)
            index = None
            for offset in range(len(pool)):
                candidate_index = (start + offset) % len(pool)
                candidate = pool[candidate_index]
                candidate_key = _proxy_key(candidate)
                if (
                    candidate in excluded
                    or candidate_key in cooldowns
                    or candidate_key in claimed
                ):
                    continue
                index = candidate_index
                state["cursor"] += offset + 1
                if scope:
                    scope_claims = claim_scopes.setdefault(
                        scope,
                        {"updated_at_epoch": time.time(), "owners": {}},
                    )
                    scope_claims["updated_at_epoch"] = time.time()
                    scope_claims["owners"][candidate_key] = owner
                break
            state["cooldowns"] = cooldowns
            state["claim_scopes"] = claim_scopes
            _set_state_for_pool(document, fingerprint, state)
            _save_proxy_state(document)
    if index is None:
        logger.warning(
            "[代理池] 当前没有未排除且未冷却的注册代理：pool=%s exclude=%s cooldown=%s",
            len(pool),
            len(excluded),
            len(cooldowns) + len(claimed),
        )
        return ""
    proxy = pool[index]
    logger.info(
        "[代理池] 注册代理分配：第 %s/%s 条，累计领取 %s 条，proxy=%s",
        index + 1,
        len(pool),
        state["cursor"],
        mask_proxy_url(proxy),
    )
    return proxy


def cooldown_proxy(proxy: str, seconds: int = 900) -> None:
    """Temporarily quarantine a proxy after a browser challenge failure."""
    normalized = normalize_proxy_url(proxy)
    if not normalized:
        return
    duration = max(0, int(seconds or 0))
    fingerprint = _pool_fingerprint(_normalized_pool())
    key = _proxy_key(normalized)
    with _PROXY_LOCK:
        with _proxy_state_process_lock():
            document = _load_proxy_state()
            state = _state_for_pool(document, fingerprint)
            cooldowns = _active_cooldowns(state.get("cooldowns"))
            if duration:
                cooldowns[key] = time.time() + duration
            else:
                cooldowns.pop(key, None)
            state["cooldowns"] = cooldowns
            _set_state_for_pool(document, fingerprint, state)
            _save_proxy_state(document)
    logger.info(
        "[代理池] 注册代理冷却：proxy=%s seconds=%s",
        mask_proxy_url(normalized),
        duration,
    )


def proxy_cursor_status() -> dict:
    """Return safe registration proxy cursor details for diagnostics."""
    pool = _normalized_pool()
    if not pool:
        return {"pool_count": 0, "cursor": 0, "next_index": 0}
    fingerprint = _pool_fingerprint(pool)
    with _PROXY_LOCK:
        with _proxy_state_process_lock():
            document = _load_proxy_state()
            cursor = _state_for_pool(document, fingerprint)["cursor"]
    return {
        "pool_count": len(pool),
        "cursor": cursor,
        "next_index": (cursor % len(pool)) + 1,
    }


# 兼容入口不领取游标；实际注册由 BrowserSession/Cloak 调用 pick_proxy()。
PROXY = normalize_proxy_url(PROXY_POOL[0]) if PROXY_POOL else ""

# ---- .env overrides for WebUI editable fields ----
apply_env_overrides(globals(), {'PROXY_POOL': 'list_str_multiline'})
PROXY = normalize_proxy_url(PROXY_POOL[0]) if PROXY_POOL else ""
