from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlmodel import Session

from core.db import (
    AccountCredentialModel,
    AccountModel,
    AccountOverviewModel,
    WorkbenchRunItemModel,
    WorkbenchRunModel,
    engine,
)
from infrastructure.workbenches_repository import WorkbenchesRepository


class FakeLogger:
    def __init__(self):
        self.cancelled = False
        self.success = 0
        self.errors: list[str] = []
        self.progress: list[tuple[int, int]] = []
        self.finished = ""

    def set_subtask(self, *_args, **_kwargs):
        pass

    def clear_subtask(self):
        pass

    def log(self, *_args, **_kwargs):
        pass

    def is_cancel_requested(self):
        return self.cancelled

    def record_success(self):
        self.success += 1

    def record_error(self, error):
        self.errors.append(str(error))

    def set_progress(self, current, total=None):
        self.progress.append((int(current), int(total or 0)))

    def finish(self, status, *, error=""):
        self.finished = status


def test_registration_start_gate_spaces_starts_without_serializing_work():
    from application.workbench_pipeline import _RegistrationStartGate

    gate = _RegistrationStartGate(0.04, 0.0, 3)
    starts: list[float] = []
    active = 0
    peak = 0
    lock = threading.Lock()

    def run_one():
        nonlocal active, peak
        gate.wait(lambda: False)
        started = time.monotonic()
        with lock:
            starts.append(started)
            active += 1
            peak = max(peak, active)
        time.sleep(0.12)
        with lock:
            active -= 1

    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(lambda _index: run_one(), range(3)))

    ordered = sorted(starts)
    assert len(ordered) == 3
    assert all(later - earlier >= 0.03 for earlier, later in zip(ordered, ordered[1:]))
    assert peak >= 2


def test_registration_start_gate_only_staggers_initial_wave():
    from application.workbench_pipeline import _RegistrationStartGate

    gate = _RegistrationStartGate(0.04, 0.0, 2)
    gate.wait(lambda: False)
    assert gate.wait(lambda: False) >= 0.03

    started = time.monotonic()
    assert gate.wait(lambda: False) == 0.0
    assert time.monotonic() - started < 0.02


def test_registration_start_gate_honors_cancellation_while_waiting():
    from application import workbench_pipeline as pipeline

    gate = pipeline._RegistrationStartGate(0.5, 0.0, 2)
    gate.wait(lambda: False)
    cancelled = threading.Event()

    def wait_for_cancelled_slot():
        with pytest.raises(pipeline.LegacyBridgeError, match="取消"):
            gate.wait(cancelled.is_set)

    thread = threading.Thread(target=wait_for_cancelled_slot)
    thread.start()
    time.sleep(0.04)
    cancelled.set()
    thread.join(timeout=0.4)
    assert not thread.is_alive()


def _seed_run(module_key: str, entry_mode: str, total: int):
    repository = WorkbenchesRepository()
    run = WorkbenchRunModel(
        id=f"run_{module_key}_{time.time_ns()}",
        task_id=f"task_{time.time_ns()}",
        module_key=module_key,
        entry_mode=entry_mode,
        total=total,
        concurrency=2,
    )
    run.set_config_snapshot({})
    items = []
    for index in range(total):
        item = WorkbenchRunItemModel(
            run_id=run.id,
            sequence=index + 1,
            email=f"item{index + 1}@example.com",
        )
        item.set_credential({"access_token": f"TOKEN_{index + 1}"})
        items.append(item)
    repository.create_run(run, items)
    stored = repository.list_items(run.id, include_secret=True)
    return repository, run, stored


def test_registration_operation_selects_headless_roxy_or_cloak():
    from application.workbench_pipeline import _registration_operation

    assert _registration_operation({}) == "register.headless"
    assert _registration_operation({"registration_driver": "headless"}) == "register.headless"
    assert _registration_operation({"registration_driver": "headless_login"}) == "register.headless"
    assert _registration_operation({"registration_driver": "roxy"}) == "register.roxy"
    assert _registration_operation({"registration_driver": "fingerprint"}) == "register.roxy"
    assert _registration_operation({"registration_driver": "cloak"}) == "register.cloak"
    assert _registration_operation({"registration_driver": "cloakbrowser"}) == "register.cloak"
    with pytest.raises(RuntimeError, match="不支持的注册方式"):
        _registration_operation({"registration_driver": "unknown"})


def test_cloak_free_registration_is_forced_to_serial(monkeypatch):
    from application.workbench_pipeline import _effective_pipeline_concurrency

    monkeypatch.delenv("CLOAK_LICENSE_KEY", raising=False)
    assert _effective_pipeline_concurrency(
        "register",
        {"registration_driver": "cloak", "cloak_license_key": ""},
        5,
    ) == 1
    assert _effective_pipeline_concurrency(
        "register",
        {"registration_driver": "cloak", "cloak_license_key": "pro-key"},
        5,
    ) == 5
    assert _effective_pipeline_concurrency(
        "register",
        {"registration_driver": "roxy"},
        5,
    ) == 5


def test_paypal_workbench_concurrency_allows_thirty_workers():
    from application.workbench_pipeline import _effective_pipeline_concurrency

    assert _effective_pipeline_concurrency("paypal", {}, 30) == 30
    assert _effective_pipeline_concurrency("paypal", {}, 500) == 50
    assert _effective_pipeline_concurrency("pix", {}, 30) == 10


def test_paypal_oai_chain_route_requires_the_current_access_token_fingerprint():
    from application.workbench_pipeline import _paypal_oai_chain_route_status
    from services.oai_chain_audit import token_fingerprint

    token = "CURRENT_ACCESS_TOKEN"
    matching = {
        "status": "oaics",
        "access_token_fingerprint": token_fingerprint(token),
        "task_status": "succeeded",
    }

    assert _paypal_oai_chain_route_status(token, matching) == "oaics"
    assert _paypal_oai_chain_route_status("ROTATED_ACCESS_TOKEN", matching) == "unverified"
    assert _paypal_oai_chain_route_status(token, {**matching, "status": "cs"}) == "cs"
    assert _paypal_oai_chain_route_status(token, {**matching, "status": "stripe"}) == "cs"
    assert _paypal_oai_chain_route_status(token, {**matching, "task_status": "queued"}) == "unverified"
    assert _paypal_oai_chain_route_status(token, {"status": "oaics"}) == "unverified"


