"""Process boundary between the WebUI batch service and reference Mode5 UPI."""

from __future__ import annotations

import importlib
import multiprocessing
import queue
from contextlib import ExitStack
from typing import Any, Callable

from .upi_proxy import chained_proxy_pool, parse_proxy_lines


DEFAULT_MAX_WORKERS = 10
HARD_MAX_WORKERS = 10
CHECKOUT_PROXY_NODES = 10
PROMOTION_PROXY_NODES = 10
PROVIDER_PROXY_NODES = 10
# Three Mode5 attempts x ten approve workers.  Keeping 30 chained upstreams
# lets the inner sliding window consume 0..9, 10..19 and 20..29 instead of
# wrapping onto the same five/ten exits on every retry.
REFERENCE_PROXY_ATTEMPTS = 30


def normalize_max_workers(value: Any = None) -> int:
    try:
        requested = int(value if value is not None else DEFAULT_MAX_WORKERS)
    except (TypeError, ValueError):
        requested = DEFAULT_MAX_WORKERS
    return max(1, min(HARD_MAX_WORKERS, requested))


def allocate_proxy_slices(
    raw_pool: str,
    account_count: int,
    *,
    target_nodes: int,
    start_cursor: int = 0,
) -> tuple[list[str], dict[str, int]]:
    """Give each account a full rotated pool with a disjoint leading window.

    The reference Mode5 worker uses the leading window for checkout and keeps
    the full pool for approve recovery. Passing only the reserved window loses
    the far-exit recovery behavior that materially affects hit rate.
    """
    proxies = parse_proxy_lines(raw_pool)
    count = max(0, int(account_count))
    if not proxies or count <= 0:
        return [], {
            "pool_size": len(proxies),
            "nodes_per_account": 0,
            "reserved": 0,
            "start": int(start_cursor),
            "end": int(start_cursor),
        }
    if len(proxies) < count:
        raise ValueError(
            f"UPI proxy pool has {len(proxies)} records for {count} accounts; "
            "at least one unique record per account is required"
        )

    nodes_per_account = max(
        1,
        min(max(1, int(target_nodes)), len(proxies) // count or 1),
    )
    start = max(0, int(start_cursor))
    assignments: list[str] = []
    for account_index in range(count):
        base = start + account_index * nodes_per_account
        rotated = [
            proxies[(base + node_index) % len(proxies)]
            for node_index in range(len(proxies))
        ]
        assignments.append("\n".join(rotated))
    reserved = count * nodes_per_account
    return assignments, {
        "pool_size": len(proxies),
        "nodes_per_account": nodes_per_account,
        "view_size": len(proxies),
        "reserved": reserved,
        "start": start,
        "end": start + reserved,
    }


def normalize_result(result: dict[str, Any]) -> dict[str, Any]:
    details = dict(result or {})
    upi_url = str(details.get("upi_url") or details.get("provider_redirect_url") or "").strip()
    checkout_url = str(details.get("long_url") or details.get("provider_redirect_url") or "").strip()
    fields = {
        "hosted_instructions_url": upi_url,
        "chatgpt_checkout_url": checkout_url if checkout_url != upi_url else "",
        "pix_copy_paste": str(details.get("upi_copy_paste") or ""),
        "image_url_png": str(details.get("upi_qr_png") or ""),
        "image_url_svg": str(details.get("upi_qr_svg") or ""),
        "expires_at": details.get("upi_qr_expires_at"),
    }
    return {
        "ok": True,
        "source": "upi_reference_mode5",
        "fields": fields,
        "amount": details.get("amount"),
        "amount_source": details.get("amount_source"),
        "country": "IN",
        "currency": "INR",
        "attempt": details.get("attempts_used"),
        "protocol": {
            "confirmation_mode": str(
                details.get("upi_confirmation_mode") or "reference_mode5_protocol"
            ),
            "promotion_country": str(details.get("promotion_proxy_country") or "BR"),
            "reference_run_dir": str(details.get("reference_run_dir") or ""),
            "reference_stage": str(details.get("reference_stage") or ""),
            "engine_logs": list(details.get("engine_logs") or [])[-80:],
        },
    }


def _chain_worker_proxy_pools(
    payload: dict[str, Any],
    stack: ExitStack,
    log: Callable[[str], None],
) -> tuple[str, str, str]:
    checkout_pool = str(payload.get("checkout_proxy_pool") or "").strip()
    promotion_pool = str(payload.get("promotion_proxy_pool") or "").strip()
    provider_pool = str(payload.get("provider_proxy_pool") or "").strip() or checkout_pool
    local_proxy = str(payload.get("local_proxy") or "").strip()
    if not local_proxy:
        return checkout_pool, promotion_pool, provider_pool

    def chain(raw_pool: str, label: str, country: str) -> str:
        preferred = parse_proxy_lines(raw_pool)[:REFERENCE_PROXY_ATTEMPTS]
        return chained_proxy_pool(
            raw_pool,
            local_proxy,
            label,
            stack,
            default_country=country,
            log=log,
            limit=REFERENCE_PROXY_ATTEMPTS,
            preferred_proxies=preferred,
            preserve_preferred_sessions=True,
        )

    checkout_chained = chain(checkout_pool, "UPI IN", "IN")
    promotion_chained = chain(promotion_pool, "UPI BR", "BR")
    if bool(payload.get("reuse_checkout_for_provider")) or provider_pool == checkout_pool:
        provider_chained = checkout_chained
    else:
        provider_chained = chain(provider_pool, "UPI provider", "IN")
    return checkout_chained, promotion_chained, provider_chained


def _worker_entry(payload: dict[str, Any], events: Any) -> None:
    try:
        module = importlib.import_module("core.upi_core")
        account_id = int(payload.get("account_id") or 0)

        def emit_progress(stage: str, message: str, data: Any = None) -> None:
            events.put({
                "type": "progress",
                "stage": str(stage),
                "message": str(message),
                "data": data if isinstance(data, dict) else {},
            })

        with ExitStack() as stack:
            checkout_pool, promotion_pool, provider_pool = _chain_worker_proxy_pools(
                payload,
                stack,
                lambda message: emit_progress("proxy", message),
            )
            result = module.generate_opll_upi_long_link(
                str(payload.get("access_token") or ""),
                next(iter(checkout_pool.splitlines()), ""),
                next(iter(promotion_pool.splitlines()), ""),
                next(iter(provider_pool.splitlines()), ""),
                cancel_check=lambda: False,
                progress=emit_progress,
                exit_country="IN",
                promotion_country="BR",
                checkout_country="IN",
                billing_mode="trial",
                checkout_proxy_pool=checkout_pool,
                promotion_proxy_pool=promotion_pool,
                provider_proxy_pool=provider_pool,
            )
        result["account_id"] = account_id
        events.put({"type": "result", "result": normalize_result(result)})
    except BaseException as exc:
        events.put({
            "type": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "account_id": int(payload.get("account_id") or 0),
        })
    finally:
        try:
            events.close()
            events.join_thread()
        except (AttributeError, OSError, ValueError):
            pass


def run(
    payload: dict[str, Any],
    *,
    log: Callable[[str], None] | None = None,
    progress: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    context = multiprocessing.get_context("spawn")
    events = context.Queue()
    process = context.Process(
        target=_worker_entry,
        args=(payload, events),
        name="upi-reference-mode5-worker",
    )
    process.start()
    error = ""
    latest_progress_data: dict[str, Any] = {}
    try:
        while True:
            try:
                event = events.get(timeout=0.2)
            except queue.Empty:
                if process.is_alive():
                    continue
                break
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("type") or "")
            if event_type == "progress":
                message = str(event.get("message") or "")
                event_data = event.get("data")
                if isinstance(event_data, dict) and event_data:
                    latest_progress_data.update(event_data)
                if log:
                    log(message)
                if progress:
                    progress(str(event.get("stage") or "upi_reference"), message)
            elif event_type == "result":
                result = event.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError("UPI worker returned an invalid result")
                result.update({
                    key: value
                    for key, value in latest_progress_data.items()
                    if key not in result
                })
                return result
            elif event_type == "error":
                error = str(event.get("error") or "UPI worker failed")
        raise RuntimeError(error or f"UPI worker exited with code {process.exitcode}")
    finally:
        if process.is_alive():
            process.terminate()
        process.join(timeout=5)
        events.close()
        events.join_thread()
