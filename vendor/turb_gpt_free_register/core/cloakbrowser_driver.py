# -*- coding: utf-8 -*-
"""CloakBrowser 的 Selenium 风格轻量适配层。"""
from __future__ import annotations

import logging
import json
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from config import cloakbrowser as _cfg

logger = logging.getLogger(__name__)

_CLOAK_LAUNCH_LOCK = threading.Lock()


def _close_resource(resource: Any) -> None:
    """Close browser side resources and temporary profiles uniformly."""
    closer = getattr(resource, "close", None)
    if not callable(closer):
        closer = getattr(resource, "cleanup", None)
    if callable(closer):
        closer()


@dataclass
class CloakOpenResult:
    profile_id: str = "cloakbrowser"
    raw: dict | None = None


class CloakProxyGeoMismatchError(RuntimeError):
    """The proxy label requests one country but the measured exit is elsewhere."""


class CloakElement:
    def __init__(self, page, locator=None, handle=None):
        self.page = page
        self.locator = locator
        self.handle = handle

    def _handle(self):
        if self.handle is not None:
            return self.handle
        return self.locator.element_handle(timeout=5000)

    def _eval(self, expression: str, arg: Any = None) -> Any:
        if self.locator is not None:
            try:
                return self.locator.evaluate(expression, arg, timeout=3000)
            except TypeError:
                return self.locator.evaluate(expression, arg)
        return self.handle.evaluate(expression, arg)

    def _eval_handle(self, expression: str, arg: Any = None) -> Any:
        h = self._handle()
        return h.evaluate_handle(expression, arg)

    def is_displayed(self) -> bool:
        try:
            if self.locator is not None:
                return bool(self.locator.is_visible(timeout=800))
            return bool(self.handle.evaluate("el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length) && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'"))
        except Exception:
            return False

    def is_enabled(self) -> bool:
        try:
            if self.locator is not None:
                return bool(self.locator.is_enabled(timeout=800))
            return bool(self.handle.evaluate("el => !el.disabled && el.getAttribute('aria-disabled') !== 'true'"))
        except Exception:
            return False

    def click(self) -> None:
        if self.locator is not None:
            self.locator.click(timeout=10000)
        else:
            self.handle.click(timeout=10000)

    def clear(self) -> None:
        try:
            if self.locator is not None:
                self.locator.fill("", timeout=10000)
            else:
                self.handle.fill("", timeout=10000)
        except Exception:
            # 部分非 input 元素不支持 fill，回退键盘清空。
            self.click()
            self.page.keyboard.press("Meta+A")
            self.page.keyboard.press("Backspace")

    @property
    def tag_name(self) -> str:
        try:
            return str(self._eval("el => el.tagName.toLowerCase()") or "")
        except Exception:
            return ""

    @property
    def text(self) -> str:
        """Expose Selenium-compatible visible text for shared Roxy helpers."""
        try:
            if self.locator is not None:
                return str(self.locator.inner_text(timeout=1000) or "")
            return str(self.handle.inner_text() or "")
        except Exception:
            try:
                return str(self._eval("el => el.innerText || el.textContent || ''") or "")
            except Exception:
                return ""

    def send_keys(self, *values: str) -> None:
        # 兼容 Selenium: el.send_keys(Keys.COMMAND, 'a')。
        text = "".join(str(v or "") for v in values)
        lower = text.lower()
        if "\ue03d" in text or "\ue009" in text or "command" in lower or "control" in lower:
            # Selenium Keys.CONTROL/COMMAND 编码可能传入私有区字符；这里按全选处理。
            try:
                self.page.keyboard.press("Meta+A")
            except Exception:
                self.page.keyboard.press("Control+A")
            return
        special_keys = {
            "\ue003": "Backspace",
            "\ue004": "Tab",
            "\ue006": "Enter",
            "\ue007": "Enter",
            "\ue00c": "Escape",
            "\ue012": "ArrowLeft",
            "\ue013": "ArrowUp",
            "\ue014": "ArrowRight",
            "\ue015": "ArrowDown",
            "\ue017": "Delete",
        }
        if text in special_keys:
            self.page.keyboard.press(special_keys[text])
            return
        # Selenium send_keys appends at the current caret.  The shared Roxy
        # human-typing helper calls it once per character; using locator.fill
        # here replaced the previous character and clicking on every call
        # moved the caret.  clear()/the typing helper already focuses the input.
        self.page.keyboard.type(text, delay=35)

    def get_attribute(self, name: str) -> str | None:
        try:
            if self.locator is not None:
                return self.locator.get_attribute(name, timeout=1000)
            return self.handle.get_attribute(name)
        except Exception:
            return None


