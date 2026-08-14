from __future__ import annotations

from datetime import datetime, timezone
import re
import threading
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from core.account_graph import load_account_graphs, patch_account_graph
from core.db import (
    AccountCredentialModel,
    AccountModel,
    AccountOverviewModel,
    ProviderAccountModel,
    ProviderResourceModel,
    engine,
)
from services.legacy_engine_bridge import LegacyBridgeError, legacy_engine_bridge
from workbenches.icloud_mailbox import (
    build_icloud_verification_code_url,
    normalize_icloud_base_url,
)


EMAIL_IMPORT_SOURCES = {"outlook", "generic_api", "icloud"}
MAX_EMAIL_IMPORT_LINES = 5000
_EMAIL_IMPORT_LOCK = threading.Lock()
_ICLOUD_LEGACY_LINE_RE = re.compile(
    r"^(?P<email>[^\s@]+@icloud\.com)\s*(?P<delimiter>----|====)\s*(?P<access_key>\S+)\s*$",
    re.IGNORECASE,
)
_ICLOUD_LINE_RE = re.compile(
    r"^(?P<email>[^\s@]+@icloud\.com)\s*(?P<delimiter>-)\s*(?P<access_key>\S+)\s*$",
    re.IGNORECASE,
)


def _match_icloud_line(raw: str) -> re.Match[str] | None:
    # Check the historical four-character delimiters first. The single-dash
    # expression would otherwise treat the remaining three dashes as key data.
    return _ICLOUD_LEGACY_LINE_RE.fullmatch(raw) or _ICLOUD_LINE_RE.fullmatch(raw)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_z(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _is_email(value: str) -> bool:
    email = str(value or "").strip()
    if not email or " " in email or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    return bool(local and domain and "." in domain)


def _parse_line(
    source: str,
    raw: str,
    *,
    icloud_base_url: str | None = None,
) -> tuple[dict[str, str] | None, str, str]:
    icloud_match = _match_icloud_line(raw)
    if icloud_match:
        email = icloud_match.group("email").strip()
        access_key = icloud_match.group("access_key").strip()
        if not _is_email(email):
            return None, "email_invalid", "邮箱格式无效"
        if not str(icloud_base_url or "").strip():
            raise ValueError("导入 iCloud 邮箱必须填写 Base URL")
        resolved_base_url = normalize_icloud_base_url(icloud_base_url)
        return {
            "email": email,
            "access_key": access_key,
            "base_url": resolved_base_url,
            "code_url": build_icloud_verification_code_url(resolved_base_url),
            "provider_type": "icloud",
            "delimiter": icloud_match.group("delimiter"),
            "original_line": raw,
            "_source": "icloud",
        }, "", ""

    delimiter = "----" if "----" in raw else "====" if "====" in raw else ""
    if not delimiter:
        if source == "icloud":
            return None, "icloud_format_invalid", "iCloud 每行需要使用 账号-取件密钥 格式"
        return None, "delimiter_missing", "需要使用 ---- 或 ==== 分隔字段"
    parts = [part.strip() for part in raw.split(delimiter)]
    if source == "outlook":
        if len(parts) < 4 or not all(parts[index] for index in range(4)):
            return None, "outlook_fields_incomplete", "Outlook 每行至少需要 4 个非空字段"
        email, password, client_id, refresh_token = parts[:4]
        if not _is_email(email):
            return None, "email_invalid", "邮箱格式无效"
        return {
            "email": email,
            "password": password,
            "client_id": client_id,
            "refresh_token": refresh_token,
            "access_token": parts[4] if len(parts) > 4 else "",
            "totp_secret": parts[5] if len(parts) > 5 else "",
            "delimiter": delimiter,
            "original_line": raw,
            "_source": "outlook",
        }, "", ""

    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None, "generic_api_fields_incomplete", "通用 API 每行至少需要邮箱和取码地址"
    if not _is_email(parts[0]):
        return None, "email_invalid", "邮箱格式无效"
    return {
        "email": parts[0],
        "code_url": parts[1],
        "access_token": parts[2] if len(parts) > 2 else "",
        "totp_secret": parts[3] if len(parts) > 3 else "",
        "delimiter": delimiter,
        "original_line": raw,
        "_source": "generic_api",
    }, "", ""


def _provider_credentials(source: str, record: dict[str, str]) -> dict[str, str]:
    keys = (
        ("password", "client_id", "refresh_token", "access_token", "totp_secret")
        if source == "outlook"
        else ("base_url", "code_url", "access_key")
        if source == "icloud"
        else ("code_url", "access_token", "totp_secret")
    )
    credentials = {
        key: str(record.get(key) or "").strip()
        for key in keys
        if str(record.get(key) or "").strip()
    }
    # Keep the source-compatible line in the provider credential vault rather
    # than exposing it through overview metadata or the import response.
    credentials["original_line"] = str(record.get("original_line") or "")
    return credentials


def _platform_credentials(
    source: str,
    record: dict[str, str],
    *,
    as_registered: bool,
) -> dict[str, str]:
    credentials: dict[str, str] = {}
    if as_registered:
        if record.get("access_token"):
            credentials["access_token"] = record["access_token"]
        if record.get("totp_secret"):
            credentials["totp_secret"] = record["totp_secret"]
        return credentials

    keys = (
        ("client_id", "refresh_token", "access_token", "totp_secret")
        if source == "outlook"
        else ("base_url", "code_url", "access_key")
        if source == "icloud"
        else ("code_url", "access_token", "totp_secret")
    )
    for key in keys:
        value = str(record.get(key) or "").strip()
        if value:
            credentials[key] = value
    return credentials


def _find_provider_account(graph: dict[str, Any], source: str, email: str) -> dict[str, Any]:
    expected = email.casefold()
    return next(
        (
            item
            for item in graph.get("provider_accounts") or []
            if str(item.get("provider_type") or "") == "mailbox"
            and str(item.get("provider_name") or "") == source
            and str(item.get("login_identifier") or "").casefold() == expected
        ),
        {},
    )


def _find_provider_resource(graph: dict[str, Any], source: str, email: str) -> dict[str, Any]:
    expected = email.casefold()
    return next(
        (
            item
            for item in graph.get("provider_resources") or []
            if str(item.get("provider_type") or "") == "mailbox"
            and str(item.get("provider_name") or "") == source
            and str(item.get("resource_type") or "") == "mailbox"
            and str(item.get("handle") or item.get("resource_identifier") or "").casefold()
            == expected
        ),
        {},
    )


def _has_changes(
    *,
    model: AccountModel,
    graph: dict[str, Any],
    source: str,
    record: dict[str, str],
    as_registered: bool,
    provider_credentials: dict[str, str],
    resource_metadata: dict[str, Any],
    platform_credentials: dict[str, str],
) -> bool:
    incoming_password = str(record.get("password") or "")
    if incoming_password and model.password != incoming_password:
        return True
    overview = dict(graph.get("overview") or {})
    if bool(overview.get("imported_registered")) != as_registered:
        return True
    if str(overview.get("email_source") or "") != source:
        return True

    existing_provider = _find_provider_account(graph, source, record["email"])
    existing_provider_credentials = dict(existing_provider.get("credentials") or {})
    if any(existing_provider_credentials.get(key) != value for key, value in provider_credentials.items()):
        return True

    existing_resource = _find_provider_resource(graph, source, record["email"])
    existing_resource_metadata = dict(existing_resource.get("metadata") or {})
    if any(existing_resource_metadata.get(key) != value for key, value in resource_metadata.items()):
        return True

    existing_platform = {
        str(item.get("key") or ""): str(item.get("value") or "")
        for item in graph.get("credentials") or []
        if item.get("scope") == "platform"
    }
    return any(existing_platform.get(key) != value for key, value in platform_credentials.items())


class AccountToolsService:
    def list_email_pool(
        self,
        *,
        source: str = "all",
        status: str = "available",
        limit: int = 500,
    ) -> dict[str, Any]:
        normalized_source = str(source or "all").strip().lower()
        if normalized_source not in {"all", *EMAIL_IMPORT_SOURCES}:
            raise ValueError("source 必须是 all、outlook、generic_api 或 icloud")
        normalized_status = str("available" if status is None else status).strip().lower()
        if normalized_status not in {"available", "used", "failed", "disabled", ""}:
            raise ValueError("邮箱状态无效")
        sources = sorted(EMAIL_IMPORT_SOURCES) if normalized_source == "all" else [normalized_source]
        items: list[dict[str, Any]] = []
        summary = {"available": 0, "used": 0, "failed": 0, "disabled": 0, "total": 0}
        source_summaries: dict[str, dict[str, int]] = {}
        safe_limit = max(1, min(int(limit or 500), 5000))
        for current_source in sources:
            result = legacy_engine_bridge.run(
                "email.pool-list",
                run_item_id=0,
                input_data={
                    "source": current_source,
                    "status": normalized_status,
                    "limit": safe_limit,
                },
                config={},
                timeout=30,
            )
            rows = [dict(item) for item in result.get("items") or [] if isinstance(item, dict)]
            items.extend(rows)
            current_summary = {
                key: int((result.get("pool_summary") or {}).get(key) or 0)
                for key in summary
            }
            source_summaries[current_source] = current_summary
            for key in summary:
                summary[key] += current_summary[key]
        items.sort(
            key=lambda item: (str(item.get("imported_at") or ""), int(item.get("id") or 0)),
            reverse=True,
        )
        return {
            "items": items[:safe_limit],
            "total": len(items),
            "status": normalized_status or "all",
            "summary": summary,
            "source_summaries": source_summaries,
        }

    def update_email_pool_status(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        default_source = str(data.get("source") or "outlook").strip().lower()
        default_status = str(data.get("status") or "").strip().lower()
        default_note = data.get("note")
        raw_items = data.get("items")
        is_bulk = raw_items is not None
        if raw_items is None:
            raw_items = [{
                "id": data.get("id"),
                "email": data.get("email"),
                "source": default_source,
                "status": default_status,
                "note": default_note,
            }]
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("请选择至少一个要修改状态的邮箱")
        if len(raw_items) > 5000:
            raise ValueError("单次最多修改 5000 个邮箱")

        normalized: list[dict[str, Any]] = []
        seen: set[tuple[str, int, str]] = set()
        for raw in raw_items:
            item = dict(raw) if isinstance(raw, dict) else {}
            email = str(item.get("email") or "").strip()
            source = str(item.get("source") or default_source).strip().lower()
            status = str(item.get("status") or default_status).strip().lower()
            mailbox_id = int(item.get("id") or 0)
            if not email or not _is_email(email):
                raise ValueError("邮箱格式无效")
            if source not in EMAIL_IMPORT_SOURCES:
                raise ValueError("source 必须是 outlook、generic_api 或 icloud")
            if status not in {"available", "used", "failed", "disabled"}:
                raise ValueError("邮箱状态无效")
            if is_bulk and mailbox_id <= 0:
                raise ValueError("邮箱库存记录不完整，请刷新后重试")
            key = (source, mailbox_id, email.casefold())
            if key in seen:
                continue
            seen.add(key)
            normalized.append({
                "id": mailbox_id,
                "email": email,
                "source": source,
                "status": status,
                "note": item.get("note", default_note),
            })

        result = legacy_engine_bridge.run(
            "email.pool-status",
            run_item_id=0,
            input_data={"items": normalized},
            config={},
            timeout=30,
        )

        updated = [dict(item) for item in result.get("updated") or [] if isinstance(item, dict)]
        update_by_key = {
            (str(item.get("source") or ""), str(item.get("email") or "").casefold()): item
            for item in updated
        }
        if update_by_key:
            with Session(engine) as session:
                models = session.exec(select(AccountModel).where(AccountModel.platform == "mailbox")).all()
                for model in models:
                    matching = [
                        item for (source, email), item in update_by_key.items()
                        if email == str(model.email or "").casefold()
                    ]
                    if not matching:
                        continue
                    graph = load_account_graphs(session, [int(model.id or 0)]).get(
                        int(model.id or 0),
                        {},
                    )
                    resources = list(graph.get("provider_resources") or [])
                    applied_status = ""
                    for item in matching:
                        source = str(item.get("source") or "")
                        status = str(item.get("status") or "")
                        note = item.get("note")
                        for resource in resources:
                            if (
                                str(resource.get("provider_name") or "") == source
                                and str(resource.get("resource_type") or "") == "mailbox"
                            ):
                                metadata = dict(resource.get("metadata") or {})
                                metadata["status"] = status
                                if status == "available":
                                    metadata["used_at"] = None
                                elif not metadata.get("used_at"):
                                    metadata["used_at"] = _iso_z(_utcnow())
                                if note is not None:
                                    metadata["note"] = note
                                resource["metadata"] = metadata
                                applied_status = status
                    if not applied_status:
                        continue
                    patch_account_graph(
                        session,
                        model,
                        lifecycle_status=applied_status,
                        summary_updates={"mailbox_status": applied_status},
                        provider_resources=resources,
                        replace_provider_resources=True,
                    )
                session.commit()
        try:
            from services.workbench_backup import workbench_backup

            workbench_backup.request_snapshot("email_pool_status_changed")
        except Exception:
            pass
        return dict(result or {})

    def delete_email_pool_items(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_items = (payload or {}).get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ValueError("请选择至少一个要删除的邮箱")
        if len(raw_items) > 5000:
            raise ValueError("单次最多删除 5000 个邮箱")

        normalized: list[dict[str, Any]] = []
        seen: set[tuple[str, int, str]] = set()
        for raw in raw_items:
            item = dict(raw) if isinstance(raw, dict) else {}
            source = str(item.get("source") or "").strip().lower()
            mailbox_id = int(item.get("id") or 0)
            email = str(item.get("email") or "").strip()
            if source not in EMAIL_IMPORT_SOURCES:
                raise ValueError("邮箱来源无效")
            if mailbox_id <= 0 or not _is_email(email):
                raise ValueError("邮箱库存记录不完整，请刷新后重试")
            key = (source, mailbox_id, email.casefold())
            if key not in seen:
                seen.add(key)
                normalized.append({"source": source, "id": mailbox_id, "email": email})

        result = legacy_engine_bridge.run(
            "email.pool-delete",
            run_item_id=0,
            input_data={"items": normalized},
            config={},
            timeout=30,
        )
        deleted = [dict(item) for item in result.get("deleted") or [] if isinstance(item, dict)]
        deleted_emails = {str(item.get("email") or "").casefold() for item in deleted}
        mirror_deleted = 0
        if deleted_emails:
            with Session(engine) as session:
                models = session.exec(select(AccountModel).where(AccountModel.platform == "mailbox")).all()
                for model in models:
                    if str(model.email or "").casefold() not in deleted_emails:
                        continue
                    account_id = int(model.id or 0)
                    for child_model in (
                        AccountCredentialModel,
                        ProviderAccountModel,
                        ProviderResourceModel,
                    ):
                        children = session.exec(
                            select(child_model).where(child_model.account_id == account_id)
                        ).all()
                        for child in children:
                            session.delete(child)
                    overview = session.get(AccountOverviewModel, account_id)
                    if overview is not None:
                        session.delete(overview)
                    session.delete(model)
                    mirror_deleted += 1
                session.commit()
        try:
            from services.workbench_backup import workbench_backup

            workbench_backup.request_snapshot("email_pool_items_deleted")
        except Exception:
            pass
        return {
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "mirror_deleted_count": mirror_deleted,
        }

    def import_email_materials(self, payload: dict[str, Any]) -> dict[str, Any]:
        with _EMAIL_IMPORT_LOCK:
            result = self._import_email_materials_unlocked(payload)
        registered_account_ids = result.pop("_registered_account_ids", [])
        if result.get("as_registered") and registered_account_ids:
            unique_account_ids = list(dict.fromkeys(registered_account_ids))
            try:
                from application.tasks import create_subscription_verify_task
                from services.task_runtime import task_runtime

                task = create_subscription_verify_task(unique_account_ids, concurrency=10)
                task_runtime.wake_up()
                result["verification"] = {
                    "status": "queued",
                    "task_id": str(task.get("task_id") or task.get("id") or ""),
                    "total": len(unique_account_ids),
                    "max_workers": 10,
                }
            except Exception:
                result["verification"] = {
                    "status": "failed",
                    "task_id": "",
                    "total": len(unique_account_ids),
                    "success": 0,
                    "failed": len(unique_account_ids),
                    "unauthorized": 0,
                    "timed_out": 0,
                    "plans": {"free": 0, "plus": 0, "team": 0},
                }
        return result

    def _import_email_materials_unlocked(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        source = str(data.get("source") or "").strip().lower()
        if source not in EMAIL_IMPORT_SOURCES:
            raise ValueError("source 必须是 outlook、generic_api 或 icloud")
        text = str(data.get("text") or "")
        as_registered = bool(data.get("as_registered", False))
        source_lines = text.splitlines()
        if len(source_lines) > MAX_EMAIL_IMPORT_LINES:
            raise ValueError(f"单次最多导入 {MAX_EMAIL_IMPORT_LINES} 行")

        records: list[dict[str, str]] = []
        errors: list[dict[str, Any]] = []
        skipped = 0
        seen: set[str] = set()
        contains_icloud = source == "icloud" or any(
            _match_icloud_line(value.strip())
            for value in source_lines
            if value.strip() and not value.strip().startswith("#")
        )
        raw_icloud_base_url = str(data.get("icloud_base_url") or "").strip()
        if contains_icloud and not raw_icloud_base_url:
            raise ValueError("导入 iCloud 邮箱必须填写 Base URL")
        icloud_base_url = (
            normalize_icloud_base_url(raw_icloud_base_url)
            if contains_icloud
            else None
        )
        for line_number, value in enumerate(source_lines, start=1):
            raw = value.strip()
            if not raw or raw.startswith("#"):
                continue
            record, code, message = _parse_line(
                source,
                raw,
                icloud_base_url=icloud_base_url,
            )
            if not record:
                errors.append({"line": line_number, "code": code, "message": message})
                continue
            key = record["email"].casefold()
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            record["line_number"] = str(line_number)
            records.append(record)

        if not records:
            raise ValueError("没有解析到有效邮箱素材")

        records_by_source: dict[str, list[dict[str, str]]] = {}
        for record in records:
            record_source = str(record.get("_source") or source).strip().lower()
            records_by_source.setdefault(record_source, []).append(record)

        try:
            for record_source, source_records in records_by_source.items():
                legacy_engine_bridge.run(
                    "email.import",
                    run_item_id=0,
                    input_data={
                        "source": record_source,
                        "as_registered": as_registered,
                        "records": [
                            {
                                key: value
                                for key, value in record.items()
                                if key not in {"line_number", "_source"}
                            }
                            for record in source_records
                        ],
                    },
                    config={},
                    timeout=60,
                )
        except LegacyBridgeError as exc:
            raise ValueError(
                f"邮箱素材同步到注册运行时失败: {type(exc).__name__}"
            ) from exc

        inserted = 0
        updated = 0
        registered_account_ids: list[int] = []
        now = _utcnow()
        now_iso = _iso_z(now)
        with Session(engine) as session:
            for record in records:
                email = record["email"]
                record_source = str(record.get("_source") or source).strip().lower()
                models_by_platform = {
                    platform_name: session.exec(
                        select(AccountModel)
                        .where(AccountModel.platform == platform_name)
                        .where(func.lower(AccountModel.email) == email.lower())
                        .order_by(AccountModel.id.desc())
                    ).first()
                    for platform_name in ("chatgpt", "mailbox")
                }
                primary_platform = "chatgpt" if as_registered else "mailbox"
                primary_model = models_by_platform[primary_platform]
                primary_created = primary_model is None
                if primary_model is None:
                    primary_model = AccountModel(
                        platform=primary_platform,
                        email=email,
                        password=str(record.get("password") or ""),
                    )
                    session.add(primary_model)
                    session.flush()
                    models_by_platform[primary_platform] = primary_model

                if as_registered and primary_model.id:
                    registered_account_ids.append(int(primary_model.id))

                effective_registered = as_registered or models_by_platform["chatgpt"] is not None
                sync_models = [primary_model]
                counterpart_platform = "mailbox" if primary_platform == "chatgpt" else "chatgpt"
                counterpart = models_by_platform[counterpart_platform]
                if counterpart is not None and int(counterpart.id or 0) != int(primary_model.id or 0):
                    sync_models.append(counterpart)

                primary_changed = False
                for model in sync_models:
                    account_id = int(model.id or 0)
                    graph = load_account_graphs(session, [account_id]).get(account_id, {})
                    existing_resource = _find_provider_resource(graph, record_source, email)
                    existing_metadata = dict(existing_resource.get("metadata") or {})
                    existing_status = str(
                        existing_metadata.get("status")
                        or (graph.get("overview") or {}).get("mailbox_status")
                        or graph.get("lifecycle_status")
                        or ""
                    ).strip().lower()
                    if existing_status not in {"available", "used", "failed", "disabled"}:
                        existing_status = "available"
                    status_value = "used" if effective_registered else existing_status
                    resource_metadata: dict[str, Any] = {
                        "email": email,
                        "source": record_source,
                        "status": status_value,
                        "as_registered": effective_registered,
                        "imported_at": existing_metadata.get("imported_at") or now_iso,
                        "delimiter": record.get("delimiter") or "----",
                    }
                    if effective_registered:
                        resource_metadata["used_at"] = existing_metadata.get("used_at") or now_iso
                        resource_metadata["completed_at"] = existing_metadata.get("completed_at") or now_iso

                    provider_credentials = _provider_credentials(record_source, record)
                    platform_credentials = _platform_credentials(
                        record_source,
                        record,
                        as_registered=model.platform == "chatgpt",
                    )
                    changed = primary_created if model is primary_model else False
                    changed = changed or _has_changes(
                        model=model,
                        graph=graph,
                        source=record_source,
                        record=record,
                        as_registered=effective_registered,
                        provider_credentials=provider_credentials,
                        resource_metadata=resource_metadata,
                        platform_credentials=platform_credentials,
                    )
                    if model is primary_model:
                        primary_changed = changed
                    if not changed:
                        continue

                    incoming_password = str(record.get("password") or "")
                    if incoming_password:
                        model.password = incoming_password
                    model.updated_at = now
                    session.add(model)
                    patch_account_graph(
                        session,
                        model,
                        lifecycle_status=(
                            "registered"
                            if model.platform == "chatgpt"
                            else status_value
                        ),
                        summary_updates={
                            "email_source": record_source,
                            "imported_registered": effective_registered,
                            "mailbox_status": status_value,
                            "mailbox_imported_at": resource_metadata["imported_at"],
                        },
                        credential_updates=platform_credentials or None,
                        provider_accounts=[
                            {
                                "provider_type": "mailbox",
                                "provider_name": record_source,
                                "login_identifier": email,
                                "display_name": email,
                                "credentials": provider_credentials,
                                "metadata": {
                                    "source": record_source,
                                    "status": status_value,
                                    "as_registered": effective_registered,
                                },
                            }
                        ],
                        provider_resources=[
                            {
                                "provider_type": "mailbox",
                                "provider_name": record_source,
                                "resource_type": "mailbox",
                                "resource_identifier": email,
                                "handle": email,
                                "display_name": email,
                                "metadata": resource_metadata,
                            }
                        ],
                    )

                if primary_created:
                    inserted += 1
                elif primary_changed:
                    updated += 1
                else:
                    skipped += 1
            session.commit()

        from services.workbench_backup import workbench_backup

        workbench_backup.request_snapshot("email_materials_imported")
        result = {
            "ok": True,
            "source": next(iter(records_by_source)) if len(records_by_source) == 1 else "mixed",
            "as_registered": as_registered,
            "parsed": len(records),
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "errors": errors,
            "_registered_account_ids": registered_account_ids,
        }
        if len(records_by_source) > 1:
            result["source_counts"] = {
                key: len(value) for key, value in records_by_source.items()
            }
        return result
