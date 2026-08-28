# -*- coding: utf-8 -*-
"""通过 RoxyBrowser 指纹浏览器执行 Codex OAuth 授权。"""
from __future__ import annotations

import logging
import json
import random
import time
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlparse

import pyotp

from config import codex as _codex_cfg
from config import roxybrowser as _roxy_cfg
from core.codex_timing import timed_codex_result
from core.browser_traffic import (
    finalize_selenium_traffic_meter,
    install_playwright_low_traffic,
    install_selenium_low_traffic,
    install_selenium_static_cache,
    install_selenium_traffic_meter,
    traffic_budget_status,
)
from core.email_provider import wait_for_otp
from core.humanize import delay as human_delay
from core import sms_provider
from core.roxybrowser_client import RoxyBrowserClient
from core.roxy_registration import (
    _build_driver,
    _click_any,
    _click_continue,
    _find_any,
    _maybe_accept,
    _type_any,
    _type_email_address,
    _submit_email_step,
    _click_email_entry_option,
    _type_otp,
    _clear_otp_inputs,
    _click_resend_email_otp,
    _email_input_value_state,
    _email_otp_page_state,
    _format_bytes,
    _is_cloudflare_challenge_state,
    _click_passwordless_signup_if_present,
)

_base_logger = logging.getLogger(__name__)
_CODEX_BROWSER_KIND: ContextVar[str] = ContextVar("codex_browser_kind", default="Roxy")


def _codex_prefix() -> str:
    return f"[Codex][{_CODEX_BROWSER_KIND.get()}]"


def _codex_driver_name() -> str:
    return _CODEX_BROWSER_KIND.get()


def _detect_browser_kind(opened=None) -> str:
    try:
        raw = getattr(opened, "raw", None) or {}
        if isinstance(raw, dict) and str(raw.get("driver") or "").lower().startswith("cloak"):
            return "Cloak"
    except Exception:
        pass
    return "Roxy"


