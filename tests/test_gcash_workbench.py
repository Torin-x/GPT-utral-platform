from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
import pytest

from infrastructure.workbench_proxy_cursors import ProxyPoolReservation
from vendor.turb_gpt_free_register.core.gcash_source import core as gcash_core
from workbenches.gcash_config import canonical_gcash_config
from workbenches.gcash_proxy_allocator import reserve_gcash_proxy_assignments
from workbenches.registry import get_workbench, list_workbenches


class FakeCursorRepository:
    def __init__(self) -> None:
        self.module_key = ""
        self.requests = []

    def reserve_many(self, profile_id, requests, *, module_key="upi"):
        assert profile_id > 0
        self.module_key = module_key
        self.requests = list(requests)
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
            for request in self.requests
        }


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None, url=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text
        self.headers = dict(headers or {})
        self.url = url

    def json(self):
        return self._payload


def _gcash_checkout_state(*, can_confirm=False, amount=0):
    return {
        "checkout_state": {
            "canConfirm": can_confirm,
            "total": {
                "total": {
                    "minorUnitsAmount": amount,
                }
            },
        }
    }


def _load_gcash_browser_checkout_module(monkeypatch):
    class FakeSubscriptionStatusError(RuntimeError):
        def __init__(self, message, *, error_code="subscription_check_failed", status_code=None):
            super().__init__(message)
            self.error_code = error_code
            self.status_code = status_code

    fake_core = ModuleType("core")
    fake_core.roxy_registration = SimpleNamespace()
    fake_roxy_client = ModuleType("core.roxybrowser_client")
    fake_roxy_client.RoxyBrowserClient = object
    fake_subscription = ModuleType("core.subscription_status")
    fake_subscription.SubscriptionStatusError = FakeSubscriptionStatusError
    fake_subscription.is_plus_subscription = lambda _value: False
    fake_subscription.verify_subscription = lambda *_args, **_kwargs: {}
    monkeypatch.setitem(sys.modules, "core", fake_core)
    monkeypatch.setitem(sys.modules, "core.roxybrowser_client", fake_roxy_client)
    monkeypatch.setitem(sys.modules, "core.subscription_status", fake_subscription)
    path = (
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "turb_gpt_free_register"
        / "core"
        / "gcash_browser_checkout.py"
    )
    spec = importlib.util.spec_from_file_location(
        f"gcash_browser_checkout_test_{id(monkeypatch)}", path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, FakeSubscriptionStatusError


def _proxy(role: str, index: int) -> str:
    return f"http://user:pass@{role}{index}.example:8080"


def test_gcash_roxy_registration_proxy_adds_default_scheme_before_login():
    from application.workbench_pipeline import _gcash_registration_proxy_candidates

    candidates = _gcash_registration_proxy_candidates(
        "provider-user:provider-pass@register.example:8080",
        "http://provider-user:provider-pass@register.example:8080",
    )

    assert candidates == [
        "http://provider-user:provider-pass@register.example:8080"
    ]


def test_gcash_reserved_registration_pool_does_not_append_account_history():
    from application.workbench_pipeline import _gcash_registration_proxy_candidates

    candidates = _gcash_registration_proxy_candidates(
        "register-0.example:8080\nregister-1.example:8080",
        "history.example:8080",
    )

    assert candidates == [
        "http://register-0.example:8080",
        "http://register-1.example:8080",
    ]


def test_gcash_persist_accepts_subscription_plan_type(monkeypatch):
    import application.workbench_pipeline as pipeline_module

    model = SimpleNamespace(user_id="old-user", updated_at=None)
    session = MagicMock()
    session.get.return_value = model
    session_context = MagicMock()
    session_context.__enter__.return_value = session
    session_context.__exit__.return_value = False
    patched_graph = MagicMock()

    monkeypatch.setattr(pipeline_module, "Session", lambda _engine: session_context)
    monkeypatch.setattr(
        pipeline_module,
        "parse_credentials",
        lambda _token: [SimpleNamespace(account_id="account-1", subject="user-1")],
    )
    monkeypatch.setitem(
        sys.modules,
        "core.account_graph",
        SimpleNamespace(patch_account_graph=patched_graph),
    )

    result = pipeline_module._persist_gcash_browser_session(
        42,
        {
            "session_material": {"access_token": "NEW_AT"},
            "subscription": {"plan_type": "plus", "active": True},
        },
    )

    assert result["plan"] == "plus"
    assert result["token_changed"] is True
    patched_graph.assert_called_once()
    session.commit.assert_called_once_with()


def test_gcash_manifest_is_registered_for_existing_accounts_and_manual_tokens():
    manifest = get_workbench("gcash")

    assert manifest.route == "/workbench/gcash"
    assert manifest.entry_modes == ("existing_accounts", "manual_token")
    assert [item["key"] for item in list_workbenches()][-1] == "gcash"


def test_gcash_profile_api_canonicalizes_both_proxy_pools(client):
    response = client.put(
        "/api/workbenches/gcash/profile",
        json={
            "config": {
                "gcash_checkout_proxy_pool": "\n".join(
                    [_proxy("ph", 0), _proxy("ph", 0), _proxy("ph", 1)]
                ),
                "gcash_promotion_proxy_pool": _proxy("promo", 0),
                "gcash_max_attempts": 0,
            }
        },
    )

    assert response.status_code == 200
    profile = response.json()["profile"]
    assert profile["module_key"] == "gcash"
    assert profile["config"]["gcash_checkout_proxy_pool"].splitlines() == [
        _proxy("ph", 0),
        _proxy("ph", 1),
    ]
    assert profile["config"]["gcash_promotion_proxy_pool"] == _proxy("promo", 0)
    assert profile["config"]["gcash_max_attempts"] == 1


def test_gcash_config_and_allocator_rotate_separate_proxy_pools():
    repository = FakeCursorRepository()
    config = canonical_gcash_config(
        {
            "registration_proxy_pool": "\n".join(
                _proxy("register", index) for index in range(4)
            ),
            "gcash_checkout_proxy_pool": "\n".join(
                _proxy("ph", index) for index in range(4)
            ),
            "gcash_promotion_proxy_pool": "\n".join(
                _proxy("promo", index) for index in range(4)
            ),
            "gcash_max_attempts": 99,
            "gcash_at_poll_interval": 2,
            "gcash_browser_headless": False,
        }
    )

    assignments, usage = reserve_gcash_proxy_assignments(
        23,
        config,
        2,
        repository=repository,
    )

    assert repository.module_key == "gcash"
    assert [request.role for request in repository.requests] == [
        "registration",
        "channel",
        "promotion",
    ]
    assert config["gcash_max_attempts"] == 10
    assert config["gcash_at_poll_interval"] == 10
    assert config["gcash_browser_headless"] is False
    assert assignments[0]["registration_proxy_pool"].splitlines() == [
        _proxy("register", 0),
        _proxy("register", 1),
    ]
    assert assignments[1]["registration_proxy_pool"].splitlines() == [
        _proxy("register", 2),
        _proxy("register", 3),
    ]
    assert assignments[0]["gcash_checkout_proxy_pool"].splitlines() == [
        _proxy("ph", 0),
        _proxy("ph", 1),
    ]
    assert assignments[1]["gcash_checkout_proxy_pool"].splitlines() == [
        _proxy("ph", 2),
        _proxy("ph", 3),
    ]
    assert assignments[0]["gcash_promotion_proxy_pool"].splitlines() == [
        _proxy("promo", 0),
        _proxy("promo", 1),
    ]
    assert assignments[1]["gcash_promotion_proxy_pool"].splitlines() == [
        _proxy("promo", 2),
        _proxy("promo", 3),
    ]
    assert all(request.reserve_count == 4 for request in repository.requests)
    assert usage["registration"]["nodes_per_account"] == 2
    assert usage["channel"]["nodes_per_account"] == 2
    assert usage["promotion"]["nodes_per_account"] == 2
    assert all(usage[role]["reserved"] == 4 for role in usage)


def test_gcash_pipeline_dispatches_source_flow_and_saves_link(monkeypatch):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "manual_token", 1)
    operations = []

    def check_eligibility(*_args, **_kwargs):
        operations.append("gcash.eligibility")
        return {
            "status": "eligible",
            "eligible": True,
            "checkout_amount_is_zero": True,
            "payment_method_available": True,
        }

    monkeypatch.setattr(pipeline_module, "check_gcash_eligibility", check_eligibility)

    def fake_bridge(operation, *, config, input_data=None, on_event=None, **_kwargs):
        operations.append(operation)
        assert on_event is not None
        if operation == "upi.subscription":
            assert input_data["access_token"] == "TOKEN_1"
            assert config["upi_inout_proxy_pool"] == "http://register.example:8080"
            return {
                "ok": True,
                "subscription": {
                    "status": "free",
                    "source": "account_check",
                    "active": True,
                },
            }
        assert operation == "gcash.extract"
        assert config["gcash_checkout_proxy_pool"] == "http://ph.example:8080"
        assert config["gcash_promotion_proxy_pool"] == "http://promo.example:8080"
        assert "chatgpt_cookie" in dict(input_data or {})
        assert input_data["access_token"] == "TOKEN_1"
        assert input_data["chatgpt_cookie"] == ""
        for stage, attempt in (
            ("preflight", 1),
            ("gcash_checkout", 1),
            ("gcash_promo", 1),
            ("gcash_billing", 1),
            ("gcash_action", 1),
            ("gcash_qr", 1),
            ("gcash_done", 1),
        ):
            on_event(
                {
                    "type": "progress",
                    "stage": stage,
                    "message": stage,
                    "detail": {"attempt": attempt, "max_attempts": 3},
                }
            )
        return {
            "ok": True,
            "link": "https://payments.gcash.com/qr/test",
            "checkout_proxy_index": 0,
            "checkout_id": "oaics_test",
            "gcash_qr_link": "https://payments.gcash.com/qr/test",
            "extraction": {
                "local_payment": "gcash",
                "billing_profile": {"country": "PH", "city": "Manila"},
            },
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    browser_material = MagicMock()
    persist_browser_session = MagicMock()
    schedule_codex = MagicMock()
    monkeypatch.setattr(
        pipeline_module,
        "_gcash_browser_account_material",
        browser_material,
    )
    monkeypatch.setattr(
        pipeline_module,
        "_persist_gcash_browser_session",
        persist_browser_session,
    )
    monkeypatch.setattr(
        pipeline_module,
        "_schedule_codex_oauth_followup",
        schedule_codex,
    )
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "registration_proxy_pool": "http://register.example:8080",
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
                "codex_followup": {"enabled": True},
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    assert operations == [
        "upi.subscription",
        "gcash.extract",
    ], logger.errors
    browser_material.assert_not_called()
    persist_browser_session.assert_not_called()
    schedule_codex.assert_not_called()
    assert logger.success == 1
    assert logger.finished == "succeeded"
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["result"]["checkout_id"] == "oaics_test"
    assert saved["result"]["preflight_plan"] == "free"
    assert saved["result"]["gcash_subscription_check"]["status"] == "succeeded"
    assert saved["result"]["last_stage"] == "gcash_done"
    assert "payment" not in saved["result"]
    assert "gcash_login" not in saved["result"]
    assert "gcash_browser" not in saved["result"]
    assert "gcash_browser_control" not in saved["result"]
    assert "codex_followup" not in saved["result"]
    assert saved["result"]["gcash_qr_image"]["available"] is True
    assert saved["result"]["gcash_qr_image"]["source"] == "link"
    assert saved["result"]["gcash_qr_image"]["width"] > 0
    assert saved["result"]["gcash_qr_image"]["height"] > 0
    assert saved["result"]["link"] == "https://payments.gcash.com/qr/test"
    assert saved["result"]["gcash_qr_link"] == "https://payments.gcash.com/qr/test"
    qr_path = (
        Path(os.environ["APP_DATA_DIR"])
        / "runtime-artifacts"
        / str(saved["id"])
        / "gcash-qr.png"
    )
    assert qr_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_gcash_account_flow_extracts_before_browser_login_and_keeps_post_payment_steps(
    monkeypatch,
):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "existing_accounts", 1)
    events = []
    account_id = 987654

    monkeypatch.setattr(
        pipeline_module,
        "check_gcash_eligibility",
        lambda *_args, **_kwargs: {
            "status": "eligible",
            "eligible": True,
            "checkout_amount_is_zero": True,
            "payment_method_available": True,
        },
    )

    def browser_material(*_args, **_kwargs):
        events.append("browser.material")
        return {
            "email": "member@example.com",
            "password": "account-password",
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "old_access_token": "TOKEN_1",
            "session": "saved-session",
            "session_token": "saved-session-token",
            "cookies": "session=saved",
            "storage_state": {},
            "expected_account_id": "account-1",
            "registration_proxy": "http://register.example:8080",
            "registration_proxies": ["http://register.example:8080"],
            "mailbox": {},
            "config": {
                "gcash_browser_headless": True,
                "gcash_payment_timeout": 60,
            },
        }

    monkeypatch.setattr(
        pipeline_module,
        "_gcash_browser_account_material",
        browser_material,
    )
    persist_session = MagicMock(
        return_value={"checked_at": "2026-08-18T00:00:00Z", "token_changed": True}
    )
    monkeypatch.setattr(
        pipeline_module,
        "_persist_gcash_browser_session",
        persist_session,
    )
    monkeypatch.setattr(
        pipeline_module,
        "_schedule_codex_oauth_followup",
        lambda *_args, **_kwargs: {"queued": False, "reason": "disabled"},
    )

    def fake_bridge(operation, *, input_data=None, on_event=None, **_kwargs):
        events.append(operation)
        if operation == "upi.subscription":
            return {
                "ok": True,
                "subscription": {
                    "status": "free",
                    "source": "account_check",
                    "active": True,
                },
            }
        if operation == "gcash.extract":
            assert input_data["access_token"] == "TOKEN_1"
            return {
                "ok": True,
                "link": "https://payments.gcash.com/qr/account-flow",
                "gcash_qr_link": "https://payments.gcash.com/qr/account-flow",
            }
        assert operation == "gcash.browser_checkout"
        assert input_data["checkout_url"] == "https://payments.gcash.com/qr/account-flow"
        assert input_data["access_token"] == "TOKEN_1"
        assert input_data["password"] == "account-password"
        assert input_data["totp_secret"] == "JBSWY3DPEHPK3PXP"
        assert on_event is not None
        return {
            "ok": True,
            "gcash_browser": {
                "qr_page": {"url": input_data["checkout_url"], "title": "GCash"},
                "qr_image": {"width": 913, "height": 734},
                "old_token": {"invalidated": True, "poll_attempts": 3},
                "session_material": {
                    "access_token": "NEW_TOKEN",
                    "session": "new-session",
                    "session_token": "new-session-token",
                    "cookies": "session=new",
                },
                "subscription": {"plan": "plus"},
            },
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "registration_proxy_pool": "http://register.example:8080",
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "account_id": account_id,
                    "email": "member@example.com",
                    "access_token": "TOKEN_1",
                }
            ],
        },
        logger,
    )

    assert events == [
        "upi.subscription",
        "gcash.extract",
        "browser.material",
        "gcash.browser_checkout",
    ]
    persist_session.assert_called_once()
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["status"] == "succeeded"
    assert saved["result"]["payment"]["plus_confirmed"] is True
    assert saved["result"]["gcash_browser"]["old_token"]["invalidated"] is True


