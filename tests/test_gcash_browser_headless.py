from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_bridge_runner():
    path = (
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "turb_gpt_free_register"
        / "bridge_runner.py"
    )
    spec = importlib.util.spec_from_file_location("gcash_bridge_runner_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("gcash_headless", [False, True])
def test_gcash_browser_visibility_overrides_shared_headless_default(gcash_headless):
    bridge_runner = _load_bridge_runner()
    roxy_config = SimpleNamespace(ROXY_USE_K12_OTP_PRELUDE=False)

    bridge_runner._configure_roxy_registration(
        {
            "headless": not gcash_headless,
            "gcash_browser_headless": gcash_headless,
        },
        roxy_config,
    )

    assert roxy_config.ROXY_OPEN_HEADLESS is gcash_headless
