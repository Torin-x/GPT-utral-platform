#!/usr/bin/env python3
"""
Local CONNECT bridge for proxy pools that only accept HTTP/1.0 CONNECT.

Client side:
  curl/requests/curl_cffi -> http://127.0.0.1:<local_port>

Upstream side:
  CONNECT target:443 HTTP/1.0
  Proxy-Authorization: Basic ...

This is intentionally small and CTF-oriented. It supports CONNECT tunnelling
only, which is enough for HTTPS OpenAI/Stripe replay while preserving the
client's TLS fingerprint end-to-end.
"""

from __future__ import annotations

import argparse
import base64
import os
import select
import socket
import socketserver
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class UpstreamProxy:
    host: str
    port: int
    username: str
    password: str

    @classmethod
    def parse(cls, raw: str) -> "UpstreamProxy":
        raw = raw.strip()
        if "://" in raw:
            raw = raw.split("://", 1)[1]
        if "@" in raw:
            auth, hp = raw.rsplit("@", 1)
            username, password = auth.split(":", 1)
            host, port = hp.rsplit(":", 1)
            return cls(host, int(port), username, password)
        parts = raw.split(":", 3)
        if len(parts) != 4:
            raise ValueError("proxy must be host:port:user:pass or user:pass@host:port")
        return cls(parts[0], int(parts[1]), parts[2], parts[3])


def first_proxy_from_file(path: str | Path) -> UpstreamProxy:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return UpstreamProxy.parse(line)
    raise ValueError(f"no proxy line in {path}")


def autodetect_proxy_file(prefix: str) -> Path:
    candidates = [p for p in Path(".").iterdir() if p.is_file() and p.name.upper().startswith(prefix.upper())]
    if not candidates:
        raise FileNotFoundError(f"no proxy file starting with {prefix}")
    return sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0]


class BridgeHandler(socketserver.BaseRequestHandler):
    upstream: UpstreamProxy

    @staticmethod
    def _read_response_headers(sock: socket.socket, limit: int = 4096) -> bytes:
        response = b""
        while b"\r\n\r\n" not in response and len(response) < limit:
            chunk = sock.recv(1)
            if not chunk:
                break
            response += chunk
        return response

    def _connect_upstream(self) -> socket.socket:
        outer_raw = os.environ.get("PROXY10_OUTER_PROXY", "").strip()
        if not outer_raw:
            return socket.create_connection((self.upstream.host, self.upstream.port), timeout=30)

        outer_url = outer_raw if "://" in outer_raw else "http://" + outer_raw
        parsed = urlsplit(outer_url)
        if parsed.scheme.lower() != "http" or not parsed.hostname:
            raise ValueError("PROXY10_OUTER_PROXY must be an HTTP proxy URL")

        outer_sock = socket.create_connection((parsed.hostname, parsed.port or 80), timeout=30)
        try:
            target = f"{self.upstream.host}:{self.upstream.port}"
            headers = [
                f"CONNECT {target} HTTP/1.1",
                f"Host: {target}",
            ]
            if parsed.username is not None:
                username = unquote(parsed.username)
                password = unquote(parsed.password or "")
                token = base64.b64encode(f"{username}:{password}".encode()).decode()
                headers.append(f"Proxy-Authorization: Basic {token}")
            outer_sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode())
            outer_sock.settimeout(30)
            response = self._read_response_headers(outer_sock)
            status = response.split(b"\r\n", 1)[0]
            if b" 200 " not in status and not status.endswith(b" 200"):
                detail = status.decode("iso-8859-1", errors="replace") or "empty response"
                raise OSError(f"outer proxy CONNECT failed: {detail}")
            return outer_sock
        except Exception:
            outer_sock.close()
            raise

    def _read_headers(self) -> bytes:
        data = b""
        self.request.settimeout(20)
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = self.request.recv(4096)
            if not chunk:
                break
            data += chunk
        return data

    def handle(self) -> None:
        client = self.request
        upstream_sock = None
        try:
            data = self._read_headers()
            if not data:
                return
            header = data.decode("iso-8859-1", errors="replace")
            first = header.split("\r\n", 1)[0]
            parts = first.split()
            if len(parts) < 3 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\nCONNECT only")
                return
            target = parts[1]
            if ":" not in target:
                target += ":443"

            upstream_sock = self._connect_upstream()
            token = base64.b64encode(f"{self.upstream.username}:{self.upstream.password}".encode()).decode()
            connect = (
                f"CONNECT {target} HTTP/1.0\r\n"
                f"Proxy-Authorization: Basic {token}\r\n"
                "\r\n"
            ).encode()
            upstream_sock.sendall(connect)
            upstream_sock.settimeout(30)
            response = self._read_response_headers(upstream_sock)
            status = response.split(b"\r\n", 1)[0]
            if b" 200 " not in status and not status.endswith(b" 200"):
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n" + status)
                return

            client.sendall(b"HTTP/1.1 200 Connection Established\r\nProxy-Agent: proxy10-bridge\r\n\r\n")
            self._relay(client, upstream_sock)
        except Exception as exc:
            try:
                client.sendall(f"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n{type(exc).__name__}: {exc}".encode())
            except Exception:
                pass
        finally:
            if upstream_sock:
                try:
                    upstream_sock.close()
                except Exception:
                    pass

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> None:
        a.setblocking(False)
        b.setblocking(False)
        sockets = [a, b]
        while True:
            readable, _, exceptional = select.select(sockets, [], sockets, 120)
            if exceptional or not readable:
                break
            for src in readable:
                dst = b if src is a else a
                try:
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
                except BlockingIOError:
                    continue
                except OSError:
                    return


class ThreadingTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(local_host: str, local_port: int, upstream: UpstreamProxy) -> None:
    class Handler(BridgeHandler):
        pass

    Handler.upstream = upstream
    with ThreadingTCPServer((local_host, local_port), Handler) as server:
        bound_host, bound_port = server.server_address
        print(f"proxy10 bridge listening on http://{bound_host}:{bound_port}", flush=True)
        print(f"upstream {upstream.host}:{upstream.port}:***:***", flush=True)
        server.serve_forever()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-host", default="127.0.0.1")
    ap.add_argument("--listen-port", type=int, default=18080)
    ap.add_argument("--proxy-file", default="")
    ap.add_argument("--prefix", default="IN")
    args = ap.parse_args()
    proxy_file = Path(args.proxy_file) if args.proxy_file else autodetect_proxy_file(args.prefix)
    upstream = first_proxy_from_file(proxy_file)
    serve(args.listen_host, args.listen_port, upstream)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
