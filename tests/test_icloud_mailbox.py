from __future__ import annotations

import pytest

from workbenches.icloud_mailbox import (
    ICLOUD_VERIFICATION_CODE_URL,
    ICloudMailboxError,
    fetch_verification_code,
    wait_for_verification_code,
)


class _Response:
    def __init__(self, status_code: int, body: dict, headers: dict | None = None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def json(self):
        return self._body


def test_fetch_verification_code_uses_documented_access_key_header():
    captured = {}

    class Client:
        def get(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return _Response(
                200,
                {
                    "status": "received",
                    "code": "123456",
                    "received_at": "2026-07-30T12:00:00",
                },
            )

    result = fetch_verification_code("private-key", session=Client())

    assert captured["url"] == ICLOUD_VERIFICATION_CODE_URL
    assert captured["headers"]["X-Access-Key"] == "private-key"
    assert result["status"] == "received"
    assert result["code"] == "123456"


def test_wait_for_verification_code_polls_pending_until_received(monkeypatch):
    responses = iter(
        [
            {"status": "pending", "code": "", "retry_after": 20.0},
            {"status": "received", "code": "654321", "retry_after": 0.0},
        ]
    )
    sleeps = []
    monkeypatch.setattr(
        "workbenches.icloud_mailbox.fetch_verification_code",
        lambda *_args, **_kwargs: next(responses),
    )

    code = wait_for_verification_code(
        "private-key",
        max_wait=60,
        poll_interval=1,
        sleep=sleeps.append,
    )

    assert code == "654321"
    assert sleeps == [20.0]


def test_wait_for_verification_code_ignores_received_code_older_than_send_time(
    monkeypatch,
):
    responses = iter(
        [
            {
                "status": "received",
                "code": "111111",
                "received_at": "1970-01-01T00:00:00+00:00",
                "retry_after": 0.0,
            },
            {
                "status": "received",
                "code": "222222",
                "received_at": "2100-01-01T00:00:00+00:00",
                "retry_after": 0.0,
            },
        ]
    )
    sleeps = []
    monkeypatch.setattr(
        "workbenches.icloud_mailbox.fetch_verification_code",
        lambda *_args, **_kwargs: next(responses),
    )

    code = wait_for_verification_code(
        "private-key",
        max_wait=60,
        poll_interval=1,
        after_ts=1,
        sleep=sleeps.append,
    )

    assert code == "222222"
    assert sleeps == [1.0]


def test_wait_for_verification_code_accepts_whole_second_timestamp_for_send_second(
    monkeypatch,
):
    monkeypatch.setattr(
        "workbenches.icloud_mailbox.fetch_verification_code",
        lambda *_args, **_kwargs: {
            "status": "received",
            "code": "333333",
            "received_at": "1970-01-01T00:00:01+00:00",
            "retry_after": 0.0,
        },
    )

    code = wait_for_verification_code(
        "private-key",
        max_wait=60,
        poll_interval=1,
        after_ts=1.999,
        sleep=lambda _seconds: None,
    )

    assert code == "333333"


def test_rate_limit_uses_retry_after_and_invalid_key_is_terminal():
    class RateLimitedClient:
        def get(self, *_args, **_kwargs):
            return _Response(429, {}, {"Retry-After": "7"})

    pending = fetch_verification_code("private-key", session=RateLimitedClient())
    assert pending == {
        "status": "pending",
        "code": "",
        "received_at": None,
        "retry_after": 7.0,
    }

    class MissingClient:
        def get(self, *_args, **_kwargs):
            return _Response(404, {})

    with pytest.raises(ICloudMailboxError, match="密钥不可用") as raised:
        fetch_verification_code("private-key", session=MissingClient())
    assert raised.value.retryable is False
