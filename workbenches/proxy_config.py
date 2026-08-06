from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit


def _force_socks5h_proxy(value: str) -> str:
    """Mirror the frozen UPI adapter's proxy text normalization."""

    text = str(value or "").strip().strip('"\'`').rstrip(",;")
    if not text:
        return ""
    payload = text.split("://", 1)[1] if "://" in text else text
    if "@" not in payload:
        parts = payload.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            host, port, username = parts[0], parts[1], parts[2]
            password = ":".join(parts[3:])
            payload = f"{username}:{password}@{host}:{port}"
        elif len(parts) >= 4 and parts[-1].isdigit():
            username = parts[0]
            password = ":".join(parts[1:-2])
            host, port = parts[-2], parts[-1]
            payload = f"{username}:{password}@{host}:{port}"
    return f"socks5h://{payload}"


def normalize_proxy_lines(value: str) -> list[str]:
    """Canonical storage form: trim comments/duplicates without rewriting URLs."""

    seen: set[str] = set()
    result: list[str] = []
    for raw in str(value or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line in seen:
            continue
        seen.add(line)
        result.append(line)
    return result


def normalize_paypal_proxy_lines(value: str) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    text = str(value or "").replace("\\r\\n", "\n").replace("\\n", "\n")
    for raw in text.splitlines():
        line = raw.strip().strip('"\'`').rstrip(",;")
        if not line or line.startswith("#"):
            continue

        scheme = ""
        authority = line
        if "://" in line:
            scheme, authority = line.split("://", 1)
            scheme = f"{scheme.lower()}://"

        if "@" not in authority:
            parts = authority.split(":")
            if len(parts) >= 4 and parts[1].isdigit():
                host, port, username = parts[0], parts[1], parts[2]
                password = ":".join(parts[3:])
                authority = f"{username}:{password}@{host}:{port}"
            elif len(parts) >= 4 and parts[-1].isdigit():
                username = parts[0]
                password = ":".join(parts[1:-2])
                host, port = parts[-2], parts[-1]
                authority = f"{username}:{password}@{host}:{port}"

        normalized = f"{scheme}{authority}"
        parsed = urlsplit(normalized if scheme else f"socks5h://{normalized}")
        if not parsed.hostname:
            raise ValueError("proxy is missing a host")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("proxy has an invalid port") from exc
        if port is None:
            if ":" in normalized:
                raise ValueError("proxy is missing a port")
            if normalized.lower() in seen:
                continue
            result.append(normalized)
            seen.add(normalized.lower())
            continue

        key = normalized.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(normalized)
    return result


def normalized_paypal_proxy_pool(value: str) -> str:
    return "\n".join(normalize_paypal_proxy_lines(value))


def normalize_upi_proxy_lines(value: str) -> list[str]:
    """Runtime form matching the frozen UPI adapter exactly."""

    seen: set[str] = set()
    result: list[str] = []
    text = str(value or "").replace("\\r\\n", "\n").replace("\\n", "\n")
    for raw in text.splitlines():
        line = raw.strip().strip('"\'`').rstrip(",;")
        if not line or line.startswith("#"):
            continue
        proxy = _force_socks5h_proxy(line)
        parsed = urlsplit(proxy)
        if not parsed.hostname:
            raise ValueError("proxy is missing a host")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("proxy has an invalid port") from exc
        key = proxy.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(proxy)
    return result


def normalized_proxy_pool(value: str) -> str:
    return "\n".join(normalize_proxy_lines(value))


def normalized_upi_proxy_pool(value: str) -> str:
    return "\n".join(normalize_upi_proxy_lines(value))


def proxy_pool_fingerprint(value: str) -> str:
    normalized = normalized_upi_proxy_pool(value)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _non_negative_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return max(0, int(default))


def canonical_upi_config(config: dict) -> dict:
    data = dict(config or {})
    if "upi_inout_proxy_pool" in data:
        inout = str(data.get("upi_inout_proxy_pool") or "").strip()
    elif "upi_india_proxy_pool" in data:
        inout = str(data.get("upi_india_proxy_pool") or "").strip()
    else:
        old_checkout = normalize_proxy_lines(str(data.get("upi_checkout_proxy_pool") or ""))
        old_provider = normalize_proxy_lines(str(data.get("upi_provider_proxy_pool") or ""))
        inout = "\n".join(
            normalize_proxy_lines("\n".join([*old_checkout, *old_provider]))
        )
    if "upi_promotion_proxy_pool" in data:
        promotion = str(data.get("upi_promotion_proxy_pool") or "").strip()
    else:
        promotion = str(data.get("upi_middle_proxy_pool") or "").strip()
    data["upi_inout_proxy_pool"] = normalized_proxy_pool(inout)
    data["upi_promotion_proxy_pool"] = normalized_proxy_pool(promotion)
    for legacy_key in (
        "upi_india_proxy_pool",
        "upi_middle_proxy_pool",
        "upi_checkout_proxy_pool",
        "upi_provider_proxy_pool",
    ):
        data.pop(legacy_key, None)
    return data


def canonical_upi_pool_cursors(config: dict) -> dict[str, int]:
    """Translate the old three-stage cursor object to the two real UPI pools.

    The vendored Mode5 adapter reserves ``checkout`` and ``promotion`` only.
    ``provider`` is a compatibility alias of checkout and its historical
    cursor must not create a third active cursor.
    """

    data = dict(config or {})
    cursors = data.get("upi_proxy_cursors")
    if not isinstance(cursors, dict):
        cursors = {}
    channel = cursors.get("channel")
    if channel is None:
        channel = cursors.get("checkout")
    promotion = cursors.get("promotion")
    return {
        "channel": _non_negative_int(channel),
        "promotion": _non_negative_int(promotion),
    }


def expand_upi_engine_config(config: dict) -> dict:
    canonical = canonical_upi_config(config)
    channel = canonical.get("upi_inout_proxy_pool") or ""
    promotion = canonical.get("upi_promotion_proxy_pool") or ""
    return {
        **canonical,
        "upi_checkout_proxy_pool": channel,
        "upi_provider_proxy_pool": channel,
        "upi_promotion_proxy_pool": promotion,
        "reuse_checkout_for_provider": True,
    }
