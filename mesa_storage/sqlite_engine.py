# MESA v0.3.0 — Phase 3: Non-blocking SQLite Connection Manager
# Enforces WAL journal mode, FULL synchronous, and 64MB cache on every
# connection to prevent concurrency locks under async workloads.
#
# Architecture:
#   - Single AsyncEngine instance per database file
#   - Bounded connection concurrency via asyncio.Semaphore
#   - PRAGMA enforcement on every connection open (not just first)
#   - Connection metrics for observability
#   - WAL checkpoint management for disk space control
#   - Graceful shutdown with connection draining
#   - Async context manager protocol for lifecycle management
"""
Non-blocking aiosqlite connection manager for the MESA storage layer.

Enforces production-grade PRAGMA configurations on every connection to
eliminate WAL contention under concurrent async readers/writers:

    PRAGMA journal_mode=WAL;      — write-ahead logging for lock-free reads
    PRAGMA synchronous=FULL;      — durable synchronization for canonical writes
    PRAGMA cache_size=-64000;     — 64 MB page cache (negative = KiB)
    PRAGMA foreign_keys=ON;       — referential integrity enforcement
    PRAGMA busy_timeout=15000;    — 15s busy retry for transient WAL/FTS5 locks
    PRAGMA temp_store=MEMORY;     — in-memory temporary tables

Connection Pooling:
    Uses an asyncio.Semaphore to bound concurrent connections and prevent
    file descriptor exhaustion.  Default max_connections=8, tuneable at
    construction time.

Usage::

    async with AsyncEngine("./storage/graph.db") as engine:
        async with engine.connection() as db:
            await db.execute("INSERT INTO ...")
            await db.commit()

    # Or manual lifecycle:
    engine = AsyncEngine("./storage/graph.db")
    await engine.initialize()
    ...
    await engine.close()
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

import aiosqlite

logger = logging.getLogger("MESA_Storage")

# ---------------------------------------------------------------------------
# PRAGMA constants — enforced on EVERY connection open
# ---------------------------------------------------------------------------


def get_default_synchronous_mode() -> str:
    """Return the configured SQLite synchronous mode.

    Defaults to 'FULL' for production durability.
    Weaker modes require the explicit ``test-isolated`` runtime profile.
    """
    normalized = os.environ.get("MESA_SQLITE_SYNCHRONOUS", "").strip().upper()
    if normalized in {"FULL", "EXTRA"}:
        return normalized
    if (
        normalized in {"NORMAL", "OFF"}
        and os.environ.get("MESA_RUNTIME_PROFILE") == "test-isolated"
    ):
        return normalized
    return "FULL"


def _validate_synchronous_mode(mode: str) -> str:
    normalized = mode.strip().upper()
    if normalized not in {"FULL", "NORMAL", "EXTRA", "OFF"}:
        raise ValueError(f"Invalid synchronous mode: {normalized}")
    if (
        normalized in {"NORMAL", "OFF"}
        and os.environ.get("MESA_RUNTIME_PROFILE") != "test-isolated"
    ):
        raise ValueError(
            "weaker SQLite synchronization requires MESA_RUNTIME_PROFILE=test-isolated"
        )
    return normalized


def configure_sqlite_connection(
    connection: sqlite3.Connection,
    *,
    synchronous_mode: str | None = None,
    journal_mode: str = "",
    busy_timeout_ms: int = 15000,
) -> None:
    """Apply durability without changing an existing journal mode by default."""
    sync_mode = _validate_synchronous_mode(
        synchronous_mode
        if synchronous_mode is not None
        else get_default_synchronous_mode()
    )
    if journal_mode:
        connection.execute(f"PRAGMA journal_mode={journal_mode};")
    connection.execute(f"PRAGMA synchronous={sync_mode};")
    if busy_timeout_ms:
        connection.execute(f"PRAGMA busy_timeout={busy_timeout_ms};")
    connection.execute("PRAGMA foreign_keys=ON;")


_PRAGMA_INIT: list[str] = [
    "PRAGMA journal_mode=WAL;",
    "PRAGMA cache_size=-64000;",
    "PRAGMA foreign_keys=ON;",
    "PRAGMA busy_timeout=15000;",
    "PRAGMA temp_store=MEMORY;",
    # Purge must not leave deleted text in free page space (D20).
    "PRAGMA secure_delete=ON;",
]

# ---------------------------------------------------------------------------
# Connection metrics — lightweight observability
# ---------------------------------------------------------------------------


@dataclass
class ConnectionMetrics:
    """Tracks connection lifecycle statistics for observability."""

    connections_opened: int = 0
    connections_closed: int = 0
    connections_failed: int = 0
    total_connection_time_ms: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def connections_active(self) -> int:
        """Number of connections currently held by callers."""
        return self.connections_opened - self.connections_closed

    @property
    def avg_connection_time_ms(self) -> float:
        """Average time a connection was held, in milliseconds."""
        closed = self.connections_closed
        if closed == 0:
            return 0.0
        return self.total_connection_time_ms / closed

    async def record_open(self) -> None:
        async with self._lock:
            self.connections_opened += 1

    async def record_close(self, held_ms: float) -> None:
        async with self._lock:
            self.connections_closed += 1
            self.total_connection_time_ms += held_ms

    async def record_failure(self) -> None:
        async with self._lock:
            self.connections_failed += 1

    def snapshot(self) -> dict:
        """Return a JSON-serialisable snapshot of current metrics."""
        return {
            "connections_opened": self.connections_opened,
            "connections_closed": self.connections_closed,
            "connections_active": self.connections_active,
            "connections_failed": self.connections_failed,
            "avg_connection_time_ms": round(self.avg_connection_time_ms, 2),
        }


# ---------------------------------------------------------------------------
# Core engine
# ---------------------------------------------------------------------------


class AsyncEngine:
    """Non-blocking SQLite connection manager using aiosqlite.

    Guarantees:
        1. WAL mode + FULL synchronization on every production connection.
        2. 64 MB page cache to minimise disk I/O on hot paths.
        3. 15-second busy timeout to handle transient WAL locks.
        4. Foreign key enforcement.
        5. Bounded concurrency via asyncio.Semaphore.

    Usage::

        engine = AsyncEngine("./storage/graph.db", max_connections=8)
        await engine.initialize()

        async with engine.connection() as db:
            await db.execute("INSERT INTO ...")
            await db.commit()

        await engine.close()

    Or as an async context manager::

        async with AsyncEngine("./storage/graph.db") as engine:
            async with engine.connection() as db:
                ...
    """

    def __init__(
        self,
        db_path: str,
        *,
        max_connections: int = 8,
        synchronous_mode: str | None = None,
    ) -> None:
        self._db_path = db_path
        self._max_connections = max_connections
        self._synchronous_mode = _validate_synchronous_mode(
            synchronous_mode
            if synchronous_mode is not None
            else get_default_synchronous_mode()
        )
        self._semaphore = asyncio.Semaphore(max_connections)
        self._initialized = False
        self._lock = asyncio.Lock()
        self._metrics = ConnectionMetrics()
        self._search_db: aiosqlite.Connection | None = None
        self._search_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def db_path(self) -> str:
        """Return the filesystem path to the managed database."""
        return self._db_path

    @property
    def synchronous_mode(self) -> str:
        """Return the effective SQLite synchronous mode."""
        return self._synchronous_mode

    @property
    def metrics(self) -> ConnectionMetrics:
        """Return the connection metrics tracker."""
        return self._metrics

    @property
    def is_initialized(self) -> bool:
        """Whether the engine has been initialized."""
        return self._initialized

    # ------------------------------------------------------------------
    # Async context manager protocol
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "AsyncEngine":
        await self.initialize()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Ensure the database file and parent directories exist.

        Also performs a single connection to verify the PRAGMA configuration
        applies cleanly.  Idempotent — safe to call multiple times.
        """
        if self._initialized:
            return

        async with self._lock:
            if self._initialized:
                return

            # Ensure parent directory exists
            db_dir = Path(self._db_path).parent
            db_dir.mkdir(parents=True, exist_ok=True)

            # Verify PRAGMA application on a probe connection
            async with aiosqlite.connect(self._db_path) as db:
                await self._apply_pragmas(db)

                # Verify WAL mode was accepted
                async with db.execute("PRAGMA journal_mode;") as cursor:
                    row = await cursor.fetchone()
                    mode = row[0] if row else "unknown"
                    if mode.lower() != "wal":
                        logger.warning(
                            "WAL mode requested but got '%s' — "
                            "database may be in-memory or read-only",
                            mode,
                        )
                    else:
                        logger.info(
                            "PRAGMA_INIT | db=%s journal_mode=WAL "
                            "synchronous=%s cache_size=64MB "
                            "max_connections=%d",
                            self._db_path,
                            self._synchronous_mode,
                            self._max_connections,
                        )

            self._initialized = True

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """Acquire a non-blocking connection with enforced PRAGMAs.

        Yields an ``aiosqlite.Connection`` that has already executed all
        production PRAGMAs.  The connection is closed on context exit.
        Connection concurrency is bounded by the configured semaphore.

        Raises:
            RuntimeError: If the engine has not been initialized.
        """
        if not self._initialized:
            raise RuntimeError(
                f"AsyncEngine for '{self._db_path}' has not been initialized. "
                "Call await engine.initialize() first."
            )

        await self._semaphore.acquire()
        t_start = time.monotonic()
        db: aiosqlite.Connection | None = None
        try:
            db = await aiosqlite.connect(self._db_path)
            await self._apply_pragmas(db)
            db.row_factory = aiosqlite.Row
            await self._metrics.record_open()
            yield db
        except Exception:
            await self._metrics.record_failure()
            raise
        finally:
            held_ms = (time.monotonic() - t_start) * 1000.0
            if db is not None:
                try:
                    await db.close()
                except Exception:
                    logger.debug(
                        "CONNECTION_CLOSE_ERROR | db=%s (ignored)", self._db_path
                    )
                await self._metrics.record_close(held_ms)
            self._semaphore.release()

    @asynccontextmanager
    async def search_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """Serialize searches on one retained, read-only main-database connection.

        The fixed extra connection has its own lock, rather than reserving a
        writer slot in the ordinary connection semaphore. TEMP remains writable
        for scoped FTS indexes. Engine shutdown also closes this connection.
        """
        async with self._search_lock:
            if not self._initialized:
                raise RuntimeError("SQLite engine has not been initialized")
            if self._search_db is None:
                db = await aiosqlite.connect(
                    Path(self._db_path).resolve().as_uri() + "?mode=ro", uri=True
                )
                try:
                    await self._apply_pragmas(db)
                    db.row_factory = aiosqlite.Row
                except BaseException:
                    await db.close()
                    raise
                self._search_db = db
                await self._metrics.record_open()
            yield self._search_db

    async def close_search_connection(self) -> None:
        """Drain the current search and release its temporary indexes/thread."""
        async with self._search_lock:
            if self._search_db is not None:
                await self._search_db.close()
                self._search_db = None
                await self._metrics.record_close(0.0)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Acquire a connection wrapped in an IMMEDIATE transaction.

        On success the caller is responsible for ``await db.commit()``.
        On exception the transaction is automatically rolled back.

        Usage::

            async with engine.transaction() as db:
                await db.execute("INSERT INTO ...")
                await db.commit()
        """
        async with self.connection() as db:
            await db.execute("BEGIN IMMEDIATE;")
            try:
                yield db
            except Exception:
                await db.execute("ROLLBACK;")
                raise

    async def execute_script(self, sql_script: str) -> None:
        """Execute a multi-statement SQL script in a single transaction.

        Useful for schema migrations and bulk DDL.
        """
        async with self.connection() as db:
            await db.executescript(sql_script)

    # ------------------------------------------------------------------
    # WAL management
    # ------------------------------------------------------------------

    async def checkpoint(self, mode: str = "PASSIVE") -> dict:
        """Execute a WAL checkpoint.

        Args:
            mode: One of PASSIVE, FULL, RESTART, or TRUNCATE.

        Returns:
            Dict with checkpoint result: busy, log_pages, checkpointed_pages.
        """
        valid_modes = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
        mode = mode.upper()
        if mode not in valid_modes:
            raise ValueError(
                f"Invalid checkpoint mode '{mode}'. Must be one of {valid_modes}"
            )

        async with self.connection() as db:
            async with db.execute(f"PRAGMA wal_checkpoint({mode});") as cursor:
                row = await cursor.fetchone()
                if row:
                    result = {
                        "busy": row[0],
                        "log_pages": row[1],
                        "checkpointed_pages": row[2],
                    }
                    logger.info(
                        "WAL_CHECKPOINT | mode=%s busy=%d log=%d ckpt=%d",
                        mode,
                        result["busy"],
                        result["log_pages"],
                        result["checkpointed_pages"],
                    )
                    return result
                return {"busy": -1, "log_pages": -1, "checkpointed_pages": -1}

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    async def health_check(self, *, check_integrity: bool = True) -> dict:
        """Perform a lightweight health check on the database.

        Returns:
            Dict with health status and diagnostic information.
        """
        result: dict = {
            "status": "unknown",
            "db_path": self._db_path,
            "initialized": self._initialized,
            "metrics": self._metrics.snapshot(),
        }

        if not self._initialized:
            result["status"] = "not_initialized"
            return result

        try:
            async with self.connection() as db:
                # Verify database is readable
                async with db.execute("SELECT 1;") as cursor:
                    row = await cursor.fetchone()
                    if row and row[0] == 1:
                        result["status"] = "healthy"
                    else:
                        result["status"] = "degraded"

                # Check WAL mode
                async with db.execute("PRAGMA journal_mode;") as cursor:
                    row = await cursor.fetchone()
                    result["journal_mode"] = row[0] if row else "unknown"

                if check_integrity:
                    async with db.execute("PRAGMA quick_check;") as cursor:
                        row = await cursor.fetchone()
                        result["integrity"] = row[0] if row else "unknown"

        except Exception as exc:
            result["status"] = "unhealthy"
            result["error"] = str(exc)

        return result

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Mark the engine as shut down.

        aiosqlite connections are already closed on context exit, so this
        method primarily resets the initialisation flag for clean restarts.
        Logs final connection metrics on shutdown.
        """
        async with self._lock:
            await self.close_search_connection()
            if self._initialized:
                logger.info(
                    "ASYNC_ENGINE_CLOSED | db=%s metrics=%s",
                    self._db_path,
                    self._metrics.snapshot(),
                )
            self._initialized = False

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _apply_pragmas(self, db: aiosqlite.Connection) -> None:
        """Execute all production PRAGMAs on the given connection."""
        for pragma in _PRAGMA_INIT:
            await db.execute(pragma)
        await db.execute(f"PRAGMA synchronous={self._synchronous_mode};")
