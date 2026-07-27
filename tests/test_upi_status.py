from __future__ import annotations

import base64
import json

from vendor.turb_gpt_free_register.core import upi_status


class _Response:
    def __init__(self, *, text: str = "", payload: dict | None = None):
        self.text = text
        self._payload = payload or {}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return dict(self._payload)


def _instructions_html(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f'<html><head><meta id="payload" data-message="{encoded}"></head></html>'


def test_fetch_upi_status_uses_proxy_for_page_and_intent(monkeypatch):
    calls: list[dict] = []
    proxy = "socks5h://user:password@proxy.example:1080"
    page_payload = {
        "intent_state": "requires_action",
        "expires_after_timestamp": 4_102_444_800_000,
        "client_secret": "seti_test_secret_value",
        "publishable_key": "pk_test_value",
    }

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        if url.startswith("https://payments.stripe.com/"):
            return _Response(text=_instructions_html(page_payload))
        return _Response(payload={"status": "requires_action"})

    monkeypatch.setattr(upi_status.requests, "get", fake_get)

    result = upi_status.fetch_upi_status(
        "https://payments.stripe.com/upi/instructions/example",
        proxy=proxy,
    )

    assert result["expires_at"] == str(page_payload["expires_after_timestamp"])
    assert len(calls) == 2
    assert calls[0]["proxies"] == {"http": proxy, "https": proxy}
    assert calls[1]["proxies"] == {"http": proxy, "https": proxy}
