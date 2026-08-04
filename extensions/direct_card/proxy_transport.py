from __future__ import annotations

import ipaddress
from contextlib import contextmanager
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from vendor.turb_gpt_free_register.core.kakao_extract import (
    close_proxy_bridge,
    start_chained_proxy_bridge,
)
from vendor.turb_gpt_free_register.core.kakao_proxy_bridge import (
    local_proxy_is_listening,
    normalize_outer_proxy,
)


def _is_loopback_proxy(proxy: str) -> bool:
    parsed = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    host = str(parsed.hostname or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _resolve_outer_proxy(value: str) -> str:
    configured = str(value or "").strip()
    if not configured:
        return ""
    resolved = normalize_outer_proxy(configured)
    if not resolved or not local_proxy_is_listening(resolved):
        raise RuntimeError("通用代理未监听，请检查设置中的完整代理 URL")
    return resolved


def _start_http1_bridge(
    proxy: str,
    outer_proxy: str,
    logger: Callable[[str], None],
) -> tuple[Any, str]:
    server, runtime_proxy = start_chained_proxy_bridge(proxy, outer_proxy)
    logger("远端代理已通过韩国提链兼容 CONNECT 桥接")
    return server, runtime_proxy


@contextmanager
def routed_proxy(
    proxy: str,
    *,
    outer_proxy: str = "",
    logger: Callable[[str], None] = lambda _message: None,
) -> Iterator[str]:
    normalized = str(proxy or "").strip()
    if not normalized:
        yield ""
        return
    resolved_outer = _resolve_outer_proxy(outer_proxy)
    if not resolved_outer or _is_loopback_proxy(normalized) or normalized == resolved_outer:
        yield normalized
        return
    server = None
    try:
        server, runtime_proxy = _start_http1_bridge(
            normalized,
            resolved_outer,
            logger,
        )
        yield runtime_proxy
    finally:
        close_proxy_bridge(server)
