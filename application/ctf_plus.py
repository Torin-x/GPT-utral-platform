from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from domain.accounts import AccountUpdateCommand
from infrastructure.accounts_repository import AccountsRepository
from platforms.chatgpt.constants import CODEX_CLIENT_ID, CODEX_REDIRECT_URI, CODEX_SCOPE, OAUTH_TOKEN_URL
from platforms.chatgpt.oauth import generate_oauth_url, submit_callback_url
from workbenches.icloud_mailbox import (
    ICLOUD_API_BASE,
    build_icloud_verification_code_url,
    icloud_base_url_from_code_url,
)


def _codex_mailbox_material(account: Any) -> dict[str, str]:
    email = str(getattr(account, "email", "") or "").strip()
    expected = email.casefold()
    for item in list(getattr(account, "provider_accounts", None) or []):
        if str(item.get("provider_type") or "").strip().lower() != "mailbox":
            continue
        login = str(item.get("login_identifier") or email).strip()
        if login and login.casefold() != expected:
            continue
        credentials = dict(item.get("credentials") or {})
        source = str(item.get("provider_name") or "").strip().lower()
        access_key = str(credentials.get("access_key") or "").strip()
        # Older imports stored iCloud mailboxes in the generic API provider.
        # Promote them by their address and pickup key so Codex uses the
        # X-Access-Key mailbox client instead of the plain code_url client.
        if email.casefold().endswith("@icloud.com") and access_key:
            source = "icloud"
        if source not in {"outlook", "generic_api", "icloud"}:
            continue
        material = {"source": source, "email": email}
        keys = (
            ("password", "client_id", "refresh_token")
            if source == "outlook"
            else ("base_url", "code_url", "access_key")
            if source == "icloud"
            else ("code_url",)
        )
        for key in keys:
            value = str(credentials.get(key) or "").strip()
            if value:
                material[key] = value
        if source == "icloud":
            base_url = str(material.get("base_url") or "").strip()
            if not base_url:
                base_url = (
                    icloud_base_url_from_code_url(material.get("code_url"))
                    if material.get("code_url")
                    else ICLOUD_API_BASE
                )
                material["base_url"] = base_url
            material.setdefault("code_url", build_icloud_verification_code_url(base_url))
            if not material.get("access_key"):
                continue
        elif source == "generic_api" and not material.get("code_url"):
            continue
        return material
    return {}


def _codex_password_totp_material(account: Any) -> dict[str, str]:
    password = str(getattr(account, "password", "") or "").strip()
    totp_secret = ""
    for item in list(getattr(account, "credentials", None) or []):
        if str(item.get("scope") or "").strip().lower() != "platform":
            continue
        if str(item.get("key") or "").strip().lower() not in {"totp", "totp_secret"}:
            continue
        totp_secret = str(item.get("value") or "").strip()
        if totp_secret:
            break
    if not password or not totp_secret:
        return {}
    return {"password": password, "totp_secret": totp_secret}