def test_gcash_browser_material_uses_totp_without_preparing_email_otp(monkeypatch):
    import application.workbench_pipeline as pipeline_module
    from core import account_graph

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _model, account_id):
            assert account_id == 42
            return SimpleNamespace(
                platform="chatgpt",
                email="member@example.com",
                password="account-password",
            )

    monkeypatch.setattr(pipeline_module, "Session", lambda _engine: FakeSession())
    monkeypatch.setattr(
        account_graph,
        "load_account_graphs",
        lambda _session, _ids: {
            42: {
                "overview": {"legacy_extra": {}},
                "credentials": [
                    {"scope": "platform", "key": "access_token", "value": "OLD_AT"},
                    {
                        "scope": "platform",
                        "key": "totp_secret",
                        "value": "JBSWY3DPEHPK3PXP",
                    },
                ],
            }
        },
    )
    existing_mailbox = MagicMock(
        return_value={"source": "icloud", "email": "member@example.com"}
    )
    prepare_email_otp = MagicMock(
        side_effect=AssertionError("2FA accounts must not prepare email OTP")
    )
    monkeypatch.setattr(
        pipeline_module,
        "_mailbox_material_from_graph",
        existing_mailbox,
    )
    monkeypatch.setattr(
        pipeline_module,
        "_ensure_account_mailbox_material",
        prepare_email_otp,
    )
    monkeypatch.setattr(
        pipeline_module,
        "WorkbenchesRepository",
        lambda: SimpleNamespace(get_profile=lambda _key: {}),
    )

    material = pipeline_module._gcash_browser_account_material(
        42,
        "member@example.com",
        {"registration_proxy_pool": "http://register.example:8080"},
    )

    assert material["password"] == "account-password"
    assert material["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert material["mailbox"]["source"] == "icloud"
    existing_mailbox.assert_called_once_with(42)
    prepare_email_otp.assert_not_called()


def test_gcash_old_at_waits_through_transient_error_until_unauthorized(monkeypatch):
    gcash_browser_checkout, SubscriptionStatusError = (
        _load_gcash_browser_checkout_module(monkeypatch)
    )

    checks = [
        SubscriptionStatusError("forbidden", error_code="http_403", status_code=403),
        {"plan": "free"},
        SubscriptionStatusError(
            "unauthorized", error_code="unauthorized", status_code=401
        ),
    ]
    events = []

    def fake_verify(*_args, **_kwargs):
        result = checks.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gcash_browser_checkout, "verify_subscription", fake_verify)
    monkeypatch.setattr(
        gcash_browser_checkout, "_wait_interruptibly", lambda *_args, **_kwargs: None
    )

    result = gcash_browser_checkout._wait_for_old_token_invalidation(
        "old-at",
        proxy="http://register.example:8080",
        interval=10,
        timeout=60,
        progress=lambda stage, message, detail: events.append(
            (stage, message, detail)
        ),
        should_cancel=None,
    )

    assert result == {
        "invalidated": True,
        "poll_attempts": 3,
        "reason": "unauthorized",
    }
    assert [event[0] for event in events] == [
        "gcash_payment_wait",
        "gcash_payment_wait",
    ]
    assert events[0][2]["error_code"] == "http_403"


def test_gcash_old_at_rotates_detection_proxy_after_two_network_errors(monkeypatch):
    gcash_browser_checkout, SubscriptionStatusError = (
        _load_gcash_browser_checkout_module(monkeypatch)
    )
    active_proxy = ["http://register-0.example:8080"]
    checked_proxies = []
    rotations = []
    events = []

    def fake_verify(_token, **kwargs):
        checked_proxies.append(kwargs["proxy"])
        if len(checked_proxies) <= 2:
            raise SubscriptionStatusError(
                "network failed",
                error_code="network_error",
            )
        raise SubscriptionStatusError(
            "unauthorized",
            error_code="unauthorized",
            status_code=401,
        )

    def rotate_proxy():
        rotations.append(True)
        active_proxy[0] = "http://register-1.example:8080"
        return active_proxy[0]

    monkeypatch.setattr(gcash_browser_checkout, "verify_subscription", fake_verify)
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_interruptibly",
        lambda *_args, **_kwargs: None,
    )

    result = gcash_browser_checkout._wait_for_old_token_invalidation(
        "old-at",
        proxy_getter=lambda: active_proxy[0],
        rotate_proxy=rotate_proxy,
        interval=10,
        timeout=60,
        progress=lambda stage, message, detail: events.append(
            (stage, message, detail)
        ),
        should_cancel=None,
    )

    assert result["invalidated"] is True
    assert checked_proxies == [
        "http://register-0.example:8080",
        "http://register-0.example:8080",
        "http://register-1.example:8080",
    ]
    assert rotations == [True]
    assert any(event[0] == "gcash_detection_proxy_rotated" for event in events)


def test_gcash_old_at_poll_interval_is_measured_from_attempt_start(monkeypatch):
    gcash_browser_checkout, SubscriptionStatusError = (
        _load_gcash_browser_checkout_module(monkeypatch)
    )
    clock = iter([100.0, 100.0, 100.0, 102.5, 110.0, 110.0])
    waits = []
    checks = iter(
        [
            {"plan": "free"},
            SubscriptionStatusError(
                "unauthorized", error_code="unauthorized", status_code=401
            ),
        ]
    )

    def fake_verify(*_args, **_kwargs):
        result = next(checks)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gcash_browser_checkout.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(gcash_browser_checkout, "verify_subscription", fake_verify)
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_interruptibly",
        lambda seconds, _cancel: waits.append(seconds),
    )

    result = gcash_browser_checkout._wait_for_old_token_invalidation(
        "old-at",
        proxy="http://register.example:8080",
        interval=10,
        timeout=60,
        progress=None,
        should_cancel=None,
    )

    assert result["poll_attempts"] == 2
    assert waits == [pytest.approx(7.5)]


def test_gcash_new_at_401_refreshes_browser_session_until_plus(monkeypatch):
    gcash_browser_checkout, SubscriptionStatusError = (
        _load_gcash_browser_checkout_module(monkeypatch)
    )
    sessions = iter(
        [
            {"accessToken": "new-at-intermediate"},
            {"accessToken": "new-at-final"},
        ]
    )
    checked_tokens = []
    events = []

    class FakeDriver:
        def __init__(self):
            self.urls = []

        def get(self, url):
            self.urls.append(url)

    driver = FakeDriver()
    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: next(sessions)
    )

    def fake_verify(token, **_kwargs):
        checked_tokens.append(token)
        if token == "new-at-intermediate":
            raise SubscriptionStatusError(
                "unauthorized",
                error_code="unauthorized",
                status_code=401,
            )
        return {"plan": "plus"}

    monkeypatch.setattr(gcash_browser_checkout, "verify_subscription", fake_verify)
    monkeypatch.setattr(
        gcash_browser_checkout,
        "is_plus_subscription",
        lambda result: result.get("plan") == "plus",
    )
    monkeypatch.setattr(
        gcash_browser_checkout, "_wait_interruptibly", lambda *_args, **_kwargs: None
    )

    session, subscription = gcash_browser_checkout._wait_for_fresh_plus_session(
        driver,
        "old-at",
        proxy="http://register.example:8080",
        session_timeout=60,
        plus_timeout=60,
        progress=lambda stage, message, detail: events.append(
            (stage, message, detail)
        ),
        should_cancel=None,
    )

    assert session == {"accessToken": "new-at-final"}
    assert subscription == {"plan": "plus"}
    assert checked_tokens == ["new-at-intermediate", "new-at-final"]
    assert len(driver.urls) == 2
    assert all(
        url.startswith("https://chatgpt.com/?gcash_session_refresh=")
        for url in driver.urls
    )
    assert [event[0] for event in events] == [
        "gcash_plus_verify",
        "gcash_session_refresh",
        "gcash_plus_verify",
    ]
    assert events[1][2]["error_code"] == "unauthorized"


