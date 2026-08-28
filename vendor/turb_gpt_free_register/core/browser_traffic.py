# -*- coding: utf-8 -*-
"""Playwright request filtering and persistent static-asset caching."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import threading
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)

ROXY_TRAFFIC_BUDGET_BYTES = 3 * 1024 * 1024
_DEFAULT_CACHE_REFRESH_BUDGET_BYTES = 256 * 1024
_DEFAULT_CACHE_REFRESH_MAX_ITEM_BYTES = 64 * 1024
_DEFAULT_CACHE_REFRESH_RATE = 0.12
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

_ROXY_LOW_TRAFFIC_URL_PATTERNS = (
    # Product analytics is not required for the email/OTP flow. Security
    # telemetry such as Sentinel is intentionally not included here.
    "*://*.browser-intake-datadoghq.com/*",
    "*://*.statsigapi.net/*",
    "*://*.featuregates.org/*",
    "*://*.segment.io/*",
    "*://*.segment.com/*",
    "*://*.sentry.io/*",
    "*://auth.openai.com/awe/api/v2/rum*",
    "*://www.googletagmanager.com/*",
    "*://www.googleadservices.com/*",
    "*://*.doubleclick.net/*",
    "*://connect.facebook.net/*",
    "*://bat.bing.com/*",
    "*://analytics.tiktok.com/*",
    "*://snap.licdn.com/*",
    "*://www.redditstatic.com/*",
    # Social-login providers are optional in the email/OTP registration flow.
    "*://accounts.google.com/*",
    "*://appleid.apple.com/*",
    "*://login.microsoftonline.com/*",
)

_ROXY_STATIC_HOSTS = (
    "auth.openai.com",
    "chatgpt.com",
    "www.chatgpt.com",
    "cdn.openai.com",
    "oaistatic.com",
    "*.oaistatic.com",
)

_ROXY_HEAVY_EXTENSIONS = (
    "png", "jpg", "jpeg", "gif", "webp", "avif", "ico",
    "woff", "woff2", "ttf", "otf", "eot",
    "mp3", "mp4", "webm", "ogg", "wav", "avi", "mov",
)

_ROXY_SESSION_ONLY_URL_PATTERNS = (
    # The OAuth callback and /api/auth/session remain allowed.  These patterns
    # only stop the post-auth ChatGPT application shell from downloading after
    # the account is already created.
    "*://chatgpt.com/_next/static/*",
    "*://www.chatgpt.com/_next/static/*",
    "*://chatgpt.com/cdn/assets/*",
    "*://www.chatgpt.com/cdn/assets/*",
    "*://chatgpt.com/assets/*",
    "*://www.chatgpt.com/assets/*",
    "*://chatgpt.com/*.png*",
    "*://chatgpt.com/*.jpg*",
    "*://chatgpt.com/*.jpeg*",
    "*://chatgpt.com/*.gif*",
    "*://chatgpt.com/*.webp*",
    "*://chatgpt.com/*.avif*",
    "*://chatgpt.com/*.mp4*",
    "*://chatgpt.com/*.webm*",
)


def roxy_low_traffic_url_patterns() -> list[str]:
    """Return conservative CDP URL blocks for a Selenium fingerprint profile.

    Roxy exposes CDP but not Playwright's per-request route callback, so its
    rules must be expressible as URL patterns.  Heavy assets are restricted to
    first-party static hosts; Cloudflare, Arkose, hCaptcha, reCAPTCHA and
    Sentinel hosts are deliberately untouched.
    """

    patterns = list(_ROXY_LOW_TRAFFIC_URL_PATTERNS)
    for host in _ROXY_STATIC_HOSTS:
        for extension in _ROXY_HEAVY_EXTENSIONS:
            patterns.append(f"*://{host}/*.{extension}*")
    return patterns


def install_selenium_low_traffic(driver, *, enabled: bool) -> dict[str, object]:
    """Install conservative low-traffic rules through Selenium's CDP bridge."""

    stats: dict[str, object] = {"enabled": False, "patterns": 0}
    if not enabled:
        return stats

    patterns = roxy_low_traffic_url_patterns()
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        # Preserve the browser cache between navigations.  This is intentionally
        # separate from the request blocklist so normal security and telemetry
        # requests still run with the browser's expected network behavior.
        driver.execute_cdp_cmd("Network.setCacheDisabled", {"cacheDisabled": False})
        driver.execute_cdp_cmd("Network.setBypassServiceWorker", {"bypass": False})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": patterns})
    except Exception as exc:
        # Traffic reduction is an optimization.  Older Roxy WebDriver builds
        # without a CDP bridge must still be able to complete registration.
        stats["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return stats
    stats.update(enabled=True, patterns=len(patterns))
    return stats


def install_selenium_session_only(driver) -> dict[str, object]:
    """Reduce post-auth page noise after account creation is confirmed."""

    stats: dict[str, object] = {"enabled": False, "patterns": 0}
    # Network.setBlockedURLs replaces the existing list. Keep the initial
    # low-traffic rules active when tightening the post-auth policy.
    patterns = list(dict.fromkeys([
        *roxy_low_traffic_url_patterns(),
        *_ROXY_SESSION_ONLY_URL_PATTERNS,
    ]))
    try:
        driver.execute_cdp_cmd("Network.enable", {})
        driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": patterns})
    except Exception as exc:
        stats["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return stats
    stats.update(enabled=True, patterns=len(patterns))
    return stats


def install_selenium_static_cache(
    driver,
    *,
    enabled: bool,
    cache_max_age: int = 7 * 24 * 60 * 60,
    cache_max_item_bytes: int = 8 * 1024 * 1024,
    cache_refresh_budget_bytes: int = _DEFAULT_CACHE_REFRESH_BUDGET_BYTES,
    cache_refresh_max_item_bytes: int = _DEFAULT_CACHE_REFRESH_MAX_ITEM_BYTES,
    cache_refresh_rate: float = _DEFAULT_CACHE_REFRESH_RATE,
) -> dict[str, object]:
    """Reuse only public first-party JS/CSS through Selenium DevTools.

    Unlike a shared Chrome disk cache, this never exposes API documents or
    account storage across disposable Roxy profiles. Cache writes remain
    process-safe through the same atomic store used by the Playwright flow.
    """

    stats: dict[str, object] = {
        "enabled": False,
        "cache_hits": 0,
        "cache_misses": 0,
        "cache_saved_bytes": 0,
        "cache_refreshes": 0,
        "cache_refresh_bytes_planned": 0,
        "cache_refresh_budget_bytes": max(0, int(cache_refresh_budget_bytes)),
        "cache_refresh_salt": secrets.token_hex(16),
    }
    if not enabled:
        return stats
    try:
        # Fetch and Network use different request-id namespaces. Correlate
        # fulfilled cache responses by URL so their synthetic bytes are not
        # charged as network traffic.
        cache_urls = getattr(driver, "_roxy_static_cache_fulfilled_urls", None)
        if not isinstance(cache_urls, dict):
            cache_urls = {}
            setattr(driver, "_roxy_static_cache_fulfilled_urls", cache_urls)
        devtools, connection = driver.start_devtools()
        fetch = devtools.fetch
        network = devtools.network

        def on_paused(event) -> None:
            request = event.request
            url = str(getattr(request, "url", "") or "")
            method = str(getattr(request, "method", "GET") or "GET")
            resource_type = str(getattr(getattr(event, "resource_type", ""), "value", "") or "")
            response_status = getattr(event, "response_status_code", None)
            try:
                if response_status is None:
                    if not _cacheable_asset(url, method, resource_type):
                        connection.execute(fetch.continue_request(event.request_id))
                        return
                    cached = _read_cache(url, cache_max_age)
                    if cached is not None:
                        status, headers, body = cached
                        if _should_refresh_cached_asset(
                            url,
                            len(body),
                            stats,
                            refresh_budget_bytes=cache_refresh_budget_bytes,
                            refresh_max_item_bytes=cache_refresh_max_item_bytes,
                            refresh_rate=cache_refresh_rate,
                        ):
                            stats["cache_refreshes"] = int(stats["cache_refreshes"]) + 1
                            stats["cache_refresh_bytes_planned"] = (
                                int(stats["cache_refresh_bytes_planned"]) + len(body)
                            )
                            # Let a small, bounded and session-varying subset use
                            # Chrome's normal network path. This prevents every
                            # disposable profile from presenting an identical
                            # 100%-warm shared-cache pattern while keeping large
                            # bundles cached and traffic predictable.
                            connection.execute(fetch.continue_request(
                                event.request_id,
                                intercept_response=True,
                            ))
                            return
                        response_headers = [
                            fetch.HeaderEntry(name=str(key), value=str(value))
                            for key, value in headers.items()
                        ]
                        connection.execute(fetch.fulfill_request(
                            event.request_id,
                            response_code=status,
                            response_headers=response_headers,
                            body=base64.b64encode(body).decode("ascii"),
                        ))
                        cache_urls[url] = int(cache_urls.get(url) or 0) + 1
                        stats["cache_hits"] = int(stats["cache_hits"]) + 1
                        stats["cache_saved_bytes"] = int(stats["cache_saved_bytes"]) + len(body)
                        return
                    stats["cache_misses"] = int(stats["cache_misses"]) + 1
                    connection.execute(fetch.continue_request(
                        event.request_id,
                        intercept_response=True,
                    ))
                    return

                if 200 <= int(response_status) < 300 and _cacheable_asset(url, method, resource_type):
                    body_text, is_base64 = connection.execute(fetch.get_response_body(event.request_id))
                    body = base64.b64decode(body_text) if is_base64 else str(body_text).encode("utf-8")
                    headers = {
                        str(getattr(item, "name", "")): str(getattr(item, "value", ""))
                        for item in (getattr(event, "response_headers", None) or [])
                        if str(getattr(item, "name", ""))
                    }
                    _write_cache(url, int(response_status), headers, body, cache_max_item_bytes)
                connection.execute(fetch.continue_response(event.request_id))
            except Exception as exc:
                logger.debug("[Roxy low traffic] static cache callback failed: %s", exc)
                try:
                    if response_status is None:
                        connection.execute(fetch.continue_request(event.request_id))
                    else:
                        connection.execute(fetch.continue_response(event.request_id))
                except Exception:
                    pass

        connection.add_callback(fetch.RequestPaused, on_paused)
        patterns = [
            fetch.RequestPattern(
                url_pattern="*",
                resource_type=resource_type,
                request_stage=fetch.RequestStage.REQUEST,
            )
            for resource_type in (network.ResourceType.SCRIPT, network.ResourceType.STYLESHEET)
        ]
        connection.execute(fetch.enable(patterns=patterns))
        # Retain the DevTools connection and callback for the driver's lifetime.
        stats["connection"] = connection
        stats["callback"] = on_paused
        stats["enabled"] = True
    except Exception as exc:
        stats["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return stats


def install_selenium_traffic_meter(driver) -> dict[str, object]:
    """Measure compressed transfer bytes from Selenium performance logs."""

    stats: dict[str, object] = {
        "downloaded": 0,
        "logical_downloaded": 0,
        "cached_downloaded": 0,
        "uploaded": 0,
        "requests": 0,
        "network_requests": 0,
        "by_host": defaultdict(lambda: {"downloaded": 0, "uploaded": 0, "requests": 0}),
        "by_path": defaultdict(lambda: {"downloaded": 0, "uploaded": 0, "requests": 0}),
        "request_hosts": {},
        "request_urls": {},
    }
    if not callable(getattr(driver, "get_log", None)):
        stats["unsupported"] = True
        return stats
    original_get_log = driver.get_log
    # The traffic meter is installed before the static-cache interceptor in
    # the Roxy flow. Both components must retain the same mutable URL counter;
    # otherwise cache-fulfilled responses are incorrectly charged as network
    # downloads when the cache is installed later.
    cache_urls = getattr(driver, "_roxy_static_cache_fulfilled_urls", None)
    if not isinstance(cache_urls, dict):
        cache_urls = {}
        setattr(driver, "_roxy_static_cache_fulfilled_urls", cache_urls)
    stats["cache_urls"] = cache_urls

    def metered_get_log(log_type):
        entries = original_get_log(log_type)
        if str(log_type).lower() == "performance":
            _consume_selenium_traffic_entries(stats, entries)
        return entries

    driver.get_log = metered_get_log
    return stats


def _consume_selenium_traffic_entries(stats: dict[str, object], entries) -> None:
    request_hosts = stats.get("request_hosts")
    by_host = stats.get("by_host")
    by_path = stats.get("by_path")
    if not isinstance(request_hosts, dict) or not isinstance(by_host, dict) or not isinstance(by_path, dict):
        return
    for entry in entries if isinstance(entries, list) else []:
        try:
            envelope = json.loads(str(entry.get("message") or "{}"))
            event = envelope.get("message") or {}
            method = str(event.get("method") or "")
            params = event.get("params") or {}
            request_id = str(params.get("requestId") or "")
            if method == "Network.requestWillBeSent":
                request = params.get("request") or {}
                request_url = str(request.get("url") or "")
                host, _path = _url_parts(request_url)
                host = host or "unknown"
                path_key = f"{host}{_path or '/'}"
                request_hosts[request_id] = host
                stats["request_urls"][request_id] = request_url
                stats.setdefault("request_paths", {})[request_id] = path_key
                stats["requests"] = int(stats.get("requests") or 0) + 1
                stats["network_requests"] = int(stats.get("network_requests") or 0) + 1
                by_host[host]["requests"] += 1
            elif method == "Network.dataSent":
                uploaded = max(0, int(params.get("encodedDataLength") or 0))
                host = str(request_hosts.get(request_id, "unknown") or "unknown")
                path_key = str(stats.get("request_paths", {}).get(request_id) or f"{host}/")
                stats["uploaded"] = int(stats.get("uploaded") or 0) + uploaded
                by_host[host]["uploaded"] += uploaded
                by_path[path_key]["uploaded"] += uploaded
            elif method == "Network.loadingFinished":
                downloaded = max(0, int(params.get("encodedDataLength") or 0))
                host = str(request_hosts.pop(request_id, "unknown") or "unknown")
                path_key = str(stats.get("request_paths", {}).pop(request_id, "") or f"{host}/")
                stats["logical_downloaded"] = int(stats.get("logical_downloaded") or 0) + downloaded
                cache_urls = stats.get("cache_urls")
                request_urls = stats.get("request_urls")
                request_url = str(request_urls.pop(request_id, "") or "") if isinstance(request_urls, dict) else ""
                if isinstance(cache_urls, dict) and request_url and int(cache_urls.get(request_url) or 0) > 0:
                    stats["cached_downloaded"] = int(stats.get("cached_downloaded") or 0) + downloaded
                    stats["network_requests"] = max(0, int(stats.get("network_requests") or 0) - 1)
                    cache_urls[request_url] = int(cache_urls.get(request_url) or 0) - 1
                    if cache_urls[request_url] <= 0:
                        cache_urls.pop(request_url, None)
                else:
                    stats["downloaded"] = int(stats.get("downloaded") or 0) + downloaded
                    by_host[host]["downloaded"] += downloaded
                    by_path[path_key]["downloaded"] += downloaded
                by_path[path_key]["requests"] += 1
            elif method == "Network.loadingFailed":
                request_hosts.pop(request_id, None)
                stats.get("request_paths", {}).pop(request_id, None)
        except Exception:
            continue


def finalize_selenium_traffic_meter(driver, stats: dict[str, object]) -> dict[str, object]:
    """Drain remaining events and return a serializable traffic summary."""

    if not stats.get("unsupported"):
        try:
            driver.get_log("performance")
        except Exception:
            pass
    downloaded = int(stats.get("downloaded") or 0)
    uploaded_observed = int(stats.get("uploaded") or 0)
    return {
        "downloaded": downloaded,
        "logical_downloaded": int(stats.get("logical_downloaded") or 0),
        "cached_downloaded": int(stats.get("cached_downloaded") or 0),
        # Chrome performance logs expose response transfer size reliably, but
        # Network.dataSent is missing in some Roxy builds and double-counted in
        # others. Keep it as diagnostic evidence instead of charging it to the
        # primary traffic total.
        "uploaded": uploaded_observed,
        "uploaded_observed": uploaded_observed,
        "uploaded_reliable": False,
        "total": downloaded,
        "total_scope": "compressed_response_bytes",
        "measurement_note": "Upload bytes are diagnostic only; use proxy_traffic for billable duplex totals.",
        "requests": int(stats.get("requests") or 0),
        "network_requests": int(stats.get("network_requests") or 0),
        "by_host": {
            str(host): dict(values)
            for host, values in dict(stats.get("by_host") or {}).items()
        },
        "by_path": {
            str(path): dict(values)
            for path, values in dict(stats.get("by_path") or {}).items()
            if int(values.get("downloaded") or 0) or int(values.get("uploaded") or 0)
        },
    }


def traffic_budget_status(
    summary: dict[str, object],
    *,
    budget_bytes: int = ROXY_TRAFFIC_BUDGET_BYTES,
) -> dict[str, object]:
    total = max(0, int(summary.get("total") or summary.get("downloaded") or 0))
    budget = max(1, int(budget_bytes))
    return {
        "total": total,
        "budget": budget,
        "within_budget": total <= budget,
        "over_by": max(0, total - budget),
        "remaining": max(0, budget - total),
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

    if host == "auth.openai.com" and path.startswith("/awe/api/v2/rum"):
        return "telemetry"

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


def _should_refresh_cached_asset(
    url: str,
    body_size: int,
    stats: dict[str, object],
    *,
    refresh_budget_bytes: int,
    refresh_max_item_bytes: int,
    refresh_rate: float,
) -> bool:
    """Select a bounded subset of small cache hits for normal network loading.

    Selection is stable within one browser session but differs between
    sessions. Large bundles always remain cached, which caps the extra transfer
    caused by this cache-normalisation policy.
    """

    size = max(0, int(body_size or 0))
    budget = max(0, int(refresh_budget_bytes or 0))
    max_item = max(0, int(refresh_max_item_bytes or 0))
    planned = max(0, int(stats.get("cache_refresh_bytes_planned") or 0))
    rate = min(1.0, max(0.0, float(refresh_rate or 0.0)))
    if not size or not budget or not max_item or not rate:
        return False
    if size > max_item or planned + size > budget:
        return False
    salt = str(stats.get("cache_refresh_salt") or "")
    sample = int.from_bytes(
        hashlib.sha256(f"{salt}\0{url}".encode("utf-8")).digest()[:8],
        "big",
    ) / float(1 << 64)
    return sample < rate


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
    cache_url_counter: dict[str, int] | None = None,
    cache_max_age: int = 7 * 24 * 60 * 60,
    cache_max_item_bytes: int = 8 * 1024 * 1024,
    cache_refresh_budget_bytes: int = _DEFAULT_CACHE_REFRESH_BUDGET_BYTES,
    cache_refresh_max_item_bytes: int = _DEFAULT_CACHE_REFRESH_MAX_ITEM_BYTES,
    cache_refresh_rate: float = _DEFAULT_CACHE_REFRESH_RATE,
) -> dict[str, object]:
    stats: dict[str, object] = {
        "blocked": 0,
        "blocked_by_reason": {},
        "cache_hits": 0,
        "cache_misses": 0,
        "cache_saved_bytes": 0,
        "cache_refreshes": 0,
        "cache_refresh_bytes_planned": 0,
        "cache_refresh_budget_bytes": max(0, int(cache_refresh_budget_bytes)),
        "cache_refresh_salt": secrets.token_hex(16),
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
                if _should_refresh_cached_asset(
                    request.url,
                    len(body),
                    stats,
                    refresh_budget_bytes=cache_refresh_budget_bytes,
                    refresh_max_item_bytes=cache_refresh_max_item_bytes,
                    refresh_rate=cache_refresh_rate,
                ):
                    stats["cache_refreshes"] = int(stats["cache_refreshes"]) + 1
                    stats["cache_refresh_bytes_planned"] = (
                        int(stats["cache_refresh_bytes_planned"]) + len(body)
                    )
                    try:
                        response = route.fetch()
                        refreshed_body = response.body()
                        route.fulfill(response=response)
                        if response.ok:
                            _write_cache(
                                request.url,
                                response.status,
                                response.headers,
                                refreshed_body,
                                cache_max_item_bytes,
                            )
                        return
                    except Exception as exc:
                        logger.debug("[Headless low traffic] cache refresh fell back to shared copy: %s", exc)
                route.fulfill(status=status, headers=headers, body=body)
                if isinstance(cache_url_counter, dict):
                    cache_url_counter[request.url] = (
                        int(cache_url_counter.get(request.url) or 0) + 1
                    )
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