class _CodexLogger:
    """把流程内部统一占位前缀替换成当前真实浏览器类型。"""
    def __init__(self, base):
        self._base = base

    def _msg(self, msg):
        return str(msg).replace("[Codex][Browser]", _codex_prefix())

    def debug(self, msg, *args, **kwargs):
        return self._base.debug(self._msg(msg), *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        return self._base.info(self._msg(msg), *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        return self._base.warning(self._msg(msg), *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        return self._base.error(self._msg(msg), *args, **kwargs)

    def exception(self, msg, *args, **kwargs):
        return self._base.exception(self._msg(msg), *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._base, name)


logger = _CodexLogger(_base_logger)


def _install_codex_traffic_controls(
    driver,
    *,
    reuse_existing_filters: bool = False,
) -> dict:
    """Install the registration flow's conservative filters before OAuth."""
    capture = bool(getattr(_codex_cfg, "CODEX_TRAFFIC_CAPTURE", True))
    low_traffic = bool(getattr(_codex_cfg, "CODEX_LOW_TRAFFIC", True))
    static_cache_enabled = bool(getattr(_codex_cfg, "CODEX_STATIC_CACHE", True))
    state = {
        "meter": install_selenium_traffic_meter(driver) if capture else None,
        "filter": {"enabled": False},
        "cache": {"enabled": False},
    }
    if reuse_existing_filters:
        state["filter"] = {"enabled": low_traffic, "reused": True}
        state["cache"] = {"enabled": low_traffic and static_cache_enabled, "reused": True}
        logger.info("[Codex][Browser][省流] 复用注册阶段已安装的请求拦截和静态缓存")
        return state

    context = getattr(driver, "context", None)
    if context is not None and callable(getattr(context, "route", None)):
        cache_urls = getattr(driver, "_roxy_static_cache_fulfilled_urls", None)
        if not isinstance(cache_urls, dict):
            cache_urls = {}
            setattr(driver, "_roxy_static_cache_fulfilled_urls", cache_urls)
        shared = install_playwright_low_traffic(
            context,
            enabled=low_traffic,
            static_cache=static_cache_enabled,
            cache_url_counter=cache_urls,
            cache_max_age=30 * 24 * 60 * 60,
        )
        state["filter"] = shared
        state["cache"] = shared
        if low_traffic:
            logger.info(
                "[Codex][Browser][省流] 已启用请求拦截和公开 JS/CSS 共享缓存；安全验证资源保持放行"
            )
    else:
        state["filter"] = install_selenium_low_traffic(driver, enabled=low_traffic)
        state["cache"] = install_selenium_static_cache(
            driver,
            enabled=low_traffic and static_cache_enabled,
            cache_max_age=30 * 24 * 60 * 60,
        )
        if state["filter"].get("enabled"):
            logger.info(
                "[Codex][Browser][省流] 已启用 CDP 请求拦截：patterns=%s；安全验证资源保持放行",
                state["filter"].get("patterns", 0),
            )
        elif state["filter"].get("error"):
            logger.warning(
                "[Codex][Browser][省流] 请求拦截不可用，继续正常加载：%s",
                state["filter"]["error"],
            )
    return state


def _finalize_codex_traffic_controls(driver, state: dict | None) -> dict:
    if not state or not state.get("meter"):
        return {}
    summary = finalize_selenium_traffic_meter(driver, state["meter"])
    cache = dict(state.get("cache") or {})
    summary.update(
        blocked=int(dict(state.get("filter") or {}).get("blocked") or 0),
        cache_hits=int(cache.get("cache_hits") or 0),
        cache_misses=int(cache.get("cache_misses") or 0),
        cache_saved_bytes=int(cache.get("cache_saved_bytes") or 0),
    )
    budget = traffic_budget_status(summary)
    logger.info(
        "[Codex][Browser][流量] 下载=%s 请求=%s 网络请求=%s 拦截=%s 缓存命中=%s 节省=%s 预算=%s",
        _format_bytes(int(summary.get("downloaded") or 0)),
        summary.get("requests", 0),
        summary.get("network_requests", 0),
        summary.get("blocked", 0),
        summary.get("cache_hits", 0),
        _format_bytes(int(summary.get("cache_saved_bytes") or 0)),
        "正常" if budget["within_budget"] else f"超出 {_format_bytes(int(budget['over_by']))}",
    )
    top_hosts = sorted(
        dict(summary.get("by_host") or {}).items(),
        key=lambda item: int(item[1].get("downloaded") or 0),
        reverse=True,
    )[:8]
    if top_hosts:
        logger.info(
            "[Codex][Browser][流量域名] %s",
            "，".join(
                f"{host}={_format_bytes(int(values.get('downloaded') or 0))}"
                for host, values in top_hosts
            ),
        )
    output_path = str(getattr(_codex_cfg, "CODEX_TRAFFIC_OUTPUT", "") or "").strip()
    if output_path:
        try:
            target = Path(output_path).expanduser().resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(summary, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.info("[Codex][Browser][流量] 逐路径摘要已保存：%s", target)
        except Exception as exc:
            logger.warning("[Codex][Browser][流量] 保存逐路径摘要失败：%s", str(exc)[:160])
    return summary


def _raise_if_codex_cancelled() -> None:
    from core.codex_oauth import raise_if_codex_cancelled

    raise_if_codex_cancelled()


def _is_callback_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    return (
        parsed.scheme in ("http", "https")
        and parsed.hostname in ("localhost", "127.0.0.1")
        and parsed.port == 1455
        and parsed.path == "/auth/callback"
    )


def _is_chatgpt_home_state(state: dict) -> bool:
    try:
        parsed = urlparse(str(state.get("url") or ""))
    except Exception:
        return False
    return parsed.hostname in {"chatgpt.com", "www.chatgpt.com"} and parsed.path in {"", "/"}


def _classify_oauth_page_state(state: dict) -> str:
    """Classify the current OAuth page using positive evidence.

    An authorize URL with no usable controls is deliberately ``unknown``.  In
    particular, input-less Cloudflare and authentication error pages must not
    be mistaken for an already-authenticated consent step.
    """
    url = str(state.get("url") or "")
    lower_url = url.lower()
    title = str(state.get("title") or "").strip().lower()
    body = str(state.get("bodyText") or state.get("text") or "").strip().lower()
    actions = [str(item or "").strip().lower() for item in (state.get("actions") or [])]
    action_text = " | ".join(item for item in actions if item)
    inputs = state.get("inputs") or []

    if _is_callback_url(url):
        return "callback"

    challenge_text = " ".join((title, body, action_text))
    if _is_cloudflare_challenge_state({
        "url": url,
        "title": title,
        "text": challenge_text,
        "links": state.get("links") or [],
    }) or any(marker in challenge_text for marker in (
        "verify you are human",
        "cloudflare ray id",
    )):
        return "cloudflare_challenge"

    error_text = " ".join((lower_url, title, body))
    if (
        "authentication error" in error_text
        or "rate_limit_exceeded" in error_text
        or "access_denied" in error_text
        or "/authentication-error" in lower_url
        or ("auth.openai.com/error" in lower_url and "oauth/authorize" not in lower_url)
    ):
        return "auth_error"

    normalized_inputs = [item for item in inputs if isinstance(item, dict)]

    if "/log-in/password" in lower_url or "/login/password" in lower_url:
        return "login_password"

    def input_haystack(item: dict) -> str:
        return " ".join(str(item.get(key) or "").lower() for key in (
            "type", "name", "id", "autocomplete", "inputmode", "placeholder", "ariaLabel",
        ))

    has_email_input = any(
        str(item.get("type") or "").lower() == "email"
        or (
            any(marker in input_haystack(item) for marker in ("email", "username", "identifier", "loginfmt"))
            and str(item.get("autocomplete") or "").lower() != "one-time-code"
        )
        for item in normalized_inputs
    )
    if has_email_input:
        return "email_login"

    has_password_input = any(
        str(item.get("type") or "").lower() == "password"
        or "password" in input_haystack(item)
        or str(item.get("autocomplete") or "").lower() in ("current-password", "new-password")
        for item in normalized_inputs
    )
    if has_password_input:
        return "login_password"

    has_otp_input = any(
        str(item.get("autocomplete") or "").lower() == "one-time-code"
        or str(item.get("inputmode") or "").lower() in ("numeric", "decimal")
        or str(item.get("name") or "").lower() in ("code", "otp", "verification_code")
        for item in normalized_inputs
    )
    if has_otp_input and (
        any(marker in lower_url for marker in ("/mfa", "totp", "authenticator"))
        or any(
            marker in body
            for marker in (
                "authenticator app",
                "two-factor authentication",
                "two factor authentication",
                "verification code from your authenticator",
                "authentication code",
            )
        )
    ):
        return "totp_otp"
    if "email-verification" in lower_url or (
        has_otp_input and any(marker in body for marker in ("email", "邮箱", "電子郵件", "メール"))
    ):
        return "email_otp"

    has_phone_input = any(
        str(item.get("type") or "").lower() == "tel"
        or "phone" in input_haystack(item)
        or "mobile" in input_haystack(item)
        for item in normalized_inputs
    )
    if "add-phone" in lower_url and has_phone_input:
        return "phone_input"
    if (
        "phone-verification" in lower_url
        or (has_otp_input and any(marker in body for marker in (
            "check your phone", "verification code", "短信验证码", "手机验证码", "電話"
        )))
    ):
        return "phone_otp"

    post_login_text = " ".join((lower_url, title, body, action_text))
    has_post_login_url = any(marker in lower_url for marker in ("/consent", "/workspace", "workspace/select"))
    has_post_login_content = any(marker in post_login_text for marker in (
        "allow access", "authorize codex", "select workspace", "use workspace",
        "choose a workspace", "choose an account", "continue with this account",
        "允许访问", "授权 codex", "选择工作区", "使用工作区",
        "アクセスを許可", "ワークスペースを選択",
    ))
    has_consent_action = any(
        action in ("allow", "authorize", "use workspace", "select workspace")
        or action.startswith(("allow ", "authorize ", "use workspace", "select workspace"))
        for action in actions
    )
    if has_post_login_url or has_post_login_content or has_consent_action:
        return "consent_workspace"

    return "unknown"


def _oauth_url_for_log(raw_url: str) -> str:
    try:
        parsed = urlparse(str(raw_url or ""))
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if parsed.scheme else parsed.path
    except Exception:
        return str(raw_url or "").split("?", 1)[0]


def _oauth_state_for_log(state: dict, classification: str | None = None) -> str:
    """Return a compact OAuth snapshot without query parameters or field values."""
    raw_url = str(state.get("url") or "")
    safe_url = _oauth_url_for_log(raw_url)
    input_summary = []
    for item in (state.get("inputs") or [])[:8]:
        if not isinstance(item, dict):
            continue
        input_summary.append({
            "type": item.get("type") or "",
            "name": item.get("name") or "",
            "autocomplete": item.get("autocomplete") or "",
        })
    actions = [str(item)[:80] for item in (state.get("actions") or [])[:6]]
    return str({
        "state": classification or _classify_oauth_page_state(state),
        "url": safe_url,
        "title": str(state.get("title") or "")[:120],
        "inputs": input_summary,
        "actions": actions,
    })


def _wait_for_oauth_page_state(driver, timeout: int = 15, *, reload_challenge: bool = False) -> tuple[str, dict]:
    """Wait for a decisive OAuth state, allowing persistent Cloudflare checks to clear.

    Ordinary unknown pages keep the caller's short timeout. Once a Cloudflare
    page is positively identified, use the registration flow's configured
    challenge window and wait passively. Refreshing a managed challenge can
    reset its progress, so ``reload_challenge`` is retained only for backwards
    compatibility and is intentionally ignored.
    """
    normal_end = time.time() + max(1, timeout)
    challenge_end = None
    challenge_cleared_at = None
    last_challenge_notice = 0.0
    last_state: dict = {}
    last_classification = "unknown"
    while True:
        _raise_if_codex_cancelled()
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return "callback", {"url": callback, "title": "", "inputs": [], "actions": [], "bodyText": ""}
        last_state = _phone_page_state(driver)
        last_classification = _classify_oauth_page_state(last_state)
        now = time.time()
        if last_classification == "cloudflare_challenge":
            challenge_cleared_at = None
            if challenge_end is None:
                challenge_wait = max(
                    max(1, int(timeout)),
                    max(1, int(getattr(_roxy_cfg, "ROXY_CHALLENGE_WAIT_SECONDS", 180) or 180)),
                )
                challenge_end = now + challenge_wait
                logger.warning(
                    "[Codex][Browser] 检测到 Cloudflare 安全检查，被动等待最多 %ss：%s",
                    challenge_wait,
                    _oauth_state_for_log(last_state, last_classification),
                )
            if now >= challenge_end:
                return last_classification, last_state
            if now - last_challenge_notice >= 10:
                logger.info(
                    "[Codex][Browser] Cloudflare 安全检查仍在进行，剩余约 %ss",
                    max(0, int(challenge_end - now)),
                )
                last_challenge_notice = now
            time.sleep(1.0)
            continue

        if challenge_end is not None:
            if challenge_cleared_at is None:
                challenge_cleared_at = now
                logger.info("[Codex][Browser] Cloudflare 页面已消失，等待授权页稳定")
            stable_for = now - challenge_cleared_at
            if stable_for < 1.5:
                time.sleep(0.3)
                continue
            if last_classification != "unknown":
                logger.info(
                    "[Codex][Browser] Cloudflare 放行后页面已稳定：%s",
                    _oauth_state_for_log(last_state, last_classification),
                )
                return last_classification, last_state
            if stable_for < 10 and now < challenge_end:
                time.sleep(0.5)
                continue
            return last_classification, last_state

        if last_classification != "unknown":
            return last_classification, last_state
        if now >= normal_end:
            return last_classification, last_state
        time.sleep(0.5)


def _extract_callback_url_from_page(driver) -> str:
    """从当前页面提取 OAuth callback URL。

    浏览器跳转到 http://localhost:1455/auth/callback?... 时，本地没有服务监听会显示
    chrome-error://chromewebdata/。地址栏可能变成 chrome-error，但 Chromium 的
    performance navigation entry 仍保留原始 callback URL，可直接提取后提交 CPA。
    """
    try:
        current = str(driver.current_url or "")
        if _is_callback_url(current):
            return current
    except Exception:
        pass
    try:
        urls = driver.execute_script(r"""
        const out = [];
        const push = v => { if (v && typeof v === 'string') out.push(v); };
        try { push(location.href); } catch (e) {}
        try { push(document.URL); } catch (e) {}
        try { push(document.documentURI); } catch (e) {}
        try { for (const e of performance.getEntriesByType('navigation')) push(e.name); } catch (e) {}
        try { for (const e of performance.getEntries()) push(e.name); } catch (e) {}
        return [...new Set(out)];
        """) or []
        for url in urls:
            if _is_callback_url(str(url)):
                logger.info("[Codex][Browser] 已从浏览器性能记录提取 callback URL：%s", _oauth_url_for_log(str(url)))
                return str(url)
    except Exception as exc:
        logger.debug("[Codex][Browser] 从页面提取 callback URL 失败：%s", exc)
    return ""


def _extract_callback_url_from_any_window(driver) -> str:
    found = _extract_callback_url_from_page(driver)
    if found:
        return found
    try:
        for handle in list(getattr(driver, "window_handles", []) or []):
            try:
                driver.switch_to.window(handle)
                found = _extract_callback_url_from_page(driver)
                if found:
                    return found
            except Exception:
                continue
    except Exception:
        pass
    return ""


def _wait_for_callback(driver, timeout: int | None = None) -> str:
    end = time.time() + (timeout or int(_roxy_cfg.ROXY_CODEX_CALLBACK_TIMEOUT))
    last_url = ""
    while time.time() < end:
        _raise_if_codex_cancelled()
        try:
            current = str(driver.current_url or "")
            if current != last_url:
                logger.debug("[Codex][Browser] 当前 URL: %s", _oauth_url_for_log(current))
                last_url = current
            callback = _extract_callback_url_from_any_window(driver)
            if callback:
                return callback
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError(f"等待 Codex callback 超时，最后 URL={_oauth_url_for_log(last_url)}")


def _click_if_present(driver, selectors: list[str], timeout: int = 3) -> bool:
    try:
        _click_any(driver, selectors, timeout=timeout)
        return True
    except Exception:
        return False


def _email_value_matches(state: dict, email: str) -> bool:
    expected = str(email or "").strip().casefold()
    return any(
        str(item.get("value") or "").strip().casefold() == expected
        for item in (state.get("inputs") or [])
        if isinstance(item, dict)
    )


def _wait_for_expected_email_value(driver, email: str, timeout: float = 1.5) -> tuple[bool, dict]:
    end = time.time() + max(0.1, float(timeout))
    last_state: dict = {}
    while time.time() < end:
        _raise_if_codex_cancelled()
        last_state = _email_input_value_state(driver)
        if _email_value_matches(last_state, email):
            return True, last_state
        time.sleep(0.2)
    return False, last_state


def _set_email_value_with_native_events(driver, email: str) -> dict:
    """Set the current email input atomically after a React/CF page rerender."""
    try:
        return driver.execute_script(r"""
        const expected = String(arguments[0] || '');
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const input = [...document.querySelectorAll('input[type="email"],input[name="email"],input[name="username"],input[autocomplete*="email"]')]
          .find(visible);
        if (!input) return {ok:false, reason:'missing_email_input'};
        input.scrollIntoView({block:'center'});
        input.focus();
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
        if (setter) setter.call(input, expected); else input.value = expected;
        input.dispatchEvent(new Event('input', {bubbles:true}));
        input.dispatchEvent(new Event('change', {bubbles:true}));
        return {ok:String(input.value || '').trim().toLowerCase() === expected.trim().toLowerCase(), value:String(input.value || '')};
        """, email) or {}
    except Exception as exc:
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def _fill_email_address_verified(driver, email: str, attempts: int = 3) -> None:
    """Fill the complete email and verify the controlled input retained it."""
    last_state: dict = {}
    last_direct: dict = {}
    for attempt in range(1, max(1, attempts) + 1):
        _raise_if_codex_cancelled()
        _type_email_address(driver, email, timeout=10 if attempt == 1 else 6)
        matched, last_state = _wait_for_expected_email_value(driver, email)
        if matched:
            return
        logger.warning(
            "[Codex][Browser] 邮箱逐字填写后值不完整，重新定位输入框并原子回填（%s/%s）：%s",
            attempt,
            attempts,
            last_state,
        )
        last_direct = _set_email_value_with_native_events(driver, email)
        matched, last_state = _wait_for_expected_email_value(driver, email, timeout=2.0)
        if matched:
            logger.info("[Codex][Browser] 邮箱原子回填并校验通过")
            return
        if attempt < attempts:
            time.sleep(0.8)
    raise RuntimeError(
        "Codex 邮箱写入不完整，已重新定位和回填仍未通过校验："
        f"state={last_state}, direct={last_direct}"
    )


def _wait_after_oauth_email_submit(driver, timeout: int = 20) -> tuple[str, dict]:
    """Wait for the email page to leave instead of treating the click as success."""
    end = time.time() + max(1, int(timeout))
    last_classification = "unknown"
    last_state: dict = {}
    while time.time() < end:
        _raise_if_codex_cancelled()
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return "callback", {"url": callback, "title": "", "inputs": [], "actions": [], "bodyText": ""}
        last_state = _phone_page_state(driver)
        last_classification = _classify_oauth_page_state(last_state)
        if last_classification == "cloudflare_challenge":
            return _wait_for_oauth_page_state(driver, timeout=15)
        if last_classification in (
            "email_otp", "login_password", "totp_otp", "callback", "phone_input", "phone_otp", "consent_workspace", "auth_error",
        ):
            return last_classification, last_state
        # email_login/unknown are common SPA intermediate states immediately
        # after clicking Continue. Keep observing before deciding to refill.
        time.sleep(0.5)
    return last_classification, last_state


def _email_otp_controls_ready(state: dict) -> bool:
    """Require an actual usable OTP control, not merely an early URL change."""
    for item in (state.get("inputs") or []):
        if not isinstance(item, dict):
            continue
        attrs = " ".join(str(item.get(key) or "").lower() for key in (
            "type", "name", "id", "autocomplete", "inputmode", "placeholder", "ariaLabel",
        ))
        if (
            str(item.get("autocomplete") or "").lower() == "one-time-code"
            or str(item.get("inputmode") or "").lower() in ("numeric", "decimal")
            or any(marker in attrs for marker in ("otp", "verification_code", "verification-code", "one-time", "code"))
        ):
            return True
    return False


def _wait_after_passwordless_login_click(driver, timeout: int = 25) -> tuple[str, dict]:
    """Wait through the stale password DOM and loading states after code-login click."""
    end = time.time() + max(5, int(timeout))
    last_classification = "login_password"
    last_state: dict = {}
    last_notice = 0.0
    while time.time() < end:
        _raise_if_codex_cancelled()
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return "callback", {"url": callback, "title": "", "inputs": [], "actions": [], "bodyText": ""}
        last_state = _phone_page_state(driver)
        last_classification = _classify_oauth_page_state(last_state)
        if last_classification == "cloudflare_challenge":
            last_classification, last_state = _wait_for_oauth_page_state(driver, timeout=timeout)
        if last_classification == "email_otp" and _email_otp_controls_ready(last_state):
            return last_classification, last_state
        if last_classification in ("callback", "phone_input", "phone_otp", "consent_workspace", "auth_error"):
            return last_classification, last_state

        # The old password controls commonly remain visible while React Router
        # is submitting/loading.  A URL-only email_otp state can also appear
        # before the OTP input renders.  These are all transitional here.
        now = time.time()
        if now - last_notice >= 5:
            logger.info(
                "[Codex][Browser] 验证码登录已点击，页面仍在跳转加载，继续等待：%s",
                _oauth_state_for_log(last_state, last_classification),
            )
            last_notice = now
        time.sleep(0.5)
    return last_classification, last_state


def _switch_login_password_to_email_otp(driver, timeout: int = 25) -> tuple[str, dict]:
    """On a password page, choose email-code login and confirm the next state."""
    last_click: dict = {}
    last_state: dict = _phone_page_state(driver)
    for attempt in range(1, 3):
        _raise_if_codex_cancelled()
        last_click = _click_passwordless_signup_if_present(driver)
        if not last_click.get("ok"):
            raise RuntimeError(
                "Codex 登录密码页未找到“使用验证码登录”入口："
                + _oauth_state_for_log(last_state, "login_password")
                + f" click={last_click}"
            )
        logger.info(
            "[Codex][Browser] 检测到登录密码页，已点击使用邮箱验证码登录：attempt=%s/2 detail=%s",
            attempt,
            last_click,
        )
        classification, last_state = _wait_after_passwordless_login_click(driver, timeout=timeout)
        if classification == "email_otp":
            logger.info("[Codex][Browser] 验证码登录入口已进入邮箱 OTP 页面")
            return classification, last_state
        if classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
            logger.info(
                "[Codex][Browser] 验证码登录入口已进入后续授权步骤：%s",
                _oauth_state_for_log(last_state, classification),
            )
            return classification, last_state
        if classification in ("auth_error", "cloudflare_challenge"):
            return classification, last_state
        if classification == "login_password" and attempt < 2:
            logger.warning(
                "[Codex][Browser] 点击验证码登录后仍停留密码页，重新定位入口：%s",
                _oauth_state_for_log(last_state, classification),
            )
            time.sleep(0.8)
            continue
        break
    raise RuntimeError(
        "Codex 已点击“使用验证码登录”，但页面未进入邮箱验证码步骤："
        + _oauth_state_for_log(last_state, _classify_oauth_page_state(last_state))
        + f" click={last_click}"
    )


def _switch_email_otp_to_login_password(driver, timeout: int = 20) -> tuple[str, dict]:
    """Use the exact password-login branch without consuming an email OTP."""
    state = _phone_page_state(driver)
    if _classify_oauth_page_state(state) != "email_otp":
        return _classify_oauth_page_state(state), state
    clicked = bool(driver.execute_script(r"""
    const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
      && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
    const link = [...document.querySelectorAll('a[href]')].find(el => {
      try {
        return visible(el) && new URL(el.href, location.href).pathname === '/log-in/password';
      } catch (_) {
        return false;
      }
    });
    if (!link) return false;
    link.scrollIntoView({block:'center'});
    link.click();
    return true;
    """))
    if not clicked:
        return "email_otp", state
    classification, state = _wait_for_oauth_page_state(driver, timeout=timeout)
    if classification != "login_password":
        raise RuntimeError(
            "Codex email OTP page did not switch to password login: "
            + _oauth_state_for_log(state, classification)
        )
    logger.info("[Codex][Browser] switched email OTP page to /log-in/password")
    return classification, state


def _wait_after_auth_form_submit(
    driver,
    stale_classification: str,
    *,
    timeout: int,
) -> tuple[str, dict]:
    """Wait until React leaves the just-submitted auth form's stale DOM."""
    end = time.time() + max(5, int(timeout))
    last_classification = stale_classification
    last_state: dict = {}
    while time.time() < end:
        _raise_if_codex_cancelled()
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return "callback", {"url": callback, "title": "", "inputs": [], "actions": [], "bodyText": ""}
        last_state = _phone_page_state(driver)
        last_classification = _classify_oauth_page_state(last_state)
        if last_classification == "cloudflare_challenge":
            return _wait_for_oauth_page_state(driver, timeout=timeout)
        if last_classification not in (stale_classification, "unknown"):
            return last_classification, last_state
        time.sleep(0.35)
    return last_classification, last_state


def _submit_password_and_totp_login(
    driver,
    password: str,
    totp_secret: str,
    *,
    timeout: int = 30,
    allow_chatgpt_home: bool = False,
) -> tuple[str, dict]:
    """Complete password and authenticator-code login without email OTP."""
    if not str(password or "").strip() or not str(totp_secret or "").strip():
        raise ValueError("password and totp_secret are both required")

    _type_any(
        driver,
        [
            "input[type='password']",
            "input[name='password']",
            "input[autocomplete='current-password']",
        ],
        password,
        timeout=10,
    )
    if not _click_if_present(
        driver,
        [
            "button[type='submit']",
            "input[type='submit']",
            "//button[contains(., 'Continue')]",
            "//button[contains(., 'Log in')]",
            "//button[contains(., 'Sign in')]",
        ],
        timeout=8,
    ):
        raise RuntimeError("Codex password login submit control was not found")
    logger.info("[Codex][Browser] 已提交账号密码，等待身份验证器验证码页")

    classification, page_state = _wait_after_auth_form_submit(
        driver,
        "login_password",
        timeout=timeout,
    )
    if classification == "email_otp":
        logger.info("[Codex][Browser] 密码提交后服务端仍要求邮箱验证码，回退邮箱 OTP 流程")
        return classification, page_state
    if classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
        return classification, page_state
    if classification != "totp_otp":
        raise RuntimeError(
            "Codex password login did not reach the authenticator step: "
            + _oauth_state_for_log(page_state, classification)
        )

    _clear_otp_inputs(driver)
    _type_otp(driver, pyotp.TOTP(totp_secret).now())
    if not _click_if_present(
        driver,
        [
            "button[type='submit']",
            "input[type='submit']",
            "//button[contains(., 'Continue')]",
            "//button[contains(., 'Verify')]",
        ],
        timeout=8,
    ):
        logger.info("[Codex][Browser] TOTP 页面未找到显式提交按钮，等待自动提交")
    else:
        logger.info("[Codex][Browser] 已提交身份验证器动态验证码")

    classification, page_state = _wait_after_auth_form_submit(
        driver,
        "totp_otp",
        timeout=timeout,
    )
    if classification == "unknown" and allow_chatgpt_home and _is_chatgpt_home_state(page_state):
        classification = "chatgpt_home"
    if classification == "email_otp":
        logger.info("[Codex][Browser] TOTP 提交后服务端仍要求邮箱验证码，回退邮箱 OTP 流程")
        return classification, page_state
    if classification not in (
        "callback",
        "phone_input",
        "phone_otp",
        "consent_workspace",
        "chatgpt_home",
    ):
        raise RuntimeError(
            "Codex TOTP login did not reach an authorized step: "
            + _oauth_state_for_log(page_state, classification)
        )
    return classification, page_state


def _prepare_oauth_email_login(
    driver,
    email: str,
    max_attempts: int = 4,
    *,
    password: str = "",
    totp_secret: str = "",
    allow_chatgpt_home: bool = False,
) -> str:
    """Prepare the OAuth email step and return submitted/email_otp/downstream."""
    last_error: Exception | None = None
    for attempt in range(1, max(1, max_attempts) + 1):
        try:
            _fill_email_address_verified(driver, email)
            logger.info("[Codex][Browser] 已填写完整邮箱并校验通过：%s", email)
            human_delay("form")
            _submit_email_step(driver)
            logger.info("[Codex][Browser] 已提交邮箱，确认页面进入邮箱 OTP 或后续步骤")
            classification, page_state = _wait_after_oauth_email_submit(driver, timeout=20)
            if classification == "email_otp" and password and totp_secret:
                classification, page_state = _switch_email_otp_to_login_password(driver)
            if classification == "login_password":
                if password and totp_secret:
                    classification, page_state = _submit_password_and_totp_login(
                        driver,
                        password,
                        totp_secret,
                        timeout=30,
                        allow_chatgpt_home=allow_chatgpt_home,
                    )
                else:
                    classification, page_state = _switch_login_password_to_email_otp(driver, timeout=25)
            if classification == "email_otp":
                logger.info("[Codex][Browser] 邮箱提交后已进入验证码页")
                return "email_otp"
            if classification in (
                "callback",
                "phone_input",
                "phone_otp",
                "consent_workspace",
                "chatgpt_home",
            ):
                logger.info(
                    "[Codex][Browser] 邮箱提交后已进入后续授权步骤：%s",
                    _oauth_state_for_log(page_state, classification),
                )
                return "downstream"
            if classification == "auth_error":
                raise RuntimeError(
                    "Codex 邮箱提交后返回认证错误：" + _oauth_state_for_log(page_state, classification)
                )
            if classification == "cloudflare_challenge":
                raise RuntimeError(
                    "Codex 邮箱提交后 Cloudflare 安全检查超时："
                    + _oauth_state_for_log(page_state, classification)
                )
            raise RuntimeError(
                "Codex 邮箱提交后仍未离开邮箱登录页："
                + _oauth_state_for_log(page_state, classification)
            )
        except Exception as exc:
            last_error = exc
            classification, page_state = _wait_for_oauth_page_state(driver, timeout=15)
            if classification == "login_password":
                try:
                    if password and totp_secret:
                        classification, page_state = _submit_password_and_totp_login(
                            driver,
                            password,
                            totp_secret,
                            timeout=30,
                        )
                    else:
                        classification, page_state = _switch_login_password_to_email_otp(driver, timeout=25)
                except Exception as password_exc:
                    raise RuntimeError(
                        "Codex 已进入登录密码页，但登录处理失败："
                        + _oauth_state_for_log(page_state, "login_password")
                    ) from password_exc
            if classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
                logger.info(
                    "[Codex][Browser] 未检测到邮箱输入框，但已确认进入后续授权步骤：%s",
                    _oauth_state_for_log(page_state, classification),
                )
                return "downstream"
            if classification == "email_otp":
                logger.info(
                    "[Codex][Browser] 当前已在邮箱验证码页，继续取码：%s",
                    _oauth_state_for_log(page_state, classification),
                )
                return "email_otp"
            if classification == "email_login" and attempt < max_attempts:
                logger.warning(
                    "[Codex][Browser] 邮箱填写或提交未完成，页面仍在邮箱登录页，重新填写（%s/%s）：error=%s state=%s",
                    attempt,
                    max_attempts,
                    str(exc)[:180],
                    _email_input_value_state(driver),
                )
                time.sleep(1.0)
                continue
            if classification == "unknown" and attempt < max_attempts:
                logger.warning(
                    "[Codex][Browser] 邮箱步骤后页面暂时不明确，稳定后重试（%s/%s）：%s",
                    attempt,
                    max_attempts,
                    _oauth_state_for_log(page_state, classification),
                )
                time.sleep(1.0)
                continue
            if classification == "auth_error":
                raise RuntimeError(
                    "Codex 授权页返回认证错误：" + _oauth_state_for_log(page_state, classification)
                ) from exc
            if classification == "cloudflare_challenge":
                raise RuntimeError(
                    "Codex 授权页 Cloudflare 安全检查超时："
                    + _oauth_state_for_log(page_state, classification)
                ) from exc
            if classification == "email_login":
                raise RuntimeError(
                    f"Codex 邮箱填写/提交连续重试 {max_attempts} 次仍未完成："
                    + _oauth_state_for_log(page_state, classification)
                ) from exc
            raise RuntimeError(
                "Codex 授权页未出现邮箱输入框，且未进入可确认的后续步骤："
                + _oauth_state_for_log(page_state, classification)
            ) from exc
    raise RuntimeError(f"Codex 邮箱登录步骤未就绪：{str(last_error)[:180]}")


def _fill_email_and_otp(
    driver,
    email: str,
    otp_provider,
    auth_url: str,
    *,
    password: str = "",
    totp_secret: str = "",
) -> None:
    _raise_if_codex_cancelled()
    otp_after_ts = time.time()
    logger.info("[Codex][Browser] 打开授权地址")
    logger.info("[Codex][Browser] 授权地址: %s", _oauth_url_for_log(auth_url))
    driver.get(auth_url)
    human_delay("navigate")
    logger.info("[Codex][Browser] 授权页加载完成，检查是否需要邮箱登录")
    landing_classification, landing_state = _wait_for_oauth_page_state(driver, timeout=15)
    if landing_classification == "auth_error":
        raise RuntimeError(
            "Codex 授权页返回认证错误：" + _oauth_state_for_log(landing_state, landing_classification)
        )
    if landing_classification == "cloudflare_challenge":
        raise RuntimeError(
            "Codex 授权页 Cloudflare 安全检查超时："
            + _oauth_state_for_log(landing_state, landing_classification)
        )
    if landing_classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
        logger.info(
            "[Codex][Browser] 授权页已进入后续步骤，无需邮箱登录：%s",
            _oauth_state_for_log(landing_state, landing_classification),
        )
        return
    _maybe_accept(driver)

    # 可能已经处于账号选择/授权页；如果有邮箱输入框则完整登录。
    # 非日本出口时按钮文案/顺序会变，不能按可见文字点“继续”，否则可能误点 Google。
    if landing_classification == "login_password":
        if password and totp_secret:
            landing_classification, landing_state = _submit_password_and_totp_login(
                driver,
                password,
                totp_secret,
                timeout=30,
            )
            if landing_classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
                return
        else:
            landing_classification, landing_state = _switch_login_password_to_email_otp(driver, timeout=25)
        if landing_classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
            return
        if landing_classification != "email_otp":
            raise RuntimeError(
                "Codex 登录密码页切换验证码登录后状态异常："
                + _oauth_state_for_log(landing_state, landing_classification)
            )
        email_state = "email_otp"
    elif landing_classification == "email_otp":
        if password and totp_secret:
            landing_classification, landing_state = _switch_email_otp_to_login_password(driver)
            if landing_classification == "login_password":
                landing_classification, landing_state = _submit_password_and_totp_login(
                    driver,
                    password,
                    totp_secret,
                    timeout=30,
                )
            if landing_classification in ("callback", "phone_input", "phone_otp", "consent_workspace"):
                return
        email_state = "email_otp"
    else:
        email_state = _prepare_oauth_email_login(
            driver,
            email,
            password=password,
            totp_secret=totp_secret,
        )
    if email_state == "downstream":
        return

    # 提交邮箱后不再执行任何全局“继续/授权/分支”兜底点击；后续只等待验证码页。
    # 避免页面已进入 OAuth consent 时误点授权按钮。

    _complete_email_otp_with_retry(
        driver,
        email,
        otp_provider,
        otp_after_ts=otp_after_ts,
    )


def _complete_email_otp_with_retry(
    driver,
    email: str,
    otp_provider,
    *,
    otp_after_ts: float,
    max_otp_attempts: int = 3,
) -> None:
    """Complete the email OTP step using the hardened Codex retry flow."""
    used_codes: set[str] = set()
    max_otp_attempts = max(1, int(max_otp_attempts or 1))
    for otp_attempt in range(1, max_otp_attempts + 1):
        _raise_if_codex_cancelled()
        logger.info("[Codex][Browser] 等待邮箱 OTP：%s（第 %s/%s 次）", email, otp_attempt, max_otp_attempts)
        code = _wait_for_fresh_email_otp(
            otp_provider,
            email,
            after_ts=otp_after_ts,
            used_codes=used_codes,
            timeout=90,
        )
        _raise_if_codex_cancelled()
        used_codes.add(str(code))
        logger.info("[Codex][Browser] 邮箱 OTP 收到：%s", code)
        _clear_otp_inputs(driver)
        _type_otp(driver, code)
        logger.info("[Codex][Browser] 已填写邮箱 OTP")
        human_delay("otp_input")
        clicked = _click_if_present(driver, [
            "button[type='submit']",
            "//button[contains(., 'Continue')]",
            "//button[contains(., '继续')]",
            "//button[contains(., 'Verify')]",
            "//button[contains(., '验证')]",
        ], timeout=8)
        if clicked:
            logger.info("[Codex][Browser] 已提交邮箱 OTP，等待后续授权/手机号页面")
        else:
            logger.info("[Codex][Browser] 未找到显式提交按钮，继续等待页面状态")

        outcome = _wait_after_email_otp_submit(driver, timeout=45)
        logger.info("[Codex][Browser] 邮箱 OTP 提交后状态：%s", outcome)
        if outcome == "accepted":
            return

        if otp_attempt >= max_otp_attempts:
            raise RuntimeError("Codex 邮箱验证码连续错误/过期，已达到最大重试次数")

        logger.warning(
            "[Codex][Browser] 邮箱验证码错误/过期或页面未跳转，准备重新发送并重新获取最新验证码（%s/%s）",
            otp_attempt + 1,
            max_otp_attempts,
        )
        otp_after_ts = time.time()
        try:
            resend = _click_resend_email_otp(driver, timeout=25)
            if resend.get("reason") == "verification_already_completed":
                return
        except Exception as exc:
            logger.warning("[Codex][Browser] 点击重新发送邮箱验证码失败，仍将继续轮询最新验证码：%s", str(exc)[:200])
        human_delay("api")


def login_existing_chatgpt_account(
    driver,
    email: str,
    *,
    otp_provider=None,
    session_timeout: int = 120,
    password: str = "",
    totp_secret: str = "",
) -> dict:
    """Log an existing account into an already-open Roxy driver.

    This is the reusable browser-login portion of the Codex retry flow.  The
    caller owns the driver/profile so GCash can continue in the same browser.
    Password plus TOTP is preferred when both are supplied; email OTP remains
    the fallback for legacy accounts and server-side step-up challenges.
    """
    from core import roxy_registration

    if not str(email or "").strip():
        raise ValueError("existing ChatGPT login requires an email")
    if otp_provider is None:
        otp_provider = wait_for_otp

    otp_after_ts = time.time()
    logger.info("[Codex][Browser] 复用补跑登录流程登录现有账号：%s", email)
    roxy_registration._open_chatgpt_signup_entry(driver, email)
    _maybe_accept(driver)

    classification, page_state = _wait_for_oauth_page_state(driver, timeout=15)
    if classification == "unknown" and _is_chatgpt_home_state(page_state):
        classification = "chatgpt_home"
    if classification == "auth_error":
        raise RuntimeError(
            "现有账号登录返回认证错误：" + _oauth_state_for_log(page_state, classification)
        )
    if classification == "cloudflare_challenge":
        raise RuntimeError(
            "现有账号登录安全检查超时：" + _oauth_state_for_log(page_state, classification)
        )

    if classification == "login_password":
        if password and totp_secret:
            classification, page_state = _submit_password_and_totp_login(
                driver,
                password,
                totp_secret,
                timeout=30,
                allow_chatgpt_home=True,
            )
        else:
            classification, page_state = _switch_login_password_to_email_otp(
                driver,
                timeout=25,
            )
    elif classification == "email_login":
        email_state = _prepare_oauth_email_login(
            driver,
            email,
            password=password,
            totp_secret=totp_secret,
            allow_chatgpt_home=True,
        )
        classification = "email_otp" if email_state == "email_otp" else "downstream"
    elif classification == "email_otp" and password and totp_secret:
        classification, page_state = _switch_email_otp_to_login_password(driver)
        if classification == "login_password":
            classification, page_state = _submit_password_and_totp_login(
                driver,
                password,
                totp_secret,
                timeout=30,
                allow_chatgpt_home=True,
            )

    if classification == "email_otp":
        _complete_email_otp_with_retry(
            driver,
            email,
            otp_provider,
            otp_after_ts=otp_after_ts,
        )
    elif classification not in {
        "callback",
        "phone_input",
        "phone_otp",
        "consent_workspace",
        "downstream",
        "chatgpt_home",
    }:
        raise RuntimeError(
            "现有账号登录页面状态不明确："
            + _oauth_state_for_log(page_state, classification)
        )

    session = roxy_registration._fetch_chatgpt_session(
        driver,
        timeout=max(30, int(session_timeout or 120)),
        auto_jump_wait=3,
    )
    if not str(session.get("accessToken") or "").strip():
        raise RuntimeError("现有账号登录完成但没有取得 Access Token")
    return session



def _wait_for_fresh_email_otp(otp_provider, email: str, after_ts: float, used_codes: set[str] | None = None, timeout: int = 90) -> str:
    """获取一个未提交过的邮箱 OTP。

    通用 API 邮箱的取码接口有时会先返回缓存旧码；验证码错误后重发时，
    这里会拒绝复用已失败的 code，持续轮询直到出现新 code 或超时。
    """
    used_codes = {str(x) for x in (used_codes or set()) if x}
    end = time.time() + timeout
    last_code = ""
    while True:
        code = str(otp_provider(email, after_ts=after_ts) or "").strip()
        if code and code not in used_codes:
            return code
        last_code = code or last_code
        remaining = int(end - time.time())
        if remaining <= 0:
            raise RuntimeError(f"等待新的邮箱验证码超时，取码接口仍返回已失败验证码：{last_code or '-'}")
        logger.warning(
            "[Codex][Browser] 取码接口仍返回已提交过的旧 OTP=%s，继续等待最新验证码（剩余 %ss）",
            last_code or "-",
            remaining,
        )
        time.sleep(min(5, max(1, remaining)))

def _is_email_verification_page(driver) -> bool:
    try:
        url = str(driver.current_url or "").lower()
        return "email-verification" in url
    except Exception:
        return False


def _wait_after_email_otp_submit(
    driver,
    timeout: int = 45,
    *,
    invalid_grace: float = 3.0,
) -> str:
    """
    提交邮箱 OTP 后等待页面离开 /email-verification。

    返回：
      - accepted：已离开邮箱验证码页 / 进入手机号页 / 进入 callback；
      - invalid：页面明确报错、输入框标红，或长时间停留验证码页。
    """
    end = time.time() + timeout
    last_url = ""
    last_log = 0.0
    invalid_since = None
    while time.time() < end:
        _raise_if_codex_cancelled()
        try:
            url = str(driver.current_url or "")
            if url != last_url:
                logger.info("[Codex][Browser] 邮箱 OTP 后等待跳转：url=%s", url)
                last_url = url
            if _is_callback_url(url):
                return "accepted"
            if _has_strict_add_phone_form(driver) or _is_phone_code_page(driver):
                return "accepted"
            # 已经离开 email-verification，交给后续授权/手机号/consent 流程处理。
            if "email-verification" not in url.lower():
                return "accepted"

            state = _email_otp_page_state(driver)
            invalid = any(str(i.get("ariaInvalid") or "").lower() == "true" for i in (state.get("inputs") or []))
            errors = [str(x) for x in (state.get("errors") or []) if str(x).strip()]
            body_text = str(state.get("text") or "").lower()
            error_hit = any(x in body_text for x in (
                "invalid code", "incorrect code", "wrong code", "expired",
                "验证码错误", "验证码无效", "验证码已过期", "コードが正しく", "無効", "期限",
            ))
            if invalid or errors or error_hit:
                if invalid_since is None:
                    invalid_since = time.time()
                elif time.time() - invalid_since >= max(0.0, float(invalid_grace)):
                    logger.warning(
                        "[Codex][Browser] 邮箱 OTP 错误状态持续存在：errors=%s invalid=%s url=%s",
                        errors[:3],
                        invalid,
                        url,
                    )
                    return "invalid"
            else:
                invalid_since = None

            if time.time() - last_log > 6:
                logger.info("[Codex][Browser] 邮箱 OTP 后仍在 email-verification，继续等待页面自动跳转")
                last_log = time.time()
        except Exception:
            pass
        time.sleep(0.5)
    logger.warning("[Codex][Browser] 邮箱 OTP 后等待跳转超时，当前 url=%s，按验证码无效/过期处理", getattr(driver, "current_url", ""))
    return "invalid"


def _phone_page_state(driver) -> dict:
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const radios = [...document.querySelectorAll('input[type=radio]')].filter(visible).map(el => ({
          name: el.name || '', value: el.value || '', checked: !!el.checked, id: el.id || ''
        }));
        const inputs = [...document.querySelectorAll('input,select,textarea')].filter(visible).map(el => ({
          tag: el.tagName, type: el.getAttribute('type') || '', name: el.getAttribute('name') || '',
          id: el.id || '', autocomplete: el.getAttribute('autocomplete') || '', placeholder: el.getAttribute('placeholder') || '',
          inputmode: el.getAttribute('inputmode') || '', ariaLabel: el.getAttribute('aria-label') || '',
          ariaInvalid: el.getAttribute('aria-invalid') || '', value: el.value || ''
        }));
        const forms = [...document.querySelectorAll('form')].map(f => ({action: f.getAttribute('action') || ''}));
        const actions = [...document.querySelectorAll('button,a,[role=button]')].filter(visible).map(el =>
          (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim()
        ).filter(Boolean).slice(0, 40);
        const bodyText = (document.body?.innerText || '').slice(0, 1200);
        return {url: location.href, title: document.title || '', radios, inputs, forms, actions, bodyText};
        """) or {}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}", "url": getattr(driver, 'current_url', '')}


def _select_sms_channel_or_raise(driver) -> None:
    state = _phone_page_state(driver)
    radios = state.get('radios') or []
    # 如果存在 WhatsApp 且没有 SMS/text 可选，当前接码平台无法读取 WhatsApp，直接换号。
    has_whatsapp = any('whatsapp' in str(r.get('value','')).lower().replace(' ', '') for r in radios)
    has_sms = any(str(r.get('value','')).lower() in ('sms', 'text', 'text_message', 'text-message') for r in radios)
    if has_whatsapp and not has_sms:
        raise RuntimeError(f"whatsapp_channel: 页面仅提供 WhatsApp 通道 state={state}")
    # 选择 SMS/text radio。无 radio 时可能默认 SMS。
    selected = driver.execute_script(r"""
    const radios = [...document.querySelectorAll('input[type=radio]')];
    const sms = radios.find(el => /^(sms|text|text_message|text-message)$/i.test(el.value || ''));
    if (!sms) return false;
    sms.click();
    sms.dispatchEvent(new Event('input', {bubbles:true}));
    sms.dispatchEvent(new Event('change', {bubbles:true}));
    return true;
    """)
    if selected:
        logger.info("[Codex][Browser] 已选择 SMS 短信通道")


def _is_phone_code_state(state: dict) -> bool:
    url = str(state.get('url') or '').lower()
    if 'email-verification' in url:
        # 邮箱 OTP 页面也会出现 autocomplete=one-time-code，不能误判成手机验证码页。
        return False
    if 'phone-verification' in url:
        return True
    forms = state.get('forms') or []
    form_actions = ' '.join(str(f.get('action') or '') for f in forms).lower()
    if 'phone-verification' in form_actions:
        return True
    inputs = state.get('inputs') or []
    attrs = ' '.join(' '.join(str(i.get(k) or '') for k in ('type','name','id','autocomplete','placeholder')) for i in inputs).lower()
    body = str(state.get('bodyText') or '').lower()
    has_code_input = 'one-time-code' in attrs or 'otp' in attrs or 'code' in attrs
    phone_hint = (
        'phone' in url or 'phone' in form_actions
        or 'check your phone' in body
        or 'verification code we just sent' in body
        or 'enter the verification code' in body and ('text message' in body or 'phone' in body)
        or 'resend text message' in body
        or 'sent to +' in body
    )
    return bool(phone_hint and has_code_input)


def _is_phone_code_page(driver) -> bool:
    return _is_phone_code_state(_phone_page_state(driver))


def _is_add_phone_page(driver) -> bool:
    state = _phone_page_state(driver)
    url = str(state.get('url') or '').lower()
    inputs = state.get('inputs') or []
    attrs = ' '.join(' '.join(str(i.get(k) or '') for k in ('type','name','id','autocomplete')) for i in inputs).lower()
    return 'add-phone' in url or 'type tel' in attrs or 'phone' in attrs or 'tel' in attrs


_PHONE_INPUT_SELECTORS = [
    "input[type='tel']",
    "input[name='phone']",
    "input[name='phone_number']",
    "input[autocomplete='tel']",
    "input[id*='phone']",
    "input[placeholder*='Phone']",
    "input[placeholder*='phone']",
]


def _has_strict_add_phone_form(driver) -> bool:
    try:
        return bool(driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const form = document.querySelector('form[action*="/add-phone" i]')
          || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
        if (!form) return false;
        return !![...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
        """))
    except Exception:
        return False


def _auth_origin(driver) -> str:
    try:
        parsed = urlparse(str(driver.current_url or ""))
        if parsed.scheme and parsed.netloc and parsed.hostname and parsed.hostname.endswith("openai.com"):
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return "https://auth.openai.com"


def _ensure_add_phone_input(driver, *, reason: str = ""):
    """确保当前页面回到 add-phone，并返回手机号输入框。

    换号时如果还停留在 phone-verification/OTP 页，必须先回到手机号页，
    再把新号码重新写入页面并重新提交。
    """
    if _has_strict_add_phone_form(driver):
        return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)

    current = str(getattr(driver, "current_url", "") or "")
    if "email-verification" in current.lower():
        logger.info("[Codex][Browser] 当前仍在 email-verification，先等待授权流程自动跳转，避免 invalid_auth_step")
        _wait_after_email_otp_submit(driver, timeout=45)
        if _has_strict_add_phone_form(driver):
            return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)
        current = str(getattr(driver, "current_url", "") or "")

    target = _auth_origin(driver).rstrip("/") + "/add-phone"
    logger.info(
        "[Codex][Browser] 当前不在手机号输入页，准备重新打开 add-phone 后换号：reason=%s url=%s target=%s",
        reason or "retry", current, target,
    )
    try:
        driver.get(target)
        human_delay("navigate")
        return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=10)
    except Exception as first_exc:
        # 某些流程不允许直接打开 /add-phone，尝试浏览器返回到上一页。
        logger.info("[Codex][Browser] 直接打开 add-phone 未拿到输入框，尝试 history back：%s", str(first_exc)[:160])
        try:
            driver.back()
            human_delay("navigate")
            return _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
        except Exception as back_exc:
            raise RuntimeError(
                f"无法回到手机号输入页以重新换号: direct={type(first_exc).__name__}: {first_exc}; "
                f"back={type(back_exc).__name__}: {back_exc}; state={_phone_page_state(driver)}"
            )


