from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

import requests


DEFAULT_API_BASE = "https://customer.i7wap.xyz"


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


def _error(body: dict[str, Any], fallback: str) -> tuple[str, str, dict[str, Any]]:
    raw = body.get("error")
    if isinstance(raw, dict):
        return (
            str(raw.get("code") or "kakao_api_error").strip(),
            str(raw.get("message") or fallback).strip(),
            dict(raw.get("details") or {})
            if isinstance(raw.get("details"), dict)
            else {},
        )
    return "kakao_api_error", str(body.get("message") or raw or fallback).strip(), {}


def _normalized_base(_value: str) -> str:
    # Pin Korea payments to the Customer API so legacy profile values cannot
    # silently route orders to the retired redeem endpoint.
    return DEFAULT_API_BASE


def submit_order(
    session_cookie: str,
    payment_url: str,
    *,
    cdk_key: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 75.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    session_value = str(session_cookie or "").strip()
    link = str(payment_url or "").strip()
    key = str(cdk_key or "").strip()
    if not session_value:
        raise KakaoOpenApiError(
            "session_cookie_required",
            "韩国 API 支付需要 ChatGPT Session Cookie 或 Session JSON",
        )
    if not link.startswith(("http://", "https://")):
        raise KakaoOpenApiError(
            "payment_url_required", "韩国 API 支付需要本地生成的 NicePay 长链"
        )
    if not key:
        raise KakaoOpenApiError("cdk_required", "韩国 API 支付需要 CDK")

    client = session or requests.Session()
    try:
        response = client.post(
            f"{_normalized_base(api_base)}/api/v1/customer/orders",
            json={
                "channel": "KAKAO_KK",
                "mode": "READY_LINK",
                "session_cookie": session_value,
                "payment_url": link,
                "payment_method": "kakao_pay",
            },
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-CDK-Key": key,
            },
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoOpenApiError(
            "order_submit_timeout",
            "韩国支付订单提交超时，订单是否创建暂时无法确认",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoOpenApiError(
            "order_submit_network_error",
            f"连接韩国支付 API 失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 201:
        code, message, details = _error(
            body,
            f"韩国支付订单提交失败（HTTP {response.status_code}）",
        )
        raise KakaoOpenApiError(
            code,
            message,
            status_code=int(response.status_code),
            uncertain=response.status_code >= 500,
            details=details,
        )

    data = dict(body.get("data") or {}) if isinstance(body.get("data"), dict) else {}
    order = dict(data.get("order") or {}) if isinstance(data.get("order"), dict) else {}
    order_id = str(order.get("id") or "").strip()
    customer_token = str(data.get("customerToken") or "").strip()
    poll_url = str(data.get("pollUrl") or "").strip()
    if not order_id or not customer_token:
        raise KakaoOpenApiError(
            "invalid_create_response",
            "韩国支付 API 已响应，但缺少订单 ID 或轮询令牌",
            uncertain=True,
        )
    return {
        "ok": True,
        "order_id": order_id,
        "order_no": str(order.get("orderNo") or ""),
        "status": str(order.get("status") or "PENDING").strip().upper(),
        "customer_token": customer_token,
        "poll_url": poll_url or f"/api/v1/customer/orders/{order_id}",
    }


def get_order(
    order_id: str,
    *,
    customer_token: str,
    poll_url: str = "",
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    normalized_id = str(order_id or "").strip()
    token = str(customer_token or "").strip()
    if not normalized_id:
        raise KakaoOpenApiError("order_id_required", "韩国支付订单 ID 为空")
    if not token:
        raise KakaoOpenApiError("customer_token_required", "韩国支付订单轮询令牌为空")
    path = str(poll_url or f"/api/v1/customer/orders/{normalized_id}").strip()
    url = urljoin(f"{_normalized_base(api_base)}/", path.lstrip("/"))

    client = session or requests.Session()
    try:
        response = client.get(
            url,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {token}",
            },
            timeout=max(5.0, float(timeout)),
        )
    except requests.Timeout as exc:
        raise KakaoOpenApiError(
            "order_status_timeout",
            "查询韩国支付订单状态超时",
            uncertain=True,
        ) from exc
    except requests.RequestException as exc:
        raise KakaoOpenApiError(
            "order_status_network_error",
            f"查询韩国支付订单状态失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc

    body = _body(response)
    if response.status_code != 200:
        code, message, details = _error(
            body,
            f"查询韩国支付订单状态失败（HTTP {response.status_code}）",
        )
        raise KakaoOpenApiError(
            code,
            message,
            status_code=int(response.status_code),
            uncertain=response.status_code in {404, 409, 425, 429}
            or response.status_code >= 500,
            details=details,
        )
    data = dict(body.get("data") or {}) if isinstance(body.get("data"), dict) else {}
    if not data:
        raise KakaoOpenApiError(
            "invalid_status_response",
            "韩国支付 API 状态响应缺少 data",
            uncertain=True,
        )
    return data
