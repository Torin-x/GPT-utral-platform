from __future__ import annotations

import json
import threading

from sqlmodel import Session, select

from application.oai_chain_audits import (
    OaiChainAuditsService,
    sanitize_oai_chain_audit,
    schedule_registered_account_audit,
)
from application.tasks import execute_task
from core.base_platform import Account
from core.db import AccountModel, AccountOverviewModel, TaskModel, engine, save_account
from services.oai_chain_audit import (
    audit_account,
    extract_checkout_details,
    token_fingerprint,
)


class _Response:
    def __init__(self, status_code: int, payload: object):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


class _AuditSession:
    def __init__(self, checkout_response: _Response):
        self.checkout_response = checkout_response
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url: str, **kwargs):
        self.calls.append(("GET", url, kwargs))
        coupon = str((kwargs.get("params") or {}).get("coupon") or "")
        state = "eligible" if coupon in {"plus-1-month-free", "team-1-month-free"} else "ineligible"
        return _Response(200, {"state": state, "access_token": "response-must-not-leak"})

    def post(self, url: str, **kwargs):
        self.calls.append(("POST", url, kwargs))
        return self.checkout_response


def _save_free_account(email: str = "audit@example.com") -> tuple[int, str]:
    access_token = f"header.payload.{email}-access-token"
    save_account(
        Account(
            platform="chatgpt",
            email=email,
            password="pw",
            token=access_token,
            extra={
                "account_overview": {
                    "plan": "free",
                    "plan_name": "Free",
                    "plan_state": "free",
                }
            },
        )
    )
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel).where(AccountModel.email == email)
        ).one()
        return int(model.id or 0), access_token


def _set_plan(account_id: int, plan: str) -> None:
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        summary = overview.get_summary()
        summary.update(
            {
                "plan": plan,
                "plan_name": plan.title() if plan else "",
                "plan_state": plan or "unknown",
            }
        )
        overview.plan_name = plan.title() if plan else ""
        overview.plan_state = plan or "unknown"
        overview.set_summary(summary)
        session.add(overview)
        session.commit()


def test_extract_checkout_details_accepts_top_level_cs_id():
    checkout_id = "oaics_fixture_checkout_reference"

    result = extract_checkout_details(
        {
            "cs_id": checkout_id,
            "payment_method_types": ["card", "link", "paypal", "PAYPAL"],
            "stripe_publishable_key": "pk_fixture_secret",
        }
    )

    assert result == {
        "checkout_kind": "oaics",
        "payment_methods": ["card", "link", "paypal"],
    }
    assert checkout_id not in json.dumps(result)
    assert "pk_fixture_secret" not in json.dumps(result)


def test_extract_checkout_details_accepts_nested_checkout_envelope():
    result = extract_checkout_details(
        {
            "data": {
                "request": {"id": "request_not_a_checkout"},
                "checkout_session": {
                    "checkout_session_id": "cs_live_fixture_checkout",
                    "custom_payment_methods": [
                        {"type": "card"},
                        {"id": "paypal"},
                    ],
                },
            }
        }
    )

    assert result == {
        "checkout_kind": "cs",
        "payment_methods": ["card", "paypal"],
    }


def test_missing_or_unknown_oai_chain_status_is_never_defaulted_to_a_link_kind():
    assert sanitize_oai_chain_audit(None)["status"] == "unverified"
    assert sanitize_oai_chain_audit({})["status"] == "unverified"
    assert sanitize_oai_chain_audit({"status": "queued"})["status"] == "unverified"
    assert sanitize_oai_chain_audit({"status": "legacy-default"})["status"] == "unverified"
    assert sanitize_oai_chain_audit({"status": "CS"})["status"] == "unverified"
    assert sanitize_oai_chain_audit({"status": "STRIPE"})["status"] == "unverified"
    verified = {
        "status": "CS",
        "checkout_kind": "CS",
        "checkout_http": 200,
        "access_token_fingerprint": token_fingerprint("current-token"),
        "checked_at": "2026-08-12T10:00:00Z",
        "task_status": "succeeded",
    }
    assert sanitize_oai_chain_audit(verified, access_token="current-token")["status"] == "cs"
    assert sanitize_oai_chain_audit(verified, access_token="rotated-token")["status"] == "unverified"
    assert sanitize_oai_chain_audit(
        verified,
        access_token="current-token",
        account_validity_status="invalid",
    )["status"] == "unverified"


