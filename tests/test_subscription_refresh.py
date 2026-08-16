from __future__ import annotations

import threading
import time

import pytest
from sqlmodel import Session, select

from application.account_checks import AccountChecksService
from application.tasks import create_subscription_verify_task, execute_task
from application.workbench_pipeline import _verify_registered_account_subscription
from application.workbenches import (
    SubscriptionVerificationError,
    WorkbenchesService,
    _is_explicitly_deleted_account_error,
    _subscription_proxy_candidates,
)
from core import db as db_module
from core.db import AccountCredentialModel, AccountModel, AccountOverviewModel
from infrastructure.workbenches_repository import WorkbenchesRepository
from services.legacy_engine_bridge import LegacyBridgeError


def _create_account(
    email: str,
    *,
    plan: str = "free",
    validity: str = "valid",
    lifecycle: str = "registered",
    proxy_used: str = "",
) -> int:
    with Session(db_module.engine) as session:
        account = AccountModel(platform="chatgpt", email=email, password="password")
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id or 0)
        session.add(
            AccountCredentialModel(
                account_id=account_id,
                scope="platform",
                provider_name="chatgpt",
                credential_type="token",
                key="access_token",
                value=f"token-{account_id}",
                is_primary=True,
            )
        )
        overview = AccountOverviewModel(
            account_id=account_id,
            lifecycle_status=lifecycle,
            validity_status=validity,
            plan_state=plan,
            plan_name=plan.title(),
            display_status="registered",
        )
        overview.set_summary(
            {
                "lifecycle_status": lifecycle,
                "valid": validity == "valid",
                "plan_state": plan,
                "plan_name": plan.title(),
                "legacy_extra": {"proxy_used": proxy_used} if proxy_used else {},
            }
        )
        session.add(overview)
        session.commit()
        return account_id


def test_subscription_verification_falls_back_from_account_proxy(monkeypatch):
    stale_proxy = "http://stale.example:8080"
    pool_proxy = "http://pool.example:8080"
    normalized_stale_proxy = "socks5h://stale.example:8080"
    normalized_pool_proxy = "socks5h://pool.example:8080"
    WorkbenchesRepository().save_profile(
        "register",
        {
            "registration_proxy_pool": f"{pool_proxy}\nhttp://pool-two.example:8080",
            "subscription_proxy_attempts": 3,
        },
    )
    account_id = _create_account(
        "proxy-fallback@example.com",
        proxy_used=stale_proxy,
    )
    calls: list[dict] = []
    monkeypatch.setattr(
        "application.workbenches.random.sample",
        lambda values, count: list(values)[:count],
    )

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        calls.append(kwargs)
        proxy = kwargs["config"]["upi_inout_proxy_pool"]
        if proxy == normalized_stale_proxy:
            raise LegacyBridgeError("network_error: proxy connection failed")
        return {
            "ok": True,
            "subscription": {
                "status": "free",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
                "trial_eligible": True,
                "trial_state": "eligible",
                "trial_offers": ["plus-1-month-free"],
            },
        }

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    result = WorkbenchesService().verify_account_subscription(account_id)

    assert [call["config"]["upi_inout_proxy_pool"] for call in calls] == [
        normalized_stale_proxy,
        normalized_pool_proxy,
    ]
    assert all(call["config"]["local_proxy"] == "http://127.0.0.1:7890" for call in calls)
    assert result["plan"] == "free"
    assert result["attempt_count"] == 2
    assert result["proxy_source"] == "pool"
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.validity_status == "valid"
        assert overview.get_summary()["legacy_extra"]["proxy_used"] == stale_proxy
        assert overview.get_summary()["legacy_extra"]["trial_proxy_used"] == normalized_pool_proxy
        assert overview.get_summary()["subscription_check"]["status"] == "succeeded"
    listed = WorkbenchesService().list_accounts(platform="chatgpt", page=1, page_size=50)
    listed_item = next(item for item in listed["items"] if item["id"] == account_id)
    assert listed_item["subscription_check"]["ok"] is True
    assert listed_item["subscription_check"]["plan"] == "free"
    assert listed_item["subscription_check"]["trial_eligible"] is True
    assert listed_item["trial_eligibility"]["eligible"] is True
    assert listed_item["trial_eligibility"]["offers"] == ["plus-1-month-free"]


