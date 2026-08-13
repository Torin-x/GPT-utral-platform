"""Import the legacy turb-gpt-free-register data into the modular workbench."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from dotenv import dotenv_values


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _app_data_dir(value: str = "") -> Path:
    return Path(
        value
        or os.getenv("APP_DATA_DIR")
        or (ROOT / "data")
    ).expanduser().resolve()


def _load_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _normalize_pix_proxy_pool(value: str) -> str:
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in str(value or "").splitlines():
        proxy = raw.strip()
        if not proxy or proxy.startswith("#"):
            continue
        if proxy.lower().startswith(("socks5://", "socks5h://")):
            proxy = f"http://{proxy.split('://', 1)[1]}"
        if proxy in seen:
            continue
        seen.add(proxy)
        normalized.append(proxy)
    return "\n".join(normalized)


def _stage_runtime_files(
    source: Path,
    target: Path,
    *,
    refresh_config: bool = False,
) -> list[str]:
    target.mkdir(parents=True, exist_ok=True)
    names = (
        ".env",
        "用于注册的邮箱.json",
        "用于注册的邮箱.txt",
        "用于注册的API邮箱.json",
        "用于注册的API邮箱.txt",
        "用于注册的域名邮箱.json",
        "注册代理状态.json",
        "sms_country_weights.json",
    )
    copied: list[str] = []
    for name in names:
        src = source / name
        if not src.is_file():
            continue
        destination = target / name
        if destination.exists() and not (refresh_config and name in {".env", "sms_country_weights.json"}):
            continue
        shutil.copy2(src, destination)
        copied.append(name)
    return copied


def _migrate_profiles(
    source: Path,
    pix_source: Path | None = None,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    from infrastructure.config_repository import ConfigRepository
    from infrastructure.workbenches_repository import WorkbenchesRepository
    from workbenches.proxy_config import canonical_upi_config

    source_config = _load_json(source / "PIX自动化配置.json", {})
    if not isinstance(source_config, dict):
        source_config = {}
    source_env = dotenv_values(source / ".env") if (source / ".env").is_file() else {}
    api_payment = {
        "enabled": bool(str(source_config.get("foarge_credential") or "").strip()),
        "auth_mode": source_config.get("foarge_auth_mode") or "",
        "credential": source_config.get("foarge_credential") or "",
        "markup_cny": source_config.get("foarge_markup_cny") or 0,
        "poll_interval": source_config.get("foarge_poll_interval") or 10,
        "queue_timeout": source_config.get("foarge_queue_timeout") or 1800,
        "payment_timeout": source_config.get("foarge_payment_timeout") or 1800,
        "plus_verify_timeout": source_config.get("foarge_plus_verify_timeout") or 90,
        "plus_verify_interval": source_config.get("foarge_plus_verify_interval") or 5,
    }
    workbench_source_config = dict(source_config)
    workbench_source_config.pop("local_proxy", None)
    workbench_source_config.pop("upi_local_proxy", None)
    upi_config = canonical_upi_config(
        {
            **workbench_source_config,
            "registration_proxy_pool": str(source_env.get("PROXY_POOL") or "").strip(),
            "api_payment": api_payment,
            "concurrency": source_config.get("upi_max_workers") or 1,
            "codex_followup": {
                "enabled": bool(source_config.get("auto_codex", True)),
                "browser_mode": "legacy_cloak",
                "bit_profile_id": "",
                "concurrency": 1,
            },
        }
    )
    pix_proxy_pool = str(source_config.get("proxy_pool") or "").strip()
    if not pix_proxy_pool and pix_source is not None:
        pix_proxy_file = pix_source / "secrets" / "br_proxies.txt"
        if pix_proxy_file.is_file():
            pix_proxy_pool = pix_proxy_file.read_text(encoding="utf-8").strip()
    pix_config = {
        "pix_proxy_pool": _normalize_pix_proxy_pool(pix_proxy_pool),
        "extraction_cdks": source_config.get("extraction_cdks") or [],
        "pix_extract_mode": "cdk_api" if source_config.get("extraction_cdks") else "local",
    }
    register_config = {
        "registration_proxy_pool": str(source_env.get("PROXY_POOL") or "").strip(),
        "count": 1,
        "concurrency": 1,
        "headless": True,
        "low_traffic": True,
        "static_cache": True,
        "max_retries": 2,
    }
    repository = WorkbenchesRepository()
    def save_or_keep(module_key: str, incoming: dict[str, Any]) -> dict[str, Any]:
        current = repository.get_profile(module_key)
        if current is None:
            return repository.save_profile(module_key, incoming)
        if not refresh:
            return current
        return repository.save_profile(
            module_key,
            incoming,
            expected_revision=int(current.get("revision") or 0),
        )

    upi_profile = save_or_keep("upi", upi_config)
    pix_profile = save_or_keep("pix", pix_config)
    register_profile = save_or_keep("register", register_config)
    from workbenches.proxy_allocator import import_legacy_upi_cursors

    proxy_cursors = import_legacy_upi_cursors(int(upi_profile["id"]), source_config)
    local_proxy = str(source_config.get("upi_local_proxy") or source_config.get("local_proxy") or "").strip()
    current_global = ConfigRepository().get_flat()
    if local_proxy and not str(current_global.get("global_local_proxy_url") or "").strip():
        ConfigRepository().update_flat({"global_local_proxy_url": local_proxy})
    upi_profile["proxy_cursors"] = proxy_cursors
    return {"upi": upi_profile, "pix": pix_profile, "register": register_profile}


def _import_accounts(source: Path) -> dict[str, int]:
    from core.base_platform import Account, AccountStatus
    from core.db import save_account

    rows = _load_json(source / "注册成功的邮箱.json", [])
    if not isinstance(rows, list):
        rows = []
    imported = 0
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        email = str(row.get("email") or "").strip()
        token = str(row.get("access_token") or "").strip()
        if not email or not token:
            skipped += 1
            continue
        try:
            extra = json.loads(str(row.get("extra_json") or "{}"))
        except Exception:
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        plan_type = str(row.get("plan_type") or "").strip().lower()
        token_invalid = "access token" in str(
            row.get("subscription_check_error") or ""
        ).lower() and "失效" in str(row.get("subscription_check_error") or "")
        checked_at = next(
            (
                str(value).strip()
                for value in (
                    row.get("plan_checked_at"),
                    row.get("subscription_checked_at"),
                    row.get("subscription_verified_at"),
                    row.get("updated_at"),
                )
                if str(value or "").strip()
            ),
            "",
        )
        overview = dict(extra.get("account_overview") or {})
        overview.update(
            {
                "valid": not token_invalid,
                "plan_state": (
                    "subscribed" if plan_type == "plus" else "free" if plan_type == "free" else "unknown"
                ),
                "plan_name": "Plus" if plan_type == "plus" else "Free" if plan_type == "free" else "",
                "checked_at": checked_at or None,
                "plan_expires_at": row.get("plan_expires_at") or None,
                "subscription_active": row.get("subscription_active"),
                "subscription_checked_at": row.get("subscription_checked_at") or None,
                "plan_checked_at": row.get("plan_checked_at") or None,
                "plan_check_source": row.get("plan_check_source") or "legacy_migration",
                "remote_email": email,
            }
        )
        extra["account_overview"] = overview
        extra.update(
            {
                "access_token": token,
                "refresh_token": row.get("refresh_token") or "",
                "totp_secret": row.get("totp_secret") or "",
                "device_id": row.get("device_id") or "",
                "email_source": row.get("email_source") or "",
                "proxy_used": row.get("proxy_used") or "",
                "plan_type": plan_type,
                "legacy_source_id": row.get("id"),
                "legacy_created_at": row.get("created_at") or "",
                "legacy_updated_at": row.get("updated_at") or "",
            }
        )
        save_account(
            Account(
                platform="chatgpt",
                email=email,
                password=str(row.get("password") or ""),
                user_id=str(row.get("user_id") or ""),
                token=token,
                status=(
                    AccountStatus.INVALID
                    if token_invalid
                    else AccountStatus.SUBSCRIBED
                    if plan_type == "plus"
                    else AccountStatus.REGISTERED
                ),
                extra=extra,
            )
        )
        imported += 1
    return {"imported": imported, "skipped": skipped, "total": len(rows)}


def _sync_runtime_email_pools(
    source: Path,
    *,
    refresh_statuses: bool = False,
) -> dict[str, Any]:
    """Incrementally append source mailbox rows while preserving runtime edits."""
    from services.legacy_engine_bridge import legacy_engine_bridge

    pool_files = {
        "outlook": "\u7528\u4e8e\u6ce8\u518c\u7684\u90ae\u7bb1.json",
        "generic_api": "\u7528\u4e8e\u6ce8\u518c\u7684API\u90ae\u7bb1.json",
    }
    report: dict[str, Any] = {}
    for source_name, filename in pool_files.items():
        rows = _load_json(source / filename, [])
        records = [dict(item) for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []
        if not records:
            report[source_name] = {"total": 0, "missing": 0, "inserted": 0, "updated": 0}
            continue
        before = legacy_engine_bridge.run(
            "email.pool-list",
            run_item_id=0,
            input_data={"source": source_name, "status": "", "limit": 5000},
            config={},
            timeout=60,
        )
        existing = {
            str(item.get("email") or "").strip().casefold()
            for item in before.get("items") or []
            if isinstance(item, dict)
        }
        missing = [
            item
            for item in records
            if str(item.get("email") or "").strip().casefold() not in existing
        ]
        imported = legacy_engine_bridge.run(
            "email.import",
            run_item_id=0,
            input_data={
                "source": source_name,
                "as_registered": False,
                "records": records,
            },
            config={},
            timeout=180,
        )
        status_source = records if refresh_statuses else missing
        status_items = [
            {
                "email": item.get("email"),
                "source": source_name,
                "status": str(item.get("status") or "available").strip().lower(),
                "note": item.get("note"),
            }
            for item in status_source
            if str(item.get("email") or "").strip()
            and str(item.get("status") or "available").strip().lower()
            in {"available", "used", "failed", "disabled"}
        ]
        if status_items:
            legacy_engine_bridge.run(
                "email.pool-status",
                run_item_id=0,
                input_data={"items": status_items},
                config={},
                timeout=120,
            )
        report[source_name] = {
            "total": len(records),
            "missing": len(missing),
            "inserted": int(imported.get("inserted") or 0),
            "updated": int(imported.get("updated") or 0),
            "skipped": int(imported.get("skipped") or 0),
        }
    return report


def _sync_runtime_registered_accounts(source: Path) -> dict[str, Any]:
    """Seed the isolated legacy runtime through its own public import adapter."""
    from services.legacy_engine_bridge import legacy_engine_bridge

    rows = _load_json(source / "注册成功的邮箱.json", [])
    if not isinstance(rows, list):
        rows = []
    grouped: dict[str, list[dict[str, Any]]] = {"outlook": [], "generic_api": []}
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        source_name = str(row.get("email_source") or "").strip().lower()
        if source_name not in grouped:
            skipped += 1
            continue
        email = str(row.get("email") or "").strip()
        if not email:
            skipped += 1
            continue
        grouped[source_name].append(dict(row))

    results: dict[str, Any] = {"skipped": skipped, "total": len(rows), "sources": {}}
    for source_name, records in grouped.items():
        if not records:
            results["sources"][source_name] = {
                "inserted": 0,
                "updated": 0,
                "skipped": 0,
            }
            continue
        result = legacy_engine_bridge.run(
            "email.import",
            run_item_id=0,
            input_data={
                "source": source_name,
                "as_registered": True,
                "records": records,
            },
            config={},
            timeout=180,
        )
        results["sources"][source_name] = {
            "inserted": int(result.get("inserted") or 0),
            "updated": int(result.get("updated") or 0),
            "skipped": int(result.get("skipped") or 0),
            "registered_count": int(result.get("registered_count") or 0),
        }
    return results


def _import_codex_credentials(source: Path) -> dict[str, int]:
    from sqlmodel import Session, func, select

    from core.account_graph import patch_account_graph
    from core.db import AccountModel, AccountOverviewModel, engine

    directory = source / "codex_accounts"
    files = sorted(directory.glob("codex-*.json")) if directory.is_dir() else []
    export_state = _load_json(source / "codex_导出状态.json", {})
    if not isinstance(export_state, dict):
        export_state = {}
    imported = 0
    created = 0
    skipped = 0
    with Session(engine) as session:
        for path in files:
            credential = _load_json(path, {})
            if not isinstance(credential, dict):
                skipped += 1
                continue
            email = str(credential.get("email") or "").strip().lower()
            access_token = str(credential.get("access_token") or "").strip()
            id_token = str(credential.get("id_token") or "").strip()
            account_id = str(credential.get("account_id") or "").strip()
            if not email or not access_token or not id_token or not account_id:
                skipped += 1
                continue
            model = session.exec(
                select(AccountModel)
                .where(AccountModel.platform == "chatgpt")
                .where(func.lower(AccountModel.email) == email)
            ).first()
            if model is None:
                model = AccountModel(
                    platform="chatgpt",
                    email=email,
                    password="",
                    user_id=account_id,
                )
                session.add(model)
                session.flush()
                created += 1
            elif not str(model.user_id or "").strip():
                model.user_id = account_id
                session.add(model)

            exported = export_state.get(path.name) or {}
            if not isinstance(exported, dict):
                exported = {}
            last_refresh = str(credential.get("last_refresh") or "").strip()
            overview = session.get(AccountOverviewModel, int(model.id or 0))
            existing_codex = dict((overview.get_summary() if overview else {}).get("codex_oauth") or {})
            has_newer_runtime = bool(existing_codex.get("task_id")) and not str(
                existing_codex.get("migration_source") or ""
            ).startswith("legacy_")
            codex_summary = dict(existing_codex)
            if not has_newer_runtime:
                codex_summary.update(
                    {
                        "status": "success",
                        "finished_at": last_refresh or None,
                        "updated_at": last_refresh or None,
                        "refreshed_at": last_refresh or None,
                        "email": email,
                        "expired": str(credential.get("expired") or ""),
                        "migration_source": "legacy_codex_accounts",
                    }
                )
            codex_summary["legacy_credential_imported"] = True
            codex_summary["exported_at"] = exported.get("exported_at") or codex_summary.get("exported_at")
            codex_summary["exported_count"] = max(
                int(exported.get("exported_count") or 0),
                int(codex_summary.get("exported_count") or 0),
            )
            patch_account_graph(
                session,
                model,
                primary_token=access_token,
                summary_updates={"codex_oauth": codex_summary},
                credential_updates={
                    "access_token": access_token,
                    "refresh_token": str(credential.get("refresh_token") or ""),
                    "id_token": id_token,
                    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                    "account_id": account_id,
                    "codex_access_token": access_token,
                    "codex_refresh_token": str(credential.get("refresh_token") or ""),
                    "codex_id_token": id_token,
                    "codex_client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                    "codex_account_id": account_id,
                    "codex_expires_at": str(credential.get("expired") or ""),
                    "codex_last_refresh": last_refresh,
                },
            )
            imported += 1
        session.commit()
    return {
        "imported": imported,
        "created_accounts": created,
        "skipped": skipped,
        "total": len(files),
    }


def _import_codex_statuses(source: Path) -> dict[str, int]:
    from sqlmodel import Session, func, select

    from core.account_graph import patch_account_graph
    from core.db import AccountModel, AccountOverviewModel, engine

    rows = _load_json(source / "注册成功的邮箱.json", [])
    if not isinstance(rows, list):
        rows = []
    updated = 0
    skipped = 0
    with Session(engine) as session:
        for row in rows:
            if not isinstance(row, dict):
                skipped += 1
                continue
            email = str(row.get("email") or "").strip().lower()
            status = str(row.get("codex_status") or "").strip()
            if not email or not status:
                skipped += 1
                continue
            error = str(row.get("codex_error") or "")
            if status.lower() in {"retrying", "stopping"}:
                status = "interrupted"
                error = error or "迁移时原 Codex 补跑进程已结束"
            model = session.exec(
                select(AccountModel)
                .where(AccountModel.platform == "chatgpt")
                .where(func.lower(AccountModel.email) == email)
            ).first()
            if model is None:
                skipped += 1
                continue
            overview = session.get(AccountOverviewModel, int(model.id or 0))
            existing_codex = dict((overview.get_summary() if overview else {}).get("codex_oauth") or {})
            if existing_codex.get("task_id") and not str(
                existing_codex.get("migration_source") or ""
            ).startswith("legacy_"):
                skipped += 1
                continue
            existing_codex.update(
                {
                    "status": status,
                    "error": error,
                    "started_at": str(row.get("codex_started_at") or ""),
                    "finished_at": str(row.get("codex_finished_at") or ""),
                    "updated_at": str(row.get("codex_updated_at") or ""),
                    "migration_source": "legacy_account_status",
                }
            )
            patch_account_graph(
                session,
                model,
                summary_updates={"codex_oauth": existing_codex},
            )
            updated += 1
        session.commit()
    return {"updated": updated, "skipped": skipped, "total": len(rows)}


def _reconcile_legacy_account_overviews(source: Path) -> dict[str, int]:
    """Apply legacy plan/validity fields to every case-insensitive account match."""
    from datetime import datetime

    from sqlmodel import Session, select

    from core.db import AccountModel, AccountOverviewModel, engine

    rows = _load_json(source / "\u6ce8\u518c\u6210\u529f\u7684\u90ae\u7bb1.json", [])
    if not isinstance(rows, list):
        rows = []
    by_email = {
        str(row.get("email") or "").strip().casefold(): row
        for row in rows
        if isinstance(row, dict) and str(row.get("email") or "").strip()
    }
    updated = 0
    skipped = 0
    with Session(engine) as session:
        accounts = session.exec(
            select(AccountModel).where(AccountModel.platform == "chatgpt")
        ).all()
        for model in accounts:
            row = by_email.get(str(model.email or "").strip().casefold())
            if row is None:
                skipped += 1
                continue
            overview = session.get(AccountOverviewModel, int(model.id or 0))
            if overview is None:
                overview = AccountOverviewModel(account_id=int(model.id or 0))
            plan_type = str(row.get("plan_type") or "").strip().lower()
            error = str(row.get("subscription_check_error") or "")
            token_invalid = "access token" in error.lower() and "失效" in error
            plan_state = (
                "subscribed" if plan_type == "plus" else "free" if plan_type == "free" else "unknown"
            )
            plan_name = "Plus" if plan_type == "plus" else "Free" if plan_type == "free" else ""
            lifecycle_status = (
                "invalid"
                if token_invalid
                else "subscribed"
                if plan_type == "plus"
                else "registered"
            )
            validity_status = "invalid" if token_invalid else "valid"
            display_status = (
                "invalid" if token_invalid else "subscribed" if plan_type == "plus" else "registered"
            )
            checked_text = next(
                (
                    str(value).strip()
                    for value in (
                        row.get("plan_checked_at"),
                        row.get("subscription_checked_at"),
                        row.get("subscription_verified_at"),
                        row.get("updated_at"),
                    )
                    if str(value or "").strip()
                ),
                "",
            )
            try:
                checked_at = datetime.fromisoformat(checked_text.replace("Z", "+00:00")) if checked_text else None
            except ValueError:
                checked_at = None
            summary = overview.get_summary()
            summary.update(
                {
                    "lifecycle_status": lifecycle_status,
                    "validity_status": validity_status,
                    "valid": not token_invalid,
                    "plan_state": plan_state,
                    "plan_name": plan_name,
                    "display_status": display_status,
                    "checked_at": checked_text or None,
                    "plan_expires_at": row.get("plan_expires_at") or None,
                    "subscription_active": row.get("subscription_active"),
                    "subscription_checked_at": row.get("subscription_checked_at") or None,
                    "plan_checked_at": row.get("plan_checked_at") or None,
                    "plan_check_source": row.get("plan_check_source") or "legacy_migration",
                    "remote_email": str(row.get("email") or model.email),
                }
            )
            overview.lifecycle_status = lifecycle_status
            overview.validity_status = validity_status
            overview.plan_state = plan_state
            overview.plan_name = plan_name
            overview.display_status = display_status
            overview.remote_email = str(row.get("email") or model.email)
            overview.checked_at = checked_at
            overview.set_summary(summary)
            session.add(overview)
            updated += 1
        session.commit()
    return {"updated": updated, "skipped": skipped, "total": len(rows)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True, help="legacy turb-gpt-free-register root")
    parser.add_argument("--pix-source", default="", help="optional standalone PIX project root")
    parser.add_argument("--app-data-dir", default="")
    parser.add_argument("--skip-accounts", action="store_true")
    parser.add_argument(
        "--refresh-runtime-config",
        action="store_true",
        help="refresh only source .env/runtime config files; mailbox status files are preserved",
    )
    parser.add_argument(
        "--refresh-profiles",
        action="store_true",
        help="replace default workbench profiles with the current source project settings",
    )
    parser.add_argument(
        "--sync-runtime-accounts",
        action="store_true",
        help="seed the isolated source runtime with legacy registered accounts for Codex OAuth",
    )
    parser.add_argument(
        "--refresh-runtime-mailbox-statuses",
        action="store_true",
        help="replace isolated mailbox pool states with the current source-project states",
    )
    args = parser.parse_args()

    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"source directory not found: {source}")
    pix_source = Path(args.pix_source).expanduser().resolve() if args.pix_source else None
    if pix_source is not None and not pix_source.is_dir():
        raise SystemExit(f"PIX source directory not found: {pix_source}")
    data_root = _app_data_dir(args.app_data_dir)
    os.environ["APP_DATA_DIR"] = str(data_root)

    from core.db import init_db

    init_db()
    runtime = data_root / "legacy" / "turb-gpt-free-register"
    copied = _stage_runtime_files(
        source,
        runtime,
        refresh_config=args.refresh_runtime_config,
    )
    profiles = _migrate_profiles(source, pix_source, refresh=args.refresh_profiles)
    accounts = {"imported": 0, "skipped": 0, "total": 0}
    codex_credentials = {"imported": 0, "created_accounts": 0, "skipped": 0, "total": 0}
    codex_statuses = {"updated": 0, "skipped": 0, "total": 0}
    account_overviews = {"updated": 0, "skipped": 0, "total": 0}
    if not args.skip_accounts:
        accounts = _import_accounts(source)
        codex_credentials = _import_codex_credentials(source)
        codex_statuses = _import_codex_statuses(source)
        account_overviews = _reconcile_legacy_account_overviews(source)
    runtime_accounts = (
        _sync_runtime_registered_accounts(source)
        if args.sync_runtime_accounts
        else {"skipped": 0, "total": 0, "sources": {}}
    )
    runtime_email_pools = _sync_runtime_email_pools(
        source,
        refresh_statuses=args.refresh_runtime_mailbox_statuses,
    )

    from services.workbench_backup import workbench_backup

    snapshot = workbench_backup.create_snapshot(reason="legacy_migration")
    report = {
        "source": str(source),
        "app_data_dir": str(data_root),
        "legacy_runtime": str(runtime),
        "copied_files": copied,
        "profiles": {key: value.get("id") for key, value in profiles.items()},
        "accounts": accounts,
        "codex_credentials": codex_credentials,
        "codex_statuses": codex_statuses,
        "account_overviews": account_overviews,
        "runtime_accounts": runtime_accounts,
        "runtime_email_pools": runtime_email_pools,
        "snapshot": snapshot.get("path"),
    }
    report_path = data_root / "backups" / "legacy-migration-report.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
