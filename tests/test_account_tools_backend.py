from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import time
import zipfile

import pytest
from sqlmodel import Session, select

from core.account_graph import load_account_graphs, patch_account_graph
from core.db import AccountModel, AccountOverviewModel, engine
from services.legacy_engine_bridge import legacy_engine_bridge


def _jwt(payload: dict) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"{header}.{body}.signature"


def _make_codex_account(
    email: str,
    *,
    status: str = "succeeded",
    complete: bool = True,
) -> int:
    account_id = f"acct-{email.split('@', 1)[0]}"
    access_token = _jwt(
        {
            "exp": 1893456000,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": account_id,
                "chatgpt_plan_type": "plus",
            },
        }
    )
    id_token = _jwt({"email": email, "plan": "plus"})
    with Session(engine) as session:
        model = AccountModel(
            platform="chatgpt",
            email=email,
            password="pw",
            user_id=account_id,
        )
        session.add(model)
        session.commit()
        session.refresh(model)
        credentials = {
            "access_token": access_token,
            "id_token": id_token,
            "account_id": account_id,
            "refresh_token": f"refresh-{account_id}",
        }
        if not complete:
            credentials.pop("id_token")
        patch_account_graph(
            session,
            model,
            credential_updates=credentials,
            summary_updates={"codex_oauth": {"status": status}},
        )
        session.commit()
        return int(model.id or 0)


def _legacy_email_rows(email: str) -> list[dict]:
    runtime = Path(os.environ["APP_DATA_DIR"]) / "legacy" / "turb-gpt-free-register"
    rows: list[dict] = []
    for path in runtime.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, list):
            continue
        rows.extend(
            dict(item)
            for item in payload
            if isinstance(item, dict)
            and str(item.get("email") or "").casefold() == email.casefold()
        )
    return rows


def _set_legacy_pool_status(email: str, status: str) -> None:
    runtime = Path(os.environ["APP_DATA_DIR"]) / "legacy" / "turb-gpt-free-register"
    for path in runtime.glob("*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, list):
            continue
        changed = False
        for item in payload:
            if (
                isinstance(item, dict)
                and str(item.get("email") or "").casefold() == email.casefold()
                and "status" in item
            ):
                item["status"] = status
                changed = True
        if changed:
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.mark.parametrize("delimiter", ["----", "===="])
def test_email_import_outlook_pool_supports_both_delimiters_and_hides_secrets(
    client,
    delimiter,
):
    line = delimiter.join(
        [
            "pool-user@example.com",
            "MAIL_PASSWORD",
            "CLIENT_ID",
            "REFRESH_TOKEN",
            "MAIL_ACCESS_TOKEN",
            "TOTP_SECRET",
        ]
    )
    response = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": line, "as_registered": False},
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "source": "outlook",
        "as_registered": False,
        "parsed": 1,
        "inserted": 1,
        "updated": 0,
        "skipped": 0,
        "errors": [],
    }
    for secret in ("MAIL_PASSWORD", "CLIENT_ID", "REFRESH_TOKEN", "MAIL_ACCESS_TOKEN", "TOTP_SECRET"):
        assert secret not in response.text

    with Session(engine) as session:
        model = session.exec(
            select(AccountModel).where(AccountModel.platform == "mailbox")
        ).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
    assert model.email == "pool-user@example.com"
    assert model.password == "MAIL_PASSWORD"
    assert graph["lifecycle_status"] == "available"
    platform_credentials = {
        item["key"]: item["value"] for item in graph["credentials"]
    }
    assert platform_credentials["client_id"] == "CLIENT_ID"
    assert platform_credentials["refresh_token"] == "REFRESH_TOKEN"
    provider = graph["provider_accounts"][0]
    assert provider["provider_name"] == "outlook"
    assert provider["credentials"]["original_line"] == line
    resource = graph["provider_resources"][0]
    assert resource["metadata"]["status"] == "available"
    assert resource["metadata"]["delimiter"] == delimiter
    legacy_state = legacy_engine_bridge.run(
        "email.pool-summary",
        run_item_id=0,
        input_data={"source": "outlook"},
        config={},
        timeout=30,
    )
    assert legacy_state["pool_summary"]["available"] >= 1