def test_subscription_verification_prefers_dedicated_trial_pool(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {
            "registration_proxy_pool": "http://register-us.example:8080",
            "trial_proxy_pool": "http://trial-jp.example:8080",
        },
    )
    account_id = _create_account(
        "dedicated-trial-proxy@example.com",
        proxy_used="http://account-us.example:8080",
    )
    calls: list[str] = []

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        calls.append(kwargs["config"]["upi_inout_proxy_pool"])
        return {
            "ok": True,
            "subscription": {
                "status": "free",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
                "trial_eligible": True,
                "trial_state": "eligible",
                "trial_offers": ["plus-1-month-free"],
            },
        }

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    result = WorkbenchesService().verify_account_subscription(account_id)

    assert calls == ["socks5h://trial-jp.example:8080"]
    assert result["proxy_source"] == "trial_pool"


def test_post_registration_trial_check_rotates_dedicated_pool(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        "application.workbench_pipeline.random.shuffle",
        lambda values: values.reverse(),
    )
    monkeypatch.setattr("application.workbench_pipeline.time.sleep", lambda _seconds: None)

    def fake_verify(**kwargs):
        proxy = kwargs["config"].get("upi_inout_proxy_pool")
        calls.append(proxy)
        if len(calls) < 3:
            raise LegacyBridgeError("http_403: rejected")
        return {
            "plan": "free",
            "source": "chatgpt_accounts_check",
            "route": "channel_via_local",
            "trial_eligible": True,
            "trial_state": "eligible",
            "trial_offers": ["plus-1-month-free"],
        }

    monkeypatch.setattr("application.workbench_pipeline._verify_upi_subscription", fake_verify)
    monkeypatch.setattr("application.workbench_pipeline._mark_account_subscription", lambda *_a: None)
    monkeypatch.setattr("application.workbench_pipeline._resolve_local_proxy", lambda _config: "")
    monkeypatch.setattr("application.workbench_pipeline._handle_bridge_event", lambda *_a: None)

    class Logger:
        @staticmethod
        def is_cancel_requested():
            return False

    checked = _verify_registered_account_subscription(
        account_id=1,
        token="token",
        config={
            "trial_proxy_pool": "\n".join(
                f"http://trial-jp-{index}.example:8080" for index in range(6)
            ),
            "subscription_proxy_attempts": 5,
        },
        run_item_id=6,
        logger=Logger(),
        registration={"proxy_used": "http://register-us.example:8080"},
    )

    assert calls == [
        "socks5h://trial-jp-5.example:8080",
        "socks5h://trial-jp-4.example:8080",
        "socks5h://trial-jp-3.example:8080",
    ]
    assert checked["attempt_count"] == 3
    assert checked["proxy_source"] == "trial_pool"
    assert checked["trial_eligible"] is True


def test_post_registration_check_reuses_session_and_marks_no_trial(monkeypatch):
    calls: list[dict] = []

    def fake_verify(**kwargs):
        calls.append(kwargs)
        return {
            "plan": "free",
            "source": "chatgpt_accounts_check",
            "route": "channel_via_local",
            "trial_eligible": False,
            "trial_state": "ineligible",
            "trial_offers": [],
        }

    marked: list[dict] = []
    monkeypatch.setattr("application.workbench_pipeline._verify_upi_subscription", fake_verify)
    monkeypatch.setattr("application.workbench_pipeline._mark_account_subscription", lambda _id, checked: marked.append(checked))
    monkeypatch.setattr("application.workbench_pipeline._resolve_local_proxy", lambda _config: "")
    monkeypatch.setattr("application.workbench_pipeline._handle_bridge_event", lambda *_a: None)

    class Logger:
        @staticmethod
        def is_cancel_requested():
            return False

    checked = _verify_registered_account_subscription(
        account_id=1,
        token="token",
        config={"trial_proxy_pool": "http://trial.example:8080"},
        run_item_id=1,
        logger=Logger(),
        registration={
            "session_token": "same-session",
            "cookies": "oai-did=device; cf_clearance=clearance",
        },
    )

    assert calls[0]["session_token"] == "same-session"
    assert calls[0]["cookies"] == "oai-did=device; cf_clearance=clearance"
    assert checked["trial_eligible"] is False
    assert checked["trial_state"] == "ineligible"
    assert marked[0]["trial_eligible"] is False


