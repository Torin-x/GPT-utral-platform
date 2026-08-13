import base64
import json
from types import SimpleNamespace

from sqlmodel import Session

from application import workbench_pipeline
from core import db as db_module
from core.account_graph import load_account_graphs, patch_account_graph
from core.db import AccountModel
from platforms.chatgpt.token_refresh import TokenRefreshManager, TokenRefreshResult


def _account(*, refresh_token: str = "", session_token: str = ""):
    return SimpleNamespace(
        email="user@example.com",
        refresh_token=refresh_token,
        session_token=session_token,
        client_id="client-id",
    )


def _access_token_with_account_id(account_id: str) -> str:
    payload = {
        "https://api.openai.com/auth": {"chatgpt_account_id": account_id},
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def test_refresh_account_prefers_refresh_token_when_both_methods_are_available(monkeypatch):
    manager = TokenRefreshManager()
    calls = []

    def refresh_by_oauth_token(refresh_token, client_id=None):
        calls.append(("oauth", refresh_token, client_id))
        return TokenRefreshResult(
            success=True,
            access_token="new-at",
            refresh_token="rotated-rt",
        )

    def refresh_by_session_token(session_token):
        calls.append(("session", session_token))
        raise AssertionError("session refresh should not run after RT succeeds")

    monkeypatch.setattr(manager, "refresh_by_oauth_token", refresh_by_oauth_token)
    monkeypatch.setattr(manager, "refresh_by_session_token", refresh_by_session_token)

    result = manager.refresh_account(_account(refresh_token="rt", session_token="session"))

    assert result.success is True
    assert result.access_token == "new-at"
    assert calls == [("oauth", "rt", "client-id")]


def test_refresh_account_falls_back_to_session_token_when_rt_refresh_fails(monkeypatch):
    manager = TokenRefreshManager()
    calls = []

    def refresh_by_oauth_token(refresh_token, client_id=None):
        calls.append(("oauth", refresh_token, client_id))
        return TokenRefreshResult(success=False, error_message="RT expired")

    def refresh_by_session_token(session_token):
        calls.append(("session", session_token))
        return TokenRefreshResult(success=True, access_token="session-at")

    monkeypatch.setattr(manager, "refresh_by_oauth_token", refresh_by_oauth_token)
    monkeypatch.setattr(manager, "refresh_by_session_token", refresh_by_session_token)

    result = manager.refresh_account(_account(refresh_token="rt", session_token="session"))

    assert result.success is True
    assert result.access_token == "session-at"
    assert result.refresh_token == "rt"
    assert calls == [
        ("oauth", "rt", "client-id"),
        ("session", "session"),
    ]


def test_refresh_account_uses_session_token_when_refresh_token_is_missing(monkeypatch):
    manager = TokenRefreshManager()
    calls = []

    def refresh_by_session_token(session_token):
        calls.append(session_token)
        return TokenRefreshResult(success=True, access_token="session-at")

    monkeypatch.setattr(manager, "refresh_by_session_token", refresh_by_session_token)

    result = manager.refresh_account(_account(session_token="session"))

    assert result.success is True
    assert result.access_token == "session-at"
    assert calls == ["session"]


class _RefreshLogger:
    @staticmethod
    def log(*_args, **_kwargs):
        return None


def _create_chatgpt_account(*, refresh_token: str, session_token: str = "") -> int:
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="refresh-flow@example.com",
            password="saved-password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        patch_account_graph(
            session,
            account,
            primary_token="old-at",
            credential_updates={
                "refresh_token": refresh_token,
                "session_token": session_token,
            },
        )
        session.commit()
        return int(account.id)


def test_workbench_refresh_uses_rt_before_session_browser_and_persists_rotated_rt(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="old-rt", session_token="saved-session")
    oauth_calls = []
    bridge_calls = []

    class FakeManager:
        def __init__(self, proxy_url=None):
            oauth_calls.append(("manager", proxy_url))

        def refresh_by_oauth_token(self, refresh_token, client_id=None):
            oauth_calls.append((refresh_token, client_id))
            return TokenRefreshResult(
                success=True,
                access_token="new-at",
                refresh_token="rotated-rt",
            )

    monkeypatch.setattr("platforms.chatgpt.token_refresh.TokenRefreshManager", FakeManager)
    monkeypatch.setattr(
        workbench_pipeline.legacy_engine_bridge,
        "run",
        lambda *args, **kwargs: bridge_calls.append((args, kwargs))
        or (_ for _ in ()).throw(AssertionError("browser refresh should not run after RT succeeds")),
    )

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "new-at"
    assert refreshed["refresh_token"] == "rotated-rt"
    assert oauth_calls == [
        ("manager", "http://proxy.example:8080"),
        ("old-rt", None),
    ]
    assert bridge_calls == []
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert credentials["access_token"] == "new-at"
    assert credentials["refresh_token"] == "rotated-rt"


