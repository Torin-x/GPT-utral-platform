# -*- coding: utf-8 -*-
"""通过 RoxyBrowser 指纹浏览器 + Selenium 执行 ChatGPT 注册。"""
from __future__ import annotations

import json
import hashlib
import ipaddress
import logging
import random
import re
import socket
import string
import time
import uuid
from html import unescape
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests

from config import roxybrowser as _cfg
from config import proxy as _proxy_cfg
from config import twofa as _twofa_cfg
from core.account_export import save_account_data, setup_2fa_from_selenium
from core.browser_traffic import (
    finalize_selenium_traffic_meter,
    install_selenium_low_traffic,
    install_selenium_session_only,
    install_selenium_static_cache,
    install_selenium_traffic_meter,
    traffic_budget_status,
)
from core.email_provider import wait_for_otp, resolve_email_source
from core.humanize import delay as human_delay
from core.roxybrowser_client import RoxyBrowserClient, RoxyOpenResult

logger = logging.getLogger(__name__)


def _format_bytes(value: int) -> str:
    size = float(max(0, int(value or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


def _short_digest(value: object, length: int = 16) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[: max(8, int(length))]


def _collect_roxy_fingerprint_summary(driver, profile_id: str) -> dict[str, object]:
    """Capture a non-sensitive digest of the fingerprint visible to the page."""

    script = r"""
return (() => {
  const canvas = document.createElement('canvas');
  canvas.width = 240;
  canvas.height = 60;
  const ctx = canvas.getContext('2d');
  let canvasValue = '';
  if (ctx) {
    ctx.textBaseline = 'top';
    ctx.font = '16px Arial';
    ctx.fillStyle = '#f60';
    ctx.fillRect(12, 8, 90, 24);
    ctx.fillStyle = '#069';
    ctx.fillText('Roxy fingerprint check 0123456789', 4, 4);
    canvasValue = canvas.toDataURL();
  }
  let webglVendor = '';
  let webglRenderer = '';
  try {
    const glCanvas = document.createElement('canvas');
    const gl = glCanvas.getContext('webgl') || glCanvas.getContext('experimental-webgl');
    if (gl) {
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      if (ext) {
        webglVendor = String(gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) || '');
        webglRenderer = String(gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) || '');
      }
    }
  } catch (_) {}
  const uaData = navigator.userAgentData || {};
  return {
    userAgent: String(navigator.userAgent || ''),
    uaBrands: Array.isArray(uaData.brands) ? uaData.brands : [],
    uaMobile: Boolean(uaData.mobile),
    uaPlatform: String(uaData.platform || ''),
    platform: String(navigator.platform || ''),
    vendor: String(navigator.vendor || ''),
    language: String(navigator.language || ''),
    languages: Array.from(navigator.languages || []),
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
    hardwareConcurrency: Number(navigator.hardwareConcurrency || 0),
    deviceMemory: Number(navigator.deviceMemory || 0),
    maxTouchPoints: Number(navigator.maxTouchPoints || 0),
    screen: {
      width: Number(screen.width || 0), height: Number(screen.height || 0),
      availWidth: Number(screen.availWidth || 0), availHeight: Number(screen.availHeight || 0),
      colorDepth: Number(screen.colorDepth || 0), pixelDepth: Number(screen.pixelDepth || 0)
    },
    viewport: {width: Number(innerWidth || 0), height: Number(innerHeight || 0)},
    devicePixelRatio: Number(devicePixelRatio || 0),
    canvasValue,
    webglVendor,
    webglRenderer
  };
})();
"""
    try:
        raw = dict(driver.execute_script(script) or {})
    except Exception as exc:
        return {
            "profile_hash": _short_digest(str(profile_id or "")),
            "error": f"{type(exc).__name__}: {str(exc)[:120]}",
        }

    canvas_value = str(raw.pop("canvasValue", "") or "")
    raw["canvas_hash"] = _short_digest(canvas_value) if canvas_value else ""
    raw["fingerprint_hash"] = _short_digest(raw)
    raw["profile_hash"] = _short_digest(str(profile_id or ""))
    user_agent = str(raw.get("userAgent") or "")
    match = re.search(r"Chrome/(\d+)", user_agent)
    raw["ua_major"] = match.group(1) if match else ""
    return raw


def _enable_roxy_post_auth_low_traffic(driver) -> dict[str, object]:
    if not bool(getattr(_cfg, "ROXY_LOW_TRAFFIC", False)):
        return {"enabled": False, "patterns": 0}
    result = install_selenium_session_only(driver)
    if result.get("enabled"):
        logger.info(
            "[Roxy][low traffic] post-auth session-only mode enabled: patterns=%s; security and telemetry remain allowed",
            result.get("patterns", 0),
        )
    elif result.get("error"):
        logger.warning("[Roxy][low traffic] post-auth mode unavailable: %s", result["error"])
    return result


def _roxy_proxy_advertise_host() -> str:
    configured = str(getattr(_cfg, "ROXY_PROXY_CHAIN_ADVERTISE_HOST", "") or "").strip()
    if configured:
        return configured
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return str(probe.getsockname()[0] or "").strip()
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


class RoxyChallengeError(RuntimeError):
    """当前 Roxy Profile 被 Cloudflare 挑战阻断，需要换代理和新 Profile。"""


class RoxyProxyExitError(RoxyChallengeError):
    """The proxy exit could not be verified before loading the registration flow."""


def _is_stop_requested_error(exc: BaseException) -> bool:
    return type(exc).__name__ == "StopRequested" and type(exc).__module__ == "core.registration_service"


def _is_browser_session_lost(value) -> bool:
    if isinstance(value, dict):
        value = value.get("error") or value
    text = f"{type(value).__name__}: {value}".lower()
    markers = (
        "invalidsessionidexception",
        "invalid session id",
        "chrome not reachable",
        "not connected to devtools",
        "disconnected: unable to receive message from renderer",
        "timed out receiving message from renderer",
        "timeout receiving message from renderer",
        "no such window",
    )
    return any(marker in text for marker in markers)


def _cookie_value(driver, name: str) -> str:
    try:
        for cookie in driver.get_cookies():
            if str(cookie.get("name") or "") == name:
                return str(cookie.get("value") or "")
    except Exception:
        pass
    return ""


def _chatgpt_session_material(driver) -> dict:
    """Capture the live Selenium cookie jar before the Roxy profile is removed."""

    raw_cookies = [
        dict(item)
        for item in (driver.get_cookies() or [])
        if isinstance(item, dict)
        and str(item.get("name") or "").strip()
        and str(item.get("value") or "")
    ]
    cookies = []
    for raw in raw_cookies:
        cookie = {
            "name": str(raw.get("name") or "").strip(),
            "value": str(raw.get("value") or ""),
            "domain": str(raw.get("domain") or ".chatgpt.com").strip(),
            "path": str(raw.get("path") or "/"),
            "httpOnly": bool(raw.get("httpOnly")),
            "secure": bool(raw.get("secure", True)),
        }
        expiry = raw.get("expiry")
        if expiry not in (None, ""):
            try:
                cookie["expires"] = float(expiry)
            except (TypeError, ValueError):
                pass
        same_site = str(raw.get("sameSite") or "").strip().title()
        if same_site in {"Strict", "Lax", "None"}:
            cookie["sameSite"] = same_site
        cookies.append(cookie)

    session_token = next(
        (
            str(item.get("value") or "")
            for item in cookies
            if str(item.get("name") or "")
            in {
                "__Secure-next-auth.session-token",
                "__Secure-authjs.session-token",
            }
        ),
        "",
    )
    if not session_token:
        for prefix in (
            "__Secure-next-auth.session-token.",
            "__Secure-authjs.session-token.",
        ):
            chunks = sorted(
                (
                    (int(str(item.get("name") or "")[len(prefix):]), str(item.get("value") or ""))
                    for item in cookies
                    if str(item.get("name") or "").startswith(prefix)
                    and str(item.get("name") or "")[len(prefix):].isdigit()
                ),
                key=lambda item: item[0],
            )
            if chunks:
                session_token = "".join(value for _, value in chunks)
                break

    cookie_header = "; ".join(
        f"{item['name']}={item['value']}" for item in cookies
    )
    return {
        "storage_state": {"cookies": cookies, "origins": []},
        "session_token": session_token,
        "cookies": cookie_header,
    }


def _ensure_chatgpt_device_id(driver) -> str:
    device_id = _cookie_value(driver, "oai-did")
    if device_id:
        return device_id
    device_id = str(uuid.uuid4())
    try:
        driver.add_cookie({
            "name": "oai-did",
            "value": device_id,
            "domain": ".chatgpt.com",
            "path": "/",
            "secure": True,
            "sameSite": "Lax",
        })
    except Exception as exc:
        raise RoxyChallengeError(
            f"ChatGPT 注册会话无法写入 oai-did：{type(exc).__name__}: {str(exc)[:120]}"
        ) from exc
    return device_id


def _looks_like_cloudflare_payload(value: str) -> bool:
    text = str(value or "").lower()
    return any(marker in text for marker in (
        "challenges.cloudflare.com",
        "cdn-cgi/challenge-platform",
        "__cf_chl",
        "cf-chl-",
        "just a moment",
        "checking your browser",
        "performing security verification",
        "security verification",
    ))


def _response_diagnostic(result: dict) -> str:
    fields = []
    for key, label in (
        ("status", "status"),
        ("contentType", "content-type"),
        ("cfRay", "cf-ray"),
        ("url", "url"),
    ):
        value = str(result.get(key) or "").strip()
        if value:
            fields.append(f"{label}={value[:180]}")
    return " ".join(fields) or "response metadata unavailable"


def _fetch_chatgpt_csrf(driver) -> str:
    result = driver.execute_async_script(r"""
    const done = arguments[arguments.length - 1];
    fetch('/api/auth/csrf', {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      headers: {accept: 'application/json'},
    })
      .then(async response => ({
        status: response.status,
        url: response.url,
        contentType: response.headers.get('content-type') || '',
        cfRay: response.headers.get('cf-ray') || '',
        text: await response.text(),
      }))
      .then(done)
      .catch(error => done({error: String(error)}));
    """) or {}
    if result.get("error"):
        raise RoxyChallengeError(f"获取 ChatGPT CSRF 网络失败：{str(result['error'])[:180]}")

    body = str(result.get("text") or "")
    content_type = str(result.get("contentType") or "").lower()
    if "text/html" in content_type or _looks_like_cloudflare_payload(body):
        logger.warning(
            "%s[Cloudflare] CSRF 接口返回验证页：%s",
            _log_prefix(driver),
            _response_diagnostic(result),
        )
        driver.get("https://chatgpt.com/api/auth/csrf")
        _wait_for_cloudflare_exit(driver, "获取 ChatGPT CSRF")
        try:
            body = str(driver.find_element("tag name", "body").text or "").strip()
        except Exception:
            body = ""

    try:
        payload = json.loads(body)
    except Exception as exc:
        compact_body = re.sub(r"\s+", " ", body)[:160]
        raise RoxyChallengeError(
            f"ChatGPT CSRF 返回非 JSON：{_response_diagnostic(result)} body={compact_body}"
        ) from exc
    csrf_token = str(payload.get("csrfToken") or "") if isinstance(payload, dict) else ""
    if not csrf_token:
        csrf_cookie = _cookie_value(driver, "__Host-next-auth.csrf-token")
        csrf_token = unquote(csrf_cookie).split("|", 1)[0]
    if not csrf_token:
        raise RoxyChallengeError(f"ChatGPT CSRF 响应缺少 csrfToken：{_response_diagnostic(result)}")
    return csrf_token


def _post_chatgpt_signin(driver, email: str, csrf_token: str, device_id: str) -> dict:
    return driver.execute_async_script(r"""
    const email = arguments[0];
    const csrfToken = arguments[1];
    const deviceId = arguments[2];
    const done = arguments[arguments.length - 1];
    const query = new URLSearchParams({
      prompt: 'login',
      'ext-oai-did': deviceId,
      auth_session_logging_id: crypto.randomUUID(),
      'ext-passkey-client-capabilities': '0111',
      screen_hint: 'login_or_signup',
      login_hint: email,
    });
    const body = new URLSearchParams({
      callbackUrl: 'https://chatgpt.com/',
      csrfToken,
      json: 'true',
    });
    fetch('/api/auth/signin/openai?' + query.toString(), {
      method: 'POST',
      headers: {accept: '*/*', 'content-type': 'application/x-www-form-urlencoded'},
      body: body.toString(),
    })
      .then(async response => ({
        status: response.status,
        url: response.url,
        contentType: response.headers.get('content-type') || '',
        cfRay: response.headers.get('cf-ray') || '',
        text: await response.text(),
      }))
      .then(done)
      .catch(error => done({error: String(error)}));
    """, email, csrf_token, device_id) or {}


def _recover_chatgpt_signin_cloudflare(driver, response: dict, timeout: int | None = None) -> bool:
    """Keep the current Profile alive, wait for CF to settle, then retry signin."""
    wait_seconds = max(1, int(timeout if timeout is not None else getattr(_cfg, "ROXY_CHALLENGE_WAIT_SECONDS", 45)))
    response_body = str(response.get("text") or response.get("body") or "")
    challenge_url = _extract_cloudflare_challenge_url(response_body, base_url="https://chatgpt.com")
    try:
        if challenge_url:
            logger.warning(
                "%s[Cloudflare] signin POST 返回挑战页，保留当前 Profile 并打开挑战 URL，被动等待最多 %ss",
                _log_prefix(driver),
                wait_seconds,
            )
            driver.get(challenge_url)
            _wait_for_cloudflare_exit(driver, "ChatGPT signin 安全验证", timeout=wait_seconds)
        else:
            # Some managed-challenge responses do not expose a reusable URL.  Returning
            # to the same-origin page and pausing preserves the browser fingerprint,
            # cookies and proxy session instead of immediately burning a new Profile.
            driver.get("https://chatgpt.com/")
            _wait_for_cloudflare_exit(driver, "ChatGPT signin 403 后恢复", timeout=wait_seconds)
            passive_wait = min(wait_seconds, max(1, int(getattr(_cfg, "ROXY_SIGNIN_CF_RETRY_DELAY", 15) or 15)))
            logger.warning(
                "%s[Cloudflare] signin 响应未提供挑战 URL，保留当前 Profile 静置 %ss 后刷新 CSRF 重试",
                _log_prefix(driver),
                passive_wait,
            )
            end = time.time() + passive_wait
            while time.time() < end:
                _check_manual_stop()
                time.sleep(min(1.0, max(0.0, end - time.time())))

        driver.get("https://chatgpt.com/")
        _wait_for_cloudflare_exit(driver, "signin 重试前返回 ChatGPT", timeout=wait_seconds)
        return True
    except RoxyProxyExitError:
        force_cleanup = True
        logger.warning("[Roxy][proxy] current Profile exit verification failed; closing immediately")
        raise
    except RoxyChallengeError:
        raise
    except Exception as exc:
        logger.warning(
            "%s[Cloudflare] 当前 Profile 的 signin 恢复失败：%s: %s",
            _log_prefix(driver),
            type(exc).__name__,
            str(exc)[:180],
        )
        return False


def _open_chatgpt_signup_entry(driver, email: str) -> dict:
    """Use K12's proven ChatGPT session bootstrap inside the real Roxy browser."""
    driver.get("https://chatgpt.com/")
    _wait_for_cloudflare_exit(driver, "初始化 ChatGPT 注册会话")
    human_delay("navigate")

    device_id = _ensure_chatgpt_device_id(driver)
    same_profile_retries = max(0, int(getattr(_cfg, "ROXY_SIGNIN_CF_RETRIES", 2) or 0))
    result = {}
    for signin_attempt in range(1, same_profile_retries + 2):
        csrf_token = _fetch_chatgpt_csrf(driver)
        result = _post_chatgpt_signin(driver, email, csrf_token, device_id)

        response_text = str(result.get("text") or "") if isinstance(result, dict) else ""
        content_type = str(result.get("contentType") or "").lower() if isinstance(result, dict) else ""
        if "text/html" not in content_type and not _looks_like_cloudflare_payload(response_text):
            break

        logger.warning(
            "%s[Cloudflare] ChatGPT signin POST 被阻断：attempt=%s/%s %s",
            _log_prefix(driver),
            signin_attempt,
            same_profile_retries + 1,
            _response_diagnostic(result),
        )
        if signin_attempt > same_profile_retries:
            raise RoxyChallengeError(
                f"ChatGPT 注册入口返回 Cloudflare HTML，当前 Profile 内重试仍未放行：{_response_diagnostic(result)}"
            )
        if not _recover_chatgpt_signin_cloudflare(driver, result):
            raise RoxyChallengeError(
                f"ChatGPT 注册入口返回 Cloudflare HTML，当前 Profile 无法进入等待恢复：{_response_diagnostic(result)}"
            )

    status = int(result.get("status") or 0) if isinstance(result, dict) else 0
    response_text = str(result.get("text") or "") if isinstance(result, dict) else ""
    content_type = str(result.get("contentType") or "").lower() if isinstance(result, dict) else ""
    if "text/html" in content_type or _looks_like_cloudflare_payload(response_text):
        raise RoxyChallengeError(
            f"ChatGPT 注册入口返回 Cloudflare HTML：{_response_diagnostic(result)}"
        )
    try:
        payload = json.loads(response_text) if response_text else None
    except Exception:
        payload = None
    auth_url = str(payload.get("url") or "") if isinstance(payload, dict) else ""
    if status != 200 or not auth_url:
        error = str(result.get("error") or "missing authorize URL") if isinstance(result, dict) else "invalid response"
        compact_response = re.sub(r"\s+", " ", response_text)[:160]
        raise RoxyChallengeError(
            f"K12 风格注册入口初始化失败：{_response_diagnostic(result)} "
            f"error={error[:120]} body={compact_response}"
        )

    parsed = urlparse(auth_url)
    if parsed.scheme != "https" or parsed.hostname != "auth.openai.com":
        raise RuntimeError(
            f"K12 风格注册入口返回了非预期授权地址：{parsed.scheme}://{parsed.hostname or '-'}{parsed.path}"
        )

    driver.get(auth_url)
    _wait_for_cloudflare_exit(driver, "打开 OpenAI 注册授权页")
    human_delay("navigate")
    landing = urlparse(str(getattr(driver, "current_url", "") or auth_url))
    state = {
        "entry": "k12_chatgpt_signin",
        "signin_status": status,
        "landing_origin": f"{landing.scheme}://{landing.netloc}",
        "landing_path": landing.path,
        "oai_did": bool(_cookie_value(driver, "oai-did")),
    }
    logger.info(
        "[Roxy注册][入口] K12 会话初始化完成：status=%s landing=%s oai_did=%s",
        status,
        landing.path or "/",
        state["oai_did"],
    )
    return state


def _roxy_signup_entry_mode() -> str:
    raw = str(
        getattr(_cfg, "ROXY_SIGNUP_ENTRY_MODE", "k12_bootstrap")
        or "k12_bootstrap"
    ).strip().lower()
    aliases = {
        "browser": "ui",
        "visible_ui": "ui",
        "legacy": "k12_bootstrap",
        "protocol": "k12_bootstrap",
        "k12": "k12_bootstrap",
    }
    mode = aliases.get(raw, raw)
    if mode not in {"ui", "k12_bootstrap"}:
        raise RuntimeError(f"Unsupported Roxy signup entry mode: {raw}")
    return mode


def _click_visible_chatgpt_auth_entry(driver) -> str:
    """Click a rendered sign-up/login control when the welcome shell is shown."""
    from selenium.webdriver.common.by import By

    actions = driver.find_elements(
        By.CSS_SELECTOR,
        "button,a,[role='button'],input[type='button'],input[type='submit']",
    )
    signup_words = (
        "sign up", "signup", "create account", "get started", "注册", "註冊",
        "创建账户", "建立帳戶", "新規登録", "アカウントを作成", "회원가입",
        "가입", "สมัคร", "registrieren", "registrarse", "s'inscrire", "cadastrar",
    )
    login_words = (
        "log in", "login", "sign in", "登录", "登入", "ログイン", "로그인",
        "เข้าสู่ระบบ", "anmelden", "iniciar sesión", "se connecter", "entrar",
    )
    blocked_words = (
        "cookie", "privacy", "terms", "policy", "close", "dismiss", "slm=1",
    )
    ranked = []
    for index, element in enumerate(actions):
        try:
            if not element.is_displayed() or not element.is_enabled():
                continue
            text = " ".join(
                str(value or "")
                for value in (
                    element.text,
                    element.get_attribute("value"),
                    element.get_attribute("aria-label"),
                )
            ).strip().lower()
            attrs = " ".join(
                str(element.get_attribute(name) or "")
                for name in ("id", "name", "href", "data-testid", "data-test-id")
            ).lower()
            combined = f"{text} {attrs}"
            if any(word in combined for word in blocked_words):
                continue
            technical_signup = bool(re.search(r"sign.?up|register|create.?account", attrs))
            signup = technical_signup or any(word in text for word in signup_words)
            login = any(word in text for word in login_words) or bool(
                re.search(r"log.?in|sign.?in", attrs)
            )
            if signup or login:
                ranked.append((0 if signup else 1, index, element, "signup" if signup else "login"))
        except Exception:
            continue
    if not ranked:
        return ""
    _, _, target, kind = sorted(ranked, key=lambda item: (item[0], item[1]))[0]
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", target)
    target.click()
    return kind


def _open_chatgpt_signup_ui(driver) -> dict:
    """Open the visible ChatGPT auth page without synthesizing auth requests."""
    driver.get("https://chatgpt.com/auth/login")
    _wait_for_cloudflare_exit(driver, "打开 ChatGPT 可见注册页面")
    human_delay("navigate")
    clicked = ""
    try:
        if _find_visible_email_input_js(driver) is None:
            clicked = _click_visible_chatgpt_auth_entry(driver)
            if clicked:
                logger.info("[Roxy注册][入口] 已原生点击可见的 %s 控件", clicked)
                _wait_for_cloudflare_exit(driver, "点击 ChatGPT 可见注册控件后")
                human_delay("navigate")
    except Exception as exc:
        logger.info("[Roxy注册][入口] 可见入口控件未就绪，继续等待邮箱 UI：%s", str(exc)[:160])
    return {
        "entry": "visible_ui",
        "url": str(getattr(driver, "current_url", "") or ""),
        "clicked": clicked,
    }


def _auth_page_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        return {
          url: location.href,
          title: document.title,
          text: (document.body?.innerText || '').slice(0, 1600),
          links: [...document.querySelectorAll('a[href]')].slice(0, 20).map(el => el.href || '')
        };
        """) or {}
    except Exception as exc:
        try:
            current_url = str(driver.current_url or "")
        except Exception:
            current_url = ""
        return {"url": current_url, "error": f"{type(exc).__name__}: {exc}"}


def _is_cloudflare_challenge_state(state: dict) -> bool:
    haystack = " ".join(
        [str(state.get(key) or "") for key in ("url", "title", "text", "error")]
        + [str(item or "") for item in (state.get("links") or [])]
    ).lower()
    markers = (
        "challenges.cloudflare.com",
        "cdn-cgi/challenge-platform",
        "__cf_chl",
        "cf-chl-",
        "just a moment",
        "checking your browser",
        "performing security verification",
        "security verification",
        "正在验证",
        "セキュリティ検証の実行",
        "しばらくお待ちください",
    )
    return any(marker in haystack for marker in markers)


def _wait_for_cloudflare_exit(driver, stage: str, timeout: int | None = None) -> None:
    wait_seconds = max(1, int(timeout if timeout is not None else getattr(_cfg, "ROXY_CHALLENGE_WAIT_SECONDS", 45)))
    state = _auth_page_state(driver)
    if _is_browser_session_lost(state):
        raise RoxyChallengeError(f"{stage} 时浏览器会话已失效")
    state_text = " ".join(str(state.get(key) or "") for key in ("url", "title", "text", "error")).lower()
    if "chrome-error://" in state_text or any(marker in state_text for marker in (
        "err_timed_out", "err_proxy_connection_failed", "err_tunnel_connection_failed",
        "err_connection_reset", "err_connection_closed", "err_name_not_resolved",
    )):
        raise RoxyChallengeError(f"{stage} 时代理/网络访问失败：{state_text[:180]}")
    if not _is_cloudflare_challenge_state(state):
        return

    logger.warning("%s[Cloudflare] %s 检测到验证页，被动等待最多 %ss", _log_prefix(driver), stage, wait_seconds)
    end = time.time() + wait_seconds
    last_notice = 0.0
    while time.time() < end:
        _check_manual_stop()
        time.sleep(1)
        state = _auth_page_state(driver)
        if _is_browser_session_lost(state):
            raise RoxyChallengeError(f"{stage} 等待验证时浏览器会话已失效")
        if not _is_cloudflare_challenge_state(state):
            logger.info("%s[Cloudflare] %s 验证页已消失，继续当前流程", _log_prefix(driver), stage)
            return
        if time.time() - last_notice >= 10:
            logger.info("%s[Cloudflare] %s 仍在验证，剩余约 %ss", _log_prefix(driver), stage, max(0, int(end - time.time())))
            last_notice = time.time()
    raise RoxyChallengeError(f"{stage} 的 Cloudflare 验证在 {wait_seconds}s 内未完成")


def _install_email_otp_response_hook(driver) -> None:
    """Enable passive CDP network observation without patching page JavaScript."""
    try:
        driver.execute_cdp_cmd("Network.enable", {})
    except Exception as exc:
        logger.debug("%s[OTP] CDP Network.enable 失败：%s", _log_prefix(driver), exc)
    try:
        setattr(driver, "_roxy_email_otp_validate_responses", [])
        entries = driver.get_log("performance")
        if entries:
            logger.debug("%s[OTP] 已清理 %s 条历史性能日志", _log_prefix(driver), len(entries))
    except Exception as exc:
        logger.debug("%s[OTP] 性能日志初始化失败：%s", _log_prefix(driver), exc)


def _read_email_otp_validate_response(driver) -> dict:
    rows = list(getattr(driver, "_roxy_email_otp_validate_responses", []) or [])
    try:
        entries = driver.get_log("performance") or []
    except Exception:
        entries = []
    if not isinstance(entries, list):
        entries = []
    for entry in entries:
        try:
            envelope = json.loads(str(entry.get("message") or "{}"))
            event = envelope.get("message") or {}
            if event.get("method") != "Network.responseReceived":
                continue
            params = event.get("params") or {}
            response = params.get("response") or {}
            url = str(response.get("url") or "")
            if "/api/accounts/email-otp/validate" not in url:
                continue
            headers = {
                str(key).lower(): str(value)
                for key, value in (response.get("headers") or {}).items()
            }
            rows.append({
                "url": url,
                "status": int(response.get("status") or 0),
                "contentType": headers.get("content-type") or str(response.get("mimeType") or ""),
                "body": "",
                "at": params.get("timestamp") or entry.get("timestamp"),
            })
        except Exception:
            continue
    rows = rows[-8:]
    try:
        setattr(driver, "_roxy_email_otp_validate_responses", rows)
    except Exception:
        pass
    for row in reversed(rows):
        if isinstance(row, dict):
            return row
    return {}


def _email_otp_response_error(response: dict) -> str | None:
    content_type = str(response.get("contentType") or "").lower()
    body = str(response.get("body") or "").lower()
    if "text/html" in content_type or any(marker in body for marker in (
        "challenges.cloudflare.com", "__cf_chl", "cf-chl-", "just a moment", "checking your browser"
    )):
        return "cloudflare_html"
    return None


def _clear_email_otp_validate_responses(driver) -> None:
    try:
        setattr(driver, "_roxy_email_otp_validate_responses", [])
        driver.get_log("performance")
    except Exception:
        pass


def _reset_create_account_activity(driver) -> None:
    try:
        setattr(driver, "_roxy_create_account_activity", {
            "requests": 0,
            "responses": [],
            "failures": [],
            "request_urls": {},
        })
        driver.get_log("performance")
    except Exception:
        pass


def _read_create_account_activity(driver) -> dict:
    """Collect the real create_account request outcome from passive CDP logs."""
    state = getattr(driver, "_roxy_create_account_activity", None)
    if not isinstance(state, dict):
        state = {"requests": 0, "responses": [], "failures": [], "request_urls": {}}
    request_urls = state.setdefault("request_urls", {})
    try:
        entries = driver.get_log("performance") or []
    except Exception:
        entries = []
    for entry in entries if isinstance(entries, list) else []:
        try:
            envelope = json.loads(str(entry.get("message") or "{}"))
            event = envelope.get("message") or {}
            method = str(event.get("method") or "")
            params = event.get("params") or {}
            request_id = str(params.get("requestId") or "")
            if method == "Network.requestWillBeSent":
                request = params.get("request") or {}
                url = str(request.get("url") or "")
                if "/api/accounts/create_account" in url and str(request.get("method") or "").upper() == "POST":
                    request_urls[request_id] = url
                    state["requests"] = int(state.get("requests") or 0) + 1
            elif method == "Network.responseReceived":
                response = params.get("response") or {}
                url = str(response.get("url") or "")
                if "/api/accounts/create_account" not in url:
                    continue
                headers = {str(k).lower(): str(v) for k, v in (response.get("headers") or {}).items()}
                state.setdefault("responses", []).append({
                    "requestId": request_id,
                    "url": url,
                    "status": int(response.get("status") or 0),
                    "contentType": headers.get("content-type") or str(response.get("mimeType") or ""),
                    "body": "",
                })
            elif method == "Network.loadingFailed" and request_id in request_urls:
                state.setdefault("failures", []).append({
                    "requestId": request_id,
                    "error": str(params.get("errorText") or "loading failed"),
                })
        except Exception:
            continue

    for response in state.get("responses") or []:
        if response.get("body") or not response.get("requestId"):
            continue
        try:
            payload = driver.execute_cdp_cmd(
                "Network.getResponseBody", {"requestId": response["requestId"]}
            ) or {}
            response["body"] = str(payload.get("body") or "")
        except Exception:
            pass
    try:
        setattr(driver, "_roxy_create_account_activity", state)
    except Exception:
        pass
    return state


def _create_account_response_detail(response: dict) -> str:
    body = str(response.get("body") or "").strip()
    if not body:
        return "empty response body"
    try:
        payload = json.loads(body)
    except Exception:
        return re.sub(r"\s+", " ", body)[:500]
    if not isinstance(payload, dict):
        return str(payload)[:500]
    error = payload.get("error")
    if isinstance(error, dict):
        compact = {
            key: error.get(key)
            for key in ("code", "type", "message")
            if error.get(key) not in (None, "")
        }
        if compact:
            return json.dumps(compact, ensure_ascii=False)[:500]
    compact = {
        key: payload.get(key)
        for key in ("code", "type", "message", "detail")
        if payload.get(key) not in (None, "")
    }
    return json.dumps(compact or payload, ensure_ascii=False)[:500]


def _extract_cloudflare_challenge_url(response_body: str, base_url: str = "https://auth.openai.com") -> str:
    value = unescape(str(response_body or ""))
    patterns = (
        r'cUPMDTk:\s*"([^"]+)"',
        r'history\.replaceState\([^,]+,[^,]+,"([^"]+)"',
        r'<form[^>]+action=["\']([^"\']*(?:__cf_chl_tk|cdn-cgi/challenge-platform)[^"\']*)["\']',
        r'(?:location\.href|location\.replace)\s*\(?\s*["\']([^"\']*(?:__cf_chl_tk|cdn-cgi/challenge-platform)[^"\']*)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.I)
        if not match:
            continue
        raw = match.group(1).replace(r"\/", "/").replace("\\u0026", "&")
        if raw.startswith("http://") or raw.startswith("https://"):
            return raw
        if raw.startswith("/"):
            return f"{base_url.rstrip('/')}{raw}"
    return ""


def _has_cloudflare_clearance(driver) -> bool:
    try:
        return any(str(cookie.get("name") or "") == "cf_clearance" for cookie in driver.get_cookies())
    except Exception:
        return False


def _cloudflare_recovery_url(driver, response: dict) -> tuple[str, bool]:
    challenge_url = _extract_cloudflare_challenge_url(str(response.get("body") or ""))
    if challenge_url:
        return challenge_url, False

    current_url = str(getattr(driver, "current_url", "") or "").strip()
    if current_url.startswith("https://auth.openai.com/"):
        return current_url, True
    return "https://auth.openai.com/", True


def _recover_email_otp_cloudflare(driver, response: dict, timeout: int | None = None) -> bool:
    """在同一 Profile 内打开挑战 URL 并被动等待 clearance；不点击 CAPTCHA。"""
    challenge_url, fallback_url = _cloudflare_recovery_url(driver, response)
    if fallback_url:
        logger.warning(
            "%s[Cloudflare] OTP 响应没有可验证的挑战 URL，停止复用当前 Profile 并切换代理",
            _log_prefix(driver),
        )
        return False

    wait_seconds = max(1, int(timeout if timeout is not None else getattr(_cfg, "ROXY_CHALLENGE_WAIT_SECONDS", 45)))
    original_handle = None
    challenge_handle = None
    try:
        original_handle = driver.current_window_handle
        before = set(driver.window_handles)
        driver.execute_script("window.open(arguments[0], '_blank');", challenge_url)
        after = set(driver.window_handles)
        new_handles = list(after - before)
        if not new_handles:
            logger.warning("%s[Cloudflare] 未创建出挑战标签页，改用新 Profile", _log_prefix(driver))
            return False
        challenge_handle = new_handles[-1]
        driver.switch_to.window(challenge_handle)
        if fallback_url:
            logger.warning(
                "%s[Cloudflare] OTP 响应未携带挑战 URL，已在同一 Profile 打开当前认证页以触发安全验证",
                _log_prefix(driver),
            )
        logger.warning(
            "%s[Cloudflare] 已在同一 Roxy Profile 打开安全验证页，被动等待最多 %ss",
            _log_prefix(driver),
            wait_seconds,
        )
        end = time.time() + wait_seconds
        probe_deadline = min(end, time.time() + 10)
        challenge_seen = False
        transition_logged = False
        while time.time() < end:
            _check_manual_stop()
            if _has_cloudflare_clearance(driver):
                logger.info("%s[Cloudflare] 已获得 cf_clearance，返回邮箱验证码页重试", _log_prefix(driver))
                return True
            state = _auth_page_state(driver)
            challenged = _is_cloudflare_challenge_state(state)
            challenge_seen = challenge_seen or challenged
            if challenge_seen and not challenged and "auth.openai.com" in str(state.get("url") or ""):
                if not transition_logged:
                    logger.warning(
                        "%s[Cloudflare] 挑战页已跳转但尚未检测到 cf_clearance，继续在同一 Profile 等待",
                        _log_prefix(driver),
                    )
                    transition_logged = True
            if fallback_url and not challenge_seen and time.time() >= probe_deadline:
                logger.warning("%s[Cloudflare] 当前认证页未生成可交互的安全验证，改用新 Profile", _log_prefix(driver))
                return False
            time.sleep(1)
        logger.warning("%s[Cloudflare] 同一 Profile 的 OTP 验证在 %ss 内未放行", _log_prefix(driver), wait_seconds)
        return False
    except Exception as exc:
        logger.warning("%s[Cloudflare] 打开 OTP 挑战页失败：%s: %s", _log_prefix(driver), type(exc).__name__, str(exc)[:160])
        return False
    finally:
        if challenge_handle:
            try:
                driver.switch_to.window(challenge_handle)
                driver.close()
            except Exception:
                pass
        if original_handle:
            try:
                driver.switch_to.window(original_handle)
            except Exception:
                pass


def _log_prefix(driver=None) -> str:
    """按当前浏览器实现返回注册日志前缀。

    CloakBrowser 复用 Roxy 的页面操作函数；这些共享函数必须跟随实际 driver
    输出 `[Cloak注册]`，避免 Cloak 流程里混入 `[Roxy注册]` 日志。
    """
    try:
        explicit = str(getattr(driver, "_registration_log_prefix", "") or "").strip()
        if explicit:
            return explicit
        if driver is not None and driver.__class__.__name__ == "CloakSeleniumDriver":
            return "[Cloak注册]"
    except Exception:
        pass
    return "[Roxy注册]"


def _build_driver(opened: RoxyOpenResult):
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.remote.webdriver import WebDriver as RemoteWebDriver

    # Prefer Roxy's WebDriver endpoint when available. Attaching through only
    # the CDP debugger address still requires a local ChromeDriver binary.
    webdriver_url = str(getattr(opened, "webdriver_url", "") or "").strip()
    debugger_address = str(getattr(opened, "debugger_address", "") or "").strip()
    if webdriver_url:
        logger.info("[Roxy] Selenium webdriver_url=%s", opened.webdriver_url)
        options = Options()
        try:
            return RemoteWebDriver(command_executor=webdriver_url, options=options)
        except Exception as exc:
            if not debugger_address:
                raise RuntimeError(
                    f"Roxy WebDriver endpoint connection failed: {type(exc).__name__}: {str(exc)[:240]}"
                ) from exc
            logger.warning(
                "[Roxy] webdriver_url connection failed; falling back to debuggerAddress: %s: %s",
                type(exc).__name__,
                str(exc)[:180],
            )

    if debugger_address:
        logger.info("[Roxy] Selenium 连接 debuggerAddress=%s", opened.debugger_address)
        options = Options()
        options.add_experimental_option("debuggerAddress", debugger_address)
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        driver_path = ""
        try:
            raw_data = opened.raw.get("data") if isinstance(opened.raw, dict) else {}
            if isinstance(raw_data, dict):
                driver_path = str(raw_data.get("driver") or raw_data.get("driverPath") or raw_data.get("driver_path") or "").strip()
        except Exception:
            driver_path = ""
        configured_driver = str(getattr(_cfg, "ROXY_CHROMEDRIVER_PATH", "") or "").strip()
        bundled_drivers: list[str] = []
        for base in (
            Path.home() / "AppData" / "Roaming" / "RoxyBrowser" / "chrome-bin",
            Path.home() / "AppData" / "Local" / "RoxyBrowser" / "chrome-bin",
        ):
            if not base.is_dir():
                continue
            bundled_drivers.extend(
                str(path)
                for path in sorted(
                    base.glob("*/chromedriver.exe"),
                    key=lambda path: (
                        int(path.parent.name) if path.parent.name.isdigit() else -1,
                        str(path),
                    ),
                    reverse=True,
                )
            )
        for candidate in (driver_path, configured_driver, *bundled_drivers):
            if candidate and Path(candidate).is_file():
                logger.info("[Roxy] 使用 chromedriver=%s", candidate)
                return webdriver.Chrome(service=Service(executable_path=candidate), options=options)
        if driver_path:
            logger.info("[Roxy] Roxy 返回的主机驱动路径在当前运行环境中不可用：%s", driver_path)
        try:
            return webdriver.Chrome(options=options)
        except Exception as exc:
            raise RuntimeError(
                "Roxy returned only debuggerAddress, but no usable ChromeDriver is available "
                "in the current runtime. Configure ROXY_CHROMEDRIVER_PATH or make Roxy return "
                "a Selenium/WebDriver endpoint. "
                f"Original error: {type(exc).__name__}: {str(exc)[:240]}"
            ) from exc

    raise RuntimeError("Roxy 未返回可连接的 Selenium 地址")


def _center_browser_window(driver) -> None:
    """把可见的 Roxy 窗口移动到 Windows 主屏工作区中央。"""
    if bool(getattr(_cfg, "ROXY_OPEN_HEADLESS", False)):
        return
    try:
        import ctypes

        class _Rect(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        work_area = _Rect()
        if not ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(work_area), 0):
            raise OSError("无法读取 Windows 工作区")
        size = driver.get_window_size()
        width = max(1, int(size.get("width") or 1))
        height = max(1, int(size.get("height") or 1))
        x = int(work_area.left + max(0, (work_area.right - work_area.left - width) // 2))
        y = int(work_area.top + max(0, (work_area.bottom - work_area.top - height) // 2))
        driver.set_window_position(x, y)
        logger.info("[Roxy] 浏览器窗口已居中：x=%s y=%s width=%s height=%s", x, y, width, height)
    except Exception as exc:
        logger.warning("[Roxy] 浏览器窗口居中失败，继续执行：%s", exc)


def _wait(driver, timeout: int | None = None):
    from selenium.webdriver.support.ui import WebDriverWait
    return WebDriverWait(driver, timeout or int(_cfg.ROXY_SELENIUM_TIMEOUT))


def _visible(el) -> bool:
    try:
        return el.is_displayed() and el.is_enabled()
    except Exception:
        return False


def _find_any(driver, selectors: list[str], timeout: int | None = None):
    from selenium.webdriver.common.by import By

    end = time.time() + (timeout or int(_cfg.ROXY_SELENIUM_TIMEOUT))
    last = None
    while time.time() < end:
        for selector in selectors:
            try:
                by = By.XPATH if selector.startswith("//") else By.CSS_SELECTOR
                items = driver.find_elements(by, selector)
                for item in items:
                    if _visible(item):
                        return item
            except Exception as exc:
                last = exc
        time.sleep(0.4)
    raise RuntimeError(f"找不到页面元素: {selectors}; last={last}")


def _click_any(driver, selectors: list[str], timeout: int | None = None) -> None:
    el = _find_any(driver, selectors, timeout)
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    time.sleep(0.2)
    el.click()


def _type_any(driver, selectors: list[str], value: str, timeout: int | None = None, clear: bool = True) -> None:
    el = _find_any(driver, selectors, timeout)
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
    if clear:
        try:
            el.clear()
        except Exception:
            pass
    time.sleep(random.uniform(0.08, 0.24))
    _send_keys_humanly(el, value)


def _send_keys_humanly(el, value: str, min_delay: float = 0.04, max_delay: float = 0.13) -> None:
    for char in str(value or ""):
        el.send_keys(char)
        delay = random.uniform(min_delay, max_delay)
        if char in " .-_@" and random.random() < 0.45:
            delay += random.uniform(0.04, 0.16)
        time.sleep(delay)
    time.sleep(random.uniform(0.08, 0.28))


_EMAIL_INPUT_SELECTORS = [
    "input[type='email']",
    "input[name='email']",
    "input[name='username']",
    "input#email-input",
    "input[autocomplete='email']",
]


def _email_entry_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled;
        const attrText = el => [
          el.id, el.getAttribute('name'), el.getAttribute('type'), el.getAttribute('autocomplete'),
          el.getAttribute('data-testid'), el.getAttribute('data-test-id'), el.getAttribute('data-provider'),
          el.getAttribute('data-auth-provider'), el.getAttribute('href'), el.getAttribute('action'),
          el.getAttribute('formaction'), el.getAttribute('value')
        ].filter(Boolean).join(' ').toLowerCase();
        const inputs = [...document.querySelectorAll('input')].filter(visible).map(el => ({
          type: el.getAttribute('type') || '', name: el.getAttribute('name') || '', id: el.id || '',
          autocomplete: el.getAttribute('autocomplete') || '', value: el.value || ''
        })).slice(0, 30);
        const actions = [...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')]
          .filter(visible).map(el => ({tag: el.tagName, type: el.getAttribute('type') || '', attrs: attrText(el)})).slice(0, 40);
        return {url: location.href, title: document.title, inputs, actions};
        """) or {}
    except Exception as exc:
        return {"url": getattr(driver, "current_url", ""), "error": f"{type(exc).__name__}: {exc}"}


def _is_welcome_shell_state(state: dict | None) -> bool:
    if not isinstance(state, dict):
        return False
    url = str(state.get("url") or "").lower()
    inputs = state.get("inputs") or []
    action_attrs = " ".join(str(item.get("attrs") or "") for item in (state.get("actions") or [])).lower()
    return (
        not inputs
        and "chatgpt.com/auth/login" in url
        and ("dismiss-welcome" in action_attrs or "/?slm=1" in action_attrs)
    )


def _find_visible_email_input_js(driver):
    return driver.execute_script(r"""
    const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
      && !el.disabled && !el.readOnly;
    const selectors = [
      'input[type="email"]',
      'input[name="email"]',
      'input[name="username"]',
      'input#email-input',
      'input[autocomplete="email"]'
    ];
    for (const sel of selectors) {
      const el = [...document.querySelectorAll(sel)].find(visible);
      if (el) return el;
    }
    return null;
    """)


def _is_oauth_consent_like(driver) -> bool:
    """检测是否已到 OAuth 授权/consent 页。这里不能再点任何邮箱分支或全局提交按钮。"""
    try:
        return bool(driver.execute_script(r"""
        const url = String(location.href || '').toLowerCase();
        if (/oauth|authorize|consent/.test(url) && !/login|signup|identifier|email-verification/.test(url)) return true;
        const formsWithEmail = [...document.querySelectorAll('form')]
          .some(form => form.querySelector('input[type="email"],input[name="email"],input[name="username"],input[autocomplete="email"]'));
        if (formsWithEmail) return false;
        const actions = [...document.querySelectorAll('button,a,[role="button"],input[type="submit"],input[type="button"]')]
          .map(el => [el.id, el.name, el.type, el.getAttribute('data-testid'), el.getAttribute('data-test-id'),
            el.getAttribute('data-provider'), el.getAttribute('data-auth-provider'), el.getAttribute('href'),
            el.getAttribute('formaction'), el.value, el.className].filter(Boolean).join(' ').toLowerCase())
          .join(' ');
        return /oauth|authorize|consent|grant|allow/.test(actions) && !/email|username/.test(actions);
        """))
    except Exception:
        return False


def _is_external_idp_url(url: str) -> bool:
    u = str(url or '').lower()
    return any(x in u for x in (
        'accounts.google.', 'google.com/o/oauth', 'appleid.apple.', 'login.microsoftonline.',
        'login.live.', 'github.com/login/oauth', 'facebook.com/', 'saml', 'sso'
    ))


def _assert_not_external_idp(driver, label: str = '') -> None:
    try:
        current = str(driver.current_url or '')
    except Exception:
        current = ''
    if _is_external_idp_url(current):
        raise RuntimeError(f"误入第三方账号授权页（{label}）：{current}")


def _click_email_entry_option(driver) -> bool:
    """点击“邮箱方式”入口；只看 DOM 技术属性，不看按钮可见文案，并显式排除 Google 等第三方。"""
    if _is_oauth_consent_like(driver):
        logger.info("%s 当前疑似 OAuth 授权页，跳过邮箱入口兜底点击", _log_prefix(driver))
        return False
    clicked = driver.execute_script(r"""
    const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
      && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
    const attrText = el => {
      const own = [
        el.id, el.getAttribute('name'), el.getAttribute('type'), el.getAttribute('autocomplete'),
        el.getAttribute('data-testid'), el.getAttribute('data-test-id'), el.getAttribute('data-provider'),
        el.getAttribute('data-auth-provider'), el.getAttribute('data-idp'), el.getAttribute('href'), el.getAttribute('action'),
        el.getAttribute('formaction'), el.getAttribute('value'), el.getAttribute('aria-label'), el.className
      ].filter(Boolean).join(' ');
      const desc = [...el.querySelectorAll('img,svg,use,[aria-label],[data-provider],[data-testid],[data-test-id]')]
        .map(x => [x.getAttribute('alt'), x.getAttribute('src'), x.getAttribute('href'), x.getAttribute('xlink:href'),
          x.getAttribute('aria-label'), x.getAttribute('data-provider'), x.getAttribute('data-testid'), x.getAttribute('data-test-id'), x.className]
          .filter(Boolean).join(' ')).join(' ');
      return `${own} ${desc}`.toLowerCase();
    };
    const bad = /google|apple|microsoft|github|facebook|saml|sso|oauth|social|oidc|idp|provider|authorize|consent|grant|allow/;
    const good = /(^|[^a-z])(email|mail|username|passwordless|otp|magic)([^a-z]|$)/;
    const candidates = [...document.querySelectorAll('button,a,[role="button"],input[type="button"],input[type="submit"]')]
      .filter(visible)
      .map(el => ({el, attrs: attrText(el), hasLogo: !!el.querySelector('img,svg,use')}))
      .filter(x => good.test(x.attrs) && !bad.test(x.attrs) && !x.hasLogo);
    if (candidates.length !== 1) return false;
    candidates[0].el.scrollIntoView({block:'center'});
    candidates[0].el.click();
    return true;
    """)
    return bool(clicked)


def _type_email_address(driver, email: str, timeout: int | None = None) -> None:
    """进入邮箱登录/注册方式并填写邮箱。全程不依赖页面可见文字，避免非日本出口本地化后误点 Google。"""
    end = time.time() + (timeout or int(_cfg.ROXY_SELENIUM_TIMEOUT))
    last_state = None
    clicked_email_option = False
    while time.time() < end:
        el = _find_visible_email_input_js(driver)
        if el:
            driver.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].focus();", el)
            try:
                el.clear()
            except Exception:
                pass
            _send_keys_humanly(el, email)
            return
        last_state = _email_entry_state(driver)
        if not clicked_email_option and _click_email_entry_option(driver):
            clicked_email_option = True
            time.sleep(1.0)
            _assert_not_external_idp(driver, "点击邮箱入口后")
            continue
        time.sleep(0.4)
    if _is_welcome_shell_state(last_state):
        raise RoxyChallengeError(
            f"认证入口被重置到 ChatGPT 欢迎页，切换新 Profile 和代理，state={last_state}"
        )
    raise RuntimeError(f"找不到邮箱输入框/邮箱入口（未使用文字识别），state={last_state}")


def _submit_nearest_form_for_active_input(driver) -> bool:
    if _is_oauth_consent_like(driver):
        logger.info("%s 当前疑似 OAuth 授权页，禁止执行邮箱提交", _log_prefix(driver))
        return False
    submit_token = f"roxy-email-submit-{int(time.time() * 1000)}-{random.randint(1000, 9999)}"
    result = driver.execute_script(r"""
    const submitToken = String(arguments[0] || '');
    const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
      && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
    const input = [...document.querySelectorAll('input[type="email"],input[name="email"],input[name="username"],input[autocomplete="email"]')]
      .find(visible);
    if (!input) return {ok:false, reason:'missing_email_input'};
    const value = String(input.value || '').trim();
    if (!value || !value.includes('@')) return {ok:false, reason:'email_value_not_ready', value};
    const form = input.closest('form');
    if (!form) return {ok:false, reason:'missing_form'};

    const bad = /google|apple|microsoft|github|facebook|saml|sso|oauth|social|oidc|sso|saml|idp|provider|authorize|consent|grant|allow/;
    const attrText = el => {
      const own = [el.id, el.name, el.type, el.getAttribute('data-testid'), el.getAttribute('data-test-id'),
        el.getAttribute('data-provider'), el.getAttribute('data-auth-provider'), el.getAttribute('data-idp'),
        el.getAttribute('aria-label'), el.getAttribute('href'), el.getAttribute('formaction'), el.value, el.className]
        .filter(Boolean).join(' ');
      const desc = [...el.querySelectorAll('img,svg,use,[aria-label],[data-provider],[data-testid],[data-test-id]')]
        .map(x => [x.getAttribute('alt'), x.getAttribute('src'), x.getAttribute('href'), x.getAttribute('xlink:href'),
          x.getAttribute('aria-label'), x.getAttribute('data-provider'), x.getAttribute('data-testid'), x.getAttribute('data-test-id'), x.className]
          .filter(Boolean).join(' '))
        .join(' ');
      return `${own} ${desc}`.toLowerCase();
    };
    const inputRect = input.getBoundingClientRect();
    const formId = form.getAttribute('id') || '';
    const scopedButtons = [
      ...form.querySelectorAll('button,input[type="submit"]'),
      ...(formId ? [...document.querySelectorAll(`button[form="${CSS.escape(formId)}"],input[type="submit"][form="${CSS.escape(formId)}"]`)] : [])
    ].filter((el, idx, arr) => arr.indexOf(el) === idx);
    const rawButtons = scopedButtons
      .filter(visible)
      .map((el, idx) => {
        const r = el.getBoundingClientRect();
        const attrs = attrText(el);
        const hasLogo = !!el.querySelector('img,svg,use');
        const isBad = bad.test(attrs) || hasLogo;
        const belowInput = r.top >= inputRect.bottom - 10;
        const distance = Math.max(0, r.top - inputRect.bottom) + Math.abs((r.left + r.right) / 2 - (inputRect.left + inputRect.right) / 2) / 10;
        const cls = String(el.className || '').toLowerCase();
        const type = String(el.getAttribute('type') || '').toLowerCase();
        // ChatGPT 新版邮箱页的主按钮形如：
        // <button class="... btn-primary ... w-full ..." type="submit"><div>続行</div></button>
        // 优先选择同 form 下的 primary submit，而不是因为多个按钮距离接近误判歧义。
        const isPrimarySubmit = (el.tagName === 'BUTTON' || el.tagName === 'INPUT') && type === 'submit'
          && (/\bbtn-primary\b/.test(cls) || /\b_primary_/.test(cls) || /\bw-full\b/.test(cls));
        const score = (isPrimarySubmit ? 1000 : 0) + (type === 'submit' ? 100 : 0) - distance;
        return {el, idx, attrs, isBad, hasLogo, belowInput, distance, score, isPrimarySubmit, tag: el.tagName, type};
      });
    const safe = rawButtons.filter(x => !x.isBad && x.belowInput)
      .sort((a,b) => b.score - a.score || a.distance - b.distance || a.idx - b.idx);
    if (!safe.length) {
      return {ok:false, reason:'no_safe_submit', buttons: rawButtons.map(x => ({idx:x.idx, isBad:x.isBad, hasLogo:x.hasLogo, belowInput:x.belowInput, primary:x.isPrimarySubmit, attrs:x.attrs.slice(0,160), type:x.type}))};
    }
    // 多个安全按钮时，若没有明确 primary submit，且距离接近，才认为页面歧义。
    if (!safe[0].isPrimarySubmit && safe.length > 1 && Math.abs(safe[0].distance - safe[1].distance) < 8) {
      return {ok:false, reason:'ambiguous_submit', buttons: safe.slice(0,3).map(x => ({idx:x.idx, distance:x.distance, score:x.score, primary:x.isPrimarySubmit, attrs:x.attrs.slice(0,160), type:x.type}))};
    }
    const target = safe[0].el;
    target.setAttribute('data-roxy-email-submit-token', submitToken);
    window.__roxy_email_submit_debug = {at: Date.now(), targetAttrs: safe[0].attrs.slice(0,240), buttonCount: rawButtons.length, primary:safe[0].isPrimarySubmit};
    return {ok:true, reason:safe[0].isPrimarySubmit ? 'native_primary_submit' : 'native_safe_submit', targetAttrs:safe[0].attrs.slice(0,160), primary:safe[0].isPrimarySubmit};
    """, submit_token) or {}
    if result.get("ok"):
        time.sleep(random.uniform(0.25, 0.65))
        clicked = bool(driver.execute_script(r"""
        const submitToken = String(arguments[0] || '');
        const target = [...document.querySelectorAll('[data-roxy-email-submit-token]')]
          .find(el => el.getAttribute('data-roxy-email-submit-token') === submitToken);
        if (!target) return false;
        target.scrollIntoView({block:'center'});
        target.removeAttribute('data-roxy-email-submit-token');
        target.click();
        return true;
        """, submit_token))
        if not clicked:
            logger.warning("%s 邮箱提交目标在点击前丢失：%s", _log_prefix(driver), result)
            return False
        logger.info("%s 邮箱表单原生提交：%s", _log_prefix(driver), result)
        time.sleep(0.8)
        _assert_not_external_idp(driver, "提交邮箱后")
        return True
    logger.warning("%s 未执行邮箱提交：%s", _log_prefix(driver), result)
    return False


def _submit_email_step(driver) -> None:
    if _submit_nearest_form_for_active_input(driver):
        return
    raise RuntimeError(f"无法提交邮箱步骤（拒绝按页面文字或首个 submit 兜底，避免误点第三方登录），state={_email_entry_state(driver)}")


def _email_input_value_state(driver) -> dict:
    """读取当前可见邮箱框状态，用于提交后确认是否真的进入下一步。"""
    try:
        return driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const inputs = [...document.querySelectorAll('input[type="email"],input[name="email"],input[name="username"],input[autocomplete*="email"]')]
          .filter(visible)
          .map(el => ({type: el.getAttribute('type') || '', name: el.name || '', id: el.id || '', autocomplete: el.getAttribute('autocomplete') || '', value: el.value || ''}));
        return {url: location.href, inputs};
        """) or {}
    except Exception as exc:
        return {"url": getattr(driver, "current_url", ""), "error": f"{type(exc).__name__}: {exc}"}


def _is_email_login_page_still_present(driver) -> bool:
    state = _email_input_value_state(driver)
    return bool(state.get("inputs"))


def _wait_email_submit_next_state(driver, email: str, timeout: int = 18) -> str:
    """邮箱提交后等待进入 password / otp / logged_in；仍停留邮箱页则返回 email_page。

    Cloak/Playwright 路径里，点击 submit 后页面经常先发生一次 SPA 导航：
    `chatgpt.com/auth/login?email=...`，同时 React 会短暂把 email input 清空。
    旧逻辑一看到空 input 就立刻返回 `email_cleared`，导致在真正跳到
    `auth.openai.com/...` 前过早重填，形成“提交 -> 清空 -> 重填”的循环。
    这里对 email_cleared 做去抖：只记录并继续观察几秒；若期间进入
    password/otp/login_password/logged_in 则按真实状态返回，持续清空才让上层重试。
    """
    end = time.time() + timeout
    last = None
    cleared_seen_at: float | None = None
    cleared_last_log_at = 0.0
    expected_email = str(email or "").strip().lower()
    while time.time() < end:
        if _has_access_token(driver):
            return "logged_in"
        if _is_login_password_page(driver):
            return "login_password"
        if _is_email_verification_page(driver):
            return "otp"
        if _is_signup_password_page(driver):
            return "password"
        state = _email_input_value_state(driver)
        last = state
        inputs = state.get("inputs") or []
        if inputs:
            values = [str(i.get("value") or "") for i in inputs]
            url = str(state.get("url") or "")
            has_blank = any(v == "" for v in values)
            has_expected = any(v.strip().lower() == expected_email for v in values)
            if has_blank and not has_expected:
                now = time.time()
                if cleared_seen_at is None:
                    cleared_seen_at = now
                # URL 已带 email 查询参数时更像是提交后的中间态，给它更长观察窗口。
                debounce = 6.0 if ("/auth/login" in url and "email=" in url) else 3.5
                if now - cleared_last_log_at > 2.0:
                    logger.info(
                        "%s 邮箱提交后检测到输入框短暂清空，继续等待跳转：elapsed=%.1fs debounce=%.1fs url=%s",
                        _log_prefix(driver), now - cleared_seen_at, debounce, url[:180],
                    )
                    cleared_last_log_at = now
                if now - cleared_seen_at >= debounce:
                    return "email_cleared"
            else:
                cleared_seen_at = None
            # 仍是当前邮箱页，继续短等。
        time.sleep(0.8)
    logger.info("%s 邮箱提交后等待下一步超时，最后邮箱页状态=%s", _log_prefix(driver), last)
    return "email_page" if _is_email_login_page_still_present(driver) else "unknown"


def _submit_email_and_wait_next(
    driver,
    email: str,
    attempts: int = 3,
    *,
    allow_login_password: bool = False,
) -> str:
    """填写并提交邮箱，必须确认进入 password/otp/logged_in 才返回。"""
    last_state = None
    for attempt in range(1, attempts + 1):
        _wait_for_cloudflare_exit(driver, "填写邮箱前")
        _type_email_address(driver, email, timeout=20)
        state = _email_input_value_state(driver)
        last_state = state
        values = [str(i.get("value") or "") for i in (state.get("inputs") or [])]
        if not any(v.strip().lower() == email.strip().lower() for v in values):
            logger.warning("%s 邮箱写入校验失败，准备重试：attempt=%s/%s state=%s", _log_prefix(driver), attempt, attempts, state)
            time.sleep(0.8)
            continue
        logger.info("%s 已填写邮箱并校验通过：%s", _log_prefix(driver), email)
        human_delay("form")
        _submit_email_step(driver)
        logger.info("%s 已提交邮箱，等待进入密码页或验证码页（%s/%s）", _log_prefix(driver), attempt, attempts)
        state_name = _wait_email_submit_next_state(driver, email, timeout=20)
        if state_name == "login_password":
            if allow_login_password:
                logger.info("%s 邮箱提交后已进入现有账号登录密码页", _log_prefix(driver))
                return state_name
            raise RuntimeError(f"邮箱提交后进入登录密码页，按已注册/不可用邮箱处理并停用: url={getattr(driver, 'current_url', '') or 'https://auth.openai.com/log-in/password'}")
        if state_name in ("password", "otp", "logged_in"):
            logger.info("%s 邮箱提交后已进入下一步：%s", _log_prefix(driver), state_name)
            return state_name
        logger.warning("%s 邮箱提交后仍未进入下一步：%s，准备重填重试 state=%s", _log_prefix(driver), state_name, _email_input_value_state(driver))
        time.sleep(1.0)
    raise RuntimeError(f"邮箱提交后未进入密码页/验证码页，最后状态={last_state}")


def _otp_input_value_state(driver) -> dict:
    """Read OTP inputs without returning DOM element handles to Python."""
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length))
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const inputs = [...document.querySelectorAll('input')].filter(visible).filter(el => {
          const attrs = [el.type, el.name, el.id, el.autocomplete, el.inputMode,
            el.getAttribute('aria-label'), el.getAttribute('placeholder')].join(' ').toLowerCase();
          const maxLength = Number(el.maxLength || 0);
          return /one-time|otp|verification|code|numeric|tel/.test(attrs)
            || (maxLength > 0 && maxLength <= 8 && /text|tel|number/.test(String(el.type || 'text')));
        });
        const values = inputs.map(el => String(el.value || ''));
        const single = inputs.length === 1 || inputs.some(el => Number(el.maxLength || 0) > 1);
        const aggregate = single ? (values.find(Boolean) || values[0] || '') : values.join('');
        return {url: location.href, count: inputs.length, mode: single ? 'single' : 'split', values, aggregate};
        """) or {}
    except Exception as exc:
        return {"url": getattr(driver, "current_url", ""), "error": f"{type(exc).__name__}: {exc}"}