def _phone_region_code(phone: str) -> str:
    """Resolve an E.164 number to the ISO region used by OpenAI's country select."""
    try:
        import phonenumbers

        parsed = phonenumbers.parse(str(phone or "").strip(), None)
        region = (
            phonenumbers.region_code_for_number(parsed)
            or phonenumbers.region_code_for_country_code(parsed.country_code)
        )
        return str(region or "").strip().upper()
    except Exception:
        return ""


def _set_phone_value(
    driver,
    phone: str,
    *,
    timeout: int = 10,
    _country_settled: bool = False,
) -> dict:
    """按 FlowPilot 第 9 步逻辑填写 add-phone 表单。

    要点：
    - 所有元素 scoped 到 form[action*="/add-phone"]；
    - 可见 tel 输入框写入“页面期望显示的号码”；
    - 如果页面存在隐藏 input[name="phoneNumber"]，同步写入完整 E.164 号码；
    - 触发 input/change 并 blur，让 React/React-Aria 完成校验。
    """
    if not _has_strict_add_phone_form(driver):
        raise RuntimeError(f"当前不是 add-phone 手机号输入页，不能填写手机号: state={_phone_page_state(driver)}")
    result = driver.execute_script(r"""
    const rawPhone = String(arguments[0] || '').trim();
    const expectedRegion = String(arguments[1] || '').trim().toUpperCase();
    const e164 = rawPhone.startsWith('+') ? rawPhone : ('+' + rawPhone.replace(/\D+/g, ''));
    const digits = e164.replace(/\D+/g, '');
    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    const form = document.querySelector('form[action*="/add-phone" i]')
      || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
    if (!form) {
      return {ok:false, error:'missing_add_phone_form', url: location.href};
    }
    const phoneInput = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')]
      .find(visible);
    if (!phoneInput) {
      return {ok:false, error:'missing_phone_input', url: location.href};
    }

    const hiddenPhoneNumberInput = form.querySelector('input[name="phoneNumber"]');
    const select = form.querySelector('select');
    let dialCode = '';
    let selectedText = '';
    let selectedRegion = '';
    let selectedChanged = false;
    const optionDialCode = (opt) => {
      const text = String(opt?.textContent || opt?.label || opt?.value || '').replace(/\s+/g, ' ').trim();
      const m = text.match(/\+(\d{1,4})\b/);
      return m ? m[1] : '';
    };
    const optionRegion = (opt) => {
      const values = [
        opt?.value,
        opt?.getAttribute?.('data-country-code'),
        opt?.getAttribute?.('data-country'),
        opt?.getAttribute?.('data-region'),
        opt?.getAttribute?.('data-value'),
        opt?.id,
      ];
      for (const raw of values) {
        const value = String(raw || '').trim().toUpperCase();
        if (/^[A-Z]{2}$/.test(value)) return value;
        const token = value.match(/(?:^|[^A-Z])([A-Z]{2})(?:$|[^A-Z])/);
        if (token) return token[1];
      }
      return '';
    };
    if (select) {
      // 参考 FlowPilot ensureCountrySelected：按号码前缀选择对应国家/区号，避免默认国家与号码不一致。
      const options = [...select.options];
      const regionMatched = expectedRegion
        ? options.find(opt => optionRegion(opt) === expectedRegion)
        : null;
      const dialMatched = options
        .map(opt => ({opt, code: optionDialCode(opt)}))
        .filter(x => x.code && digits.startsWith(x.code))
        .sort((a, b) => b.code.length - a.code.length)[0]?.opt;
      const matched = regionMatched || dialMatched;
      if (matched && select.value !== matched.value) {
        select.value = matched.value;
        select.dispatchEvent(new Event('input', {bubbles:true}));
        select.dispatchEvent(new Event('change', {bubbles:true}));
        selectedChanged = true;
      }
      if (select.selectedIndex >= 0 && select.options[select.selectedIndex]) {
        const opt = select.options[select.selectedIndex];
        selectedText = String(opt.textContent || opt.label || opt.value || '').replace(/\s+/g, ' ').trim();
        selectedRegion = optionRegion(opt);
        dialCode = optionDialCode(opt);
      }
    }

    // FlowPilot：可见框一般填 national number；隐藏 phoneNumber 填完整 E.164。
    // 若无法判断页面区号，则可见框填完整 +E164，避免丢国家码。
    let visibleValue = e164;
    if (dialCode && digits.startsWith(dialCode) && digits.length > dialCode.length + 3) {
      visibleValue = digits.slice(dialCode.length);
      if (!visibleValue) visibleValue = e164;
    }

    const setNativeValue = (el, value) => {
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
      el.focus();
      if (setter) setter.call(el, ''); else el.value = '';
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
      if (setter) setter.call(el, value); else el.value = value;
      el.dispatchEvent(new Event('input', {bubbles:true}));
      el.dispatchEvent(new Event('change', {bubbles:true}));
    };

    phoneInput.scrollIntoView({block:'center'});
    setNativeValue(phoneInput, visibleValue);
    if (hiddenPhoneNumberInput) {
      hiddenPhoneNumberInput.value = e164;
      hiddenPhoneNumberInput.dispatchEvent(new Event('input', {bubbles:true}));
      hiddenPhoneNumberInput.dispatchEvent(new Event('change', {bubbles:true}));
    }
    phoneInput.blur();
    document.body?.focus?.();
    return {
      ok: true,
      e164,
      visibleValue,
      actualVisible: phoneInput.value || '',
      hiddenValue: hiddenPhoneNumberInput ? (hiddenPhoneNumberInput.value || '') : '',
      dialCode,
      selectedText,
      selectedRegion,
      selectedChanged,
      expectedRegion,
      selectedValue: select ? (select.value || '') : '',
      inputName: phoneInput.getAttribute('name') || '',
      inputId: phoneInput.id || '',
      url: location.href,
    };
    """, phone, _phone_region_code(phone))
    if not result or not result.get("ok"):
        raise RuntimeError(f"手机号写入失败 result={result} state={_phone_page_state(driver)}")
    if result.get("selectedChanged") and not _country_settled:
        # React rebuilds the phone input after a country change. Fill once more
        # after that render so the selected country and national number stay in sync.
        time.sleep(0.6)
        return _set_phone_value(
            driver,
            phone,
            timeout=timeout,
            _country_settled=True,
        )
    expected_region = str(result.get("expectedRegion") or "").strip().upper()
    selected_region = str(result.get("selectedRegion") or "").strip().upper()
    if expected_region and selected_region != expected_region:
        raise RuntimeError(
            "手机号国家选项匹配失败 "
            f"expected_region={expected_region} selected_region={selected_region or '-'} "
            f"selected_value={result.get('selectedValue') or '-'} "
            f"selected_text={result.get('selectedText') or '-'}"
        )
    actual = str(result.get("actualVisible") or "").strip()
    visible_value = str(result.get("visibleValue") or "").strip()
    hidden_value = str(result.get("hiddenValue") or "").strip()
    e164 = str(result.get("e164") or "").strip()
    # OpenAI/React-Aria 电话框会自动格式化，例如 +84925154291 -> +84 925 154 291。
    # 不能按界面字符串精确比较，只比较数字归一化后的值。
    actual_digits = ''.join(ch for ch in actual if ch.isdigit())
    visible_digits = ''.join(ch for ch in visible_value if ch.isdigit())
    e164_digits = ''.join(ch for ch in e164 if ch.isdigit())
    hidden_digits = ''.join(ch for ch in hidden_value if ch.isdigit())
    dial_code_digits = ''.join(ch for ch in str(result.get("dialCode") or "") if ch.isdigit())
    national_digits = e164_digits[len(dial_code_digits):] if dial_code_digits and e164_digits.startswith(dial_code_digits) else ""
    expected_visible_ok = bool(actual_digits) and (
        actual_digits == visible_digits or actual_digits == e164_digits or
        (national_digits and actual_digits == national_digits)
    )
    if not expected_visible_ok:
        # A country change can asynchronously rebuild the tel input. In that
        # window React may preserve a stale, truncated value. Re-find the current
        # input and retry once with the complete E.164 value.
        retry = driver.execute_script(r"""
        const e164 = String(arguments[0] || '').trim();
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const form = document.querySelector('form[action*="/add-phone" i]')
          || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
        if (!form) return null;
        const input = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
        if (!input) return null;
        const hidden = form.querySelector('input[name="phoneNumber"]');
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
        input.focus();
        if (setter) setter.call(input, e164); else input.value = e164;
        input.dispatchEvent(new Event('input', {bubbles:true}));
        input.dispatchEvent(new Event('change', {bubbles:true}));
        if (hidden) {
          if (setter) setter.call(hidden, e164); else hidden.value = e164;
          hidden.dispatchEvent(new Event('input', {bubbles:true}));
          hidden.dispatchEvent(new Event('change', {bubbles:true}));
        }
        input.blur();
        document.body?.focus?.();
        return {actualVisible: input.value || '', visibleValue: e164, hiddenValue: hidden ? (hidden.value || '') : ''};
        """, e164)
        if retry:
            time.sleep(0.35)
            settled = driver.execute_script(r"""
            const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const form = document.querySelector('form[action*="/add-phone" i]')
              || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
            if (!form) return null;
            const input = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
            if (!input) return null;
            const hidden = form.querySelector('input[name="phoneNumber"]');
            return {actualVisible: input.value || '', visibleValue: String(arguments[0] || ''), hiddenValue: hidden ? (hidden.value || '') : ''};
            """, e164)
            result.update(settled or retry)
            actual = str(result.get("actualVisible") or "").strip()
            visible_value = str(result.get("visibleValue") or "").strip()
            hidden_value = str(result.get("hiddenValue") or "").strip()
            actual_digits = ''.join(ch for ch in actual if ch.isdigit())
            visible_digits = ''.join(ch for ch in visible_value if ch.isdigit())
            hidden_digits = ''.join(ch for ch in hidden_value if ch.isdigit())
            expected_visible_ok = bool(actual_digits) and (
                actual_digits == visible_digits or actual_digits == e164_digits or
                (national_digits and actual_digits == national_digits)
            )
    if not expected_visible_ok:
        raise RuntimeError(f"手机号可见输入框校验失败 expected_digits={visible_digits or e164_digits} actual={actual} result={result} state={_phone_page_state(driver)}")
    if hidden_value and hidden_digits != e164_digits:
        raise RuntimeError(f"手机号隐藏字段校验失败 expected={e164} actual={hidden_value} result={result} state={_phone_page_state(driver)}")
    return result