def test_email_import_generic_api_as_registered_builds_registered_account_graph(
    client,
    monkeypatch,
):
    queued_ids: list[int] = []

    def fake_create(account_ids, *, concurrency):
        assert concurrency == 10
        queued_ids.extend(account_ids)
        return {"task_id": "task_subscription_test"}

    monkeypatch.setattr(
        "application.tasks.create_subscription_verify_task",
        fake_create,
    )
    line = "registered@example.com====https://mail.example.test/code====CHATGPT_AT====TOTP_VALUE"
    response = client.post(
        "/api/account-tools/email-import",
        json={"source": "generic_api", "text": line, "as_registered": True},
    )

    assert response.status_code == 200
    assert response.json()["inserted"] == 1
    assert response.json()["verification"] == {
        "status": "queued",
        "task_id": "task_subscription_test",
        "total": 1,
        "max_workers": 10,
    }
    for secret in ("https://mail.example.test/code", "CHATGPT_AT", "TOTP_VALUE"):
        assert secret not in response.text

    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "chatgpt")
            .where(AccountModel.email == "registered@example.com")
        ).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
        overview = session.get(AccountOverviewModel, int(model.id or 0))
    assert graph["lifecycle_status"] == "registered"
    assert overview is not None
    assert overview.codex_status == "not_run"
    assert overview.get_summary()["imported_registered"] is True
    assert queued_ids == [int(model.id or 0)]
    credentials = {item["key"]: item["value"] for item in graph["credentials"]}
    assert credentials["access_token"] == "CHATGPT_AT"
    assert credentials["totp_secret"] == "TOTP_VALUE"
    provider = graph["provider_accounts"][0]
    assert provider["credentials"]["code_url"] == "https://mail.example.test/code"
    assert provider["credentials"]["original_line"] == line
    resource_metadata = graph["provider_resources"][0]["metadata"]
    assert resource_metadata["status"] == "used"
    assert resource_metadata["used_at"]
    assert resource_metadata["completed_at"]
    legacy_state = legacy_engine_bridge.run(
        "email.pool-summary",
        run_item_id=0,
        input_data={"source": "generic_api"},
        config={},
        timeout=30,
    )
    assert legacy_state["registered_count"] >= 1


def test_email_import_auto_detects_icloud_account_key_format_and_hides_key(client):
    email = "icloud-pool-user@icloud.com"
    access_key = "PRIVATE_ICLOUD_ACCESS_KEY"
    line = f"{email}-{access_key}"
    base_url = "https://custom.example.test/icloud"

    response = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "outlook",
            "text": line,
            "as_registered": False,
            "icloud_base_url": f"{base_url}/",
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "source": "icloud",
        "as_registered": False,
        "parsed": 1,
        "inserted": 1,
        "updated": 0,
        "skipped": 0,
        "errors": [],
    }
    assert access_key not in response.text

    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).one()
        mailbox_id = int(model.id or 0)
        graph = load_account_graphs(session, [mailbox_id])[mailbox_id]

    provider = graph["provider_accounts"][0]
    assert provider["provider_name"] == "icloud"
    assert provider["credentials"]["access_key"] == access_key
    assert provider["credentials"]["base_url"] == base_url
    assert provider["credentials"]["code_url"] == (
        f"{base_url}/api/v1/verification-code"
    )
    assert provider["credentials"]["original_line"] == line

    icloud_rows = client.get(
        "/api/account-tools/email-pool?source=icloud&status_filter=available&limit=500"
    ).json()["items"]
    generic_rows = client.get(
        "/api/account-tools/email-pool?source=generic_api&status_filter=available&limit=500"
    ).json()["items"]
    assert email in {item["email"] for item in icloud_rows}
    assert email not in {item["email"] for item in generic_rows}
    legacy_row = next(row for row in _legacy_email_rows(email) if row.get("email") == email)
    assert legacy_row["base_url"] == base_url
    assert legacy_row["code_url"] == f"{base_url}/api/v1/verification-code"


@pytest.mark.parametrize("delimiter", ["----", "===="])
def test_icloud_import_preserves_key_with_historical_delimiters(client, delimiter):
    suffix = "dashes" if delimiter == "----" else "equals"
    email = f"icloud-{suffix}@icloud.com"
    access_key = f"PRIVATE-{suffix}-KEY"
    base_url = "http://47.77.231.76"

    response = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "icloud",
            "text": f"{email}{delimiter}{access_key}",
            "as_registered": False,
            "icloud_base_url": base_url,
        },
    )

    assert response.status_code == 200
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
    assert graph["provider_accounts"][0]["credentials"]["access_key"] == access_key


def test_icloud_import_requires_a_valid_base_url(client):
    payload = {
        "source": "icloud",
        "text": "required-base@icloud.com-PRIVATE_KEY",
        "as_registered": False,
    }

    missing = client.post("/api/account-tools/email-import", json=payload)
    assert missing.status_code == 400
    assert "Base URL" in missing.json()["detail"]

    invalid = client.post(
        "/api/account-tools/email-import",
        json={**payload, "icloud_base_url": "ftp://custom.example.test"},
    )
    assert invalid.status_code == 400
    assert "HTTP(S)" in invalid.json()["detail"]


