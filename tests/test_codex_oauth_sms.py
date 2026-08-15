from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlmodel import Session

from application import tasks as tasks_module
from application.ctf_plus import CtfPlusAccountsService, _codex_mailbox_material
from core.account_graph import load_account_graphs
from core.db import AccountModel, AccountOverviewModel, engine
from domain.accounts import AccountRecord


class FakeLogger:
    def __init__(self, task_id: str = "task-codex-1"):
        self.task_id = task_id
        self.events = []
        self.result_data = None
        self.finished = None

    def log(self, message, **kwargs):
        self.events.append(("log", str(message), kwargs))

    def record_error(self, error):
        self.events.append(("error", str(error), {}))

    def record_success(self):
        self.events.append(("success", "", {}))

    def set_result_data(self, data):
        self.result_data = data

    def set_progress(self, current, total):
        self.events.append(("progress", current, {"total": total}))

    def is_cancel_requested(self):
        return False

    def set_subtask(self, subtask_id, label=""):
        self.events.append(("subtask", subtask_id, {"label": label}))

    def clear_subtask(self):
        pass

    def finish(self, status, *, error=""):
        self.finished = (status, error)


def test_codex_mailbox_auto_detects_legacy_generic_icloud_material():
    account = AccountRecord(
        id=6,
        platform="chatgpt",
        email="legacy-pickup@icloud.com",
        password="",
        provider_accounts=[
            {
                "provider_type": "mailbox",
                "provider_name": "generic_api",
                "login_identifier": "legacy-pickup@icloud.com",
                "credentials": {
                    "access_key": "legacy-icloud-key",
                    "code_url": "https://legacy.example.test/plain-code",
                },
            }
        ],
    )

    assert _codex_mailbox_material(account) == {
        "source": "icloud",
        "email": "legacy-pickup@icloud.com",
        "base_url": "https://legacy.example.test",
        "code_url": "https://legacy.example.test/plain-code",
        "access_key": "legacy-icloud-key",
    }


def test_codex_mailbox_preserves_legacy_outlook_material():
    account = AccountRecord(
        id=7,
        platform="chatgpt",
        email="legacy-outlook@example.com",
        password="",
        provider_accounts=[
            {
                "provider_type": "mailbox",
                "provider_name": "outlook",
                "login_identifier": "legacy-outlook@example.com",
                "credentials": {
                    "password": "mail-password",
                    "client_id": "client-id",
                    "refresh_token": "refresh-token",
                },
            }
        ],
    )

    assert _codex_mailbox_material(account) == {
        "source": "outlook",
        "email": "legacy-outlook@example.com",
        "password": "mail-password",
        "client_id": "client-id",
        "refresh_token": "refresh-token",
    }


def test_legacy_codex_oauth_allows_account_without_password(monkeypatch):
    account = AccountRecord(
        id=8,
        platform="chatgpt",
        email="passwordless@example.com",
        password="",
        provider_accounts=[
            {
                "provider_type": "mailbox",
                "provider_name": "icloud",
                "login_identifier": "passwordless@example.com",
                "credentials": {"access_key": "icloud-secret"},
            }
        ],
    )

    class Repository:
        def __init__(self):
            self.updates = []

        def get(self, account_id):
            return account if int(account_id) == account.id else None

        def update(self, account_id, command):
            self.updates.append((account_id, command))

    bridge_calls = []

    def fake_bridge_run(operation, **kwargs):
        bridge_calls.append((operation, kwargs))
        return {
            "ok": True,
            "status": "succeeded",
            "credentials": {"access_token": "codex-at"},
        }

    monkeypatch.setattr(
        "services.legacy_engine_bridge.legacy_engine_bridge.run",
        fake_bridge_run,
    )

    repository = Repository()
    result = CtfPlusAccountsService(repository=repository).run_codex_oauth_browser(
        account_id=account.id,
        browser_mode="legacy_cloak",
        cloak_headed=True,
        local_proxy="socks5h://127.0.0.1:7898",
    )

    assert result == {
        "ok": True,
        "account_id": account.id,
        "email": account.email,
    }
    assert bridge_calls[0][0] == "codex.oauth"
    assert bridge_calls[0][1]["input_data"] == {
        "email": account.email,
        "mailbox": {
            "source": "icloud",
            "email": account.email,
            "access_key": "icloud-secret",
            "base_url": "http://47.77.231.76",
            "code_url": "http://47.77.231.76/api/v1/verification-code",
        },
    }
    assert bridge_calls[0][1]["config"] == {
        "local_proxy": "socks5h://127.0.0.1:7898",
        "outlook_proxy": "socks5h://127.0.0.1:7898",
        "sms_proxy": "socks5h://127.0.0.1:7898",
        "cloak_headless": False,
    }
    assert repository.updates