def _blur_active_input_and_wait(driver, *, label: str = "输入完成") -> None:
    """输入手机号后移开焦点，并给前端校验/格式化留处理时间。"""
    try:
        driver.execute_script(r"""
        const active = document.activeElement;
        if (active && typeof active.blur === 'function') active.blur();
        document.body?.focus?.();
        document.dispatchEvent(new Event('change', {bubbles:true}));
        """)
    except Exception:
        pass
    seconds = random.uniform(1.8, 3.2)
    logger.info("[Codex][Browser] %s，已移开焦点，等待页面处理 %.1f 秒", label, seconds)
    time.sleep(seconds)


def _verify_add_phone_value_before_submit(driver, expected_e164: str) -> dict:
    result = driver.execute_script(r"""
    const expected = String(arguments[0] || '').trim();
    const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
    const form = document.querySelector('form[action*="/add-phone" i]')
      || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
    if (!form) return {ok:false, error:'missing_add_phone_form', url: location.href};
    const input = [...form.querySelectorAll('input[type="tel"], input[name="__reservedForPhoneNumberInput_tel"], input[autocomplete="tel"], input[name="phone"], input[name="phone_number"]')].find(visible);
    const hidden = form.querySelector('input[name="phoneNumber"]');
    const visibleValue = String(input?.value || '').trim();
    const hiddenValue = String(hidden?.value || '').trim();
    const digits = value => String(value || '').replace(/\D+/g, '');
    const visibleDigits = digits(visibleValue);
    const hiddenDigits = digits(hiddenValue);
    const expectedDigits = digits(expected);
    // 输入框可能被自动格式化，按数字比较；隐藏字段如果存在必须等于完整 E.164。
    const select = form.querySelector('select');
    const selectedText = String(select?.selectedOptions?.[0]?.textContent || select?.selectedOptions?.[0]?.label || '').replace(/\s+/g, ' ').trim();
    const dialCode = (selectedText.match(/\+(\d{1,4})\b/) || [,''])[1];
    const nationalExpected = dialCode && expectedDigits.startsWith(dialCode)
      ? expectedDigits.slice(dialCode.length) : '';
    // The visible field may contain either E.164 or the national part. When the
    // hidden phoneNumber field exists it must still retain the complete E.164 value.
    const visibleOk = !!visibleDigits && (visibleDigits === expectedDigits || (!!nationalExpected && visibleDigits === nationalExpected));
    const ok = visibleOk && (!hidden || hiddenDigits === expectedDigits);
    return {ok, visibleValue, hiddenValue, expected, visibleDigits, hiddenDigits, expectedDigits, nationalExpected, dialCode, url: location.href};
    """, expected_e164)
    if not result or not result.get("ok"):
        raise RuntimeError(f"手机号提交前校验失败 result={result} state={_phone_page_state(driver)}")
    return result