def test_unpicked_icloud_account_exports_key_and_pickup_url_without_token(client):
    email = "unpicked-export@icloud.com"
    access_key = "ICLOUD_PICKUP_KEY_123"
    expected_line = f"{email}---{access_key}---https://custom.example.test/mail/pickup"
    with Session(engine) as session:
        model = AccountModel(platform="chatgpt", email=email, password="")
        session.add(model)
        session.commit()
        session.refresh(model)
        patch_account_graph(
            session,
            model,
            summary_updates={"codex_oauth": {"status": "not_run"}},
            provider_accounts=[
                {
                    "provider_type": "mailbox",
                    "provider_name": "icloud",
                    "login_identifier": email,
                    "credentials": {
                        "access_key": access_key,
                        "base_url": "https://custom.example.test/mail",
                        "code_url": "https://custom.example.test/mail/api/v1/verification-code",
                    },
                }
            ],
        )
        session.commit()
        account_id = int(model.id or 0)

    directory = client.get(
        "/api/workbenches/accounts?codex_status=not_run&page_size=50"
    )
    assert directory.status_code == 200
    item = next(row for row in directory.json()["items"] if row["id"] == account_id)
    assert item["latest_codex"]["status"] == "not_run"
    assert item["has_token"] is False
    assert item["mailbox_source"] == "icloud"
    assert item["mailbox_exportable"] is True
    assert access_key not in directory.text

    single = client.get(f"/api/workbenches/accounts/{account_id}/export-line")
    assert single.status_code == 200
    assert single.json()["source"] == "icloud"
    assert single.json()["field_count"] == 3
    assert single.json()["line"] == expected_line

    second_email = "unpicked-export-2@icloud.com"
    second_key = "ICLOUD_PICKUP_KEY_456"
    second_line = (
        f"{second_email}---{second_key}---https://mail.98104.cn/pickup"
    )
    with Session(engine) as session:
        second_model = AccountModel(platform="chatgpt", email=second_email, password="")
        session.add(second_model)
        session.commit()
        session.refresh(second_model)
        patch_account_graph(
            session,
            second_model,
            summary_updates={"codex_oauth": {"status": "not_run"}},
            provider_accounts=[
                {
                    "provider_type": "mailbox",
                    "provider_name": "icloud",
                    "login_identifier": second_email,
                    "credentials": {"access_key": second_key},
                }
            ],
        )
        session.commit()
        second_id = int(second_model.id or 0)

    batch = client.post(
        "/api/workbenches/accounts/icloud-export",
        json={"ids": [account_id, second_id]},
    )
    assert batch.status_code == 200
    assert "icloud-mailboxes-" in batch.headers["content-disposition"]
    assert batch.text == f"{expected_line}\r\n{second_line}\r\n"
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        codex = overview.get_summary()["codex_oauth"]
    assert codex["exported_count"] == 1
    assert codex["export_format"] == "icloud_mailbox_txt"


def test_icloud_account_with_2fa_exports_password_totp_key_pickup(client):
    email = "twofa-icloud@icloud.com"
    password = "PASS_WORD_2FA"
    totp_secret = "TOTP_SECRET_2FA"
    access_key = "ICLOUD_KEY_2FA"
    expected_line = (
        f"{email}---{password}---{totp_secret}---{access_key}"
        "---https://custom.example.test/mail/pickup"
    )
    with Session(engine) as session:
        model = AccountModel(platform="chatgpt", email=email, password=password)
        session.add(model)
        session.commit()
        session.refresh(model)
        patch_account_graph(
            session,
            model,
            summary_updates={"codex_oauth": {"status": "not_run"}},
            credential_updates={"totp_secret": totp_secret},
            provider_accounts=[
                {
                    "provider_type": "mailbox",
                    "provider_name": "icloud",
                    "login_identifier": email,
                    "credentials": {
                        "access_key": access_key,
                        "base_url": "https://custom.example.test/mail",
                        "code_url": "https://custom.example.test/mail/api/v1/verification-code",
                    },
                }
            ],
        )
        session.commit()
        account_id = int(model.id or 0)

    single = client.get(f"/api/workbenches/accounts/{account_id}/export-line")
    assert single.status_code == 200
    assert single.json()["source"] == "icloud"
    assert single.json()["field_count"] == 5
    assert single.json()["line"] == expected_line

    batch = client.post(
        "/api/workbenches/accounts/icloud-export",
        json={"ids": [account_id]},
    )
    assert batch.status_code == 200
    assert "icloud-mailboxes-" in batch.headers["content-disposition"]
    assert batch.text == f"{expected_line}\r\n"


@pytest.mark.parametrize(
    "body",
    [
        {"text": "secret@example.com----SECRET_PASSWORD----SECRET_CLIENT----SECRET_REFRESH"},
        ["secret@example.com----SECRET_PASSWORD----SECRET_CLIENT----SECRET_REFRESH"],
        {"source": "outlook", "text": "secret@example.com----SECRET_PASSWORD", "as_registered": "maybe"},
    ],
)
def test_email_import_validation_never_echoes_request_material(client, body):
    response = client.post("/api/account-tools/email-import", json=body)

    assert response.status_code == 400
    for secret in ("secret@example.com", "SECRET_PASSWORD", "SECRET_CLIENT", "SECRET_REFRESH"):
        assert secret not in response.text