def test_subscription_verification_keeps_plan_when_trial_probe_is_unavailable(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )
    account_id = _create_account("trial-probe-unavailable@example.com")

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        lambda *_args, **_kwargs: {
            "ok": True,
            "subscription": {
                "status": "free",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
                "trial_eligible": None,
                "trial_state": "",
                "trial_offers": [],
            },
        },
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    result = WorkbenchesService().verify_account_subscription(account_id)

    assert result["plan"] == "free"
    assert result["trial_eligible"] is None
    listed = WorkbenchesService().list_accounts(platform="chatgpt", page=1, page_size=50)
    item = next(row for row in listed["items"] if row["id"] == account_id)
    assert item["trial_eligibility"]["status"] == "unknown"


def test_account_list_filters_by_subscription_verification_state():
    verified_id = _create_account("verified-subscription@example.com")
    failed_id = _create_account("failed-subscription@example.com")
    unverified_id = _create_account("unverified-subscription@example.com")
    with Session(db_module.engine) as session:
        for account_id, check in (
            (verified_id, {"status": "succeeded", "ok": True}),
            (failed_id, {"status": "failed", "ok": False}),
        ):
            overview = session.get(AccountOverviewModel, account_id)
            assert overview is not None
            summary = overview.get_summary()
            summary["subscription_check"] = check
            overview.set_summary(summary)
            session.add(overview)
        session.commit()

    service = WorkbenchesService()
    succeeded = service.list_accounts(
        platform="chatgpt", subscription_status="succeeded", page=1, page_size=50
    )
    failed = service.list_accounts(
        platform="chatgpt", subscription_status="failed", page=1, page_size=50
    )
    unverified = service.list_accounts(
        platform="chatgpt", subscription_status="unverified", page=1, page_size=50
    )

    assert [item["id"] for item in succeeded["items"]] == [verified_id]
    assert [item["id"] for item in failed["items"]] == [failed_id]
    assert [item["id"] for item in unverified["items"]] == [unverified_id]
    assert succeeded["total"] == 1
    assert failed["total"] == 1
    assert unverified["total"] == 1


def test_account_list_filters_free_accounts_by_real_trial_qualification():
    eligible_id = _create_account("free-trial-eligible@example.com")
    ineligible_id = _create_account("free-trial-ineligible@example.com")
    unverified_id = _create_account("free-trial-unverified@example.com")
    pending_id = _create_account("free-trial-review-pending@example.com")
    with Session(db_module.engine) as session:
        for account_id, status, eligible in (
            (eligible_id, "eligible", True),
            (ineligible_id, "ineligible", False),
            (pending_id, "review_pending", None),
        ):
            overview = session.get(AccountOverviewModel, account_id)
            assert overview is not None
            summary = overview.get_summary()
            summary["trial_eligibility"] = {
                "status": status,
                "eligible": eligible,
            }
            overview.set_summary(summary)
            session.add(overview)
        session.commit()

    service = WorkbenchesService()
    eligible = service.list_accounts(
        platform="chatgpt", plan="free:eligible", page=1, page_size=50
    )
    ineligible = service.list_accounts(
        platform="chatgpt", plan="free:ineligible", page=1, page_size=50
    )
    unverified = service.list_accounts(
        platform="chatgpt", plan="free:unknown", page=1, page_size=50
    )
    pending = service.list_accounts(
        platform="chatgpt",
        plan="free:review_pending",
        page=1,
        page_size=50,
        include_filter_options=True,
    )

    assert [item["id"] for item in eligible["items"]] == [eligible_id]
    assert [item["id"] for item in ineligible["items"]] == [ineligible_id]
    assert [item["id"] for item in unverified["items"]] == [unverified_id]
    assert [item["id"] for item in pending["items"]] == [pending_id]
    plan_options = {
        item["value"]: item["count"]
        for item in pending["filter_options"]["plan"]
    }
    assert plan_options == {
        "free:eligible": 1,
        "free:ineligible": 1,
        "free:unknown": 1,
        "free:review_pending": 1,
    }
    assert eligible["summary"]["free_trial"] == 1
    assert ineligible["summary"]["free_no_trial"] == 1
    assert unverified["summary"]["free_unverified"] == 1

    legacy_alias = service.list_accounts(
        platform="chatgpt", plan="free_trial", page=1, page_size=50
    )
    assert [item["id"] for item in legacy_alias["items"]] == [eligible_id]