class _SwitchTo:
    def __init__(self, driver: "CloakSeleniumDriver"):
        self._driver = driver

    def window(self, handle: str) -> None:
        self._driver._switch_window(handle)


class CloakSeleniumDriver:
    """只实现本项目 Roxy Selenium 流程实际用到的 WebDriver 子集。"""

    def __init__(self, browser: Any, context: Any | None, page: Any, resources: list[Any] | None = None):
        self.browser = browser
        self.context = context
        self.page = page
        self._resources = list(resources or [])
        self._page_load_timeout_ms = int(getattr(_cfg, "CLOAK_SELENIUM_TIMEOUT", 90) or 90) * 1000
        self._cdp_session = None
        self._cdp_page = None
        self._performance_log: list[dict[str, str]] = []
        self._performance_log_lock = threading.Lock()
        self.switch_to = _SwitchTo(self)

    @property
    def current_url(self) -> str:
        return str(getattr(self.page, "url", "") or "")

    @property
    def window_handles(self) -> list[str]:
        pages = self._pages()
        return [str(i) for i in range(len(pages))]

    def _pages(self) -> list[Any]:
        try:
            if self.context is not None:
                return list(self.context.pages)
        except Exception:
            pass
        try:
            contexts = list(getattr(self.browser, "contexts", []) or [])
            pages = []
            for ctx in contexts:
                pages.extend(list(getattr(ctx, "pages", []) or []))
            return pages or [self.page]
        except Exception:
            return [self.page]

    def _switch_window(self, handle: str) -> None:
        pages = self._pages()
        idx = int(handle)
        self.page = pages[idx]
        try:
            self.page.bring_to_front()
        except Exception:
            pass

    def set_page_load_timeout(self, seconds: int) -> None:
        self._page_load_timeout_ms = int(seconds) * 1000
        try:
            self.page.set_default_navigation_timeout(self._page_load_timeout_ms)
            self.page.set_default_timeout(self._page_load_timeout_ms)
        except Exception:
            pass

    def get(self, url: str) -> None:
        self.page.goto(url, wait_until="domcontentloaded", timeout=self._page_load_timeout_ms)

    def back(self) -> None:
        self.page.go_back(wait_until="domcontentloaded", timeout=self._page_load_timeout_ms)

    def refresh(self) -> None:
        self.page.reload(wait_until="domcontentloaded", timeout=self._page_load_timeout_ms)

    def quit(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        except Exception:
            pass
        try:
            self.browser.close()
        except Exception:
            pass
        for resource in reversed(self._resources):
            try:
                _close_resource(resource)
            except Exception:
                pass
        self._resources.clear()

    def find_elements(self, by: Any, selector: str) -> list[CloakElement]:
        loc = self._locator(by, selector)
        try:
            count = min(int(loc.count()), 200)
        except Exception:
            count = 0
        return [CloakElement(self.page, loc.nth(i)) for i in range(count)]

    def find_element(self, by: Any, selector: str) -> CloakElement:
        els = self.find_elements(by, selector)
        if not els:
            raise RuntimeError(f"找不到页面元素: {selector}")
        return els[0]

    def _locator(self, by: Any, selector: str):
        by_s = str(by or "").lower()
        if "xpath" in by_s or str(selector).startswith("//"):
            return self.page.locator(f"xpath={selector}")
        return self.page.locator(selector)

    def execute_script(self, script: str, *args: Any) -> Any:
        return self._evaluate(script, args=args, async_mode=False)

    def execute_async_script(self, script: str, *args: Any) -> Any:
        return self._evaluate(script, args=args, async_mode=True)

    def execute_cdp_cmd(self, cmd: str, params: dict | None = None) -> Any:
        params = params or {}
        try:
            client = self._get_cdp_session()
            return client.send(cmd, params)
        except Exception as exc:
            logger.debug("[Cloak] CDP 命令失败 %s: %s", cmd, exc)
            return None

    def _get_cdp_session(self):
        if self._cdp_session is not None and self._cdp_page is self.page:
            return self._cdp_session
        context = self.context if self.context is not None else self.page.context
        client = context.new_cdp_session(self.page)
        for method in (
            "Network.requestWillBeSent",
            "Network.dataSent",
            "Network.loadingFinished",
            "Network.loadingFailed",
        ):
            client.on(method, lambda params, method=method: self._record_cdp_event(method, params))
        client.send("Network.enable", {})
        self._cdp_session = client
        self._cdp_page = self.page
        return client

    def _record_cdp_event(self, method: str, params: dict) -> None:
        entry = {
            "message": json.dumps(
                {"message": {"method": method, "params": params or {}}},
                separators=(",", ":"),
            )
        }
        with self._performance_log_lock:
            self._performance_log.append(entry)

    def get_log(self, log_type: str) -> list[dict[str, str]]:
        if str(log_type or "").lower() != "performance":
            return []
        try:
            self._get_cdp_session()
        except Exception:
            return []
        with self._performance_log_lock:
            entries = list(self._performance_log)
            self._performance_log.clear()
        return entries

    def _serialize_args(self, args: tuple[Any, ...]) -> tuple[CloakElement | None, list[Any]]:
        """拆分 Selenium 脚本参数。

        Playwright 的 JSHandle/ElementHandle 不能可靠地嵌在 dict/list payload 中跨
        page.evaluate 传递；Selenium 脚本最常见模式是 `arguments[0]` 为元素，
        因此这里把第一个 CloakElement 作为真实 DOM `el` 传入，其它参数保持
        JSON 可序列化。
        """
        first_el = args[0] if args and isinstance(args[0], CloakElement) else None
        rest = list(args[1:] if first_el else args)
        cleaned = []
        for item in rest:
            if isinstance(item, CloakElement):
                # 极少数脚本会传多个元素；用真实 handle 直接会在嵌套 payload 中失效，
                # 这里退化为 None，比把错误对象传进 JS 更安全。
                cleaned.append(None)
            else:
                cleaned.append(item)
        return first_el, cleaned

    @staticmethod
    def _unwrap_js_result(page, handle: Any) -> Any:
        try:
            element = handle.as_element()
        except Exception:
            element = None
        if element is not None:
            return CloakElement(page, handle=element)
        try:
            return handle.json_value()
        except Exception as exc:
            msg = str(exc)
            if "Execution context was destroyed" in msg or "navigation" in msg.lower():
                logger.info("[Cloak] JS 执行后页面发生跳转，忽略返回值读取失败：%s", msg[:160])
                return {"ok": True, "reason": "navigation_after_script"}
            raise
        finally:
            try:
                handle.dispose()
            except Exception:
                pass

    def _evaluate(self, script: str, args: tuple[Any, ...], async_mode: bool) -> Any:
        first_el, serial_args = self._serialize_args(args)
        if async_mode:
            wrapper = """async ({script, args}) => {
              return await new Promise((resolve) => {
                const fn = new Function(...args.map((_, i) => 'a' + i), '__cloak_done', script);
                const timer = setTimeout(() => resolve({__cloak_timeout:true}), 120000);
                const __cloak_done = (v) => { clearTimeout(timer); resolve(v); };
                try { fn(...args, __cloak_done); } catch (e) { clearTimeout(timer); resolve({ok:false, error:String(e)}); }
              });
            }"""
            element_wrapper = """async (el, payload) => {
              const args = [el, ...payload.args];
              return await new Promise((resolve) => {
                const fn = new Function(...args.map((_, i) => 'a' + i), '__cloak_done', payload.script);
                const timer = setTimeout(() => resolve({__cloak_timeout:true}), 120000);
                const __cloak_done = (v) => { clearTimeout(timer); resolve(v); };
                try { fn(...args, __cloak_done); } catch (e) { clearTimeout(timer); resolve({ok:false, error:String(e)}); }
              });
            }"""
            if first_el is not None:
                result = first_el._eval(element_wrapper, {"script": script, "args": serial_args})
            else:
                result = self.page.evaluate(wrapper, {"script": script, "args": serial_args})
            if isinstance(result, dict) and result.get("__cloak_timeout"):
                raise TimeoutError("execute_async_script timeout")
            return result

        # Selenium 脚本经常以 `return ...` 为主体；用 Function 保持语义。
        wrapper = """({script, args}) => {
          const fn = new Function(...args.map((_, i) => 'a' + i), script);
          return fn(...args);
        }"""
        element_wrapper = """(el, payload) => {
          const args = [el, ...payload.args];
          const fn = new Function(...args.map((_, i) => 'a' + i), payload.script);
          return fn(...args);
        }"""
        if first_el is not None:
            handle = first_el._eval_handle(element_wrapper, {"script": script, "args": serial_args})
        else:
            handle = self.page.evaluate_handle(wrapper, {"script": script, "args": serial_args})
        return self._unwrap_js_result(self.page, handle)


def _normalize_proxy(proxy: str | None) -> str | None:
    from config.proxy import normalize_proxy_url

    proxy = normalize_proxy_url(proxy)
    if not proxy:
        return None
    return proxy.replace("socks5h://", "socks5://")


def _detect_cloak_exit_geo(proxy_url: str | None = None) -> dict:
    """按当前/代理出口检测地理信息，供 Cloak 显式 locale/timezone 使用。"""
    try:
        import requests
        from config import browser as _browser_cfg
        from config.browser import normalize_geo_country
        endpoints = list(getattr(_browser_cfg, "IP_GEO_ENDPOINTS", []) or [])
        timeout = float(getattr(_browser_cfg, "IP_GEO_TIMEOUT", 6) or 6)
    except Exception:
        return {}
    proxies = None
    if proxy_url:
        proxies = {"http": proxy_url, "https": proxy_url}
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    for url in endpoints:
        try:
            resp = requests.get(url, headers=headers, proxies=proxies, timeout=timeout)
            if resp.status_code != 200:
                continue
            data = resp.json()
            timezone = data.get("timezone")
            if isinstance(timezone, dict):
                timezone = timezone.get("id") or timezone.get("name")
            geo = {
                "ip": data.get("ip") or data.get("query"),
                "country": normalize_geo_country(data),
                "region": data.get("region") or data.get("regionName"),
                "city": data.get("city"),
                "timezone": timezone or "",
                "org": data.get("org") or data.get("isp") or (data.get("connection") or {}).get("org"),
            }
            if geo.get("country") or geo.get("timezone"):
                logger.info(
                    "[Cloak] 出口IP地理信息：ip=%s country=%s city=%s timezone=%s",
                    geo.get("ip") or "?", geo.get("country") or "?", geo.get("city") or "?", geo.get("timezone") or "?",
                )
                return geo
        except Exception as exc:
            logger.debug("[Cloak] 出口 IP 地理检测失败 endpoint=%s: %s: %s", url, type(exc).__name__, exc)
    return {}


def _proxy_expected_country(proxy_url: str | None) -> str:
    raw = str(proxy_url or "").strip()
    if not raw:
        return ""
    try:
        username = unquote(urlsplit(raw).username or "")
    except Exception:
        username = raw
    match = re.search(r"(?:^|[-_])region[-_=]?([A-Za-z]{2})(?=[-_]|$)", username, re.IGNORECASE)
    return str(match.group(1) if match else "").upper()


def _build_cloak_locale_options(
    proxy_url: str | None = None,
    expected_proxy_url: str | None = None,
) -> dict:
    """生成 Cloak/Playwright 双层语言时区配置。"""
    explicit_locale = str(getattr(_cfg, "CLOAK_LOCALE", "") or "").strip()
    explicit_timezone = str(getattr(_cfg, "CLOAK_TIMEZONE", "") or "").strip()
    out = {}
    if explicit_locale:
        out["locale"] = explicit_locale
        # Accept-Language 用 config.browser 自动推断更完整；显式时给一个保守值。
        out["accept_language"] = f"{explicit_locale},{explicit_locale.split('-')[0]};q=0.9,en-US;q=0.8,en;q=0.7"
    if explicit_timezone:
        out["timezone"] = explicit_timezone
    if explicit_locale and explicit_timezone:
        return out
    if not bool(getattr(_cfg, "CLOAK_GEOIP", True)):
        return out
    try:
        from config.browser import COUNTRY_LOCALE_PROFILE_MAP, build_browser_environment
        geo = _detect_cloak_exit_geo(proxy_url)
        expected_country = _proxy_expected_country(expected_proxy_url or proxy_url)
        actual_country = str(geo.get("country") or "").strip().upper()
        if expected_country and actual_country and expected_country != actual_country:
            logger.warning(
                "[Cloak] 代理出口国家不匹配：expected=%s actual=%s ip=%s",
                expected_country,
                actual_country,
                geo.get("ip") or "?",
            )
            raise CloakProxyGeoMismatchError(
                f"Cloak 代理出口国家不匹配: expected={expected_country} actual={actual_country}"
            )
        profile = build_browser_environment(geo)
        if actual_country and actual_country not in COUNTRY_LOCALE_PROFILE_MAP:
            # The shared protocol profile intentionally defaults to Japanese,
            # which is unsafe for an unmapped browser exit such as BD/IN/BR.
            profile["navigator_language"] = "en-US"
            profile["accept_language"] = "en-US,en;q=0.9"
        out.setdefault("locale", str(profile.get("navigator_language") or ""))
        out.setdefault("timezone", str(profile.get("timezone_iana") or ""))
        out.setdefault("accept_language", str(profile.get("accept_language") or ""))
        out["geo"] = geo
    except CloakProxyGeoMismatchError:
        raise
    except Exception as exc:
        logger.debug("[Cloak] 构建自动语言/时区失败：%s: %s", type(exc).__name__, exc)
    return {k: v for k, v in out.items() if v}


def build_cloak_driver(proxy: str | None = None) -> tuple[CloakSeleniumDriver, CloakOpenResult]:
    """启动 CloakBrowser 并返回 Selenium 风格 driver。

    proxy=None  时按 config.proxy.PROXY_POOL 随机抽取；
    proxy=""    时显式禁用代理；
    proxy="..." 时使用指定代理。
    """
    if proxy is None and bool(getattr(_cfg, "CLOAK_USE_PROXY", True)):
        try:
            from config.proxy import pick_proxy
            proxy = pick_proxy()
        except Exception:
            proxy = None
    try:
        import cloakbrowser.browser as cloak_browser
    except ImportError as exc:
        raise RuntimeError("未安装 cloakbrowser，请执行：pip install cloakbrowser") from exc

    launch_args = list(getattr(_cfg, "CLOAK_EXTRA_ARGS", []) or [])
    seed = str(getattr(_cfg, "CLOAK_FINGERPRINT_SEED", "") or "").strip()
    if seed:
        launch_args.append(f"--fingerprint={seed}")

    from config.proxy import mask_proxy_url

    upstream_proxy_url = _normalize_proxy(proxy) if bool(getattr(_cfg, "CLOAK_USE_PROXY", True)) else None
    proxy_url = upstream_proxy_url
    resources = []
    if upstream_proxy_url and bool(getattr(_cfg, "CLOAK_PROXY_CHAIN_ENABLED", False)):
        from core.proxy_chain import LocalProxyChain

        clash_url = str(getattr(_cfg, "CLOAK_PROXY_CHAIN_CLASH_URL", "") or "").strip()
        chain = LocalProxyChain(upstream_proxy_url, clash_url)
        proxy_url = chain.start()
        resources.append(chain)
        logger.info("[Cloak] 已启用链式代理：local=%s clash=%s upstream=%s", mask_proxy_url(proxy_url), mask_proxy_url(clash_url), mask_proxy_url(upstream_proxy_url))
    locale_opts = _build_cloak_locale_options(proxy_url, upstream_proxy_url)
    # geoip=True 交给 CloakBrowser 根据当前出口 IP 自动匹配 timezone/locale/WebRTC。
    # 之前只有显式 proxy_url 时才开启；如果用户走系统代理/VPN/透明代理，代码层面
    # 看不到 proxy_url，会误关 geoip，导致语言/时区不跟随出口。这里改为完全尊重配置。
    opts = {
        "headless": bool(getattr(_cfg, "CLOAK_HEADLESS", False)),
        "humanize": bool(getattr(_cfg, "CLOAK_HUMANIZE", True)),
        "geoip": bool(getattr(_cfg, "CLOAK_GEOIP", True)),
    }
    if locale_opts.get("locale"):
        opts["locale"] = locale_opts["locale"]
    if locale_opts.get("timezone"):
        opts["timezone"] = locale_opts["timezone"]
    if proxy_url:
        opts["proxy"] = proxy_url
    if launch_args:
        opts["args"] = launch_args
    license_key = str(getattr(_cfg, "CLOAK_LICENSE_KEY", "") or "").strip()
    if license_key:
        opts["license_key"] = license_key

    configured_user_data_dir = str(getattr(_cfg, "CLOAK_USER_DATA_DIR", "") or "").strip()
    user_data_dir = configured_user_data_dir
    temporary_profile = None
    if not user_data_dir:
        # A normal browser.new_context() is an incognito context.  CloakBrowser's
        # persistent API avoids that detectable signal while this temporary
        # directory still guarantees one clean, unlinkable profile per launch.
        temporary_profile = tempfile.TemporaryDirectory(prefix="cloakbrowser-profile-")
        user_data_dir = temporary_profile.name
        resources.append(temporary_profile)
    logger.info(
        "[Cloak] 启动 CloakBrowser：headless=%s humanize=%s geoip=%s proxy=%s locale=%s timezone=%s accept_language=%s persistent=%s temporary_profile=%s",
        opts.get("headless"), opts.get("humanize"), opts.get("geoip"),
        mask_proxy_url(proxy_url), opts.get("locale") or "自动/默认", opts.get("timezone") or "自动/默认",
        locale_opts.get("accept_language") or "自动/默认", True, bool(temporary_profile),
    )

    try:
        # The browser package downloads its binary lazily inside launch().
        # Serialize startup so a fresh cache triggers one download/extraction.
        with _CLOAK_LAUNCH_LOCK:
            context = cloak_browser.launch_persistent_context(user_data_dir, **opts)
            pages = list(getattr(context, "pages", []) or [])
            page = pages[0] if pages else context.new_page()
            browser = getattr(context, "browser", None) or context
            # locale/timezone are passed as Cloak binary flags, not Playwright
            # CDP emulation, by launch_persistent_context().
    except Exception:
        for resource in reversed(resources):
            try:
                _close_resource(resource)
            except Exception:
                pass
        raise

    driver = CloakSeleniumDriver(browser=browser, context=context, page=page, resources=resources)
    driver.set_page_load_timeout(int(getattr(_cfg, "CLOAK_SELENIUM_TIMEOUT", 90) or 90))
    profile_id = Path(user_data_dir).name or "cloakbrowser"
    return driver, CloakOpenResult(
        profile_id=profile_id,
        raw={
            "driver": "cloakbrowser",
            "proxy": upstream_proxy_url,
            "local_chain_proxy": proxy_url if any(resource is not temporary_profile for resource in resources) else None,
            "locale": locale_opts,
            "persistent_profile": True,
            "temporary_profile": bool(temporary_profile),
            "options": {k: v for k, v in opts.items() if k != "license_key"},
        },
    )
