from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import requests


ICLOUD_API_BASE = "https://icloud.rangertalking.com"
ICLOUD_VERIFICATION_CODE_URL = f"{ICLOUD_API_BASE}/api/v1/verification-code"
ICLOUD_INBOX_URL = f"{ICLOUD_API_BASE}/api/inbox"


@dataclass(slots=True)
class ICloudMailboxError(RuntimeError):
    code: str
    message: str
    status_code: int = 0
    retryable: bool = False

    def __str__(self) -> str:
        return self.message


def _json_body(response: requests.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        value = {}
    return dict(value) if isinstance(value, dict) else {}


def _received_epoch(value: Any) -> float:
    received_at = str(value or "").strip()
    if not received_at:
        return 0.0
    try:
        parsed = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OSError):
        return 0.0


def _fresh_code(result: dict[str, Any], after_ts: float | None) -> str:
    if result.get("status") != "received":
        return ""
    code = str(result.get("code") or "").strip()
    if not code:
        return ""
    if not after_ts:
        return code

    # The API reports whole-second timestamps while the browser send marker
    # has sub-second precision. Accept a code stamped in the same UTC second.
    freshness_floor = int(float(after_ts))
    received_epoch = _received_epoch(result.get("received_at"))
    return code if received_epoch and received_epoch >= freshness_floor else ""


