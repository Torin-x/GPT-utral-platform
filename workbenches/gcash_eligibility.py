from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import ExitStack
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from sqlmodel import Session

from core.db import AccountOverviewModel, engine


GCASH_ELIGIBILITY_CACHE_SECONDS = max(
    300,
    int(os.getenv("GCASH_ELIGIBILITY_CACHE_SECONDS", "21600") or 21600),
)
GCASH_ELIGIBILITY_ERROR_CACHE_SECONDS = max(
    30,
    int(os.getenv("GCASH_ELIGIBILITY_ERROR_CACHE_SECONDS", "300") or 300),
)
GCASH_ELIGIBILITY_CONCURRENCY = max(
    1,
    min(20, int(os.getenv("GCASH_ELIGIBILITY_CONCURRENCY", "15") or 15)),
)
# v4: eligibility means payment-method availability only; checkout price and
# payment confirmation are intentionally not part of the result.
GCASH_ELIGIBILITY_RULE_VERSION = 4

_EXECUTOR = ThreadPoolExecutor(
    max_workers=GCASH_ELIGIBILITY_CONCURRENCY,
    thread_name_prefix="gcash-eligibility",
)
_FUTURE_LOCK = threading.Lock()
_FUTURES: dict[tuple[int, str], Future] = {}


class GcashIneligibleError(RuntimeError):
    error_code = "gcash_ineligible"


def _probe_error_text(exc: Exception | str) -> str:
    return str(exc or "").strip()


def _is_checkout_unusual_activity(exc: Exception | str) -> bool:
    lowered = _probe_error_text(exc).lower()
    return (
        "checkout create failed" in lowered
        and "unusual activity" in lowered
    )


def _probe_failure_reason(exc: Exception | str) -> str:
    if _is_checkout_unusual_activity(exc):
        return "gcash_checkout_unusual_activity"
    return "local_eligibility_probe_failed"


def gcash_token_fingerprint(access_token: str) -> str:
    token = str(access_token or "").strip()
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""


def _utc_iso(timestamp: float | None = None) -> str:
    return datetime.fromtimestamp(
        float(timestamp if timestamp is not None else time.time()),
        timezone.utc,
    ).isoformat().replace("+00:00", "Z")


def public_gcash_eligibility(payload: dict[str, Any] | None) -> dict[str, Any]:
    source = dict(payload or {})
    return {
        key: source.get(key)
        for key in (
            "status",
            "eligible",
            "valid",
            "outcome",
            "checkout_amount",
            "checkout_amount_display",
            "checkout_amount_is_zero",
            "payment_method_available",
            "promotion_enabled",
            "reason",
            "message",
            "retryable",
            "checked_at",
            "expires_at",
            "token_fingerprint",
            "rule_version",
            "confirmation_attempts",
            "confirmation_reason",
            "confirmation_distinct_route",
        )
        if source.get(key) not in (None, "")
    }


def gcash_eligibility_from_summary(
    summary: dict[str, Any] | None,
    *,
    access_token: str = "",
    now: float | None = None,
    allow_expired: bool = False,
) -> dict[str, Any] | None:
    state = dict((summary or {}).get("gcash_eligibility") or {})
    if not state:
        return None
    try:
        rule_version = int(state.get("rule_version") or 0)
    except (TypeError, ValueError):
        return None
    if rule_version != GCASH_ELIGIBILITY_RULE_VERSION:
        return None
    try:
        expires_at = float(state.get("expires_at") or 0)
    except (TypeError, ValueError):
        return None
    if not allow_expired and expires_at <= float(now if now is not None else time.time()):
        return None
    fingerprint = gcash_token_fingerprint(access_token)
    if fingerprint and str(state.get("token_fingerprint") or "") != fingerprint:
        return None
    return public_gcash_eligibility(state)


def load_cached_gcash_eligibility(
    account_id: int,
    access_token: str = "",
) -> dict[str, Any] | None:
    normalized_id = int(account_id or 0)
    if normalized_id <= 0:
        return None
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, normalized_id)
        if overview is None:
            return None
        return gcash_eligibility_from_summary(
            overview.get_summary(),
            access_token=access_token,
        )


def load_saved_gcash_eligibility(
    account_id: int,
    access_token: str = "",
) -> dict[str, Any] | None:
    """Load the last result even when its cache TTL has expired.

    This is used only to decide whether a definitive eligible/ineligible
    account should be skipped by the manual batch button. Expired unknown
    results must still be rechecked.
    """
    normalized_id = int(account_id or 0)
    if normalized_id <= 0:
        return None
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, normalized_id)
        if overview is None:
            return None
        return gcash_eligibility_from_summary(
            overview.get_summary(),
            access_token=access_token,
            allow_expired=True,
        )