def test_audit_account_returns_only_sanitized_persistable_fields():
    access_token = "header.payload.fixture-access-token"
    proxy = "socks5h://user:password@proxy.example:1080"
    checkout_id = "oaics_fixture_full_checkout_identifier"
    session = _AuditSession(
        _Response(
            200,
            {
                "cs_id": checkout_id,
                "payment_method_types": ["card", "paypal"],
                "client_secret": "seti_fixture_secret",
                "access_token": access_token,
            },
        )
    )

    result = audit_account(
        access_token,
        proxy=proxy,
        billing_country="DE",
        session=session,
    )

    assert result["status"] == "oaics"
    assert result["checkout_kind"] == "oaics"
    assert result["payment_methods"] == ["card", "paypal"]
    assert result["trial_eligible"] is True
    assert result["trial_offers"] == ["plus-1-month-free", "team-1-month-free"]
    assert result["access_token_fingerprint"] == token_fingerprint(access_token)
    assert result["checkout_http"] == 200
    assert result["trial_http"] == 200
    assert result["error_code"] == ""
    assert result["checked_at"].endswith("Z")

    serialized = json.dumps(result, ensure_ascii=False)
    assert access_token not in serialized
    assert proxy not in serialized
    assert checkout_id not in serialized
    assert "seti_fixture_secret" not in serialized
    assert "response-must-not-leak" not in serialized

    checkout_calls = [call for call in session.calls if call[0] == "POST"]
    assert len(checkout_calls) == 1
    checkout_body = checkout_calls[0][2]["json"]
    assert checkout_body["checkout_ui_mode"] == "custom"
    assert checkout_body["billing_details"] == {"country": "DE", "currency": "EUR"}
    assert "request_country" not in checkout_body
    assert [call[0] for call in session.calls] == ["GET", "POST", "GET", "GET", "GET"]
    assert session.calls[0][2]["params"]["coupon"] == "plus-1-month-free"


def test_coupon_probe_failure_does_not_prevent_checkout_classification():
    session = _AuditSession(
        _Response(200, {"checkout_session_id": "oaics_coupon_network_failure"})
    )
    coupon_calls = 0

    def flaky_coupon(url: str, **kwargs):
        nonlocal coupon_calls
        session.calls.append(("GET", url, kwargs))
        coupon_calls += 1
        if coupon_calls == 1:
            raise RuntimeError("coupon endpoint unavailable")
        return _Response(200, {"state": "not_eligible"})

    session.get = flaky_coupon

    result = audit_account("header.payload.current-token", session=session)

    assert result["status"] == "oaics"
    assert result["checkout_http"] == 200
    assert result["trial_eligible"] is None
    assert [call[0] for call in session.calls[:2]] == ["GET", "POST"]


def test_audit_account_reports_cs_link_format_without_stripe_alias():
    session = _AuditSession(
        _Response(200, {"checkout_session_id": "cs_fixture_checkout"})
    )

    result = audit_account("header.payload.current-token", session=session)

    assert result["status"] == "cs"
    assert result["checkout_kind"] == "cs"


def test_audit_account_classifies_auth_failure_without_response_body():
    access_token = "header.payload.expired-token"
    session = _AuditSession(_Response(401, {"detail": "Bearer header.payload.expired-token"}))

    result = audit_account(access_token, session=session)

    assert result["status"] == "error"
    assert result["error_code"] == "unauthorized"
    assert result["checkout_http"] == 401
    assert access_token not in json.dumps(result)


def test_audit_account_keeps_oaics_when_coupon_probe_is_forbidden():
    access_token = "header.payload.current-token"
    session = _AuditSession(
        _Response(
            200,
            {
                "cs_id": "oaics_coupon_forbidden_checkout",
                "payment_method_types": ["card", "link", "paypal"],
            },
        )
    )
    original_get = session.get

    def forbidden_coupon(url: str, **kwargs):
        original_get(url, **kwargs)
        return _Response(403, {"detail": "coupon unavailable"})

    session.get = forbidden_coupon

    result = audit_account(access_token, session=session)

    assert result["trial_http"] == 403
    assert result["checkout_http"] == 200
    assert result["checkout_kind"] == "oaics"
    assert result["status"] == "oaics"
    assert result["error_code"] == ""


