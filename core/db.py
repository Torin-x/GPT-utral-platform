"""数据库模型 - SQLite via SQLModel"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import Index, UniqueConstraint, event, inspect
from sqlmodel import Field, SQLModel, Session, create_engine, select


def _utcnow():
    return datetime.now(timezone.utc)


def _default_database_url() -> str:
    data_root = Path(
        os.getenv("APP_DATA_DIR")
        or (Path(__file__).resolve().parent.parent / "data")
    ).expanduser().resolve()
    database_dir = data_root / "db"
    database_dir.mkdir(parents=True, exist_ok=True)
    database_path = database_dir / "account_manager.db"
    return f"sqlite:///{database_path}"


DATABASE_URL = os.getenv("ACCOUNT_MANAGER_DATABASE_URL", _default_database_url())
_engine_options: dict[str, Any] = {
    "connect_args": (
        {"check_same_thread": False, "timeout": 30}
        if DATABASE_URL.startswith("sqlite")
        else {}
    ),
    "pool_pre_ping": True,
}
if DATABASE_URL.startswith("sqlite") and ":memory:" not in DATABASE_URL:
    _engine_options.update(
        pool_size=max(5, int(os.getenv("SQLITE_POOL_SIZE", "20"))),
        max_overflow=max(0, int(os.getenv("SQLITE_MAX_OVERFLOW", "20"))),
        pool_timeout=max(1, int(os.getenv("SQLITE_POOL_TIMEOUT", "10"))),
    )

engine = create_engine(DATABASE_URL, **_engine_options)


def register_sqlite_functions(dbapi_connection, _connection_record=None):
    def _oai_token_fingerprint(value):
        token = str(value or "").strip()
        if not token:
            return ""
        return hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]

    dbapi_connection.create_function(
        "oai_token_fingerprint",
        1,
        _oai_token_fingerprint,
        deterministic=True,
    )


def configure_sqlite_connection(dbapi_connection, _connection_record=None):
    register_sqlite_functions(dbapi_connection)
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()


if DATABASE_URL.startswith("sqlite"):
    event.listen(engine, "connect", configure_sqlite_connection)


class AccountModel(SQLModel, table=True):
    __tablename__ = "accounts"

    id: Optional[int] = Field(default=None, primary_key=True)
    platform: str = Field(index=True)
    email: str = Field(index=True)
    password: str
    user_id: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class AccountOverviewModel(SQLModel, table=True):
    __tablename__ = "account_overviews"

    account_id: int = Field(primary_key=True, foreign_key="accounts.id")
    lifecycle_status: str = Field(default="registered", index=True)
    validity_status: str = Field(default="unknown", index=True)
    plan_state: str = Field(default="unknown", index=True)
    plan_name: str = ""
    display_status: str = Field(default="registered", index=True)
    remote_email: str = ""
    checked_at: Optional[datetime] = None
    codex_status: str = Field(default="not_run", index=True)
    codex_task_id: str = Field(default="", index=True)
    codex_updated_at: Optional[datetime] = None
    summary_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_summary(self) -> dict:
        return json.loads(self.summary_json or "{}")

    def set_summary(self, data: dict):
        self.summary_json = json.dumps(data or {}, ensure_ascii=False)


class AccountCredentialModel(SQLModel, table=True):
    __tablename__ = "account_credentials"

    id: Optional[int] = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="accounts.id")
    scope: str = Field(default="platform", index=True)
    provider_name: str = Field(default="", index=True)
    credential_type: str = Field(default="secret", index=True)
    key: str = Field(default="", index=True)
    value: str = ""
    is_primary: bool = False
    source: str = ""
    metadata_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_metadata(self) -> dict:
        return json.loads(self.metadata_json or "{}")

    def set_metadata(self, data: dict):
        self.metadata_json = json.dumps(data or {}, ensure_ascii=False)


class ProviderAccountModel(SQLModel, table=True):
    __tablename__ = "provider_accounts"

    id: Optional[int] = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="accounts.id")
    provider_type: str = Field(default="mailbox", index=True)
    provider_name: str = Field(default="", index=True)
    login_identifier: str = Field(default="", index=True)
    display_name: str = ""
    credentials_json: str = "{}"
    metadata_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_credentials(self) -> dict:
        return json.loads(self.credentials_json or "{}")

    def set_credentials(self, data: dict):
        self.credentials_json = json.dumps(data or {}, ensure_ascii=False)

    def get_metadata(self) -> dict:
        return json.loads(self.metadata_json or "{}")

    def set_metadata(self, data: dict):
        self.metadata_json = json.dumps(data or {}, ensure_ascii=False)


class ProviderResourceModel(SQLModel, table=True):
    __tablename__ = "provider_resources"

    id: Optional[int] = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="accounts.id")
    provider_type: str = Field(default="mailbox", index=True)
    provider_name: str = Field(default="", index=True)
    resource_type: str = Field(default="resource", index=True)
    resource_identifier: str = Field(default="", index=True)
    handle: str = ""
    display_name: str = ""
    metadata_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_metadata(self) -> dict:
        return json.loads(self.metadata_json or "{}")

    def set_metadata(self, data: dict):
        self.metadata_json = json.dumps(data or {}, ensure_ascii=False)


class ProviderDefinitionModel(SQLModel, table=True):
    __tablename__ = "provider_definitions"
    __table_args__ = (
        UniqueConstraint("provider_type", "provider_key", name="uq_provider_definitions_type_key"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    provider_type: str = Field(index=True)
    provider_key: str = Field(index=True)
    label: str = ""
    description: str = ""
    driver_type: str = ""
    default_auth_mode: str = ""
    enabled: bool = True
    is_builtin: bool = False
    category: str = ""  # "free" | "selfhost" | "custom"
    auth_modes_json: str = "[]"
    fields_json: str = "[]"
    metadata_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_auth_modes(self) -> list[dict]:
        return json.loads(self.auth_modes_json or "[]")

    def set_auth_modes(self, data: list[dict]):
        self.auth_modes_json = json.dumps(data or [], ensure_ascii=False)

    def get_fields(self) -> list[dict]:
        return json.loads(self.fields_json or "[]")

    def set_fields(self, data: list[dict]):
        self.fields_json = json.dumps(data or [], ensure_ascii=False)

    def get_metadata(self) -> dict:
        return json.loads(self.metadata_json or "{}")

    def set_metadata(self, data: dict):
        self.metadata_json = json.dumps(data or {}, ensure_ascii=False)


class ProviderSettingModel(SQLModel, table=True):
    __tablename__ = "provider_settings"
    __table_args__ = (
        UniqueConstraint("provider_type", "provider_key", name="uq_provider_settings_type_key"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    provider_type: str = Field(index=True)
    provider_key: str = Field(index=True)
    display_name: str = ""
    auth_mode: str = ""
    enabled: bool = True
    is_default: bool = False
    config_json: str = "{}"
    auth_json: str = "{}"
    metadata_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_config(self) -> dict:
        return json.loads(self.config_json or "{}")

    def set_config(self, data: dict):
        self.config_json = json.dumps(data or {}, ensure_ascii=False)

    def get_auth(self) -> dict:
        return json.loads(self.auth_json or "{}")

    def set_auth(self, data: dict):
        self.auth_json = json.dumps(data or {}, ensure_ascii=False)

    def get_metadata(self) -> dict:
        return json.loads(self.metadata_json or "{}")

    def set_metadata(self, data: dict):
        self.metadata_json = json.dumps(data or {}, ensure_ascii=False)


class PlatformCapabilityOverrideModel(SQLModel, table=True):
    __tablename__ = "platform_capability_overrides"
    __table_args__ = (
        UniqueConstraint("platform_name", name="uq_platform_capability_overrides_platform"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    platform_name: str = Field(index=True)
    capabilities_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_capabilities(self) -> dict:
        return json.loads(self.capabilities_json or "{}")

    def set_capabilities(self, data: dict):
        self.capabilities_json = json.dumps(data or {}, ensure_ascii=False)


class TaskLog(SQLModel, table=True):
    __tablename__ = "task_logs"

    id: Optional[int] = Field(default=None, primary_key=True)
    platform: str
    email: str
    status: str        # success | failed
    error: str = ""
    detail_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)


class TaskModel(SQLModel, table=True):
    __tablename__ = "tasks"

    id: str = Field(primary_key=True)
    type: str = Field(index=True)
    platform: str = Field(default="", index=True)
    status: str = Field(default="pending", index=True)
    payload_json: str = "{}"
    result_json: str = "{}"
    progress_current: int = 0
    progress_total: int = 0
    success_count: int = 0
    error_count: int = 0
    error: str = ""
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_payload(self) -> dict:
        return json.loads(self.payload_json or "{}")

    def set_payload(self, data: dict):
        self.payload_json = json.dumps(data or {}, ensure_ascii=False)

    def get_result(self) -> dict:
        return json.loads(self.result_json or "{}")

    def set_result(self, data: dict):
        self.result_json = json.dumps(data or {}, ensure_ascii=False)


class TaskEventModel(SQLModel, table=True):
    __tablename__ = "task_events"

    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: str = Field(index=True)
    type: str = Field(default="log", index=True)
    level: str = "info"
    message: str = ""
    detail_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)

    def get_detail(self) -> dict:
        return json.loads(self.detail_json or "{}")

    def set_detail(self, data: dict):
        self.detail_json = json.dumps(data or {}, ensure_ascii=False)


class WorkbenchProfileModel(SQLModel, table=True):
    __tablename__ = "workbench_profiles"
    __table_args__ = (
        UniqueConstraint("module_key", "name", name="uq_workbench_profile_module_name"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    module_key: str = Field(index=True)
    name: str = Field(default="default", index=True)
    is_default: bool = Field(default=True, index=True)
    revision: int = 1
    config_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_config(self) -> dict:
        return json.loads(self.config_json or "{}")

    def set_config(self, data: dict):
        self.config_json = json.dumps(data or {}, ensure_ascii=False)


class FoargeCredentialModel(SQLModel, table=True):
    __tablename__ = "foarge_credentials"

    id: str = Field(primary_key=True)
    profile_id: int = Field(index=True, foreign_key="workbench_profiles.id")
    credential: str
    auth_mode: str = Field(default="api_key", index=True)
    status: str = Field(default="ready", index=True)
    failure_count: int = 0
    retry_after: Optional[datetime] = Field(default=None, index=True)
    last_error: str = ""
    last_checked_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = Field(default=None, index=True)
    probe_locked_until: Optional[datetime] = None
    removed: bool = Field(default=False, index=True)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


class WorkbenchRunModel(SQLModel, table=True):
    __tablename__ = "workbench_runs"
    __table_args__ = (
        UniqueConstraint("task_id", name="uq_workbench_runs_task_id"),
        UniqueConstraint("client_request_id", name="uq_workbench_runs_client_request_id"),
        Index("ix_workbench_runs_module_created_at", "module_key", "created_at"),
    )

    id: str = Field(primary_key=True)
    task_id: str = Field(index=True)
    client_request_id: Optional[str] = Field(default=None, index=True)
    module_key: str = Field(index=True)
    entry_mode: str = Field(index=True)
    profile_id: Optional[int] = Field(default=None, foreign_key="workbench_profiles.id")
    status: str = Field(default="pending", index=True)
    stage: str = Field(default="queued", index=True)
    concurrency: int = 1
    total: int = 0
    success_count: int = 0
    error_count: int = 0
    config_snapshot_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_config_snapshot(self) -> dict:
        return json.loads(self.config_snapshot_json or "{}")

    def set_config_snapshot(self, data: dict):
        self.config_snapshot_json = json.dumps(data or {}, ensure_ascii=False)


class WorkbenchRunItemModel(SQLModel, table=True):
    __tablename__ = "workbench_run_items"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", "attempt_no", name="uq_workbench_item_attempt"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: str = Field(index=True, foreign_key="workbench_runs.id")
    sequence: int = Field(index=True)
    attempt_no: int = 1
    retry_of_item_id: Optional[int] = Field(default=None, foreign_key="workbench_run_items.id")
    account_id: Optional[int] = Field(default=None, foreign_key="accounts.id", index=True)
    email: str = Field(default="", index=True)
    credential_json: str = "{}"
    status: str = Field(default="queued", index=True)
    stage: str = Field(default="queued", index=True)
    result_json: str = "{}"
    error_code: str = ""
    error_message: str = ""
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_credential(self) -> dict:
        return json.loads(self.credential_json or "{}")

    def set_credential(self, data: dict):
        self.credential_json = json.dumps(data or {}, ensure_ascii=False)

    def get_result(self) -> dict:
        return json.loads(self.result_json or "{}")

    def set_result(self, data: dict):
        self.result_json = json.dumps(data or {}, ensure_ascii=False)


class ExtractedLinkModel(SQLModel, table=True):
    __tablename__ = "extracted_links"
    __table_args__ = (
        UniqueConstraint(
            "run_item_id",
            "link_type",
            "url_fingerprint",
            name="uq_extracted_link_item_type_fingerprint",
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    module_key: str = Field(index=True)
    run_id: str = Field(index=True, foreign_key="workbench_runs.id")
    run_item_id: int = Field(index=True, foreign_key="workbench_run_items.id")
    account_id: Optional[int] = Field(default=None, foreign_key="accounts.id", index=True)
    link_type: str = Field(default="link", index=True)
    url: str = ""
    url_fingerprint: str = Field(index=True)
    status: str = Field(default="active", index=True)
    details_json: str = "{}"
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    def get_details(self) -> dict:
        return json.loads(self.details_json or "{}")

    def set_details(self, data: dict):
        self.details_json = json.dumps(data or {}, ensure_ascii=False)


class ProxyModel(SQLModel, table=True):
    __tablename__ = "proxies"

    id: Optional[int] = Field(default=None, primary_key=True)
    url: str = Field(unique=True)
    region: str = ""
    success_count: int = 0
    fail_count: int = 0
    is_active: bool = True
    last_checked: Optional[datetime] = None


class SmsPoolBlacklistModel(SQLModel, table=True):
    """SMS 号码池黑名单 - 多次触发 OAS_ERROR / 风控的号码自动加入。"""

    __tablename__ = "sms_pool_blacklist"
    __table_args__ = (
        UniqueConstraint("phone_e164", name="uq_sms_pool_blacklist_phone"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    phone_e164: str = Field(index=True)
    relay_url: str = ""
    relay_host: str = Field(default="", index=True)
    reason: str = ""           # 简短原因码: oas_error / manual / other
    error_code: str = ""       # PayPal 原始错误码
    task_id: str = ""
    fail_count: int = 1
    last_error_message: str = ""
    created_at: datetime = Field(default_factory=_utcnow)
    last_attempted_at: datetime = Field(default_factory=_utcnow)


def save_account(account) -> 'AccountModel':
    """从 base_platform.Account 存入数据库（同平台同邮箱则更新）"""
    from core.account_graph import sync_platform_account_graph

    with Session(engine) as session:
        existing = session.exec(
            select(AccountModel)
            .where(AccountModel.platform == account.platform)
            .where(AccountModel.email == account.email)
        ).first()
        if existing:
            existing.password = account.password
            existing.user_id = account.user_id or ""
            existing.updated_at = _utcnow()
            session.add(existing)
            session.commit()
            session.refresh(existing)
            sync_platform_account_graph(session, existing, account)
            session.commit()
            return existing
        m = AccountModel(
            platform=account.platform,
            email=account.email,
            password=account.password,
            user_id=account.user_id or "",
        )
        session.add(m)
        session.commit()
        session.refresh(m)
        sync_platform_account_graph(session, m, account)
        session.commit()
        return m


LEGACY_ACCOUNT_COLUMNS = (
    "region",
    "token",
    "status",
    "trial_end_time",
    "cashier_url",
    "extra_json",
)


def _load_json(value: str) -> dict:
    try:
        data = json.loads(value or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _accounts_columns() -> set[str]:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "accounts" not in tables:
        return set()
    return {column["name"] for column in inspector.get_columns("accounts")}


def _migrate_legacy_accounts_schema() -> None:
    columns = _accounts_columns()
    if not columns or not any(column in columns for column in LEGACY_ACCOUNT_COLUMNS):
        return

    from core.account_graph import sync_legacy_account_graph

    with engine.begin() as connection:
        rows = connection.exec_driver_sql(
            """
            SELECT
                id,
                platform,
                COALESCE(region, '') AS region,
                COALESCE(token, '') AS token,
                COALESCE(status, 'registered') AS status,
                COALESCE(trial_end_time, 0) AS trial_end_time,
                COALESCE(cashier_url, '') AS cashier_url,
                COALESCE(extra_json, '{}') AS extra_json
            FROM accounts
            """
        ).mappings().all()

    with Session(engine) as session:
        for row in rows:
            sync_legacy_account_graph(
                session,
                account_id=int(row["id"] or 0),
                platform=str(row["platform"] or ""),
                lifecycle_status=str(row["status"] or "registered"),
                region=str(row["region"] or ""),
                legacy_token=str(row["token"] or ""),
                trial_end_time=int(row["trial_end_time"] or 0),
                cashier_url=str(row["cashier_url"] or ""),
                extra=_load_json(str(row["extra_json"] or "{}")),
            )
        session.commit()

    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.exec_driver_sql(
            """
            CREATE TABLE accounts__new (
                id INTEGER NOT NULL PRIMARY KEY,
                platform VARCHAR NOT NULL,
                email VARCHAR NOT NULL,
                password VARCHAR NOT NULL,
                user_id VARCHAR NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )
        connection.exec_driver_sql(
            """
            INSERT INTO accounts__new (id, platform, email, password, user_id, created_at, updated_at)
            SELECT id, platform, email, password, user_id, created_at, updated_at
            FROM accounts
            """
        )
        connection.exec_driver_sql("DROP TABLE accounts")
        connection.exec_driver_sql("ALTER TABLE accounts__new RENAME TO accounts")
        connection.exec_driver_sql("CREATE INDEX ix_accounts_platform ON accounts (platform)")
        connection.exec_driver_sql("CREATE INDEX ix_accounts_email ON accounts (email)")
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def init_db():
    # Import table modules whose models live outside core.db before create_all.
    # API startup normally imports them already, but migration/CLI entrypoints
    # also need a complete schema.
    from core import config_store as _config_store  # noqa: F401

    if DATABASE_URL.startswith("sqlite"):
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
    SQLModel.metadata.create_all(engine)
    from core.account_graph import sync_all_account_graphs
    from infrastructure.provider_definitions_repository import ProviderDefinitionsRepository

    _migrate_legacy_accounts_schema()
    _ensure_column("provider_definitions", "category", "TEXT DEFAULT ''")
    _ensure_column("account_overviews", "codex_status", "TEXT NOT NULL DEFAULT 'not_run'")
    _ensure_column("account_overviews", "codex_task_id", "TEXT NOT NULL DEFAULT ''")
    _ensure_column("account_overviews", "codex_updated_at", "DATETIME")
    _ensure_index("account_overviews", "ix_account_overviews_codex_status", "codex_status")
    _ensure_index("account_overviews", "ix_account_overviews_codex_task_id", "codex_task_id")
    _ensure_composite_index(
        "workbench_runs",
        "ix_workbench_runs_module_created_at",
        ("module_key", "created_at"),
    )
    SQLModel.metadata.create_all(engine)

    with Session(engine) as session:
        ProviderDefinitionsRepository().ensure_seeded()
        _migrate_legacy_provider_keys()
        _migrate_legacy_smsbower_settings()
        _cleanup_non_real_providers()
        _cleanup_empty_provider_settings()
        sync_all_account_graphs(session)
        session.commit()


