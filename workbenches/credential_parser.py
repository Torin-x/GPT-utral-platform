from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any


JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _decode_segment(value: str) -> dict[str, Any]:
    try:
        raw = str(value or "").split(".")[1]
        raw += "=" * ((4 - len(raw) % 4) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw).decode("utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _first_string(value: Any, *paths: tuple[str, ...]) -> str:
    for path in paths:
        current = value
        for key in path:
            if not isinstance(current, dict):
                current = None
                break
            current = current.get(key)
        if isinstance(current, str) and current.strip():
            return current.strip()
    return ""


def _metadata_from_container(container: Any) -> tuple[str, str]:
    email = _first_string(
        container,
        ("user", "email"),
        ("profile", "email"),
        ("email",),
    )
    name = _first_string(
        container,
        ("user", "name"),
        ("profile", "name"),
        ("name",),
    )
    return email, name


@dataclass(frozen=True, slots=True)
class ParsedCredential:
    token: str
    session: str
    fingerprint: str
    email: str
    name: str
    subject: str
    account_id: str
    plan_type: str
    expires_at: int
    expired: bool

    def public(self) -> dict:
        return {
            "fingerprint": self.fingerprint,
            "email": self.email,
            "name": self.name,
            "subject": self.subject,
            "account_id": self.account_id,
            "plan_type": self.plan_type,
            "expires_at": self.expires_at,
            "expired": self.expired,
            "token_preview": f"{self.token[:10]}…{self.token[-6:]}",
        }


def _credential(
    token: str,
    *,
    email: str = "",
    name: str = "",
    session: str = "",
    now: int = 0,
) -> ParsedCredential:
    claims = _decode_segment(token)
    profile = claims.get("https://api.openai.com/profile")
    auth = claims.get("https://api.openai.com/auth")
    profile = profile if isinstance(profile, dict) else {}
    auth = auth if isinstance(auth, dict) else {}
    resolved_email = email or str(profile.get("email") or "").strip()
    resolved_name = name or str(profile.get("name") or "").strip()
    subject = str(claims.get("sub") or auth.get("user_id") or "").strip()
    account_id = str(auth.get("chatgpt_account_id") or "").strip()
    plan_type = str(auth.get("chatgpt_plan_type") or "").strip().lower()
    if plan_type not in {"free", "plus", "team"}:
        plan_type = ""
    try:
        expires_at = int(claims.get("exp") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    return ParsedCredential(
        token=token,
        session=session,
        fingerprint=hashlib.sha256(token.encode("utf-8")).hexdigest(),
        email=resolved_email,
        name=resolved_name,
        subject=subject,
        account_id=account_id,
        plan_type=plan_type,
        expires_at=expires_at,
        expired=bool(now and expires_at and expires_at <= now),
    )


def parse_credentials(value: str, *, now: int = 0) -> list[ParsedCredential]:
    raw = str(value or "").strip()
    if not raw:
        return []

    found: list[ParsedCredential] = []
    seen: set[str] = set()

    def add(token: str, container: Any = None) -> None:
        token = str(token or "").strip()
        if not JWT_RE.fullmatch(token) or token in seen:
            return
        seen.add(token)
        email, name = _metadata_from_container(container)
        session = ""
        if isinstance(container, dict) and any(
            isinstance(container.get(key), str)
            for key in ("accessToken", "access_token")
        ):
            session = json.dumps(
                container,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        found.append(
            _credential(
                token,
                email=email,
                name=name,
                session=session,
                now=now,
            )
        )

    def walk(node: Any, context: Any = None) -> None:
        if isinstance(node, dict):
            local_context = node
            for key in ("accessToken", "access_token"):
                token = node.get(key)
                if isinstance(token, str):
                    add(token, local_context)
            for item in node.values():
                walk(item, local_context)
        elif isinstance(node, list):
            for item in node:
                walk(item, context)
        elif isinstance(node, str) and JWT_RE.fullmatch(node.strip()):
            add(node.strip(), context)

    if raw[:1] in {"{", "["}:
        try:
            walk(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            pass

    if not found:
        decoder = json.JSONDecoder()
        index = 0
        while index < len(raw):
            start_candidates = [pos for pos in (raw.find("{", index), raw.find("[", index)) if pos >= 0]
            if not start_candidates:
                break
            start = min(start_candidates)
            try:
                node, consumed = decoder.raw_decode(raw[start:])
            except json.JSONDecodeError:
                index = start + 1
                continue
            walk(node)
            index = start + consumed

    for match in JWT_RE.finditer(raw):
        add(match.group(0))
    return found
