# -*- coding: utf-8 -*-
"""Convert native Codex/CPA credentials to Sub2API import documents."""
import base64
import json
import re
from datetime import datetime, timezone


def _decode_jwt_payload(token: str) -> dict:
    parts = str(token or "").split(".")
    if len(parts) < 2:
        raise ValueError("token is not a valid JWT")
    segment = parts[1]
    segment += "=" * (-len(segment) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError("unable to decode token payload") from exc
    if not isinstance(data, dict):
        raise ValueError("token payload must be an object")
    return data


def _openai_auth(payload: dict) -> dict:
    value = payload.get("https://api.openai.com/auth")
    return value if isinstance(value, dict) else {}


def _plan_type(*payloads: dict) -> str:
    for payload in payloads:
        auth = _openai_auth(payload)
        value = payload.get("tier") or payload.get("plan") or auth.get("chatgpt_plan_type")
        if value:
            return str(value).strip().lower()
    return "unknown"


def _parse_utc(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_utc(value: datetime) -> str:
    value = value.astimezone(timezone.utc)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _email_key(email: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", email.lower()).strip("_")


def build_sub2api_account(
    credential: dict,
    *,
    source_name: str = "codex",
    proxy_key: str | None = None,
    exported_at: datetime | None = None,
) -> dict:
    """Convert one native Codex/CPA credential to a Sub2API accounts[] item."""
    if not isinstance(credential, dict):
        raise ValueError("Codex credential root must be an object")
    access_token = str(credential.get("access_token") or "").strip()
    id_token = str(credential.get("id_token") or "").strip()
    refresh_token = str(credential.get("refresh_token") or "").strip()
    if not access_token or not id_token:
        raise ValueError("Codex credential is missing access_token or id_token")

    access_payload = _decode_jwt_payload(access_token)
    id_payload = _decode_jwt_payload(id_token)
    access_auth = _openai_auth(access_payload)

    email = str(credential.get("email") or id_payload.get("email") or "").strip().lower()
    account_id = str(
        credential.get("account_id")
        or access_auth.get("chatgpt_account_id")
        or ""
    ).strip()
    if not email:
        raise ValueError("unable to resolve email from Codex credential")
    if not account_id:
        raise ValueError("unable to resolve account_id from Codex credential")

    exported_at = (exported_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    exp = access_payload.get("exp")
    expires_at = None
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        expires_at = datetime.fromtimestamp(exp, tz=timezone.utc)
    if expires_at is None:
        expires_at = _parse_utc(credential.get("expired"))
    if expires_at is None:
        raise ValueError("unable to resolve access token expiration")

    entry = {
        "name": email,
        "platform": "openai",
        "type": "oauth",
        "concurrency": 10,
        "priority": 1,
        "credentials": {
            "access_token": access_token,
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": str(access_auth.get("chatgpt_user_id") or ""),
            "email": email,
            "expires_at": _format_utc(expires_at),
            "expires_in": max(0, int((expires_at - exported_at).total_seconds())),
            "plan_type": _plan_type(id_payload, access_payload),
        },
        "extra": {
            "email": email,
            "email_key": _email_key(email),
            "name": email,
            "auth_provider": "openai",
            "source": "chatgpt_web_session",
            "last_refresh": str(credential.get("last_refresh") or _format_utc(exported_at)),
        },
    }
    # Keep the complete OAuth credential set. The CPA/Codex source already
    # contains these values, and Sub2API needs the refresh token to renew the
    # short-lived access token after it expires.
    entry["credentials"]["id_token"] = id_token
    if refresh_token:
        entry["credentials"]["refresh_token"] = refresh_token
    if proxy_key:
        entry["proxy_key"] = str(proxy_key)
    return entry


def build_sub2api_document(
    credentials: list[tuple[str, dict]],
    *,
    proxy_key: str | None = None,
    exported_at: datetime | None = None,
) -> dict:
    """Build one Sub2API import document containing all selected credentials."""
    exported_at = (exported_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    accounts = [
        build_sub2api_account(
            data,
            source_name=name,
            proxy_key=proxy_key,
            exported_at=exported_at,
        )
        for name, data in credentials
    ]
    return {
        "exported_at": _format_utc(exported_at),
        "proxies": [],
        "accounts": accounts,
    }
