from __future__ import annotations

import base64
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
HOST_ROOT = ROOT.parent.parent
if str(HOST_ROOT) not in sys.path:
    sys.path.append(str(HOST_ROOT))

PROTOCOL_VERSION = 1
PROXY_SECRET_RE = re.compile(r"(?P<scheme>https?|socks5h?)://[^\s/@:]+:[^\s/@]+@", re.I)
_CURRENT_REQUEST: dict[str, Any] = {}
_CANCEL_REQUESTED = threading.Event()
_EMIT_LOCK = threading.Lock()


class BridgeProtocolError(RuntimeError):
    def __init__(self, message: str, *, error_code: str, task: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "bridge_protocol_error")
        self.status_code = None
        self.task = dict(task or {})


def _request_cancel(_signum=None, _frame=None) -> None:
    _CANCEL_REQUESTED.set()


for _signal_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
    _signal_value = getattr(signal, _signal_name, None)
    if _signal_value is not None:
        try:
            signal.signal(_signal_value, _request_cancel)
        except (OSError, RuntimeError, ValueError):
            pass


def emit(event_type: str, **payload: Any) -> None:
    frame = {"protocol_version": PROTOCOL_VERSION, "type": event_type, **payload}
    with _EMIT_LOCK:
        sys.__stdout__.write(json.dumps(frame, ensure_ascii=False, default=str) + "\n")
        sys.__stdout__.flush()


def safe_message(value: Any) -> str:
    text = str(value or "")
    return PROXY_SECRET_RE.sub(lambda m: f"{m.group('scheme')}://***:***@", text)[:4000]