def _set_otp_value_with_native_events(driver, code: str) -> dict:
    """Set the whole OTP in one page script so React cannot replace earlier digits."""
    return driver.execute_script(r"""
    const expectedCode = String(arguments[0] || '');
    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length))
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
      && !el.disabled && !el.readOnly;
    const collect = () => [...document.querySelectorAll('input')].filter(visible).filter(el => {
      const attrs = [el.type, el.name, el.id, el.autocomplete, el.inputMode,
        el.getAttribute('aria-label'), el.getAttribute('placeholder')].join(' ').toLowerCase();
      const maxLength = Number(el.maxLength || 0);
      return /one-time|otp|verification|code|numeric|tel/.test(attrs)
        || (maxLength > 0 && maxLength <= 8 && /text|tel|number/.test(String(el.type || 'text')));
    });
    const setValue = (el, value, data) => {
      el.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
      if (setter) setter.call(el, value); else el.value = value;
      let inputEvent;
      try {
        inputEvent = new InputEvent('input', {bubbles:true, inputType:'insertText', data});
      } catch (_) {
        inputEvent = new Event('input', {bubbles:true});
      }
      el.dispatchEvent(inputEvent);
      el.dispatchEvent(new Event('change', {bubbles:true}));
    };

    let inputs = collect();
    if (!inputs.length) return {ok:false, reason:'missing_otp_input', count:0, values:[]};
    const single = inputs.length === 1 || inputs.some(el => Number(el.maxLength || 0) > 1);
    if (single) {
      const target = inputs.find(el => Number(el.maxLength || 0) > 1) || inputs[0];
      target.scrollIntoView({block:'center'});
      setValue(target, expectedCode, expectedCode);
    } else {
      // Re-query before every digit because controlled split inputs can replace their DOM nodes.
      for (let index = 0; index < expectedCode.length; index += 1) {
        inputs = collect();
        const target = inputs[index];
        if (!target) return {ok:false, reason:'split_otp_rerendered', count:inputs.length, index};
        if (index === 0) target.scrollIntoView({block:'center'});
        setValue(target, expectedCode[index], expectedCode[index]);
      }
    }
    inputs = collect();
    const values = inputs.map(el => String(el.value || ''));
    const aggregate = single ? (values.find(Boolean) || values[0] || '') : values.join('');
    return {ok:aggregate === expectedCode, reason:aggregate === expectedCode ? 'value_set' : 'value_mismatch',
      mode:single ? 'single' : 'split', count:inputs.length, values, aggregate};
    """, str(code)) or {}


