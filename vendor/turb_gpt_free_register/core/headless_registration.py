# -*- coding: utf-8 -*-
"""Local headless Playwright registration migrated from the reference project."""

from __future__ import annotations

import base64
import json
import logging
import random
import re
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from config import headless_browser as _cfg
from config import register as _register_cfg
from config import twofa as _twofa_cfg
from core import browser_use_registration as _ui
from core.account_export import save_account_data
from core.browser_traffic import enable_session_only, install_playwright_low_traffic
from core.email_provider import resolve_email_source, wait_for_otp
from core.proxy_chain import BrowserProxyChain


logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
CHATGPT_BASE_URL = "https://chatgpt.com"
AUTH_BASE_URL = "https://auth.openai.com"


def _check_manual_stop() -> None:
    try:
        from core.registration_service import check_stop_requested
        check_stop_requested()
    except ImportError:
        return


def _format_bytes(value: int) -> str:
    size = max(0, int(value or 0))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.2f} MB"


def _browser_locale() -> tuple[str, str, str]:
    locale = str(getattr(_cfg, "HEADLESS_BROWSER_LOCALE", "ja-JP") or "ja-JP")
    timezone = str(getattr(_cfg, "HEADLESS_BROWSER_TIMEZONE", "Asia/Tokyo") or "Asia/Tokyo")
    language = f"{locale},{locale.split('-', 1)[0]};q=0.9"
    return locale, timezone, language


def _build_fingerprint(chrome_version: str, locale: str) -> dict:
    major = str(chrome_version or "136").split(".", 1)[0]
    width, height = random.choice(((1365, 768), (1440, 900), (1536, 864), (1600, 900)))
    hardware = random.choice((8, 10, 12, 16))
    memory = random.choice((8, 16))
    return {
        "chrome_major": major,
        "chrome_full": chrome_version,
        "locale": locale,
        "languages": [locale, locale.split("-", 1)[0], "en-US", "en"],
        "hardware": hardware,
        "memory": memory,
        "width": width,
        "height": height,
        "outer_width": width + random.randint(8, 16),
        "outer_height": height + random.randint(72, 96),
        "device_scale_factor": 1,
    }


def _install_fingerprint(context, *, fingerprint: dict, accept_language: str) -> dict:
    major = str(fingerprint["chrome_major"])
    chrome_version = str(fingerprint["chrome_full"])
    context.set_extra_http_headers({
        "Accept-Language": accept_language,
        "sec-ch-ua": f'"Google Chrome";v="{major}", "Chromium";v="{major}", "Not.A/Brand";v="24"',
        "sec-ch-ua-full-version-list": (
            f'"Google Chrome";v="{chrome_version}", "Chromium";v="{chrome_version}", '
            '"Not.A/Brand";v="24.0.0.0"'
        ),
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-ch-ua-platform-version": '"15.0.0"',
    })
    context.add_init_script(
        """(() => {
          const fp = __FINGERPRINT__;
          const define = (obj, key, value) => { try { Object.defineProperty(obj, key, {get: () => value, configurable: true}); } catch (_) {} };
          define(Navigator.prototype, 'webdriver', undefined);
          define(Navigator.prototype, 'platform', 'Win32');
          define(Navigator.prototype, 'vendor', 'Google Inc.');
          define(Navigator.prototype, 'language', fp.locale);
          define(Navigator.prototype, 'languages', fp.languages);
          define(Navigator.prototype, 'hardwareConcurrency', fp.hardware);
          define(Navigator.prototype, 'deviceMemory', fp.memory);
          define(Navigator.prototype, 'maxTouchPoints', 0);
          define(Screen.prototype, 'width', fp.width);
          define(Screen.prototype, 'height', fp.height);
          define(Screen.prototype, 'availWidth', fp.width);
          define(Screen.prototype, 'availHeight', fp.height - 40);
          define(window, 'outerWidth', fp.outer_width);
          define(window, 'outerHeight', fp.outer_height);
          define(window, 'devicePixelRatio', fp.device_scale_factor);
          window.chrome = window.chrome || {runtime: {}};
          if (!navigator.userAgentData) {
            define(Navigator.prototype, 'userAgentData', {
              mobile: false,
              platform: 'Windows',
              brands: [
                {brand: 'Google Chrome', version: fp.chrome_major},
                {brand: 'Chromium', version: fp.chrome_major},
                {brand: 'Not.A/Brand', version: '24'},
              ],
              getHighEntropyValues: async hints => {
                const values = {
                  architecture: 'x86', bitness: '64', mobile: false, model: '',
                  platform: 'Windows', platformVersion: '15.0.0',
                  uaFullVersion: fp.chrome_full,
                  fullVersionList: [
                    {brand: 'Google Chrome', version: fp.chrome_full},
                    {brand: 'Chromium', version: fp.chrome_full},
                    {brand: 'Not.A/Brand', version: '24.0.0.0'},
                  ],
                  wow64: false,
                };
                return Object.fromEntries(hints.filter(h => h in values).map(h => [h, values[h]]));
              },
            });
          }
          try {
            const originalQuery = navigator.permissions && navigator.permissions.query;
            if (originalQuery) {
              navigator.permissions.query = params => params && params.name === 'notifications'
                ? Promise.resolve({state: Notification.permission})
                : originalQuery.call(navigator.permissions, params);
            }
          } catch (_) {}
          try {
            const getParameter = WebGLRenderingContext.prototype.getParameter;
            WebGLRenderingContext.prototype.getParameter = function(parameter) {
              if (parameter === 37445) return 'Intel Inc.';
              if (parameter === 37446) return 'Intel Iris OpenGL Engine';
              return getParameter.call(this, parameter);
            };
          } catch (_) {}
        })()""".replace("__FINGERPRINT__", json.dumps(fingerprint, ensure_ascii=False)),
    )
    return fingerprint


