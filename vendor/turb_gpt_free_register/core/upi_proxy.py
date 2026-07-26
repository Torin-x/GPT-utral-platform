"""Local relay helpers for the UPI engine's staged proxy pools."""

from __future__ import annotations

import base64
import random
import re
import socket
import uuid
from contextlib import ExitStack
from typing import Callable
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

from .pix_trial import ProxyChainServer, normalize_proxy_url


LogFn = Callable[[str], None]
_SOCKS_SCHEMES = {"socks", "socks5", "socks5h"}
_SESSION_MARKER = re.compile(
    r"(?i)(region-[a-z]{2}(?:-[a-z0-9]+)*-sid-)([^:@/?#-]+)(-t-\d+)"
)
_KOOKEEY_PASSWORD_SESSION = re.compile(
    r"^(?P<base>.+?)-(?P<country>[A-Za-z]{2})-(?P<session>\d{6,16})$"
)


def _numeric_session_id(value: str = "") -> str:
    """Return an eight-digit session id accepted by password-style gateways."""
    digits = "".join(character for character in str(value or "") if character.isdigit())
    if len(digits) >= 8:
        return digits[-8:]
    if digits:
        return digits.zfill(8)
    return str(uuid.uuid4().int)[-8:].zfill(8)


def replace_proxy_session(proxy_url: str, session_id: str = "") -> str:
    """Rotate both region/sid and Kookeey password-style proxy sessions."""
    proxy = normalize_proxy_url(proxy_url)
    if not proxy:
        return ""

    marker_session = str(session_id or uuid.uuid4().hex[:10])
    updated, count = _SESSION_MARKER.subn(
        lambda match: f"{match.group(1)}{marker_session}{match.group(3)}",
        proxy,
        count=1,
    )
    if count:
        return updated

    parsed = urlsplit(proxy)
    password = unquote(parsed.password or "")
    password_match = _KOOKEEY_PASSWORD_SESSION.fullmatch(password)
    if password_match is None:
        return proxy

    new_password = (
        f"{password_match.group('base')}-{password_match.group('country')}-"
        f"{_numeric_session_id(marker_session)}"
    )
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    username = unquote(parsed.username or "")
    auth = username
    if parsed.password is not None:
        from urllib.parse import quote

        auth = f"{quote(username, safe='-._~')}:{quote(new_password, safe='-._~')}"
    return urlunsplit((parsed.scheme, f"{auth}@{host}", parsed.path, parsed.query, parsed.fragment))


def force_socks5h_proxy(value: str) -> str:
    """Normalize a UPI upstream proxy and force remote DNS through SOCKS5."""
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


def parse_proxy_lines(value: str) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    for raw_line in str(value or "").replace("\\r\\n", "\n").replace("\\n", "\n").splitlines():
        line = raw_line.strip().strip('"\'`').rstrip(",;")
        if not line or line.startswith("#"):
            continue
        proxy = force_socks5h_proxy(line)
        parsed = urlsplit(proxy)
        if not parsed.hostname:
            raise ValueError("proxy is missing a host")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("proxy has an invalid port") from exc
        key = proxy.lower()
        if key not in seen:
            seen.add(key)
            proxies.append(proxy)
    return proxies


def normalize_proxy_pool_text(value: str) -> str:
    return "\n".join(parse_proxy_lines(value))


def infer_country(proxy_url: str, default: str) -> str:
    match = re.search(
        r"(?i)(?:region|country)[-_=:]?([a-z]{2})(?=[-:@;&/?]|$)",
        str(proxy_url or ""),
    )
    country = match.group(1).upper() if match else str(default or "IN").upper()
    return country if re.fullmatch(r"[A-Z]{2}", country) else "IN"


def fresh_proxy_session(proxy_url: str) -> str:
    return replace_proxy_session(proxy_url)


