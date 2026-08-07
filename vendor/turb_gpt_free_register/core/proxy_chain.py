# -*- coding: utf-8 -*-
"""Loopback relay that reaches an upstream HTTP/SOCKS5 proxy through Clash."""
from __future__ import annotations

import base64
import logging
import select
import socket
import struct
import threading
import requests
from urllib.parse import quote, unquote, urlsplit

from config.proxy import normalize_proxy_url


logger = logging.getLogger(__name__)

_PUBLIC_DNS_ENDPOINTS = (
    "https://dns.google/resolve",
    "https://cloudflare-dns.com/dns-query",
)


class ProxyChainError(RuntimeError):
    pass


class LocalProxyChain:
    """Expose an upstream HTTP/SOCKS5 proxy through a Clash HTTP/SOCKS5 hop."""

    def __init__(self, upstream_proxy: str, clash_proxy: str):
        self.upstream_proxy = normalize_proxy_url(upstream_proxy)
        self.clash_proxy = normalize_proxy_url(clash_proxy)
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self.local_url = ""

    def start(self) -> str:
        if self._server is not None:
            return self.local_url

        upstream = urlsplit(self.upstream_proxy)
        if upstream.scheme not in {"http", "socks5", "socks5h"}:
            raise ProxyChainError("The chained upstream proxy must use HTTP or SOCKS5")
        clash = urlsplit(self.clash_proxy)
        if clash.scheme not in {"http", "socks5", "socks5h"}:
            raise ProxyChainError("Clash chain entry must use http, socks5, or socks5h")

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(64)
        server.settimeout(0.5)
        self._server = server
        port = int(server.getsockname()[1])

        auth = ""
        if upstream.username is not None:
            username = unquote(upstream.username)
            password = unquote(upstream.password or "")
            auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        # The relay becomes protocol-transparent after Clash connects to the
        # provider gateway. Expose the loopback endpoint with the provider's
        # protocol so the browser sends the correct HTTP CONNECT or SOCKS5
        # handshake instead of silently speaking HTTP to a SOCKS server.
        local_scheme = upstream.scheme if upstream.scheme in {"socks5", "socks5h"} else "http"
        self.local_url = f"{local_scheme}://{auth}127.0.0.1:{port}"
        self._thread = threading.Thread(
            target=self._accept_loop,
            name=f"proxy-chain-{port}",
            daemon=True,
        )
        self._thread.start()
        return self.local_url

    def close(self) -> None:
        self._stop.set()
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
        for client in clients:
            try:
                client.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                client.close()
            except OSError:
                pass
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            server = self._server
            if server is None:
                return
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._clients_lock:
                self._clients.add(client)
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        remote: socket.socket | None = None
        try:
            remote = self._connect_upstream_through_clash()
            self._relay(client, remote)
        except (OSError, ProxyChainError) as exc:
            if not self._stop.is_set():
                logger.warning(
                    "[ProxyChain] 代理链连接/转发失败：%s: %s",
                    type(exc).__name__,
                    exc,
                )
        finally:
            with self._clients_lock:
                self._clients.discard(client)
                if remote is not None:
                    self._clients.discard(remote)
            for sock in (client, remote):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _connect_upstream_through_clash(self) -> socket.socket:
        upstream = urlsplit(self.upstream_proxy)
        clash = urlsplit(self.clash_proxy)
        gateway_host = self._resolve_gateway_host(upstream.hostname, upstream.port)
        remote = socket.create_connection((clash.hostname, clash.port), timeout=20)
        remote.settimeout(20)
        try:
            if clash.scheme in {"socks5", "socks5h"}:
                self._socks5_connect(remote, clash, gateway_host, upstream.port)
            else:
                self._http_connect(remote, clash, gateway_host, upstream.port)
        except Exception:
            remote.close()
            raise
        remote.settimeout(None)
        return remote

    @staticmethod
    def _resolve_gateway_host(host: str, port: int) -> str:
        """Resolve provider gateways before applying local proxy rules."""
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ipv4 = next((item[4][0] for item in addresses if item[0] == socket.AF_INET), "")
            return ipv4 or next((item[4][0] for item in addresses), host)
        except OSError:
            return host

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise ProxyChainError("Clash closed the connection during proxy negotiation")
            data.extend(chunk)
        return bytes(data)

    def _socks5_connect(self, remote: socket.socket, clash, host: str, port: int) -> None:
        methods = [0x00]
        if clash.username is not None:
            methods.append(0x02)
        remote.sendall(bytes([0x05, len(methods), *methods]))
        version, method = self._recv_exact(remote, 2)
        if version != 0x05 or method == 0xFF:
            raise ProxyChainError("Clash rejected SOCKS5 authentication methods")

        if method == 0x02:
            username = unquote(clash.username or "").encode("utf-8")
            password = unquote(clash.password or "").encode("utf-8")
            if len(username) > 255 or len(password) > 255:
                raise ProxyChainError("Clash SOCKS5 credentials are too long")
            remote.sendall(
                bytes([0x01, len(username)])
                + username
                + bytes([len(password)])
                + password
            )
            auth_version, status = self._recv_exact(remote, 2)
            if auth_version != 0x01 or status != 0x00:
                raise ProxyChainError("Clash SOCKS5 username/password authentication failed")
        elif method != 0x00:
            raise ProxyChainError(f"Unsupported Clash SOCKS5 authentication method: {method}")

        try:
            address = socket.inet_pton(socket.AF_INET, host)
            target = bytes([0x05, 0x01, 0x00, 0x01]) + address
        except OSError:
            try:
                address = socket.inet_pton(socket.AF_INET6, host)
                target = bytes([0x05, 0x01, 0x00, 0x04]) + address
            except OSError:
                encoded_host = host.encode("idna")
                if len(encoded_host) > 255:
                    raise ProxyChainError("Upstream proxy hostname is too long for SOCKS5")
                target = bytes([0x05, 0x01, 0x00, 0x03, len(encoded_host)]) + encoded_host
        remote.sendall(target + struct.pack("!H", port))

        version, status, _, address_type = self._recv_exact(remote, 4)
        if version != 0x05 or status != 0x00:
            raise ProxyChainError(f"Clash SOCKS5 connect failed with status 0x{status:02x}")
        if address_type == 0x01:
            address_size = 4
        elif address_type == 0x04:
            address_size = 16
        elif address_type == 0x03:
            address_size = self._recv_exact(remote, 1)[0]
        else:
            raise ProxyChainError(f"Invalid Clash SOCKS5 address type: {address_type}")
        self._recv_exact(remote, address_size + 2)

    def _http_connect(self, remote: socket.socket, clash, host: str, port: int) -> None:
        target = f"{host}:{port}"
        headers = [
            f"CONNECT {target} HTTP/1.1",
            f"Host: {target}",
            "Proxy-Connection: Keep-Alive",
        ]
        if clash.username is not None:
            credential = f"{unquote(clash.username)}:{unquote(clash.password or '')}".encode()
            headers.append("Proxy-Authorization: Basic " + base64.b64encode(credential).decode())
        remote.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))

        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = remote.recv(4096)
            if not chunk:
                raise ProxyChainError("Clash closed the connection before completing CONNECT")
            response.extend(chunk)
            if len(response) > 65536:
                raise ProxyChainError("Clash CONNECT response is too large")
        status_line = bytes(response).split(b"\r\n", 1)[0]
        parts = status_line.split(b" ", 2)
        if len(parts) < 2 or parts[1] != b"200":
            status = status_line.decode("latin-1", errors="replace")
            raise ProxyChainError(f"Clash CONNECT failed: {status}")

    def _relay(self, left: socket.socket, right: socket.socket) -> None:
        sockets = [left, right]
        with self._clients_lock:
            self._clients.add(right)
        while not self._stop.is_set():
            readable, _, exceptional = select.select(sockets, [], sockets, 0.5)
            if exceptional:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                target = right if source is left else left
                target.sendall(data)