def test_gcash_old_session_responses_are_retried_until_new_token(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    sessions = iter(
        [
            {"accessToken": "old-at", "marker": "cached-1"},
            {"accessToken": "old-at", "marker": "cached-2"},
            {"accessToken": "new-at", "marker": "live"},
        ]
    )
    cache_busters = iter([101, 102, 103])
    urls = []

    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: next(sessions)
    )
    monkeypatch.setattr(
        gcash_browser_checkout.time,
        "time_ns",
        lambda: next(cache_busters),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "verify_subscription",
        lambda token, **_kwargs: {"plan": "plus", "token": token},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "is_plus_subscription",
        lambda result: result.get("plan") == "plus",
    )
    monkeypatch.setattr(
        gcash_browser_checkout, "_wait_interruptibly", lambda *_args, **_kwargs: None
    )

    session, subscription = gcash_browser_checkout._wait_for_fresh_plus_session(
        SimpleNamespace(get=urls.append),
        "old-at",
        session_timeout=60,
        plus_timeout=60,
        progress=None,
        should_cancel=None,
    )

    assert session == {"accessToken": "new-at", "marker": "live"}
    assert subscription == {"plan": "plus", "token": "new-at"}
    assert urls == [
        "https://chatgpt.com/?gcash_session_refresh=101",
        "https://chatgpt.com/?gcash_session_refresh=102",
        "https://chatgpt.com/?gcash_session_refresh=103",
    ]


def test_roxy_session_read_bypasses_browser_cache():
    import ast

    path = (
        Path(__file__).resolve().parents[1]
        / "vendor"
        / "turb_gpt_free_register"
        / "core"
        / "roxy_registration.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_read_chatgpt_session_once"
    )
    isolated = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(isolated)
    namespace = {
        "logger": SimpleNamespace(info=lambda *_args, **_kwargs: None),
        "_log_prefix": lambda _driver: "[test]",
    }
    exec(compile(isolated, str(path), "exec"), namespace)
    scripts = []

    class Driver:
        def execute_async_script(self, script):
            scripts.append(script)
            return {"ok": True, "data": {"accessToken": "fresh-at"}}

    result = namespace["_read_chatgpt_session_once"](Driver())

    assert result == {"accessToken": "fresh-at"}
    assert "gcash_session_refresh" in scripts[0]
    assert "cache: 'no-store'" in scripts[0]
    assert "'Cache-Control': 'no-cache'" in scripts[0]
    assert "'Pragma': 'no-cache'" in scripts[0]


def test_gcash_session_refresh_timeout_reports_old_token_reads(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    monotonic_values = iter([0.0, 0.0, 31.0])
    events = []

    monkeypatch.setattr(
        gcash_browser_checkout.time,
        "monotonic",
        lambda: next(monotonic_values),
    )
    monkeypatch.setattr(gcash_browser_checkout.time, "time_ns", lambda: 101)
    monkeypatch.setattr(
        gcash_browser_checkout, "_wait_interruptibly", lambda *_args, **_kwargs: None
    )
    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: {
            "accessToken": "old-at",
            "user": {"email": "member@example.com"},
        }
    )

    with pytest.raises(
        gcash_browser_checkout.GcashBrowserCheckoutError,
        match="session 尚未签发新的 Access Token",
    ) as error:
        gcash_browser_checkout._wait_for_fresh_plus_session(
            SimpleNamespace(get=lambda _url: None),
            "old-at",
            session_timeout=30,
            plus_timeout=30,
            progress=lambda stage, message, detail: events.append(
                (stage, message, detail)
            ),
            should_cancel=None,
        )

    assert '"session_reads":1' in str(error.value)
    assert '"old_token_reads":1' in str(error.value)
    assert events[-1][0] == "gcash_session_refresh_timeout"
    assert events[-1][2]["last_session_state"] == "old_access_token"
    assert events[-1][2]["last_session_keys"] == ["accessToken", "user"]


def test_gcash_new_at_401_retries_same_token_until_it_becomes_active(monkeypatch):
    gcash_browser_checkout, SubscriptionStatusError = (
        _load_gcash_browser_checkout_module(monkeypatch)
    )
    checked_tokens = []
    sessions = iter(
        [
            {"accessToken": "new-at", "marker": "initial"},
            {"accessToken": "new-at", "marker": "settled"},
        ]
    )
    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: next(sessions)
    )

    def fake_verify(token, **_kwargs):
        checked_tokens.append(token)
        if len(checked_tokens) == 1:
            raise SubscriptionStatusError(
                "unauthorized",
                error_code="unauthorized",
                status_code=401,
            )
        return {"plan": "plus"}

    monkeypatch.setattr(gcash_browser_checkout, "verify_subscription", fake_verify)
    monkeypatch.setattr(
        gcash_browser_checkout,
        "is_plus_subscription",
        lambda result: result.get("plan") == "plus",
    )
    monkeypatch.setattr(
        gcash_browser_checkout, "_wait_interruptibly", lambda *_args, **_kwargs: None
    )
    driver = SimpleNamespace(get=lambda _url: None)
    rotate_proxy = MagicMock(return_value="http://register-1.example:8080")

    session, subscription = gcash_browser_checkout._wait_for_fresh_plus_session(
        driver,
        "old-at",
        proxy="http://register.example:8080",
        rotate_proxy=rotate_proxy,
        session_timeout=60,
        plus_timeout=60,
        progress=None,
        should_cancel=None,
    )

    assert session == {"accessToken": "new-at", "marker": "settled"}
    assert subscription == {"plan": "plus"}
    assert checked_tokens == ["new-at", "new-at"]
    rotate_proxy.assert_not_called()


def test_gcash_qr_capture_uses_complete_reference_dimensions(monkeypatch, tmp_path):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    import base64
    import struct

    payload = (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + struct.pack(">II", 913, 734)
        + b"0" * 12_000
    )
    encoded = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")

    class FakeDriver:
        def execute_script(self, _script):
            return {"sourceUrl": "data:image/svg+xml,test"}

        def execute_async_script(self, _script, source_url):
            assert source_url == "data:image/svg+xml,test"
            return encoded

    driver = FakeDriver()
    monkeypatch.setattr(gcash_browser_checkout.time, "sleep", lambda *_args: None)
    target = tmp_path / "gcash-qr.png"

    result = gcash_browser_checkout._capture_qr_screenshot(driver, target)

    assert result["width"] == 913
    assert result["height"] == 734
    assert target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_gcash_qr_page_reloads_same_profile_before_succeeding(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    driver = SimpleNamespace(get=MagicMock())
    waits = [
        gcash_browser_checkout.GcashBrowserCheckoutError("incomplete"),
        {"url": "https://m.gcash.com/checkout", "title": "GCash"},
    ]
    events = []

    def wait_for_qr(*_args, **_kwargs):
        result = waits.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_complete_qr_page",
        wait_for_qr,
    )

    page = gcash_browser_checkout._load_complete_qr_page_with_reload(
        driver,
        "https://m.gcash.com/checkout",
        40,
        None,
        lambda stage, message, detail: events.append((stage, message, detail)),
    )

    assert page["title"] == "GCash"
    assert [item.args[0] for item in driver.get.call_args_list] == [
        "https://m.gcash.com/checkout",
        "https://m.gcash.com/checkout",
    ]
    assert [event[0] for event in events] == ["gcash_qr_reload"]


def test_gcash_qr_reload_survives_tunnel_and_page_state_failures(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    driver = SimpleNamespace(
        get=MagicMock(side_effect=[RuntimeError("tunnel closed"), None])
    )
    events = []
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_qr_page_state",
        MagicMock(side_effect=RuntimeError("driver disconnected")),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_complete_qr_page",
        lambda *_args: {
            "url": "https://m.gcash.com/checkout",
            "title": "GCash",
        },
    )

    page = gcash_browser_checkout._load_complete_qr_page_with_reload(
        driver,
        "https://m.gcash.com/checkout",
        40,
        None,
        lambda stage, message, detail: events.append((stage, message, detail)),
    )

    assert page["title"] == "GCash"
    assert driver.get.call_count == 2
    assert [event[0] for event in events] == ["gcash_qr_reload"]


def test_gcash_existing_login_reuses_codex_browser_flow(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    calls = []
    driver = object()
    otp_provider = object()
    expected = {"accessToken": "fresh-at"}

    def login_existing_chatgpt_account(
        received_driver,
        email,
        *,
        otp_provider,
        session_timeout,
        password,
        totp_secret,
    ):
        calls.append(
            (
                received_driver,
                email,
                otp_provider,
                session_timeout,
                password,
                totp_secret,
            )
        )
        return expected

    sys.modules["core"].roxy_codex_oauth = SimpleNamespace(
        login_existing_chatgpt_account=login_existing_chatgpt_account
    )

    result = gcash_browser_checkout._login_existing_account(
        driver,
        "member@example.com",
        otp_provider=otp_provider,
        session_timeout=180,
        password="account-password",
        totp_secret="JBSWY3DPEHPK3PXP",
    )

    assert result is expected
    assert calls == [
        (
            driver,
            "member@example.com",
            otp_provider,
            180,
            "account-password",
            "JBSWY3DPEHPK3PXP",
        )
    ]


def test_gcash_browser_login_restores_saved_session_before_otp(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    events = []

    class FakeClient:
        def open_profile(self, **_kwargs):
            return SimpleNamespace(
                profile_id="profile-1",
                debugger_address="127.0.0.1:9222",
                webdriver_url="",
                ws_endpoint="",
                created_by_run=True,
            )

        def close_profile(self, _profile_id):
            raise AssertionError("successful login profile must be preserved")

        def delete_profile(self, _profile_id):
            raise AssertionError("successful login profile must be preserved")

    class FakeDriver:
        def set_page_load_timeout(self, _timeout):
            return None

        def execute_cdp_cmd(self, command, payload):
            assert command == "Network.clearBrowserCookies"
            assert payload == {}

    driver = FakeDriver()
    monkeypatch.setattr(gcash_browser_checkout, "RoxyBrowserClient", FakeClient)
    monkeypatch.setattr(
        gcash_browser_checkout.roxy_registration,
        "_preflight_proxy_exit",
        lambda _proxy: "1.2.3.4",
        raising=False,
    )
    monkeypatch.setattr(
        gcash_browser_checkout.roxy_registration,
        "_build_driver",
        lambda _opened: driver,
        raising=False,
    )
    monkeypatch.setattr(
        gcash_browser_checkout.roxy_registration,
        "_center_browser_window",
        lambda _driver: None,
        raising=False,
    )
    monkeypatch.setattr(
        gcash_browser_checkout.roxy_registration,
        "_verify_roxy_proxy_exit",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_restore_saved_session",
        lambda *_args, **_kwargs: {
            "accessToken": "restored-at",
            "user": {"email": "member@example.com"},
        },
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_login_existing_account",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("OTP login must be skipped")
        ),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_session_material",
        lambda _driver, session: {
            "access_token": session["accessToken"],
            "session": "{}",
            "session_token": "saved-session-token",
            "cookies": "cookie=value",
            "storage_state": {"cookies": [{"name": "cookie", "value": "value"}]},
        },
    )

    result = gcash_browser_checkout.run_gcash_browser_login(
        email="member@example.com",
        old_access_token="old-at",
        registration_proxy="http://register.example:8080",
        request_proxy="http://127.0.0.1:41000",
        saved_session_token="saved-session-token",
        saved_storage_state={"cookies": [{"name": "cookie", "value": "value"}]},
        progress=lambda stage, message, detail: events.append((stage, message, detail)),
    )

    assert result["session_material"]["access_token"] == "restored-at"
    authenticated = next(event for event in events if event[0] == "gcash_browser_authenticated")
    assert authenticated[2]["session_restored"] is True

    otp_calls = []
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_restore_saved_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("expired")),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_login_existing_account",
        lambda _driver, email, **kwargs: otp_calls.append((email, kwargs))
        or {"accessToken": "otp-at", "user": {"email": email}},
    )

    fallback_result = gcash_browser_checkout.run_gcash_browser_login(
        email="member@example.com",
        old_access_token="old-at",
        registration_proxy="http://register.example:8080",
        request_proxy="http://127.0.0.1:41000",
        saved_session_token="expired-session-token",
        password="account-password",
        totp_secret="JBSWY3DPEHPK3PXP",
        progress=lambda stage, message, detail: events.append((stage, message, detail)),
    )

    assert fallback_result["session_material"]["access_token"] == "otp-at"
    assert otp_calls == [
        (
            "member@example.com",
            {
                "otp_provider": None,
                "session_timeout": 180,
                "password": "account-password",
                "totp_secret": "JBSWY3DPEHPK3PXP",
            },
        )
    ]
    assert any(event[0] == "gcash_browser_session_fallback" for event in events)


