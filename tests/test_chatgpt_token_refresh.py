import base64
import json
from datetime import datetime, timezone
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


def _jwt(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode().rstrip("=")
    return f"header.{encoded}.signature"


def test_complete_codex_bundle_rejects_web_access_token_generation():
    from platforms.chatgpt.constants import CODEX_CLIENT_ID
    from platforms.chatgpt.credentials import complete_codex_bundle

    bundle = complete_codex_bundle(
        access_token=_jwt({"client_id": "web-client"}),
        refresh_token="codex-rt",
        id_token=_jwt({"aud": CODEX_CLIENT_ID}),
        client_id=CODEX_CLIENT_ID,
    )

    assert bundle == {}


def test_codex_bundle_from_credentials_rejects_mixed_generation():
    from platforms.chatgpt.constants import CODEX_CLIENT_ID
    from platforms.chatgpt.credentials import codex_bundle_from_credentials

    bundle = codex_bundle_from_credentials(
        {
            "codex_access_token": _jwt({"client_id": "web-client"}),
            "codex_refresh_token": "codex-rt",
            "codex_id_token": _jwt({"aud": CODEX_CLIENT_ID}),
            "codex_client_id": CODEX_CLIENT_ID,
        }
    )

    assert bundle == {}


def test_oauth_refresh_keeps_rotated_id_token_and_account_claims(monkeypatch):
    access_token = _jwt({
        "exp": 1_900_000_000,
        "iat": 1_899_996_400,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-fresh",
        },
    })
    id_token = _jwt({
        "email": "user@example.com",
        "https://api.openai.com/auth": {
            "chatgpt_account_id": "acct-fresh",
        },
    })

    class Response:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "access_token": access_token,
                "refresh_token": "rotated-rt",
                "id_token": id_token,
                "expires_in": 3600,
            }

    class Session:
        def post(self, *args, **kwargs):
            return Response()

    manager = TokenRefreshManager()
    monkeypatch.setattr(manager, "_create_session", lambda: Session())

    result = manager.refresh_by_oauth_token("old-rt", client_id="client-id")

    assert result.success is True
    assert result.access_token == access_token
    assert result.refresh_token == "rotated-rt"
    assert result.id_token == id_token
    assert result.account_id == "acct-fresh"
    assert result.expires_at is not None
    assert result.expires_at.tzinfo == timezone.utc


def test_oauth_refresh_uses_codex_redirect_and_reports_selected_client(monkeypatch):
    from platforms.chatgpt.constants import CODEX_CLIENT_ID, CODEX_REDIRECT_URI

    calls = []

    class Response:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {
                "access_token": "codex-at",
                "refresh_token": "rotated-rt",
                "id_token": "codex-id",
                "expires_in": 3600,
            }

    class Session:
        def post(self, url, **kwargs):
            calls.append((url, kwargs))
            return Response()

    manager = TokenRefreshManager()
    monkeypatch.setattr(manager, "_create_session", lambda: Session())

    result = manager.refresh_by_oauth_token("old-rt", client_id=CODEX_CLIENT_ID)

    assert result.success is True
    assert result.client_id == CODEX_CLIENT_ID
    assert calls[0][1]["data"] == {
        "client_id": CODEX_CLIENT_ID,
        "grant_type": "refresh_token",
        "refresh_token": "old-rt",
        "redirect_uri": CODEX_REDIRECT_URI,
    }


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


def _create_chatgpt_account(
    *,
    refresh_token: str,
    session_token: str = "",
    access_token: str = "old-at",
    id_token: str = "old-id",
    account_id: str = "acct-old",
    client_id: str = "",
    credential_updates: dict | None = None,
) -> int:
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="refresh-flow@example.com",
            password="saved-password",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        credentials = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "session_token": session_token,
            "id_token": id_token,
            "account_id": account_id,
        }
        if client_id:
            credentials["client_id"] = client_id
        credentials.update(credential_updates or {})
        patch_account_graph(
            session,
            account,
            primary_token="old-at",
            credential_updates=credentials,
        )
        session.commit()
        return int(account.id)