def _wait_page_settle_after_submit() -> None:
    """点击提交后先等待页面处理，再检查发送状态。"""
    seconds = random.uniform(2.0, 4.0)
    logger.info("[Codex][Browser] 已点击提交，等待页面发送/跳转处理 %.1f 秒后检查状态", seconds)
    time.sleep(seconds)


def _refresh_add_phone_for_retry(driver, *, reason: str = "") -> None:
    """发送失败/换号前刷新手机号页，避免旧错误状态和旧号码残留。"""
    try:
        logger.info("[Codex][Browser] 发送失败/准备换号，刷新手机号页面：%s", reason or "retry")
        # Refreshing phone-verification preserves the rejected OTP flow in
        # React state, so the next number can be displayed while its submit is
        # ignored. A direct navigation creates a fresh add-phone form.
        driver.get(_auth_origin(driver).rstrip("/") + "/add-phone")
        human_delay("navigate")
        try:
            _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
            return
        except Exception:
            pass
        # 如果刷新后仍不在输入页，强制回 add-phone。
        target = _auth_origin(driver).rstrip("/") + "/add-phone"
        logger.info("[Codex][Browser] 刷新后未找到手机号输入框，重新打开：%s", target)
        driver.get(target)
        human_delay("navigate")
        _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=8)
    except Exception as exc:
        logger.info("[Codex][Browser] 刷新手机号页失败，下一轮会再次尝试回到 add-phone：%s", str(exc)[:180])