def test_standard_registration_post_checks_are_opt_in(monkeypatch):
    from application.tasks import _run_chatgpt_post_registration_checks
    from application.workbenches import WorkbenchesService

    trial_checks: list[int] = []
    oai_audits: list[int] = []
    monkeypatch.setattr(
        WorkbenchesService,
        "verify_account_subscription",
        lambda _self, account_id: trial_checks.append(account_id)
        or {"plan": "free", "trial_eligible": True},
    )
    monkeypatch.setattr(
        "application.oai_chain_audits.schedule_registered_account_audit",
        lambda account_id: oai_audits.append(account_id) or {},
    )

    logger = FakeLogger()
    _run_chatgpt_post_registration_checks(
        "unchecked@example.com",
        {},
        logger,
        account_id=41,
    )
    assert trial_checks == []
    assert oai_audits == []

    _run_chatgpt_post_registration_checks(
        "checked@example.com",
        {
            "post_registration_trial_check": True,
            "post_registration_oai_chain_audit": True,
        },
        logger,
        account_id=42,
    )
    assert trial_checks == [42]
    assert oai_audits == [42]


def test_concurrency_slot_covers_complete_account_flow(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module

    repository, run, stored = _seed_run("pix", "manual_token", 5)
    lock = threading.Lock()
    active = 0
    peak = 0
    bridge_calls = 0
    first_pair = threading.Barrier(2)
    completed: list[int] = []

    def fake_bridge(operation, *, run_item_id, **_kwargs):
        nonlocal active, peak, bridge_calls
        assert operation == "pix.extract"
        with lock:
            active += 1
            peak = max(peak, active)
            bridge_calls += 1
            call_number = bridge_calls
        if call_number <= 2:
            first_pair.wait(timeout=5)
        time.sleep(0.04)
        with lock:
            active -= 1
            completed.append(run_item_id)
        return {"ok": True, "link": f"https://example.test/{run_item_id}"}

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)
    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "pix",
            "entry_mode": "manual_token",
            "concurrency": 2,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "email": item["email"],
                    "access_token": item["credential"]["access_token"],
                }
                for item in stored
            ],
        },
        logger,
    )

    assert peak == 2
    assert len(completed) == 5
    assert logger.success == 5
    assert logger.finished == "succeeded"
    assert repository.get_run(run.id)["success_count"] == 5


def test_ideal_pipeline_dispatches_extract_and_saves_link(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import ideal_proxy_allocator

    repository, run, stored = _seed_run("ideal", "manual_token", 1)
    operations = []

    def fake_bridge(operation, *, config, **_kwargs):
        operations.append(operation)
        assert config["ideal_nl_proxy_pool"] == "http://nl.example:8080"
        assert config["ideal_vn_proxy_pool"] == "http://vn.example:8080"
        return {
            "ok": True,
            "link": "https://pay.ideal.nl/transactions/test-ideal",
            "extraction": {"payment_method": "ideal"},
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        ideal_proxy_allocator,
        "reserve_ideal_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "ideal_nl_proxy_pool": "http://nl.example:8080",
                    "ideal_vn_proxy_pool": "http://vn.example:8080",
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
            "module_key": "ideal",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "ideal_nl_proxy_pool": "http://nl.example:8080",
                "ideal_vn_proxy_pool": "http://vn.example:8080",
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

    assert operations == ["ideal.extract"]
    assert logger.success == 1
    assert logger.finished == "succeeded"
    saved = repository.list_items(run.id, include_secret=True)[0]
    assert saved["result"]["link"] == "https://pay.ideal.nl/transactions/test-ideal"


def test_paypal_pipeline_dispatches_extract_and_saves_ba_link(monkeypatch):
    from application import workbench_pipeline as pipeline_module
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import paypal_proxy_allocator

    repository, run, stored = _seed_run("paypal", "manual_token", 2)
    operations = []
    routed_modes = []

    def fake_bridge(operation, *, config, input_data, **_kwargs):
        operations.append(operation)
        expected_proxy = (
            "http://gb.example:10000"
            if input_data["access_token"] == "TOKEN_1"
            else "http://us.example:10000"
        )
        assert config["paypal_main_proxy_pool"] == expected_proxy
        assert config["paypal_promotion_proxy_pool"] == expected_proxy
        assert config["paypal_billing_country"] == "GB"
        assert config["paypal_payment_locale"] == "en"
        assert config["paypal_extraction_mode"] == "auto"
        assert "paypal_gb_proxy_pool" not in config
        assert "paypal_jp_proxy_pool" not in config
        assert input_data["oai_chain_status"] in {"oaics", "cs"}
        routed_modes.append(input_data["oai_chain_status"])
        return {
            "ok": True,
            "link": (
                "https://www.paypal.com/agreements/approve?ba_token="
                f"BA-{input_data['oai_chain_status'].upper()}"
            ),
            "extraction": {"payment_method": "paypal"},
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        pipeline_module,
        "_paypal_oai_chain_status_for_account",
        lambda _account_id, token: "oaics" if token == "TOKEN_1" else "cs",
    )
    monkeypatch.setattr(
        paypal_proxy_allocator,
        "reserve_paypal_proxy_assignments",
        lambda *_args, **_kwargs: (
            [
                {
                    "paypal_main_proxy_pool": "http://gb.example:10000",
                    "paypal_promotion_proxy_pool": "http://gb.example:10000",
                    "paypal_billing_country": "GB",
                    "paypal_payment_locale": "en",
                },
                {
                    "paypal_main_proxy_pool": "http://us.example:10000",
                    "paypal_promotion_proxy_pool": "http://us.example:10000",
                    "paypal_billing_country": "GB",
                    "paypal_payment_locale": "en",
                },
            ],
            {"main": {}, "promotion": {}},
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
            "module_key": "paypal",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "profile_id": 1,
            "config_snapshot": {
                "paypal_gb_proxy_pool": "http://gb.example:10000",
                "paypal_jp_proxy_pool": "http://jp.example:10000",
                "paypal_checkout_country": "GB",
            },
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                },
                {
                    "run_item_id": stored[1]["id"],
                    "sequence": stored[1]["sequence"],
                    "email": stored[1]["email"],
                    "access_token": stored[1]["credential"]["access_token"],
                },
            ],
        },
        logger,
    )

    assert operations == ["paypal.extract", "paypal.extract"]
    assert sorted(routed_modes) == ["cs", "oaics"]
    assert logger.success == 2
    assert logger.finished == "succeeded"
    saved = repository.list_items(run.id, include_secret=True)
    assert {item["result"]["paypal_extraction_mode"] for item in saved} == {
        "oaics",
        "cs",
    }