def _ensure_column(table: str, column: str, col_type: str):
    """给已有表安全地加一列（SQLite 不支持 IF NOT EXISTS ADD COLUMN）。"""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if table not in tables:
        return
    existing = {c["name"] for c in inspector.get_columns(table)}
    if column in existing:
        return
    with engine.begin() as conn:
        conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
    print(f"[DB] 已添加列 {table}.{column}")


def _ensure_index(table: str, name: str, column: str) -> None:
    inspector = inspect(engine)
    if table not in set(inspector.get_table_names()):
        return
    existing = {item["name"] for item in inspector.get_indexes(table)}
    if name in existing:
        return
    with engine.begin() as conn:
        conn.exec_driver_sql(f'CREATE INDEX "{name}" ON "{table}" ("{column}")')


def _ensure_composite_index(table: str, name: str, columns: tuple[str, ...]) -> None:
    inspector = inspect(engine)
    if table not in set(inspector.get_table_names()):
        return
    existing = {item["name"] for item in inspector.get_indexes(table)}
    if name in existing:
        return
    quoted_columns = ", ".join(f'"{column}"' for column in columns)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            f'CREATE INDEX "{name}" ON "{table}" ({quoted_columns})'
        )


def _cleanup_empty_provider_settings():
    """清理 v1.0.7/v1.0.8 中 PR #42 自动创建的空 ProviderSetting。

    判定条件：config / auth / metadata 三个字段都为空 dict 时认为
    用户从未编辑过，可以安全删除。被删后用户能从前端"新增"按钮
    重新选择对应的 provider。"""
    with Session(engine) as session:
        items = session.exec(select(ProviderSettingModel)).all()
        removed = 0
        for item in items:
            config = item.get_config() or {}
            auth = item.get_auth() or {}
            metadata = item.get_metadata() or {}
            if not config and not auth and not metadata:
                session.delete(item)
                removed += 1
        if removed:
            session.commit()


