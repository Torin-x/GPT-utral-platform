"""Execution pipeline shared by the payment-link workbenches."""
from __future__ import annotations

import json
import os
import random
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from sqlalchemy import func
from sqlmodel import Session, select

from core.base_platform import Account, AccountStatus
from core.db import AccountModel, AccountOverviewModel, TaskModel, engine, save_account
from core.task_limits import MAX_CODEX_OAUTH_CONCURRENCY, MAX_WORKBENCH_CONCURRENCY
from infrastructure.config_repository import ConfigRepository
from infrastructure.workbenches_repository import (
    WorkbenchesRepository,
    is_upi_unauthorized_failure,
)
from services.legacy_engine_bridge import LegacyBridgeError, legacy_engine_bridge
from workbenches.credential_parser import parse_credentials
from workbenches.gopay_config import canonical_gopay_config
from workbenches.ideal_config import canonical_ideal_config
from workbenches.gcash_config import canonical_gcash_config
from workbenches.gcash_eligibility import (
    GcashIneligibleError,
    check_gcash_eligibility,
    public_gcash_eligibility,
)
from workbenches.paypal_config import canonical_paypal_config
from workbenches.kakao_config import (
    KAKAO_CUSTOMER_API,
    KAKAO_PAYMENT_LINK_API,
    canonical_kakao_config,
    kakao_payment_provider,
)
from workbenches.kakao_workflow_status import (
    is_kakao_blocked_failure,
    is_kakao_trial_unavailable_failure,
    is_kakao_unauthorized_failure,
)
from workbenches.proxy_config import (
    canonical_upi_config,
    normalize_proxy_lines,
    normalize_upi_proxy_lines,
)
from workbenches.upi_state_machine import (
    UpiBridgeEvidence,
    UpiStateRecorder,
    UpiWorkflowError,
    extract_link_window,
    poll_plus_subscription,
    reconcile_payment_and_subscription,
    require_free_subscription,
    should_poll_plus_subscription,
    validate_foarge_terminal,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class _RegistrationStartGate:
    """Stagger only the initial wave of registration starts."""

    def __init__(
        self,
        interval: float,
        jitter: float,
        initial_start_count: int,
    ) -> None:
        self.interval = max(0.0, float(interval or 0.0))
        self.jitter = max(0.0, float(jitter or 0.0))
        self.initial_start_count = max(0, int(initial_start_count or 0))
        self._lock = threading.Lock()
        self._claimed_initial_starts = 0
        self._next_start = 0.0

    def wait(self, should_cancel: Callable[[], bool]) -> float:
        if should_cancel():
            raise LegacyBridgeError("任务在等待注册启动间隔时被取消")
        started_waiting = time.monotonic()
        with self._lock:
            if self._claimed_initial_starts >= self.initial_start_count:
                return 0.0
            now = time.monotonic()
            scheduled_start = max(now, self._next_start)
            self._claimed_initial_starts += 1
            spacing = self.interval
            if self.jitter:
                spacing += random.uniform(0.0, self.jitter)
            self._next_start = scheduled_start + spacing

        while True:
            if should_cancel():
                raise LegacyBridgeError("任务在等待注册启动间隔时被取消")
            remaining = scheduled_start - time.monotonic()
            if remaining <= 0:
                return max(0.0, time.monotonic() - started_waiting)
            time.sleep(min(remaining, 0.25))


def _app_data_dir() -> Path:
    return Path(
        os.getenv("APP_DATA_DIR")
        or (Path(__file__).resolve().parent.parent / "data")
    ).expanduser().resolve()


def _write_result_artifact(run_item_id: int, payload: dict[str, Any]) -> Path:
    folder = _app_data_dir() / "runtime-artifacts" / str(int(run_item_id))
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "result.json"
    temporary = folder / f"result.{os.getpid()}.{time.time_ns()}.tmp"
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, target)
    return target


def _resolve_local_proxy(config: dict[str, Any]) -> str:
    explicit = str(config.get("local_proxy") or config.get("global_local_proxy") or "").strip()
    if explicit:
        return explicit
    return ConfigRepository().get_global_local_proxy_url()


def _registration_operation(config: dict[str, Any]) -> str:
    driver = str(config.get("registration_driver") or "headless").strip().lower()
    if driver in {"headless", "headless_login", "low_traffic", "low-traffic", "camoufox"}:
        return "register.headless"
    if driver in {"roxy", "roxybrowser", "fingerprint", "browser"}:
        return "register.roxy"
    if driver in {"cloak", "cloakbrowser"}:
        return "register.cloak"
    raise RuntimeError(f"不支持的注册方式: {driver or '-'}")


def _cloak_license_configured(config: dict[str, Any]) -> bool:
    return bool(
        str(
            config.get("cloak_license_key")
            or os.getenv("CLOAK_LICENSE_KEY")
            or ""
        ).strip()
    )


def _effective_pipeline_concurrency(
    module_key: str,
    config: dict[str, Any],
    requested: Any,
) -> int:
    limit = (
        MAX_WORKBENCH_CONCURRENCY
        if str(module_key or "").strip().lower() == "paypal"
        else 10
    )
    concurrency = max(1, min(int(requested or 1), limit))
    if (
        str(module_key or "").strip().lower() == "register"
        and _registration_operation(config) == "register.cloak"
        and not _cloak_license_configured(config)
    ):
        # CloakBrowser's free build advertises one concurrent session.  Keep
        # account count unchanged but run those registrations serially.
        return 1
    return concurrency


def _masked_proxy(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"http://{raw}"
    parsed = urlsplit(candidate)
    if not parsed.hostname:
        return "configured"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme or 'http'}://***@{parsed.hostname}{port}"


def _credential_from_payload(item: dict[str, Any]) -> dict[str, Any]:
    nested = item.get("credential") if isinstance(item.get("credential"), dict) else {}
    return {**nested, **item}


def _sync_registration_mailbox_status(
    item: dict[str, Any],
    email: str,
    *,
    error: str = "",
) -> str:
    """Set used only after a matching ChatGPT account exists in the main DB."""

    credential = _credential_from_payload(item)
    source = str(credential.get("mailbox_source") or "").strip().lower()
    resolved_email = str(email or credential.get("email") or "").strip()
    if source not in {"outlook", "generic_api", "icloud"} or not resolved_email:
        return ""

    with Session(engine) as session:
        registered = session.exec(
            select(AccountModel.id)
            .where(AccountModel.platform == "chatgpt")
            .where(func.lower(AccountModel.email) == resolved_email.lower())
        ).first()
    status = "used" if registered is not None else "failed"
    note = (
        "ChatGPT account persisted successfully"
        if status == "used"
        else f"Registration did not persist a ChatGPT account: {str(error or 'unknown error')[:180]}"
    )

    from application.account_tools import AccountToolsService

    AccountToolsService().update_email_pool_status(
        {
            "email": resolved_email,
            "source": source,
            "status": status,
            "note": note,
        }
    )
    return status


def _token_from_payload(item: dict[str, Any]) -> str:
    credential = _credential_from_payload(item)
    return str(
        credential.get("access_token")
        or credential.get("accessToken")
        or credential.get("token")
        or ""
    ).strip()


def _paypal_oai_chain_route_status(access_token: str, audit: Any) -> str:
    from services.oai_chain_audit import token_fingerprint

    token = str(access_token or "").strip()
    source = audit if isinstance(audit, dict) else {}
    current_fingerprint = token_fingerprint(token)
    audited_fingerprint = str(source.get("access_token_fingerprint") or "").strip()
    if not current_fingerprint or audited_fingerprint != current_fingerprint:
        return "unverified"
    if str(source.get("task_status") or "").strip().lower() != "succeeded":
        return "unverified"
    status = str(source.get("status") or "unverified").strip().lower()
    if status == "stripe":
        status = "cs"
    return status if status in {"oaics", "cs"} else "unverified"


def _paypal_oai_chain_status_for_account(account_id: int | None, access_token: str) -> str:
    normalized_id = int(account_id or 0)
    if normalized_id <= 0:
        return "unverified"
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, normalized_id)
        summary = overview.get_summary() if overview else {}
    return _paypal_oai_chain_route_status(
        access_token,
        summary.get("oai_chain_audit") if isinstance(summary, dict) else {},
    )


def _session_credential_from_payload(item: dict[str, Any]) -> str:
    credential = _credential_from_payload(item)
    containers = [credential]
    extra = credential.get("extra")
    if isinstance(extra, dict):
        containers.append(extra)
    for container in containers:
        for key in ("session", "session_json", "session_cookie", "cookies"):
            value = container.get(key)
            if isinstance(value, (dict, list)):
                return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            text = str(value or "").strip()
            if text:
                return text
        session_token = str(
            container.get("session_token") or container.get("sessionToken") or ""
        ).strip()
        if session_token:
            return f"__Secure-next-auth.session-token={session_token}"
    return ""


def _bool_from_payload(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disabled", ""}:
        return False
    return default


def _account_id_by_email(email: str) -> int | None:
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "chatgpt")
            .where(AccountModel.email == email)
            .order_by(AccountModel.id.desc())
        ).first()
        return int(model.id) if model and model.id else None


def _mailbox_material_from_graph(account_id: int) -> dict[str, Any]:
    from core.account_graph import load_account_graphs

    with Session(engine) as session:
        graph = load_account_graphs(session, [int(account_id)]).get(int(account_id), {})
    mailbox = next(
        (
            item
            for item in graph.get("provider_accounts") or []
            if str(item.get("provider_type") or "") == "mailbox"
        ),
        None,
    )
    if not mailbox:
        return {}
    credentials = dict(mailbox.get("credentials") or {})
    return {
        "source": str(mailbox.get("provider_name") or ""),
        "email": str(mailbox.get("login_identifier") or ""),
        **credentials,
    }


def _ensure_account_mailbox_material(account_id: int, email: str) -> dict[str, Any]:
    existing = _mailbox_material_from_graph(account_id)
    source = str(existing.get("source") or "").strip().lower()
    if source == "outlook" and all(
        str(existing.get(key) or "").strip()
        for key in ("password", "client_id", "refresh_token")
    ):
        return existing
    if source == "generic_api" and str(existing.get("code_url") or "").strip():
        return existing
    if source == "icloud" and str(existing.get("access_key") or "").strip():
        return existing

    result = legacy_engine_bridge.run(
        "email.pool-material",
        run_item_id=0,
        input_data={"email": str(email or "").strip()},
        config={},
        timeout=30.0,
    )
    material = (
        dict(result.get("material") or {})
        if isinstance(result.get("material"), dict)
        else {}
    )
    source = str(material.get("source") or "").strip().lower()
    if not result.get("ok") or source not in {"outlook", "generic_api", "icloud"}:
        return existing

    resolved_email = str(material.get("email") or email or "").strip()
    if source == "outlook":
        original_line = "----".join(
            str(material.get(key) or "").strip()
            for key in ("email", "password", "client_id", "refresh_token")
        )
        credentials = {
            key: str(material.get(key) or "").strip()
            for key in ("password", "client_id", "refresh_token")
        }
    elif source == "generic_api":
        original_line = "----".join(
            [resolved_email, str(material.get("code_url") or "").strip()]
        )
        credentials = {"code_url": str(material.get("code_url") or "").strip()}
    else:
        original_line = "-".join(
            [resolved_email, str(material.get("access_key") or "").strip()]
        )
        credentials = {
            "base_url": str(material.get("base_url") or "").strip(),
            "code_url": str(material.get("code_url") or "").strip(),
            "access_key": str(material.get("access_key") or "").strip(),
        }
    credentials["original_line"] = original_line

    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            return existing
        patch_account_graph(
            session,
            model,
            summary_updates={"email_source": source, "mailbox_status": "used"},
            provider_accounts=[
                {
                    "provider_type": "mailbox",
                    "provider_name": source,
                    "login_identifier": resolved_email,
                    "display_name": resolved_email,
                    "credentials": credentials,
                    "metadata": {"source": source, "status": "used", "as_registered": True},
                }
            ],
            provider_resources=[
                {
                    "provider_type": "mailbox",
                    "provider_name": source,
                    "resource_type": "mailbox",
                    "resource_identifier": resolved_email,
                    "handle": resolved_email,
                    "display_name": resolved_email,
                    "metadata": {"source": source, "status": "used", "as_registered": True},
                }
            ],
        )
        session.commit()
    return {"source": source, "email": resolved_email, **credentials}


def _persist_chatgpt_credential(
    *,
    token: str,
    email: str,
    name: str = "",
    password: str = "",
    registration: dict[str, Any] | None = None,
) -> int:
    parsed = parse_credentials(token)
    claims = parsed[0] if parsed else None
    resolved_email = str(email or (claims.email if claims else "") or "unknown@local.invalid")
    registration = dict(registration or {})
    extra = dict(registration.get("extra") or {})
    resolved_password = password or str(extra.get("registration_password") or "")
    totp_secret = str(registration.get("totp_secret") or "").strip()
    extra.update(
        {
            "access_token": token,
            "totp_secret": totp_secret,
            "two_factor_enabled": bool(resolved_password.strip() and totp_secret),
            "profile_name": name or (claims.name if claims else ""),
            "credential_subject": claims.subject if claims else "",
            "chatgpt_account_id": claims.account_id if claims else "",
            "token_expires_at": claims.expires_at if claims else 0,
            "email_source": registration.get("email_source") or "",
            "proxy_used": registration.get("proxy_used") or "",
        }
    )
    account = Account(
        platform="chatgpt",
        email=resolved_email,
        password=resolved_password,
        user_id=(claims.account_id or claims.subject) if claims else "",
        token=token,
        status=AccountStatus.REGISTERED,
        extra=extra,
    )
    save_account(account)
    account_id = _account_id_by_email(resolved_email)
    if not account_id:
        raise RuntimeError("registered account was not persisted")
    if claims and claims.plan_type:
        _mark_account_subscription(
            account_id,
            {
                "plan": claims.plan_type,
                "source": "access_token_claim",
                "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
            },
        )
    if str(registration.get("email_source") or "").strip():
        try:
            _ensure_account_mailbox_material(account_id, resolved_email)
        except Exception:
            # Mailbox export material must not turn a successful registration into a failure.
            pass
    return account_id