def _legacy_sms_bridge_config(
    *,
    sms_provider: str,
    sms_service: str,
    sms_country: str,
) -> dict[str, Any]:
    from infrastructure.provider_settings_repository import ProviderSettingsRepository

    settings_repository = ProviderSettingsRepository()
    provider_key = str(sms_provider or "").strip().lower()
    if not provider_key:
        provider_key = str(
            settings_repository.get_default_provider_key("sms") or ""
        ).strip().lower()
    if not provider_key:
        return {}

    canonical_keys = {
        "smsbower": "smsbower_api",
        "herosms": "herosms_api",
        "sms_activate": "sms_activate_api",
    }
    settings_key = canonical_keys.get(provider_key, provider_key)
    settings = settings_repository.resolve_runtime_settings(
        "sms",
        settings_key,
        {},
    )
    aliases = {
        "smsbower_api": "smsbower",
        "herosms_api": "herosms",
        "sms_activate_api": "sms_activate",
    }
    normalized = aliases.get(provider_key, provider_key)
    bridge: dict[str, Any] = {}

    if normalized == "smsbower":
        bridge["legacy_sms_provider"] = "smsbower"
        bridge["legacy_smsbower_api_base"] = str(
            settings.get("smsbower_api_base")
            or "https://smsbower.page/stubs/handler_api.php"
        )
        api_key = settings.get("smsbower_api_key") or settings.get("sms_api_key")
    elif normalized == "herosms":
        # The vendored client uses its handler-compatible path for HeroSMS.
        bridge["legacy_sms_provider"] = "grizzly"
        bridge["legacy_sms_api_base"] = str(
            settings.get("herosms_api_base")
            or "https://hero-sms.com/stubs/handler_api.php"
        )
        api_key = settings.get("herosms_api_key") or settings.get("sms_api_key")
    elif normalized in {"sms_activate", "grizzly"}:
        bridge["legacy_sms_provider"] = "grizzly"
        bridge["legacy_sms_api_base"] = str(
            settings.get("sms_activate_api_base")
            or settings.get("sms_api_base")
            or "https://api.sms-activate.guru/stubs/handler_api.php"
        )
        api_key = (
            settings.get("sms_activate_api_key")
            or settings.get("sms_api_key")
        )
    elif normalized == "l":
        bridge["legacy_sms_provider"] = "l"
        api_key = ""
    else:
        # Unknown/new providers should not silently replace a working legacy
        # runtime configuration.
        return {}

    if str(api_key or "").strip():
        bridge["legacy_sms_api_key"] = str(api_key).strip()

    service = str(
        sms_service
        or settings.get("sms_service")
        or settings.get(f"{normalized}_service")
        or settings.get(f"{normalized}_default_service")
        or ""
    ).strip()
    country = str(
        sms_country
        or settings.get("sms_country")
        or settings.get(f"{normalized}_country")
        or settings.get(f"{normalized}_default_country")
        or ""
    ).strip()
    if service:
        bridge["legacy_sms_service"] = service
    country_pool_value = (
        settings.get(f"{normalized}_country_pool")
        or settings.get("sms_country_pool")
        or []
    )
    if isinstance(country_pool_value, str):
        country_pool = [
            value.strip()
            for value in country_pool_value.replace(",", "\n").splitlines()
            if value.strip()
        ]
    else:
        country_pool = [
            str(value or "").strip()
            for value in country_pool_value
            if str(value or "").strip()
        ]
    if country:
        bridge["legacy_sms_country"] = country
        bridge["legacy_sms_country_pool"] = (
            [country] if str(sms_country or "").strip() else country_pool or [country]
        )

    for source_key, target_key in (
        (f"{normalized}_min_price", "legacy_sms_min_price"),
        (f"{normalized}_max_price", "legacy_sms_max_price"),
        (f"{normalized}_max_retries", "legacy_sms_max_retries"),
        (f"{normalized}_code_wait", "legacy_sms_code_wait"),
        (f"{normalized}_poll_interval", "legacy_sms_poll_interval"),
        (f"{normalized}_request_timeout", "legacy_sms_request_timeout"),
        ("sms_min_price", "legacy_sms_min_price"),
        ("sms_max_price", "legacy_sms_max_price"),
        ("sms_max_retries", "legacy_sms_max_retries"),
        ("sms_code_wait", "legacy_sms_code_wait"),
        ("sms_poll_interval", "legacy_sms_poll_interval"),
        ("sms_request_timeout", "legacy_sms_request_timeout"),
    ):
        value = settings.get(source_key)
        if value not in (None, "") and target_key not in bridge:
            bridge[target_key] = value
    return bridge


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def is_ctf_exported(overview: dict[str, Any] | None) -> bool:
    data = dict(overview or {}).get("ctf_gpt_plus")
    return isinstance(data, dict) and data.get("exported") is True