# 旧版 provider_key → 新版 provider_key 映射
_LEGACY_PROVIDER_KEY_MAP: dict[tuple[str, str], str] = {
    # mailbox
    ("mailbox", "moemail"): "moemail_api",
    ("mailbox", "generic_http"): "generic_http_mailbox",
    ("mailbox", "tempmail_lol"): "tempmail_lol_api",
    ("mailbox", "tempmail_web"): "tempmail_web_api",
    ("mailbox", "duckmail"): "duckmail_api",
    ("mailbox", "freemail"): "freemail_api",
    ("mailbox", "cfworker"): "cfworker_admin_api",
    ("mailbox", "testmail"): "testmail_api",
    ("mailbox", "laoudo"): "laoudo_api",
    # sms
    ("sms", "sms_activate"): "sms_activate_api",
    ("sms", "herosms"): "herosms_api",
    ("sms", "smsbower"): "smsbower_api",
    # captcha
    ("captcha", "yescaptcha"): "yescaptcha_api",
    ("captcha", "twocaptcha"): "twocaptcha_api",
}

# 旧版 auth_mode 值 → 新版 auth_mode 值映射
_LEGACY_AUTH_MODE_MAP: dict[str, str] = {
    "endpoint_only": "password",
    "manual_login": "password",
    "bearer_token": "bearer",
    "jwt_token": "token",
    "admin_token": "token",
    "api_key": "apikey",
}


