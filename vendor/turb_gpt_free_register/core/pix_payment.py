"""Client for the PIX CDK payment API documented in API(1).md."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

import requests


DEFAULT_API_BASE = os.environ.get("PIX_PAYMENT_API_BASE", "https://pix.iceaix.com").rstrip("/")
TERMINAL_STATUSES = {"succeeded", "failed", "rejected_amount"}
LogFn = Callable[[str], None]
UpdateFn = Callable[[dict[str, Any]], None]


@dataclass
class PixPaymentError(RuntimeError):
    code: str
    message: str
    status_code: int | None = None
    uncertain: bool = False

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"


def _json_body(response: requests.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    return body if isinstance(body, dict) else {}


def submit_payment(
    cdk: str,
    link: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 75.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    cdk = str(cdk or "").strip()
    link = str(link or "").strip()
    if not cdk:
        raise PixPaymentError("cdk_required", "请输入 CDK")
    if not link.startswith("https://payments.stripe.com/qr/instructions/"):
        raise PixPaymentError("invalid_link", "不是受支持的 Stripe PIX 支付链接")

    client = session or requests.Session()
    try:
        response = client.post(
            f"{api_base.rstrip('/')}/api/submit",
            json={"cdk": cdk, "link": link},
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise PixPaymentError(
            "submit_timeout",
            "提交支付超时，结果可能不确定；请勿立即更换 CDK 重复提交",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise PixPaymentError(
            "network_error",
            "连接 PIX 支付服务失败，提交结果可能不确定",
            uncertain=True,
        ) from exc

    body = _json_body(response)
    if response.status_code == 202 and not body.get("ok"):
        raise PixPaymentError(
            str(body.get("code") or "bad_response"),
            str(body.get("message") or "支付服务已受理请求但响应内容无效"),
            status_code=response.status_code,
            uncertain=True,
        )
    if response.status_code != 202 or not body.get("ok"):
        uncertain = response.status_code >= 500 or response.status_code in {408, 409}
        raise PixPaymentError(
            str(body.get("code") or f"http_{response.status_code}"),
            str(body.get("message") or "提交支付失败"),
            status_code=response.status_code,
            uncertain=uncertain,
        )
    job_id = str(body.get("job_id") or "").strip()
    status_token = str(body.get("status_token") or "").strip()
    if not job_id or not status_token:
        raise PixPaymentError(
            "bad_response",
            "支付服务已受理请求但未返回 job_id/status_token，结果可能不确定",
            uncertain=True,
        )
    return {
        "job_id": job_id,
        "status_token": status_token,
        "status": str(body.get("status") or "queued"),
        "message": str(body.get("message") or ""),
    }


def query_payment(
    job_id: str,
    status_token: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    client = session or requests.Session()
    url = f"{api_base.rstrip('/')}/api/jobs/{quote(str(job_id), safe='')}"
    try:
        response = client.get(url, params={"token": status_token}, timeout=timeout)
    except requests.Timeout as exc:
        raise PixPaymentError(
            "query_timeout",
            "查询支付状态超时，原支付任务结果可能不确定",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise PixPaymentError(
            "network_error",
            "查询 PIX 支付状态失败，原支付任务结果可能不确定",
            uncertain=True,
        ) from exc
    body = _json_body(response)
    if response.status_code != 200 or not body.get("ok"):
        raise PixPaymentError(
            str(body.get("code") or f"http_{response.status_code}"),
            str(body.get("message") or "查询支付状态失败"),
            status_code=response.status_code,
            uncertain=True,
        )
    job = body.get("job")
    if not isinstance(job, dict) or not job.get("status"):
        raise PixPaymentError(
            "bad_response",
            "支付状态响应缺少 job/status，原支付任务结果可能不确定",
            uncertain=True,
        )
    return dict(job)


def run_payment(
    cdk: str,
    link: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    submit_timeout: float = 75.0,
    query_timeout: float = 30.0,
    poll_interval: float = 2.0,
    max_wait: float = 600.0,
    log: LogFn | None = None,
    on_update: UpdateFn | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    log = log or (lambda _message: None)
    on_update = on_update or (lambda _job: None)
    client = session or requests.Session()
    submitted = submit_payment(
        cdk,
        link,
        api_base=api_base,
        timeout=submit_timeout,
        session=client,
    )
    # Never expose the status token through logs or the persisted result object.
    log(f"CDK 支付已受理，job_id={submitted['job_id']}")
    on_update({
        "job_id": submitted["job_id"],
        "status": submitted["status"],
        "message": submitted["message"],
    })

    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        job = query_payment(
            submitted["job_id"],
            submitted["status_token"],
            api_base=api_base,
            timeout=query_timeout,
            session=client,
        )
        safe_job = {
            key: job.get(key)
            for key in (
                "job_id", "status", "error_code", "message", "attempts",
                "created_at", "updated_at", "finished_at",
            )
        }
        on_update(safe_job)
        log(f"CDK 支付状态：{safe_job.get('status')} attempts={safe_job.get('attempts') or 0}")
        if safe_job.get("status") in TERMINAL_STATUSES:
            return safe_job
        time.sleep(max(1.5, min(3.0, poll_interval)))

    raise PixPaymentError(
        "poll_timeout",
        "支付任务轮询超时，可稍后继续查询原 job_id",
        uncertain=True,
    )