def _parse_callback_token_payload(callback_url: str) -> dict[str, str]:
    parsed = urlparse(str(callback_url or "").strip())
    query = parse_qs(parsed.query, keep_blank_values=True)
    fragment = parse_qs(parsed.fragment, keep_blank_values=True)
    values = {**query, **fragment}
    payload: dict[str, str] = {}
    for source, target in (
        ("access_token", "access_token"),
        ("accessToken", "access_token"),
        ("refresh_token", "refresh_token"),
        ("refreshToken", "refresh_token"),
        ("id_token", "id_token"),
        ("idToken", "id_token"),
        ("account_id", "account_id"),
        ("accountId", "account_id"),
        ("chatgpt_account_id", "account_id"),
        ("email", "email"),
        ("expired", "expired"),
        ("expires_at", "expired"),
        ("last_refresh", "last_refresh"),
    ):
        raw = values.get(source, [""])
        value = str(raw[0] if raw else "").strip()
        if value:
            payload[target] = value
    return payload


@dataclass(slots=True)
class OAuthSession:
    account_id: int
    state: str
    code_verifier: str
    created_at: float


class CtfPlusAccountsService:
    def __init__(self, repository: AccountsRepository | None = None):
        self.repository = repository or AccountsRepository()
        self._oauth_sessions: dict[int, OAuthSession] = {}

    def mark_exported(self, *, ids: list[int], exported: bool = True) -> dict[str, Any]:
        updated: list[int] = []
        for account_id in [int(item) for item in ids or [] if int(item or 0) > 0]:
            account = self.repository.get(account_id)
            if not account:
                continue
            self.repository.update(
                account_id,
                AccountUpdateCommand(
                    overview={
                        "ctf_gpt_plus": {
                            "exported": bool(exported),
                            "exported_at": _utcnow_iso() if exported else "",
                        }
                    }
                ),
            )
            updated.append(account_id)
        return {"ok": True, "updated_ids": updated, "exported": bool(exported)}

    def start_codex_oauth(self, *, account_id: int) -> dict[str, Any]:
        account = self.repository.get(int(account_id))
        if not account:
            raise ValueError("account not found")
        oauth = generate_oauth_url(
            redirect_uri=CODEX_REDIRECT_URI,
            scope=CODEX_SCOPE,
            client_id=CODEX_CLIENT_ID,
        )
        self._oauth_sessions[int(account_id)] = OAuthSession(
            account_id=int(account_id),
            state=oauth.state,
            code_verifier=oauth.code_verifier,
            created_at=time.time(),
        )
        return {
            "account_id": int(account_id),
            "email": account.email,
            "auth_url": oauth.auth_url,
            "state": oauth.state,
        }

    def complete_codex_oauth(self, *, account_id: int, callback_url: str) -> dict[str, Any]:
        account = self.repository.get(int(account_id))
        if not account:
            raise ValueError("account not found")
        payload = _parse_callback_token_payload(callback_url)
        if not payload.get("access_token"):
            session = self._oauth_sessions.get(int(account_id))
            if not session:
                raise ValueError("oauth session not found, start OAuth first")
            payload = json.loads(
                submit_callback_url(
                    callback_url=callback_url,
                    expected_state=session.state,
                    code_verifier=session.code_verifier,
                    redirect_uri=CODEX_REDIRECT_URI,
                    client_id=CODEX_CLIENT_ID,
                    token_url=OAUTH_TOKEN_URL,
                )
            )
        self._persist_codex_tokens(account_id=int(account_id), payload=payload)
        self._oauth_sessions.pop(int(account_id), None)
        return {"ok": True, "account_id": int(account_id), "email": account.email}

    def run_codex_oauth_browser(
        self,
        *,
        account_id: int,
        browser_mode: str = "legacy_cloak",
        cloak_headed: bool = False,
        bit_profile_id: str = "",
        local_proxy: str = "",
        sms_provider: str = "",
        sms_service: str = "",
        sms_country: str = "",
        log_fn: Callable[[str], Any] | None = None,
        should_cancel: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        account = self.repository.get(int(account_id))
        if not account:
            raise ValueError("account not found")
        log = log_fn or (lambda _message: None)
        normalized_browser_mode = str(browser_mode or "legacy_cloak").strip().lower()
        if normalized_browser_mode in {"legacy", "legacy_cloak", "old_project", "source_project"}:
            resolved_proxy = str(local_proxy or "").strip()
            bridge_config = (
                {
                    "local_proxy": resolved_proxy,
                    "outlook_proxy": resolved_proxy,
                    "sms_proxy": resolved_proxy,
                }
                if resolved_proxy
                else {}
            )
            bridge_config.update(
                _legacy_sms_bridge_config(
                    sms_provider=sms_provider,
                    sms_service=sms_service,
                    sms_country=sms_country,
                )
            )
            if cloak_headed:
                bridge_config["cloak_headless"] = False
            input_data: dict[str, Any] = {"email": account.email}
            input_data.update(_codex_password_totp_material(account))
            mailbox = _codex_mailbox_material(account)
            if mailbox:
                input_data["mailbox"] = mailbox
            from services.legacy_engine_bridge import legacy_engine_bridge

            log(f"准备为 {account.email} 执行旧项目 Codex OAuth（Cloak）")
            result = legacy_engine_bridge.run(
                "codex.oauth",
                run_item_id=int(account_id),
                input_data=input_data,
                config=bridge_config,
                on_event=lambda event: log(
                    str(event.get("message") or event.get("line") or "")
                ) if str(event.get("message") or event.get("line") or "").strip() else None,
                should_cancel=should_cancel,
                timeout=1800,
            )
            status = str(result.get("status") or "failed").strip().lower()
            if not result.get("ok"):
                if status in {"stopped", "cancelled", "canceled"}:
                    raise RuntimeError("用户请求停止 Codex 补跑")
                raise ValueError(str(result.get("message") or f"Codex OAuth failed: {status}"))
            credentials = dict(result.get("credentials") or {})
            if not credentials.get("access_token"):
                raise ValueError("旧项目 Codex OAuth 已完成，但本地未取得可导出的授权文件")
            self._persist_codex_tokens(account_id=int(account_id), payload=credentials)
            log(f"旧项目 Codex OAuth 成功，已保存 token: {account.email}")
            return {"ok": True, "account_id": int(account_id), "email": account.email}

        if not account.password:
            raise ValueError("account password is empty")

        acquired_profile_id = ""
        phone_cleanup: Callable[[], Any] | None = None
        from application.bitbrowser_profiles import acquire_profile_for_browser_mode, release_acquired_profile
        from core.base_sms import HERO_SMS_DEFAULT_SERVICE, create_phone_callbacks
        from infrastructure.provider_settings_repository import ProviderSettingsRepository
        from platforms._browser_backend import parse_checkout_mode
        from platforms.chatgpt.browser_register import ChatGPTBrowserRegister

        try:
            settings_repository = ProviderSettingsRepository()
            provider_key = str(sms_provider or "").strip()
            provider_source = "task override"
            if not provider_key:
                provider_key = str(
                    settings_repository.get_default_provider_key("sms") or ""
                ).strip()
                provider_source = "global default"
            if not provider_key:
                raise ValueError("SMS provider is not configured")
            overrides = {
                key: value
                for key, value in {
                    "sms_service": str(sms_service or "").strip(),
                    "sms_country": str(sms_country or "").strip(),
                }.items()
                if value
            }
            sms_settings = settings_repository.resolve_runtime_settings(
                "sms",
                provider_key,
                overrides,
            )
            resolved_service = str(
                sms_service
                or sms_settings.get("sms_service")
                or sms_settings.get("herosms_service")
                or sms_settings.get("herosms_default_service")
                or sms_settings.get("smsbower_service")
                or sms_settings.get("smsbower_default_service")
                or sms_settings.get("sms_activate_service")
                or sms_settings.get("sms_activate_default_service")
                or HERO_SMS_DEFAULT_SERVICE
            ).strip() or HERO_SMS_DEFAULT_SERVICE
            resolved_country = str(
                sms_country
                or sms_settings.get("sms_country")
                or sms_settings.get("phone_country")
                or sms_settings.get("herosms_country")
                or sms_settings.get("herosms_default_country")
                or sms_settings.get("smsbower_country")
                or sms_settings.get("smsbower_default_country")
                or sms_settings.get("sms_activate_country")
                or sms_settings.get("sms_activate_default_country")
                or ""
            ).strip()
            phone_callback, phone_cleanup = create_phone_callbacks(
                provider_key,
                sms_settings,
                service=resolved_service,
                country=resolved_country,
                log_fn=log,
            )
            log(
                "Codex OAuth SMS callback ready: "
                f"provider={provider_key} source={provider_source} "
                f"service={resolved_service} country={resolved_country or 'default'}"
            )
            if str(browser_mode or "").startswith("bitbrowser_"):
                bit_profile_id, acquired_profile_id = acquire_profile_for_browser_mode(
                    browser_mode,
                    fallback=bit_profile_id,
                    log_fn=log,
                )
            backend_config = parse_checkout_mode(browser_mode, bit_profile_id=bit_profile_id)
            log(f"准备为 {account.email} 执行 Codex OAuth，浏览器模式 {browser_mode}")
            worker = ChatGPTBrowserRegister(
                headless=backend_config.is_headless,
                phone_callback=phone_callback,
                log_fn=log,
                backend_config=backend_config,
            )
            result = worker._retry_oauth_fresh_browser(account.email, account.password)
            if not isinstance(result, dict) or not result.get("access_token"):
                raise ValueError("Codex OAuth did not return usable tokens")
            self._persist_codex_tokens(account_id=int(account_id), payload=result)
            log(f"Codex OAuth 成功，已保存 token: {account.email}")
            return {"ok": True, "account_id": int(account_id), "email": account.email}
        finally:
            if callable(phone_cleanup):
                try:
                    phone_cleanup()
                except Exception as exc:
                    log(f"Codex OAuth SMS cleanup failed: {type(exc).__name__}")
            if acquired_profile_id:
                release_acquired_profile(acquired_profile_id, log_fn=log)

    def _persist_codex_tokens(self, *, account_id: int, payload: dict[str, Any]) -> None:
        account = self.repository.get(int(account_id))
        if not account:
            raise ValueError("account not found")
        credential_updates = {
            key: value
            for key, value in {
                "access_token": payload.get("access_token") or payload.get("accessToken") or "",
                "refresh_token": payload.get("refresh_token") or payload.get("refreshToken") or "",
                "id_token": payload.get("id_token") or payload.get("idToken") or "",
                "account_id": payload.get("account_id")
                or payload.get("accountId")
                or payload.get("chatgpt_account_id")
                or "",
            }.items()
            if value
        }
        access_token = str(credential_updates.get("access_token") or "").strip()
        expires_at = str(
            payload.get("expires_at")
            or payload.get("expired")
            or ""
        ).strip()
        if expires_at:
            credential_updates["expires_at"] = expires_at
        if access_token and not credential_updates.get("id_token"):
            credential_updates["id_token"] = access_token
        if access_token and not credential_updates.get("account_id"):
            try:
                from platforms.chatgpt.token_refresh import account_id_from_token

                derived_account_id = account_id_from_token(access_token)
            except Exception:
                derived_account_id = ""
            if derived_account_id:
                credential_updates["account_id"] = derived_account_id
        if not credential_updates:
            raise ValueError("callback url did not contain usable tokens")
        codex_overview = dict((account.overview or {}).get("codex_oauth") or {})
        codex_overview.update(
            {
                "refreshed_at": _utcnow_iso(),
                "email": str(payload.get("email") or account.email),
                "expired": str(payload.get("expired") or payload.get("expires_at") or ""),
            }
        )
        self.repository.update(
            int(account_id),
            AccountUpdateCommand(
                user_id=str(credential_updates.get("account_id") or "") or None,
                credentials=credential_updates,
                primary_token=credential_updates.get("access_token"),
                overview={"codex_oauth": codex_overview},
            ),
        )
