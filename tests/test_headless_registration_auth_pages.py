from __future__ import annotations

import base64
import importlib
import json
import sys
from pathlib import Path

import pytest


def _load_vendor_headless_registration():
    vendor_root = Path(__file__).resolve().parents[1] / "vendor" / "turb_gpt_free_register"
    original_path = list(sys.path)
    displaced = {
        key: value
        for key, value in list(sys.modules.items())
        if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config.")
    }
    try:
        for key in displaced:
            sys.modules.pop(key, None)
        sys.path.insert(0, str(vendor_root))
        return importlib.import_module("core.headless_registration")
    finally:
        for key in list(sys.modules):
            if key == "core" or key.startswith("core.") or key == "config" or key.startswith("config."):
                sys.modules.pop(key, None)
        sys.modules.update(displaced)
        sys.path[:] = original_path


class _BodyLocator:
    def __init__(self, text: str):
        self._text = text

    def inner_text(self, **_kwargs):
        return self._text


class _Page:
    def __init__(self, url: str, body: str):
        self.url = url
        self._body = body

    def locator(self, selector: str):
        assert selector == "body"
        return _BodyLocator(self._body)


def _auth_error_url(**payload) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"https://auth.example/error?payload={encoded}"


def test_rate_limit_auth_error_page_is_reported_immediately():
    headless_registration = _load_vendor_headless_registration()
    page = _Page(
        _auth_error_url(
            kind="AuthApiFailure",
            errorCode="rate_limit_exceeded",
            requestId="request-fixture",
        ),
        "Authentication error",
    )

    message = headless_registration._auth_error_page_message(page)

    assert "rate_limit_exceeded" in message
    assert "request-fixture" in message
    with pytest.raises(RuntimeError, match="rate_limit_exceeded"):
        headless_registration._raise_for_auth_error_page(page)


def test_auth_error_payload_preserves_deactivated_account_code():
    headless_registration = _load_vendor_headless_registration()
    page = _Page(
        _auth_error_url(
            kind="AuthApiFailure",
            errorCode="account_deactivated",
        ),
        "Authentication error",
    )

    assert "account_deactivated" in headless_registration._auth_error_page_message(page)


def test_email_verification_page_is_not_mistaken_for_profile_page():
    headless_registration = _load_vendor_headless_registration()
    page = _Page(
        "https://auth.example/email-verification",
        "Check your inbox\nManage your sign-in options\nVerification code",
    )

    assert headless_registration._looks_like_profile_page(page) is False


def test_profile_page_requires_profile_path_or_name_and_birth_fields():
    headless_registration = _load_vendor_headless_registration()

    assert headless_registration._looks_like_profile_page(
        _Page("https://auth.example/continue", "Full name\nBirthday")
    ) is True
    assert headless_registration._looks_like_profile_page(
        _Page("https://auth.example/create-account/about-you", "Continue")
    ) is True
