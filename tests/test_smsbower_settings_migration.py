from __future__ import annotations

from sqlmodel import Session, select

from core.config_store import ConfigItem
from core.db import (
    ProviderSettingModel,
    _LEGACY_SMSBOWER_MIGRATION_KEY,
    _migrate_legacy_smsbower_settings,
    engine,
)
from application.provider_settings import ProviderSettingsService
from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository
from infrastructure.provider_settings_repository import ProviderSettingsRepository


def test_migrates_legacy_codex_smsbower_env_into_provider_settings(tmp_path, monkeypatch):
    runtime = tmp_path / "legacy" / "turb-gpt-free-register"
    runtime.mkdir(parents=True)
    (runtime / ".env").write_text(
        "\n".join(
            [
                'SMS_PROVIDER="smsbower"',
                'SMS_API_KEY="legacy-secret"',
                'SMSBOWER_API_BASE="https://sms.example.test/handler"',
                'SMS_COUNTRY="4"',
                'SMS_COUNTRY_POOL="4\\n52\\n22"',
                'SMS_SERVICE="dr"',
                'SMS_MIN_PRICE="0.02"',
                'SMS_MAX_PRICE="0.07"',
                'SMS_MAX_RETRIES="18"',
                'SMS_CODE_WAIT="60"',
                'SMS_POLL_INTERVAL="5"',
                'SMS_REQUEST_TIMEOUT="30"',
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    for key in (
        "SMS_PROVIDER",
        "SMS_API_KEY",
        "SMSBOWER_API_BASE",
        "SMS_COUNTRY",
        "SMS_COUNTRY_POOL",
        "SMS_SERVICE",
        "SMS_MIN_PRICE",
        "SMS_MAX_PRICE",
        "SMS_MAX_RETRIES",
        "SMS_CODE_WAIT",
        "SMS_POLL_INTERVAL",
        "SMS_REQUEST_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)

    _migrate_legacy_smsbower_settings()

    with Session(engine) as session:
        item = session.exec(
            select(ProviderSettingModel)
            .where(ProviderSettingModel.provider_type == "sms")
            .where(ProviderSettingModel.provider_key == "smsbower_api")
        ).one()
        assert item.enabled is True
        assert item.is_default is True
        assert item.get_auth() == {"smsbower_api_key": "legacy-secret"}
        assert item.get_config() == {
            "smsbower_api_base": "https://sms.example.test/handler",
            "smsbower_default_country": "4",
            "smsbower_country_pool": "4\n52\n22",
            "smsbower_default_service": "dr",
            "smsbower_min_price": "0.02",
            "smsbower_max_price": "0.07",
            "smsbower_max_retries": "18",
            "smsbower_code_wait": "60",
            "smsbower_poll_interval": "5",
            "smsbower_request_timeout": "30",
        }
        assert session.get(ConfigItem, _LEGACY_SMSBOWER_MIGRATION_KEY).value == "done"

    serialized = ProviderSettingsService().list_settings("sms")
    assert serialized[0]["provider_key"] == "smsbower"
    assert serialized[0]["config"]["smsbower_default_country"] == "4"
    assert serialized[0]["auth"]["smsbower_api_key"] == "legacy-secret"


def test_saving_smsbower_settings_syncs_legacy_codex_env(tmp_path, monkeypatch):
    runtime = tmp_path / "legacy" / "turb-gpt-free-register"
    runtime.mkdir(parents=True)
    env_path = runtime / ".env"
    env_path.write_text('UNCHANGED="yes"\nSMS_PROVIDER="smsbower"\n', encoding="utf-8")
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    ProviderDefinitionsRepository().ensure_seeded()

    ProviderSettingsRepository().save(
        setting_id=None,
        provider_type="sms",
        provider_key="smsbower",
        display_name="SMSBower",
        auth_mode="apikey",
        enabled=True,
        is_default=True,
        config={
            "smsbower_api_base": "https://sms.example.test/handler",
            "smsbower_default_country": "52",
            "smsbower_country_pool": "52\n4",
            "smsbower_default_service": "dr",
            "smsbower_min_price": "0.03",
            "smsbower_max_price": "0.08",
            "smsbower_max_retries": "12",
            "smsbower_code_wait": "70",
            "smsbower_poll_interval": "6",
            "smsbower_request_timeout": "35",
        },
        auth={"smsbower_api_key": "new-secret"},
        metadata={},
    )

    values = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').replace("\\n", "\n")
    assert values == {
        "UNCHANGED": "yes",
        "SMS_PROVIDER": "smsbower",
        "SMS_API_KEY": "new-secret",
        "SMSBOWER_API_BASE": "https://sms.example.test/handler",
        "SMS_COUNTRY": "52",
        "SMS_COUNTRY_POOL": "52\n4",
        "SMS_SERVICE": "dr",
        "SMS_MIN_PRICE": "0.03",
        "SMS_MAX_PRICE": "0.08",
        "SMS_MAX_RETRIES": "12",
        "SMS_CODE_WAIT": "70",
        "SMS_POLL_INTERVAL": "6",
        "SMS_REQUEST_TIMEOUT": "35",
    }