def _type_otp(driver, code: str) -> None:
    expected = str(code or "").strip()
    if not expected:
        raise RuntimeError("OTP 验证码为空")

    last = None
    for attempt in range(1, 4):
        try:
            write_state = _set_otp_value_with_native_events(driver, expected)
            time.sleep(0.25)
            state = _otp_input_value_state(driver)
            last = {"write": write_state, "read": state}
            if str(state.get("aggregate") or "") == expected:
                logger.info("%s[OTP] 验证码已原子写入并校验：mode=%s length=%s", _log_prefix(driver), state.get("mode"), len(expected))
                return
            # Some variants submit automatically after the final digit.
            if not state.get("count") and "email-verification" not in str(state.get("url") or "").lower():
                logger.info("%s[OTP] 验证码写入后页面已离开验证页", _log_prefix(driver))
                return
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        logger.warning("%s[OTP] 验证码完整值校验失败，准备重新定位输入框：attempt=%s/3 state=%s", _log_prefix(driver), attempt, last)
        time.sleep(0.4)

    raise RuntimeError(f"OTP 验证码未完整写入，expected_length={len(expected)}, state={last}")


def _email_otp_page_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const inputs = [...document.querySelectorAll('input')].filter(visible).map(el => ({
          type: el.getAttribute('type') || '', name: el.getAttribute('name') || '', id: el.id || '',
          autocomplete: el.getAttribute('autocomplete') || '', inputmode: el.getAttribute('inputmode') || '',
          ariaInvalid: el.getAttribute('aria-invalid') || '', value: el.value || ''
        }));
        const buttons = [...document.querySelectorAll('button,a,[role=button],input[type=button],input[type=submit]')].filter(visible).map(el => ({
          tag: el.tagName, type: el.getAttribute('type') || '', value: el.getAttribute('value') || '',
          action: el.getAttribute('data-dd-action-name') || '', aria: el.getAttribute('aria-label') || '',
          disabled: !!el.disabled || String(el.getAttribute('aria-disabled') || '').toLowerCase() === 'true',
          text: (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 120)
        }));
        const errors = [...document.querySelectorAll('.react-aria-FieldError,[slot="errorMessage"],[id$="-error"],[aria-invalid="true"] + *,[class*="error"]')]
          .filter(visible).map(el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
        return {url: location.href, title: document.title, inputs, buttons, errors, text: (document.body?.innerText || '').slice(0, 1200)};
        """) or {}
    except Exception as exc:
        return {"url": getattr(driver, 'current_url', ''), "error": f"{type(exc).__name__}: {exc}"}


def _email_otp_server_error(state: dict) -> str | None:
    """Return a stable error label for auth error pages that no longer contain an OTP form."""
    haystack = " ".join(
        str(state.get(key) or "") for key in ("title", "text", "error")
    ).lower()
    markers = {
        "invalid content type": "invalid_content_type",
        "route error": "route_error",
        "不明なエラーが発生しました": "auth_server_error",
        "an unknown error occurred": "auth_server_error",
    }
    for marker, label in markers.items():
        if marker in haystack:
            return label
    return None


def _is_email_verification_page(driver) -> bool:
    try:
        url = str(driver.current_url or '').lower()
    except Exception:
        url = ''
    if '/log-in/password' in url:
        return False
    if 'email-verification' in url:
        return True
    state = _email_otp_page_state(driver)
    attrs = ' '.join(' '.join(str(i.get(k) or '') for k in ('type','name','id','autocomplete','inputmode')) for i in (state.get('inputs') or [])).lower()
    return 'one-time-code' in attrs or 'otp' in attrs or 'code' in attrs


def _clear_otp_inputs(driver) -> None:
    try:
        driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const inputs = [...document.querySelectorAll('input')].filter(visible).filter(el => {
          const attrs = [el.type, el.name, el.id, el.autocomplete, el.inputMode, el.getAttribute('aria-label')].join(' ').toLowerCase();
          return /one-time|otp|code|numeric|tel/.test(attrs);
        });
        for (const el of inputs) {
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
          if (setter) setter.call(el, ''); else el.value = '';
          el.dispatchEvent(new Event('input', {bubbles:true}));
          el.dispatchEvent(new Event('change', {bubbles:true}));
        }
        """)
    except Exception:
        pass


