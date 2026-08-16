from __future__ import annotations

import sys

import pytest

from application.workbenches import WorkbenchesService


class _FakeLegacyDb:
    def __init__(self) -> None:
        self.outlook = [
            {
                "id": 11,
                "email": "selected@example.com",
                "status": "available",
                "password": "secret",
            }
        ]
        self.generic = [
            {
                "id": 11,
                "email": "selected@icloud.com",
                "status": "available",
                "provider_type": "icloud",
                "access_key": "icloud-key",
            }
        ]

    def _load_outlook(self):
        return self.outlook

    def _load_generic_api_emails(self):
        return self.generic

    def _save_outlook(self, rows):
        self.outlook = rows

    def _save_generic_api_emails(self, rows):
        self.generic = rows

    def _find_by_email(self, rows, email):
        normalized = str(email or "").casefold()
        return next(
            (
                row
                for row in rows
                if str(row.get("email") or "").casefold() == normalized
            ),
            None,
        )

    def _now(self):
        return "2026-07-31T12:00:00"

    def _outlook_line(self, row):
        return row["email"]

    def _generic_api_email_line(self, row):
        return row["email"]


def _selected_mailbox_updater():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register.bridge_runner import _update_selected_mailbox

        return _update_selected_mailbox
    finally:
        sys.path[:] = original_path


def _claimed_mailbox_failure_marker():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register.bridge_runner import _mark_claimed_mailbox_failed

        return _mark_claimed_mailbox_failed
    finally:
        sys.path[:] = original_path


def _failure_mailbox_classifier():
    original_path = list(sys.path)
    try:
        from vendor.turb_gpt_free_register.bridge_runner import (
            _registration_failure_mailbox_status,
        )
    finally:
        sys.path[:] = original_path
    return _registration_failure_mailbox_status


def test_prepare_register_inputs_preserves_selected_mailbox_identity():
    prepared = WorkbenchesService()._prepare_inputs(
        "register",
        "auto_register",
        {
            "count": 1,
            "inputs": [
                {
                    "email": "selected@example.com",
                    "mailbox_source": "outlook",
                    "mailbox_id": 11,
                }
            ],
        },
    )

    assert prepared == [
        {
            "account_id": None,
            "email": "selected@example.com",
            "credential": {
                "email": "selected@example.com",
                "mailbox_source": "outlook",
                "mailbox_id": 11,
            },
        }
    ]


@pytest.mark.parametrize(
    "inputs, message",
    [
        (
            [{"email": "selected@example.com", "mailbox_source": "outlook"}],
            "所选邮箱信息不完整",
        ),
        (
            [
                {
                    "email": "selected@example.com",
                    "mailbox_source": "outlook",
                    "mailbox_id": 11,
                },
                {
                    "email": "selected@example.com",
                    "mailbox_source": "outlook",
                    "mailbox_id": 11,
                },
            ],
            "所选邮箱重复",
        ),
        (
            [
                {
                    "email": f"selected-{index}@example.com",
                    "mailbox_source": "outlook",
                    "mailbox_id": index + 1,
                }
                for index in range(1001)
            ],
            "单次最多选择 1000 个邮箱",
        ),
    ],
)
def test_prepare_register_inputs_rejects_invalid_mailbox_selection(inputs, message):
    with pytest.raises(ValueError, match=message):
        WorkbenchesService()._prepare_inputs(
            "register",
            "auto_register",
            {"count": len(inputs), "inputs": inputs},
        )


def test_selected_mailbox_claim_is_exact_and_single_use():
    _update_selected_mailbox = _selected_mailbox_updater()

    legacy_db = _FakeLegacyDb()
    _update_selected_mailbox(
        legacy_db,
        source="outlook",
        mailbox_id=11,
        email="selected@example.com",
        status="used",
        require_available=True,
    )

    assert legacy_db.outlook[0]["status"] == "used"
    assert legacy_db.generic[0]["status"] == "available"
    with pytest.raises(RuntimeError, match="已不可领取"):
        _update_selected_mailbox(
            legacy_db,
            source="outlook",
            mailbox_id=11,
            email="selected@example.com",
            status="used",
            require_available=True,
        )


def test_selected_mailbox_claim_rejects_logical_source_mismatch():
    _update_selected_mailbox = _selected_mailbox_updater()

    legacy_db = _FakeLegacyDb()
    with pytest.raises(RuntimeError, match="所选邮箱已不存在"):
        _update_selected_mailbox(
            legacy_db,
            source="generic_api",
            mailbox_id=11,
            email="selected@icloud.com",
            status="used",
            require_available=True,
        )

    assert legacy_db.generic[0]["status"] == "available"


@pytest.mark.parametrize(
    "email, expected_source",
    [
        ("selected@example.com", "outlook"),
        ("selected@icloud.com", "icloud"),
    ],
)
def test_automatically_claimed_mailbox_moves_to_failed(email, expected_source):
    mark_failed = _claimed_mailbox_failure_marker()
    legacy_db = _FakeLegacyDb()

    assert mark_failed(
        legacy_db,
        email=email,
        note="registration failed",
    ) is True

    rows = legacy_db.outlook if expected_source == "outlook" else legacy_db.generic
    assert rows[0]["status"] == "failed"
    assert rows[0]["note"] == "registration failed"


def test_claimed_mailbox_can_be_restored_after_pre_otp_failure():
    mark_failed = _claimed_mailbox_failure_marker()
    legacy_db = _FakeLegacyDb()

    assert mark_failed(
        legacy_db,
        email="selected@icloud.com",
        status="available",
        note="proxy failed before OTP",
    ) is True

    assert legacy_db.generic[0]["status"] == "available"
    assert legacy_db.generic[0]["used_at"] is None
    assert legacy_db.generic[0]["note"] == "proxy failed before OTP"


@pytest.mark.parametrize(
    ("driver", "consumed", "error", "expected"),
    [
        ("roxy", False, "auth.openai.com HTTP 500", "available"),
        ("roxy", False, "TimeoutException: script timeout", "available"),
        ("roxy", True, "TimeoutException: script timeout", "failed"),
        ("headless", False, "TimeoutException", "failed"),
        ("roxy", False, "ICloudMailboxError: access_key_invalid", "disabled"),
        ("roxy", True, "HTTP 400 user_already_exists", "disabled"),
    ],
)
def test_registration_failure_mailbox_status_is_not_task_status(
    driver,
    consumed,
    error,
    expected,
):
    classify = _failure_mailbox_classifier()

    status, note = classify(
        registration_driver=driver,
        email_consumed=consumed,
        error=error,
    )

    assert status == expected
    assert note