def test_kakao_stop_request_drains_running_item_and_cancels_unstarted(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import kakao_proxy_allocator

    repository, run, stored = _seed_run("kakao", "manual_token", 2)
    bridge_calls: list[int] = []

    def fake_bridge(operation, *, run_item_id, should_cancel, **_kwargs):
        assert operation == "kakao.extract"
        assert should_cancel() is False
        bridge_calls.append(int(run_item_id))
        repository.update_run(run.id, status="cancel_requested")
        assert should_cancel() is False
        return {
            "ok": True,
            "link": f"https://pay.nicepay.co.kr/{run_item_id}",
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, config, count: (
            [dict(config) for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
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
            "module_key": "kakao",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "email": item["email"],
                    "access_token": item["credential"]["access_token"],
                }
                for item in stored
            ],
        },
        logger,
    )

    persisted = repository.list_items(run.id, include_secret=True)
    assert bridge_calls == [int(stored[0]["id"])]
    assert [item["status"] for item in persisted] == ["succeeded", "cancelled"]
    assert persisted[1]["error_message"] == "停止请求仅取消了尚未运行的账号"
    assert repository.get_run(run.id)["status"] == "cancelled"
    assert logger.finished == "cancelled"


def test_kakao_stop_requested_before_pipeline_start_is_preserved(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import kakao_proxy_allocator

    repository, run, stored = _seed_run("kakao", "manual_token", 2)
    repository.update_run(run.id, status="cancel_requested")

    monkeypatch.setattr(
        bridge_module.legacy_engine_bridge,
        "run",
        lambda *_args, **_kwargs: pytest.fail("stopped Kakao items must not start"),
    )
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, config, count: (
            [dict(config) for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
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
            "module_key": "kakao",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "email": item["email"],
                    "access_token": item["credential"]["access_token"],
                }
                for item in stored
            ],
        },
        logger,
    )

    persisted = repository.list_items(run.id, include_secret=True)
    assert [item["status"] for item in persisted] == ["cancelled", "cancelled"]
    assert repository.get_run(run.id)["status"] == "cancelled"
    assert logger.finished == "cancelled"


def test_failed_item_persists_the_stage_that_failed(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup

    repository, run, stored = _seed_run("pix", "manual_token", 1)

    def fail_bridge(*_args, **_kwargs):
        raise RuntimeError("promo unavailable")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fail_bridge)
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "pix",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "items": [
                {
                    "run_item_id": stored[0]["id"],
                    "sequence": stored[0]["sequence"],
                    "email": stored[0]["email"],
                    "access_token": stored[0]["credential"]["access_token"],
                }
            ],
        },
        FakeLogger(),
    )

    failed = repository.list_items(run.id, include_secret=True)[0]
    assert failed["status"] == "failed"
    assert failed["result"]["failed_stage"] == "extracting"


def test_auto_register_extracts_before_next_account_gets_slot(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module

    repository, run, stored = _seed_run("pix", "auto_register", 2)
    operations: list[tuple[str, int]] = []
    registration_configs: list[dict] = []

    def fake_bridge(operation, *, run_item_id, config, **_kwargs):
        operations.append((operation, run_item_id))
        if operation == "register.headless":
            registration_configs.append(dict(config))
            return {
                "ok": True,
                "registration": {
                    "success": True,
                    "email": f"registered-{run_item_id}@example.com",
                    "access_token": f"REGISTERED_TOKEN_{run_item_id}",
                    "extra": {"registration_password": "pw"},
                },
            }
        return {"ok": True, "link": f"https://example.test/{run_item_id}"}

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)
    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "pix",
            "entry_mode": "auto_register",
            "concurrency": 1,
            "items": [
                {"run_item_id": item["id"], "sequence": item["sequence"]}
                for item in stored
            ],
        },
        logger,
    )

    first_id = stored[0]["id"]
    second_id = stored[1]["id"]
    assert operations == [
        ("register.headless", first_id),
        ("pix.extract", first_id),
        ("register.headless", second_id),
        ("pix.extract", second_id),
    ]
    assert [item["_registration_proxy_scope"] for item in registration_configs] == [
        run.id,
        run.id,
    ]
    assert [item["_registration_proxy_owner"] for item in registration_configs] == [
        str(first_id),
        str(second_id),
    ]
    assert logger.finished == "succeeded"


def test_auto_register_runs_only_selected_post_registration_checks(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module

    repository, run, stored = _seed_run("pix", "auto_register", 1)
    item = stored[0]
    operations: list[str] = []
    scheduled_audits: list[int] = []

    def fake_bridge(operation, *, run_item_id, **_kwargs):
        operations.append(operation)
        if operation == "register.headless":
            return {
                "ok": True,
                "registration": {
                    "success": True,
                    "email": f"selected-checks-{run_item_id}@example.com",
                    "access_token": f"SELECTED_CHECKS_TOKEN_{run_item_id}",
                    "extra": {"registration_password": "pw"},
                },
            }
        if operation == "upi.subscription":
            return {
                "ok": True,
                "subscription": {
                    "status": "free",
                    "source": "test",
                    "trial_eligible": True,
                    "trial_state": "eligible",
                    "trial_offers": ["plus-1-month-free"],
                },
            }
        return {"ok": True, "link": f"https://example.test/{run_item_id}"}

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        "application.oai_chain_audits.schedule_registered_account_audit",
        lambda account_id: scheduled_audits.append(account_id)
        or {"task": None},
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    log_messages: list[str] = []
    logger.log = lambda message, *_args, **_kwargs: log_messages.append(str(message))
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "pix",
            "entry_mode": "auto_register",
            "concurrency": 1,
            "config_snapshot": {
                "post_registration_trial_check": True,
                "post_registration_oai_chain_audit": True,
            },
            "items": [
                {"run_item_id": item["id"], "sequence": item["sequence"]}
            ],
        },
        logger,
    )

    assert operations == ["register.headless", "upi.subscription", "pix.extract"]
    assert len(scheduled_audits) == 1
    assert not any("NoneType" in message for message in log_messages)
    assert logger.finished == "succeeded"