def _csrf_and_device(context, page) -> tuple[str, str]:
    csrf = ""
    device_id = ""
    try:
        body = page.locator("body").inner_text(timeout=5000).strip()
        csrf = str(json.loads(body).get("csrfToken") or "")
    except Exception:
        pass
    for cookie in context.cookies([CHATGPT_BASE_URL, "https://openai.com"]):
        if cookie.get("name") == "__Host-next-auth.csrf-token" and not csrf:
            csrf = unquote(cookie.get("value", "")).split("|", 1)[0]
        if cookie.get("name") == "oai-did":
            device_id = str(cookie.get("value") or "")
    return csrf, device_id or str(uuid.uuid4())


def _create_signin_url(
    context,
    page,
    email: str,
    locale: str,
    *,
    screen_hint: str = "signup",
) -> str:
    csrf, device_id = _csrf_and_device(context, page)
    if not csrf:
        raise RuntimeError("未找到 ChatGPT CSRF，无法创建浏览器认证地址")
    endpoint = f"{CHATGPT_BASE_URL}/api/auth/signin/openai?" + urlencode({
        "prompt": "login",
        "ext-oai-did": device_id,
        "auth_session_logging_id": str(uuid.uuid4()),
        "ext-passkey-client-capabilities": "0111",
        "screen_hint": str(screen_hint or "signup"),
        "login_hint": email,
        "locale": locale,
    })
    result = page.evaluate(
        """async ({endpoint, csrfToken}) => {
          const body = new URLSearchParams({callbackUrl: 'https://chatgpt.com/', csrfToken, json: 'true'});
          const response = await fetch(endpoint, {
            method: 'POST', credentials: 'include',
            headers: {'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded'},
            body: body.toString(),
          });
          return {ok: response.ok, status: response.status, text: await response.text()};
        }""",
        {"endpoint": endpoint, "csrfToken": csrf},
    ) or {}
    if not result.get("ok"):
        raise RuntimeError(f"浏览器创建认证地址失败: HTTP {result.get('status')} {str(result.get('text') or '')[:300]}")
    payload = json.loads(str(result.get("text") or "{}"))
    url = str(payload.get("url") or "")
    if not url:
        raise RuntimeError(f"浏览器认证响应缺少 URL: {payload}")
    return url


def _has_email_input(page) -> bool:
    return _ui._visible_locator(page, [
        "input[type='email']", "input[name='email']", "input[name='username']",
        "input[autocomplete='email']", "input[autocomplete='username']",
    ], timeout_ms=500) is not None


def _page_body_text(page, *, timeout_ms: int = 800) -> str:
    try:
        return str(page.locator("body").inner_text(timeout=timeout_ms) or "").strip()
    except Exception:
        return ""