def test_workbench_refresh_uses_rt_before_session_browser_and_persists_rotated_rt(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="old-rt", session_token="saved-session")
    bridge_calls = []

    def fake_bridge_run(operation, **kwargs):
        bridge_calls.append((operation, kwargs))
        assert operation == "chatgpt.session.refresh_http"
        assert kwargs["input_data"]["strategy"] == "oauth_refresh_token"
        return {
            "session_refresh": {
                "success": True,
                "access_token": "new-at",
                "refresh_token": "rotated-rt",
                "driver": "oauth_refresh_token",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "new-at"
    assert refreshed["refresh_token"] == "rotated-rt"
    assert len(bridge_calls) == 1
    assert bridge_calls[0][1]["input_data"]["refresh_token"] == "old-rt"
    assert bridge_calls[0][1]["input_data"]["proxy"] == (
        "http://proxy.example:8080"
    )
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert credentials["access_token"] == "new-at"
    assert credentials["refresh_token"] == "rotated-rt"


def test_workbench_refresh_persists_one_oauth_credential_generation(monkeypatch):
    from platforms.chatgpt.constants import CODEX_CLIENT_ID

    account_id = _create_chatgpt_account(
        refresh_token="old-rt",
        session_token="saved-session",
        id_token=_jwt({"aud": CODEX_CLIENT_ID}),
        account_id="acct-old",
    )
    new_access_token = _jwt({
        "exp": 1_900_000_000,
        "iat": 1_899_996_400,
        "client_id": CODEX_CLIENT_ID,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-fresh"},
    })
    new_id_token = _jwt({
        "aud": CODEX_CLIENT_ID,
        "email": "refresh-flow@example.com",
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-fresh"},
    })

    def fake_bridge_run(operation, **kwargs):
        assert operation == "chatgpt.session.refresh_http"
        assert kwargs["input_data"]["strategy"] == "oauth_refresh_token"
        return {
            "session_refresh": {
                "success": True,
                "access_token": new_access_token,
                "refresh_token": "rotated-rt",
                "id_token": new_id_token,
                "account_id": "acct-fresh",
                "expires_at": "2030-03-17T17:46:40Z",
                "driver": "oauth_refresh_token",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["id_token"] == new_id_token
    assert refreshed["account_id"] == "acct-fresh"
    with Session(db_module.engine) as session:
        model = session.get(AccountModel, account_id)
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert model is not None
    assert model.user_id == "acct-fresh"
    assert credentials["access_token"] == new_access_token
    assert credentials["refresh_token"] == "rotated-rt"
    assert credentials["id_token"] == new_id_token
    assert credentials["account_id"] == "acct-fresh"
    assert credentials["expires_at"].startswith("2030-")
    assert credentials["client_id"] == CODEX_CLIENT_ID
    assert credentials["codex_access_token"] == new_access_token
    assert credentials["codex_refresh_token"] == "rotated-rt"
    assert credentials["codex_id_token"] == new_id_token
    assert credentials["codex_client_id"] == CODEX_CLIENT_ID
    assert credentials["codex_account_id"] == "acct-fresh"


def test_workbench_infers_codex_client_from_saved_id_token_audience(monkeypatch):
    from platforms.chatgpt.constants import CODEX_CLIENT_ID

    codex_id_token = _jwt({
        "aud": CODEX_CLIENT_ID,
        "email": "refresh-flow@example.com",
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex"},
    })
    web_access_token = _jwt({
        "client_id": "app-web-client",
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex"},
    })
    account_id = _create_chatgpt_account(
        refresh_token="codex-rt",
        access_token=web_access_token,
        id_token=codex_id_token,
        account_id="acct-codex",
    )
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        return {
            "session_refresh": {
                "success": True,
                "access_token": "new-codex-at",
                "refresh_token": "new-codex-rt",
                "id_token": "new-codex-id",
                "client_id": CODEX_CLIENT_ID,
                "account_id": "acct-codex",
                "driver": "oauth_refresh_token",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert calls[0][1]["input_data"]["client_id"] == CODEX_CLIENT_ID


def test_workbench_session_fallback_does_not_overwrite_saved_codex_bundle(monkeypatch):
    from platforms.chatgpt.constants import CODEX_CLIENT_ID

    account_id = _create_chatgpt_account(
        refresh_token="expired-web-rt",
        session_token="saved-session",
        credential_updates={
            "codex_access_token": "saved-codex-at",
            "codex_refresh_token": "saved-codex-rt",
            "codex_id_token": "saved-codex-id",
            "codex_client_id": CODEX_CLIENT_ID,
            "codex_account_id": "acct-codex",
            "codex_expires_at": "2030-03-17T17:46:40Z",
        },
    )

    def fake_bridge_run(operation, **kwargs):
        strategy = kwargs["input_data"].get("strategy")
        if strategy == "oauth_refresh_token":
            return {
                "session_refresh": {
                    "success": False,
                    "error_code": "invalid_grant",
                    "error_message": "expired",
                }
            }
        return {
            "session_refresh": {
                "success": True,
                "access_token": "new-web-at",
                "session_token": "new-session",
                "driver": "session_token_http",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert credentials["access_token"] == "new-web-at"
    assert credentials["codex_access_token"] == "saved-codex-at"
    assert credentials["codex_refresh_token"] == "saved-codex-rt"
    assert credentials["codex_id_token"] == "saved-codex-id"
    assert credentials["codex_client_id"] == CODEX_CLIENT_ID


def test_workbench_refresh_uses_fast_session_http_after_rt_failure(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="expired-rt", session_token="saved-session")
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        assert operation == "chatgpt.session.refresh_http"
        strategy = kwargs["input_data"]["strategy"]
        if strategy == "oauth_refresh_token":
            return {
                "session_refresh": {
                    "success": False,
                    "error_code": "invalid_grant",
                    "error_message": "expired",
                }
            }
        assert strategy == "session_token_http"
        return {
            "session_refresh": {
                "success": True,
                "access_token": "session-at",
                "session_token": "renewed-session",
                "cookies": "cookie=renewed",
                "driver": "session_token_http",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={"registration_proxy_pool": "http://proxy.example:8080"},
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "session-at"
    assert refreshed["driver"] == "session_token_http"
    assert [call[0] for call in calls] == [
        "chatgpt.session.refresh_http",
        "chatgpt.session.refresh_http",
    ]
    assert calls[0][1]["input_data"] == {
        "strategy": "oauth_refresh_token",
        "refresh_token": "expired-rt",
        "client_id": "app_X8zY6vW2pQ9tR3dE7nK1jL5gH",
        "proxy": "http://proxy.example:8080",
        "timeout_seconds": 12.0,
    }
    assert calls[1][1]["input_data"]["strategy"] == "session_token_http"
    assert calls[1][1]["input_data"]["session_token"] == "saved-session"
    assert calls[1][1]["input_data"]["timeout_seconds"] == 12.0


def test_workbench_refresh_bounds_session_browser_before_headless_login(monkeypatch):
    account_id = _create_chatgpt_account(
        refresh_token="expired-rt",
        session_token="saved-session",
    )
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "chatgpt.session.refresh_http":
            strategy = kwargs["input_data"]["strategy"]
            return {
                "session_refresh": {
                    "success": False,
                    "error_message": (
                        "expired"
                        if strategy == "oauth_refresh_token"
                        else "session unavailable"
                    ),
                    "error_code": (
                        "invalid_grant"
                        if strategy == "oauth_refresh_token"
                        else "http_403"
                    ),
                }
            }
        if operation == "chatgpt.session.refresh_from_token":
            raise RuntimeError("saved session unavailable")
        if operation == "email.pool-material":
            return {"mailbox": {}}
        assert operation == "chatgpt.session.refresh_headless"
        return {
            "session_refresh": {
                "access_token": "headless-at",
                "driver": "headless_login",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "headless-at"
    session_browser_calls = [
        call for call in calls if call[0] == "chatgpt.session.refresh_from_token"
    ]
    assert len(session_browser_calls) == 1
    assert session_browser_calls[0][1]["input_data"]["proxy"] == (
        "http://proxy-1.example:8080"
    )
    assert session_browser_calls[0][1]["config"]["session_token_refresh_timeout"] == 35
    refresh_calls = [call for call in calls if call[0].startswith("chatgpt.session.")]
    assert refresh_calls[-1][0] == "chatgpt.session.refresh_headless"


def test_workbench_refresh_does_not_rotate_invalid_refresh_token(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="invalid-rt")
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "chatgpt.session.refresh_http":
            return {
                "session_refresh": {
                    "success": False,
                    "error_code": "invalid_grant",
                    "error_message": "refresh token expired",
                }
            }
        if operation == "email.pool-material":
            return {"mailbox": {}}
        assert operation == "chatgpt.session.refresh_headless"
        return {
            "session_refresh": {
                "access_token": "headless-at",
                "driver": "headless_login",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "headless-at"
    oauth_calls = [
        call
        for call in calls
        if call[0] == "chatgpt.session.refresh_http"
        and call[1]["input_data"]["strategy"] == "oauth_refresh_token"
    ]
    assert len(oauth_calls) == 1
    assert oauth_calls[0][1]["input_data"]["proxy"] == (
        "http://proxy-1.example:8080"
    )


def test_workbench_refresh_rotates_proxy_for_oauth_transport_error(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="saved-rt")
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "chatgpt.session.refresh_http":
            proxy = kwargs["input_data"]["proxy"]
            if proxy == "http://proxy-1.example:8080":
                return {
                    "session_refresh": {
                        "success": False,
                        "error_code": "proxy_connect",
                        "error_message": "proxy unavailable",
                    }
                }
            return {
                "session_refresh": {
                    "success": True,
                    "access_token": "oauth-at",
                    "refresh_token": "rotated-rt",
                    "driver": "oauth_refresh_token",
                }
            }
        raise AssertionError("fallback should not run after OAuth transport retry succeeds")

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "oauth-at"
    assert [
        call[1]["input_data"]["proxy"]
        for call in calls
        if call[0] == "chatgpt.session.refresh_http"
    ] == [
        "http://proxy-1.example:8080",
        "http://proxy-2.example:8080",
    ]


def test_workbench_oauth_proxy_retries_share_one_timeout_budget(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="saved-rt")
    clock = {"now": 100.0}
    timeouts = []

    def fake_bridge_run(operation, **kwargs):
        assert operation == "chatgpt.session.refresh_http"
        timeouts.append(kwargs["input_data"]["timeout_seconds"])
        if len(timeouts) == 1:
            clock["now"] += 7.0
            return {
                "session_refresh": {
                    "success": False,
                    "error_code": "proxy_connect",
                    "error_message": "proxy unavailable",
                }
            }
        return {
            "session_refresh": {
                "success": True,
                "access_token": "oauth-at",
                "refresh_token": "rotated-rt",
                "driver": "oauth_refresh_token",
            }
        }

    monkeypatch.setattr(workbench_pipeline.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "oauth-at"
    assert timeouts == [12.0, 5.0]


def test_workbench_refresh_does_not_rotate_on_bridge_internal_error(monkeypatch):
    account_id = _create_chatgpt_account(refresh_token="saved-rt")
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "chatgpt.session.refresh_http":
            raise RuntimeError("worker returned malformed refresh result")
        if operation == "email.pool-material":
            return {"mailbox": {}}
        assert operation == "chatgpt.session.refresh_headless"
        return {
            "session_refresh": {
                "access_token": "headless-at",
                "driver": "headless_login",
            }
        }

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "headless-at"
    oauth_calls = [
        call
        for call in calls
        if call[0] == "chatgpt.session.refresh_http"
    ]
    assert len(oauth_calls) == 1


def test_workbench_session_browser_reuses_last_reachable_proxy(monkeypatch):
    account_id = _create_chatgpt_account(
        refresh_token="invalid-rt",
        session_token="saved-session",
    )
    calls = []

    def fake_bridge_run(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "chatgpt.session.refresh_http":
            strategy = kwargs["input_data"]["strategy"]
            proxy = kwargs["input_data"]["proxy"]
            if strategy == "oauth_refresh_token":
                return {
                    "session_refresh": {
                        "success": False,
                        "error_code": "invalid_grant",
                        "error_message": "refresh token expired",
                    }
                }
            if proxy == "http://proxy-1.example:8080":
                return {
                    "session_refresh": {
                        "success": False,
                        "error_code": "proxy_connect",
                        "error_message": "proxy unavailable",
                    }
                }
            return {
                "session_refresh": {
                    "success": False,
                    "error_code": "http_403",
                    "error_message": "session rejected",
                }
            }
        if operation == "chatgpt.session.refresh_from_token":
            return {
                "session_refresh": {
                    "access_token": "browser-at",
                    "driver": "session_token_browser",
                }
            }
        raise AssertionError("headless login should not run")

    monkeypatch.setattr(workbench_pipeline.legacy_engine_bridge, "run", fake_bridge_run)

    refreshed = workbench_pipeline._refresh_chatgpt_session_headless(
        account_id=account_id,
        email="refresh-flow@example.com",
        config={
            "registration_proxy_pool": (
                "http://proxy-1.example:8080\nhttp://proxy-2.example:8080"
            ),
        },
        run_item_id=0,
        logger=_RefreshLogger(),
    )

    assert refreshed["access_token"] == "browser-at"
    browser_call = next(
        call for call in calls if call[0] == "chatgpt.session.refresh_from_token"
    )
    assert browser_call[1]["input_data"]["proxy"] == (
        "http://proxy-2.example:8080"
    )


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


def test_plugin_query_state_prefers_complete_codex_bundle(monkeypatch):
    from core.base_platform import Account
    from platforms.chatgpt.constants import CODEX_CLIENT_ID
    from platforms.chatgpt.plugin import ChatGPTPlatform
    from platforms.chatgpt import switch

    codex_access_token = _jwt({
        "client_id": CODEX_CLIENT_ID,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex"},
    })
    codex_id_token = _jwt({"aud": CODEX_CLIENT_ID})
    seen = {}

    def fake_fetch(**kwargs):
        seen.update(kwargs)
        return {"email": "plugin@example.com"}

    monkeypatch.setattr(switch, "fetch_chatgpt_account_state", fake_fetch)
    monkeypatch.setattr(switch, "read_current_codex_account", lambda: {})
    monkeypatch.setattr(switch, "get_codex_desktop_state", lambda: {})

    result = ChatGPTPlatform()._handle_query_state(
        Account(
            platform="chatgpt",
            email="plugin@example.com",
            password="",
            token="web-at",
            extra={
                "access_token": "web-at",
                "refresh_token": "web-rt",
                "id_token": "web-id",
                "client_id": "web-client",
                "codex_access_token": codex_access_token,
                "codex_refresh_token": "codex-rt",
                "codex_id_token": codex_id_token,
                "codex_client_id": CODEX_CLIENT_ID,
                "codex_account_id": "acct-codex",
            },
        ),
        {},
    )

    assert result["ok"] is True
    assert seen["access_token"] == codex_access_token
    assert seen["refresh_token"] == "codex-rt"
    assert seen["client_id"] == CODEX_CLIENT_ID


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


def test_cpa_sync_session_refresh_keeps_returned_id_token_and_expiration(monkeypatch):
    from core import lifecycle

    access_token = _jwt({
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-session"},
    })
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="session-refresh@example.com",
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
            credential_updates={"session_token": "saved-session"},
        )
        session.commit()

    class SessionRefreshResponse:
        status_code = 200

        @staticmethod
        def json():
            return {
                "accessToken": access_token,
                "idToken": "session-id-token",
                "expires": "2030-03-17T17:46:40Z",
            }

    class SessionRefreshClient:
        cookies = type("Cookies", (), {"set": lambda *args, **kwargs: None, "get": lambda *args, **kwargs: "saved-session"})()

        def get(self, url, **kwargs):
            if url.endswith("/api/auth/session"):
                return SessionRefreshResponse()
            return type("Response", (), {"status_code": 200, "text": "", "json": staticmethod(lambda: {"id": "account"})})()

    from curl_cffi import requests as cffi_requests

    monkeypatch.setattr(lifecycle.proxy_pool, "get_next", lambda region="": "http://proxy.example:8080")
    monkeypatch.setattr(cffi_requests, "Session", lambda **kwargs: SessionRefreshClient())
    monkeypatch.setattr(
        cffi_requests,
        "get",
        lambda *args, **kwargs: type("Response", (), {"status_code": 200, "text": "", "json": staticmethod(lambda: {"id": "account"})})(),
    )

    result = lifecycle.refresh_and_sync_cpa(limit=10)

    assert result["refreshed"] == 1
    with Session(db_module.engine) as session:
        graph = load_account_graphs(session, [account_id])[account_id]
    credentials = {
        item["key"]: item["value"]
        for item in graph["credentials"]
        if item["scope"] == "platform"
    }
    assert credentials["access_token"] == access_token
    assert credentials["id_token"] == "session-id-token"
    assert credentials["expires_at"] == "2030-03-17T17:46:40Z"


def test_cpa_sync_session_refresh_uploads_saved_codex_bundle(monkeypatch):
    from core import lifecycle
    from core.config_store import config_store
    from platforms.chatgpt.constants import CODEX_CLIENT_ID

    web_access_token = _jwt({
        "exp": 1_900_000_000,
        "iat": 1_899_996_400,
        "client_id": "web-client",
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-web"},
    })
    codex_access_token = _jwt({
        "exp": 1_910_000_000,
        "iat": 1_909_996_400,
        "client_id": CODEX_CLIENT_ID,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex"},
    })
    codex_id_token = _jwt({
        "aud": CODEX_CLIENT_ID,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-codex"},
    })
    with Session(db_module.engine) as session:
        account = AccountModel(
            platform="chatgpt",
            email="session-codex-bundle@example.com",
            password="",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
        patch_account_graph(
            session,
            account,
            primary_token="old-web-at",
            credential_updates={
                "session_token": "saved-session",
                "codex_access_token": codex_access_token,
                "codex_refresh_token": "codex-rt",
                "codex_id_token": codex_id_token,
                "codex_client_id": CODEX_CLIENT_ID,
                "codex_account_id": "acct-codex",
                "codex_expires_at": "2030-07-09T19:06:40Z",
                "codex_last_refresh": "2030-07-09T18:06:40Z",
            },
        )
        session.commit()

    class SessionRefreshResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"accessToken": web_access_token, "expires": "2030-03-17T17:46:40Z"}

    class SessionRefreshClient:
        cookies = type(
            "Cookies",
            (),
            {
                "set": lambda *args, **kwargs: None,
                "get": lambda *args, **kwargs: "saved-session",
            },
        )()

        def get(self, url, **kwargs):
            assert url.endswith("/api/auth/session")
            return SessionRefreshResponse()

    uploaded = []

    class UploadResponse:
        status_code = 200

    from curl_cffi import requests as cffi_requests

    monkeypatch.setattr(lifecycle.proxy_pool, "get_next", lambda region="": "http://proxy.example:8080")
    monkeypatch.setattr(cffi_requests, "Session", lambda **kwargs: SessionRefreshClient())
    monkeypatch.setattr(
        cffi_requests,
        "get",
        lambda *args, **kwargs: type(
            "Response",
            (),
            {"status_code": 200, "text": "", "json": staticmethod(lambda: {"id": "account"})},
        )(),
    )
    monkeypatch.setattr(
        cffi_requests,
        "post",
        lambda *args, **kwargs: (uploaded.append(json.loads(kwargs["data"])) or UploadResponse()),
    )
    monkeypatch.setattr(config_store, "get", lambda key, default="": {
        "cpa_api_url": "https://cpa.example",
        "cpa_api_key": "secret",
    }.get(key, default))

    result = lifecycle.refresh_and_sync_cpa(limit=10)

    assert result["refreshed"] == 1
    assert result["uploaded"] == 1
    assert uploaded == [{
        "access_token": codex_access_token,
        "account_id": "acct-codex",
        "email": "session-codex-bundle@example.com",
        "expired": "2030-07-11T19:33:20+08:00",
        "id_token": codex_id_token,
        "last_refresh": "2030-07-11T18:33:20+08:00",
        "refresh_token": "codex-rt",
        "type": "codex",
        "disabled": False,
    }]


def test_auto_cpa_upload_prefers_codex_bundle(monkeypatch):
    from application import tasks
    from core.config_store import config_store
    from platforms.chatgpt.constants import CODEX_CLIENT_ID

    codex_access_token = _jwt({"client_id": CODEX_CLIENT_ID})
    codex_id_token = _jwt({"aud": CODEX_CLIENT_ID})
    seen = {}

    monkeypatch.setattr(
        config_store,
        "get",
        lambda key, default="": "https://cpa.example" if key == "cpa_api_url" else default,
    )
    monkeypatch.setattr(
        "platforms.chatgpt.cpa_upload.upload_to_cpa",
        lambda payload: (seen.update(payload) or (True, "ok")),
    )

    class Logger:
        def log(self, *args, **kwargs):
            pass

    account = SimpleNamespace(
        platform="chatgpt",
        email="auto-cpa@example.com",
        token="web-at",
        user_id="acct-web",
        extra={
            "access_token": "web-at",
            "refresh_token": "web-rt",
            "id_token": "web-id",
            "codex_access_token": codex_access_token,
            "codex_refresh_token": "codex-rt",
            "codex_id_token": codex_id_token,
            "codex_client_id": CODEX_CLIENT_ID,
            "codex_account_id": "acct-codex",
        },
    )

    tasks._auto_upload_cpa(Logger(), account)

    assert seen["access_token"] == codex_access_token
    assert seen["refresh_token"] == "codex-rt"
    assert seen["id_token"] == codex_id_token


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


def test_direct_cpa_export_does_not_fabricate_id_token_from_access_token():
    from platforms.chatgpt import cpa_upload

    access_token = _jwt({
        "exp": 1_900_000_000,
        "iat": 1_899_996_400,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-direct"},
    })

    for stored_id_token in ("", "opaque-id-token"):
        payload = cpa_upload.generate_token_json(
            SimpleNamespace(
                email="direct-cpa@example.com",
                access_token=access_token,
                refresh_token="rt-direct",
                id_token=stored_id_token,
                account_id="acct-direct",
            )
        )

        assert payload["access_token"] == access_token
        assert payload["id_token"] == stored_id_token
        assert payload["account_id"] == "acct-direct"


def test_direct_cpa_export_derives_expiration_from_refreshed_access_token():
    from platforms.chatgpt import cpa_upload

    access_token = _jwt({
        "exp": 1_900_000_000,
        "iat": 1_899_996_400,
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-direct"},
    })
    payload = cpa_upload.generate_token_json(
        SimpleNamespace(
            email="direct-cpa@example.com",
            access_token=access_token,
            refresh_token="rt-direct",
            id_token=access_token,
            account_id="acct-direct",
            expired="2000-01-01T00:00:00Z",
            last_refresh="2000-01-01T00:00:00Z",
        )
    )

    assert payload["expired"].startswith("2030-")
    assert payload["last_refresh"].startswith("2030-")
