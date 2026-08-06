#!/usr/bin/env python3
"""PayPal 全球轮转独立源码包启动器。"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import webbrowser


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _port_is_free(host: str, port: int) -> bool:
    bind_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((bind_host, port))
        except OSError:
            return False
    return True


def _choose_port(host: str, preferred: int) -> int:
    if _port_is_free(host, preferred):
        return preferred
    for port in range(preferred + 1, preferred + 101):
        if _port_is_free(host, port):
            print(f"[launcher] 端口 {preferred} 已占用，自动使用 {port}")
            return port
    raise RuntimeError("连续 101 个端口均被占用，请用 --port 指定其它端口。")


def _self_check() -> int:
    from app import app

    client = app.test_client()
    checks = {
        "/": client.get("/").status_code,
        "/api/health": client.get("/api/health").status_code,
        "/api/payment-modes": client.get("/api/payment-modes").status_code,
    }
    failed = {path: code for path, code in checks.items() if code != 200}
    if failed:
        print(f"[check] 失败: {failed}", file=sys.stderr)
        return 1
    print("[check] UI、健康检查、支付模式接口均正常。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PayPal 全球轮转源码包启动器")
    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=_int_env("PORT", 5088))
    parser.add_argument("--no-browser", action="store_true", help="启动时不自动打开浏览器")
    parser.add_argument("--check", action="store_true", help="执行本地自检后退出")
    args = parser.parse_args()

    if args.check:
        return _self_check()

    from app import app

    port = _choose_port(args.host, args.port)
    browser_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    url = f"http://{browser_host}:{port}"
    print(f"[launcher] PayPal 全球轮转已启动：{url}")
    print("[launcher] 按 Ctrl+C 停止。")
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open_new_tab(url)).start()
    app.run(host=args.host, port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
