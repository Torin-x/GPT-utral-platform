from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import time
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
    # Keep Korea payments on the Customer API even if a profile has a legacy URL.
    return DEFAULT_API_BASE


def describe_session_credential(value: str) -> dict[str, Any]:
    normalized = str(value or "").strip()
    kind = "session_token"
    if normalized.startswith("{"):
        kind = "session_json"
    elif "=" in normalized:
        kind = "cookie_header"
    return {"kind": kind, "length": len(normalized)}


def _order_result(data: dict[str, Any], *, recovered: bool = False) -> dict[str, Any]:
    order = dict(data.get("order") or {}) if isinstance(data.get("order"), dict) else {}
    order_id = str(order.get("id") or "").strip()
    customer_token = str(data.get("customerToken") or "").strip()
    poll_url = str(data.get("pollUrl") or "").strip()
    if not order_id or (not customer_token and not recovered):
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
        "recovered": recovered,
    }


def list_orders(
    *,
    cdk_key: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    key = str(cdk_key or "").strip()
    if not key:
        raise KakaoOpenApiError("cdk_required", "查询韩国支付订单需要 CDK")
    client = session or requests.Session()
    try:
        response = client.get(
            f"{_normalized_base(api_base)}/api/v1/customer/orders",
            params={"page": 1, "pageSize": 100},
            headers={"Accept": "application/json", "X-CDK-Key": key},
            timeout=max(5.0, float(timeout)),
        )
    except requests.RequestException as exc:
        raise KakaoOpenApiError(
            "order_list_network_error",
            f"查询韩国支付订单失败：{type(exc).__name__}",
            uncertain=True,
        ) from exc
    body = _body(response)
    if response.status_code != 200:
        code, message, details = _error(
            body, f"查询韩国支付订单失败（HTTP {response.status_code}）"
        )
        raise KakaoOpenApiError(
            code,
            message,
            status_code=int(response.status_code),
            uncertain=response.status_code >= 500,
            details=details,
        )
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    items = data.get("items") if isinstance(data, dict) else []
    return [dict(item) for item in items or [] if isinstance(item, dict)]


def _parse_api_time(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def find_recent_order(
    *,
    cdk_key: str,
    account_email: str,
    created_after: datetime,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any] | None:
    expected_email = str(account_email or "").strip().lower()
    candidates: list[dict[str, Any]] = []
    for order in list_orders(
        cdk_key=cdk_key,
        api_base=api_base,
        timeout=timeout,
        session=session,
    ):
        if str(order.get("channel") or "").upper() != "KAKAO_KK":
            continue
        if str(order.get("mode") or "").upper() != "READY_LINK":
            continue
        if expected_email and str(order.get("email") or "").strip().lower() != expected_email:
            continue
        created_at = _parse_api_time(order.get("createdAt"))
        if created_at is None or created_at < created_after:
            continue
        candidates.append(order)
    candidates.sort(key=lambda item: str(item.get("createdAt") or ""), reverse=True)
    return candidates[0] if candidates else None


def submit_order(
    session_cookie: str,
    payment_url: str,
    *,
    cdk_key: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 75.0,
    session: requests.Session | None = None,
    account_email: str = "",
    max_attempts: int = 2,
    retry_delay: float = 3.0,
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
            "payment_url_required", "韩国 API 支付需要本地生成的 NicePay 长链接"
        )
    if not key:
        raise KakaoOpenApiError("cdk_required", "韩国 API 支付需要 CDK")

    client = session or requests.Session()
    attempts = max(1, int(max_attempts))
    started_at = datetime.now(timezone.utc)
    last_error: KakaoOpenApiError | None = None
    for attempt in range(1, attempts + 1):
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
            last_error = KakaoOpenApiError(
                "order_submit_timeout",
                "韩国支付订单提交超时，订单是否创建暂时无法确认",
                uncertain=True,
            )
            last_error.__cause__ = exc
        except requests.RequestException as exc:
            last_error = KakaoOpenApiError(
                "order_submit_network_error",
                f"连接韩国支付 API 失败：{type(exc).__name__}",
                uncertain=True,
            )
            last_error.__cause__ = exc
        else:
            body = _body(response)
            if response.status_code == 201:
                data = dict(body.get("data") or {}) if isinstance(body.get("data"), dict) else {}
                return _order_result(data)
            code, message, details = _error(
                body, f"韩国支付订单提交失败（HTTP {response.status_code}）"
            )
            last_error = KakaoOpenApiError(
                code,
                message,
                status_code=int(response.status_code),
                uncertain=response.status_code >= 500,
                details=details,
            )

        if not last_error.uncertain:
            raise last_error
        time.sleep(max(0.0, float(retry_delay)))
        try:
            recovered = find_recent_order(
                cdk_key=key,
                account_email=account_email,
                created_after=started_at,
                api_base=api_base,
                timeout=min(30.0, float(timeout)),
                session=client,
            )
        except KakaoOpenApiError:
            recovered = None
        if recovered:
            return _order_result({"order": recovered}, recovered=True)
        if attempt >= attempts:
            raise last_error

    raise last_error or KakaoOpenApiError("order_submit_failed", "韩国支付订单提交失败")


def get_order_by_cdk(
    order_id: str,
    *,
    cdk_key: str,
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 30.0,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    normalized_id = str(order_id or "").strip()
    for order in list_orders(
        cdk_key=cdk_key,
        api_base=api_base,
        timeout=timeout,
        session=session,
    ):
        if str(order.get("id") or "").strip() == normalized_id:
            return order
    raise KakaoOpenApiError(
        "order_not_found",
        "韩国支付订单暂未出现在 CDK 订单列表中",
        status_code=404,
        uncertain=True,
    )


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
            body, f"查询韩国支付订单状态失败（HTTP {response.status_code}）"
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
