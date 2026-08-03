from __future__ import annotations

import contextlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_cloak_driver_aliases_and_operation_are_registered():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    assert bridge_runner._normalized_registration_driver({"registration_driver": "cloak"}) == "cloak"
    assert bridge_runner._normalized_registration_driver({"registration_driver": "cloakbrowser"}) == "cloak"
    assert bridge_runner.OPERATIONS["register.cloak"] is bridge_runner.run_register


def test_cloak_random_fingerprint_clears_legacy_fixed_seed():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    cloak_config = SimpleNamespace(
        CLOAK_FINGERPRINT_SEED="legacy-fixed-seed",
        CLOAK_USER_DATA_DIR="legacy-profile",
        CLOAK_EXTRA_ARGS=["--disable-gpu", "--fingerprint=legacy-fixed-seed"],
        CLOAK_LOCALE="legacy-locale",
        CLOAK_TIMEZONE="Legacy/Timezone",
    )
    bridge_runner._configure_cloak_registration(
        {
            "cloak_random_fingerprint": True,
            "cloak_headless": False,
            "cloak_humanize": True,
            "cloak_geoip": True,
            "cloak_use_proxy": True,
            "cloak_keep_browser_open": False,
            "cloak_selenium_timeout": 135,
        },
        cloak_config,
    )

    assert cloak_config.CLOAK_FINGERPRINT_SEED == ""
    assert cloak_config.CLOAK_USER_DATA_DIR == ""
    assert cloak_config.CLOAK_EXTRA_ARGS == ["--disable-gpu"]
    assert cloak_config.CLOAK_LOCALE == ""
    assert cloak_config.CLOAK_TIMEZONE == ""
    assert cloak_config.CLOAK_HEADLESS is False
    assert cloak_config.CLOAK_HUMANIZE is True
    assert cloak_config.CLOAK_GEOIP is True
    assert cloak_config.CLOAK_USE_PROXY is True
    assert cloak_config.CLOAK_KEEP_BROWSER_OPEN is False
    assert cloak_config.CLOAK_SELENIUM_TIMEOUT == 135


def test_cloak_driver_uses_unique_temporary_persistent_profile(monkeypatch):
    vendor_root = ROOT / "vendor" / "turb_gpt_free_register"
    original_path = list(sys.path)
    sys.path.insert(0, str(vendor_root))
    try:
        from config import cloakbrowser as cloak_config
        spec = importlib.util.spec_from_file_location(
            "_test_cloakbrowser_driver",
            vendor_root / "core" / "cloakbrowser_driver.py",
        )
        assert spec and spec.loader
        cloakbrowser_driver = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, cloakbrowser_driver)
        spec.loader.exec_module(cloakbrowser_driver)
    finally:
        sys.path[:] = original_path

    page = SimpleNamespace(
        set_default_navigation_timeout=lambda _value: None,
        set_default_timeout=lambda _value: None,
    )

    class Browser:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    browser = Browser()

    class Context:
        def __init__(self):
            self.pages = [page]
            self.browser = browser
            self.closed = False

        def new_page(self):
            raise AssertionError("existing persistent page should be reused")

        def close(self):
            self.closed = True

    context = Context()
    launch_calls: list[tuple[str, dict]] = []

    browser_module = ModuleType("cloakbrowser.browser")

    def launch_persistent_context(user_data_dir, **options):
        launch_calls.append((str(user_data_dir), dict(options)))
        return context

    browser_module.launch_persistent_context = launch_persistent_context
    cloak_package = ModuleType("cloakbrowser")
    cloak_package.__path__ = []
    cloak_package.browser = browser_module
    monkeypatch.setitem(sys.modules, "cloakbrowser", cloak_package)
    monkeypatch.setitem(sys.modules, "cloakbrowser.browser", browser_module)

    monkeypatch.setattr(cloak_config, "CLOAK_HEADLESS", True)
    monkeypatch.setattr(cloak_config, "CLOAK_HUMANIZE", False)
    monkeypatch.setattr(cloak_config, "CLOAK_GEOIP", False)
    monkeypatch.setattr(cloak_config, "CLOAK_USE_PROXY", False)
    monkeypatch.setattr(cloak_config, "CLOAK_USER_DATA_DIR", "")
    monkeypatch.setattr(cloak_config, "CLOAK_FINGERPRINT_SEED", "")
    monkeypatch.setattr(cloak_config, "CLOAK_EXTRA_ARGS", [])
    monkeypatch.setattr(cloakbrowser_driver, "_build_cloak_locale_options", lambda *_args: {})

    driver, opened = cloakbrowser_driver.build_cloak_driver(proxy="")
    profile_dir = Path(launch_calls[0][0])

    assert profile_dir.is_dir()
    assert opened.profile_id == profile_dir.name
    assert opened.raw["persistent_profile"] is True
    assert opened.raw["temporary_profile"] is True
    assert driver.page is page

    driver.quit()
    assert context.closed is True
    assert browser.closed is True
    assert not profile_dir.exists()


