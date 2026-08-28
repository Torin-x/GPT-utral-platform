# -*- coding: utf-8 -*-
"""Complete a GCash checkout in one authenticated Roxy profile."""

from __future__ import annotations

import base64
import json
import logging
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from core import roxy_registration
from core.roxybrowser_client import RoxyBrowserClient
from core.subscription_status import (
    SubscriptionStatusError,
    is_plus_subscription,
    verify_subscription,
)


logger = logging.getLogger(__name__)

ProgressCallback = Callable[[str, str, dict[str, Any]], None]
CancelCallback = Callable[[], bool]
ProxyGetter = Callable[[], str]
ProxyRotator = Callable[[], str | None]

_ROTATABLE_SUBSCRIPTION_ERRORS = {
    "network_error",
    "http_502",
    "http_503",
    "http_504",
}


def _rotatable_subscription_error(exc: SubscriptionStatusError) -> bool:
    return (
        str(exc.error_code or "").strip().lower()
        in _ROTATABLE_SUBSCRIPTION_ERRORS
        or exc.status_code in {502, 503, 504}
    )


class GcashBrowserCheckoutError(RuntimeError):
    pass


def _cancelled(should_cancel: CancelCallback | None) -> bool:
    return bool(should_cancel and should_cancel())


def _wait_interruptibly(seconds: float, should_cancel: CancelCallback | None) -> None:
    deadline = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < deadline:
        if _cancelled(should_cancel):
            raise GcashBrowserCheckoutError("GCash browser checkout cancelled")
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


def _emit(
    callback: ProgressCallback | None,
    stage: str,
    message: str,
    **detail: Any,
) -> None:
    if callback:
        callback(stage, message, detail)


def _login_existing_account(
    driver,
    email: str,
    *,
    otp_provider=None,
    session_timeout: int = 120,
    password: str = "",
    totp_secret: str = "",
) -> dict[str, Any]:
    from core import roxy_codex_oauth

    login_kwargs = {
        "otp_provider": otp_provider,
        "session_timeout": session_timeout,
    }
    if password and totp_secret:
        login_kwargs.update(password=password, totp_secret=totp_secret)
    return roxy_codex_oauth.login_existing_chatgpt_account(
        driver,
        email,
        **login_kwargs,
    )