def _click_add_phone_continue_button(driver, *, timeout: int = 10) -> dict:
    """点击 add-phone 表单里的 Continue/続行 按钮。

    参考 FlowPilot 的 getAddPhoneSubmitButton + simulateClick：优先在 add-phone form 内找
    enabled submit，点击失败时用 form.requestSubmit(button) 兜底。
    """
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            btn = driver.execute_script(r"""
            const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const enabled = el => {
              if (!el) return false;
              if (el.disabled) return false;
              if (String(el.getAttribute('aria-disabled') || '').toLowerCase() === 'true') return false;
              return true;
            };
            const form = document.querySelector('form[action*="/add-phone" i]')
              || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
            if (!form) return null;
            const buttons = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')];
            return buttons.find(b => visible(b) && enabled(b) && (b.getAttribute('data-dd-action-name') || '').toLowerCase() === 'continue')
              || buttons.find(b => visible(b) && enabled(b))
              || buttons.find(b => visible(b))
              || null;
            """)
            if btn:
                driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                time.sleep(random.uniform(0.3, 0.8))
                try:
                    text = str(getattr(btn, 'text', '') or btn.get_attribute('value') or btn.get_attribute('data-dd-action-name') or '').strip()
                except Exception:
                    text = ''
                try:
                    btn.click()
                    _wait_page_settle_after_submit()
                    return {"ok": True, "method": "click", "text": text}
                except Exception as click_exc:
                    last = click_exc
                    submitted = driver.execute_script(r"""
                    const btn = arguments[0];
                    const form = btn?.form || btn?.closest?.('form');
                    if (form && typeof form.requestSubmit === 'function') {
                      form.requestSubmit(btn);
                      return true;
                    }
                    if (btn && typeof btn.click === 'function') {
                      btn.click();
                      return true;
                    }
                    return false;
                    """, btn)
                    if submitted:
                        _wait_page_settle_after_submit()
                        return {"ok": True, "method": "requestSubmit", "text": text, "click_error": str(click_exc)[:160]}
        except Exception as exc:
            last = exc
        time.sleep(0.25)
    raise RuntimeError(f"submit_missing: add-phone Continue/続行 submit button not found last={last} state={_phone_page_state(driver)}")


def _force_submit_add_phone_form(driver) -> dict:
    """add-phone 页面点击按钮没生效时，直接 requestSubmit 当前 form。"""
    try:
        return driver.execute_script(r"""
        const visible = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
        const form = document.querySelector('form[action*="/add-phone" i]')
          || [...document.querySelectorAll('form')].find(f => /add-phone/i.test(f.getAttribute('action') || ''));
        if (!form) return {ok:false, reason:'missing_form', url: location.href};
        const btn = [...form.querySelectorAll('button[type="submit"],input[type="submit"]')]
          .find(el => visible(el) && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true')
          || form.querySelector('button[type="submit"],input[type="submit"]');
        if (btn) btn.scrollIntoView({block:'center'});
        if (typeof form.requestSubmit === 'function') form.requestSubmit(btn || undefined);
        else if (btn && typeof btn.click === 'function') btn.click();
        else form.submit();
        return {ok:true, method: btn ? 'requestSubmit(button)' : 'requestSubmit(form)', url: location.href};
        """) or {}
    except Exception as exc:
        return {ok:false, reason:f'{type(exc).__name__}: {exc}', url:getattr(driver, 'current_url', '')}


