"""Client for the remote PIX CDK extraction API.

Documentation: https://pix.olimap.top/cdk-api
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable

import requests


DEFAULT_API_BASE = os.environ.get("PIX_CDK_API_BASE", "https://pix.olimap.top").rstrip("/")
DEFAULT_REQUEST_TIMEOUT = float(os.environ.get("PIX_CDK_REQUEST_TIMEOUT", "30") or 30)
DEFAULT_JOB_TIMEOUT = float(os.environ.get("PIX_CDK_JOB_TIMEOUT", "300") or 300)
DEFAULT_POLL_INTERVAL = float(os.environ.get("PIX_CDK_POLL_INTERVAL", "1.5") or 1.5)

LogFn = Callable[[str], None]
UpdateFn = Callable[[dict[str, Any]], None]
CancelFn = Callable[[], bool]


class PixCdkError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        uncertain: bool = False,
        retryable: bool = False,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.status_code = status_code
        self.uncertain = uncertain
        self.retryable = retryable


def _json_body(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError as exc:
        raise PixCdkError(
            "invalid_response",
            f"CDK 服务返回了非 JSON 响应（HTTP {response.status_code}）",
            status_code=response.status_code,
        ) from exc
    if not isinstance(body, dict):
        raise PixCdkError(
            "invalid_response",
            "CDK 服务返回格式错误",
            status_code=response.status_code,
        )
    return body


def _api_error(response: requests.Response, body: dict[str, Any]) -> PixCdkError:
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    code = str(error.get("code") or f"http_{response.status_code}")
    message = str(error.get("message") or body.get("message") or "CDK 服务请求失败")
    return PixCdkError(code, message, status_code=response.status_code)


def check_cdk_status(
    cdk: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    value = str(cdk or "").strip()
    if not value:
        raise PixCdkError("cdk_required", "请输入 CDK")
    http = session or requests.Session()
    try:
        response = http.post(
            f"{api_base.rstrip('/')}/api/v1/cdk/status",
            headers={"Content-Type": "application/json"},
            json={"cdk": value},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise PixCdkError("network_error", f"查询 CDK 余额失败：{exc}", retryable=True) from exc
    body = _json_body(response)
    if response.status_code >= 400 or body.get("ok") is False:
        raise _api_error(response, body)
    return body


def submit_extraction(
    credential: str,
    cdk: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    credential_value = str(credential or "").strip()
    cdk_value = str(cdk or "").strip()
    if not credential_value:
        raise PixCdkError("credential_required", "账号缺少 access token")
    if not cdk_value:
        raise PixCdkError("cdk_required", "请输入 CDK")
    http = session or requests.Session()
    try:
        response = http.post(
            f"{api_base.rstrip('/')}/api/v1/jobs",
            headers={"Content-Type": "application/json"},
            json={"credential": credential_value, "cdk": cdk_value},
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise PixCdkError(
            "submit_timeout",
            "提交 CDK 提链任务超时，结果可能不确定；请先查询 CDK 余额，避免重复提交",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise PixCdkError("network_error", f"提交 CDK 提链任务失败：{exc}", retryable=True) from exc
    body = _json_body(response)
    if response.status_code >= 400 or body.get("ok") is False:
        raise _api_error(response, body)
    if response.status_code != 202:
        raise PixCdkError(
            "unexpected_status",
            f"CDK 服务创建任务返回了 HTTP {response.status_code}，预期为 202",
            status_code=response.status_code,
        )
    if not body.get("job_id") or not body.get("job_token"):
        raise PixCdkError("invalid_response", "CDK 服务未返回 job_id/job_token")
    return body


def query_extraction(
    job_id: str,
    job_token: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> dict[str, Any]:
    http = session or requests.Session()
    try:
        response = http.get(
            f"{api_base.rstrip('/')}/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {job_token}"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise PixCdkError("network_error", f"查询 CDK 提链任务失败：{exc}", retryable=True) from exc
    body = _json_body(response)
    if response.status_code >= 400 or body.get("ok") is False:
        raise _api_error(response, body)
    job = body.get("job")
    if not isinstance(job, dict):
        raise PixCdkError("invalid_response", "CDK 服务未返回任务数据")
    return job


def cancel_extraction(
    job_id: str,
    job_token: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    session: requests.Session | None = None,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> None:
    http = session or requests.Session()
    try:
        http.delete(
            f"{api_base.rstrip('/')}/api/v1/jobs/{job_id}",
            headers={"Authorization": f"Bearer {job_token}"},
            timeout=timeout,
        )
    except requests.RequestException:
        return


def _safe_update(job: dict[str, Any]) -> dict[str, Any]:
    return {
        key: job.get(key)
        for key in ("job_id", "status", "created_at", "updated_at", "finished_at", "attempt")
        if job.get(key) is not None
    }


def _normalize_result(job_id: str, result: dict[str, Any]) -> dict[str, Any]:
    link = str(result.get("link") or "").strip()
    hosted = str(result.get("pix_hosted_instructions_url") or "").strip()
    if not hosted and link.startswith("https://payments.stripe.com/qr/instructions/"):
        hosted = link
    fields = {
        "hosted_instructions_url": hosted,
        "chatgpt_checkout_url": link if link and link != hosted else "",
        "pix_copy_paste": str(result.get("pix_copy_paste") or ""),
        "image_url_png": str(result.get("pix_image_url_png") or ""),
        "image_url_svg": str(result.get("pix_image_url_svg") or ""),
        "expires_at": result.get("pix_expires_at"),
    }
    return {
        "ok": True,
        "source": "cdk_api",
        "remote_job_id": job_id,
        "fields": fields,
        "amount": result.get("amount"),
        "amount_source": result.get("amount_source"),
        "country": result.get("country"),
        "currency": result.get("currency"),
        "attempt": result.get("attempt"),
    }


def run_extraction(
    credential: str,
    cdk: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    session: requests.Session | None = None,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    job_timeout: float = DEFAULT_JOB_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    log: LogFn | None = None,
    on_update: UpdateFn | None = None,
    should_cancel: CancelFn | None = None,
) -> dict[str, Any]:
    http = session or requests.Session()
    emit = log or (lambda _message: None)
    created = submit_extraction(
        credential,
        cdk,
        api_base=api_base,
        session=http,
        timeout=request_timeout,
    )
    job_id = str(created["job_id"])
    job_token = str(created["job_token"])
    emit(f"CDK 远程提链任务已创建，job_id={job_id}")

    def cancel_if_requested() -> None:
        if not should_cancel or not should_cancel():
            return
        cancel_extraction(
            job_id,
            job_token,
            api_base=api_base,
            session=http,
            timeout=request_timeout,
        )
        if on_update:
            on_update({"job_id": job_id, "status": "cancelled"})
        emit("用户已取消排队中的 CDK 提链任务")
        raise PixCdkError("cancelled", "用户已取消排队中的 CDK 提链任务")

    deadline = time.monotonic() + max(1.0, float(job_timeout))
    last_status = ""

    while time.monotonic() < deadline:
        cancel_if_requested()
        try:
            job = query_extraction(
                job_id,
                job_token,
                api_base=api_base,
                session=http,
                timeout=request_timeout,
            )
        except PixCdkError as exc:
            if not exc.retryable:
                raise
            emit(f"CDK 任务状态查询暂时失败，将继续重试：{exc.message}")
            time.sleep(max(0.1, poll_interval))
            continue

        safe_job = _safe_update(job)
        safe_job.setdefault("job_id", job_id)
        if on_update:
            on_update(safe_job)
        status = str(job.get("status") or "")
        if status != last_status:
            emit(f"CDK 远程提链状态：{status or 'unknown'}")
            last_status = status
        if status == "success":
            result = job.get("result")
            if not isinstance(result, dict):
                raise PixCdkError("invalid_response", "CDK 提链成功但未返回结果")
            return _normalize_result(job_id, result)
        if status in {"failed", "cancelled", "interrupted"}:
            error = job.get("error") if isinstance(job.get("error"), dict) else {}
            code = str(error.get("code") or job.get("error_code") or status)
            message = str(error.get("message") or job.get("message") or f"CDK 提链任务状态为 {status}")
            raise PixCdkError(code, message)
        time.sleep(max(0.1, poll_interval))

    cancel_extraction(
        job_id,
        job_token,
        api_base=api_base,
        session=http,
        timeout=request_timeout,
    )
    raise PixCdkError("job_timeout", f"CDK 提链任务超过 {int(job_timeout)} 秒，已请求取消")
