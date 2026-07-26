# -*- coding: utf-8 -*-
"""Playwright request filtering and persistent static-asset caching."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)

_CACHE_DIR = Path(__file__).resolve().parent.parent / ".run" / "headless_static_cache"
_CACHE_LOCK = threading.RLock()
_SECURITY_HOST_SUFFIXES = (
    "arkoselabs.com",
    "challenges.cloudflare.com",
    "hcaptcha.com",
    "recaptcha.net",
    "sentinel.openai.com",
)
_POST_AUTH_ALLOWED_PATHS = (
    "/api/auth/callback/",
    "/api/auth/session",
    "/backend-api/accounts/check/",
)
_TELEMETRY_HOST_SUFFIXES = (
    "browser-intake-datadoghq.com",
    "statsigapi.net",
    "featuregates.org",
    "segment.io",
    "segment.com",
    "sentry.io",
)
_OPTIONAL_HOSTS = {
    "ab.chatgpt.com",
    "accounts.google.com",
    "appleid.apple.com",
    "login.microsoftonline.com",
    "www.google.com",
}


def _url_parts(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(str(url or ""))
        return (parsed.hostname or "").lower(), (parsed.path or "/").lower()
    except Exception:
        return "", str(url or "").lower()


def _is_security_request(host: str, path: str) -> bool:
    return (
        any(host == suffix or host.endswith(f".{suffix}") for suffix in _SECURITY_HOST_SUFFIXES)
        or "/cdn-cgi/challenge-platform/" in path
        or "/sentinel/" in path
        or "/recaptcha/" in path
    )


def low_traffic_block_reason(
    url: str,
    resource_type: str,
    *,
    session_only: bool = False,
) -> str:
    host, path = _url_parts(url)
    if _is_security_request(host, path):
        return ""

    if any(host == suffix or host.endswith(f".{suffix}") for suffix in _TELEMETRY_HOST_SUFFIXES):
        return "telemetry"
    if host in _OPTIONAL_HOSTS:
        return "optional_provider"

    resource = str(resource_type or "").lower()
    if resource in {"image", "media", "font", "manifest"}:
        return resource

    if session_only and host in {"chatgpt.com", "www.chatgpt.com"}:
        if resource == "document" or any(path.startswith(prefix) for prefix in _POST_AUTH_ALLOWED_PATHS):
            return ""
        return f"post_auth_{resource or 'other'}"
    return ""


def _cacheable_asset(url: str, method: str, resource_type: str) -> bool:
    if str(method or "").upper() != "GET" or str(resource_type or "").lower() not in {"script", "stylesheet"}:
        return False
    host, path = _url_parts(url)
    if _is_security_request(host, path):
        return False
    if not (
        host in {"auth.openai.com", "chatgpt.com", "www.chatgpt.com", "cdn.openai.com"}
        or host == "oaistatic.com"
        or host.endswith(".oaistatic.com")
    ):
        return False
    return not path.endswith(("service-worker.js", "sw.js"))


def _cache_paths(url: str) -> tuple[Path, Path]:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return _CACHE_DIR / f"{digest}.json", _CACHE_DIR / f"{digest}.bin"


def _safe_headers(headers: dict) -> dict[str, str]:
    omitted = {"content-encoding", "content-length", "transfer-encoding", "set-cookie"}
    return {
        str(key): str(value)
        for key, value in dict(headers or {}).items()
        if str(key).lower() not in omitted
    }


def _read_cache(url: str, max_age: int) -> tuple[int, dict[str, str], bytes] | None:
    metadata_path, body_path = _cache_paths(url)
    try:
        with _CACHE_LOCK:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if metadata.get("url") != url or time.time() - float(metadata.get("saved_at") or 0) > max_age:
                return None
            body = body_path.read_bytes()
        if not body:
            return None
        return int(metadata.get("status") or 200), _safe_headers(metadata.get("headers") or {}), body
    except Exception:
        return None


def _write_cache(url: str, status: int, headers: dict, body: bytes, max_item_bytes: int) -> None:
    if not body or len(body) > max_item_bytes:
        return
    metadata_path, body_path = _cache_paths(url)
    metadata = {
        "url": url,
        "status": int(status or 200),
        "headers": _safe_headers(headers),
        "saved_at": time.time(),
    }
    token = f"{threading.get_ident()}-{time.time_ns()}"
    metadata_tmp = metadata_path.with_name(f"{metadata_path.name}.{token}.tmp")
    body_tmp = body_path.with_name(f"{body_path.name}.{token}.tmp")
    try:
        with _CACHE_LOCK:
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
            body_tmp.write_bytes(body)
            metadata_tmp.write_text(json.dumps(metadata, separators=(",", ":")), encoding="utf-8")
            body_tmp.replace(body_path)
            metadata_tmp.replace(metadata_path)
    except Exception:
        for path in (metadata_tmp, body_tmp):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass


def enable_session_only(stats: dict[str, object]) -> None:
    stats["session_only"] = True


def install_playwright_low_traffic(
    context,
    *,
    enabled: bool,
    static_cache: bool = True,
    cache_max_age: int = 7 * 24 * 60 * 60,
    cache_max_item_bytes: int = 8 * 1024 * 1024,
) -> dict[str, object]:
    stats: dict[str, object] = {
        "blocked": 0,
        "blocked_by_reason": {},
        "cache_hits": 0,
        "cache_misses": 0,
        "cache_saved_bytes": 0,
        "session_only": False,
    }
    if not enabled:
        return stats

    def handle(route) -> None:
        request = route.request
        reason = low_traffic_block_reason(
            request.url,
            request.resource_type,
            session_only=bool(stats.get("session_only")),
        )
        if reason:
            stats["blocked"] = int(stats.get("blocked") or 0) + 1
            reasons = stats["blocked_by_reason"]
            if isinstance(reasons, dict):
                reasons[reason] = int(reasons.get(reason) or 0) + 1
            try:
                route.abort("blockedbyclient")
            except Exception:
                route.abort()
            return

        if static_cache and _cacheable_asset(request.url, request.method, request.resource_type):
            cached = _read_cache(request.url, cache_max_age)
            if cached is not None:
                status, headers, body = cached
                route.fulfill(status=status, headers=headers, body=body)
                stats["cache_hits"] = int(stats.get("cache_hits") or 0) + 1
                stats["cache_saved_bytes"] = int(stats.get("cache_saved_bytes") or 0) + len(body)
                return
            stats["cache_misses"] = int(stats.get("cache_misses") or 0) + 1
            try:
                response = route.fetch()
                body = response.body()
                route.fulfill(response=response)
                if response.ok:
                    _write_cache(
                        request.url,
                        response.status,
                        response.headers,
                        body,
                        cache_max_item_bytes,
                    )
                return
            except Exception as exc:
                logger.debug("[Headless省流] 静态缓存回退直连：%s", exc)

        route.continue_()

    context.route("**/*", handle)
    return stats
