from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlparse

import requests


ICLOUD_API_BASE = "https://mail.98104.cn"
_VERIFICATION_CODE_PATH = "/api/v1/verification-code"
_PICKUP_PATH = "/pickup"


def normalize_icloud_base_url(value: str | None) -> str:
    raw = str(value or ICLOUD_API_BASE).strip().rstrip("/")
    parsed = urlparse(raw)
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("iCloud Base URL 包含无效端口") from exc
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.netloc
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or any(character.isspace() for character in raw)
    ):
        raise ValueError("iCloud Base URL 必须是有效的 HTTP(S) 地址，且不能包含认证信息、查询参数或片段")
    return raw


def icloud_base_url_from_code_url(code_url: str | None) -> str:
    target = str(code_url or "").strip().rstrip("/")
    if not target:
        return ICLOUD_API_BASE
    parsed = urlparse(target)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError("iCloud 取码地址必须是有效的 HTTP(S) URL")
    if target.endswith(_VERIFICATION_CODE_PATH):
        return normalize_icloud_base_url(target[: -len(_VERIFICATION_CODE_PATH)])
    return normalize_icloud_base_url(f"{parsed.scheme}://{parsed.netloc}")


def build_icloud_verification_code_url(base_url: str | None = None) -> str:
    return f"{normalize_icloud_base_url(base_url or ICLOUD_API_BASE)}{_VERIFICATION_CODE_PATH}"


def build_icloud_pickup_url(
    base_url: str | None = None,
    *,
    code_url: str | None = None,
) -> str:
    resolved_base = (
        normalize_icloud_base_url(base_url)
        if str(base_url or "").strip()
        else icloud_base_url_from_code_url(code_url)
    )
    return f"{resolved_base}{_PICKUP_PATH}"


ICLOUD_VERIFICATION_CODE_URL = f"{ICLOUD_API_BASE}{_VERIFICATION_CODE_PATH}"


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


def fetch_verification_code(
    access_key: str,
    *,
    base_url: str | None = None,
    code_url: str | None = None,
    timeout: float = 20.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    key = str(access_key or "").strip()
    if not key:
        raise ICloudMailboxError("access_key_required", "iCloud 取件密钥为空")

    client = session or requests.Session()
    target_url = (
        str(code_url or "").strip()
        or build_icloud_verification_code_url(base_url)
    )
    parsed_target = urlparse(target_url)
    if parsed_target.scheme.lower() not in {"http", "https"} or not parsed_target.netloc:
        raise ICloudMailboxError("code_url_invalid", "iCloud 取码地址无效")
    try:
        response = client.get(
            target_url,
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


def wait_for_verification_code(
    access_key: str,
    *,
    base_url: str | None = None,
    code_url: str | None = None,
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
        try:
            result = fetch_verification_code(
                access_key,
                base_url=base_url,
                code_url=code_url,
                timeout=request_timeout,
                session=session,
            )
            if result.get("status") == "received" and result.get("code"):
                received_at = str(result.get("received_at") or "").strip()
                received_epoch = 0.0
                if received_at:
                    try:
                        parsed = datetime.fromisoformat(received_at.replace("Z", "+00:00"))
                        received_epoch = (
                            parsed.timestamp()
                            if parsed.tzinfo is not None
                            else parsed.replace(tzinfo=timezone.utc).timestamp()
                        )
                    except (TypeError, ValueError, OSError):
                        received_epoch = 0.0
                # The API currently reports received_at with whole-second precision,
                # while the browser records the send marker with sub-second precision.
                # Accept a code stamped in the same UTC second as the send request.
                freshness_floor = int(float(after_ts)) if after_ts else 0
                if not after_ts or (received_epoch and received_epoch >= freshness_floor):
                    return str(result["code"])
                last_error = "接口仍返回本次发码前的旧验证码"
                delay = max(interval, float(result.get("retry_after") or 0.0))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if log:
                    log(f"iCloud 接口仍是旧验证码，{min(delay, remaining):.0f} 秒后重试")
                sleep(min(delay, remaining))
                continue
            delay = max(interval, float(result.get("retry_after") or 0.0))
            last_error = "验证码尚未送达"
        except ICloudMailboxError as exc:
            if not exc.retryable:
                raise
            last_error = str(exc)
            delay = interval

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if log:
            log(f"iCloud 验证码尚未送达，{min(delay, remaining):.0f} 秒后重试")
        sleep(min(delay, remaining))

    raise ICloudMailboxError(
        "verification_timeout",
        f"等待 iCloud 验证码超时: {last_error or 'pending'}",
        retryable=True,
    )