def test_account_filter_options_include_future_status_values():
    account_id = _create_account(
        "future-filter-status@example.com",
        validity="quarantined",
    )
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        overview.codex_status = "awaiting_review"
        summary = overview.get_summary()
        summary["subscription_check"] = {
            "status": "rate_limited",
            "ok": False,
        }
        overview.set_summary(summary)
        session.add(overview)
        session.commit()

    service = WorkbenchesService()
    listed = service.list_accounts(
        platform="chatgpt",
        page=1,
        page_size=50,
        include_filter_options=True,
    )
    options = listed["filter_options"]

    assert {item["value"] for item in options["validity_status"]} == {
        "quarantined"
    }
    assert {item["value"] for item in options["subscription_status"]} == {
        "rate_limited"
    }
    assert {item["value"] for item in options["codex_status"]} == {
        "awaiting_review"
    }

    for filter_name, value in (
        ("validity_status", "quarantined"),
        ("subscription_status", "rate_limited"),
        ("codex_status", "awaiting_review"),
    ):
        result = service.list_accounts(
            platform="chatgpt",
            page=1,
            page_size=50,
            **{filter_name: value},
        )
        assert [item["id"] for item in result["items"]] == [account_id]

    unverified = service.list_accounts(
        platform="chatgpt",
        subscription_status="unverified",
        page=1,
        page_size=50,
    )
    assert unverified["items"] == []


def test_subscription_401_fails_without_refreshing_session(monkeypatch):
    account_id = _create_account("expired-token@example.com")
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )
    bridge_calls: list[str] = []
    refresh_calls: list[dict] = []

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        bridge_calls.append(str(kwargs["input_data"]["access_token"]))
        if len(bridge_calls) == 1:
            raise LegacyBridgeError("账号 Access Token 已失效")
        return {
            "ok": True,
            "subscription": {
                "status": "free",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
            },
        }

    def fake_refresh(**kwargs):
        refresh_calls.append(kwargs)
        return {
            "access_token": "refreshed-token",
            "driver": "headless_low_traffic",
            "refreshed_at": "2026-08-08T00:00:00Z",
        }

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        fake_refresh,
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    with pytest.raises(SubscriptionVerificationError) as caught:
        WorkbenchesService().verify_account_subscription(account_id)

    assert caught.value.error_code == "unauthorized"
    assert bridge_calls == [f"token-{account_id}"]
    assert refresh_calls == []


def test_explicitly_deactivated_subscription_check_deletes_account(monkeypatch):
    account_id = _create_account("deactivated@example.com")
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            LegacyBridgeError(
                "HTTP 403: You do not have an account because it has been deleted or deactivated."
            )
        ),
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    with pytest.raises(SubscriptionVerificationError) as caught:
        WorkbenchesService().verify_account_subscription(account_id)

    assert caught.value.error_code == "account_deleted"
    with Session(db_module.engine) as session:
        assert session.get(AccountModel, account_id) is None
        assert session.get(AccountOverviewModel, account_id) is None


def test_generic_otp_403_is_not_classified_as_deleted_account():
    assert not _is_explicitly_deleted_account_error(
        "Email OTP validation failed: HTTP 403: temporary verification failure"
    )


def test_free_subscription_refresh_recovers_invalid_lifecycle(monkeypatch):
    account_id = _create_account(
        "invalid-free@example.com",
        plan="free",
        validity="invalid",
        lifecycle="invalid",
    )

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        return {
            "ok": True,
            "subscription": {
                "status": "free",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
            },
        }

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )

    result = WorkbenchesService().verify_account_subscription(account_id)

    assert result["plan"] == "free"
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.validity_status == "valid"
        assert overview.lifecycle_status == "registered"
        assert overview.plan_state == "free"
        assert overview.display_status == "registered"


