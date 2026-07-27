from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

import requests


DEFAULT_API_BASE = "http://kakao.sunny1023.tech"
TERMINAL_STATUSES = {"done", "timeout_released", "error", "undetermined"}


@dataclass(slots=True)
class KakaoOpenApiError(RuntimeError):
    code: str
    message: str
    status_code: int = 0
    uncertain: bool = False
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


def _body(response: requests.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        value = {}
    return dict(value) if isinstance(value, dict) else {}


def _error_message(body: dict[str, Any], fallback: str) -> str:
    return str(body.get("error") or body.get("message") or fallback).strip()


def _cdk_already_used(message: str) -> bool:
    normalized = str(message or "").strip().lower()
    return any(
        marker in normalized
        for marker in (
            "已使用",
            "已经使用",
            "已兑换",
            "already used",
            "already redeemed",
            "has been used",
            "has been redeemed",
        )
    )


def _normalized_base(value: str) -> str:
    base = str(value or DEFAULT_API_BASE).strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise KakaoOpenApiError("invalid_api_base", "Kakao API 地址必须以 http:// 或 https:// 开头")
    return base


def submit_redeem(
    code: str,
    link: str,
    access_token: str,
    *,
    api_key: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 75.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    normalized_code = str(code or "").strip()
    normalized_link = str(link or "").strip()
    token = str(access_token or "").strip()
    normalized_api_key = str(api_key or "").strip()
    if not normalized_code:
        raise KakaoOpenApiError("cdk_required", "请输入 Kakao CDK")
    if not normalized_link.startswith(("http://", "https://")):
        raise KakaoOpenApiError("invalid_link", "Kakao 支付链接格式无效")
    if not token:
        raise KakaoOpenApiError("access_token_required", "Kakao 自动取消需要 Access Token")
    if not normalized_api_key:
        raise KakaoOpenApiError("api_key_required", "Kakao 支付 API 认证密钥不能为空")

    client = session or requests.Session()
    try:
        response = client.post(
            f"{_normalized_base(api_base)}/api/redeem/open/redeem",
            json={
                "code": normalized_code,
                "url": normalized_link,
                "session": json.dumps(
                    {"accessToken": token},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            },
            headers={
                "Content-Type": "application/json",
                "X-Api-Key": normalized_api_key,
            },
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoOpenApiError(
            "redeem_timeout",
            "Kakao CDK 提交超时，兑换结果可能不确定，请先核对 CDK 状态",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoOpenApiError(
            "redeem_network_error",
            f"连接 Kakao 支付 API 失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 200 or body.get("ok") is not True:
        message = _error_message(body, f"Kakao CDK 提交失败（HTTP {response.status_code}）")
        if _cdk_already_used(message):
            raise KakaoOpenApiError(
                "cdk_already_used",
                message,
                status_code=int(response.status_code),
                details={"status_code": response.status_code},
            )
        transient = response.status_code in {404, 409, 425, 429} or response.status_code >= 500
        raise KakaoOpenApiError(
            f"redeem_http_{response.status_code}",
            message,
            status_code=int(response.status_code),
            uncertain=transient,
            details={"status_code": response.status_code},
        )
    job_id = str(body.get("cancelJobId") or "").strip()
    if not job_id:
        raise KakaoOpenApiError(
            "cancel_job_missing",
            "Kakao API 已受理兑换，但未返回取消订阅任务 ID",
            uncertain=True,
        )
    return {
        "ok": True,
        "cancel_job_id": job_id,
        "message": str(body.get("message") or ""),
        "redeemed_at": body.get("redeemedAt"),
    }


def get_cancel_job(
    job_id: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    normalized_job_id = str(job_id or "").strip()
    if not normalized_job_id:
        raise KakaoOpenApiError("job_id_required", "Kakao 取消订阅任务 ID 为空")
    client = session or requests.Session()
    try:
        response = client.get(
            f"{_normalized_base(api_base)}/api/subscription/kakao-cancel/{normalized_job_id}",
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoOpenApiError(
            "status_timeout",
            "查询 Kakao 取消订阅状态超时",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoOpenApiError(
            "status_network_error",
            f"查询 Kakao 取消订阅状态失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 200:
        transient = response.status_code in {404, 409, 425, 429} or response.status_code >= 500
        raise KakaoOpenApiError(
            f"status_http_{response.status_code}",
            _error_message(body, f"查询 Kakao 取消订阅状态失败（HTTP {response.status_code}）"),
            status_code=int(response.status_code),
            uncertain=transient,
            details={"status_code": response.status_code},
        )
    result = dict(body.get("result") or {}) if isinstance(body.get("result"), dict) else {}
    return {
        "ok": True,
        "job_id": str(body.get("jobId") or body.get("id") or normalized_job_id),
        "status": str(body.get("status") or "").strip().lower(),
        "plan": str(body.get("plan") or "unknown").strip().lower(),
        "result": {
            "ok": result.get("ok"),
            "message": str(result.get("message") or ""),
        },
    }


def wait_cancel_job(
    job_id: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout_seconds: float = 1800.0,
    poll_interval: float = 15.0,
    request_timeout: float = 30.0,
    session: requests.Session | None = None,
    on_update: Callable[[dict[str, Any]], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if should_cancel and should_cancel():
            raise KakaoOpenApiError("cancelled", "任务已取消")
        last = get_cancel_job(
            job_id,
            api_base=api_base,
            timeout=request_timeout,
            session=session,
        )
        if on_update:
            on_update(dict(last))
        if str(last.get("status") or "") in TERMINAL_STATUSES:
            return last
        time.sleep(max(0.1, float(poll_interval)))
    raise KakaoOpenApiError(
        "cancel_poll_timeout",
        "等待 Kakao Plus 到账和取消订阅超时",
        uncertain=True,
        details={"last_status": last},
    )