def test_email_import_parses_string_false_as_false(client):
    response = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "generic_api",
            "text": "bool-false@example.com----https://mail.example.test/code",
            "as_registered": "false",
        },
    )

    assert response.status_code == 200
    assert response.json()["as_registered"] is False
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel).where(AccountModel.email == "bool-false@example.com")
        ).one()
    assert model.platform == "mailbox"


def test_email_pool_api_only_returns_available_rows(client):
    available = "available-only@example.com----PW----CLIENT----REFRESH"
    used = "used-hidden@example.com----PW----CLIENT----REFRESH"
    assert client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": available, "as_registered": False},
    ).status_code == 200
    assert client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": used, "as_registered": True},
    ).status_code == 200

    response = client.get(
        "/api/account-tools/email-pool?source=all&status_filter=available&limit=500"
    )

    assert response.status_code == 200
    body = response.json()
    emails = {item["email"] for item in body["items"]}
    assert "available-only@example.com" in emails
    assert "used-hidden@example.com" not in emails
    assert all(item["status"] == "available" for item in body["items"])
    assert body["summary"]["available"] >= 1


def test_email_pool_status_can_filter_and_restore_mailbox(client):
    email = "recoverable-pool@example.com"
    imported = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "outlook",
            "text": f"{email}----PW----CLIENT----REFRESH",
            "as_registered": False,
        },
    )
    assert imported.status_code == 200

    failed = client.post(
        "/api/account-tools/email-pool/status",
        json={"email": email, "source": "outlook", "status": "failed"},
    )
    assert failed.status_code == 200
    failed_rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=failed&limit=500"
    ).json()["items"]
    assert email in {item["email"] for item in failed_rows}

    restored = client.post(
        "/api/account-tools/email-pool/status",
        json={"email": email, "source": "outlook", "status": "available"},
    )
    assert restored.status_code == 200
    available_rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    assert email in {item["email"] for item in available_rows}
    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
    assert graph["lifecycle_status"] == "available"
    assert graph["provider_resources"][0]["metadata"]["status"] == "available"


def test_email_pool_status_can_update_selected_mailboxes(client):
    outlook_email = "bulk-status-outlook@example.com"
    generic_email = "bulk-status-generic@example.com"
    assert client.post(
        "/api/account-tools/email-import",
        json={
            "source": "outlook",
            "text": f"{outlook_email}----PW----CLIENT----REFRESH",
            "as_registered": False,
        },
    ).status_code == 200
    assert client.post(
        "/api/account-tools/email-import",
        json={
            "source": "generic_api",
            "text": f"{generic_email}----https://mail.example.test/code",
            "as_registered": False,
        },
    ).status_code == 200

    rows = client.get(
        "/api/account-tools/email-pool?source=all&status_filter=available&limit=500"
    ).json()["items"]
    targets = [
        item for item in rows
        if item["email"] in {outlook_email, generic_email}
    ]
    assert {item["source"] for item in targets} == {"outlook", "generic_api"}

    updated = client.post(
        "/api/account-tools/email-pool/status",
        json={
            "status": "disabled",
            "items": [
                {"id": item["id"], "source": item["source"], "email": item["email"]}
                for item in targets
            ],
        },
    )

    assert updated.status_code == 200
    assert updated.json()["updated_count"] == 2
    disabled_rows = client.get(
        "/api/account-tools/email-pool?source=all&status_filter=disabled&limit=500"
    ).json()["items"]
    assert {item["email"] for item in disabled_rows} >= {outlook_email, generic_email}
    with Session(engine) as session:
        models = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email.in_([outlook_email, generic_email]))
        ).all()
        graphs = load_account_graphs(session, [int(model.id or 0) for model in models])
    assert {graphs[int(model.id or 0)]["lifecycle_status"] for model in models} == {"disabled"}


def test_email_pool_bulk_status_rejects_stale_identity_atomically(client):
    emails = [
        "bulk-stale-one@example.com",
        "bulk-stale-two@example.com",
    ]
    for email in emails:
        assert client.post(
            "/api/account-tools/email-import",
            json={
                "source": "outlook",
                "text": f"{email}----PW----CLIENT----REFRESH",
                "as_registered": False,
            },
        ).status_code == 200
    rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    targets = [item for item in rows if item["email"] in set(emails)]
    assert len(targets) == 2

    rejected = client.post(
        "/api/account-tools/email-pool/status",
        json={
            "status": "failed",
            "items": [
                {"id": targets[0]["id"], "source": "outlook", "email": targets[0]["email"]},
                {"id": int(targets[1]["id"]) + 1_000_000, "source": "outlook", "email": targets[1]["email"]},
            ],
        },
    )

    assert rejected.status_code == 400
    available_rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    failed_rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=failed&limit=500"
    ).json()["items"]
    assert set(emails) <= {item["email"] for item in available_rows}
    assert not set(emails) & {item["email"] for item in failed_rows}