def gcash_eligibility_check_pending(account_id: int, access_token: str = "") -> bool:
    """Return whether an uncached eligibility probe is currently running."""
    key = _future_key(account_id, access_token)
    with _FUTURE_LOCK:
        future = _FUTURES.get(key)
        return bool(future is not None and not future.done())


def persist_gcash_eligibility(
    account_id: int,
    access_token: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    state = public_gcash_eligibility(
        {
            **dict(result or {}),
            "token_fingerprint": gcash_token_fingerprint(access_token),
            "rule_version": GCASH_ELIGIBILITY_RULE_VERSION,
        }
    )
    normalized_id = int(account_id or 0)
    if normalized_id <= 0:
        return state
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, normalized_id)
        if overview is None:
            overview = AccountOverviewModel(account_id=normalized_id)
        summary = overview.get_summary()
        summary["gcash_eligibility"] = state
        overview.set_summary(summary)
        overview.updated_at = datetime.now(timezone.utc)
        session.add(overview)
        session.commit()
    return state


def _proxy_lines(raw_pool: str, gcash_core) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    for raw in str(raw_pool or "").splitlines():
        proxy = gcash_core.normalize_proxy_url(raw, default_scheme="socks5h")
        if proxy and proxy not in seen:
            seen.add(proxy)
            proxies.append(proxy)
    return proxies


def _run_local_probe(
    access_token: str,
    *,
    email: str,
    config: dict[str, Any],
    excluded_route_keys: set[str] | None = None,
) -> dict[str, Any]:
    from vendor.turb_gpt_free_register.core.gcash_source import core as gcash_core

    checkout_proxies = _proxy_lines(
        str(config.get("gcash_checkout_proxy_pool") or ""),
        gcash_core,
    )
    promotion_proxies = _proxy_lines(
        str(config.get("gcash_promotion_proxy_pool") or ""),
        gcash_core,
    )
    if not checkout_proxies or not promotion_proxies:
        raise RuntimeError("GCash eligibility probe requires both proxy pools")
    configured_local_proxy = str(config.get("local_proxy") or "").strip()
    if not configured_local_proxy:
        from infrastructure.config_repository import ConfigRepository

        configured_local_proxy = ConfigRepository().get_global_local_proxy_url()
    local_proxy = gcash_core.normalize_proxy_url(configured_local_proxy)
    max_attempts = max(
        1,
        min(
            8,
            int(
                config.get("gcash_eligibility_attempts")
                or config.get("gcash_max_attempts")
                or 5
            ),
        ),
    )
    unusual_activity_attempts = max(
        1,
        min(
            max_attempts,
            8,
            int(config.get("gcash_eligibility_unusual_activity_attempts") or 5),
        ),
    )
    excluded = set(excluded_route_keys or set())
    attempted_routes: set[str] = set()
    all_route_keys = {
        hashlib.sha256(f"{checkout_proxy}\0{promotion_proxy}".encode("utf-8")).hexdigest()
        for checkout_proxy in checkout_proxies
        for promotion_proxy in promotion_proxies
    }
    last_error: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        available_route_keys = all_route_keys - excluded - attempted_routes
        if not available_route_keys:
            # There is no different node left. Retrying the same route cannot
            # improve a route-specific risk-control response.
            if attempted_routes:
                break
            available_route_keys = all_route_keys - excluded
            if not available_route_keys:
                available_route_keys = all_route_keys
        route_key = random.choice(tuple(available_route_keys))
        attempted_routes.add(route_key)
        checkout_proxy, promotion_proxy = next(
            (
                (checkout_candidate, promotion_candidate)
                for checkout_candidate in checkout_proxies
                for promotion_candidate in promotion_proxies
                if hashlib.sha256(
                    f"{checkout_candidate}\0{promotion_candidate}".encode("utf-8")
                ).hexdigest()
                == route_key
            ),
            (checkout_proxies[0], promotion_proxies[0]),
        )
        try:
            with ExitStack() as proxy_stack:
                checkout_effective = checkout_proxy
                promotion_effective = promotion_proxy
                if local_proxy:
                    checkout_effective = proxy_stack.enter_context(
                        gcash_core.ProxyChainServer(local_proxy, checkout_proxy)
                    ).url
                    promotion_effective = proxy_stack.enter_context(
                        gcash_core.ProxyChainServer(local_proxy, promotion_proxy)
                    ).url
                result = gcash_core.check_opll_ph_gcash_eligibility(
                    access_token,
                    checkout_effective,
                    promotion_effective,
                    chatgpt_cookie=str(config.get("chatgpt_cookie") or ""),
                    billing_email=email,
                )
                return {**dict(result or {}), "_probe_route_key": route_key}
        except Exception as exc:
            last_error = exc
            lowered = str(exc or "").lower()
            retryable = any(
                marker in lowered
                for marker in (
                    "proxy",
                    "connection",
                    "remote end closed",
                    "timeout",
                    "timed out",
                    "dns",
                    "tls",
                )
            )
            # ChatGPT sometimes rejects a checkout route with a short-lived
            # risk-control response. Walk several distinct routes, but keep a
            # dedicated cap so a single account cannot consume the whole job.
            if "checkout create failed" in lowered and "unusual activity" in lowered:
                retryable = attempt < unusual_activity_attempts
            if not retryable or attempt >= max_attempts:
                raise
    if last_error is not None:
        raise last_error
    raise RuntimeError("GCash local eligibility probe was not executed")


