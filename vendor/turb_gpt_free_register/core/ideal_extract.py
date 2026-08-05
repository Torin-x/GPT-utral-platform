from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import kakao_extract


VENDOR_ROOT = Path(__file__).resolve().parent.parent
RUST_ROOT = VENDOR_ROOT / "ideal_link_extractor_rust"
RUN_ROOT = VENDOR_ROOT / ".run" / "ideal"
NO_DISCOUNT_MARKER = "amount policy failed after vn promotion update"
NO_IDEAL_MARKER = "does not offer ideal"
INVALID_PROMOTION_MARKER = "invalid_promotion"
MATERIALIZATION_FAILURE_MARKERS = (
    "setup_intent.last_setup_error",
    "setup_attempt_failed",
    "generic_decline",
)
NON_RETRYABLE_MARKERS = (
    "access token",
    "token_invalidated",
    "authentication token has been invalidated",
    "account_deactivated",
    "account has been deleted or deactivated",
    "token expired",
    "unknown parameter: mandate_data",
)


@dataclass(slots=True)
class IdealExtractError(RuntimeError):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message

    @property
    def error_code(self) -> str:
        return self.code


def _binary_path() -> Path:
    configured = str(os.environ.get("IDEAL_EXTRACTOR_BIN") or "").strip()
    candidates = [
        Path(configured) if configured else None,
        RUST_ROOT / "bin" / "ideal-link-extractor-rust.exe",
        RUST_ROOT / "bin" / "ideal-link-extractor-rust",
        RUST_ROOT / "target" / "release" / "ideal-link-extractor-rust.exe",
        RUST_ROOT / "target" / "release" / "ideal-link-extractor-rust",
    ]
    for candidate in candidates:
        if candidate is not None and candidate.is_file():
            return candidate.resolve()
    raise IdealExtractError(
        "ideal_binary_missing",
        f"iDEAL extractor binary is missing under {RUST_ROOT}",
    )


def _proxy_lines(value: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in str(value or "").splitlines():
        proxy = kakao_extract.normalize_proxy_url(raw)
        if not proxy or proxy in seen:
            continue
        seen.add(proxy)
        result.append(proxy)
    return result


def _proxy_id(value: str) -> str:
    normalized = kakao_extract.normalize_proxy_url(value)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:10]


def rust_runtime_env(
    approve_workers: int,
    approve_attempts: int,
    poll_seconds: int,
) -> dict[str, str]:
    return {
        **os.environ,
        "RUST_LOG": os.environ.get("RUST_LOG") or "info",
        "IDEAL_APPROVE_WORKERS": str(max(1, min(int(approve_workers), 16))),
        "IDEAL_APPROVE_ATTEMPTS": str(max(1, min(int(approve_attempts), 32))),
        "IDEAL_POLL_SECONDS": str(max(1, min(int(poll_seconds), 300))),
    }


def _stage_from_line(line: str) -> str:
    lowered = line.lower()
    if "vn promotion" in lowered or "checkout/update" in lowered:
        return "promotion"
    if "stripe" in lowered or "payment_method" in lowered:
        return "provider"
    if "approve" in lowered or "redirect" in lowered:
        return "approval"
    if "saved" in lowered or "long_url=" in lowered:
        return "saving"
    return "checkout"