def test_gcash_saved_session_identity_mismatch_is_rejected(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    commands = []

    class Driver:
        def execute_cdp_cmd(self, command, payload):
            commands.append((command, payload))

        def get(self, _url):
            return None

    driver = Driver()
    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: {
            "accessToken": "not-a-jwt",
            "user": {"email": "other@example.com"},
        }
    )

    with pytest.raises(gcash_browser_checkout.GcashBrowserCheckoutError, match="another email"):
        gcash_browser_checkout._restore_saved_session(
            driver,
            "member@example.com",
            expected_account_id="",
            storage_state={
                "cookies": [
                    {
                        "name": "__Secure-next-auth.session-token",
                        "value": "saved",
                        "domain": ".chatgpt.com",
                    }
                ]
            },
            cookie_header="",
            session_token="fresh-session-token",
            timeout=20,
        )

    assert commands[0][0] == "Network.enable"
    assert commands[1][0] == "Network.setCookies"
    token_cookie = next(
        item
        for item in commands[1][1]["cookies"]
        if item["name"] == "__Secure-next-auth.session-token"
    )
    assert token_cookie["value"] == "fresh-session-token"


def test_gcash_checkout_preserves_and_refocuses_authenticated_chatgpt_tab(monkeypatch):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)

    class FakeSwitchTo:
        def __init__(self, driver):
            self.driver = driver

        def new_window(self, kind):
            assert kind == "tab"
            self.driver.handles.append("gcash")
            self.driver.current_window_handle = "gcash"

        def window(self, handle):
            assert handle in self.driver.handles
            self.driver.current_window_handle = handle

    class FakeDriver:
        def __init__(self):
            self.handles = ["chatgpt"]
            self.current_window_handle = "chatgpt"
            self.switch_to = FakeSwitchTo(self)
            self.urls = []

        @property
        def window_handles(self):
            return list(self.handles)

        def get(self, url):
            self.urls.append((self.current_window_handle, url))

    driver = FakeDriver()
    gcash_browser_checkout.roxy_registration._fetch_chatgpt_session = (
        lambda *_args, **_kwargs: {"accessToken": "logged-in-at"}
    )

    handle = gcash_browser_checkout._open_checkout_in_new_tab(driver)
    driver.get("https://m.gcash.com/checkout")
    session = gcash_browser_checkout._show_logged_in_chatgpt(driver, handle)

    assert handle == "chatgpt"
    assert driver.current_window_handle == "chatgpt"
    assert driver.urls == [
        ("gcash", "https://m.gcash.com/checkout"),
        ("chatgpt", "https://chatgpt.com/"),
    ]
    assert session["accessToken"] == "logged-in-at"


def test_gcash_checkout_restores_saved_session_after_extraction_without_otp(
    monkeypatch,
    tmp_path,
):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    calls = []

    class FakeClient:
        def open_profile(self, *, proxy_url, headless):
            calls.append(("open", proxy_url, headless))
            return SimpleNamespace(
                profile_id="profile-1",
                debugger_address="127.0.0.1:9222",
                webdriver_url=None,
                ws_endpoint=None,
                created_by_run=True,
            )

        def close_profile(self, profile_id):
            calls.append(("close", profile_id))

        def delete_profile(self, profile_id):
            calls.append(("delete", profile_id))

    class FakeDriver:
        current_window_handle = "chatgpt"

        def set_page_load_timeout(self, timeout):
            calls.append(("timeout", timeout))

        def quit(self):
            calls.append(("quit", "profile-1"))

    driver = FakeDriver()
    monkeypatch.setattr(gcash_browser_checkout, "RoxyBrowserClient", FakeClient)
    gcash_browser_checkout.roxy_registration._preflight_proxy_exit = (
        lambda _proxy: {"ip": "139.135.241.82", "country": "PH"}
    )
    gcash_browser_checkout.roxy_registration._verify_roxy_proxy_exit = (
        lambda *_args, **_kwargs: {"ip": "139.135.241.182", "country": "PH"}
    )
    gcash_browser_checkout.roxy_registration._build_driver = lambda _opened: driver
    gcash_browser_checkout.roxy_registration._center_browser_window = lambda _driver: None

    restore_session = MagicMock(return_value={"accessToken": "old-at"})
    otp_login = MagicMock(side_effect=AssertionError("saved session must be reused"))
    monkeypatch.setattr(gcash_browser_checkout, "_restore_saved_session", restore_session)
    monkeypatch.setattr(gcash_browser_checkout, "_login_existing_account", otp_login)
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_open_checkout_in_new_tab",
        lambda _driver: "chatgpt",
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_load_complete_qr_page_with_reload",
        lambda *_args, **_kwargs: {
            "url": "https://m.gcash.com/checkout",
            "title": "GCash",
        },
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_capture_qr_screenshot",
        lambda *_args: {"width": 913, "height": 734, "bytes": 12000},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_show_logged_in_chatgpt",
        lambda *_args: {"accessToken": "old-at"},
    )
    wait_for_payment = MagicMock(
        return_value={"invalidated": True, "poll_attempts": 3, "reason": "unauthorized"}
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_old_token_invalidation",
        wait_for_payment,
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_fresh_plus_session",
        lambda *_args, **_kwargs: (
            {"accessToken": "new-at"},
            {"plan": "plus"},
        ),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_session_material",
        lambda *_args: {"access_token": "new-at", "cookies": "session=new"},
    )

    result = gcash_browser_checkout.run_gcash_browser_checkout(
        email="member@example.com",
        old_access_token="old-at",
        checkout_url="https://m.gcash.com/checkout",
        registration_proxy="http://register.example:8080",
        request_proxy="http://register.example:8080",
        screenshot_path=str(tmp_path / "gcash.png"),
        saved_cookies="session=old",
        expected_account_id="account-1",
    )

    restore_session.assert_called_once()
    otp_login.assert_not_called()
    wait_for_payment.assert_called_once()
    assert result["old_token"]["invalidated"] is True
    assert result["session_material"]["access_token"] == "new-at"
    assert result["subscription"]["plan"] == "plus"


def test_gcash_checkout_attaches_to_preserved_browser_without_reopening_profile(
    monkeypatch,
    tmp_path,
):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    client_events = []
    built = []

    class FakeClient:
        def reopen_profile(self, *_args, **_kwargs):
            raise AssertionError("preserved browser must not be reopened")

        def open_profile(self, *_args, **_kwargs):
            raise AssertionError("preserved browser must not create a new profile")

        def close_profile(self, profile_id):
            client_events.append(("close", profile_id))

        def delete_profile(self, profile_id):
            client_events.append(("delete", profile_id))

    class FakeDriver:
        current_window_handle = "chatgpt"

        def set_page_load_timeout(self, _timeout):
            return None

        def get(self, _url):
            return None

        def quit(self):
            client_events.append(("quit", "profile-1"))

    driver = FakeDriver()
    monkeypatch.setattr(gcash_browser_checkout, "RoxyBrowserClient", FakeClient)
    gcash_browser_checkout.roxy_registration._preflight_proxy_exit = (
        lambda _proxy: {"ip": "139.135.241.82", "country": "PH"}
    )
    gcash_browser_checkout.roxy_registration._verify_roxy_proxy_exit = (
        lambda *_args, **_kwargs: {"ip": "139.135.241.182", "country": "PH"}
    )

    def build_driver(opened):
        built.append(opened)
        return driver

    gcash_browser_checkout.roxy_registration._build_driver = build_driver
    gcash_browser_checkout.roxy_registration._center_browser_window = lambda _driver: None
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_show_logged_in_chatgpt",
        lambda *_args: {"accessToken": "old-at"},
    )
    monkeypatch.setattr(gcash_browser_checkout, "_open_checkout_in_new_tab", lambda _driver: "chatgpt")
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_complete_qr_page",
        lambda *_args: {"url": "https://m.gcash.com/checkout", "title": "GCash"},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_capture_qr_screenshot",
        lambda *_args: {"width": 913, "height": 734, "bytes": 12000},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_old_token_invalidation",
        lambda *_args, **_kwargs: {"invalidated": True},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_fresh_plus_session",
        lambda *_args, **_kwargs: (
            {"accessToken": "new-at"},
            {"plan": "plus"},
        ),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_session_material",
        lambda *_args: {"access_token": "new-at", "cookies": "session=new"},
    )
    result = gcash_browser_checkout.run_gcash_browser_checkout(
        email="member@example.com",
        old_access_token="old-at",
        checkout_url="https://m.gcash.com/checkout",
        registration_proxy="http://register.example:8080",
        request_proxy="http://register.example:8080",
        screenshot_path=str(tmp_path / "gcash.png"),
        profile_id="profile-1",
        browser_connection={"debugger_address": "127.0.0.1:9222"},
    )

    assert result["session_material"]["access_token"] == "new-at"
    assert built[0].profile_id == "profile-1"
    assert built[0].debugger_address == "127.0.0.1:9222"
    assert client_events == [
        ("quit", "profile-1"),
        ("close", "profile-1"),
        ("delete", "profile-1"),
    ]


