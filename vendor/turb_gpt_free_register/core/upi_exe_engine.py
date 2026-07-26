"""Compatibility adapter for the vendored Mode5 zero-INR UPI engine.

The payment state machine and multi-attempt policy live unchanged in
``core.upi_reference``. This module only translates the existing WebUI worker
contract to the reference command-line contract and maps its result back.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from config.proxy import normalize_proxy_url as _normalize_proxy_url

from .upi_reference import exploit_mode5_upi as reference_cli
from .upi_reference import mode5_minimal_equivalent as reference_mode5


REFERENCE_ATTEMPTS = 3
REFERENCE_APPROVE_WORKERS = 10
REFERENCE_POLL_SECONDS = 30
REFERENCE_PROMO_REGION = "BR"
REFERENCE_SOURCE_HASHES = {
    "mode5_minimal_equivalent.py": "130ac1ce92ea8fdcd4cb2c782ce4d6c38bdbf7d0f19175f8389e462849cb8e87",
    "exploit_mode5_upi.py": "14c7c4b943d1a4fd477b22b49c06ad67ef38c54c98ba5a618613eee6589e8e9d",
    "oaipay_recon/proxy10_bridge.py": "27f0244116ba96edff5f9d1757c38ee95c65d0c1eac50d7a9a6f104ee841d298",
}

LAST_UPI_DETAILS: dict[str, Any] = {}
DUMP_ALL = False
DUMP_ERRORS = False
DUMP_UPI = False

_ROOT = Path(__file__).resolve().parent.parent
_RUN_ROOT = _ROOT / ".run" / "upi_reference"
_CANCEL_CHECK: Callable[[], bool] | None = None


class OperationCancelledError(RuntimeError):
    pass


def log(message: str, prefix: str = "") -> None:
    print(f"{prefix}{message}" if prefix else str(message), flush=True)


def set_cancel_check(callback: Callable[[], bool] | None):
    global _CANCEL_CHECK
    previous = _CANCEL_CHECK
    _CANCEL_CHECK = callback
    return previous


def raise_if_cancelled() -> None:
    if _CANCEL_CHECK and _CANCEL_CHECK():
        raise OperationCancelledError("operation cancelled")


def normalize_access_token(raw: str) -> str:
    text = str(raw or "").strip()
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    if text.startswith("{"):
        try:
            return str(reference_mode5._token_from_json_obj(json.loads(text)) or "").strip()
        except (ValueError, TypeError):
            return ""
    return text.splitlines()[0].strip() if text else ""


def normalize_proxy_url(value: str | None) -> str:
    return _normalize_proxy_url(value)


def parse_proxy_text(value: str) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    for raw in str(value or "").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        normalized = normalize_proxy_url(line)
        if normalized and normalized not in seen:
            seen.add(normalized)
            proxies.append(normalized)
    return proxies


def proxy_for_region(proxy: str, region: str) -> str:
    return reference_mode5.force_proxy_region(normalize_proxy_url(proxy), region)


def proxy_region_country(proxy: str) -> str:
    return str(reference_mode5.proxy_region_tag(str(proxy or "")) or "").upper()


def rotate_proxy_session(proxy: str) -> str:
    return reference_mode5.refresh_proxy_session_id(normalize_proxy_url(proxy))


def save_preferred_proxies(
    checkout_proxy: str = "",
    provider_proxy: str = "",
    provider_key: str | None = None,
) -> None:
    del checkout_proxy, provider_proxy, provider_key


def _unique(*pools: list[str]) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for pool in pools:
        for proxy in pool:
            if proxy not in seen:
                seen.add(proxy)
                values.append(proxy)
    return values


class _LogStream:
    """Turn reference CLI stdout/stderr lines into the existing progress log."""

    encoding = "utf-8"

    def __init__(self, prefix: str = "") -> None:
        self.prefix = prefix
        self._local = threading.local()
        self._lock = threading.Lock()

    def write(self, data: str) -> int:
        text = str(data or "")
        if not text:
            return 0
        buffer = str(getattr(self._local, "buffer", "")) + text
        lines = buffer.split("\n")
        self._local.buffer = lines.pop()
        for line in lines:
            if line:
                raise_if_cancelled()
                with self._lock:
                    log(line, self.prefix)
        return len(text)

    def flush(self) -> None:
        buffer = str(getattr(self._local, "buffer", ""))
        if buffer:
            self._local.buffer = ""
            raise_if_cancelled()
            with self._lock:
                log(buffer, self.prefix)

    def isatty(self) -> bool:
        return False


@contextlib.contextmanager
def _reference_argv(arguments: list[str]):
    previous = list(sys.argv)
    sys.argv = [str(reference_cli.__file__), *arguments]
    try:
        yield
    finally:
        sys.argv = previous


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return dict(data) if isinstance(data, dict) else {}


def _reference_paths() -> tuple[Path, Path, Path, Path]:
    run_dir = _RUN_ROOT / uuid.uuid4().hex
    run_dir.mkdir(parents=True, exist_ok=True)
    return (
        run_dir,
        run_dir / "access_token.txt",
        run_dir / "in_proxies.txt",
        run_dir / "br_proxies.txt",
    )


def _result_error(summary: dict[str, Any], return_code: int) -> str:
    accounts = summary.get("accounts") if isinstance(summary.get("accounts"), list) else []
    account = accounts[0] if accounts and isinstance(accounts[0], dict) else {}
    return str(
        account.get("error")
        or summary.get("last_error")
        or f"reference Mode5 exited with code {return_code}"
    )


def run(
    access_token: str,
    session_token: str = "",
    *,
    checkout_proxy_pool: str | None = None,
    promotion_proxy_pool: str | None = None,
    provider_proxy_pool: str | None = None,
    promotion_region: str | None = None,
) -> str:
    del session_token
    raise_if_cancelled()
    token = normalize_access_token(access_token)
    if not token:
        raise ValueError("access_token is empty")

    checkout_pool = parse_proxy_text(
        os.environ.get("PP_CHECKOUT_PROXIES", "")
        if checkout_proxy_pool is None
        else checkout_proxy_pool
    )
    provider_pool = parse_proxy_text(
        os.environ.get("PP_PROVIDER_PROXIES", "")
        if provider_proxy_pool is None
        else provider_proxy_pool
    )
    promotion_pool = parse_proxy_text(
        os.environ.get("PP_UPI_PROMOTION_PROXIES", "")
        if promotion_proxy_pool is None
        else promotion_proxy_pool
    )
    in_pool = _unique(checkout_pool, provider_pool)
    if not in_pool:
        raise ValueError("reference Mode5 requires an IN proxy pool")
    if not promotion_pool:
        raise ValueError("reference Mode5 requires a BR promotion proxy pool")

    run_dir, token_path, in_path, br_path = _reference_paths()
    token_path.write_text(token + "\n", encoding="utf-8")
    in_path.write_text("\n".join(in_pool) + "\n", encoding="utf-8")
    br_path.write_text("\n".join(promotion_pool) + "\n", encoding="utf-8")

    promo_region = str(
        promotion_region
        if promotion_region is not None
        else os.environ.get("PP_UPI_REFERENCE_PROMO_REGION") or REFERENCE_PROMO_REGION
    ).strip().upper()
    if promo_region not in {"BR", "JP", "VN"}:
        promo_region = REFERENCE_PROMO_REGION
    arguments = [
        "--token-file", str(token_path),
        "--in-proxies", str(in_path),
        "--br-proxies", str(br_path),
        "--out-dir", str(run_dir),
        "--in-index", "0",
        "--br-index", "0",
        "--attempts", str(REFERENCE_ATTEMPTS),
        "--approve-workers", str(REFERENCE_APPROVE_WORKERS),
        "--poll-seconds", str(REFERENCE_POLL_SECONDS),
        "--promo-region", promo_region,
    ]
    stdout = _LogStream()
    stderr = _LogStream("[stderr] ")
    with _reference_argv(arguments), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        return_code = int(reference_cli.main())
    stdout.flush()
    stderr.flush()

    summary = _read_json(run_dir / "exploit_result.json")
    result = summary.get("result") if isinstance(summary.get("result"), dict) else {}
    accounts = summary.get("accounts") if isinstance(summary.get("accounts"), list) else []
    account = accounts[0] if accounts and isinstance(accounts[0], dict) else {}
    attempt_dir = Path(str(account.get("out_dir") or ""))
    billing_profile = _read_json(attempt_dir / "00_generated_profile.json") if attempt_dir else {}
    upi_url = str(summary.get("final_upi_link") or result.get("final_upi_link") or "").strip()

    LAST_UPI_DETAILS.clear()
    LAST_UPI_DETAILS.update({
        "upi_url": upi_url,
        "qr_svg": "",
        "qr_png": "",
        "qr_expires_at": "",
        "confirmation_mode": "reference_mode5_protocol",
        "promotion_proxy_country": promo_region,
        "billing_profile": billing_profile,
        "amount": result.get("checkout_amount_minor"),
        "amount_source": "reference_mode5.checkout_amount_minor",
        "attempts_used": int(account.get("try_n") or 0),
        "approve_attempt": len(result.get("openai_approve_states") or []),
        "stage": str(result.get("stage") or account.get("status") or ""),
        "reference_run_dir": str(run_dir),
        "reference_summary": summary,
    })
    if return_code != 0 or not reference_cli.UPI_RE.match(upi_url):
        raise RuntimeError(_result_error(summary, return_code))
    return upi_url


__all__ = [
    "DUMP_ALL",
    "DUMP_ERRORS",
    "DUMP_UPI",
    "LAST_UPI_DETAILS",
    "OperationCancelledError",
    "REFERENCE_APPROVE_WORKERS",
    "REFERENCE_ATTEMPTS",
    "REFERENCE_POLL_SECONDS",
    "REFERENCE_SOURCE_HASHES",
    "log",
    "normalize_access_token",
    "normalize_proxy_url",
    "parse_proxy_text",
    "proxy_for_region",
    "proxy_region_country",
    "raise_if_cancelled",
    "rotate_proxy_session",
    "run",
    "save_preferred_proxies",
    "set_cancel_check",
]
