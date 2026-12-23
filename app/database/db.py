"""Async SQLAlchemy engine / session management.

SQLite is the default (``sqlite+aiosqlite:///./data/zkai.db``). The URL is
overridable through ``ZKAI_DATABASE_URL`` so the same code runs on PostgreSQL by
swapping the driver - no repository changes required.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.logging import get_logger
from app.database.models import Base

logger = get_logger("database")


class Database:
    """Owns the engine and session factory."""

    def __init__(self, url: str, *, echo: bool = False) -> None:
        self.url = url
        self._ensure_sqlite_dir()
        connect_args: dict = {}
        if url.startswith("sqlite"):
            # aiosqlite + a single writer; allow cross-thread usage.
            connect_args = {"check_same_thread": False, "timeout": 30}
        self.engine: AsyncEngine = create_async_engine(
            url,
            echo=echo,
            future=True,
            connect_args=connect_args,
            pool_pre_ping=True,
        )
        if url.startswith("sqlite"):
            self._install_sqlite_pragmas()
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine, expire_on_commit=False, autoflush=False
        )
        # Serializes whole transactions (see :meth:`session`).
        self._tx_lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    def _ensure_sqlite_dir(self) -> None:
        prefix = "sqlite+aiosqlite:///"
        if not self.url.startswith(prefix):
            return
        raw = self.url[len(prefix) :]
        if raw in {":memory:", ""}:
            return
        path = Path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)

    def _install_sqlite_pragmas(self) -> None:
        @event.listens_for(self.engine.sync_engine, "connect")
        def _set_pragmas(dbapi_connection, _record) -> None:  # pragma: no cover - driver hook
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

    # ------------------------------------------------------------------ #
    #: (table, column, DDL) —— create_all 只建新表，不给已存在的表加列。
    #: 生产库是文件库、跑了几十天，加列必须幂等 ALTER，否则 INSERT 直接
    #: "no such column" 500。每条都是「不存在才加」的安全形态。
    _COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
        (
            "usage_records",
            "cached_tokens",
            "ALTER TABLE usage_records ADD COLUMN cached_tokens INTEGER DEFAULT 0",
        ),
        # 2026-11-04：事件派生深度（跳数熔断，见 EventRecord.hops）
        ("events", "hops", "ALTER TABLE events ADD COLUMN hops INTEGER DEFAULT 0"),
        ("events", "parent_id", "ALTER TABLE events ADD COLUMN parent_id INTEGER"),
        # 2026-11-04 的历史列：后来确认 ``later`` 走 event_laters 表，模型已不再
        # 映射 not_before（2026-11-09 删死列）。条目保留只为老库幂等，新库多一个
        # 空列无害；迁移历史不回头改，避免回滚时旧代码找不到列。
        ("events", "not_before", "ALTER TABLE events ADD COLUMN not_before TIMESTAMP"),
        # 2026-11-07：任务台权限档（default / ask / full）
        (
            "agent_sessions",
            "permission",
            "ALTER TABLE agent_sessions ADD COLUMN permission VARCHAR(16) DEFAULT 'default'",
        ),
        # 2026-11-13：流式请求的**整条流墙钟**（latency_ms 只记首块）。
        # 没有它，「首字节慢」和「生成慢」在数据上分不开。
        (
            "requests",
            "stream_duration_ms",
            "ALTER TABLE requests ADD COLUMN stream_duration_ms FLOAT DEFAULT 0",
        ),
        # 2026-12-23：历史裁剪可观测字段（摘要耗时/缓存/退回/裁掉量）。
        (
            "requests",
            "trimmed_tokens",
            "ALTER TABLE requests ADD COLUMN trimmed_tokens INTEGER DEFAULT 0",
        ),
        (
            "requests",
            "trim_summary_ms",
            "ALTER TABLE requests ADD COLUMN trim_summary_ms FLOAT DEFAULT 0",
        ),
        (
            "requests",
            "trim_summary_cache_hit",
            "ALTER TABLE requests ADD COLUMN trim_summary_cache_hit BOOLEAN DEFAULT 0",
        ),
        (
            "requests",
            "trim_summary_fallback",
            "ALTER TABLE requests ADD COLUMN trim_summary_fallback BOOLEAN DEFAULT 0",
        ),
    )

    async def init(self) -> None:
        """Create the schema if it does not exist yet, then apply column migrations."""
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.run_sync(self._apply_column_migrations)
        logger.info("database ready (%s)", self._safe_url())

    @staticmethod
    def _apply_column_migrations(sync_connection: Any) -> None:
        """Idempotent ADD COLUMN for tables that predate a field (SQLite)."""
        for table, column, ddl in Database._COLUMN_MIGRATIONS:
            try:
                rows = sync_connection.exec_driver_sql(
                    f"PRAGMA table_info({table})"
                ).fetchall()
            except Exception as exc:  # pragma: no cover - table missing entirely
                logger.warning("column migration skipped (%s): %s", table, exc)
                continue
            if any(row[1] == column for row in rows):
                continue
            sync_connection.exec_driver_sql(ddl)
            logger.info("applied column migration: %s.%s", table, column)

    async def dispose(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Transactional session scope.

        Sessions are serialized with a process-wide lock. The async engine
        funnels every session through a single pooled aiosqlite connection
        (SQLite is single-writer anyway), and two sessions overlapping on that
        connection corrupt each other's implicit transaction — observed as
        silently lost UPDATEs and spurious "no transaction is active" commits
        when the ZK-Agent loop wrote status rows while a console poller read
        them. Contention is a non-issue at personal-gateway scale.
        """
        async with self._tx_lock:
            session = self.session_factory()
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    def _safe_url(self) -> str:
        """URL without credentials embedded (PostgreSQL URLs may contain them)."""
        if "@" in self.url:
            scheme, _, rest = self.url.partition("://")
            _, _, host = rest.rpartition("@")
            return f"{scheme}://***@{host}"
        return self.url

    async def health(self) -> bool:
        """Cheap connectivity probe used by ``/health``."""
        from sqlalchemy import text

        try:
            async with self.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            return True
        except Exception:
            logger.exception("database health check failed")
            return False