def test_kakao_workbench_reuses_registration_queue_and_dispatches_kakao_extract(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import kakao_proxy_allocator

    repository, run, stored = _seed_run("kakao", "auto_register", 1)
    item = stored[0]
    repository.update_item(
        int(item["id"]),
        account_id=None,
        email="",
        credential={"needs_registration": True},
    )
    operations: list[str] = []

    def fake_bridge(operation, *, run_item_id, input_data=None, **_kwargs):
        operations.append(operation)
        if operation == "register.headless":
            # Pool selection is delegated to the isolated registration worker
            # so its persistent cursor is shared by initial attempts/retries.
            assert input_data["proxy"] == ""
            return {
                "ok": True,
                "registration": {
                    "success": True,
                    "email": "registered-kakao@example.com",
                    "access_token": "REGISTERED_KAKAO_TOKEN",
                    "extra": {"registration_password": "pw"},
                },
            }
        assert operation == "kakao.extract"
        assert input_data["access_token"] == "REGISTERED_KAKAO_TOKEN"
        return {
            "ok": True,
            "link": f"https://pay.nicepay.co.kr/{run_item_id}",
            "extraction": {"payment_method": "kakao_pay"},
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, _config, count: (
            [
                {
                    "kakao_kr_proxy_pool": "http://kr.example:8080",
                    "kakao_vn_proxy_pool": "http://vn.example:8080",
                }
                for _ in range(count)
            ],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
        ),
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "kakao",
            "entry_mode": "auto_register",
            "concurrency": 1,
            "config_snapshot": {
                "registration_proxy_pool": "http://register.example:8080",
            },
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "needs_registration": True,
                }
            ],
        },
        logger,
    )

    assert operations == ["register.headless", "kakao.extract"]
    completed = repository.list_items(run.id, include_secret=True)[0]
    assert completed["status"] == "succeeded"
    assert completed["result"]["link"].startswith("https://pay.nicepay.co.kr/")
    assert logger.finished == "succeeded"


@pytest.mark.parametrize(
    ("remote_plan", "at_plan", "expected_source"),
    [
        ("plus", "free", "kakao_open_api"),
        ("unknown", "plus", "access_token"),
    ],
)
def legacy_kakao_api_marks_plus_from_either_source_cancels_then_queues_codex(
    monkeypatch,
    remote_plan,
    at_plan,
    expected_source,
):
    from application import workbench_pipeline as pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module
    from workbenches import kakao_open_api, kakao_proxy_allocator

    with Session(engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email=f"kakao-{remote_plan}-{at_plan}@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)

    repository, run, stored = _seed_run("kakao", "existing_accounts", 1)
    item = stored[0]
    repository.update_item(
        int(item["id"]),
        account_id=account_id,
        credential={"access_token": "KAKAO_AT", "needs_registration": False},
    )
    calls: list[str] = []
    scheduled = []

    def fake_bridge(operation, *, input_data=None, config=None, **_kwargs):
        calls.append(operation)
        if operation == "kakao.extract":
            return {
                "ok": True,
                "link": "https://pay.nicepay.co.kr/paid-demo",
                "extraction": {"payment_method": "kakao_pay"},
            }
        assert operation == "upi.subscription"
        assert input_data["access_token"] == "KAKAO_AT"
        assert str(config["upi_inout_proxy_pool"]).splitlines()[0] == (
            "http://register.example:8080"
        )
        return {
            "ok": True,
            "subscription": {
                "status": at_plan,
                "source": "subscriptions",
                "route": "channel_via_local",
            },
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, config, count: (
            [dict(config) for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
        ),
    )
    monkeypatch.setattr(
        kakao_open_api,
        "submit_redeem",
        lambda code, link, access_token, **_kwargs: {
            "ok": True,
            "cancel_job_id": "cancel-job-1",
            "redeemed_at": "2026-07-26T13:15:10Z",
            "message": "accepted",
        },
    )
    monkeypatch.setattr(
        kakao_open_api,
        "get_cancel_job",
        lambda *_args, **_kwargs: {
            "ok": True,
            "job_id": "cancel-job-1",
            "status": "done",
            "plan": remote_plan,
            "result": {"ok": True, "message": "renewal cancelled"},
        },
    )
    monkeypatch.setattr(
        pipeline,
        "_schedule_codex_oauth_followup",
        lambda config, account_id, logger, **_kwargs: scheduled.append(account_id)
        or {"queued": True, "task_id": "codex-task-1"},
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_a, **_k: None,
    )

    run_config = {
        "registration_proxy_pool": "http://register.example:8080",
        "kakao_kr_proxy_pool": "http://kr.example:8080",
        "kakao_vn_proxy_pool": "http://vn.example:8080",
        "api_payment": {
            "enabled": True,
            "cdk_pool": "AAAA-BBBB-CCCC-DDDD\nEEEE-FFFF-GGGG-HHHH",
            "used_cdk_pool": "USED-0000-0000-0000",
            "base_url": "http://kakao.example",
            "poll_interval": 1,
            "cancel_timeout": 30,
            "at_verify_interval": 1,
        },
        "codex_followup": {"enabled": True},
    }
    profile = repository.save_profile("kakao", run_config)

    logger = FakeLogger()
    pipeline.execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "kakao",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "profile_id": profile["id"],
            "config_snapshot": run_config,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "account_id": account_id,
                    "email": account.email,
                    "access_token": "KAKAO_AT",
                }
            ],
        },
        logger,
    )

    completed = repository.list_items(run.id, include_secret=True)[0]
    assert completed["status"] == "succeeded"
    assert completed["result"]["payment"]["plus_confirmed"] is True
    assert expected_source in completed["result"]["payment"]["plus_sources"]
    assert completed["result"]["payment"]["cancellation_confirmed"] is True
    assert completed["result"]["payment"]["cdk_pool"]["removed"] == 1
    assert completed["result"]["codex_followup"]["queued"] is True
    assert scheduled == [account_id]
    assert calls == ["kakao.extract", "upi.subscription"]
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        summary = overview.get_summary()
        assert summary["subscription_cancellation"]["status"] == "cancelled"
        assert summary["subscription_cancellation"]["route"] == "kakao_open_api"
    updated_profile = repository.get_profile_by_id(int(profile["id"]))
    assert updated_profile is not None
    assert updated_profile["config"]["api_payment"]["cdk_pool"] == (
        "EEEE-FFFF-GGGG-HHHH"
    )
    assert updated_profile["config"]["api_payment"]["used_cdk_pool"].splitlines() == [
        "USED-0000-0000-0000",
        "AAAA-BBBB-CCCC-DDDD",
    ]