def check_gcash_eligibility(
    access_token: str,
    *,
    account_id: int = 0,
    email: str = "",
    config: dict[str, Any] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    token = str(access_token or "").strip()
    if not token:
        raise ValueError("GCash eligibility check requires an access token")
    cached = load_cached_gcash_eligibility(account_id, token)
    if cached is not None and not force:
        return cached

    now = time.time()
    try:
        result = dict(
            _run_local_probe(
                token,
                email=str(email or "").strip(),
                config=dict(config or {}),
            )
            or {}
        )
        first_route_key = str(result.pop("_probe_route_key", "") or "")
        # Missing GCash is a definitive method-availability result. Since the
        # probe no longer evaluates price/confirmation, do not spend a second
        # full checkout request trying to reconfirm it.
        if (
            result.get("eligible") is False
            and str(result.get("reason") or "").strip()
            == "gcash_payment_method_unavailable"
        ):
            pass
        elif result.get("eligible") is False:
            first_reason = str(result.get("reason") or "gcash_ineligible").strip()
            if progress_callback is not None:
                progress_callback(
                    {
                        "stage": "gcash_eligibility_confirm",
                        "message": "首次检测无资格，正在更换代理进行二次确认",
                        "attempt": 2,
                        "max_attempts": 2,
                        "reason": first_reason,
                    }
                )
            try:
                confirmation = dict(
                    _run_local_probe(
                        token,
                        email=str(email or "").strip(),
                        config=dict(config or {}),
                        excluded_route_keys={first_route_key} if first_route_key else None,
                    )
                    or {}
                )
                confirmation_route_key = str(
                    confirmation.pop("_probe_route_key", "") or ""
                )
                confirmation_reason = str(
                    confirmation.get("reason") or "gcash_ineligible"
                ).strip()
                confirmation_distinct_route = bool(
                    first_route_key
                    and confirmation_route_key
                    and first_route_key != confirmation_route_key
                )
                same_definitive_negative = bool(
                    confirmation.get("eligible") is False
                    and confirmation_reason == first_reason
                    and confirmation_distinct_route
                )
                if same_definitive_negative:
                    result = {
                        **confirmation,
                        "confirmation_attempts": 2,
                        "confirmation_reason": confirmation_reason,
                        "confirmation_distinct_route": confirmation_distinct_route,
                    }
                elif confirmation.get("eligible") is True:
                    result = {
                        **confirmation,
                        "confirmation_attempts": 2,
                        "confirmation_reason": first_reason,
                    }
                else:
                    result = {
                        "eligible": None,
                        "reason": "gcash_ineligibility_not_confirmed",
                        "message": (
                            "The first ineligible result was not confirmed; "
                            "the account was not excluded"
                        ),
                        "retryable": True,
                        "confirmation_attempts": 2,
                        "confirmation_reason": first_reason,
                    }
            except Exception as confirmation_exc:
                confirmation_failure_reason = _probe_failure_reason(confirmation_exc)
                confirmation_message = (
                    "Checkout 被 ChatGPT 风控拦截，无法完成 GCash 资格确认；可稍后更换代理后重试。"
                    if confirmation_failure_reason == "gcash_checkout_unusual_activity"
                    else (
                        "The first ineligible result could not be confirmed; "
                        f"the account was not excluded ({type(confirmation_exc).__name__})"
                    )
                )
                result = {
                    "eligible": None,
                    "reason": confirmation_failure_reason
                    if confirmation_failure_reason == "gcash_checkout_unusual_activity"
                    else "gcash_ineligibility_confirmation_failed",
                    "message": confirmation_message[:500],
                    "retryable": True,
                    "confirmation_attempts": 2,
                    "confirmation_reason": first_reason,
                }
        definitive = result.get("eligible") in {True, False}
        state = public_gcash_eligibility(
            {
                **result,
                "status": (
                    "eligible"
                    if result.get("eligible") is True
                    else "ineligible"
                    if result.get("eligible") is False
                    else "unknown"
                ),
                "valid": definitive,
                "outcome": (
                    "eligible"
                    if result.get("eligible") is True
                    else "ineligible"
                    if result.get("eligible") is False
                    else "unknown"
                ),
                "retryable": not definitive,
                "checked_at": _utc_iso(now),
                "expires_at": int(
                    now
                    + (
                        GCASH_ELIGIBILITY_CACHE_SECONDS
                        if definitive
                        else GCASH_ELIGIBILITY_ERROR_CACHE_SECONDS
                    )
                ),
            }
        )
    except Exception as exc:
        reason = _probe_failure_reason(exc)
        if reason == "gcash_checkout_unusual_activity":
            message = (
                "Checkout 被 ChatGPT 风控拦截，暂时无法确认 GCash 资格；"
                "可稍后更换代理后重试。"
            )
        else:
            message = f"{type(exc).__name__}: {exc}"
        state = {
            "status": "unknown",
            "reason": reason,
            "message": message[:500],
            "retryable": True,
            "checked_at": _utc_iso(now),
            "expires_at": int(now + GCASH_ELIGIBILITY_ERROR_CACHE_SECONDS),
        }
    return persist_gcash_eligibility(account_id, token, state)


def _future_key(account_id: int, access_token: str) -> tuple[int, str]:
    return int(account_id or 0), gcash_token_fingerprint(access_token)


def _submit_check(item: dict[str, Any], config: dict[str, Any], *, force: bool = False) -> Future:
    account_id = int(item.get("account_id") or 0)
    access_token = str(item.get("access_token") or "").strip()
    key = _future_key(account_id, access_token)
    with _FUTURE_LOCK:
        existing = _FUTURES.get(key)
        if existing is not None and not existing.done():
            return existing
        future = _EXECUTOR.submit(
            check_gcash_eligibility,
            access_token,
            account_id=account_id,
            email=str(item.get("email") or ""),
            config=dict(config or {}),
            force=force,
        )
        _FUTURES[key] = future

    def cleanup(_future: Future) -> None:
        with _FUTURE_LOCK:
            if _FUTURES.get(key) is _future:
                _FUTURES.pop(key, None)

    future.add_done_callback(cleanup)
    return future


def check_gcash_eligibility_many(
    items: Iterable[dict[str, Any]],
    *,
    config: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    normalized = [
        dict(item)
        for item in items
        if int(item.get("account_id") or 0) > 0
        and str(item.get("access_token") or "").strip()
    ]
    results: dict[int, dict[str, Any]] = {}
    pending: dict[Future, int] = {}
    for item in normalized:
        account_id = int(item["account_id"])
        cached = load_cached_gcash_eligibility(
            account_id,
            str(item.get("access_token") or ""),
        )
        if cached is not None:
            results[account_id] = cached
            continue
        pending[_submit_check(item, config)] = account_id
    for future in as_completed(pending):
        account_id = pending[future]
        try:
            results[account_id] = public_gcash_eligibility(future.result())
        except Exception as exc:
            reason = _probe_failure_reason(exc)
            message = (
                "Checkout 被 ChatGPT 风控拦截，暂时无法确认 GCash 资格；可稍后更换代理后重试。"
                if reason == "gcash_checkout_unusual_activity"
                else f"{type(exc).__name__}: {exc}"
            )
            results[account_id] = {
                "status": "unknown",
                "reason": reason,
                "message": message[:500],
                "retryable": True,
            }
    return results


def schedule_gcash_eligibility_checks(
    items: Iterable[dict[str, Any]],
    *,
    config: dict[str, Any],
    max_new: int = 25,
    force: bool = False,
) -> dict[str, int]:
    scheduled = 0
    cached = 0
    for raw in items:
        item = dict(raw or {})
        account_id = int(item.get("account_id") or 0)
        token = str(item.get("access_token") or "").strip()
        if account_id <= 0 or not token:
            continue
        if not force:
            cached_state = load_cached_gcash_eligibility(account_id, token)
            if cached_state is None:
                cached_state = load_saved_gcash_eligibility(account_id, token)
            if cached_state is not None and cached_state.get("status") in {
                "eligible",
                "ineligible",
            }:
                cached += 1
                continue
        if scheduled >= max(1, int(max_new or 1)):
            continue
        _submit_check(item, config, force=force)
        scheduled += 1
    with _FUTURE_LOCK:
        pending = sum(1 for future in _FUTURES.values() if not future.done())
    return {"scheduled": scheduled, "cached": cached, "pending": pending}
