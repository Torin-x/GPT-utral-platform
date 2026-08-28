from __future__ import annotations

import base64
import json

from sqlmodel import Session, select

from core.db import AccountCredentialModel, AccountModel, WorkbenchRunItemModel, engine
from infrastructure.workbenches_repository import _item_dict
from workbenches.credential_parser import parse_credentials


def _jwt(payload: dict) -> str:
    def segment(value: dict) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{segment({'alg': 'none'})}.{segment(payload)}.signature"


def test_parse_mixed_session_json_and_jwt_deduplicates_and_identifies_email():
    first = _jwt(
        {
            "sub": "user_1",
            "exp": 2000,
            "https://api.openai.com/profile": {"email": "claim@example.com", "name": "Claim"},
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_1"},
        }
    )
    second = _jwt({"sub": "user_2", "exp": 500})
    text = (
        json.dumps({"user": {"email": "session@example.com", "name": "Session"}, "accessToken": first})
        + "\n"
        + json.dumps([{"access_token": second}, {"accessToken": first}])
    )

    parsed = parse_credentials(text, now=1000)

    assert len(parsed) == 2
    assert parsed[0].email == "session@example.com"
    assert parsed[0].name == "Session"
    assert parsed[0].account_id == "acct_1"
    assert json.loads(parsed[0].session)["accessToken"] == first
    assert parsed[0].expired is False
    assert parsed[1].subject == "user_2"
    assert parsed[1].expired is True


def test_parse_credentials_reads_chatgpt_plan_type():
    token = _jwt(
        {
            "https://api.openai.com/profile": {"email": "free@example.com"},
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "acct_free",
                "chatgpt_plan_type": "free",
            },
        }
    )

    parsed = parse_credentials(token)

    assert parsed[0].plan_type == "free"
    assert parsed[0].public()["plan_type"] == "free"


def test_registered_chatgpt_session_is_saved_as_secret_credential():
    from application.workbench_pipeline import _persist_chatgpt_credential

    token = _jwt(
        {
            "sub": "user_session",
            "https://api.openai.com/profile": {"email": "session-save@example.com"},
            "https://api.openai.com/auth": {"chatgpt_account_id": "acct_session"},
        }
    )
    session_json = json.dumps(
        {
            "user": {"email": "session-save@example.com"},
            "accessToken": token,
            "expires": "2026-08-30T00:00:00.000Z",
        },
        separators=(",", ":"),
    )

    account_id = _persist_chatgpt_credential(
        token=token,
        email="session-save@example.com",
        password="AccountPassword123!",
        registration={
            "totp_secret": "JBSWY3DPEHPK3PXP",
            "extra": {
                "session": session_json,
                "session_token": "session-token-value",
                "cookies": "__Secure-next-auth.session-token=session-token-value",
            }
        },
    )

    with Session(engine) as session:
        credentials = session.exec(
            select(AccountCredentialModel).where(
                AccountCredentialModel.account_id == account_id
            )
        ).all()
    by_key = {item.key: item for item in credentials}
    assert by_key["session"].value == session_json
    assert by_key["session"].credential_type == "cookie"
    assert by_key["session_token"].value == "session-token-value"
    assert by_key["cookies"].credential_type == "cookie"
    assert by_key["totp_secret"].value == "JBSWY3DPEHPK3PXP"
    assert by_key["totp_secret"].credential_type == "secret"

    with Session(engine) as session:
        account = session.get(AccountModel, account_id)
    assert account is not None
    assert account.password == "AccountPassword123!"


def test_public_workbench_item_hides_session_storage_and_proxy_credentials():
    item = WorkbenchRunItemModel(
        run_id="run-public-secrets",
        sequence=1,
        email="public@example.com",
        credential_json=json.dumps(
            {
                "email": "public@example.com",
                "access_token": "private-at",
                "session": '{"accessToken":"private-at"}',
                "password": "private-password",
                "proxy": "http://user:password@proxy.example:8080",
            }
        ),
    )
    item.set_result(
        {
            "registration": {
                "session": '{"accessToken":"private-at"}',
                "session_token": "private-session-token",
                "proxy_used": "http://user:password@proxy.example:8080",
                "extra": {
                    "storage_state": {
                        "cookies": [
                            {
                                "name": "__Secure-next-auth.session-token",
                                "value": "private-session-token",
                            }
                        ]
                    }
                },
            }
        }
    )

    public = _item_dict(item)
    private = _item_dict(item, include_secret=True)
    public_text = json.dumps(public, default=str)

    assert public["credential"] == {"email": "public@example.com"}
    assert "private-at" not in public_text
    assert "private-session-token" not in public_text
    assert "user:password" not in public_text
    assert "storage_state" not in public_text
    assert private["credential"]["session"]
    assert private["result"]["registration"]["proxy_used"]