def test_kakao_concurrency_runs_customer_api_and_queues_codex(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import kakao_open_api, kakao_proxy_allocator

    repository, run, stored = _seed_run("kakao", "manual_token", 3)
    codes = [
        "AAAA-BBBB-CCCC-DDDD",
    ]
    run_config = {
        "registration_proxy_pool": "\n".join(
            f"http://register{index}.example:8080" for index in range(3)
        ),
        "kakao_kr_proxy_pool": "\n".join(
            f"http://kr{index}.example:8080" for index in range(6)
        ),
        "kakao_vn_proxy_pool": "\n".join(
            f"http://vn{index}.example:8080" for index in range(3)
        ),
        "api_payment": {
            "enabled": True,
            "cdk_pool": "\n".join(codes),
            "base_url": "http://kakao.example",
            "poll_interval": 1,
        },
        "codex_followup": {"enabled": True},
    }
    profile = repository.save_profile("kakao", run_config)
    lock = threading.Lock()
    first_pair = threading.Barrier(2)
    bridge_active = 0
    bridge_peak = 0
    bridge_calls = 0
    extraction_rows = []
    submit_rows = []
    codex_accounts = []
    first_submissions = threading.Barrier(2)

    def fake_bridge(operation, *, run_item_id, input_data=None, config=None, **_kwargs):
        nonlocal bridge_active, bridge_peak, bridge_calls
        assert operation == "kakao.extract"
        with lock:
            bridge_active += 1
            bridge_peak = max(bridge_peak, bridge_active)
            bridge_calls += 1
            call_number = bridge_calls
            extraction_rows.append(
                (
                    run_item_id,
                    str(input_data["access_token"]),
                    str(config["kakao_kr_proxy_pool"]).splitlines()[0],
                    str(config["kakao_vn_proxy_pool"]).splitlines()[0],
                )
            )
        if call_number <= 2:
            first_pair.wait(timeout=5)
        time.sleep(0.03)
        with lock:
            bridge_active -= 1
        return {
            "ok": True,
            "link": f"https://pay.nicepay.co.kr/{run_item_id}",
            "extraction": {"payment_method": "kakao_pay"},
        }

    def fake_submit(session_cookie, link, **kwargs):
        code = str(kwargs["cdk_key"])
        with lock:
            submit_rows.append((code, link, session_cookie))
            submit_number = len(submit_rows)
        if submit_number <= 2:
            first_submissions.wait(timeout=5)
        return {
            "order_id": f"order-{code}",
            "order_no": f"KK-{code}",
            "status": "PENDING",
            "customer_token": f"customer-{code}",
            "poll_url": f"/api/v1/customer/orders/order-{code}",
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, config, count: (
            [
                {
                    **dict(config),
                    "kakao_kr_proxy_pool": f"http://kr-assigned-{index}.example:8080",
                    "kakao_vn_proxy_pool": f"http://vn-assigned-{index}.example:8080",
                }
                for index in range(count)
            ],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
        ),
    )
    monkeypatch.setattr(kakao_open_api, "submit_order", fake_submit)
    monkeypatch.setattr(
        kakao_open_api,
        "get_order",
        lambda order_id, **_kwargs: {
            "id": order_id,
            "status": "COMPLETED",
            "subscription": {"status": "PLUS", "plan": "plus"},
        },
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._refresh_chatgpt_session_headless",
        lambda **kwargs: {
            "access_token": f"FRESH_{kwargs['account_id']}",
            "session": "fresh-session",
            "session_token": "fresh-session-token",
            "cookies": "cookie=fresh",
            "proxy_used": "http://register0.example:8080",
            "refreshed_at": "2026-08-01T00:00:00Z",
            "token_changed": True,
            "driver": "headless_low_traffic",
        },
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._verify_upi_subscription",
        lambda **_kwargs: {"plan": "plus", "source": "access_token"},
    )
    monkeypatch.setattr(
        "application.workbench_pipeline._schedule_codex_oauth_followup",
        lambda _config, account_id, _logger, **_kwargs: codex_accounts.append(account_id)
        or {"queued": True, "task_id": f"codex-{account_id}"},
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "kakao",
            "entry_mode": "manual_token",
            "concurrency": 2,
            "profile_id": profile["id"],
            "config_snapshot": run_config,
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "email": item["email"],
                    "access_token": item["credential"]["access_token"],
                    "session": f"SESSION_{item['sequence']}",
                }
                for item in stored
            ],
        },
        logger,
    )

    assert bridge_peak == 2
    assert len(extraction_rows) == 3
    assert len({row[0] for row in extraction_rows}) == 3
    assert len({row[2] for row in extraction_rows}) == 3
    assert len({row[3] for row in extraction_rows}) == 3
    assert len(submit_rows) == 3
    assert {row[0] for row in submit_rows} == set(codes)
    assert len({row[1] for row in submit_rows}) == 3
    assert {row[2] for row in submit_rows} == {f"SESSION_{index}" for index in range(1, 4)}
    assert len(codex_accounts) == 3
    assert logger.success == 3
    assert logger.finished == "succeeded"
    completed = repository.list_items(run.id, include_secret=True)
    assert {item["status"] for item in completed} == {"succeeded"}
    assert all(item["result"]["payment"]["plus_confirmed"] for item in completed)
    assert all(item["result"]["payment"]["mode"] == "READY_LINK" for item in completed)
    updated_profile = repository.get_profile_by_id(int(profile["id"]))
    assert updated_profile is not None
    assert updated_profile["config"]["api_payment"]["cdk_pool"].splitlines() == codes
    assert updated_profile["config"]["api_payment"].get("used_cdk_pool", "") == ""