def _click_resend_email_otp(driver, timeout: int = 20) -> dict:
    """点击重新发送邮箱验证码。优先按 DOM 属性识别，文本仅兜底。"""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        # OTP validation can finish asynchronously after the caller's wait
        # expires. In that race the resend button disappears because the page
        # has already advanced to /about-you; that is success, not a resend
        # failure.
        if not _is_email_verification_page(driver):
            return {
                "ok": True,
                "reason": "verification_already_completed",
                "confirmation": "page_left_email_verification",
            }
        try:
            result = driver.execute_script(r"""
            const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const enabled = el => !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
            const candidates = [...document.querySelectorAll('button,a,[role=button],[role=link],input[type=button],input[type=submit]')].filter(visible);
            const attrHit = candidates.find(el => {
              if (!enabled(el)) return false;
              const attrs = [el.id, el.getAttribute('name'), el.getAttribute('value'), el.getAttribute('data-dd-action-name'), el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-testid')]
                .join(' ').toLowerCase();
              const name = String(el.getAttribute('name') || '').toLowerCase();
              const value = String(el.getAttribute('value') || '').toLowerCase();
              if (name === 'intent' && value === 'resend') return true;
              return /resend|send.*new|new.*code|again/.test(attrs);
            });
            let target = attrHit;
            // 兜底：多语言文本，避免因页面没有稳定属性时卡死。
            if (!target) target = candidates.find(el => enabled(el) && /resend|send\s+(?:a\s+)?new\s+code|send\s+again|重新发送|重新发送电子邮件|重发|再次发送|再送信|新しい|届かない/.test((el.innerText || el.textContent || '').toLowerCase())) || null;
            if (!target) return {ok:false, reason:'missing_resend'};

            const text = (target.innerText || target.textContent || target.value || target.getAttribute('data-dd-action-name') || '')
              .replace(/\s+/g, ' ').trim().slice(0, 120);
            const before = {
              url: location.href,
              timeOrigin: Number(performance.timeOrigin || 0),
              resourceCount: performance.getEntriesByType('resource').length,
              text,
              bodyText: (document.body?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 2000)
            };
            let clickFired = false;
            let submitFired = false;
            target.addEventListener('click', () => { clickFired = true; }, {capture:true, once:true});
            const associatedForm = target.form || target.closest('form');
            if (associatedForm) {
              associatedForm.addEventListener('submit', event => {
                if (!event.submitter || event.submitter === target) submitFired = true;
              }, {capture:true, once:true});
            }
            target.scrollIntoView({block:'center'});
            target.click();
            window.__roxy_resend_email_otp = {at:Date.now(), clickFired, submitFired, before};
            return {ok:clickFired, reason:submitFired ? 'submit_event' : 'click_event', clickFired, submitFired, before, text};
            """) or {}
            if not _is_email_verification_page(driver):
                return {
                    "ok": True,
                    "reason": "verification_already_completed",
                    "confirmation": "page_left_email_verification",
                }
            if result.get("ok"):
                confirmation = None
                confirm_end = min(end, time.time() + 8.0)
                while time.time() < confirm_end:
                    time.sleep(0.4)
                    confirmation = driver.execute_script(r"""
                    const baseline = arguments[0] || {};
                    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                    const enabled = el => !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
                    const candidates = [...document.querySelectorAll('button,a,[role=button],[role=link],input[type=button],input[type=submit]')].filter(visible);
                    const target = candidates.find(el => {
                      const name = String(el.getAttribute('name') || '').toLowerCase();
                      const value = String(el.getAttribute('value') || '').toLowerCase();
                      const attrs = [el.id, name, value, el.getAttribute('data-dd-action-name'), el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-testid')]
                        .join(' ').toLowerCase();
                      return (name === 'intent' && value === 'resend') || /resend|send.*new|new.*code|again/.test(attrs);
                    });
                    const currentText = target ? (target.innerText || target.textContent || target.value || '').replace(/\s+/g, ' ').trim().slice(0,120) : '';
                    const bodyText = (document.body?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 2000);
                    const body = bodyText.toLowerCase();
                    const resources = performance.getEntriesByType('resource').slice(Number(baseline.resourceCount || 0)).map(x => String(x.name || '').toLowerCase());
                    const navigation = Number(performance.timeOrigin || 0) !== Number(baseline.timeOrigin || 0) || location.href !== String(baseline.url || '');
                    const stateChanged = !target || !enabled(target) || currentText !== String(baseline.text || '');
                    const message = bodyText !== String(baseline.bodyText || '')
                      && /email (?:was )?(?:re)?sent|code (?:was )?(?:re)?sent|邮件已发送|验证码已发送|已重新发送|メール.*(?:再送信|送信しました)|再送信しました/.test(body);
                    const network = resources.some(name => /email-verification|resend/.test(name));
                    const debug = window.__roxy_resend_email_otp || {};
                    return {ok:navigation || stateChanged || message || network || !!debug.submitFired,
                      reason:navigation ? 'navigation' : stateChanged ? 'button_state_changed' : message ? 'confirmation_message' : network ? 'network_request' : debug.submitFired ? 'submit_event' : 'unconfirmed',
                      navigation, stateChanged, message, network, submitFired:!!debug.submitFired, currentText};
                    """, result.get("before") or {}) or {}
                    if not _is_email_verification_page(driver):
                        return {
                            "ok": True,
                            "reason": "verification_already_completed",
                            "confirmation": "page_left_email_verification",
                        }
                    if confirmation.get("ok"):
                        logger.info("%s[OTP] 已触发重新发送验证码：text=%s confirmation=%s", _log_prefix(driver), result.get("text") or "-", confirmation.get("reason"))
                        return {"ok": True, "text": result.get("text") or "", "confirmation": confirmation.get("reason")}
                last = f"resend_click_not_confirmed: click={result}, confirmation={confirmation}"
                # The current OpenAI page often keeps the resend button and body text
                # unchanged even though its React click handler accepted the request.
                # A real DOM click is sufficient to continue polling; treating the lack
                # of toast/navigation as fatal incorrectly aborts otherwise healthy runs.
                if result.get("clickFired"):
                    logger.warning(
                        "%s[OTP] 重发按钮点击事件已触发但页面无显式确认，继续等待新验证码：text=%s",
                        _log_prefix(driver),
                        result.get("text") or "-",
                    )
                    return {
                        "ok": True,
                        "text": result.get("text") or "",
                        "confirmation": "click_event_unconfirmed",
                    }
                break
            last = result
        except Exception as exc:
            last = exc
        time.sleep(0.5)
    if not _is_email_verification_page(driver):
        return {
            "ok": True,
            "reason": "verification_already_completed",
            "confirmation": "page_left_email_verification",
        }
    raise RuntimeError(f"重新发送验证码未成功触发或未得到页面确认: last={last}, state={_email_otp_page_state(driver)}")


def _wait_after_email_otp_submit(driver, timeout: int = 10) -> str:
    """Return accepted, invalid, challenge, server_error, or pending after OTP submit."""
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        time.sleep(0.5)
        response = _read_email_otp_validate_response(driver)
        if _email_otp_response_error(response):
            logger.warning(
                "%s[OTP] validate 响应被 HTML 挑战替换：status=%s content_type=%s",
                _log_prefix(driver),
                response.get("status"),
                response.get("contentType") or "-",
            )
            return 'challenge'
        if not _is_email_verification_page(driver):
            return 'accepted'
        last = _email_otp_page_state(driver)
        server_error = _email_otp_server_error(last)
        if server_error == "invalid_content_type":
            return 'challenge'
        if server_error:
            return 'server_error'
        invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in (last.get('inputs') or []))
        if invalid or (last.get('errors') or []):
            return 'invalid'
    response = _read_email_otp_validate_response(driver)
    if _email_otp_response_error(response):
        logger.warning(
            "%s[OTP] validate 响应被 HTML 挑战替换：status=%s content_type=%s",
            _log_prefix(driver),
            response.get("status"),
            response.get("contentType") or "-",
        )
        return 'challenge'
    if not _is_email_verification_page(driver):
        return 'accepted'
    last = _email_otp_page_state(driver)
    server_error = _email_otp_server_error(last)
    if server_error == "invalid_content_type":
        return 'challenge'
    if server_error:
        return 'server_error'
    invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in (last.get('inputs') or []))
    if invalid or (last.get('errors') or []):
        return 'invalid'
    return 'pending'


def _click_continue(driver) -> None:
    _click_any(driver, [
        "button[type='submit']",
        "//button[contains(., 'Continue')]",
        "//button[contains(., '继续')]",
        "//button[contains(., 'Sign up')]",
        "//button[contains(., 'Create')]",
        "//button[contains(., 'Next')]",
    ], timeout=20)


def _maybe_accept(driver) -> None:
    # 只处理明确的 cookie/consent 弹层按钮；不要用 “Continue” 兜底，
    # 非日本出口时 “Continue with Google” 也会命中，导致误点 Google 登录。
    for selectors in ([
        "button#onetrust-accept-btn-handler",
        "button[data-testid='cookie-accept']",
        "button[data-testid='accept-cookies']",
        "//button[contains(., 'Accept')]",
        "//button[contains(., '同意')]",
        "//button[contains(., 'Agree')]",
    ],):
        try:
            _click_any(driver, selectors, timeout=3)
            time.sleep(0.5)
        except Exception:
            pass