def relay_alias(relay_url: str, country: str) -> str:
    parsed = urlsplit(normalize_proxy_url(relay_url))
    if not parsed.hostname:
        return normalize_proxy_url(relay_url)
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    marker = f"region-{infer_country('', country)}-sid-{_numeric_session_id()}-t-120"
    # The reference HTTP/1.0 bridge requires user:password credentials even
    # though the local relay only uses the username as a session alias.
    return urlunsplit(
        (
            parsed.scheme or "http",
            f"{marker}:relay@{host}",
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


class UpiProxyChainServer(ProxyChainServer):
    """HTTP relay that can chain through an HTTP first hop and SOCKS5 upstream."""

    def _handle_client(self, client: socket.socket) -> None:
        upstream = None
        self._track(client)
        try:
            client.settimeout(30)
            head = self._read_http_head(client)
            if not head:
                return
            first_line = head.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
            parts = first_line.split()
            if len(parts) < 3:
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]
            alias_username = self._inbound_proxy_username(head)
            if method == "CONNECT":
                upstream = self._open_chain_to_target(target, alias_username)
                self._track(upstream)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self._relay(client, upstream)
                return
            rewritten = self._rewrite_plain_request(head, method, target, version)
            upstream = self._open_chain_to_target(
                self._target_from_plain_request(method, target, head),
                alias_username,
            )
            self._track(upstream)
            upstream.sendall(rewritten)
            self._relay(client, upstream)
        except Exception as exc:
            detail = str(exc).strip()
            suffix = f": {detail}" if detail else ""
            self.log(f"UPI proxy relay failed: {type(exc).__name__}{suffix}")
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            except Exception:
                pass
        finally:
            self._untrack(client)
            if upstream:
                self._untrack(upstream)
            try:
                client.close()
            except Exception:
                pass

    @staticmethod
    def _inbound_proxy_username(head: bytes) -> str:
        for line in head.split(b"\r\n"):
            if not line.lower().startswith(b"proxy-authorization:"):
                continue
            value = line.split(b":", 1)[1].strip().decode("latin1", errors="replace")
            scheme, _, token = value.partition(" ")
            if scheme.lower() != "basic" or not token:
                return ""
            try:
                credentials = base64.b64decode(token).decode("utf-8", errors="replace")
            except Exception:
                return ""
            return credentials.split(":", 1)[0]
        return ""

    def _dynamic_proxy_for_alias(self, alias_username: str) -> str:
        with self.lock:
            dynamic_proxy = self.dynamic_proxy
        alias_match = _SESSION_MARKER.search(unquote(str(alias_username or "")))
        if not dynamic_proxy or alias_match is None:
            return dynamic_proxy
        alias_sid = alias_match.group(2)
        return replace_proxy_session(dynamic_proxy, alias_sid)

    def _open_chain_to_target(self, target: str, alias_username: str = "") -> socket.socket:
        with self.lock:
            local_proxy = self.local_proxy
        dynamic_proxy = self._dynamic_proxy_for_alias(alias_username)
        dynamic_scheme = urlparse(dynamic_proxy).scheme.lower() if dynamic_proxy else ""
        if local_proxy:
            sock = self._connect_proxy(local_proxy)
            # Resolve provider gateways before passing them to a rule-based
            # local proxy. A hostname such as *.cn can otherwise be routed
            # DIRECT even when the gateway itself is hosted overseas.
            self._send_connect(
                sock,
                self._proxy_connect_target(dynamic_proxy, resolve_host=True)
                if dynamic_proxy
                else target,
            )
            if dynamic_proxy:
                if dynamic_scheme in _SOCKS_SCHEMES:
                    self._send_socks5_connect(sock, dynamic_proxy, target)
                else:
                    self._send_connect(sock, target, proxy_url=dynamic_proxy)
            return sock
        if dynamic_proxy:
            if dynamic_scheme in _SOCKS_SCHEMES:
                sock = self._connect_proxy_tcp(dynamic_proxy)
                self._send_socks5_connect(sock, dynamic_proxy, target)
                return sock
            sock = self._connect_proxy(dynamic_proxy)
            self._send_connect(sock, target, proxy_url=dynamic_proxy)
            return sock
        host, port = self._split_host_port(target, 80)
        return socket.create_connection((host, port), timeout=30)

    @staticmethod
    def _connect_proxy_tcp(proxy_url: str) -> socket.socket:
        parsed = urlparse(proxy_url)
        if not parsed.hostname:
            raise RuntimeError("proxy is missing a host")
        return socket.create_connection((parsed.hostname, parsed.port or 1080), timeout=30)

    @staticmethod
    def _proxy_connect_target(proxy_url: str, *, resolve_host: bool = False) -> str:
        parsed = urlparse(proxy_url)
        if not parsed.hostname:
            raise RuntimeError("dynamic proxy is missing a host")
        default_port = 1080 if parsed.scheme.lower() in _SOCKS_SCHEMES else 443 if parsed.scheme == "https" else 80
        port = parsed.port or default_port
        host = parsed.hostname
        if resolve_host:
            try:
                addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                ipv4 = next(
                    (item[4][0] for item in addresses if item[0] == socket.AF_INET),
                    "",
                )
                host = ipv4 or next((item[4][0] for item in addresses), host)
            except OSError:
                pass
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{host}:{port}"

    def _send_socks5_connect(self, sock: socket.socket, proxy_url: str, target: str) -> None:
        parsed = urlparse(proxy_url)
        username = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        sock.sendall(b"\x05\x01\x02" if username else b"\x05\x01\x00")
        response = self._recv_exact(sock, 2)
        if len(response) != 2 or response[0] != 5 or response[1] == 0xFF:
            response_hex = response.hex() or "empty"
            raise RuntimeError(f"SOCKS5 handshake failed (response={response_hex})")
        if response[1] == 0x02:
            user_bytes = username.encode("utf-8")
            pass_bytes = password.encode("utf-8")
            if len(user_bytes) > 255 or len(pass_bytes) > 255:
                raise RuntimeError("SOCKS5 credentials are too long")
            sock.sendall(b"\x01" + bytes([len(user_bytes)]) + user_bytes + bytes([len(pass_bytes)]) + pass_bytes)
            auth_response = self._recv_exact(sock, 2)
            if len(auth_response) != 2 or auth_response[1] != 0:
                raise RuntimeError("SOCKS5 authentication failed")
        elif response[1] != 0x00:
            raise RuntimeError("SOCKS5 proxy selected an unsupported authentication method")

        host, port = self._split_host_port(target, 443)
        try:
            address = socket.inet_pton(socket.AF_INET, host)
            request = b"\x05\x01\x00\x01" + address
        except OSError:
            try:
                address = socket.inet_pton(socket.AF_INET6, host)
                request = b"\x05\x01\x00\x04" + address
            except OSError:
                host_bytes = host.encode("idna")
                if len(host_bytes) > 255:
                    raise RuntimeError("SOCKS5 target hostname is too long")
                request = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes
        sock.sendall(request + int(port).to_bytes(2, "big"))
        header = self._recv_exact(sock, 4)
        if len(header) != 4 or header[0] != 5 or header[1] != 0:
            raise RuntimeError("SOCKS5 connect failed")
        address_size = {1: 4, 4: 16}.get(header[3])
        if header[3] == 3:
            address_size = self._recv_exact(sock, 1)[0]
        if address_size is None:
            raise RuntimeError("SOCKS5 returned an invalid address type")
        self._recv_exact(sock, address_size)
        self._recv_exact(sock, 2)

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                break
            data += chunk
        return data


def chained_proxy_pool(
    raw_pool: str,
    local_proxy: str,
    label: str,
    stack: ExitStack,
    *,
    default_country: str,
    log: LogFn,
    limit: int = 5,
    mapping_out: dict[str, str] | None = None,
    preferred_proxies: list[str] | None = None,
    preserve_preferred_sessions: bool = False,
) -> str:
    proxies = parse_proxy_lines(raw_pool)
    preferred = [proxy for proxy in (preferred_proxies or []) if proxy in proxies]
    preferred_set = set(preferred)
    remainder = [proxy for proxy in proxies if proxy not in preferred]
    random.shuffle(remainder)
    proxies = preferred + remainder
    selected = proxies[: max(1, int(limit))]
    if not local_proxy:
        return "\n".join(selected)
    chained: list[str] = []
    for proxy in selected:
        upstream = (
            proxy
            if preserve_preferred_sessions and proxy in preferred_set
            else fresh_proxy_session(proxy)
        )
        chain = stack.enter_context(UpiProxyChainServer(local_proxy, upstream, log))
        alias = relay_alias(chain.url or local_proxy, infer_country(upstream, default_country))
        chained.append(alias)
        if mapping_out is not None:
            parsed = urlsplit(alias)
            if parsed.hostname and parsed.port:
                mapping_out[f"{parsed.hostname}:{parsed.port}"] = upstream
    log(f"{label} 代理链已就绪：{len(chained)}/{len(proxies)} 个节点")
    return "\n".join(chained)