def test_email_pool_delete_removes_exact_mailbox_and_mirror(client):
    email = "delete-exact-pool@example.com"
    imported = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "outlook",
            "text": f"{email}----PW----CLIENT----REFRESH",
            "as_registered": False,
        },
    )
    assert imported.status_code == 200
    rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    target = next(item for item in rows if item["email"] == email)

    deleted = client.post(
        "/api/account-tools/email-pool/delete",
        json={"items": [{
            "id": target["id"],
            "source": target["source"],
            "email": target["email"],
        }]},
    )

    assert deleted.status_code == 200
    assert deleted.json()["deleted_count"] == 1
    assert deleted.json()["mirror_deleted_count"] == 1
    remaining = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=&limit=500"
    ).json()["items"]
    assert email not in {item["email"] for item in remaining}
    with Session(engine) as session:
        mirrors = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).all()
    assert mirrors == []


def test_email_pool_delete_preserves_registered_chatgpt_account(client):
    email = "delete-pool-keep-chatgpt@example.com"
    imported = client.post(
        "/api/account-tools/email-import",
        json={
            "source": "generic_api",
            "text": f"{email}----https://mail.example.test/code",
            "as_registered": False,
        },
    )
    assert imported.status_code == 200
    chatgpt_id = _make_codex_account(email)
    rows = client.get(
        "/api/account-tools/email-pool?source=generic_api&status_filter=available&limit=500"
    ).json()["items"]
    target = next(item for item in rows if item["email"] == email)

    deleted = client.post(
        "/api/account-tools/email-pool/delete",
        json={"items": [target]},
    )

    assert deleted.status_code == 200
    with Session(engine) as session:
        preserved = session.get(AccountModel, chatgpt_id)
        mailbox_rows = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).all()
    assert preserved is not None
    assert preserved.platform == "chatgpt"
    assert mailbox_rows == []


def test_email_pool_delete_rejects_stale_identity_without_deleting(client):
    email = "delete-stale-pool@example.com"
    assert client.post(
        "/api/account-tools/email-import",
        json={
            "source": "outlook",
            "text": f"{email}----PW----CLIENT----REFRESH",
            "as_registered": False,
        },
    ).status_code == 200
    rows = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    target = next(item for item in rows if item["email"] == email)

    rejected = client.post(
        "/api/account-tools/email-pool/delete",
        json={"items": [{**target, "id": int(target["id"]) + 1_000_000}]},
    )

    assert rejected.status_code == 400
    remaining = client.get(
        "/api/account-tools/email-pool?source=outlook&status_filter=available&limit=500"
    ).json()["items"]
    assert email in {item["email"] for item in remaining}


def test_email_import_worker_does_not_block_health_requests(client, monkeypatch):
    def slow_import(_payload):
        time.sleep(1.0)
        return {
            "ok": True,
            "source": "outlook",
            "as_registered": False,
            "parsed": 1,
            "inserted": 1,
            "updated": 0,
            "skipped": 0,
            "errors": [],
        }

    monkeypatch.setattr("api.account_tools.service.import_email_materials", slow_import)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(
            client.post,
            "/api/account-tools/email-import",
            json={
                "source": "outlook",
                "text": "threadpool@example.com----PW----CLIENT----REFRESH",
            },
        )
        time.sleep(0.1)
        started = time.monotonic()
        health = client.get("/api/health")
        elapsed = time.monotonic() - started
        imported = pending.result(timeout=3)

    assert health.status_code == 200
    assert imported.status_code == 200
    assert elapsed < 0.7


def test_email_import_deduplicates_and_updates_without_echoing_credentials(client):
    first = "update@example.com----PW----CLIENT----REFRESH_ONE"
    created = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": f"{first}\n{first}", "as_registered": False},
    )
    assert created.status_code == 200
    assert created.json()["inserted"] == 1
    assert created.json()["skipped"] == 1

    unchanged = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": first, "as_registered": False},
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["updated"] == 0
    assert unchanged.json()["skipped"] == 1

    changed_line = "update@example.com----PW----CLIENT----REFRESH_TWO"
    changed = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": changed_line, "as_registered": False},
    )
    assert changed.status_code == 200
    assert changed.json()["updated"] == 1
    assert "REFRESH_TWO" not in changed.text
    with Session(engine) as session:
        model = session.exec(select(AccountModel).where(AccountModel.email == "update@example.com")).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
    assert graph["provider_accounts"][0]["credentials"]["refresh_token"] == "REFRESH_TWO"