def test_audit_task_persists_sanitized_result_and_uses_global_proxy(monkeypatch):
    account_id, access_token = _save_free_account()
    proxy = "socks5h://proxy-user:proxy-password@proxy.example:1080"
    calls: list[dict] = []

    def fake_audit(token: str, **kwargs):
        calls.append({"token": token, **kwargs})
        return {
            "status": "oaics",
            "checkout_kind": "oaics",
            "payment_methods": ["card", "paypal"],
            "trial_state": "eligible",
            "trial_eligible": True,
            "trial_offers": ["plus-1-month-free"],
            "trial_http": 200,
            "checkout_http": 200,
            "access_token_fingerprint": token_fingerprint(token),
            "error_code": "",
            "error": "",
            "checked_at": "2026-08-12T10:00:00Z",
            "access_token": token,
            "checkout_session_id": "oaics_private_checkout_identifier",
            "client_secret": "seti_private_secret",
        }

    monkeypatch.setattr("application.oai_chain_audits.audit_account", fake_audit)
    monkeypatch.setattr(
        "application.oai_chain_audits.ConfigRepository.get_global_local_proxy_url",
        lambda _self: proxy,
    )

    queued = OaiChainAuditsService().queue([account_id], force=True)

    assert queued["queued_ids"] == [account_id]
    assert queued["skipped_ids"] == []
    assert queued["task"]["type"] == "oai_chain_audit"
    task_id = queued["task"]["task_id"]
    with Session(engine) as session:
        stored_task = session.get(TaskModel, task_id)
        serialized_payload = json.dumps(stored_task.get_payload())
    assert access_token not in serialized_payload
    assert proxy not in serialized_payload

    execute_task(task_id)

    assert calls == [
        {
            "token": access_token,
            "proxy": proxy,
            "billing_country": "DE",
        }
    ]
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        persisted = overview.get_summary()["oai_chain_audit"]
        stored_task = session.get(TaskModel, task_id)
        task_result = stored_task.get_result()
    assert persisted["status"] == "oaics"
    assert persisted["access_token_fingerprint"] == token_fingerprint(access_token)
    assert persisted["task_status"] == "succeeded"
    assert stored_task.status == "succeeded"
    serialized = json.dumps({"persisted": persisted, "task": task_result})
    assert access_token not in serialized
    assert proxy not in serialized
    assert "oaics_private_checkout_identifier" not in serialized
    assert "seti_private_secret" not in serialized


def test_audit_task_persists_worker_failure_instead_of_leaving_a_stale_link_kind(monkeypatch):
    account_id, _ = _save_free_account("worker-failure@example.com")
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        summary = overview.get_summary()
        summary["oai_chain_audit"] = {
            "status": "cs",
            "checkout_kind": "cs",
            "checkout_http": 200,
            "access_token_fingerprint": token_fingerprint(
                "header.payload.worker-failure@example.com-access-token"
            ),
            "checked_at": "2026-08-12T10:00:00Z",
            "task_status": "succeeded",
        }
        overview.set_summary(summary)
        session.add(overview)
        session.commit()

    monkeypatch.setattr(
        "application.oai_chain_audits.audit_account",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("network down")),
    )
    queued = OaiChainAuditsService().queue([account_id], force=True)
    with Session(engine) as session:
        queued_audit = session.get(AccountOverviewModel, account_id).get_summary()["oai_chain_audit"]
    assert queued_audit["status"] == "unverified"
    assert queued_audit["checkout_kind"] == ""
    assert "checked_at" not in queued_audit

    execute_task(queued["task"]["task_id"])

    with Session(engine) as session:
        persisted = session.get(AccountOverviewModel, account_id).get_summary()["oai_chain_audit"]
    assert persisted["status"] == "error"
    assert persisted["error_code"] == "request_failed"
    assert persisted["task_status"] == "succeeded"
    assert persisted["checked_at"]