def _verify_registered_account_subscription(
    *,
    account_id: int,
    token: str,
    config: dict[str, Any],
    run_item_id: int,
    logger,
    registration: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify plan and trial immediately after registration without rollback."""

    check_config = dict(config or {})
    registration = dict(registration or {})
    registration_extra = dict(registration.get("extra") or {})
    session_token = str(
        registration.get("session_token")
        or registration.get("sessionToken")
        or registration_extra.get("session_token")
        or registration_extra.get("sessionToken")
        or ""
    ).strip()
    cookies = str(
        registration.get("cookies")
        or registration_extra.get("cookies")
        or ""
    ).strip()
    dedicated_trial_pool = str(check_config.get("trial_proxy_pool") or "").strip()
    account_proxy = str(
        registration.get("proxy_used")
        or dict(registration.get("extra") or {}).get("proxy_used")
        or ""
    ).strip()
    if dedicated_trial_pool:
        trial_proxies = normalize_upi_proxy_lines(dedicated_trial_pool)
        proxy_source_name = "trial_pool"
    else:
        trial_proxies = normalize_upi_proxy_lines(account_proxy)
        for candidate in normalize_upi_proxy_lines(
            str(check_config.get("registration_proxy_pool") or "")
        ):
            if candidate not in trial_proxies:
                trial_proxies.append(candidate)
        proxy_source_name = "account_or_registration"
    configured_attempts = check_config.get("subscription_proxy_attempts") or 5
    try:
        max_attempts = max(1, min(int(configured_attempts), 10))
    except (TypeError, ValueError):
        max_attempts = 5
    if trial_proxies:
        # Each account gets its own randomized order. A retry never reuses the
        # same verification node until all candidates have been tried.
        if dedicated_trial_pool:
            random.shuffle(trial_proxies)
        trial_proxies = trial_proxies[:max_attempts]
    check_config["local_proxy"] = _resolve_local_proxy(check_config)
    attempts: list[dict[str, Any]] = []
    checked: dict[str, Any] = {}
    last_error: Exception | None = None
    for attempt_index, proxy in enumerate(trial_proxies or [""], start=1):
        attempt_config = dict(check_config)
        if proxy:
            attempt_config["upi_inout_proxy_pool"] = proxy
        try:
            checked = _verify_upi_subscription(
                run_item_id=run_item_id,
                token=token,
                session_token=session_token,
                cookies=cookies,
                config=attempt_config,
                on_event=lambda event: _handle_bridge_event(
                    WorkbenchesRepository(), run_item_id, logger, event
                ),
                should_cancel=logger.is_cancel_requested,
            )
            if checked.get("plan") not in {"free", "plus", "team"}:
                raise RuntimeError("subscription check returned an unknown plan")
            attempts.append({"attempt": attempt_index, "status": "succeeded"})
            checked["attempt_count"] = attempt_index
            checked["attempts"] = attempts
            checked["proxy_source"] = proxy_source_name
            checked["trial_proxy_used"] = proxy
            break
        except Exception as exc:
            last_error = exc
            checked = {}
            error_code = str(getattr(exc, "error_code", type(exc).__name__)).strip().lower()
            error_text = str(exc or "").strip().lower()
            if "403" in error_text:
                error_code = "http_403"
            elif "429" in error_text or "rate limit" in error_text:
                error_code = "rate_limited"
            elif any(marker in error_text for marker in ("sslerror", "curl=", "network", "connection", "timeout")):
                error_code = "network_error"
            attempts.append(
                {
                    "attempt": attempt_index,
                    "status": "failed",
                    "error_code": error_code,
                }
            )
            if error_code not in {
                "network_error",
                "http_403",
                "rate_limited",
                "http_429",
                "http_500",
                "http_502",
                "http_503",
                "http_504",
            }:
                break
            if attempt_index < len(trial_proxies):
                time.sleep(min(8.0, 1.5 * attempt_index))
    if not checked:
        raise last_error or RuntimeError("subscription check failed")
    _mark_account_subscription(account_id, checked)
    return checked


def _refresh_chatgpt_session_headless(
    *,
    account_id: int | None,
    email: str,
    config: dict[str, Any],
    run_item_id: int,
    logger,
    registration: dict[str, Any] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    normalized_account_id = int(account_id or 0)
    registration = dict(registration or {})
    password = str(
        registration.get("password")
        or dict(registration.get("extra") or {}).get("registration_password")
        or ""
    )
    account_proxy = str(
        registration.get("proxy_used")
        or dict(registration.get("extra") or {}).get("proxy_used")
        or ""
    ).strip()
    previous_token = ""
    overview_summary: dict[str, Any] = {}
    platform_credentials: dict[str, str] = {}

    if normalized_account_id > 0:
        from core.account_graph import load_account_graphs

        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model or str(model.platform or "").strip().lower() != "chatgpt":
                raise RuntimeError("重新获取 AT 的 ChatGPT 账号不存在")
            email = str(model.email or email or "").strip()
            password = str(model.password or password or "")
            graph = load_account_graphs(session, [normalized_account_id]).get(
                normalized_account_id,
                {},
            )
            overview_summary = dict(graph.get("overview") or {})
            platform_credentials = {
                str(item.get("key") or ""): str(item.get("value") or "")
                for item in graph.get("credentials") or []
                if str(item.get("scope") or "") == "platform"
            }
            previous_token = str(
                platform_credentials.get("access_token")
                or platform_credentials.get("legacy_token")
                or ""
            )
            legacy_extra = dict(overview_summary.get("legacy_extra") or {})
            password = str(
                password
                or legacy_extra.get("registration_password")
                or ""
            )
            account_proxy = str(
                account_proxy
                or legacy_extra.get("proxy_used")
                or overview_summary.get("proxy_used")
                or ""
            ).strip()

    if not email:
        raise RuntimeError("重新获取 AT 缺少账号邮箱")
    proxy_candidates = normalize_proxy_lines(account_proxy)
    for candidate in normalize_proxy_lines(str(config.get("registration_proxy_pool") or "")):
        if candidate not in proxy_candidates:
            proxy_candidates.append(candidate)
    if not proxy_candidates:
        raise RuntimeError("省流无头重新登录需要注册代理池，禁止使用本地 IP 直连")
    try:
        proxy_attempt_limit = max(
            1,
            min(int(config.get("session_refresh_proxy_attempts") or 4), 8),
        )
    except (TypeError, ValueError):
        proxy_attempt_limit = 4
    proxy_candidates = proxy_candidates[:proxy_attempt_limit]
    refresh_config = dict(config)
    refresh_config["headless"] = True
    refresh_config["low_traffic"] = True
    refresh_config["static_cache"] = _bool_from_payload(
        config.get("static_cache"),
        default=True,
    )
    refresh_config["registration_page_timeout"] = max(
        30,
        min(int(config.get("session_refresh_page_timeout") or 60), 120),
    )
    refresh_config["registration_auth_timeout"] = max(
        120,
        min(int(config.get("session_refresh_auth_timeout") or 180), 300),
    )
    refresh_config["registration_otp_timeout"] = max(
        30,
        min(int(config.get("session_refresh_otp_timeout") or 90), 180),
    )
    refresh_config["registration_proxy_pool"] = "\n".join(proxy_candidates)
    refresh_config["local_proxy"] = _resolve_local_proxy(refresh_config)

    selected_proxy = proxy_candidates[0]
    session_token = str(
        platform_credentials.get("session_token")
        or platform_credentials.get("sessionToken")
        or registration.get("session_token")
        or dict(registration.get("extra") or {}).get("session_token")
        or ""
    ).strip()
    cookies = str(
        platform_credentials.get("cookies")
        or registration.get("cookies")
        or dict(registration.get("extra") or {}).get("cookies")
        or ""
    ).strip()
    previous_session = str(
        platform_credentials.get("session")
        or platform_credentials.get("session_json")
        or registration.get("session")
        or ""
    ).strip()
    registration_extra = dict(registration.get("extra") or {})
    refresh_token = str(
        platform_credentials.get("refresh_token")
        or platform_credentials.get("refreshToken")
        or registration.get("refresh_token")
        or registration.get("refreshToken")
        or registration_extra.get("refresh_token")
        or registration_extra.get("refreshToken")
        or ""
    ).strip()
    client_id = str(
        platform_credentials.get("client_id")
        or platform_credentials.get("clientId")
        or registration.get("client_id")
        or registration.get("clientId")
        or registration_extra.get("client_id")
        or registration_extra.get("clientId")
        or ""
    ).strip()
    expected_account_id = ""
    parsed_previous = parse_credentials(previous_token)
    if parsed_previous:
        expected_account_id = str(parsed_previous[0].account_id or "")

    refreshed: dict[str, Any] = {}
    oauth_refresh_errors: list[str] = []
    token_refresh_errors: list[str] = []
    oauth_http_timeout = _bounded_refresh_timeout(
        refresh_config,
        "oauth_refresh_http_timeout",
        12.0,
    )
    session_http_timeout = _bounded_refresh_timeout(
        refresh_config,
        "session_refresh_http_timeout",
        12.0,
    )
    if refresh_token:
        logger.log(
            "检测到 Refresh Token，优先通过统一代理链快速刷新新的 AT",
            event_type="state",
            detail={
                "stage": "session_refresh",
                "run_item_id": run_item_id,
                "account_id": normalized_account_id,
                "strategy": "oauth_refresh_token",
                "attempt_limit": proxy_attempt_limit,
            },
        )
        oauth_started = time.monotonic()
        for attempt_index, candidate in enumerate(proxy_candidates):
            remaining = oauth_http_timeout - (time.monotonic() - oauth_started)
            if attempt_index > 0 and remaining < 1.0:
                break
            attempt_timeout = (
                oauth_http_timeout
                if attempt_index == 0
                else max(1.0, remaining)
            )
            try:
                result = legacy_engine_bridge.run(
                    "chatgpt.session.refresh_http",
                    run_item_id=run_item_id,
                    input_data={
                        "strategy": "oauth_refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": client_id,
                        "proxy": candidate,
                        "timeout_seconds": attempt_timeout,
                    },
                    config=refresh_config,
                    on_event=lambda event: _handle_bridge_event(
                        WorkbenchesRepository(),
                        run_item_id,
                        logger,
                        event,
                    ) if run_item_id > 0 else None,
                    should_cancel=should_cancel,
                    timeout=max(10.0, attempt_timeout + 5.0),
                )
                candidate_refresh = (
                    dict(result.get("session_refresh") or {})
                    if isinstance(result.get("session_refresh"), dict)
                    else {}
                )
                token = str(candidate_refresh.get("access_token") or "").strip()
                if candidate_refresh.get("success") and token:
                    selected_proxy = candidate
                    refreshed = {
                        **candidate_refresh,
                        "access_token": token,
                        "refresh_token": str(
                            candidate_refresh.get("refresh_token") or refresh_token
                        ).strip(),
                        "id_token": str(
                            candidate_refresh.get("id_token") or token
                        ).strip(),
                        "session": str(
                            candidate_refresh.get("session") or previous_session
                        ).strip(),
                        "session_token": str(
                            candidate_refresh.get("session_token") or session_token
                        ).strip(),
                        "cookies": str(
                            candidate_refresh.get("cookies") or cookies
                        ).strip(),
                        "driver": "oauth_refresh_token",
                        "proxy_used": candidate,
                        "extra": {"registration_driver": "oauth_refresh_token"},
                    }
                    break
                error_code = str(candidate_refresh.get("error_code") or "").strip()
                oauth_refresh_errors.append(
                    str(
                        candidate_refresh.get("error_message")
                        or "OAuth Refresh Token did not return an Access Token"
                    )[:1000]
                )
                if not _is_retryable_http_refresh_error(error_code):
                    if error_code and error_code != "internal_error":
                        selected_proxy = candidate
                    break
            except Exception as exc:
                oauth_refresh_errors.append(f"{type(exc).__name__}: {exc}"[:1000])
                if should_cancel and should_cancel():
                    raise
                if not _is_retryable_http_refresh_error(
                    _http_refresh_exception_code(exc)
                ):
                    break

        if not refreshed:
            logger.log(
                "OAuth Refresh Token 刷新未成功，继续尝试其他 AT 获取方式",
                level="warning",
                event_type="state",
                detail={
                    "stage": "session_refresh_fallback",
                    "run_item_id": run_item_id,
                    "account_id": normalized_account_id,
                    "strategy": "oauth_refresh_token_fallback",
                    "attempts": len(oauth_refresh_errors),
                },
            )

    if not refreshed and (session_token or cookies):
        logger.log(
            "检测到旧 Session Token/Cookie，先通过统一代理链快速刷新新的 AT",
            event_type="state",
            detail={
                "stage": "session_refresh",
                "run_item_id": run_item_id,
                "account_id": normalized_account_id,
                "strategy": "session_token_http",
                "attempt_limit": proxy_attempt_limit,
            },
        )
        session_proxy_candidates = [selected_proxy] + [
            candidate
            for candidate in proxy_candidates
            if candidate != selected_proxy
        ]
        session_http_started = time.monotonic()
        for attempt_index, candidate in enumerate(session_proxy_candidates):
            remaining = session_http_timeout - (
                time.monotonic() - session_http_started
            )
            if attempt_index > 0 and remaining < 1.0:
                break
            attempt_timeout = (
                session_http_timeout
                if attempt_index == 0
                else max(1.0, remaining)
            )
            try:
                result = legacy_engine_bridge.run(
                    "chatgpt.session.refresh_http",
                    run_item_id=run_item_id,
                    input_data={
                        "strategy": "session_token_http",
                        "account_id": normalized_account_id,
                        "expected_email": email,
                        "expected_account_id": expected_account_id,
                        "session": previous_session,
                        "session_token": session_token,
                        "cookies": cookies,
                        "proxy": candidate,
                        "timeout_seconds": attempt_timeout,
                    },
                    config=refresh_config,
                    on_event=lambda event: _handle_bridge_event(
                        WorkbenchesRepository(),
                        run_item_id,
                        logger,
                        event,
                    ) if run_item_id > 0 else None,
                    should_cancel=should_cancel,
                    timeout=max(10.0, attempt_timeout + 5.0),
                )
                candidate_refresh = (
                    dict(result.get("session_refresh") or {})
                    if isinstance(result.get("session_refresh"), dict)
                    else {}
                )
                if (
                    candidate_refresh.get("success")
                    and str(candidate_refresh.get("access_token") or "").strip()
                ):
                    refreshed = candidate_refresh
                    selected_proxy = candidate
                    break
                error_code = str(candidate_refresh.get("error_code") or "").strip()
                token_refresh_errors.append(
                    str(
                        candidate_refresh.get("error_message")
                        or "Session Token/Cookie HTTP refresh did not return an Access Token"
                    )[:500]
                )
                if not _is_retryable_http_refresh_error(error_code):
                    if error_code and error_code != "internal_error":
                        selected_proxy = candidate
                    break
            except Exception as exc:
                token_refresh_errors.append(f"{type(exc).__name__}: {exc}"[:500])
                if _is_terminal_session_refresh_error(exc):
                    raise
                if should_cancel and should_cancel():
                    raise
                if not _is_retryable_http_refresh_error(
                    _http_refresh_exception_code(exc)
                ):
                    break

    if not refreshed and (session_token or cookies):
        try:
            browser_timeout = max(
                30,
                min(
                    90,
                    int(refresh_config.get("session_token_refresh_timeout") or 35),
                ),
            )
        except (TypeError, ValueError):
            browser_timeout = 35
        browser_config = dict(refresh_config)
        browser_config["session_token_refresh_timeout"] = browser_timeout
        candidate = selected_proxy
        logger.log(
            "快速 Session 刷新未成功，执行一次短时浏览器续签",
            level="warning",
            event_type="state",
            detail={
                "stage": "session_refresh_fallback",
                "run_item_id": run_item_id,
                "account_id": normalized_account_id,
                "strategy": "session_token_browser",
                "attempt_limit": 1,
                "timeout_seconds": browser_timeout,
            },
        )
        try:
            result = legacy_engine_bridge.run(
                "chatgpt.session.refresh_from_token",
                run_item_id=run_item_id,
                input_data={
                    "account_id": normalized_account_id,
                    "expected_email": email,
                    "expected_account_id": expected_account_id,
                    "session": previous_session,
                    "session_token": session_token,
                    "cookies": cookies,
                    "proxy": candidate,
                },
                config=browser_config,
                on_event=lambda event: _handle_bridge_event(
                    WorkbenchesRepository(),
                    run_item_id,
                    logger,
                    event,
                ) if run_item_id > 0 else None,
                should_cancel=should_cancel,
                timeout=max(45.0, float(browser_timeout) + 15.0),
            )
            candidate_refresh = (
                dict(result.get("session_refresh") or {})
                if isinstance(result.get("session_refresh"), dict)
                else {}
            )
            if str(candidate_refresh.get("access_token") or "").strip():
                refreshed = candidate_refresh
                selected_proxy = candidate
        except Exception as exc:
            token_refresh_errors.append(f"{type(exc).__name__}: {exc}"[:500])
            if _is_terminal_session_refresh_error(exc):
                raise
            if should_cancel and should_cancel():
                raise

    if not refreshed:
        if token_refresh_errors:
            logger.log(
                "旧 Session Token/Cookie 续签未成功，继续回退省流无头登录",
                level="warning",
                event_type="state",
                detail={
                    "stage": "session_refresh_fallback",
                    "run_item_id": run_item_id,
                    "account_id": normalized_account_id,
                    "attempts": len(token_refresh_errors),
                },
            )
        mailbox = (
            _ensure_account_mailbox_material(normalized_account_id, email)
            if normalized_account_id > 0
            else {}
        )
        headless_refresh_errors: list[str] = []
        last_headless_error: Exception | None = None
        headless_proxy_candidates = [selected_proxy] + [
            candidate
            for candidate in proxy_candidates
            if candidate != selected_proxy
        ]
        for candidate in headless_proxy_candidates:
            selected_proxy = candidate
            logger.log(
                "正在通过省流无头浏览器重新登录并获取新的 AT/Session",
                event_type="state",
                detail={
                    "stage": "session_refresh",
                    "run_item_id": run_item_id,
                    "account_id": normalized_account_id,
                    "proxy": _masked_proxy(selected_proxy),
                    "strategy": "headless_login",
                    "attempt": len(headless_refresh_errors) + 1,
                    "max_attempts": proxy_attempt_limit,
                },
            )
            try:
                result = legacy_engine_bridge.run(
                    "chatgpt.session.refresh_headless",
                    run_item_id=run_item_id,
                    input_data={
                        "account_id": normalized_account_id,
                        "email": email,
                        "password": password,
                        "proxy": selected_proxy,
                        "mailbox": mailbox,
                    },
                    config=refresh_config,
                    on_event=lambda event: _handle_bridge_event(
                        WorkbenchesRepository(),
                        run_item_id,
                        logger,
                        event,
                    ) if run_item_id > 0 else None,
                    should_cancel=should_cancel,
                    timeout=_session_refresh_bridge_timeout(refresh_config),
                )
                candidate_refresh = (
                    dict(result.get("session_refresh") or {})
                    if isinstance(result.get("session_refresh"), dict)
                    else {}
                )
                if str(candidate_refresh.get("access_token") or "").strip():
                    refreshed = candidate_refresh
                    break
                headless_refresh_errors.append("RuntimeError: headless login returned no Access Token")
            except Exception as exc:
                last_headless_error = exc
                headless_refresh_errors.append(f"{type(exc).__name__}: {exc}"[:1000])
                if _is_terminal_session_refresh_error(exc):
                    raise
                if should_cancel and should_cancel():
                    raise
        if not refreshed and headless_refresh_errors:
            detail = " | ".join(headless_refresh_errors[:5])
            raise RuntimeError(
                f"省流无头登录已尝试 {len(headless_refresh_errors)}/{proxy_attempt_limit} 个代理，全部失败：{detail}"
            ) from last_headless_error
    token = str(refreshed.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("省流无头重新登录完成，但没有取得新的 Access Token")
    refreshed_refresh_token = str(
        refreshed.get("refresh_token") or refresh_token or ""
    ).strip()
    refreshed_id_token = str(
        refreshed.get("id_token") or refreshed.get("idToken") or token
    ).strip()
    session_json = str(refreshed.get("session") or "").strip()
    session_token = str(refreshed.get("session_token") or "").strip()
    cookies = str(refreshed.get("cookies") or "").strip()
    refreshed_at = _utcnow().isoformat().replace("+00:00", "Z")

    if normalized_account_id > 0:
        from core.account_graph import patch_account_graph

        extra = dict(refreshed.get("extra") or {})
        legacy_extra = dict(overview_summary.get("legacy_extra") or {})
        for key in (
            "user",
            "account",
            "expires",
            "device_id",
            "registration_driver",
            "registration_health_checks",
            "storage_state",
            "fingerprint",
        ):
            if extra.get(key) not in (None, "", {}, []):
                legacy_extra[key] = extra[key]
        legacy_extra.update(
            {
                "proxy_used": selected_proxy,
                "session_refreshed_at": refreshed_at,
                "session_refresh_driver": str(
                    refreshed.get("driver")
                    or (
                        "session_token_browser"
                        if dict(refreshed.get("extra") or {}).get("registration_driver")
                        == "session_token_browser"
                        else "headless_low_traffic"
                    )
                ),
            }
        )
        parsed = parse_credentials(token)
        claims = parsed[0] if parsed else None
        refreshed_account_id = str(
            refreshed.get("account_id")
            or (claims.account_id if claims else "")
            or (claims.subject if claims else "")
            or ""
        ).strip()
        expires_at = refreshed.get("expires_at")
        if isinstance(expires_at, datetime):
            expires_at = expires_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        elif not expires_at and claims and claims.expires_at:
            expires_at = datetime.fromtimestamp(
                claims.expires_at,
                tz=timezone.utc,
            ).isoformat().replace("+00:00", "Z")
        with Session(engine) as session:
            model = session.get(AccountModel, normalized_account_id)
            if not model:
                raise RuntimeError("重新登录完成后账号记录已不存在")
            if refreshed_account_id:
                model.user_id = refreshed_account_id
            model.updated_at = _utcnow()
            patch_account_graph(
                session,
                model,
                primary_token=token,
                summary_updates={"legacy_extra": legacy_extra},
                credential_updates={
                    "access_token": token,
                    "session": session_json,
                    "session_token": session_token,
                    "cookies": cookies,
                    "refresh_token": refreshed_refresh_token,
                    "id_token": refreshed_id_token,
                    "account_id": refreshed_account_id,
                    "expires_at": expires_at,
                },
            )
            session.add(model)
            session.commit()

    logger.log(
        "AT 刷新完成，新的凭证已入库",
        event_type="state",
        detail={
            "stage": "session_refresh_ready",
            "run_item_id": run_item_id,
            "account_id": normalized_account_id,
            "token_changed": bool(previous_token and previous_token != token),
        },
    )
    parsed_final = parse_credentials(token)
    final_account_id = str(
        refreshed.get("account_id")
        or (parsed_final[0].account_id if parsed_final else "")
        or (parsed_final[0].subject if parsed_final else "")
        or ""
    ).strip()
    final_expires_at = refreshed.get("expires_at")
    if isinstance(final_expires_at, datetime):
        final_expires_at = final_expires_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    elif not final_expires_at and parsed_final and parsed_final[0].expires_at:
        final_expires_at = datetime.fromtimestamp(
            parsed_final[0].expires_at,
            tz=timezone.utc,
        ).isoformat().replace("+00:00", "Z")
    return {
        "access_token": token,
        "session": session_json,
        "session_token": session_token,
        "cookies": cookies,
        "refresh_token": refreshed_refresh_token,
        "id_token": refreshed_id_token,
        "account_id": final_account_id,
        "expires_at": str(final_expires_at or ""),
        "email": email,
        "proxy_used": selected_proxy,
        "refreshed_at": refreshed_at,
        "token_changed": bool(previous_token and previous_token != token),
        "driver": str(
            refreshed.get("driver")
            or (
                "session_token_browser"
                if dict(refreshed.get("extra") or {}).get("registration_driver")
                == "session_token_browser"
                else "headless_low_traffic"
            )
        ),
    }


def _normalize_gcash_registration_proxy(value: str) -> str:
    """Return a registration proxy URL accepted by Roxy."""

    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        legacy_parts = text.split(":", 3)
        if (
            "@" not in text
            and len(legacy_parts) == 4
            and legacy_parts[1].isdigit()
        ):
            host, port, username, password = legacy_parts
            text = (
                f"{quote(username, safe='')}:{quote(password, safe='')}"
                f"@{host}:{port}"
            )
        text = f"http://{text}"

    parsed = urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError("unsupported scheme")
    if not parsed.hostname:
        raise ValueError("missing host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid port") from exc
    if port is None:
        raise ValueError("missing port")
    return text


def _gcash_registration_proxy_candidates(
    configured_pool: str,
    account_proxy: str,
) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()
    configured = normalize_proxy_lines(configured_pool)
    source_name = "registration pool" if configured else "account history"
    source_values = configured or normalize_proxy_lines(account_proxy)
    sources = [
        (source_name, index, value)
        for index, value in enumerate(source_values, start=1)
    ]
    for source, index, value in sources:
        try:
            normalized = _normalize_gcash_registration_proxy(value)
        except ValueError as exc:
            raise RuntimeError(
                f"GCash Roxy {source} proxy #{index} is invalid: {exc}"
            ) from exc
        if normalized and normalized not in seen:
            seen.add(normalized)
            candidates.append(normalized)
    return candidates


def _gcash_browser_account_material(
    account_id: int | None,
    email: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    normalized_account_id = int(account_id or 0)
    if normalized_account_id <= 0:
        raise RuntimeError("GCash Roxy 二维码流程只支持已入库账号")

    from core.account_graph import load_account_graphs

    with Session(engine) as session:
        model = session.get(AccountModel, normalized_account_id)
        if not model or str(model.platform or "").strip().lower() != "chatgpt":
            raise RuntimeError("GCash Roxy 登录账号不存在")
        graph = load_account_graphs(session, [normalized_account_id]).get(
            normalized_account_id,
            {},
        )
        overview = dict(graph.get("overview") or {})
        legacy_extra = dict(overview.get("legacy_extra") or {})
        credentials = {
            str(item.get("key") or ""): str(item.get("value") or "")
            for item in graph.get("credentials") or []
            if str(item.get("scope") or "") == "platform"
        }
        resolved_email = str(model.email or email or "").strip()
        password = str(
            model.password
            or legacy_extra.get("registration_password")
            or ""
        )
        account_proxy = str(
            legacy_extra.get("proxy_used")
            or overview.get("proxy_used")
            or ""
        ).strip()
        old_token = str(
            credentials.get("access_token")
            or credentials.get("legacy_token")
            or ""
        ).strip()
        saved_session = str(
            credentials.get("session")
            or credentials.get("session_json")
            or ""
        ).strip()
        saved_session_token = str(
            credentials.get("session_token")
            or credentials.get("sessionToken")
            or ""
        ).strip()
        saved_cookies = str(credentials.get("cookies") or "").strip()
        saved_storage_state = (
            legacy_extra.get("storage_state")
            or credentials.get("storage_state")
            or {}
        )
        expected_account_id = ""
        parsed_old_token = parse_credentials(old_token)
        if parsed_old_token:
            expected_account_id = str(parsed_old_token[0].account_id or "").strip()

    if not resolved_email or not old_token:
        raise RuntimeError("GCash Roxy 登录账号缺少邮箱或旧 AT")
    mailbox = _ensure_account_mailbox_material(normalized_account_id, resolved_email)

    register_profile = WorkbenchesRepository().get_profile("register") or {}
    register_config = dict(register_profile.get("config") or {})
    browser_config = {
        **{
            key: value
            for key, value in register_config.items()
            if key.startswith("roxy_")
            or key.startswith("registration_")
            or key in {"local_proxy", "global_local_proxy"}
        },
        **config,
    }
    configured_pool = str(
        config.get("registration_proxy_pool")
        or register_config.get("registration_proxy_pool")
        or ""
    )
    proxy_candidates = _gcash_registration_proxy_candidates(
        configured_pool,
        account_proxy,
    )
    if not proxy_candidates:
        raise RuntimeError("GCash Roxy 登录需要注册代理池，禁止本地 IP 直连")
    browser_config["registration_proxy_pool"] = "\n".join(proxy_candidates)
    browser_config["local_proxy"] = _resolve_local_proxy(browser_config)
    browser_config["roxy_keep_browser_open"] = False
    browser_config["roxy_delete_profile_after_run"] = True
    return {
        "account_id": normalized_account_id,
        "email": resolved_email,
        "password": password,
        "old_access_token": old_token,
        "session": saved_session,
        "session_token": saved_session_token,
        "cookies": saved_cookies,
        "storage_state": saved_storage_state,
        "expected_account_id": expected_account_id,
        "mailbox": mailbox,
        "registration_proxy": proxy_candidates[0],
        "registration_proxies": proxy_candidates,
        "config": browser_config,
    }


def _persist_gcash_browser_session(
    account_id: int,
    browser_result: dict[str, Any],
) -> dict[str, Any]:
    material = dict(browser_result.get("session_material") or {})
    subscription = dict(browser_result.get("subscription") or {})
    token = str(material.get("access_token") or "").strip()
    if not token:
        raise RuntimeError("GCash 到账后没有取得新的 Access Token")
    plan = str(
        subscription.get("plan")
        or subscription.get("plan_type")
        or subscription.get("planType")
        or ""
    ).strip().lower()
    if plan != "plus":
        raise RuntimeError(f"GCash 新 AT 未确认 Plus: {plan or 'unknown'}")

    from core.account_graph import patch_account_graph
    try:
        from core.account_graph import load_account_graphs
    except ImportError:
        load_account_graphs = None

    checked_at = _utcnow().isoformat().replace("+00:00", "Z")
    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            raise RuntimeError("GCash 到账后账号记录已不存在")
        parsed = parse_credentials(token)
        claims = parsed[0] if parsed else None
        if claims:
            model.user_id = claims.account_id or claims.subject or model.user_id
        model.updated_at = _utcnow()
        graph = (
            load_account_graphs(session, [int(account_id)]).get(int(account_id), {})
            if load_account_graphs is not None
            else {}
        )
        overview = dict(graph.get("overview") or {})
        legacy_extra = dict(overview.get("legacy_extra") or {})
        storage_state = material.get("storage_state")
        if isinstance(storage_state, dict) and storage_state.get("cookies"):
            legacy_extra["storage_state"] = storage_state
        patch_account_graph(
            session,
            model,
            primary_token=token,
            credential_updates={
                "access_token": token,
                "session": str(material.get("session") or ""),
                "session_token": str(material.get("session_token") or ""),
                "cookies": str(material.get("cookies") or ""),
            },
            summary_updates={
                "valid": True,
                "plan_state": "plus",
                "plan_name": "Plus",
                "plan": "plus",
                "membership_type": "plus",
                "individual_membership_type": "plus",
                "subscription_source": "gcash_roxy_browser",
                "checked_at": checked_at,
                "plus_confirmed_at": checked_at,
                "gcash_paid_at": checked_at,
                "legacy_extra": legacy_extra,
            },
        )
        session.add(model)
        session.commit()
    return {
        "token_changed": True,
        "plan": "plus",
        "checked_at": checked_at,
    }


def _bridge_timeout(config: dict[str, Any]) -> float:
    base = float(config.get("worker_timeout") or 3600)
    payment = config.get("api_payment") if isinstance(config.get("api_payment"), dict) else {}
    if payment.get("enabled"):
        base = max(
            base,
            float(payment.get("queue_timeout") or 1800)
            + float(payment.get("payment_timeout") or 1800)
            + 300,
        )
    return base


def _session_refresh_bridge_timeout(config: dict[str, Any]) -> float:
    """Keep one account's AT refresh from holding a worker indefinitely."""
    try:
        configured = float(config.get("session_refresh_timeout") or 240)
    except (TypeError, ValueError):
        configured = 240.0
    configured = max(60.0, min(configured, 600.0))
    return min(_bridge_timeout(config), configured)


def _is_terminal_session_refresh_error(error: Exception | str) -> bool:
    text = str(error or "").strip().lower()
    return any(
        marker in text
        for marker in (
            "you do not have an account because it has been deleted or deactivated",
            "account_deleted",
            "account_deactivated",
            "account_banned",
        )
    )


def _is_retryable_http_refresh_error(error_code: object) -> bool:
    """Only rotate a provider proxy when the request itself could not travel."""
    code = str(error_code or "").strip().lower()
    return code in {"proxy_connect", "timeout", "transport_error"}


def _http_refresh_exception_code(error: Exception | str) -> str:
    text = str(error or "").strip().lower()
    if any(marker in text for marker in ("timed out", "timeout", "超时")):
        return "timeout"
    if any(
        marker in text
        for marker in (
            "proxy",
            "tunnel",
            "connection failed",
            "connection reset",
            "could not connect",
            "could not resolve",
            "name resolution",
        )
    ):
        return "proxy_connect"
    return ""


def _bounded_refresh_timeout(config: dict[str, Any], key: str, default: float) -> float:
    try:
        configured = float(config.get(key) or default)
    except (TypeError, ValueError):
        configured = default
    return max(3.0, min(configured, 60.0))


def _upi_item_config(config: dict[str, Any]) -> dict[str, Any]:
    item_config = dict(config or {})
    payment = dict(item_config.get("api_payment") or {})
    if payment.get("enabled"):
        candidates = [
            dict(item)
            for item in payment.get("credentials") or []
            if isinstance(item, dict) and str(item.get("credential") or "").strip()
        ]
        if not str(payment.get("credential") or "").strip() and not candidates:
            raise UpiWorkflowError(
                "Foarge API payment is enabled but the CDK pool is empty",
                code="api_payment_credential_missing",
                stage="preflight",
            )
        if candidates:
            payment["credentials"] = candidates
        payment["payment_timeout"] = max(
            1.0,
            float(payment.get("payment_timeout") or 1800.0),
        )
        item_config["api_payment"] = payment
    return item_config


def _verify_upi_subscription(
    *,
    run_item_id: int,
    token: str,
    config: dict[str, Any],
    on_event,
    should_cancel,
    session_token: str = "",
    cookies: str = "",
) -> dict[str, Any]:
    result = legacy_engine_bridge.run(
        "upi.subscription",
        run_item_id=run_item_id,
        input_data={
            "access_token": token,
            "session_token": session_token,
            "cookies": cookies,
        },
        config=config,
        on_event=on_event,
        should_cancel=should_cancel,
        timeout=max(35.0, float(config.get("subscription_check_timeout") or 25.0) + 10.0),
    )
    checked = result.get("subscription") if isinstance(result.get("subscription"), dict) else {}
    plan = str(checked.get("status") or "unknown").strip().lower()
    if plan not in {"free", "plus", "team"}:
        plan = "unknown"
    return {
        "plan": plan,
        "source": str(checked.get("source") or ""),
        "account_id": str(checked.get("account_id") or ""),
        "active": checked.get("active"),
        "route": str(checked.get("route") or ""),
        "trial_eligible": checked.get("trial_eligible"),
        "trial_state": str(checked.get("trial_state") or ""),
        "trial_offers": list(checked.get("trial_offers") or []),
        "trial_probe": dict(checked.get("trial_probe") or {}),
        "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
    }


def _gcash_subscription_check_config(config: dict[str, Any]) -> dict[str, Any]:
    check_config = dict(config or {})
    if not str(check_config.get("upi_inout_proxy_pool") or "").strip():
        registration_proxies = normalize_proxy_lines(
            str(check_config.get("registration_proxy_pool") or "")
        )
        if registration_proxies:
            check_config["upi_inout_proxy_pool"] = registration_proxies[0]
    return check_config


def _gcash_subscription_check_configs(
    config: dict[str, Any],
    *,
    retry_403: bool,
) -> list[dict[str, Any]]:
    base = _gcash_subscription_check_config(config)
    if not retry_403:
        return [base]
    proxies = normalize_proxy_lines(str(base.get("registration_proxy_pool") or ""))
    if not proxies:
        return [base]
    configs: list[dict[str, Any]] = []
    for proxy in proxies[:5]:
        attempt_config = dict(base)
        attempt_config["upi_inout_proxy_pool"] = proxy
        configs.append(attempt_config)
    return configs


def _gcash_subscription_error_code(
    error: Exception,
    bridge_error: dict[str, Any] | None = None,
) -> str:
    code = str(
        (bridge_error or {}).get("error_code")
        or getattr(error, "error_code", "")
        or ""
    ).strip().lower()
    text = str(error or "").strip().lower()
    if code in {"403", "http_403"} or "403" in text:
        return "http_403"
    return code or type(error).__name__


def _write_gcash_qr_image(link: str, target: Path) -> dict[str, int]:
    import qrcode

    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(
        f"{target.stem}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=12,
        border=4,
    )
    qr.add_data(str(link or "").strip())
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    try:
        image.save(temporary, format="PNG")
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    width, height = image.size
    return {"width": int(width), "height": int(height)}


def _mark_account_subscription(account_id: int | None, checked: dict[str, Any]) -> None:
    if not account_id:
        return
    plan = str(checked.get("plan") or "").strip().lower()
    if plan not in {"free", "plus", "team"}:
        return
    from core.account_graph import (
        patch_account_graph,
        recover_lifecycle_status_for_valid_account,
    )

    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            return
        overview = session.get(AccountOverviewModel, int(account_id))
        was_plus = bool(
            overview
            and (
                str(overview.plan_state or "").strip().lower() == "subscribed"
                or str(overview.plan_name or "").strip().lower() == "plus"
            )
        )
        checked_at = str(
            checked.get("checked_at")
            or _utcnow().isoformat().replace("+00:00", "Z")
        )
        summary_updates = {
            "valid": True,
            "plan_state": plan,
            "plan_name": plan.title(),
            "plan": plan,
            "membership_type": plan,
            "individual_membership_type": plan,
            "subscription_source": str(checked.get("source") or ""),
            "checked_at": checked_at,
            # Persist the verification result so the UI can reconstruct the
            # badge after a reload or a page/mode change.
            "subscription_check": {
                "status": "succeeded",
                "ok": True,
                "plan": plan,
                "source": str(checked.get("source") or ""),
                "route": str(checked.get("route") or ""),
                "checked_at": checked_at,
                "trial_eligible": checked.get("trial_eligible"),
                "trial_state": str(checked.get("trial_state") or ""),
                "trial_offers": list(checked.get("trial_offers") or []),
            },
            "trial_eligibility": {
                "status": (
                    "eligible"
                    if checked.get("trial_eligible") is True
                    else "ineligible"
                    if checked.get("trial_eligible") is False
                    else "unknown"
                ),
                "eligible": checked.get("trial_eligible"),
                "state": str(checked.get("trial_state") or ""),
                "offers": list(checked.get("trial_offers") or []),
                "source": "chatgpt_check_coupon",
                "checked_at": checked_at,
            },
        }
        if plan == "plus" and (
            not was_plus
            or checked.get("record_plus_confirmation") is True
        ):
            summary_updates["plus_confirmed_at"] = checked_at
        # A successful subscription check proves the account is usable again.
        # Restore the lifecycle before patching so the graph derivation does
        # not keep forcing validity_status back to ``invalid``.
        graph = {
            "lifecycle_status": overview.lifecycle_status if overview else "",
            # Use the freshly verified plan rather than the stale value that
            # may have been recorded while the account was invalid.
            "plan_state": plan,
            "overview": overview.get_summary() if overview else {},
        }
        recovered_lifecycle = recover_lifecycle_status_for_valid_account(graph)
        patch_account_graph(
            session,
            model,
            lifecycle_status=recovered_lifecycle,
            summary_updates=summary_updates,
        )
        session.commit()
    if plan == "free":
        try:
            from application.oai_chain_audits import (
                schedule_verified_free_account_audit,
            )

            schedule_verified_free_account_audit(int(account_id))
        except Exception:
            # Subscription verification remains authoritative even if the
            # background audit queue is temporarily unavailable.
            pass


def _mark_account_plus(account_id: int | None, postcheck: dict[str, Any]) -> None:
    _mark_account_subscription(
        account_id,
        {**postcheck, "plan": "plus", "record_plus_confirmation": True},
    )


def _mark_account_subscription_cancelled(
    account_id: int | None,
    cancellation: dict[str, Any],
) -> None:
    if not account_id:
        return
    from core.account_graph import patch_account_graph

    cancelled_at = str(
        cancellation.get("cancelled_at")
        or _utcnow().isoformat().replace("+00:00", "Z")
    )
    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            return
        patch_account_graph(
            session,
            model,
            summary_updates={
                "subscription_will_renew": False,
                "subscription_cancellation": {
                    "status": "cancelled",
                    "already_cancelled": bool(cancellation.get("already_cancelled")),
                    "will_renew": False,
                    "cancellation_outcome": str(
                        cancellation.get("cancellation_outcome") or "deactivate"
                    ),
                    "active_until": cancellation.get("active_until"),
                    "route": str(cancellation.get("route") or "kakao_open_api"),
                    "source": str(cancellation.get("source") or "kakao_open_api"),
                    "job_id": str(cancellation.get("job_id") or ""),
                    "message": str(cancellation.get("message") or ""),
                    "cancelled_at": cancelled_at,
                },
            },
        )
        session.commit()


def _kakao_cdk_codes(
    config: dict[str, Any],
    provider: str = KAKAO_CUSTOMER_API,
) -> list[str]:
    payment = config.get("api_payment") if isinstance(config.get("api_payment"), dict) else {}
    pool_key = (
        "payment_link_cdk_pool"
        if kakao_payment_provider(provider) == KAKAO_PAYMENT_LINK_API
        else "cdk_pool"
    )
    return [
        line.strip()
        for line in str(payment.get(pool_key) or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _kakao_order_plus_confirmed(order: dict[str, Any]) -> bool:
    subscription = (
        dict(order.get("subscription") or {})
        if isinstance(order.get("subscription"), dict)
        else {}
    )
    plan = str(
        subscription.get("plan")
        or subscription.get("planType")
        or subscription.get("plan_type")
        or ""
    ).strip().lower()
    subscription_status = str(subscription.get("status") or "").strip().upper()
    order_status = str(order.get("status") or "").strip().upper()
    return (
        plan in {"plus", "team", "pro"}
        or subscription_status
        in {"PLUS", "ACTIVE", "SUBSCRIBED", "CONFIRMED", "SUCCEEDED", "SUCCESS"}
        or order_status in {"COMPLETED", "SUCCEEDED", "SUCCESS"}
    )


def _run_kakao_customer_api_flow(
    *,
    profile_id: int,
    run_item_id: int,
    account_id: int | None,
    session_cookie: str,
    link: str,
    config: dict[str, Any],
    final_result: dict[str, Any],
    repository: WorkbenchesRepository,
    logger,
    run_id: str = "",
    email: str = "",
    item_index: int = 0,
    registration: dict[str, Any] | None = None,
    claim_cdk: Callable[[], str | None] | None = None,
    release_cdk: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    from workbenches.kakao_open_api import (
        KakaoOpenApiError,
        describe_session_credential,
        get_order,
        get_order_by_cdk,
        submit_order,
    )

    payment = dict(config.get("api_payment") or {})
    cdk = claim_cdk() if claim_cdk is not None else next(iter(_kakao_cdk_codes(config)), None)
    if not cdk:
        raise RuntimeError("韩国支付 CDK 池中没有可用 CDK")

    def release() -> None:
        if release_cdk is not None:
            release_cdk(cdk)

    def record(outcome: str, *, message: str = "", order_id: str = "") -> None:
        recorder = getattr(repository, "record_kakao_cdk_usage", None)
        if not callable(recorder):
            return
        try:
            recorder(
                profile_id,
                cdk,
                outcome=outcome,
                run_id=run_id,
                run_item_id=run_item_id,
                account_id=account_id,
                email=email,
                provider_job_id=order_id,
                provider=KAKAO_CUSTOMER_API,
                message=message,
            )
        except Exception as exc:
            logger.log(
                f"CDK 使用记录保存失败：{type(exc).__name__}",
                level="warning",
                event_type="state",
                detail={"stage": "api_payment", "run_item_id": run_item_id},
            )

    repository.update_item(run_item_id, stage="api_payment")
    session_description = describe_session_credential(session_cookie)
    logger.log(
        "正在把本地 NicePay 长链提交到 Customer API 支付",
        event_type="state",
        detail={
            "stage": "api_payment",
            "run_item_id": run_item_id,
            "session_kind": session_description["kind"],
            "session_length": session_description["length"],
        },
    )
    try:
        submitted = submit_order(
            session_cookie,
            link,
            cdk_key=cdk,
            api_base=str(payment.get("base_url") or ""),
            timeout=float(payment.get("submit_timeout") or 75.0),
            account_email=email,
            max_attempts=int(payment.get("submit_attempts") or 2),
            retry_delay=float(payment.get("submit_retry_delay") or 3.0),
        )
    except KakaoOpenApiError as exc:
        if exc.status_code == 401:
            retired = repository.consume_kakao_cdks(profile_id, [cdk])
            record("cdk_rejected", message=str(exc))
            logger.log(
                "Customer API 已拒绝该 CDK，已移入不可用池",
                level="warning",
                detail={
                    "stage": "api_payment",
                    "run_item_id": run_item_id,
                    "cdk_pool": retired,
                },
            )
        else:
            if not exc.uncertain:
                release()
            record(
                "submit_uncertain" if exc.uncertain else "submit_failed",
                message=str(exc),
            )
        raise

    order_id = str(submitted.get("order_id") or "")
    customer_token = str(submitted.get("customer_token") or "")
    poll_url = str(submitted.get("poll_url") or "")
    state: dict[str, Any] = {
        "provider": "i7wap_customer_api",
        "channel": "KAKAO_KK",
        "mode": "READY_LINK",
        "order_id": order_id,
        "order_no": str(submitted.get("order_no") or ""),
        "status": str(submitted.get("status") or "PENDING"),
        "plus_confirmed": False,
        "link": link,
    }
    final_result["payment"] = state
    repository.update_item(run_item_id, result=final_result, stage="api_payment")
    record("accepted", message="Customer API order created", order_id=order_id)

    last_status = ""
    failure_statuses = {
        "FAILED",
        "ERROR",
        "EXPIRED",
        "CANCELLED",
        "CANCELED",
        "REJECTED",
    }
    while True:
        if logger.is_cancel_requested():
            release()
            raise LegacyBridgeError("任务已取消")
        try:
            if customer_token:
                order = get_order(
                    order_id,
                    customer_token=customer_token,
                    poll_url=poll_url,
                    api_base=str(payment.get("base_url") or ""),
                    timeout=float(payment.get("status_timeout") or 30.0),
                )
            else:
                order = get_order_by_cdk(
                    order_id,
                    cdk_key=cdk,
                    api_base=str(payment.get("base_url") or ""),
                    timeout=float(payment.get("status_timeout") or 30.0),
                )
        except KakaoOpenApiError as exc:
            if not exc.uncertain:
                release()
                record("status_failed", message=str(exc), order_id=order_id)
                raise
            logger.log(
                f"韩国支付订单状态暂时不可用：{exc}",
                level="warning",
                event_type="state",
                detail={"stage": "api_payment", "run_item_id": run_item_id},
            )
            time.sleep(max(0.1, float(payment.get("poll_interval") or 15.0)))
            continue

        status = str(order.get("status") or "PENDING").strip().upper()
        state.update(
            {
                "status": status,
                "qualification": dict(order.get("qualification") or {}),
                "extraction": dict(order.get("extraction") or {}),
                "payment": dict(order.get("payment") or {}),
                "subscription": dict(order.get("subscription") or {}),
                "problem_reason": order.get("problemReason"),
                "link": link,
                "updated_at": order.get("updatedAt"),
            }
        )
        final_result["payment"] = state
        repository.update_item(run_item_id, result=final_result, stage="plus_recheck")
        if status != last_status:
            last_status = status
            logger.log(
                f"韩国支付订单状态：{status}",
                event_type="state",
                detail={
                    "stage": "plus_recheck",
                    "run_item_id": run_item_id,
                    "status": status,
                },
            )

        if _kakao_order_plus_confirmed(order):
            recheck_mode = (
                str(payment.get("plus_recheck_mode") or "weak").strip().lower()
            )
            if recheck_mode != "strong":
                state["remote_plus_confirmed"] = True
                state["status"] = status or "COMPLETED"
                final_result["last_stage"] = "plus_recheck"
                release()
                record(
                    "payment_confirmed",
                    message="Customer API payment callback completed",
                    order_id=order_id,
                )
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_recheck",
                )
                postcheck, plus_sources = _run_kakao_weak_plus_recheck(
                    payment_source=KAKAO_CUSTOMER_API,
                    token=_access_token_from_session_credential(session_cookie),
                    config=config,
                    item_index=item_index,
                    registration=registration,
                    run_item_id=run_item_id,
                    final_result=final_result,
                    repository=repository,
                    logger=logger,
                )
                checked_at = str(
                    postcheck.get("checked_at")
                    or _utcnow().isoformat().replace("+00:00", "Z")
                )
                state.update(
                    {
                        "plus_confirmed": True,
                        "plus_sources": plus_sources,
                        "postcheck": postcheck,
                        "confirmed_at": checked_at,
                        "recheck_mode": "weak",
                    }
                )
                _mark_account_plus(
                    account_id,
                    {
                        "plan": "plus",
                        "source": "+".join(plus_sources),
                        "checked_at": checked_at,
                    },
                )
                record(
                    "plus_confirmed",
                    message=(
                        "Payment callback confirmed Plus; original AT also confirmed Plus"
                        if postcheck.get("verified")
                        else f"Payment callback confirmed Plus; AT weak recheck returned "
                        f"{postcheck.get('plan') or 'unknown'}"
                    ),
                    order_id=order_id,
                )
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_confirmed",
                )
                logger.log(
                    "Customer API payment confirmed; non-blocking Plus recheck completed",
                    event_type="state",
                    detail={"stage": "plus_confirmed", "run_item_id": run_item_id},
                )
                return state

            state["remote_plus_confirmed"] = True
            state["status"] = "refreshing_session"
            final_result["last_stage"] = "plus_recheck"
            release()
            record(
                "payment_confirmed",
                message="Customer API payment callback completed",
                order_id=order_id,
            )
            final_result["payment"] = state
            repository.update_item(
                run_item_id,
                result=final_result,
                stage="plus_recheck",
            )
            logger.log(
                "支付回调已完成，正在重新登录获取新 AT/Session 后复检 Plus",
                event_type="state",
                detail={"stage": "session_refresh", "run_item_id": run_item_id},
            )
            verification_config, verification_proxy = _kakao_at_verification_config(
                config,
                item_index=item_index,
                registration=registration,
            )
            refreshed = _refresh_chatgpt_session_headless(
                account_id=account_id,
                email=email,
                config=verification_config,
                run_item_id=run_item_id,
                logger=logger,
                registration=registration,
                should_cancel=logger.is_cancel_requested,
            )
            state["session_refresh"] = {
                "ok": True,
                "driver": str(refreshed.get("driver") or "headless_low_traffic"),
                "refreshed_at": str(refreshed.get("refreshed_at") or ""),
                "token_changed": bool(refreshed.get("token_changed")),
                "proxy": _masked_proxy(
                    str(refreshed.get("proxy_used") or verification_proxy)
                ),
            }
            state["status"] = "verifying_plus"
            final_result["payment"] = state
            repository.update_item(
                run_item_id,
                result=final_result,
                stage="plus_recheck",
            )
            postcheck = poll_plus_subscription(
                lambda: _verify_upi_subscription(
                    run_item_id=run_item_id,
                    token=str(refreshed.get("access_token") or ""),
                    config=verification_config,
                    on_event=lambda event: _handle_bridge_event(
                        repository,
                        run_item_id,
                        logger,
                        event,
                        final_result=final_result,
                    ),
                    should_cancel=logger.is_cancel_requested,
                ),
                timeout_seconds=min(
                    300.0,
                    max(0.0, float(payment.get("plus_verify_timeout") or 90.0)),
                ),
                interval_seconds=max(
                    0.0,
                    float(payment.get("plus_verify_interval") or 5.0),
                ),
                should_cancel=logger.is_cancel_requested,
            )
            state["postcheck"] = postcheck
            if not postcheck.get("verified") or str(postcheck.get("plan") or "").lower() != "plus":
                state["status"] = "plus_not_confirmed"
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_recheck",
                )
                record(
                    "plus_recheck_failed",
                    message=f"AT postcheck returned {postcheck.get('plan') or 'unknown'}",
                    order_id=order_id,
                )
                raise RuntimeError(
                    "支付回调已完成且重新登录成功，但新 AT 复检仍未确认 Plus"
                )

            state["plus_confirmed"] = True
            state["plus_sources"] = ["access_token"]
            state["status"] = status or "COMPLETED"
            checked_at = _utcnow().isoformat().replace("+00:00", "Z")
            state["confirmed_at"] = checked_at
            _mark_account_plus(
                account_id,
                {
                    "plan": "plus",
                    "source": str(postcheck.get("source") or "access_token"),
                    "checked_at": checked_at,
                },
            )
            record(
                "plus_confirmed",
                message="Fresh access token confirmed Plus after payment callback",
                order_id=order_id,
            )
            final_result["payment"] = state
            repository.update_item(
                run_item_id,
                result=final_result,
                stage="plus_confirmed",
            )
            logger.log(
                "新 AT 已确认 Plus，韩国支付流程完成",
                event_type="state",
                detail={"stage": "plus_confirmed", "run_item_id": run_item_id},
            )
            return state

        if status in failure_statuses:
            release()
            message = str(order.get("problemReason") or f"韩国支付订单结束：{status}")
            record("failed", message=message, order_id=order_id)
            raise RuntimeError(message)
        time.sleep(max(0.1, float(payment.get("poll_interval") or 15.0)))


def _run_kakao_payment_link_api_flow(
    *,
    profile_id: int,
    run_item_id: int,
    account_id: int | None,
    token: str,
    link: str,
    config: dict[str, Any],
    final_result: dict[str, Any],
    repository: WorkbenchesRepository,
    logger,
    run_id: str = "",
    email: str = "",
    item_index: int = 0,
    registration: dict[str, Any] | None = None,
    claim_cdk: Callable[[], str | None] | None = None,
    release_cdk: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    from workbenches.kakao_payment_link_api import (
        KakaoPaymentLinkApiError,
        get_submission_status,
        submit_payment_link,
    )

    payment = dict(config.get("api_payment") or {})
    cdk = (
        claim_cdk()
        if claim_cdk is not None
        else next(iter(_kakao_cdk_codes(config, KAKAO_PAYMENT_LINK_API)), None)
    )
    if not cdk:
        raise RuntimeError("Kakao Payment Link API CDK 池中没有可用 CDK")

    def release() -> None:
        if release_cdk is not None:
            release_cdk(cdk)

    def record(outcome: str, *, message: str = "", submission_id: str = "") -> None:
        recorder = getattr(repository, "record_kakao_cdk_usage", None)
        if not callable(recorder):
            return
        try:
            recorder(
                profile_id,
                cdk,
                outcome=outcome,
                run_id=run_id,
                run_item_id=run_item_id,
                account_id=account_id,
                email=email,
                provider_job_id=submission_id,
                provider=KAKAO_PAYMENT_LINK_API,
                message=message,
            )
        except Exception as exc:
            logger.log(
                f"Payment Link CDK 使用记录保存失败：{type(exc).__name__}",
                level="warning",
                event_type="state",
                detail={"stage": "api_payment", "run_item_id": run_item_id},
            )

    repository.update_item(run_item_id, stage="api_payment")
    logger.log(
        "正在把本地 NicePay 长链提交到 Kakao Payment Link API",
        event_type="state",
        detail={
            "stage": "api_payment",
            "run_item_id": run_item_id,
            "provider": KAKAO_PAYMENT_LINK_API,
        },
    )
    try:
        submitted = submit_payment_link(
            link,
            submit_cdk=cdk,
            api_base=str(payment.get("payment_link_base_url") or ""),
            timeout=float(payment.get("payment_link_submit_timeout") or 30.0),
        )
    except KakaoPaymentLinkApiError as exc:
        if not exc.uncertain:
            release()
        record(
            "submit_uncertain" if exc.uncertain else "submit_failed",
            message=str(exc),
        )
        raise

    submission_id = str(submitted.get("submission_id") or "")
    state: dict[str, Any] = {
        "provider": KAKAO_PAYMENT_LINK_API,
        "mode": "PAYMENT_LINK",
        "submission_id": submission_id,
        "status": str(submitted.get("state") or "pending").strip().lower(),
        "workstation_id": str(submitted.get("workstation_id") or ""),
        "queue_position": submitted.get("queue_position"),
        "submitted_at": submitted.get("submitted_at"),
        "plus_confirmed": False,
        "link": link,
    }
    final_result["payment"] = state
    repository.update_item(run_item_id, result=final_result, stage="api_payment")
    record("accepted", message="Payment Link API submission created", submission_id=submission_id)

    last_status = ""
    while True:
        if logger.is_cancel_requested():
            state["cancel_requested"] = True
            final_result["payment"] = state
            repository.update_item(run_item_id, result=final_result, stage="api_payment")
            record(
                "status_uncertain",
                message="Local task cancelled after payment submission",
                submission_id=submission_id,
            )
            raise LegacyBridgeError("任务已取消；远端支付任务已保留，请按 submission ID 核对")
        try:
            remote = get_submission_status(
                submission_id,
                api_base=str(payment.get("payment_link_base_url") or ""),
                timeout=float(payment.get("payment_link_status_timeout") or 30.0),
            )
        except KakaoPaymentLinkApiError as exc:
            if not exc.uncertain:
                release()
                record("status_failed", message=str(exc), submission_id=submission_id)
                raise
            logger.log(
                f"Payment Link API 状态暂时不可用：{exc}",
                level="warning",
                event_type="state",
                detail={"stage": "api_payment", "run_item_id": run_item_id},
            )
            time.sleep(
                max(0.1, float(payment.get("payment_link_poll_interval") or 5.0))
            )
            continue

        status = str(remote.get("state") or "pending").strip().lower()
        state.update(
            {
                "status": status,
                "workstation_id": str(remote.get("workstation_id") or ""),
                "queue_position": remote.get("queue_position"),
                "submitted_at": remote.get("submitted_at") or state.get("submitted_at"),
                "completed_at": remote.get("completed_at"),
                "expired_at": remote.get("expired_at"),
                "status_source": remote.get("status_source"),
                "link": link,
            }
        )
        final_result["payment"] = state
        repository.update_item(run_item_id, result=final_result, stage="api_payment")
        if status != last_status:
            last_status = status
            logger.log(
                f"Kakao Payment Link API 状态：{status}",
                event_type="state",
                detail={
                    "stage": "api_payment",
                    "run_item_id": run_item_id,
                    "status": status,
                    "submission_id": submission_id,
                },
            )

        if status == "expired":
            release()
            record(
                "expired",
                message="Payment link expired",
                submission_id=submission_id,
            )
            raise RuntimeError("Kakao Payment Link API 支付链接已失效")

        if status == "completed":
            recheck_mode = (
                str(payment.get("plus_recheck_mode") or "weak").strip().lower()
            )
            if recheck_mode != "strong":
                final_result["last_stage"] = "plus_recheck"
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_recheck",
                )
                postcheck, plus_sources = _run_kakao_weak_plus_recheck(
                    payment_source=KAKAO_PAYMENT_LINK_API,
                    token=token,
                    config=config,
                    item_index=item_index,
                    registration=registration,
                    run_item_id=run_item_id,
                    final_result=final_result,
                    repository=repository,
                    logger=logger,
                )
                checked_at = str(
                    postcheck.get("checked_at")
                    or _utcnow().isoformat().replace("+00:00", "Z")
                )
                state.update(
                    {
                        "plus_confirmed": True,
                        "plus_sources": plus_sources,
                        "postcheck": postcheck,
                        "confirmed_at": checked_at,
                        "recheck_mode": "weak",
                    }
                )
                _mark_account_plus(
                    account_id,
                    {
                        "plan": "plus",
                        "source": "+".join(plus_sources),
                        "checked_at": checked_at,
                    },
                )
                release()
                record(
                    "plus_confirmed",
                    message=(
                        "Payment completed; original AT also confirmed Plus"
                        if postcheck.get("verified")
                        else f"Payment completed; AT weak recheck returned "
                        f"{postcheck.get('plan') or 'unknown'}"
                    ),
                    submission_id=submission_id,
                )
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_confirmed",
                )
                logger.log(
                    "Kakao Payment Link API payment confirmed; non-blocking Plus recheck completed",
                    event_type="state",
                    detail={"stage": "plus_confirmed", "run_item_id": run_item_id},
                )
                return state

            final_result["last_stage"] = "plus_recheck"
            repository.update_item(run_item_id, result=final_result, stage="plus_recheck")
            logger.log(
                "Payment Link API 已确认支付，先刷新登录态再执行 AT Plus 强复检",
                event_type="state",
                detail={"stage": "plus_recheck", "run_item_id": run_item_id},
            )
            verification_token = token
            verification_config = config
            if account_id:
                verification_config, verification_proxy = _kakao_at_verification_config(
                    config,
                    item_index=item_index,
                    registration=registration,
                )
                refreshed = _refresh_chatgpt_session_headless(
                    account_id=account_id,
                    email=email,
                    config=verification_config,
                    run_item_id=run_item_id,
                    logger=logger,
                    registration=registration,
                    should_cancel=logger.is_cancel_requested,
                )
                verification_token = str(refreshed.get("access_token") or "").strip()
                if not verification_token:
                    raise RuntimeError(
                        "Payment Link API 支付完成，但重新登录没有取得新的 Access Token"
                    )
                state["session_refresh"] = {
                    "ok": True,
                    "driver": str(refreshed.get("driver") or "headless_low_traffic"),
                    "refreshed_at": str(refreshed.get("refreshed_at") or ""),
                    "token_changed": bool(refreshed.get("token_changed")),
                    "proxy": _masked_proxy(
                        str(refreshed.get("proxy_used") or verification_proxy)
                    ),
                }
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="plus_recheck",
                )
            postcheck = poll_plus_subscription(
                lambda: _verify_upi_subscription(
                    run_item_id=run_item_id,
                    token=verification_token,
                    config=verification_config,
                    on_event=lambda event: _handle_bridge_event(
                        repository,
                        run_item_id,
                        logger,
                        event,
                        final_result=final_result,
                    ),
                    should_cancel=logger.is_cancel_requested,
                ),
                timeout_seconds=float(payment.get("plus_verify_timeout") or 90.0),
                interval_seconds=float(payment.get("plus_verify_interval") or 5.0),
                should_cancel=logger.is_cancel_requested,
            )
            state["postcheck"] = postcheck
            if not postcheck.get("verified") or postcheck.get("plan") != "plus":
                release()
                final_result["payment"] = state
                repository.update_item(run_item_id, result=final_result, stage="plus_recheck")
                record(
                    "plus_unconfirmed",
                    message=f"AT postcheck plan={postcheck.get('plan') or 'unknown'}",
                    submission_id=submission_id,
                )
                raise RuntimeError("支付端已确认成功，但 AT Plus 强复检未通过")

            checked_at = str(
                postcheck.get("checked_at")
                or _utcnow().isoformat().replace("+00:00", "Z")
            )
            state["plus_confirmed"] = True
            state["confirmed_at"] = checked_at
            _mark_account_plus(account_id, postcheck)
            release()
            record(
                "plus_confirmed",
                message="Payment completed and AT Plus confirmed",
                submission_id=submission_id,
            )
            final_result["payment"] = state
            repository.update_item(
                run_item_id,
                result=final_result,
                stage="plus_confirmed",
            )
            logger.log(
                "Kakao Payment Link API 支付与 Plus 复检均已完成",
                event_type="state",
                detail={"stage": "plus_confirmed", "run_item_id": run_item_id},
            )
            return state

        time.sleep(max(0.1, float(payment.get("payment_link_poll_interval") or 5.0)))


