from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlmodel import Session, select

from core.db import ProviderSettingModel, engine
from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository


_LEGACY_PROVIDER_DEFINITION_KEYS = {
    ("sms", "herosms"): "herosms_api",
    ("sms", "sms_activate"): "sms_activate_api",
    ("sms", "smsbower"): "smsbower_api",
}


def _canonical_provider_key(provider_type: str, provider_key: str) -> str:
    normalized_type = str(provider_type or "").strip()
    normalized_key = str(provider_key or "").strip()
    return _LEGACY_PROVIDER_DEFINITION_KEYS.get(
        (normalized_type, normalized_key),
        normalized_key,
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _escape_env_value(value: str) -> str:
    escaped = (
        str(value or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )
    return f'"{escaped}"'


def _write_legacy_env_values(path: Path, updates: dict[str, str]) -> None:
    if not path.exists() or not updates:
        return
    lines = path.read_text(encoding="utf-8").splitlines()
    remaining = dict(updates)
    output: list[str] = []
    key_pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
    for line in lines:
        match = key_pattern.match(line)
        if not match or match.group(1) not in remaining:
            output.append(line)
            continue
        key = match.group(1)
        output.append(f"{key}={_escape_env_value(remaining.pop(key))}")
    if remaining:
        if output and output[-1].strip():
            output.append("")
        output.append("# ---- synced from SMS provider settings ----")
        for key, value in remaining.items():
            output.append(f"{key}={_escape_env_value(value)}")
    temp_path = path.with_name(f"{path.name}.provider-settings.tmp")
    temp_path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
    temp_path.replace(path)


class ProviderSettingsRepository:
    def __init__(self, definitions: ProviderDefinitionsRepository | None = None):
        self.definitions = definitions or ProviderDefinitionsRepository()

    def list_by_type(self, provider_type: str) -> list[ProviderSettingModel]:
        with Session(engine) as session:
            return session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == provider_type)
                .order_by(ProviderSettingModel.id)
            ).all()

    def get(self, setting_id: int) -> ProviderSettingModel | None:
        with Session(engine) as session:
            return session.get(ProviderSettingModel, setting_id)

    def get_by_key(self, provider_type: str, provider_key: str) -> ProviderSettingModel | None:
        canonical_key = _canonical_provider_key(provider_type, provider_key)
        with Session(engine) as session:
            item = session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == provider_type)
                .where(ProviderSettingModel.provider_key == canonical_key)
            ).first()
            if item or canonical_key == provider_key:
                return item
            return session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == provider_type)
                .where(ProviderSettingModel.provider_key == provider_key)
            ).first()

    def resolve_runtime_settings(self, provider_type: str, provider_key: str, overrides: dict | None = None) -> dict:
        canonical_key = _canonical_provider_key(provider_type, provider_key)
        definition = self.definitions.get_by_key(provider_type, canonical_key)
        item = self.get_by_key(provider_type, canonical_key)
        payload: dict = {}
        if definition:
            for field in definition.get_fields():
                field_key = str(field.get("key") or "").strip()
                if not field_key:
                    continue
                default_value = field.get("default_value")
                if default_value not in (None, ""):
                    payload[field_key] = default_value
        if item:
            payload.update(item.get_config())
            payload.update(item.get_auth())
        payload.update(dict(overrides or {}))
        return payload

    def list_enabled(self, provider_type: str) -> list[ProviderSettingModel]:
        with Session(engine) as session:
            items = session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == provider_type)
                .where(ProviderSettingModel.enabled == True)  # noqa: E712
                .order_by(ProviderSettingModel.id)
            ).all()
        return sorted(items, key=lambda item: (not bool(item.is_default), int(item.id or 0)))

    def get_enabled_captcha_order(self) -> list[str]:
        configured = [
            item.provider_key
            for item in self.list_enabled("captcha")
            if item.provider_key not in {"", "manual", "local_solver"}
        ]
        merged: list[str] = []
        for key in configured:
            normalized = str(key or "").strip()
            if not normalized or normalized in {"manual", "local_solver"} or normalized in merged:
                continue
            merged.append(normalized)
        return merged

    def get_default_provider_key(self, provider_type: str, *, enabled_only: bool = True) -> str:
        items = self.list_enabled(provider_type) if enabled_only else self.list_by_type(provider_type)
        return str(items[0].provider_key or "") if items else ""

    def delete(self, setting_id: int) -> bool:
        with Session(engine) as session:
            item = session.get(ProviderSettingModel, setting_id)
            if not item:
                return False
            provider_type = item.provider_type
            is_default = bool(item.is_default)
            session.delete(item)
            session.commit()

            remaining = session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == provider_type)
                .order_by(ProviderSettingModel.id)
            ).all()
            if is_default and remaining:
                fallback = remaining[0]
                fallback.is_default = True
                fallback.updated_at = _utcnow()
                session.add(fallback)
                session.commit()
                self._sync_legacy_config(provider_type, fallback)
            return True

    def save(
        self,
        *,
        setting_id: int | None,
        provider_type: str,
        provider_key: str,
        display_name: str,
        auth_mode: str,
        enabled: bool,
        is_default: bool,
        config: dict,
        auth: dict,
        metadata: dict,
    ) -> ProviderSettingModel:
        provider_type = str(provider_type or "").strip()
        provider_key = _canonical_provider_key(provider_type, provider_key)
        definition = self.definitions.get_by_key(provider_type, provider_key)
        if not definition:
            definition_key = _LEGACY_PROVIDER_DEFINITION_KEYS.get(
                (str(provider_type or "").strip(), str(provider_key or "").strip())
            )
            if definition_key:
                # Tests, CLI imports, and early startup paths may reach settings
                # before application startup seeds the built-in definitions.
                self.definitions.ensure_seeded()
                definition = self.definitions.get_by_key(provider_type, definition_key)
        if not definition:
            raise ValueError(f"未知 provider: {provider_type}/{provider_key}")

        with Session(engine) as session:
            if setting_id:
                item = session.get(ProviderSettingModel, setting_id)
                if not item:
                    raise ValueError("provider setting 不存在")
            else:
                item = session.exec(
                    select(ProviderSettingModel)
                    .where(ProviderSettingModel.provider_type == provider_type)
                    .where(ProviderSettingModel.provider_key == provider_key)
                ).first()
                if not item:
                    item = ProviderSettingModel(
                        provider_type=provider_type,
                        provider_key=provider_key,
                    )
                    item.created_at = _utcnow()

            if is_default:
                for other in session.exec(
                    select(ProviderSettingModel).where(ProviderSettingModel.provider_type == provider_type)
                ).all():
                    if other.id != item.id and other.is_default:
                        other.is_default = False
                        other.updated_at = _utcnow()
                        session.add(other)

            item.display_name = display_name or definition.label or provider_key
            item.auth_mode = auth_mode or definition.default_auth_mode or ""
            item.enabled = bool(enabled)
            item.is_default = bool(is_default)
            item.set_config(config or {})
            item.set_auth(auth or {})
            item.set_metadata(metadata or {})
            item.updated_at = _utcnow()
            session.add(item)
            session.commit()
            session.refresh(item)

        self._sync_legacy_config(provider_type, item)
        return item

    @staticmethod
    def _sync_legacy_config(provider_type: str, item: ProviderSettingModel) -> None:
        if str(provider_type or "").strip() != "sms":
            return
        if _canonical_provider_key(provider_type, item.provider_key) != "smsbower_api":
            return
        data_root = Path(
            os.getenv("APP_DATA_DIR")
            or (Path(__file__).resolve().parent.parent / "data")
        ).expanduser().resolve()
        env_path = data_root / "legacy" / "turb-gpt-free-register" / ".env"
        config = dict(item.get_config() or {})
        auth = dict(item.get_auth() or {})
        _write_legacy_env_values(
            env_path,
            {
                "SMS_PROVIDER": "smsbower",
                "SMS_API_KEY": str(auth.get("smsbower_api_key") or ""),
                "SMSBOWER_API_BASE": str(config.get("smsbower_api_base") or ""),
                "SMS_COUNTRY": str(config.get("smsbower_default_country") or ""),
                "SMS_COUNTRY_POOL": str(config.get("smsbower_country_pool") or ""),
                "SMS_SERVICE": str(config.get("smsbower_default_service") or ""),
                "SMS_MIN_PRICE": str(config.get("smsbower_min_price") or ""),
                "SMS_MAX_PRICE": str(config.get("smsbower_max_price") or ""),
                "SMS_MAX_RETRIES": str(config.get("smsbower_max_retries") or ""),
                "SMS_CODE_WAIT": str(config.get("smsbower_code_wait") or ""),
                "SMS_POLL_INTERVAL": str(config.get("smsbower_poll_interval") or ""),
                "SMS_REQUEST_TIMEOUT": str(config.get("smsbower_request_timeout") or ""),
            },
        )