@pytest.mark.parametrize("source", ["outlook", "generic_api"])
def test_registered_email_reimport_updates_legacy_runtime_credentials(client, source):
    email = f"legacy-update-{source}@example.com"
    if source == "outlook":
        first = f"{email}----PW_ONE----CLIENT_ONE----REFRESH_ONE----AT_ONE----TOTP_ONE"
        second = f"{email}----PW_TWO----CLIENT_TWO----REFRESH_TWO----AT_TWO----TOTP_TWO"
    else:
        first = f"{email}----https://mail.example.test/one----AT_ONE----TOTP_ONE"
        second = f"{email}----https://mail.example.test/two----AT_TWO----TOTP_TWO"

    created = client.post(
        "/api/account-tools/email-import",
        json={"source": source, "text": first, "as_registered": True},
    )
    changed = client.post(
        "/api/account-tools/email-import",
        json={"source": source, "text": second, "as_registered": True},
    )

    assert created.status_code == 200
    assert changed.status_code == 200
    assert changed.json()["updated"] == 1
    assert "AT_TWO" not in changed.text
    assert "TOTP_TWO" not in changed.text
    rows = _legacy_email_rows(email)
    registered = next(item for item in rows if item.get("email_source") == source)
    assert registered["access_token"] == "AT_TWO"
    assert registered["totp_secret"] == "TOTP_TWO"
    if source == "outlook":
        pool = next(item for item in rows if item.get("status") == "used")
        assert registered["password"] == "PW_TWO"
        assert registered["client_id"] == "CLIENT_TWO"
        assert registered["refresh_token"] == "REFRESH_TWO"
        assert pool["password"] == "PW_TWO"
        assert pool["client_id"] == "CLIENT_TWO"
        assert pool["refresh_token"] == "REFRESH_TWO"
        assert pool["access_token"] == "AT_TWO"
        assert pool["totp_secret"] == "TOTP_TWO"
    else:
        pool = next(item for item in rows if item.get("status") == "used")
        assert pool["code_url"] == "https://mail.example.test/two"
        assert pool["access_token"] == "AT_TWO"
        assert pool["totp_secret"] == "TOTP_TWO"


def test_email_import_false_then_true_marks_existing_mailbox_graph_used(client):
    email = "mode-false-true@example.com"
    line = f"{email}----PW----CLIENT----REFRESH----AT----TOTP"
    pool_response = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": line, "as_registered": False},
    )
    registered_response = client.post(
        "/api/account-tools/email-import",
        json={"source": "outlook", "text": line, "as_registered": True},
    )

    assert pool_response.status_code == 200
    assert registered_response.status_code == 200
    with Session(engine) as session:
        models = session.exec(select(AccountModel).where(AccountModel.email == email)).all()
        by_platform = {model.platform: model for model in models}
        graphs = load_account_graphs(
            session,
            [int(model.id or 0) for model in models],
        )
    mailbox_graph = graphs[int(by_platform["mailbox"].id or 0)]
    chatgpt_graph = graphs[int(by_platform["chatgpt"].id or 0)]
    assert mailbox_graph["lifecycle_status"] == "used"
    assert mailbox_graph["overview"]["mailbox_status"] == "used"
    assert mailbox_graph["provider_resources"][0]["metadata"]["status"] == "used"
    assert chatgpt_graph["lifecycle_status"] == "registered"
    assert chatgpt_graph["provider_resources"][0]["metadata"]["status"] == "used"
    legacy_pool = next(item for item in _legacy_email_rows(email) if item.get("status") == "used")
    assert legacy_pool["registered_account_id"]


def test_email_import_true_then_false_keeps_pool_used_and_updates_both_graphs(client):
    email = "mode-true-false@example.com"
    first = f"{email}----https://mail.example.test/first----AT_ONE----TOTP_ONE"
    second = f"{email}----https://mail.example.test/second----AT_TWO----TOTP_TWO"
    registered_response = client.post(
        "/api/account-tools/email-import",
        json={"source": "generic_api", "text": first, "as_registered": True},
    )
    pool_response = client.post(
        "/api/account-tools/email-import",
        json={"source": "generic_api", "text": second, "as_registered": False},
    )

    assert registered_response.status_code == 200
    assert pool_response.status_code == 200
    with Session(engine) as session:
        models = session.exec(select(AccountModel).where(AccountModel.email == email)).all()
        by_platform = {model.platform: model for model in models}
        graphs = load_account_graphs(
            session,
            [int(model.id or 0) for model in models],
        )
    mailbox_graph = graphs[int(by_platform["mailbox"].id or 0)]
    chatgpt_graph = graphs[int(by_platform["chatgpt"].id or 0)]
    assert mailbox_graph["lifecycle_status"] == "used"
    assert mailbox_graph["provider_resources"][0]["metadata"]["status"] == "used"
    assert chatgpt_graph["provider_accounts"][0]["credentials"]["code_url"] == (
        "https://mail.example.test/second"
    )
    legacy_pool = next(item for item in _legacy_email_rows(email) if item.get("status") == "used")
    assert legacy_pool["code_url"] == "https://mail.example.test/second"
    assert legacy_pool["access_token"] == "AT_TWO"
    assert legacy_pool["totp_secret"] == "TOTP_TWO"