def _kakao_at_verification_config(
    config: dict[str, Any],
    *,
    item_index: int,
    registration: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    registration = dict(registration or {})
    explicit = str(registration.get("proxy_used") or "").strip()
    proxies = normalize_proxy_lines(explicit) if explicit else normalize_proxy_lines(
        str(config.get("registration_proxy_pool") or "")
    )
    if not proxies:
        raise RuntimeError("韩国支付 AT 复验需要注册代理池，禁止使用本地 IP 直连")
    start = 0 if explicit else max(0, int(item_index)) % len(proxies)
    rotated = proxies[start:] + proxies[:start]
    verification_config = dict(config)
    verification_config["registration_proxy_pool"] = "\n".join(rotated)
    verification_config["upi_inout_proxy_pool"] = "\n".join(rotated)
    return verification_config, rotated[0]


def _access_token_from_session_credential(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""

    def find_token(node: Any) -> str:
        if isinstance(node, dict):
            for key in ("accessToken", "access_token", "token"):
                token = node.get(key)
                if isinstance(token, str) and token.strip():
                    return token.strip()
            for child in node.values():
                token = find_token(child)
                if token:
                    return token
        elif isinstance(node, list):
            for child in node:
                token = find_token(child)
                if token:
                    return token
        return ""

    try:
        token = find_token(json.loads(raw))
        if token:
            return token
    except (json.JSONDecodeError, TypeError):
        pass

    parsed = parse_credentials(raw)
    return parsed[0].token if parsed else ""


def _run_kakao_weak_plus_recheck(
    *,
    payment_source: str,
    token: str,
    config: dict[str, Any],
    item_index: int,
    registration: dict[str, Any] | None,
    run_item_id: int,
    final_result: dict[str, Any],
    repository: WorkbenchesRepository,
    logger,
) -> tuple[dict[str, Any], list[str]]:
    """Accept payment confirmation and use the current AT only as optional evidence."""

    checked_at = _utcnow().isoformat().replace("+00:00", "Z")
    postcheck: dict[str, Any] = {
        "mode": "weak",
        "required": False,
        "verified": False,
        "plan": "unknown",
        "source": "",
        "checked_at": checked_at,
    }
    verification_token = str(token or "").strip()
    if not verification_token:
        postcheck["skipped"] = "missing_access_token"
    else:
        try:
            verification_config, verification_proxy = _kakao_at_verification_config(
                config,
                item_index=item_index,
                registration=registration,
            )
            postcheck["proxy"] = _masked_proxy(verification_proxy)
            checked = _verify_upi_subscription(
                run_item_id=run_item_id,
                token=verification_token,
                config=verification_config,
                on_event=lambda event: _handle_bridge_event(
                    repository,
                    run_item_id,
                    logger,
                    event,
                    final_result=final_result,
                ),
                should_cancel=logger.is_cancel_requested,
            )
            postcheck.update(checked)
            postcheck["verified"] = str(checked.get("plan") or "").lower() == "plus"
        except Exception as exc:
            if logger.is_cancel_requested():
                raise
            postcheck.update(
                {
                    "error": f"{type(exc).__name__}: {exc}",
                    "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
            )
            logger.log(
                "Kakao AT weak recheck failed without blocking payment: "
                f"{type(exc).__name__}: {exc}",
                level="warning",
                event_type="state",
                detail={"stage": "plus_recheck", "run_item_id": run_item_id},
            )

    plus_sources = [payment_source]
    if postcheck.get("verified"):
        plus_sources.append("access_token")
    return postcheck, plus_sources


def _run_kakao_open_api_flow(
    *,
    item_index: int,
    profile_id: int,
    run_item_id: int,
    account_id: int | None,
    token: str,
    link: str,
    config: dict[str, Any],
    registration: dict[str, Any] | None,
    final_result: dict[str, Any],
    repository: WorkbenchesRepository,
    logger,
    run_id: str = "",
    email: str = "",
    claim_cdk: Callable[[], str | None] | None = None,
    release_cdk: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    from workbenches.kakao_open_api import KakaoOpenApiError, get_cancel_job, submit_redeem

    payment = dict(config.get("api_payment") or {})
    codes = _kakao_cdk_codes(config)
    if claim_cdk is None and item_index >= len(codes):
        raise RuntimeError(
            f"Kakao CDK 数量不足：第 {item_index + 1} 个账号没有可用 CDK"
        )
    verification_config, verification_proxy = _kakao_at_verification_config(
        config,
        item_index=item_index,
        registration=registration,
    )
    logger.log(
        "正在提交 Kakao CDK，并启动 Plus 刷新与取消订阅任务",
        event_type="state",
        detail={"stage": "api_payment", "run_item_id": run_item_id},
    )
    fallback_codes = deque(codes[item_index:])

    def next_cdk() -> str | None:
        if claim_cdk is not None:
            return claim_cdk()
        return fallback_codes.popleft() if fallback_codes else None

    submitted: dict[str, Any]
    cdk_pool_state: dict[str, Any] = {}
    removed_total = 0
    rejected_used = 0
    submit_attempts = 0
    accepted_code = ""

    def record_cdk_usage(
        code: str,
        outcome: str,
        *,
        message: str = "",
        provider_job_id: str = "",
    ) -> None:
        recorder = getattr(repository, "record_kakao_cdk_usage", None)
        if not callable(recorder):
            return
        try:
            recorder(
                profile_id,
                code,
                outcome=outcome,
                run_id=run_id,
                run_item_id=run_item_id,
                account_id=account_id,
                email=email,
                provider_job_id=provider_job_id,
                message=message,
            )
        except Exception as exc:
            logger.log(
                f"CDK 使用记录保存失败：{type(exc).__name__}",
                level="warning",
                event_type="state",
                detail={"stage": "api_payment", "run_item_id": run_item_id},
            )
    while True:
        code = next_cdk()
        if not code:
            raise RuntimeError(
                "Kakao CDK 已使用并移入使用池，但没有剩余 CDK 可供重试"
                if rejected_used
                else "Kakao CDK 池中没有可用 CDK"
            )
        submit_attempts += 1
        try:
            submitted = submit_redeem(
                code,
                link,
                token,
                api_key=str(payment.get("api_key") or ""),
                api_base=str(payment.get("base_url") or ""),
                timeout=float(payment.get("submit_timeout") or 75.0),
            )
        except KakaoOpenApiError as exc:
            if exc.code != "cdk_already_used":
                if release_cdk is not None:
                    release_cdk(code)
                raise
            rejected_used += 1
            moved = repository.consume_kakao_cdks(profile_id, [code])
            record_cdk_usage(code, "already_used", message=str(exc))
            removed_total += int(moved.get("removed") or 0)
            cdk_pool_state = dict(moved)
            logger.log(
                "Kakao CDK 已使用，已移入使用池，正在自动更换下一个 CDK",
                level="warning",
                event_type="state",
                detail={
                    "stage": "api_payment",
                    "run_item_id": run_item_id,
                    "cdk_attempt": submit_attempts,
                    "used_cdk_count": rejected_used,
                },
            )
            continue
        moved = repository.consume_kakao_cdks(profile_id, [code])
        accepted_code = code
        removed_total += int(moved.get("removed") or 0)
        cdk_pool_state = dict(moved)
        break
    cdk_pool_state.update(
        {
            "removed": removed_total,
            "used_rejected": rejected_used,
            "submit_attempts": submit_attempts,
        }
    )
    job_id = str(submitted.get("cancel_job_id") or "")
    record_cdk_usage(
        accepted_code,
        "accepted",
        message=str(submitted.get("message") or ""),
        provider_job_id=job_id,
    )
    state: dict[str, Any] = {
        "provider": "kakao_open_api",
        "status": "refreshing",
        "cancel_job_id": job_id,
        "redeemed_at": submitted.get("redeemed_at"),
        "message": str(submitted.get("message") or ""),
        "cdk_pool": cdk_pool_state,
        "verification_proxy": _masked_proxy(verification_proxy),
        "verification_route": "registration_proxy",
        "plus_confirmed": False,
        "plus_sources": [],
        "cancellation_confirmed": False,
    }
    final_result["payment"] = state
    repository.update_item(run_item_id, result=final_result, stage="api_payment")

    def finish_cancellation(cancellation: dict[str, Any]) -> dict[str, Any]:
        _mark_account_subscription_cancelled(account_id, cancellation)
        state["status"] = "done"
        state["cancellation_confirmed"] = True
        state["cancellation"] = cancellation
        final_result["payment"] = state
        repository.update_item(
            run_item_id,
            result=final_result,
            stage="subscription_cancel",
        )
        logger.log(
            "Kakao 自动续订已取消，准备进入 Codex 补跑",
            event_type="state",
            detail={"stage": "subscription_cancel", "run_item_id": run_item_id},
        )
        record_cdk_usage(
            accepted_code,
            "completed",
            message=str(cancellation.get("message") or ""),
            provider_job_id=job_id,
        )
        return state

    def cancel_with_registration_proxy(reason: str) -> dict[str, Any] | None:
        logger.log(
            f"Plus 已确认，改用注册代理执行本地取消订阅：{reason}",
            event_type="state",
            detail={
                "stage": "subscription_cancel",
                "run_item_id": run_item_id,
                "route": "registration_proxy",
            },
        )
        repository.update_item(
            run_item_id,
            result=final_result,
            stage="subscription_cancel",
        )
        proxy_lines = normalize_proxy_lines(
            str(verification_config.get("registration_proxy_pool") or "")
        )
        attempt_limit = max(
            1,
            min(5, int(payment.get("local_cancel_attempts") or 3)),
        )
        if proxy_lines:
            attempt_limit = min(attempt_limit, len(proxy_lines))
        last_error: Exception | None = None

        def is_transient_local_error(exc: Exception) -> bool:
            message = str(exc or "").lower()
            return any(
                marker in message
                for marker in (
                    "http 403",
                    "http 429",
                    "http 500",
                    "http 502",
                    "http 503",
                    "http 504",
                    "network",
                    "timeout",
                    "timed out",
                    "sslerror",
                    "curl=",
                    "connection",
                    "网络失败",
                    "请求过于频繁",
                )
            )

        for attempt_index in range(attempt_limit):
            attempt_config = dict(verification_config)
            if proxy_lines:
                rotated = proxy_lines[attempt_index:] + proxy_lines[:attempt_index]
                attempt_config["registration_proxy_pool"] = "\n".join(rotated)
                attempt_config["upi_inout_proxy_pool"] = "\n".join(rotated)
            try:
                cancelled = legacy_engine_bridge.run(
                    "kakao.subscription_cancel",
                    run_item_id=run_item_id,
                    input_data={
                        "account_id": account_id or 0,
                        "access_token": token,
                    },
                    config=attempt_config,
                    on_event=lambda event: _handle_bridge_event(
                        repository,
                        run_item_id,
                        logger,
                        event,
                        final_result=final_result,
                    ),
                    should_cancel=logger.is_cancel_requested,
                    timeout=max(
                        45.0,
                        float(attempt_config.get("subscription_cancel_timeout") or 25.0)
                        * 5
                        + 15.0,
                    ),
                )
                subscription = dict(cancelled.get("subscription") or {})
                cancellation_ok = bool(cancelled.get("ok")) and (
                    cancelled.get("already_cancelled") is True
                    or subscription.get("will_renew") is False
                )
                if not cancellation_ok:
                    raise RuntimeError("注册代理取消 Kakao 自动续订未确认成功")
                cancelled_at = _utcnow().isoformat().replace("+00:00", "Z")
                return finish_cancellation(
                    {
                        "status": "cancelled",
                        "will_renew": False,
                        "cancellation_outcome": str(
                            subscription.get("cancellation_outcome") or "deactivate"
                        ),
                        "active_until": subscription.get("active_until"),
                        "route": str(cancelled.get("route") or "registration_proxy"),
                        "source": "local_subscription_api",
                        "job_id": job_id,
                        "message": "已通过注册代理确认取消自动续订",
                        "cancelled_at": cancelled_at,
                    }
                )
            except Exception as exc:
                if logger.is_cancel_requested():
                    raise
                last_error = exc
                transient = is_transient_local_error(exc)
                state["local_cancel_attempts"] = int(
                    state.get("local_cancel_attempts") or 0
                ) + 1
                state["local_cancel_error"] = f"{type(exc).__name__}: {exc}"[:500]
                final_result["payment"] = state
                repository.update_item(
                    run_item_id,
                    result=final_result,
                    stage="subscription_cancel",
                )
                logger.log(
                    (
                        f"本地取消订阅第 {attempt_index + 1}/{attempt_limit} 次暂时失败，"
                        "将更换注册代理重试"
                        if transient and attempt_index + 1 < attempt_limit
                        else f"本地取消订阅未确认：{type(exc).__name__}: {exc}"
                    ),
                    level="warning",
                    event_type="state",
                    detail={
                        "stage": "subscription_cancel",
                        "run_item_id": run_item_id,
                        "attempt": attempt_index + 1,
                        "attempt_limit": attempt_limit,
                        "transient": transient,
                    },
                )
                if not transient:
                    break

        if remote_poll_disabled and last_error is not None:
            raise RuntimeError(
                f"Kakao 远端任务已失效，且本地取消订阅重试失败：{last_error}"
            ) from last_error
        logger.log(
            "本地取消订阅暂未确认，继续等待 Kakao 远端取消结果",
            level="warning",
            event_type="state",
            detail={"stage": "subscription_cancel", "run_item_id": run_item_id},
        )
        return None

    next_at_check = 0.0
    last_remote: dict[str, Any] = {}
    last_at: dict[str, Any] = {}
    last_remote_error = ""
    payment_callback_received = False
    at_verification_attempted = False
    at_verification_attempts = 0
    callback_at_recheck_completed = False
    remote_poll_disabled = False
    while True:
        if logger.is_cancel_requested():
            raise LegacyBridgeError("任务已取消")
        if remote_poll_disabled:
            remote = last_remote
        else:
            try:
                remote = get_cancel_job(
                    job_id,
                    api_base=str(payment.get("base_url") or ""),
                    timeout=float(payment.get("status_timeout") or 30.0),
                )
                last_remote = remote
                last_remote_error = ""
            except KakaoOpenApiError as exc:
                if not exc.uncertain:
                    raise
                remote = last_remote
                last_remote_error = str(exc)
                expired_remote_job = exc.status_code == 404 and any(
                    marker in last_remote_error.lower()
                    for marker in ("不存在", "已过期", "not found", "expired")
                )
                if expired_remote_job:
                    remote_poll_disabled = True
                    record_cdk_usage(
                        accepted_code,
                        "remote_job_expired_waiting_at",
                        message=last_remote_error,
                        provider_job_id=job_id,
                    )
                    logger.log(
                        "Kakao 远端任务已失效；保留本地账号任务并继续通过 AT 等待 Plus，不标记为取消",
                        level="warning",
                        event_type="state",
                        detail={"stage": "plus_recheck", "run_item_id": run_item_id},
                    )
                else:
                    logger.log(
                        f"Kakao 取消任务状态暂时不可用：{exc}",
                        level="warning",
                        event_type="state",
                        detail={"stage": "subscription_cancel", "run_item_id": run_item_id},
                    )

        remote_status = str(remote.get("status") or state.get("status") or "refreshing")
        remote_plan = str(remote.get("plan") or "unknown").strip().lower()
        callback_now = remote_plan == "plus" or remote_status in {"cancelling", "done"}
        if callback_now and not payment_callback_received:
            payment_callback_received = True
            repository.update_item(
                run_item_id,
                result=final_result,
                stage="plus_recheck",
            )
            logger.log(
                "Kakao 支付到账回调已确认，开始执行 AT Plus 复检",
                event_type="state",
                detail={
                    "stage": "plus_recheck",
                    "run_item_id": run_item_id,
                    "status": remote_status,
                    "remote_plan": remote_plan,
                },
            )
        now = time.monotonic()
        should_verify_at = (
            payment_callback_received and not callback_at_recheck_completed
        ) or (not payment_callback_received and now >= next_at_check)
        if should_verify_at:
            at_verification_attempted = True
            at_verification_attempts += 1
            try:
                last_at = _verify_upi_subscription(
                    run_item_id=run_item_id,
                    token=token,
                    config=verification_config,
                    on_event=lambda event: _handle_bridge_event(
                        repository,
                        run_item_id,
                        logger,
                        event,
                        final_result=final_result,
                    ),
                    should_cancel=logger.is_cancel_requested,
                )
            except Exception as exc:
                last_at = {
                    "plan": "unknown",
                    "source": "access_token_verification",
                    "route": "registration_proxy",
                    "error": f"{type(exc).__name__}: {exc}",
                    "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
                logger.log(
                    f"AT Plus 复验暂时失败：{type(exc).__name__}: {exc}",
                    level="warning",
                    event_type="state",
                    detail={"stage": "plus_recheck", "run_item_id": run_item_id},
                )
            if payment_callback_received:
                callback_at_recheck_completed = True
            next_at_check = now + max(1.0, float(payment.get("at_verify_interval") or 15.0))

        at_plan = str(last_at.get("plan") or "unknown").strip().lower()
        plus_sources: list[str] = []
        if remote_plan == "plus":
            plus_sources.append("kakao_open_api")
        elif remote_status in {"cancelling", "done"}:
            plus_sources.append("kakao_callback")
        if at_plan == "plus":
            plus_sources.append("access_token")
        if plus_sources and not state["plus_confirmed"]:
            state["plus_confirmed"] = True
            state["plus_sources"] = plus_sources
            _mark_account_plus(
                account_id,
                {
                    "plan": "plus",
                    "source": "+".join(plus_sources),
                    "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
                },
            )
            logger.log(
                "Kakao API / AT 双源校验已有一方确认 Plus，账号已标记 Plus",
                event_type="state",
                detail={
                    "stage": "plus_recheck",
                    "run_item_id": run_item_id,
                    "plus_sources": plus_sources,
                },
            )
            record_cdk_usage(
                accepted_code,
                "plus_confirmed",
                message=f"Plus sources: {','.join(plus_sources)}",
                provider_job_id=job_id,
            )
        elif plus_sources:
            state["plus_sources"] = sorted(set(state["plus_sources"] + plus_sources))

        state.update(
            {
                "status": str(remote.get("status") or state.get("status") or "refreshing"),
                "remote_plan": remote_plan,
                "remote_result": dict(remote.get("result") or {}),
                "remote_error": last_remote_error,
                "at_verification": last_at,
                "payment_callback_received": payment_callback_received,
                "at_verification_attempted": at_verification_attempted,
                "at_verification_attempts": at_verification_attempts,
                "callback_at_recheck_completed": callback_at_recheck_completed,
            }
        )
        current_stage = (
            "subscription_cancel"
            if state["plus_confirmed"] and remote_status in {"cancelling", "done", "error"}
            else "plus_recheck"
            if payment_callback_received
            else "api_payment"
        )
        final_result["payment"] = state
        repository.update_item(
            run_item_id,
            result=final_result,
            stage=current_stage,
        )
        logger.log(
            f"Kakao 任务状态：{state['status']}，API={remote_plan}，AT={at_plan}",
            event_type="state",
            detail={
                "stage": current_stage,
                "run_item_id": run_item_id,
                "status": state["status"],
                "remote_plan": remote_plan,
                "at_plan": at_plan,
            },
        )

        if state["status"] == "done":
            if not state["plus_confirmed"]:
                raise RuntimeError("Kakao 取消任务已结束，但 API 与 AT 均未确认 Plus")
            remote_result = dict(state.get("remote_result") or {})
            if remote_result.get("ok") is not True:
                raise RuntimeError(
                    str(remote_result.get("message") or "Kakao 取消订阅未确认成功")
                )
            cancelled_at = _utcnow().isoformat().replace("+00:00", "Z")
            cancellation = {
                "status": "cancelled",
                "will_renew": False,
                "cancellation_outcome": "deactivate",
                "route": "kakao_open_api",
                "source": "kakao_open_api",
                "job_id": job_id,
                "message": str(remote_result.get("message") or ""),
                "cancelled_at": cancelled_at,
            }
            return finish_cancellation(cancellation)

        if state["plus_confirmed"] and (
            last_remote_error
            or remote_status in {"refreshing", "timeout_released", "error", "undetermined"}
        ):
            local_result = cancel_with_registration_proxy(
                last_remote_error
                or f"远端状态为 {remote_status}，尝试本地取消订阅"
            )
            if local_result is not None:
                return local_result
        if state["status"] == "error":
            raise RuntimeError(
                str(state.get("remote_result", {}).get("message") or "Kakao 取消订阅任务异常结束")
            )
        if state["status"] in {"timeout_released", "undetermined"}:
            raise RuntimeError(
                str(
                    state.get("remote_result", {}).get("message")
                    or f"Kakao 取消订阅任务结束：{state['status']}"
                )
            )
        time.sleep(max(0.1, float(payment.get("poll_interval") or 15.0)))


def _mark_account_link_blocked(
    account_id: int | None,
    *,
    module_key: str,
    reason: str,
    error_code: str,
    status_code: int | None = None,
) -> None:
    normalized_module = str(module_key or "").strip().lower()
    if not account_id or normalized_module not in {"upi", "kakao"}:
        return
    from core.account_graph import patch_account_graph

    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            return
        blocked_at = _utcnow().isoformat().replace("+00:00", "Z")
        updates = {
            "valid": False,
            f"{normalized_module}_blocked": True,
            f"{normalized_module}_eligible": False,
            "link_workbench_retry_blocked": True,
            "link_workbench_block_reason": str(reason or error_code)[:500],
            "link_workbench_block_code": str(error_code or "account_blocked")[:200],
            "link_workbench_blocked_at": blocked_at,
        }
        if status_code is not None:
            updates.update(
                {
                    f"{normalized_module}_banned": True,
                    "ban_reason": str(reason or "HTTP 401 / unauthorized")[:500],
                    "ban_status_code": int(status_code),
                    "banned_at": blocked_at,
                }
            )
        patch_account_graph(
            session,
            model,
            lifecycle_status="invalid",
            summary_updates=updates,
        )
        session.commit()


def _mark_account_upi_banned(
    account_id: int | None,
    *,
    reason: str,
    status_code: int = 401,
) -> None:
    _mark_account_link_blocked(
        account_id,
        module_key="upi",
        reason=reason,
        error_code="account_banned_401",
        status_code=status_code,
    )


def _mark_account_link_workbench_failed(
    account_id: int | None,
    *,
    module_key: str,
    run_id: str,
    run_item_id: int,
    error_code: str,
    error_message: str,
    failed_stage: str,
    retry_blocked: bool = False,
) -> None:
    if not account_id or module_key not in {"upi", "kakao"}:
        return
    from core.account_graph import patch_account_graph

    failed_at = _utcnow().isoformat().replace("+00:00", "Z")
    with Session(engine) as session:
        model = session.get(AccountModel, int(account_id))
        if not model:
            return
        overview = session.get(AccountOverviewModel, int(account_id))
        summary = overview.get_summary() if overview is not None else {}
        failures = dict(summary.get("link_workbench_failures") or {})
        failures[module_key] = {
            "failed": True,
            "module_key": module_key,
            "run_id": str(run_id or ""),
            "run_item_id": int(run_item_id or 0),
            "stage": str(failed_stage or "completed"),
            "error_code": str(error_code or "workflow_failed")[:200],
            "error": str(error_message or "提链失败")[:1000],
            "failed_at": failed_at,
            "retry_blocked": bool(retry_blocked),
        }
        patch_account_graph(
            session,
            model,
            summary_updates={
                "link_workbench_failures": failures,
                "link_workbench_status": "failed",
                "link_workbench_failed_module": module_key,
                "link_workbench_failed_at": failed_at,
            },
        )
        session.commit()


def _schedule_codex_oauth_followup(
    config: dict[str, Any],
    account_id: int | None,
    logger,
    *,
    registration: dict[str, Any] | None = None,
    queue_key: str = "",
    source_run_id: str = "",
) -> dict[str, Any]:
    """Queue the source-equivalent fresh-browser Codex OAuth supplemental run."""

    def enabled_value(value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    followup = (
        config.get("codex_followup")
        if isinstance(config.get("codex_followup"), dict)
        else config.get("codex_oauth_followup")
        if isinstance(config.get("codex_oauth_followup"), dict)
        else config.get("sms_followup")
        if isinstance(config.get("sms_followup"), dict)
        else {}
    )
    enabled = any(
        enabled_value(value)
        for value in (
            followup.get("enabled"),
            config.get("enable_codex_auto"),
            config.get("ENABLE_CODEX_AUTO"),
        )
    )
    if not enabled or not account_id:
        return {
            "queued": False,
            "task_id": "",
            "reason": "disabled" if not enabled else "account_missing",
        }
    codex = dict((registration or {}).get("codex") or {})
    if codex.get("ok") or str(codex.get("status") or "").lower() in {"succeeded", "success"}:
        return {"queued": False, "task_id": "", "reason": "source_completed"}
    # Source registration runs Codex OAuth in a new browser session after the
    # account is created. Keep it persistent and out of the workbench slot so
    # slow OAuth/SMS work cannot stall link extraction for the next account.
    try:
        with Session(engine) as session:
            active_tasks = session.exec(
                select(TaskModel)
                .where(TaskModel.type == "codex_oauth")
                .where(TaskModel.status.in_(["pending", "claimed", "running", "cancel_requested"]))
                .order_by(TaskModel.created_at.desc())
            ).all()
        existing = next(
            (
                task
                for task in active_tasks
                if int(account_id) in {
                    int(value)
                    for value in (
                        task.get_payload().get("ids")
                        or [task.get_payload().get("account_id")]
                    )
                    if int(value or 0) > 0
                }
            ),
            None,
        )
        if existing is not None:
            logger.log(
                "Codex OAuth 补跑已在队列中",
                event_type="followup",
                detail={
                    "account_id": account_id,
                    "followup_task_id": existing.id,
                    "type": "codex_oauth",
                    "reused": True,
                },
            )
            return {
                "queued": True,
                "task_id": str(existing.id or ""),
                "reused": True,
            }
        from application.tasks import create_codex_oauth_task
        from services.task_runtime import task_runtime

        task = create_codex_oauth_task(
            {
                "platform": "chatgpt",
                "ids": [int(account_id)],
                "browser_mode": str(followup.get("browser_mode") or "legacy_cloak"),
                "cloak_headed": enabled_value(followup.get("cloak_headed")),
                "bit_profile_id": str(followup.get("bit_profile_id") or ""),
                "local_proxy": str(config.get("local_proxy") or "").strip(),
                "concurrency": max(
                    1,
                    min(
                        int(followup.get("concurrency") or 1),
                        MAX_CODEX_OAUTH_CONCURRENCY,
                    ),
                ),
                "queue_concurrency": max(
                    1,
                    min(
                        int(followup.get("concurrency") or 1),
                        MAX_CODEX_OAUTH_CONCURRENCY,
                    ),
                ),
                "max_attempts": max(
                    1,
                    min(int(followup.get("max_attempts") or 3), 5),
                ),
                **(
                    {
                        "queue_key": str(queue_key),
                        "source_run_id": str(source_run_id),
                    }
                    if queue_key and source_run_id
                    else {}
                ),
            }
        )
        task_runtime.wake_up()
    except Exception as exc:
        logger.log(
            f"Codex OAuth 补跑排队失败：{type(exc).__name__}: {exc}",
            level="warning",
            event_type="followup",
            detail={"account_id": account_id, "type": "codex_oauth", "queued": False},
        )
        return {"queued": False, "task_id": "", "reason": "queue_failed"}
    logger.log(
        "Codex OAuth 补跑已进入独立队列",
        event_type="followup",
        detail={"account_id": account_id, "followup_task_id": task.get("task_id"), "type": "codex_oauth"},
    )
    return {
        "queued": True,
        "task_id": str(task.get("task_id") or task.get("id") or ""),
        "reused": bool(task.get("reused")),
    }


def execute_workbench_pipeline(payload: dict[str, Any], logger) -> None:
    repository = WorkbenchesRepository()
    run_id = str(payload.get("run_id") or "").strip()
    module_key = str(payload.get("module_key") or "").strip().lower()
    entry_mode = str(payload.get("entry_mode") or "").strip().lower()
    config = dict(payload.get("config_snapshot") or payload.get("profile") or {})
    config["local_proxy"] = _resolve_local_proxy(config)
    raw_items = [dict(item) for item in payload.get("items") or [] if isinstance(item, dict)]
    if not run_id or module_key not in {
        "register", "pix", "upi", "kakao", "gopay", "ideal", "gcash", "paypal"
    }:
        logger.finish("failed", error="工作台任务参数不完整")
        return
    if not raw_items:
        repository.update_run(run_id, status="failed", stage="completed", finished_at=_utcnow())
        logger.finish("failed", error="没有可运行的账号或凭证")
        return

    concurrency_limit = (
        MAX_WORKBENCH_CONCURRENCY if module_key == "paypal" else 10
    )
    requested_concurrency = max(
        1,
        min(int(payload.get("concurrency") or 1), concurrency_limit),
    )
    concurrency = _effective_pipeline_concurrency(module_key, config, requested_concurrency)
    if concurrency != requested_concurrency:
        repository.update_run(run_id, concurrency=concurrency)
        logger.log(
            "Cloak 免费版限制为单浏览器会话，已自动改为串行注册",
            level="warning",
            event_type="state",
            detail={
                "run_id": run_id,
                "requested_concurrency": requested_concurrency,
                "effective_concurrency": concurrency,
                "registration_driver": "cloak",
            },
        )

    try:
        configured_inventory_target = int(config.get("account_inventory_target") or concurrency)
    except (TypeError, ValueError):
        configured_inventory_target = concurrency
    registration_initial_start_count = concurrency
    if module_key in {"upi", "kakao"}:
        registration_initial_start_count = max(concurrency, configured_inventory_target)
        registration_initial_start_count = min(registration_initial_start_count, 10)
        if (
            _registration_operation(config) == "register.cloak"
            and not _cloak_license_configured(config)
        ):
            registration_initial_start_count = 1
    registration_start_interval = float(
        config.get("registration_start_interval", 5.0) or 0.0
    )
    registration_start_jitter = float(
        config.get("registration_start_jitter", 5.0) or 0.0
    )
    if registration_initial_start_count <= 1:
        registration_start_interval = 0.0
        registration_start_jitter = 0.0
    registration_start_gate = _RegistrationStartGate(
        registration_start_interval,
        registration_start_jitter,
        registration_initial_start_count,
    )

    initial_run = repository.mark_run_started(
        run_id,
        preserve_cancel_requested=module_key == "kakao",
    ) or {}
    graceful_stop_requested = bool(
        module_key == "kakao"
        and str(initial_run.get("status") or "").strip().lower() == "cancel_requested"
    )
    graceful_stop_logged = graceful_stop_requested

    def stop_scheduling_requested() -> bool:
        nonlocal graceful_stop_requested, graceful_stop_logged
        if logger.is_cancel_requested():
            return True
        if module_key != "kakao":
            return False
        if not graceful_stop_requested:
            current_run = repository.get_run(run_id) or {}
            graceful_stop_requested = (
                str(current_run.get("status") or "").strip().lower()
                == "cancel_requested"
            )
        if graceful_stop_requested and not graceful_stop_logged:
            graceful_stop_logged = True
            logger.log(
                "已停止投放未开始的韩国提链账号；正在提链或支付的账号继续运行",
                level="warning",
                event_type="state",
                detail={
                    "run_id": run_id,
                    "stage": "draining_running_items",
                    "stop_mode": "drain_running_items",
                },
            )
        return graceful_stop_requested

    logger.log(
        f"工作台开始：{module_key} / {entry_mode}，并发 {concurrency}",
        event_type="state",
        detail={"run_id": run_id, "module_key": module_key, "entry_mode": entry_mode, "concurrency": concurrency},
    )

    proxy_assignments: list[dict[str, Any]] = [dict(config) for _ in raw_items]
    proxy_usage: dict[str, Any] = {}
    if module_key == "upi":
        from workbenches.proxy_allocator import reserve_upi_proxy_assignments

        canonical = canonical_upi_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_upi_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update({key: value for key, value in config.items() if key not in assignment})
            assignment["local_proxy"] = config.get("local_proxy") or ""
        payment = dict(config.get("api_payment") or {})
        if payment.get("enabled"):
            pool = repository.list_foarge_credentials(
                profile_id,
                include_secret=True,
                usable_only=True,
            )
            credentials = [dict(item) for item in pool.get("items") or []]
            if not credentials and str(payment.get("credential") or "").strip():
                credentials = [{
                    "id": "legacy_single",
                    "credential": str(payment.get("credential") or "").strip(),
                    "auth_mode": str(payment.get("auth_mode") or "api_key"),
                    "status": "ready",
                    "retry_after_epoch": 0.0,
                }]
            if not credentials:
                logger.finish("failed", error="Foarge CDK pool has no usable credential")
                return
            for index, assignment in enumerate(proxy_assignments):
                offset = index % len(credentials)
                rotated = credentials[offset:] + credentials[:offset]
                item_payment = dict(assignment.get("api_payment") or payment)
                item_payment.pop("credential", None)
                item_payment["credentials"] = rotated
                assignment["api_payment"] = item_payment
        logger.log("UPI 两池游标已原子领取", detail={"run_id": run_id, "proxy_usage": proxy_usage})
    elif module_key == "kakao":
        from workbenches.kakao_proxy_allocator import reserve_kakao_proxy_assignments

        canonical = canonical_kakao_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_kakao_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update({key: value for key, value in config.items() if key not in assignment})
            assignment["local_proxy"] = config.get("local_proxy") or ""
        logger.log(
            "韩国提链 KR/VN 两池游标已原子领取",
            detail={"run_id": run_id, "proxy_usage": proxy_usage},
        )

    elif module_key == "gopay":
        from workbenches.gopay_proxy_allocator import reserve_gopay_proxy_assignments

        canonical = canonical_gopay_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_gopay_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update(
                {key: value for key, value in config.items() if key not in assignment}
            )
            assignment["local_proxy"] = config.get("local_proxy") or ""
        logger.log(
            "GoPay ID/TH 两池游标已原子领取",
            detail={"run_id": run_id, "proxy_usage": proxy_usage},
        )

    elif module_key == "ideal":
        from workbenches.ideal_proxy_allocator import reserve_ideal_proxy_assignments

        canonical = canonical_ideal_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_ideal_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update(
                {key: value for key, value in config.items() if key not in assignment}
            )
            assignment["local_proxy"] = config.get("local_proxy") or ""
        logger.log(
            "iDEAL NL/VN proxy cursors reserved",
            detail={"run_id": run_id, "proxy_usage": proxy_usage},
        )

    elif module_key == "gcash":
        from workbenches.gcash_proxy_allocator import reserve_gcash_proxy_assignments

        if not str(config.get("registration_proxy_pool") or "").strip():
            register_profile = repository.get_profile("register") or {}
            register_config = dict(register_profile.get("config") or {})
            config["registration_proxy_pool"] = str(
                register_config.get("registration_proxy_pool") or ""
            ).strip()
        canonical = canonical_gcash_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_gcash_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update(
                {key: value for key, value in config.items() if key not in assignment}
            )
            assignment["local_proxy"] = config.get("local_proxy") or ""
        logger.log(
            "GCash registration/checkout/promotion proxy cursors reserved",
            detail={"run_id": run_id, "proxy_usage": proxy_usage},
        )

    elif module_key == "paypal":
        from workbenches.paypal_proxy_allocator import reserve_paypal_proxy_assignments

        canonical = canonical_paypal_config(config)
        profile_id = int(payload.get("profile_id") or 1)
        proxy_assignments, proxy_usage = reserve_paypal_proxy_assignments(
            profile_id,
            canonical,
            len(raw_items),
        )
        for assignment in proxy_assignments:
            assignment.update(
                {key: value for key, value in canonical.items() if key not in assignment}
            )
            assignment["local_proxy"] = config.get("local_proxy") or ""
        logger.log(
            "PayPal Checkout proxy cursor reserved",
            detail={"run_id": run_id, "proxy_usage": proxy_usage},
        )

    def claim_kakao_cdk(provider: str = KAKAO_CUSTOMER_API) -> str | None:
        return repository.claim_kakao_cdk(
            int(payload.get("profile_id") or 0),
            provider=kakao_payment_provider(provider),
        )

    def release_kakao_cdk(code: str) -> None:
        repository.release_kakao_cdk(int(payload.get("profile_id") or 0), code)

    def needs_registration(item: dict[str, Any]) -> bool:
        credential = _credential_from_payload(item)
        explicit = credential.get("needs_registration")
        if explicit is not None:
            return _bool_from_payload(explicit)
        return entry_mode == "auto_register" and not _token_from_payload(item)

    def perform_registration(
        index: int,
        item: dict[str, Any],
    ) -> tuple[dict[str, Any], str, str, int]:
        item_id = int(item.get("run_item_id") or item.get("id") or 0)
        sequence = int(item.get("sequence") or index + 1)
        email = str(item.get("email") or "").strip()
        registration_operation = _registration_operation(config)
        registration_driver = {
            "register.roxy": "roxy",
            "register.cloak": "cloak",
        }.get(registration_operation, "headless")
        repository.update_item(item_id, stage="registering")
        registration_labels = {
            "headless": "省流无头",
            "roxy": "Roxy 指纹",
            "cloak": "Cloak 随机指纹",
        }
        logger.log(
            f"开始{registration_labels[registration_driver]}注册",
            detail={
                "stage": "registering",
                "run_item_id": item_id,
                "registration_driver": registration_driver,
            },
        )
        registration_proxies = normalize_proxy_lines(
            str(config.get("registration_proxy_pool") or "")
        )
        registration_proxy = str(item.get("proxy") or "").strip()
        # Do not preselect a pool entry with ``index % len(pool)`` here.  The
        # legacy registration worker owns one process-safe persistent cursor,
        # and both the initial attempt and every retry must claim from that
        # same cursor.  Otherwise six initial explicit assignments (1..6)
        # leave the retry cursor at zero and the first retry incorrectly reuses
        # entry 1 instead of advancing to entry 7.
        if (
            module_key in {"upi", "kakao"}
            and not registration_proxy
            and not registration_proxies
        ):
            raise RuntimeError("自动注册需要注册代理池，禁止使用本地 IP 直连")
        waited_for_start = registration_start_gate.wait(logger.is_cancel_requested)
        if waited_for_start >= 0.05:
            logger.log(
                f"注册启动已错峰等待 {waited_for_start:.1f} 秒",
                detail={
                    "stage": "registration_start_gate",
                    "run_item_id": item_id,
                    "waited_seconds": round(waited_for_start, 3),
                    "minimum_interval_seconds": registration_start_interval,
                    "jitter_seconds": registration_start_jitter,
                    "initial_start_count": registration_initial_start_count,
                },
            )
        registration_config = dict(config)
        registration_config["_registration_proxy_scope"] = run_id
        registration_config["_registration_proxy_owner"] = str(item_id)
        registration_result = legacy_engine_bridge.run(
            registration_operation,
            run_item_id=item_id,
            input_data={
                "sequence": sequence,
                "email": email,
                "name": str(item.get("name") or ""),
                "birthday": str(item.get("birthday") or ""),
                "proxy": registration_proxy,
                "mailbox_source": str(
                    _credential_from_payload(item).get("mailbox_source") or ""
                ),
                "mailbox_id": int(
                    _credential_from_payload(item).get("mailbox_id") or 0
                ),
            },
            config=registration_config,
            on_event=lambda event: _handle_bridge_event(repository, item_id, logger, event),
            should_cancel=logger.is_cancel_requested,
            timeout=_bridge_timeout(config),
        )
        registration = dict(registration_result.get("registration") or {})
        token = str(registration.get("access_token") or "").strip()
        session_credential = _session_credential_from_payload(registration)
        email = str(registration.get("email") or email).strip()
        if not token:
            raise RuntimeError("注册完成但未取得 access token")
        account_id = _persist_chatgpt_credential(
            token=token,
            email=email,
            name=str(item.get("name") or ""),
            registration=registration,
        )
        if _bool_from_payload(config.get("post_registration_trial_check")):
            repository.update_item(item_id, stage="subscription_check")
            try:
                registration_check = _verify_registered_account_subscription(
                    account_id=account_id,
                    token=token,
                    config=config,
                    run_item_id=item_id,
                    logger=logger,
                    registration=registration,
                )
                registration["subscription_check"] = registration_check
                logger.log(
                    "注册后套餐与试用资格检查完成",
                    detail={
                        "stage": "subscription_check",
                        "run_item_id": item_id,
                        "plan": registration_check.get("plan"),
                        "trial_eligible": registration_check.get("trial_eligible"),
                    },
                )
            except Exception as check_exc:
                registration["subscription_check"] = {
                    "status": "failed",
                    "error": f"{type(check_exc).__name__}: {str(check_exc)[:300]}",
                    "checked_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
                logger.log(
                    f"注册后套餐与试用资格检查失败：{type(check_exc).__name__}: {check_exc}",
                    level="warning",
                    detail={"stage": "subscription_check", "run_item_id": item_id},
                )
        if _bool_from_payload(config.get("post_registration_oai_chain_audit")):
            try:
                from application.oai_chain_audits import schedule_registered_account_audit

                audit = schedule_registered_account_audit(account_id)
                audit_task = dict(dict(audit or {}).get("task") or {})
                logger.log(
                    "已提交注册后 OAI 链接检测",
                    detail={
                        "stage": "oai_chain_audit",
                        "run_item_id": item_id,
                        "account_id": account_id,
                        "task_id": str(audit_task.get("task_id") or ""),
                    },
                )
            except Exception as audit_exc:
                logger.log(
                    f"注册成功，但 OAI 链接检测提交失败：{type(audit_exc).__name__}: {audit_exc}",
                    level="warning",
                    detail={"stage": "oai_chain_audit", "run_item_id": item_id},
                )
        credential = {
            key: value
            for key, value in _credential_from_payload(item).items()
            if key
            not in {
                "id",
                "run_item_id",
                "sequence",
                "account_id",
                "_registration",
            }
        }
        credential.update(
            {
                "access_token": token,
                "session": session_credential,
                "email": email,
                "inventory_source": credential.get("inventory_source") or "registration",
                "needs_registration": False,
            }
        )
        repository.update_item(
            item_id,
            account_id=account_id,
            email=email,
            credential=credential,
            stage="credential_ready",
        )
        try:
            _sync_registration_mailbox_status(item, email)
        except Exception as mailbox_exc:
            logger.log(
                f"Mailbox status reconciliation failed: {type(mailbox_exc).__name__}: {mailbox_exc}",
                level="warning",
                detail={"stage": "credential_ready", "run_item_id": item_id},
            )
        return registration, token, email, account_id

    def prepare_registered_item(index: int, item: dict[str, Any]) -> dict[str, Any]:
        item_id = int(item.get("run_item_id") or item.get("id") or 0)
        sequence = int(item.get("sequence") or index + 1)
        label = str(item.get("email") or f"账号 #{sequence}")
        logger.set_subtask(f"workbench_item_{item_id}", label)
        repository.update_item(
            item_id,
            status="running",
            stage="registering",
            started_at=_utcnow(),
        )
        try:
            if logger.is_cancel_requested():
                raise LegacyBridgeError("任务已取消")
            registration, token, email, account_id = perform_registration(index, item)
            ready = dict(item)
            ready.update(
                {
                    "account_id": account_id,
                    "email": email,
                    "access_token": token,
                    "session": _session_credential_from_payload(registration),
                    "needs_registration": False,
                    "_registration": registration,
                }
            )
            logger.log(
                f"注册凭证已入库，进入 {module_key.upper()} 就绪队列",
                event_type="state",
                detail={
                    "stage": "credential_ready",
                    "run_item_id": item_id,
                    "account_id": account_id,
                },
            )
            return {"status": "ready", "index": index, "item": ready}
        except Exception as exc:
            cancelled = logger.is_cancel_requested() or "取消" in str(exc)
            status = "cancelled" if cancelled else "failed"
            error_text = str(exc)[:1000]
            try:
                _sync_registration_mailbox_status(
                    item,
                    str(item.get("email") or ""),
                    error=error_text,
                )
            except Exception as mailbox_exc:
                logger.log(
                    f"Mailbox status reconciliation failed: {type(mailbox_exc).__name__}: {mailbox_exc}",
                    level="warning",
                    detail={"stage": "registering", "run_item_id": item_id},
                )
            repository.update_item(
                item_id,
                status=status,
                stage="completed",
                finished_at=_utcnow(),
                error_code=str(getattr(exc, "error_code", type(exc).__name__)),
                error_message=error_text,
            )
            _write_result_artifact(
                item_id,
                {
                    "version": 1,
                    "run_id": run_id,
                    "run_item_id": item_id,
                    "status": status,
                    "error": error_text,
                    "result": {
                        "module_key": module_key,
                        "entry_mode": entry_mode,
                        "sequence": sequence,
                        "inventory_source": "registration",
                    },
                },
            )
            if not cancelled:
                logger.record_error(error_text)
            logger.log(
                f"注册准备{('已取消' if cancelled else '失败')}: {error_text}",
                level="warning" if cancelled else "error",
                detail={"stage": "completed", "run_item_id": item_id},
            )
            return {"status": status, "index": index, "item": item, "error": error_text}
        finally:
            logger.clear_subtask()

    def run_one(index: int, item: dict[str, Any]) -> dict[str, Any]:
        item_id = int(item.get("run_item_id") or item.get("id") or 0)
        if item_id <= 0:
            return {"status": "failed", "error": "run_item_id missing"}
        sequence = int(item.get("sequence") or index + 1)
        label = str(item.get("email") or f"账号 #{sequence}")
        logger.set_subtask(f"workbench_item_{item_id}", label)
        initial_stage = (
            "preparing"
            if module_key == "upi"
            else "gopay_account_setup"
            if module_key == "gopay"
            else "preflight"
        )
        repository.update_item(item_id, status="running", stage=initial_stage, started_at=_utcnow())
        account_id = int(item.get("account_id") or 0) or None
        email = str(item.get("email") or "").strip()
        token = _token_from_payload(item)
        session_credential = _session_credential_from_payload(item)
        final_result: dict[str, Any] = {
            "module_key": module_key,
            "entry_mode": entry_mode,
            "sequence": sequence,
        }
        registration = item.get("_registration")
        if isinstance(registration, dict):
            final_result.update(
                {
                    "registration": registration,
                    "account_id": account_id,
                    "email": email,
                }
            )
        upi_recorder: UpiStateRecorder | None = None
        upi_evidence: UpiBridgeEvidence | None = None
        gcash_browser_material: dict[str, Any] | None = None
        gcash_browser_profile_id = ""
        item_config = dict(
            proxy_assignments[index]
            if module_key in {"upi", "kakao", "gopay", "ideal", "gcash", "paypal"}
            else config
        )
        if module_key == "upi":
            upi_evidence = UpiBridgeEvidence()

            def persist_upi_state(state: dict[str, Any], stage: str) -> None:
                final_result["upi_state"] = state
                for key in (
                    "payment_task_id",
                    "remote_status",
                    "link_expires_at",
                    "link_remaining_seconds",
                    "preflight_plan",
                    "postflight_plan",
                ):
                    final_result[key] = state.get(key)
                repository.update_item(item_id, result=final_result, stage=stage)

            def emit_upi_state(stage: str, message: str, detail: dict[str, Any]) -> None:
                logger.log(
                    message or stage,
                    event_type="state",
                    detail={
                        "stage": stage,
                        "run_item_id": item_id,
                        "upi_state": detail,
                    },
                )

            upi_recorder = UpiStateRecorder(persist=persist_upi_state, emit=emit_upi_state)
        try:
            if logger.is_cancel_requested():
                raise LegacyBridgeError("任务已取消")

            if needs_registration(item):
                final_result["last_stage"] = "registering"
                if module_key in {"upi", "kakao"}:
                    raise RuntimeError(f"{module_key.upper()} 注册凭证尚未准备完成")
                registration, token, email, account_id = perform_registration(index, item)
                final_result["registration"] = registration
                final_result["account_id"] = account_id
                final_result["email"] = email
            elif not token:
                raise RuntimeError("账号缺少 access token")

            if module_key == "gcash":
                final_result["last_stage"] = "gcash_subscription_check"
                final_result["gcash_subscription_check"] = {
                    "status": "checking",
                    "plan": "unknown",
                }
                repository.update_item(
                    item_id,
                    result=final_result,
                    stage="gcash_subscription_check",
                )
                logger.log(
                    f"GCash 提链前正在验证 AT 和 Free 订阅: {email}",
                    detail={
                        "stage": "gcash_subscription_check",
                        "run_item_id": item_id,
                        "account_id": account_id,
                        "email": email,
                    },
                )
                subscription_attempts: list[dict[str, Any]] = []
                subscription_check: dict[str, Any] = {}
                check_configs = _gcash_subscription_check_configs(
                    item_config,
                    retry_403=entry_mode == "existing_accounts",
                )
                for attempt_index, check_config in enumerate(check_configs, start=1):
                    attempt_bridge_error: dict[str, Any] = {}

                    def handle_subscription_event(event: dict[str, Any]) -> None:
                        if str(event.get("type") or "") == "error":
                            attempt_bridge_error.update(
                                {
                                    "error_code": str(event.get("error_code") or ""),
                                    "status_code": event.get("status_code"),
                                    "message": str(event.get("message") or "")[:1000],
                                }
                            )
                        _handle_bridge_event(
                            repository,
                            item_id,
                            logger,
                            event,
                            final_result=final_result,
                        )

                    try:
                        subscription_check = _verify_upi_subscription(
                            run_item_id=item_id,
                            token=token,
                            config=check_config,
                            on_event=handle_subscription_event,
                            should_cancel=logger.is_cancel_requested,
                        )
                    except Exception as exc:
                        error_code = _gcash_subscription_error_code(
                            exc,
                            attempt_bridge_error,
                        )
                        subscription_attempts.append(
                            {
                                "attempt": attempt_index,
                                "status": "failed",
                                "error_code": error_code,
                                "proxy": _masked_proxy(
                                    str(check_config.get("upi_inout_proxy_pool") or "")
                                ),
                            }
                        )
                        final_result["gcash_subscription_check"] = {
                            "status": "failed",
                            "plan": "unknown",
                            "attempt_count": attempt_index,
                            "max_attempts": len(check_configs),
                            "attempts": subscription_attempts,
                        }
                        repository.update_item(
                            item_id,
                            result=final_result,
                            stage="gcash_subscription_check",
                        )
                        should_retry = (
                            entry_mode == "existing_accounts"
                            and error_code == "http_403"
                            and attempt_index < len(check_configs)
                        )
                        if not should_retry:
                            raise
                        final_result.pop("bridge_error", None)
                        logger.log(
                            (
                                f"GCash 订阅验证第 {attempt_index}/{len(check_configs)} 条代理返回 403，"
                                "正在切换下一条代理"
                            ),
                            level="warning",
                            detail={
                                "stage": "gcash_subscription_check",
                                "run_item_id": item_id,
                                "account_id": account_id,
                                "attempt": attempt_index,
                                "max_attempts": len(check_configs),
                                "error_code": "http_403",
                            },
                        )
                        continue
                    subscription_attempts.append(
                        {
                            "attempt": attempt_index,
                            "status": "succeeded",
                            "proxy": _masked_proxy(
                                str(check_config.get("upi_inout_proxy_pool") or "")
                            ),
                        }
                    )
                    final_result.pop("bridge_error", None)
                    break
                final_result["gcash_subscription_check"] = {
                    "status": "succeeded",
                    **subscription_check,
                    "attempt_count": len(subscription_attempts),
                    "max_attempts": len(check_configs),
                    "attempts": subscription_attempts,
                }
                final_result["preflight_plan"] = str(
                    subscription_check.get("plan") or "unknown"
                )
                _mark_account_subscription(account_id, subscription_check)
                repository.update_item(
                    item_id,
                    result=final_result,
                    stage="gcash_subscription_check",
                )
                require_free_subscription(subscription_check)
                logger.log(
                    f"GCash AT 有效且订阅为 Free: {email}，开始资格检测",
                    detail={
                        "stage": "gcash_subscription_check",
                        "run_item_id": item_id,
                        "account_id": account_id,
                        "email": email,
                        "plan": "free",
                        "subscription_source": subscription_check.get("source"),
                    },
                )

                final_result["last_stage"] = "gcash_eligibility"
                repository.update_item(item_id, stage="gcash_eligibility")
                logger.log(
                    f"GCash 资格检测中: {email}",
                    detail={
                        "stage": "gcash_eligibility",
                        "run_item_id": item_id,
                        "account_id": account_id,
                        "email": email,
                    },
                )

                def emit_gcash_eligibility_progress(event: dict[str, Any]) -> None:
                    detail = dict(event or {})
                    stage = str(detail.get("stage") or "gcash_eligibility")
                    final_result["gcash_progress"] = detail
                    repository.update_item(item_id, result=final_result, stage=stage)
                    logger.log(
                        str(detail.get("message") or stage),
                        detail={
                            **detail,
                            "stage": stage,
                            "run_item_id": item_id,
                            "account_id": account_id,
                            "email": email,
                        },
                    )

                eligibility = check_gcash_eligibility(
                    token,
                    account_id=account_id or 0,
                    email=email,
                    config=item_config,
                    progress_callback=emit_gcash_eligibility_progress,
                )
                final_result["gcash_eligibility"] = public_gcash_eligibility(
                    eligibility
                )
                repository.update_item(
                    item_id,
                    result=final_result,
                    stage="gcash_eligibility",
                )
                if eligibility.get("status") == "ineligible":
                    reason = str(
                        eligibility.get("reason") or "gcash_ineligible"
                    ).strip()
                    raise GcashIneligibleError(
                        f"{email}: GCash 无资格，已跳过提链"
                        + (f" ({reason})" if reason else "")
                    )
                if eligibility.get("status") == "eligible":
                    logger.log(
                        f"GCash 资格通过: {email}，开始提链",
                        detail={
                            "stage": "gcash_eligibility",
                            "run_item_id": item_id,
                            "account_id": account_id,
                            "email": email,
                            "eligibility_status": "eligible",
                        },
                    )
                else:
                    logger.log(
                        f"GCash 资格暂未确认: {email}，不作无资格剔除",
                        level="warning",
                        detail={
                            "stage": "gcash_eligibility",
                            "run_item_id": item_id,
                            "account_id": account_id,
                            "email": email,
                            "eligibility_status": "unknown",
                        },
                    )

                if entry_mode != "manual_token":
                    # Account-pool runs retain the authenticated browser so the
                    # payment and refreshed Plus session can be persisted.
                    gcash_browser_material = _gcash_browser_account_material(
                        account_id,
                        email,
                        item_config,
                    )
                    browser_config = dict(gcash_browser_material["config"])
                    final_result["last_stage"] = "gcash_browser_login"
                    repository.update_item(
                        item_id,
                        result=final_result,
                        stage="gcash_browser_login",
                    )
                    logger.log(
                        "GCash 资格已确认，正在先登录当前账号并准备提链",
                        detail={
                            "stage": "gcash_browser_login",
                            "run_item_id": item_id,
                            "account_id": account_id,
                            "proxy": _masked_proxy(gcash_browser_material["registration_proxy"]),
                        },
                    )

                    def handle_gcash_login_event(event: dict[str, Any]) -> None:
                        stage = str(event.get("stage") or "gcash_browser_login")
                        detail = (
                            dict(event.get("detail") or {})
                            if isinstance(event.get("detail"), dict)
                            else {}
                        )
                        final_result["last_stage"] = stage
                        final_result["gcash_progress"] = {
                            "stage": stage,
                            "message": str(event.get("message") or "")[:500],
                            **{
                                key: detail[key]
                                for key in ("browser_visible", "login_confirmed")
                                if key in detail
                            },
                        }
                        _handle_bridge_event(
                            repository,
                            item_id,
                            logger,
                            event,
                            final_result=final_result,
                        )

                    login_response = legacy_engine_bridge.run(
                        "gcash.browser_login",
                        run_item_id=item_id,
                        input_data={
                            "account_id": account_id,
                            "email": gcash_browser_material["email"],
                            "access_token": gcash_browser_material["old_access_token"],
                            "session": gcash_browser_material.get("session") or "",
                            "session_token": (
                                gcash_browser_material.get("session_token") or ""
                            ),
                            "cookies": gcash_browser_material.get("cookies") or "",
                            "storage_state": (
                                gcash_browser_material.get("storage_state") or {}
                            ),
                            "expected_account_id": (
                                gcash_browser_material.get("expected_account_id") or ""
                            ),
                            "headless": _bool_from_payload(
                                browser_config.get("gcash_browser_headless"),
                                default=True,
                            ),
                            "registration_proxy": gcash_browser_material["registration_proxy"],
                            "mailbox": gcash_browser_material["mailbox"],
                        },
                        config=browser_config,
                        on_event=handle_gcash_login_event,
                        should_cancel=logger.is_cancel_requested,
                        timeout=max(
                            _bridge_timeout(browser_config),
                            float(browser_config.get("gcash_session_refresh_timeout") or 180)
                            + 900,
                        ),
                    )
                    login_payload = dict(
                        login_response.get("gcash_browser_login") or {}
                    )
                    gcash_browser_profile_id = str(
                        login_payload.get("roxy_profile_id") or ""
                    ).strip()
                    login_session = dict(login_payload.get("session_material") or {})
                    logged_in_token = str(login_session.get("access_token") or "").strip()
                    if not logged_in_token:
                        raise RuntimeError("GCash 登录完成但没有取得新的 Access Token")
                    previous_token = str(
                        gcash_browser_material.get("old_access_token") or ""
                    ).strip()
                    token = logged_in_token
                    session_credential = str(
                        login_session.get("cookies")
                        or login_session.get("session")
                        or ""
                    ).strip()
                    gcash_browser_material["old_access_token"] = token
                    for session_key in (
                        "session",
                        "session_token",
                        "cookies",
                        "storage_state",
                    ):
                        if session_key in login_session:
                            gcash_browser_material[session_key] = login_session[session_key]
                    gcash_browser_material["registration_proxy"] = str(
                        login_payload.get("registration_proxy")
                        or gcash_browser_material["registration_proxy"]
                    ).strip()
                    gcash_browser_material["profile_id"] = gcash_browser_profile_id
                    gcash_browser_material["browser_connection"] = dict(
                        login_payload.get("browser_connection") or {}
                    )
                    final_result["gcash_login"] = {
                        "confirmed": True,
                        "token_changed": bool(
                            logged_in_token
                            and logged_in_token
                            != previous_token
                        ),
                    }
                    repository.update_item(
                        item_id,
                        result=final_result,
                        stage="gcash_login_ready",
                    )

            if module_key == "upi":
                item_config = _upi_item_config(item_config)
                final_result["proxy_allocation"] = {
                    "channel_start": proxy_usage.get("channel", {}).get("start", 0)
                    + index * proxy_usage.get("channel", {}).get("nodes_per_account", 0),
                    "promotion_start": proxy_usage.get("promotion", {}).get("start", 0)
                    + index * proxy_usage.get("promotion", {}).get("nodes_per_account", 0),
                    "provider_reuses_channel": True,
                }
                assert upi_recorder is not None

            if module_key == "register":
                final_result["last_stage"] = "save_account"
                if not account_id:
                    account_id = _persist_chatgpt_credential(
                        token=token,
                        email=email,
                        name=str(item.get("name") or ""),
                    )
                    repository.update_item(item_id, account_id=account_id, email=email)
                final_result.update({"account_id": account_id, "email": email, "imported": True})
            else:
                if logger.is_cancel_requested():
                    raise LegacyBridgeError("任务已取消")
                final_result["last_stage"] = "extracting"
                if module_key == "upi":
                    assert upi_recorder is not None
                    upi_recorder.transition(
                        "extracting",
                        "正在生成 UPI 链接",
                    )
                else:
                    repository.update_item(item_id, stage="extracting")
                paypal_oai_chain_status = (
                    _paypal_oai_chain_status_for_account(account_id, token)
                    if module_key == "paypal"
                    else "unverified"
                )
                if module_key == "paypal":
                    configured_paypal_mode = str(
                        item_config.get("paypal_extraction_mode") or "auto"
                    ).strip().lower()
                    if configured_paypal_mode == "global_rotation":
                        configured_paypal_mode = "cs"
                    selected_paypal_mode = (
                        configured_paypal_mode
                        if configured_paypal_mode in {"oaics", "cs"}
                        else "cs"
                        if paypal_oai_chain_status in {"cs", "stripe"}
                        else "oaics"
                        if paypal_oai_chain_status == "oaics"
                        else "unverified"
                    )
                    final_result["paypal_extraction_mode"] = selected_paypal_mode
                    repository.update_item(
                        item_id,
                        result=final_result,
                        stage="extracting",
                    )
                operation = {
                    "upi": "upi.extract",
                    "pix": "pix.extract",
                    "kakao": "kakao.extract",
                    "ideal": "ideal.extract",
                    "gcash": "gcash.extract",
                    "paypal": "paypal.extract",
                }.get(module_key, "")
                extraction_result: dict[str, Any] = {}
                bridge_error: Exception | None = None

                def handle_extraction_event(event: dict[str, Any]) -> None:
                    if module_key == "gopay":
                        detail = (
                            dict(event.get("detail") or {})
                            if isinstance(event.get("detail"), dict)
                            else {}
                        )
                        stage = str(event.get("stage") or "gopay_checkout")
                        final_result["last_stage"] = stage
                        final_result["gopay_progress"] = {
                            "stage": stage,
                            "step": str(event.get("step") or ""),
                            "state": str(event.get("state") or "running"),
                            "message": str(event.get("message") or "")[:500],
                            "detail": detail,
                        }
                        repository.update_item(
                            item_id,
                            result=final_result,
                            stage=stage,
                        )
                        logger.log(
                            str(event.get("message") or stage),
                            event_type="state",
                            detail={
                                **detail,
                                "stage": stage,
                                "run_item_id": item_id,
                                "account_id": account_id,
                                "email": email,
                                "state": str(event.get("state") or "running"),
                            },
                        )
                        return
                    if module_key == "gcash":
                        gcash_stage = str(event.get("stage") or "").strip()
                        if gcash_stage in {
                            "preflight",
                            "retrying",
                            "gcash_checkout",
                            "gcash_promo",
                            "gcash_billing",
                            "gcash_action",
                            "gcash_qr",
                            "gcash_done",
                            "saving",
                        }:
                            detail = (
                                dict(event.get("detail") or {})
                                if isinstance(event.get("detail"), dict)
                                else {}
                            )
                            final_result["last_stage"] = gcash_stage
                            final_result["gcash_progress"] = {
                                "stage": gcash_stage,
                                "attempt": int(detail.get("attempt") or 0),
                                "max_attempts": int(detail.get("max_attempts") or 0),
                                "message": str(event.get("message") or "")[:500],
                            }
                    _handle_bridge_event(
                        repository,
                        item_id,
                        logger,
                        event,
                        final_result=final_result,
                        upi_evidence=upi_evidence,
                        upi_recorder=upi_recorder,
                    )

                try:
                    if module_key == "gopay":
                        from workbenches.gopay_link_adapter import (
                            run_gopay_link_extraction,
                        )

                        extraction_result = run_gopay_link_extraction(
                            access_token=token,
                            indonesia_proxy=str(
                                item_config.get("gopay_id_proxy") or ""
                            ),
                            thailand_proxy=str(
                                item_config.get("gopay_th_proxy") or ""
                            ),
                            max_retries=int(
                                item_config.get("gopay_max_retries", 20)
                            ),
                            timeout=float(item_config.get("gopay_timeout") or 120),
                            on_event=handle_extraction_event,
                            should_cancel=logger.is_cancel_requested,
                        )
                    else:
                        extraction_result = legacy_engine_bridge.run(
                            operation,
                            run_item_id=item_id,
                            input_data={
                                "account_id": account_id or 0,
                                "email": email,
                                "access_token": token,
                                "chatgpt_cookie": session_credential,
                                "oai_chain_status": paypal_oai_chain_status,
                            },
                            config=item_config,
                            on_event=handle_extraction_event,
                            should_cancel=logger.is_cancel_requested,
                            timeout=_bridge_timeout(item_config),
                        )
                except Exception as exc:
                    bridge_error = exc

                if module_key in {"pix", "kakao", "gopay", "ideal", "gcash", "paypal"}:
                    if bridge_error is not None:
                        raise bridge_error
                    final_result.update(extraction_result)
                    if module_key == "gopay" and not bool(extraction_result.get("ok")):
                        from workbenches.gopay_link_adapter import GoPayWorkbenchError

                        raise GoPayWorkbenchError(
                            str(
                                extraction_result.get("error_code")
                                or "GOPAY_EXTRACTION_FAILED"
                            ),
                            str(
                                extraction_result.get("error_message")
                                or "GoPay 提链失败"
                            ),
                        )
                    link = str(extraction_result.get("link") or "").strip()
                    if not link:
                        raise RuntimeError("提链完成但结果中没有链接")
                    repository.update_item(item_id, stage="saving")
                    repository.save_link(
                        module_key=module_key,
                        run_id=run_id,
                        run_item_id=item_id,
                        account_id=account_id,
                        url=link,
                        details=extraction_result,
                    )
                    if module_key == "gcash":
                        qr_path = (
                            _app_data_dir()
                            / "runtime-artifacts"
                            / str(item_id)
                            / "gcash-qr.png"
                        )
                        if entry_mode == "manual_token":
                            image = _write_gcash_qr_image(link, qr_path)
                            final_result["gcash_qr_image"] = {
                                "available": qr_path.is_file(),
                                "url": f"/api/workbenches/gcash/items/{item_id}/qr-image",
                                "filename": f"gcash-qr-{item_id}.png",
                                "width": image["width"],
                                "height": image["height"],
                                "source": "link",
                            }
                            final_result["last_stage"] = "gcash_done"
                            repository.update_item(
                                item_id,
                                result=final_result,
                                stage="gcash_done",
                            )
                            logger.log(
                                "GCash 手动 AT 提链完成，链接和二维码已保存",
                                detail={
                                    "stage": "gcash_done",
                                    "run_item_id": item_id,
                                    "account_id": account_id,
                                    "qr_available": qr_path.is_file(),
                                },
                            )
                            material = {}
                        else:
                            material = dict(gcash_browser_material or {})
                        if entry_mode != "manual_token" and not material:
                            raise RuntimeError("GCash 登录态尚未准备完成")
                        if entry_mode != "manual_token":
                            browser_config = dict(material["config"])
                            browser_headless = _bool_from_payload(
                                browser_config.get("gcash_browser_headless"),
                                default=True,
                            )
                            final_result["gcash_browser_control"] = {
                                "headless": browser_headless,
                                "visible": not browser_headless,
                                "can_show": False,
                                "requested": False,
                            }
                            final_result["last_stage"] = "gcash_browser_login"
                            repository.update_item(
                                item_id,
                                result=final_result,
                                stage="gcash_browser_login",
                            )
                            logger.log(
                                "GCash 提链已保存，正在使用 Roxy 和注册代理登录当前账号",
                                detail={
                                    "stage": "gcash_browser_login",
                                    "run_item_id": item_id,
                                    "account_id": account_id,
                                    "proxy": _masked_proxy(material["registration_proxy"]),
                                },
                            )

                            def handle_gcash_browser_event(event: dict[str, Any]) -> None:
                                stage = str(event.get("stage") or "gcash_browser_login")
                                detail = (
                                    dict(event.get("detail") or {})
                                    if isinstance(event.get("detail"), dict)
                                    else {}
                                )
                                final_result["last_stage"] = stage
                                final_result["gcash_progress"] = {
                                    "stage": stage,
                                    "message": str(event.get("message") or "")[:500],
                                    **{
                                        key: detail[key]
                                        for key in (
                                            "poll_attempt",
                                            "plan",
                                            "session_reads",
                                            "empty_session_reads",
                                            "old_token_reads",
                                            "last_session_state",
                                            "last_session_keys",
                                            "session_refresh_attempt",
                                            "verify_attempt",
                                            "error_code",
                                            "width",
                                            "height",
                                            "browser_visible",
                                            "browser_page",
                                            "login_confirmed",
                                        )
                                        if key in detail
                                    },
                                }
                                if "browser_visible" in detail or "roxy_profile_id" in detail:
                                    control = dict(final_result.get("gcash_browser_control") or {})
                                    if "browser_visible" in detail:
                                        control["visible"] = bool(detail.get("browser_visible"))
                                    if "roxy_profile_id" in detail:
                                        control["profile_id"] = str(detail.get("roxy_profile_id") or "")
                                    control["can_show"] = bool(control.get("profile_id"))
                                    control["requested"] = False
                                    final_result["gcash_browser_control"] = control
                                if stage == "gcash_qr_captured":
                                    final_result["gcash_qr_image"] = {
                                        "available": qr_path.is_file(),
                                        "url": f"/api/workbenches/gcash/items/{item_id}/qr-image",
                                        "filename": f"gcash-qr-{item_id}.png",
                                        "width": int(detail.get("width") or 913),
                                        "height": int(detail.get("height") or 734),
                                    }
                                _handle_bridge_event(
                                    repository,
                                    item_id,
                                    logger,
                                    event,
                                    final_result=final_result,
                                )

                            browser_response = legacy_engine_bridge.run(
                                "gcash.browser_checkout",
                                run_item_id=item_id,
                                input_data={
                                    "account_id": account_id,
                                    "email": material["email"],
                                    "password": material["password"],
                                    "access_token": material["old_access_token"],
                                    "checkout_url": link,
                                    "profile_id": material.get("profile_id") or "",
                                    "browser_connection": dict(
                                        material.get("browser_connection") or {}
                                    ),
                                    "headless": browser_headless,
                                    "registration_proxy": material["registration_proxy"],
                                    "registration_proxies": list(
                                        material.get("registration_proxies") or []
                                    ),
                                    "session": material.get("session") or "",
                                    "session_token": material.get("session_token") or "",
                                    "cookies": material.get("cookies") or "",
                                    "storage_state": material.get("storage_state") or {},
                                    "expected_account_id": (
                                        material.get("expected_account_id") or ""
                                    ),
                                    "mailbox": material["mailbox"],
                                    "screenshot_path": str(qr_path),
                                },
                                config=browser_config,
                                on_event=handle_gcash_browser_event,
                                should_cancel=logger.is_cancel_requested,
                                timeout=max(
                                    _bridge_timeout(browser_config),
                                    float(browser_config.get("gcash_payment_timeout") or 3600)
                                    + 900,
                                ),
                            )
                            gcash_browser = dict(
                                browser_response.get("gcash_browser") or {}
                            )
                            gcash_browser_profile_id = ""
                            persisted = _persist_gcash_browser_session(
                                int(account_id or 0),
                                gcash_browser,
                            )
                            image = dict(gcash_browser.get("qr_image") or {})
                            final_result["gcash_browser"] = {
                                "status": "plus_confirmed",
                                "qr_page": dict(gcash_browser.get("qr_page") or {}),
                                "old_token": dict(gcash_browser.get("old_token") or {}),
                                "subscription": {
                                    "plan": "plus",
                                    "checked_at": persisted["checked_at"],
                                },
                            }
                            final_result["gcash_browser_control"] = {
                                "headless": browser_headless,
                                "visible": not browser_headless,
                                "can_show": False,
                                "requested": False,
                            }
                            final_result["gcash_qr_image"] = {
                                "available": qr_path.is_file(),
                                "url": f"/api/workbenches/gcash/items/{item_id}/qr-image",
                                "filename": f"gcash-qr-{item_id}.png",
                                "width": int(image.get("width") or 913),
                                "height": int(image.get("height") or 734),
                            }
                            final_result["payment"] = {
                                "status": "succeeded",
                                "plus_confirmed": True,
                                "token_changed": bool(persisted.get("token_changed")),
                                "source": "gcash_roxy_browser",
                            }
                            final_result["last_stage"] = "gcash_browser_done"
                            repository.update_item(
                                item_id,
                                result=final_result,
                                stage="gcash_browser_done",
                            )
                            repository.update_item(item_id, result=final_result, stage="codex_followup")
                            final_result["codex_followup"] = _schedule_codex_oauth_followup(
                                item_config,
                                account_id,
                                logger,
                                registration=(
                                    final_result.get("registration")
                                    if isinstance(final_result.get("registration"), dict)
                                    else None
                                ),
                                queue_key=f"gcash:{run_id}:codex_oauth",
                                source_run_id=run_id,
                            )
                            repository.update_item(item_id, result=final_result)
                    if module_key == "kakao":
                        payment_config = dict(item_config.get("api_payment") or {})
                        if payment_config.get("enabled"):
                            payment_provider = kakao_payment_provider(
                                payment_config.get("provider")
                            )
                            final_result["last_stage"] = "api_payment"
                            repository.update_item(
                                item_id,
                                result=final_result,
                                stage="api_payment",
                            )
                            common_payment_args = {
                                "profile_id": int(payload.get("profile_id") or 0),
                                "run_id": run_id,
                                "run_item_id": item_id,
                                "account_id": account_id,
                                "email": email,
                                "link": link,
                                "config": item_config,
                                "final_result": final_result,
                                "repository": repository,
                                "logger": logger,
                                "item_index": index,
                                "registration": (
                                    final_result.get("registration")
                                    if isinstance(final_result.get("registration"), dict)
                                    else None
                                ),
                                "claim_cdk": lambda: claim_kakao_cdk(payment_provider),
                                "release_cdk": release_kakao_cdk,
                            }
                            if payment_provider == KAKAO_PAYMENT_LINK_API:
                                _run_kakao_payment_link_api_flow(
                                    token=token,
                                    **common_payment_args,
                                )
                            else:
                                _run_kakao_customer_api_flow(
                                    session_cookie=session_credential,
                                    **common_payment_args,
                                )
                            repository.update_item(
                                item_id,
                                result=final_result,
                                stage="codex_followup",
                            )
                            final_result["codex_followup"] = _schedule_codex_oauth_followup(
                                item_config,
                                account_id,
                                logger,
                                registration=(
                                    final_result.get("registration")
                                    if isinstance(final_result.get("registration"), dict)
                                    else None
                                ),
                            )
                            repository.update_item(item_id, result=final_result)
                else:
                    assert upi_recorder is not None and upi_evidence is not None
                    if extraction_result:
                        final_result.update(extraction_result)
                    upi_recorder.set_evidence(
                        "bridge_evidence",
                        upi_evidence.serialize(),
                        stage="bridge_terminal" if bridge_error is None else "bridge_uncertain",
                        message=(
                            "UPI Bridge 已返回"
                            if bridge_error is None
                            else "UPI Bridge 异常，已保留当前支付证据"
                        ),
                    )

                    link = str(final_result.get("link") or "").strip()
                    if not link:
                        checkout = dict(upi_evidence.checkout_event or {})
                        link = str(checkout.get("link") or "").strip()
                    if not link and extraction_result:
                        extraction = extraction_result.get("extraction")
                        link_payload = dict(extraction) if isinstance(extraction, dict) else extraction_result
                        link = str(extraction_result.get("link") or "").strip()
                    if link and not upi_recorder.state.get("link_window"):
                        extraction = extraction_result.get("extraction")
                        link_payload = dict(extraction) if isinstance(extraction, dict) else dict(extraction_result)
                        link_payload.setdefault("link", link)
                        try:
                            link_window = extract_link_window(link_payload)
                        except UpiWorkflowError:
                            link_window = extract_link_window({"link": link})
                        upi_recorder.set_evidence(
                            "link_window",
                            link_window,
                            stage="link_ready",
                            message="UPI 链接有效期已记录",
                        )
                    if link:
                        final_result["link"] = link
                        repository.save_link(
                            module_key=module_key,
                            run_id=run_id,
                            run_item_id=item_id,
                            account_id=account_id,
                            url=link,
                            details={
                                **extraction_result,
                                "upi_state": upi_recorder.snapshot(),
                            },
                        )

                    payment_config = dict(item_config.get("api_payment") or {})
                    if payment_config.get("enabled"):
                        payment_result = extraction_result.get("payment")
                        if not should_poll_plus_subscription(
                            payment_result,
                            upi_evidence,
                            bridge_error=bridge_error,
                        ):
                            if bridge_error is None:
                                validate_foarge_terminal(payment_result, upi_evidence)
                                raise UpiWorkflowError(
                                    "Foarge payment did not produce a verifiable terminal result",
                                    code="api_payment_terminal_unknown",
                                    stage="api_payment",
                                    terminal="unknown",
                                )
                            bridge_detail = dict(upi_evidence.error_event or {})
                            bridge_code = str(bridge_detail.get("error_code") or "").strip().lower()
                            if bridge_code in {
                                "checkout_extraction_failed",
                                "checkout_expired",
                                "missing_pay_link",
                            }:
                                raise UpiWorkflowError(
                                    str(bridge_error),
                                    code=(
                                        "upi_link_expired"
                                        if bridge_code == "checkout_expired"
                                        else "upi_link_extraction_failed"
                                    ),
                                    stage="extracting_link",
                                    terminal="timed_out" if bridge_code == "checkout_expired" else "failed",
                                    details={"bridge_error": bridge_detail},
                                ) from bridge_error
                            raise UpiWorkflowError(
                                str(bridge_error),
                                code=f"api_{bridge_code or 'payment_bridge_failed'}",
                                stage="api_payment",
                                terminal="failed",
                                details={"bridge_error": bridge_detail},
                            ) from bridge_error
                        try:
                            payment_validation = validate_foarge_terminal(payment_result, upi_evidence)
                            payment_state = "paid_remote"
                            payment_detail = {"valid": True, **payment_validation}
                        except UpiWorkflowError as payment_exc:
                            payment_state = "payment_uncertain"
                            payment_detail = {
                                "valid": False,
                                "error_code": payment_exc.code,
                                "error": str(payment_exc),
                                "details": payment_exc.details,
                            }
                        upi_recorder.set_evidence(
                            "payment_verification",
                            payment_detail,
                            stage=payment_state,
                            message=(
                                "Foarge 远端支付已确认，开始 AT Plus 强复验"
                                if payment_state == "paid_remote"
                                else "Foarge 结果待核对，仍执行 AT Plus 强复验"
                            ),
                        )
                        upi_recorder.transition(
                            "postflight_checking",
                            "正在复检 AT Plus 套餐",
                        )
                        postcheck = poll_plus_subscription(
                            lambda: _verify_upi_subscription(
                                run_item_id=item_id,
                                token=token,
                                config=item_config,
                                on_event=lambda event: _handle_bridge_event(
                                    repository,
                                    item_id,
                                    logger,
                                    event,
                                    final_result=final_result,
                                ),
                                should_cancel=logger.is_cancel_requested,
                            ),
                            timeout_seconds=min(
                                300.0,
                                max(0.0, float(payment_config.get("plus_verify_timeout") or 90.0)),
                            ),
                            interval_seconds=max(
                                0.0,
                                float(payment_config.get("plus_verify_interval") or 5.0),
                            ),
                            should_cancel=logger.is_cancel_requested,
                        )
                        upi_recorder.set_evidence(
                            "postcheck",
                            postcheck,
                            stage=(
                                "plus_confirmed"
                                if postcheck.get("verified") and postcheck.get("plan") == "plus"
                                else "plus_not_confirmed"
                            ),
                            message=f"AT 复检套餐：{postcheck.get('plan') or 'unknown'}",
                        )
                        reconciliation = reconcile_payment_and_subscription(
                            payment=payment_result,
                            evidence=upi_evidence,
                            postcheck=postcheck,
                            bridge_error=bridge_error,
                        )
                        final_result["reconciliation"] = reconciliation
                        upi_recorder.transition(
                            "terminal_plus_confirmed",
                            "AT Plus 强复验通过",
                            detail=reconciliation,
                            terminal="plus_confirmed",
                        )
                        _mark_account_plus(account_id, postcheck)
                        final_result["codex_followup"] = _schedule_codex_oauth_followup(
                            config,
                            account_id,
                            logger,
                            registration=(
                                final_result.get("registration")
                                if isinstance(final_result.get("registration"), dict)
                                else None
                            ),
                        )
                        repository.update_item(item_id, result=final_result)
                    else:
                        if bridge_error is not None:
                            raise bridge_error
                        if not link:
                            raise UpiWorkflowError(
                                "提链完成但结果中没有链接",
                                code="upi_link_missing",
                                stage="link_ready",
                            )
                        upi_recorder.transition(
                            "terminal_link_ready",
                            "UPI 链接已提取并保存",
                            terminal="link_ready",
                        )

            artifact = _write_result_artifact(
                item_id,
                {"version": 1, "run_id": run_id, "run_item_id": item_id, "status": "succeeded", "result": final_result},
            )
            final_result["artifact_path"] = str(artifact)
            repository.update_item(
                item_id,
                result=final_result,
                status="succeeded",
                stage="completed",
                finished_at=_utcnow(),
                error_code="",
                error_message="",
            )
            logger.record_success()
            logger.log("账号流程完成", detail={"stage": "completed", "run_item_id": item_id, "account_id": account_id})
            return {"status": "succeeded", "item_id": item_id}
        except Exception as exc:
            if gcash_browser_profile_id:
                try:
                    cleanup_config = dict(
                        (gcash_browser_material or {}).get("config") or item_config
                    )
                    legacy_engine_bridge.run(
                        "gcash.browser_cleanup",
                        run_item_id=item_id,
                        input_data={"profile_id": gcash_browser_profile_id},
                        config=cleanup_config,
                        timeout=120,
                    )
                except Exception as cleanup_exc:
                    logger.log(
                        f"GCash 登录环境清理失败: {type(cleanup_exc).__name__}",
                        level="warning",
                        detail={
                            "stage": "gcash_browser_cleanup",
                            "run_item_id": item_id,
                        },
                    )
                gcash_browser_profile_id = ""
            if final_result.get("last_stage"):
                final_result["failed_stage"] = final_result["last_stage"]
            if module_key == "upi" and upi_recorder is not None:
                workflow_error = (
                    exc
                    if isinstance(exc, UpiWorkflowError)
                    else UpiWorkflowError(
                        str(exc),
                        code=str(getattr(exc, "error_code", type(exc).__name__)),
                        stage=str(upi_recorder.state.get("current_stage") or "upi"),
                        terminal="cancelled" if logger.is_cancel_requested() else "failed",
                    )
                )
                if not str(upi_recorder.state.get("terminal") or ""):
                    upi_recorder.fail(workflow_error)
            error_code = exc.code if isinstance(exc, UpiWorkflowError) else str(
                getattr(exc, "error_code", type(exc).__name__)
            )
            if (
                module_key == "gcash"
                and str(final_result.get("failed_stage") or "")
                == "gcash_subscription_check"
            ):
                bridge_error = (
                    dict(final_result.get("bridge_error") or {})
                    if isinstance(final_result.get("bridge_error"), dict)
                    else {}
                )
                error_code = str(bridge_error.get("error_code") or error_code)
            cancelled = (
                logger.is_cancel_requested()
                or str(getattr(exc, "code", "")).strip().lower()
                in {"cancelled", "task_cancelled"}
                or (isinstance(exc, UpiWorkflowError) and exc.terminal == "cancelled")
            )
            status = "cancelled" if cancelled else "failed"
            error_text = str(exc)[:1000]
            unauthorized = bool(
                account_id
                and (
                    (
                        module_key == "upi"
                        and is_upi_unauthorized_failure(
                            error_code=error_code,
                            error_message=error_text,
                            result=final_result,
                        )
                    )
                    or (
                        module_key == "kakao"
                        and is_kakao_unauthorized_failure(
                            error_code=error_code,
                            error_message=error_text,
                            result=final_result,
                        )
                    )
                )
            )
            blocked = bool(
                account_id
                and module_key == "kakao"
                and is_kakao_blocked_failure(
                    error_code=error_code,
                    error_message=error_text,
                    result=final_result,
                )
            )
            trial_unavailable = bool(
                account_id
                and module_key == "kakao"
                and is_kakao_trial_unavailable_failure(
                    error_code=error_code,
                    error_message=error_text,
                    result=final_result,
                )
            )
            retry_blocked = unauthorized or trial_unavailable
            if trial_unavailable:
                error_code = "kakao_trial_unavailable"
                final_result["kakao_trial_unavailable"] = {
                    "unavailable": True,
                    "reason": "checkout_not_kakao_trial_nonzero_krw",
                    "detected_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
            if unauthorized:
                error_code = "account_banned_401"
                error_text = "Account returned HTTP 401; marked banned and excluded from future link runs"
                final_result["account_banned"] = {
                    "banned": True,
                    "status_code": 401,
                    "reason": error_text,
                    "banned_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
                _mark_account_link_blocked(
                    account_id,
                    module_key=module_key,
                    reason=error_text,
                    error_code=error_code,
                    status_code=401,
                )
            elif blocked:
                error_code = "account_blocked"
                error_text = "Account returned states=blocked; returned to the Kakao account pool"
                final_result["account_blocked"] = {
                    "blocked": True,
                    "reason": error_text,
                    "blocked_at": _utcnow().isoformat().replace("+00:00", "Z"),
                }
            if status == "failed" and module_key in {"upi", "kakao"}:
                _mark_account_link_workbench_failed(
                    account_id,
                    module_key=module_key,
                    run_id=run_id,
                    run_item_id=item_id,
                    error_code=error_code,
                    error_message=error_text,
                    failed_stage=str(
                        final_result.get("failed_stage")
                        or final_result.get("last_stage")
                        or "completed"
                    ),
                    retry_blocked=retry_blocked,
                )
            repository.update_item(
                item_id,
                result=final_result,
                status=status,
                stage="completed",
                finished_at=_utcnow(),
                error_code=error_code,
                error_message=error_text,
            )
            _write_result_artifact(
                item_id,
                {"version": 1, "run_id": run_id, "run_item_id": item_id, "status": status, "error": error_text, "result": final_result},
            )
            if not cancelled:
                logger.record_error(error_text)
            logger.log(
                f"账号流程{('已取消' if cancelled else '失败')}: {error_text}",
                level="warning" if cancelled else "error",
                detail={"stage": "completed", "run_item_id": item_id, "error_code": error_code},
            )
            return {"status": status, "item_id": item_id, "error": error_text}
        finally:
            logger.clear_subtask()

    ready_items: deque[tuple[int, dict[str, Any]]] = deque()
    registration_pending: deque[tuple[int, dict[str, Any]]] = deque()
    for index, item in enumerate(raw_items):
        if module_key in {"upi", "kakao"} and needs_registration(item):
            registration_pending.append((index, item))
        else:
            ready_items.append((index, item))

    raw_inventory_target = config.get("account_inventory_target")
    try:
        configured_inventory_target = int(raw_inventory_target or concurrency)
    except (TypeError, ValueError):
        configured_inventory_target = concurrency
    inventory_target = max(concurrency, configured_inventory_target, 1)
    registration_workers = max(1, min(inventory_target, 10))
    if (
        module_key in {"register", "upi", "kakao"}
        and _registration_operation(config) == "register.cloak"
        and not _cloak_license_configured(config)
    ):
        registration_workers = 1
    main_futures: dict[Future, tuple[int, dict[str, Any]]] = {}
    registration_futures: dict[Future, tuple[int, dict[str, Any]]] = {}
    completed = 0
    stopped_unstarted = 0
    logger.log(
        "账号库存调度已启动",
        event_type="state",
        detail={
            "stage": "inventory_scheduling",
            "run_id": run_id,
            "ready": len(ready_items),
            "registration_placeholders": len(registration_pending),
            "inventory_target": inventory_target,
            "upi_concurrency": concurrency,
            "registration_concurrency": registration_workers,
        },
    )

    with (
        ThreadPoolExecutor(
            max_workers=concurrency,
            thread_name_prefix=f"workbench-{module_key}",
        ) as main_pool,
        ThreadPoolExecutor(
            max_workers=registration_workers,
            thread_name_prefix=f"workbench-{module_key}-registration",
        ) as registration_pool,
    ):
        while main_futures or registration_futures or ready_items or registration_pending:
            if not stop_scheduling_requested():
                while ready_items and len(main_futures) < concurrency:
                    index, item = ready_items.popleft()
                    main_futures[main_pool.submit(run_one, index, item)] = (index, item)

                available_supply = len(ready_items) + len(registration_futures)
                while registration_pending and available_supply < inventory_target:
                    index, item = registration_pending.popleft()
                    future = registration_pool.submit(prepare_registered_item, index, item)
                    registration_futures[future] = (index, item)
                    available_supply += 1

            active_futures = tuple([*main_futures, *registration_futures])
            if not active_futures:
                break
            done, _ = wait(active_futures, timeout=0.25, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                if future in main_futures:
                    main_futures.pop(future, None)
                    future.result()
                    completed += 1
                    logger.set_progress(completed, len(raw_items))
                    continue

                registration_futures.pop(future, None)
                prepared_result = future.result()
                if prepared_result.get("status") == "ready":
                    ready_items.append(
                        (
                            int(prepared_result["index"]),
                            dict(prepared_result["item"]),
                        )
                    )
                else:
                    completed += 1
                    logger.set_progress(completed, len(raw_items))

        if stop_scheduling_requested():
            unstarted = [*ready_items, *registration_pending]
            for _index, item in unstarted:
                item_id = int(item.get("run_item_id") or item.get("id") or 0)
                if item_id:
                    repository.update_item(
                        item_id,
                        status="cancelled",
                        stage="completed",
                        finished_at=_utcnow(),
                        error_message=(
                            "停止请求仅取消了尚未运行的账号"
                            if graceful_stop_requested and not logger.is_cancel_requested()
                            else "任务在排队期间被取消"
                        ),
                    )
                    completed += 1
                    stopped_unstarted += 1
            logger.set_progress(completed, len(raw_items))

    run = repository.summarize_run(run_id) or {}
    from services.workbench_backup import workbench_backup
    workbench_backup.request_snapshot("workbench_run_completed")
    if logger.is_cancel_requested():
        repository.update_run(run_id, status="cancelled", stage="completed", finished_at=_utcnow())
        logger.finish("cancelled", error="工作台任务已取消")
    elif graceful_stop_requested and stopped_unstarted > 0:
        repository.update_run(run_id, status="cancelled", stage="completed", finished_at=_utcnow())
        logger.finish(
            "cancelled",
            error=f"已停止 {stopped_unstarted} 个未开始账号；运行中账号已自然结束",
        )
    elif int(run.get("success_count") or 0) > 0:
        logger.finish("succeeded")
    else:
        logger.finish("failed", error="工作台所有账号流程均未成功")


def _handle_bridge_event(
    repository: WorkbenchesRepository,
    item_id: int,
    logger,
    event: dict[str, Any],
    *,
    final_result: dict[str, Any] | None = None,
    upi_evidence: UpiBridgeEvidence | None = None,
    upi_recorder: UpiStateRecorder | None = None,
) -> None:
    event_type = str(event.get("type") or "")
    stage = str(event.get("stage") or "").strip()
    if event_type == "payment":
        update = event.get("update") if isinstance(event.get("update"), dict) else {}
        checkout_received = bool(upi_evidence and upi_evidence.checkout_event)
        payment_status = str(update.get("status") or "").strip().lower()
        stage = (
            "paid_remote"
            if payment_status == "paid"
            else "api_payment"
            if checkout_received
            else "extracting"
        )
    if event_type == "foarge_credential":
        stage = "extracting"
        credential_id = str(event.get("credential_id") or "").strip()
        if credential_id and credential_id != "legacy_single":
            repository.mark_foarge_credential(
                credential_id,
                str(event.get("status") or "error"),
                error=str(event.get("error") or ""),
                retry_after_epoch=float(event.get("retry_after") or 0.0),
                used=bool(event.get("selected")),
            )
        if final_result is not None and credential_id:
            final_result["foarge_credential_id"] = credential_id

    if upi_evidence is not None:
        upi_evidence.record(event)

    if event_type == "checkout":
        try:
            link_window = extract_link_window(event)
        except UpiWorkflowError as exc:
            link_window = {}
            if final_result is not None:
                final_result["link_window_error"] = {
                    "error_code": exc.code,
                    "error": str(exc),
                    "details": exc.details,
                }
            if upi_recorder is not None:
                upi_recorder.transition(
                    "link_invalid",
                    str(exc),
                    detail={"error_code": exc.code, **exc.details},
                )
        if link_window:
            if final_result is not None:
                final_result.update(
                    {
                        "link": link_window["link"],
                        "link_expires_at": link_window["link_expires_at"],
                        "link_remaining_seconds": link_window["link_remaining_seconds"],
                        "deadline_at": link_window["deadline_at"],
                    }
                )
            if upi_recorder is not None:
                upi_recorder.set_evidence(
                    "link_window",
                    link_window,
                    stage="link_ready",
                    message="UPI 链接与有效期已记录",
                )

    if event_type == "payment":
        update = event.get("update") if isinstance(event.get("update"), dict) else {}
        if final_result is not None:
            final_result.update(
                {
                    "payment_task_id": str(update.get("job_id") or final_result.get("payment_task_id") or ""),
                    "remote_status": str(update.get("remote_status") or final_result.get("remote_status") or ""),
                    "payment_status": str(update.get("status") or final_result.get("payment_status") or ""),
                    "foarge_credential_id": str(update.get("credential_id") or final_result.get("foarge_credential_id") or ""),
                }
            )
        if upi_recorder is not None and upi_evidence is not None:
            checkout_received = bool(upi_evidence.checkout_event)
            upi_recorder.set_evidence(
                "bridge_evidence",
                upi_evidence.serialize(),
                stage=(
                    "paid_remote"
                    if str(update.get("status") or "").lower() == "paid"
                    else "api_payment"
                    if checkout_received
                    else "extracting"
                ),
                message=str(update.get("message") or update.get("status") or "Foarge 支付状态更新"),
            )

    if event_type == "error":
        bridge_error = {
            "error_type": str(event.get("error_type") or ""),
            "error_code": str(event.get("error_code") or ""),
            "status_code": event.get("status_code"),
            "task_id": str(event.get("task_id") or ""),
            "task": dict(event.get("task") or {}) if isinstance(event.get("task"), dict) else {},
            "message": str(event.get("message") or "")[:1000],
        }
        if final_result is not None:
            final_result["bridge_error"] = bridge_error
            if bridge_error["task_id"]:
                final_result["payment_task_id"] = bridge_error["task_id"]
        if upi_recorder is not None and upi_evidence is not None:
            upi_recorder.set_evidence(
                "bridge_evidence",
                upi_evidence.serialize(),
                stage="bridge_uncertain",
                message=bridge_error["message"] or bridge_error["error_code"] or "Bridge 异常",
            )

    if stage:
        repository.update_item(item_id, result=final_result, stage=stage)
    elif final_result is not None and event_type in {"checkout", "payment", "error", "foarge_credential"}:
        repository.update_item(item_id, result=final_result)
    if event_type in {"log", "progress", "payment", "checkout", "error", "started", "foarge_credential"}:
        message = str(event.get("message") or "")
        if not message and event_type == "payment":
            update = event.get("update") if isinstance(event.get("update"), dict) else {}
            message = str(update.get("message") or update.get("status") or "API 支付状态更新")
        if not message and event_type == "checkout":
            message = "UPI 链接已生成"
        if not message and event_type == "error":
            message = str(event.get("error_code") or event.get("error_type") or "Bridge 异常")
        if not message and event_type == "foarge_credential":
            message = f"Foarge CDK status: {event.get('status') or 'unknown'}"
        if not message and event_type == "started":
            message = "Legacy Worker 已启动"
        logger.log(
            message or event_type,
            level=str(event.get("level") or ("error" if event_type == "error" else "info")),
            event_type="progress" if event_type != "log" else "log",
            detail={
                "stage": stage or "legacy",
                "run_item_id": item_id,
                "bridge_event": event_type,
                "payment": event.get("update") if event_type == "payment" else None,
                "checkout": (
                    {
                        "link": event.get("link"),
                        "expires_at": event.get("expires_at"),
                        "expiry_source": event.get("expiry_source"),
                    }
                    if event_type == "checkout"
                    else None
                ),
            },
        )
