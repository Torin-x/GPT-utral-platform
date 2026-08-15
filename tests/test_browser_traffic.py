from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = ROOT / "vendor" / "turb_gpt_free_register"


def _load_browser_traffic():
    path = VENDOR_ROOT / "core" / "browser_traffic.py"
    spec = importlib.util.spec_from_file_location("vendor_browser_traffic", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_roxy_low_traffic_blocks_heavy_assets_but_not_security_hosts():
    module = _load_browser_traffic()
    patterns = module.roxy_low_traffic_url_patterns()

    assert "*://*.browser-intake-datadoghq.com/*" in patterns
    assert "*://*.statsigapi.net/*" in patterns
    assert "*://*.oaistatic.com/*.woff2*" in patterns
    assert "*://auth.openai.com/*.png*" in patterns
    assert not any("cloudflare" in item for item in patterns)
    assert not any("arkoselabs" in item for item in patterns)
    assert not any("hcaptcha" in item for item in patterns)
    assert not any("recaptcha" in item for item in patterns)
    assert not any("sentinel.openai.com" in item for item in patterns)


def test_install_selenium_low_traffic_uses_cdp_block_list():
    module = _load_browser_traffic()

    class Driver:
        def __init__(self):
            self.calls = []

        def execute_cdp_cmd(self, method, params):
            self.calls.append((method, params))

    driver = Driver()
    stats = module.install_selenium_low_traffic(driver, enabled=True)

    assert stats["enabled"] is True
    assert driver.calls[0] == ("Network.enable", {})
    assert driver.calls[1] == ("Network.setCacheDisabled", {"cacheDisabled": False})
    assert driver.calls[2] == ("Network.setBypassServiceWorker", {"bypass": False})
    assert driver.calls[3][0] == "Network.setBlockedURLs"
    assert len(driver.calls[3][1]["urls"]) == stats["patterns"]


def test_install_selenium_session_only_preserves_initial_blocks_and_allows_security():
    module = _load_browser_traffic()

    class Driver:
        def __init__(self):
            self.calls = []

        def execute_cdp_cmd(self, method, params):
            self.calls.append((method, params))

    driver = Driver()
    stats = module.install_selenium_session_only(driver)
    patterns = driver.calls[-1][1]["urls"]

    assert stats["enabled"] is True
    assert "*://chatgpt.com/_next/static/*" in patterns
    assert "*://*.browser-intake-datadoghq.com/*" in patterns
    assert "*://*.oaistatic.com/*.woff2*" in patterns
    assert not any("api/auth/session" in item for item in patterns)
    assert not any("sentinel" in item for item in patterns)


def test_install_selenium_low_traffic_degrades_when_cdp_is_unavailable():
    module = _load_browser_traffic()

    class Driver:
        def execute_cdp_cmd(self, _method, _params):
            raise RuntimeError("unsupported")

    stats = module.install_selenium_low_traffic(Driver(), enabled=True)

    assert stats["enabled"] is False
    assert "unsupported" in stats["error"]


def test_selenium_static_cache_fulfills_versioned_asset_from_shared_store(monkeypatch):
    module = _load_browser_traffic()

    class ResourceType:
        SCRIPT = SimpleNamespace(value="Script")
        STYLESHEET = SimpleNamespace(value="Stylesheet")

    class Fetch:
        RequestPaused = SimpleNamespace(event_class="Fetch.requestPaused")
        RequestStage = SimpleNamespace(REQUEST="Request")
        HeaderEntry = lambda self, name, value: SimpleNamespace(name=name, value=value)
        RequestPattern = lambda self, **kwargs: kwargs
        enable = lambda self, **kwargs: ("enable", kwargs)
        continue_request = lambda self, request_id, **kwargs: ("continue_request", request_id, kwargs)
        continue_response = lambda self, request_id: ("continue_response", request_id)
        fulfill_request = lambda self, request_id, **kwargs: ("fulfill", request_id, kwargs)
        get_response_body = lambda self, request_id: ("get_body", request_id)

    class Connection:
        def __init__(self):
            self.commands = []
            self.callback = None

        def add_callback(self, _event, callback):
            self.callback = callback

        def execute(self, command):
            self.commands.append(command)
            return None

    connection = Connection()
    devtools = SimpleNamespace(fetch=Fetch(), network=SimpleNamespace(ResourceType=ResourceType))
    driver = SimpleNamespace(start_devtools=lambda: (devtools, connection))
    monkeypatch.setattr(module, "_read_cache", lambda _url, _age: (200, {"content-type": "text/javascript"}, b"cached-js"))

    stats = module.install_selenium_static_cache(driver, enabled=True)
    connection.callback(SimpleNamespace(
        request_id="request-1",
        request=SimpleNamespace(url="https://chatgpt.com/cdn/assets/hash-file.js", method="GET"),
        resource_type=ResourceType.SCRIPT,
        response_status_code=None,
    ))

    fulfill = next(command for command in connection.commands if command[0] == "fulfill")
    assert stats["enabled"] is True
    assert stats["cache_hits"] == 1
    assert fulfill[2]["body"] == "Y2FjaGVkLWpz"


def test_selenium_static_cache_continues_miss_and_saves_successful_response(monkeypatch):
    module = _load_browser_traffic()

    class ResourceType:
        SCRIPT = SimpleNamespace(value="Script")
        STYLESHEET = SimpleNamespace(value="Stylesheet")

    class Fetch:
        RequestPaused = SimpleNamespace(event_class="Fetch.requestPaused")
        RequestStage = SimpleNamespace(REQUEST="Request")
        HeaderEntry = lambda self, name, value: SimpleNamespace(name=name, value=value)
        RequestPattern = lambda self, **kwargs: kwargs
        enable = lambda self, **kwargs: ("enable", kwargs)
        continue_request = lambda self, request_id, **kwargs: ("continue_request", request_id, kwargs)
        continue_response = lambda self, request_id: ("continue_response", request_id)
        fulfill_request = lambda self, request_id, **kwargs: ("fulfill", request_id, kwargs)
        get_response_body = lambda self, request_id: ("get_body", request_id)

    class Connection:
        def __init__(self):
            self.commands = []
            self.callback = None

        def add_callback(self, _event, callback):
            self.callback = callback

        def execute(self, command):
            self.commands.append(command)
            if command[0] == "get_body":
                return ("bmV0d29yay1qcw==", True)
            return None

    writes = []
    connection = Connection()
    devtools = SimpleNamespace(fetch=Fetch(), network=SimpleNamespace(ResourceType=ResourceType))
    driver = SimpleNamespace(start_devtools=lambda: (devtools, connection))
    monkeypatch.setattr(module, "_read_cache", lambda _url, _age: None)
    monkeypatch.setattr(module, "_write_cache", lambda *args: writes.append(args))
    stats = module.install_selenium_static_cache(driver, enabled=True)
    request = SimpleNamespace(url="https://auth-cdn.oaistatic.com/assets/hash.css", method="GET")

    connection.callback(SimpleNamespace(
        request_id="request-2",
        request=request,
        resource_type=ResourceType.STYLESHEET,
        response_status_code=None,
    ))
    connection.callback(SimpleNamespace(
        request_id="request-2",
        request=request,
        resource_type=ResourceType.STYLESHEET,
        response_status_code=200,
        response_headers=[SimpleNamespace(name="content-type", value="text/css")],
    ))

    assert stats["cache_misses"] == 1
    assert ("continue_request", "request-2", {"intercept_response": True}) in connection.commands
    assert writes[0][3] == b"network-js"


def test_selenium_traffic_meter_counts_encoded_bytes_and_hosts():
    module = _load_browser_traffic()

    class Driver:
        def __init__(self):
            self.entries = [
                {
                    "message": '{"message":{"method":"Network.requestWillBeSent","params":{"requestId":"1","request":{"url":"https://auth.openai.com/start","postData":"abc"}}}}'
                },
                {
                    "message": '{"message":{"method":"Network.dataSent","params":{"requestId":"1","encodedDataLength":17}}}'
                },
                {
                    "message": '{"message":{"method":"Network.loadingFinished","params":{"requestId":"1","encodedDataLength":1024}}}'
                },
            ]

        def get_log(self, _log_type):
            entries, self.entries = self.entries, []
            return entries

    driver = Driver()
    meter = module.install_selenium_traffic_meter(driver)
    summary = module.finalize_selenium_traffic_meter(driver, meter)

    assert summary["downloaded"] == 1024
    assert summary["uploaded"] == 17
    assert summary["uploaded_reliable"] is False
    assert summary["total"] == 1024
    assert summary["total_scope"] == "compressed_response_bytes"
    assert summary["requests"] == 1
    assert summary["by_host"]["auth.openai.com"]["downloaded"] == 1024
    assert summary["by_path"]["auth.openai.com/start"]["downloaded"] == 1024


def test_selenium_traffic_meter_excludes_static_cache_fulfill_bytes():
    module = _load_browser_traffic()

    class Driver:
        def __init__(self):
            self._roxy_static_cache_fulfilled_urls = {"https://chatgpt.com/app.js": 1}
            self.entries = [
                {"message": '{"message":{"method":"Network.requestWillBeSent","params":{"requestId":"cached","request":{"url":"https://chatgpt.com/app.js"}}}}'},
                {"message": '{"message":{"method":"Network.loadingFinished","params":{"requestId":"cached","encodedDataLength":4096}}}'},
                {"message": '{"message":{"method":"Network.requestWillBeSent","params":{"requestId":"network","request":{"url":"https://auth.openai.com/start"}}}}'},
                {"message": '{"message":{"method":"Network.loadingFinished","params":{"requestId":"network","encodedDataLength":1024}}}'},
            ]

        def get_log(self, _log_type):
            entries, self.entries = self.entries, []
            return entries

    driver = Driver()
    summary = module.finalize_selenium_traffic_meter(driver, module.install_selenium_traffic_meter(driver))
    assert summary["downloaded"] == 1024
    assert summary["logical_downloaded"] == 5120
    assert summary["cached_downloaded"] == 4096
    assert summary["network_requests"] == 1


def test_selenium_traffic_meter_shares_cache_counter_when_installed_first():
    module = _load_browser_traffic()

    class Driver:
        def __init__(self):
            self.entries = []

        def get_log(self, _log_type):
            entries, self.entries = self.entries, []
            return entries

    driver = Driver()
    meter = module.install_selenium_traffic_meter(driver)

    assert meter["cache_urls"] is driver._roxy_static_cache_fulfilled_urls
    driver._roxy_static_cache_fulfilled_urls["https://chatgpt.com/app.js"] = 1
    driver.entries = [
        {"message": '{"message":{"method":"Network.requestWillBeSent","params":{"requestId":"cached","request":{"url":"https://chatgpt.com/app.js"}}}}'},
        {"message": '{"message":{"method":"Network.loadingFinished","params":{"requestId":"cached","encodedDataLength":4096}}}'},
    ]

    summary = module.finalize_selenium_traffic_meter(driver, meter)

    assert summary["downloaded"] == 0
    assert summary["logical_downloaded"] == 4096
    assert summary["cached_downloaded"] == 4096
    assert summary["network_requests"] == 0


def test_roxy_traffic_budget_reports_remaining_and_overage():
    module = _load_browser_traffic()

    within = module.traffic_budget_status({"total": 2 * 1024 * 1024})
    over = module.traffic_budget_status({"total": 4 * 1024 * 1024})

    assert within == {
        "total": 2 * 1024 * 1024,
        "budget": 3 * 1024 * 1024,
        "within_budget": True,
        "over_by": 0,
        "remaining": 1024 * 1024,
    }
    assert over["within_budget"] is False
    assert over["over_by"] == 1024 * 1024


def test_post_auth_roxy_filter_blocks_cdn_application_shell():
    module = _load_browser_traffic()

    patterns = module._ROXY_SESSION_ONLY_URL_PATTERNS

    assert "*://chatgpt.com/cdn/assets/*" in patterns
    assert "*://www.chatgpt.com/cdn/assets/*" in patterns


def test_roxy_low_traffic_blocks_product_analytics_but_not_security_hosts():
    module = _load_browser_traffic()

    patterns = module.roxy_low_traffic_url_patterns()

    assert "*://auth.openai.com/awe/api/v2/rum*" in patterns
    assert "*://www.googletagmanager.com/*" in patterns
    assert not any("sentinel.openai.com" in pattern for pattern in patterns)
    assert not any("challenges.cloudflare.com" in pattern for pattern in patterns)


def test_playwright_low_traffic_blocks_auth_rum_but_not_sentinel():
    module = _load_browser_traffic()

    assert module.low_traffic_block_reason(
        "https://auth.openai.com/awe/api/v2/rum?batch=1",
        "fetch",
    ) == "telemetry"
    assert module.low_traffic_block_reason(
        "https://sentinel.openai.com/backend-api/sentinel/req",
        "fetch",
    ) == ""