def test_gcash_qr_failure_rebuilds_profile_and_restores_saved_session(
    monkeypatch,
    tmp_path,
):
    gcash_browser_checkout, _ = _load_gcash_browser_checkout_module(monkeypatch)
    client_events = []
    opened_proxies = []
    selected_proxies = []
    load_calls = []
    restore_calls = []

    class FakeClient:
        def reopen_profile(self, *_args, **_kwargs):
            raise AssertionError("preserved browser must be attached directly")

        def open_profile(self, *, proxy_url, headless):
            opened_proxies.append((proxy_url, headless))
            return SimpleNamespace(
                profile_id="profile-2",
                created_by_run=True,
            )

        def close_profile(self, profile_id):
            client_events.append(("close", profile_id))

        def delete_profile(self, profile_id):
            client_events.append(("delete", profile_id))

    class FakeDriver:
        def __init__(self, profile_id):
            self.profile_id = profile_id
            self.current_window_handle = "chatgpt"

        def set_page_load_timeout(self, _timeout):
            return None

        def quit(self):
            client_events.append(("quit", self.profile_id))

    drivers = {
        "profile-1": FakeDriver("profile-1"),
        "profile-2": FakeDriver("profile-2"),
    }
    monkeypatch.setattr(gcash_browser_checkout, "RoxyBrowserClient", FakeClient)
    gcash_browser_checkout.roxy_registration._preflight_proxy_exit = (
        lambda proxy: {"proxy": proxy}
    )
    gcash_browser_checkout.roxy_registration._verify_roxy_proxy_exit = (
        lambda *_args, **_kwargs: None
    )
    gcash_browser_checkout.roxy_registration._build_driver = (
        lambda opened: drivers[opened.profile_id]
    )
    gcash_browser_checkout.roxy_registration._center_browser_window = (
        lambda _driver: None
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_show_logged_in_chatgpt",
        lambda *_args: {"accessToken": "old-at"},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_open_checkout_in_new_tab",
        lambda _driver: "chatgpt",
    )

    def load_qr(driver, checkout_url, *_args):
        load_calls.append((driver.profile_id, checkout_url))
        if driver.profile_id == "profile-1":
            raise gcash_browser_checkout.GcashBrowserCheckoutError("incomplete")
        return {"url": checkout_url, "title": "GCash"}

    def restore_session(driver, email, **kwargs):
        restore_calls.append((driver.profile_id, email, kwargs))
        return {"accessToken": "old-at"}

    monkeypatch.setattr(
        gcash_browser_checkout,
        "_load_complete_qr_page_with_reload",
        load_qr,
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_restore_saved_session",
        restore_session,
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_capture_qr_screenshot",
        lambda *_args: {"width": 913, "height": 734, "bytes": 12000},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_old_token_invalidation",
        lambda *_args, **_kwargs: {"invalidated": True},
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_wait_for_fresh_plus_session",
        lambda *_args, **_kwargs: (
            {"accessToken": "new-at"},
            {"plan": "plus"},
        ),
    )
    monkeypatch.setattr(
        gcash_browser_checkout,
        "_session_material",
        lambda *_args: {"access_token": "new-at", "cookies": "session=new"},
    )

    primary_proxy = "http://register-0.example:8080"
    backup_proxy = "http://register-1.example:8080"

    def select_proxy(proxy):
        selected_proxies.append(proxy)
        return f"http://request-{len(selected_proxies)}.example:8080"

    result = gcash_browser_checkout.run_gcash_browser_checkout(
        email="member@example.com",
        old_access_token="old-at",
        checkout_url="https://m.gcash.com/checkout",
        registration_proxy=primary_proxy,
        registration_proxies=[primary_proxy, backup_proxy],
        request_proxy="http://request-0.example:8080",
        select_request_proxy=select_proxy,
        screenshot_path=str(tmp_path / "gcash.png"),
        profile_id="profile-1",
        browser_connection={"debugger_address": "127.0.0.1:9222"},
        saved_cookies="session=old",
        expected_account_id="account-1",
    )

    assert result["registration_proxy"] == backup_proxy
    assert result["roxy_profile_id"] == "profile-2"
    assert opened_proxies == [(backup_proxy, True)]
    assert selected_proxies == [backup_proxy]
    assert load_calls == [
        ("profile-1", "https://m.gcash.com/checkout"),
        ("profile-2", "https://m.gcash.com/checkout"),
    ]
    assert restore_calls[0][0:2] == ("profile-2", "member@example.com")
    assert restore_calls[0][2]["cookie_header"] == "session=old"
    assert restore_calls[0][2]["expected_account_id"] == "account-1"
    assert client_events == [
        ("quit", "profile-1"),
        ("close", "profile-1"),
        ("delete", "profile-1"),
        ("quit", "profile-2"),
        ("close", "profile-2"),
        ("delete", "profile-2"),
    ]


def test_gcash_pipeline_ignores_disabled_eligibility_result_and_extracts_link(monkeypatch):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "manual_token", 1)
    monkeypatch.setattr(
        pipeline_module,
        "check_gcash_eligibility",
        lambda *_args, **_kwargs: {
            "status": "ineligible",
            "eligible": False,
            "reason": "gcash_zero_trial_unavailable",
            "message": "GCash checkout is not zero-price",
        },
    )
    def bridge_run_impl(operation, **_kwargs):
        if operation == "upi.subscription":
            return {
                "ok": True,
                "subscription": {
                    "status": "free",
                    "source": "account_check",
                    "active": True,
                },
            }
        assert operation == "gcash.extract"
        return {"ok": True, "link": "https://payments.gcash.com/qr/disabled-check"}
    bridge_run = MagicMock(side_effect=bridge_run_impl)
    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", bridge_run)
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    assert bridge_run.call_count == 2
    assert [call.args[0] for call in bridge_run.call_args_list] == [
        "upi.subscription",
        "gcash.extract",
    ]
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["status"] == "succeeded"
    assert saved["result"]["gcash_eligibility"]["status"] == "disabled"
    assert saved["result"]["link"] == "https://payments.gcash.com/qr/disabled-check"


@pytest.mark.parametrize(
    ("plan", "error_code"),
    (("plus", "at_not_free"), ("team", "at_not_free"), ("unknown", "at_plan_unknown")),
)
def test_gcash_pipeline_requires_explicit_free_before_eligibility(
    monkeypatch,
    plan,
    error_code,
):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "manual_token", 1)
    eligibility_check = MagicMock()
    monkeypatch.setattr(pipeline_module, "check_gcash_eligibility", eligibility_check)
    monkeypatch.setattr(
        pipeline_module,
        "_verify_upi_subscription",
        lambda **_kwargs: {
            "plan": plan,
            "source": "account_check",
            "active": plan != "unknown",
            "checked_at": "2026-08-08T00:00:00Z",
        },
    )
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    eligibility_check.assert_not_called()
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["status"] == "failed"
    assert saved["error_code"] == error_code
    assert saved["result"]["failed_stage"] == "gcash_subscription_check"
    assert saved["result"]["preflight_plan"] == plan
    assert saved["result"]["gcash_subscription_check"]["plan"] == plan


def test_gcash_pipeline_stops_on_expired_at_before_eligibility(monkeypatch):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from services.legacy_engine_bridge import LegacyBridgeError
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "manual_token", 1)
    eligibility_check = MagicMock()
    monkeypatch.setattr(pipeline_module, "check_gcash_eligibility", eligibility_check)

    def expired_subscription(operation, *, on_event, **_kwargs):
        assert operation == "upi.subscription"
        on_event(
            {
                "type": "error",
                "stage": "subscription_check",
                "error_type": "SubscriptionStatusError",
                "error_code": "token_expired",
                "message": "账号 Access Token 已过期",
            }
        )
        raise LegacyBridgeError("账号 Access Token 已过期")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", expired_subscription)
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    eligibility_check.assert_not_called()
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["status"] == "failed"
    assert saved["error_code"] == "token_expired"
    assert saved["result"]["failed_stage"] == "gcash_subscription_check"
    assert saved["result"]["bridge_error"]["error_code"] == "token_expired"