def test_failed_kakao_account_returns_after_safe_failed_history_is_cleared(
    monkeypatch,
):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import legacy_engine_bridge as bridge_module
    from services import workbench_backup
    from workbenches import kakao_proxy_allocator

    with Session(engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="persistent-kakao-failure@example.com",
            password="password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)
        session.add(
            AccountCredentialModel(
                account_id=account_id,
                scope="platform",
                provider_name="chatgpt",
                credential_type="token",
                key="access_token",
                value="FAILED_KAKAO_AT",
                is_primary=True,
            )
        )
        session.commit()

    repository, run, stored = _seed_run("kakao", "existing_accounts", 1)
    item = stored[0]
    repository.update_item(
        int(item["id"]),
        account_id=account_id,
        credential={"access_token": "FAILED_KAKAO_AT", "needs_registration": False},
    )
    monkeypatch.setattr(
        bridge_module.legacy_engine_bridge,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("provider rejected checkout")
        ),
    )
    monkeypatch.setattr(
        kakao_proxy_allocator,
        "reserve_kakao_proxy_assignments",
        lambda _profile_id, config, count: (
            [dict(config) for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 1},
                "promotion": {"start": 0, "nodes_per_account": 1},
            },
        ),
    )
    monkeypatch.setattr(
        workbench_backup.workbench_backup,
        "request_snapshot",
        lambda *_args, **_kwargs: None,
    )

    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "kakao",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "config_snapshot": {
                "kakao_kr_proxy_pool": "http://kr.example:8080",
                "kakao_vn_proxy_pool": "http://vn.example:8080",
            },
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "account_id": account_id,
                    "email": "persistent-kakao-failure@example.com",
                    "access_token": "FAILED_KAKAO_AT",
                }
            ],
        },
        FakeLogger(),
    )

    assert repository.is_workbench_account_failed("kakao", account_id) is True
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        failure = overview.get_summary()["link_workbench_failures"]["kakao"]
        assert failure["failed"] is True
        assert failure["stage"] == "extracting"

    cleared = repository.clear_module_failed_results("kakao")
    assert cleared["deleted_items"] == 1
    selectable = repository.list_never_run_workbench_accounts(
        "kakao",
        scan_limit=200,
        limit=100,
    )
    returned = {int(entry["account_id"]): entry for entry in selectable}
    assert account_id in returned
    assert returned[account_id]["inventory_source"] == "not_run"


def test_upi_registration_pool_prepares_and_persists_before_main_flow(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module
    from workbenches import proxy_allocator

    repository, run, stored = _seed_run("upi", "existing_accounts", 2)
    existing = stored[0]
    placeholder = stored[1]
    repository.update_item(
        int(placeholder["id"]),
        account_id=None,
        email="",
        credential={
            "inventory_source": "registration",
            "needs_registration": True,
        },
    )
    upi_started = threading.Event()
    registration_finished = threading.Event()
    operations: list[tuple[str, int]] = []

    def fake_bridge(operation, *, run_item_id, input_data=None, **_kwargs):
        operations.append((operation, run_item_id))
        if operation == "register.headless":
            assert upi_started.wait(timeout=5)
            registration_finished.set()
            return {
                "ok": True,
                "registration": {
                    "success": True,
                    "email": "registered-upi@example.com",
                    "access_token": "REGISTERED_UPI_TOKEN",
                    "extra": {"registration_password": "pw"},
                },
            }
        assert operation == "upi.extract"
        running_item = {
            int(entry["id"]): entry
            for entry in repository.list_items(run.id, include_secret=True)
        }[int(run_item_id)]
        running_state = running_item["result"]["upi_state"]
        assert running_item["stage"] == "extracting"
        assert running_state["current_stage"] == "extracting"
        assert running_state["history"][-1]["stage"] == "extracting"
        if run_item_id == int(existing["id"]):
            upi_started.set()
            assert registration_finished.wait(timeout=5)
        if run_item_id == int(placeholder["id"]):
            persisted = {
                int(item["id"]): item
                for item in repository.list_items(run.id, include_secret=True)
            }[int(placeholder["id"])]
            assert persisted["credential"]["access_token"] == "REGISTERED_UPI_TOKEN"
            assert persisted["credential"]["needs_registration"] is False
            assert input_data["access_token"] == "REGISTERED_UPI_TOKEN"
        return {
            "ok": True,
            "link": f"https://payments.example.test/upi/{run_item_id}",
        }

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)

    def unexpected_subscription_check(**_kwargs):
        raise AssertionError("UPI extraction must not run a Free-plan preflight")

    monkeypatch.setattr(
        "application.workbench_pipeline._verify_upi_subscription",
        unexpected_subscription_check,
    )
    monkeypatch.setattr(
        proxy_allocator,
        "reserve_upi_proxy_assignments",
        lambda _profile_id, _config, count: (
            [{} for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 0},
                "promotion": {"start": 0, "nodes_per_account": 0},
            },
        ),
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "upi",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "config_snapshot": {
                "account_inventory_target": 1,
                "registration_proxy_pool": "http://register.example:8080",
            },
            "items": [
                {
                    "run_item_id": existing["id"],
                    "sequence": existing["sequence"],
                    "email": existing["email"],
                    "access_token": existing["credential"]["access_token"],
                    "inventory_source": "selected",
                    "needs_registration": False,
                },
                {
                    "run_item_id": placeholder["id"],
                    "sequence": placeholder["sequence"],
                    "inventory_source": "registration",
                    "needs_registration": True,
                },
            ],
        },
        logger,
    )

    assert operations.index(("register.headless", int(placeholder["id"]))) < operations.index(
        ("upi.extract", int(placeholder["id"]))
    )
    assert logger.success == 2
    assert logger.finished == "succeeded"


