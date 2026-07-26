from __future__ import annotations

import base64
import json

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