def test_gcash_account_pool_continues_as_free_on_subscription_403(monkeypatch):
    import application.workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from services.legacy_engine_bridge import LegacyBridgeError
    from tests.test_workbench_pipeline import FakeLogger, _seed_run
    from workbenches import gcash_proxy_allocator

    repository, run, stored = _seed_run("gcash", "existing_accounts", 1)
    proxies = [f"http://proxy-{index}.example:8080" for index in range(1, 7)]
    used_proxies = []
    eligibility_check = MagicMock(
        return_value={
            "status": "ineligible",
            "eligible": False,
            "reason": "fixture_stop_after_subscription",
        }
    )
    monkeypatch.setattr(pipeline_module, "check_gcash_eligibility", eligibility_check)
    monkeypatch.setattr(
        pipeline_module,
        "_gcash_browser_account_material",
        MagicMock(side_effect=RuntimeError("fixture_stop_after_subscription")),
    )

    def subscription_bridge(operation, *, config, on_event, **_kwargs):
        if operation == "gcash.extract":
            return {"ok": True, "link": "https://payments.gcash.com/qr/rotation"}
        assert operation == "upi.subscription"
        attempt = len(used_proxies)
        used_proxies.append(config["upi_inout_proxy_pool"])
        on_event(
            {
                "type": "error",
                "stage": "subscription_check",
                "error_type": "SubscriptionStatusError",
                "error_code": "http_403",
                "status_code": 403,
                "message": "ChatGPT 拒绝订阅查询（HTTP 403）",
            }
        )
        raise LegacyBridgeError("ChatGPT 拒绝订阅查询（HTTP 403）")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", subscription_bridge)
    monkeypatch.setattr(
        gcash_proxy_allocator,
        "reserve_gcash_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "registration_proxy_pool": "\n".join(proxies),
                    "gcash_checkout_proxy_pool": "http://ph.example:8080",
                    "gcash_promotion_proxy_pool": "http://promo.example:8080",
                }
            ],
            {"registration": {}, "channel": {}, "promotion": {}},
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "gcash",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "registration_proxy_pool": "\n".join(proxies),
                "gcash_checkout_proxy_pool": "http://ph.example:8080",
                "gcash_promotion_proxy_pool": "http://promo.example:8080",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    assert used_proxies == proxies[:1]
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["status"] == "failed"
    assert saved["error_code"] == "RuntimeError"
    assert saved["result"]["link"] == "https://payments.gcash.com/qr/rotation"
    check = saved["result"]["gcash_subscription_check"]
    assert check["status"] == "bypassed"
    assert check["plan"] == "free"
    assert check["source"] == "assumed_free_http_403"
    attempts = saved["result"]["gcash_subscription_check"]["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["error_code"] == "http_403"
    assert attempts[0]["status"] == "bypassed"
    assert attempts[0]["fallback"] == "free"
    eligibility_check.assert_not_called()


def test_gcash_bridge_chains_global_proxy_for_each_active_stage(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    chains = []
    calls = []

    class FakeProxyChainServer:
        def __init__(self, local_proxy, dynamic_proxy):
            self.local_proxy = local_proxy
            self.dynamic_proxy = dynamic_proxy
            self.url = f"http://127.0.0.1:{41000 + len(chains)}"

        def __enter__(self):
            chains.append((self.local_proxy, self.dynamic_proxy, self.url))
            return self

        def __exit__(self, *_args):
            return None

    def normalize_proxy_url(value, default_scheme="http"):
        value = str(value or "").strip()
        return value if "://" in value else f"{default_scheme}://{value}"

    def prepare(_token, checkout_proxy, **_kwargs):
        calls.append(("prepare", checkout_proxy))
        return {"checkout": {"checkout_id": "oaics_test"}}

    def promote(_token, prepared, promotion_proxy, **_kwargs):
        assert prepared["checkout"]["checkout_id"] == "oaics_test"
        calls.append(("promotion", promotion_proxy))
        return {**prepared, "promotion": {"amount": 0}}

    def finalize(_token, promoted, checkout_proxy, **_kwargs):
        assert promoted["promotion"]["amount"] == 0
        calls.append(("action", checkout_proxy))
        return {
            "long_url": "https://pay.example/gcash",
            "checkout_id": "oaics_test",
        }

    fake_core = SimpleNamespace(
        normalize_proxy_url=normalize_proxy_url,
        ProxyChainServer=FakeProxyChainServer,
        opll_prepare_ph_gcash_checkout=prepare,
        opll_apply_ph_gcash_promotion=promote,
        opll_finalize_ph_gcash_link=finalize,
    )
    fake_package = SimpleNamespace(core=fake_core)
    monkeypatch.setitem(sys.modules, "core.gcash_source", fake_package)
    monkeypatch.setitem(sys.modules, "core.gcash_source.core", fake_core)

    result = bridge_runner.run_gcash(
        {
            "input": {"access_token": "token"},
            "config": {
                "local_proxy": "http://127.0.0.1:7897",
                "gcash_checkout_proxy_pool": "ph.example:1080",
                "gcash_promotion_proxy_pool": "promo.example:1080",
                "gcash_max_attempts": 1,
            },
        }
    )

    assert result["link"] == "https://pay.example/gcash"
    assert result["checkout_proxy_index"] == 0
    assert chains == [
        (
            "http://127.0.0.1:7897",
            "socks5h://ph.example:1080",
            "http://127.0.0.1:41000",
        ),
        (
            "http://127.0.0.1:7897",
            "socks5h://promo.example:1080",
            "http://127.0.0.1:41001",
        ),
        (
            "http://127.0.0.1:7897",
            "socks5h://ph.example:1080",
            "http://127.0.0.1:41002",
        ),
    ]
    assert calls == [
        ("prepare", "http://127.0.0.1:41000"),
        ("promotion", "http://127.0.0.1:41001"),
        ("action", "http://127.0.0.1:41002"),
    ]


def test_gcash_browser_bridge_uses_chain_for_preflight_and_provider_proxy_for_roxy(
    monkeypatch,
):
    from vendor.turb_gpt_free_register import bridge_runner

    events = []
    provider_proxy = "socks5h://user:pass@ph.example:1080"
    global_proxy = "http://127.0.0.1:7897"

    class FakeBrowserProxyChain:
        def __init__(self, upstream_proxy, clash_proxy):
            events.append(("chain_init", upstream_proxy, clash_proxy))

        def start(self):
            events.append(("chain_start",))
            return "http://127.0.0.1:45678"

        def close(self):
            events.append(("chain_close",))

    def fake_browser_checkout(**kwargs):
        events.append(
            (
                "browser_checkout",
                kwargs["registration_proxy"],
                kwargs["request_proxy"],
                kwargs["password"],
                kwargs["totp_secret"],
            )
        )
        return {"profile_id": "profile-1"}

    fake_browser_module = ModuleType("core.gcash_browser_checkout")
    fake_browser_module.run_gcash_browser_checkout = fake_browser_checkout
    fake_proxy_chain_module = ModuleType("core.proxy_chain")
    fake_proxy_chain_module.BrowserProxyChain = FakeBrowserProxyChain

    import core as core_package

    monkeypatch.setattr(
        core_package,
        "gcash_browser_checkout",
        fake_browser_module,
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "core.gcash_browser_checkout", fake_browser_module)
    monkeypatch.setitem(sys.modules, "core.proxy_chain", fake_proxy_chain_module)
    monkeypatch.setattr(bridge_runner, "configure_legacy_runtime", lambda _config: None)
    monkeypatch.setattr(bridge_runner, "_configure_roxy_registration", lambda *_args: None)
    monkeypatch.setattr(bridge_runner, "emit", lambda *_args, **_kwargs: None)

    result = bridge_runner.run_gcash_browser_checkout(
        {
            "input": {
                "email": "fixture@example.invalid",
                "access_token": "old-token",
                "checkout_url": "https://pay.example/gcash",
                "registration_proxy": provider_proxy,
                "screenshot_path": "C:/temp/gcash-qr.png",
                "password": "account-password",
                "totp_secret": "JBSWY3DPEHPK3PXP",
                "mailbox": {"source": "icloud"},
            },
            "config": {"local_proxy": global_proxy},
        }
    )

    assert result == {"ok": True, "gcash_browser": {"profile_id": "profile-1"}}
    assert events == [
        ("chain_init", provider_proxy, global_proxy),
        ("chain_start",),
        (
            "browser_checkout",
            provider_proxy,
            "http://127.0.0.1:45678",
            "account-password",
            "JBSWY3DPEHPK3PXP",
        ),
        ("chain_close",),
    ]


def test_gcash_bridge_retries_promotion_without_recreating_checkout(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    calls = []

    def normalize_proxy_url(value, default_scheme="http"):
        value = str(value or "").strip()
        if not value:
            return ""
        return value if "://" in value else f"{default_scheme}://{value}"

    def prepare(_token, checkout_proxy, **_kwargs):
        calls.append(("prepare", checkout_proxy))
        return {"checkout": {"checkout_id": "oaics_test"}}

    def promote(_token, prepared, promotion_proxy, **_kwargs):
        assert prepared["checkout"]["checkout_id"] == "oaics_test"
        calls.append(("promotion", promotion_proxy))
        if promotion_proxy.endswith("promo-0.example:1080"):
            raise RuntimeError("first promotion route failed")
        return {**prepared, "promotion": {"amount": 0}}

    def finalize(_token, promoted, checkout_proxy, **_kwargs):
        assert promoted["promotion"]["amount"] == 0
        calls.append(("action", checkout_proxy))
        return {
            "long_url": "https://pay.example/gcash",
            "checkout_id": "oaics_test",
        }

    fake_core = SimpleNamespace(
        normalize_proxy_url=normalize_proxy_url,
        ProxyChainServer=None,
        opll_prepare_ph_gcash_checkout=prepare,
        opll_apply_ph_gcash_promotion=promote,
        opll_finalize_ph_gcash_link=finalize,
    )
    fake_package = SimpleNamespace(core=fake_core)
    monkeypatch.setitem(sys.modules, "core.gcash_source", fake_package)
    monkeypatch.setitem(sys.modules, "core.gcash_source.core", fake_core)

    result = bridge_runner.run_gcash(
        {
            "input": {"access_token": "token"},
            "config": {
                "gcash_checkout_proxy_pool": "ph-0.example:1080\nph-1.example:1080",
                "gcash_promotion_proxy_pool": "promo-0.example:1080\npromo-1.example:1080",
                "gcash_max_attempts": 2,
            },
        }
    )

    assert calls == [
        ("prepare", "socks5h://ph-0.example:1080"),
        ("promotion", "socks5h://promo-0.example:1080"),
        ("promotion", "socks5h://promo-1.example:1080"),
        ("action", "socks5h://ph-0.example:1080"),
    ]
    assert result["checkout_prepare_proxy_index"] == 0
    assert result["checkout_proxy_index"] == 0
    assert result["promotion_proxy_index"] == 1
    assert result["stage_attempts"] == {
        "checkout_prepare": 1,
        "promotion": 2,
        "checkout_action": 1,
    }


def test_gcash_bridge_retries_action_without_recreating_completed_stages(monkeypatch):
    from vendor.turb_gpt_free_register import bridge_runner

    calls = []

    def normalize_proxy_url(value, default_scheme="http"):
        value = str(value or "").strip()
        if not value:
            return ""
        return value if "://" in value else f"{default_scheme}://{value}"

    def prepare(_token, checkout_proxy, **_kwargs):
        calls.append(("prepare", checkout_proxy))
        return {"checkout": {"checkout_id": "oaics_test"}}

    def promote(_token, prepared, promotion_proxy, **_kwargs):
        calls.append(("promotion", promotion_proxy))
        return {**prepared, "promotion": {"amount": 0}}

    def finalize(_token, promoted, checkout_proxy, **_kwargs):
        assert promoted["promotion"]["amount"] == 0
        calls.append(("action", checkout_proxy))
        if checkout_proxy.endswith("ph-0.example:1080"):
            raise RuntimeError("first action route failed")
        return {
            "long_url": "https://pay.example/gcash",
            "checkout_id": "oaics_test",
        }

    fake_core = SimpleNamespace(
        normalize_proxy_url=normalize_proxy_url,
        ProxyChainServer=None,
        opll_prepare_ph_gcash_checkout=prepare,
        opll_apply_ph_gcash_promotion=promote,
        opll_finalize_ph_gcash_link=finalize,
    )
    fake_package = SimpleNamespace(core=fake_core)
    monkeypatch.setitem(sys.modules, "core.gcash_source", fake_package)
    monkeypatch.setitem(sys.modules, "core.gcash_source.core", fake_core)

    result = bridge_runner.run_gcash(
        {
            "input": {"access_token": "token"},
            "config": {
                "gcash_checkout_proxy_pool": (
                    "ph-0.example:1080\nph-1.example:1080"
                ),
                "gcash_promotion_proxy_pool": "promo-0.example:1080",
                "gcash_max_attempts": 2,
            },
        }
    )

    assert calls == [
        ("prepare", "socks5h://ph-0.example:1080"),
        ("promotion", "socks5h://promo-0.example:1080"),
        ("action", "socks5h://ph-0.example:1080"),
        ("action", "socks5h://ph-1.example:1080"),
    ]
    assert result["checkout_prepare_proxy_index"] == 0
    assert result["checkout_proxy_index"] == 1
    assert result["promotion_proxy_index"] == 0
    assert result["stage_attempts"] == {
        "checkout_prepare": 1,
        "promotion": 1,
        "checkout_action": 2,
    }


def test_gcash_custom_method_finder_uses_gcash_sibling_metadata():
    payload = {
        "custom_payment_method_types": [
            {"id": "cpmt_other123", "display_name": "Other Wallet"},
            {
                "custom_payment_method_type_id": "cpmt_gcash456",
                "display_name": "GCash",
                "provider": "Adyen",
            },
        ]
    }

    assert gcash_core.opll_find_gcash_custom_payment_method_id(payload) == "cpmt_gcash456"
    assert gcash_core.opll_find_gcash_custom_payment_method_id(
        {"state": '{"wallet":{"name":"GCash","value":"cpmt_json789"}}'}
    ) == "cpmt_json789"


def test_gcash_qr_finder_prefers_explicit_gcash_deep_link():
    result = gcash_core.opll_find_gcash_qr_link(
        {
            "action": {
                "url": "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test",
                "qrCode": {"deepLink": "gcash://pay/merchant/qr-token"},
            }
        }
    )

    assert result["link"] == "gcash://pay/merchant/qr-token"
    assert result["score"] > 100


def test_gcash_qr_finder_prefers_merchant_auth_scan_url_and_preserves_query():
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&sellerName=OpenAI%20OpCo%2C%20LLC"
        "&state=KMPZBHNWW3WWL9G3&signature=abc%2Bdef%2Fghi%3D%3D"
    )
    result = gcash_core.opll_find_gcash_qr_link(
        {"deepLink": "gcash://pay/merchant/qr-token"},
        {"redirect": merchant_auth},
    )

    assert result["link"] == merchant_auth
    assert "signature=abc%2Bdef%2Fghi%3D%3D" in result["link"]


def test_gcash_qr_resolver_follows_adyen_location_to_merchant_auth():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&state=test&signature=signed%2Bvalue%3D"
    )
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.return_value = FakeResponse(
        status_code=302,
        headers={"Location": merchant_auth},
        url=action_url,
    )

    with patch.object(gcash_core, "opll_new_http_session", return_value=provider):
        result = gcash_core.opll_resolve_gcash_qr_link("", action_url)

    assert result["link"] == merchant_auth
    assert result["provider_final_url"] == merchant_auth
    assert provider.get.call_count == 1
    assert all(call.kwargs["allow_redirects"] is False for call in provider.get.call_args_list)


def test_gcash_qr_resolver_retries_adyen_proxy_failure_on_same_route():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.side_effect = [
        requests.exceptions.ProxyError("Unable to connect to proxy"),
        FakeResponse(
            status_code=302,
            headers={"Location": merchant_auth},
            url=action_url,
        ),
    ]

    with (
        patch.object(gcash_core, "opll_new_http_session", return_value=provider),
        patch.object(gcash_core.time, "sleep"),
    ):
        result = gcash_core.opll_resolve_gcash_qr_link(
            "http://127.0.0.1:41000", action_url
        )

    assert result["link"] == merchant_auth
    assert result["provider_final_url"] == merchant_auth
    assert result["provider_error"] == ""
    assert provider.get.call_count == 2


def test_gcash_qr_resolver_does_not_accept_adyen_intermediate_as_final_link():
    action_url = "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test"
    provider = MagicMock()
    provider.headers = {}
    provider.proxies = {}
    provider.get.return_value = FakeResponse(status_code=200, url=action_url)

    with patch.object(gcash_core, "opll_new_http_session", return_value=provider):
        result = gcash_core.opll_resolve_gcash_qr_link("", action_url)

    assert result["link"] == ""
    assert result["provider_http_status"] == 200


def test_gcash_amount_parser_reads_nested_checkout_state_total():
    amount, source = gcash_core.opll_gcash_checkout_amount_info(
        _gcash_checkout_state(amount=110000)
    )
    assert amount == "110000"
    assert source.endswith("checkout_state.total.total.minorUnitsAmount")

    amount, source = gcash_core.opll_gcash_checkout_amount_info(
        {"checkout_session": _gcash_checkout_state()}
    )
    assert amount == "0"
    assert source.startswith("checkout_session.")

    amount, source = gcash_core.opll_gcash_checkout_amount_info(
        {"checkout_state": {"total": {"minorUnitsAmount": 0}}}
    )
    assert amount == "0"
    assert source.endswith("checkout_state.total.minorUnitsAmount")


def test_gcash_action_stops_when_latest_checkout_amount_is_nonzero():
    session = MagicMock()
    session.get.side_effect = [
        FakeResponse(status_code=200, payload=_gcash_checkout_state(amount=110000)),
        FakeResponse(status_code=200, text="<html>checkout</html>"),
    ]
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{"id": "cpmt_gcash_test", "display_name": "GCash"}],
        },
        "_gcash_promotion_response": _gcash_checkout_state(amount=0),
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
    ):
        with pytest.raises(RuntimeError, match="优惠未保持"):
            gcash_core.opll_submit_gcash_action("token", checkout)

    assert session.post.call_count == 0


