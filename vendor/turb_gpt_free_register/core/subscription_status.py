"""Read the current ChatGPT subscription for a stored account token."""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterable
from typing import Any

from curl_cffi import requests as curl_requests


CHECK_URL = "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27"
SUBSCRIPTIONS_URL = "https://chatgpt.com/backend-api/subscriptions"
CANCEL_SUBSCRIPTION_URL = "https://chatgpt.com/backend-api/subscriptions/cancel"
TRIAL_COUPON_URL = "https://chatgpt.com/backend-api/promo_campaign/check_coupon"
TRIAL_COUPONS = (
    "plus-1-month-free",
    "team-1-month-free",
    "pro-1-month-free",
)
_TRANSIENT_PROXY_ERRORS = {
    "network_error",
    "http_403",
    "rate_limited",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
}


class SubscriptionStatusError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = "subscription_check_failed",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "subscription_check_failed")
        self.status_code = status_code


def _token_payload(access_token: str) -> dict[str, Any]:
    token = str(access_token or "").strip()
    parts = token.split(".")
    if len(parts) < 2:
        raise SubscriptionStatusError("账号 Access Token 格式无效", error_code="invalid_token")
    encoded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded).decode("utf-8"))
    except Exception as exc:
        raise SubscriptionStatusError(
            "账号 Access Token 无法解析",
            error_code="invalid_token",
        ) from exc
    if not isinstance(payload, dict):
        raise SubscriptionStatusError("账号 Access Token 内容无效", error_code="invalid_token")
    expires_at = payload.get("exp")
    if isinstance(expires_at, (int, float)) and float(expires_at) <= time.time():
        raise SubscriptionStatusError("账号 Access Token 已过期", error_code="token_expired")
    return payload


def validate_access_token(access_token: str) -> dict[str, Any]:
    """Validate JWT shape and expiry without making a network request."""
    return _token_payload(access_token)