_LEGACY_SMSBOWER_MIGRATION_KEY = "migration.legacy_smsbower_settings.v1"


def _read_legacy_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            value = value[1:-1]
            value = value.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        values[key] = value
    return values


def _migrate_legacy_smsbower_settings() -> None:
    """Import the active legacy Codex SMSBower runtime settings once."""
    from core.config_store import ConfigItem

    data_root = Path(
        os.getenv("APP_DATA_DIR")
        or (Path(__file__).resolve().parent.parent / "data")
    ).expanduser().resolve()
    legacy_env = data_root / "legacy" / "turb-gpt-free-register" / ".env"
    values = _read_legacy_env(legacy_env)
    provider = str(os.getenv("SMS_PROVIDER") or values.get("SMS_PROVIDER") or "").strip().lower()
    if provider not in {"smsbower", "smsbower_api"}:
        return

    config_map = {
        "SMSBOWER_API_BASE": "smsbower_api_base",
        "SMS_COUNTRY": "smsbower_default_country",
        "SMS_COUNTRY_POOL": "smsbower_country_pool",
        "SMS_SERVICE": "smsbower_default_service",
        "SMS_MIN_PRICE": "smsbower_min_price",
        "SMS_MAX_PRICE": "smsbower_max_price",
        "SMS_MAX_RETRIES": "smsbower_max_retries",
        "SMS_CODE_WAIT": "smsbower_code_wait",
        "SMS_POLL_INTERVAL": "smsbower_poll_interval",
        "SMS_REQUEST_TIMEOUT": "smsbower_request_timeout",
    }
    migrated_config = {
        target: str(os.getenv(source) or values.get(source) or "").strip()
        for source, target in config_map.items()
        if str(os.getenv(source) or values.get(source) or "").strip()
    }
    api_key = str(os.getenv("SMS_API_KEY") or values.get("SMS_API_KEY") or "").strip()
    if not migrated_config and not api_key:
        return

    with Session(engine) as session:
        marker = session.get(ConfigItem, _LEGACY_SMSBOWER_MIGRATION_KEY)
        if marker and marker.value == "done":
            return

        item = session.exec(
            select(ProviderSettingModel)
            .where(ProviderSettingModel.provider_type == "sms")
            .where(ProviderSettingModel.provider_key == "smsbower_api")
        ).first()
        if not item:
            item = ProviderSettingModel(
                provider_type="sms",
                provider_key="smsbower_api",
                display_name="SMSBower",
                auth_mode="apikey",
                enabled=True,
                created_at=_utcnow(),
            )

        config = dict(item.get_config() or {})
        for key, value in migrated_config.items():
            if not str(config.get(key) or "").strip():
                config[key] = value
        auth = dict(item.get_auth() or {})
        if api_key and not str(auth.get("smsbower_api_key") or "").strip():
            auth["smsbower_api_key"] = api_key
        metadata = dict(item.get_metadata() or {})
        metadata["legacy_smsbower_env_migrated"] = True

        item.display_name = item.display_name or "SMSBower"
        item.auth_mode = item.auth_mode or "apikey"
        item.enabled = True
        has_default = session.exec(
            select(ProviderSettingModel)
            .where(ProviderSettingModel.provider_type == "sms")
            .where(ProviderSettingModel.is_default == True)  # noqa: E712
        ).first()
        if not has_default or has_default.id == item.id:
            item.is_default = True
        item.set_config(config)
        item.set_auth(auth)
        item.set_metadata(metadata)
        item.updated_at = _utcnow()
        session.add(item)
        if marker:
            marker.value = "done"
            session.add(marker)
        else:
            session.add(ConfigItem(key=_LEGACY_SMSBOWER_MIGRATION_KEY, value="done"))
        session.commit()