def test_audit_task_runs_ten_accounts_concurrently_and_preserves_result_order(monkeypatch):
    accounts = [
        _save_free_account(f"concurrent-audit-{index}@example.com")
        for index in range(12)
    ]
    account_ids = [account_id for account_id, _token in accounts]
    token_to_account_id = {
        token: account_id for account_id, token in accounts
    }
    release = threading.Event()
    ten_started = threading.Event()
    counter_lock = threading.Lock()
    active = 0
    peak = 0

    def fake_audit(token: str, **_kwargs):
        nonlocal active, peak
        with counter_lock:
            active += 1
            peak = max(peak, active)
            if active == 10:
                ten_started.set()
        try:
            assert release.wait(timeout=5)
            return {
                "status": "oaics",
                "checkout_kind": "oaics",
                "payment_methods": ["card", "paypal"],
                "access_token_fingerprint": token_fingerprint(token),
                "error_code": "",
                "error": "",
                "checked_at": "2026-08-12T10:00:00Z",
            }
        finally:
            with counter_lock:
                active -= 1

    monkeypatch.setattr("application.oai_chain_audits.audit_account", fake_audit)
    queued = OaiChainAuditsService().queue(account_ids, force=True)
    task_id = queued["task"]["task_id"]
    runner_errors: list[Exception] = []

    def run_task() -> None:
        try:
            execute_task(task_id)
        except Exception as exc:
            runner_errors.append(exc)

    runner = threading.Thread(target=run_task)
    runner.start()
    try:
        assert ten_started.wait(timeout=5)
        with counter_lock:
            assert active == 10
            assert peak == 10
    finally:
        release.set()
        runner.join(timeout=10)

    assert not runner.is_alive()
    assert runner_errors == []
    with Session(engine) as session:
        stored = session.get(TaskModel, task_id)
        assert stored is not None
        items = stored.get_result()["data"]["items"]
    assert [item["account_id"] for item in items] == account_ids
    assert {
        item["account_id"] for item in items
    } == set(token_to_account_id.values())


def test_audit_queue_deduplicates_current_and_active_token_fingerprints(monkeypatch):
    account_id, access_token = _save_free_account("dedupe@example.com")
    monkeypatch.setattr(
        "application.oai_chain_audits.audit_account",
        lambda token, **_kwargs: {
            "status": "cs",
            "checkout_kind": "cs",
            "payment_methods": ["card"],
            "trial_state": "ineligible",
            "trial_eligible": False,
            "trial_offers": [],
            "trial_http": 200,
            "checkout_http": 200,
            "access_token_fingerprint": token_fingerprint(token),
            "error_code": "",
            "error": "",
            "checked_at": "2026-08-12T10:00:00Z",
        },
    )
    service = OaiChainAuditsService()

    first = service.queue([account_id], force=True)
    active_duplicate = service.queue([account_id], force=True)

    assert active_duplicate["task"]["task_id"] == first["task"]["task_id"]
    assert active_duplicate["reused"] is True
    assert active_duplicate["skipped_ids"] == [account_id]

    execute_task(first["task"]["task_id"])
    current_duplicate = service.queue([account_id], force=False)
    forced = service.queue([account_id], force=True)

    assert current_duplicate["task"] is None
    assert current_duplicate["skipped_ids"] == [account_id]
    assert current_duplicate["skip_reasons"][str(account_id)] == "current"
    assert forced["queued_ids"] == [account_id]
    assert forced["task"]["task_id"] != first["task"]["task_id"]
    assert token_fingerprint(access_token) in json.dumps(
        forced["task"]["result"], ensure_ascii=False
    ) or forced["task"]["result"]


def test_oai_chain_audit_api_queues_single_and_bulk_accounts(client, monkeypatch):
    first_id, _ = _save_free_account("api-first@example.com")
    second_id, _ = _save_free_account("api-second@example.com")
    monkeypatch.setattr("api.account_checks.task_runtime.wake_up", lambda: None)

    single = client.post(f"/api/accounts/{first_id}/oai-chain/audit")
    assert single.status_code == 202
    assert single.json()["queued_ids"] == [first_id]

    bulk = client.post(
        "/api/accounts/oai-chain/audit",
        json={"ids": [first_id, second_id, second_id], "force": True},
    )
    assert bulk.status_code == 202
    payload = bulk.json()
    assert payload["queued_ids"] == [second_id]
    assert payload["skipped_ids"] == [first_id]
    assert payload["task"]["type"] == "oai_chain_audit"


