from __future__ import annotations

import pytest

from vendor.turb_gpt_free_register.core.upi_reference import (
    exploit_mode5_upi,
    mode5_minimal_equivalent,
)


class _BundleResponse:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        return None


class _BundleSession:
    def __init__(self, text: str = "", error: Exception | None = None):
        self.text = text
        self.error = error
        self.calls: list[dict] = []

    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.error:
            raise self.error
        return _BundleResponse(self.text)


class _ProxyRejectingBundleSession(_BundleSession):
    def get(self, url: str, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if kwargs.get("proxies"):
            raise mode5_minimal_equivalent.requests.exceptions.ProxyError(
                "proxy cannot reach js.stripe.com"
            )
        return _BundleResponse(self.text)


def test_extracts_current_stripe_runtime_from_bundle() -> None:
    bundle = (
        '781:function(e,t,n){"use strict";'
        'var r=/*! STRIPE_JS_BUILD_SALT 7ba29b2959*/"7ba29b2959"}'
    )

    assert (
        mode5_minimal_equivalent.extract_stripe_runtime_version(bundle)
        == "7ba29b2959"
    )


def test_resolves_stripe_runtime_and_caches_it(monkeypatch) -> None:
    monkeypatch.delenv("PP_STRIPE_RUNTIME_VERSION", raising=False)
    monkeypatch.setattr(mode5_minimal_equivalent, "_stripe_runtime_cache", "")
    session = _BundleSession(
        '/*! STRIPE_JS_BUILD_SALT abcdef1234*/"abcdef1234"'
    )

    assert (
        mode5_minimal_equivalent.resolve_stripe_runtime_version(session, "")
        == "abcdef1234"
    )
    assert (
        mode5_minimal_equivalent.resolve_stripe_runtime_version(session, "")
        == "abcdef1234"
    )
    assert len(session.calls) == 1


def test_stripe_runtime_override_and_network_fallback(monkeypatch) -> None:
    monkeypatch.setenv("PP_STRIPE_RUNTIME_VERSION", "0123456789")
    assert mode5_minimal_equivalent.resolve_stripe_runtime_version() == "0123456789"

    monkeypatch.delenv("PP_STRIPE_RUNTIME_VERSION")
    monkeypatch.setattr(mode5_minimal_equivalent, "_stripe_runtime_cache", "")
    session = _BundleSession(
        error=mode5_minimal_equivalent.requests.ConnectionError("offline")
    )
    assert (
        mode5_minimal_equivalent.resolve_stripe_runtime_version(session, "")
        == mode5_minimal_equivalent.STRIPE_RUNTIME_VERSION
    )


def test_stripe_runtime_retries_direct_when_checkout_proxy_rejects_bundle(monkeypatch) -> None:
    monkeypatch.delenv("PP_STRIPE_RUNTIME_VERSION", raising=False)
    monkeypatch.setattr(mode5_minimal_equivalent, "_stripe_runtime_cache", "")
    session = _ProxyRejectingBundleSession(
        '/*! STRIPE_JS_BUILD_SALT abcdef1234*/"abcdef1234"'
    )

    assert (
        mode5_minimal_equivalent.resolve_stripe_runtime_version(session, "http://proxy")
        == "abcdef1234"
    )
    assert len(session.calls) == 2
    assert session.calls[0]["proxies"]
    assert session.calls[1]["proxies"] == {}


def test_failed_approved_flow_reports_stripe_decline() -> None:
    with pytest.raises(ValueError) as raised:
        exploit_mode5_upi.validate_zero_upi_result(
            {
                "ok": False,
                "stage": "upi_link_not_materialized_after_approve",
                "setup_intent_status": "requires_payment_method",
                "provider_error_code": "setup_attempt_failed",
                "provider_error": (
                    "The latest attempt to set up the payment method has failed."
                ),
                "enforcement_mode": "open",
                "submission_attempt_state": "failed",
                "openai_approve_states": ["approved", "exception"],
            }
        )

    message = str(raised.value)
    assert "requires_payment_method" in message
    assert "setup_attempt_failed" in message
    assert "open / failed" in message
    assert "approved" in message


def test_extracts_nested_upi_hosted_instruction_action() -> None:
    details = {
        "setup_intent": {
            "id": "seti_test",
            "status": "requires_action",
            "next_action": {
                "type": "upi_handle_redirect_or_display_qr_code",
                "upi_handle_redirect_or_display_qr_code": {
                    "hosted_instructions_url": (
                        "https://payments.stripe.com/upi/instructions/test-token"
                    ),
                    "qr_code": {
                        "image_url_png": "https://qr.stripe.com/live_test.png",
                    },
                },
            },
        }
    }

    result = mode5_minimal_equivalent.extract_upi_result(details)

    assert result["setup_intent_id"] == "seti_test"
    assert result["setup_intent_status"] == "requires_action"
    assert result["final_upi_link"].endswith("/upi/instructions/test-token")
    assert "https://qr.stripe.com/live_test.png" in result["stripe_urls"]


def test_builds_inline_upi_confirm_payment_method_data() -> None:
    form = mode5_minimal_equivalent.build_upi_inline_confirm_form(
        billing={
            "billing_details[name]": "Aarav Gupta",
            "billing_details[email]": "aarav@example.com",
            "billing_details[address][country]": "IN",
        },
        cs_id="cs_test",
        processor="openai_llc",
        hosted_url="https://checkout.stripe.com/c/pay/cs_test",
        pk="pk_test",
        stripe_runtime="7ba29b2959",
        elements_session_id="elements_test",
        stripe_js_id="js_test",
        config_id="config_test",
        init_checksum="checksum_test",
    )

    assert form["payment_method_data[type]"] == "upi"
    assert form["payment_method_data[billing_details][name]"] == "Aarav Gupta"
    assert form["payment_method_data[billing_details][address][country]"] == "IN"
    assert "payment_method" not in form
    assert "stripe.js/7ba29b2959" in form["payment_method_data[payment_user_agent]"]
