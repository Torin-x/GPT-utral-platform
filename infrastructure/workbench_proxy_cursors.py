from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Iterable

from sqlalchemy import Column, Index, Integer, String, Table, UniqueConstraint, text
from sqlmodel import SQLModel

from core import db as db_module
from workbenches.proxy_config import normalized_upi_proxy_pool, proxy_pool_fingerprint


_SCHEMA_LOCK = Lock()
_SCHEMA_ENGINES: set[int] = set()
_VALID_ROLES = {"registration", "channel", "promotion"}


# Register the raw-SQL table in shared metadata as well. Production can create
# it lazily, while the repository-wide test fixture can still drop/recreate it
# together with all other application tables.
PROXY_POOL_CURSORS_TABLE = Table(
    "proxy_pool_cursors",
    SQLModel.metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("module_key", String, nullable=False),
    Column("profile_id", Integer, nullable=False),
    Column("pool_role", String, nullable=False),
    Column("pool_fingerprint", String, nullable=False),
    Column("pool_size", Integer, nullable=False),
    Column("cursor_total", Integer, nullable=False, default=0),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    UniqueConstraint(
        "module_key",
        "profile_id",
        "pool_role",
        "pool_fingerprint",
        name="uq_proxy_pool_cursor_version",
    ),
    Index(
        "ix_proxy_pool_cursors_profile_role",
        "module_key",
        "profile_id",
        "pool_role",
    ),
    extend_existing=True,
)


def _utcnow_text() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_role(value: str) -> str:
    role = str(value or "").strip().lower()
    if role not in _VALID_ROLES:
        raise ValueError(
            "proxy pool role must be registration/channel/promotion"
        )
    return role


@dataclass(frozen=True, slots=True)
class ProxyPoolRequest:
    role: str
    pool: str
    reserve_count: int


@dataclass(frozen=True, slots=True)
class ProxyPoolReservation:
    role: str
    fingerprint: str
    pool_size: int
    reserved: int
    start: int
    end: int
    next_index: int

    def serialize(self) -> dict:
        return asdict(self)