def test_gcash_action_does_not_fall_back_to_stale_promotion_when_state_read_fails():
    session = MagicMock()
    session.get.return_value = FakeResponse(status_code=503, payload={})
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{"id": "cpmt_gcash_test", "display_name": "GCash"}],
        },
        "_gcash_promotion_response": _gcash_checkout_state(amount=0),
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
    ):
        with pytest.raises(RuntimeError, match="最新 checkout 状态读取失败"):
            gcash_core.opll_submit_gcash_action("token", checkout)

    assert session.post.call_count == 0


def test_gcash_can_confirm_false_continues_confirm_approve_and_provider_start():
    session = MagicMock()
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?merchantName=Adyen%20N.V.&state=test&signature=signed%2Bvalue%3D"
    )

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(payload=_gcash_checkout_state())
        return FakeResponse(text="<html>checkout</html>")

    confirm_calls = 0

    def post(url, **_kwargs):
        nonlocal confirm_calls
        if url.endswith("/checkout/confirm"):
            confirm_calls += 1
            if confirm_calls == 1:
                raise requests.exceptions.ProxyError(
                    "Unable to connect to proxy: tunnel connection closed"
                )
            return FakeResponse(status_code=409, payload={"result": "blocked"})
        if url.endswith("/sentinel/ping"):
            return FakeResponse(payload={"ok": True})
        if url.endswith("/checkout/approve"):
            return FakeResponse(payload={"result": "approved"})
        if url.endswith("/custom_payment_method/start"):
            return FakeResponse(payload={"action": {"url": "https://adyen.example/redirect"}})
        raise AssertionError(url)

    session.get.side_effect = get
    session.post.side_effect = post
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{
                "id": "cpmt_gcash_test",
                "display_name": "GCash",
            }],
        },
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
        patch.object(gcash_core.time, "sleep"),
        patch.object(
            gcash_core,
            "opll_resolve_gcash_qr_link",
            return_value={
                "link": merchant_auth,
                "source": "provider.location",
                "provider_final_url": merchant_auth,
                "provider_http_status": 302,
            },
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["qr_link"] == merchant_auth
    assert confirm_calls == 2
    approve_call = next(
        call for call in session.post.call_args_list
        if call.args[0].endswith("/checkout/approve")
    )
    assert approve_call.kwargs["headers"]["x-openai-target-path"] == (
        "/checkout/openai_llc/oaics_test"
    )
    assert approve_call.kwargs["headers"]["x-openai-target-route"] == (
        "/checkout/[processorEntity]/[checkoutSessionId]"
    )
    assert [item["name"] for item in result["trace"]] == [
        "checkout_amount_verify",
        "checkout_preflight",
        "confirm",
        "approve",
        "custom_payment_method_start",
    ]
    assert result.get("requires_browser_confirm") is not True


def test_gcash_confirm_200_non_approval_result_starts_provider_directly():
    session = MagicMock()

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(payload=_gcash_checkout_state())
        return FakeResponse(text="<html>checkout</html>")

    def post(url, **_kwargs):
        if url.endswith("/checkout/confirm"):
            return FakeResponse(payload={"status": "ready"})
        if url.endswith("/custom_payment_method/start"):
            return FakeResponse(payload={"action": {"url": "https://adyen.example/redirect"}})
        if url.endswith("/checkout/approve"):
            raise AssertionError("approve must not run after a successful non-blocked confirm")
        raise AssertionError(url)

    session.get.side_effect = get
    session.post.side_effect = post
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{
                "id": "cpmt_gcash_test",
                "display_name": "GCash",
            }],
        },
    }
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
        patch.object(
            gcash_core,
            "opll_resolve_gcash_qr_link",
            return_value={
                "link": merchant_auth,
                "source": "provider.location",
                "provider_final_url": merchant_auth,
                "provider_http_status": 302,
            },
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["qr_link"] == merchant_auth
    assert [item["name"] for item in result["trace"]] == [
        "checkout_amount_verify",
        "checkout_preflight",
        "confirm",
        "custom_payment_method_start",
    ]


def test_gcash_blocked_approve_500_fails_fast_after_three_identical_responses():
    session = MagicMock()
    events = []

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(payload=_gcash_checkout_state())
        return FakeResponse(text="<html>checkout</html>")

    def post(url, **_kwargs):
        if url.endswith("/checkout/confirm"):
            return FakeResponse(status_code=409, payload={"result": "blocked"})
        if url.endswith("/sentinel/ping"):
            return FakeResponse(payload={"ok": True})
        if url.endswith("/checkout/approve"):
            return FakeResponse(status_code=500, payload={"status": "error", "code": "same"})
        raise AssertionError(url)

    session.get.side_effect = get
    session.post.side_effect = post
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {
            "custom_payment_methods": [{
                "id": "cpmt_gcash_test",
                "display_name": "GCash",
            }],
        },
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(gcash_core, "opll_stripe_init", return_value={}),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
        patch.object(gcash_core.time, "sleep"),
    ):
        with pytest.raises(RuntimeError, match="approve"):
            gcash_core.opll_submit_gcash_action(
                "token",
                checkout,
                progress_callback=lambda event: events.append(event),
            )

    approve_calls = [
        call for call in session.post.call_args_list
        if call.args[0].endswith("/checkout/approve")
    ]
    assert len(approve_calls) == 3
    assert any(event.get("approval_fail_fast") is True for event in events)


def test_gcash_cookie_session_refresh_reuses_checkout_proxy():
    with patch.object(
        gcash_core,
        "opll_session_from_cookie",
        return_value={"accessToken": "fresh-token"},
    ) as refresh:
        token = gcash_core.opll_access_token_with_cookie(
            "stale-token",
            "__Secure-next-auth.session-token=session",
            "http://ph.example:8080",
        )

    assert token == "fresh-token"
    refresh.assert_called_once_with(
        "__Secure-next-auth.session-token=session",
        proxy_url="http://ph.example:8080",
    )


def test_generated_gcash_profiles_are_complete_philippine_profiles():
    for _ in range(100):
        profile = gcash_core.opll_generate_ph_profile("gcash@example.com")

        assert profile["country"] == "PH"
        assert profile["phone"].startswith("+63")
        assert profile["email"] == "gcash@example.com"
        assert all(
            str(profile.get(field) or "").strip()
            for field in (
                "name",
                "first_name",
                "last_name",
                "line1",
                "house_number",
                "city",
                "state",
                "postal_code",
            )
        )


def test_gcash_source_applies_generated_ph_billing_after_checkout_creation():
    billing = {
        "name": "Juan Santos",
        "email": "gcash@example.com",
        "phone": "+639171234567",
        "country": "PH",
        "line1": "10 Ayala Avenue",
        "line2": "",
        "city": "Makati",
        "state": "Metro Manila",
        "postal_code": "1200",
    }
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "billing_country": "PH",
        "currency": "PHP",
        "raw_checkout": {},
    }
    promotion = {"checkout_id": "oaics_test", "amount_total": 0}
    merchant_auth = (
        "https://m.gcash.com/gcashapp/gcash-merchants-auth/index.html"
        "?state=test&signature=signed%2Bvalue%3D"
    )
    action = {
        "action_url": "https://checkoutshopper-live.adyen.com/checkoutPaymentRedirect?redirectData=test",
        "verification_url": "",
        "qr_link": merchant_auth,
        "qr_source": "provider.location",
        "requires_browser_confirm": False,
        "trace": [],
    }
    progress = []

    with (
        patch.object(gcash_core, "opll_generate_ph_profile", return_value=billing),
        patch.object(gcash_core, "opll_create_checkout", return_value=dict(checkout)) as create,
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_update_promotion",
            return_value=promotion,
        ) as promote,
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_sync_billing",
            side_effect=AssertionError("GCash must not write billing after promotion"),
        ) as sync_billing,
        patch.object(gcash_core, "opll_submit_gcash_action", return_value=action),
        patch.object(gcash_core, "opll_checkout_expires_at", return_value=(0, "")),
    ):
        result = gcash_core.generate_opll_ph_gcash_link(
            "token",
            "http://ph.example:8080",
            "http://promo.example:8080",
            chatgpt_cookie="oai-sc=session",
            billing_email="gcash@example.com",
            progress_callback=progress.append,
        )

    assert create.call_args.args[1:3] == ("PH", "PHP")
    assert "billing_profile" not in create.call_args.kwargs
    assert promote.call_args.kwargs["billing_profile"] is billing
    assert promote.call_args.kwargs["include_full_profile"] is True
    sync_billing.assert_not_called()
    assert result["long_url"] == merchant_auth
    assert result["gcash_qr_link"] == merchant_auth
    assert result["billing_profile"] == billing
    assert result["local_payment_version"] == "gcash-qr-protocol-v2"
    billing_stage = next(
        event for event in progress if event.get("stage_key") == "gcash_billing"
    )
    assert billing_stage["skipped"] is True


def test_gcash_source_stops_before_action_when_promotion_amount_is_nonzero():
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "billing_country": "PH",
        "currency": "PHP",
        "raw_checkout": {},
    }
    promotion = {
        "checkout_session": {
            "checkout_session_id": "oaics_test",
            **_gcash_checkout_state(amount=110000),
        }
    }
    with (
        patch.object(gcash_core, "opll_generate_ph_profile", return_value={"country": "PH"}),
        patch.object(gcash_core, "opll_create_checkout", return_value=dict(checkout)),
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_update_promotion",
            return_value=promotion,
        ),
        patch.object(gcash_core, "opll_submit_gcash_action") as submit,
    ):
        with pytest.raises(RuntimeError, match="金额不是 0"):
            gcash_core.generate_opll_ph_gcash_link(
                "token",
                "http://ph.example:8080",
                "http://promo.example:8080",
            )

    submit.assert_not_called()


def test_gcash_missing_api_method_preserves_browser_checkout_handoff():
    session = MagicMock()

    def get(url, **_kwargs):
        if "/backend-api/payments/checkout/" in url:
            return FakeResponse(
                payload={
                    "checkout_state": {"canConfirm": True},
                    "available_wallet": "GCash",
                }
            )
        return FakeResponse(text="<html>checkout</html>")

    session.get.side_effect = get
    checkout = {
        "checkout_id": "oaics_test",
        "cs_id": "oaics_test",
        "processor_entity": "openai_llc",
        "raw_checkout": {},
        "_gcash_promotion_response": {},
    }
    with (
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(
            gcash_core,
            "opll_stripe_init",
            return_value={"payment_method_types": ["card", "link"]},
        ),
    ):
        result = gcash_core.opll_submit_gcash_action("token", checkout)

    assert result["requires_browser_confirm"] is True
    assert result["verification_url"] == (
        "https://chatgpt.com/checkout/openai_llc/oaics_test"
    )
    assert result["confirm_payload"]["reason"] == "gcash_method_id_not_exposed_to_api"
    assert result["trace"][0]["stripe_payment_methods"] == ["card", "link"]


