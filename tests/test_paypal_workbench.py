from __future__ import annotations

from contextlib import ExitStack
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from application.workbenches import WorkbenchesService
from core.base_platform import Account, AccountStatus
from core.db import save_account
from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from vendor.turb_gpt_free_register.core import paypal_extract
from vendor.turb_gpt_free_register.paypal_cs_source import application as paypal_cs_application
from vendor.turb_gpt_free_register.paypal_cs_source.errors import ConfigurationError
from vendor.turb_gpt_free_register.paypal_cs_source.models import ExtractionConfig
from workbenches.paypal_711proxy import build_711proxy_url, regional_711_username
from workbenches.paypal_config import (
    PAYPAL_GLOBAL_BILLING_COUNTRIES,
    PAYPAL_GLOBAL_FLOW_BUILD,
    PAYPAL_GLOBAL_PAYMENT_LOCALES,
    canonical_paypal_config,
)
from workbenches.paypal_proxy_allocator import reserve_paypal_proxy_assignments
from workbenches.registry import list_workbenches


SOURCE_ROOT = (
    Path(__file__).resolve().parent.parent
    / "vendor"
    / "turb_gpt_free_register"
    / "paypal_global_rotation_source"
)


class FakeCursorRepository:
    def __init__(self) -> None:
        self.module_key = ""
        self.roles: list[str] = []

    def reserve_many(self, _profile_id, requests, *, module_key="upi"):
        self.module_key = module_key
        self.roles = [request.role for request in requests]
        return {
            request.role: ProxyPoolReservation(
                role=request.role,
                fingerprint=f"fp-{request.role}",
                pool_size=len(str(request.pool).splitlines()),
                reserved=request.reserve_count,
                start=0,
                end=request.reserve_count,
                next_index=request.reserve_count,
            )
            for request in requests
        }


def _proxy(country: str, index: int) -> str:
    return f"http://user:pass@{country.lower()}{index}.example:10000"


def test_vendored_paypal_source_manifest_matches_every_file():
    manifest = SOURCE_ROOT / "SOURCE_MANIFEST.sha256"
    assert manifest.is_file()

    checked = 0
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, relative = line.split(maxsplit=1)
        source_file = SOURCE_ROOT / relative.strip()
        assert source_file.is_file(), relative
        assert hashlib.sha256(source_file.read_bytes()).hexdigest() == expected
        checked += 1

    assert checked >= 10


def test_paypal_source_contract_matches_workbench_constants():
    core = paypal_extract.load_paypal_global_source_core()

    assert tuple(sorted(core.PAYPAL_GLOBAL_BILLING_COUNTRIES)) == tuple(
        sorted(PAYPAL_GLOBAL_BILLING_COUNTRIES)
    )
    assert tuple(sorted(core.PAYPAL_GLOBAL_PAYMENT_LOCALES)) == tuple(
        sorted(PAYPAL_GLOBAL_PAYMENT_LOCALES)
    )
    assert len(core.PAYPAL_GLOBAL_BILLING_COUNTRIES) == 21
    assert len(core.PAYPAL_GLOBAL_PAYMENT_LOCALES) == 11
    assert core.PAYPAL_GLOBAL_FLOW_BUILD == PAYPAL_GLOBAL_FLOW_BUILD
    assert PAYPAL_GLOBAL_FLOW_BUILD == (
        "explicit_pm_fallback_v7_ba_or_pm_compact403_21country_ba_bh_20260728"
    )


def test_paypal_generated_and_invalid_custom_emails_are_stripe_compatible():
    core = paypal_extract.load_paypal_global_source_core()

    for country in core.PAYPAL_GLOBAL_BILLING_COUNTRIES:
        profile = core.opll_generate_paypal_global_profile(country)
        assert " " not in profile["email"]
        assert core._PAYPAL_EMAIL_RE.fullmatch(profile["email"])

    repaired = core.opll_generate_paypal_global_profile("BH", "Aisha Al Doseri@bh.example.com")
    assert repaired["email"] != "Aisha Al Doseri@bh.example.com"
    assert core._PAYPAL_EMAIL_RE.fullmatch(repaired["email"])


