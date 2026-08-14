from __future__ import annotations

import re
import secrets
from urllib.parse import quote


def regional_711_username(
    username: str,
    country: str,
    *,
    session_id: str = "",
    session_minutes: int = 180,
) -> str:
    value = str(username or "").strip()
    region = str(country or "").strip().upper()
    if not value:
        raise ValueError("711Proxy username is required")
    if not re.fullmatch(r"[A-Z]{2}", region):
        raise ValueError("711Proxy country must be an ISO-2 code")
    value = re.sub(r"-region-[A-Za-z]{2}(?=-|$)", "", value, flags=re.I)
    if "-session-" not in value:
        value += "-session-placeholder-sessTime-5-sessAuto-1"
    value = value.replace("-session-", f"-region-{region}-session-", 1)
    sticky = str(session_id or secrets.token_hex(5)).strip()
    value = re.sub(
        r"(-session-)[^-]+",
        lambda match: f"{match.group(1)}{sticky}",
        value,
        count=1,
        flags=re.I,
    )
    value = re.sub(
        r"(-sessTime-)\d+",
        lambda match: f"{match.group(1)}{max(5, min(180, int(session_minutes)))}",
        value,
        count=1,
        flags=re.I,
    )
    return value


def build_711proxy_url(
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    country: str,
    session_id: str = "",
    session_minutes: int = 180,
) -> str:
    regional_username = regional_711_username(
        username,
        country,
        session_id=session_id,
        session_minutes=session_minutes,
    )
    hostname = str(host or "").strip()
    if not hostname:
        raise ValueError("711Proxy host is required")
    return (
        f"http://{quote(regional_username, safe='-_.')}:{quote(str(password or ''), safe='')}"
        f"@{hostname}:{int(port)}"
    )