def _wait_after_phone_send(driver, timeout: int = 12) -> str:
    end = time.time() + timeout
    last = {}
    force_submitted = False
    while time.time() < end:
        _raise_if_codex_cancelled()
        time.sleep(1)
        last = _phone_page_state(driver)
        # 必须优先判断验证码页：页面文案里可能包含 send/limit/check 等词，不能把
        # “Check your phone / Enter the verification code...” 误判成发送失败。
        if _is_phone_code_state(last):
            return 'code_page'
        body = str(last.get('bodyText') or '')
        reason = _classify_phone_page_failure(last)
        if reason:
            raise RuntimeError(f"{reason}: {body[:240]}")
        # 仍在 add-phone 且字段有 aria-invalid，认为号码被拒。
        if _is_add_phone_page(driver):
            invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in (last.get('inputs') or []))
            if invalid:
                raise RuntimeError(f"invalid_phone: add-phone input aria-invalid state={last}")
            # Cloak/React-Aria 场景下 btn.click 可能只聚焦没触发表单提交；补一次 requestSubmit。
            if not force_submitted and time.time() > end - timeout + 3:
                info = _force_submit_add_phone_form(driver)
                logger.info("[Codex][Browser] add-phone 点击后仍停留本页，补执行 form.requestSubmit：%s", info)
                force_submitted = True
                time.sleep(2)
    if _is_phone_code_state(last) or _is_phone_code_page(driver):
        return 'code_page'
    if _is_add_phone_page(driver):
        raise RuntimeError(f"send_not_accepted: 提交后仍停留在 add-phone state={last}")
    return 'unknown'


def _wait_after_phone_otp_submit(driver, timeout: int = 20) -> str:
    """手机验证码提交后等待结果。

    成功时通常会跳出 phone-verification，进入 consent/workspace/callback；不能在提交后
    3 秒立刻读取旧页面文案并按 send_limited 判失败。只有明确仍在手机号流程且出现错误时
    才返回失败。
    """
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        _raise_if_codex_cancelled()
        time.sleep(1)
        current = str(getattr(driver, "current_url", "") or "")
        if _is_callback_url(current):
            return "callback"
        last = _phone_page_state(driver)
        # 已离开手机验证码/加手机号页面，说明验证码被接受，后续交给 consent/callback 流程。
        if not _is_phone_code_state(last) and not _is_add_phone_page(driver):
            return "left_phone_flow"
        # 仍在验证码页时，只把明确错误当失败；普通 Check your phone 页面继续等。
        if _is_phone_code_state(last):
            inputs = last.get('inputs') or []
            invalid = any(str(i.get('ariaInvalid') or '').lower() == 'true' for i in inputs)
            body = str(last.get('bodyText') or '').lower()
            if invalid or any(k in body for k in (
                'invalid code', 'incorrect code', 'wrong code', 'expired code',
                'code is invalid', 'code was invalid', '验证码无效', '验证码错误', '验证码已过期',
                '認証コードが無効', 'コードが正しく',
            )):
                raise RuntimeError(f"invalid_phone_code: {(last.get('bodyText') or '')[:240]}")
            continue
        reason = _classify_phone_page_failure(last)
        if reason:
            raise RuntimeError(f"{reason}: {(last.get('bodyText') or '')[:240]}")
    # 超时后再看一次：如果已经离开手机号流程，视为通过；如果仍在验证码页但没明确错误，交给后续流程继续试。
    current = str(getattr(driver, "current_url", "") or "")
    if _is_callback_url(current):
        return "callback"
    last = _phone_page_state(driver)
    if not _is_phone_code_state(last) and not _is_add_phone_page(driver):
        return "left_phone_flow"
    if _is_phone_code_state(last):
        return "still_code_page"
    return "unknown"


def _classify_phone_page_failure(state: dict) -> str:
    if _is_phone_code_state(state):
        return ''
    # WhatsApp 用 DOM radio value 判断；其它发送失败用服务端/页面错误文本兜底。
    radios = state.get('radios') or []
    if any('whatsapp' in str(r.get('value','')).lower().replace(' ', '') and r.get('checked') for r in radios):
        return 'whatsapp_channel'
    text = str(state.get('bodyText') or '').lower()
    if 'invalid_auth_step' in text or 'invalid auth step' in text:
        return 'invalid_auth_step'
    if any(k in text for k in ('invalid phone', 'not a valid phone', 'phone number is not valid', '号码无效', '手机号无效')):
        return 'invalid_phone'
    if any(k in text for k in (
        'cannot send', 'could not send', 'unable to send', 'failed to send', 'send failed',
        '发送失败', '发送失败了', '无法发送', '不能发送', '无法向',
        '送信できません', '送信に失敗', '送信できなかった',
    )):
        return 'delivery_refused'
    if any(k in text for k in ('too many', 'rate limit', 'throttle', '频繁', '限流')):
        return 'send_limited'
    return ''

def _sleep_before_phone_retry(attempt: int, max_retries: int, *, prefix: str = "[Codex][Browser]") -> None:
    """换号前随机等待，至少 3 秒，避免连续提交号码过快。"""
    if attempt >= max_retries:
        return
    seconds = random.uniform(3.0, 8.0)
    logger.info("%s 换号前随机等待 %.1f 秒", prefix, seconds)
    time.sleep(seconds)


def _do_phone_verification_if_present(driver) -> None:
    """如果页面要求手机号验证，则用当前 sms_provider 自动完成。"""
    try:
        # 如果页面没有手机号输入框，直接返回。
        classification, oauth_state = _wait_for_oauth_page_state(driver, timeout=12)
        if classification in ("callback", "consent_workspace"):
            logger.info(
                "[Codex][Browser] 已确认进入后续授权步骤，无需手机号验证：%s",
                _oauth_state_for_log(oauth_state, classification),
            )
            return
        if classification == "auth_error":
            raise RuntimeError("Codex 授权页返回认证错误：" + _oauth_state_for_log(oauth_state, classification))
        if classification == "cloudflare_challenge":
            raise RuntimeError("Codex 授权页安全检查超时：" + _oauth_state_for_log(oauth_state, classification))
        if classification not in ("phone_input", "phone_otp"):
            raise RuntimeError(
                "手机号步骤前的授权页状态不明确，停止等待 callback："
                + _oauth_state_for_log(oauth_state, classification)
            )
        if bool(getattr(_codex_cfg, "CODEX_STOP_BEFORE_PHONE", False)):
            logger.info(
                "[Codex][Browser][检查点] 已确认到达手机号步骤，按安全开关停止；未创建接码客户端、未取号、未提交手机号：%s",
                _oauth_state_for_log(oauth_state, classification),
            )
            raise RuntimeError("CODEX_PHONE_CHECKPOINT_REACHED")

        provider = str(getattr(sms_provider._cfg, "SMS_PROVIDER", "") or "").strip().lower() if hasattr(sms_provider, "_cfg") else ""
        http = sms_provider._http()
        max_retries = int(getattr(sms_provider._cfg, "SMS_MAX_RETRIES", 10) or 10) if hasattr(sms_provider, "_cfg") else 10

        last_err = None
        last_number_err = None
        for attempt in range(1, max_retries + 1):
            _raise_if_codex_cancelled()
            activation_id = None
            try:
                activation_id, phone = sms_provider.acquire_number(http)
                logger.info("[Codex][Browser] 手机验证尝试 %s/%s，provider=%s，号码=+%s", attempt, max_retries, provider, phone)
                logger.info("[Codex][Browser] 准备手机号输入页，重新设置新手机号")
                _ensure_add_phone_input(driver, reason=f"attempt-{attempt}")
                phone_fill = _set_phone_value(driver, f"+{phone}", timeout=10)
                logger.info(
                    "[Codex][Browser] 已重新设置手机号：e164=%s visible=%s hidden=%s dialCode=%s country=%s",
                    phone_fill.get("e164"), phone_fill.get("actualVisible"), phone_fill.get("hiddenValue") or "-",
                    phone_fill.get("dialCode") or "-", (str(phone_fill.get("selectedText") or "-") + (" [changed]" if phone_fill.get("selectedChanged") else "")),
                )
                _blur_active_input_and_wait(driver, label="手机号输入完成")
                phone_verify = _verify_add_phone_value_before_submit(driver, str(phone_fill.get("e164") or f"+{phone}"))
                logger.info("[Codex][Browser] 手机号提交前校验通过：visible=%s hidden=%s", phone_verify.get("visibleValue"), phone_verify.get("hiddenValue") or "-")
                logger.info("[Codex][Browser] 检查并选择 SMS 短信通道")
                _select_sms_channel_or_raise(driver)
                _blur_active_input_and_wait(driver, label="短信通道确认完成")
                submit_info = _click_add_phone_continue_button(driver, timeout=10)
                logger.info("[Codex][Browser] 已点击手机号 Continue/続行 按钮：%s，等待进入短信验证码页", submit_info)
                _wait_page_settle_after_submit()

                # 等待页面进入 phone-verification；若号码无效/无法发送/WhatsApp 通道，立即换号。
                _wait_after_phone_send(driver, timeout=15)
                logger.info("[Codex][Browser] 已进入手机验证码页")

                sms_provider.set_status(activation_id, 1, http=http)
                logger.info(
                    "[Codex][Browser] 短信已发送，开始轮询验证码 activation_id=%s wait=%ss interval=%ss",
                    activation_id, sms_provider._cfg.SMS_CODE_WAIT, sms_provider._cfg.SMS_POLL_INTERVAL
                )
                sms_code = sms_provider.wait_for_sms_code(activation_id, http)
                _raise_if_codex_cancelled()
                logger.info("[Codex][Browser] 手机 OTP 收到：%s", sms_code)
                _type_otp(driver, sms_code)
                logger.info("[Codex][Browser] 已填写手机 OTP")
                human_delay("otp_input")
                if not _click_if_present(driver, ["button[type='submit']", "input[type='submit']"], timeout=10):
                    raise RuntimeError(f"verify_submit_missing: phone verification submit not found state={_phone_page_state(driver)}")
                logger.info("[Codex][Browser] 已提交手机 OTP，等待验证结果")
                otp_outcome = _wait_after_phone_otp_submit(driver, timeout=25)
                logger.info("[Codex][Browser] 手机 OTP 提交后状态：%s", otp_outcome)
                sms_provider.complete(activation_id, http)
                return
            except Exception as exc:
                last_err = exc
                if activation_id:
                    last_number_err = exc
                logger.warning("[Codex][Browser] 手机验证尝试失败，换号：%s", str(exc)[:240])
                if activation_id:
                    try:
                        # Keep retries single-activation: the provider must
                        # acknowledge cancellation before another number is acquired.
                        sms_provider.cancel(activation_id, http, background=False)
                    except Exception:
                        pass
                if "invalid_auth_step" in str(exc):
                    raise RuntimeError(
                        "手机号流程进入 invalid_auth_step，说明授权状态还未从 email-verification 正常跳转或已失效；"
                        "已停止继续换号，避免继续消耗号码"
                    ) from exc
                # 如果已经离开手机号/验证码相关页面，认为通过或不再需要；
                # 如果仍在 phone-verification，则下一轮必须回 add-phone 重新填新号码再提交。
                try:
                    if _is_phone_code_page(driver):
                        logger.info("[Codex][Browser] 当前仍在手机验证码页，下一轮将返回 add-phone 重新设置新号码")
                    else:
                        _find_any(driver, _PHONE_INPUT_SELECTORS, timeout=2)
                except Exception:
                    if _is_add_phone_page(driver) or _is_phone_code_page(driver):
                        logger.info("[Codex][Browser] 仍处于手机号流程，继续换号重试")
                    else:
                        logger.info("[Codex][Browser] 手机输入页已消失，继续后续流程")
                        return
                if attempt < max_retries:
                    _refresh_add_phone_for_retry(driver, reason=str(exc)[:120])
                _sleep_before_phone_retry(attempt, max_retries)
        final_err = last_number_err or last_err
        raise RuntimeError(f"Roxy 手机验证重试 {max_retries} 次仍失败，最后错误：{final_err}")
    finally:
        try:
            http.close()
        except Exception:
            pass