def test_paypal_manifest_and_legacy_profile_migrate_to_auto_routing():
    manifest = next(item for item in list_workbenches() if item["key"] == "paypal")
    config = canonical_paypal_config(
        {
            "paypal_gb_proxy_pool": "gb-a\ngb-b",
            "paypal_jp_proxy_pool": "jp-a\njp-b",
            "paypal_checkout_country": "UK",
            "paypal_max_attempts": 999,
            "paypal_timeout": 1,
            "paypal_outer_proxy": "auto",
        }
    )

    assert manifest["route"] == "/workbench/paypal"
    assert manifest["entry_modes"] == ["existing_accounts", "manual_token"]
    assert config["paypal_main_proxy_pool"] == "gb-a\ngb-b"
    assert config["paypal_promotion_proxy_pool"] == "jp-a\njp-b"
    assert config["paypal_billing_country"] == "GB"
    assert config["paypal_main_country"] == "GB"
    assert "paypal_promotion_country" not in config
    assert config["paypal_max_attempts"] == 500
    assert config["paypal_result_mode"] == "ba"
    assert config["paypal_extraction_mode"] == "auto"
    assert config["paypal_flow_build"] == PAYPAL_GLOBAL_FLOW_BUILD
    for obsolete in (
        "paypal_gb_proxy_pool",
        "paypal_jp_proxy_pool",
        "paypal_checkout_country",
        "paypal_timeout",
        "paypal_outer_proxy",
    ):
        assert obsolete not in config


def test_paypal_account_directory_wires_oai_chain_audit_controls():
    root = Path(__file__).resolve().parent.parent
    source = (root / "frontend" / "src" / "pages" / "Workbench.tsx").read_text(
        encoding="utf-8"
    )
    selector = source.split("function AccountSelector", 1)[1].split(
        "function SubscriptionCancelDialog", 1
    )[0]

    assert "showOaiChainAudit?: boolean" in selector
    assert "params.set('oai_chain_status', oaiChainStatusFilter)" in selector
    assert "'/accounts/oai-chain/audit'" in selector
    assert "text(language, '试用 / 链接检测', 'Trial / link audit')" in selector
    assert "showOaiChainAudit={moduleKey === 'paypal'}" in source


def test_paypal_config_accepts_all_source_controls_and_defaults_to_jp():
    config = canonical_paypal_config(
        {
            "paypal_billing_country": "BH",
            "paypal_payment_locale": "pt-BR",
            "paypal_billing_email": " billing@example.com ",
            "paypal_chatgpt_cookie": " session=example ",
            "paypal_max_attempts": 0,
        }
    )
    defaulted = canonical_paypal_config({})

    assert config["paypal_billing_country"] == "BH"
    assert config["paypal_payment_locale"] == "pt-BR"
    assert config["paypal_billing_email"] == "billing@example.com"
    assert config["paypal_chatgpt_cookie"] == "session=example"
    assert config["paypal_max_attempts"] == 1
    assert defaulted["paypal_billing_country"] == "JP"
    assert defaulted["paypal_payment_locale"] == "en"
    assert defaulted["paypal_max_attempts"] == 100
    assert defaulted["paypal_extraction_mode"] == "auto"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("auto", "auto"),
        ("oaics", "oaics"),
        ("cs", "cs"),
        ("global_rotation", "cs"),
        (" OAICS ", "oaics"),
        ("unknown", "auto"),
        (None, "auto"),
    ],
)
def test_paypal_config_normalizes_extraction_mode(value, expected):
    config = canonical_paypal_config({"paypal_extraction_mode": value})

    assert config["paypal_extraction_mode"] == expected


def test_paypal_config_clears_placeholder_or_invalid_billing_email():
    assert canonical_paypal_config({"paypal_billing_email": "demo-admin"})[
        "paypal_billing_email"
    ] == ""
    assert canonical_paypal_config({"paypal_billing_email": "buyer@example.com"})[
        "paypal_billing_email"
    ] == "buyer@example.com"


def test_paypal_config_accepts_common_proxy_export_formats():
    config = canonical_paypal_config(
        {
            "paypal_main_proxy_pool": "\n".join(
                [
                    "user:pass:gateway.example:10000",
                    "gateway.example:10001:user:pass",
                    "user:pass@gateway.example:10002",
                    "http://user:pass@gateway.example:10003",
                ]
            ),
            "paypal_promotion_proxy_pool": "user:pass:promo.example:10000",
        }
    )

    assert config["paypal_main_proxy_pool"].splitlines() == [
        "user:pass@gateway.example:10000",
        "user:pass@gateway.example:10001",
        "user:pass@gateway.example:10002",
        "http://user:pass@gateway.example:10003",
    ]
    assert config["paypal_promotion_proxy_pool"] == (
        "user:pass@promo.example:10000"
    )


def test_paypal_profile_api_migrates_legacy_keys(client):
    saved = client.put(
        "/api/workbenches/paypal/profile",
        json={
            "config": {
                "paypal_gb_proxy_pool": "http://gb.example:10000",
                "paypal_jp_proxy_pool": "http://jp.example:10000",
                "paypal_checkout_country": "GB",
                "paypal_timeout": 240,
                "paypal_extraction_mode": "global_rotation",
            },
            "expected_revision": 0,
        },
    )

    assert saved.status_code == 200
    config = saved.json()["profile"]["config"]
    assert config["paypal_main_proxy_pool"] == "http://gb.example:10000"
    assert config["paypal_promotion_proxy_pool"] == "http://jp.example:10000"
    assert config["paypal_billing_country"] == "GB"
    assert config["paypal_max_attempts"] == 100
    assert config["paypal_extraction_mode"] == "cs"
    assert "paypal_gb_proxy_pool" not in config
    assert "paypal_jp_proxy_pool" not in config
    assert "paypal_timeout" not in config

    loaded = client.get("/api/workbenches/paypal/profile")
    assert loaded.status_code == 200
    assert loaded.json()["profile"]["config"] == config


