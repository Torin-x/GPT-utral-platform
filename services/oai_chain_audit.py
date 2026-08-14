from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from typing import Any

from curl_cffi import requests as curl_requests


CHECKOUT_URL = "https://chatgpt.com/backend-api/payments/checkout"
COUPON_URL = "https://chatgpt.com/backend-api/promo_campaign/check_coupon"
OFFER_COUPONS = (
    "plus-1-month-free",
    "team-1-month-free",
    "pro-1-month-free",
)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
    "Gecko/20100101 Firefox/133.0"
)
DEFAULT_TIMEOUT_SECONDS = 30.0


def token_fingerprint(access_token: str) -> str:
    token = str(access_token or "").strip()
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _iter_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _iter_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_dicts(child)


def _checkout_id(payload: Any) -> str:
    dictionaries = list(_iter_dicts(payload))
    for key in ("cs_id", "checkout_session_id", "session_id"):
        for item in dictionaries:
            value = str(item.get(key) or "").strip()
            if value.startswith(("oaics_", "cs_")):
                return value
    for item in dictionaries:
        value = str(item.get("id") or "").strip()
        if value.startswith(("oaics_", "cs_")):
            return value
    return ""


def _payment_methods(payload: Any) -> list[str]:
    methods: list[str] = []
    for item in _iter_dicts(payload):
        for key in ("payment_method_types", "custom_payment_methods"):
            values = item.get(key)
            if not isinstance(values, list):
                continue
            for raw in values:
                if isinstance(raw, dict):
                    method = str(raw.get("type") or raw.get("id") or "").strip().lower()
                else:
                    method = str(raw or "").strip().lower()
                if method and method not in methods:
                    methods.append(method)
    return methods


def extract_checkout_details(payload: Any) -> dict[str, Any]:
    checkout_id = _checkout_id(payload)
    if checkout_id.startswith("oaics_"):
        kind = "oaics"
    elif checkout_id.startswith("cs_"):
        kind = "cs"
    else:
        kind = ""
    return {
        "checkout_kind": kind,
        "payment_methods": _payment_methods(payload),
    }


def _session(proxy: str = ""):
    session = curl_requests.Session(impersonate="chrome136")
    normalized_proxy = str(proxy or "").strip()
    if normalized_proxy:
        session.proxies = {"http": normalized_proxy, "https": normalized_proxy}
    return session


def _safe_error(exc: BaseException, *secrets: str) -> str:
    message = f"{type(exc).__name__}: {str(exc)}"
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[redacted]")
    return message[:500]


def _base_result(access_token: str) -> dict[str, Any]:
    return {
        "status": "unverified",
        "checkout_kind": "",
        "payment_methods": [],
        "trial_state": "",
        "trial_eligible": None,
        "trial_offers": [],
        "trial_http": 0,
        "checkout_http": 0,
        "access_token_fingerprint": token_fingerprint(access_token),
        "error_code": "",
        "error": "",
        "checked_at": _utcnow_iso(),
    }


def _probe_coupon(
    session: Any,
    coupon: str,
    *,
    headers: dict[str, str],
    timeout_seconds: float,
) -> tuple[int, str]:
    try:
        response = session.get(
            COUPON_URL,
            params={
                "coupon": coupon,
                "is_coupon_from_query_param": "true",
            },
            headers=headers,
            timeout=timeout_seconds,
        )
        try:
            payload = response.json()
        except Exception:
            payload = {}
        state = str(payload.get("state") or "") if isinstance(payload, dict) else ""
        return int(response.status_code or 0), state
    except Exception:
        return 0, ""


def audit_account(
    access_token: str,
    *,
    proxy: str = "",
    billing_country: str = "DE",
    session: Any = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    token = str(access_token or "").strip()
    result = _base_result(token)
    if not token:
        result.update(status="error", error_code="missing_token", error="missing access token")
        return result

    country = str(billing_country or "DE").strip().upper() or "DE"
    currency = "EUR" if country == "DE" else "USD"
    headers = {
        "authorization": f"Bearer {token}",
        "referer": "https://chatgpt.com/",
        "user-agent": USER_AGENT,
        "accept": "application/json",
    }
    own_session = session is None
    active_session = session or _session(proxy)
    try:
        trial_http, trial_state = _probe_coupon(
            active_session,
            "plus-1-month-free",
            headers=headers,
            timeout_seconds=timeout_seconds,
        )
        result["trial_http"] = trial_http
        result["trial_state"] = trial_state
        if trial_http == 200 and trial_state:
            result["trial_eligible"] = trial_state == "eligible"

        checkout_headers = {
            **headers,
            "content-type": "application/json",
            "x-openai-target-path": "/backend-api/payments/checkout",
            "x-openai-target-route": "/backend-api/payments/checkout",
        }
        checkout_response = active_session.post(
            CHECKOUT_URL,
            json={
                "entry_point": "all_plans_pricing_modal",
                "plan_name": "chatgptplusplan",
                "billing_details": {"country": country, "currency": currency},
                "checkout_ui_mode": "custom",
            },
            headers=checkout_headers,
            timeout=timeout_seconds + 15,
        )
        result["checkout_http"] = int(checkout_response.status_code or 0)
        try:
            checkout_payload = checkout_response.json()
        except Exception:
            checkout_payload = {}
        result.update(extract_checkout_details(checkout_payload))

        if result["checkout_http"] in {401, 403}:
            result.update(
                status="error",
                error_code="unauthorized",
                error="access token rejected or request blocked",
            )
        elif result["checkout_http"] < 200 or result["checkout_http"] >= 300:
            result.update(
                status="error",
                error_code="checkout_http_error",
                error=f"checkout HTTP {result['checkout_http']}",
            )
        elif result["checkout_kind"] == "oaics":
            result["status"] = "oaics"
        elif result["checkout_kind"] == "cs":
            result["status"] = "cs"
        else:
            result.update(
                status="error",
                error_code="unknown_checkout_kind",
                error="checkout response did not contain a recognized session id",
            )

        for coupon in OFFER_COUPONS:
            offer_http, offer_state = _probe_coupon(
                active_session,
                coupon,
                headers=headers,
                timeout_seconds=timeout_seconds,
            )
            if offer_http == 200 and offer_state == "eligible":
                result["trial_offers"].append(coupon)
        if result["trial_eligible"] and "plus-1-month-free" not in result["trial_offers"]:
            result["trial_offers"].insert(0, "plus-1-month-free")
    except Exception as exc:
        result.update(
            status="error",
            error_code="request_failed",
            error=_safe_error(exc, token, str(proxy or "")),
        )
    finally:
        if own_session:
            try:
                active_session.close()
            except Exception:
                pass
    return result