def test_plus_subscription_refresh_recovers_invalid_lifecycle(monkeypatch):
    account_id = _create_account(
        "invalid-plus@example.com",
        plan="free",
        validity="invalid",
        lifecycle="invalid",
    )

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        return {
            "ok": True,
            "subscription": {
                "status": "plus",
                "source": "chatgpt_accounts_check",
                "route": "channel_via_local",
            },
        }

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )

    result = WorkbenchesService().verify_account_subscription(account_id)

    assert result["plan"] == "plus"
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.validity_status == "valid"
        assert overview.lifecycle_status == "subscribed"
        assert overview.plan_state == "subscribed"
        assert overview.display_status == "subscribed"


def test_subscription_proxy_fallbacks_are_sampled_from_pool(monkeypatch):
    sampled: dict[str, object] = {}

    def fake_sample(values, count):
        sampled["values"] = list(values)
        sampled["count"] = count
        return list(values)[-count:]

    monkeypatch.setattr("application.workbenches.random.sample", fake_sample)
    result = _subscription_proxy_candidates(
        "http://account.example:8080",
        "\n".join(f"http://pool-{index}.example:8080" for index in range(6)),
        max_attempts=3,
    )

    assert result == [
        "socks5h://account.example:8080",
        "socks5h://pool-4.example:8080",
        "socks5h://pool-5.example:8080",
    ]
    assert sampled["count"] == 2
    assert sampled["values"] == [
        "socks5h://pool-0.example:8080",
        "socks5h://pool-1.example:8080",
        "socks5h://pool-2.example:8080",
        "socks5h://pool-3.example:8080",
        "socks5h://pool-4.example:8080",
        "socks5h://pool-5.example:8080",
    ]


def test_subscription_proxy_candidates_normalize_four_part_provider_exports(monkeypatch):
    monkeypatch.setattr(
        "application.workbenches.random.sample",
        lambda values, count: list(values)[:count],
    )

    result = _subscription_proxy_candidates(
        "",
        "user-one:secret-one:proxy.example:10000\n"
        "user-two:secret-two:proxy.example:10001",
        max_attempts=5,
    )

    assert result == [
        "socks5h://user-one:secret-one@proxy.example:10000",
        "socks5h://user-two:secret-two@proxy.example:10001",
    ]


def test_subscription_verification_defaults_to_five_proxy_attempts(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {
            "registration_proxy_pool": "\n".join(
                f"user-{index}:secret:proxy.example:{10000 + index}"
                for index in range(10)
            ),
        },
    )
    account_id = _create_account("five-proxy-attempts@example.com")
    calls: list[str] = []

    def fake_bridge(operation, **kwargs):
        assert operation == "upi.subscription"
        calls.append(kwargs["config"]["upi_inout_proxy_pool"])
        raise LegacyBridgeError("network_error: proxy connection failed")

    monkeypatch.setattr("application.workbenches.legacy_engine_bridge.run", fake_bridge)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "http://127.0.0.1:7890",
    )

    with pytest.raises(SubscriptionVerificationError) as caught:
        WorkbenchesService().verify_account_subscription(account_id)

    assert caught.value.attempts == 5
    assert len(calls) == 5
    assert all(proxy.startswith("socks5h://") for proxy in calls)


