"""Debounced, consistent JSON snapshots for account/workbench recovery."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import inspect, text

from core import db as db_module


SNAPSHOT_TABLES = (
    "accounts",
    "account_overviews",
    "account_credentials",
    "provider_accounts",
    "provider_resources",
    "provider_definitions",
    "provider_settings",
    "configs",
    "platform_capability_overrides",
    "proxies",
    "tasks",
    "task_events",
    "task_logs",
    "sms_pool_blacklist",
    "workbench_profiles",
    "workbench_runs",
    "workbench_run_items",
    "extracted_links",
    "proxy_pool_cursors",
)


def _app_data_dir() -> Path:
    return Path(
        os.getenv("APP_DATA_DIR")
        or (Path(__file__).resolve().parent.parent / "data")
    ).expanduser().resolve()


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str).encode("utf-8")


class WorkbenchBackupService:
    def __init__(self, *, debounce_seconds: float = 1.0, keep: int = 20):
        self.debounce_seconds = max(0.1, float(debounce_seconds))
        self.keep = max(2, int(keep))
        self._condition = threading.Condition()
        self._requested_at = 0.0
        self._reason = ""
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        with self._condition:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(target=self._loop, name="workbench-json-backup", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._condition:
            self._running = False
            self._condition.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def request_snapshot(self, reason: str = "data_changed") -> None:
        self.start()
        with self._condition:
            self._requested_at = time.monotonic()
            self._reason = str(reason or "data_changed")
            self._condition.notify_all()

    def _loop(self) -> None:
        while True:
            with self._condition:
                while self._running and not self._requested_at:
                    self._condition.wait(timeout=5)
                if not self._running:
                    return
                elapsed = time.monotonic() - self._requested_at
                if elapsed < self.debounce_seconds:
                    self._condition.wait(timeout=self.debounce_seconds - elapsed)
                    continue
                reason = self._reason
                self._requested_at = 0.0
                self._reason = ""
            try:
                self.create_snapshot(reason=reason)
            except Exception as exc:
                print(f"[WorkbenchBackup] JSON 快照失败: {type(exc).__name__}: {exc}")

    def create_snapshot(self, *, reason: str = "manual") -> dict[str, Any]:
        backup_root = _app_data_dir() / "backups" / "snapshots"
        backup_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        snapshot_id = f"{stamp}-{uuid.uuid4().hex[:8]}"
        temporary = backup_root / f"{snapshot_id}.tmp"
        final = backup_root / snapshot_id
        temporary.mkdir(parents=True, exist_ok=False)

        available = set(inspect(db_module.engine).get_table_names())
        exported: dict[str, list[dict[str, Any]]] = {}
        # One explicit read transaction gives every file the same SQLite view.
        with db_module.engine.connect() as connection:
            transaction = connection.begin()
            try:
                for table in SNAPSHOT_TABLES:
                    if table not in available:
                        continue
                    rows = connection.execute(text(f'SELECT * FROM "{table}"')).mappings().all()
                    exported[table] = [dict(row) for row in rows]
                transaction.commit()
            except Exception:
                transaction.rollback()
                raise

        files: dict[str, dict[str, Any]] = {}
        for table, rows in exported.items():
            name = f"{table}.json"
            content = _json_bytes(rows)
            (temporary / name).write_bytes(content)
            files[name] = {
                "table": table,
                "count": len(rows),
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
            }
        manifest = {
            "schema_version": 1,
            "snapshot_id": snapshot_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "database_url": "sqlite",
            "files": files,
        }
        manifest_bytes = _json_bytes(manifest)
        (temporary / "manifest.json").write_bytes(manifest_bytes)
        os.replace(temporary, final)

        latest_tmp = backup_root / f"LATEST.{os.getpid()}.tmp"
        latest_tmp.write_text(snapshot_id, encoding="utf-8")
        os.replace(latest_tmp, backup_root / "LATEST")
        self._prune(backup_root, keep_id=snapshot_id)
        print(f"[WorkbenchBackup] JSON 快照完成: {snapshot_id}")
        return {**manifest, "path": str(final)}

    def _prune(self, backup_root: Path, *, keep_id: str) -> None:
        snapshots = sorted(
            [item for item in backup_root.iterdir() if item.is_dir() and not item.name.endswith(".tmp")],
            key=lambda item: item.name,
            reverse=True,
        )
        for item in snapshots[self.keep :]:
            if item.name != keep_id:
                shutil.rmtree(item, ignore_errors=True)


workbench_backup = WorkbenchBackupService()