class BrowserProxyChain(LocalProxyChain):
    """Expose an unauthenticated local HTTP proxy for Playwright.

    The browser always speaks HTTP CONNECT to this loopback endpoint. The
    bridge then reaches the configured provider HTTP/SOCKS5 proxy, optionally
    through Clash/Mihomo, and performs the provider-side negotiation itself.
    """

    def __init__(
        self,
        upstream_proxy: str,
        clash_proxy: str = "",
        *,
        bypass_clash_hosts: list[str] | tuple[str, ...] | None = None,
        bypass_source_ip: str = "",
        listen_host: str = "127.0.0.1",
        advertise_host: str = "",
    ):
        self.upstream_proxy = normalize_proxy_url(upstream_proxy) if upstream_proxy else ""
        self.clash_proxy = normalize_proxy_url(clash_proxy) if clash_proxy else ""
        self.bypass_clash_hosts = tuple(
            str(value or "").strip().lower().strip(".")
            for value in (bypass_clash_hosts or ())
            if str(value or "").strip().strip(".")
        )
        self.bypass_source_ip = str(bypass_source_ip or "").strip()
        self.listen_host = str(listen_host or "127.0.0.1").strip()
        self.advertise_host = str(advertise_host or self.listen_host).strip()
        self._server: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._traffic_lock = threading.Lock()
        self._bytes_up = 0
        self._bytes_down = 0
        self._traffic_by_host: dict[str, dict[str, int]] = {}
        self.local_url = ""

    def start(self) -> str:
        if self._server is not None:
            return self.local_url
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((self.listen_host, 0))
        server.listen(64)
        server.settimeout(0.5)
        self._server = server
        advertised = self.advertise_host
        if ":" in advertised and not advertised.startswith("["):
            advertised = f"[{advertised}]"
        self.local_url = f"http://{advertised}:{int(server.getsockname()[1])}"
        self._thread = threading.Thread(
            target=self._accept_loop,
            name=f"browser-proxy-chain-{server.getsockname()[1]}",
            daemon=True,
        )
        self._thread.start()
        return self.local_url

    def traffic_totals(self) -> dict[str, object]:
        with self._traffic_lock:
            up = int(self._bytes_up)
            down = int(self._bytes_down)
            by_host = {
                host: {
                    "uploaded": int(values.get("uploaded") or 0),
                    "downloaded": int(values.get("downloaded") or 0),
                    "total": int(values.get("uploaded") or 0) + int(values.get("downloaded") or 0),
                }
                for host, values in self._traffic_by_host.items()
            }
        return {"uploaded": up, "downloaded": down, "total": up + down, "by_host": by_host}

    def _record_traffic(self, host: str, *, uploaded: int = 0, downloaded: int = 0) -> None:
        key = str(host or "unknown").lower()
        with self._traffic_lock:
            self._bytes_up += max(0, int(uploaded or 0))
            self._bytes_down += max(0, int(downloaded or 0))
            values = self._traffic_by_host.setdefault(key, {"uploaded": 0, "downloaded": 0})
            values["uploaded"] += max(0, int(uploaded or 0))
            values["downloaded"] += max(0, int(downloaded or 0))

    @staticmethod
    def _read_http_head(client: socket.socket) -> bytes:
        data = bytearray()
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = client.recv(4096)
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)

    @staticmethod
    def _split_target(target: str, default_port: int) -> tuple[str, int]:
        text = str(target or "").strip()
        if text.startswith("[") and "]:" in text:
            host, port = text[1:].split("]:", 1)
            return host, int(port)
        if ":" in text:
            host, port = text.rsplit(":", 1)
            if port.isdigit():
                return host, int(port)
        return text, default_port

    @staticmethod
    def _plain_request_target(target: str, head: bytes) -> tuple[str, int, bytes]:
        parsed = urlsplit(target)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            lines = head.split(b"\r\n")
            parts = lines[0].decode("latin-1", errors="replace").split()
            if len(parts) >= 3:
                lines[0] = f"{parts[0]} {path} {parts[2]}".encode("latin-1")
            return parsed.hostname, port, b"\r\n".join(lines)

        host_value = ""
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"host:"):
                host_value = line.split(b":", 1)[1].strip().decode("latin-1")
                break
        host, port = BrowserProxyChain._split_target(host_value, 80)
        return host, port, head

    def _should_bypass_clash(self, host: str) -> bool:
        hostname = str(host or "").lower().rstrip(".")
        return any(
            hostname == suffix or hostname.endswith(f".{suffix}")
            for suffix in self.bypass_clash_hosts
        )

    @staticmethod
    def _resolve_public_gateway_hosts(host: str) -> list[str]:
        try:
            socket.inet_pton(socket.AF_INET, host)
            return [host]
        except OSError:
            pass

        errors = []
        for endpoint in _PUBLIC_DNS_ENDPOINTS:
            try:
                response = requests.get(
                    endpoint,
                    params={"name": host, "type": "A"},
                    headers={"Accept": "application/dns-json"},
                    timeout=8,
                )
                response.raise_for_status()
                payload = response.json()
                addresses = []
                for answer in payload.get("Answer") or []:
                    if int(answer.get("type") or 0) != 1:
                        continue
                    address = str(answer.get("data") or "").strip()
                    try:
                        socket.inet_pton(socket.AF_INET, address)
                    except OSError:
                        continue
                    if address not in addresses:
                        addresses.append(address)
                if addresses:
                    return addresses
                errors.append(f"{endpoint}: no A records")
            except Exception as exc:
                errors.append(f"{endpoint}: {type(exc).__name__}: {exc}")
        raise ProxyChainError(
            f"Public DNS lookup failed for {host}: {'; '.join(errors)}"
        )

    def _connect_direct_gateway(self, upstream) -> socket.socket:
        hosts = (
            self._resolve_public_gateway_hosts(upstream.hostname)
            if self._should_bypass_clash(upstream.hostname)
            else [upstream.hostname]
        )
        source_address = (self.bypass_source_ip, 0) if self.bypass_source_ip else None
        last_error = None
        for host in hosts:
            try:
                remote = socket.create_connection(
                    (host, upstream.port),
                    timeout=20,
                    source_address=source_address,
                )
                remote.settimeout(20)
                return remote
            except OSError as exc:
                last_error = exc
        raise ProxyChainError(
            f"Direct gateway connection failed for {upstream.hostname}:{upstream.port}: {last_error}"
        )

    def _connect_gateway(self, upstream) -> socket.socket:
        if not self.clash_proxy or self._should_bypass_clash(upstream.hostname):
            remote = self._connect_direct_gateway(upstream)
            remote.settimeout(20)
            return remote

        clash = urlsplit(self.clash_proxy)
        remote = socket.create_connection((clash.hostname, clash.port), timeout=20)
        remote.settimeout(20)
        if clash.scheme in {"socks5", "socks5h"}:
            self._socks5_connect(remote, clash, upstream.hostname, upstream.port)
        else:
            self._http_connect(remote, clash, upstream.hostname, upstream.port)
        return remote

    def _connect_target(self, host: str, port: int) -> socket.socket:
        if not self.upstream_proxy:
            return socket.create_connection((host, port), timeout=20)
        upstream = urlsplit(self.upstream_proxy)
        remote = self._connect_gateway(upstream)
        try:
            if upstream.scheme in {"socks5", "socks5h"}:
                self._socks5_connect(remote, upstream, host, port)
            else:
                self._http_connect(remote, upstream, host, port)
        except Exception:
            remote.close()
            raise
        remote.settimeout(None)
        return remote

    def _handle_client(self, client: socket.socket) -> None:
        remote: socket.socket | None = None
        try:
            client.settimeout(30)
            head = self._read_http_head(client)
            if not head:
                return
            first = head.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
            parts = first.split()
            if len(parts) < 3:
                return
            method, target = parts[0].upper(), parts[1]
            if method == "CONNECT":
                host, port = self._split_target(target, 443)
                remote = self._connect_target(host, port)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                host, port, rewritten = self._plain_request_target(target, head)
                remote = self._connect_target(host, port)
                remote.sendall(rewritten)
                self._record_traffic(host, uploaded=len(rewritten))
            with self._clients_lock:
                self._clients.add(remote)
            self._relay(client, remote, host)
        except (OSError, ProxyChainError, ValueError) as exc:
            if not self._stop.is_set():
                logger.warning("[BrowserProxyChain] 转发失败: %s: %s", type(exc).__name__, exc)
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
        finally:
            with self._clients_lock:
                self._clients.discard(client)
                if remote is not None:
                    self._clients.discard(remote)
            for sock in (client, remote):
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

    def _relay(self, left: socket.socket, right: socket.socket, host: str = "") -> None:
        sockets = [left, right]
        while not self._stop.is_set():
            readable, _, exceptional = select.select(sockets, [], sockets, 0.5)
            if exceptional:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                target = right if source is left else left
                target.sendall(data)
                if source is left:
                    self._record_traffic(host, uploaded=len(data))
                else:
                    self._record_traffic(host, downloaded=len(data))
