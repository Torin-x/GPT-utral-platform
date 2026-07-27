"""Refresh public Stripe UPI instruction-page payment states."""

from __future__ import annotations

import base64
import json
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urlsplit

import requests


_ALLOWED_HOST = "payments.stripe.com"
_ALLOWED_PATH_PREFIX = "/upi/instructions/"
_PAID_STATES = {"paid", "succeeded"}
_FAILED_STATES = {"canceled", "cancelled", "failed"}


class _PayloadMetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.message = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta" or self.message:
            return
        values = {str(key).lower(): value for key, value in attrs}
        if str(values.get("id") or "").lower() == "payload":
            self.message = str(values.get("data-message") or "")


def timestamp_ms(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return math.nan
    try:
        numeric = float(text)
    except (TypeError, ValueError):
        numeric = math.nan
    if math.isfinite(numeric) and numeric > 0:
        return numeric * 1000 if numeric < 1e12 else numeric
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp() * 1000
    except (TypeError, ValueError):
        return math.nan


def _decode_payload(message: str) -> dict[str, Any]:
    encoded = str(message or "").strip()
    if not encoded:
        raise ValueError("UPI 页面缺少 payload")
    encoded += "=" * ((4 - len(encoded) % 4) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise ValueError("UPI 页面 payload 无法解析") from exc
    if not isinstance(payload, dict):
        raise ValueError("UPI 页面 payload 格式无效")
    return payload


def _html_payload(html_text: str) -> dict[str, Any]:
    parser = _PayloadMetaParser()
    parser.feed(str(html_text or ""))
    return _decode_payload(parser.message)


def _status_from_payload(payload: dict[str, Any], *, now_ms: float | None = None) -> dict[str, str]:
    intent_state = str(payload.get("intent_state") or payload.get("status") or "").strip().lower()
    expires_value = payload.get("expires_at") or payload.get("expires_after_timestamp") or ""
    expires_at = str(expires_value or "").strip()
    expires_ms = timestamp_ms(expires_value)
    server_ms = timestamp_ms(payload.get("server_timestamp"))
    effective_now_ms = server_ms if math.isfinite(server_ms) else (
        float(now_ms) if now_ms is not None else datetime.now(timezone.utc).timestamp() * 1000
    )

    if intent_state in _PAID_STATES:
        status = "paid"
    elif intent_state in _FAILED_STATES:
        status = "failed"
    elif intent_state == "processing":
        status = "processing"
    elif math.isfinite(expires_ms) and expires_ms <= effective_now_ms:
        status = "expired"
    else:
        status = "awaiting_payment"

    return {"status": status, "intent_state": intent_state, "expires_at": expires_at}


def parse_upi_status_html(html_text: str, *, now_ms: float | None = None) -> dict[str, str]:
    return _status_from_payload(_html_payload(html_text), now_ms=now_ms)


def _stripe_intent_state(
    page_payload: dict[str, Any],
    *,
    timeout: float,
    proxy: str = "",
) -> dict[str, str]:
    client_secret = str(page_payload.get("client_secret") or "").strip()
    publishable_key = str(page_payload.get("publishable_key") or "").strip()
    if "_secret_" not in client_secret or not publishable_key.startswith("pk_"):
        return {}
    intent_id = client_secret.split("_secret_", 1)[0]
    if intent_id.startswith("seti_"):
        resource = "setup_intents"
    elif intent_id.startswith("pi_"):
        resource = "payment_intents"
    else:
        return {}
    if not intent_id.replace("_", "").isalnum():
        return {}

    response = requests.get(
        f"https://api.stripe.com/v1/{resource}/{intent_id}",
        params={"key": publishable_key, "client_secret": client_secret},
        timeout=timeout,
        allow_redirects=False,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        proxies={"http": proxy, "https": proxy} if proxy else None,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        return {}

    intent_state = str(payload.get("status") or "").strip().lower()
    last_error = payload.get("last_setup_error") or payload.get("last_payment_error") or {}
    if not isinstance(last_error, dict):
        last_error = {}
    error_code = str(last_error.get("code") or "").strip()
    decline_code = str(last_error.get("decline_code") or "").strip()
    error_message = str(last_error.get("message") or "").strip()[:240]

    if intent_state in _PAID_STATES:
        status = "paid"
    elif last_error or intent_state in _FAILED_STATES:
        status = "failed"
    elif intent_state == "processing":
        status = "processing"
    else:
        status = "awaiting_payment"
    return {
        "status": status,
        "intent_state": intent_state,
        "error_code": error_code,
        "decline_code": decline_code,
        "error": error_message,
    }


def fetch_upi_status(
    url: str,
    *,
    timeout: float = 12.0,
    proxy: str = "",
) -> dict[str, str]:
    target = str(url or "").strip()
    parsed = urlsplit(target)
    if (
        parsed.scheme.lower() != "https"
        or parsed.hostname != _ALLOWED_HOST
        or not parsed.path.startswith(_ALLOWED_PATH_PREFIX)
    ):
        raise ValueError("仅支持 Stripe UPI instructions 链接")
    response = requests.get(
        target,
        timeout=timeout,
        allow_redirects=False,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
        proxies={"http": proxy, "https": proxy} if proxy else None,
    )
    response.raise_for_status()
    page_payload = _html_payload(response.text)
    result = _status_from_payload(page_payload)
    try:
        intent_result = _stripe_intent_state(
            page_payload,
            timeout=timeout,
            proxy=proxy,
        )
    except Exception:
        intent_result = {}
    if intent_result:
        intent_status = str(intent_result.get("status") or "")
        keep_expired = result.get("status") == "expired" and intent_status == "awaiting_payment"
        result.update(intent_result)
        if keep_expired:
            result["status"] = "expired"
    return result


def refresh_accounts(
    accounts: list[dict[str, Any]],
    *,
    max_workers: int = 8,
    fetcher: Callable[[str], dict[str, str]] = fetch_upi_status,
) -> list[dict[str, Any]]:
    candidates = [
        (int(account.get("id") or 0), str(account.get("upi_payment_url") or "").strip())
        for account in accounts
        if int(account.get("id") or 0) > 0 and str(account.get("upi_payment_url") or "").strip()
    ]
    if not candidates:
        return []

    def refresh_one(account_id: int, payment_url: str) -> dict[str, Any]:
        try:
            state = fetcher(payment_url)
            return {"id": account_id, "ok": True, **state}
        except Exception as exc:
            return {"id": account_id, "ok": False, "error": f"{type(exc).__name__}: {exc}"}

    worker_count = max(1, min(int(max_workers or 1), 8, len(candidates)))
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="upi-status") as executor:
        futures = {
            executor.submit(refresh_one, account_id, payment_url): account_id
            for account_id, payment_url in candidates
        }
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda item: int(item.get("id") or 0))
    return results