class WorkbenchProxyCursorRepository:
    """Database-backed monotonic cursors for canonical UPI proxy pools.

    Rows are versioned by normalized pool fingerprint. This makes reservations
    for an already-running profile snapshot independent from a newly saved
    profile, while a genuinely new pool starts at zero automatically.
    """

    def _ensure_schema(self) -> None:
        engine = db_module.engine
        engine_key = id(engine)
        if engine_key in _SCHEMA_ENGINES:
            return
        with _SCHEMA_LOCK:
            if engine_key in _SCHEMA_ENGINES:
                return
            with engine.begin() as connection:
                connection.exec_driver_sql(
                    """
                    CREATE TABLE IF NOT EXISTS proxy_pool_cursors (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        module_key TEXT NOT NULL,
                        profile_id INTEGER NOT NULL,
                        pool_role TEXT NOT NULL,
                        pool_fingerprint TEXT NOT NULL,
                        pool_size INTEGER NOT NULL,
                        cursor_total INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        CONSTRAINT uq_proxy_pool_cursor_version UNIQUE (
                            module_key, profile_id, pool_role, pool_fingerprint
                        )
                    )
                    """
                )
                connection.exec_driver_sql(
                    """
                    CREATE INDEX IF NOT EXISTS ix_proxy_pool_cursors_profile_role
                    ON proxy_pool_cursors (module_key, profile_id, pool_role)
                    """
                )
            _SCHEMA_ENGINES.add(engine_key)

    @staticmethod
    def _prepare_request(request: ProxyPoolRequest) -> tuple[str, str, int, str, int]:
        role = _normalize_role(request.role)
        pool = normalized_upi_proxy_pool(request.pool)
        pool_size = len(pool.splitlines()) if pool else 0
        if pool_size <= 0:
            raise ValueError(f"{role} proxy pool is empty")
        try:
            reserve_count = int(request.reserve_count)
        except (TypeError, ValueError) as exc:
            raise ValueError("proxy reservation must be an integer") from exc
        if reserve_count < 0:
            raise ValueError("proxy reservation cannot be negative")
        return role, pool, pool_size, proxy_pool_fingerprint(pool), reserve_count

    def reserve_many(
        self,
        profile_id: int,
        requests: Iterable[ProxyPoolRequest],
        *,
        module_key: str = "upi",
    ) -> dict[str, ProxyPoolReservation]:
        self._ensure_schema()
        profile = int(profile_id)
        if profile <= 0:
            raise ValueError("profile_id must be a positive integer")
        module = str(module_key or "upi").strip().lower() or "upi"
        prepared = [self._prepare_request(item) for item in requests]
        roles = [item[0] for item in prepared]
        if len(set(roles)) != len(roles):
            raise ValueError("duplicate proxy pool role in one reservation")
        if not prepared:
            return {}

        now = _utcnow_text()
        reservations: dict[str, ProxyPoolReservation] = {}
        with db_module.engine.begin() as connection:
            for role, _pool, pool_size, fingerprint, reserve_count in prepared:
                connection.execute(
                    text(
                        """
                        INSERT INTO proxy_pool_cursors (
                            module_key, profile_id, pool_role, pool_fingerprint,
                            pool_size, cursor_total, created_at, updated_at
                        ) VALUES (
                            :module_key, :profile_id, :pool_role, :pool_fingerprint,
                            :pool_size, 0, :created_at, :updated_at
                        )
                        ON CONFLICT (
                            module_key, profile_id, pool_role, pool_fingerprint
                        ) DO UPDATE SET
                            pool_size = excluded.pool_size,
                            updated_at = excluded.updated_at
                        """
                    ),
                    {
                        "module_key": module,
                        "profile_id": profile,
                        "pool_role": role,
                        "pool_fingerprint": fingerprint,
                        "pool_size": pool_size,
                        "created_at": now,
                        "updated_at": now,
                    },
                )
                row = connection.execute(
                    text(
                        """
                        UPDATE proxy_pool_cursors
                        SET cursor_total = cursor_total + :reserved,
                            updated_at = :updated_at
                        WHERE module_key = :module_key
                          AND profile_id = :profile_id
                          AND pool_role = :pool_role
                          AND pool_fingerprint = :pool_fingerprint
                        RETURNING cursor_total
                        """
                    ),
                    {
                        "reserved": reserve_count,
                        "updated_at": now,
                        "module_key": module,
                        "profile_id": profile,
                        "pool_role": role,
                        "pool_fingerprint": fingerprint,
                    },
                ).mappings().one()
                end = int(row["cursor_total"])
                start = end - reserve_count
                reservations[role] = ProxyPoolReservation(
                    role=role,
                    fingerprint=fingerprint,
                    pool_size=pool_size,
                    reserved=reserve_count,
                    start=start,
                    end=end,
                    next_index=(end % pool_size) + 1,
                )
        return reservations

    def import_cursor_if_absent(
        self,
        profile_id: int,
        role: str,
        pool: str,
        cursor_total: int,
        *,
        module_key: str = "upi",
    ) -> ProxyPoolReservation:
        """Seed a legacy absolute cursor once without rewinding live progress."""

        self._ensure_schema()
        normalized_role, _pool, pool_size, fingerprint, _ = self._prepare_request(
            ProxyPoolRequest(role=role, pool=pool, reserve_count=0)
        )
        profile = int(profile_id)
        if profile <= 0:
            raise ValueError("profile_id must be a positive integer")
        cursor = max(0, int(cursor_total))
        module = str(module_key or "upi").strip().lower() or "upi"
        now = _utcnow_text()
        with db_module.engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO proxy_pool_cursors (
                        module_key, profile_id, pool_role, pool_fingerprint,
                        pool_size, cursor_total, created_at, updated_at
                    ) VALUES (
                        :module_key, :profile_id, :pool_role, :pool_fingerprint,
                        :pool_size, :cursor_total, :created_at, :updated_at
                    )
                    ON CONFLICT (
                        module_key, profile_id, pool_role, pool_fingerprint
                    ) DO NOTHING
                    """
                ),
                {
                    "module_key": module,
                    "profile_id": profile,
                    "pool_role": normalized_role,
                    "pool_fingerprint": fingerprint,
                    "pool_size": pool_size,
                    "cursor_total": cursor,
                    "created_at": now,
                    "updated_at": now,
                },
            )
            row = connection.execute(
                text(
                    """
                    SELECT cursor_total
                    FROM proxy_pool_cursors
                    WHERE module_key = :module_key
                      AND profile_id = :profile_id
                      AND pool_role = :pool_role
                      AND pool_fingerprint = :pool_fingerprint
                    """
                ),
                {
                    "module_key": module,
                    "profile_id": profile,
                    "pool_role": normalized_role,
                    "pool_fingerprint": fingerprint,
                },
            ).mappings().one()
        current = int(row["cursor_total"])
        return ProxyPoolReservation(
            role=normalized_role,
            fingerprint=fingerprint,
            pool_size=pool_size,
            reserved=0,
            start=current,
            end=current,
            next_index=(current % pool_size) + 1,
        )

    def get_cursor(
        self,
        profile_id: int,
        role: str,
        pool: str,
        *,
        module_key: str = "upi",
    ) -> ProxyPoolReservation | None:
        self._ensure_schema()
        normalized_role, _pool, pool_size, fingerprint, _ = self._prepare_request(
            ProxyPoolRequest(role=role, pool=pool, reserve_count=0)
        )
        with db_module.engine.begin() as connection:
            row = connection.execute(
                text(
                    """
                    SELECT cursor_total
                    FROM proxy_pool_cursors
                    WHERE module_key = :module_key
                      AND profile_id = :profile_id
                      AND pool_role = :pool_role
                      AND pool_fingerprint = :pool_fingerprint
                    """
                ),
                {
                    "module_key": str(module_key or "upi").strip().lower() or "upi",
                    "profile_id": int(profile_id),
                    "pool_role": normalized_role,
                    "pool_fingerprint": fingerprint,
                },
            ).mappings().first()
        if row is None:
            return None
        current = int(row["cursor_total"])
        return ProxyPoolReservation(
            role=normalized_role,
            fingerprint=fingerprint,
            pool_size=pool_size,
            reserved=0,
            start=current,
            end=current,
            next_index=(current % pool_size) + 1,
        )


workbench_proxy_cursors = WorkbenchProxyCursorRepository()