def test_upi_registration_failure_is_terminal_and_not_resubmitted(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module
    from workbenches import proxy_allocator

    repository, run, stored = _seed_run("upi", "existing_accounts", 1)
    placeholder = stored[0]
    repository.update_item(
        int(placeholder["id"]),
        account_id=None,
        email="",
        credential={
            "inventory_source": "registration",
            "needs_registration": True,
        },
    )
    operations: list[str] = []

    def fake_bridge(operation, **_kwargs):
        operations.append(operation)
        raise RuntimeError("registration failed")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fake_bridge)
    monkeypatch.setattr(
        proxy_allocator,
        "reserve_upi_proxy_assignments",
        lambda _profile_id, _config, count: (
            [{} for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 0},
                "promotion": {"start": 0, "nodes_per_account": 0},
            },
        ),
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "upi",
            "entry_mode": "existing_accounts",
            "concurrency": 1,
            "config_snapshot": {
                "registration_proxy_pool": "http://register.example:8080",
            },
            "items": [
                {
                    "run_item_id": placeholder["id"],
                    "sequence": placeholder["sequence"],
                    "inventory_source": "registration",
                    "needs_registration": True,
                }
            ],
        },
        logger,
    )

    assert operations == ["register.headless"]
    failed = repository.list_items(run.id, include_secret=True)[0]
    assert failed["status"] == "failed"
    assert failed["error_message"] == "registration failed"
    assert logger.finished == "failed"


def test_upi_checkout_extraction_failure_skips_plus_recheck(monkeypatch):
    from application.workbench_pipeline import execute_workbench_pipeline
    from services import workbench_backup
    from services import legacy_engine_bridge as bridge_module
    from workbenches import proxy_allocator

    repository, run, stored = _seed_run("upi", "manual_token", 1)
    item = stored[0]
    subscription_checks = 0

    def verify_subscription(**_kwargs):
        nonlocal subscription_checks
        subscription_checks += 1
        return {"plan": "free", "source": "test", "verified": False}

    def fail_after_reservation(operation, *, on_event=None, **_kwargs):
        assert operation == "upi.extract"
        assert on_event is not None
        on_event(
            {
                "type": "payment",
                "stage": "api_payment",
                "update": {
                    "job_id": "job-cancelled",
                    "status": "cancelled",
                    "remote_status": "cancelled",
                    "provider": "foarge",
                    "message": "UPI extraction failed; Foarge task cancelled",
                },
            }
        )
        on_event(
            {
                "type": "error",
                "stage": "api_payment",
                "error_type": "FoargeError",
                "error_code": "checkout_extraction_failed",
                "task_id": "job-cancelled",
                "task": {"task_id": "job-cancelled", "status": "cancelled"},
                "message": "UPI extraction failed",
            }
        )
        raise RuntimeError("UPI extraction failed")

    monkeypatch.setattr(bridge_module.legacy_engine_bridge, "run", fail_after_reservation)
    monkeypatch.setattr(
        "application.workbench_pipeline._verify_upi_subscription",
        verify_subscription,
    )
    monkeypatch.setattr(
        proxy_allocator,
        "reserve_upi_proxy_assignments",
        lambda _profile_id, _config, count: (
            [{} for _ in range(count)],
            {
                "channel": {"start": 0, "nodes_per_account": 0},
                "promotion": {"start": 0, "nodes_per_account": 0},
            },
        ),
    )
    monkeypatch.setattr(
        WorkbenchesRepository,
        "list_foarge_credentials",
        lambda _self, _profile_id, **_kwargs: {
            "items": [
                {
                    "id": "test-credential",
                    "credential": "PBK-TEST",
                    "status": "ready",
                    "retry_after_epoch": 0.0,
                }
            ]
        },
    )
    monkeypatch.setattr(workbench_backup.workbench_backup, "request_snapshot", lambda *_a, **_k: None)

    logger = FakeLogger()
    execute_workbench_pipeline(
        {
            "run_id": run.id,
            "module_key": "upi",
            "entry_mode": "manual_token",
            "concurrency": 1,
            "config_snapshot": {
                "api_payment": {
                    "enabled": True,
                    "credential": "PBK-TEST",
                    "plus_verify_timeout": 0,
                }
            },
            "items": [
                {
                    "run_item_id": item["id"],
                    "sequence": item["sequence"],
                    "email": item["email"],
                    "access_token": item["credential"]["access_token"],
                }
            ],
        },
        logger,
    )

    failed = repository.list_items(run.id, include_secret=True)[0]
    assert subscription_checks == 0
    assert failed["status"] == "failed"
    assert failed["error_code"] == "upi_link_extraction_failed"
    assert failed["result"]["upi_state"]["current_stage"] == "terminal_failed"
    assert failed["result"]["upi_state"].get("postcheck") in (None, {})
    assert logger.finished == "failed"


