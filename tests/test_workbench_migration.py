import json

from sqlmodel import Session, select

from core.db import AccountModel, AccountOverviewModel, engine
from scripts.migrate_turb_gpt_free_register import _import_codex_credentials, _normalize_pix_proxy_pool


def test_pix_proxy_migration_uses_the_http_contract_and_preserves_order():
    source = "\n".join(
        [
            "socks5h://user:pass@br-one.example:1080",
            "http://user:pass@br-two.example:8080",
            "socks5h://user:pass@br-one.example:1080",
        ]
    )

    assert _normalize_pix_proxy_pool(source).splitlines() == [
        "http://user:pass@br-one.example:1080",
        "http://user:pass@br-two.example:8080",
    ]


def test_codex_credentials_and_export_state_are_migrated(tmp_path):
    codex_dir = tmp_path / "codex_accounts"
    codex_dir.mkdir()
    filename = "codex-migrated@example.com-plus.json"
    (codex_dir / filename).write_text(
        json.dumps(
            {
                "email": "migrated@example.com",
                "access_token": "access-token",
                "refresh_token": "refresh-token",
                "id_token": "id-token",
                "account_id": "account-id",
                "last_refresh": "2026-07-25T08:00:00Z",
                "expired": "2026-08-25T08:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "codex_导出状态.json").write_text(
        json.dumps({filename: {"exported_count": 3, "exported_at": "2026-07-25T09:00:00Z"}}),
        encoding="utf-8",
    )

    result = _import_codex_credentials(tmp_path)

    assert result == {"imported": 1, "created_accounts": 1, "skipped": 0, "total": 1}
    with Session(engine) as session:
        account = session.exec(
            select(AccountModel).where(AccountModel.email == "migrated@example.com")
        ).one()
        overview = session.get(AccountOverviewModel, int(account.id or 0))
    assert overview.codex_status == "succeeded"
    assert overview.get_summary()["codex_oauth"]["exported_count"] == 3