def test_cloak_rejects_proxy_country_mismatch(monkeypatch):
    vendor_root = ROOT / "vendor" / "turb_gpt_free_register"
    original_path = list(sys.path)
    sys.path.insert(0, str(vendor_root))
    try:
        from config import cloakbrowser as cloak_config
        spec = importlib.util.spec_from_file_location(
            "_test_cloakbrowser_geo_driver",
            vendor_root / "core" / "cloakbrowser_driver.py",
        )
        assert spec and spec.loader
        cloakbrowser_driver = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, cloakbrowser_driver)
        spec.loader.exec_module(cloakbrowser_driver)
    finally:
        sys.path[:] = original_path

    monkeypatch.setattr(cloak_config, "CLOAK_GEOIP", True)
    monkeypatch.setattr(
        cloakbrowser_driver,
        "_detect_cloak_exit_geo",
        lambda _proxy: {
            "ip": "192.0.2.8",
            "country": "BD",
            "timezone": "Asia/Dhaka",
        },
    )
    upstream = "http://user-zone-custom-region-JP-session-1:pass@proxy.test:10000"

    assert cloakbrowser_driver._proxy_expected_country(upstream) == "JP"
    with pytest.raises(
        cloakbrowser_driver.CloakProxyGeoMismatchError,
        match="expected=JP actual=BD",
    ):
        cloakbrowser_driver._build_cloak_locale_options(
            "http://127.0.0.1:50000",
            upstream,
        )


def test_run_register_routes_to_cloak_without_changing_existing_drivers(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    calls: list[dict] = []
    headless_registration = ModuleType("core.headless_registration")
    headless_registration._browser_session = lambda *_args, **_kwargs: ({}, None)
    headless_registration._cfg = SimpleNamespace()

    cloak_registration = ModuleType("core.cloakbrowser_registration")

    def run_cloak_registration(**kwargs):
        calls.append(dict(kwargs))
        return {
            "success": True,
            "email": kwargs["email"],
            "access_token": "CLOAK_TOKEN",
            "extra": {"registration_driver": "cloak"},
        }

    cloak_registration.run_cloak_registration = run_cloak_registration

    profile_utils = ModuleType("core.profile_utils")
    profile_utils.generate_random_display_name = lambda: "Generated Name"
    profile_utils.generate_random_birthday = lambda min_age, max_age: "1990-01-01"

    core_package = ModuleType("core")
    core_package.__path__ = []
    core_package.headless_registration = headless_registration
    core_package.cloakbrowser_registration = cloak_registration
    core_package.profile_utils = profile_utils

    email_config = ModuleType("config.email")
    email_config.OTP_MAX_WAIT = 90
    proxy_config = ModuleType("config.proxy")
    proxy_config.pick_proxy = lambda: ""
    cloak_config = ModuleType("config.cloakbrowser")
    cloak_config.CLOAK_FINGERPRINT_SEED = "legacy-seed"

    config_package = ModuleType("config")
    config_package.__path__ = []
    config_package.email = email_config
    config_package.proxy = proxy_config
    config_package.cloakbrowser = cloak_config

    for key, value in {
        "core": core_package,
        "core.profile_utils": profile_utils,
        "core.headless_registration": headless_registration,
        "core.cloakbrowser_registration": cloak_registration,
        "config": config_package,
        "config.email": email_config,
        "config.proxy": proxy_config,
        "config.cloakbrowser": cloak_config,
    }.items():
        monkeypatch.setitem(sys.modules, key, value)

    class Reporter:
        current_stage = "registration_preparing"

        def __init__(self, **_kwargs):
            pass

        def start(self, **_kwargs):
            pass

        def transition(self, stage, _message, **_data):
            self.current_stage = stage

        def close(self):
            pass

    monkeypatch.setattr(bridge_runner, "configure_legacy_runtime", lambda _config: ROOT)
    monkeypatch.setattr(bridge_runner, "_install_icloud_mailbox_adapter", lambda: None)
    monkeypatch.setattr(bridge_runner, "_RegistrationProgress", Reporter)
    monkeypatch.setattr(bridge_runner, "_forward_legacy_logging", lambda *_args, **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)

    result = bridge_runner.run_register(
        {
            "input": {
                "email": "cloak@example.com",
                "name": "Cloak User",
                "birthday": "1991-02-03",
                "proxy": "http://proxy.example:8080",
            },
            "config": {
                "registration_driver": "cloak",
                "cloak_random_fingerprint": True,
                "cloak_headless": False,
                "max_retries": 0,
            },
        }
    )

    assert calls == [
        {
            "email": "cloak@example.com",
            "name": "Cloak User",
            "birthday": "1991-02-03",
            "proxy": "http://proxy.example:8080",
        }
    ]
    assert result["ok"] is True
    assert result["registration"]["access_token"] == "CLOAK_TOKEN"
    assert cloak_config.CLOAK_FINGERPRINT_SEED == ""