def _probe_roxy_proxy_latency(
    proxy_url: str,
    *,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Measure one real Roxy/roxynet proxy detection without opening a profile."""
    from core.roxybrowser_client import RoxyBrowserClient

    # The detector is backed by a provider-side check and may transiently
    # return an unsuccessful status. Retry once before surfacing a failure so
    # a short-lived gateway hiccup does not reject a healthy registration
    # route.
    client = RoxyBrowserClient()
    result: dict[str, Any] = {}
    for attempt in range(2):
        result = client.detect_proxy_latency(proxy_url, timeout=timeout)
        if result.get("reachable") or attempt:
            return result
        time.sleep(0.4)
    return result


def _is_icloud_pool_row(value: Any) -> bool:
    row = dict(value) if isinstance(value, dict) else {}
    provider = str(row.get("provider_type") or row.get("provider") or "").strip().lower()
    email = str(row.get("email") or "").strip().lower()
    access_key = str(row.get("access_key") or "").strip()
    return provider == "icloud" or (email.endswith("@icloud.com") and bool(access_key))


def _legacy_email_source(source: str) -> str:
    return "outlook" if str(source or "").strip().lower() == "outlook" else "generic_api"


def _logical_pool_summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    summary = {"available": 0, "used": 0, "failed": 0, "disabled": 0}
    for row in rows:
        status = str(row.get("status") or "available").strip().lower()
        summary[status] = summary.get(status, 0) + 1
    summary["total"] = sum(value for key, value in summary.items() if key != "total")
    return summary


def _update_selected_mailbox(
    legacy_db: Any,
    *,
    source: str,
    mailbox_id: int,
    email: str,
    status: str,
    note: str | None = None,
    require_available: bool = False,
) -> None:
    """Atomically validate and update one explicitly selected mailbox row."""
    normalized_source = str(source or "").strip().lower()
    if normalized_source not in {"outlook", "generic_api", "icloud"}:
        raise ValueError("selected mailbox source is invalid")
    if int(mailbox_id or 0) <= 0 or not str(email or "").strip():
        raise ValueError("selected mailbox identity is incomplete")

    rows = (
        legacy_db._load_outlook()
        if normalized_source == "outlook"
        else legacy_db._load_generic_api_emails()
    )
    row = next(
        (
            item
            for item in rows
            if int(item.get("id") or 0) == int(mailbox_id)
        ),
        None,
    )
    logical_source = (
        "outlook"
        if normalized_source == "outlook"
        else "icloud"
        if row is not None and _is_icloud_pool_row(row)
        else "generic_api"
    )
    if (
        row is None
        or logical_source != normalized_source
        or str(row.get("email") or "").strip().casefold()
        != str(email).strip().casefold()
    ):
        raise RuntimeError("所选邮箱已不存在，请刷新邮箱列表后重试")
    current_status = str(row.get("status") or "available").strip().lower()
    if require_available and current_status != "available":
        raise RuntimeError(
            f"所选邮箱已不可领取（当前状态: {current_status}），请刷新邮箱列表后重试"
        )

    row["status"] = status
    if status == "available":
        row["used_at"] = None
    else:
        row["used_at"] = row.get("used_at") or legacy_db._now()
    if note is not None:
        row["note"] = note
    row["copy_line"] = (
        legacy_db._outlook_line(row)
        if normalized_source == "outlook"
        else legacy_db._generic_api_email_line(row)
    )
    if normalized_source == "outlook":
        legacy_db._save_outlook(rows)
    else:
        legacy_db._save_generic_api_emails(rows)


def _mark_claimed_mailbox_failed(
    legacy_db: Any,
    *,
    email: str,
    source: str = "",
    mailbox_id: int = 0,
    note: str,
    status: str = "failed",
) -> bool:
    """Update a claimed mailbox after registration failed."""

    normalized_email = str(email or "").strip()
    normalized_source = str(source or "").strip().lower()
    target_id = int(mailbox_id or 0)
    if not normalized_email:
        return False

    if normalized_source not in {"outlook", "generic_api", "icloud"} or target_id <= 0:
        outlook_row = legacy_db._find_by_email(
            legacy_db._load_outlook(),
            normalized_email,
        )
        if outlook_row is not None:
            normalized_source = "outlook"
            target_id = int(outlook_row.get("id") or 0)
        else:
            generic_row = legacy_db._find_by_email(
                legacy_db._load_generic_api_emails(),
                normalized_email,
            )
            if generic_row is None:
                return False
            normalized_source = "icloud" if _is_icloud_pool_row(generic_row) else "generic_api"
            target_id = int(generic_row.get("id") or 0)

    normalized_status = str(status or "failed").strip().lower()
    if normalized_status not in {"available", "failed", "disabled"}:
        raise ValueError(f"unsupported failed-mailbox status: {normalized_status}")

    _update_selected_mailbox(
        legacy_db,
        source=normalized_source,
        mailbox_id=target_id,
        email=normalized_email,
        status=normalized_status,
        note=note,
    )
    return True


def _registration_failure_mailbox_status(
    *,
    registration_driver: str,
    email_consumed: bool,
    error: object,
) -> tuple[str, str]:
    """Classify mailbox state separately from the failed registration task."""

    error_text = str(error or "").lower()
    permanently_unusable_markers = (
        "access_key_invalid",
        "mailbox order invalid",
        "token_invalidated",
        "token_revoked",
        "registrationtokeninvalidatederror",
        "outlookcredentialerror",
        "invalid_grant",
        "aadsts70000",
        "aadsts700082",
        "user_already_exists",
        "an account already exists for this email address",
        "auth.openai.com/log-in/password",
        "/log-in/password",
    )
    if any(marker in error_text for marker in permanently_unusable_markers):
        return "disabled", "邮箱凭据无效或已存在账号，已自动停用"
    if str(registration_driver or "").strip().lower() == "roxy" and not email_consumed:
        return "available", "注册失败发生在验证码通过前，已自动恢复可用"
    return "failed", "注册失败且邮箱已进入认证流程，转入待复核"


def _apply_generic_record_metadata(legacy_db: Any, records: list[dict[str, Any]]) -> None:
    rows = legacy_db._load_generic_api_emails()
    changed = False
    for raw in records:
        email = str(raw.get("email") or "").strip()
        row = legacy_db._find_by_email(rows, email) if email else None
        if row is None:
            continue
        for key in (
            "base_url",
            "access_key",
            "provider_type",
            "access_token",
            "totp_secret",
            "original_line",
        ):
            value = str(raw.get(key) or "").strip()
            if value and row.get(key) != value:
                row[key] = value
                changed = True
    if changed:
        legacy_db._save_generic_api_emails(rows)


def _install_icloud_mailbox_adapter() -> None:
    from core import db as legacy_db
    from core import generic_api_mail_client

    if getattr(generic_api_mail_client, "_icloud_adapter_installed", False):
        return
    from workbenches.icloud_mailbox import wait_for_verification_code

    original_fetch = generic_api_mail_client.fetch_latest_otp

    def fetch_latest_otp(
        email: str,
        after_ts: float | None = None,
        max_wait: int | None = None,
        poll_interval: int | None = None,
        settle_seconds: int | None = None,
    ) -> str:
        row = legacy_db.get_generic_api_email_by_email(email)
        if not _is_icloud_pool_row(row):
            return original_fetch(
                email,
                after_ts=after_ts,
                max_wait=max_wait,
                poll_interval=poll_interval,
                settle_seconds=settle_seconds,
            )
        access_key = str((row or {}).get("access_key") or "").strip()
        return wait_for_verification_code(
            access_key,
            base_url=str((row or {}).get("base_url") or "").strip() or None,
            code_url=str((row or {}).get("code_url") or "").strip() or None,
            max_wait=float(max_wait or generic_api_mail_client._email_cfg.OTP_MAX_WAIT),
            poll_interval=float(poll_interval or 20),
            after_ts=after_ts,
            log=lambda message: log(message, stage="registration_otp"),
        )

    generic_api_mail_client.fetch_latest_otp = fetch_latest_otp
    generic_api_mail_client._icloud_adapter_installed = True


def _explicit_mailbox_otp_provider(
    mailbox: dict[str, Any],
    email: str,
):
    """Build an OTP callback from the mailbox material supplied by the host.

    The legacy source resolver remains the fallback when no material is
    supplied. When it is supplied, prefer its source so a stale duplicate
    mailbox row cannot route Outlook through Generic API (or vice versa).
    """

    source = str(mailbox.get("source") or "").strip().lower()
    mailbox_email = str(mailbox.get("email") or email).strip()
    if source not in {"outlook", "generic_api", "icloud"}:
        return None
    if not mailbox_email or mailbox_email.casefold() != str(email or "").strip().casefold():
        return None

    if source == "icloud":
        access_key = str(mailbox.get("access_key") or "").strip()
        if not access_key:
            return None
        from workbenches.icloud_mailbox import wait_for_verification_code

        return lambda requested_email, *, after_ts: wait_for_verification_code(
            access_key,
            base_url=str(mailbox.get("base_url") or "").strip() or None,
            code_url=str(mailbox.get("code_url") or "").strip() or None,
            after_ts=after_ts,
            log=lambda message: log(message, stage="codex_oauth_mailbox"),
        )

    if source == "outlook":
        from core.outlook_client import fetch_latest_otp

        return lambda requested_email, *, after_ts: fetch_latest_otp(
            requested_email,
            after_ts=after_ts,
        )

    from core.generic_api_mail_client import fetch_latest_otp

    return lambda requested_email, *, after_ts: fetch_latest_otp(
        requested_email,
        after_ts=after_ts,
    )


def _registration_session_material(
    session_payload: dict[str, Any],
    captured: dict[str, Any],
) -> dict[str, Any]:
    payload = dict(session_payload or {})
    extra = dict(captured.get("extra") or {})
    if not payload:
        captured_session = captured.get("session")
        if isinstance(captured_session, dict):
            payload = dict(captured_session)
        elif isinstance(captured_session, str) and captured_session.strip():
            try:
                decoded = json.loads(captured_session)
                if isinstance(decoded, dict):
                    payload = decoded
            except (TypeError, ValueError):
                pass
    if not payload:
        payload = {
            key: value
            for key, value in {
                "user": extra.get("user"),
                "account": extra.get("account"),
                "expires": extra.get("expires"),
                "accessToken": captured.get("access_token"),
            }.items()
            if value not in (None, "", {}, [])
        }
    session_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    storage_state = dict(
        captured.get("storage_state")
        or extra.get("storage_state")
        or {}
    )
    cookies = [
        dict(item)
        for item in storage_state.get("cookies") or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]
    session_token = str(
        captured.get("session_token")
        or captured.get("sessionToken")
        or extra.get("session_token")
        or extra.get("sessionToken")
        or payload.get("sessionToken")
        or ""
    ).strip() or next(
        (
            str(item.get("value") or "").strip()
            for item in cookies
            if str(item.get("name") or "") == "__Secure-next-auth.session-token"
        ),
        "",
    )
    cookie_header = str(
        captured.get("cookies")
        or extra.get("cookies")
        or ""
    ).strip() or "; ".join(
        f"{str(item.get('name') or '').strip()}={str(item.get('value') or '').strip()}"
        for item in cookies
        if str(item.get("value") or "").strip()
    )
    if not session_token and cookie_header:
        cookie_pairs = {}
        for part in cookie_header.split(";"):
            name, separator, value = part.strip().partition("=")
            if separator and name:
                cookie_pairs[name] = value
        session_token = str(
            cookie_pairs.get("__Secure-next-auth.session-token")
            or cookie_pairs.get("__Secure-authjs.session-token")
            or ""
        ).strip()
        if not session_token:
            for prefix in (
                "__Secure-next-auth.session-token.",
                "__Secure-authjs.session-token.",
            ):
                chunks = sorted(
                    (
                        (int(name[len(prefix):]), value)
                        for name, value in cookie_pairs.items()
                        if name.startswith(prefix) and name[len(prefix):].isdigit()
                    ),
                    key=lambda item: item[0],
                )
                if chunks:
                    session_token = "".join(value for _, value in chunks)
                    break
    return {
        "session": session_json,
        "session_token": session_token,
        "cookies": cookie_header,
    }


def _decode_access_token_identity(access_token: str) -> dict[str, str]:
    try:
        segment = str(access_token or "").split(".")[1]
        segment += "=" * ((4 - len(segment) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
    except Exception:
        return {"email": "", "account_id": ""}
    profile = claims.get("https://api.openai.com/profile")
    auth = claims.get("https://api.openai.com/auth")
    profile = profile if isinstance(profile, dict) else {}
    auth = auth if isinstance(auth, dict) else {}
    return {
        "email": str(profile.get("email") or "").strip(),
        "account_id": str(auth.get("chatgpt_account_id") or "").strip(),
    }


def _session_refresh_browser_cookies(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_cookie_header = str(data.get("cookies") or "").strip()
    cookies: list[dict[str, Any]] = []
    if raw_cookie_header[:1] in {"{", "["}:
        try:
            decoded = json.loads(raw_cookie_header)
            if isinstance(decoded, dict):
                decoded = decoded.get("cookies") or []
            if isinstance(decoded, list):
                cookies = [dict(item) for item in decoded if isinstance(item, dict)]
        except (TypeError, ValueError):
            cookies = []
    if not cookies and raw_cookie_header:
        for part in raw_cookie_header.split(";"):
            name, separator, value = part.strip().partition("=")
            if separator and name and value:
                cookies.append(
                    {
                        "name": name,
                        "value": value,
                        "url": "https://chatgpt.com/",
                        "secure": True,
                    }
                )

    session_token = str(
        data.get("session_token") or data.get("sessionToken") or ""
    ).strip()
    known_names = {str(item.get("name") or "") for item in cookies}
    if session_token and not any(
        name in known_names
        for name in (
            "__Secure-next-auth.session-token",
            "__Secure-authjs.session-token",
        )
    ):
        cookies.append(
            {
                "name": "__Secure-next-auth.session-token",
                "value": session_token,
                "url": "https://chatgpt.com/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        )

    normalized = []
    for raw in cookies:
        name = str(raw.get("name") or "").strip()
        value = str(raw.get("value") or "")
        if not name or not value:
            continue
        item: dict[str, Any] = {"name": name, "value": value}
        domain = str(raw.get("domain") or "").strip()
        if domain:
            item.update({"domain": domain, "path": str(raw.get("path") or "/")})
        else:
            item["url"] = str(raw.get("url") or "https://chatgpt.com/")
        for key in ("httpOnly", "secure"):
            if key in raw:
                item[key] = bool(raw.get(key))
        same_site = str(raw.get("sameSite") or "").strip().title()
        if same_site in {"Strict", "Lax", "None"}:
            item["sameSite"] = same_site
        expires = raw.get("expires", raw.get("expiry"))
        if expires not in (None, "", -1):
            try:
                item["expires"] = float(expires)
            except (TypeError, ValueError):
                pass
        normalized.append(item)
    return normalized


def log(message: str, *, stage: str = "engine", level: str = "info") -> None:
    emit("log", level=level, stage=stage, message=safe_message(message))


class _RegistrationProgress:
    def __init__(self, *, attempt: int, attempts: int, heartbeat_seconds: float) -> None:
        self.attempt = int(attempt)
        self.attempts = int(attempts)
        self.heartbeat_seconds = max(5.0, min(60.0, float(heartbeat_seconds)))
        self.started = time.monotonic()
        self.current_stage = "registration_preparing"
        self._seen: set[str] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def transition(self, stage: str, message: str, **data: Any) -> None:
        with self._lock:
            self.current_stage = str(stage)
        emit(
            "progress",
            stage=stage,
            message=message,
            data={
                "attempt": self.attempt,
                "attempts": self.attempts,
                "elapsed_seconds": round(time.monotonic() - self.started, 1),
                **data,
            },
        )

    def once(self, key: str, stage: str, message: str, **data: Any) -> None:
        with self._lock:
            if key in self._seen:
                return
            self._seen.add(key)
        self.transition(stage, message, **data)

    def start(self, *, auth_timeout: int, page_timeout: int, otp_timeout: int) -> None:
        self.transition(
            "registration_preparing",
            f"准备注册尝试 {self.attempt}/{self.attempts}",
            auth_timeout_seconds=int(auth_timeout),
            page_timeout_seconds=int(page_timeout),
            otp_timeout_seconds=int(otp_timeout),
        )

        def heartbeat() -> None:
            while not self._stop.wait(self.heartbeat_seconds):
                with self._lock:
                    stage = self.current_stage
                emit(
                    "progress",
                    stage=stage,
                    message="注册步骤仍在运行",
                    data={
                        "attempt": self.attempt,
                        "attempts": self.attempts,
                        "heartbeat": True,
                        "elapsed_seconds": round(time.monotonic() - self.started, 1),
                    },
                )

        self._thread = threading.Thread(
            target=heartbeat,
            name=f"registration-progress-{self.attempt}",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)


@contextmanager
def _instrument_headless_registration(headless_registration, reporter: _RegistrationProgress):
    """Expose source registration phases without changing its decision logic."""

    patches: list[tuple[Any, str, Any]] = []

    def patch(owner: Any, name: str, replacement: Any) -> None:
        patches.append((owner, name, getattr(owner, name)))
        setattr(owner, name, replacement)

    original_chain = headless_registration.BrowserProxyChain

    def instrumented_chain(*args: Any, **kwargs: Any):
        chain = original_chain(*args, **kwargs)
        original_start = chain.start

        def start():
            reporter.transition("registration_proxy_starting", "正在建立注册代理链")
            result = original_start()
            reporter.transition("registration_proxy_ready", "注册代理链已就绪")
            return result

        chain.start = start
        return chain

    patch(headless_registration, "BrowserProxyChain", instrumented_chain)

    original_sync_playwright = headless_registration.sync_playwright if hasattr(
        headless_registration, "sync_playwright"
    ) else None
    # sync_playwright is imported inside the source function, so instrument the
    # provider module that supplies it before the function imports the symbol.
    import playwright.sync_api as playwright_sync_api

    source_sync_playwright = playwright_sync_api.sync_playwright

    class PlaywrightProxy:
        def __init__(self, target: Any) -> None:
            self._target = target

        @property
        def chromium(self):
            chromium = self._target.chromium

            class ChromiumProxy:
                def launch(self, **kwargs: Any):
                    reporter.transition("browser_launching", "正在启动注册浏览器")
                    browser = chromium.launch(**kwargs)
                    reporter.transition("browser_ready", "注册浏览器已启动")
                    return browser

                def __getattr__(self, name: str) -> Any:
                    return getattr(chromium, name)

            return ChromiumProxy()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._target, name)

    class PlaywrightManagerProxy:
        def __init__(self, target: Any) -> None:
            self._target = target

        def start(self):
            reporter.transition("playwright_starting", "正在初始化浏览器运行时")
            target = self._target.start()
            reporter.transition("playwright_ready", "浏览器运行时已就绪")
            return PlaywrightProxy(target)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._target, name)

    def instrumented_sync_playwright():
        return PlaywrightManagerProxy(source_sync_playwright())

    patch(playwright_sync_api, "sync_playwright", instrumented_sync_playwright)
    if original_sync_playwright is not None:
        patch(headless_registration, "sync_playwright", instrumented_sync_playwright)

    original_create_signin_url = headless_registration._create_signin_url

    def create_signin_url(*args: Any, **kwargs: Any):
        reporter.transition("auth_bootstrap", "正在创建注册认证会话")
        result = original_create_signin_url(*args, **kwargs)
        reporter.transition("auth_page_loading", "认证会话已创建，正在打开注册页面")
        return result

    patch(headless_registration, "_create_signin_url", create_signin_url)

    original_browser_session = headless_registration._browser_session

    def browser_session(*args: Any, **kwargs: Any):
        reporter.once("auth_page_ready", "auth_page_ready", "注册页面已打开，正在识别页面状态")
        return original_browser_session(*args, **kwargs)

    patch(headless_registration, "_browser_session", browser_session)

    original_fill_email = headless_registration._fill_email_if_visible

    def fill_email(*args: Any, **kwargs: Any):
        result = original_fill_email(*args, **kwargs)
        if result:
            reporter.once("email_submitted", "email_submitted", "注册邮箱已提交")
        return result

    patch(headless_registration, "_fill_email_if_visible", fill_email)

    original_password_page = headless_registration._ui._is_password_page

    def password_page(*args: Any, **kwargs: Any):
        result = original_password_page(*args, **kwargs)
        if result:
            reporter.once("password_page", "password_page", "已进入密码步骤")
        return result

    patch(headless_registration._ui, "_is_password_page", password_page)

    original_fill_password = headless_registration._ui._fill_password_if_present

    def fill_password(*args: Any, **kwargs: Any):
        reporter.transition("password_submitting", "正在提交注册密码")
        result = original_fill_password(*args, **kwargs)
        reporter.transition("password_submitted", "注册密码已提交")
        return result

    patch(headless_registration._ui, "_fill_password_if_present", fill_password)

    original_email_verification = headless_registration._ui._is_email_verification_page

    def email_verification(*args: Any, **kwargs: Any):
        result = original_email_verification(*args, **kwargs)
        if result:
            reporter.once("otp_page", "otp_page", "已进入邮箱验证码步骤")
        return result

    patch(headless_registration._ui, "_is_email_verification_page", email_verification)

    original_wait_for_otp = headless_registration.wait_for_otp

    def wait_for_otp(*args: Any, **kwargs: Any):
        reporter.transition("otp_waiting", "正在等待邮箱验证码")
        result = original_wait_for_otp(*args, **kwargs)
        reporter.transition("otp_received", "邮箱验证码已获取")
        return result

    patch(headless_registration, "wait_for_otp", wait_for_otp)

    original_submit_otp = headless_registration._submit_otp_in_browser

    def submit_otp(*args: Any, **kwargs: Any):
        reporter.transition("otp_submitting", "正在提交邮箱验证码")
        result = original_submit_otp(*args, **kwargs)
        reporter.transition("otp_submitted", "邮箱验证码已提交")
        return result

    patch(headless_registration, "_submit_otp_in_browser", submit_otp)

    original_profile_page = headless_registration._looks_like_profile_page

    def profile_page(*args: Any, **kwargs: Any):
        result = original_profile_page(*args, **kwargs)
        if result:
            reporter.once("profile_page", "profile_page", "已进入账号资料步骤")
        return result

    patch(headless_registration, "_looks_like_profile_page", profile_page)

    original_complete_profile = headless_registration._ui._complete_profile_page

    def complete_profile(*args: Any, **kwargs: Any):
        reporter.transition("profile_submitting", "正在提交账号资料")
        result = original_complete_profile(*args, **kwargs)
        reporter.transition("profile_submitted", "账号资料已提交")
        return result

    patch(headless_registration._ui, "_complete_profile_page", complete_profile)

    original_fetch_session = headless_registration._fetch_browser_session

    def fetch_session(*args: Any, **kwargs: Any):
        reporter.transition("session_fetching", "正在获取注册会话")
        result = original_fetch_session(*args, **kwargs)
        reporter.transition("session_ready", "注册会话已获取")
        return result

    patch(headless_registration, "_fetch_browser_session", fetch_session)

    original_verify_token = headless_registration._verify_token_health

    def verify_token(*args: Any, **kwargs: Any):
        reporter.transition("token_verifying", "正在校验注册凭证")
        result = original_verify_token(*args, **kwargs)
        reporter.transition("token_verified", "注册凭证校验通过")
        return result

    patch(headless_registration, "_verify_token_health", verify_token)

    original_codex_followup = headless_registration._codex_after_registration

    def codex_followup(*args: Any, **kwargs: Any):
        reporter.transition("codex_followup", "正在处理注册后的 Codex 步骤")
        result = original_codex_followup(*args, **kwargs)
        reporter.transition("codex_followup_completed", "注册后的 Codex 步骤已结束")
        return result

    patch(headless_registration, "_codex_after_registration", codex_followup)

    try:
        yield
    finally:
        for owner, name, original in reversed(patches):
            setattr(owner, name, original)


def _first_line(value: str) -> str:
    return next((line.strip() for line in str(value or "").splitlines() if line.strip()), "")


def _extract_link(result: dict[str, Any]) -> str:
    fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
    for value in (
        fields.get("hosted_instructions_url"),
        result.get("upi_url"),
        result.get("provider_redirect_url"),
        result.get("long_url"),
        result.get("link"),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _checkout_event(checkout: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(checkout or {})
    fields = dict(normalized.get("fields") or {}) if isinstance(normalized.get("fields"), dict) else {}
    link = _extract_link(normalized)
    expires_at = str(fields.get("expires_at") or "").strip()
    expiry_source = "checkout_fields" if expires_at else ""
    if link and not expires_at:
        try:
            from core.upi_status import fetch_upi_status

            status = fetch_upi_status(link, timeout=5.0)
            expires_at = str(status.get("expires_at") or "").strip()
            if expires_at:
                fields["expires_at"] = expires_at
                normalized["fields"] = fields
                expiry_source = "stripe_instructions"
        except Exception as exc:
            log(
                f"UPI link expiry probe failed: {type(exc).__name__}: {exc}",
                stage="link_ready",
                level="warning",
            )
    return {
        "checkout": normalized,
        "link": link,
        "expires_at": expires_at,
        "expiry_source": expiry_source or "fallback_5m",
    }


def _validate_foarge_payment_result(
    payment: Any,
    updates: list[dict[str, Any]],
) -> dict[str, Any]:
    success = {"completed", "succeeded", "paid", "payment_verified"}
    if not isinstance(payment, dict):
        raise BridgeProtocolError(
            "Foarge payment result is missing",
            error_code="api_payment_result_missing",
        )
    job_id = str(payment.get("job_id") or payment.get("task_id") or "").strip()
    provider = str(payment.get("provider") or "").strip().lower()
    local_status = str(payment.get("status") or "").strip().lower()
    remote_status = str(payment.get("remote_status") or "").strip().lower()
    if not job_id or provider != "foarge" or local_status != "paid" or remote_status not in success:
        raise BridgeProtocolError(
            "Foarge payment result failed strict validation: "
            f"job_id={job_id!r}, provider={provider!r}, status={local_status!r}, "
            f"remote_status={remote_status!r}",
            error_code="api_payment_result_invalid",
            task=payment,
        )
    callback = next(
        (
            dict(update)
            for update in reversed(updates)
            if str(update.get("job_id") or "").strip() == job_id
            and str(update.get("provider") or "").strip().lower() == "foarge"
            and str(update.get("status") or "").strip().lower() == "paid"
            and str(update.get("remote_status") or "").strip().lower() in success
        ),
        None,
    )
    if callback is None:
        raise BridgeProtocolError(
            "Foarge payment result has no matching paid callback",
            error_code="api_payment_callback_mismatch",
            task=payment,
        )
    return {
        "job_id": job_id,
        "provider": provider,
        "status": local_status,
        "remote_status": remote_status,
        "callback_valid": True,
    }


def _artifact_path(run_item_id: int) -> Path:
    data_root = Path(
        os.getenv("APP_DATA_DIR")
        or (ROOT.parent.parent / "data")
    ).expanduser().resolve()
    folder = data_root / "runtime-artifacts" / str(int(run_item_id))
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "bridge-result.json"


def write_artifact(request: dict[str, Any], payload: dict[str, Any]) -> str:
    run_item_id = int(request.get("run_item_id") or 0)
    if run_item_id <= 0:
        return ""
    target = _artifact_path(run_item_id)
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, target)
    return str(target)


def legacy_runtime_root() -> Path:
    return _artifact_path(1).parents[2] / "legacy" / "turb-gpt-free-register"


def _apply_runtime_env(runtime_env: dict[str, Any]) -> None:
    """Expose the migrated source-project .env to legacy config modules."""

    for key, value in runtime_env.items():
        text = str(value)
        # Windows environment values are capped at 32767 characters. Large
        # pools are bound directly to their config modules further below.
        if len(text) > 32767:
            continue
        try:
            os.environ[str(key)] = text
        except (OSError, ValueError):
            continue


@contextmanager
def legacy_email_pool_lock(runtime: Path, *, timeout: float = 60.0):
    """Serialize pool imports and claims across isolated worker processes."""
    lock_path = runtime / ".run" / "email-pool.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + max(1.0, float(timeout))
    acquired = False
    try:
        while not acquired:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError("legacy email pool lock timed out")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def configure_legacy_runtime(config: dict[str, Any]) -> Path:
    """Redirect every mutable legacy seam outside the read-only vendor tree."""

    runtime = legacy_runtime_root()
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "logs").mkdir(exist_ok=True)
    (runtime / "artifacts" / "headless_failures").mkdir(parents=True, exist_ok=True)
    (runtime / ".run" / "upi_reference").mkdir(parents=True, exist_ok=True)

    from core import db as legacy_db

    path_bindings = {
        "_PROJECT_ROOT": runtime,
        "_DATA_DIR": runtime,
        "_LEGACY_DATA_DIR": runtime / "data",
        "_LOG_DIR": runtime / "logs",
        "_OUTLOOK_JSON": runtime / "用于注册的邮箱.json",
        "_OUTLOOK_TXT": runtime / "用于注册的邮箱.txt",
        "_GENERIC_API_EMAIL_JSON": runtime / "用于注册的API邮箱.json",
        "_GENERIC_API_EMAIL_TXT": runtime / "用于注册的API邮箱.txt",
        "_ACCOUNTS_JSON": runtime / "注册成功的邮箱.json",
        "_ACCOUNTS_TXT": runtime / "注册成功的邮箱.txt",
        "_TOKENS_TXT": runtime / "注册成功的token.txt",
        "_JOBS_JSON": runtime / "注册任务.json",
        "_VIEWER_HTML": runtime / "accounts_viewer.html",
        "_CODEX_DIR": runtime / "codex_accounts",
        "_CODEX_EXPORT_STATE": runtime / "codex_导出状态.json",
        "_DOMAIN_EMAIL_JSON": runtime / "用于注册的域名邮箱.json",
    }
    for key, value in path_bindings.items():
        if hasattr(legacy_db, key):
            setattr(legacy_db, key, value)

    runtime_env: dict[str, Any] = {}
    runtime_env_path = runtime / ".env"
    if runtime_env_path.is_file():
        try:
            from dotenv import dotenv_values

            runtime_env = {
                str(key): value
                for key, value in dotenv_values(runtime_env_path).items()
                if key and value is not None
            }
        except Exception:
            runtime_env = {}

    # Legacy config modules read environment variables while being imported.
    # Apply the migrated runtime values before importing any of those modules.
    _apply_runtime_env(runtime_env)

    import config as legacy_config
    from config import cloakbrowser as cloak_config
    from config import codex as codex_config
    from config import email as email_config
    from config import proxy as proxy_config

    if "cloak_headless" in config:
        cloak_config.CLOAK_HEADLESS = _config_bool(config.get("cloak_headless"))
        legacy_config.CLOAK_HEADLESS = cloak_config.CLOAK_HEADLESS

    email_config.OUTLOOK_ACCOUNTS_FILE = str(path_bindings["_OUTLOOK_TXT"])
    legacy_config.OUTLOOK_ACCOUNTS_FILE = email_config.OUTLOOK_ACCOUNTS_FILE
    email_keys = {
        "legacy_email_source": "EMAIL_SOURCE",
        "legacy_gptmail_api_key": "GPTMAIL_API_KEY",
        "legacy_mailnest_api_key": "MAIL_NEST_API_KEY",
        "legacy_mailnest_project_code": "MAIL_NEST_PROJECT_CODE",
        "legacy_cloudmail_api_base": "CLOUDMAIL_API_BASE",
        "legacy_cloudmail_admin_email": "CLOUDMAIL_ADMIN_EMAIL",
        "legacy_cloudmail_password": "CLOUDMAIL_PASSWORD",
        "legacy_cloudmail_auth_token": "CLOUDMAIL_AUTH_TOKEN",
        "legacy_email_domain": "EMAIL_DOMAIN",
        "legacy_qq_email": "QQ_EMAIL",
        "legacy_qq_imap_password": "QQ_IMAP_PASSWORD",
    }
    original_email_keys = {
        "EMAIL_SOURCE": "EMAIL_SOURCE",
        "GPTMAIL_API_KEY": "GPTMAIL_API_KEY",
        "MAIL_NEST_API_KEY": "MAIL_NEST_API_KEY",
        "MAIL_NEST_PROJECT_CODE": "MAIL_NEST_PROJECT_CODE",
        "CLOUDMAIL_API_BASE": "CLOUDMAIL_API_BASE",
        "CLOUDMAIL_ADMIN_EMAIL": "CLOUDMAIL_ADMIN_EMAIL",
        "CLOUDMAIL_PASSWORD": "CLOUDMAIL_PASSWORD",
        "CLOUDMAIL_AUTH_TOKEN": "CLOUDMAIL_AUTH_TOKEN",
        "EMAIL_DOMAIN": "EMAIL_DOMAIN",
        "QQ_EMAIL": "QQ_EMAIL",
        "QQ_IMAP_PASSWORD": "QQ_IMAP_PASSWORD",
    }
    for source_key, target_key in original_email_keys.items():
        if source_key in runtime_env:
            setattr(email_config, target_key, runtime_env[source_key])
            setattr(legacy_config, target_key, runtime_env[source_key])
    for source_key, target_key in email_keys.items():
        if source_key in config:
            setattr(email_config, target_key, config.get(source_key))
            setattr(legacy_config, target_key, config.get(source_key))
    available_materials = any(
        path_bindings[key].is_file()
        for key in (
            "_OUTLOOK_JSON",
            "_OUTLOOK_TXT",
            "_GENERIC_API_EMAIL_JSON",
            "_GENERIC_API_EMAIL_TXT",
        )
    )
    use_email_service = config.get("legacy_use_email_service")
    if use_email_service is None:
        env_value = str(runtime_env.get("USE_EMAIL_SERVICE") or "").strip().lower()
        use_email_service = (
            env_value in {"1", "true", "yes", "on"}
            if env_value
            else available_materials
        )
    email_config.USE_EMAIL_SERVICE = bool(use_email_service)
    legacy_config.USE_EMAIL_SERVICE = bool(use_email_service)
    outlook_proxy = str(
        config.get("outlook_proxy")
        or config.get("local_proxy")
        or runtime_env.get("OUTLOOK_PROXY")
        or ""
    ).strip()
    email_config.OUTLOOK_PROXY = outlook_proxy
    legacy_config.OUTLOOK_PROXY = outlook_proxy
    sms_proxy = str(
        config.get("sms_proxy")
        or config.get("local_proxy")
        or runtime_env.get("SMS_PROXY")
        or ""
    ).strip()
    codex_config.SMS_PROXY = sms_proxy
    legacy_config.SMS_PROXY = sms_proxy
    sms_keys = {
        "legacy_sms_provider": "SMS_PROVIDER",
        "legacy_sms_api_base": "SMS_API_BASE",
        "legacy_smsbower_api_base": "SMSBOWER_API_BASE",
        "legacy_sms_api_key": "SMS_API_KEY",
        "legacy_sms_country": "SMS_COUNTRY",
        "legacy_sms_service": "SMS_SERVICE",
        "legacy_sms_min_price": "SMS_MIN_PRICE",
        "legacy_sms_max_price": "SMS_MAX_PRICE",
        "legacy_sms_max_retries": "SMS_MAX_RETRIES",
        "legacy_sms_code_wait": "SMS_CODE_WAIT",
        "legacy_sms_poll_interval": "SMS_POLL_INTERVAL",
        "legacy_sms_request_timeout": "SMS_REQUEST_TIMEOUT",
    }
    for source_key, target_key in sms_keys.items():
        if source_key not in config or config.get(source_key) in (None, ""):
            continue
        value = config.get(source_key)
        if target_key in {
            "SMS_MAX_RETRIES",
            "SMS_CODE_WAIT",
            "SMS_POLL_INTERVAL",
        }:
            value = int(value)
        setattr(codex_config, target_key, value)
        setattr(legacy_config, target_key, value)
    if "legacy_sms_country_pool" in config:
        raw_pool = config.get("legacy_sms_country_pool") or []
        if isinstance(raw_pool, str):
            country_pool = [
                value.strip()
                for value in raw_pool.replace(",", "\n").splitlines()
                if value.strip()
            ]
        else:
            country_pool = [
                str(value or "").strip()
                for value in raw_pool
                if str(value or "").strip()
            ]
        codex_config.SMS_COUNTRY_POOL = country_pool
        legacy_config.SMS_COUNTRY_POOL = country_pool
    proxy_config._PROXY_STATE_FILE = runtime / "注册代理状态.json"
    default_proxy_scheme = str(
        config.get("registration_proxy_default_scheme")
        or runtime_env.get("PROXY_POOL_DEFAULT_SCHEME")
        or "http"
    ).strip().lower()
    proxy_config.PROXY_POOL_DEFAULT_SCHEME = default_proxy_scheme
    registration_pool = str(config.get("registration_proxy_pool") or "").strip()
    if not registration_pool:
        registration_pool = str(runtime_env.get("PROXY_POOL") or "").strip()
    if registration_pool:
        try:
            decoded_pool = json.loads(registration_pool)
        except Exception:
            decoded_pool = None
        raw_proxy_items = decoded_pool if isinstance(decoded_pool, list) else registration_pool.splitlines()
        proxy_config.PROXY_POOL = [
            str(line).strip()
            for line in raw_proxy_items
            if str(line).strip() and not str(line).lstrip().startswith("#")
        ]
        proxy_config.PROXY = (
            proxy_config.normalize_proxy_url(proxy_config.PROXY_POOL[0])
            if proxy_config.PROXY_POOL
            else ""
        )
    return runtime


def _apply_codex_sms_safety_defaults(config: dict[str, Any]) -> None:
    """Apply non-routing SMS defaults without changing the configured country pool."""
    from config import codex as codex_config
    import config as legacy_config

    if str(getattr(codex_config, "SMS_PROVIDER", "") or "").strip().lower() != "smsbower":
        return
    if "legacy_sms_max_price" not in config and not str(
        os.environ.get("SMS_MAX_PRICE", "") or ""
    ).strip():
        raw_max = str(getattr(codex_config, "SMS_MAX_PRICE", "") or "").strip()
        try:
            max_price = float(raw_max) if raw_max else 0.0
        except (TypeError, ValueError):
            max_price = 0.0
        if 0 < max_price < 0.20:
            codex_config.SMS_MAX_PRICE = "0.25"
            legacy_config.SMS_MAX_PRICE = "0.25"
            logging.getLogger(__name__).warning(
                "[Codex] legacy SMSBower 价格上限过低，自动提升到 0.25 USD"
            )


def run_upi(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    runtime = configure_legacy_runtime(config)
    from core import upi_core, upi_exe_engine, upi_status, upi_worker

    upi_exe_engine._RUN_ROOT = runtime / ".run" / "upi_reference"
    token = str(data.get("access_token") or "").strip()
    channel = str(config.get("upi_inout_proxy_pool") or "").strip()
    promotion = str(config.get("upi_promotion_proxy_pool") or "").strip()
    local_proxy = str(config.get("local_proxy") or "").strip()
    payload = {
        "account_id": int(data.get("account_id") or 0),
        "access_token": token,
        "local_proxy": local_proxy,
        "checkout_proxy_pool": channel,
        "provider_proxy_pool": channel,
        "promotion_proxy_pool": promotion,
        "reuse_checkout_for_provider": True,
    }

    def extract() -> dict[str, Any]:
        latest_progress: dict[str, Any] = {}

        def progress(stage: str, message: str, data: Any = None) -> None:
            if isinstance(data, dict):
                latest_progress.update(data)
            emit("progress", stage=stage, message=safe_message(message), data=data or {})

        # Keep the source proxy-chain allocator and the source Mode5 state
        # machine intact, while running them in this already-isolated Bridge
        # process so their run directory can be redirected outside vendor/.
        live_status: dict[str, Any] | None = None
        with ExitStack() as stack:
            checkout_pool, promotion_pool, provider_pool = upi_worker._chain_worker_proxy_pools(
                payload,
                stack,
                lambda message: progress("proxy", message),
            )
            result = upi_core.generate_opll_upi_long_link(
                token,
                _first_line(checkout_pool),
                _first_line(promotion_pool),
                _first_line(provider_pool),
                cancel_check=_CANCEL_REQUESTED.is_set,
                progress=progress,
                exit_country="IN",
                promotion_country="BR",
                checkout_country="IN",
                billing_mode="trial",
                checkout_proxy_pool=checkout_pool,
                promotion_proxy_pool=promotion_pool,
                provider_proxy_pool=provider_pool,
            )
            normalized = upi_worker.normalize_result(result)
            normalized.update({key: value for key, value in latest_progress.items() if key not in normalized})
            link = _extract_link(normalized)
            if link:
                status_proxy = upi_exe_engine.normalize_proxy_url(_first_line(checkout_pool))
                try:
                    live_status = upi_status.fetch_upi_status(
                        link,
                        timeout=float(config.get("upi_status_timeout") or 12),
                        proxy=status_proxy,
                    )
                except Exception as exc:
                    log(
                        f"UPI 状态与剩余时长读取失败：{type(exc).__name__}: {exc}",
                        stage="link_status",
                        level="warning",
                    )
        if live_status is not None:
            fields = normalized.get("fields")
            if not isinstance(fields, dict):
                fields = {}
                normalized["fields"] = fields
            if live_status.get("expires_at"):
                fields["expires_at"] = live_status["expires_at"]
                normalized["expires_at"] = live_status["expires_at"]
            normalized["payment_status"] = live_status.get("status") or ""
            normalized["intent_state"] = live_status.get("intent_state") or ""
            normalized["expiry_source"] = (
                "stripe_instructions" if live_status.get("expires_at") else "fallback_5m"
            )
            emit(
                "link_status",
                stage="link_ready",
                status=normalized["payment_status"],
                intent_state=normalized["intent_state"],
                expires_at=fields.get("expires_at") or "",
                message="已读取 Stripe UPI 实时状态与剩余时长",
            )
        return normalized

    payment = dict(config.get("api_payment") or {})
    if payment.get("enabled"):
        records = [
            dict(item)
            for item in payment.get("credentials") or []
            if isinstance(item, dict) and str(item.get("credential") or "").strip()
        ]
        legacy_credential = str(payment.get("credential") or "").strip()
        if not records and legacy_credential:
            records = [{
                "id": "legacy_single",
                "credential": legacy_credential,
                "status": "ready",
                "retry_after_epoch": 0.0,
            }]
        if not records:
            raise ValueError("Foarge API payment is enabled but the CDK pool is empty")
        from core.foarge_client import FoargeClient, FoargeError
        from core.foarge_payment import run_upi_payment

        exhausted_codes = {
            "balance_exhausted", "cdk_exhausted", "credential_exhausted",
            "insufficient_balance", "insufficient_credits", "no_remaining_uses",
            "pbk_exhausted", "quota_exhausted",
        }
        invalid_codes = {"invalid_api_key", "invalid_credential", "invalid_pbk", "not_found"}

        class FoargeCredentialPoolClient:
            def __init__(self) -> None:
                self._client = None
                self.credential_id = ""
                self._deadline = time.monotonic() + min(
                    300.0,
                    max(15.0, float(payment.get("queue_timeout") or 1800)),
                )

            def create_task(self, **kwargs: Any) -> dict[str, Any]:
                last_error = None
                while True:
                    retry_times: list[float] = []
                    recoverable = 0
                    for index, record in enumerate(records, start=1):
                        status = str(record.get("status") or "ready").strip().lower()
                        if status == "invalid":
                            continue
                        recoverable += 1
                        retry_after = float(record.get("retry_after_epoch") or record.get("retry_after") or 0.0)
                        if status == "cooldown" and retry_after > time.time():
                            retry_times.append(retry_after)
                            continue
                        credential_id = str(record.get("id") or f"pool_{index}")
                        client = FoargeClient(
                            str(record.get("credential") or ""),
                            base_url=str(payment.get("base_url") or "https://foarge.com/api/publisher/v1"),
                            timeout=5.0,
                            max_retries=0,
                            local_proxy=local_proxy,
                        )
                        try:
                            task = client.create_task(**kwargs)
                        except FoargeError as exc:
                            code = str(getattr(exc, "error_code", "") or "").strip().lower()
                            status_code = getattr(exc, "status_code", None)
                            if status_code == 402 or code in exhausted_codes:
                                failures = max(0, int(record.get("failure_count") or 0)) + 1
                                delay = min(300.0, 15.0 * (2 ** min(failures - 1, 5)))
                                retry_at = time.time() + delay
                                record.update(status="cooldown", failure_count=failures, retry_after_epoch=retry_at)
                                emit(
                                    "foarge_credential",
                                    stage="api_payment",
                                    credential_id=credential_id,
                                    status="cooldown",
                                    retry_after=retry_at,
                                    error=safe_message(exc),
                                    message=f"Foarge CDK #{index} capacity is cooling down",
                                )
                                last_error = exc
                                retry_times.append(retry_at)
                                continue
                            if status_code in {401, 403, 404} or code in invalid_codes:
                                record["status"] = "invalid"
                                emit(
                                    "foarge_credential",
                                    stage="api_payment",
                                    credential_id=credential_id,
                                    status="invalid",
                                    error=safe_message(exc),
                                    message=f"Foarge CDK #{index} is invalid; switching to the next one",
                                )
                                last_error = exc
                                continue
                            emit(
                                "foarge_credential",
                                stage="api_payment",
                                credential_id=credential_id,
                                status="error",
                                error=safe_message(exc),
                                message=f"Foarge CDK #{index} returned an uncertain error",
                            )
                            raise
                        self._client = client
                        self.credential_id = credential_id
                        record.update(status="ready", failure_count=0, retry_after_epoch=0.0)
                        emit(
                            "foarge_credential",
                            stage="api_payment",
                            credential_id=credential_id,
                            status="ready",
                            selected=True,
                            message=f"Foarge CDK #{index} selected",
                        )
                        return task
                    if recoverable <= 0:
                        if last_error is not None:
                            raise last_error
                        raise ValueError("Foarge CDK pool has no usable credential")
                    if time.monotonic() >= self._deadline:
                        raise ValueError("Foarge CDK capacity release wait timed out")
                    now = time.time()
                    next_retry = min((value for value in retry_times if value > 0), default=now + 0.5)
                    time.sleep(min(1.0, max(0.1, next_retry - now)))

            def __getattr__(self, name: str) -> Any:
                if self._client is None:
                    raise AttributeError(name)
                return getattr(self._client, name)

        captured: dict[str, Any] = {}
        payment_updates: list[dict[str, Any]] = []
        client = FoargeCredentialPoolClient()

        def extract_checkout() -> dict[str, Any]:
            result = extract()
            captured["extraction"] = result
            return result

        def on_payment_update(update: dict[str, Any]) -> None:
            public = dict(update or {})
            if client.credential_id:
                public["credential_id"] = client.credential_id
            payment_updates.append(public)
            del payment_updates[:-50]
            emit("payment", stage="api_payment", update=public)

        def on_checkout(checkout: dict[str, Any]) -> None:
            event = _checkout_event(checkout)
            captured["extraction"] = dict(event["checkout"])
            emit("checkout", stage="link_ready", **event)

        raw_pay_result = run_upi_payment(
            client,
            account_email=str(data.get("email") or ""),
            access_token=token,
            external_ref=str(request.get("run_item_id") or ""),
            extract_checkout=extract_checkout,
            markup_cny=float(payment.get("markup_cny") or 0),
            log=lambda message: log(message, stage="api_payment"),
            on_update=on_payment_update,
            on_checkout=on_checkout,
            poll_interval=float(payment.get("poll_interval") or 10),
            queue_timeout=float(payment.get("queue_timeout") or 1800),
            payment_timeout=max(1.0, float(payment.get("payment_timeout") or 1800)),
            existing_task_id=str(payment.get("existing_task_id") or ""),
            should_cancel=_CANCEL_REQUESTED.is_set,
        )
        if not isinstance(raw_pay_result, dict):
            raise ValueError("Foarge payment returned an invalid result")
        pay_result = dict(raw_pay_result)
        if client.credential_id:
            pay_result["credential_id"] = client.credential_id
        payment_verification = _validate_foarge_payment_result(pay_result, payment_updates)
        extraction = dict(captured.get("extraction") or {})
        return {
            "ok": True,
            "link": _extract_link(extraction),
            "extraction": extraction,
            "payment": pay_result,
            "payment_verification": payment_verification,
        }

    extraction = extract()
    return {"ok": True, "link": _extract_link(extraction), "extraction": extraction}


def run_subscription(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    token = str(data.get("access_token") or "").strip()
    session_token = str(data.get("session_token") or "").strip()
    cookies = str(data.get("cookies") or "").strip()
    channel_proxy = _first_line(str(config.get("upi_inout_proxy_pool") or ""))
    local_proxy = str(config.get("local_proxy") or "").strip()
    chain = None
    request_proxy = channel_proxy or local_proxy
    route = "channel" if channel_proxy else "local" if local_proxy else "direct"
    try:
        if channel_proxy and local_proxy and channel_proxy != local_proxy:
            from core.proxy_chain import LocalProxyChain

            chain = LocalProxyChain(channel_proxy, local_proxy)
            request_proxy = chain.start()
            route = "channel_via_local"
        from core.subscription_status import (
            SubscriptionStatusError,
            probe_trial_eligibility,
            verify_subscription,
        )

        checked = verify_subscription(
            token,
            timeout=float(config.get("subscription_check_timeout") or 25),
            proxy=request_proxy,
            session_token=session_token,
            cookies=cookies,
        )
        try:
            trial = probe_trial_eligibility(
                token,
                timeout=float(config.get("subscription_check_timeout") or 25),
                proxy=request_proxy,
                session_token=session_token,
                cookies=cookies,
            )
        except SubscriptionStatusError as exc:
            # Plan verification remains authoritative when the optional coupon
            # endpoint is blocked or rate-limited.
            trial = {
                "ok": False,
                "eligible": None,
                "state": "",
                "offers": [],
                "probes": [],
                "source": "chatgpt_check_coupon",
                "error_code": exc.error_code,
                "error": str(exc)[:300],
            }
    finally:
        if chain is not None:
            chain.close()
    return {
        "ok": True,
        "subscription": {
            "status": str(checked.get("plan_type") or "unknown").strip().lower(),
            "source": str(checked.get("source") or ""),
            "account_id": str(checked.get("account_id") or ""),
            "active": checked.get("active"),
            "route": route,
            "trial_eligible": trial.get("eligible"),
            "trial_state": str(trial.get("state") or ""),
            "trial_offers": list(trial.get("offers") or []),
            "trial_probe": trial,
        },
    }


def _kakao_proxy_lines(raw_pool: str, kakao_extract) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    for raw in str(raw_pool or "").splitlines():
        proxy = kakao_extract.normalize_proxy_url(raw)
        key = kakao_extract.proxy_chain_key(proxy)
        if proxy and key and key not in seen:
            seen.add(key)
            proxies.append(proxy)
    return proxies


def run_kakao(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise ValueError("Kakao extraction requires an access token")

    os.environ["KAKAO_OUTER_PROXY"] = str(
        config.get("kakao_outer_proxy") or config.get("local_proxy") or "off"
    ).strip()
    os.environ["KAKAO_SEEDS_PER_ROUND"] = str(
        max(1, min(100, int(config.get("kakao_max_attempts") or 5)))
    )
    os.environ["KAKAO_MAX_RETRY"] = "1"
    os.environ["KAKAO_PREFLIGHT_WORKERS"] = str(
        max(1, min(8, int(config.get("kakao_preflight_workers") or 3)))
    )
    os.environ["KAKAO_APPROVE_WORKERS"] = str(
        max(1, min(12, int(config.get("kakao_approve_workers") or 6)))
    )
    os.environ["KAKAO_PAY_TIMEOUT"] = str(
        max(5, min(120, int(config.get("kakao_timeout") or 30)))
    )
    os.environ["KAKAO_POLL_TIMEOUT"] = str(
        max(15, min(300, int(config.get("kakao_poll_timeout") or 45)))
    )

    from core import kakao_extract

    checkout_proxies = _kakao_proxy_lines(
        str(config.get("kakao_kr_proxy_pool") or ""),
        kakao_extract,
    )
    promotion_proxies = _kakao_proxy_lines(
        str(config.get("kakao_vn_proxy_pool") or ""),
        kakao_extract,
    )
    if not checkout_proxies:
        raise ValueError("Kakao KR proxy pool is empty")
    if not promotion_proxies:
        raise ValueError("Kakao VN proxy pool is empty")

    messages: list[str] = []
    captured_links: list[str] = []

    def bridge_log(message: str, prefix: str = "") -> None:
        rendered = safe_message(f"{prefix}{message}")
        messages.append(rendered)
        del messages[:-100]
        lowered = rendered.lower()
        if "预检" in rendered or "/me" in lowered:
            stage = "preflight"
        elif "checkout/update" in lowered or "promotion" in lowered:
            stage = "promotion"
        elif "stripe confirm" in lowered or "payment_method" in lowered:
            stage = "provider"
        elif "approve" in lowered or "redirect" in lowered or "nicepay" in lowered:
            stage = "approval"
        else:
            stage = "checkout"
        emit("progress", stage=stage, message=rendered)

    original_log = kakao_extract.log
    original_save = kakao_extract.save_final_result
    kakao_extract.log = bridge_log
    kakao_extract.save_final_result = lambda final_url: captured_links.append(str(final_url or ""))
    try:
        code = kakao_extract.run_split_proxy_mode(
            token,
            checkout_proxies,
            promotion_proxies,
            stop_event=_CANCEL_REQUESTED,
        )
    finally:
        kakao_extract.log = original_log
        kakao_extract.save_final_result = original_save
    link = next((value.strip() for value in reversed(captured_links) if value.strip()), "")
    if code != 0 or not link:
        detail = next(
            (
                message
                for message in reversed(messages)
                if "失败" in message or "error" in message.lower()
            ),
            messages[-1] if messages else "Kakao/Nicepay extraction failed",
        )
        raise BridgeProtocolError(detail, error_code="kakao_link_failed")
    emit("progress", stage="saving", message="Kakao/Nicepay 跳转链接已提取")
    return {
        "ok": True,
        "link": link,
        "extraction": {
            "provider_redirect_url": link,
            "payment_method": "kakao_pay",
            "checkout_country": "KR",
            "promotion_country": "VN",
        },
    }


def run_ideal(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise ValueError("iDEAL extraction requires an access token")

    from core.ideal_extract import run_ideal_extract

    configured_outer = str(config.get("ideal_outer_proxy") or "").strip()
    if configured_outer.lower() == "auto":
        outer_proxy = str(config.get("local_proxy") or "").strip()
    elif configured_outer.lower() in {"off", "none", "direct"}:
        outer_proxy = ""
    else:
        outer_proxy = configured_outer or str(config.get("local_proxy") or "").strip()

    return run_ideal_extract(
        token=token,
        nl_proxy_pool=str(config.get("ideal_nl_proxy_pool") or ""),
        vn_proxy_pool=str(config.get("ideal_vn_proxy_pool") or ""),
        max_attempts=max(1, min(10, int(config.get("ideal_max_attempts") or 3))),
        timeout=max(60, min(900, int(config.get("ideal_timeout") or 240))),
        approve_workers=max(
            1, min(16, int(config.get("ideal_approve_workers") or 6))
        ),
        approve_attempts=max(
            1, min(32, int(config.get("ideal_approve_attempts") or 8))
        ),
        poll_seconds=max(1, min(300, int(config.get("ideal_poll_seconds") or 40))),
        outer_proxy=outer_proxy,
        run_item_id=int(request.get("run_item_id") or 0),
        progress=lambda stage, message: emit(
            "progress", stage=stage, message=safe_message(message)
        ),
        should_cancel=_CANCEL_REQUESTED.is_set,
    )


def _gcash_proxy_lines(raw_pool: str, gcash_core) -> list[str]:
    proxies: list[str] = []
    seen: set[str] = set()
    for raw in str(raw_pool or "").splitlines():
        proxy = gcash_core.normalize_proxy_url(raw, default_scheme="socks5h")
        if proxy and proxy not in seen:
            seen.add(proxy)
            proxies.append(proxy)
    return proxies


def run_gcash(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise ValueError("GCash extraction requires an access token")

    from core.gcash_source import core as gcash_core

    checkout_proxies = _gcash_proxy_lines(
        str(config.get("gcash_checkout_proxy_pool") or ""),
        gcash_core,
    )
    promotion_proxies = _gcash_proxy_lines(
        str(config.get("gcash_promotion_proxy_pool") or ""),
        gcash_core,
    )
    if not checkout_proxies:
        raise ValueError("GCash PH checkout proxy pool is empty")
    if not promotion_proxies:
        raise ValueError("GCash promotion proxy pool is empty")

    local_proxy = gcash_core.normalize_proxy_url(str(config.get("local_proxy") or ""))
    max_attempts = max(1, min(10, int(config.get("gcash_max_attempts") or 3)))
    chatgpt_cookie = str(data.get("chatgpt_cookie") or "").strip()
    billing_email = str(data.get("email") or "").strip()

    def run_stage(
        role: str,
        proxies: list[str],
        operation,
        *,
        start_index: int = 0,
    ) -> tuple[dict[str, Any], int, int]:
        attempt_limit = min(max_attempts, len(proxies))
        failures: list[str] = []
        for attempt in range(1, attempt_limit + 1):
            if _CANCEL_REQUESTED.is_set():
                raise BridgeProtocolError(
                    "GCash extraction cancelled",
                    error_code="gcash_cancelled",
                )
            proxy_index = (start_index + attempt - 1) % len(proxies)
            emit(
                "progress",
                stage="preflight" if attempt == 1 else "retrying",
                message=(
                    f"GCash {role} proxy attempt {attempt}/{attempt_limit} selected"
                ),
                detail={
                    "attempt": attempt,
                    "max_attempts": attempt_limit,
                    "proxy_role": role,
                    "proxy_index": proxy_index,
                },
            )

            def progress(event: dict[str, Any]) -> None:
                stage = str(event.get("stage_key") or "extracting")
                emit(
                    "progress",
                    stage=stage,
                    message=safe_message(event.get("stage_label") or stage),
                    detail={
                        **dict(event),
                        "attempt": attempt,
                        "max_attempts": attempt_limit,
                        "proxy_role": role,
                        "proxy_index": proxy_index,
                    },
                )

            try:
                effective_proxy = proxies[proxy_index]
                with ExitStack() as proxy_stack:
                    if local_proxy:
                        effective_proxy = proxy_stack.enter_context(
                            gcash_core.ProxyChainServer(
                                local_proxy,
                                effective_proxy,
                            )
                        ).url
                    result = operation(effective_proxy, progress)
                return dict(result or {}), proxy_index, attempt
            except Exception as exc:
                message = safe_message(exc)
                failures.append(message)
                emit(
                    "progress",
                    stage="retrying" if attempt < attempt_limit else "failed",
                    message=(
                        f"GCash {role} proxy attempt {attempt}/{attempt_limit} failed: "
                        f"{message}"
                    ),
                    detail={
                        "attempt": attempt,
                        "max_attempts": attempt_limit,
                        "proxy_role": role,
                        "proxy_index": proxy_index,
                        "error": message,
                    },
                )
        raise BridgeProtocolError(
            failures[-1] if failures else f"GCash {role} stage failed",
            error_code="gcash_link_failed",
            task={
                "stage": role,
                "attempts": attempt_limit,
                "errors": failures[-10:],
            },
        )

    prepared, prepare_proxy_index, prepare_attempts = run_stage(
        "checkout_prepare",
        checkout_proxies,
        lambda proxy, progress: gcash_core.opll_prepare_ph_gcash_checkout(
            token,
            proxy,
            progress_callback=progress,
            billing_email=billing_email,
        ),
    )
    promoted, promotion_proxy_index, promotion_attempts = run_stage(
        "promotion",
        promotion_proxies,
        lambda proxy, progress: gcash_core.opll_apply_ph_gcash_promotion(
            token,
            prepared,
            proxy,
            progress_callback=progress,
            chatgpt_cookie=chatgpt_cookie,
        ),
    )

    def finalize(proxy: str, progress) -> dict[str, Any]:
        result = gcash_core.opll_finalize_ph_gcash_link(
            token,
            promoted,
            proxy,
            progress_callback=progress,
            chatgpt_cookie=chatgpt_cookie,
        )
        if not str(result.get("long_url") or "").strip():
            raise RuntimeError("GCash extraction returned no redirect URL")
        return result

    result, checkout_proxy_index, action_attempts = run_stage(
        "checkout_action",
        checkout_proxies,
        finalize,
        start_index=prepare_proxy_index,
    )
    link = str(result.get("long_url") or "").strip()
    emit(
        "progress",
        stage="saving",
        message="GCash redirect link extracted",
        detail={
            "proxy_role": "checkout_action",
            "proxy_index": checkout_proxy_index,
        },
    )
    return {
        "ok": True,
        "link": link,
        "attempt": max(prepare_attempts, promotion_attempts, action_attempts),
        "max_attempts": max_attempts,
        "checkout_proxy_index": checkout_proxy_index,
        "checkout_prepare_proxy_index": prepare_proxy_index,
        "checkout_action_proxy_index": checkout_proxy_index,
        "promotion_proxy_index": promotion_proxy_index,
        "stage_attempts": {
            "checkout_prepare": prepare_attempts,
            "promotion": promotion_attempts,
            "checkout_action": action_attempts,
        },
        "checkout_id": str(result.get("checkout_id") or ""),
        "verification_url": str(result.get("verification_url") or ""),
        "gcash_redirect_url": str(result.get("gcash_redirect_url") or link),
        "gcash_qr_link": str(result.get("gcash_qr_link") or link),
        "gcash_qr_source": str(result.get("gcash_qr_source") or ""),
        "promotion_zero_verified": bool(result.get("promotion_zero_verified")),
        "gcash_requires_browser_confirm": bool(
            result.get("gcash_requires_browser_confirm")
        ),
        "extraction": result,
    }


@contextmanager
def _gcash_request_proxy(
    registration_proxy: str,
    roxy_config: Any,
    *,
    local_proxy: str = "",
):
    """Route request-side checks through the same local chain as registration."""

    proxy_chain = None
    request_proxy = registration_proxy
    try:
        clash_proxy = str(
            getattr(roxy_config, "ROXY_PROXY_CHAIN_CLASH_URL", "") or local_proxy or ""
        ).strip()
        if (
            bool(getattr(roxy_config, "ROXY_PROXY_CHAIN_ENABLED", False))
            or bool(local_proxy)
        ) and clash_proxy and clash_proxy != registration_proxy:
            from core.proxy_chain import BrowserProxyChain

            proxy_chain = BrowserProxyChain(
                upstream_proxy=registration_proxy,
                clash_proxy=clash_proxy,
            )
            request_proxy = proxy_chain.start()
        yield request_proxy
    finally:
        if proxy_chain is not None:
            proxy_chain.close()


class _GcashRequestProxyRouter:
    """Lazily bind request checks to the active registration proxy."""

    def __init__(
        self,
        registration_proxies: list[str],
        roxy_config: Any,
        *,
        local_proxy: str = "",
    ) -> None:
        self.registration_proxies = list(registration_proxies)
        self.roxy_config = roxy_config
        self.local_proxy = str(local_proxy or "").strip()
        self._stack = ExitStack()
        self._request_proxies: dict[int, str] = {}
        self._index = 0
        self._next_index = 1

    def __enter__(self):
        self.select(self.registration_proxies[0])
        return self

    def __exit__(self, *exc_info) -> None:
        self._stack.__exit__(*exc_info)

    def select(self, registration_proxy: str) -> str:
        try:
            index = self.registration_proxies.index(registration_proxy)
        except ValueError as exc:
            raise ValueError("GCash registration proxy is outside the reserved window") from exc
        self._next_index = max(self._next_index, index + 1)
        if index not in self._request_proxies:
            self._request_proxies[index] = self._stack.enter_context(
                _gcash_request_proxy(
                    self.registration_proxies[index],
                    self.roxy_config,
                    local_proxy=self.local_proxy,
                )
            )
        self._index = index
        return self._request_proxies[index]

    def current(self) -> str:
        return self._request_proxies[self._index]

    def rotate(self) -> str | None:
        while self._next_index < len(self.registration_proxies):
            next_index = self._next_index
            self._next_index += 1
            try:
                return self.select(self.registration_proxies[next_index])
            except Exception:
                continue
        return None


def run_gcash_browser_login(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    from config import roxybrowser as roxy_config

    _configure_roxy_registration(config, roxy_config)

    email = str(data.get("email") or "").strip()
    old_token = str(data.get("access_token") or "").strip()
    password = str(data.get("password") or "").strip()
    totp_secret = str(data.get("totp_secret") or "").strip()
    registration_proxy = str(data.get("registration_proxy") or "").strip()
    if not all((email, old_token, registration_proxy)):
        raise ValueError("GCash browser login requires email, AT, and registration proxy")

    from core import gcash_browser_checkout

    mailbox = dict(data.get("mailbox") or {})
    otp_provider = _explicit_mailbox_otp_provider(mailbox, email)
    if (
        str(mailbox.get("source") or "").strip().lower() == "icloud"
        and otp_provider is None
        and not (password and totp_secret)
    ):
        raise ValueError("iCloud 账号缺少取件密钥，无法完成 GCash Roxy 登录")

    def progress(stage: str, message: str, detail: dict[str, Any]) -> None:
        emit(
            "progress",
            stage=str(stage or "gcash_browser_login"),
            message=safe_message(message),
            detail=dict(detail or {}),
        )

    with _gcash_request_proxy(
        registration_proxy,
        roxy_config,
        local_proxy=str(config.get("local_proxy") or "").strip(),
    ) as request_proxy:
        result = gcash_browser_checkout.run_gcash_browser_login(
            email=email,
            old_access_token=old_token,
            registration_proxy=registration_proxy,
            request_proxy=request_proxy,
            saved_session=str(data.get("session") or ""),
            saved_session_token=str(data.get("session_token") or ""),
            saved_cookies=str(data.get("cookies") or ""),
            saved_storage_state=data.get("storage_state") or {},
            expected_account_id=str(data.get("expected_account_id") or ""),
            password=password,
            totp_secret=totp_secret,
            saved_session_timeout=float(
                config.get("gcash_saved_session_restore_timeout") or 25
            ),
            session_timeout=float(config.get("gcash_session_refresh_timeout") or 180),
            headless=_config_bool(
                data.get("headless", config.get("gcash_browser_headless", True))
            ),
            otp_provider=otp_provider,
            progress=progress,
            should_cancel=_CANCEL_REQUESTED.is_set,
        )
    return {"ok": True, "gcash_browser_login": result}


def run_gcash_browser_checkout(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    from config import roxybrowser as roxy_config

    _configure_roxy_registration(config, roxy_config)

    email = str(data.get("email") or "").strip()
    old_token = str(data.get("access_token") or "").strip()
    password = str(data.get("password") or "").strip()
    totp_secret = str(data.get("totp_secret") or "").strip()
    checkout_url = str(data.get("checkout_url") or "").strip()
    registration_proxy = str(data.get("registration_proxy") or "").strip()
    raw_registration_proxies = data.get("registration_proxies")
    if isinstance(raw_registration_proxies, list):
        configured_registration_proxies = [
            str(value or "").strip() for value in raw_registration_proxies
        ]
    else:
        configured_registration_proxies = str(
            raw_registration_proxies
            or config.get("registration_proxy_pool")
            or ""
        ).splitlines()
    registration_proxies: list[str] = []
    for candidate in [registration_proxy, *configured_registration_proxies]:
        candidate = str(candidate or "").strip()
        if candidate and candidate not in registration_proxies:
            registration_proxies.append(candidate)
    screenshot_path = str(data.get("screenshot_path") or "").strip()
    profile_id = str(data.get("profile_id") or "").strip()
    browser_connection = dict(data.get("browser_connection") or {})
    if not all((email, old_token, checkout_url, registration_proxy, screenshot_path)):
        raise ValueError(
            "GCash browser checkout requires email, AT, link, registration proxy, and screenshot path"
        )

    from core import gcash_browser_checkout

    mailbox = dict(data.get("mailbox") or {})
    otp_provider = _explicit_mailbox_otp_provider(mailbox, email)
    if (
        str(mailbox.get("source") or "").strip().lower() == "icloud"
        and otp_provider is None
        and not (password and totp_secret)
    ):
        raise ValueError("iCloud 账号缺少取件密钥，无法完成 GCash Roxy 登录")

    def progress(stage: str, message: str, detail: dict[str, Any]) -> None:
        emit(
            "progress",
            stage=str(stage or "gcash_browser_login"),
            message=safe_message(message),
            detail=dict(detail or {}),
        )

    with _GcashRequestProxyRouter(
        registration_proxies,
        roxy_config,
        local_proxy=str(config.get("local_proxy") or "").strip(),
    ) as request_router:
        result = gcash_browser_checkout.run_gcash_browser_checkout(
            email=email,
            old_access_token=old_token,
            checkout_url=checkout_url,
            registration_proxy=registration_proxy,
            registration_proxies=registration_proxies,
            request_proxy=request_router.current(),
            request_proxy_getter=request_router.current,
            rotate_request_proxy=request_router.rotate,
            select_request_proxy=request_router.select,
            screenshot_path=screenshot_path,
            profile_id=profile_id,
            browser_connection=browser_connection,
            saved_session=str(data.get("session") or ""),
            saved_session_token=str(data.get("session_token") or ""),
            saved_cookies=str(data.get("cookies") or ""),
            saved_storage_state=data.get("storage_state") or {},
            expected_account_id=str(data.get("expected_account_id") or ""),
            password=password,
            totp_secret=totp_secret,
            saved_session_timeout=float(
                config.get("gcash_saved_session_restore_timeout") or 25
            ),
            poll_interval=float(config.get("gcash_at_poll_interval") or 10),
            payment_timeout=float(config.get("gcash_payment_timeout") or 3600),
            qr_timeout=float(config.get("gcash_qr_page_timeout") or 120),
            session_timeout=float(config.get("gcash_session_refresh_timeout") or 180),
            plus_timeout=float(config.get("gcash_plus_verify_timeout") or 180),
            headless=_config_bool(
                data.get("headless", config.get("gcash_browser_headless", True))
            ),
            otp_provider=otp_provider,
            progress=progress,
            should_cancel=_CANCEL_REQUESTED.is_set,
        )
    return {"ok": True, "gcash_browser": result}


def run_gcash_browser_cleanup(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    profile_id = str(data.get("profile_id") or "").strip()
    if not profile_id:
        return {"ok": True, "cleaned": False}
    configure_legacy_runtime(config)
    from config import roxybrowser as roxy_config
    from core.roxybrowser_client import RoxyBrowserClient

    _configure_roxy_registration(config, roxy_config)
    client = RoxyBrowserClient()
    client.close_profile(profile_id)
    client.delete_profile(profile_id)
    return {"ok": True, "cleaned": True, "profile_id": profile_id}


def run_gcash_show_browser(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    profile_id = str(data.get("profile_id") or "").strip()
    if not profile_id:
        raise ValueError("GCash show-browser requires a Roxy profile id")
    configure_legacy_runtime(config)
    from config import roxybrowser as roxy_config
    from core.roxybrowser_client import RoxyBrowserClient

    _configure_roxy_registration(config, roxy_config)
    opened = RoxyBrowserClient().reopen_profile(profile_id, headless=False)
    return {"ok": True, "profile_id": str(opened.profile_id or profile_id)}


def run_paypal(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise ValueError("PayPal extraction requires an access token")

    from core.paypal_extract import run_paypal_extract

    return run_paypal_extract(
        token=token,
        main_proxy_pool=str(config.get("paypal_main_proxy_pool") or ""),
        promotion_proxy_pool=str(config.get("paypal_promotion_proxy_pool") or ""),
        max_attempts=max(1, min(500, int(config.get("paypal_max_attempts") or 100))),
        billing_country=str(config.get("paypal_billing_country") or "JP"),
        payment_locale=str(config.get("paypal_payment_locale") or "en"),
        billing_email=str(config.get("paypal_billing_email") or ""),
        chatgpt_cookie=str(config.get("paypal_chatgpt_cookie") or ""),
        extraction_mode=str(config.get("paypal_extraction_mode") or "auto"),
        oai_chain_status=str(data.get("oai_chain_status") or "unverified"),
        outer_proxy=str(
            config.get("paypal_outer_proxy") or config.get("local_proxy") or ""
        ).strip(),
        run_item_id=int(request.get("run_item_id") or 0),
        progress=lambda stage, message: emit(
            "progress", stage=stage, message=safe_message(message)
        ),
        should_cancel=_CANCEL_REQUESTED.is_set,
    )


def run_kakao_subscription_cancel(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    token = str(data.get("access_token") or "").strip()
    if not token:
        raise ValueError("Subscription cancellation requires an access token")

    from core import kakao_extract
    from core.subscription_status import cancel_subscription

    registration_proxies = _kakao_proxy_lines(
        str(config.get("registration_proxy_pool") or ""),
        kakao_extract,
    )
    if not registration_proxies:
        raise ValueError(
            "Subscription cancellation requires a registration proxy; local/direct IP is forbidden"
        )
    upstream_proxy = registration_proxies[0]
    local_proxy = str(config.get("local_proxy") or "").strip()
    bridge_server = None
    request_proxy = upstream_proxy
    route = "registration_proxy"
    try:
        if upstream_proxy and local_proxy and upstream_proxy != local_proxy:
            bridge_server, request_proxy = kakao_extract.start_chained_proxy_bridge(
                upstream_proxy,
                local_proxy,
            )
            route = "registration_proxy_via_local"
        result = cancel_subscription(
            token,
            account_id=str(data.get("account_id") or ""),
            session_token=str(data.get("session_token") or ""),
            timeout=float(config.get("subscription_cancel_timeout") or 25),
            proxy=request_proxy,
        )
    finally:
        kakao_extract.close_proxy_bridge(bridge_server)
    after = dict(result.get("after") or {})
    return {
        "ok": bool(result.get("ok")),
        "already_cancelled": bool(result.get("already_cancelled")),
        "route": route,
        "returned_amount": result.get("returned_amount"),
        "subscription": {
            "plan_type": str(after.get("plan_type") or ""),
            "active_until": after.get("active_until"),
            "will_renew": after.get("will_renew"),
            "cancellation_outcome": after.get("cancellation_outcome"),
            "billing_currency": after.get("billing_currency"),
        },
    }


def _public_foarge_payload(value: Any) -> Any:
    public_keys = {
        "ok",
        "data",
        "publisher",
        "capacity",
        "id",
        "publisher_id",
        "email",
        "name",
        "status",
        "payment_method",
        "available",
        "available_slots",
        "remaining",
        "limit",
        "total",
        "used",
        "queued",
        "active",
        "active_tasks",
        "in_flight",
        "max_in_flight",
        "balance",
        "credits",
        "currency",
        "message",
    }
    if isinstance(value, dict):
        return {
            str(key): _public_foarge_payload(item)
            for key, item in value.items()
            if str(key).strip().lower() in public_keys
        }
    if isinstance(value, list):
        return [_public_foarge_payload(item) for item in value]
    if isinstance(value, str):
        return value[:1000]
    return value


def _uniform_proxy_sample(proxies: list[str], sample_size: int) -> list[tuple[int, str]]:
    total = len(proxies)
    size = max(1, min(int(sample_size or 1), 10))
    if total <= size:
        return list(enumerate(proxies))
    if size == 1:
        return [(0, proxies[0])]
    indexes = [
        round(position * (total - 1) / (size - 1))
        for position in range(size)
    ]
    return [(index, proxies[index]) for index in indexes]


def run_upi_proxy_test(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    kind = str(data.get("kind") or "upi").strip().lower()
    if kind not in {"upi", "registration", "inout", "promotion", "kakao"}:
        raise ValueError("proxy test kind must be registration, inout, promotion, upi, or kakao")
    raw_pool = str(data.get("proxy_pool") or "").strip()
    if not raw_pool:
        raise ValueError(f"{kind} proxy pool is empty")
    local_proxy = str(data.get("local_proxy") or config.get("local_proxy") or "").strip()
    sample_size = max(1, min(int(data.get("sample_size") or 10), 10))
    from core.pix_trial import parse_proxy_pool, probe_proxy, proxy_label

    registration_kind = kind in {"registration", "kakao"}
    role = "channel" if kind == "upi" else kind

    def route_name() -> str:
        return f"{role}_via_local" if local_proxy else role

    if registration_kind:
        proxies = parse_proxy_pool(raw_pool)
    else:
        from core.upi_proxy import UpiProxyChainServer, infer_country, parse_proxy_lines, relay_alias

        proxies = parse_proxy_lines(raw_pool)
    if not proxies:
        raise ValueError(f"{kind} proxy pool has no usable records")
    pool_total = len(proxies)
    selected = _uniform_proxy_sample(proxies, sample_size)

    def probe_one(source_index: int, upstream_proxy: str) -> dict[str, Any]:
        started = time.monotonic()
        if registration_kind:
            result = probe_proxy(upstream_proxy, local_proxy=local_proxy, timeout=12.0)
            return {
                "index": source_index + 1,
                "route": route_name(),
                **dict(result or {}),
                "host": proxy_label(upstream_proxy),
                "upstream": proxy_label(upstream_proxy),
            }
        if not local_proxy:
            result = probe_proxy(upstream_proxy, timeout=12.0)
            return {
                "index": source_index + 1,
                "route": route_name(),
                **dict(result or {}),
                "host": proxy_label(upstream_proxy),
                "upstream": proxy_label(upstream_proxy),
            }
        try:
            with UpiProxyChainServer(local_proxy, upstream_proxy) as chain:
                chained_proxy = relay_alias(
                    chain.url or local_proxy,
                    infer_country(upstream_proxy, "BR" if kind == "promotion" else "IN"),
                )
                result = probe_proxy(chained_proxy, timeout=12.0)
        except Exception:
            result = {
                "ok": False,
                "status_code": None,
                "ip": "",
                "country": "",
                "latency_ms": int((time.monotonic() - started) * 1000),
                "error": "代理链测试失败",
            }
        return {
            "index": source_index + 1,
            "route": route_name(),
            **dict(result or {}),
            "host": proxy_label(upstream_proxy),
            "upstream": proxy_label(upstream_proxy),
        }

    results: list[dict[str, Any] | None] = [None] * len(selected)
    worker_count = min(5, len(selected))
    with ThreadPoolExecutor(max_workers=max(1, worker_count), thread_name_prefix="upi-probe") as pool:
        futures = {
            pool.submit(probe_one, source_index, proxy): (slot, source_index, proxy)
            for slot, (source_index, proxy) in enumerate(selected)
        }
        for future in as_completed(futures):
            slot, source_index, upstream_proxy = futures[future]
            try:
                results[slot] = future.result()
            except Exception:
                results[slot] = {
                    "index": source_index + 1,
                    "route": route_name(),
                    "host": proxy_label(upstream_proxy),
                    "upstream": proxy_label(upstream_proxy),
                    "ok": False,
                    "status_code": None,
                    "ip": "",
                    "country": "",
                    "latency_ms": None,
                    "error": "代理测试失败",
                }
    items = [item for item in results if item is not None]
    success_count = sum(1 for item in items if item.get("ok"))
    return {
        "ok": success_count == len(items),
        "kind": kind,
        "route": route_name(),
        "pool_total": pool_total,
        "total": len(items),
        "success_count": success_count,
        "failure_count": len(items) - success_count,
        "results": items,
    }


def run_upi_foarge_test(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    credential = str(data.get("credential") or "").strip()
    if not credential:
        raise ValueError("Foarge credential is empty")
    from core.foarge_client import FoargeClient

    client = FoargeClient(
        credential,
        base_url=str(data.get("base_url") or "https://foarge.com/api/publisher/v1"),
        timeout=5.0,
        max_retries=0,
        local_proxy=str(data.get("local_proxy") or config.get("local_proxy") or "").strip(),
    )
    publisher = _public_foarge_payload(client.get_me())
    capacity = _public_foarge_payload(client.get_capacity())
    return {
        "ok": True,
        "provider": "foarge",
        "publisher": publisher,
        "capacity": capacity,
    }


def run_upi_payment_status(request: dict[str, Any]) -> dict[str, Any]:
    """Read one existing Foarge task without creating or resubmitting payment."""
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    payment = dict(config.get("api_payment") or {})
    credential = str(payment.get("credential") or "").strip()
    task_id = str(data.get("task_id") or payment.get("existing_task_id") or "").strip()
    if not credential:
        raise ValueError("Foarge API payment credential is empty")
    if not task_id:
        raise ValueError("Foarge payment task id is empty")

    from core.foarge_client import FoargeClient
    from core.foarge_payment import account_payment_status, payment_link_expiry

    client = FoargeClient(
        credential,
        base_url=str(payment.get("base_url") or "https://foarge.com/api/publisher/v1"),
        timeout=float(payment.get("status_timeout") or 15.0),
        local_proxy=str(config.get("local_proxy") or "").strip(),
    )
    task = client.get_task(task_id)
    remote_status = str(task.get("status") or "unknown").strip().lower()
    local_status = account_payment_status(
        task,
        expires_at=data.get("link_expires_at") or "",
    )
    return {
        "payment": {
            "job_id": str(task.get("task_id") or task.get("id") or task_id),
            "provider": "foarge",
            "status": local_status,
            "remote_status": remote_status,
            "message": str(task.get("message") or task.get("hint") or ""),
            "link_expires_at": payment_link_expiry(
                task,
                data.get("link_expires_at") or "",
            ),
        },
        "task": _public_foarge_payload(task),
    }


def run_pix(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    token = str(data.get("access_token") or "").strip()
    mode = str(config.get("pix_extract_mode") or "local").strip().lower()
    if mode == "cdk_api":
        from core.pix_cdk import run_extraction

        result = run_extraction(
            token,
            str(config.get("extraction_cdk") or ""),
            api_base=str(config.get("pix_cdk_api_base") or "https://pix.olimap.top"),
            request_timeout=float(config.get("pix_cdk_request_timeout") or 30),
            job_timeout=float(config.get("pix_cdk_job_timeout") or 300),
            poll_interval=float(config.get("pix_cdk_poll_interval") or 1.5),
            log=lambda message: log(message, stage="pix_cdk"),
            on_update=lambda update: emit("progress", stage="pix_cdk", data=update),
        )
    else:
        from core.pix_trial import PixJobConfig, generate_pix_trial

        result = generate_pix_trial(
            PixJobConfig(
                access_token=token,
                local_proxy=str(config.get("local_proxy") or ""),
                proxy_pool=str(config.get("pix_proxy_pool") or ""),
                max_attempts=int(config.get("max_attempts") or config.get("pix_max_attempts") or 5),
            ),
            log=lambda message: log(message, stage="pix"),
        )
    return {"ok": True, "link": _extract_link(result), "extraction": result}


def _normalized_registration_driver(config: dict[str, Any]) -> str:
    driver = str(config.get("registration_driver") or "headless").strip().lower()
    if driver in {"headless", "headless_login", "low_traffic", "low-traffic", "camoufox"}:
        return "headless"
    if driver in {"roxy", "roxybrowser", "fingerprint", "browser"}:
        return "roxy"
    if driver in {"cloak", "cloakbrowser"}:
        return "cloak"
    raise ValueError(f"不支持的注册方式: {driver or '-'}")


def _resolve_registration_identity(name: str, birthday: str) -> tuple[str, str]:
    """Fill missing profile fields once so every registration uses an independent identity."""
    from core.profile_utils import generate_random_birthday, generate_random_display_name

    resolved_name = str(name or "").strip()
    resolved_birthday = str(birthday or "").strip()
    if not resolved_name:
        resolved_name = generate_random_display_name()
    if not resolved_birthday:
        resolved_birthday = generate_random_birthday(min_age=21, max_age=55)
    return resolved_name, resolved_birthday


def _config_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _configure_roxy_registration(config: dict[str, Any], roxy_config: Any) -> None:
    string_settings = {
        "roxy_api_base": "ROXY_API_BASE",
        "roxy_api_token": "ROXY_API_TOKEN",
        "roxy_chromedriver_path": "ROXY_CHROMEDRIVER_PATH",
        "roxy_profile_id": "ROXY_PROFILE_ID",
        "roxy_workspace_id": "ROXY_WORKSPACE_ID",
        "roxy_project_id": "ROXY_PROJECT_ID",
        "roxy_default_os": "ROXY_DEFAULT_OS",
        "roxy_default_os_version": "ROXY_DEFAULT_OS_VERSION",
        "roxy_proxy_check_channel": "ROXY_PROXY_CHECK_CHANNEL",
        "roxy_proxy_exit_check_url": "ROXY_PROXY_EXIT_CHECK_URL",
    }
    for source_key, target_key in string_settings.items():
        value = str(config.get(source_key) or "").strip()
        if value:
            setattr(roxy_config, target_key, value)

    # Set this on every invocation because the imported config module is
    # process-global and is reused across workbench tasks.
    roxy_config.ROXY_LOW_TRAFFIC = _config_bool(config.get("low_traffic", True))
    roxy_config.ROXY_STATIC_CACHE = _config_bool(config.get("static_cache", True))
    roxy_config.ROXY_VERIFY_PROXY_EXIT = _config_bool(
        config.get("roxy_verify_proxy_exit", False)
    )
    roxy_config.ROXY_SIGNUP_ENTRY_MODE = str(
        config.get("roxy_signup_entry_mode") or "k12_bootstrap"
    ).strip().lower()
    bool_settings = {
        "roxy_one_profile_per_account": "ROXY_ONE_PROFILE_PER_ACCOUNT",
        "roxy_delete_profile_after_run": "ROXY_DELETE_PROFILE_AFTER_RUN",
        "roxy_keep_browser_open": "ROXY_KEEP_BROWSER_OPEN",
        "roxy_use_k12_otp_prelude": "ROXY_USE_K12_OTP_PRELUDE",
        "roxy_create_use_proxy_pool": "ROXY_CREATE_USE_PROXY_POOL",
        "roxy_refresh_system_fallback": "ROXY_REFRESH_SYSTEM_FALLBACK",
        "roxy_proxy_chain_enabled": "ROXY_PROXY_CHAIN_ENABLED",
    }
    for source_key, target_key in bool_settings.items():
        if source_key in config:
            setattr(roxy_config, target_key, _config_bool(config.get(source_key)))
    if not (ROOT / "core" / "k12_auto_registration.py").is_file():
        if bool(getattr(roxy_config, "ROXY_USE_K12_OTP_PRELUDE", False)):
            logging.getLogger(__name__).warning(
                "Roxy K12 OTP 前置依赖未安装，已回退为纯 Roxy 邮箱注册流程"
            )
        roxy_config.ROXY_USE_K12_OTP_PRELUDE = False

    int_settings = {
        "roxy_selenium_timeout": "ROXY_SELENIUM_TIMEOUT",
        "roxy_api_retries": "ROXY_API_RETRIES",
        "roxy_create_wait_timeout": "ROXY_CREATE_WAIT_TIMEOUT",
        "roxy_create_retry_delay": "ROXY_CREATE_RETRY_DELAY",
        "roxy_challenge_wait_seconds": "ROXY_CHALLENGE_WAIT_SECONDS",
        "roxy_challenge_max_profile_attempts": "ROXY_CHALLENGE_MAX_PROFILE_ATTEMPTS",
        "roxy_proxy_cooldown_seconds": "ROXY_PROXY_COOLDOWN_SECONDS",
        "roxy_proxy_preflight_timeout": "ROXY_PROXY_PREFLIGHT_TIMEOUT",
        "roxy_signin_cf_retries": "ROXY_SIGNIN_CF_RETRIES",
        "roxy_signin_cf_retry_delay": "ROXY_SIGNIN_CF_RETRY_DELAY",
    }
    for source_key, target_key in int_settings.items():
        if config.get(source_key) not in (None, ""):
            minimum = 0 if target_key == "ROXY_PROXY_COOLDOWN_SECONDS" else 1
            setattr(roxy_config, target_key, max(minimum, int(config[source_key])))

    create_payload = config.get("roxy_profile_create_payload")
    if isinstance(create_payload, dict):
        roxy_config.ROXY_PROFILE_CREATE_PAYLOAD = dict(create_payload)
    # GCash has its own browser visibility switch.  The generic ``headless``
    # setting is also present in the shared workbench defaults, so reading it
    # unconditionally here used to override ``gcash_browser_headless=False``
    # before the Roxy helpers (window centering and fallback opens) ran.
    headless_value = config.get("headless", False)
    if "gcash_browser_headless" in config:
        headless_value = config.get("gcash_browser_headless")
    roxy_config.ROXY_OPEN_HEADLESS = _config_bool(headless_value)
    local_proxy = str(config.get("local_proxy") or "").strip()
    if local_proxy:
        roxy_config.ROXY_PROXY_CHAIN_CLASH_URL = local_proxy
        # Roxy profiles own their proxy route.  ``local_proxy`` is a shared
        # workbench route used by other drivers and must not implicitly turn
        # on a second local hop for Roxy.  Keep an explicit flag for legacy
        # callers that deliberately opt into the chain.
        if "roxy_proxy_chain_enabled" not in config:
            roxy_config.ROXY_PROXY_CHAIN_ENABLED = False
    elif "roxy_proxy_chain_enabled" not in config:
        # Config modules are process-global and reused by later registrations;
        # do not leak an earlier task's local chain into a task with no route.
        roxy_config.ROXY_PROXY_CHAIN_ENABLED = False


def _configure_cloak_registration(config: dict[str, Any], cloak_config: Any) -> None:
    string_settings = {
        "cloak_license_key": "CLOAK_LICENSE_KEY",
        "cloak_user_data_dir": "CLOAK_USER_DATA_DIR",
        "cloak_proxy_chain_clash_url": "CLOAK_PROXY_CHAIN_CLASH_URL",
    }
    for source_key, target_key in string_settings.items():
        value = str(config.get(source_key) or "").strip()
        if value:
            setattr(cloak_config, target_key, value)

    random_fingerprint = _config_bool(config.get("cloak_random_fingerprint", True))
    if random_fingerprint:
        cloak_config.CLOAK_FINGERPRINT_SEED = ""
        cloak_config.CLOAK_USER_DATA_DIR = ""
        cloak_config.CLOAK_EXTRA_ARGS = [
            value
            for value in list(getattr(cloak_config, "CLOAK_EXTRA_ARGS", []) or [])
            if not str(value).strip().lower().startswith("--fingerprint=")
        ]
    else:
        cloak_config.CLOAK_FINGERPRINT_SEED = str(
            config.get("cloak_fingerprint_seed") or ""
        ).strip()

    geoip = _config_bool(config.get("cloak_geoip", True))
    if geoip:
        cloak_config.CLOAK_LOCALE = ""
        cloak_config.CLOAK_TIMEZONE = ""
    else:
        for source_key, target_key in {
            "cloak_locale": "CLOAK_LOCALE",
            "cloak_timezone": "CLOAK_TIMEZONE",
        }.items():
            if source_key in config:
                setattr(cloak_config, target_key, str(config.get(source_key) or "").strip())

    bool_settings = {
        "cloak_humanize": "CLOAK_HUMANIZE",
        "cloak_geoip": "CLOAK_GEOIP",
        "cloak_use_proxy": "CLOAK_USE_PROXY",
        "cloak_proxy_chain_enabled": "CLOAK_PROXY_CHAIN_ENABLED",
        "cloak_keep_browser_open": "CLOAK_KEEP_BROWSER_OPEN",
    }
    for source_key, target_key in bool_settings.items():
        if source_key in config:
            setattr(cloak_config, target_key, _config_bool(config.get(source_key)))

    if config.get("cloak_selenium_timeout") not in (None, ""):
        cloak_config.CLOAK_SELENIUM_TIMEOUT = max(1, int(config["cloak_selenium_timeout"]))
    cloak_config.CLOAK_HEADLESS = _config_bool(
        config.get("cloak_headless", config.get("headless", False))
    )
    local_proxy = str(config.get("local_proxy") or "").strip()
    if local_proxy:
        cloak_config.CLOAK_PROXY_CHAIN_CLASH_URL = local_proxy


@contextmanager
def _forward_legacy_logging(stage: str):
    handler = _BridgeLoggingHandler(stage=stage)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    root_logger.addHandler(handler)
    if previous_level > logging.INFO:
        root_logger.setLevel(logging.INFO)
    try:
        yield
    finally:
        root_logger.removeHandler(handler)
        root_logger.setLevel(previous_level)


def run_register(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    registration_driver = _normalized_registration_driver(config)
    preparing_messages = {
        "headless": "正在准备省流无头注册环境",
        "roxy": "正在准备 Roxy 指纹注册环境",
        "cloak": "正在准备 Cloak 随机指纹注册环境",
    }
    emit(
        "progress",
        stage="registration_preparing",
        message=preparing_messages[registration_driver],
        data={"registration_driver": registration_driver},
    )
    runtime = configure_legacy_runtime(config)
    from core import headless_registration
    from config import email as email_config
    from config import twofa as twofa_config

    if registration_driver == "roxy":
        twofa_config.ENABLE_2FA = _config_bool(config.get("enable_2fa", True))

    # Proxy quality probing performs an external Roxy/roxynet request for
    # every candidate and is therefore opt-in. Normal registration should use
    # the existing proxy allocator without spending provider traffic on probes.
    # Probe a small number of candidates with Roxy's own proxy detector when
    # the workbench profile enables the quality check. The Roxy detector is
    # authoritative for this provider; public IP-check URLs may reject valid
    # gateways.
    quality_check_enabled = _config_bool(
        config.get("registration_proxy_quality_check", False)
    )

    # Fingerprint registration must always use an explicitly configured
    # registration proxy pool.  Do this check before claiming mailbox
    # material or creating a Roxy profile so an empty pool can never fall
    # through to BrowserSession's direct-connect behavior.
    if registration_driver == "roxy":
        configured_pool = str(config.get("registration_proxy_pool") or "").strip()
        explicit_proxy = str(data.get("proxy") or "").strip()
        from config import proxy as registration_proxy_config
        if not configured_pool and not explicit_proxy and not any(
            str(value or "").strip()
            for value in (getattr(registration_proxy_config, "PROXY_POOL", []) or [])
        ):
            raise RuntimeError("Roxy 注册必须配置 registration_proxy_pool，已禁止本地 IP 直连")

    roxy_registration = None
    cloak_registration = None
    if registration_driver == "roxy":
        from config import roxybrowser as roxy_config
        from core import roxy_registration as source_roxy_registration

        _configure_roxy_registration(config, roxy_config)
        roxy_registration = source_roxy_registration
    elif registration_driver == "cloak":
        from config import cloakbrowser as cloak_config
        from core import cloakbrowser_registration as source_cloak_registration

        _configure_cloak_registration(config, cloak_config)
        cloak_registration = source_cloak_registration

    _install_icloud_mailbox_adapter()

    captured: dict[str, Any] = {}
    captured_session: dict[str, Any] = {}
    active_reporter: _RegistrationProgress | None = None

    original_browser_session = headless_registration._browser_session

    def capture_browser_session(*args: Any, **kwargs: Any):
        session_payload, session_page = original_browser_session(*args, **kwargs)
        if isinstance(session_payload, dict) and session_payload.get("accessToken"):
            captured_session.clear()
            captured_session.update(session_payload)
        return session_payload, session_page

    headless_registration._browser_session = capture_browser_session

    def capture_account(**kwargs):
        captured.update(kwargs)
        if active_reporter is not None:
            active_reporter.transition("account_persisting", "正在整理注册凭证")
        return int(data.get("sequence") or 1)

    headless_registration.save_account_data = capture_account
    if roxy_registration is not None:
        roxy_registration.save_account_data = capture_account
    if cloak_registration is not None:
        cloak_registration.save_account_data = capture_account
    headless_registration._cfg.HEADLESS_BROWSER_HEADLESS = bool(config.get("headless", True))
    headless_registration._cfg.HEADLESS_BROWSER_LOW_TRAFFIC = bool(config.get("low_traffic", True))
    headless_registration._cfg.HEADLESS_BROWSER_STATIC_CACHE = bool(config.get("static_cache", True))
    headless_registration._cfg.HEADLESS_BROWSER_PROXY_CHAIN_CLASH_URL = str(
        config.get("local_proxy") or ""
    )
    page_timeout = max(
        30,
        min(
            600,
            int(
                config.get("registration_page_timeout")
                or getattr(headless_registration._cfg, "HEADLESS_BROWSER_TIMEOUT", 120)
                or 120
            ),
        ),
    )
    auth_timeout = max(
        120,
        min(
            1800,
            int(
                config.get("registration_auth_timeout")
                or getattr(headless_registration._cfg, "HEADLESS_BROWSER_AUTH_TIMEOUT", 600)
                or 600
            ),
        ),
    )
    otp_timeout = max(
        30,
        min(
            600,
            int(
                config.get("registration_otp_timeout")
                or getattr(email_config, "OTP_MAX_WAIT", 90)
                or 90
            ),
        ),
    )
    headless_registration._cfg.HEADLESS_BROWSER_TIMEOUT = page_timeout
    headless_registration._cfg.HEADLESS_BROWSER_AUTH_TIMEOUT = auth_timeout
    email_config.OTP_MAX_WAIT = otp_timeout

    explicit_registration_proxy = str(data.get("proxy") or "").strip()
    from config import proxy as proxy_config

    preselected_registration_proxy = ""
    account_proxy_history: set[str] = set()
    proxy_scope = str(config.get("_registration_proxy_scope") or "").strip()
    proxy_owner = str(
        config.get("_registration_proxy_owner") or request.get("run_item_id") or ""
    ).strip()
    if registration_driver == "roxy" and quality_check_enabled:
        pool_size = len(getattr(proxy_config, "PROXY_POOL", []) or [])
        configured_probe_nodes = config.get("registration_proxy_probe_nodes")
        probe_nodes = 1 if explicit_registration_proxy else (
            max(1, min(pool_size, int(configured_probe_nodes)))
            if configured_probe_nodes not in (None, "")
            else min(3, max(1, pool_size))
        )
        probe_timeout = max(
            5.0,
            min(60.0, float(config.get("registration_proxy_probe_timeout") or 25.0)),
        )
        last_probe: dict[str, Any] = {}
        for probe_index in range(1, probe_nodes + 1):
            candidate = explicit_registration_proxy or proxy_config.pick_proxy(
                exclude=account_proxy_history,
                allocation_scope=proxy_scope,
                allocation_owner=proxy_owner,
            )
            if not candidate:
                break
            account_proxy_history.add(candidate)
            emit(
                "progress",
                stage="registration_proxy_latency",
                message="正在通过 Roxy 真实链路检测代理延迟",
                data={"probe": probe_index, "probes": probe_nodes},
            )
            last_probe = _probe_roxy_proxy_latency(
                candidate,
                timeout=probe_timeout,
            )
            if last_probe.get("reachable"):
                preselected_registration_proxy = candidate
                emit(
                    "progress",
                    stage="registration_proxy_ready",
                    message="Roxy 代理链路可达，准备领取邮箱",
                    data={
                        "probe": probe_index,
                        "probes": probe_nodes,
                        "latency_ms": last_probe.get("latency_ms"),
                    },
                )
                break
            emit(
                "progress",
                stage="registration_proxy_retrying",
                message="Roxy 代理链路检测失败，尚未领取邮箱，正在更换节点",
                data={
                    "probe": probe_index,
                    "probes": probe_nodes,
                    "latency_ms": last_probe.get("latency_ms"),
                    "error_type": last_probe.get("error_type"),
                },
            )
            if explicit_registration_proxy:
                break
        if not preselected_registration_proxy:
            raise RuntimeError(
                "Roxy 真实代理链路未找到可用节点，尚未领取邮箱："
                f"attempted={len(account_proxy_history)} "
                f"error_type={last_probe.get('error_type') or 'RoxyProxyDetectionError'}"
            )

    def failure_artifacts(page, email_value: str) -> dict[str, str]:
        folder = runtime / "artifacts" / "headless_failures"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe_email = re.sub(r"[^A-Za-z0-9_.-]+", "_", email_value)[:80]
        base = folder / f"{stamp}-{safe_email}"
        screenshot = base.with_suffix(".png")
        html = base.with_suffix(".html")
        screenshot_path = ""
        html_path = ""
        try:
            page.screenshot(path=str(screenshot), full_page=True)
            screenshot_path = str(screenshot)
        except Exception:
            pass
        try:
            html.write_text(page.content(), encoding="utf-8")
            html_path = str(html)
        except Exception:
            pass
        return {"screenshot": screenshot_path, "html": html_path}

    headless_registration._failure_artifacts = failure_artifacts
    email = str(data.get("email") or "").strip()
    name = str(data.get("name") or "").strip()
    birthday = str(data.get("birthday") or "").strip()
    mailbox_source = str(data.get("mailbox_source") or "").strip().lower()
    mailbox_id = int(data.get("mailbox_id") or 0)
    selected_mailbox_claimed = False
    if email and mailbox_source and mailbox_id:
        from core import db as legacy_db

        emit("progress", stage="registration_material", message="正在领取所选注册邮箱")
        with legacy_email_pool_lock(runtime):
            _update_selected_mailbox(
                legacy_db,
                source=mailbox_source,
                mailbox_id=mailbox_id,
                email=email,
                status="used",
                note="注册工作台已领取",
                require_available=True,
            )
        selected_mailbox_claimed = True
        emit("progress", stage="registration_material_ready", message="所选注册邮箱已就绪")
    if not email:
        # Reuse the source project's original material selection rules without
        # copying or rewriting its email-pool and OTP core.
        from core.registration_service import _prepare_registration_args
        from core import db as legacy_db

        emit("progress", stage="registration_material", message="正在领取注册邮箱材料")
        with legacy_email_pool_lock(runtime):
            generic_rows = legacy_db._load_generic_api_emails()
            icloud_row = next(
                (
                    row
                    for row in sorted(generic_rows, key=lambda item: int(item.get("id") or 0))
                    if str(row.get("status") or "available") == "available"
                    and _is_icloud_pool_row(row)
                ),
                None,
            )
            if icloud_row is not None:
                icloud_row["status"] = "used"
                icloud_row["used_at"] = legacy_db._now()
                icloud_row["note"] = None
                legacy_db._save_generic_api_emails(generic_rows)
                acquired_email, acquired_name, acquired_birthday = (
                    str(icloud_row.get("email") or ""),
                    "",
                    "",
                )
            else:
                acquired_email, acquired_name, acquired_birthday = _prepare_registration_args()
        email = acquired_email
        name = name or acquired_name
        birthday = birthday or acquired_birthday
        emit("progress", stage="registration_material_ready", message="注册邮箱材料已就绪")
    name, birthday = _resolve_registration_identity(name, birthday)
    retry_value = config.get("max_retries")
    retry_count = 2 if retry_value in (None, "") else max(0, int(retry_value))
    attempts = 1 if explicit_registration_proxy else retry_count + 1
    result: dict[str, Any] = {}
    roxy_email_consumed = False
    for attempt in range(1, attempts + 1):
        emit(
            "progress",
            stage="registration_proxy_selecting",
            message="正在选择注册代理",
            data={"attempt": attempt, "attempts": attempts},
        )
        # Pool-backed registrations claim here for *every* attempt.  This is
        # deliberately the only initial-allocation seam: config.proxy keeps a
        # process-safe persistent cursor, and Roxy challenge retries use the
        # same picker.  Consequently concurrent attempts 1..6 consume entries
        # 1..6 and the first retry consumes entry 7 rather than reusing 1.
        resolved_registration_proxy = (
            explicit_registration_proxy
            or (preselected_registration_proxy if attempt == 1 else "")
            or proxy_config.pick_proxy(
                exclude=account_proxy_history,
                allocation_scope=proxy_scope,
                allocation_owner=proxy_owner,
            )
        )
        if resolved_registration_proxy:
            account_proxy_history.add(resolved_registration_proxy)
        if (
            not resolved_registration_proxy
            and not explicit_registration_proxy
            and proxy_config.PROXY_POOL
        ):
            raise RuntimeError("注册代理池暂无可用节点，已阻止本地 IP 直连")
        reporter = _RegistrationProgress(
            attempt=attempt,
            attempts=attempts,
            heartbeat_seconds=float(config.get("registration_heartbeat_seconds") or 15),
        )
        active_reporter = reporter
        reporter.start(
            auth_timeout=auth_timeout,
            page_timeout=page_timeout,
            otp_timeout=otp_timeout,
        )
        reporter.transition(
            "registration_proxy_selected",
            "注册代理已选择" if resolved_registration_proxy else "注册流程使用直连",
            proxy_configured=bool(resolved_registration_proxy),
        )
        try:
            if roxy_registration is not None:
                reporter.transition("roxy_profile_starting", "正在创建并打开 Roxy 指纹环境")
                with _forward_legacy_logging("registering"):
                    result = roxy_registration.run_roxy_registration(
                        email=email,
                        name=name,
                        birthday=birthday,
                        proxy=resolved_registration_proxy or None,
                        release_email_on_failure=False,
                        excluded_proxies=account_proxy_history,
                        proxy_scope=proxy_scope,
                        proxy_owner=proxy_owner,
                    )
                    roxy_email_consumed = bool(
                        roxy_email_consumed or result.get("email_consumed", False)
                    )
            elif cloak_registration is not None:
                reporter.transition("cloak_browser_starting", "正在启动 Cloak 随机指纹浏览器")
                with _forward_legacy_logging("registering"):
                    result = cloak_registration.run_cloak_registration(
                        email=email,
                        name=name,
                        birthday=birthday,
                        proxy=resolved_registration_proxy or None,
                    )
            else:
                with _instrument_headless_registration(headless_registration, reporter):
                    result = headless_registration.run_headless_registration(
                        email=email,
                        name=name,
                        birthday=birthday,
                        proxy=resolved_registration_proxy or None,
                    )
        except Exception as exc:
            from core import db as legacy_db

            exception_consumed = getattr(exc, "email_consumed", None)
            if exception_consumed is not None:
                roxy_email_consumed = bool(
                    roxy_email_consumed or exception_consumed
                )
            mailbox_status, mailbox_note = _registration_failure_mailbox_status(
                registration_driver=registration_driver,
                email_consumed=roxy_email_consumed,
                error=exc,
            )
            with legacy_email_pool_lock(runtime):
                _mark_claimed_mailbox_failed(
                    legacy_db,
                    email=email,
                    source=mailbox_source if selected_mailbox_claimed else "",
                    mailbox_id=mailbox_id if selected_mailbox_claimed else 0,
                    status=mailbox_status,
                    note=f"{mailbox_note}: {str(exc)[:180]}",
                )
            raise
        finally:
            reporter.close()
            active_reporter = None
        if result.get("success"):
            reporter.transition("registration_completed", "注册流程已完成")
            break
        reporter.transition(
            "registration_attempt_failed",
            "注册尝试失败，正在按重试策略处理",
            failed_stage=reporter.current_stage,
        )
        if attempt < attempts:
            log(str(result.get("error") or "registration failed"), stage="registering", level="warning")
    if not result.get("success"):
        from core import db as legacy_db

        mailbox_status, mailbox_note = _registration_failure_mailbox_status(
            registration_driver=registration_driver,
            email_consumed=roxy_email_consumed,
            error=result.get("error"),
        )
        with legacy_email_pool_lock(runtime):
            _mark_claimed_mailbox_failed(
                legacy_db,
                email=email,
                source=mailbox_source if selected_mailbox_claimed else "",
                mailbox_id=mailbox_id if selected_mailbox_claimed else 0,
                status=mailbox_status,
                note=f"{mailbox_note}: {str(result.get('error') or '')[:180]}",
            )
        raise RuntimeError(str(result.get("error") or "registration failed"))
    headless_registration._browser_session = original_browser_session
    registration = {**captured, **result}
    session_material = _registration_session_material(captured_session, registration)
    extra = dict(registration.get("extra") or {})
    extra.update({key: value for key, value in session_material.items() if value})
    registration.update({key: value for key, value in session_material.items() if value})
    registration["extra"] = extra
    return {"ok": True, "registration": registration}


def run_headless_session_refresh(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    email = str(data.get("email") or "").strip()
    if not email:
        raise ValueError("重新登录缺少账号邮箱")

    emit("progress", stage="session_refresh_preparing", message="正在准备省流无头登录环境")
    runtime = configure_legacy_runtime(config)
    from config import email as email_config
    from core import headless_registration

    _install_icloud_mailbox_adapter()
    headless_registration._cfg.HEADLESS_BROWSER_HEADLESS = True
    headless_registration._cfg.HEADLESS_BROWSER_LOW_TRAFFIC = bool(
        config.get("low_traffic", True)
    )
    headless_registration._cfg.HEADLESS_BROWSER_STATIC_CACHE = bool(
        config.get("static_cache", True)
    )
    headless_registration._cfg.HEADLESS_BROWSER_PROXY_CHAIN_CLASH_URL = str(
        config.get("local_proxy") or ""
    )
    page_timeout = max(
        30,
        min(600, int(config.get("registration_page_timeout") or 120)),
    )
    auth_timeout = max(
        120,
        min(1800, int(config.get("registration_auth_timeout") or 600)),
    )
    otp_timeout = max(
        30,
        min(600, int(config.get("registration_otp_timeout") or 90)),
    )
    headless_registration._cfg.HEADLESS_BROWSER_TIMEOUT = page_timeout
    headless_registration._cfg.HEADLESS_BROWSER_AUTH_TIMEOUT = auth_timeout
    email_config.OTP_MAX_WAIT = otp_timeout

    proxy = str(data.get("proxy") or "").strip()
    if not proxy:
        raise ValueError("省流无头登录需要注册代理，禁止使用本地 IP 直连")

    mailbox = dict(data.get("mailbox") or {})
    original_wait_for_otp = headless_registration.wait_for_otp
    if str(mailbox.get("source") or "").strip().lower() == "icloud":
        access_key = str(mailbox.get("access_key") or "").strip()
        if not access_key:
            raise ValueError("iCloud 账号缺少取件密钥，无法完成重新登录")
        from workbenches.icloud_mailbox import wait_for_verification_code

        def wait_for_icloud_otp(requested_email: str, after_ts: float | None = None) -> str:
            return wait_for_verification_code(
                access_key,
                base_url=str(mailbox.get("base_url") or "").strip() or None,
                code_url=str(mailbox.get("code_url") or "").strip() or None,
                max_wait=float(otp_timeout),
                after_ts=after_ts,
                log=lambda message: log(message, stage="session_refresh_otp"),
            )

        headless_registration.wait_for_otp = wait_for_icloud_otp

    reporter = _RegistrationProgress(
        attempt=1,
        attempts=1,
        heartbeat_seconds=float(config.get("registration_heartbeat_seconds") or 15),
    )
    reporter.start(
        auth_timeout=auth_timeout,
        page_timeout=page_timeout,
        otp_timeout=otp_timeout,
    )
    reporter.transition(
        "session_refresh_login",
        "正在通过省流无头浏览器重新登录已有账号",
        proxy_configured=True,
    )
    try:
        with _instrument_headless_registration(headless_registration, reporter):
            result = headless_registration.run_headless_registration(
                email=email,
                name="",
                birthday="",
                proxy=proxy,
                existing_account=True,
                password=str(data.get("password") or ""),
            )
        if result.get("success"):
            reporter.transition("session_refresh_ready", "重新登录完成，已获取新的 AT 和 Session")
    finally:
        reporter.close()
        headless_registration.wait_for_otp = original_wait_for_otp

    if not result.get("success"):
        raise RuntimeError(str(result.get("error") or "省流无头登录失败"))
    session_payload = (
        dict(result.get("session") or {})
        if isinstance(result.get("session"), dict)
        else {}
    )
    session_material = _registration_session_material(session_payload, result)
    refreshed = {
        **result,
        **{key: value for key, value in session_material.items() if value},
        "proxy_used": proxy,
        "runtime": str(runtime),
    }
    return {"ok": True, "session_refresh": refreshed}


def _token_refresh_error_code(error: Exception) -> str:
    text = str(error or "").lower()
    if "timed out" in text or "timeout" in text:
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
    return "internal_error"


def _token_refresh_payload(result: Any, *, proxy: str, strategy: str) -> dict[str, Any]:
    expires_at = getattr(result, "expires_at", None)
    if hasattr(expires_at, "isoformat"):
        expires_at = expires_at.isoformat().replace("+00:00", "Z")
    driver = str(getattr(result, "driver", "") or strategy).strip()
    return {
        "success": bool(getattr(result, "success", False)),
        "access_token": str(getattr(result, "access_token", "") or "").strip(),
        "refresh_token": str(getattr(result, "refresh_token", "") or "").strip(),
        "id_token": str(getattr(result, "id_token", "") or "").strip(),
        "account_id": str(getattr(result, "account_id", "") or "").strip(),
        "email": str(getattr(result, "email", "") or "").strip(),
        "expires_at": expires_at or "",
        "session": str(getattr(result, "session", "") or "").strip(),
        "session_token": str(getattr(result, "session_token", "") or "").strip(),
        "cookies": str(getattr(result, "cookies", "") or "").strip(),
        "driver": driver,
        "proxy_used": proxy,
        "error_message": str(getattr(result, "error_message", "") or "").strip(),
        "error_code": str(getattr(result, "error_code", "") or "").strip(),
        "status_code": getattr(result, "status_code", None),
        "extra": {"registration_driver": driver},
    }


def run_http_session_refresh(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    strategy = str(data.get("strategy") or "").strip().lower()
    if strategy not in {"oauth_refresh_token", "session_token_http"}:
        raise ValueError(f"不支持的快速 AT 刷新方式: {strategy or '-'}")

    proxy = str(data.get("proxy") or "").strip()
    if not proxy:
        raise ValueError("快速 AT 刷新需要账号代理")

    try:
        timeout_seconds = max(
            1.0,
            min(60.0, float(data.get("timeout_seconds") or 12.0)),
        )
    except (TypeError, ValueError):
        timeout_seconds = 12.0

    emit(
        "progress",
        stage="session_refresh_http",
        message=(
            "正在通过 Refresh Token 快速刷新 AT"
            if strategy == "oauth_refresh_token"
            else "正在通过 Session Token/Cookie 快速刷新 AT"
        ),
        strategy=strategy,
    )
    from core.proxy_chain import BrowserProxyChain
    from platforms.chatgpt.token_refresh import TokenRefreshManager, TokenRefreshResult

    local_proxy = str(config.get("local_proxy") or "").strip()
    proxy_chain = BrowserProxyChain(
        upstream_proxy=proxy,
        clash_proxy=local_proxy,
    )
    try:
        request_proxy = proxy_chain.start()
        manager = TokenRefreshManager(proxy_url=request_proxy)
        if strategy == "oauth_refresh_token":
            result = manager.refresh_by_oauth_token(
                refresh_token=str(data.get("refresh_token") or "").strip(),
                client_id=str(data.get("client_id") or "").strip() or None,
                timeout_seconds=timeout_seconds,
            )
        else:
            result = manager.refresh_by_session_token(
                session_token=str(data.get("session_token") or "").strip(),
                cookies=str(data.get("cookies") or "").strip(),
                timeout_seconds=timeout_seconds,
            )
    except Exception as exc:
        result = TokenRefreshResult(
            success=False,
            error_message=f"快速 AT 刷新异常: {safe_message(exc)}",
            error_code=_token_refresh_error_code(exc),
        )
    finally:
        proxy_chain.close()

    payload = _token_refresh_payload(result, proxy=proxy, strategy=strategy)
    if payload["success"] and strategy == "session_token_http":
        expected_email = str(data.get("expected_email") or "").strip()
        expected_account_id = str(data.get("expected_account_id") or "").strip()
        actual_email = str(payload.get("email") or "").strip()
        actual_account_id = str(payload.get("account_id") or "").strip()
        if expected_email and expected_email.lower() != actual_email.lower():
            payload.update(
                success=False,
                access_token="",
                error_code="identity_mismatch",
                error_message="Session Token/Cookie 返回了不同邮箱的账号",
            )
        elif expected_account_id and expected_account_id != actual_account_id:
            payload.update(
                success=False,
                access_token="",
                error_code="identity_mismatch",
                error_message="Session Token/Cookie 返回了不同的 ChatGPT account_id",
            )

    return {"ok": bool(payload["success"]), "session_refresh": payload}


def run_session_refresh_from_token(request: dict[str, Any]) -> dict[str, Any]:
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    cookies = _session_refresh_browser_cookies(data)
    if not cookies:
        raise ValueError("旧 Session Token/Cookie 为空")
    proxy = str(data.get("proxy") or "").strip()
    if not proxy:
        raise ValueError("Session Token 浏览器续签需要账号代理")

    emit(
        "progress",
        stage="session_token_refresh_preparing",
        message="正在通过旧 Session Token/Cookie 获取新的 AT",
    )
    configure_legacy_runtime(config)
    from core.proxy_chain import BrowserProxyChain
    from playwright.sync_api import sync_playwright

    local_proxy = str(config.get("local_proxy") or "").strip()
    timeout_seconds = max(
        30,
        min(300, int(config.get("session_token_refresh_timeout") or 120)),
    )
    proxy_chain = BrowserProxyChain(proxy, local_proxy)
    browser_proxy = proxy_chain.start()
    browser = None
    playwright = None
    deadline = time.monotonic() + timeout_seconds
    try:
        playwright = sync_playwright().start()
        launch_options: dict[str, Any] = {
            "headless": True,
            "proxy": {"server": browser_proxy},
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-background-networking",
                "--disable-component-update",
                "--no-first-run",
            ],
        }
        channel = str(config.get("headless_browser_channel") or "chrome").strip()
        if channel:
            launch_options["channel"] = channel
        launch_options["timeout"] = max(
            1000,
            int((deadline - time.monotonic()) * 1000),
        )
        try:
            browser = playwright.chromium.launch(**launch_options)
        except Exception:
            if time.monotonic() >= deadline:
                raise TimeoutError("Session Token 浏览器续签启动超时")
            launch_options.pop("channel", None)
            launch_options["timeout"] = max(
                1000,
                int((deadline - time.monotonic()) * 1000),
            )
            browser = playwright.chromium.launch(**launch_options)
        if time.monotonic() >= deadline:
            raise TimeoutError("Session Token 浏览器续签启动超时")
        context = browser.new_context(service_workers="block")
        context.route(
            re.compile(r"\.(?:png|jpe?g|gif|webp|svg|woff2?|ttf|mp4)(?:\?|$)", re.I),
            lambda route: route.abort(),
        )
        context.add_cookies(cookies)
        page = context.new_page()
        timeout_ms = max(1000, int((deadline - time.monotonic()) * 1000))
        page.set_default_timeout(timeout_ms)
        page.set_default_navigation_timeout(timeout_ms)
        emit(
            "progress",
            stage="session_token_refresh_browser",
            message="旧登录态已注入浏览器，正在读取 ChatGPT Session",
        )
        page.goto("https://chatgpt.com/", wait_until="domcontentloaded", timeout=timeout_ms)

        session_info: dict[str, Any] = {}
        last_status = 0
        while time.monotonic() < deadline:
            if _CANCEL_REQUESTED.is_set():
                raise RuntimeError("Session Token 浏览器续签已取消")
            remaining_ms = max(1000, int((deadline - time.monotonic()) * 1000))
            page.set_default_timeout(remaining_ms)
            response = page.evaluate(
                """async ({timeoutMs}) => {
                    const controller = new AbortController();
                    const timer = setTimeout(() => controller.abort(), timeoutMs);
                    try {
                      const response = await fetch('/api/auth/session', {
                        credentials: 'include',
                        signal: controller.signal,
                      });
                      const text = await response.text();
                      return {status: response.status, text};
                    } catch (error) {
                      return {status: 0, text: String(error)};
                    } finally {
                      clearTimeout(timer);
                    }
                }""",
                {"timeoutMs": remaining_ms},
            )
            last_status = int((response or {}).get("status") or 0)
            try:
                payload = json.loads(str((response or {}).get("text") or "{}"))
            except (TypeError, ValueError):
                payload = {}
            if isinstance(payload, dict) and str(payload.get("accessToken") or "").strip():
                session_info = payload
                break
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(2.0, remaining))
        if not session_info:
            raise RuntimeError(
                f"旧 Session Token/Cookie 未返回新的 AT，session_status={last_status or 'unknown'}"
            )

        access_token = str(session_info.get("accessToken") or "").strip()
        identity = _decode_access_token_identity(access_token)
        session_user = session_info.get("user")
        session_user = session_user if isinstance(session_user, dict) else {}
        actual_email = str(session_user.get("email") or identity.get("email") or "").strip()
        actual_account_id = str(identity.get("account_id") or "").strip()
        expected_email = str(data.get("expected_email") or data.get("email") or "").strip()
        expected_account_id = str(data.get("expected_account_id") or "").strip()
        if expected_email and expected_email.lower() != actual_email.lower():
            raise RuntimeError("旧 Session Token/Cookie 返回了不同邮箱的账号")
        if expected_account_id and expected_account_id != actual_account_id:
            raise RuntimeError("旧 Session Token/Cookie 返回了不同的 ChatGPT account_id")

        storage_state = context.storage_state()
        refreshed = _registration_session_material(
            session_info,
            {"extra": {"storage_state": storage_state}},
        )
        emit(
            "progress",
            stage="session_token_refresh_ready",
            message="旧 Session Token/Cookie 续签完成，已取得新的 AT",
        )
        return {
            "ok": True,
            "session_refresh": {
                "success": True,
                "email": actual_email or expected_email,
                "access_token": access_token,
                **refreshed,
                "extra": {
                    "user": session_info.get("user"),
                    "account": session_info.get("account"),
                    "expires": session_info.get("expires"),
                    "storage_state": storage_state,
                    "registration_driver": "session_token_browser",
                },
                "proxy_used": proxy,
                "driver": "session_token_browser",
            },
        }
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        proxy_chain.close()


def run_bridge_ping(_request: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True, "protocol_version": PROTOCOL_VERSION}


def _upsert_registered_email_accounts(
    legacy_db: Any,
    records: list[dict[str, Any]],
    *,
    source: str,
) -> tuple[int, int, int]:
    """Update existing registered rows in place, then use the source importer for new rows."""
    accounts = legacy_db._load_accounts()
    pools = (
        legacy_db._load_outlook()
        if source == "outlook"
        else legacy_db._load_generic_api_emails()
    )
    new_records: list[dict[str, Any]] = []
    updated = 0
    skipped = 0
    accounts_changed = False
    pools_changed = False

    for raw in records:
        email = str(raw.get("email") or "").strip()
        account = legacy_db._find_by_email(accounts, email) if email else None
        if account is None:
            new_records.append(raw)
            continue

        now = legacy_db._now()
        pool = legacy_db._find_by_email(pools, email)
        if pool is None:
            pool = {
                "id": legacy_db._next_id(pools),
                "email": email,
                "status": "used",
                "used_at": now,
                "completed_at": now,
                "note": "Imported as a registered account for Codex OAuth",
                "imported_at": now,
            }
            pools.append(pool)
            pools_changed = True

        changed = False

        def assign(target: dict[str, Any], key: str, value: Any, *, allow_empty: bool = False) -> None:
            nonlocal changed
            text = str(value or "").strip()
            if not text and not allow_empty:
                return
            if target.get(key) != text:
                target[key] = text
                changed = True

        if source == "outlook":
            for key in ("password", "client_id", "refresh_token"):
                assign(pool, key, raw.get(key))
                assign(account, key, raw.get(key))
            original_line = legacy_db._outlook_line(
                {
                    "email": email,
                    "password": raw.get("password"),
                    "client_id": raw.get("client_id"),
                    "refresh_token": raw.get("refresh_token"),
                }
            )
        else:
            assign(pool, "code_url", raw.get("code_url") or raw.get("url"))
            if source == "icloud":
                assign(pool, "base_url", raw.get("base_url"))
                assign(pool, "access_key", raw.get("access_key"))
                assign(pool, "provider_type", "icloud")
            original_line = legacy_db._generic_api_email_line(
                {"email": email, "code_url": raw.get("code_url") or raw.get("url")}
            )
        assign(pool, "original_line", str(raw.get("original_line") or original_line))

        access_token = str(raw.get("access_token") or raw.get("token") or "").strip()
        totp_secret = str(raw.get("totp_secret") or raw.get("totp") or "").strip()
        if access_token:
            assign(account, "access_token", access_token)
            assign(pool, "access_token", access_token)
        if totp_secret:
            assign(account, "totp_secret", totp_secret)
            assign(pool, "totp_secret", totp_secret)
        assign(account, "original_email_line", original_line)
        assign(account, "email_source", source)
        if pool.get("registered_account_id") != account.get("id"):
            pool["registered_account_id"] = account.get("id")
            changed = True
        for key in ("status",):
            if pool.get(key) != "used":
                pool[key] = "used"
                changed = True
        for key in ("used_at", "completed_at"):
            if not pool.get(key):
                pool[key] = now
                changed = True
        if changed:
            account["updated_at"] = now
            if source == "outlook":
                pool["copy_line"] = legacy_db._outlook_line(pool)
            else:
                pool["copy_line"] = legacy_db._generic_api_email_line(pool)
            account["copy_line"] = legacy_db._account_line(account)
            accounts_changed = True
            pools_changed = True
            updated += 1
        else:
            skipped += 1

    if accounts_changed:
        legacy_db._save_accounts(accounts)
    if pools_changed:
        if source == "outlook":
            legacy_db._save_outlook(pools)
        else:
            legacy_db._save_generic_api_emails(pools)

    inserted = 0
    if new_records:
        inserted, source_skipped = legacy_db.import_registered_email_accounts(
            new_records,
            source=_legacy_email_source(source),
        )
        skipped += int(source_skipped)
        if source != "outlook":
            _apply_generic_record_metadata(legacy_db, new_records)
    return int(inserted), int(updated), int(skipped)


def _upsert_email_pool_records(
    legacy_db: Any,
    records: list[dict[str, Any]],
    *,
    source: str,
) -> tuple[int, int, int]:
    """Update mailbox material in place without reviving used/failed rows."""
    pools = (
        legacy_db._load_outlook()
        if source == "outlook"
        else legacy_db._load_generic_api_emails()
    )
    new_records: list[dict[str, Any]] = []
    updated = 0
    skipped = 0
    changed_any = False
    for raw in records:
        email = str(raw.get("email") or "").strip()
        pool = legacy_db._find_by_email(pools, email) if email else None
        if pool is None:
            new_records.append(raw)
            continue
        changed = False
        keys = (
            ("password", "client_id", "refresh_token", "access_token", "totp_secret")
            if source == "outlook"
            else ("base_url", "code_url", "access_key", "provider_type")
            if source == "icloud"
            else ("code_url", "access_token", "totp_secret")
        )
        for key in keys:
            value = str(raw.get(key) or "").strip()
            if value and pool.get(key) != value:
                pool[key] = value
                changed = True
        original_line = str(raw.get("original_line") or "").strip()
        if original_line and pool.get("original_line") != original_line:
            pool["original_line"] = original_line
            changed = True
        if changed:
            pool["copy_line"] = (
                legacy_db._outlook_line(pool)
                if source == "outlook"
                else legacy_db._generic_api_email_line(pool)
            )
            changed_any = True
            updated += 1
        else:
            skipped += 1
    if changed_any:
        if source == "outlook":
            legacy_db._save_outlook(pools)
        else:
            legacy_db._save_generic_api_emails(pools)
    inserted = 0
    if new_records:
        if source == "outlook":
            inserted, source_skipped = legacy_db.import_outlook_accounts(new_records)
        else:
            inserted, source_skipped = legacy_db.import_generic_api_emails(new_records)
            _apply_generic_record_metadata(legacy_db, new_records)
        skipped += int(source_skipped)
    return int(inserted), int(updated), int(skipped)


def run_email_import(request: dict[str, Any]) -> dict[str, Any]:
    """Persist imported mailbox material through the source project's DB core."""
    data = dict(request.get("input") or {})
    source = str(data.get("source") or "").strip().lower()
    if source not in {"outlook", "generic_api", "icloud"}:
        raise ValueError("source must be outlook, generic_api or icloud")
    records = [dict(item) for item in data.get("records") or [] if isinstance(item, dict)]
    if not records:
        raise ValueError("records must not be empty")
    if len(records) > 5000:
        raise ValueError("too many email records")
    as_registered = bool(data.get("as_registered", False))
    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    with legacy_email_pool_lock(runtime):
        if as_registered:
            inserted, updated, skipped = _upsert_registered_email_accounts(
                legacy_db,
                records,
                source=source,
            )
        else:
            registered_emails = {
                str(record.get("email") or "").strip().casefold()
                for record in records
                if legacy_db.get_account_by_email(str(record.get("email") or "").strip())
            }
            registered_records = [
                record
                for record in records
                if str(record.get("email") or "").strip().casefold() in registered_emails
            ]
            pool_records = [
                record
                for record in records
                if str(record.get("email") or "").strip().casefold() not in registered_emails
            ]
            inserted = 0
            updated = 0
            skipped = 0
            if registered_records:
                reg_inserted, reg_updated, reg_skipped = _upsert_registered_email_accounts(
                    legacy_db,
                    registered_records,
                    source=source,
                )
                inserted += reg_inserted
                updated += reg_updated
                skipped += reg_skipped
            pool_inserted, pool_updated, pool_skipped = _upsert_email_pool_records(
                legacy_db,
                pool_records,
                source=source,
            )
            inserted += int(pool_inserted)
            updated += int(pool_updated)
            skipped += int(pool_skipped)
        summary = (
            legacy_db.outlook_pool_summary()
            if source == "outlook"
            else legacy_db.generic_api_email_pool_summary()
        )
        registered_count = len(legacy_db.list_accounts(limit=100000))
    return {
        "ok": True,
        "source": source,
        "as_registered": as_registered,
        "inserted": int(inserted),
        "updated": int(updated),
        "skipped": int(skipped),
        "pool_summary": summary,
        "registered_count": registered_count,
    }


def run_email_pool_summary(request: dict[str, Any]) -> dict[str, Any]:
    """Read the redirected source pool in a fresh worker process."""
    data = dict(request.get("input") or {})
    source = str(data.get("source") or "").strip().lower()
    if source not in {"outlook", "generic_api"}:
        raise ValueError("source must be outlook or generic_api")
    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    with legacy_email_pool_lock(runtime):
        summary = (
            legacy_db.outlook_pool_summary()
            if source == "outlook"
            else legacy_db.generic_api_email_pool_summary()
        )
        registered_count = len(legacy_db.list_accounts(limit=100000))
    return {
        "ok": True,
        "source": source,
        "pool_summary": summary,
        "registered_count": registered_count,
    }


def run_email_pool_list(request: dict[str, Any]) -> dict[str, Any]:
    """Return a public, status-filtered view of the redirected source pool."""
    data = dict(request.get("input") or {})
    source = str(data.get("source") or "").strip().lower()
    if source not in {"outlook", "generic_api", "icloud"}:
        raise ValueError("source must be outlook, generic_api or icloud")
    raw_status = data.get("status")
    status = str("available" if raw_status is None else raw_status).strip().lower()
    if status not in {"available", "used", "failed", "disabled", ""}:
        raise ValueError("unsupported email pool status")
    limit = max(1, min(int(data.get("limit") or 500), 5000))
    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    with legacy_email_pool_lock(runtime):
        if source == "outlook":
            rows = legacy_db.list_outlook_pool(status=status or None, limit=limit)
            summary = legacy_db.outlook_pool_summary()
        else:
            all_rows = legacy_db.list_generic_api_email_pool(status=None, limit=5000)
            logical_rows = [
                row
                for row in all_rows
                if _is_icloud_pool_row(row) == (source == "icloud")
            ]
            summary = _logical_pool_summary(logical_rows)
            rows = [
                row
                for row in logical_rows
                if not status or str(row.get("status") or "available") == status
            ][:limit]
    public_rows = [
        {
            "id": int(row.get("id") or 0),
            "email": str(row.get("email") or ""),
            "source": source,
            "status": str(row.get("status") or "available"),
            "imported_at": row.get("imported_at"),
            "used_at": row.get("used_at"),
        }
        for row in rows
    ]
    return {
        "ok": True,
        "source": source,
        "status": status or "all",
        "items": public_rows,
        "total": len(public_rows),
        "pool_summary": summary,
    }


def run_email_pool_material(request: dict[str, Any]) -> dict[str, Any]:
    """Return one mailbox record to the trusted host for account persistence."""

    data = dict(request.get("input") or {})
    email = str(data.get("email") or "").strip()
    if not email:
        raise ValueError("email is required")
    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    with legacy_email_pool_lock(runtime):
        outlook = legacy_db._find_by_email(legacy_db._load_outlook(), email)
        if outlook is not None:
            return {
                "ok": True,
                "material": {
                    "source": "outlook",
                    "email": email,
                    "password": str(outlook.get("password") or ""),
                    "client_id": str(outlook.get("client_id") or ""),
                    "refresh_token": str(outlook.get("refresh_token") or ""),
                },
            }
        generic = legacy_db._find_by_email(legacy_db._load_generic_api_emails(), email)
        if generic is not None:
            logical_source = "icloud" if _is_icloud_pool_row(generic) else "generic_api"
            base_url = str(generic.get("base_url") or "").strip()
            if logical_source == "icloud" and not base_url:
                from workbenches.icloud_mailbox import icloud_base_url_from_code_url

                base_url = icloud_base_url_from_code_url(
                    str(generic.get("code_url") or generic.get("url") or "")
                )
            return {
                "ok": True,
                "material": {
                    "source": logical_source,
                    "email": email,
                    "base_url": base_url,
                    "code_url": str(generic.get("code_url") or generic.get("url") or ""),
                    "access_key": str(generic.get("access_key") or ""),
                },
            }
    return {"ok": False, "material": {}, "error": "mailbox material not found"}


def run_email_pool_status(request: dict[str, Any]) -> dict[str, Any]:
    """Update mailbox pool states through the source project's public DB helpers."""
    data = dict(request.get("input") or {})
    default_source = str(data.get("source") or "outlook").strip().lower()
    default_status = str(data.get("status") or "").strip().lower()
    note = data.get("note")
    raw_items = data.get("items")
    if raw_items is None:
        raw_items = [
            {
                "email": data.get("email"),
                "source": default_source,
                "status": default_status,
                "note": note,
            }
        ]
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("items must not be empty")
    if len(raw_items) > 5000:
        raise ValueError("too many email status updates")

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for raw in raw_items:
        item = dict(raw) if isinstance(raw, dict) else {"email": raw}
        email = str(item.get("email") or "").strip()
        source = str(item.get("source") or default_source).strip().lower()
        status = str(item.get("status") or default_status).strip().lower()
        mailbox_id = int(item.get("id") or 0)
        if not email:
            raise ValueError("email must not be empty")
        if source not in {"outlook", "generic_api", "icloud"}:
            raise ValueError("source must be outlook, generic_api or icloud")
        if status not in {"available", "used", "failed", "disabled"}:
            raise ValueError("unsupported email pool status")
        key = (source, mailbox_id, email.casefold())
        if key in seen:
            continue
        seen.add(key)
        normalized.append(
            {
                "id": mailbox_id,
                "email": email,
                "source": source,
                "status": status,
                "note": item.get("note", note),
            }
        )

    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    updated: list[dict[str, Any]] = []
    with legacy_email_pool_lock(runtime):
        outlook_rows = legacy_db._load_outlook()
        generic_rows = legacy_db._load_generic_api_emails()
        resolved: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for item in normalized:
            rows = outlook_rows if item["source"] == "outlook" else generic_rows
            row = (
                next(
                    (entry for entry in rows if int(entry.get("id") or 0) == item["id"]),
                    None,
                )
                if item["id"] > 0
                else legacy_db._find_by_email(rows, item["email"])
            )
            logical_source = (
                "outlook"
                if item["source"] == "outlook"
                else "icloud"
                if row is not None and _is_icloud_pool_row(row)
                else "generic_api"
            )
            valid = (
                row is not None
                and logical_source == item["source"]
                and str(row.get("email") or "").strip().casefold() == item["email"].casefold()
            )
            if not valid:
                if item["id"] > 0:
                    raise RuntimeError(f"邮箱库存记录已变化，请刷新后重试: {item['email']}")
                continue
            resolved.append((item, row))

        outlook_changed = False
        generic_changed = False
        for item, row in resolved:
            row["status"] = item["status"]
            if item["status"] == "available":
                row["used_at"] = None
            else:
                row["used_at"] = row.get("used_at") or legacy_db._now()
            if item["note"] is not None:
                row["note"] = item["note"]
            row["copy_line"] = (
                legacy_db._outlook_line(row)
                if item["source"] == "outlook"
                else legacy_db._generic_api_email_line(row)
            )
            outlook_changed = outlook_changed or item["source"] == "outlook"
            generic_changed = generic_changed or item["source"] != "outlook"
            updated.append(
                {
                    "id": int(row.get("id") or 0),
                    "email": item["email"],
                    "source": item["source"],
                    "status": item["status"],
                    "note": item["note"],
                }
            )
        if outlook_changed:
            legacy_db._save_outlook(outlook_rows)
        if generic_changed:
            legacy_db._save_generic_api_emails(generic_rows)
    return {"ok": True, "updated": updated, "updated_count": len(updated)}


def run_email_pool_delete(request: dict[str, Any]) -> dict[str, Any]:
    """Precisely delete selected mailbox rows after validating source, id and email."""
    data = dict(request.get("input") or {})
    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("items must not be empty")
    if len(raw_items) > 5000:
        raise ValueError("too many mailboxes to delete")

    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for raw in raw_items:
        item = dict(raw) if isinstance(raw, dict) else {}
        source = str(item.get("source") or "").strip().lower()
        mailbox_id = int(item.get("id") or 0)
        email = str(item.get("email") or "").strip()
        if source not in {"outlook", "generic_api", "icloud"}:
            raise ValueError("source must be outlook, generic_api or icloud")
        if mailbox_id <= 0 or not email:
            raise ValueError("mailbox id and email are required")
        key = (source, mailbox_id, email.casefold())
        if key not in seen:
            seen.add(key)
            normalized.append({"source": source, "id": mailbox_id, "email": email})

    runtime = configure_legacy_runtime(dict(request.get("config") or {}))
    from core import db as legacy_db

    deleted: list[dict[str, Any]] = []
    with legacy_email_pool_lock(runtime):
        outlook_rows = legacy_db._load_outlook()
        generic_rows = legacy_db._load_generic_api_emails()
        resolved: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for item in normalized:
            rows = outlook_rows if item["source"] == "outlook" else generic_rows
            row = next((entry for entry in rows if int(entry.get("id") or 0) == item["id"]), None)
            logical_source = (
                "outlook"
                if item["source"] == "outlook"
                else "icloud"
                if row is not None and _is_icloud_pool_row(row)
                else "generic_api"
            )
            if (
                row is None
                or logical_source != item["source"]
                or str(row.get("email") or "").strip().casefold() != item["email"].casefold()
            ):
                raise RuntimeError(f"邮箱库存记录已变化，请刷新后重试: {item['email']}")
            resolved.append((item, row))

        outlook_ids = {item["id"] for item, _row in resolved if item["source"] == "outlook"}
        generic_ids = {item["id"] for item, _row in resolved if item["source"] != "outlook"}
        if outlook_ids:
            legacy_db._save_outlook([row for row in outlook_rows if int(row.get("id") or 0) not in outlook_ids])
        if generic_ids:
            legacy_db._save_generic_api_emails([row for row in generic_rows if int(row.get("id") or 0) not in generic_ids])
        deleted = [dict(item) for item, _row in resolved]

    return {"ok": True, "deleted": deleted, "deleted_count": len(deleted)}


class _BridgeLoggingHandler(logging.Handler):
    def __init__(self, *, stage: str = "codex_oauth") -> None:
        super().__init__()
        self.stage = str(stage or "engine")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = "warning" if record.levelno >= logging.WARNING else "info"
            if record.levelno >= logging.ERROR:
                level = "error"
            log(self.format(record), stage=self.stage, level=level)
        except Exception:
            pass


def run_codex_oauth(request: dict[str, Any]) -> dict[str, Any]:
    """Execute the source project's Codex OAuth entrypoint unchanged."""
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    runtime = configure_legacy_runtime(config)
    email = str(data.get("email") or "").strip()
    if not email:
        raise ValueError("email is required")

    mailbox = dict(data.get("mailbox") or {})
    source = str(mailbox.get("source") or "").strip().lower()
    mailbox_email = str(mailbox.get("email") or email).strip()
    if (
        source in {"outlook", "generic_api", "icloud"}
        and mailbox_email.casefold() == email.casefold()
    ):
        from core import db as legacy_db

        mailbox["email"] = email
        with legacy_email_pool_lock(runtime):
            _upsert_email_pool_records(legacy_db, [mailbox], source=source)
    from config import codex as codex_config

    requested_driver = str(config.get("codex_oauth_driver") or "").strip().lower()
    if requested_driver:
        codex_config.CODEX_OAUTH_DRIVER = requested_driver
    requested_auth_source = str(config.get("codex_auth_url_source") or "").strip().lower()
    if requested_auth_source:
        codex_config.CODEX_AUTH_URL_SOURCE = requested_auth_source
    if str(codex_config.CODEX_OAUTH_DRIVER or "").strip().lower() in {
        "roxy",
        "roxybrowser",
        "fingerprint",
        "browser",
    }:
        from config import roxybrowser as roxy_config

        _configure_roxy_registration(config, roxy_config)
    _apply_codex_sms_safety_defaults(config)
    _install_icloud_mailbox_adapter()
    explicit_otp_provider = _explicit_mailbox_otp_provider(mailbox, email)

    from core.codex_oauth import run_codex_oauth as source_run_codex_oauth

    with _forward_legacy_logging("codex_oauth"):
        oauth_kwargs = {
            "force": True,
            "cancel_event": _CANCEL_REQUESTED,
        }
        if "proxy" in data or "codex_proxy" in config:
            oauth_kwargs["proxy"] = str(
                data.get("proxy") if "proxy" in data else config.get("codex_proxy") or ""
            ).strip()
        password = str(data.get("password") or "").strip()
        totp_secret = str(data.get("totp_secret") or "").strip()
        if password and totp_secret:
            oauth_kwargs.update(
                {"password": password, "totp_secret": totp_secret}
            )
        if explicit_otp_provider is not None:
            oauth_kwargs["otp_provider"] = explicit_otp_provider
        result = source_run_codex_oauth(email, **oauth_kwargs)

    if not isinstance(result, dict):
        raise ValueError("Codex OAuth returned an invalid result")
    public = {
        "ok": bool(result.get("ok")),
        "status": str(result.get("status") or "failed"),
        "email": str(result.get("email") or email),
        "message": str(result.get("message") or ""),
        "file_path": str(result.get("file_path") or ""),
    }
    credentials: dict[str, Any] = {}
    path_value = str(result.get("file_path") or "").strip()
    path = Path(path_value) if path_value else None
    if path is not None and path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            payload = {}
        if isinstance(payload, dict) and payload.get("access_token"):
            credentials = {
                key: payload.get(key) or ""
                for key in (
                    "access_token",
                    "refresh_token",
                    "id_token",
                    "account_id",
                    "email",
                    "expired",
                    "last_refresh",
                )
            }
    public["credentials"] = credentials
    return public


def run_chatgpt_web_login(request: dict[str, Any]) -> dict[str, Any]:
    """Log into ChatGPT in a visible Roxy profile without starting OAuth follow-ups."""
    data = dict(request.get("input") or {})
    config = dict(request.get("config") or {})
    configure_legacy_runtime(config)
    from config import proxy as proxy_config
    from config import roxybrowser as roxy_config

    _configure_roxy_registration(config, roxy_config)
    email = str(data.get("email") or "").strip()
    if not email:
        raise ValueError("ChatGPT web login requires an email")
    password = str(data.get("password") or "").strip()
    totp_secret = str(data.get("totp_secret") or "").strip()
    mailbox = dict(data.get("mailbox") or {})
    otp_provider = _explicit_mailbox_otp_provider(mailbox, email)
    explicit_proxy = str(data.get("proxy") or "").strip()
    proxy = (
        proxy_config.normalize_proxy_url(explicit_proxy)
        if explicit_proxy
        else proxy_config.pick_proxy()
    )
    if not proxy:
        raise RuntimeError(
            "ChatGPT web login requires an available registration proxy; direct connection is disabled"
        )

    from core import roxy_registration
    from core.roxy_codex_oauth import login_existing_chatgpt_account
    from core.roxybrowser_client import RoxyBrowserClient

    client = RoxyBrowserClient()
    client.preflight(proxy_url=proxy)
    opened = client.open_profile(
        proxy_url=proxy or None,
        headless=_config_bool(data.get("headless", config.get("headless", False))),
    )
    driver = None
    keep_open = bool(getattr(roxy_config, "ROXY_KEEP_BROWSER_OPEN", False))
    succeeded = False
    try:
        driver = roxy_registration._build_driver(opened)
        roxy_registration._center_browser_window(driver)
        driver.set_page_load_timeout(int(roxy_config.ROXY_SELENIUM_TIMEOUT))
        with _forward_legacy_logging("chatgpt_web_login"):
            session = login_existing_chatgpt_account(
                driver,
                email,
                otp_provider=otp_provider,
                session_timeout=max(30, int(config.get("session_timeout") or 120)),
                password=password,
                totp_secret=totp_secret,
            )
            driver.get("https://chatgpt.com/")
            log("ChatGPT 网页端登录成功，已停留在主页", stage="chatgpt_web_login")
        succeeded = True
        return {
            "ok": True,
            "status": "succeeded",
            "email": email,
            "profile_id": str(opened.profile_id or ""),
            "access_token_present": bool(str(session.get("accessToken") or "").strip()),
            "browser_kept_open": keep_open,
        }
    finally:
        if not keep_open or not succeeded:
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
            client.cleanup_profile(opened)


OPERATIONS = {
    "bridge.ping": run_bridge_ping,
    "email.import": run_email_import,
    "email.pool-summary": run_email_pool_summary,
    "email.pool-list": run_email_pool_list,
    "email.pool-material": run_email_pool_material,
    "email.pool-status": run_email_pool_status,
    "email.pool-delete": run_email_pool_delete,
    "codex.oauth": run_codex_oauth,
    "chatgpt.web_login": run_chatgpt_web_login,
    "upi.extract": run_upi,
    "upi.subscription": run_subscription,
    "upi.payment_status": run_upi_payment_status,
    "upi.proxy_test": run_upi_proxy_test,
    "upi.foarge_test": run_upi_foarge_test,
    "pix.extract": run_pix,
    "kakao.extract": run_kakao,
    "ideal.extract": run_ideal,
    "gcash.extract": run_gcash,
    "gcash.browser_login": run_gcash_browser_login,
    "gcash.browser_checkout": run_gcash_browser_checkout,
    "gcash.browser_cleanup": run_gcash_browser_cleanup,
    "gcash.show_browser": run_gcash_show_browser,
    "paypal.extract": run_paypal,
    "kakao.subscription_cancel": run_kakao_subscription_cancel,
    "register.headless": run_register,
    "register.roxy": run_register,
    "register.cloak": run_register,
    "chatgpt.session.refresh_http": run_http_session_refresh,
    "chatgpt.session.refresh_from_token": run_session_refresh_from_token,
    "chatgpt.session.refresh_headless": run_headless_session_refresh,
}


def main() -> int:
    global _CURRENT_REQUEST
    request_line = sys.stdin.readline()
    request = json.loads(request_line or "{}")
    _CURRENT_REQUEST = request
    operation = str(request.get("operation") or "")
    request_id = str(request.get("request_id") or "")
    emit("started", request_id=request_id, operation=operation, pid=os.getpid())
    started = time.time()
    handler = OPERATIONS.get(operation)
    if handler is None:
        raise ValueError(f"unknown operation: {operation}")
    result = handler(request)
    artifact_path = write_artifact(
        request,
        {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "run_item_id": request.get("run_item_id"),
            "operation": operation,
            "status": "succeeded",
            "result": result,
        },
    )
    emit(
        "result",
        request_id=request_id,
        run_item_id=request.get("run_item_id"),
        elapsed=round(time.time() - started, 3),
        artifact_path=artifact_path,
        result=result,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        request = dict(_CURRENT_REQUEST or {})
        error_task = dict(getattr(exc, "task", {}) or {})
        error_task_id = str(
            error_task.get("task_id") or error_task.get("job_id") or error_task.get("id") or ""
        )
        error_detail = {
            "error_code": str(getattr(exc, "error_code", type(exc).__name__)),
            "status_code": getattr(exc, "status_code", None),
            "task": error_task,
            "task_id": error_task_id,
        }
        try:
            artifact_path = write_artifact(
                request,
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request.get("request_id"),
                    "run_item_id": request.get("run_item_id"),
                    "operation": request.get("operation"),
                    "status": "failed",
                    "error_type": type(exc).__name__,
                    "message": safe_message(exc),
                    **error_detail,
                },
            )
        except Exception:
            artifact_path = ""
        emit(
            "error",
            request_id=request.get("request_id"),
            run_item_id=request.get("run_item_id"),
            error_type=type(exc).__name__,
            message=safe_message(exc),
            **error_detail,
            traceback=safe_message(traceback.format_exc()),
            artifact_path=artifact_path,
        )
        raise SystemExit(1)
