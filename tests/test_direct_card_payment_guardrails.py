from __future__ import annotations

import json
from urllib.parse import urlsplit

import pytest

from extensions.direct_card.core.card_payment import (
    CardPaymentConfig,
    CardPaymentError,
    run_card_payment,
)


class FakeResponse:
    def __init__(self, payload=None, status_code: int = 200):
        self.status_code = status_code
        self.payload = payload if payload is not None else {}
        self.text = json.dumps(self.payload)
        self.headers = {}

    def json(self):
        return self.payload


class GuardrailSession:
    """Minimal successful Stripe/app contract with configurable final credentials."""

    def __init__(self, final_checkout_payload: dict):
        self.final_checkout_payload = final_checkout_payload
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    def _record(self, method: str, url: str) -> str:
        path = urlsplit(url).path
        self.calls.append((method, path))
        return path

    def get(self, url, **_kwargs):
        path = self._record("GET", url)
        if path.startswith("/v1/setup_intents/"):
            setup_id = path.rsplit("/", 1)[-1]
            return FakeResponse(
                {
                    "id": setup_id,
                    "status": "succeeded",
                    "payment_method": "pm_browser_fixture",
                    "customer": "cus_fixture",
                }
            )
        if path == "/backend-api/payments/payment_methods":
            return FakeResponse({"data": [{"id": "pm_browser_fixture"}]})
        if path == "/v1/payment_methods":
            return FakeResponse({"data": [{"id": "pm_browser_fixture"}]})
        if path == "/backend-api/subscriptions":
            return FakeResponse({"plan_type": "plus"})
        return FakeResponse({"ok": True})

    def post(self, url, *, data=None, json=None, **_kwargs):
        path = self._record("POST", url)
        if path == "/backend-api/payments/checkout/confirm":
            return FakeResponse(self.final_checkout_payload)
        if path == "/backend-api/payments/checkout/taxes":
            return FakeResponse({"ok": True})
        if path == "/v1/confirmation_tokens":
            return FakeResponse({"id": "ctoken_fixture"})
        if path.startswith("/v1/setup_intents/") and path.endswith("/confirm"):
            setup_id = path.split("/")[-2]
            return FakeResponse(
                {
                    "id": setup_id,
                    "status": "succeeded",
                    "payment_method": "pm_browser_fixture",
                }
            )
        return FakeResponse({"ok": True})

    def close(self):
        self.closed = True


def payment_config() -> CardPaymentConfig:
    return CardPaymentConfig(
        token="fixture-token",
        account_id="account_fixture",
        country="PH",
        currency="PHP",
        billing={
            "name": "Fixture Holder",
            "line1": "1 Fixture Street",
            "city": "Wilmington",
            "state": "DE",
            "postal_code": "19801",
            "country": "US",
        },
        payment_method_id="pm_browser_fixture",
        card_last4="4242",
        checkout_id="oaics_first_fixture",
        processor_entity="openai_llc",
        publishable_key="pk_test_fixture",
        browser_setup_intent_id="seti_bind_fixture",
        browser_setup_client_secret="seti_bind_fixture_secret_value",
        strong_bind_direct=True,
        fast_verify=True,
    )


def refreshed_checkout(*, publishable_key: str = "pk_test_fixture") -> dict[str, str]:
    return {
        "checkout_session_id": "oaics_second_fixture",
        "processor_entity": "openai_llc",
        "currency": "PHP",
        "amount": "0",
        "_publishable_key": publishable_key,
    }


def run_with(session: GuardrailSession, refresh_checkout):
    return run_card_payment(
        payment_config(),
        session_factory=lambda _config, _proxy: session,
        refresh_checkout=refresh_checkout,
    )


def test_missing_final_setup_credentials_never_falls_back_to_bind_setup():
    session = GuardrailSession(final_checkout_payload={})

    with pytest.raises(CardPaymentError, match="missing final SetupIntent credentials"):
        run_with(session, refreshed_checkout)

    assert ("POST", "/v1/setup_intents/seti_bind_fixture/confirm") not in session.calls


def test_final_setup_intent_must_not_equal_browser_bind_setup():
    session = GuardrailSession(
        final_checkout_payload={
            "id": "seti_bind_fixture",
            "client_secret": "seti_bind_fixture_secret_value",
        }
    )

    with pytest.raises(CardPaymentError, match="must differ from bind SetupIntent"):
        run_with(session, refreshed_checkout)

    assert ("POST", "/v1/setup_intents/seti_bind_fixture/confirm") not in session.calls


def test_refreshed_checkout_must_keep_the_initial_stripe_merchant():
    session = GuardrailSession(final_checkout_payload={
        "id": "seti_final_fixture",
        "client_secret": "seti_final_fixture_secret_value",
    })

    with pytest.raises(CardPaymentError, match="publishable key changed"):
        run_with(
            session,
            lambda: refreshed_checkout(publishable_key="pk_test_other_merchant"),
        )


def test_confirmed_payment_method_must_exist_in_account_list():
    class EmptyPaymentMethodsSession(GuardrailSession):
        def get(self, url, **kwargs):
            path = urlsplit(url).path
            if path in {
                "/backend-api/payments/payment_methods",
                "/v1/payment_methods",
            }:
                self._record("GET", url)
                return FakeResponse({"data": []})
            return super().get(url, **kwargs)

    session = EmptyPaymentMethodsSession(
        final_checkout_payload={
            "id": "seti_final_fixture",
            "client_secret": "seti_final_fixture_secret_value",
        }
    )

    with pytest.raises(CardPaymentError, match="absent from account"):
        run_with(session, refreshed_checkout)


def test_browser_final_confirmation_owns_stripe_confirmation_and_telemetry():
    session = GuardrailSession(
        final_checkout_payload={
            "id": "seti_final_fixture",
            "client_secret": "seti_final_fixture_secret_value",
        }
    )

    result = run_card_payment(
        payment_config(),
        session_factory=lambda _config, _proxy: session,
        refresh_checkout=refreshed_checkout,
        browser_final_confirmation=lambda details: {
            "status": "succeeded",
            "setup_intent_id": details["setup_intent_id"],
            "payment_method_id": details["payment_method_id"],
        },
    )

    assert result["ok"] is True
    assert ("POST", "/v1/confirmation_tokens") not in session.calls
    assert ("POST", "/v1/setup_intents/seti_final_fixture/confirm") not in session.calls
    assert ("GET", "/v1/setup_intents/seti_final_fixture") in session.calls


def test_browser_final_confirmation_rejects_different_payment_method():
    session = GuardrailSession(
        final_checkout_payload={
            "id": "seti_final_fixture",
            "client_secret": "seti_final_fixture_secret_value",
        }
    )

    with pytest.raises(CardPaymentError, match="PaymentMethod"):
        run_card_payment(
            payment_config(),
            session_factory=lambda _config, _proxy: session,
            refresh_checkout=refreshed_checkout,
            browser_final_confirmation=lambda details: {
                "status": "succeeded",
                "setup_intent_id": details["setup_intent_id"],
                "payment_method_id": "pm_other_fixture",
            },
        )


def test_server_final_confirmation_is_disabled_by_default():
    session = GuardrailSession(
        final_checkout_payload={
            "id": "seti_final_fixture",
            "client_secret": "seti_final_fixture_secret_value",
        }
    )

    with pytest.raises(CardPaymentError, match="final confirmation callback is required"):
        run_with(session, refreshed_checkout)

    assert ("POST", "/v1/confirmation_tokens") not in session.calls
    assert ("POST", "/v1/setup_intents/seti_final_fixture/confirm") not in session.calls