@pytest.mark.parametrize("preserved_status", ["used", "failed"])
def test_pool_reimport_preserves_non_available_status_in_main_and_legacy(
    client,
    preserved_status,
):
    email = f"preserve-{preserved_status}@example.com"
    first = f"{email}----https://mail.example.test/first"
    second = f"{email}----https://mail.example.test/second"
    created = client.post(
        "/api/account-tools/email-import",
        json={"source": "generic_api", "text": first, "as_registered": False},
    )
    assert created.status_code == 200

    with Session(engine) as session:
        model = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == "mailbox")
            .where(AccountModel.email == email)
        ).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
        resource = dict(graph["provider_resources"][0])
        resource["metadata"] = {**dict(resource.get("metadata") or {}), "status": preserved_status}
        patch_account_graph(
            session,
            model,
            lifecycle_status=preserved_status,
            summary_updates={"mailbox_status": preserved_status},
            provider_resources=[resource],
        )
        session.commit()
    _set_legacy_pool_status(email, preserved_status)

    changed = client.post(
        "/api/account-tools/email-import",
        json={"source": "generic_api", "text": second, "as_registered": False},
    )

    assert changed.status_code == 200
    with Session(engine) as session:
        model = session.exec(select(AccountModel).where(AccountModel.email == email)).one()
        graph = load_account_graphs(session, [int(model.id or 0)])[int(model.id or 0)]
    assert graph["lifecycle_status"] == preserved_status
    assert graph["overview"]["mailbox_status"] == preserved_status
    assert graph["provider_resources"][0]["metadata"]["status"] == preserved_status
    legacy_pool = next(item for item in _legacy_email_rows(email) if item.get("status"))
    assert legacy_pool["status"] == preserved_status
    assert legacy_pool["code_url"] == "https://mail.example.test/second"
    runtime = Path(os.environ["APP_DATA_DIR"]) / "legacy" / "turb-gpt-free-register"
    assert all(email not in path.read_text(encoding="utf-8") for path in runtime.glob("*.txt"))


def test_codex_json_export_uses_legacy_bundle_and_marks_only_complete_success(client):
    succeeded_id = _make_codex_account("json-ok@example.com")
    incomplete_id = _make_codex_account("json-incomplete@example.com", complete=False)
    failed_id = _make_codex_account("json-failed@example.com", status="failed")

    response = client.post(
        "/api/workbenches/accounts/codex-export",
        json={
            "format": "json",
            "ids": [succeeded_id, incomplete_id, failed_id],
        },
    )

    assert response.status_code == 200
    assert "codex-bulk-" in response.headers["content-disposition"]
    document = response.json()
    assert document["count"] == 1
    assert document["errors"] == []
    assert document["credentials"][0]["filename"] == "codex-json-ok@example.com.json"
    assert document["credentials"][0]["data"]["email"] == "json-ok@example.com"
    with Session(engine) as session:
        succeeded = session.get(AccountOverviewModel, succeeded_id)
        incomplete = session.get(AccountOverviewModel, incomplete_id)
        failed = session.get(AccountOverviewModel, failed_id)
    assert succeeded is not None
    assert succeeded.get_summary()["codex_oauth"]["exported_count"] == 1
    assert succeeded.get_summary()["codex_oauth"]["export_format"] == "json"
    assert not (incomplete.get_summary().get("codex_oauth") or {}).get("exported_count")
    assert not (failed.get_summary().get("codex_oauth") or {}).get("exported_count")


def test_codex_export_status_filter_distinguishes_exported_and_unexported(client):
    exported_id = _make_codex_account("already-exported@example.com")
    unexported_id = _make_codex_account("not-exported@example.com")
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, exported_id)
        assert overview is not None
        summary = overview.get_summary()
        codex = dict(summary.get("codex_oauth") or {})
        codex["exported_count"] = 2
        codex["exported_at"] = "2026-07-26T00:00:00Z"
        summary["codex_oauth"] = codex
        overview.set_summary(summary)
        session.add(overview)
        session.commit()

    exported = client.get(
        "/api/workbenches/accounts?codex_status=succeeded&codex_export_status=exported&page_size=50"
    )
    unexported = client.get(
        "/api/workbenches/accounts?codex_status=succeeded&codex_export_status=unexported&page_size=50"
    )

    assert exported.status_code == 200
    assert unexported.status_code == 200
    assert exported_id in {item["id"] for item in exported.json()["items"]}
    assert unexported_id not in {item["id"] for item in exported.json()["items"]}
    assert unexported_id in {item["id"] for item in unexported.json()["items"]}
    assert exported_id not in {item["id"] for item in unexported.json()["items"]}
    assert exported.json()["summary"]["codex_exported"] >= 1
    assert exported.json()["summary"]["codex_unexported"] >= 1