def test_gcash_account_pool_is_isolated_from_kakao_history():
    from infrastructure.workbenches_repository import WorkbenchesRepository
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    account = _save_chatgpt_account("gcash-isolated@example.com")
    _record_workbench_attempt(
        account,
        module_key="kakao",
        suffix="gcash-isolation",
        result={"payment": {"plus_confirmed": True, "status": "succeeded"}},
    )

    repository = WorkbenchesRepository()
    assert repository.get_kakao_account_pool_state(account["id"])["status"] == "completed"
    gcash_state = repository.get_gcash_account_pool_state(account["id"])
    assert gcash_state["status"] == "available"
    assert gcash_state["reason"] == "not_run"


def test_gcash_existing_accounts_prepares_selected_accounts(client):
    from application.workbenches import WorkbenchesService
    from core.base_platform import AccountStatus
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    service = WorkbenchesService()
    selected1 = _save_chatgpt_account("gcash-selected1@example.com")
    _record_workbench_attempt(selected1, module_key="gcash", suffix="selected1")
    selected2 = _save_chatgpt_account("gcash-selected2@example.com")
    _record_workbench_attempt(selected2, module_key="gcash", suffix="selected2")
    _save_chatgpt_account("gcash-invalid@example.com", status=AccountStatus.INVALID)
    _save_chatgpt_account("gcash-plus@example.com", status=AccountStatus.SUBSCRIBED)

    prepared = service._prepare_inputs(
        "gcash",
        "existing_accounts",
        {
            "account_ids": [selected1["id"], selected2["id"]],
        },
    )

    assert [item["account_id"] for item in prepared] == [
        selected1["id"],
        selected2["id"],
    ]
    assert prepared[0]["email"] == "gcash-selected1@example.com"
    assert prepared[0]["credential"]["access_token"]
    assert prepared[1]["email"] == "gcash-selected2@example.com"
    assert prepared[1]["credential"]["access_token"]


def test_gcash_selection_defers_visible_eligibility_check_without_refill():
    from application.workbenches import WorkbenchesService
    from tests.test_workbenches_api import _save_chatgpt_account

    selected = _save_chatgpt_account("gcash-precheck-ineligible@example.com")

    service = WorkbenchesService()
    gcash = service._prepare_inputs(
        "gcash",
        "existing_accounts",
        {
            "account_ids": [selected["id"]],
            "options": {
                "account_batch_target": 1,
                "account_scan_limit": 200,
                "smart_account_refill": False,
            },
        },
    )
    kakao = service._prepare_inputs(
        "kakao",
        "existing_accounts",
        {
            "account_ids": [selected["id"]],
            "options": {
                "account_batch_target": 1,
                "account_scan_limit": 200,
                "smart_account_refill": False,
            },
        },
    )

    assert [item["account_id"] for item in gcash] == [selected["id"]]
    assert [item["account_id"] for item in kakao] == [selected["id"]]


def test_gcash_results_include_module_specific_pool_state():
    from application.workbenches import WorkbenchesService
    from tests.test_workbenches_api import _record_workbench_attempt, _save_chatgpt_account

    account = _save_chatgpt_account("gcash-result-pool@example.com")
    _record_workbench_attempt(
        account,
        module_key="gcash",
        suffix="result-pool",
        result={"link": "https://pay.example/gcash-result-pool"},
    )

    history = WorkbenchesService().list_module_results("gcash", page=1, page_size=100)
    item = next(entry for entry in history["items"] if entry["account_id"] == account["id"])
    assert item["account_pool"]["status"] == "available"
    assert item["account_pool"]["selectable"] is True
    assert item["account_pool"]["reason"] == "link_generated_without_payment_success"


def test_local_gcash_eligibility_probe_stops_before_provider_start():
    session = MagicMock()
    session.get.side_effect = [
        FakeResponse(status_code=200, payload=_gcash_checkout_state()),
        FakeResponse(status_code=200, text="<html>gcash</html>"),
    ]
    session.post.return_value = FakeResponse(
        status_code=409,
        payload={"result": "requires_approval"},
    )
    checkout = {
        "checkout_id": "oaics_probe",
        "cs_id": "oaics_probe",
        "processor_entity": "openai_llc",
        "raw_checkout": {},
    }
    with (
        patch.object(gcash_core, "opll_generate_ph_profile", return_value={"country": "PH"}),
        patch.object(gcash_core, "opll_create_checkout", return_value=dict(checkout)),
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_update_promotion",
            return_value={"checkout_id": "oaics_probe", "amount_total": 0},
        ),
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_sync_billing",
            side_effect=AssertionError("eligibility must not write billing after promotion"),
        ),
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(
            gcash_core,
            "opll_stripe_init",
            return_value={
                "total_summary": {"due": 0},
                "payment_method_types": ["gcash"],
            },
        ),
        patch.object(
            gcash_core,
            "opll_find_gcash_custom_payment_method_id",
            return_value="cpmt_gcash",
        ),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
    ):
        result = gcash_core.check_opll_ph_gcash_eligibility(
            "token",
            "http://ph.example:8080",
            "http://promo.example:8080",
        )

    assert result["eligible"] is True
    assert result["checkout_amount_is_zero"] is True
    assert result["payment_method_available"] is True
    assert all(
        "custom_payment_method/start" not in str(call.args[0])
        for call in session.post.call_args_list
    )


def test_local_gcash_eligibility_probe_ignores_checkout_confirmation_currency():
    session = MagicMock()
    session.get.side_effect = [
        FakeResponse(status_code=200, payload={}),
        FakeResponse(status_code=200, text="<html>gcash</html>"),
    ]
    session.post.return_value = FakeResponse(
        status_code=400,
        payload={
            "detail": "Checkout currency is incompatible with your existing billing account."
        },
    )
    checkout = {
        "checkout_id": "oaics_probe",
        "cs_id": "oaics_probe",
        "processor_entity": "openai_llc",
        "raw_checkout": {},
    }
    with (
        patch.object(gcash_core, "opll_generate_ph_profile", return_value={"country": "PH"}),
        patch.object(gcash_core, "opll_create_checkout", return_value=dict(checkout)),
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_update_promotion",
            return_value={"checkout_id": "oaics_probe", "amount_total": 0},
        ),
        patch.object(
            gcash_core,
            "opll_chatgpt_checkout_sync_billing",
            side_effect=AssertionError("eligibility must not write billing after promotion"),
        ),
        patch.object(gcash_core, "opll_access_token_with_cookie", return_value="token"),
        patch.object(gcash_core, "opll_build_chatgpt_session", return_value=session),
        patch.object(gcash_core, "opll_build_stripe_session", return_value=MagicMock()),
        patch.object(
            gcash_core,
            "opll_stripe_init",
            return_value={"total_summary": {"due": 0}},
        ),
        patch.object(
            gcash_core,
            "opll_find_gcash_custom_payment_method_id",
            return_value="cpmt_gcash",
        ),
        patch.object(gcash_core, "opll_gcash_checkout_approval_headers", return_value={}),
    ):
        result = gcash_core.check_opll_ph_gcash_eligibility(
            "token",
            "http://ph.example:8080",
            "http://promo.example:8080",
        )

    assert result["eligible"] is True
    assert result["payment_method_available"] is True
    assert session.post.call_count == 0


def test_gcash_ineligible_result_requires_matching_second_confirmation():
    from workbenches import gcash_eligibility

    calls = []

    def fake_probe(*_args, excluded_route_keys=None, **_kwargs):
        calls.append(set(excluded_route_keys or set()))
        route = "route-one" if len(calls) == 1 else "route-two"
        return {
            "eligible": False,
            "reason": "gcash_zero_trial_unavailable",
            "message": "not zero-price",
            "_probe_route_key": route,
        }

    with patch.object(gcash_eligibility, "_run_local_probe", side_effect=fake_probe):
        result = gcash_eligibility.check_gcash_eligibility(
            "token",
            config={},
        )

    assert calls == [set(), {"route-one"}]
    assert result["status"] == "ineligible"
    assert result["confirmation_attempts"] == 2
    assert result["confirmation_distinct_route"] is True


def test_gcash_missing_payment_method_is_not_overridden_by_unused_confirmation():
    from workbenches import gcash_eligibility

    responses = iter(
        [
            {
                "eligible": False,
                "reason": "gcash_payment_method_unavailable",
                "_probe_route_key": "route-one",
            },
            {
                "eligible": True,
                "reason": "",
                "_probe_route_key": "route-two",
            },
        ]
    )
    with patch.object(
        gcash_eligibility,
        "_run_local_probe",
        side_effect=lambda *_args, **_kwargs: next(responses),
    ):
        result = gcash_eligibility.check_gcash_eligibility(
            "token",
            config={},
        )

    assert result["status"] == "ineligible"
    assert result["reason"] == "gcash_payment_method_unavailable"
    assert next(responses, None) is not None


def test_gcash_missing_payment_method_is_immediately_ineligible():
    from workbenches import gcash_eligibility

    with patch.object(
        gcash_eligibility,
        "_run_local_probe",
        return_value={
            "eligible": False,
            "reason": "gcash_payment_method_unavailable",
            "_probe_route_key": "same-route",
        },
    ):
        result = gcash_eligibility.check_gcash_eligibility(
            "token",
            config={},
        )

    assert result["status"] == "ineligible"
    assert result["reason"] == "gcash_payment_method_unavailable"


def test_gcash_missing_payment_method_does_not_run_second_probe():
    from workbenches import gcash_eligibility

    responses = iter(
        [
            {
                "eligible": False,
                "reason": "gcash_payment_method_unavailable",
                "_probe_route_key": "route-one",
            },
            TimeoutError("second probe timed out"),
        ]
    )

    def fake_probe(*_args, **_kwargs):
        value = next(responses)
        if isinstance(value, Exception):
            raise value
        return value

    with patch.object(gcash_eligibility, "_run_local_probe", side_effect=fake_probe):
        result = gcash_eligibility.check_gcash_eligibility(
            "token",
            config={},
        )

    assert result["status"] == "ineligible"
    assert result["reason"] == "gcash_payment_method_unavailable"
    assert next(responses, None) is not None


def test_gcash_ineligible_cache_only_reduces_gcash_free_inventory():
    from core.account_graph import patch_account_graph
    from core.db import AccountModel, engine
    from sqlmodel import Session
    from tests.test_workbenches_api import _save_chatgpt_account, _token
    from infrastructure.workbenches_repository import WorkbenchesRepository
    from workbenches.gcash_eligibility import persist_gcash_eligibility

    account = _save_chatgpt_account("gcash-only-ineligible@example.com")
    with Session(engine) as session:
        model = session.get(AccountModel, account["id"])
        patch_account_graph(
            session,
            model,
            summary_updates={"valid": True, "plan_state": "free", "plan_name": "Free"},
        )
        session.commit()
    persist_gcash_eligibility(
        account["id"],
        _token(account["email"]),
        {
            "status": "ineligible",
            "eligible": False,
            "reason": "gcash_payment_method_unavailable",
            "checked_at": "2099-01-01T00:00:00Z",
            "expires_at": 4102444800,
        },
    )

    repository = WorkbenchesRepository()
    assert repository.get_gcash_account_pool_state(account["id"])["reason"] == "gcash_ineligible"
    assert repository.get_kakao_account_pool_state(account["id"])["status"] == "available"
    assert repository.get_workbench_inventory_summary("gcash")["unused_free"] == 0
    assert repository.get_workbench_inventory_summary("kakao")["unused_free"] == 1
    assert repository.get_workbench_inventory_summary("gcash")["eligible_in_window"] == 0
    assert repository.get_workbench_inventory_summary("kakao")["eligible_in_window"] == 1