def _migrate_legacy_provider_keys():
    """将旧版 provider_key 和 auth_mode 迁移到新版命名。

    同时迁移 provider_settings 和 provider_definitions 两张表。
    如果新 key 已存在则删除旧记录（避免唯一约束冲突）。
    迁移后还会修正 auth_mode 值，使其匹配新版 definition 的有效值。
    """
    with Session(engine) as session:
        migrated = 0

        # 1. 迁移 provider_key
        for (ptype, old_key), new_key in _LEGACY_PROVIDER_KEY_MAP.items():
            # --- provider_settings ---
            old_setting = session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == ptype)
                .where(ProviderSettingModel.provider_key == old_key)
            ).first()
            if old_setting:
                new_setting = session.exec(
                    select(ProviderSettingModel)
                    .where(ProviderSettingModel.provider_type == ptype)
                    .where(ProviderSettingModel.provider_key == new_key)
                ).first()
                if new_setting:
                    session.delete(old_setting)
                else:
                    old_setting.provider_key = new_key
                    session.add(old_setting)
                migrated += 1

            # --- provider_definitions ---
            old_defn = session.exec(
                select(ProviderDefinitionModel)
                .where(ProviderDefinitionModel.provider_type == ptype)
                .where(ProviderDefinitionModel.provider_key == old_key)
            ).first()
            if old_defn:
                new_defn = session.exec(
                    select(ProviderDefinitionModel)
                    .where(ProviderDefinitionModel.provider_type == ptype)
                    .where(ProviderDefinitionModel.provider_key == new_key)
                ).first()
                if new_defn:
                    session.delete(old_defn)
                else:
                    old_defn.provider_key = new_key
                    session.add(old_defn)
                migrated += 1

        if migrated:
            session.commit()
            print(f"[DB] 已迁移 {migrated} 条旧版 provider key")

        # 2. 修正 auth_mode 值
        fixed = 0
        all_settings = session.exec(select(ProviderSettingModel)).all()
        for item in all_settings:
            old_mode = item.auth_mode or ""
            if not old_mode:
                continue
            # 查找对应的 definition
            defn = session.exec(
                select(ProviderDefinitionModel)
                .where(ProviderDefinitionModel.provider_type == item.provider_type)
                .where(ProviderDefinitionModel.provider_key == item.provider_key)
            ).first()
            if not defn:
                continue
            valid_modes = {m.get("value") for m in defn.get_auth_modes()}
            if not valid_modes or old_mode in valid_modes:
                # 当前值已经有效，跳过
                continue
            # 尝试映射
            new_mode = _LEGACY_AUTH_MODE_MAP.get(old_mode)
            if new_mode and new_mode in valid_modes:
                item.auth_mode = new_mode
            elif defn.default_auth_mode:
                item.auth_mode = defn.default_auth_mode
            else:
                continue
            session.add(item)
            fixed += 1

        if fixed:
            session.commit()
            print(f"[DB] 已修正 {fixed} 条旧版 auth_mode")


def _cleanup_non_real_providers():
    """generic_http 不是真实邮箱，从 DB 中清除其 definition 和空 setting。"""
    remove_keys = [("mailbox", "generic_http")]
    with Session(engine) as session:
        for pt, pk in remove_keys:
            setting = session.exec(
                select(ProviderSettingModel)
                .where(ProviderSettingModel.provider_type == pt)
                .where(ProviderSettingModel.provider_key == pk)
            ).first()
            if setting:
                config = setting.get_config() or {}
                auth = setting.get_auth() or {}
                if not config and not auth:
                    session.delete(setting)
            defn = session.exec(
                select(ProviderDefinitionModel)
                .where(ProviderDefinitionModel.provider_type == pt)
                .where(ProviderDefinitionModel.provider_key == pk)
            ).first()
            if defn:
                remaining = session.exec(
                    select(ProviderSettingModel)
                    .where(ProviderSettingModel.provider_type == pt)
                    .where(ProviderSettingModel.provider_key == pk)
                ).first()
                if not remaining:
                    session.delete(defn)
        session.commit()


def get_session():
    with Session(engine) as session:
        yield session