def probe_trial_eligibility(
    access_token: str,
    *,
    timeout: float = 25.0,
    proxy: str = "",
    session_token: str = "",
    cookies: str = "",
    coupons: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Check the coupon endpoint without creating a checkout session."""

    token = str(access_token or "").strip()
    token_payload = _token_payload(token)
    token_auth = token_payload.get("https://api.openai.com/auth")
    token_auth = token_auth if isinstance(token_auth, dict) else {}
    account_id = str(token_auth.get("chatgpt_account_id") or "").strip()
    offers: list[dict[str, Any]] = []
    for raw_coupon in coupons or TRIAL_COUPONS:
        coupon = str(raw_coupon or "").strip()
        if not coupon:
            continue
        request_kwargs: dict[str, Any] = {
            "headers": {
                **_subscription_headers(token, account_id, session_token, cookies),
                "Accept": "application/json",
                "Accept-Language": "en-US,en;q=0.9",
                "OAI-Language": "en-US",
                "Origin": "https://chatgpt.com",
                "Referer": "https://chatgpt.com/",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
                ),
            },
            "params": {
                "coupon": coupon,
                "is_coupon_from_query_param": "true",
            },
            "impersonate": "chrome136",
            "timeout": max(3.0, float(timeout)),
        }
        if str(proxy or "").strip():
            request_kwargs["proxy"] = str(proxy).strip()
        try:
            response = curl_requests.get(TRIAL_COUPON_URL, **request_kwargs)
            status_code = int(response.status_code)
            if status_code in {401, 403}:
                _raise_subscription_http_error(response, "trial eligibility check")
            try:
                payload = response.json()
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            state = str(payload.get("state") or "").strip().lower()
            offers.append(
                {
                    "coupon": coupon,
                    "http": status_code,
                    "state": state,
                    "eligible": status_code == 200 and state == "eligible",
                }
            )
        except SubscriptionStatusError:
            raise
        except Exception as exc:
            offers.append(
                {
                    "coupon": coupon,
                    "http": 0,
                    "state": "",
                    "eligible": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:160]}",
                }
            )

    eligible_offers = [str(item["coupon"]) for item in offers if item.get("eligible")]
    primary = next(
        (item for item in offers if item.get("coupon") == "plus-1-month-free"),
        offers[0] if offers else {},
    )
    successful = [item for item in offers if int(item.get("http") or 0) > 0]
    return {
        "ok": bool(successful),
        "eligible": bool(eligible_offers) if successful else None,
        "state": str(primary.get("state") or ""),
        "offers": eligible_offers,
        "probes": offers,
        "source": "chatgpt_check_coupon",
    }


def _chatgpt_account_id(access_token: str, explicit_account_id: str = "") -> str:
    explicit = str(explicit_account_id or "").strip()
    if explicit:
        return explicit
    payload = _token_payload(access_token)
    auth = payload.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    account_id = str(auth.get("chatgpt_account_id") or "").strip()
    if not account_id:
        raise SubscriptionStatusError(
            "账号 Access Token 缺少 ChatGPT account_id",
            error_code="account_id_missing",
        )
    return account_id


def _subscription_headers(
    access_token: str,
    account_id: str,
    session_token: str = "",
    cookies: str = "",
) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "ChatGPT-Account-Id": account_id,
        "OAI-Device-Id": str(uuid.uuid4()),
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
        ),
    }
    token = str(access_token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    cookie_header = str(cookies or "").strip()
    browser_session = str(session_token or "").strip()
    if cookie_header:
        headers["Cookie"] = cookie_header
    elif browser_session:
        headers["Cookie"] = f"__Secure-next-auth.session-token={browser_session}"
    return headers


def _raise_subscription_http_error(response: Any, action: str) -> None:
    status_code = int(response.status_code)
    if 200 <= status_code < 300:
        return
    if status_code == 401:
        raise SubscriptionStatusError(
            "账号 Access Token 已失效",
            error_code="unauthorized",
            status_code=status_code,
        )
    if status_code == 403:
        raise SubscriptionStatusError(
            f"ChatGPT 拒绝{action}（HTTP 403）",
            error_code="http_403",
            status_code=status_code,
        )
    if status_code == 429:
        raise SubscriptionStatusError(
            f"ChatGPT {action}请求过于频繁，请稍后重试",
            error_code="rate_limited",
            status_code=status_code,
        )
    raise SubscriptionStatusError(
        f"ChatGPT {action}失败（HTTP {status_code}）",
        error_code=f"http_{status_code}",
        status_code=status_code,
    )


def fetch_subscription_details(
    access_token: str,
    *,
    account_id: str = "",
    session_token: str = "",
    cookies: str = "",
    timeout: float = 25.0,
    proxy: str = "",
) -> dict[str, Any]:
    """Read the billing subscription record used by the ChatGPT settings page."""

    token = str(access_token or "").strip()
    resolved_account_id = _chatgpt_account_id(token, account_id)
    request_kwargs: dict[str, Any] = {
        "headers": _subscription_headers(token, resolved_account_id, session_token, cookies),
        "params": {"account_id": resolved_account_id},
        "impersonate": "chrome136",
        "timeout": max(3.0, float(timeout)),
    }
    if str(proxy or "").strip():
        request_kwargs["proxy"] = str(proxy).strip()
    try:
        response = curl_requests.get(SUBSCRIPTIONS_URL, **request_kwargs)
    except Exception as exc:
        raise SubscriptionStatusError(
            f"ChatGPT 订阅详情查询网络失败：{type(exc).__name__}",
            error_code="network_error",
        ) from exc
    _raise_subscription_http_error(response, "订阅详情查询")
    try:
        payload = response.json()
    except Exception as exc:
        raise SubscriptionStatusError(
            "ChatGPT 返回了非 JSON 订阅详情",
            error_code="invalid_response",
            status_code=int(response.status_code),
        ) from exc
    if not isinstance(payload, dict):
        raise SubscriptionStatusError(
            "ChatGPT 返回了无效订阅详情",
            error_code="invalid_response",
            status_code=int(response.status_code),
        )
    return {
        "account_id": resolved_account_id,
        "plan_type": str(payload.get("plan_type") or "").strip().lower(),
        "active_until": payload.get("active_until"),
        "will_renew": payload.get("will_renew"),
        "cancellation_outcome": payload.get("cancellation_outcome"),
        "billing_currency": payload.get("billing_currency"),
        "is_delinquent": payload.get("is_delinquent"),
    }


def cancel_subscription(
    access_token: str,
    *,
    account_id: str = "",
    session_token: str = "",
    cookies: str = "",
    timeout: float = 25.0,
    proxy: str = "",
) -> dict[str, Any]:
    """Cancel renewal idempotently and verify the post-cancel billing state."""

    token = str(access_token or "").strip()
    resolved_account_id = _chatgpt_account_id(token, account_id)
    before = fetch_subscription_details(
        token,
        account_id=resolved_account_id,
        session_token=session_token,
        cookies=cookies,
        timeout=timeout,
        proxy=proxy,
    )
    if before.get("will_renew") is False:
        return {
            "ok": True,
            "already_cancelled": True,
            "account_id": resolved_account_id,
            "before": before,
            "after": before,
            "returned_amount": None,
        }

    request_kwargs: dict[str, Any] = {
        "headers": _subscription_headers(token, resolved_account_id, session_token, cookies),
        "json": {"account_id": resolved_account_id},
        "impersonate": "chrome136",
        "timeout": max(3.0, float(timeout)),
    }
    if str(proxy or "").strip():
        request_kwargs["proxy"] = str(proxy).strip()
    try:
        response = curl_requests.post(CANCEL_SUBSCRIPTION_URL, **request_kwargs)
    except Exception as exc:
        raise SubscriptionStatusError(
            f"ChatGPT 取消订阅网络失败：{type(exc).__name__}",
            error_code="network_error",
        ) from exc
    _raise_subscription_http_error(response, "取消订阅")
    try:
        cancel_payload = response.json()
    except Exception:
        cancel_payload = {}
    if not isinstance(cancel_payload, dict):
        cancel_payload = {}

    after: dict[str, Any] = {}
    for attempt in range(4):
        if attempt:
            time.sleep(0.8)
        after = fetch_subscription_details(
            token,
            account_id=resolved_account_id,
            session_token=session_token,
            timeout=timeout,
            proxy=proxy,
        )
        if after.get("will_renew") is False:
            break
    if after.get("will_renew") is not False:
        raise SubscriptionStatusError(
            "取消请求已提交，但未确认到 will_renew=false",
            error_code="cancellation_not_confirmed",
        )
    return {
        "ok": True,
        "already_cancelled": False,
        "account_id": resolved_account_id,
        "before": before,
        "after": after,
        "returned_amount": cancel_payload.get("returned_amount"),
    }


def _normalized_plan(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("_", "").replace("-", "")
    if not raw:
        return ""
    if "enterprise" in raw:
        return "enterprise"
    if "business" in raw or "team" in raw:
        return "team"
    if "plus" in raw:
        return "plus"
    if "pro" in raw:
        return "pro"
    if "free" in raw:
        return "free"
    return ""


def _ordered_account_entries(
    payload: dict[str, Any],
    preferred_account_id: str,
) -> list[tuple[str, dict[str, Any]]]:
    accounts = payload.get("accounts")
    if isinstance(accounts, list):
        normalized_accounts: dict[str, dict[str, Any]] = {}
        for index, entry in enumerate(accounts):
            if not isinstance(entry, dict):
                continue
            account = entry.get("account") if isinstance(entry.get("account"), dict) else {}
            account_id = str(
                entry.get("account_id")
                or entry.get("id")
                or account.get("account_id")
                or account.get("id")
                or index
            ).strip()
            normalized_accounts[account_id] = entry
        accounts = normalized_accounts
    if not isinstance(accounts, dict):
        raise SubscriptionStatusError(
            "ChatGPT 订阅响应缺少 accounts",
            error_code="invalid_response",
        )

    keys: list[str] = []

    def add(value: Any) -> None:
        key = str(value or "").strip()
        if key and key in accounts and key not in keys:
            keys.append(key)

    add(preferred_account_id)
    add("default")
    ordering = payload.get("account_ordering")
    if isinstance(ordering, list):
        for value in ordering:
            if isinstance(value, dict):
                add(value.get("account_id") or value.get("id"))
            else:
                add(value)
    for key in accounts:
        add(key)

    return [
        (key, accounts[key])
        for key in keys
        if isinstance(accounts.get(key), dict)
    ]


def parse_subscription_payload(
    payload: dict[str, Any],
    *,
    preferred_account_id: str = "",
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SubscriptionStatusError(
            "ChatGPT 返回了无效订阅响应",
            error_code="invalid_response",
        )

    for account_id, entry in _ordered_account_entries(payload, preferred_account_id):
        account = entry.get("account") if isinstance(entry.get("account"), dict) else {}
        subscription = (
            entry.get("subscription")
            if isinstance(entry.get("subscription"), dict)
            else account.get("subscription")
            if isinstance(account.get("subscription"), dict)
            else {}
        )
        entitlement = (
            entry.get("entitlement")
            if isinstance(entry.get("entitlement"), dict)
            else subscription.get("entitlement")
            if isinstance(subscription.get("entitlement"), dict)
            else {}
        )
        active = None
        for active_value in (
            entitlement.get("has_active_subscription"),
            entitlement.get("is_active"),
            subscription.get("active"),
            subscription.get("is_active"),
            entry.get("has_active_subscription"),
        ):
            if isinstance(active_value, bool):
                active = active_value
                break
        if active is None:
            subscription_state = str(
                subscription.get("status") or entitlement.get("status") or ""
            ).strip().lower()
            if subscription_state in {"active", "trialing"}:
                active = True
            elif subscription_state in {"inactive", "expired", "cancelled", "canceled"}:
                active = False
        entitlement_plan = str(
            entitlement.get("subscription_plan")
            or entitlement.get("plan_type")
            or ""
        ).strip()
        subscription_plan = str(
            subscription.get("plan_type")
            or subscription.get("plan")
            or ""
        ).strip()
        account_plan = str(
            account.get("plan_type")
            or entry.get("plan_type")
            or ""
        ).strip()
        raw_plan = subscription_plan or entitlement_plan or account_plan
        plan_type = (
            _normalized_plan(subscription_plan)
            or _normalized_plan(account_plan)
            or _normalized_plan(entitlement_plan)
        )
        if not plan_type:
            continue
        if active is None:
            active = plan_type != "free"

        return {
            "account_id": "" if account_id == "default" else account_id,
            "plan_type": plan_type,
            "raw_plan": raw_plan or account_plan or plan_type,
            "active": bool(active),
            "source": "chatgpt_accounts_check",
        }

    raise SubscriptionStatusError(
        "ChatGPT 订阅响应未包含可识别的当前套餐",
        error_code="unknown_plan",
    )


def is_plus_subscription(result: dict[str, Any]) -> bool:
    """Treat the AT-reported current Plus plan as authoritative."""
    return _normalized_plan(result.get("plan_type")) == "plus"


def is_active_plus(result: dict[str, Any]) -> bool:
    """Compatibility alias; Plus no longer depends on the auxiliary active flag."""
    return is_plus_subscription(result)


def _verify_subscription_once(
    access_token: str,
    *,
    timeout: float = 25.0,
    proxy: str = "",
    session_token: str = "",
    cookies: str = "",
) -> dict[str, Any]:
    token = str(access_token or "").strip()
    payload = _token_payload(token)
    auth = payload.get("https://api.openai.com/auth")
    if not isinstance(auth, dict):
        auth = {}
    account_id = str(auth.get("chatgpt_account_id") or "").strip()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "ChatGPT-Account-Id": account_id,
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        ),
    }
    if str(cookies or "").strip():
        headers["Cookie"] = str(cookies).strip()
    elif str(session_token or "").strip():
        headers["Cookie"] = f"__Secure-next-auth.session-token={str(session_token).strip()}"
    try:
        request_kwargs: dict[str, Any] = {
            "headers": headers,
            "impersonate": "chrome136",
            "timeout": max(3.0, float(timeout)),
        }
        if str(proxy or "").strip():
            request_kwargs["proxy"] = str(proxy).strip()
        response = curl_requests.get(
            CHECK_URL,
            **request_kwargs,
        )
    except Exception as exc:
        curl_code = getattr(exc, "code", None)
        detail = f"，curl={curl_code}" if curl_code is not None else ""
        raise SubscriptionStatusError(
            f"ChatGPT 订阅查询网络失败：{type(exc).__name__}{detail}",
            error_code="network_error",
        ) from exc

    status_code = int(response.status_code)
    if status_code == 401:
        raise SubscriptionStatusError(
            "账号 Access Token 已失效",
            error_code="unauthorized",
            status_code=status_code,
        )
    if status_code == 403:
        raise SubscriptionStatusError(
            "ChatGPT 拒绝订阅查询（HTTP 403）",
            error_code="http_403",
            status_code=status_code,
        )
    if status_code == 429:
        raise SubscriptionStatusError(
            "ChatGPT 订阅查询过于频繁，请稍后重试",
            error_code="rate_limited",
            status_code=status_code,
        )
    if not 200 <= status_code < 300:
        raise SubscriptionStatusError(
            f"ChatGPT 订阅查询失败（HTTP {status_code}）",
            error_code=f"http_{status_code}",
            status_code=status_code,
        )

    try:
        result_payload = response.json()
    except Exception as exc:
        raise SubscriptionStatusError(
            "ChatGPT 返回了非 JSON 订阅响应",
            error_code="invalid_response",
            status_code=status_code,
        ) from exc
    return parse_subscription_payload(result_payload, preferred_account_id=account_id)


def verify_subscription(
    access_token: str,
    *,
    timeout: float = 25.0,
    proxy: str = "",
    proxy_pool_chain: str = "",
    fallback_proxies: Iterable[str] | None = None,
    use_proxy_pool: bool = False,
    proxy_attempts: int = 3,
    session_token: str = "",
    cookies: str = "",
) -> dict[str, Any]:
    """Verify through the proxy pool first, then optional fallback routes."""
    token = str(access_token or "").strip()
    if proxy:
        return _verify_subscription_once(token, timeout=timeout, proxy=proxy, session_token=session_token, cookies=cookies)

    fallbacks: list[str] = []
    for value in fallback_proxies or ():
        candidate = str(value or "").strip()
        if candidate and candidate not in fallbacks:
            fallbacks.append(candidate)
    if not fallbacks and not use_proxy_pool:
        return _verify_subscription_once(token, timeout=timeout, session_token=session_token, cookies=cookies)

    # Reject malformed/expired tokens before claiming any shared proxy cursor.
    _token_payload(token)
    last_error: SubscriptionStatusError | None = None
    attempted_routes = 0
    chain_proxy = str(proxy_pool_chain or "").strip()

    if use_proxy_pool:
        try:
            from config import proxy as proxy_config
        except Exception as exc:
            raise SubscriptionStatusError(
                f"订阅验证代理池加载失败：{type(exc).__name__}",
                error_code="proxy_pool_error",
            ) from exc

        attempts = max(1, min(10, int(proxy_attempts or 1)))
        pool_had_proxy = False
        for _attempt in range(attempts):
            try:
                selected_proxy = str(proxy_config.pick_proxy() or "").strip()
            except Exception as exc:
                raise SubscriptionStatusError(
                    f"订阅验证代理池读取失败：{type(exc).__name__}: {exc}",
                    error_code="proxy_pool_error",
                ) from exc
            if not selected_proxy:
                break
            pool_had_proxy = True
            attempted_routes += 1
            chain = None
            try:
                request_proxy = selected_proxy
                if chain_proxy and selected_proxy != chain_proxy:
                    from core.proxy_chain import LocalProxyChain

                    chain = LocalProxyChain(selected_proxy, chain_proxy)
                    request_proxy = chain.start()
                return _verify_subscription_once(
                    token,
                    timeout=timeout,
                    proxy=request_proxy,
                    session_token=session_token,
                    cookies=cookies,
                )
            except SubscriptionStatusError as exc:
                last_error = exc
                if exc.error_code not in _TRANSIENT_PROXY_ERRORS:
                    raise
            except Exception as exc:
                last_error = SubscriptionStatusError(
                    f"订阅验证代理链建立失败：{type(exc).__name__}",
                    error_code="network_error",
                )
            finally:
                if chain is not None:
                    chain.close()

        if not pool_had_proxy and not fallbacks:
            raise SubscriptionStatusError(
                "订阅验证代理池为空",
                error_code="proxy_pool_empty",
            )

    for fallback_proxy in fallbacks:
        attempted_routes += 1
        try:
            return _verify_subscription_once(
                token,
                timeout=timeout,
                proxy=fallback_proxy,
                session_token=session_token,
                cookies=cookies,
            )
        except SubscriptionStatusError as exc:
            last_error = exc
            if exc.error_code not in _TRANSIENT_PROXY_ERRORS:
                raise

    if last_error is not None:
        raise SubscriptionStatusError(
            f"订阅验证代理池和本地代理均失败（已尝试 {attempted_routes} 条）：{last_error}",
            error_code=last_error.error_code,
            status_code=last_error.status_code,
        ) from last_error
    raise SubscriptionStatusError(
        "订阅验证代理池未返回结果",
        error_code="proxy_pool_error",
    )