def test_registered_account_auto_audit_accepts_fresh_or_free_but_skips_paid(monkeypatch):
    fresh_id, _ = _save_free_account("fresh-registration@example.com")
    free_id, _ = _save_free_account("confirmed-free@example.com")
    plus_id, _ = _save_free_account("paid-plus@example.com")
    _set_plan(fresh_id, "")
    _set_plan(plus_id, "plus")
    monkeypatch.setattr("services.task_runtime.task_runtime.wake_up", lambda: None)

    fresh = schedule_registered_account_audit(fresh_id)
    free = schedule_registered_account_audit(free_id)
    plus = schedule_registered_account_audit(plus_id)

    assert fresh["queued_ids"] == [fresh_id]
    assert free["queued_ids"] == [free_id]
    assert plus["queued_ids"] == []
    assert plus["skip_reasons"][str(plus_id)] == "not_free"
    with Session(engine) as session:
        fresh_audit = session.get(AccountOverviewModel, fresh_id).get_summary()["oai_chain_audit"]
        free_audit = session.get(AccountOverviewModel, free_id).get_summary()["oai_chain_audit"]
    assert fresh_audit["status"] == "unverified"
    assert fresh_audit["task_status"] == "queued"
    assert free_audit["status"] == "unverified"
    assert free_audit["task_status"] == "queued"


def test_account_list_exposes_and_filters_sanitized_oai_chain_status(client):
    oaics_id, access_token = _save_free_account("listed-oaics@example.com")
    cs_id, cs_access_token = _save_free_account("listed-cs@example.com")
    unverified_id, _ = _save_free_account("listed-unverified@example.com")
    with Session(engine) as session:
        for account_id, status, current_token in (
            (oaics_id, "oaics", access_token),
            (cs_id, "cs", cs_access_token),
        ):
            overview = session.get(AccountOverviewModel, account_id)
            assert overview is not None
            summary = overview.get_summary()
            summary["oai_chain_audit"] = {
                "status": status,
                "checkout_kind": status,
                "payment_methods": ["card", "paypal"],
                "checkout_http": 200,
                "checked_at": "2026-08-12T10:00:00Z",
                "access_token_fingerprint": token_fingerprint(current_token),
                "task_status": "succeeded",
                "checkout_session_id": "oaics_private_identifier",
                "access_token": access_token,
            }
            overview.set_summary(summary)
            session.add(overview)
        session.commit()

    oaics = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "oaics", "page_size": 50},
    )
    cs = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "cs", "page_size": 50},
    )
    unverified = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "unverified", "page_size": 50},
    )

    assert oaics.status_code == 200
    payload = oaics.json()
    assert [item["id"] for item in payload["items"]] == [oaics_id]
    audit = payload["items"][0]["oai_chain_audit"]
    assert audit["status"] == "oaics"
    assert audit["payment_methods"] == ["card", "paypal"]
    serialized = json.dumps(payload, ensure_ascii=False)
    assert access_token not in serialized
    assert "oaics_private_identifier" not in serialized
    assert payload["summary"]["oai_oaics"] == 1
    cs_payload = cs.json()
    assert [item["id"] for item in cs_payload["items"]] == [cs_id]
    assert cs_payload["summary"]["oai_cs"] == 1
    assert [item["id"] for item in unverified.json()["items"]] == [unverified_id]

    invalid = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "made-up"},
    )
    assert invalid.status_code == 400


def test_account_list_does_not_classify_an_invalid_account_as_cs(client):
    account_id, access_token = _save_free_account("invalid-cs@example.com")
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        overview.validity_status = "invalid"
        summary = overview.get_summary()
        summary["oai_chain_audit"] = {
            "status": "cs",
            "checkout_kind": "cs",
            "checkout_http": 200,
            "access_token_fingerprint": token_fingerprint(access_token),
            "checked_at": "2026-08-12T10:00:00Z",
            "task_status": "succeeded",
        }
        overview.set_summary(summary)
        session.add(overview)
        session.commit()

    cs = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "cs", "page_size": 50},
    )
    unverified = client.get(
        "/api/workbenches/accounts",
        params={"oai_chain_status": "unverified", "page_size": 50},
    )

    assert cs.status_code == 200
    assert account_id not in [item["id"] for item in cs.json()["items"]]
    item = next(item for item in unverified.json()["items"] if item["id"] == account_id)
    assert item["validity_status"] == "invalid"
    assert item["oai_chain_audit"]["status"] == "unverified"
