"""账号生命周期管理 — 定时检测、自动续期、过期预警。"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, select

from core.account_graph import load_account_graphs, patch_account_graph
from core.account_validity import run_validity_check
from core.base_platform import AccountStatus, RegisterConfig
from core.db import AccountModel, AccountOverviewModel, engine
from core.platform_accounts import build_platform_account
from core.proxy_pool import proxy_pool
from core.registry import get

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return _utcnow().isoformat().replace("+00:00", "Z")


def _utcnow_ts() -> int:
    return int(_utcnow().timestamp())


# ---------------------------------------------------------------------------
# Account validity check
# ---------------------------------------------------------------------------

def check_accounts_validity(
    *,
    platform: str = "",
    limit: int = 100,
    log_fn=None,
) -> dict[str, int]:
    """Check validity of active accounts. Returns {valid, invalid, error, skipped}."""
    log = log_fn or logger.info

    with Session(engine) as session:
        q = select(AccountModel)
        if platform:
            q = q.where(AccountModel.platform == platform)
        q = q.order_by(AccountModel.created_at.desc(), AccountModel.id.desc())
        accounts = session.exec(q.limit(limit)).all()
        graphs = load_account_graphs(session, [int(a.id) for a in accounts if a.id])

    # Only check accounts that are in an active lifecycle state
    active_statuses = {"registered", "trial", "subscribed"}
    targets = [
        a for a in accounts
        if graphs.get(int(a.id or 0), {}).get("lifecycle_status") in active_statuses
    ]

    results = {"valid": 0, "invalid": 0, "error": 0, "skipped": len(accounts) - len(targets)}
    for acc in targets:
        try:
            platform_cls = get(acc.platform)
            plugin = platform_cls(config=RegisterConfig())
            with Session(engine) as session:
                current = session.get(AccountModel, acc.id)
                if not current:
                    continue
                account_obj = build_platform_account(session, current)

            check_result = run_validity_check(plugin, account_obj, allow_direct=False)
            outcome = check_result.get("outcome")
            with Session(engine) as session:
                model = session.get(AccountModel, acc.id)
                if model:
                    model.updated_at = _utcnow()
                    summary_updates = {
                        "checked_at": _utcnow_iso(),
                        "last_check_outcome": outcome,
                        "last_check_error_code": check_result.get("error_code", ""),
                        "last_check_http_status": check_result.get("http_status"),
                        "last_check_error": check_result.get("error", ""),
                    }
                    if outcome == "valid":
                        summary_updates["valid"] = True
                    elif outcome == "invalid_confirmed":
                        summary_updates["valid"] = False
                    if hasattr(plugin, "get_last_check_overview"):
                        summary_updates.update(plugin.get_last_check_overview() or {})
                    patch_account_graph(
                        session, model,
                        summary_updates=summary_updates,
                    )
                    session.add(model)
                    session.commit()
            if outcome == "valid":
                results["valid"] += 1
            elif outcome == "invalid_confirmed":
                results["invalid"] += 1
                log(f"  {acc.email} ({acc.platform}): 失效")
            else:
                results["error"] += 1
                log(f"  {acc.email} ({acc.platform}): check error {check_result.get('error_code', 'unknown')}")
        except Exception as exc:
            results["error"] += 1
            log(f"  {acc.email} ({acc.platform}): 检测异常 {exc}")

    log(f"检测完成: 有效 {results['valid']}, 失效 {results['invalid']}, "
        f"异常 {results['error']}, 跳过 {results['skipped']}")
    return results


# ---------------------------------------------------------------------------
# Token auto-refresh (ChatGPT-specific for now, extensible)
# ---------------------------------------------------------------------------

def refresh_expiring_tokens(
    *,
    platform: str = "",
    hours_before_expiry: int = 24,
    limit: int = 50,
    log_fn=None,
) -> dict[str, int]:
    """Refresh tokens that are about to expire within `hours_before_expiry` hours."""
    log = log_fn or logger.info
    results = {"refreshed": 0, "failed": 0, "skipped": 0}

    with Session(engine) as session:
        q = select(AccountModel)
        if platform:
            q = q.where(AccountModel.platform == platform)
        accounts = session.exec(q.limit(limit)).all()
        graphs = load_account_graphs(session, [int(a.id) for a in accounts if a.id])

    active_statuses = {"registered", "trial", "subscribed"}
    for acc in accounts:
        graph = graphs.get(int(acc.id or 0), {})
        if graph.get("lifecycle_status") not in active_statuses:
            results["skipped"] += 1
            continue

        # Currently only ChatGPT has token refresh support
        if acc.platform != "chatgpt":
            results["skipped"] += 1
            continue

        credentials = {
            c["key"]: c["value"]
            for c in (graph.get("credentials") or [])
            if c.get("scope") == "platform"
        }
        refresh_token = credentials.get("refresh_token", "")
        session_token = credentials.get("session_token", "")
        if not refresh_token and not session_token:
            results["skipped"] += 1
            continue

        try:
            from platforms.chatgpt.token_refresh import TokenRefreshManager

            class _Account:
                pass

            a = _Account()
            a.email = acc.email
            a.session_token = session_token
            a.refresh_token = refresh_token
            a.client_id = credentials.get("client_id", "")

            proxy = None  # Could be enhanced to use proxy pool
            manager = TokenRefreshManager(proxy_url=proxy)
            result = manager.refresh_account(a)

            if result.success:
                credential_updates = {}
                if result.access_token:
                    credential_updates["access_token"] = result.access_token
                if result.refresh_token:
                    credential_updates["refresh_token"] = result.refresh_token
                if result.id_token:
                    credential_updates["id_token"] = result.id_token
                if result.account_id:
                    credential_updates["account_id"] = result.account_id
                    credential_updates["chatgpt_account_id"] = result.account_id
                if result.expires_at:
                    credential_updates["expires_at"] = result.expires_at.isoformat().replace("+00:00", "Z")

                with Session(engine) as session:
                    model = session.get(AccountModel, acc.id)
                    if model and credential_updates:
                        if result.account_id:
                            model.user_id = result.account_id
                        model.updated_at = _utcnow()
                        patch_account_graph(
                            session, model,
                            credential_updates=credential_updates,
                            summary_updates={
                                "last_refresh_at": _utcnow_iso(),
                                "refresh_success": True,
                            },
                        )
                        session.add(model)
                        session.commit()
                results["refreshed"] += 1
                log(f"  ✓ {acc.email}: token 刷新成功")
            else:
                results["failed"] += 1
                log(f"  ✗ {acc.email}: {result.error_message}")
        except Exception as exc:
            results["failed"] += 1
            log(f"  ✗ {acc.email}: 刷新异常 {exc}")

    log(f"刷新完成: 成功 {results['refreshed']}, 失败 {results['failed']}, "
        f"跳过 {results['skipped']}")
    return results


# ---------------------------------------------------------------------------
# Trial expiry warning
# ---------------------------------------------------------------------------

def flag_expiring_trials(
    *,
    hours_warning: int = 48,
    log_fn=None,
) -> dict[str, int]:
    """Flag trial accounts that will expire within `hours_warning` hours."""
    log = log_fn or logger.info
    now_ts = _utcnow_ts()
    warning_ts = now_ts + hours_warning * 3600
    results = {"warned": 0, "expired": 0, "skipped": 0}

    with Session(engine) as session:
        overviews = session.exec(
            select(AccountOverviewModel)
            .where(AccountOverviewModel.lifecycle_status == "trial")
        ).all()

    for overview in overviews:
        summary = overview.get_summary()
        trial_end = int(summary.get("trial_end_time") or 0)
        if not trial_end:
            results["skipped"] += 1
            continue

        if trial_end < now_ts:
            # Already expired
            with Session(engine) as session:
                model = session.get(AccountModel, overview.account_id)
                if model:
                    model.updated_at = _utcnow()
                    patch_account_graph(
                        session, model,
                        lifecycle_status=AccountStatus.EXPIRED.value,
                        summary_updates={"expiry_warning": "expired"},
                    )
                    session.add(model)
                    session.commit()
            results["expired"] += 1
        elif trial_end < warning_ts:
            # Expiring soon
            hours_left = max(0, (trial_end - now_ts) // 3600)
            with Session(engine) as session:
                model = session.get(AccountModel, overview.account_id)
                if model:
                    model.updated_at = _utcnow()
                    patch_account_graph(
                        session, model,
                        summary_updates={
                            "expiry_warning": f"expiring_in_{hours_left}h",
                            "expiry_warning_hours": hours_left,
                        },
                    )
                    session.add(model)
                    session.commit()
            results["warned"] += 1
        else:
            results["skipped"] += 1

    log(f"过期预警: 已过期 {results['expired']}, 即将过期 {results['warned']}, "
        f"跳过 {results['skipped']}")
    return results


# ---------------------------------------------------------------------------
# ChatGPT token refresh + CPA sync + liveness check
# ---------------------------------------------------------------------------

def refresh_and_sync_cpa(
    *,
    platform: str = "chatgpt",
    limit: int = 200,
    log_fn=None,
) -> dict[str, int]:
    """
    刷新 ChatGPT 账号 token，检查存活状态，重新上传到 CPA。
    - 用 session_token 刷新 access_token
    - 用 /backend-api/me 检查存活
    - 存活账号重新生成 CPA JSON 并上传
    - 封禁账号标记为 disabled
    """
    log = log_fn or logger.info
    results = {"refreshed": 0, "uploaded": 0, "dead": 0, "skipped": 0, "error": 0}

    from curl_cffi import requests as cffi_requests
    import json

    from platforms.chatgpt.credentials import (
        account_id_from_token,
        codex_bundle_from_credentials,
        codex_credential_updates,
        complete_codex_bundle,
        decode_jwt_payload,
        infer_oauth_client_id,
    )
    from platforms.chatgpt.cpa_upload import generate_token_json

    # 读取 CPA 配置
    try:
        from core.config_store import config_store
        cpa_api_url = config_store.get("cpa_api_url", "")
        cpa_api_key = config_store.get("cpa_api_key", "")
    except Exception:
        cpa_api_url, cpa_api_key = "", ""

    # 获取所有活跃 chatgpt 账号
    with Session(engine) as session:
        q = select(AccountModel).where(AccountModel.platform == platform)
        q = q.order_by(AccountModel.created_at.desc()).limit(limit)
        accounts = session.exec(q).all()
        graphs = load_account_graphs(session, [int(a.id) for a in accounts if a.id])

    active_statuses = {"registered", "trial", "subscribed"}

    for acc in accounts:
        graph = graphs.get(int(acc.id or 0), {})
        if graph.get("lifecycle_status") not in active_statuses:
            results["skipped"] += 1
            continue

        credentials = {
            c["key"]: c["value"]
            for c in (graph.get("credentials") or [])
            if c.get("scope") == "platform"
        }
        session_token = credentials.get("session_token", "")
        saved_codex_bundle = codex_bundle_from_credentials(credentials)
        refresh_token = str(
            saved_codex_bundle.get("refresh_token")
            or credentials.get("refresh_token")
            or ""
        ).strip()
        if not refresh_token and not session_token:
            results["skipped"] += 1
            continue

        try:
            proxy = credentials.get("proxy", None)
            if not proxy:
                region = str((graph.get("overview") or {}).get("region") or "").strip()
                proxy = proxy_pool.get_next(region=region)
            if not proxy:
                results["error"] += 1
                log(f"  {acc.email}: no proxy available; liveness check skipped")
                continue
            access_token = ""
            rotated_refresh_token = ""
            refreshed_id_token = ""
            refreshed_account_id = ""
            refreshed_expires_at = None
            refreshed_client_id = ""
            new_session = session_token
            if refresh_token:
                from platforms.chatgpt.token_refresh import TokenRefreshManager

                class _Account:
                    pass

                account_for_refresh = _Account()
                account_for_refresh.email = acc.email
                account_for_refresh.session_token = session_token
                account_for_refresh.refresh_token = refresh_token
                account_for_refresh.access_token = (
                    saved_codex_bundle.get("access_token")
                    or credentials.get("access_token", "")
                )
                account_for_refresh.id_token = (
                    saved_codex_bundle.get("id_token")
                    or credentials.get("id_token", "")
                )
                account_for_refresh.client_id = infer_oauth_client_id(
                    credentials,
                    access_token=account_for_refresh.access_token,
                    id_token=account_for_refresh.id_token,
                )
                account_for_refresh.codex_access_token = saved_codex_bundle.get("access_token", "")
                account_for_refresh.codex_refresh_token = saved_codex_bundle.get("refresh_token", "")
                account_for_refresh.codex_id_token = saved_codex_bundle.get("id_token", "")
                account_for_refresh.codex_client_id = saved_codex_bundle.get("client_id", "")
                result = TokenRefreshManager(proxy_url=proxy).refresh_account(account_for_refresh)
                if not result.success:
                    log(f"  ✗ {acc.email}: RT 和其他刷新方式均失败: {result.error_message}")
                    results["error"] += 1
                    continue
                access_token = result.access_token
                rotated_refresh_token = result.refresh_token or refresh_token
                refreshed_id_token = result.id_token
                refreshed_account_id = result.account_id
                refreshed_expires_at = result.expires_at
                refreshed_client_id = result.client_id or account_for_refresh.client_id
                if not refreshed_id_token and refreshed_client_id == saved_codex_bundle.get("client_id"):
                    refreshed_id_token = saved_codex_bundle.get("id_token", "")
            else:
                s = cffi_requests.Session(impersonate="chrome120", proxy=proxy)
                s.cookies.set(
                    "__Secure-next-auth.session-token",
                    session_token,
                    domain=".chatgpt.com",
                    path="/",
                )
                resp = s.get(
                    "https://chatgpt.com/api/auth/session",
                    headers={"accept": "application/json"},
                    timeout=30,
                )

                if resp.status_code != 200:
                    log(f"  ✗ {acc.email}: session 刷新失败 HTTP {resp.status_code}")
                    results["error"] += 1
                    continue

                data = resp.json()
                access_token = data.get("accessToken", "")
                if not access_token:
                    log(f"  ✗ {acc.email}: 无 accessToken")
                    results["error"] += 1
                    continue
                refreshed_id_token = str(
                    data.get("id_token") or data.get("idToken") or ""
                ).strip()
                expires_value = data.get("expires") or data.get("expires_at")
                if expires_value:
                    try:
                        refreshed_expires_at = datetime.fromisoformat(
                            str(expires_value).replace("Z", "+00:00")
                        )
                        if refreshed_expires_at.tzinfo is None:
                            refreshed_expires_at = refreshed_expires_at.replace(tzinfo=timezone.utc)
                        else:
                            refreshed_expires_at = refreshed_expires_at.astimezone(timezone.utc)
                    except (TypeError, ValueError):
                        refreshed_expires_at = None
                new_session = s.cookies.get("__Secure-next-auth.session-token") or session_token

            token_payload = decode_jwt_payload(access_token)
            token_auth = token_payload.get("https://api.openai.com/auth", {})
            if not isinstance(token_auth, dict):
                token_auth = {}
            refreshed_account_id = refreshed_account_id or str(
                token_auth.get("chatgpt_account_id") or token_auth.get("account_id") or ""
            ).strip()
            if not refreshed_expires_at:
                exp_timestamp = token_payload.get("exp")
                if isinstance(exp_timestamp, (int, float)) and exp_timestamp > 0:
                    refreshed_expires_at = datetime.fromtimestamp(exp_timestamp, tz=timezone.utc)

            results["refreshed"] += 1

            # 更新 credential
            credential_updates = {"access_token": access_token}
            if new_session != session_token:
                credential_updates["session_token"] = new_session
            if rotated_refresh_token:
                credential_updates["refresh_token"] = rotated_refresh_token
            if refreshed_id_token:
                credential_updates["id_token"] = refreshed_id_token
            if refreshed_client_id:
                credential_updates["client_id"] = refreshed_client_id
            if refreshed_account_id:
                credential_updates["account_id"] = refreshed_account_id
                credential_updates["chatgpt_account_id"] = refreshed_account_id
            if refreshed_expires_at:
                credential_updates["expires_at"] = refreshed_expires_at.isoformat().replace("+00:00", "Z")

            refreshed_codex_bundle = complete_codex_bundle(
                access_token=access_token,
                refresh_token=rotated_refresh_token or refresh_token,
                id_token=refreshed_id_token,
                client_id=refreshed_client_id,
                account_id=refreshed_account_id,
                expires_at=refreshed_expires_at,
                last_refresh=_utcnow_iso(),
            )
            if refreshed_codex_bundle:
                credential_updates.update(codex_credential_updates(refreshed_codex_bundle))
            elif saved_codex_bundle:
                credential_updates.update(codex_credential_updates(saved_codex_bundle))

            with Session(engine) as sess:
                model = sess.get(AccountModel, acc.id)
                if model:
                    if refreshed_account_id:
                        model.user_id = refreshed_account_id
                    model.updated_at = _utcnow()
                    patch_account_graph(
                        sess, model,
                        credential_updates=credential_updates,
                        summary_updates={"last_refresh_at": _utcnow_iso(), "refresh_success": True},
                    )
                    sess.add(model)
                    sess.commit()

            # 2. 检查存活
            check_resp = cffi_requests.get(
                "https://chatgpt.com/backend-api/me",
                headers={"authorization": f"Bearer {access_token}", "accept": "application/json"},
                proxy=proxy, timeout=15, impersonate="chrome120",
            )

            if check_resp.status_code != 200:
                err_detail = ""
                try:
                    err_detail = str(check_resp.json().get("detail", ""))[:80]
                except Exception:
                    err_detail = check_resp.text[:80]
                log(f"  ✗ {acc.email}: 已封禁 ({check_resp.status_code}: {err_detail})")
                confirmed_unauthorized = check_resp.status_code == 401
                if confirmed_unauthorized:
                    results["dead"] += 1
                else:
                    results["error"] += 1
                with Session(engine) as sess:
                    model = sess.get(AccountModel, acc.id)
                    if model:
                        patch_account_graph(
                            sess, model,
                            lifecycle_status=AccountStatus.INVALID.value if confirmed_unauthorized else None,
                            summary_updates={
                                "last_check_outcome": "invalid_confirmed" if confirmed_unauthorized else "check_error",
                                "last_check_error_code": "unauthorized" if confirmed_unauthorized else f"http_{check_resp.status_code}",
                                "last_check_http_status": check_resp.status_code,
                                "last_check_error": err_detail,
                                **(
                                    {
                                        "deactivated_at": _utcnow_iso(),
                                        "deactivated_reason": err_detail,
                                    }
                                    if confirmed_unauthorized
                                    else {}
                                ),
                            },
                        )
                        sess.add(model)
                        sess.commit()
                continue

            # 3. 上传到 CPA
            if cpa_api_url and cpa_api_key:
                cpa_bundle = refreshed_codex_bundle or saved_codex_bundle
                if not cpa_bundle:
                    results["error"] += 1
                    log(f"  ✗ {acc.email}: 缺少完整 Codex 凭证，跳过 CPA 上传")
                    continue
                token_data = generate_token_json(
                    type(
                        "_CPAAccount",
                        (),
                        {
                            "email": acc.email,
                            "access_token": cpa_bundle["access_token"],
                            "refresh_token": cpa_bundle["refresh_token"],
                            "id_token": cpa_bundle["id_token"],
                            "client_id": cpa_bundle["client_id"],
                            "account_id": (
                                cpa_bundle.get("account_id")
                                or account_id_from_token(cpa_bundle["access_token"])
                                or account_id_from_token(cpa_bundle["id_token"])
                            ),
                            "expires_at": cpa_bundle.get("expires_at", ""),
                            "last_refresh": cpa_bundle.get("last_refresh", ""),
                        },
                    )()
                )
                token_data["disabled"] = False

                from urllib.parse import quote
                upload_url = f"{cpa_api_url.rstrip('/')}/v0/management/auth-files?name={quote(acc.email + '.json')}"
                upload_resp = cffi_requests.post(
                    upload_url,
                    headers={"Authorization": f"Bearer {cpa_api_key}", "Content-Type": "application/json"},
                    data=json.dumps(token_data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                    verify=False, timeout=30, impersonate="chrome110",
                )
                if upload_resp.status_code in (200, 201, 207):
                    results["uploaded"] += 1
                    log(f"  ✓ {acc.email}: 刷新+上传成功")
                else:
                    log(f"  ✗ {acc.email}: 上传失败 HTTP {upload_resp.status_code}")
            else:
                log(f"  ✓ {acc.email}: 刷新成功 (CPA 未配置)")

            time.sleep(0.5)

        except Exception as exc:
            results["error"] += 1
            log(f"  ✗ {acc.email}: 异常 {exc}")

    log(f"[CPA Sync] 刷新 {results['refreshed']}, 上传 {results['uploaded']}, "
        f"封禁 {results['dead']}, 跳过 {results['skipped']}, 错误 {results['error']}")
    return results


# ---------------------------------------------------------------------------
# Lifecycle manager (combines all periodic tasks)
# ---------------------------------------------------------------------------

def _cpa_sync_configured() -> bool:
    try:
        from core.config_store import config_store
        return bool(
            str(config_store.get("cpa_api_url", "") or "").strip()
            and str(config_store.get("cpa_api_key", "") or "").strip()
        )
    except Exception:
        return False

class LifecycleManager:
    """Runs periodic lifecycle tasks in a background thread."""

    def __init__(
        self,
        *,
        check_interval_hours: float = 6,
        refresh_interval_hours: float = 12,
        cpa_sync_interval_hours: float = 6,
        warning_hours: int = 48,
    ):
        self.check_interval = check_interval_hours * 3600
        self.refresh_interval = refresh_interval_hours * 3600
        self.cpa_sync_interval = cpa_sync_interval_hours * 3600
        self.warning_hours = warning_hours
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_check = 0.0
        self._last_refresh = 0.0
        self._last_cpa_sync = 0.0

    def start(self):
        if self._running:
            return
        self._running = True
        # Do not launch a destructive full scan immediately after every restart.
        now = time.time()
        self._last_check = now
        self._last_refresh = now
        self._last_cpa_sync = now
        self._thread = threading.Thread(target=self._loop, daemon=True, name="lifecycle-manager")
        self._thread.start()
        print("[LifecycleManager] 已启动")

    def stop(self):
        self._running = False

    def _loop(self):
        # Wait a bit before first run to let the app fully initialize
        time.sleep(30)
        while self._running:
            now = time.time()
            try:
                # Trial expiry warnings — run every cycle
                flag_expiring_trials(hours_warning=self.warning_hours)

                # Validity check
                if now - self._last_check >= self.check_interval:
                    print("[LifecycleManager] 开始账号有效性检测...")
                    check_accounts_validity()
                    self._last_check = now

                # Token refresh
                if now - self._last_refresh >= self.refresh_interval:
                    print("[LifecycleManager] 开始 token 自动续期...")
                    refresh_expiring_tokens()
                    self._last_refresh = now

                # CPA sync (刷新 token + 存活检查 + 上传)
                if now - self._last_cpa_sync >= self.cpa_sync_interval and _cpa_sync_configured():
                    print("[LifecycleManager] 开始 CPA 同步 (刷新+检查+上传)...")
                    refresh_and_sync_cpa()
                    self._last_cpa_sync = now

            except Exception as exc:
                print(f"[LifecycleManager] 错误: {exc}")

            # Sleep in small increments so stop() is responsive
            for _ in range(60):
                if not self._running:
                    break
                time.sleep(1)


lifecycle_manager = LifecycleManager()