def test_workbench_refresh_falls_back_to_session_browser_after_rt_failure(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="expired-rt", session_token="saved-session")
    calls = []

    class FakeManager:
        def __init__(self, proxy_url=None):
            calls.append(("manager", proxy_url))

        def refresh_by_oauth_token(self, refresh_token, client_id=None):
            calls.append(("oauth", refresh_token, client_id))
            return TokenRefreshResult(success=False, error_message="expired")

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs["input_data"]["session_token"]))
        return {
            "session_refresh": {
                "access_token": "session-at",
                "session_token": "renewed-session",
                "cookies": "cookie=renewed",
                "driver": "session_token_browser",
            }
        }

    monkeypatch.setattr("platforms.chatgpt.token_refresh.TokenRefreshManager", FakeManager)
    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "session-at"
    assert calls == [
        ("manager", "http://proxy.example:8080"),
        ("oauth", "expired-rt", None),
        ("chatgpt.session.refresh_from_token", "saved-session"),
    ]


def test_account_state_refresh_uses_rt_before_session(monkeypatch):
    from platforms.chatgpt import switch

    calls = []

    class FakeManager:
        def __init__(self, proxy_url=None):
            calls.append(("manager", proxy_url))

        def refresh_account(self, account):
            calls.append(("refresh", account.refresh_token, account.session_token))
            return TokenRefreshResult(
                success=True,
                access_token="refreshed-at",
                refresh_token="rotated-rt",
            )

    monkeypatch.setattr("platforms.chatgpt.token_refresh.TokenRefreshManager", FakeManager)
    monkeypatch.setattr(
        switch,
        "_fetch_profile",
        lambda access_token, proxy=None: (True, {"email": "user@example.com"}),
    )
    monkeypatch.setattr(
        "platforms.chatgpt.payment.check_subscription_status",
        lambda account, proxy=None: {"plan": "free"},
    )

    state = switch.fetch_chatgpt_account_state(
        refresh_token="rt",
        session_token="session",
        proxy="http://proxy.example:8080",
    )

    assert state["access_token"] == "refreshed-at"
    assert state["refresh_token"] == "rotated-rt"
    assert calls == [
        ("manager", "http://proxy.example:8080"),
        ("refresh", "rt", "session"),
    ]


def test_cpa_sync_uses_rt_refresh_and_persists_rotated_rt(monkeypatch):
    from core import lifecycle

    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="cpa-refresh@example.com",
            password="",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = int(account.id)
        patch_account_graph(
            session,
            account,
            primary_token="old-at",
            credential_updates={
                "refresh_token": "old-rt",
                "session_token": "saved-session",
            },
        )
        session.commit()

    calls = []

    class FakeManager:
        def __init__(self, proxy_url=None):
            calls.append(("manager", proxy_url))

        def refresh_account(self, account):
            calls.append(("refresh", account.refresh_token, account.session_token))
            return TokenRefreshResult(
                success=True,
                access_token="new-at",
                refresh_token="rotated-rt",
            )

    class Response:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"id": "account"}

    monkeypatch.setattr("platforms.chatgpt.token_refresh.TokenRefreshManager", FakeManager)
    monkeypatch.setattr(lifecycle.proxy_pool, "get_next", lambda region="": "http://proxy.example:8080")
    monkeypatch.setattr("curl_cffi.requests.get", lambda *args, **kwargs: Response())

    result = lifecycle.refresh_and_sync_cpa(limit=10)

    assert result["refreshed"] == 1
    assert calls == [
        ("manager", "http://proxy.example:8080"),
        ("refresh", "old-rt", "saved-session"),
    ]
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert credentials["access_token"] == "new-at"
    assert credentials["refresh_token"] == "rotated-rt"


def test_cpa_export_prefers_rt_when_access_token_has_no_account_id(monkeypatch):
    from platforms.chatgpt import cpa_upload

    class FakeManager:
        def refresh_by_oauth_token(self, refresh_token, client_id=None):
            return TokenRefreshResult(
                success=True,
                access_token=_access_token_with_account_id("refreshed-account"),
                refresh_token="rotated-rt",
            )

    monkeypatch.setattr(
        "platforms.chatgpt.token_refresh.TokenRefreshManager",
        FakeManager,
    )
    monkeypatch.setattr(
        cpa_upload.cffi_requests,
        "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("profile lookup stub")),
    )
    payload = cpa_upload.generate_token_json(
        SimpleNamespace(
            email="cpa-export@example.com",
            access_token="not-a-jwt",
            refresh_token="old-rt",
            session_token="saved-session",
            client_id="client-id",
            id_token="",
        )
    )

    assert payload["account_id"] == "refreshed-account"
    assert payload["access_token"] != "not-a-jwt"
    assert payload["refresh_token"] == "rotated-rt"