def fetch_verification_code(
    access_key: str,
    *,
    timeout: float = 20.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    key = str(access_key or "").strip()
    if not key:
        raise ICloudMailboxError("access_key_required", "iCloud 取件密钥为空")

    client = session or requests.Session()
    try:
        response = client.get(
            ICLOUD_VERIFICATION_CODE_URL,
            headers={
                "Accept": "application/json",
                "X-Access-Key": key,
            },
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise ICloudMailboxError(
            "request_timeout",
            "iCloud 验证码接口请求超时",
            retryable=True,
        ) from exc
    except requests.RequestException as exc:
        raise ICloudMailboxError(
            "request_failed",
            f"iCloud 验证码接口连接失败: {type(exc).__name__}",
            retryable=True,
        ) from exc

    body = _json_body(response)
    if response.status_code == 200:
        status = str(body.get("status") or "").strip().lower()
        code = str(body.get("code") or "").strip()
        if status == "received" and code:
            return {
                "status": "received",
                "code": code,
                "received_at": body.get("received_at"),
                "retry_after": 0.0,
            }
        if status == "pending":
            return {
                "status": "pending",
                "code": "",
                "received_at": None,
                "retry_after": 20.0,
            }
        raise ICloudMailboxError(
            "invalid_response",
            "iCloud 验证码接口返回了无法识别的状态",
            status_code=200,
            retryable=True,
        )

    retry_after = 0.0
    try:
        retry_after = float(response.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        retry_after = 0.0
    if response.status_code == 429:
        return {
            "status": "pending",
            "code": "",
            "received_at": None,
            "retry_after": max(1.0, retry_after or 20.0),
        }
    if response.status_code in {401, 404}:
        raise ICloudMailboxError(
            "access_key_invalid",
            "iCloud 取件密钥不可用或邮箱订单已失效",
            status_code=int(response.status_code),
        )
    raise ICloudMailboxError(
        "service_unavailable" if response.status_code == 503 else "http_error",
        f"iCloud 验证码接口返回 HTTP {response.status_code}",
        status_code=int(response.status_code),
        retryable=response.status_code >= 500,
    )


def fetch_inbox_verification_code(
    access_key: str,
    *,
    timeout: float = 20.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """Read the newest OTP from the inbox endpoint used by the pickup page."""

    key = str(access_key or "").strip()
    if not key:
        raise ICloudMailboxError("access_key_required", "iCloud 取件密钥为空")

    client = session or requests.Session()
    try:
        response = client.get(
            f"{ICLOUD_INBOX_URL}/{quote(key, safe='')}",
            headers={"Accept": "application/json"},
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise ICloudMailboxError(
            "inbox_request_timeout",
            "iCloud 收件箱历史接口请求超时",
            retryable=True,
        ) from exc
    except requests.RequestException as exc:
        raise ICloudMailboxError(
            "inbox_request_failed",
            f"iCloud 收件箱历史接口连接失败: {type(exc).__name__}",
            retryable=True,
        ) from exc

    body = _json_body(response)
    if response.status_code == 200:
        messages = body.get("messages")
        candidates: list[tuple[float, int, str, Any]] = []
        if isinstance(messages, list):
            for index, message in enumerate(messages):
                if not isinstance(message, dict):
                    continue
                code = str(message.get("verification_code") or "").strip()
                if not code:
                    continue
                received_at = message.get("received_at")
                candidates.append(
                    (_received_epoch(received_at), -index, code, received_at)
                )
        if candidates:
            _, _, code, received_at = max(candidates)
            return {
                "status": "received",
                "code": code,
                "received_at": received_at,
                "retry_after": 0.0,
            }
        return {
            "status": "pending",
            "code": "",
            "received_at": None,
            "retry_after": 0.0,
        }

    retry_after = 0.0
    try:
        retry_after = float(response.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        retry_after = 0.0
    if response.status_code == 429:
        return {
            "status": "pending",
            "code": "",
            "received_at": None,
            "retry_after": max(1.0, retry_after or 20.0),
        }
    raise ICloudMailboxError(
        "inbox_http_error",
        f"iCloud 收件箱历史接口返回 HTTP {response.status_code}",
        status_code=int(response.status_code),
        retryable=True,
    )


def wait_for_verification_code(
    access_key: str,
    *,
    max_wait: float = 180.0,
    poll_interval: float = 20.0,
    request_timeout: float = 20.0,
    session: requests.Session | None = None,
    after_ts: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] | None = None,
) -> str:
    deadline = time.monotonic() + max(1.0, float(max_wait))
    interval = max(1.0, float(poll_interval))
    last_error = ""

    while time.monotonic() < deadline:
        result: dict[str, Any] = {}
        try:
            result = fetch_verification_code(
                access_key,
                timeout=request_timeout,
                session=session,
            )
            code = _fresh_code(result, after_ts)
            if code:
                return code
            if result.get("status") == "received" and result.get("code"):
                last_error = "接口仍返回本次发码前的旧验证码"
            else:
                last_error = "验证码尚未送达"
        except ICloudMailboxError as exc:
            if not exc.retryable:
                raise
            last_error = str(exc)

        # The pickup page reads this endpoint, and it can contain a fresh
        # message while /api/v1/verification-code still reports an old code.
        try:
            inbox_result = fetch_inbox_verification_code(
                access_key,
                timeout=request_timeout,
                session=session,
            )
            code = _fresh_code(inbox_result, after_ts)
            if code:
                if log:
                    log("iCloud latest-code 接口滞后，已从收件箱历史获取新验证码")
                return code
        except ICloudMailboxError as exc:
            if log:
                log(f"iCloud 收件箱历史兜底暂不可用: {exc}")

        delay = max(interval, float(result.get("retry_after") or 0.0))

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if log:
            log(f"iCloud 验证码尚未送达，{min(delay, remaining):.0f} 秒后重试")
        sleep(min(delay, remaining))

    # Avoid declaring a timeout when the message arrived during the final
    # sleep but the materialized latest-code endpoint has not caught up yet.
    try:
        final_result = fetch_inbox_verification_code(
            access_key,
            timeout=request_timeout,
            session=session,
        )
        code = _fresh_code(final_result, after_ts)
        if code:
            if log:
                log("iCloud 超时前最终检查已从收件箱历史获取新验证码")
            return code
    except ICloudMailboxError:
        pass

    raise ICloudMailboxError(
        "verification_timeout",
        f"等待 iCloud 验证码超时: {last_error or 'pending'}",
        retryable=True,
    )