def test_legacy_codex_oauth_passes_password_and_totp_together(monkeypatch):
    account = AccountRecord(
        id=28,
        platform="chatgpt",
        email="password-totp@example.com",
        password="platform-password",
        credentials=[
            {
                "scope": "platform",
                "key": "totp_secret",
                "value": "JBSWY3DPEHPK3PXP",
            }
        ],
    )

    class Repository:
        def get(self, account_id):
            return account if int(account_id) == account.id else None

        def update(self, *_args, **_kwargs):
            return None

    calls = []
    monkeypatch.setattr(
        "services.legacy_engine_bridge.legacy_engine_bridge.run",
        lambda operation, **kwargs: calls.append((operation, kwargs)) or {
            "ok": True,
            "status": "succeeded",
            "credentials": {"access_token": "codex-at"},
        },
    )

    CtfPlusAccountsService(repository=Repository()).run_codex_oauth_browser(
        account_id=account.id,
        browser_mode="legacy_cloak",
    )

    assert calls[0][1]["input_data"] == {
        "email": account.email,
        "password": account.password,
        "totp_secret": "JBSWY3DPEHPK3PXP",
    }


def test_legacy_codex_oauth_passes_sms_provider_overrides(monkeypatch):
    account = AccountRecord(
        id=18,
        platform="chatgpt",
        email="sms-config@example.com",
        password="",
    )

    class Repository:
        def get(self, account_id):
            return account if int(account_id) == account.id else None

        def update(self, *_args, **_kwargs):
            return None

    class SettingsRepository:
        def resolve_runtime_settings(self, provider_type, provider_key, overrides):
            assert (provider_type, provider_key, overrides) == ("sms", "smsbower_api", {})
            return {
                "smsbower_api_key": "sms-secret",
                "smsbower_max_price": "0.12",
            }

    calls = []
    monkeypatch.setattr(
        "infrastructure.provider_settings_repository.ProviderSettingsRepository",
        SettingsRepository,
    )
    monkeypatch.setattr(
        "services.legacy_engine_bridge.legacy_engine_bridge.run",
        lambda operation, **kwargs: calls.append((operation, kwargs)) or {
            "ok": True,
            "status": "succeeded",
            "credentials": {"access_token": "codex-at"},
        },
    )

    CtfPlusAccountsService(repository=Repository()).run_codex_oauth_browser(
        account_id=account.id,
        browser_mode="legacy_cloak",
        sms_provider="smsbower",
        sms_service="dr",
        sms_country="48",
    )

    assert calls[0][1]["config"] == {
        "legacy_sms_provider": "smsbower",
        "legacy_smsbower_api_base": "https://smsbower.page/stubs/handler_api.php",
        "legacy_sms_api_key": "sms-secret",
        "legacy_sms_service": "dr",
        "legacy_sms_country": "48",
        "legacy_sms_country_pool": ["48"],
        "legacy_sms_max_price": "0.12",
    }