def test_export_status_filter_uses_export_history_for_all_account_states(client):
    exported_id = _make_codex_account("historically-exported@example.com", status="failed")
    unexported_id = _make_codex_account("never-exported@example.com", status="not_run")
    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, exported_id)
        assert overview is not None
        summary = overview.get_summary()
        codex = dict(summary.get("codex_oauth") or {})
        codex["exported_count"] = 1
        codex["exported_at"] = "2026-07-26T00:00:00Z"
        summary["codex_oauth"] = codex
        overview.set_summary(summary)
        session.add(overview)
        session.commit()

    exported = client.get(
        "/api/workbenches/accounts?codex_export_status=exported&page_size=50"
    )
    unexported = client.get(
        "/api/workbenches/accounts?codex_export_status=unexported&page_size=50"
    )

    assert exported.status_code == 200
    assert unexported.status_code == 200
    exported_item = next(item for item in exported.json()["items"] if item["id"] == exported_id)
    assert exported_item["latest_codex"]["export_status"] == "exported"
    assert unexported_id in {item["id"] for item in unexported.json()["items"]}
    assert exported_id not in {item["id"] for item in unexported.json()["items"]}
    assert exported.json()["summary"]["exported"] >= 1
    assert exported.json()["summary"]["unexported"] >= 1


def test_manual_export_confirmation_marks_failed_account_and_is_idempotent(client):
    account_id = _make_codex_account("manual-failed-export@example.com", status="failed")

    first = client.post(
        f"/api/workbenches/accounts/{account_id}/export-confirmation"
    )
    second = client.post(
        f"/api/workbenches/accounts/{account_id}/export-confirmation"
    )

    assert first.status_code == 200
    assert first.json()["exported"] is True
    assert first.json()["already_exported"] is False
    assert first.json()["exported_count"] == 1
    assert first.json()["export_format"] == "manual_mailbox_line"
    assert second.status_code == 200
    assert second.json()["already_exported"] is True
    assert second.json()["exported_count"] == 1

    exported = client.get(
        "/api/workbenches/accounts?codex_export_status=exported&page_size=50"
    )
    unexported = client.get(
        "/api/workbenches/accounts?codex_export_status=unexported&page_size=50"
    )
    assert account_id in {item["id"] for item in exported.json()["items"]}
    exported_item = next(
        item for item in exported.json()["items"] if item["id"] == account_id
    )
    assert exported_item["latest_codex"]["status"] == "failed"
    assert exported_item["latest_codex"]["export_status"] == "exported"
    assert account_id not in {item["id"] for item in unexported.json()["items"]}

    with Session(engine) as session:
        overview = session.get(AccountOverviewModel, account_id)
        assert overview is not None
        codex = overview.get_summary()["codex_oauth"]
    assert codex["exported_count"] == 1
    assert codex["manual_export_confirmed"] is True
    assert codex["manual_export_confirmed_at"]


@pytest.mark.parametrize("export_format", ["cpa", "sub2api"])
def test_codex_cpa_and_sub2api_exports_use_source_compatible_batch_formats(
    client,
    export_format,
):
    succeeded_id = _make_codex_account(f"{export_format}-ok@example.com")
    failed_id = _make_codex_account(f"{export_format}-failed@example.com", status="failed")

    response = client.post(
        "/api/workbenches/accounts/codex-export",
        json={"format": export_format, "ids": [succeeded_id, failed_id]},
    )

    assert response.status_code == 200
    if export_format == "cpa":
        assert "codex-cpa-" in response.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.namelist() == ["codex-cpa-ok@example.com.json"]
            payload = json.loads(archive.read(archive.namelist()[0]))
            assert payload["email"] == "cpa-ok@example.com"
    else:
        assert "sub2api-" in response.headers["content-disposition"]
        payload = response.json()
        assert [item["credentials"]["email"] for item in payload["accounts"]] == [
            "sub2api-ok@example.com"
        ]
        assert payload["accounts"][0]["credentials"]["refresh_token"] == (
            "refresh-acct-sub2api-ok"
        )
        assert payload["accounts"][0]["credentials"]["id_token"]
    with Session(engine) as session:
        succeeded = session.get(AccountOverviewModel, succeeded_id)
        failed = session.get(AccountOverviewModel, failed_id)
    assert succeeded.get_summary()["codex_oauth"]["export_format"] == export_format
    assert succeeded.get_summary()["codex_oauth"]["exported_count"] == 1
    assert not (failed.get_summary().get("codex_oauth") or {}).get("exported_count")