def _finish_consent_workspace(driver) -> str:
    """点击 Codex consent/workspace 页面里的继续/允许按钮，直到 callback。"""
    end = time.time() + int(_roxy_cfg.ROXY_CODEX_CALLBACK_TIMEOUT)
    unknown_since = None
    while time.time() < end:
        _raise_if_codex_cancelled()
        callback = _extract_callback_url_from_any_window(driver)
        if callback:
            return callback
        page_state = _phone_page_state(driver)
        classification = _classify_oauth_page_state(page_state)
        if classification == "auth_error":
            raise RuntimeError("Codex 授权确认页返回认证错误：" + _oauth_state_for_log(page_state, classification))
        if classification == "cloudflare_challenge":
            classification, page_state = _wait_for_oauth_page_state(driver, timeout=15)
            if classification in ("cloudflare_challenge", "unknown"):
                raise RuntimeError("Codex 授权确认页安全检查超时：" + _oauth_state_for_log(page_state, classification))
            continue
        if classification == "unknown":
            unknown_since = unknown_since or time.time()
            if time.time() - unknown_since >= 12:
                raise RuntimeError("Codex 授权确认页状态不明确：" + _oauth_state_for_log(page_state, classification))
            time.sleep(0.8)
            continue
        unknown_since = None
        if classification != "consent_workspace":
            raise RuntimeError(
                "Codex 授权确认阶段出现意外页面：" + _oauth_state_for_log(page_state, classification)
            )
        clicked = False
        for selectors in [
            ["//button[contains(., 'Allow')]", "//button[contains(., 'Authorize')]", "//button[contains(., 'Continue')]"],
            ["//button[contains(., 'Select')]", "//button[contains(., 'Use workspace')]", "//button[contains(., 'Confirm')]"],
            ["//button[contains(., '允许')]", "//button[contains(., '授权')]", "//button[contains(., '继续')]", "//button[contains(., '确认')]"],
            ["button[type='submit']"],
        ]:
            if _click_if_present(driver, selectors, timeout=2):
                clicked = True
                human_delay("form")
                break
        if not clicked:
            time.sleep(0.8)
    final_state = _phone_page_state(driver)
    raise RuntimeError(
        "等待 Codex callback 超时：" + _oauth_state_for_log(final_state, _classify_oauth_page_state(final_state))
    )




def clear_roxy_browser_auth_state(driver) -> None:
    """清空当前 Roxy 浏览器里的 OpenAI/ChatGPT 登录态与缓存，用于注册后复用同一环境跑 Codex。"""
    origins = [
        "https://auth.openai.com",
        "https://chatgpt.com",
        "https://openai.com",
        "https://platform.openai.com",
    ]
    logger.info("[Codex][Browser] 复用注册窗口：开始清理 Cookie / localStorage / sessionStorage / cache")
    try:
        driver.execute_cdp_cmd("Network.enable", {})
    except Exception:
        pass
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        logger.info("[Codex][Browser] 已清理浏览器 Cookie")
    except Exception as exc:
        logger.info("[Codex][Browser] 清理 Cookie 失败，继续尝试其它缓存：%s", str(exc)[:160])
    try:
        driver.execute_cdp_cmd("Network.clearBrowserCache", {})
        logger.info("[Codex][Browser] 已清理浏览器 Cache")
    except Exception as exc:
        logger.info("[Codex][Browser] 清理 Cache 失败，继续：%s", str(exc)[:160])
    for origin in origins:
        try:
            driver.execute_cdp_cmd("Storage.clearDataForOrigin", {
                "origin": origin,
                "storageTypes": "all",
            })
            logger.info("[Codex][Browser] 已清理站点数据：%s", origin)
        except Exception as exc:
            logger.debug("[Codex][Browser] 清理站点数据失败 %s: %s", origin, exc)
    try:
        driver.get("about:blank")
    except Exception:
        pass
    time.sleep(1.0)
    logger.info("[Codex][Browser] 注册窗口登录态清理完成，准备开始 Codex 授权")

def _run_roxy_codex_oauth_once(
    email: str,
    otp_provider=None,
    proxy: str | None = None,
    force: bool = False,
    password: str = "",
    totp_secret: str = "",
    existing_driver=None,
    existing_opened=None,
    reuse_existing_profile: bool = False,
    clear_existing_state: bool = True,
) -> dict:
    """指纹浏览器 Codex OAuth 入口。

    existing_driver/existing_opened 用于“注册成功后立刻跑 Codex”：
    复用注册时的 Roxy 窗口，不新建环境，只清理浏览器状态后开始授权。
    """
    from core import codex_oauth as proto

    if not force and not proto._cfg.ENABLE_CODEX_AUTO:
        return proto._codex_result(status="skipped", message="ENABLE_CODEX_AUTO=False")
    if not email:
        return proto._codex_result(status="skipped", message="email 为空")
    if otp_provider is None:
        otp_provider = wait_for_otp

    client = None if reuse_existing_profile else RoxyBrowserClient()
    if client is not None:
        client.preflight(proxy_url=proxy)
    opened = existing_opened if reuse_existing_profile else client.open_profile(proxy_url=proxy)
    browser_kind_token = _CODEX_BROWSER_KIND.set(_detect_browser_kind(opened))
    driver = existing_driver if reuse_existing_profile else None
    owns_driver = not reuse_existing_profile
    unregister_cancel = lambda: None
    traffic_controls = None
    try:
        proto.raise_if_codex_cancelled()
        auth_source = proto._codex_auth_url_source()
        code_verifier = None
        if auth_source == "cpa":
            cpa_auth = proto._request_cpa_authorize_url()
            state = cpa_auth["state"]
            auth_url = cpa_auth["auth_url"]
            logger.info("[Codex][Browser] 当前使用 CPA 授权地址: %s", _oauth_url_for_log(auth_url))
        elif auth_source == "local":
            code_verifier, code_challenge = proto._generate_pkce()
            state = proto._generate_state()
            auth_url = proto._build_authorize_url(state, code_challenge, prompt="login")
            logger.info("[Codex][Browser] 当前使用本地 PKCE 授权地址: %s", _oauth_url_for_log(auth_url))
        else:
            raise RuntimeError(f"[Codex][Browser] 不支持的 CODEX_AUTH_URL_SOURCE={auth_source!r}")

        if not driver:
            driver = _build_driver(opened)
        traffic_controls = _install_codex_traffic_controls(
            driver,
            reuse_existing_filters=(
                reuse_existing_profile and _detect_browser_kind(opened) == "Roxy"
            ),
        )
        unregister_cancel = proto.register_codex_cancel_callback(lambda: driver.quit())
        proto.raise_if_codex_cancelled()
        driver.set_page_load_timeout(int(_roxy_cfg.ROXY_SELENIUM_TIMEOUT))
        logger.info("[Codex][Browser] 开始授权：%s，profile=%s，reuse_existing_profile=%s", email, opened.profile_id, reuse_existing_profile)
        if reuse_existing_profile and clear_existing_state:
            clear_roxy_browser_auth_state(driver)

        _fill_email_and_otp(
            driver,
            email,
            otp_provider,
            auth_url,
            password=password,
            totp_secret=totp_secret,
        )
        human_delay("api")
        logger.info("[Codex][Browser] 检查是否需要手机号验证")
        _do_phone_verification_if_present(driver)
        logger.info("[Codex][Browser] 手机验证处理完成/无需处理，等待授权确认和 callback")
        callback_url = _finish_consent_workspace(driver)
        code = proto._extract_code(callback_url, state)
        logger.info("[Codex][Browser] 已捕获 callback code：%s...", code[:24])

        if auth_source == "cpa":
            submit_payload = proto._submit_cpa_callback(callback_url)
            path = proto._save_cpa_local_record(
                email=email,
                callback_url=callback_url,
                auth_url=auth_url,
                state=state,
                submit_payload=submit_payload,
            )
            msg = submit_payload.get("message") or submit_payload.get("status_message") or "CPA callback submitted"
            return proto._codex_result(
                status="success",
                ok=True,
                email=email,
                file_path=str(path) if path else None,
                callback_url=callback_url,
                message=f"{_codex_driver_name()}: {msg}",
            )

        if not code_verifier:
            raise RuntimeError("[Codex][Browser] local 模式缺少 code_verifier")
        session = proto.BrowserSession(proxy=proxy)
        token_resp = proto.exchange_codex_token(session, code, code_verifier)
        id_claims = proto._parse_id_token(token_resp.get("id_token", ""))
        effective_email = id_claims.get("email") or email
        storage = proto.build_codex_storage(token_resp, id_claims)
        path = proto.save_codex_credential(storage, effective_email, id_claims.get("plan_type", ""))
        return proto._codex_result(
            status="success",
            ok=True,
            email=effective_email,
            file_path=str(path),
            callback_url=callback_url,
            message=f"{_codex_driver_name()} plan={id_claims.get('plan_type') or 'unknown'}",
        )
    except Exception as exc:
        if proto.codex_cancel_requested():
            logger.info("[Codex][Browser] 补跑已停止：%s", email)
            return proto._codex_result(status="stopped", email=email, message="用户请求停止 Codex 补跑")
        logger.warning("[Codex][Browser] 失败：%s，%s: %s", email, type(exc).__name__, str(exc)[:240])
        logger.debug("[Codex][Browser] 失败详情", exc_info=True)
        return proto._codex_result(status="failed", email=email, message=f"{type(exc).__name__}: {str(exc)[:220]}")
    finally:
        unregister_cancel()
        if driver is not None:
            try:
                _finalize_codex_traffic_controls(driver, traffic_controls)
            except Exception as exc:
                logger.info("[Codex][Browser][流量] 汇总失败：%s", str(exc)[:160])
        # 注册后复用窗口时，driver/profile 生命周期由注册流程统一清理，
        # 这里不能 quit/delete，否则会提前销毁注册环境。
        if owns_driver and driver and not bool(_roxy_cfg.ROXY_KEEP_BROWSER_OPEN):
            try:
                driver.quit()
            except Exception:
                pass
        if owns_driver and client and not bool(_roxy_cfg.ROXY_KEEP_BROWSER_OPEN):
            client.cleanup_profile(opened)
        try:
            _CODEX_BROWSER_KIND.reset(browser_kind_token)
        except Exception:
            pass


@timed_codex_result
def run_roxy_codex_oauth(
    email: str,
    otp_provider=None,
    proxy: str | None = None,
    force: bool = False,
    password: str = "",
    totp_secret: str = "",
    existing_driver=None,
    existing_opened=None,
    reuse_existing_profile: bool = False,
    clear_existing_state: bool = True,
) -> dict:
    """指纹浏览器 Codex OAuth 入口；CPA callback 409 timeout 时重新开启一轮授权。"""
    from core import codex_oauth as proto

    max_rounds = 2
    last_result = None
    for round_no in range(1, max_rounds + 1):
        if round_no > 1:
            logger.warning(
                "[Codex][Browser] CPA callback 返回 Timeout waiting for OAuth callback，重新开启第 %s/%s 轮 Codex 授权：%s",
                round_no, max_rounds, email,
            )
        result = _run_roxy_codex_oauth_once(
            email=email,
            otp_provider=otp_provider,
            proxy=proxy,
            force=force,
            password=password,
            totp_secret=totp_secret,
            existing_driver=existing_driver,
            existing_opened=existing_opened,
            reuse_existing_profile=reuse_existing_profile,
            clear_existing_state=clear_existing_state,
        )
        last_result = result
        if result.get("ok"):
            return result
        msg = result.get("message") or result.get("error") or ""
        if not proto._is_cpa_callback_reauth_error(msg):
            return result
    if last_result:
        last_result = dict(last_result)
        last_result["message"] = f"CPA callback 超时，已重新授权 {max_rounds} 轮仍失败：{last_result.get('message') or ''}"
        return last_result
    return proto._codex_result(status="failed", email=email, message="CPA callback 超时，重新授权失败")