def test_legacy_codex_oauth_uses_default_smsbower_settings(monkeypatch):
    account = AccountRecord(
        id=19,
        platform="chatgpt",
        email="sms-default@example.com",
        password="",
    )

    class Repository:
        def get(self, account_id):
            return account if int(account_id) == account.id else None

        def update(self, *_args, **_kwargs):
            return None

    class SettingsRepository:
        def get_default_provider_key(self, provider_type):
            assert provider_type == "sms"
            return "smsbower_api"

        def resolve_runtime_settings(self, provider_type, provider_key, overrides):
            assert (provider_type, provider_key, overrides) == ("sms", "smsbower_api", {})
            return {
                "smsbower_api_key": "sms-secret",
                "smsbower_api_base": "https://sms.example.test/handler",
                "smsbower_default_service": "dr",
                "smsbower_default_country": "4",
                "smsbower_country_pool": "4\n52\n22",
                "smsbower_min_price": "0.02",
                "smsbower_max_price": "0.07",
                "smsbower_max_retries": "18",
                "smsbower_code_wait": "60",
                "smsbower_poll_interval": "5",
                "smsbower_request_timeout": "30",
            }

    calls = []
    monkeypatch.setattr(
        "infrastructure.provider_settings_repository.ProviderSettingsRepository",
        SettingsRepository,
    )
    monkeypatch.setattr(
        "services.legacy_engine_bridge.legacy_engine_bridge.run",
        lambda operation, **kwargs: calls.append((operation, kwargs)) or {
            "ok": True,
            "status": "succeeded",
            "credentials": {"access_token": "codex-at"},
        },
    )

    CtfPlusAccountsService(repository=Repository()).run_codex_oauth_browser(
        account_id=account.id,
        browser_mode="legacy_cloak",
    )

    assert calls[0][1]["config"] == {
        "legacy_sms_provider": "smsbower",
        "legacy_smsbower_api_base": "https://sms.example.test/handler",
        "legacy_sms_api_key": "sms-secret",
        "legacy_sms_service": "dr",
        "legacy_sms_country": "4",
        "legacy_sms_country_pool": ["4", "52", "22"],
        "legacy_sms_min_price": "0.02",
        "legacy_sms_max_price": "0.07",
        "legacy_sms_max_retries": "18",
        "legacy_sms_code_wait": "60",
        "legacy_sms_poll_interval": "5",
        "legacy_sms_request_timeout": "30",
    }


def test_non_legacy_codex_oauth_still_requires_account_password():
    account = AccountRecord(
        id=9,
        platform="chatgpt",
        email="passwordless-browser@example.com",
        password="",
    )

    class Repository:
        def get(self, account_id):
            return account if int(account_id) == account.id else None

    with pytest.raises(ValueError, match="account password is empty"):
        CtfPlusAccountsService(repository=Repository()).run_codex_oauth_browser(
            account_id=account.id,
            browser_mode="camoufox_headed",
        )


def test_codex_browser_uses_global_sms_provider_injects_callback_and_cleans_up(monkeypatch):
    account = AccountRecord(
        id=7,
        platform="chatgpt",
        email="oauth@example.com",
        password="pw",
    )

    class Repository:
        def __init__(self):
            self.updates = []

        def get(self, account_id):
            return account if int(account_id) == account.id else None

        def update(self, account_id, command):
            self.updates.append((account_id, command))

    settings_calls = []

    class SettingsRepository:
        def get_default_provider_key(self, provider_type):
            assert provider_type == "sms"
            return "herosms"

        def resolve_runtime_settings(self, provider_type, provider_key, overrides):
            settings_calls.append((provider_type, provider_key, overrides))
            return {"herosms_api_key": "secret-key", "herosms_country": "187"}

    callback = object()
    cleanup_calls = []
    callback_calls = []

    def create_callbacks(provider_key, config, *, service, country, log_fn):
        callback_calls.append((provider_key, config, service, country, log_fn))
        return callback, lambda: cleanup_calls.append("cleanup")

    worker_calls = []

    class Worker:
        def __init__(self, **kwargs):
            worker_calls.append(kwargs)

        def _retry_oauth_fresh_browser(self, email, password):
            assert (email, password) == (account.email, account.password)
            return {
                "access_token": "at-secret",
                "refresh_token": "rt-secret",
                "account_id": "acct-1",
            }

    monkeypatch.setattr(
        "infrastructure.provider_settings_repository.ProviderSettingsRepository",
        SettingsRepository,
    )
    monkeypatch.setattr("core.base_sms.create_phone_callbacks", create_callbacks)
    monkeypatch.setattr("platforms.chatgpt.browser_register.ChatGPTBrowserRegister", Worker)
    monkeypatch.setattr(
        "platforms._browser_backend.parse_checkout_mode",
        lambda *_args, **_kwargs: SimpleNamespace(is_headless=True, is_bitbrowser=False),
    )

    result = CtfPlusAccountsService(repository=Repository()).run_codex_oauth_browser(
        account_id=account.id,
        browser_mode="camoufox_headed",
    )

    assert result == {"ok": True, "account_id": 7, "email": "oauth@example.com"}
    assert settings_calls == [("sms", "herosms", {})]
    assert callback_calls[0][0:4] == (
        "herosms",
        {"herosms_api_key": "secret-key", "herosms_country": "187"},
        "dr",
        "187",
    )
    assert worker_calls[0]["phone_callback"] is callback
    assert cleanup_calls == ["cleanup"]


