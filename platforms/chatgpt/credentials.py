from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from .constants import CODEX_CLIENT_ID, OAUTH_CLIENT_ID


CODEX_CREDENTIAL_KEYS = {
    "access_token": "codex_access_token",
    "refresh_token": "codex_refresh_token",
    "id_token": "codex_id_token",
    "client_id": "codex_client_id",
    "account_id": "codex_account_id",
    "expires_at": "codex_expires_at",
    "last_refresh": "codex_last_refresh",
}


def decode_jwt_payload(token: Any) -> dict[str, Any]:
    try:
        segment = str(token or "").split(".")[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def jwt_audiences(token: Any) -> set[str]:
    audience = decode_jwt_payload(token).get("aud")
    if isinstance(audience, str):
        return {audience.strip()} if audience.strip() else set()
    if isinstance(audience, list):
        return {str(value).strip() for value in audience if str(value).strip()}
    return set()


def token_client_id(token: Any) -> str:
    payload = decode_jwt_payload(token)
    return str(payload.get("client_id") or payload.get("azp") or "").strip()


def account_id_from_token(token: Any) -> str:
    payload = decode_jwt_payload(token)
    auth = payload.get("https://api.openai.com/auth")
    auth = auth if isinstance(auth, dict) else {}
    return str(
        auth.get("chatgpt_account_id")
        or auth.get("account_id")
        or payload.get("account_id")
        or ""
    ).strip()


def is_jwt(token: Any) -> bool:
    return bool(str(token or "").strip() and decode_jwt_payload(token))


def is_codex_client(client_id: Any) -> bool:
    return str(client_id or "").strip() == CODEX_CLIENT_ID


def infer_oauth_client_id(
    credentials: Mapping[str, Any] | None = None,
    *,
    explicit_client_id: Any = "",
    access_token: Any = "",
    id_token: Any = "",
    default_client_id: str = OAUTH_CLIENT_ID,
) -> str:
    values = dict(credentials or {})
    for value in (values.get("codex_client_id"),):
        text = str(value or "").strip()
        if text:
            return text

    saved_id_token = (
        values.get("codex_id_token")
        or id_token
        or values.get("id_token")
        or values.get("idToken")
        or ""
    )
    if CODEX_CLIENT_ID in jwt_audiences(saved_id_token):
        return CODEX_CLIENT_ID

    saved_access_token = (
        values.get("codex_access_token")
        or access_token
        or values.get("access_token")
        or values.get("accessToken")
        or ""
    )
    inferred = token_client_id(saved_access_token)
    if is_codex_client(inferred):
        return CODEX_CLIENT_ID

    explicit = str(explicit_client_id or values.get("client_id") or values.get("clientId") or "").strip()
    if explicit:
        return explicit

    return inferred or default_client_id


def codex_bundle_from_credentials(
    credentials: Mapping[str, Any] | None,
    *,
    allow_legacy: bool = True,
) -> dict[str, str]:
    values = dict(credentials or {})
    bundle = {
        field: str(values.get(key) or "").strip()
        for field, key in CODEX_CREDENTIAL_KEYS.items()
    }
    access_client_id = token_client_id(bundle["access_token"])
    id_audiences = jwt_audiences(bundle["id_token"])
    if (
        bundle["access_token"]
        and bundle["refresh_token"]
        and bundle["id_token"]
        and is_jwt(bundle["id_token"])
        and is_codex_client(bundle["client_id"] or CODEX_CLIENT_ID)
        and (not access_client_id or is_codex_client(access_client_id))
        and (not id_audiences or CODEX_CLIENT_ID in id_audiences)
    ):
        bundle["client_id"] = bundle["client_id"] or CODEX_CLIENT_ID
        bundle["account_id"] = (
            bundle["account_id"]
            or account_id_from_token(bundle["access_token"])
            or account_id_from_token(bundle["id_token"])
        )
        return bundle

    if not allow_legacy:
        return {}

    access_token = str(values.get("access_token") or values.get("accessToken") or "").strip()
    refresh_token = str(values.get("refresh_token") or values.get("refreshToken") or "").strip()
    id_token = str(values.get("id_token") or values.get("idToken") or "").strip()
    client_id = infer_oauth_client_id(values, access_token=access_token, id_token=id_token, default_client_id="")
    access_client_id = token_client_id(access_token)
    legacy_id_audiences = jwt_audiences(id_token)
    if not (
        is_codex_client(client_id)
        and (not access_client_id or is_codex_client(access_client_id))
        and access_token
        and refresh_token
        and is_jwt(id_token)
        and (not legacy_id_audiences or CODEX_CLIENT_ID in legacy_id_audiences)
    ):
        return {}
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "id_token": id_token,
        "client_id": CODEX_CLIENT_ID,
        "account_id": str(
            values.get("account_id")
            or values.get("chatgpt_account_id")
            or account_id_from_token(access_token)
            or account_id_from_token(id_token)
            or ""
        ).strip(),
        "expires_at": str(values.get("expires_at") or values.get("expiresAt") or values.get("expired") or values.get("expires") or "").strip(),
        "last_refresh": str(values.get("last_refresh") or "").strip(),
    }


def codex_credential_updates(bundle: Mapping[str, Any]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for field, key in CODEX_CREDENTIAL_KEYS.items():
        value = str(bundle.get(field) or "").strip()
        if value:
            updates[key] = value
    return updates


def complete_codex_bundle(
    *,
    access_token: Any,
    refresh_token: Any,
    id_token: Any,
    client_id: Any = CODEX_CLIENT_ID,
    account_id: Any = "",
    expires_at: Any = "",
    last_refresh: Any = "",
) -> dict[str, str]:
    access = str(access_token or "").strip()
    refresh = str(refresh_token or "").strip()
    identity = str(id_token or "").strip()
    client = str(client_id or "").strip()
    access_client = token_client_id(access)
    identity_audiences = jwt_audiences(identity)
    if not (
        access
        and refresh
        and is_jwt(identity)
        and is_codex_client(client)
        and (not access_client or is_codex_client(access_client))
        and (not identity_audiences or CODEX_CLIENT_ID in identity_audiences)
    ):
        return {}
    return {
        "access_token": access,
        "refresh_token": refresh,
        "id_token": identity,
        "client_id": client,
        "account_id": str(account_id or account_id_from_token(access) or account_id_from_token(identity) or "").strip(),
        "expires_at": _datetime_text(expires_at),
        "last_refresh": _datetime_text(last_refresh),
    }


def _datetime_text(value: Any) -> str:
    if isinstance(value, datetime):
        normalized = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return normalized.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value or "").strip()