def _decode_auth_error_payload(url: str) -> dict:
    try:
        raw = str(parse_qs(urlparse(str(url or "")).query).get("payload", [""])[0] or "").strip()
        if not raw:
            return {}
        padded = raw + ("=" * ((4 - len(raw) % 4) % 4))
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
        payload = json.loads(decoded)
        return dict(payload) if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _auth_error_page_message(page, *, url: str = "") -> str:
    current_url = str(url or _ui._page_url(page) or "").strip()
    parsed = urlparse(current_url)
    body = _page_body_text(page)
    payload = _decode_auth_error_payload(current_url)
    error_code = str(
        payload.get("errorCode")
        or payload.get("error_code")
        or payload.get("code")
        or ""
    ).strip()
    kind = str(payload.get("kind") or "").strip()
    request_id = str(payload.get("requestId") or payload.get("request_id") or "").strip()
    normalized = " ".join((current_url, error_code, kind, body)).lower()
    is_error_page = parsed.path.rstrip("/").lower().endswith("/error")
    rate_limit_markers = (
        "rate_limit_exceeded",
        "too many requests",
        "request limit",
        "リクエストが多すぎます",
        "请求过多",
        "請求過多",
    )
    if any(marker in normalized for marker in rate_limit_markers):
        suffix = f"；request_id={request_id}" if request_id else ""
        return f"认证请求触发限流：rate_limit_exceeded{suffix}"
    if not is_error_page:
        return ""
    label = error_code or kind or "auth_error"
    body_summary = " ".join(body.split())[:300]
    suffix = f"；{body_summary}" if body_summary else ""
    if request_id:
        suffix += f"；request_id={request_id}"
    return f"认证页面返回错误：{label}{suffix}"


def _raise_for_auth_error_page(page, *, url: str = "") -> None:
    message = _auth_error_page_message(page, url=url)
    if message:
        raise RuntimeError(message)


def _looks_like_profile_page(page) -> bool:
    path = urlparse(str(_ui._page_url(page) or "")).path.lower()
    if any(x in path for x in ("about-you", "profile", "create-account/about", "signup/profile")):
        return True
    body = _page_body_text(page).lower()
    if not body:
        return False
    has_name = bool(
        re.search(r"\bfull\s+name\b|\bname\b", body)
        or any(marker in body for marker in ("名前", "姓名", "姓名全称"))
    )
    has_birth = bool(
        re.search(r"\bbirthday\b|\bbirth(?:\s+date)?\b|\bdate\s+of\s+birth\b|\bage\b", body)
        or any(marker in body for marker in ("誕生日", "年齢", "生日", "出生日期", "年龄"))
    )
    return has_name and has_birth


def _click_email_continue(page, email_input) -> bool:
    try:
        candidates = [
            email_input.locator(
                "xpath=following::button[not(@disabled) and not(@aria-disabled='true')][1]"
            ),
            email_input.locator(
                "xpath=following::input[@type='submit' and not(@disabled) and not(@aria-disabled='true')][1]"
            ),
        ]
        for button in candidates:
            try:
                if button.is_visible(timeout=1000):
                    button.click(timeout=5000)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    return True
            except Exception:
                continue
    except Exception:
        pass

    try:
        return bool(email_input.evaluate(
            """input => {
              const visible = el => {
                if (!el) return false;
                const rect = el.getBoundingClientRect();
                const style = getComputedStyle(el);
                return rect.width > 0 && rect.height > 0
                  && style.visibility !== 'hidden' && style.display !== 'none';
              };
              const enabled = el => !el.disabled && el.getAttribute('aria-disabled') !== 'true';
              const root = input.closest('form') || document;
              const followsInput = el => Boolean(
                input.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING
              );
              const socialLogin = el => {
                const text = [
                  el.textContent || '', el.getAttribute('aria-label') || '',
                  el.getAttribute('data-provider') || '', el.getAttribute('name') || '',
                  el.getAttribute('value') || '',
                ].join(' ').toLowerCase();
                return /google|microsoft|apple|github|facebook|social|sso/.test(text);
              };
              const candidates = Array.from(root.querySelectorAll(
                'button, input[type="submit"], [role="button"]'
              )).filter(el => visible(el) && enabled(el) && followsInput(el) && !socialLogin(el));
              const continueText = /continue|continuar|continuer|weiter|continua|avanti|继续|下一步|続行|次へ|계속/i;
              const target = candidates.find(el =>
                (el.getAttribute('data-dd-action-name') || '').toLowerCase() === 'continue'
                || continueText.test(`${el.textContent || ''} ${el.value || ''} ${el.getAttribute('aria-label') || ''}`)
              ) || candidates.find(el => (el.type || '').toLowerCase() === 'submit') || candidates[0];
              if (!target) return false;
              target.click();
              return true;
            }"""
        ))
    except Exception:
        return False


def _fill_email_if_visible(
    page,
    email: str,
    *,
    log_prefix: str = "[Headless注册]",
) -> bool:
    inputs = []
    for selector in (
        'input[type="email"]',
        'input[name="email"]',
        'input[name="username"]',
        'input[autocomplete="email"]',
    ):
        locator = page.locator(selector)
        try:
            count = min(locator.count(), 12)
        except Exception:
            continue
        for index in range(count):
            item = locator.nth(index)
            try:
                if item.is_visible() and item.is_enabled():
                    inputs.append(item)
            except Exception:
                continue
    if not inputs:
        return False
    email_input = inputs[0]
    logger.info("%s 填写邮箱，url=%s", log_prefix, _ui._page_url(page))
    email_input.fill(email)
    if not _click_email_continue(page, email_input):
        raise RuntimeError("邮箱已填写，但未找到邮箱表单对应的继续按钮")
    return True