def test_upi_subscription_preflight_writes_back_free_and_plus_states():
    from application.workbench_pipeline import _mark_account_subscription

    with Session(engine) as session:
        free = AccountModel(platform="chatgpt", email="free-plan@example.com", password="pw")
        plus = AccountModel(platform="chatgpt", email="plus-plan@example.com", password="pw")
        session.add(free)
        session.add(plus)
        session.commit()
        session.refresh(free)
        session.refresh(plus)
        free_id = int(free.id or 0)
        plus_id = int(plus.id or 0)

    _mark_account_subscription(
        free_id,
        {"plan": "free", "source": "test", "checked_at": "2026-07-25T00:00:00Z"},
    )
    _mark_account_subscription(
        plus_id,
        {"plan": "plus", "source": "test", "checked_at": "2026-07-25T00:00:00Z"},
    )

    with Session(engine) as session:
        free_overview = session.get(AccountOverviewModel, free_id)
        plus_overview = session.get(AccountOverviewModel, plus_id)
        assert free_overview is not None
        assert plus_overview is not None
        assert (free_overview.plan_state, free_overview.validity_status) == ("free", "valid")
        assert (plus_overview.plan_state, plus_overview.validity_status) == ("subscribed", "valid")


def test_mark_upi_banned_projects_401_into_account_graph():
    from application.workbench_pipeline import _mark_account_upi_banned

    with Session(engine) as session:
        account = AccountModel(platform="chatgpt", email="pipeline-banned@example.com", password="pw")
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id or 0)

    _mark_account_upi_banned(account_id, reason="HTTP 401")

    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.lifecycle_status == "invalid"
        assert overview.validity_status == "invalid"
        summary = overview.get_summary()
        assert summary["upi_banned"] is True
        assert summary["upi_eligible"] is False
        assert summary["ban_status_code"] == 401


def test_mark_kakao_blocked_projects_permanent_retry_lock():
    from application.workbench_pipeline import _mark_account_link_blocked

    with Session(engine) as session:
        account = AccountModel(platform="chatgpt", email="pipeline-blocked@example.com", password="pw")
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id or 0)

    _mark_account_link_blocked(
        account_id,
        module_key="kakao",
        reason="states=blocked",
        error_code="account_blocked",
    )

    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        assert overview.lifecycle_status == "invalid"
        assert overview.validity_status == "invalid"
        summary = overview.get_summary()
        assert summary["kakao_blocked"] is True
        assert summary["kakao_eligible"] is False
        assert summary["link_workbench_retry_blocked"] is True
        assert summary["link_workbench_block_code"] == "account_blocked"


def test_global_local_proxy_uses_complete_url_and_ignores_separate_port(monkeypatch):
    from application.workbench_pipeline import _resolve_local_proxy

    monkeypatch.setattr(
        "application.workbench_pipeline.ConfigRepository.get_flat",
        lambda _self: {
            "global_local_proxy_url": "socks5h://user:pass@127.0.0.1:7890",
            "global_local_proxy_port": "8899",
        },
    )
    assert _resolve_local_proxy({}) == "socks5h://user:pass@127.0.0.1:7890"


def test_registration_mailbox_status_requires_persisted_chatgpt_account(monkeypatch):
    from application import account_tools
    from application.workbench_pipeline import _sync_registration_mailbox_status

    updates = []
    monkeypatch.setattr(
        account_tools.AccountToolsService,
        "update_email_pool_status",
        lambda _self, payload: updates.append(dict(payload)) or {"ok": True},
    )
    item = {
        "email": "registration-status@example.com",
        "credential": {"mailbox_source": "icloud"},
    }

    assert (
        _sync_registration_mailbox_status(
            item,
            item["email"],
            error="browser failed",
        )
        == "failed"
    )

    with Session(engine) as session:
        session.add(
            AccountModel(
                platform="chatgpt",
                email=item["email"],
                password="",
            )
        )
        session.commit()

    assert _sync_registration_mailbox_status(item, item["email"]) == "used"
    assert [update["status"] for update in updates] == ["failed", "used"]


def test_auto_register_followup_queues_codex_oauth_not_phone_bind(monkeypatch):
    from application.workbench_pipeline import _schedule_codex_oauth_followup
    from application import tasks as tasks_module
    from services import task_runtime as runtime_module

    queued = {}
    def create_oauth(payload):
        queued["payload"] = payload
        return {"task_id": "oauth-1"}

    monkeypatch.setattr(
        tasks_module,
        "create_codex_oauth_task",
        create_oauth,
    )
    monkeypatch.setattr(runtime_module.task_runtime, "wake_up", lambda: queued.setdefault("woke", True))

    followup = _schedule_codex_oauth_followup(
        {
            "codex_followup": {
                "enabled": True,
                "phone_lines": "ignored-by-codex-followup",
                "browser_mode": "bitbrowser_hidden",
                "cloak_headed": True,
                "bit_profile_id": "profile-1",
                "concurrency": 99,
            },
            "local_proxy": "http://127.0.0.1:7890",
        },
        42,
        FakeLogger(),
    )

    assert queued["payload"] == {
        "platform": "chatgpt",
        "ids": [42],
        "browser_mode": "bitbrowser_hidden",
        "cloak_headed": True,
        "bit_profile_id": "profile-1",
        "local_proxy": "http://127.0.0.1:7890",
        "concurrency": 20,
        "queue_concurrency": 20,
        "max_attempts": 3,
    }
    assert queued["woke"] is True
    assert followup == {"queued": True, "task_id": "oauth-1", "reused": False}


def test_codex_followup_skips_when_source_registration_already_completed(monkeypatch):
    from application.workbench_pipeline import _schedule_codex_oauth_followup
    from application import tasks as tasks_module

    monkeypatch.setattr(
        tasks_module,
        "create_codex_oauth_task",
        lambda _payload: (_ for _ in ()).throw(AssertionError("unexpected task")),
    )
    _schedule_codex_oauth_followup(
        {"codex_followup": {"enabled": True}},
        42,
        FakeLogger(),
        registration={"codex": {"ok": True, "status": "succeeded"}},
    )


def test_codex_followup_queue_failure_does_not_fail_primary_flow(monkeypatch):
    from application.workbench_pipeline import _schedule_codex_oauth_followup
    from application import tasks as tasks_module

    monkeypatch.setattr(
        tasks_module,
        "create_codex_oauth_task",
        lambda _payload: (_ for _ in ()).throw(RuntimeError("queue unavailable")),
    )
    logger = FakeLogger()
    _schedule_codex_oauth_followup(
        {"ENABLE_CODEX_AUTO": "true"},
        42,
        logger,
    )
    assert logger.errors == []