def _page_snapshot(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const inputs = [...document.querySelectorAll('input,select,textarea')].map(el => ({
          tag: el.tagName, type: el.getAttribute('type') || '', name: el.getAttribute('name') || '',
          id: el.id || '', placeholder: el.getAttribute('placeholder') || '',
          autocomplete: el.getAttribute('autocomplete') || '', aria: el.getAttribute('aria-label') || '',
          value: el.value || '', visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        })).filter(x => x.visible).slice(0, 30);
        const buttons = [...document.querySelectorAll('button,a[role=button],input[type=submit]')].map(el => ({
          text: (el.innerText || el.value || el.getAttribute('aria-label') || '').trim(),
          type: el.getAttribute('type') || '', visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length),
          disabled: !!el.disabled
        })).filter(x => x.visible).slice(0, 30);
        const widgets = [...document.querySelectorAll('[role=spinbutton], .react-aria-Select, [data-testid="hidden-select-container"] select')].map(el => ({
          tag: el.tagName, role: el.getAttribute('role') || '', dataType: el.getAttribute('data-type') || '',
          aria: el.getAttribute('aria-label') || '', text: (el.innerText || el.textContent || '').trim().slice(0, 80),
          visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        })).slice(0, 30);
        return {url: location.href, title: document.title, text: (document.body?.innerText || '').slice(0, 2000), inputs, buttons, widgets};
        """) or {}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "url": getattr(driver, 'current_url', '')}


def _has_access_token(driver) -> bool:
    try:
        result = driver.execute_async_script(r"""
        const done = arguments[0];
        fetch('https://chatgpt.com/api/auth/session', {credentials:'include'})
          .then(r => r.json()).then(j => done(Boolean(j && j.accessToken)))
          .catch(() => done(false));
        """)
        return bool(result)
    except Exception:
        return False


def _is_profile_like(snapshot: dict) -> bool:
    """资料页识别：兼容 about-you/profile；年龄/生日控件可能不是 input，而是 React Aria widget。"""
    url = str(snapshot.get('url') or '').lower()
    inputs = snapshot.get('inputs') or []
    widgets = snapshot.get('widgets') or []
    attrs = ' '.join(
        ' '.join(str(i.get(k) or '') for k in ('name', 'id', 'placeholder', 'autocomplete', 'aria', 'type')).lower()
        for i in inputs
    )
    widget_attrs = ' '.join(
        ' '.join(str(i.get(k) or '') for k in ('role', 'dataType', 'aria', 'text', 'tag')).lower()
        for i in widgets
    )
    has_profile_url = any(x in url for x in ('about-you', 'profile', 'signup/profile', 'create-account/profile'))
    has_name_field = (
        'autocomplete name' in attrs
        or ' name ' in f' {attrs} '
        or 'fullname' in attrs
        or 'full_name' in attrs
        or 'firstname' in attrs
        or 'lastname' in attrs
    )
    has_age_or_birth_field = any(x in f' {attrs} {widget_attrs} ' for x in (
        ' age', '-age', '_age', 'birth', 'birthday', 'birthdate',
        ' month', '-month', '_month', 'data-type month',
        ' day', '-day', '_day', 'data-type day',
        ' year', '-year', '_year', 'data-type year',
        'spinbutton', 'react-aria-select', 'type number',
    ))
    # about-you/profile URL 本身已经足够强；部分新版页面会用无 name 的 React Aria 控件。
    return has_profile_url and (has_name_field or has_age_or_birth_field or bool(inputs) or bool(widgets))


def _is_profile_page(driver) -> bool:
    """Return whether the current browser page is the post-OTP profile form."""
    return _is_profile_like(_page_snapshot(driver))


def _set_element_value(driver, el, value: str) -> None:
    """兼容 React 受控输入框：用原生 setter 设置值并派发 input/change。"""
    driver.execute_script(r"""
    const el = arguments[0];
    const value = String(arguments[1]);
    const tag = (el.tagName || '').toLowerCase();
    el.scrollIntoView({block:'center'});
    el.focus();
    if (tag === 'select') {
      el.value = value;
    } else {
      const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(el, value);
      else el.value = value;
    }
    el.dispatchEvent(new Event('input', {bubbles:true}));
    el.dispatchEvent(new Event('change', {bubbles:true}));
    el.blur();
    """, el, value)


def _select_or_type(driver, selectors: list[str], value: str, timeout: int = 3) -> bool:
    try:
        el = _find_any(driver, selectors, timeout=timeout)
    except Exception:
        return False
    try:
        tag = (el.tag_name or '').lower()
        if tag == 'select':
            if el.__class__.__name__ == 'CloakElement':
                driver.execute_script(r"""
                const el = arguments[0], value = String(arguments[1]);
                const n = parseInt(value, 10);
                const opts = [...el.options];
                const match = opts.find(o => o.value === value)
                  || opts.find(o => (o.textContent || '').trim() === value)
                  || opts[Math.max(0, n - 1)];
                if (match) el.value = match.value; else el.value = value;
                el.dispatchEvent(new Event('input', {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                """, el, str(value))
            else:
                from selenium.webdriver.support.ui import Select
                sel = Select(el)
                try:
                    sel.select_by_value(str(int(value)))
                except Exception:
                    try:
                        sel.select_by_visible_text(str(int(value)))
                    except Exception:
                        # 月份 select 可能是 0-based，也可能是 1-based；先 value/text，不行再 index。
                        sel.select_by_index(max(0, int(value)-1))
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', {bubbles:true}));", el)
        else:
            try:
                el.clear()
            except Exception:
                pass
            time.sleep(random.uniform(0.08, 0.24))
            _send_keys_humanly(el, str(value))
        return True
    except Exception as exc:
        logger.debug('%s 填写字段失败 selectors=%s value=%s err=%s', _log_prefix(driver), selectors, value, exc)
        return False


def _fill_birthday_or_age(driver, birthday: str, age: int) -> str | None:
    """填写 about-you 的年龄/生日控件。

    参考 FlowPilot：优先处理直接年龄 input；否则兼容 hidden birthday/date、原生年月日
    select/input、React Aria hidden native select、role=spinbutton[data-type=year/month/day]。
    返回 age / birthday / ymd / react_select / spinbutton / None。
    """
    y, m, d = birthday.split('-')
    result = driver.execute_script(r"""
    const birthday = String(arguments[0]);
    const year = String(arguments[1]);
    const month = String(Number(arguments[2]));
    const month2 = String(arguments[2]).padStart(2, '0');
    const day = String(Number(arguments[3]));
    const day2 = String(arguments[3]).padStart(2, '0');
    const age = String(arguments[4]);
    const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
      && !el.disabled && !el.readOnly;
    const setValue = (el, value) => {
      if (!el) return false;
      el.scrollIntoView?.({block:'center'});
      el.focus?.();
      const tag = (el.tagName || '').toLowerCase();
      const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype
        : tag === 'select' ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      if (setter) setter.call(el, String(value)); else el.value = String(value);
      if (tag === 'select') {
        [...el.options].forEach(opt => { opt.selected = String(opt.value) === String(value); });
      }
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
      el.blur?.();
      return true;
    };
    const ageInput = [...document.querySelectorAll('input[name="age"], input#age, input[id$="-age"], input[type="number"]')]
      .find(visible);
    if (ageInput && setValue(ageInput, age)) return {ok:true, mode:'age'};

    const dateInput = [...document.querySelectorAll('input[name="birthdate"], input[type="date"], input[name="birthday"]')]
      .find(el => visible(el) || String(el.getAttribute('type') || '').toLowerCase() === 'date');
    if (dateInput && setValue(dateInput, birthday)) return {ok:true, mode:'birthday'};

    const setFirst = (selectors, values) => {
      for (const sel of selectors) {
        for (const el of [...document.querySelectorAll(sel)]) {
          if (!visible(el)) continue;
          for (const val of values) {
            if (el.tagName === 'SELECT') {
              const has = [...el.options].some(o => String(o.value) === String(val) || String(o.textContent || '').trim() === String(val));
              if (!has) continue;
            }
            if (setValue(el, val)) return true;
          }
        }
      }
      return false;
    };
    const yOk = setFirst(['select[name="year"]','input[name="year"]','select[id*="year"]','input[id*="year"]'], [year]);
    const mOk = setFirst(['select[name="month"]','input[name="month"]','select[id*="month"]','input[id*="month"]'], [month, month2]);
    const dOk = setFirst(['select[name="day"]','input[name="day"]','select[id*="day"]','input[id*="day"]'], [day, day2]);
    if (yOk && mOk && dOk) {
      const hidden = document.querySelector('input[name="birthday"]');
      if (hidden) setValue(hidden, birthday);
      return {ok:true, mode:'ymd'};
    }

    // React Aria Select 通常有 hidden native select；不依赖标签文字，按 option 数值范围和 DOM 顺序推断年/月/日。
    const selects = [...document.querySelectorAll('[data-testid="hidden-select-container"] select, .react-aria-Select select, select')]
      .filter(el => !el.disabled);
    const nums = sel => [...sel.options].map(o => Number(o.value)).filter(Number.isFinite);
    const maxNum = sel => Math.max(...nums(sel), -Infinity);
    const minNum = sel => Math.min(...nums(sel), Infinity);
    const hasOption = (sel, val) => [...sel.options].some(o => String(o.value) === String(val));
    const yearSelects = selects.filter(sel => hasOption(sel, year) && maxNum(sel) > 1900);
    const smallSelects = selects.filter(sel => !yearSelects.includes(sel));
    const monthSelects = smallSelects.filter(sel => (hasOption(sel, month) || hasOption(sel, month2)) && minNum(sel) <= 1 && maxNum(sel) <= 12);
    const daySelects = smallSelects.filter(sel => (hasOption(sel, day) || hasOption(sel, day2)) && maxNum(sel) >= 28);
    if (yearSelects.length && monthSelects.length && daySelects.length) {
      const ys = yearSelects[0];
      let ms = monthSelects[0];
      let ds = daySelects.find(x => x !== ms) || daySelects[0];
      setValue(ys, year);
      setValue(ms, hasOption(ms, month) ? month : month2);
      setValue(ds, hasOption(ds, day) ? day : day2);
      const hidden = document.querySelector('input[name="birthday"]');
      if (hidden) setValue(hidden, birthday);
      return {ok:true, mode:'react_select'};
    }

    const spinYear = document.querySelector('[role="spinbutton"][data-type="year"]');
    const spinMonth = document.querySelector('[role="spinbutton"][data-type="month"]');
    const spinDay = document.querySelector('[role="spinbutton"][data-type="day"]');
    if (spinYear && spinMonth && spinDay) return {ok:false, mode:'spinbutton_needed'};
    return {ok:false, mode:'missing'};
    """, birthday, y, m, d, str(age)) or {}
    if result.get('ok'):
        return str(result.get('mode') or 'birthday')
    if result.get('mode') != 'spinbutton_needed':
        return None

    try:
        from selenium.webdriver.common.by import By
        from selenium.webdriver.common.keys import Keys
        mod = Keys.COMMAND
        try:
            import platform
            if platform.system().lower() != 'darwin':
                mod = Keys.CONTROL
        except Exception:
            pass
        for selector, value in [
            ('[role="spinbutton"][data-type="year"]', y),
            ('[role="spinbutton"][data-type="month"]', str(m).zfill(2)),
            ('[role="spinbutton"][data-type="day"]', str(d).zfill(2)),
        ]:
            el = driver.find_element(By.CSS_SELECTOR, selector)
            driver.execute_script("arguments[0].scrollIntoView({block:'center'}); arguments[0].focus();", el)
            time.sleep(0.1)
            el.send_keys(mod, 'a')
            time.sleep(0.05)
            _send_keys_humanly(el, str(value), min_delay=0.06, max_delay=0.16)
            time.sleep(0.1)
            driver.execute_script("arguments[0].dispatchEvent(new Event('input', {bubbles:true})); arguments[0].dispatchEvent(new Event('change', {bubbles:true})); arguments[0].blur();", el)
        driver.execute_script(r"""
        const hidden = document.querySelector('input[name="birthday"]');
        if (hidden) {
          const value = arguments[0];
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
          if (setter) setter.call(hidden, value); else hidden.value = value;
          hidden.dispatchEvent(new Event('input', {bubbles:true}));
          hidden.dispatchEvent(new Event('change', {bubbles:true}));
        }
        """, birthday)
        return 'spinbutton'
    except Exception as exc:
        logger.debug('%s spinbutton 生日填写失败：%s', _log_prefix(driver), exc)
        return None


def _generate_roxy_password() -> str:
    """参考 FlowPilot 密码策略：8~64 位，含大小写、数字、符号。"""
    upper = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
    lower = 'abcdefghjkmnpqrstuvwxyz'
    digits = '23456789'
    symbols = '!@#$%^&*?_-+=' 
    groups = [upper, lower, digits, symbols]
    all_chars = ''.join(groups)
    chars = [random.choice(g) for g in groups]
    while len(chars) < 14:
        chars.append(random.choice(all_chars))
    random.shuffle(chars)
    return ''.join(chars)


def _registration_password() -> str:
    try:
        from config import register as _register_cfg
        configured = str(getattr(_register_cfg, 'REGISTER_PASSWORD', '') or '').strip()
        if configured:
            return configured
    except Exception:
        pass
    return _generate_roxy_password()


def _k12_device_profile_payload(device_profile: dict | None) -> dict:
    os_name = str((device_profile or {}).get("os") or "").strip().lower()
    roxy_os = {
        "windows": "Windows",
        "macos": "macOS",
        "linux": "Linux",
    }.get(os_name)
    return {"os": roxy_os} if roxy_os else {}


def _apply_k12_device_profile(driver, device_profile: dict | None) -> dict:
    """Keep the Roxy page fingerprint consistent with the K12 auth session."""
    profile = dict(device_profile or {})
    user_agent = str(profile.get("userAgent") or "").strip()
    locale = str(profile.get("locale") or "").strip()
    accept_language = str(profile.get("acceptLanguage") or "").strip()
    timezone_id = str(profile.get("timezoneId") or "").strip()
    platform = str(profile.get("platform") or "").strip()
    commands = []

    if user_agent:
        match = re.search(r"Chrome/([\d.]+)", user_agent)
        full_version = match.group(1) if match else ""
        major_version = full_version.split(".", 1)[0] if full_version else ""
        params = {
            "userAgent": user_agent,
            "acceptLanguage": accept_language or locale,
            "platform": platform or "Win32",
        }
        if major_version and full_version:
            params["userAgentMetadata"] = {
                "brands": [
                    {"brand": "Google Chrome", "version": major_version},
                    {"brand": "Chromium", "version": major_version},
                    {"brand": "Not.A/Brand", "version": "24"},
                ],
                "fullVersionList": [
                    {"brand": "Google Chrome", "version": full_version},
                    {"brand": "Chromium", "version": full_version},
                    {"brand": "Not.A/Brand", "version": "24.0.0.0"},
                ],
                "fullVersion": full_version,
                "platform": "Android" if bool(profile.get("isMobile")) else "Windows",
                "platformVersion": str(profile.get("osVersion") or "10.0.0"),
                "architecture": "" if bool(profile.get("isMobile")) else "x86",
                "model": "",
                "mobile": bool(profile.get("isMobile")),
                "bitness": "" if bool(profile.get("isMobile")) else "64",
                "wow64": False,
            }
        try:
            driver.execute_cdp_cmd("Network.setUserAgentOverride", params)
        except Exception:
            params.pop("userAgentMetadata", None)
            driver.execute_cdp_cmd("Network.setUserAgentOverride", params)
        commands.append("user_agent")

    if timezone_id:
        try:
            driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": timezone_id})
            commands.append("timezone")
        except Exception:
            # Roxy may lock timezone at Profile creation; keep that coherent Profile value.
            commands.append("timezone_roxy")
    if locale:
        try:
            driver.execute_cdp_cmd("Emulation.setLocaleOverride", {"locale": locale})
            commands.append("locale")
        except Exception:
            pass

    width = int(profile.get("viewportWidth") or 0)
    height = int(profile.get("viewportHeight") or 0)
    scale = float(profile.get("deviceScaleFactor") or 1)
    if width > 0 and height > 0:
        try:
            driver.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {
                "width": width,
                "height": height,
                "deviceScaleFactor": scale,
                "mobile": bool(profile.get("isMobile")),
                "screenWidth": int(profile.get("screenWidth") or width),
                "screenHeight": int(profile.get("screenHeight") or height),
            })
            commands.append("metrics")
        except Exception:
            commands.append("metrics_roxy")

    hardware_concurrency = int(profile.get("hardwareConcurrency") or 0)
    if hardware_concurrency > 0:
        try:
            driver.execute_cdp_cmd(
                "Emulation.setHardwareConcurrencyOverride",
                {"hardwareConcurrency": hardware_concurrency},
            )
            commands.append("hardware")
        except Exception:
            pass

    runtime_profile = json.dumps(profile, ensure_ascii=True).replace("</", "<\\/")
    source = f"""(() => {{
      const p = {runtime_profile};
      const define = (target, key, value) => {{
        try {{ Object.defineProperty(target, key, {{configurable: true, get: () => value}}); }} catch (_) {{}}
      }};
      define(navigator, 'webdriver', false);
      define(navigator, 'platform', p.platform);
      define(navigator, 'vendor', p.vendor);
      define(navigator, 'languages', p.languages);
      define(navigator, 'language', (p.languages || [])[0] || p.locale);
      define(navigator, 'hardwareConcurrency', p.hardwareConcurrency);
      define(navigator, 'deviceMemory', p.deviceMemory);
      define(navigator, 'maxTouchPoints', p.maxTouchPoints);
    }})()"""
    driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": source})
    commands.append("navigator")
    return {
        "commands": commands,
        "locale": locale,
        "timezone": timezone_id,
        "viewport": f"{width}x{height}" if width and height else "",
        "ua_major": re.search(r"Chrome/(\d+)", user_agent).group(1) if re.search(r"Chrome/(\d+)", user_agent) else "",
    }


def _restore_k12_auth_cookies(driver, cookies: list[dict]) -> int:
    payload = []
    for raw in cookies or []:
        name = str(raw.get("name") or "").strip()
        value = str(raw.get("value") or "")
        domain = str(raw.get("domain") or "").strip()
        if not name or not domain:
            continue
        item = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(raw.get("path") or "/"),
            "secure": bool(raw.get("secure")),
            "httpOnly": bool(raw.get("httpOnly")),
        }
        expires = raw.get("expires")
        try:
            expires_value = float(expires)
        except (TypeError, ValueError):
            expires_value = -1
        if expires_value > 0:
            item["expires"] = expires_value
        same_site = str(raw.get("sameSite") or "").strip().title()
        if same_site in {"Strict", "Lax", "None"}:
            item["sameSite"] = same_site
        payload.append(item)
    if not payload:
        raise RuntimeError("K12 OTP 前置流程没有返回可交接的认证 Cookie")
    driver.execute_cdp_cmd("Network.setCookies", {"cookies": payload})
    return len(payload)


def _run_k12_otp_prelude(email: str, proxy: str | None, otp_code: str | None) -> tuple[dict, str]:
    from core.k12_auto_registration import _run_bridge

    password = _registration_password()
    try:
        bridge = _run_bridge(
            email,
            password,
            str(proxy or ""),
            otp_code,
            stop_after_email_otp=True,
        )
    except Exception as exc:
        if _is_stop_requested_error(exc):
            raise
        raise RoxyChallengeError(
            f"K12 Sentinel/OTP 前置流程失败，切换代理重试：{type(exc).__name__}: {str(exc)[:180]}"
        ) from exc
    continue_url = str(bridge.get("continueUrl") or "").strip()
    parsed = urlparse(continue_url)
    about_you_ready = parsed.scheme == "https" and parsed.hostname == "auth.openai.com" and parsed.path == "/about-you"
    callback_ready = (
        parsed.scheme == "https"
        and parsed.hostname == "chatgpt.com"
        and parsed.path == "/api/auth/callback/openai"
    )
    if not about_you_ready and not callback_ready:
        raise RuntimeError(
            f"K12 OTP 前置流程返回了非预期交接地址：{parsed.scheme}://{parsed.hostname or '-'}{parsed.path}"
        )
    if not isinstance(bridge.get("cookies"), list):
        raise RuntimeError("K12 OTP 前置流程缺少认证 Cookie")
    return bridge, password


def _password_page_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const inputs = [...document.querySelectorAll('input')].map(el => ({
          type: el.getAttribute('type') || '', name: el.getAttribute('name') || '', id: el.id || '',
          autocomplete: el.getAttribute('autocomplete') || '', visible: visible(el), value: el.type === 'password' ? '<password>' : (el.value || '')
        })).slice(0, 30);
        const forms = [...document.querySelectorAll('form')].map(f => ({action: f.getAttribute('action') || ''}));
        const buttons = [...document.querySelectorAll('button,input[type="submit"]')].map(el => ({
          type: el.getAttribute('type') || '', name: el.getAttribute('name') || '', id: el.id || '',
          disabled: !!el.disabled, visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        })).slice(0, 30);
        return {url: location.href, inputs, forms, buttons};
        """) or {}
    except Exception as exc:
        return {"url": getattr(driver, "current_url", ""), "error": f"{type(exc).__name__}: {exc}"}


def _is_signup_password_page(driver) -> bool:
    state = _password_page_state(driver)
    url = str(state.get('url') or '').lower()
    if any(x in url for x in ('/create-account/password', '/u/signup/password', '/signup/password')):
        return True
    if '/log-in/password' in url:
        return False
    inputs = state.get('inputs') or []
    return any(
        i.get('visible') and (
            str(i.get('type') or '').lower() == 'password'
            or 'password' in str(i.get('name') or '').lower()
            or str(i.get('autocomplete') or '').lower() == 'new-password'
        )
        for i in inputs
    )


def _is_login_password_page(driver) -> bool:
    try:
        url = str(driver.current_url or '').lower()
    except Exception:
        url = ''
    if '/log-in/password' in url:
        return True
    state = _password_page_state(driver)
    url = str(state.get('url') or '').lower()
    return '/log-in/password' in url


def _click_signup_password_link_if_present(driver, timeout: int = 15) -> bool:
    """Switch a new-account email OTP transaction to its password branch."""
    if not _is_email_verification_page(driver):
        return False
    try:
        clicked = bool(driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const link = [...document.querySelectorAll('a[href]')].find(el => {
          try {
            return visible(el) && new URL(el.href, location.href).pathname === '/create-account/password';
          } catch (_) {
            return false;
          }
        });
        if (!link) return false;
        link.scrollIntoView({block:'center'});
        link.click();
        return true;
        """))
    except Exception as exc:
        logger.info("%s password signup link unavailable: %s", _log_prefix(driver), str(exc)[:120])
        return False
    if not clicked:
        return False
    end = time.time() + max(1, int(timeout))
    while time.time() < end:
        if _is_signup_password_page(driver):
            return True
        if not _is_email_verification_page(driver):
            break
        time.sleep(0.25)
    return _is_signup_password_page(driver)


def _click_passwordless_signup_if_present(driver) -> dict:
    """
    新版注册/登录流在 password 页可能默认要求密码。
    如果页面提供“使用一次性验证码”按钮，优先点击进入邮箱 OTP 页面。
    """
    try:
        return driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
        const enabled = el => !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
        const norm = s => String(s || '').replace(/\s+/g, '').toLowerCase();
        const candidates = [...document.querySelectorAll('button,a,input[type="submit"],[role="button"],[role="link"]')].filter(el => visible(el) && enabled(el));
        const isPasswordlessOtp = el => {
          const name = String(el.getAttribute('name') || '').toLowerCase();
          const value = String(el.getAttribute('value') || '').toLowerCase();
          const attrs = [
            el.id, name, value, el.getAttribute('aria-label'), el.getAttribute('title'),
            el.getAttribute('data-testid'), el.getAttribute('data-dd-action-name'),
            el.getAttribute('href'), el.getAttribute('formaction'),
            el.className, el.textContent
          ].join(' ').toLowerCase();
          const text = norm(el.textContent || el.getAttribute('value') || '');
          return (
            (name === 'intent' && value.includes('passwordless') && value.includes('send_otp')) ||
            (name === 'intent' && value.includes('passwordless') && value.includes('otp')) ||
            (name === 'intent' && /email[-_]?otp|send[-_]?otp|otp[-_]?send|login[-_]?code/.test(value)) ||
            (name === 'intent' && value === 'passwordless_signup_send_otp') ||
            (name === 'intent' && value === 'passwordless_login_send_otp') ||
            attrs.includes('passwordless_signup_send_otp') ||
            attrs.includes('passwordless_login_send_otp') ||
            /passwordless.*otp|otp.*passwordless|email[-_/]?otp|send[-_\s]?otp|otp[-_\s]?send|login[-_\s]?code|email.*login.*code|login.*code.*email|one[-_\s]?time.*code|code.*one[-_\s]?time/.test(attrs) ||
            /email.*code|code.*email|verification.*code|code.*verification|send.*code|code.*send/.test(attrs) ||
            text.includes('使用一次性验证码注册') ||
            text.includes('使用一次性验证码登录') ||
            text.includes('使用一次性验证码') ||
            text.includes('使用验证码登录') ||
            text.includes('验证码登录') ||
            text.includes('使用一次性驗證碼註冊') ||
            text.includes('使用一次性驗證碼登入') ||
            text.includes('使用驗證碼登入') ||
            text.includes('驗證碼登入') ||
            text.includes('一次性验证码') ||
            text.includes('一次性驗證碼') ||
            text.includes('メールでコード') ||
            /メール.*コード/.test(text) ||
            text.includes('コードでログイン') ||
            text.includes('認証コードでログイン') ||
            text.includes('ワンタイムコード') ||
            text.includes('認証コード') ||
            text.includes('인증코드로로그인') ||
            text.includes('이메일코드로로그인') ||
            text.includes('useonetimeregistrationcode') ||
            text.includes('useaone-timecodetosignup') ||
            text.includes('useaone-timecodetoregister') ||
            text.includes('useaone-timecodetologin') ||
            text.includes('continuewithaone-timecode') ||
            text.includes('loginwithaone-timecode') ||
            text.includes('signupwithaone-timecode') ||
            text.includes('one-timecode')
          );
        };
        const btn = candidates.find(isPasswordlessOtp);
        if (!btn) return {ok:false, reason:'missing_passwordless_button'};
        btn.scrollIntoView({block:'center'});
        const form = btn.closest('form');
        try {
          btn.dispatchEvent(new MouseEvent('pointerdown', {bubbles:true, cancelable:true, view:window}));
          btn.dispatchEvent(new MouseEvent('mousedown', {bubbles:true, cancelable:true, view:window}));
          btn.dispatchEvent(new MouseEvent('mouseup', {bubbles:true, cancelable:true, view:window}));
          btn.click();
        } catch (e) {
          if (form && typeof form.requestSubmit === 'function') form.requestSubmit(btn);
          else if (form) form.submit();
          else throw e;
        }
        return {
          ok:true,
          reason:'clicked_passwordless_send_otp',
          name: btn.getAttribute('name') || '',
          value: btn.getAttribute('value') || '',
          text: (btn.textContent || '').trim().slice(0, 80)
        };
        """) or {"ok": False, "reason": "empty_result"}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def _fill_password_page_if_present(
    driver,
    email: str,
    timeout: int = 25,
    password: str | None = None,
) -> str | None:
    """Prefer a real signup password and fall back to the existing OTP path."""
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        if _is_email_verification_page(driver):
            return None
        if _has_access_token(driver):
            return None
        last = _password_page_state(driver)
        is_signup_password = _is_signup_password_page(driver)
        is_login_password = _is_login_password_page(driver)
        if not (is_signup_password or is_login_password):
            time.sleep(0.5)
            continue
        if is_login_password:
            passwordless = _click_passwordless_signup_if_present(driver)
            if not passwordless.get('ok'):
                logger.info(
                    "%s 当前是登录密码页且没有可用的一次性验证码入口，交给 OTP 阶段：state=%s",
                    _log_prefix(driver),
                    last,
                )
                return None
            logger.info(
                "%s 当前账号无法创建密码，已回退一次性验证码登录：email=%s detail=%s",
                _log_prefix(driver),
                email,
                passwordless,
            )
            wait_end = time.time() + 20
            while time.time() < wait_end:
                if _is_email_verification_page(driver) or _has_access_token(driver):
                    return None
                time.sleep(0.5)
            return None
        selected_password = password or _registration_password()
        # The route can be visible before React hydrates its password form.
        # Wait briefly for the input to appear instead of treating an empty
        # transient DOM as a hard registration failure.
        hydrate_end = time.time() + 8
        while time.time() < hydrate_end and _is_signup_password_page(driver):
            state = _password_page_state(driver)
            if any(
                item.get("visible")
                and (
                    str(item.get("type") or "").lower() == "password"
                    or "password" in str(item.get("name") or "").lower()
                    or str(item.get("autocomplete") or "").lower() == "new-password"
                )
                for item in (state.get("inputs") or [])
            ):
                break
            time.sleep(0.4)
        logger.info("%s 检测到 create-account/password，准备设置密码（%s 位）：email=%s", _log_prefix(driver), len(selected_password), email)
        result = driver.execute_script(r"""
        const password = String(arguments[0]);
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const setValue = (el, value) => {
          el.scrollIntoView({block:'center'});
          el.focus();
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
          if (setter) setter.call(el, value); else el.value = value;
          el.dispatchEvent(new Event('input', {bubbles:true}));
          el.dispatchEvent(new Event('change', {bubbles:true}));
        };
        const input = [...document.querySelectorAll('input[type="password"],input[name*="password" i],input[autocomplete="new-password"]')]
          .find(visible);
        if (!input) return {ok:false, reason:'missing_password_input'};
        setValue(input, password);
        const form = input.closest('form');
        const scope = form || document;
        const buttons = [...scope.querySelectorAll('button,input[type="submit"]')]
          .filter(el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length) && !el.disabled && el.getAttribute('aria-disabled') !== 'true')
          .map((el, idx) => {
            const r = el.getBoundingClientRect();
            const ir = input.getBoundingClientRect();
            return {el, idx, below: r.top >= ir.bottom - 10, dist: Math.max(0, r.top - ir.bottom) + Math.abs((r.left+r.right-ir.left-ir.right)/2)/10};
          })
          .filter(x => x.below)
          .sort((a,b) => a.dist - b.dist || a.idx - b.idx);
        if (!buttons.length) return {ok:false, reason:'missing_submit'};
        buttons[0].el.scrollIntoView({block:'center'});
        buttons[0].el.click();
        return {ok:true, reason:'submitted_password'};
        """, selected_password) or {}
        if not result.get('ok'):
            passwordless = _click_passwordless_signup_if_present(driver)
            if passwordless.get('ok'):
                logger.warning(
                    "%s 注册密码无法提交，已回退一次性验证码：email=%s password_error=%s detail=%s",
                    _log_prefix(driver),
                    email,
                    result,
                    passwordless,
                )
                return None
            raise RuntimeError(f"密码页处理失败且无法回退一次性验证码：{result} state={last}")
        logger.info("%s 已填写并提交密码页", _log_prefix(driver))
        # 提交密码后通常进入邮箱验证码页，最多等一段时间。
        wait_end = time.time() + 20
        while time.time() < wait_end:
            if _is_email_verification_page(driver):
                logger.info("%s 密码提交后已进入邮箱验证码页", _log_prefix(driver))
                return selected_password
            if _has_access_token(driver):
                logger.info("%s 密码提交后已检测到登录态", _log_prefix(driver))
                return selected_password
            if not _is_signup_password_page(driver):
                return selected_password
            time.sleep(0.5)
        passwordless = _click_passwordless_signup_if_present(driver)
        if passwordless.get('ok'):
            logger.warning(
                "%s 注册密码提交后页面未前进，已回退一次性验证码：email=%s detail=%s",
                _log_prefix(driver),
                email,
                passwordless,
            )
            return None
        return selected_password
    logger.info("%s 未检测到密码页，继续后续流程 last=%s", _log_prefix(driver), last)
    return None


def _finish_signup_password_after_otp(
    driver,
    email: str,
    password: str | None,
) -> str | None:
    """Resubmit the same password when verified signup returns to its form."""
    state = _password_page_state(driver)
    has_visible_password = any(
        item.get("visible")
        and (
            str(item.get("type") or "").lower() == "password"
            or "password" in str(item.get("name") or "").lower()
            or str(item.get("autocomplete") or "").lower() == "new-password"
        )
        for item in (state.get("inputs") or [])
    )
    if not has_visible_password or _is_login_password_page(driver):
        return password
    logger.info(
        "%s OTP 验证后返回创建密码页，使用同一密码完成注册：email=%s",
        _log_prefix(driver),
        email,
    )
    return _fill_password_page_if_present(
        driver,
        email,
        timeout=20,
        password=password,
    ) or password


def _recover_email_otp_after_password(
    driver,
    email: str,
    *,
    max_attempts: int = 3,
) -> None:
    """Complete the fresh OTP challenge created by a repeated password submit."""

    attempts = max(1, int(max_attempts or 1))
    try:
        for attempt in range(1, attempts + 1):
            _wait_for_cloudflare_exit(driver, "等待密码恢复后的邮箱验证码页")
            if not _is_email_verification_page(driver):
                return

            otp_after_ts = time.time()
            resend = _click_resend_email_otp(driver, timeout=25)
            if resend.get("reason") == "verification_already_completed":
                return
            logger.warning(
                "%s 密码恢复后重新进入邮箱验证码页，已重发并等待新验证码（%s/%s）",
                _log_prefix(driver),
                attempt,
                attempts,
            )
            human_delay("api")
            _install_email_otp_response_hook(driver)
            _clear_email_otp_validate_responses(driver)
            try:
                otp = wait_for_otp(email, after_ts=otp_after_ts)
            except Exception:
                if attempt >= attempts:
                    raise
                continue

            _clear_otp_inputs(driver)
            _type_otp(driver, otp)
            logger.info("%s [OTP] 已填写密码恢复后的新邮箱验证码", _log_prefix(driver))
            human_delay("otp_input")
            outcome = _wait_after_email_otp_submit(driver, timeout=3)
            if outcome == "pending":
                try:
                    _click_continue(driver)
                except Exception:
                    pass
                outcome = _wait_after_email_otp_submit(driver, timeout=10)

            if outcome == "accepted" or not _is_email_verification_page(driver):
                logger.info("%s [OTP] 密码恢复后的邮箱验证码已通过", _log_prefix(driver))
                return
            if outcome == "challenge":
                response = _read_email_otp_validate_response(driver)
                if _recover_email_otp_cloudflare(driver, response):
                    driver.get("https://auth.openai.com/email-verification")
                    continue
                raise RoxyChallengeError("密码恢复后的 email-otp/validate 返回 Cloudflare 挑战页")
            if outcome == "server_error":
                raise RuntimeError("密码恢复后的邮箱验证码提交返回认证服务错误页")

        raise RuntimeError("密码恢复后仍反复返回邮箱验证码页，已达到最大重试次数")
    except Exception as exc:
        exc.email_consumed = True
        raise


def _accept_profile_consents(driver) -> int:
    """about-you/profile 下出现韩国/日本个人信息同意协议时，默认全部勾选。

    不依赖可见文字；优先处理 allCheckboxes，再处理所有必选 consent checkbox。
    """
    try:
        result = driver.execute_script(r"""
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled;
        const isChecked = el => el.checked === true || String(el.getAttribute('aria-checked') || el.closest('[role="checkbox"]')?.getAttribute('aria-checked') || '').toLowerCase() === 'true';
        const mark = el => {
          if (!el || isChecked(el)) return false;
          const label = el.closest('label');
          try {
            (label && visible(label) ? label : el).scrollIntoView({block:'center'});
            (label && visible(label) ? label : el).click();
          } catch (_) {}
          if (!isChecked(el)) {
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'checked')?.set;
            if (setter) setter.call(el, true); else el.checked = true;
            el.dispatchEvent(new MouseEvent('click', {bubbles:true}));
            el.dispatchEvent(new Event('input', {bubbles:true}));
            el.dispatchEvent(new Event('change', {bubbles:true}));
          }
          return isChecked(el);
        };
        const all = [...document.querySelectorAll('input[type="checkbox"]')]
          .filter(el => visible(el) || visible(el.closest('label')));
        if (!all.length) return {count:0, names:[]};
        const byName = name => all.find(el => String(el.name || '').toLowerCase() === name.toLowerCase());
        const ordered = [];
        const add = el => { if (el && !ordered.includes(el)) ordered.push(el); };
        add(byName('allCheckboxes'));
        for (const name of ['personalInfoConsent', 'thirdPartyConsent', 'overseasTransferConsent']) add(byName(name));
        for (const el of all) {
          const n = String(el.name || '').toLowerCase();
          const id = String(el.id || '').toLowerCase();
          if (/consent|checkbox|agree|required|personal|third|overseas/.test(`${n} ${id}`)) add(el);
        }
        // about-you/profile 页面里的 checkbox 基本都是必选 consent；剩余可见 checkbox 也全部勾选。
        for (const el of all) add(el);
        const clicked = [];
        for (const el of ordered) {
          if (mark(el)) clicked.push(el.name || el.id || 'checkbox');
        }
        return {count: clicked.length, names: clicked};
        """) or {}
        count = int(result.get('count') or 0)
        if count:
            logger.info("%s 已勾选 about-you/profile 同意协议复选框：%s", _log_prefix(driver), result.get('names'))
        return count
    except Exception as exc:
        logger.debug('%s 勾选 profile consent 失败：%s', _log_prefix(driver), exc)
        return 0


def _auth_transient_error_kind(snapshot: dict) -> str:
    """Classify retryable auth error shells rendered before the profile page."""
    text = " ".join(
        str(snapshot.get(key) or "")
        for key in ("title", "text")
    ).lower()
    if "operation timed out" in text:
        return "operation_timed_out"
    if "failed to fetch" in text:
        return "failed_to_fetch"
    return ""


def _retry_profile_failed_fetch_if_present(driver) -> bool:
    """Retry a recognized transient auth error shell before about-you renders."""
    try:
        return bool(driver.execute_script(r"""
        const body = String(document.body?.innerText || '').toLowerCase();
        const retryable = body.includes('failed to fetch') || body.includes('operation timed out');
        if (!retryable) return false;
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
        const buttons = [...document.querySelectorAll('button,[role="button"],input[type="submit"]')].filter(visible);
        const retry = buttons.find(el => /try\s*again|retry|もう一度試す|再試行|重试|重試|다시\s*시도/.test(String(el.textContent || el.value || '').toLowerCase()))
          || (buttons.length === 1 ? buttons[0] : null);
        if (!retry) return false;
        retry.scrollIntoView({block:'center'});
        retry.click();
        return true;
        """))
    except Exception:
        return False


def _complete_profile_page(
    driver,
    name: str,
    birthday: str,
    timeout: int = 45,
    *,
    email: str | None = None,
    password: str | None = None,
) -> bool:
    """等待并完成姓名/生日页；认证重试回到密码页时恢复原注册步骤。"""
    end = time.time() + timeout
    y, m, d = birthday.split('-')
    from datetime import date
    today = date.today()
    age = today.year - int(y) - ((today.month, today.day) < (int(m), int(d)))
    last_snapshot = {}
    transient_error_retries = 0
    password_page_recoveries = 0
    email_otp_recoveries = 0
    while time.time() < end:
        time.sleep(1)
        if _has_access_token(driver):
            logger.info('%s 已检测到登录态，资料页可能已跳过', _log_prefix(driver))
            return False
        snap = _page_snapshot(driver)
        last_snapshot = snap
        transient_error = _auth_transient_error_kind(snap)
        if transient_error:
            if (
                transient_error_retries < 2
                and _retry_profile_failed_fetch_if_present(driver)
            ):
                transient_error_retries += 1
                logger.warning(
                    "%s 认证页临时错误 %s，已点击重试（%s/2）：url=%s",
                    _log_prefix(driver),
                    transient_error,
                    transient_error_retries,
                    snap.get("url"),
                )
                time.sleep(2)
                continue
            raise RoxyChallengeError(
                "认证服务临时错误持续存在，切换新 Profile 和代理："
                f"{transient_error} url={snap.get('url') or '-'}"
            )
        if email and _is_email_verification_page(driver):
            if email_otp_recoveries >= 1:
                error = RuntimeError(
                    "密码恢复后反复返回邮箱验证码页，停止重复验证："
                    f"url={snap.get('url') or '-'}"
                )
                error.email_consumed = True
                raise error
            email_otp_recoveries += 1
            _recover_email_otp_after_password(driver, email)
            _check_manual_stop()
            continue
        if email and _is_signup_password_page(driver):
            if password_page_recoveries >= 2:
                raise RuntimeError(
                    "认证页重试后反复返回注册密码页，停止重复提交："
                    f"url={snap.get('url') or '-'}"
                )
            password_page_recoveries += 1
            logger.warning(
                "%s 认证页重试后返回注册密码页，使用原密码恢复流程（%s/2）：url=%s",
                _log_prefix(driver),
                password_page_recoveries,
                snap.get("url"),
            )
            recovered_password = _fill_password_page_if_present(
                driver,
                email,
                timeout=max(5, min(20, int(end - time.time()))),
                password=password,
            )
            if recovered_password:
                password = recovered_password
            _check_manual_stop()
            continue
        if not _is_profile_like(snap):
            logger.info('%s 等待资料页中：url=%s', _log_prefix(driver), snap.get('url'))
            continue

        logger.info('%s 检测到资料页，开始填写姓名生日：url=%s inputs=%s', _log_prefix(driver), snap.get('url'), snap.get('inputs'))
        name_ok = False
        # 常见单姓名字段
        for selectors in [
            ["input[name='name']", "input[name='fullName']", "input[name='full_name']", "input[autocomplete='name']"],
            ["input[placeholder*='Name']", "input[placeholder*='name']", "input[aria-label*='Name']", "input[aria-label*='name']"],
        ]:
            if _select_or_type(driver, selectors, name, timeout=3):
                logger.info("%s 已填写姓名字段：%s", _log_prefix(driver), name)
                name_ok = True
                break
        # 兼容 first/last 分开
        if not name_ok:
            parts = name.split(' ', 1)
            first = parts[0]
            last = parts[1] if len(parts) > 1 else 'User'
            first_ok = _select_or_type(driver, ["input[name='firstName']", "input[name='first_name']", "input[placeholder*='First']", "input[aria-label*='First']"], first, timeout=2)
            last_ok = _select_or_type(driver, ["input[name='lastName']", "input[name='last_name']", "input[placeholder*='Last']", "input[aria-label*='Last']"], last, timeout=2)
            name_ok = first_ok or last_ok

        birth_mode = _fill_birthday_or_age(driver, birthday, age)
        birth_ok = bool(birth_mode)
        if birth_ok:
            if birth_mode == 'age':
                logger.info("%s 已填写年龄字段：%s", _log_prefix(driver), age)
            else:
                logger.info("%s 已填写生日字段 mode=%s value=%s", _log_prefix(driver), birth_mode, birthday)

        if not name_ok or not birth_ok:
            logger.warning('%s 资料页字段未填完整 name_ok=%s birth_ok=%s snapshot=%s', _log_prefix(driver), name_ok, birth_ok, snap)
            continue

        _accept_profile_consents(driver)
        human_delay('form')
        return _submit_profile_and_wait(driver, timeout=max(20, min(60, int(timeout))))
    raise RuntimeError(f'等待/填写资料页超时，最后页面：{last_snapshot}')


def _click_if_enabled_submit(driver) -> bool:
    """Submit the profile with a native WebDriver click, then use form submission as fallback."""
    try:
        from selenium.webdriver.common.by import By

        selectors = "form button[type='submit'], form input[type='submit'], button[type='submit']"
        for element in driver.find_elements(By.CSS_SELECTOR, selectors):
            try:
                if not element.is_displayed() or not element.is_enabled():
                    continue
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
                element.click()
                setattr(driver, "_roxy_profile_submit_mode", "webdriver_click")
                return True
            except Exception:
                continue
    except Exception:
        pass
    try:
        submitted = bool(driver.execute_script(r"""
        const visible = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const forms = [...document.querySelectorAll('form')].filter(visible);
        for (const form of forms) {
          const submit = form.querySelector('button[type="submit"], input[type="submit"]');
          if (submit && visible(submit) && !submit.disabled && typeof form.requestSubmit === 'function') {
            form.requestSubmit(submit);
            return true;
          }
        }
        return false;
        """))
        if submitted:
            setattr(driver, "_roxy_profile_submit_mode", "request_submit")
        return submitted
    except Exception:
        return False


def _submit_profile_and_wait(driver, timeout: int = 45) -> bool:
    """Submit about-you and require a real create_account response or ChatGPT callback."""
    _reset_create_account_activity(driver)
    deadline = time.time() + max(10, int(timeout))
    click_attempt = 0
    next_click_at = 0.0
    last_activity = {"requests": 0, "responses": [], "failures": []}
    while time.time() < deadline:
        _check_manual_stop()
        current_url = str(getattr(driver, "current_url", "") or "")
        if "chatgpt.com" in current_url:
            logger.info("%s 资料提交后已进入 ChatGPT 回调页面", _log_prefix(driver))
            return True

        last_activity = _read_create_account_activity(driver)
        responses = last_activity.get("responses") or []
        if responses:
            response = responses[-1]
            status = int(response.get("status") or 0)
            detail = _create_account_response_detail(response)
            logger.info(
                "%s create_account 响应 status=%s content_type=%s detail=%s",
                _log_prefix(driver),
                status,
                response.get("contentType") or "-",
                detail,
            )
            if status < 200 or status >= 300:
                raise RuntimeError(f"create_account 请求失败: HTTP {status} {detail}")

            continue_url = ""
            try:
                payload = json.loads(str(response.get("body") or "{}"))
                if isinstance(payload, dict):
                    page = payload.get("page") if isinstance(payload.get("page"), dict) else {}
                    page_payload = page.get("payload") if isinstance(page.get("payload"), dict) else {}
                    continue_url = str(page_payload.get("url") or payload.get("continue_url") or "")
            except Exception:
                pass
            parsed = urlparse(continue_url)
            if (
                continue_url
                and parsed.scheme == "https"
                and parsed.hostname == "chatgpt.com"
                and parsed.path.startswith("/api/auth/callback/openai")
            ):
                logger.info("%s create_account 成功，主动跟随 ChatGPT OAuth 回调", _log_prefix(driver))
                _enable_roxy_post_auth_low_traffic(driver)
                driver.get(continue_url)
            return True

        requests = int(last_activity.get("requests") or 0)
        if requests == 0 and click_attempt < 3 and time.time() >= next_click_at:
            click_attempt += 1
            # Install the ChatGPT-only blocklist before the click. The click
            # can synchronously start the OAuth callback and application shell,
            # so installing it afterwards leaves a race for large JS bundles.
            _enable_roxy_post_auth_low_traffic(driver)
            if not _click_if_enabled_submit(driver):
                next_click_at = time.time() + 1
                continue
            logger.info(
                "%s 已提交资料 attempt=%s mode=%s，等待 create_account 响应",
                _log_prefix(driver),
                click_attempt,
                getattr(driver, "_roxy_profile_submit_mode", "unknown"),
            )
            next_click_at = time.time() + 4
        time.sleep(0.5)

    snapshot = _page_snapshot(driver)
    raise RuntimeError(
        "等待 create_account 响应超时: "
        f"requests={last_activity.get('requests', 0)} "
        f"responses={len(last_activity.get('responses') or [])} "
        f"failures={last_activity.get('failures') or []} page={snapshot}"
    )


def _read_chatgpt_session_once(driver) -> dict | None:
    """当前页面必须在 chatgpt.com；读取 /api/auth/session，拿不到 token 返回 None。"""
    script = r"""
    const done = arguments[0];
    const sessionUrl = new URL('/api/auth/session', window.location.origin);
    // Session rotation can race a cached response after checkout.  A unique
    // query plus explicit no-store makes this read reach the live auth route.
    sessionUrl.searchParams.set(
      'gcash_session_refresh',
      `${Date.now()}-${Math.random().toString(36).slice(2)}`
    );
    fetch(sessionUrl.toString(), {
      credentials: 'include',
      cache: 'no-store',
      headers: {'Cache-Control': 'no-cache', 'Pragma': 'no-cache'}
    })
      .then(r => r.json())
      .then(j => done({ok: true, data: j}))
      .catch(e => done({ok: false, error: String(e)}));
    """
    result = driver.execute_async_script(script)
    if result and result.get("ok"):
        data = result.get("data") or {}
        if data.get("accessToken"):
            logger.info("%s /api/auth/session 已返回 accessToken", _log_prefix(driver))
            return data
        logger.info("%s 等待 ChatGPT session 写入 accessToken，当前响应 keys=%s", _log_prefix(driver), list(data.keys()))
    return None


def _switch_to_chatgpt_window_if_any(driver) -> bool:
    """有些浏览器/适配层会在新窗口完成 callback；尝试切到已有 chatgpt.com 句柄。"""
    try:
        handles = list(getattr(driver, "window_handles", []) or [])
        current_handle = None
        try:
            current_handle = getattr(driver, "current_window_handle", None)
        except Exception:
            current_handle = None
        for handle in handles:
            try:
                driver.switch_to.window(handle)
                if "chatgpt.com" in str(getattr(driver, "current_url", "") or ""):
                    return True
            except Exception:
                continue
        if current_handle is not None:
            try:
                driver.switch_to.window(current_handle)
            except Exception:
                pass
    except Exception:
        pass
    return False


def _fetch_chatgpt_session(driver, timeout: int = 90, auto_jump_wait: int = 15) -> dict:
    """等待页面完成跳转并从 ChatGPT 页面内读取登录 session/accessToken。

    旧逻辑会在 auth.openai.com 上一直等到总超时，Cloak/部分 Chromium 场景下
    实际账号已创建成功但当前句柄 URL 没及时更新，导致白等 120 秒。现在只给
    自动跳转 `auto_jump_wait` 秒；超过后立即主动打开 chatgpt.com 读 session。
    """
    end = time.time() + timeout
    auto_jump_end = time.time() + max(3, int(auto_jump_wait or 15))
    last_data = None
    forced_chatgpt_open = False

    while time.time() < end:
        try:
            current = str(driver.current_url or '')
        except Exception:
            current = ''

        if 'chatgpt.com' not in current:
            if _switch_to_chatgpt_window_if_any(driver):
                current = str(getattr(driver, "current_url", "") or "")
            elif time.time() >= auto_jump_end and not forced_chatgpt_open:
                try:
                    logger.info("%s 未在 %ss 内观察到当前窗口跳转 chatgpt.com，主动打开 ChatGPT 内读取 session", _log_prefix(driver), int(auto_jump_wait or 15))
                    driver.get("https://chatgpt.com/")
                    forced_chatgpt_open = True
                    time.sleep(3)
                    current = str(getattr(driver, "current_url", "") or "")
                except Exception as exc:
                    last_data = f"{type(exc).__name__}: {exc}"
            else:
                time.sleep(1)
                continue

        if 'chatgpt.com' in current:
            try:
                data = _read_chatgpt_session_once(driver)
                if data:
                    return data
                last_data = "session 暂无 accessToken"
            except Exception as exc:
                last_data = f"{type(exc).__name__}: {exc}"
        time.sleep(2)

    raise RuntimeError(f"等待 /api/auth/session accessToken 超时，最后响应: {str(last_data)[:800]}")


def _check_manual_stop() -> None:
    try:
        from core.registration_service import check_stop_requested
        check_stop_requested()
    except ImportError:
        return


def _finish_verified_email_signup(
    driver,
    email: str,
    password: str | None,
) -> str | None:
    """Finish signup while preserving that email OTP already succeeded."""

    try:
        return _finish_signup_password_after_otp(driver, email, password)
    except Exception as exc:
        exc.email_consumed = True
        raise


def _run_direct_roxy_email_otp(driver, email: str, otp_code: str | None) -> str | None:
    otp_after_ts = time.time()
    entry_mode = _roxy_signup_entry_mode()
    if entry_mode == "k12_bootstrap":
        logger.warning("[Roxy注册][入口] 显式使用旧 K12 CSRF/signin 会话引导")
        _open_chatgpt_signup_entry(driver, email)
    else:
        logger.info("[Roxy注册][入口] 使用可见 ChatGPT UI，不发送自构造 CSRF/signin 请求")
        _open_chatgpt_signup_ui(driver)
    logger.info("[Roxy注册] 注册页面加载完成，准备继续邮箱流程：entry=%s", entry_mode)
    _maybe_accept(driver)
    _check_manual_stop()

    if _is_email_verification_page(driver):
        next_state = "password" if _click_signup_password_link_if_present(driver) else "otp"
        logger.info("[Roxy注册] 注册入口已直接恢复到邮箱验证码页")
    elif _is_signup_password_page(driver):
        next_state = "password"
        logger.info("[Roxy注册] 注册入口已直接恢复到注册密码页")
    else:
        next_state = _submit_email_and_wait_next(
            driver,
            email,
            attempts=3,
            allow_login_password=True,
        )
    _check_manual_stop()

    openai_password = None if next_state == "otp" else _fill_password_page_if_present(driver, email, timeout=25)
    _check_manual_stop()

    current_otp = otp_code
    max_otp_attempts = 3
    for otp_attempt in range(1, max_otp_attempts + 1):
        _wait_for_cloudflare_exit(driver, "等待邮箱验证码页")
        _install_email_otp_response_hook(driver)
        if current_otp is None:
            logger.info("[Roxy注册][OTP] 等待验证码：%s（第 %s/%s 次）", email, otp_attempt, max_otp_attempts)
            try:
                current_otp = wait_for_otp(email, after_ts=otp_after_ts)
            except Exception as exc:
                if otp_attempt >= max_otp_attempts:
                    raise
                logger.warning(
                    "[Roxy注册][OTP] 一直未收到验证码，重新发送后继续等待（下一轮 %s/%s）：%s: %s",
                    otp_attempt + 1, max_otp_attempts, type(exc).__name__, str(exc)[:180],
                )
                otp_after_ts = time.time()
                resend = _click_resend_email_otp(driver, timeout=25)
                if resend.get("reason") == "verification_already_completed":
                    logger.info("[Roxy注册][OTP] 重发前检测到验证码已通过，继续资料页")
                    return _finish_verified_email_signup(
                        driver, email, openai_password
                    )
                human_delay("api")
                current_otp = None
                continue
        logger.info("[Roxy注册][OTP] 收到验证码：%s", current_otp)
        _clear_email_otp_validate_responses(driver)
        _clear_otp_inputs(driver)
        _type_otp(driver, current_otp)
        logger.info("[Roxy注册][OTP] 已填写邮箱验证码")
        _check_manual_stop()
        human_delay("otp_input")
        outcome = _wait_after_email_otp_submit(driver, timeout=3)
        if outcome == "pending":
            try:
                _click_continue(driver)
                logger.info("[Roxy注册][OTP] 已显式提交邮箱验证码，等待资料页或登录态")
            except Exception as exc:
                logger.info("[Roxy注册][OTP] 页面未自动提交且未找到显式提交按钮：%s", str(exc)[:120])
            outcome = _wait_after_email_otp_submit(driver, timeout=10)
        else:
            logger.info("[Roxy注册][OTP] 页面自动提交后的状态：%s", outcome)
        if outcome == "accepted":
            return _finish_verified_email_signup(
                driver, email, openai_password
            )
        if outcome == "challenge":
            challenge_response = _read_email_otp_validate_response(driver)
            if _recover_email_otp_cloudflare(driver, challenge_response):
                logger.info("[Roxy注册][OTP] Cloudflare 已放行，返回验证码页重试当前验证码")
                driver.get("https://auth.openai.com/email-verification")
                _wait_for_cloudflare_exit(driver, "OTP challenge 放行后返回验证码页")
                _install_email_otp_response_hook(driver)
                _clear_email_otp_validate_responses(driver)
                _clear_otp_inputs(driver)
                _type_otp(driver, current_otp)
                human_delay("otp_input")
                outcome = _wait_after_email_otp_submit(driver, timeout=3)
                if outcome == "pending":
                    try:
                        _click_continue(driver)
                    except Exception:
                        pass
                    outcome = _wait_after_email_otp_submit(driver, timeout=10)
                if outcome == "accepted":
                    return _finish_verified_email_signup(
                        driver, email, openai_password
                    )
            raise RoxyChallengeError("email-otp/validate 返回 Cloudflare HTML 挑战页")
        if outcome == "server_error":
            raise RuntimeError("邮箱验证码提交后认证服务返回错误页")
        if otp_attempt >= max_otp_attempts:
            raise RuntimeError("邮箱验证码连续错误/过期或页面未跳转，已达到最大重试次数")
        retry_reason = {
            "invalid": "验证码错误或过期",
            "pending": "验证码提交后页面未跳转",
        }.get(outcome, f"未知提交状态 {outcome}")
        logger.warning(
            "[Roxy注册][OTP] %s，准备重新发送并获取新验证码（%s/%s）snapshot=%s",
            retry_reason, otp_attempt + 1, max_otp_attempts, _email_otp_page_state(driver),
        )
        otp_after_ts = time.time()
        resend = _click_resend_email_otp(driver, timeout=25)
        if resend.get("reason") == "verification_already_completed":
            logger.info("[Roxy注册][OTP] 重发期间页面已进入下一阶段，继续资料页")
            return _finish_verified_email_signup(
                driver, email, openai_password
            )
        human_delay("api")
        current_otp = None
    return openai_password


def _normalize_proxy_exit_payload(payload) -> dict:
    if not isinstance(payload, dict):
        raise RoxyChallengeError("代理出口检测返回格式异常")
    ip = str(payload.get("ip") or payload.get("query") or "").strip()
    if not ip:
        raise RoxyChallengeError("代理出口检测响应缺少 IP")
    return {
        "ip": ip,
        "country": str(
            payload.get("country")
            or payload.get("country_code")
            or payload.get("countryCode")
            or ""
        ).strip(),
    }


def _proxy_exit_check_urls() -> list[str]:
    configured = str(
        getattr(_cfg, "ROXY_PROXY_EXIT_CHECK_URL", "https://ipinfo.io/json") or ""
    ).strip()
    candidates = [
        configured,
        "https://api.ipify.org?format=json",
        "https://ifconfig.co/json",
        "https://ifconfig.me/ip",
    ]
    return list(dict.fromkeys(url for url in candidates if url))


def _parse_proxy_exit_body(raw) -> dict:
    text = str(raw or "").strip()
    if not text:
        raise RoxyProxyExitError("代理出口检测响应为空")
    try:
        payload = json.loads(text)
    except Exception:
        payload = None
    if isinstance(payload, dict):
        return _normalize_proxy_exit_payload(payload)
    candidate = text.strip('\\" \\t\\r\\n')
    try:
        ipaddress.ip_address(candidate)
    except ValueError as exc:
        raise RoxyProxyExitError("代理出口检测未返回有效 IP") from exc
    return {"ip": candidate, "country": ""}


def _preflight_proxy_exit(proxy_url: str) -> dict:
    timeout = max(1, int(getattr(_cfg, "ROXY_PROXY_PREFLIGHT_TIMEOUT", 20)))
    diagnostics = []
    for check_url in _proxy_exit_check_urls():
        try:
            response = requests.get(
                check_url,
                proxies={"http": proxy_url, "https": proxy_url},
                headers={"Accept": "application/json,text/plain"},
                timeout=timeout,
            )
            response.raise_for_status()
            return _parse_proxy_exit_body(response.text)
        except Exception as exc:
            diagnostics.append(f"{check_url}: {type(exc).__name__}: {str(exc)[:100]}")
    raise RoxyProxyExitError(
        "代理出口预检失败，无法验证代理出口；这不是已确认的 Cloudflare 页面挑战："
        + " | ".join(diagnostics)
    )


def _browser_proxy_exit(driver) -> dict:
    diagnostics = []
    for check_url in _proxy_exit_check_urls():
        try:
            driver.get(check_url)
            raw = driver.execute_script(
                "return document.body ? (document.body.innerText || document.body.textContent || '') : '';"
            )
            return _parse_proxy_exit_body(raw)
        except Exception as exc:
            diagnostics.append(f"{check_url}: {type(exc).__name__}: {str(exc)[:100]}")
    raise RoxyProxyExitError(
        "Roxy 浏览器出口检查失败，无法验证代理出口；这不是已确认的 Cloudflare 页面挑战："
        + " | ".join(diagnostics)
    )


def _same_rotating_proxy_network(expected_ip: str, actual_ip: str) -> bool:
    try:
        expected = ipaddress.ip_address(expected_ip)
        actual = ipaddress.ip_address(actual_ip)
    except ValueError:
        return False
    if expected.version != actual.version:
        return False
    prefix = 24 if expected.version == 4 else 64
    return ipaddress.ip_network(f"{expected}/{prefix}", strict=False) == ipaddress.ip_network(
        f"{actual}/{prefix}", strict=False
    )


def _verify_roxy_proxy_exit(
    driver,
    expected: dict,
    *,
    allow_rotating_network: bool = False,
) -> dict:
    actual = _browser_proxy_exit(driver)
    if actual["ip"] != expected["ip"]:
        expected_country = str(expected.get("country") or "").strip().upper()
        actual_country = str(actual.get("country") or "").strip().upper()
        same_country = not expected_country or not actual_country or expected_country == actual_country
        if (
            allow_rotating_network
            and same_country
            and _same_rotating_proxy_network(expected["ip"], actual["ip"])
        ):
            logger.info(
                "[Roxy注册][代理校验] 注册代理为轮换出口，同网段校验通过：预检=%s 浏览器=%s country=%s",
                expected["ip"],
                actual["ip"],
                actual_country or expected_country or "-",
            )
            return actual
        raise RoxyProxyExitError(
            "Roxy 浏览器未使用指定代理链，已阻止注册："
            f"预检出口={expected['ip']}，浏览器出口={actual['ip']}"
        )
    logger.info(
        "[Roxy注册][代理校验] 出口一致：ip=%s country=%s",
        actual["ip"],
        actual.get("country") or expected.get("country") or "-",
    )
    return actual


def _run_roxy_registration_once(
    email: str,
    name: str,
    birthday: str,
    proxy: str = None,
    otp_code: str = None,
    batch_dir: Path | None = None,
    release_email_on_failure: bool = True,
) -> dict:
    """在一个固定代理和一个全新 Roxy Profile 内执行一次注册。"""
    client = RoxyBrowserClient()
    opened = None
    driver = None
    email_consumed = False
    force_cleanup = False
    openai_password: str | None = None
    proxy_chain = None
    traffic_meter = None
    static_cache = None
    fingerprint_summary: dict[str, object] = {}
    traffic_summary: dict[str, object] = {}
    proxy_traffic_summary: dict[str, object] = {}
    registration_extra: dict[str, object] = {}
    roxy_proxy = str(proxy or "").strip() or None
    request_proxy = roxy_proxy
    try:
        if roxy_proxy and bool(getattr(_cfg, "ROXY_PROXY_CHAIN_ENABLED", False)):
            from core.proxy_chain import BrowserProxyChain

            proxy_chain_host = _roxy_proxy_advertise_host()
            proxy_chain = BrowserProxyChain(
                upstream_proxy=roxy_proxy,
                clash_proxy=str(getattr(_cfg, "ROXY_PROXY_CHAIN_CLASH_URL", "") or "").strip(),
                listen_host=proxy_chain_host,
                advertise_host=proxy_chain_host,
            )
            request_proxy = proxy_chain.start()
            logger.info(
                "[Roxy注册][代理链] 前置请求经本地链连接供应商；Roxy Profile 保留原始代理并继承系统代理：%s",
                str(getattr(_cfg, "ROXY_PROXY_CHAIN_CLASH_URL", "") or "").strip(),
            )

        expected_exit = None
        if request_proxy and bool(getattr(_cfg, "ROXY_VERIFY_PROXY_EXIT", True)):
            expected_exit = _preflight_proxy_exit(request_proxy)
            logger.info(
                "[Roxy注册][代理预检] 可用：ip=%s country=%s",
                expected_exit["ip"],
                expected_exit.get("country") or "-",
            )

        k12_prelude = None
        profile_payload = None
        if bool(getattr(_cfg, "ROXY_USE_K12_OTP_PRELUDE", True)):
            logger.info("[Roxy注册][K12前置] 开始 Sentinel + 邮箱 OTP 校验，后续仍由 Roxy 完成")
            k12_prelude, openai_password = _run_k12_otp_prelude(email, request_proxy, otp_code)
            email_consumed = True
            profile_payload = _k12_device_profile_payload(k12_prelude.get("deviceProfile"))
            logger.info(
                "[Roxy注册][K12前置] OTP 校验成功：cookies=%s roxy_os=%s",
                len(k12_prelude.get("cookies") or []),
                profile_payload.get("os") or "Roxy默认",
            )

        # Roxy owns the browser proxy route through the Profile's proxyInfo.
        # The workbench's shared local_proxy is intentionally not inserted
        # here; doing so adds an unnecessary local hop and breaks roxynet on
        # installations where the relay is not reachable from the profile.
        opened = client.open_profile(proxy_url=request_proxy, profile_payload=profile_payload)
        driver = _build_driver(opened)
        traffic_meter = install_selenium_traffic_meter(driver)
        _center_browser_window(driver)
        driver.set_page_load_timeout(int(_cfg.ROXY_SELENIUM_TIMEOUT))
        low_traffic = install_selenium_low_traffic(
            driver,
            enabled=bool(getattr(_cfg, "ROXY_LOW_TRAFFIC", False)),
        )
        if low_traffic.get("enabled"):
            logger.info(
                "[Roxy注册][省流] 已启用 CDP 请求拦截：patterns=%s；安全验证资源保持放行",
                low_traffic.get("patterns", 0),
            )
        elif low_traffic.get("error"):
            logger.warning(
                "[Roxy注册][省流] 当前 WebDriver 不支持 CDP 请求拦截，已回退正常加载：%s",
                low_traffic["error"],
            )
        static_cache = install_selenium_static_cache(
            driver,
            enabled=bool(getattr(_cfg, "ROXY_LOW_TRAFFIC", False))
            and bool(getattr(_cfg, "ROXY_STATIC_CACHE", True)),
            cache_max_age=30 * 24 * 60 * 60,
        )
        if static_cache.get("enabled"):
            logger.info("[Roxy][low traffic] shared public JS/CSS cache enabled")
        elif static_cache.get("error"):
            logger.warning(
                "[Roxy][low traffic] shared static cache unavailable; continuing with URL blocks: %s",
                static_cache["error"],
            )
        if expected_exit:
            _verify_roxy_proxy_exit(driver, expected_exit)
        _install_email_otp_response_hook(driver)
        logger.info("[Roxy注册] 开始：%s，profile=%s", email, opened.profile_id)

        k12_callback_ready = False
        if k12_prelude:
            applied_profile = _apply_k12_device_profile(driver, k12_prelude.get("deviceProfile"))
            logger.info(
                "[Roxy注册][K12交接] 已同步设备画像：ua=%s locale=%s timezone=%s viewport=%s commands=%s",
                applied_profile.get("ua_major") or "-",
                applied_profile.get("locale") or "-",
                applied_profile.get("timezone") or "-",
                applied_profile.get("viewport") or "-",
                ",".join(applied_profile.get("commands") or []),
            )
            cookie_count = _restore_k12_auth_cookies(driver, k12_prelude.get("cookies") or [])
            continue_url = str(k12_prelude.get("continueUrl") or "")
            parsed_continue = urlparse(continue_url)
            k12_callback_ready = (
                parsed_continue.scheme == "https"
                and parsed_continue.hostname == "chatgpt.com"
                and parsed_continue.path == "/api/auth/callback/openai"
            )
            logger.info(
                "[Roxy注册][K12交接] 已写入 %s 个认证 Cookie，打开%s",
                cookie_count,
                "OAuth 回调" if k12_callback_ready else "资料页",
            )
            _enable_roxy_post_auth_low_traffic(driver)
            driver.get(continue_url)
            _wait_for_cloudflare_exit(
                driver,
                "K12 OTP 交接后的 OAuth 回调" if k12_callback_ready else "K12 OTP 交接后的资料页",
            )
            human_delay("navigate")
            if not k12_callback_ready and not _is_profile_page(driver):
                raise RuntimeError(
                    f"K12 OTP Cookie 交接后未进入资料页：url={getattr(driver, 'current_url', '')}"
                )
        else:
            openai_password = _run_direct_roxy_email_otp(driver, email, otp_code)
            email_consumed = True

        # about-you / profile 信息页：必须完成或确认已有登录态，不能静默跳过。
        logger.info("[Roxy注册] 开始等待资料页/登录态")
        _check_manual_stop()
        profile_submitted = False if k12_callback_ready else _complete_profile_page(
            driver,
            name,
            birthday,
            timeout=60,
            email=email,
            password=openai_password,
        )
        if profile_submitted:
            # 给 OAuth 回调 / session cookie 写入一点时间。
            human_delay("post_auth")

        logger.info("[Roxy注册] 等待 ChatGPT 跳转并写入 session/accessToken")
        _enable_roxy_post_auth_low_traffic(driver)
        _check_manual_stop()
        session_info = _fetch_chatgpt_session(driver, timeout=120)
        access_token = session_info["accessToken"]
        logger.info("[Roxy注册] 已拿到 accessToken：%s", email)
        _check_manual_stop()

        session_material = _chatgpt_session_material(driver)
        if not session_material.get("cookies"):
            raise RuntimeError("Roxy 注册已取得 AT，但清理 Profile 前没有捕获到登录 Cookie")
        session_store_summary = {
            "source": "roxy_registration",
            "cookie_count": len(
                dict(session_material.get("storage_state") or {}).get("cookies") or []
            ),
            "has_storage_state_json": True,
            "has_session_token": bool(session_material.get("session_token")),
        }
        logger.info(
            "[Roxy注册] 清理 Profile 前已捕获续签登录态：%s cookies=%s session_token=%s",
            email,
            session_store_summary["cookie_count"],
            session_store_summary["has_session_token"],
        )

        fingerprint_summary = _collect_roxy_fingerprint_summary(driver, opened.profile_id)
        logger.info(
            "[Roxy][fingerprint] profile=%s fp=%s ua=%s platform=%s viewport=%sx%s dpr=%s hw=%s mem=%s tz=%s canvas=%s",
            fingerprint_summary.get("profile_hash", "-"),
            fingerprint_summary.get("fingerprint_hash", "-"),
            fingerprint_summary.get("ua_major", "-"),
            fingerprint_summary.get("platform", "-"),
            (fingerprint_summary.get("viewport") or {}).get("width", 0),
            (fingerprint_summary.get("viewport") or {}).get("height", 0),
            fingerprint_summary.get("devicePixelRatio", 0),
            fingerprint_summary.get("hardwareConcurrency", 0),
            fingerprint_summary.get("deviceMemory", 0),
            fingerprint_summary.get("timezone", "-"),
            fingerprint_summary.get("canvas_hash", "-"),
        )

        totp_secret = None
        if _twofa_cfg.ENABLE_2FA:
            logger.info("[Roxy注册][2FA] 复用当前指纹、Cookie 和代理出口开通 TOTP")
            _check_manual_stop()
            session_user = session_info.get("user")
            totp_secret = setup_2fa_from_selenium(
                driver,
                email,
                proxy=request_proxy,
                access_token=access_token,
                authenticated_email=(
                    str(session_user.get("email") or "")
                    if isinstance(session_user, dict)
                    else ""
                ),
            )
            logger.info("[Roxy注册][2FA] TOTP 已激活")

        codex_result = {
            "status": "skipped",
            "ok": True,
            "message": "ENABLE_CODEX_AUTO=False，跳过 Codex",
        }
        try:
            from config import codex as _codex_cfg
            if bool(getattr(_codex_cfg, "ENABLE_CODEX_AUTO", False)):
                # 注册流程本身已创建 Roxy 一号一环境。这里不能再新建第二个 Roxy 环境；
                # 复用当前注册窗口，先清理 Cookie/session/localStorage/cache，再开始 Codex 授权。
                from core.roxy_codex_oauth import run_roxy_codex_oauth
                logger.info("[Roxy注册][Codex] ENABLE_CODEX_AUTO=True，复用当前注册 Roxy 窗口执行 Codex 授权，不创建新环境")
                _check_manual_stop()
                codex_result = run_roxy_codex_oauth(
                    email,
                    password=openai_password,
                    totp_secret=totp_secret or "",
                    reuse_existing_profile=True,
                    existing_driver=driver,
                    existing_opened=opened,
                    force=True,
                    clear_existing_state=True,
                )
            else:
                logger.info("[Roxy注册][Codex] ENABLE_CODEX_AUTO=False，注册后跳过 Codex OAuth")
        except Exception as exc:
            codex_result = {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {str(exc)[:180]}"}

        if driver is not None and traffic_meter is not None:
            traffic_summary = dict(finalize_selenium_traffic_meter(driver, traffic_meter))
            traffic_summary["source"] = "browser_performance"
            traffic_summary["cache_hits"] = int((static_cache or {}).get("cache_hits") or 0)
            traffic_summary["cache_misses"] = int((static_cache or {}).get("cache_misses") or 0)
            traffic_summary["cache_saved_bytes"] = int((static_cache or {}).get("cache_saved_bytes") or 0)
            traffic_summary["cache_refreshes"] = int((static_cache or {}).get("cache_refreshes") or 0)
            traffic_summary["cache_refresh_bytes_planned"] = int(
                (static_cache or {}).get("cache_refresh_bytes_planned") or 0
            )
        if proxy_chain is not None and callable(getattr(proxy_chain, "traffic_totals", None)):
            proxy_traffic_summary = dict(proxy_chain.traffic_totals())
            proxy_traffic_summary["source"] = "proxy_chain"

        registration_extra = {
            "user": session_info.get("user"),
            "account": session_info.get("account"),
            "expires": session_info.get("expires"),
            "roxybrowser": {"profile_id": opened.profile_id, "open_result": opened.raw},
            "registration_password": openai_password,
            "proxy_used": proxy or "",
            "storage_state": session_material["storage_state"],
            "session_token": session_material["session_token"],
            "cookies": session_material["cookies"],
            "chatgpt_session_store": session_store_summary,
            "fingerprint_summary": fingerprint_summary,
            "two_factor_enabled": bool(openai_password and totp_secret),
            "browser_traffic": traffic_summary,
            "proxy_traffic": proxy_traffic_summary,
            "codex": codex_result,
        }
        account_id = save_account_data(
            email=email,
            access_token=access_token,
            totp_secret=totp_secret,
            email_source=resolve_email_source(email),
            proxy_used=proxy or None,
            batch_dir=batch_dir,
            extra=registration_extra,
        )
        codex_ok = codex_result.get("ok") or codex_result.get("status") == "skipped"
        return {
            "success": bool(codex_ok),
            "email": email,
            "account_id": account_id,
            "access_token": access_token,
            "session": session_info,
            "session_token": session_material["session_token"],
            "cookies": session_material["cookies"],
            "extra": registration_extra,
            "totp_secret": totp_secret,
            "codex": codex_result,
            "error": None if codex_ok else f"Codex 未完成: {codex_result.get('message')}",
        }
    except RoxyChallengeError as exc:
        force_cleanup = True
        # The outer profile/proxy retry loop must preserve whether an earlier
        # profile already completed OTP verification. Without this metadata,
        # the workbench cannot distinguish an unused mailbox from one that
        # should be quarantined after a later browser or proxy failure.
        exc.email_consumed = bool(
            getattr(exc, "email_consumed", False) or email_consumed
        )
        logger.warning("[Roxy注册][Cloudflare] 当前 Profile 已失效，立即关闭并交给外层换代理重试")
        raise
    except Exception as exc:
        email_consumed = bool(
            email_consumed or getattr(exc, "email_consumed", False)
        )
        if _is_stop_requested_error(exc):
            force_cleanup = True
            exc.email_consumed = email_consumed
            raise
        if _is_browser_session_lost(exc):
            force_cleanup = True
            challenge = RoxyChallengeError("浏览器会话失效，切换新 Profile 和代理")
            challenge.email_consumed = email_consumed
            raise challenge from exc
        logger.error("[Roxy注册] 失败：%s: %s", type(exc).__name__, exc)
        logger.debug("[Roxy注册] 失败详情", exc_info=True)
        # OTP 校验成功后邮箱已经被认证系统消费，后续失败也不能重新入池。
        if release_email_on_failure:
            try:
                from core.email_provider import release_email
                release_email(email, status="failed" if email_consumed else "available", note=f"Roxy注册失败: {str(exc)[:180]}")
            except Exception:
                pass
        return {
            "success": False,
            "email": email,
            "email_consumed": email_consumed,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
        }
    finally:
        if driver is not None and traffic_meter is not None:
            traffic = finalize_selenium_traffic_meter(driver, traffic_meter)
            traffic_summary = dict(traffic)
            logger.info(
                "[Roxy注册][流量] 上传=%s 下载=%s 总计=%s 请求=%s",
                _format_bytes(traffic["uploaded"]),
                _format_bytes(traffic["downloaded"]),
                _format_bytes(traffic["total"]),
                traffic["requests"],
            )
            top_hosts = sorted(
                dict(traffic.get("by_host") or {}).items(),
                key=lambda item: int(item[1].get("downloaded") or 0)
                + int(item[1].get("uploaded") or 0),
                reverse=True,
            )[:8]
            if top_hosts:
                logger.info(
                    "[Roxy注册][流量域名] %s",
                    "，".join(
                        f"{host}={_format_bytes(int(values.get('downloaded') or 0) + int(values.get('uploaded') or 0))}"
                        for host, values in top_hosts
                    ),
                )
        if static_cache and static_cache.get("enabled"):
            logger.info(
                "[Roxy][low traffic] static cache hits=%s misses=%s saved=%s",
                static_cache.get("cache_hits", 0),
                static_cache.get("cache_misses", 0),
                _format_bytes(int(static_cache.get("cache_saved_bytes") or 0)),
            )
        if proxy_chain is not None and callable(getattr(proxy_chain, "traffic_totals", None)):
            chain_traffic = proxy_chain.traffic_totals()
            proxy_traffic_summary = dict(chain_traffic)
            logger.info(
                "[Roxy][proxy traffic] uploaded=%s downloaded=%s total=%s",
                _format_bytes(int(chain_traffic.get("uploaded") or 0)),
                _format_bytes(int(chain_traffic.get("downloaded") or 0)),
                _format_bytes(int(chain_traffic.get("total") or 0)),
            )
            budget_source = "proxy_chain"
            budget_traffic = chain_traffic
        else:
            budget_source = "browser_performance"
            budget_traffic = traffic if driver is not None and traffic_meter is not None else {"total": 0}
        budget = traffic_budget_status(budget_traffic)
        logger.info(
            "[Roxy][traffic budget] status=%s source=%s total=%s budget=%s delta=%s",
            "within_budget" if budget["within_budget"] else "over_budget",
            budget_source,
            _format_bytes(int(budget["total"])),
            _format_bytes(int(budget["budget"])),
            _format_bytes(int(budget["remaining"] if budget["within_budget"] else budget["over_by"])),
        )
        if traffic_summary:
            traffic_summary["source"] = "browser_performance"
            traffic_summary["cache_hits"] = int((static_cache or {}).get("cache_hits") or 0)
            traffic_summary["cache_misses"] = int((static_cache or {}).get("cache_misses") or 0)
            traffic_summary["cache_saved_bytes"] = int((static_cache or {}).get("cache_saved_bytes") or 0)
            traffic_summary["cache_refreshes"] = int((static_cache or {}).get("cache_refreshes") or 0)
            traffic_summary["cache_refresh_bytes_planned"] = int(
                (static_cache or {}).get("cache_refresh_bytes_planned") or 0
            )
            registration_extra["browser_traffic"] = traffic_summary
        if proxy_traffic_summary:
            proxy_traffic_summary["source"] = "proxy_chain"
            registration_extra["proxy_traffic"] = proxy_traffic_summary
        registration_extra["traffic_budget"] = {
            **budget,
            "source": budget_source,
        }
        should_cleanup = force_cleanup or not bool(_cfg.ROXY_KEEP_BROWSER_OPEN)
        try:
            if driver and should_cleanup:
                try:
                    driver.quit()
                except Exception:
                    pass
            if should_cleanup and opened is not None:
                client.cleanup_profile(opened)
        finally:
            if proxy_chain is not None and should_cleanup:
                proxy_chain.close()


def run_roxy_registration(
    email: str,
    name: str,
    birthday: str,
    proxy: str = None,
    otp_code: str = None,
    batch_dir: Path | None = None,
    release_email_on_failure: bool = True,
    excluded_proxies: set[str] | None = None,
    proxy_scope: str = "",
    proxy_owner: str = "",
) -> dict:
    """Roxy 注册入口：挑战失败时冷却代理，并用新代理和新 Profile 重试。"""
    explicit_proxy = str(proxy or "").strip()
    configured_attempts = max(1, int(getattr(_cfg, "ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS", 3)))
    proxy_pool = [str(value or "").strip() for value in (getattr(_proxy_cfg, "PROXY_POOL", []) or []) if str(value or "").strip()]
    use_pool = bool(proxy_pool) or bool(getattr(_cfg, "ROXY_CREATE_USE_PROXY_POOL", False))
    max_profiles = configured_attempts if (explicit_proxy or use_pool) else 1
    excluded = (
        excluded_proxies
        if isinstance(excluded_proxies, set)
        else set(excluded_proxies or set())
    )
    last_error: Exception | None = None
    profiles_started = 0
    email_consumed = False

    for profile_attempt in range(1, max_profiles + 1):
        if profile_attempt == 1 and explicit_proxy:
            selected_proxy = explicit_proxy
        else:
            selected_proxy = _proxy_cfg.pick_proxy(
                exclude=set(excluded),
                allocation_scope=proxy_scope,
                allocation_owner=proxy_owner,
            ) if use_pool else ""
        if use_pool and not selected_proxy:
            last_error = RoxyChallengeError("代理池中没有未冷却且未在本轮使用过的其他节点")
            break
        if selected_proxy:
            excluded.add(selected_proxy)
        profiles_started += 1
        logger.info(
            "[Roxy注册][恢复] 启动 Profile %s/%s，代理=%s",
            profile_attempt,
            max_profiles,
            "代理池节点" if selected_proxy else "未指定",
        )
        try:
            return _run_roxy_registration_once(
                email=email,
                name=name,
                birthday=birthday,
                proxy=selected_proxy or None,
                otp_code=otp_code if profile_attempt == 1 else None,
                batch_dir=batch_dir,
                release_email_on_failure=release_email_on_failure,
            )
        except RoxyProxyExitError as exc:
            last_error = exc
            logger.error(
                "[Roxy] proxy exit verification failed; stopping profile retries: %s",
                exc,
            )
            break
        except RoxyChallengeError as exc:
            last_error = exc
            email_consumed = bool(
                email_consumed or getattr(exc, "email_consumed", False)
            )
            if selected_proxy:
                excluded.add(selected_proxy)
                _proxy_cfg.cooldown_proxy(
                    selected_proxy,
                    seconds=max(0, int(getattr(_cfg, "ROXY_PROXY_COOLDOWN_SECONDS", 900))),
                )
            logger.warning(
                "[Roxy注册][恢复] Profile %s/%s 被验证阻断，已销毁环境并冷却当前代理：%s",
                profile_attempt,
                max_profiles,
                exc,
            )
            if profile_attempt < max_profiles:
                human_delay("api")

    attempted_profiles = max(1, profiles_started) if explicit_proxy or use_pool else 1
    if explicit_proxy or use_pool:
        attempt_label = f"{attempted_profiles} 个独立 Profile/代理节点"
    else:
        attempt_label = "1 个独立 Profile/系统网络"
    message = f"Cloudflare/注册会话持续阻断，已尝试 {attempt_label}"
    if last_error:
        message = f"{message}: {last_error}"
    if isinstance(last_error, RoxyProxyExitError):
        message = f"proxy exit verification failed; Cloudflare page challenge was not confirmed ({attempt_label}): {last_error}"
    if release_email_on_failure:
        try:
            from core.email_provider import release_email
        # 同一邮箱跨多个独立 Profile 仍在 OTP 阶段被拒绝，继续回收到 available
        # 会让下一任务再次选中它并形成无限循环。先隔离，用户可在邮箱池里人工重置。
            release_email(email, status="failed", note=message[:180])
        except Exception:
            pass
    logger.error("[Roxy注册][恢复] %s", message)
    return {
        "success": False,
        "email": email,
        "email_consumed": email_consumed,
        "error": message[:300],
    }