def _decode_access_token_identity(access_token: str) -> dict[str, str]:
    try:
        segment = str(access_token or "").split(".")[1]
        segment += "=" * ((4 - len(segment) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
    except Exception:
        return {"email": "", "account_id": ""}
    profile = claims.get("https://api.openai.com/profile")
    auth = claims.get("https://api.openai.com/auth")
    profile = profile if isinstance(profile, dict) else {}
    auth = auth if isinstance(auth, dict) else {}
    return {
        "email": str(profile.get("email") or "").strip(),
        "account_id": str(auth.get("chatgpt_account_id") or "").strip(),
    }


def _saved_auth_cookies(
    storage_state: dict[str, Any] | str | None,
    cookie_header: str,
    session_token: str,
) -> list[dict[str, Any]]:
    decoded_state: Any = storage_state
    if isinstance(decoded_state, str) and decoded_state.strip():
        try:
            decoded_state = json.loads(decoded_state)
        except (TypeError, ValueError):
            decoded_state = {}
    raw_cookies = (
        decoded_state.get("cookies") or []
        if isinstance(decoded_state, dict)
        else decoded_state if isinstance(decoded_state, list) else []
    )
    cookies: list[dict[str, Any]] = [
        dict(item) for item in raw_cookies if isinstance(item, dict)
    ]
    if not cookies and str(cookie_header or "").strip():
        raw_header = str(cookie_header or "").strip()
        if raw_header[:1] in {"{", "["}:
            try:
                decoded = json.loads(raw_header)
                if isinstance(decoded, dict):
                    decoded = decoded.get("cookies") or []
                if isinstance(decoded, list):
                    cookies = [dict(item) for item in decoded if isinstance(item, dict)]
            except (TypeError, ValueError):
                cookies = []
        if not cookies:
            for part in raw_header.split(";"):
                name, separator, value = part.strip().partition("=")
                if separator and name and value:
                    cookies.append({"name": name, "value": value})

    token_cookie_names = {
        "__Secure-next-auth.session-token",
        "__Secure-authjs.session-token",
    }
    normalized_session_token = str(session_token or "").strip()
    if normalized_session_token:
        cookies = [
            item
            for item in cookies
            if str(item.get("name") or "") not in token_cookie_names
            and not str(item.get("name") or "").startswith(
                "__Secure-next-auth.session-token."
            )
            and not str(item.get("name") or "").startswith(
                "__Secure-authjs.session-token."
            )
        ]
        cookies.append(
            {
                "name": "__Secure-next-auth.session-token",
                "value": normalized_session_token,
            }
        )

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for raw in cookies:
        name = str(raw.get("name") or "").strip()
        value = str(raw.get("value") or "")
        if not name or not value:
            continue
        domain = str(raw.get("domain") or "").strip()
        path = str(raw.get("path") or "/")
        key = (name, domain or "chatgpt.com", path)
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, Any] = {
            "name": name,
            "value": value,
            "path": path,
            "secure": bool(raw.get("secure", True)),
            "httpOnly": bool(raw.get("httpOnly")),
        }
        if domain:
            item["domain"] = domain
        else:
            item["url"] = "https://chatgpt.com/"
            item.pop("path", None)
        expires = raw.get("expires", raw.get("expiry"))
        try:
            expires_value = float(expires)
        except (TypeError, ValueError):
            expires_value = -1
        if expires_value > 0:
            item["expires"] = expires_value
        same_site = str(raw.get("sameSite") or "").strip().title()
        if same_site in {"Strict", "Lax", "None"}:
            item["sameSite"] = same_site
        normalized.append(item)
    return normalized


def _restore_saved_session(
    driver,
    email: str,
    *,
    expected_account_id: str,
    storage_state: dict[str, Any] | str | None,
    cookie_header: str,
    session_token: str,
    timeout: float,
) -> dict[str, Any]:
    cookies = _saved_auth_cookies(storage_state, cookie_header, session_token)
    if not cookies:
        raise GcashBrowserCheckoutError("No saved GCash browser session cookies")
    driver.execute_cdp_cmd("Network.enable", {})
    driver.execute_cdp_cmd("Network.setCookies", {"cookies": cookies})
    driver.get("https://chatgpt.com/")
    session = roxy_registration._fetch_chatgpt_session(
        driver,
        timeout=max(10, min(45, int(timeout))),
        auto_jump_wait=1,
    )
    access_token = str(session.get("accessToken") or "").strip()
    if not access_token:
        raise GcashBrowserCheckoutError("Saved GCash browser session returned no Access Token")
    identity = _decode_access_token_identity(access_token)
    user = session.get("user") if isinstance(session.get("user"), dict) else {}
    actual_email = str(user.get("email") or identity.get("email") or "").strip()
    actual_account_id = str(identity.get("account_id") or "").strip()
    if email and actual_email.lower() != str(email).strip().lower():
        raise GcashBrowserCheckoutError("Saved GCash browser session belongs to another email")
    if expected_account_id and actual_account_id != str(expected_account_id).strip():
        raise GcashBrowserCheckoutError("Saved GCash browser session belongs to another account")
    return session


def _open_checkout_in_new_tab(driver) -> str:
    """Keep the authenticated ChatGPT page open while loading GCash."""
    chatgpt_handle = str(driver.current_window_handle or "")
    if not chatgpt_handle:
        raise GcashBrowserCheckoutError("ChatGPT 登录标签页不存在")
    try:
        driver.switch_to.new_window("tab")
    except Exception:
        previous = set(driver.window_handles)
        driver.execute_script("window.open('about:blank', '_blank')")
        created = [handle for handle in driver.window_handles if handle not in previous]
        if not created:
            raise GcashBrowserCheckoutError("无法为 GCash 创建独立标签页")
        driver.switch_to.window(created[-1])
    return chatgpt_handle


def _show_logged_in_chatgpt(driver, chatgpt_handle: str) -> dict[str, Any]:
    """Focus the preserved ChatGPT tab and prove that it is authenticated."""
    if chatgpt_handle not in set(driver.window_handles):
        raise GcashBrowserCheckoutError("ChatGPT 登录标签页已经关闭")
    driver.switch_to.window(chatgpt_handle)
    driver.get("https://chatgpt.com/")
    session = roxy_registration._fetch_chatgpt_session(
        driver,
        timeout=45,
        auto_jump_wait=3,
    )
    if not str(session.get("accessToken") or "").strip():
        raise GcashBrowserCheckoutError("ChatGPT 页面已打开，但账号登录态未确认")
    return session


def _qr_page_state(driver) -> dict[str, Any]:
    return driver.execute_script(
        r"""
        const text = String(document.body?.innerText || '').replace(/\s+/g, ' ').trim();
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const media = [...document.querySelectorAll('canvas,img,svg')].filter(visible).map(el => {
          const r = el.getBoundingClientRect();
          return {tag:el.tagName, width:Math.round(r.width), height:Math.round(r.height)};
        });
        return {
          url: location.href,
          title: document.title,
          text: text.slice(0, 1200),
          media,
          width: window.innerWidth,
          height: window.innerHeight,
          scrollWidth: document.documentElement.scrollWidth,
          scrollHeight: document.documentElement.scrollHeight,
        };
        """
    ) or {}


def _wait_for_complete_qr_page(
    driver,
    timeout: float,
    should_cancel: CancelCallback | None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(10.0, float(timeout))
    stable_since = 0.0
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if _cancelled(should_cancel):
            raise GcashBrowserCheckoutError("GCash browser checkout cancelled")
        last = _qr_page_state(driver)
        text = str(last.get("text") or "").lower()
        url = str(last.get("url") or "").lower()
        media = [
            item
            for item in last.get("media") or []
            if int(item.get("width") or 0) >= 220
            and int(item.get("height") or 0) >= 220
        ]
        ready = (
            "gcash" in url
            and "scan the qr code with gcash app to continue" in text
            and bool(media)
        )
        if ready:
            if not stable_since:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= 2.0:
                return last
        else:
            stable_since = 0.0
        _wait_interruptibly(0.5, should_cancel)
    raise GcashBrowserCheckoutError(
        "GCash QR 页面未完整加载: " + json.dumps(last, ensure_ascii=False)[:800]
    )


def _capture_qr_screenshot(driver, target: Path) -> dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    width, height = 913, 734
    # Build the reference-format image from the QR element instead of saving
    # the whole browser viewport (which includes the GCash header/sidebar).
    data_url = driver.execute_script(
        r"""
        const visible = el => !!el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden'
          && getComputedStyle(el).display !== 'none';
        const nodes = [...document.querySelectorAll('canvas,img,svg')]
          .filter(visible)
          .map(el => ({el, rect: el.getBoundingClientRect()}))
          .filter(item => item.rect.width >= 220 && item.rect.height >= 220)
          .sort((a, b) => (b.rect.width * b.rect.height) - (a.rect.width * a.rect.height));
        const item = nodes[0];
        if (!item) return null;
        const source = item.el;
        let sourceUrl = '';
        if (source.tagName === 'CANVAS') {
          sourceUrl = source.toDataURL('image/png');
        } else if (source.tagName === 'IMG' && source.complete && source.naturalWidth) {
          const canvas = document.createElement('canvas');
          canvas.width = source.naturalWidth;
          canvas.height = source.naturalHeight;
          canvas.getContext('2d').drawImage(source, 0, 0);
          sourceUrl = canvas.toDataURL('image/png');
        } else if (source.tagName === 'SVG') {
          const serialized = new XMLSerializer().serializeToString(source);
          sourceUrl = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(serialized);
        }
        if (!sourceUrl) return null;
        return {sourceUrl, width: source.width || item.rect.width, height: source.height || item.rect.height};
        """,
    ) or {}

    source_url = str(data_url.get("sourceUrl") or "")
    if not source_url:
        raise GcashBrowserCheckoutError("GCash QR 元素无法转换为图片")

    data_url = driver.execute_async_script(
        r"""
        const sourceUrl = arguments[0];
        const done = arguments[arguments.length - 1];
        const image = new Image();
        image.onload = () => {
          const out = document.createElement('canvas');
          out.width = 913;
          out.height = 734;
          const ctx = out.getContext('2d');
          ctx.fillStyle = '#fff';
          ctx.fillRect(0, 0, out.width, out.height);
          ctx.fillStyle = '#0878f9';
          let fontSize = 38;
          do {
            ctx.font = `700 ${fontSize}px Arial, sans-serif`;
            fontSize -= 1;
          } while (ctx.measureText('Scan the QR code with GCash App to continue').width > 800 && fontSize > 20);
          ctx.font = `700 ${fontSize}px Arial, sans-serif`;
          ctx.textAlign = 'center';
          ctx.fillText('Scan the QR code with GCash App to continue', 453, 104);
          const side = 526;
          const x = 185;
          ctx.imageSmoothingEnabled = false;
          ctx.drawImage(image, x, 144, side, side);
          done(out.toDataURL('image/png'));
        };
        image.onerror = () => done('');
        image.src = sourceUrl;
        """,
        source_url,
    )
    encoded = str(data_url or "")
    if not encoded.startswith("data:image/png;base64,"):
        raise GcashBrowserCheckoutError("GCash QR 参考格式图片生成失败")
    try:
        payload = base64.b64decode(encoded.split(",", 1)[1], validate=True)
    except Exception as exc:
        raise GcashBrowserCheckoutError("GCash QR PNG 数据解码失败") from exc
    target.write_bytes(payload)
    if len(payload) < 10_000 or not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise GcashBrowserCheckoutError("GCash QR 截图文件不完整")
    try:
        actual_width, actual_height = struct.unpack(">II", payload[16:24])
    except Exception as exc:
        raise GcashBrowserCheckoutError("GCash QR PNG 尺寸读取失败") from exc
    if (actual_width, actual_height) != (width, height):
        raise GcashBrowserCheckoutError(
            f"GCash QR PNG 尺寸不符合要求: {actual_width}x{actual_height}"
        )
    return {"width": width, "height": height, "bytes": len(payload)}


def _wait_for_old_token_invalidation(
    access_token: str,
    *,
    proxy: str = "",
    proxy_getter: ProxyGetter | None = None,
    rotate_proxy: ProxyRotator | None = None,
    interval: float,
    timeout: float,
    progress: ProgressCallback | None,
    should_cancel: CancelCallback | None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(interval, timeout)
    attempts = 0
    last_plan = ""
    consecutive_proxy_errors = 0
    while time.monotonic() < deadline:
        attempt_started = time.monotonic()
        attempts += 1
        try:
            checked = verify_subscription(
                access_token,
                proxy=(proxy_getter() if proxy_getter else proxy),
                timeout=min(25.0, max(5.0, interval)),
            )
            consecutive_proxy_errors = 0
            last_plan = str(checked.get("plan") or "").strip().lower()
            _emit(
                progress,
                "gcash_payment_wait",
                f"旧 AT 仍有效，{int(interval)} 秒后继续检测",
                poll_attempt=attempts,
                plan=last_plan,
            )
        except SubscriptionStatusError as exc:
            if exc.error_code == "unauthorized" or exc.status_code == 401:
                return {
                    "invalidated": True,
                    "poll_attempts": attempts,
                    "reason": "unauthorized",
                }
            error_code = str(exc.error_code or "").strip().lower()
            if _rotatable_subscription_error(exc):
                consecutive_proxy_errors += 1
            else:
                consecutive_proxy_errors = 0
            _emit(
                progress,
                "gcash_payment_wait",
                "AT 检测遇到临时错误，将继续轮询",
                poll_attempt=attempts,
                error_code=exc.error_code,
            )
            if consecutive_proxy_errors >= 2 and rotate_proxy is not None:
                next_proxy = str(rotate_proxy() or "").strip()
                _emit(
                    progress,
                    (
                        "gcash_detection_proxy_rotated"
                        if next_proxy
                        else "gcash_detection_proxy_exhausted"
                    ),
                    (
                        "AT 检测代理已切换，继续轮询"
                        if next_proxy
                        else "AT 检测代理候选已用尽，继续使用当前代理"
                    ),
                    poll_attempt=attempts,
                    trigger_error=error_code,
                )
                consecutive_proxy_errors = 0
        _wait_interruptibly(
            max(0.0, float(interval) - (time.monotonic() - attempt_started)),
            should_cancel,
        )
    raise GcashBrowserCheckoutError(
        f"等待旧 AT 失效超时，最后套餐={last_plan or 'unknown'}，轮询次数={attempts}"
    )


def _chatgpt_session_refresh_url() -> str:
    """Return a same-origin URL that cannot reuse a cached ChatGPT document."""
    return f"https://chatgpt.com/?gcash_session_refresh={time.time_ns()}"


def _read_fresh_session(
    driver,
    old_token: str,
    *,
    timeout: float,
    should_cancel: CancelCallback | None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(30.0, timeout)
    last_token = ""
    while time.monotonic() < deadline:
        if _cancelled(should_cancel):
            raise GcashBrowserCheckoutError("GCash browser checkout cancelled")
        driver.get(_chatgpt_session_refresh_url())
        session = roxy_registration._fetch_chatgpt_session(
            driver,
            timeout=min(30, max(5, int(deadline - time.monotonic()))),
            auto_jump_wait=3,
        )
        last_token = str(session.get("accessToken") or "").strip()
        if last_token and last_token != old_token:
            return session
        _wait_interruptibly(3, should_cancel)
    raise GcashBrowserCheckoutError(
        "旧 AT 已失效，但浏览器 session 尚未签发新的 Access Token"
    )


def _wait_for_plus(
    access_token: str,
    *,
    proxy: str,
    timeout: float,
    should_cancel: CancelCallback | None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(15.0, timeout)
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if _cancelled(should_cancel):
            raise GcashBrowserCheckoutError("GCash browser checkout cancelled")
        try:
            last = verify_subscription(access_token, proxy=proxy, timeout=25)
            if is_plus_subscription(last):
                return last
        except SubscriptionStatusError as exc:
            if exc.error_code not in {
                "network_error",
                "http_403",
                "rate_limited",
                "http_500",
                "http_502",
                "http_503",
                "http_504",
            }:
                raise
        _wait_interruptibly(5, should_cancel)
    raise GcashBrowserCheckoutError(
        "新 AT 已取得，但 Plus 状态未在时限内确认: "
        + json.dumps(last, ensure_ascii=False)[:600]
    )


def _wait_for_fresh_plus_session(
    driver,
    old_token: str,
    *,
    proxy: str = "",
    proxy_getter: ProxyGetter | None = None,
    rotate_proxy: ProxyRotator | None = None,
    session_timeout: float,
    plus_timeout: float,
    progress: ProgressCallback | None,
    should_cancel: CancelCallback | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Wait for a browser-issued token that is actually accepted as Plus.

    Payment can invalidate the old AT before the browser session finishes its
    token rotation.  During that short window ``/api/auth/session`` may expose
    a token different from the old one that still returns 401, or may rotate
    once more shortly afterwards.  Keep reading the live browser session and
    probing the latest candidate instead of treating the first 401 as final.
    """
    session_deadline = time.monotonic() + max(30.0, float(session_timeout))
    plus_deadline: float | None = None
    latest_session: dict[str, Any] = {}
    latest_token = ""
    latest_subscription: dict[str, Any] = {}
    latest_error: SubscriptionStatusError | None = None
    refresh_attempts = 0
    verify_attempts = 0
    consecutive_proxy_errors = 0
    session_reads = 0
    empty_session_reads = 0
    old_token_reads = 0
    last_session_state = "not_read"
    last_session_keys: list[str] = []

    retryable_errors = {
        "unauthorized",
        "network_error",
        "http_403",
        "rate_limited",
        "http_500",
        "http_502",
        "http_503",
        "http_504",
    }

    while True:
        if _cancelled(should_cancel):
            raise GcashBrowserCheckoutError("GCash browser checkout cancelled")
        now = time.monotonic()
        deadline = plus_deadline if plus_deadline is not None else session_deadline
        if now >= deadline:
            break

        driver.get(_chatgpt_session_refresh_url())
        session = roxy_registration._fetch_chatgpt_session(
            driver,
            timeout=min(30, max(5, int(deadline - now))),
            auto_jump_wait=3,
        )
        session_reads += 1
        last_session_keys = sorted(str(key) for key in session.keys())
        candidate = str(session.get("accessToken") or "").strip()
        if not candidate:
            empty_session_reads += 1
            last_session_state = "empty_session"
        elif candidate == old_token:
            old_token_reads += 1
            last_session_state = "old_access_token"
        else:
            last_session_state = "new_access_token"
            if plus_deadline is None:
                plus_deadline = time.monotonic() + max(15.0, float(plus_timeout))
            latest_session = session
            if candidate != latest_token:
                latest_token = candidate
                refresh_attempts += 1
                _emit(
                    progress,
                    "gcash_plus_verify",
                    "已取得新 AT，正在确认 Plus",
                    session_refresh_attempt=refresh_attempts,
                )
            verify_attempts += 1
            try:
                latest_subscription = verify_subscription(
                    candidate,
                    proxy=(proxy_getter() if proxy_getter else proxy),
                    timeout=min(
                        25.0,
                        max(5.0, plus_deadline - time.monotonic()),
                    ),
                )
                latest_error = None
                consecutive_proxy_errors = 0
                if is_plus_subscription(latest_subscription):
                    return latest_session, latest_subscription
            except SubscriptionStatusError as exc:
                latest_error = exc
                if (
                    exc.error_code not in retryable_errors
                    and exc.status_code not in {401, 403, 429, 500, 502, 503, 504}
                ):
                    raise
                error_code = str(exc.error_code or "").strip().lower()
                unauthorized = error_code == "unauthorized" or exc.status_code == 401
                if unauthorized:
                    consecutive_proxy_errors = 0
                elif _rotatable_subscription_error(exc):
                    consecutive_proxy_errors += 1
                else:
                    consecutive_proxy_errors = 0
                _emit(
                    progress,
                    "gcash_session_refresh",
                    (
                        "新 AT 暂未生效，正在重新读取浏览器 session"
                        if unauthorized
                        else "新 AT 校验遇到临时错误，正在重试"
                    ),
                    error_code=exc.error_code,
                    session_refresh_attempt=refresh_attempts,
                    verify_attempt=verify_attempts,
                )
                if consecutive_proxy_errors >= 2 and rotate_proxy is not None:
                    next_proxy = str(rotate_proxy() or "").strip()
                    _emit(
                        progress,
                        (
                            "gcash_detection_proxy_rotated"
                            if next_proxy
                            else "gcash_detection_proxy_exhausted"
                        ),
                        (
                            "新 AT 检测代理已切换，继续验证 Plus"
                            if next_proxy
                            else "新 AT 检测代理候选已用尽，继续使用当前代理"
                        ),
                        verify_attempt=verify_attempts,
                        trigger_error=error_code,
                    )
                    consecutive_proxy_errors = 0
        _wait_interruptibly(5, should_cancel)

    if not latest_token:
        diagnostics = {
            "session_reads": session_reads,
            "empty_session_reads": empty_session_reads,
            "old_token_reads": old_token_reads,
            "last_session_state": last_session_state,
            "last_session_keys": last_session_keys,
        }
        _emit(
            progress,
            "gcash_session_refresh_timeout",
            "浏览器 session 刷新超时，未读取到新 AT",
            **diagnostics,
        )
        raise GcashBrowserCheckoutError(
            "旧 AT 已失效，但浏览器 session 尚未签发新的 Access Token: "
            + json.dumps(diagnostics, ensure_ascii=False, separators=(",", ":"))
        )
    if latest_error and (
        latest_error.error_code == "unauthorized" or latest_error.status_code == 401
    ):
        raise GcashBrowserCheckoutError(
            "浏览器已轮换新 AT，但新 AT 在等待时限内持续返回 401"
        )
    raise GcashBrowserCheckoutError(
        "新 AT 已取得，但 Plus 状态未在时限内确认: "
        + json.dumps(latest_subscription, ensure_ascii=False)[:600]
    )


def _session_material(driver, session: dict[str, Any]) -> dict[str, Any]:
    stored = roxy_registration._chatgpt_session_material(driver)
    return {
        "access_token": str(session.get("accessToken") or ""),
        "session": json.dumps(session, ensure_ascii=False, separators=(",", ":")),
        "session_token": str(stored.get("session_token") or ""),
        "cookies": str(stored.get("cookies") or ""),
        "storage_state": dict(stored.get("storage_state") or {}),
    }


def _verify_proxy_exit_with_retry(
    driver,
    expected_exit: dict[str, Any] | None,
    *,
    progress: ProgressCallback | None = None,
    should_cancel: CancelCallback | None = None,
    max_attempts: int = 3,
) -> dict[str, Any] | None:
    """Verify the browser exit without tearing down Roxy on the first mismatch.

    Roxy can briefly report the entry/proxy-chain IP while the profile is still
    warming up.  Keep the same browser alive and re-check before surfacing the
    error so a transient exit mismatch does not immediately close the profile.
    """
    if not expected_exit:
        return None
    attempts = max(1, min(int(max_attempts or 3), 6))
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        if should_cancel and should_cancel():
            raise RuntimeError("GCash Roxy login cancelled")
        try:
            return roxy_registration._verify_roxy_proxy_exit(
                driver,
                expected_exit,
                allow_rotating_network=True,
            )
        except Exception as exc:
            last_error = exc
            if attempt >= attempts:
                raise
            _emit(
                progress,
                "gcash_proxy_exit_retry",
                "Roxy 出口 IP 校验未通过，保留当前环境并重试",
                attempt=attempt,
                max_attempts=attempts,
                error=str(exc)[:240],
            )
            _wait_interruptibly(1.5 * attempt, should_cancel)
    raise last_error or RuntimeError("GCash Roxy proxy exit verification failed")


def _load_complete_qr_page_with_reload(
    driver,
    checkout_url: str,
    timeout: float,
    should_cancel: CancelCallback | None,
    progress: ProgressCallback | None,
) -> dict[str, Any]:
    """Load the same checkout twice in one profile before changing routes."""
    attempt_timeout = max(10.0, float(timeout) / 2.0)
    last_error: Exception | None = None
    for load_attempt in (1, 2):
        try:
            driver.get(checkout_url)
        except Exception as exc:
            try:
                state = _qr_page_state(driver)
            except Exception:
                state = {}
            if "gcash" not in str(state.get("url") or "").lower():
                last_error = GcashBrowserCheckoutError(
                    f"打开 GCash 链接失败: {type(exc).__name__}: {exc}"
                )
                if load_attempt >= 2:
                    raise last_error from exc
                _emit(
                    progress,
                    "gcash_qr_reload",
                    "GCash 页面打开失败，正在原浏览器环境重载",
                    load_attempt=load_attempt,
                    error_type=type(exc).__name__,
                )
                continue
        try:
            return _wait_for_complete_qr_page(
                driver,
                attempt_timeout,
                should_cancel,
            )
        except Exception as exc:
            if _cancelled(should_cancel):
                raise
            last_error = (
                exc
                if isinstance(exc, GcashBrowserCheckoutError)
                else GcashBrowserCheckoutError(
                    f"GCash 二维码页面状态读取失败: {type(exc).__name__}: {exc}"
                )
            )
            if load_attempt >= 2:
                if last_error is exc:
                    raise
                raise last_error from exc
            _emit(
                progress,
                "gcash_qr_reload",
                "GCash 二维码未完整加载，正在原浏览器环境重载",
                load_attempt=load_attempt,
                error_type=type(exc).__name__,
            )
    if last_error is not None:
        raise last_error
    raise GcashBrowserCheckoutError("GCash 二维码页面加载失败")


def _dispose_checkout_profile(
    client: RoxyBrowserClient,
    opened,
    driver,
    *,
    delete_profile: bool,
) -> None:
    if driver is not None:
        try:
            driver.quit()
        except Exception:
            pass
    if opened is not None:
        try:
            client.close_profile(opened.profile_id)
        except Exception:
            pass
        if delete_profile or bool(getattr(opened, "created_by_run", False)):
            try:
                client.delete_profile(opened.profile_id)
            except Exception:
                pass


def run_gcash_browser_login(
    *,
    email: str,
    old_access_token: str,
    registration_proxy: str,
    request_proxy: str,
    saved_session: str = "",
    saved_session_token: str = "",
    saved_cookies: str = "",
    saved_storage_state: dict[str, Any] | str | None = None,
    expected_account_id: str = "",
    password: str = "",
    totp_secret: str = "",
    saved_session_timeout: float = 25,
    session_timeout: float = 180,
    headless: bool = True,
    otp_provider=None,
    progress: ProgressCallback | None = None,
    should_cancel: CancelCallback | None = None,
) -> dict[str, Any]:
    """Log into ChatGPT and return the authenticated browser session material.

    GCash eligibility is checked by the caller before this operation starts.
    Keeping login separate lets the caller feed the authenticated AT/Cookie to
    link extraction, so extraction never runs with the pre-login credential.
    """
    if not email or not old_access_token:
        raise ValueError("GCash browser login requires email and old AT")
    if not registration_proxy:
        raise ValueError("GCash browser login requires a registration proxy")

    client = RoxyBrowserClient()
    opened = None
    driver = None
    preserve_profile = False
    try:
        _emit(progress, "gcash_browser_login", "正在创建 Roxy 环境并登录当前账号")
        expected_exit = None
        for preflight_attempt in range(1, 4):
            try:
                expected_exit = roxy_registration._preflight_proxy_exit(request_proxy)
                break
            except Exception:
                if preflight_attempt >= 3:
                    raise
                _emit(
                    progress,
                    "gcash_proxy_preflight_retry",
                    "GCash proxy preflight failed temporarily; retrying",
                    attempt=preflight_attempt,
                    max_attempts=3,
                )
                _wait_interruptibly(1.5 * preflight_attempt, should_cancel)
        opened = client.open_profile(
            proxy_url=registration_proxy,
            headless=bool(headless),
        )
        _emit(
            progress,
            "gcash_browser_login",
            "Roxy 环境已创建，正在登录当前账号",
            roxy_profile_id=str(opened.profile_id or ""),
            browser_visible=not bool(headless),
        )
        driver = roxy_registration._build_driver(opened)
        roxy_registration._center_browser_window(driver)
        driver.set_page_load_timeout(120)
        _verify_proxy_exit_with_retry(
            driver,
            expected_exit,
            progress=progress,
            should_cancel=should_cancel,
        )
        login_session: dict[str, Any] = {}
        restored = False
        if saved_session_token or saved_cookies or saved_storage_state:
            restore_timeout = max(10.0, min(45.0, float(saved_session_timeout)))
            try:
                driver.set_page_load_timeout(restore_timeout)
                login_session = _restore_saved_session(
                    driver,
                    email,
                    expected_account_id=expected_account_id,
                    storage_state=saved_storage_state,
                    cookie_header=saved_cookies,
                    session_token=saved_session_token,
                    timeout=restore_timeout,
                )
                restored = True
                _emit(
                    progress,
                    "gcash_browser_session_restored",
                    "旧 ChatGPT Session 恢复成功，已跳过 OTP 登录",
                    roxy_profile_id=str(opened.profile_id or ""),
                    login_confirmed=True,
                )
            except Exception as exc:
                _emit(
                    progress,
                    "gcash_browser_session_fallback",
                    "旧 ChatGPT Session 已失效，正在回退 OTP 登录",
                    error_type=type(exc).__name__,
                )
                try:
                    driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
                except Exception:
                    pass
            finally:
                driver.set_page_load_timeout(120)
        if not restored:
            login_session = _login_existing_account(
                driver,
                email,
                otp_provider=otp_provider,
                session_timeout=max(30, int(session_timeout)),
                password=password,
                totp_secret=totp_secret,
            )
        material = _session_material(driver, login_session)
        if not material["access_token"]:
            raise GcashBrowserCheckoutError("GCash 登录完成但没有取得 Access Token")
        _emit(
            progress,
            "gcash_browser_authenticated",
            "当前账号登录完成，已准备使用该登录态提链",
            roxy_profile_id=str(opened.profile_id or ""),
            login_confirmed=True,
            login_token_matches_old=(material["access_token"] == old_access_token),
            session_restored=restored,
        )
        preserve_profile = True
        return {
            "ok": True,
            "session_material": material,
            "roxy_profile_id": str(opened.profile_id or ""),
            "browser_connection": {
                "debugger_address": str(opened.debugger_address or ""),
                "webdriver_url": str(opened.webdriver_url or ""),
                "ws_endpoint": str(opened.ws_endpoint or ""),
            },
            "registration_proxy": registration_proxy,
            "profile_preserved": True,
        }
    finally:
        # Keep the authenticated Roxy browser and its ChatGPT tab alive while
        # the caller performs link extraction. The checkout operation reopens
        # this profile and closes it after the QR/payment flow finishes.
        if driver is not None and not preserve_profile:
            try:
                driver.quit()
            except Exception:
                pass
        if opened is not None and not preserve_profile:
            client.close_profile(opened.profile_id)
            if opened.created_by_run:
                client.delete_profile(opened.profile_id)


def run_gcash_browser_checkout(
    *,
    email: str,
    old_access_token: str,
    checkout_url: str,
    registration_proxy: str,
    registration_proxies: list[str] | None = None,
    request_proxy: str,
    request_proxy_getter: ProxyGetter | None = None,
    rotate_request_proxy: ProxyRotator | None = None,
    select_request_proxy: Callable[[str], str] | None = None,
    screenshot_path: str,
    profile_id: str = "",
    browser_connection: dict[str, Any] | None = None,
    saved_session: str = "",
    saved_session_token: str = "",
    saved_cookies: str = "",
    saved_storage_state: dict[str, Any] | str | None = None,
    expected_account_id: str = "",
    password: str = "",
    totp_secret: str = "",
    saved_session_timeout: float = 25,
    poll_interval: float = 10,
    payment_timeout: float = 3600,
    qr_timeout: float = 120,
    session_timeout: float = 180,
    plus_timeout: float = 180,
    headless: bool = True,
    otp_provider=None,
    progress: ProgressCallback | None = None,
    should_cancel: CancelCallback | None = None,
) -> dict[str, Any]:
    if not email or not old_access_token or not checkout_url:
        raise ValueError("GCash browser checkout requires email, old AT, and checkout URL")
    if not registration_proxy:
        raise ValueError("GCash browser checkout requires a registration proxy")

    proxy_candidates: list[str] = []
    for candidate in [registration_proxy, *(registration_proxies or [])]:
        candidate = str(candidate or "").strip()
        if candidate and candidate not in proxy_candidates:
            proxy_candidates.append(candidate)

    client = RoxyBrowserClient()
    opened = None
    driver = None
    active_registration_proxy = proxy_candidates[0]
    active_request_proxy = str(request_proxy or "").strip()
    try:
        _emit(progress, "gcash_browser_login", "正在创建 Roxy 环境并登录当前账号")
        def preflight_request_route(proxy_url: str):
            for preflight_attempt in range(1, 4):
                try:
                    return roxy_registration._preflight_proxy_exit(proxy_url)
                except Exception:
                    if preflight_attempt >= 3:
                        raise
                    _emit(
                        progress,
                        "gcash_proxy_preflight_retry",
                        "GCash proxy preflight failed temporarily; retrying",
                        attempt=preflight_attempt,
                        max_attempts=3,
                    )
                    _wait_interruptibly(1.5 * preflight_attempt, should_cancel)
            return None

        expected_exit = preflight_request_route(active_request_proxy)
        connection = dict(browser_connection or {})
        debugger_address = str(connection.get("debugger_address") or "").strip()
        webdriver_url = str(connection.get("webdriver_url") or "").strip()
        if profile_id and (debugger_address or webdriver_url):
            opened = SimpleNamespace(
                profile_id=profile_id,
                raw={},
                debugger_address=debugger_address or None,
                webdriver_url=webdriver_url or None,
                ws_endpoint=str(connection.get("ws_endpoint") or "").strip() or None,
                created_by_run=False,
                proxy_url=active_registration_proxy,
            )
        else:
            opened = (
                client.reopen_profile(profile_id, headless=bool(headless))
                if profile_id
                else client.open_profile(
                    proxy_url=active_registration_proxy,
                    headless=bool(headless),
                )
            )
        _emit(
            progress,
            "gcash_browser_login",
            "Roxy 环境已创建，正在登录当前账号",
            roxy_profile_id=str(opened.profile_id or ""),
            browser_visible=not bool(headless),
            browser_reused_without_reopen=bool(
                profile_id and (debugger_address or webdriver_url)
            ),
        )
        driver = roxy_registration._build_driver(opened)
        roxy_registration._center_browser_window(driver)
        driver.set_page_load_timeout(120)
        _verify_proxy_exit_with_retry(
            driver,
            expected_exit,
            progress=progress,
            should_cancel=should_cancel,
        )
        if profile_id:
            login_session = _show_logged_in_chatgpt(
                driver,
                str(driver.current_window_handle or ""),
            )
        elif saved_session_token or saved_cookies or saved_storage_state:
            restore_timeout = max(10.0, min(45.0, float(saved_session_timeout)))
            session_restored = False
            driver.set_page_load_timeout(restore_timeout)
            try:
                try:
                    login_session = _restore_saved_session(
                        driver,
                        email,
                        expected_account_id=expected_account_id,
                        storage_state=saved_storage_state,
                        cookie_header=saved_cookies,
                        session_token=saved_session_token,
                        timeout=restore_timeout,
                    )
                    session_restored = True
                except Exception as restore_error:
                    _emit(
                        progress,
                        "gcash_browser_session_fallback",
                        "原有 ChatGPT Session 已失效，正在复用 Codex 补跑登录流程",
                        error_type=type(restore_error).__name__,
                        uses_totp=bool(password and totp_secret),
                    )
                    login_session = _login_existing_account(
                        driver,
                        email,
                        otp_provider=otp_provider,
                        session_timeout=max(30, int(session_timeout)),
                        password=password,
                        totp_secret=totp_secret,
                    )
            finally:
                driver.set_page_load_timeout(120)
            if session_restored:
                _emit(
                    progress,
                    "gcash_browser_session_restored",
                    "已恢复账号原有 ChatGPT Session，正在打开 GCash 链接",
                    roxy_profile_id=str(opened.profile_id or ""),
                    login_confirmed=True,
                )
        else:
            login_session = _login_existing_account(
                driver,
                email,
                otp_provider=otp_provider,
                session_timeout=max(30, int(session_timeout)),
                password=password,
                totp_secret=totp_secret,
            )
        _emit(
            progress,
            "gcash_browser_open",
            (
                "已恢复提链前保持的登录态，正在同一浏览器打开 GCash 链接"
                if profile_id
                else "当前账号登录完成，正在同一浏览器打开 GCash 链接"
            ),
            login_token_matches_old=(
                str(login_session.get("accessToken") or "").strip() == old_access_token
            ),
        )
        restore_session_token = str(saved_session_token or "").strip()
        restore_cookies = str(saved_cookies or "").strip()
        restore_storage_state = saved_storage_state or {}
        if not restore_session_token and not restore_cookies and not restore_storage_state:
            captured_material = _session_material(driver, login_session)
            restore_session_token = str(
                captured_material.get("session_token") or ""
            ).strip()
            restore_cookies = str(captured_material.get("cookies") or "").strip()
            restore_storage_state = captured_material.get("storage_state") or {}

        chatgpt_handle = _open_checkout_in_new_tab(driver)
        try:
            page = _load_complete_qr_page_with_reload(
                driver,
                checkout_url,
                qr_timeout,
                should_cancel,
                progress,
            )
        except GcashBrowserCheckoutError as initial_qr_error:
            if _cancelled(should_cancel) or len(proxy_candidates) <= 1:
                raise
            _emit(
                progress,
                "gcash_qr_profile_rebuild",
                "原浏览器环境重载后二维码仍不完整，正在切换备用注册代理",
                registration_proxy_index=0,
                error_type=type(initial_qr_error).__name__,
            )
            _dispose_checkout_profile(
                client,
                opened,
                driver,
                delete_profile=True,
            )
            opened = None
            driver = None
            last_qr_error: Exception = initial_qr_error
            page = {}
            for proxy_index, backup_proxy in enumerate(proxy_candidates[1:], start=1):
                try:
                    active_registration_proxy = backup_proxy
                    active_request_proxy = (
                        select_request_proxy(backup_proxy)
                        if select_request_proxy is not None
                        else backup_proxy
                    )
                    expected_exit = preflight_request_route(active_request_proxy)
                    _emit(
                        progress,
                        "gcash_qr_profile_rebuild",
                        "正在备用注册代理上恢复登录 Session 和原 checkout",
                        registration_proxy_index=proxy_index,
                    )
                    opened = client.open_profile(
                        proxy_url=backup_proxy,
                        headless=bool(headless),
                    )
                    driver = roxy_registration._build_driver(opened)
                    roxy_registration._center_browser_window(driver)
                    driver.set_page_load_timeout(120)
                    roxy_registration._verify_roxy_proxy_exit(
                        driver,
                        expected_exit,
                        allow_rotating_network=True,
                    )
                    try:
                        login_session = _restore_saved_session(
                            driver,
                            email,
                            expected_account_id=expected_account_id,
                            storage_state=restore_storage_state,
                            cookie_header=restore_cookies,
                            session_token=restore_session_token,
                            timeout=max(10.0, min(45.0, float(saved_session_timeout))),
                        )
                        session_restored = True
                    except Exception as restore_error:
                        _emit(
                            progress,
                            "gcash_browser_session_fallback",
                            "备用浏览器环境恢复 Session 失败，正在重新确认登录",
                            registration_proxy_index=proxy_index,
                            error_type=type(restore_error).__name__,
                        )
                        login_session = _login_existing_account(
                            driver,
                            email,
                            otp_provider=otp_provider,
                            session_timeout=max(30, int(session_timeout)),
                            password=password,
                            totp_secret=totp_secret,
                        )
                        session_restored = False
                    chatgpt_handle = _open_checkout_in_new_tab(driver)
                    page = _load_complete_qr_page_with_reload(
                        driver,
                        checkout_url,
                        qr_timeout,
                        should_cancel,
                        progress,
                    )
                    _emit(
                        progress,
                        "gcash_qr_profile_recovered",
                        "备用注册代理已恢复原 checkout 的完整二维码",
                        registration_proxy_index=proxy_index,
                        session_restored=session_restored,
                        roxy_profile_id=str(opened.profile_id or ""),
                    )
                    break
                except Exception as backup_error:
                    if _cancelled(should_cancel):
                        raise
                    last_qr_error = backup_error
                    _emit(
                        progress,
                        "gcash_qr_profile_retry",
                        "备用注册代理未恢复二维码，继续下一候选",
                        registration_proxy_index=proxy_index,
                        error_type=type(backup_error).__name__,
                    )
                    _dispose_checkout_profile(
                        client,
                        opened,
                        driver,
                        delete_profile=True,
                    )
                    opened = None
                    driver = None
            if driver is None or not page:
                raise GcashBrowserCheckoutError(
                    "GCash 预留注册代理均未恢复完整二维码页面"
                ) from last_qr_error
        image = _capture_qr_screenshot(driver, Path(screenshot_path))
        visible_session = _show_logged_in_chatgpt(driver, chatgpt_handle)
        _emit(
            progress,
            "gcash_qr_captured",
            "完整 GCash 二维码已保存，浏览器已切回当前账号的 ChatGPT 登录态",
            **image,
            browser_page="chatgpt_logged_in",
            login_confirmed=True,
            login_token_matches_old=(
                str(visible_session.get("accessToken") or "").strip()
                == old_access_token
            ),
        )
        payment_access_token = str(login_session.get("accessToken") or "").strip()
        if not payment_access_token:
            payment_access_token = old_access_token
        invalidation = _wait_for_old_token_invalidation(
            payment_access_token,
            proxy=active_request_proxy,
            proxy_getter=request_proxy_getter,
            rotate_proxy=rotate_request_proxy,
            interval=max(1.0, float(poll_interval)),
            timeout=max(10.0, float(payment_timeout)),
            progress=progress,
            should_cancel=should_cancel,
        )
        _emit(
            progress,
            "gcash_session_refresh",
            "旧 AT 已失效，正在从当前登录浏览器读取新 session",
            **invalidation,
        )
        fresh_session, subscription = _wait_for_fresh_plus_session(
            driver,
            payment_access_token,
            proxy=active_request_proxy,
            proxy_getter=request_proxy_getter,
            rotate_proxy=rotate_request_proxy,
            session_timeout=session_timeout,
            plus_timeout=plus_timeout,
            progress=progress,
            should_cancel=should_cancel,
        )
        material = _session_material(driver, fresh_session)
        _emit(progress, "gcash_browser_done", "Plus 已确认，正在保存新 AT/Session")
        return {
            "ok": True,
            "qr_page": {
                "url": str(page.get("url") or ""),
                "title": str(page.get("title") or ""),
            },
            "qr_image": image,
            "old_token": invalidation,
            "session_material": material,
            "subscription": subscription,
            "roxy_profile_id": str(opened.profile_id or ""),
            "registration_proxy": active_registration_proxy,
        }
    finally:
        _dispose_checkout_profile(
            client,
            opened,
            driver,
            delete_profile=bool(profile_id),
        )
