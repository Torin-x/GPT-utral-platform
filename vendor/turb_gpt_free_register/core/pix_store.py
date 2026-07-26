"""Persistent local settings and one-time CDK inventory for PIX automation."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from .upi_proxy import normalize_proxy_pool_text


_ROOT = Path(__file__).resolve().parent.parent
_STATE_FILE = _ROOT / "PIX自动化配置.json"
_LOCK = threading.RLock()
_MAX_USED_PAYMENT_RECORDS = 5000
_RETURNABLE_PAYMENT_OUTCOMES = {"failed", "rejected_amount"}
_RECOVERED = False


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _default_state() -> dict[str, Any]:
    return {
        "version": 1,
        "updated_at": None,
        "extraction_cdks": [],
        "payment_cdks": [],
        "payment_reservations": [],
        "used_payment_cdks": [],
        "local_proxy": "",
        "proxy_pool": "",
        "proxy_cursor": 0,
        "upi_local_proxy": "",
        "upi_checkout_proxy_pool": "",
        "upi_promotion_proxy_pool": "",
        "upi_provider_proxy_pool": "",
        "upi_proxy_cursors": {"checkout": 0, "promotion": 0, "provider": 0},
        "upi_billing_mode": "trial",
        "upi_max_workers": 10,
        "foarge_auth_mode": "api_key",
        "foarge_credential": "",
        "foarge_markup_cny": 0.0,
        "foarge_poll_interval": 10.0,
        "foarge_queue_timeout": 1800.0,
        "foarge_payment_timeout": 1800.0,
        "auto_codex": True,
    }


def _codes(values: Iterable[Any] | None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        value = str(raw or "").strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _fingerprint(code: str) -> str:
    return hashlib.sha256(str(code).encode("utf-8")).hexdigest()


def _mask(code: str) -> str:
    value = str(code or "").strip()
    if len(value) <= 10:
        return "*" * max(4, len(value))
    return f"{value[:5]}…{value[-5:]}"


def _write_locked(state: dict[str, Any]) -> None:
    state["updated_at"] = _now()
    tmp = _STATE_FILE.with_suffix(_STATE_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_STATE_FILE)


def _load_locked() -> dict[str, Any]:
    global _RECOVERED
    state = _default_state()
    if _STATE_FILE.is_file():
        try:
            raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state.update(raw)
        except (OSError, ValueError):
            pass

    state["extraction_cdks"] = _codes(state.get("extraction_cdks"))
    state["payment_cdks"] = _codes(state.get("payment_cdks"))
    state["payment_reservations"] = [
        dict(item) for item in (state.get("payment_reservations") or [])
        if isinstance(item, dict) and item.get("code")
    ]
    state["used_payment_cdks"] = [
        dict(item) for item in (state.get("used_payment_cdks") or [])
        if isinstance(item, dict) and item.get("fingerprint")
    ][-_MAX_USED_PAYMENT_RECORDS:]
    state["local_proxy"] = str(state.get("local_proxy") or "").strip()
    state["proxy_pool"] = str(state.get("proxy_pool") or "").strip()
    state["upi_local_proxy"] = str(state.get("upi_local_proxy") or "").strip()
    for key in (
        "upi_checkout_proxy_pool",
        "upi_promotion_proxy_pool",
        "upi_provider_proxy_pool",
    ):
        state[key] = normalize_proxy_pool_text(str(state.get(key) or ""))
    raw_upi_cursors = state.get("upi_proxy_cursors")
    if not isinstance(raw_upi_cursors, dict):
        raw_upi_cursors = {}
    state["upi_proxy_cursors"] = {}
    for stage in ("checkout", "promotion", "provider"):
        try:
            state["upi_proxy_cursors"][stage] = max(0, int(raw_upi_cursors.get(stage) or 0))
        except (TypeError, ValueError):
            state["upi_proxy_cursors"][stage] = 0
    state["upi_billing_mode"] = "trial"
    auth_mode = str(state.get("foarge_auth_mode") or "api_key").strip().lower()
    state["foarge_auth_mode"] = auth_mode if auth_mode in {"api_key", "pbk"} else "api_key"
    state["foarge_credential"] = str(state.get("foarge_credential") or "").strip()
    try:
        state["foarge_markup_cny"] = max(0.0, float(state.get("foarge_markup_cny") or 0))
        state["foarge_poll_interval"] = max(3.0, float(state.get("foarge_poll_interval") or 10))
        state["foarge_queue_timeout"] = max(60.0, float(state.get("foarge_queue_timeout") or 1800))
        state["foarge_payment_timeout"] = max(60.0, float(state.get("foarge_payment_timeout") or 1800))
    except (TypeError, ValueError):
        state["foarge_markup_cny"] = 0.0
        state["foarge_poll_interval"] = 10.0
        state["foarge_queue_timeout"] = 1800.0
        state["foarge_payment_timeout"] = 1800.0
    try:
        state["proxy_cursor"] = max(0, int(state.get("proxy_cursor") or 0))
    except (TypeError, ValueError):
        state["proxy_cursor"] = 0
    state["auto_codex"] = bool(state.get("auto_codex", True))

    # A process restart makes the outcome of an in-flight payment uncertain.
    # Never put those one-time CDKs back into the available pool.
    if state["payment_reservations"] and not _RECOVERED:
        for reservation in state["payment_reservations"]:
            code = str(reservation.get("code") or "")
            state["used_payment_cdks"].append({
                "fingerprint": str(reservation.get("fingerprint") or _fingerprint(code)),
                "masked": _mask(code),
                "outcome": "interrupted",
                "batch_id": reservation.get("batch_id"),
                "account_id": reservation.get("account_id"),
                "used_at": _now(),
            })
        state["payment_reservations"] = []
        state["used_payment_cdks"] = state["used_payment_cdks"][-_MAX_USED_PAYMENT_RECORDS:]
        _write_locked(state)
    _RECOVERED = True
    return state


def save_config(
    *,
    extraction_cdks: Iterable[Any] | None = None,
    payment_cdks: Iterable[Any] | None = None,
    local_proxy: str | None = None,
    proxy_pool: str | None = None,
    auto_codex: bool | None = None,
    upi_local_proxy: str | None = None,
    upi_checkout_proxy_pool: str | None = None,
    upi_promotion_proxy_pool: str | None = None,
    upi_provider_proxy_pool: str | None = None,
    upi_billing_mode: str | None = None,
    upi_max_workers: int | None = None,
    foarge_auth_mode: str | None = None,
    foarge_credential: str | None = None,
    foarge_markup_cny: float | None = None,
    foarge_poll_interval: float | None = None,
    foarge_queue_timeout: float | None = None,
    foarge_payment_timeout: float | None = None,
    clear_foarge_credential: bool = False,
) -> dict[str, Any]:
    """Merge newly entered CDKs and persist reusable automation settings."""
    with _LOCK:
        state = _load_locked()
        if extraction_cdks is not None:
            state["extraction_cdks"] = _codes([
                *state["extraction_cdks"],
                *_codes(extraction_cdks),
            ])
        if payment_cdks is not None:
            nonreturnable_used = {
                str(item.get("fingerprint") or "")
                for item in state["used_payment_cdks"]
                if str(item.get("outcome") or "").strip().lower()
                not in _RETURNABLE_PAYMENT_OUTCOMES
            }
            returnable_used = {
                str(item.get("fingerprint") or "")
                for item in state["used_payment_cdks"]
                if str(item.get("outcome") or "").strip().lower()
                in _RETURNABLE_PAYMENT_OUTCOMES
            } - nonreturnable_used
            reserved = {
                str(item.get("fingerprint") or _fingerprint(str(item.get("code") or "")))
                for item in state["payment_reservations"]
            }
            available = list(state["payment_cdks"])
            available_fingerprints = {_fingerprint(code) for code in available}
            restored_fingerprints: set[str] = set()
            for code in _codes(payment_cdks):
                fp = _fingerprint(code)
                if fp in nonreturnable_used or fp in reserved or fp in available_fingerprints:
                    continue
                available.append(code)
                available_fingerprints.add(fp)
                if fp in returnable_used:
                    restored_fingerprints.add(fp)
            state["payment_cdks"] = available
            if restored_fingerprints:
                state["used_payment_cdks"] = [
                    item for item in state["used_payment_cdks"]
                    if str(item.get("fingerprint") or "") not in restored_fingerprints
                ]
        if local_proxy is not None:
            state["local_proxy"] = str(local_proxy or "").strip()
        if proxy_pool is not None:
            new_proxy_pool = str(proxy_pool or "").strip()
            if new_proxy_pool != state["proxy_pool"]:
                state["proxy_cursor"] = 0
            state["proxy_pool"] = new_proxy_pool
        if auto_codex is not None:
            state["auto_codex"] = bool(auto_codex)
        if upi_local_proxy is not None:
            state["upi_local_proxy"] = str(upi_local_proxy or "").strip()
        for key, value in (
            ("upi_checkout_proxy_pool", upi_checkout_proxy_pool),
            ("upi_promotion_proxy_pool", upi_promotion_proxy_pool),
            ("upi_provider_proxy_pool", upi_provider_proxy_pool),
        ):
            if value is not None:
                normalized_pool = normalize_proxy_pool_text(str(value or ""))
                if normalized_pool != state[key]:
                    stage = key.removeprefix("upi_").removesuffix("_proxy_pool")
                    state["upi_proxy_cursors"][stage] = 0
                state[key] = normalized_pool
        if upi_billing_mode is not None:
            state["upi_billing_mode"] = "trial"
        if upi_max_workers is not None:
            try:
                state["upi_max_workers"] = max(1, min(10, int(upi_max_workers)))
            except (TypeError, ValueError) as exc:
                raise ValueError("upi_max_workers 必须是 1-10 的整数") from exc
        if foarge_auth_mode is not None:
            mode = str(foarge_auth_mode or "api_key").strip().lower()
            if mode not in {"api_key", "pbk"}:
                raise ValueError("Foarge 认证方式仅支持 api_key/pbk")
            state["foarge_auth_mode"] = mode
        if clear_foarge_credential:
            state["foarge_credential"] = ""
        elif foarge_credential is not None and str(foarge_credential).strip():
            state["foarge_credential"] = str(foarge_credential).strip()
        for key, value, minimum in (
            ("foarge_markup_cny", foarge_markup_cny, 0.0),
            ("foarge_poll_interval", foarge_poll_interval, 3.0),
            ("foarge_queue_timeout", foarge_queue_timeout, 60.0),
            ("foarge_payment_timeout", foarge_payment_timeout, 60.0),
        ):
            if value is not None:
                try:
                    state[key] = max(minimum, float(value))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"{key} 必须是有效数字") from exc
        _write_locked(state)
        return _public_config(state)


def runtime_config() -> dict[str, Any]:
    """Return a private copy that includes plaintext available CDKs."""
    with _LOCK:
        state = json.loads(json.dumps(_load_locked(), ensure_ascii=False))
    api_key = str(os.getenv("FOARGE_PUBLISHER_API_KEY") or "").strip()
    pbk = str(os.getenv("FOARGE_PUBLISHER_PBK") or "").strip()
    if api_key:
        state["foarge_credential"] = api_key
        state["foarge_auth_mode"] = "api_key"
    elif pbk:
        state["foarge_credential"] = pbk
        state["foarge_auth_mode"] = "pbk"
    state["foarge_api_base"] = str(
        os.getenv("FOARGE_API_BASE") or "https://foarge.com/api/publisher/v1"
    ).strip()
    return state


def reserve_proxy_records(pool_size: int, count: int) -> dict[str, int]:
    """Atomically reserve the next proxy records and persist the cursor."""
    size = int(pool_size)
    amount = int(count)
    if size <= 0:
        raise ValueError("代理池为空")
    if amount < 0:
        raise ValueError("代理预留数量不能为负数")
    with _LOCK:
        state = _load_locked()
        start = int(state.get("proxy_cursor") or 0)
        end = start + amount
        state["proxy_cursor"] = end
        _write_locked(state)
        return {
            "start": start,
            "end": end,
            "reserved": amount,
            "pool_size": size,
            "next_index": end % size,
        }


def reserve_upi_proxy_records(stage: str, pool_size: int, count: int) -> dict[str, int]:
    """Reserve a persistent, stage-specific UPI proxy slice."""
    normalized_stage = str(stage or "").strip().lower()
    if normalized_stage not in {"checkout", "promotion", "provider"}:
        raise ValueError("UPI proxy stage must be checkout/promotion/provider")
    size = int(pool_size)
    amount = int(count)
    if size <= 0:
        raise ValueError("UPI proxy pool is empty")
    if amount < 0:
        raise ValueError("UPI proxy reservation cannot be negative")
    with _LOCK:
        state = _load_locked()
        cursors = state["upi_proxy_cursors"]
        start = int(cursors.get(normalized_stage) or 0)
        end = start + amount
        cursors[normalized_stage] = end
        _write_locked(state)
        return {
            "start": start,
            "end": end,
            "reserved": amount,
            "pool_size": size,
            "next_index": end % size,
        }


def set_proxy_cursor(value: int) -> dict[str, Any]:
    """Set the persistent proxy cursor, primarily for migration or recovery."""
    with _LOCK:
        state = _load_locked()
        state["proxy_cursor"] = max(0, int(value))
        _write_locked(state)
        return _public_config(state)


def _public_config(state: dict[str, Any]) -> dict[str, Any]:
    proxy_lines = [line.strip() for line in str(state.get("proxy_pool") or "").splitlines() if line.strip()]
    proxy_cursor = max(0, int(state.get("proxy_cursor") or 0))
    proxy_pool_count = len(proxy_lines)
    upi_counts = {
        key: sum(1 for line in str(state.get(key) or "").splitlines() if line.strip())
        for key in (
            "upi_checkout_proxy_pool",
            "upi_promotion_proxy_pool",
            "upi_provider_proxy_pool",
        )
    }
    upi_cursors = dict(state.get("upi_proxy_cursors") or {})
    return {
        "updated_at": state.get("updated_at"),
        "extraction_count": len(state.get("extraction_cdks") or []),
        "extraction_cdks": [_mask(code) for code in state.get("extraction_cdks") or []],
        "payment_available_count": len(state.get("payment_cdks") or []),
        "payment_cdks": [_mask(code) for code in state.get("payment_cdks") or []],
        "payment_reserved_count": len(state.get("payment_reservations") or []),
        "payment_used_count": len(state.get("used_payment_cdks") or []),
        "local_proxy": str(state.get("local_proxy") or ""),
        "proxy_pool": str(state.get("proxy_pool") or ""),
        "proxy_cursor": proxy_cursor,
        "proxy_pool_count": proxy_pool_count,
        "proxy_next_index": (proxy_cursor % proxy_pool_count) + 1 if proxy_pool_count else 0,
        "auto_codex": bool(state.get("auto_codex", True)),
        "upi_local_proxy": str(state.get("upi_local_proxy") or ""),
        "upi_checkout_proxy_pool": str(state.get("upi_checkout_proxy_pool") or ""),
        "upi_promotion_proxy_pool": str(state.get("upi_promotion_proxy_pool") or ""),
        "upi_provider_proxy_pool": str(state.get("upi_provider_proxy_pool") or ""),
        "upi_proxy_cursors": {
            stage: max(0, int(upi_cursors.get(stage) or 0))
            for stage in ("checkout", "promotion", "provider")
        },
        "upi_billing_mode": "trial",
        "upi_max_workers": max(1, min(10, int(state.get("upi_max_workers") or 10))),
        "foarge_auth_mode": str(state.get("foarge_auth_mode") or "api_key"),
        "foarge_configured": bool(str(state.get("foarge_credential") or "").strip()),
        "foarge_credential_masked": _mask(str(state.get("foarge_credential") or "")) if state.get("foarge_credential") else "",
        "foarge_markup_cny": float(state.get("foarge_markup_cny") or 0),
        "foarge_poll_interval": float(state.get("foarge_poll_interval") or 10),
        "foarge_queue_timeout": float(state.get("foarge_queue_timeout") or 1800),
        "foarge_payment_timeout": float(state.get("foarge_payment_timeout") or 1800),
        "upi_checkout_proxy_count": upi_counts["upi_checkout_proxy_pool"],
        "upi_promotion_proxy_count": upi_counts["upi_promotion_proxy_pool"],
        "upi_provider_proxy_count": upi_counts["upi_provider_proxy_pool"],
    }


def public_config() -> dict[str, Any]:
    return _public_config(runtime_config())


def clear_pool(pool: str) -> dict[str, Any]:
    """Clear available codes. Used payment fingerprints are intentionally kept."""
    name = str(pool or "").strip().lower()
    with _LOCK:
        state = _load_locked()
        if name == "extraction":
            state["extraction_cdks"] = []
        elif name == "payment":
            state["payment_cdks"] = []
        else:
            raise ValueError("pool 仅支持 extraction/payment")
        _write_locked(state)
        return _public_config(state)


def claim_payment_cdk(batch_id: str, account_id: int) -> dict[str, Any] | None:
    """Atomically reserve one payment CDK so it can never be assigned twice."""
    with _LOCK:
        state = _load_locked()
        if not state["payment_cdks"]:
            return None
        code = state["payment_cdks"].pop(0)
        reservation = _reservation(code, batch_id, account_id)
        state["payment_reservations"].append(reservation)
        _write_locked(state)
        return dict(reservation)


def _reservation(code: str, batch_id: str, account_id: int) -> dict[str, Any]:
    return {
        "id": uuid.uuid4().hex,
        "code": code,
        "fingerprint": _fingerprint(code),
        "masked": _mask(code),
        "batch_id": str(batch_id),
        "account_id": int(account_id),
        "reserved_at": _now(),
    }


def claim_specific_payment_cdk(code: str, batch_id: str, account_id: int) -> dict[str, Any]:
    """Reserve the exact CDK entered in a legacy/manual payment action."""
    value = str(code or "").strip()
    if not value:
        raise ValueError("支付 CDK 为空")
    fingerprint = _fingerprint(value)
    with _LOCK:
        state = _load_locked()
        used = {str(item.get("fingerprint") or "") for item in state["used_payment_cdks"]}
        reserved = {str(item.get("fingerprint") or "") for item in state["payment_reservations"]}
        if fingerprint in used or fingerprint in reserved:
            raise ValueError("该支付 CDK 已经使用或正在支付，不能再次提交")
        state["payment_cdks"] = [
            available for available in state["payment_cdks"]
            if _fingerprint(available) != fingerprint
        ]
        reservation = _reservation(value, batch_id, account_id)
        state["payment_reservations"].append(reservation)
        _write_locked(state)
        return dict(reservation)


def consume_payment_cdk(reservation_id: str, outcome: str) -> bool:
    """Remove plaintext after success or an uncertain result and retain its fingerprint."""
    with _LOCK:
        state = _load_locked()
        reservation = next(
            (item for item in state["payment_reservations"] if item.get("id") == reservation_id),
            None,
        )
        if reservation is None:
            return False
        state["payment_reservations"] = [
            item for item in state["payment_reservations"] if item.get("id") != reservation_id
        ]
        state["used_payment_cdks"].append({
            "fingerprint": reservation.get("fingerprint"),
            "masked": reservation.get("masked"),
            "outcome": str(outcome or "unknown"),
            "batch_id": reservation.get("batch_id"),
            "account_id": reservation.get("account_id"),
            "used_at": _now(),
        })
        state["used_payment_cdks"] = state["used_payment_cdks"][-_MAX_USED_PAYMENT_RECORDS:]
        _write_locked(state)
        return True


def release_payment_cdk(reservation_id: str) -> bool:
    """Return an unsubmitted or confirmed-failed reservation to the available pool."""
    with _LOCK:
        state = _load_locked()
        reservation = next(
            (item for item in state["payment_reservations"] if item.get("id") == reservation_id),
            None,
        )
        if reservation is None:
            return False
        state["payment_reservations"] = [
            item for item in state["payment_reservations"] if item.get("id") != reservation_id
        ]
        code = str(reservation.get("code") or "").strip()
        if code:
            state["payment_cdks"] = _codes([code, *state["payment_cdks"]])
        _write_locked(state)
        return True
