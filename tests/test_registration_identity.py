from __future__ import annotations

import contextlib
import importlib.util
import re
import sys
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
VENDOR_ROOT = ROOT / "vendor" / "turb_gpt_free_register"


def _load_profile_utils():
    path = VENDOR_ROOT / "core" / "profile_utils.py"
    spec = importlib.util.spec_from_file_location("registration_profile_utils_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _age_on_today(birthday: date) -> int:
    today = date.today()
    return today.year - birthday.year - ((today.month, today.day) < (birthday.month, birthday.day))


def test_generated_registration_identity_is_natural_and_in_age_range():
    profile_utils = _load_profile_utils()

    for _ in range(50):
        name = profile_utils.generate_random_display_name()
        first, last = name.split(" ", 1)
        assert re.fullmatch(r"[A-Za-z]+", first)
        assert re.fullmatch(r"[A-Za-z]+", last)
        assert first in profile_utils._COMMON_FIRST_NAMES
        assert last in profile_utils._COMMON_LAST_NAMES

        birthday = date.fromisoformat(
            profile_utils.generate_random_birthday(min_age=21, max_age=55)
        )
        assert 21 <= _age_on_today(birthday) <= 55


def test_roxy_and_headless_fill_missing_identity_independently(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    generated_names = iter(["Olivia Parker", "Nathan Brooks"])
    generated_birthdays = iter(["1992-04-18", "1987-11-03"])
    profile_utils = ModuleType("core.profile_utils")
    profile_utils.generate_random_display_name = lambda: next(generated_names)
    profile_utils.generate_random_birthday = (
        lambda min_age, max_age: next(generated_birthdays)
    )

    calls: list[tuple[str, dict]] = []
    headless_registration = ModuleType("core.headless_registration")
    headless_registration._browser_session = lambda *_args, **_kwargs: ({}, None)
    headless_registration._cfg = SimpleNamespace()
    headless_registration.run_headless_registration = lambda **kwargs: (
        calls.append(("headless", kwargs))
        or {
            "success": True,
            "access_token": "HEADLESS_TOKEN",
            "email": kwargs["email"],
            "extra": {"user": {"name": kwargs["name"]}},
        }
    )

    roxy_registration = ModuleType("core.roxy_registration")
    roxy_registration.run_roxy_registration = lambda **kwargs: (
        calls.append(("roxy", kwargs))
        or {
            "success": True,
            "access_token": "ROXY_TOKEN",
            "email": kwargs["email"],
            "extra": {"user": {"name": kwargs["name"]}},
        }
    )

    core_package = ModuleType("core")
    core_package.__path__ = []
    core_package.headless_registration = headless_registration
    core_package.roxy_registration = roxy_registration
    core_package.profile_utils = profile_utils

    email_config = ModuleType("config.email")
    email_config.OTP_MAX_WAIT = 90
    twofa_config = ModuleType("config.twofa")
    twofa_config.ENABLE_2FA = True
    proxy_config = ModuleType("config.proxy")
    proxy_config.pick_proxy = lambda: ""
    roxy_config = ModuleType("config.roxybrowser")
    config_package = ModuleType("config")
    config_package.__path__ = []
    config_package.email = email_config
    config_package.proxy = proxy_config
    config_package.roxybrowser = roxy_config
    config_package.twofa = twofa_config

    for key, value in {
        "core": core_package,
        "core.profile_utils": profile_utils,
        "core.headless_registration": headless_registration,
        "core.roxy_registration": roxy_registration,
        "config": config_package,
        "config.email": email_config,
        "config.proxy": proxy_config,
        "config.roxybrowser": roxy_config,
        "config.twofa": twofa_config,
    }.items():
        monkeypatch.setitem(sys.modules, key, value)

    monkeypatch.setattr(bridge_runner, "configure_legacy_runtime", lambda _config: ROOT)
    monkeypatch.setattr(bridge_runner, "_install_icloud_mailbox_adapter", lambda: None)
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)
    proxy_probes = []
    monkeypatch.setattr(
        bridge_runner,
        "_probe_roxy_proxy_latency",
        lambda proxy, **kwargs: proxy_probes.append((proxy, kwargs))
        or {
            "reachable": True,
            "latency_ms": 12.0,
            "check_status": 1,
            "error_type": "",
        },
    )
    monkeypatch.setattr(
        bridge_runner,
        "_instrument_headless_registration",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )
    monkeypatch.setattr(
        bridge_runner,
        "_forward_legacy_logging",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )

    common_input = {
        "email": "selected-mailbox@example.com",
        "name": "",
        "birthday": "",
        "proxy": "http://proxy.example:8080",
    }
    bridge_runner.run_register(
        {
            "input": common_input,
            "config": {"registration_driver": "roxy", "max_retries": 0},
        }
    )
    bridge_runner.run_register(
        {
            "input": common_input,
            "config": {"registration_driver": "headless", "max_retries": 0},
        }
    )

    assert calls == [
        (
            "roxy",
            {
                "email": "selected-mailbox@example.com",
                "name": "Olivia Parker",
                    "birthday": "1992-04-18",
                    "proxy": "http://proxy.example:8080",
                    "release_email_on_failure": False,
                    "excluded_proxies": {"http://proxy.example:8080"},
                    "proxy_scope": "",
                    "proxy_owner": "",
                },
        ),
        (
            "headless",
            {
                "email": "selected-mailbox@example.com",
                "name": "Nathan Brooks",
                "birthday": "1987-11-03",
                "proxy": "http://proxy.example:8080",
            },
        ),
    ]
    assert proxy_probes == []

    registration_service = ModuleType("core.registration_service")
    registration_service._prepare_registration_args = lambda: (_ for _ in ()).throw(
        AssertionError("mailbox must not be claimed after a failed proxy probe")
    )
    monkeypatch.setitem(sys.modules, "core.registration_service", registration_service)
    monkeypatch.setattr(
        bridge_runner,
        "_probe_roxy_proxy_latency",
        lambda *_args, **_kwargs: {
            "reachable": False,
            "latency_ms": 25000.0,
            "check_status": None,
            "error_type": "ReadTimeout",
        },
    )
    with pytest.raises(RuntimeError, match="尚未领取邮箱"):
        bridge_runner.run_register(
            {
                "input": {
                    "email": "",
                    "proxy": "http://proxy.example:8080",
                },
                "config": {
                    "registration_driver": "roxy",
                    "registration_proxy_quality_check": True,
                    "max_retries": 0,
                },
            }
        )


def test_explicit_registration_identity_is_preserved(monkeypatch):
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register import bridge_runner
    finally:
        sys.path[:] = original_path

    profile_utils = ModuleType("core.profile_utils")
    profile_utils.generate_random_display_name = lambda: (_ for _ in ()).throw(
        AssertionError("name generator should not be called")
    )
    profile_utils.generate_random_birthday = lambda **_kwargs: (_ for _ in ()).throw(
        AssertionError("birthday generator should not be called")
    )
    core_package = ModuleType("core")
    core_package.__path__ = []
    core_package.profile_utils = profile_utils
    monkeypatch.setitem(sys.modules, "core", core_package)
    monkeypatch.setitem(sys.modules, "core.profile_utils", profile_utils)

    assert bridge_runner._resolve_registration_identity(
        "Grace Lee", "1990-06-21"
    ) == ("Grace Lee", "1990-06-21")
