from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


VENDOR_ROOT = Path(__file__).resolve().parents[1] / "vendor" / "turb_gpt_free_register"


def _load_vendor_module(name: str):
    original_path = list(sys.path)
    displaced = {
        key: value
        for key, value in list(sys.modules.items())
        if key == "core"
        or key.startswith("core.")
        or key == "config"
        or key.startswith("config.")
    }
    try:
        for key in displaced:
            sys.modules.pop(key, None)
        sys.path.insert(0, str(VENDOR_ROOT))
        return importlib.import_module(name)
    finally:
        for key in list(sys.modules):
            if (
                key == "core"
                or key.startswith("core.")
                or key == "config"
                or key.startswith("config.")
            ):
                sys.modules.pop(key, None)
        sys.modules.update(displaced)
        sys.path[:] = original_path


def test_cloak_driver_exposes_cdp_network_events_as_performance_logs():
    module = _load_vendor_module("core.cloakbrowser_driver")

    class Session:
        def __init__(self):
            self.callbacks = {}
            self.commands = []

        def on(self, method, callback):
            self.callbacks[method] = callback

        def send(self, method, params):
            self.commands.append((method, params))
            return {}

    session = Session()
    page = SimpleNamespace(context=None)
    context = SimpleNamespace(new_cdp_session=lambda _page: session)
    driver = module.CloakSeleniumDriver(object(), context, page)

    driver.execute_cdp_cmd("Network.setBlockedURLs", {"urls": ["*.png"]})
    session.callbacks["Network.requestWillBeSent"](
        {"requestId": "r1", "request": {"url": "https://auth.openai.com/start"}}
    )
    session.callbacks["Network.loadingFinished"](
        {"requestId": "r1", "encodedDataLength": 1234}
    )

    entries = driver.get_log("performance")
    assert session.commands[0] == ("Network.enable", {})
    assert session.commands[-1][0] == "Network.setBlockedURLs"
    assert len(entries) == 2
    assert "Network.requestWillBeSent" in entries[0]["message"]
    assert driver.get_log("performance") == []


def test_cloak_send_keys_appends_each_human_typed_character():
    module = _load_vendor_module("core.cloakbrowser_driver")

    class Keyboard:
        def __init__(self):
            self.typed = []

        def type(self, text, delay=0):
            self.typed.append((text, delay))

        def press(self, key):
            self.typed.append((f"<{key}>", 0))

    keyboard = Keyboard()
    page = SimpleNamespace(keyboard=keyboard)
    clicks = []
    locator = SimpleNamespace(
        click=lambda timeout=0: clicks.append(timeout),
        is_visible=lambda timeout=0: True,
    )
    element = module.CloakElement(page, locator=locator)

    for character in "Pass1!":
        element.send_keys(character)

    assert "".join(item[0] for item in keyboard.typed) == "Pass1!"
    assert all(item[1] == 35 for item in keyboard.typed)
    assert clicks == []


def test_codex_cloak_uses_playwright_filter_and_shared_static_cache(monkeypatch):
    module = _load_vendor_module("core.roxy_codex_oauth")
    calls = []
    meter = {"requests": 0}

    monkeypatch.setattr(module, "install_selenium_traffic_meter", lambda _driver: meter)
    monkeypatch.setattr(
        module,
        "install_playwright_low_traffic",
        lambda context, **kwargs: calls.append((context, kwargs))
        or {"enabled": True, "cache_hits": 0},
    )
    monkeypatch.setattr(
        module,
        "install_selenium_low_traffic",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Cloak must use its Playwright context")
        ),
    )
    context = SimpleNamespace(route=lambda *_args: None)
    driver = SimpleNamespace(context=context)

    state = module._install_codex_traffic_controls(driver)

    assert state["meter"] is meter
    assert state["filter"] is state["cache"]
    assert calls == [
        (
            context,
            {
                "enabled": True,
                "static_cache": True,
                "cache_url_counter": driver._roxy_static_cache_fulfilled_urls,
                "cache_max_age": 30 * 24 * 60 * 60,
            },
        )
    ]


def test_codex_roxy_reuses_registration_filters_but_starts_phase_meter(monkeypatch):
    module = _load_vendor_module("core.roxy_codex_oauth")
    meter = {"requests": 0}
    monkeypatch.setattr(module, "install_selenium_traffic_meter", lambda _driver: meter)
    monkeypatch.setattr(
        module,
        "install_selenium_low_traffic",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("registration filters should not be installed twice")
        ),
    )

    state = module._install_codex_traffic_controls(
        SimpleNamespace(),
        reuse_existing_filters=True,
    )

    assert state["meter"] is meter
    assert state["filter"] == {"enabled": True, "reused": True}
    assert state["cache"] == {"enabled": True, "reused": True}


def test_phone_checkpoint_stops_before_sms_client_or_number_acquisition(monkeypatch):
    module = _load_vendor_module("core.roxy_codex_oauth")
    monkeypatch.setattr(module._codex_cfg, "CODEX_STOP_BEFORE_PHONE", True)
    monkeypatch.setattr(
        module,
        "_wait_for_oauth_page_state",
        lambda _driver, timeout: (
            "phone_input",
            {
                "url": "https://auth.openai.com/add-phone",
                "title": "Verify your phone",
                "inputs": [{"type": "tel", "name": "phone_number"}],
                "actions": ["Continue"],
                "bodyText": "Verify your phone",
            },
        ),
    )
    monkeypatch.setattr(
        module.sms_provider,
        "_http",
        lambda: (_ for _ in ()).throw(AssertionError("SMS client must not be created")),
    )
    monkeypatch.setattr(
        module.sms_provider,
        "acquire_number",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a phone number must not be acquired")
        ),
    )

    with pytest.raises(RuntimeError, match="CODEX_PHONE_CHECKPOINT_REACHED"):
        module._do_phone_verification_if_present(object())