def test_paypal_oaics_run_allows_a_main_only_profile(monkeypatch):
    service = WorkbenchesService()
    captured: dict[str, object] = {}
    profile = {
        "id": 23,
        "config": {
            "paypal_extraction_mode": "oaics",
            "paypal_main_proxy_pool": "http://br.example:10000",
            "paypal_promotion_proxy_pool": "",
        },
    }
    monkeypatch.setattr(service, "_resolve_profile", lambda *_args: profile)
    monkeypatch.setattr(
        service,
        "_prepare_inputs",
        lambda *_args: [{"email": "oaics@example.com", "credential": {}}],
    )

    def create(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(service, "_create_prepared_run", create)

    result = service.create_run(
        "paypal",
        {"entry_mode": "manual_token"},
    )

    assert result["ok"] is True
    snapshot = captured["config_snapshot"]
    assert snapshot["paypal_extraction_mode"] == "oaics"
    assert snapshot["paypal_main_proxy_pool"] == "http://br.example:10000"
    assert snapshot["paypal_promotion_proxy_pool"] == ""


@pytest.mark.parametrize("mode", ["auto", "cs", "global_rotation"])
def test_paypal_cs_capable_run_allows_a_single_checkout_proxy_pool(monkeypatch, mode):
    service = WorkbenchesService()
    captured: dict[str, object] = {}
    profile = {
        "id": 24,
        "config": {
            "paypal_extraction_mode": mode,
            "paypal_main_proxy_pool": "http://main.example:10000",
            "paypal_promotion_proxy_pool": "",
        },
    }
    monkeypatch.setattr(service, "_resolve_profile", lambda *_args: profile)
    monkeypatch.setattr(
        service,
        "_prepare_inputs",
        lambda *_args: [{"email": "classic@example.com", "credential": {}}],
    )
    monkeypatch.setattr(
        service,
        "_create_prepared_run",
        lambda **kwargs: captured.update(kwargs) or {"ok": True},
    )

    result = service.create_run("paypal", {"entry_mode": "manual_token"})

    assert result["ok"] is True
    assert captured["config_snapshot"]["paypal_main_proxy_pool"] == (
        "http://main.example:10000"
    )
    assert captured["config_snapshot"]["paypal_promotion_proxy_pool"] == ""


def test_paypal_promotion_proxy_test_accepts_cross_region_preflight(monkeypatch):
    captured: dict[str, object] = {}

    def fake_preflight(proxy_pool, **kwargs):
        captured["proxy_pool"] = proxy_pool
        captured.update(kwargs)
        return {
            "ok": True,
            "total": 1,
            "success_count": 1,
            "failure_count": 0,
            "results": [],
        }

    monkeypatch.setattr(
        "workbenches.kakao_proxy_preflight.preflight_kakao_proxy_pool",
        fake_preflight,
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "",
    )
    service = WorkbenchesService()
    service.repository = SimpleNamespace(get_profile=lambda _module_key: None)

    result = service.test_proxy_pool(
        {
            "proxy_pool": "http://user:pass@jp.example:10000",
            "kind": "paypal_promotion",
            "sample_size": 1,
        }
    )

    assert result["ok"] is True
    assert captured["role"] == "promotion"
    assert captured["expected_country"] == ""
    assert captured["allow_any_country"] is True
    assert captured["outer_proxy"] == ""


@pytest.mark.parametrize(
    ("kind", "expected_country", "allow_any_country"),
    [
        ("paypal_oaics_main", "", True),
        ("paypal_auto_main", "", True),
    ],
)
def test_paypal_main_proxy_preflight_follows_extraction_mode(
    monkeypatch, kind, expected_country, allow_any_country
):
    captured: dict[str, object] = {}

    def fake_preflight(proxy_pool, **kwargs):
        captured["proxy_pool"] = proxy_pool
        captured.update(kwargs)
        return {
            "ok": True,
            "total": 1,
            "success_count": 1,
            "failure_count": 0,
            "results": [],
        }

    monkeypatch.setattr(
        "workbenches.kakao_proxy_preflight.preflight_kakao_proxy_pool",
        fake_preflight,
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "",
    )
    service = WorkbenchesService()
    service.repository = SimpleNamespace(get_profile=lambda _module_key: None)
    save_account(
        Account(
            platform="chatgpt",
            email="paypal-preflight@example.com",
            password="fixture",
            token="AT-PAYPAL-PREFLIGHT",
            status=AccountStatus.REGISTERED,
        )
    )

    result = service.test_proxy_pool(
        {
            "proxy_pool": "http://user:pass@br.example:10000",
            "kind": kind,
            "sample_size": 1,
        }
    )

    assert result["ok"] is True
    assert captured["role"] == "checkout"
    assert captured["expected_country"] == expected_country
    assert captured["allow_any_country"] is allow_any_country


def test_paypal_proxy_test_normalizes_four_field_export(monkeypatch):
    captured: dict[str, object] = {}

    def fake_preflight(proxy_pool, **kwargs):
        captured["proxy_pool"] = proxy_pool
        captured.update(kwargs)
        return {"ok": True, "total": 1, "success_count": 1, "failure_count": 0, "results": []}

    monkeypatch.setattr(
        "workbenches.kakao_proxy_preflight.preflight_kakao_proxy_pool",
        fake_preflight,
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "",
    )
    service = WorkbenchesService()
    service.repository = SimpleNamespace(get_profile=lambda _module_key: None)

    result = service.test_proxy_pool(
        {
            "proxy_pool": "user:pass:jp.example:10000",
            "kind": "paypal_promotion",
            "sample_size": 1,
        }
    )

    assert result["ok"] is True
    assert captured["proxy_pool"] == "user:pass@jp.example:10000"


def test_paypal_allocator_reserves_one_checkout_window_for_every_mode():
    repository = FakeCursorRepository()
    assignments, usage = reserve_paypal_proxy_assignments(
        17,
        {
            "paypal_main_proxy_pool": "\n".join(
                _proxy("GB", index) for index in range(6)
            ),
            "paypal_promotion_proxy_pool": "\n".join(
                _proxy("JP", index) for index in range(6)
            ),
            "paypal_max_attempts": 3,
        },
        2,
        repository=repository,
    )

    assert repository.module_key == "paypal"
    assert repository.roles == ["channel"]
    assert assignments[0]["paypal_main_proxy_pool"].splitlines()[0] == _proxy(
        "GB", 0
    )
    assert assignments[1]["paypal_main_proxy_pool"].splitlines()[0] == _proxy(
        "GB", 3
    )
    assert assignments[0]["paypal_promotion_proxy_pool"].splitlines()[0] == _proxy(
        "GB", 0
    )
    assert assignments[1]["paypal_promotion_proxy_pool"].splitlines()[0] == _proxy(
        "GB", 3
    )
    assert usage["main"]["nodes_per_account"] == 3
    assert usage["promotion"] == {}


def test_paypal_oaics_allocator_reserves_only_main_proxy_windows():
    repository = FakeCursorRepository()
    assignments, usage = reserve_paypal_proxy_assignments(
        18,
        {
            "paypal_extraction_mode": "oaics",
            "paypal_main_proxy_pool": "\n".join(
                _proxy("BR", index) for index in range(6)
            ),
            "paypal_promotion_proxy_pool": "",
            "paypal_max_attempts": 3,
        },
        2,
        repository=repository,
    )

    assert repository.module_key == "paypal"
    assert repository.roles == ["channel"]
    assert assignments[0]["paypal_extraction_mode"] == "oaics"
    assert assignments[0]["paypal_main_proxy_pool"].splitlines()[0] == _proxy(
        "BR", 0
    )
    assert assignments[1]["paypal_main_proxy_pool"].splitlines()[0] == _proxy(
        "BR", 3
    )
    assert assignments[0]["paypal_promotion_proxy_pool"].splitlines()[0] == _proxy(
        "BR", 0
    )
    assert usage["promotion"] == {}


def test_711proxy_builder_rewrites_region_and_sticky_session_without_exposing_defaults():
    base = "USER-demo-zone-custom-session-old-sessTime-5-sessAuto-1"
    username = regional_711_username(
        base,
        "GB",
        session_id="gb-session",
        session_minutes=180,
    )
    proxy = build_711proxy_url(
        host="gateway.example",
        port=10000,
        username=base,
        password="secret",
        country="JP",
        session_id="jp-session",
    )

    assert "-region-GB-session-gb-session-sessTime-180-sessAuto-1" in username
    assert "-region-JP-session-jp-session-sessTime-180-sessAuto-1" in proxy
    assert proxy.startswith("http://")


def test_711proxy_builder_replaces_a_trailing_region_before_adding_sticky_session():
    username = regional_711_username(
        "USER-demo-zone-custom-region-JP",
        "JP",
        session_id="jp-session",
        session_minutes=180,
    )

    assert username.count("-region-JP-") == 1
    assert username.endswith("-session-jp-session-sessTime-180-sessAuto-1")


def test_paypal_adapter_routes_confirmed_cs_to_the_cs_live_flow(monkeypatch):
    captured: dict[str, object] = {}
    progress: list[tuple[str, str]] = []
    link = "https://www.paypal.com/agreements/approve?ba_token=BA-CS"

    def extract_cs(config, **kwargs):
        captured["config"] = config
        kwargs["stage_callback"]("stripe_init")
        return SimpleNamespace(
            to_dict=lambda: {
                "paypal_url": link,
                "provider_url": link,
                "session_kind": "stripe_checkout",
                "billing_country": "GB",
                "currency": "GBP",
            }
        )

    fake_core = SimpleNamespace(
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value.replace("user:pass", "***:***"),
        opll_is_paypal_ba_approve_url=lambda value: value == link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )
    monkeypatch.setattr(paypal_cs_application, "extract_cs_payment_link", extract_cs)

    result = paypal_extract.run_paypal_extract(
        token="AT-TEST",
        main_proxy_pool="http://user:pass@gb.example:10000",
        promotion_proxy_pool="http://user:pass@jp.example:10000",
        max_attempts=7,
        billing_country="GB",
        payment_locale="en",
        billing_email="billing@example.com",
        chatgpt_cookie="session=example",
        oai_chain_status="cs",
        run_item_id=42,
        progress=lambda stage, message: progress.append((stage, message)),
    )

    config = captured["config"]
    assert config.access_token == "AT-TEST"
    assert config.checkout_proxy == "http://user:pass@gb.example:10000"
    assert config.update_proxy == "http://user:pass@gb.example:10000"
    assert config.country == "GB"
    assert result["link"] == link
    assert result["extraction"]["paypal_result_kind"] == "ba"
    assert result["extraction"]["source_flow_build"].endswith("cs_live")
    assert result["extraction"]["route"] == "checkout end-to-end"
    assert result["extraction"]["extraction_mode"] == "cs"
    assert result["extraction"]["run_item_id"] == 42
    assert ("stripe_init", "PayPal CS: stripe_init") in progress


def test_paypal_adapter_routes_confirmed_oaics_to_the_nine_step_flow(monkeypatch):
    captured: dict[str, object] = {}
    ba_link = "https://www.paypal.com/agreements/approve?ba_token=BA-OAICS"

    def generate_oaics(access_token, proxy_url, **kwargs):
        captured.update({
            "access_token": access_token,
            "proxy_url": proxy_url,
            **kwargs,
        })
        return {
            "long_url": ba_link,
            "paypal_result_kind": "ba",
            "openai_checkout_id": "oaics_test",
            "client_secret": "seti_test_secret_private",
            "confirmation_token_id": "ctoken_private",
            "sentinel_token": "sentinel-private",
            "raw_checkout": {"access_token": "AT-MUST-NOT-PERSIST"},
            "billing_profile": {
                "email": "private@example.com",
                "line1": "Private Street",
            },
        }

    fake_core = SimpleNamespace(
        PAYPAL_GLOBAL_FLOW_BUILD=PAYPAL_GLOBAL_FLOW_BUILD,
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value.replace("user:pass", "***:***"),
        opll_generate_paypal_global_profile=lambda country, email: {
            "name": "Test Buyer",
            "email": email,
            "phone": "+491234567890",
            "country": country,
            "line1": "1 Test Street",
            "city": "Berlin",
            "state": "Berlin",
            "postal_code": "10115",
        },
        opll_generate_paypal_oaics_link=generate_oaics,
        opll_is_paypal_ba_approve_url=lambda value: value == ba_link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )

    result = paypal_extract.run_paypal_extract(
        token="AT-OAICS",
        main_proxy_pool="http://user:pass@de.example:10000",
        promotion_proxy_pool="",
        max_attempts=2,
        billing_country="JP",
        billing_email="billing@example.com",
        oai_chain_status="oaics",
    )

    assert captured["access_token"] == "AT-OAICS"
    assert captured["proxy_url"] == "http://user:pass@de.example:10000"
    assert captured["billing"]["country"] == "JP"
    assert captured["billing"]["email"] == "billing@example.com"
    assert captured["billing_country"] == "JP"
    assert captured["promotion_proxy_url"] == "http://user:pass@de.example:10000"
    assert result["link"] == ba_link
    assert result["extraction"]["route"] == "checkout end-to-end"
    assert result["extraction"]["oai_chain_status"] == "oaics"
    assert result["extraction"]["extraction_mode"] == "oaics"
    assert result["extraction"]["paypal_result_kind"] == "ba"
    for secret_key in (
        "long_url",
        "openai_checkout_id",
        "client_secret",
        "confirmation_token_id",
        "sentinel_token",
        "raw_checkout",
        "billing_profile",
    ):
        assert secret_key not in result["extraction"]


def test_paypal_auto_mode_rejects_accounts_without_a_current_link_audit():
    with pytest.raises(paypal_extract.PaypalExtractError) as excinfo:
        paypal_extract.run_paypal_extract(
            token="AT-UNVERIFIED",
            main_proxy_pool="http://main.example:10000",
            promotion_proxy_pool="http://update.example:10000",
            oai_chain_status="unverified",
            extraction_mode="auto",
        )

    assert excinfo.value.error_code == "paypal_chain_unverified"


def test_vendored_cs_engine_never_falls_through_to_oaics(monkeypatch):
    session = SimpleNamespace(close=lambda: None)
    factory = SimpleNamespace(
        chatgpt=lambda _config, _proxy: session,
        stripe=lambda _config: pytest.fail("Stripe session must not start for OAICS"),
    )
    monkeypatch.setattr(
        paypal_cs_application,
        "create_checkout",
        lambda *_args: {
            "cs_id": "oaics_test",
            "session_kind": "openai_custom_checkout",
        },
    )

    with pytest.raises(ConfigurationError, match="CS 模式"):
        paypal_cs_application.extract_cs_payment_link(
            ExtractionConfig(
                access_token="AT-TEST",
                checkout_proxy="http://main.example:10000",
                update_proxy="",
                country="DE",
                apply_checkout_update=False,
                verbose=False,
            ),
            transport_factory=factory,
        )


def test_paypal_adapter_masks_protocol_secrets_in_failure_messages():
    token = "AT-PRIVATE-TOKEN"
    cookie = "session=PRIVATE-COOKIE"
    proxy = "http://user:pass@br.example:10000"
    error = RuntimeError(
        "failed AT-PRIVATE-TOKEN session=PRIVATE-COOKIE "
        "seti_test_secret_private ctoken_private "
        "sentinel_token=sentinel-private "
        '{"client_secret":"seti_json_secret_private"} '
        "https://www.paypal.com/agreements/approve?ba_token=BA-PRIVATE&token=EC-PRIVATE"
    )
    fake_core = SimpleNamespace(
        mask_proxy_url=lambda value: value.replace("user:pass", "***:***")
    )

    message = paypal_extract._masked_error(
        fake_core,
        error,
        proxy,
        secrets=(token, cookie),
    )

    for secret in (
        token,
        cookie,
        "seti_test_secret_private",
        "seti_json_secret_private",
        "ctoken_private",
        "sentinel-private",
        "BA-PRIVATE",
        "EC-PRIVATE",
    ):
        assert secret not in message
    assert "ba_token=***" in message


def test_paypal_adapter_legacy_global_rotation_value_migrates_to_cs(monkeypatch):
    captured: dict[str, object] = {}
    ba_link = "https://www.paypal.com/agreements/approve?ba_token=BA-CS"

    def extract_cs(config, **_kwargs):
        captured["config"] = config
        return SimpleNamespace(
            to_dict=lambda: {"paypal_url": ba_link, "provider_url": ba_link}
        )

    fake_core = SimpleNamespace(
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value,
        opll_is_paypal_ba_approve_url=lambda value: value == ba_link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )
    monkeypatch.setattr(paypal_cs_application, "extract_cs_payment_link", extract_cs)

    result = paypal_extract.run_paypal_extract(
        token="AT-OAICS",
        main_proxy_pool="http://br.example:10000",
        promotion_proxy_pool="http://promotion.example:10000",
        max_attempts=1,
        oai_chain_status="oaics",
        extraction_mode="global_rotation",
    )

    assert captured["config"].checkout_proxy == "http://br.example:10000"
    assert captured["config"].update_proxy == "http://br.example:10000"
    assert result["extraction"]["route"] == "checkout end-to-end"
    assert result["extraction"]["extraction_mode"] == "cs"


def test_paypal_adapter_explicit_oaics_overrides_unverified_audit(monkeypatch):
    captured: dict[str, object] = {}
    ba_link = "https://www.paypal.com/agreements/approve?ba_token=BA-FORCED-OAICS"

    def generate_oaics(access_token, proxy_url, **kwargs):
        captured.update({"access_token": access_token, "proxy_url": proxy_url, **kwargs})
        return {"long_url": ba_link, "paypal_result_kind": "ba"}

    fake_core = SimpleNamespace(
        PAYPAL_GLOBAL_FLOW_BUILD=PAYPAL_GLOBAL_FLOW_BUILD,
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value,
        opll_generate_paypal_global_profile=lambda country, email: {
            "country": country,
            "email": email,
        },
        opll_generate_paypal_oaics_link=generate_oaics,
        opll_is_paypal_ba_approve_url=lambda value: value == ba_link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )

    result = paypal_extract.run_paypal_extract(
        token="AT-UNVERIFIED",
        main_proxy_pool="http://br.example:10000",
        promotion_proxy_pool="",
        max_attempts=1,
        oai_chain_status="unverified",
        extraction_mode="oaics",
    )

    assert captured["proxy_url"] == "http://br.example:10000"
    assert result["extraction"]["route"] == "checkout end-to-end"
    assert result["extraction"]["extraction_mode"] == "oaics"


def test_paypal_bridge_passes_configured_extraction_mode(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    captured: dict[str, object] = {}

    def run_paypal_extract(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "link": "https://example.test/paypal"}

    fake_module = SimpleNamespace(run_paypal_extract=run_paypal_extract)
    monkeypatch.setitem(sys.modules, "core.paypal_extract", fake_module)
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)

    result = bridge_runner.run_paypal(
        {
            "run_item_id": 77,
            "input": {
                "access_token": "AT-TEST",
                "oai_chain_status": "oaics",
            },
            "config": {
                "paypal_extraction_mode": "global_rotation",
                "paypal_main_proxy_pool": "http://main.example:10000",
                "paypal_promotion_proxy_pool": "http://promotion.example:10000",
            },
        }
    )

    assert result["ok"] is True
    assert captured["extraction_mode"] == "global_rotation"
    assert captured["oai_chain_status"] == "oaics"


@pytest.mark.parametrize(
    ("proxy_pool", "expected_proxy"),
    [
        (
            "user:pass@global.rotgb.711proxy.com:10000",
            "http://user:pass@global.rotgb.711proxy.com:10000",
        ),
        (
            "socks5h://user:pass@global.rotgb.711proxy.com:10000",
            "socks5h://user:pass@global.rotgb.711proxy.com:10000",
        ),
        (
            "user:pass@proxy.example:10000",
            "socks5h://user:pass@proxy.example:10000",
        ),
    ],
)
def test_paypal_adapter_uses_http_for_schemeless_711proxy(
    monkeypatch, proxy_pool, expected_proxy
):
    captured: dict[str, str] = {}
    ba_link = "https://www.paypal.com/agreements/approve?ba_token=BA-OAICS"

    def normalize_proxy(value, default_scheme="socks5h"):
        raw = str(value)
        if "://" in raw:
            return raw
        return f"{default_scheme}://{raw}"

    def generate_oaics(_access_token, proxy_url, **_kwargs):
        captured["proxy_url"] = proxy_url
        return {"long_url": ba_link, "paypal_result_kind": "ba"}

    fake_core = SimpleNamespace(
        PAYPAL_GLOBAL_FLOW_BUILD=PAYPAL_GLOBAL_FLOW_BUILD,
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=normalize_proxy,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value,
        opll_generate_paypal_global_profile=lambda _country, _email: {},
        opll_generate_paypal_oaics_link=generate_oaics,
        opll_is_paypal_ba_approve_url=lambda value: value == ba_link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )

    paypal_extract.run_paypal_extract(
        token="AT-OAICS",
        main_proxy_pool=proxy_pool,
        promotion_proxy_pool="",
        max_attempts=1,
        oai_chain_status="oaics",
    )

    assert captured["proxy_url"] == expected_proxy


def test_paypal_adapter_rotates_distinct_main_proxies_before_reuse(monkeypatch):
    attempted: list[str] = []
    ba_link = "https://www.paypal.com/agreements/approve?ba_token=BA-OAICS"

    def generate_oaics(_access_token, proxy_url, **_kwargs):
        attempted.append(proxy_url)
        if len(attempted) < 3:
            raise RuntimeError("temporary upstream failure")
        return {"long_url": ba_link, "paypal_result_kind": "ba"}

    fake_core = SimpleNamespace(
        PAYPAL_GLOBAL_FLOW_BUILD=PAYPAL_GLOBAL_FLOW_BUILD,
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value,
        opll_generate_paypal_global_profile=lambda _country, _email: {},
        opll_generate_paypal_oaics_link=generate_oaics,
        opll_is_paypal_ba_approve_url=lambda value: value == ba_link,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )
    monkeypatch.setattr(paypal_extract.random, "choice", lambda values: values[0])
    monkeypatch.setattr(paypal_extract.random, "shuffle", lambda values: None)

    paypal_extract.run_paypal_extract(
        token="AT-OAICS",
        main_proxy_pool="\n".join(
            f"http://user:pass@br-{index}.example:10000" for index in range(1, 4)
        ),
        promotion_proxy_pool="",
        max_attempts=3,
        oai_chain_status="oaics",
    )

    assert attempted == [
        "http://user:pass@br-1.example:10000",
        "http://user:pass@br-2.example:10000",
        "http://user:pass@br-3.example:10000",
    ]


def test_paypal_adapter_rejects_non_ba_result_from_oaics_flow(monkeypatch):
    fake_core = SimpleNamespace(
        PAYPAL_GLOBAL_FLOW_BUILD=PAYPAL_GLOBAL_FLOW_BUILD,
        normalize_paypal_global_billing_country=lambda value: str(value).upper(),
        normalize_paypal_global_payment_locale=lambda value: str(value),
        normalize_proxy_url=lambda value, default_scheme="socks5h": value,
        randomize_proxy_sid=lambda value: value,
        mask_proxy_url=lambda value: value,
        opll_generate_paypal_global_profile=lambda _country, _email: {},
        opll_generate_paypal_oaics_link=lambda *_args, **_kwargs: {
            "long_url": "https://example.test/agreements/approve?ba_token=BA-FAKE",
            "paypal_result_kind": "ba",
        },
        opll_is_paypal_ba_approve_url=lambda _value: False,
    )
    monkeypatch.setattr(
        paypal_extract,
        "load_paypal_global_source_core",
        lambda: fake_core,
    )

    with pytest.raises(paypal_extract.PaypalExtractError, match="strict BA link"):
        paypal_extract.run_paypal_extract(
            token="AT-OAICS",
            main_proxy_pool="http://de.example:10000",
            promotion_proxy_pool="",
            max_attempts=1,
            oai_chain_status="oaics",
        )


def test_exact_source_routes_gb_main_proxy_through_checkout_and_resolution_with_jp_promotion():
    core = paypal_extract.load_paypal_global_source_core()
    main_proxy = "http://user-region-GB-session-main:pass@proxy.example:10000"
    promotion_proxy = "http://user-region-JP-session-promo:pass@proxy.example:10000"
    stripe_session = object()
    pm_redirect = "https://pm-redirects.stripe.com/redirect/test-route"
    paypal_link = "https://www.paypal.com/agreements/approve?ba_token=BA-ROUTE"
    billing = {
        "name": "Test Buyer",
        "email": "buyer@example.net",
        "phone": "+441234567890",
        "country": "GB",
        "line1": "1 Test Street",
        "city": "London",
        "state": "England",
        "postal_code": "SW1A 1AA",
    }
    checkout = {
        "cs_id": "cs_test_route",
        "checkout_id": "cs_test_route",
        "processor_entity": "openai_ie",
        "stripe_publishable_key": "pk_test",
        "billing_country": "GB",
        "currency": "GBP",
    }

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(core, "opll_generate_paypal_global_profile", return_value=billing)
        )
        create = stack.enter_context(
            patch.object(core, "opll_create_checkout", return_value=checkout)
        )
        promotion = stack.enter_context(
            patch.object(
                core,
                "opll_chatgpt_checkout_update_promotion",
                return_value={"success": True},
            )
        )
        build_stripe = stack.enter_context(
            patch.object(core, "opll_build_stripe_session", return_value=stripe_session)
        )
        stripe_init = stack.enter_context(
            patch.object(
                core,
                "opll_stripe_init",
                return_value={
                    "stripe_hosted_url": "https://checkout.stripe.test/c/pay/cs_test_route",
                    "payment_method_types": ["paypal"],
                },
            )
        )
        stack.enter_context(
            patch.object(core, "opll_stripe_amount_info", return_value=("0", "test"))
        )
        stack.enter_context(
            patch.object(core, "opll_collect_payment_method_types", return_value=["paypal"])
        )
        stack.enter_context(
            patch.object(
                core,
                "opll_stripe_context",
                return_value={"currency": "gbp", "checkout_amount": "0"},
            )
        )
        tax = stack.enter_context(
            patch.object(
                core,
                "opll_stripe_update_tax_region",
                return_value={"payment_method_types": ["paypal"]},
            )
        )
        confirm = stack.enter_context(
            patch.object(core, "opll_stripe_confirm_paypal_inline", return_value={})
        )
        stack.enter_context(patch.object(core, "opll_find_submission_attempt", return_value={}))
        approve = stack.enter_context(
            patch.object(core, "opll_redirect_url_after_confirm", return_value=pm_redirect)
        )
        resolve = stack.enter_context(
            patch.object(core, "opll_resolve_external_redirect", return_value=paypal_link)
        )

        result = core.generate_opll_paypal_global_rotation_link(
            "TOKEN",
            main_proxy,
            promotion_proxy,
            billing_country="GB",
            payment_locale="en",
        )

    assert create.call_args.args[3] == main_proxy
    assert promotion.call_args.args[2] == promotion_proxy
    build_stripe.assert_called_once_with(main_proxy)
    assert stripe_init.call_args.args[3] == main_proxy
    assert tax.call_args.args[0] is stripe_session
    assert confirm.call_args.args[0] is stripe_session
    assert approve.call_args.args[1] is stripe_session
    assert approve.call_args.args[7] == main_proxy
    resolve.assert_called_once_with(stripe_session, pm_redirect)
    assert result["long_url"] == paypal_link
    assert result["paypal_result_kind"] == "ba"