def _terminate(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        process.terminate()
        process.wait(timeout=5)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def _read_payload(path: Path, output: list[str]) -> dict[str, Any]:
    if path.is_file():
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                return value
        except (OSError, json.JSONDecodeError):
            pass
    for line in reversed(output):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _pick_link(payload: dict[str, Any]) -> str:
    for key in (
        "final_ideal_link",
        "long_url",
        "provider_redirect_url",
        "stripe_redirect_url",
    ):
        value = str(payload.get(key) or "").strip()
        if value.startswith(("http://", "https://")) and "chatgpt.com" not in value:
            return value
    return ""


def _run_once(
    *,
    token: str,
    nl_proxy: str,
    vn_proxy: str,
    timeout: int,
    approve_workers: int,
    approve_attempts: int,
    poll_seconds: int,
    outer_proxy: str,
    run_item_id: int,
    attempt: int,
    progress: Callable[[str, str], None],
    should_cancel: Callable[[], bool],
) -> dict[str, Any]:
    binary = _binary_path()
    attempt_dir = RUN_ROOT / str(run_item_id or 0) / f"{int(time.time())}-{attempt}-{uuid.uuid4().hex[:8]}"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    token_file = attempt_dir / "access-token.txt"
    output_file = attempt_dir / "result.json"
    token_file.write_text(token.strip() + "\n", encoding="utf-8")

    bridge_servers: list[Any] = []
    request_nl = nl_proxy
    request_vn = vn_proxy
    try:
        if outer_proxy:
            nl_server, request_nl = kakao_extract.start_chained_proxy_bridge(
                nl_proxy, outer_proxy
            )
            bridge_servers.append(nl_server)
            vn_server, request_vn = kakao_extract.start_chained_proxy_bridge(
                vn_proxy, outer_proxy
            )
            bridge_servers.append(vn_server)

        command = [
            str(binary),
            "extract",
            "--access-token-file",
            str(token_file),
            "--proxy",
            request_nl,
            "--promotion-proxy",
            request_vn,
            "--out-json",
            str(output_file),
        ]
        child_env = rust_runtime_env(
            approve_workers,
            approve_attempts,
            poll_seconds,
        )
        process = subprocess.Popen(
            command,
            cwd=str(binary.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=child_env,
        )
        output: list[str] = []
        output_queue: "queue.Queue[str | None]" = queue.Queue()

        def drain() -> None:
            assert process.stdout is not None
            for raw in process.stdout:
                output_queue.put(raw.rstrip("\r\n"))
            output_queue.put(None)

        threading.Thread(target=drain, daemon=True).start()
        deadline = time.monotonic() + max(60, int(timeout))
        while True:
            if should_cancel():
                _terminate(process)
                raise IdealExtractError("cancelled", "iDEAL extraction was cancelled")
            if time.monotonic() >= deadline:
                _terminate(process)
                raise IdealExtractError(
                    "ideal_timeout",
                    f"iDEAL extraction timed out after {max(60, int(timeout))} seconds",
                )
            try:
                line = output_queue.get(timeout=0.2)
            except queue.Empty:
                if process.poll() is not None:
                    break
                continue
            if line is None:
                break
            output.append(line)
            if line:
                progress(_stage_from_line(line), line[:1000])

        exit_code = process.wait(timeout=5)
        payload = _read_payload(output_file, output)
        link = _pick_link(payload)
        error = str(
            payload.get("provider_error")
            or payload.get("error")
            or payload.get("stage")
            or (output[-1] if output else "iDEAL link extraction failed")
        ).strip()
        return {
            "ok": exit_code == 0 and bool(link),
            "link": link,
            "error": error,
            "exit_code": exit_code,
            "amount": str(payload.get("amount") or ""),
            "amount_display": str(payload.get("amount_display") or ""),
            "provider_redirect_url": str(payload.get("provider_redirect_url") or ""),
            "stripe_redirect_url": str(payload.get("stripe_redirect_url") or ""),
            "payment_method_id": str(payload.get("payment_method_id") or ""),
            "cs_id": str(payload.get("cs_id") or ""),
            "raw": payload,
        }
    finally:
        try:
            token_file.unlink(missing_ok=True)
        except OSError:
            pass
        for server in bridge_servers:
            kakao_extract.close_proxy_bridge(server)


def run_ideal_extract(
    *,
    token: str,
    nl_proxy_pool: str,
    vn_proxy_pool: str,
    max_attempts: int = 3,
    timeout: int = 240,
    approve_workers: int = 6,
    approve_attempts: int = 8,
    poll_seconds: int = 40,
    outer_proxy: str = "",
    run_item_id: int = 0,
    progress: Callable[[str, str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    access_token = str(token or "").strip()
    if not access_token:
        raise IdealExtractError(
            "ideal_access_token_required", "iDEAL extraction requires an access token"
        )
    nl_proxies = _proxy_lines(nl_proxy_pool)
    vn_proxies = _proxy_lines(vn_proxy_pool)
    if not nl_proxies:
        raise IdealExtractError("ideal_nl_proxy_pool_empty", "iDEAL NL proxy pool is empty")
    if not vn_proxies:
        raise IdealExtractError("ideal_vn_proxy_pool_empty", "iDEAL VN proxy pool is empty")

    emit = progress or (lambda _stage, _message: None)
    cancelled = should_cancel or (lambda: False)
    attempts = max(1, min(int(max_attempts or 3), 10))
    ideal_method_misses = 0
    last_result: dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        nl_proxy = nl_proxies[(attempt - 1) % len(nl_proxies)]
        vn_proxy = vn_proxies[(attempt - 1) % len(vn_proxies)]
        emit(
            "preflight",
            f"iDEAL attempt {attempt}/{attempts}; NL proxy#{_proxy_id(nl_proxy)}; "
            f"VN proxy#{_proxy_id(vn_proxy)}",
        )
        result = _run_once(
            token=access_token,
            nl_proxy=nl_proxy,
            vn_proxy=vn_proxy,
            timeout=timeout,
            approve_workers=approve_workers,
            approve_attempts=approve_attempts,
            poll_seconds=poll_seconds,
            outer_proxy=outer_proxy,
            run_item_id=run_item_id,
            attempt=attempt,
            progress=emit,
            should_cancel=cancelled,
        )
        result["attempt"] = attempt
        last_result = result
        if result.get("ok") and result.get("link"):
            return {
                "ok": True,
                "link": str(result["link"]),
                "extraction": {
                    **result,
                    "payment_method": "ideal",
                    "checkout_country": "NL",
                    "promotion_country": "VN",
                    "currency": "EUR",
                    "payment_api": {
                        "configured": False,
                        "enabled": False,
                        "provider": "pending_documentation",
                    },
                },
            }

        error = str(result.get("error") or "iDEAL link extraction failed")
        lowered = error.lower()
        if NO_DISCOUNT_MARKER in lowered:
            raise IdealExtractError(
                "ideal_no_discount",
                "VN promotion was tried twice and the account still had no eligible discount",
                details={
                    "vn_attempts": 2,
                    "amount": result.get("amount") or "",
                    "attempt": attempt,
                },
            )
        if any(marker in lowered for marker in MATERIALIZATION_FAILURE_MARKERS):
            raise IdealExtractError(
                "ideal_payment_materialization_failed",
                error,
                details={
                    "attempt": attempt,
                    "amount": result.get("amount") or "",
                    "cs_id": result.get("cs_id") or "",
                    "payment_method_id": result.get("payment_method_id") or "",
                },
            )
        if INVALID_PROMOTION_MARKER in lowered:
            raise IdealExtractError(
                "ideal_invalid_promotion",
                error,
                details={"attempt": attempt},
            )
        if NO_IDEAL_MARKER in lowered:
            ideal_method_misses += 1
            if ideal_method_misses >= 2:
                raise IdealExtractError(
                    "ideal_payment_method_unavailable",
                    "The checkout did not offer iDEAL in two consecutive attempts",
                    details={"attempts": ideal_method_misses},
                )
        else:
            ideal_method_misses = 0
        if any(marker in lowered for marker in NON_RETRYABLE_MARKERS):
            raise IdealExtractError("ideal_non_retryable", error)

    raise IdealExtractError(
        "ideal_link_failed",
        str(last_result.get("error") or "iDEAL link extraction failed"),
        details={
            "attempts": attempts,
            "exit_code": last_result.get("exit_code"),
        },
    )
