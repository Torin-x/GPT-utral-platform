from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import requests


DEFAULT_API_BASE = "https://kakao.546789.shop"


@dataclass(slots=True)
class KakaoPaymentLinkApiError(RuntimeError):
    code: str
    message: str
    status_code: int = 0
    uncertain: bool = False
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return self.message


def _normalized_base(_value: str) -> str:
    return DEFAULT_API_BASE


def _body(response: requests.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        value = {}
    return dict(value) if isinstance(value, dict) else {}


def _error_message(body: dict[str, Any], fallback: str) -> tuple[str, dict[str, Any]]:
    detail = body.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip(), {}
    if isinstance(detail, list):
        messages = [
            str(item.get("msg") or "").strip()
            for item in detail
            if isinstance(item, dict) and str(item.get("msg") or "").strip()
        ]
        if messages:
            return "; ".join(messages), {"validation": detail}
    message = str(body.get("message") or body.get("error") or fallback).strip()
    return message or fallback, {}


def submit_payment_link(
    payment_url: str,
    *,
    submit_cdk: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    link = str(payment_url or "").strip()
    cdk = str(submit_cdk or "").strip()
    if not link.startswith(("http://", "https://")):
        raise KakaoPaymentLinkApiError(
            "payment_url_required",
            "Kakao Payment Link API 需要有效的 NicePay 支付链接",
        )
    if len(cdk) < 8:
        raise KakaoPaymentLinkApiError(
            "submit_cdk_required",
            "Kakao Payment Link API 需要至少 8 位的支付 CDK",
        )

    client = session or requests.Session()
    try:
        response = client.post(
            f"{_normalized_base(api_base)}/api/v1/payment-links/submit",
            json={"submit_cdk": cdk, "payment_url": link},
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoPaymentLinkApiError(
            "submission_timeout",
            "Kakao Payment Link API 提交超时，任务是否创建暂时无法确认",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoPaymentLinkApiError(
            "submission_network_error",
            f"连接 Kakao Payment Link API 失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 200:
        message, details = _error_message(
            body,
            f"Kakao Payment Link API 提交失败（HTTP {response.status_code}）",
        )
        raise KakaoPaymentLinkApiError(
            "submission_rejected",
            message,
            status_code=int(response.status_code),
            uncertain=response.status_code >= 500,
            details=details,
        )

    submissions = body.get("submissions")
    first = next(
        (dict(item) for item in submissions or [] if isinstance(item, dict)),
        {},
    )
    submission_id = str(first.get("id") or "").strip()
    if not body.get("ok") or not submission_id:
        raise KakaoPaymentLinkApiError(
            "invalid_submission_response",
            "Kakao Payment Link API 已响应，但缺少 submission ID",
            uncertain=True,
            details={"response_keys": sorted(body.keys())},
        )
    return {
        "ok": True,
        "submission_id": submission_id,
        "state": str(first.get("state") or "pending").strip().lower(),
        "workstation_id": str(first.get("workstation_id") or "").strip(),
        "queue_position": first.get("queue_position"),
        "submitted_at": first.get("submitted_at"),
        "queued_count": body.get("queued_count"),
        "online_count": body.get("online_count"),
        "remaining": body.get("remaining"),
        "capacity": body.get("capacity"),
    }


def get_submission_status(
    submission_id: str,
    *,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    normalized_id = str(submission_id or "").strip()
    if not normalized_id:
        raise KakaoPaymentLinkApiError(
            "submission_id_required",
            "Kakao Payment Link API submission ID 为空",
        )

    client = session or requests.Session()
    try:
        response = client.post(
            f"{_normalized_base(api_base)}/api/payment-submissions/status",
            json={"ids": [normalized_id]},
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoPaymentLinkApiError(
            "status_timeout",
            "查询 Kakao Payment Link API 状态超时",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoPaymentLinkApiError(
            "status_network_error",
            f"查询 Kakao Payment Link API 状态失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 200:
        message, details = _error_message(
            body,
            f"查询 Kakao Payment Link API 状态失败（HTTP {response.status_code}）",
        )
        raise KakaoPaymentLinkApiError(
            "status_rejected",
            message,
            status_code=int(response.status_code),
            uncertain=response.status_code in {404, 409, 425, 429}
            or response.status_code >= 500,
            details=details,
        )

    items = body.get("items")
    item = next(
        (
            dict(value)
            for value in items or []
            if isinstance(value, dict)
            and str(value.get("id") or "").strip() == normalized_id
        ),
        {},
    )
    if not item:
        raise KakaoPaymentLinkApiError(
            "submission_not_found",
            "Kakao Payment Link API 暂未返回该任务状态",
            status_code=404,
            uncertain=True,
        )
    item["id"] = normalized_id
    item["state"] = str(item.get("state") or "pending").strip().lower()
    return item