def test_subscription_route_failures_preserve_last_known_state(monkeypatch):
    WorkbenchesRepository().save_profile(
        "register",
        {"registration_proxy_pool": "http://pool.example:8080"},
    )
    account_id = _create_account("preserve@example.com", plan="plus", validity="valid")

    monkeypatch.setattr(
        "application.workbenches.legacy_engine_bridge.run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            LegacyBridgeError("network_error: proxy connection failed")
        ),
    )

    with pytest.raises(SubscriptionVerificationError) as caught:
        WorkbenchesService().verify_account_subscription(account_id)

    assert caught.value.error_code == "proxy_unavailable"
    with Session(db_module.engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.plan_state == "subscribed"
        assert overview.plan_name == "Plus"
        assert overview.validity_status == "valid"
        summary = overview.get_summary()
        assert overview.checked_at is not None
        assert summary["subscription_check"]["status"] == "failed"
        assert summary["subscription_check"]["error_code"] == "proxy_unavailable"
        assert summary["subscription_check"]["checked_at"]
        assert not summary.get("account_banned")
        assert not summary.get("link_workbench_retry_blocked")
        assert summary.get("ban_status_code") != 401


def test_subscription_candidate_selection_respects_limit_and_exclusions():
    eligible_ids = [
        _create_account(f"candidate-{index}@example.com") for index in range(6)
    ]
    _create_account("candidate-plus@example.com", plan="plus")
    _create_account("candidate-invalid@example.com", validity="invalid")
    no_token_id = _create_account("candidate-no-token@example.com")
    with Session(db_module.engine) as session:
        credential = session.exec(
            select(AccountCredentialModel).where(
                AccountCredentialModel.account_id == no_token_id
            )
        ).one()
        session.delete(credential)
        session.commit()

    selected = AccountChecksService.select_subscription_candidate_ids(
        "chatgpt",
        limit=3,
    )

    assert selected == list(reversed(eligible_ids[-3:]))


def test_bulk_subscription_refresh_caps_concurrency_at_ten(monkeypatch):
    account_ids = [_create_account(f"bulk-{index}@example.com") for index in range(25)]
    guard = threading.Lock()
    active = 0
    max_active = 0

    def fake_verify(_service, account_id):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with guard:
            active -= 1
        return {
            "ok": True,
            "account_id": account_id,
            "email": f"bulk-{account_id}@example.com",
            "plan": "free",
            "checked_at": "2026-07-29T00:00:00Z",
            "source": "chatgpt_accounts_check",
            "route": "channel_via_local",
            "attempt_count": 1,
            "proxy_source": "pool",
        }

    monkeypatch.setattr(WorkbenchesService, "verify_account_subscription", fake_verify)

    result = AccountChecksService().refresh_plan_sync(
        "chatgpt",
        account_ids=account_ids,
        max_workers=100,
    )

    assert result["total"] == 25
    assert result["success"] == 25
    assert result["failed"] == 0
    assert result["max_workers"] == 10
    assert max_active == 10


def test_import_subscription_verification_task_runs_with_ten_workers(monkeypatch):
    captured: dict[str, object] = {}

    def fake_events(_service, platform, *, account_ids, max_workers):
        captured.update(
            platform=platform,
            account_ids=list(account_ids),
            max_workers=max_workers,
        )
        yield {"type": "started", "total": len(account_ids), "max_workers": max_workers}
        for completed, account_id in enumerate(account_ids, start=1):
            yield {
                "type": "progress",
                "completed": completed,
                "total": len(account_ids),
                "item": {"ok": True, "account_id": account_id, "plan": "free"},
            }
        yield {
            "type": "completed",
            "result": {
                "total": len(account_ids),
                "success": len(account_ids),
                "failed": 0,
                "plans": {"free": len(account_ids), "plus": 0, "team": 0},
            },
        }

    monkeypatch.setattr(AccountChecksService, "refresh_plan_events", fake_events)
    account_ids = list(range(1, 13))
    task = create_subscription_verify_task(account_ids, concurrency=99)

    execute_task(task["task_id"])

    assert captured == {
        "platform": "chatgpt",
        "account_ids": account_ids,
        "max_workers": 10,
    }
    with Session(db_module.engine) as session:
        stored = session.get(db_module.TaskModel, task["task_id"])
        assert stored is not None
        assert stored.status == "succeeded"
        assert stored.progress_current == len(account_ids)
        assert stored.success_count == len(account_ids)
        assert stored.get_result()["data"]["success"] == len(account_ids)
        assert [item["account_id"] for item in stored.get_result()["data"]["items"]] == account_ids
        assert stored.get_result()["current_email"] == ""
        assert stored.get_result()["current_emails"] == []


def test_bulk_subscription_refresh_streams_cumulative_progress(monkeypatch):
    account_ids = [_create_account(f"progress-{index}@example.com") for index in range(3)]

    def fake_verify(_service, account_id):
        if account_id == account_ids[1]:
            raise SubscriptionVerificationError(
                "temporary network failure",
                error_code="proxy_unavailable",
                attempts=2,
            )
        return {
            "account_id": account_id,
            "email": f"progress-{account_id}@example.com",
            "plan": "free",
            "checked_at": "2026-07-29T00:00:00Z",
            "attempt_count": 1,
        }

    monkeypatch.setattr(WorkbenchesService, "verify_account_subscription", fake_verify)

    events = list(
        AccountChecksService().refresh_plan_events(
            "chatgpt",
            account_ids=account_ids,
            max_workers=2,
        )
    )

    assert events[0] == {"type": "started", "total": 3, "max_workers": 2}
    progress = [event for event in events if event["type"] == "progress"]
    assert [event["completed"] for event in progress] == [1, 2, 3]
    assert progress[-1]["success"] == 2
    assert progress[-1]["failed"] == 1
    assert progress[-1]["plans"] == {"free": 2, "plus": 0, "team": 0}
    assert all(
        event["item"]["validity_status"] == "valid"
        and event["item"]["plan_state"] == "free"
        for event in progress
    )
    assert events[-1]["type"] == "completed"
    assert events[-1]["result"]["success"] == 2
    assert events[-1]["result"]["failed"] == 1


def test_streaming_refresh_with_empty_selection_does_not_refresh_all(monkeypatch):
    _create_account("not-selected@example.com")
    verify_calls = []
    monkeypatch.setattr(
        WorkbenchesService,
        "verify_account_subscription",
        lambda _service, account_id: verify_calls.append(account_id),
    )

    events = list(AccountChecksService().refresh_plan_events("chatgpt", account_ids=[]))

    assert verify_calls == []
    assert events[0]["total"] == 0
    assert events[-1]["result"]["total"] == 0


def test_subscription_candidate_stream_forwards_requested_limit(client, monkeypatch):
    captured: dict[str, object] = {}

    def fake_events(platform, *, account_ids, candidate_limit):
        captured.update(
            platform=platform,
            account_ids=account_ids,
            candidate_limit=candidate_limit,
        )
        yield {"type": "started", "total": 0, "max_workers": 1}
        yield {
            "type": "completed",
            "result": AccountChecksService._empty_refresh_result(),
        }

    monkeypatch.setattr(
        "api.account_checks.service.refresh_plan_events",
        fake_events,
    )

    response = client.post(
        "/api/accounts/refresh-plan/stream?platform=chatgpt",
        json={"candidates_only": True, "limit": 73},
    )

    assert response.status_code == 200
    assert captured == {
        "platform": "chatgpt",
        "account_ids": None,
        "candidate_limit": 73,
    }


def test_subscription_refresh_task_endpoint_queues_persistent_task(client, monkeypatch):
    captured: dict[str, object] = {}

    def fake_create(ids, *, concurrency):
        captured.update(ids=list(ids), concurrency=concurrency)
        return {"task_id": "task_subscription_background", "status": "pending"}

    monkeypatch.setattr("api.account_checks.create_subscription_verify_task", fake_create)
    monkeypatch.setattr("api.account_checks.task_runtime.wake_up", lambda: None)

    response = client.post(
        "/api/accounts/refresh-plan/task?platform=chatgpt",
        json={"ids": [8, 8, 9]},
    )

    assert response.status_code == 202
    assert response.json()["task_id"] == "task_subscription_background"
    assert captured == {"ids": [8, 9], "concurrency": 10}


def test_bulk_unauthorized_is_the_only_failure_that_invalidates(monkeypatch):
    account_id = _create_account("unauthorized@example.com")

    def fake_verify(_service, _account_id):
        raise SubscriptionVerificationError(
            "Access Token unauthorized",
            error_code="unauthorized",
            attempts=1,
        )

    monkeypatch.setattr(WorkbenchesService, "verify_account_subscription", fake_verify)

    result = AccountChecksService().refresh_plan_sync(
        "chatgpt",
        account_ids=[account_id],
    )

    assert result["success"] == 0
    assert result["failed"] == 1
    assert result["unauthorized"] == 1
    with Session(db_module.engine) as session:
        overview = session.exec(
            select(AccountOverviewModel).where(AccountOverviewModel.account_id == account_id)
        ).one()
        assert overview.validity_status == "invalid"
        assert overview.lifecycle_status == "invalid"
        assert overview.plan_state == "free"
        summary = overview.get_summary()
        assert summary["account_banned"] is True
        assert summary["ban_status_code"] == 401
        assert summary["link_workbench_retry_blocked"] is True
        assert summary["link_workbench_block_code"] == "account_banned_401"
        assert summary["subscription_check"]["error_code"] == "unauthorized"

    repository = WorkbenchesRepository()
    for module_key in ("upi", "kakao", "gcash"):
        candidate_ids = {
            int(item["id"])
            for item in repository.list_never_run_workbench_accounts(
                module_key,
                scan_limit=100,
                limit=100,
            )
        }
        assert account_id not in candidate_ids