def _fill_existing_password(page, password: str) -> None:
    value = str(password or "")
    if not value:
        raise RuntimeError("已有账号进入密码登录页，但账号未保存登录密码")
    if not _ui._fill_first(
        page,
        [
            "input[type='password']",
            "input[name='password']",
            "input[autocomplete='current-password']",
        ],
        value,
        timeout_ms=8000,
    ):
        raise RuntimeError("已有账号密码页已打开，但无法填写密码")
    if not _ui._click_first(
        page,
        [
            "button[type='submit']",
            "button:has-text('Continue')",
            "button:has-text('Next')",
            "button:has-text('继续')",
            "form button",
        ],
        timeout_ms=8000,
    ):
        page.keyboard.press("Enter")


def _failure_artifacts(page, email: str) -> dict[str, str]:
    if page is None:
        return {}
    folder = Path(__file__).resolve().parent.parent / "artifacts" / "headless_failures"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe_email = re.sub(r"[^A-Za-z0-9_.-]+", "_", email)[:80]
    base = folder / f"{stamp}-{safe_email}"
    result = {}
    try:
        screenshot = base.with_suffix(".png")
        page.screenshot(path=str(screenshot), full_page=True)
        result["screenshot"] = str(screenshot)
    except Exception:
        pass
    try:
        html = base.with_suffix(".html")
        html.write_text(page.content(), encoding="utf-8")
        result["html"] = str(html)
    except Exception:
        pass
    try:
        summary = base.with_suffix(".json")
        summary.write_text(json.dumps(_ui._profile_diagnostics(page), ensure_ascii=False, indent=2), encoding="utf-8")
        result["summary"] = str(summary)
    except Exception:
        pass
    return result


def _submit_otp_in_browser_once(page, code: str) -> str:
    _ui._clear_otp_inputs(page)
    _ui._type_otp(page, code)
    result = page.evaluate(
        """async ({code}) => {
          const response = await fetch('/api/accounts/email-otp/validate', {
            method: 'POST', credentials: 'include',
            headers: {
              'accept': 'application/json',
              'content-type': 'application/json',
              'origin': 'https://auth.openai.com',
              'referer': 'https://auth.openai.com/email-verification',
            },
            body: JSON.stringify({code}),
          });
          const text = await response.text();
          let data = null; try { data = JSON.parse(text); } catch (_) {}
          return {ok: response.ok, status: response.status, text, data};
        }""",
        {"code": str(code)},
    ) or {}
    if not result.get("ok"):
        raise RuntimeError(f"邮箱验证码提交失败: HTTP {result.get('status')} {str(result.get('text') or '')[:500]}")
    payload = result.get("data") or {}
    return str(payload.get("continue_url") or (payload.get("page") or {}).get("payload", {}).get("url") or "")


def _submit_otp_in_browser_with_retry(page, code: str) -> str:
    """Submit an email OTP with retries for transient proxy/browser failures."""
    _ui._clear_otp_inputs(page)
    _ui._type_otp(page, code)
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            result = page.evaluate(
                """async ({code}) => {
                  const response = await fetch('/api/accounts/email-otp/validate', {
                    method: 'POST', credentials: 'include',
                    headers: {
                      'accept': 'application/json',
                      'content-type': 'application/json',
                      'origin': 'https://auth.openai.com',
                      'referer': 'https://auth.openai.com/email-verification',
                    },
                    body: JSON.stringify({code}),
                  });
                  const text = await response.text();
                  let data = null; try { data = JSON.parse(text); } catch (_) {}
                  return {ok: response.ok, status: response.status, text, data};
                }""",
                {"code": str(code)},
            ) or {}
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise RuntimeError(f"Email OTP request failed after retries: {exc}") from exc
        if result.get("ok"):
            payload = result.get("data") or {}
            return str(
                payload.get("continue_url")
                or (payload.get("page") or {}).get("payload", {}).get("url")
                or ""
            )
        status = int(result.get("status") or 0)
        if status in {408, 425, 429, 500, 502, 503, 504} and attempt < 2:
            time.sleep(1.5 * (attempt + 1))
            continue
        raise RuntimeError(
            f"Email OTP validation failed: HTTP {status} {str(result.get('text') or '')[:500]}"
        )
    raise RuntimeError(f"Email OTP request failed: {last_error}")


_submit_otp_in_browser = _submit_otp_in_browser_with_retry