def _create_account(email: str) -> int:
    with Session(engine) as session:
        model = AccountModel(
            platform="chatgpt",
            email=email,
            password="pw",
        )
        session.add(model)
        session.commit()
        session.refresh(model)
        return int(model.id or 0)


def test_codex_task_deduplicates_ids_updates_graph_and_redacts_result(monkeypatch):
    account_id = _create_account("dedupe@example.com")
    calls = []

    class Service:
        def run_codex_oauth_browser(self, **kwargs):
            calls.append(kwargs)
            return {
                "ok": True,
                "account_id": kwargs["account_id"],
                "email": "dedupe@example.com",
                "access_token": "must-not-leak",
                "refresh_token": "must-not-leak",
            }

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    logger = FakeLogger()
    tasks_module._execute_codex_oauth_task(
        {
            "ids": [account_id, account_id],
            "account_id": account_id,
            "sms_provider": "herosms",
            "sms_service": "dr",
            "sms_country": "187",
            "local_proxy": "http://127.0.0.1:7890",
            "cloak_headed": True,
            "concurrency": 5,
        },
        logger,
    )

    assert len(calls) == 1
    assert calls[0]["sms_provider"] == "herosms"
    assert calls[0]["sms_service"] == "dr"
    assert calls[0]["sms_country"] == "187"
    assert calls[0]["local_proxy"] == "http://127.0.0.1:7890"
    assert calls[0]["cloak_headed"] is True
    assert logger.result_data["total"] == 1
    public = logger.result_data["results"][0]
    assert public == {
        "ok": True,
        "account_id": account_id,
        "email": "dedupe@example.com",
    }
    with Session(engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
        overview = session.get(AccountOverviewModel, account_id)
    codex = graph["overview"]["codex_oauth"]
    assert codex["status"] == "success"
    assert codex["task_id"] == "task-codex-1"
    assert codex["started_at"]
    assert codex["finished_at"]
    assert overview.codex_status == "succeeded"


def test_codex_task_verifies_subscription_once_after_success(monkeypatch):
    account_id = _create_account("codex-subscription-refresh@example.com")
    verification_calls = []

    class Service:
        def run_codex_oauth_browser(self, **kwargs):
            return {
                "ok": True,
                "account_id": kwargs["account_id"],
                "email": "codex-subscription-refresh@example.com",
            }

    class SubscriptionService:
        def verify_account_subscription(self, value):
            verification_calls.append(value)
            return {"ok": True, "plan": "plus", "plan_name": "Plus", "checked_at": "now"}

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    monkeypatch.setattr("application.workbenches.WorkbenchesService", SubscriptionService)
    logger = FakeLogger("task-codex-subscription-refresh")

    tasks_module._execute_codex_oauth_task({"ids": [account_id]}, logger)

    assert verification_calls == [account_id]
    stages = [entry[2].get("detail", {}).get("stage") for entry in logger.events if entry[0] == "log"]
    assert stages[-2:] == ["codex_subscription_verify", "codex_subscription_ready"]


def test_codex_task_falls_back_to_global_local_proxy(monkeypatch):
    account_id = _create_account("global-proxy@example.com")
    calls = []

    class Service:
        def run_codex_oauth_browser(self, **kwargs):
            calls.append(kwargs)
            return {
                "ok": True,
                "account_id": kwargs["account_id"],
                "email": "global-proxy@example.com",
            }

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    monkeypatch.setattr(
        "application.workbench_pipeline._resolve_local_proxy",
        lambda _config: "socks5h://127.0.0.1:8899",
    )

    tasks_module._execute_codex_oauth_task(
        {"ids": [account_id], "browser_mode": "legacy_cloak"},
        FakeLogger("task-codex-global-proxy"),
    )

    assert calls[0]["local_proxy"] == "socks5h://127.0.0.1:8899"


def test_codex_task_records_sanitized_failed_status(monkeypatch):
    account_id = _create_account("failure@example.com")

    class Service:
        def run_codex_oauth_browser(self, **_kwargs):
            raise RuntimeError("api_key=super-secret token=private-token")

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    logger = FakeLogger("task-codex-failed")
    tasks_module._execute_codex_oauth_task({"ids": [account_id]}, logger)

    result = logger.result_data["results"][0]
    assert result["ok"] is False
    assert "super-secret" not in result["error"]
    assert "private-token" not in result["error"]
    with Session(engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
        overview = session.get(AccountOverviewModel, account_id)
    codex = graph["overview"]["codex_oauth"]
    assert codex["status"] == "failed"
    assert codex["task_id"] == "task-codex-failed"
    assert "super-secret" not in codex["error"]
    assert overview.codex_status == "failed"


def test_codex_task_retries_proxy_startup_failure_with_next_proxy(monkeypatch):
    account_id = _create_account("proxy-retry@example.com")
    calls = []

    class Service:
        def run_codex_oauth_browser(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise RuntimeError(
                    "CloakProxyGeoMismatchError: "
                    "Cloak 代理出口国家不匹配: expected=US actual=GB"
                )
            return {
                "ok": True,
                "account_id": kwargs["account_id"],
                "email": "proxy-retry@example.com",
            }

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    logger = FakeLogger("task-codex-proxy-retry")

    tasks_module._execute_codex_oauth_task(
        {"ids": [account_id], "max_attempts": 3},
        logger,
    )

    assert len(calls) == 2
    assert logger.finished == (tasks_module.TASK_STATUS_SUCCEEDED, "")
    assert logger.result_data["results"] == [
        {
            "ok": True,
            "account_id": account_id,
            "email": "proxy-retry@example.com",
        }
    ]
    assert any(
        "正在换下一代理重试（1/3）" in event[1]
        for event in logger.events
        if event[0] == "log"
    )
    with Session(engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    assert graph["overview"]["codex_oauth"]["attempt_count"] == 2
    assert graph["overview"]["codex_oauth"]["status"] == "success"


def test_codex_task_does_not_retry_mailbox_or_sms_failure(monkeypatch):
    account_id = _create_account("no-message-retry@example.com")
    calls = []

    class Service:
        def run_codex_oauth_browser(self, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("等待 iCloud 验证码超时")

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    logger = FakeLogger("task-codex-no-message-retry")

    tasks_module._execute_codex_oauth_task(
        {"ids": [account_id], "max_attempts": 3},
        logger,
    )

    assert len(calls) == 1
    assert logger.finished == (tasks_module.TASK_STATUS_FAILED, "")
    assert logger.result_data["failure_count"] == 1


def test_codex_task_request_accepts_sms_overrides():
    from api.task_commands import CodexOAuthTaskRequest

    body = CodexOAuthTaskRequest(
        ids=[1, 1, 2],
        sms_provider="herosms",
        sms_service="dr",
        sms_country="187",
        cloak_headed=True,
    )
    payload = body.model_dump()
    assert payload["sms_provider"] == "herosms"
    assert payload["sms_service"] == "dr"
    assert payload["sms_country"] == "187"
    assert payload["cloak_headed"] is True


def test_codex_task_request_accepts_twenty_and_rejects_twenty_one():
    from api.task_commands import CodexOAuthTaskRequest
    from core.task_limits import MAX_CODEX_OAUTH_CONCURRENCY

    body = CodexOAuthTaskRequest(
        ids=[1],
        concurrency=MAX_CODEX_OAUTH_CONCURRENCY,
    )

    assert body.concurrency == 20
    with pytest.raises(ValueError):
        CodexOAuthTaskRequest(ids=[1], concurrency=21)


def test_codex_task_creation_deduplicates_ids_and_keeps_sms_overrides():
    task = tasks_module.create_codex_oauth_task(
        {
            "ids": [3, 3, 4],
            "account_id": 4,
            "sms_provider": "herosms",
            "sms_service": "dr",
            "sms_country": "187",
        }
    )
    with Session(engine) as session:
        stored = session.get(tasks_module.TaskModel, task["task_id"])
        payload = stored.get_payload()
    assert payload["ids"] == [3, 4]
    assert payload["account_id"] == 0
    assert payload["sms_provider"] == "herosms"


def test_codex_task_creation_projects_queued_state_to_account():
    account_id = _create_account("queued@example.com")

    task = tasks_module.create_codex_oauth_task({"ids": [account_id]})

    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        graph = load_account_graphs(session, [account_id])[account_id]
    assert overview.codex_status == "queued"
    assert overview.codex_task_id == task["task_id"]
    assert graph["overview"]["codex_oauth"]["status"] == "queued"


def test_duplicate_active_codex_task_is_reused():
    account_id = _create_account("dedupe-active@example.com")
    first = tasks_module.create_codex_oauth_task({"ids": [account_id]})

    second = tasks_module.create_codex_oauth_task({"ids": [account_id]})

    assert second["task_id"] == first["task_id"]
    assert second["reused"] is True
    assert second["skipped_ids"] == [account_id]


def test_pending_codex_cancel_projects_cancelled_state():
    account_id = _create_account("cancelled@example.com")
    task = tasks_module.create_codex_oauth_task({"ids": [account_id]})

    cancelled = tasks_module.request_cancel(task["task_id"])

    assert cancelled["status"] == tasks_module.TASK_STATUS_CANCELLED
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        graph = load_account_graphs(session, [account_id])[account_id]
    assert overview.codex_status == "cancelled"
    assert graph["overview"]["codex_oauth"]["status"] == "cancelled"


def test_claimed_codex_cancel_closes_before_browser_execution(monkeypatch):
    account_id = _create_account("cancel-before-run@example.com")
    task = tasks_module.create_codex_oauth_task({"ids": [account_id]})
    with Session(engine) as session:
        stored = session.get(tasks_module.TaskModel, task["task_id"])
        stored.status = tasks_module.TASK_STATUS_CLAIMED
        session.add(stored)
        session.commit()
    tasks_module.request_cancel(task["task_id"])

    class Service:
        def run_codex_oauth_browser(self, **_kwargs):
            raise AssertionError("browser flow should not start")

    monkeypatch.setattr(tasks_module, "CtfPlusAccountsService", Service)
    tasks_module.execute_task(task["task_id"])

    with Session(engine) as session:
        stored = session.get(tasks_module.TaskModel, task["task_id"])
        overview = session.get(AccountOverviewModel, account_id)
    assert stored.status == tasks_module.TASK_STATUS_CANCELLED
    assert overview.codex_status == "cancelled"


def test_codex_restart_recovery_projects_interrupted_state():
    account_id = _create_account("interrupted@example.com")
    task = tasks_module.create_codex_oauth_task({"ids": [account_id]})
    with Session(engine) as session:
        stored = session.get(tasks_module.TaskModel, task["task_id"])
        stored.status = tasks_module.TASK_STATUS_RUNNING
        session.add(stored)
        session.commit()

    tasks_module.mark_incomplete_tasks_interrupted()

    with Session(engine) as session:
        stored = session.get(tasks_module.TaskModel, task["task_id"])
        overview = session.get(AccountOverviewModel, account_id)
    assert stored.status == tasks_module.TASK_STATUS_INTERRUPTED
    assert overview.codex_status == "interrupted"
    assert overview.codex_task_id == task["task_id"]