def _navigate_auth_callback(page, continue_url: str) -> None:
    """Retry callback navigation and tolerate a final transient connection close.

    The callback can set the auth cookie before Chromium reports a proxy-level
    connection close. The main loop probes /api/auth/session immediately after
    this helper returns, so a transient navigation error must not discard a
    session that was already established.
    """
    transient_markers = (
        "ERR_CONNECTION_CLOSED",
        "ERR_CONNECTION_RESET",
        "ERR_HTTP2_PROTOCOL_ERROR",
        "ERR_NETWORK_CHANGED",
        "Failed to fetch",
        "net::ERR_",
    )
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            page.goto(continue_url, wait_until="domcontentloaded", timeout=90000)
            return
        except Exception as exc:
            last_error = exc
            if not any(marker.lower() in str(exc).lower() for marker in transient_markers):
                raise
            logger.warning(
                "[Headless login] auth callback navigation attempt %s/3 failed transiently: %s",
                attempt + 1,
                str(exc)[:240],
            )
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
    logger.warning(
        "[Headless login] continuing with session probe after callback navigation errors: %s",
        str(last_error)[:240],
    )


def _token_account_id(access_token: str) -> str:
    try:
        import base64
        part = access_token.split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part.encode("ascii")))
        return str((payload.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id") or "")
    except Exception:
        return ""


def _browser_session(context, preferred_page=None) -> tuple[dict | None, object | None]:
    candidates = [preferred_page] if preferred_page is not None else []
    try:
        candidates.extend(reversed(list(context.pages)))
    except Exception:
        pass
    for page in candidates:
        try:
            if page is None or not str(page.url or "").startswith(CHATGPT_BASE_URL):
                continue
            data = page.evaluate(
                """async () => {
                  const response = await fetch('/api/auth/session', {
                    credentials: 'include', cache: 'no-store', headers: {'accept': 'application/json'}
                  });
                  if (!response.ok) return {_http_status: response.status};
                  return await response.json();
                }"""
            )
            if isinstance(data, dict):
                return data, page
        except Exception:
            continue
    return None, None


def _fetch_browser_session(context, preferred_page=None, timeout: int = 120) -> tuple[dict, object]:
    deadline = time.time() + max(10, int(timeout))
    last = None
    while time.time() < deadline:
        _check_manual_stop()
        data, page = _browser_session(context, preferred_page)
        last = data
        if isinstance(data, dict) and data.get("accessToken"):
            return data, page
        time.sleep(1)

    page = context.new_page()
    page.goto(f"{CHATGPT_BASE_URL}/api/auth/session", wait_until="domcontentloaded", timeout=60000)
    body = page.locator("body").inner_text(timeout=15000).strip()
    try:
        data = json.loads(body)
    except Exception as exc:
        raise RuntimeError(f"浏览器 Session 页面返回无效 JSON: {body[:300]}") from exc
    if not isinstance(data, dict) or not data.get("accessToken"):
        raise RuntimeError(f"浏览器 Session 页面未返回 accessToken: {str(data or last)[:500]}")
    return data, page


def _verify_token_health(
    page,
    access_token: str,
    email: str,
    *,
    log_prefix: str = "[Headless注册]",
) -> list[dict]:
    checks = max(1, min(5, int(getattr(_register_cfg, "REGISTRATION_TOKEN_HEALTH_CHECKS", 1) or 1)))
    delay = max(0.0, min(120.0, float(getattr(_register_cfg, "REGISTRATION_TOKEN_HEALTH_DELAY", 0) or 0)))
    account_id = _token_account_id(access_token)
    results = []
    for index in range(1, checks + 1):
        if index > 1 and delay:
            time.sleep(delay)
        result = page.evaluate(
            """async ({token, accountId}) => {
              const controller = new AbortController();
              const timer = setTimeout(() => controller.abort(), 20000);
              try {
                const response = await fetch('/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min=-', {
                  method: 'GET', credentials: 'omit', cache: 'no-store', signal: controller.signal,
                  headers: {
                    accept: '*/*', authorization: `Bearer ${token}`,
                    'cache-control': 'no-cache',
                    ...(accountId ? {'ChatGPT-Account-Id': accountId} : {}),
                  },
                });
                const text = await response.text();
                let code = '';
                let message = '';
                try {
                  const data = JSON.parse(text || '{}');
                  code = String(data?.error?.code || data?.code || '');
                  message = String(data?.error?.message || data?.message || '');
                } catch (_) {}
                return {status: response.status, ok: response.ok, code, message: message.slice(0, 240)};
              } finally {
                clearTimeout(timer);
              }
            }""",
            {"token": access_token, "accountId": account_id},
        ) or {}
        result = {
            "status": int(result.get("status") or 0),
            "ok": bool(result.get("ok")),
            "code": str(result.get("code") or ""),
            "message": str(result.get("message") or "")[:240],
        }
        results.append(result)
        if result["status"] == 401:
            raise RuntimeError(
                f"{log_prefix} Token 健康检查失败: "
                f"HTTP 401 code={result['code'] or 'unauthorized'} email={email}"
            )
        logger.info("%s[健康检查] 第 %s/%s 次 HTTP %s", log_prefix, index, checks, result["status"])
    if not any(200 <= int(item.get("status") or 0) < 300 for item in results):
        last = results[-1] if results else {}
        raise RuntimeError(
            f"{log_prefix} Token 健康检查未得到有效响应: "
            f"HTTP {int(last.get('status') or 0) or '-'} "
            f"code={str(last.get('code') or '-')[:80]} email={email}"
        )
    return results


def _cookie_value(context, name: str) -> str:
    try:
        for cookie in context.cookies([CHATGPT_BASE_URL, AUTH_BASE_URL, "https://openai.com"]):
            if cookie.get("name") == name:
                return str(cookie.get("value") or "")
    except Exception:
        pass
    return ""


def _codex_after_registration(email: str, proxy: str | None) -> dict:
    result = {"status": "skipped", "ok": True, "message": "ENABLE_CODEX_AUTO=False，跳过 Codex"}
    try:
        from config import codex as _codex_cfg
        if not bool(getattr(_codex_cfg, "ENABLE_CODEX_AUTO", False)):
            return result
        from core.codex_oauth import run_codex_oauth
        return run_codex_oauth(email, otp_provider=wait_for_otp, proxy=proxy, force=True)
    except Exception as exc:
        return {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {str(exc)[:220]}"}


def run_headless_registration(
    email: str,
    name: str,
    birthday: str,
    proxy: str | None = None,
    otp_code: str | None = None,
    batch_dir: Path | None = None,
    *,
    existing_account: bool = False,
    password: str = "",
) -> dict:
    """Run the low-traffic browser auth flow for registration or login."""
    from playwright.sync_api import sync_playwright

    browser = None
    context = None
    page = None
    playwright = None
    captured_artifacts: dict[str, str] = {}
    proxy_chain = None
    low_traffic_stats = {"blocked": 0}
    openai_password = str(password or "") if existing_account else None
    otp_submitted = False
    log_prefix = "[Headless登录]" if existing_account else "[Headless注册]"
    started = time.time()
    try:
        browser_proxy = ""
        if proxy:
            clash = ""
            if bool(getattr(_cfg, "HEADLESS_BROWSER_PROXY_CHAIN_ENABLED", True)):
                clash = str(getattr(_cfg, "HEADLESS_BROWSER_PROXY_CHAIN_CLASH_URL", "") or "").strip()
            proxy_chain = BrowserProxyChain(
                proxy,
                clash,
                bypass_clash_hosts=getattr(
                    _cfg,
                    "HEADLESS_BROWSER_PROXY_BYPASS_CLASH_HOSTS",
                    [],
                ),
                bypass_source_ip=str(getattr(
                    _cfg,
                    "HEADLESS_BROWSER_PROXY_BYPASS_SOURCE_IP",
                    "",
                ) or "").strip(),
            )
            browser_proxy = proxy_chain.start()

        locale, timezone, accept_language = _browser_locale()
        playwright = sync_playwright().start()
        p = playwright
        try:
            launch_kwargs = {
                "headless": bool(getattr(_cfg, "HEADLESS_BROWSER_HEADLESS", True)),
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    f"--lang={locale}",
                    "--disable-background-networking",
                    "--disable-client-side-phishing-detection",
                    "--disable-component-update",
                    "--disable-default-apps",
                    "--disable-domain-reliability",
                    "--disable-sync",
                    "--metrics-recording-only",
                    "--no-first-run",
                    "--disable-features=IsolateOrigins,site-per-process,MediaRouter,OptimizationHints,Translate",
                ],
            }
            executable = str(getattr(_cfg, "HEADLESS_BROWSER_CHROME_EXECUTABLE", "") or "").strip()
            if executable:
                launch_kwargs["executable_path"] = executable
            else:
                channel = str(getattr(_cfg, "HEADLESS_BROWSER_CHANNEL", "chrome") or "").strip()
                if channel:
                    launch_kwargs["channel"] = channel
            if browser_proxy:
                launch_kwargs["proxy"] = {"server": browser_proxy}
            browser = p.chromium.launch(**launch_kwargs)
            chrome_version = str(browser.version or "136.0.0.0")
            major = chrome_version.split(".", 1)[0]
            fingerprint = _build_fingerprint(chrome_version, locale)
            user_agent = (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{chrome_version} Safari/537.36"
            )
            context_options = dict(
                user_agent=user_agent,
                locale=locale,
                timezone_id=timezone,
                viewport={"width": fingerprint["width"], "height": fingerprint["height"]},
                screen={"width": fingerprint["width"], "height": fingerprint["height"]},
                device_scale_factor=fingerprint["device_scale_factor"],
                is_mobile=False,
                has_touch=False,
            )
            if bool(getattr(_cfg, "HEADLESS_BROWSER_LOW_TRAFFIC", False)):
                context_options["service_workers"] = "block"
            context = browser.new_context(**context_options)
            _install_fingerprint(
                context,
                fingerprint=fingerprint,
                accept_language=accept_language,
            )
            low_traffic_stats = install_playwright_low_traffic(
                context,
                enabled=bool(getattr(_cfg, "HEADLESS_BROWSER_LOW_TRAFFIC", False)),
                static_cache=bool(getattr(_cfg, "HEADLESS_BROWSER_STATIC_CACHE", True)),
            )
            context.clear_cookies()
            page = context.new_page()
            timeout_ms = max(30, int(getattr(_cfg, "HEADLESS_BROWSER_TIMEOUT", 120) or 120)) * 1000
            page.set_default_timeout(timeout_ms)
            page.set_default_navigation_timeout(timeout_ms)

            logger.info(
                "%s 开始：%s headless=%s chrome=%s proxy=%s",
                log_prefix,
                email,
                bool(getattr(_cfg, "HEADLESS_BROWSER_HEADLESS", True)),
                major,
                browser_proxy or "直连",
            )
            page.goto(f"{CHATGPT_BASE_URL}/api/auth/csrf", wait_until="domcontentloaded", timeout=60000)
            signin_url = _create_signin_url(
                context,
                page,
                email,
                locale,
                screen_hint="login" if existing_account else "signup",
            )
            otp_after_ts = time.time() - 10
            page.goto(signin_url, wait_until="domcontentloaded", timeout=90000)
            logger.info("%s 已打开认证页：%s", log_prefix, _ui._page_url(page))

            deadline = time.time() + max(120, int(getattr(_cfg, "HEADLESS_BROWSER_AUTH_TIMEOUT", 600) or 600))
            password_submitted = False
            profile_submitted = False
            session_info = None
            session_page = None
            last_state_log = 0.0
            while time.time() < deadline:
                _check_manual_stop()
                current_url = _ui._page_url(page)
                url = current_url.lower()
                _raise_for_auth_error_page(page, url=current_url)
                session_probe, session_page = _browser_session(context, page)
                if isinstance(session_probe, dict) and session_probe.get("accessToken"):
                    session_info = session_probe
                    break
                if "add-phone" in url or "phone-verification" in url:
                    raise RuntimeError("当前账户触发电话验证")

                if time.time() - last_state_log >= 3:
                    logger.info(
                        "%s 页面状态：url=%s password=%s otp=%s email=%s",
                        log_prefix,
                        _ui._page_url(page),
                        _ui._is_password_page(page),
                        _ui._is_email_verification_page(page),
                        _has_email_input(page),
                    )
                    last_state_log = time.time()

                if _ui._is_password_page(page):
                    if not password_submitted:
                        if existing_account:
                            _fill_existing_password(page, password)
                        else:
                            openai_password = _ui._fill_password_if_present(page, email, timeout=4)
                        password_submitted = True
                        otp_submitted = False
                    time.sleep(0.5)
                    continue

                if _looks_like_profile_page(page):
                    if existing_account:
                        raise RuntimeError("已有账号登录意外进入资料创建页，已停止以避免重复注册")
                    if not profile_submitted:
                        logger.info("[Headless注册] 已进入资料页，开始填写昵称和生日")
                        _ui._complete_profile_page(
                            page,
                            name,
                            birthday,
                            timeout=60,
                            log_prefix="[Headless注册]",
                        )
                        profile_submitted = True
                    time.sleep(0.5)
                    continue

                if _ui._is_email_verification_page(page):
                    if not otp_submitted:
                        code = otp_code or wait_for_otp(email, after_ts=otp_after_ts)
                        logger.info("%s[OTP] 已获取验证码", log_prefix)
                        continue_url = _submit_otp_in_browser(page, code)
                        otp_submitted = True
                        enable_session_only(low_traffic_stats)
                        if continue_url:
                            _navigate_auth_callback(page, continue_url)
                    time.sleep(0.5)
                    continue

                if _fill_email_if_visible(page, email, log_prefix=log_prefix):
                    otp_after_ts = time.time()
                    otp_submitted = False
                    password_submitted = False
                    time.sleep(0.5)
                    continue
                time.sleep(1)

            if not isinstance(session_info, dict) or not session_info.get("accessToken"):
                session_info, session_page = _fetch_browser_session(context, page, timeout=120)
            elif session_page is None:
                session_info, session_page = _fetch_browser_session(context, page, timeout=30)
            access_token = str(session_info.get("accessToken") or "")
            if not access_token:
                raise RuntimeError(f"{log_prefix}结束但未拿到 accessToken")
            health_checks = _verify_token_health(
                session_page,
                access_token,
                email,
                log_prefix=log_prefix,
            )
            storage_state = context.storage_state()
            device_id = _cookie_value(context, "oai-did")

            if _twofa_cfg.ENABLE_2FA:
                logger.warning("%s 当前迁移路径先跳过自动 2FA", log_prefix)
            totp_secret = None
            codex_result = (
                {"status": "skipped", "ok": True, "message": "已有账号登录不触发 Codex"}
                if existing_account
                else _codex_after_registration(email, proxy)
            )
            extra = {
                "user": session_info.get("user"),
                "account": session_info.get("account"),
                "expires": session_info.get("expires"),
                "device_id": device_id,
                "registration_password": openai_password,
                "registration_driver": "headless_login" if existing_account else "headless",
                "registration_health_checks": health_checks,
                "storage_state": storage_state,
                "fingerprint": fingerprint,
            }
            if existing_account:
                account_id = _token_account_id(access_token)
            else:
                extra["codex"] = codex_result
                account_id = save_account_data(
                    email=email,
                    access_token=access_token,
                    totp_secret=totp_secret,
                    email_source=resolve_email_source(email),
                    proxy_used=proxy,
                    batch_dir=batch_dir,
                    extra=extra,
                )
            cookies = [
                dict(item)
                for item in storage_state.get("cookies") or []
                if isinstance(item, dict)
            ]
            session_token = next(
                (
                    str(item.get("value") or "")
                    for item in cookies
                    if str(item.get("name") or "") == "__Secure-next-auth.session-token"
                ),
                "",
            )
            return {
                "success": True,
                "email": email,
                "account_id": account_id,
                "access_token": access_token,
                "session": session_info,
                "session_token": session_token,
                "cookies": "; ".join(
                    f"{str(item.get('name') or '')}={str(item.get('value') or '')}"
                    for item in cookies
                    if str(item.get("name") or "") and str(item.get("value") or "")
                ),
                "extra": extra,
                "totp_secret": totp_secret,
                "codex": codex_result,
                "error": None,
            }
        except Exception:
            captured_artifacts = _failure_artifacts(page, email)
            raise
    except Exception as exc:
        artifacts = captured_artifacts or _failure_artifacts(page, email)
        if artifacts:
            logger.error("%s 失败现场：%s", log_prefix, artifacts)
        error_text = f"{type(exc).__name__}: {str(exc)[:300]}"
        if otp_submitted:
            error_text = f"OTP 已提交；{error_text}"
        logger.error("%s 失败：%s", log_prefix, error_text)
        logger.debug("%s 失败详情", log_prefix, exc_info=True)
        return {"success": False, "email": email, "error": error_text}
    finally:
        if proxy_chain is not None:
            totals = proxy_chain.traffic_totals()
            logger.info(
                "%s[流量] 上传=%s 下载=%s 总计=%s 拦截=%s 缓存=%s/%s 节省=%s 耗时=%.1fs",
                log_prefix,
                _format_bytes(totals["uploaded"]),
                _format_bytes(totals["downloaded"]),
                _format_bytes(totals["total"]),
                int(low_traffic_stats.get("blocked", 0)),
                int(low_traffic_stats.get("cache_hits", 0)),
                int(low_traffic_stats.get("cache_misses", 0)),
                _format_bytes(int(low_traffic_stats.get("cache_saved_bytes", 0))),
                time.time() - started,
            )
            blocked_by_reason = low_traffic_stats.get("blocked_by_reason") or {}
            if isinstance(blocked_by_reason, dict) and blocked_by_reason:
                logger.info(
                    "%s[省流拦截] %s",
                    log_prefix,
                    "；".join(f"{reason}={count}" for reason, count in sorted(blocked_by_reason.items())),
                )
            by_host = totals.get("by_host") or {}
            if isinstance(by_host, dict) and by_host:
                top_hosts = sorted(by_host.items(), key=lambda item: int(item[1].get("total") or 0), reverse=True)[:8]
                logger.info(
                    "%s[流量域名] %s",
                    log_prefix,
                    "；".join(f"{host}={_format_bytes(values['total'])}" for host, values in top_hosts),
                )
        if not bool(getattr(_cfg, "HEADLESS_BROWSER_KEEP_OPEN", False)):
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
        try:
            if playwright is not None:
                playwright.stop()
        except Exception:
            pass
        if proxy_chain is not None:
            proxy_chain.close()
