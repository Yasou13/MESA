"""Async executor-backed LanceDB projection storage.

SQLite/MemoryDAO owns canonical mutation and source ownership. VectorEngine
permits legacy/provider calls without full scope or identity. Canonical V4
callers must supply explicit scope and compatible full embedding-space identity;
agent_id alone is not the V4 tenant authorization boundary. Tables retain
dimension-specific physical layouts, while identity fences prevent mixing
provider/model/revision/dimension/normalization spaces.

Use the public V4 API/SDK and canonical EmbeddingService for application code.
Direct engine use is a storage-provider integration seam and requires correctly
provisioned vectors, scope filters, lifecycle and ownership. Executor offloading
reduces event-loop blocking; it is not a universal latency guarantee.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
import typing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

import pyarrow as pa

if typing.TYPE_CHECKING:
    import lancedb

logger = logging.getLogger("MESA_Storage")

# ---------------------------------------------------------------------------
# Default configuration constants
# ---------------------------------------------------------------------------

_DEFAULT_METRIC = "cosine"
_DEFAULT_TABLE_PREFIX = "mesa_vectors_"
_MAX_WORKERS = 4
# Each merge_insert creates a Lance dataset version per table, regardless of
# row count. The real soak showed that allowing hundreds of versions to accumulate makes
# both metadata memory and query latency grow rapidly. 128 gave the best
# measured tradeoff: bounded active fragments without the maintenance-induced
# write-latency spikes observed at 32 and 64.
_DEFAULT_MAINTENANCE_MUTATION_THRESHOLD = 128
# The mutation threshold itself is the default rate limiter. Deployments that
# need a wider interval can opt in, accepting that a later mutation triggers
# deferred maintenance.
_DEFAULT_MAINTENANCE_MIN_INTERVAL_SECONDS = 0.0
_DEFAULT_MAINTENANCE_CLEANUP_OLDER_THAN = timedelta(days=7)
_DEFAULT_MAINTENANCE_FAILURE_RETRY_SECONDS = 60.0
_SCOPE_BACKFILL_BATCH_SIZE = 2_048

EmbeddingProvider = Callable[[str], Awaitable[list[float]]]


class EmbeddingServicePort(Protocol):
    """Storage-facing structural contract; implementation lives above storage."""

    def identity(self) -> Any: ...

    @property
    def is_operational(self) -> bool: ...

    def embed_document(self, text: str) -> list[float]: ...

    def embed_batch(self, texts: list[str]) -> list[list[float]]: ...

    async def aembed_document(self, text: str) -> list[float]: ...

    async def aembed_query(self, text: str) -> list[float]: ...

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]: ...


class SemanticRuntimeDisabledError(RuntimeError):
    """Semantic retrieval is intentionally unavailable in this runtime."""


class VectorSearchError(RuntimeError):
    """A vector lookup could not produce a trustworthy result."""


class EmbeddingMigrationRequiredError(VectorSearchError):
    """Active vectors use an embedding dimension that cannot answer this query."""


# Strict allowlist for values interpolated into LanceDB WHERE clauses.
# LanceDB does not support parameterised binding, so all filter values
# must be sanitised against injection at the engine boundary.
_SAFE_FILTER_VALUE_RE = re.compile(r"^[a-zA-Z0-9_\-\.@:]+$")


def _validate_filter_value(value: str, field_name: str) -> None:
    """Reject values that could manipulate LanceDB filter expressions.

    Raises:
        ValueError: If the value contains characters outside the strict
                    allowlist (alphanumeric, underscore, hyphen, dot, @, colon).
    """
    if not _SAFE_FILTER_VALUE_RE.match(value):
        raise ValueError(
            f"{field_name} contains unsafe characters for LanceDB filter: {value!r}"
        )


def vector_scope_key(tenant_id: str, dataset_id: str) -> str:
    """Identify a physical dataset within its SQLite tenant."""
    return hashlib.sha256(f"{len(tenant_id)}:{tenant_id}{dataset_id}".encode()).hexdigest()


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@dataclass
class VectorMetrics:
    """Lightweight observability for vector operations."""

    upserts: int = 0
    searches: int = 0
    soft_deletes: int = 0
    errors: int = 0
    maintenance_runs: int = 0
    maintenance_failures: int = 0
    total_search_time_ms: float = 0.0
    total_maintenance_time_ms: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def avg_search_time_ms(self) -> float:
        if self.searches == 0:
            return 0.0
        return self.total_search_time_ms / self.searches

    def snapshot(self) -> dict:
        return {
            "upserts": self.upserts,
            "searches": self.searches,
            "soft_deletes": self.soft_deletes,
            "errors": self.errors,
            "avg_search_time_ms": round(self.avg_search_time_ms, 2),
            "maintenance_runs": self.maintenance_runs,
            "maintenance_failures": self.maintenance_failures,
            "avg_maintenance_time_ms": (
                round(self.total_maintenance_time_ms / self.maintenance_runs, 2)
                if self.maintenance_runs
                else 0.0
            ),
        }


# ---------------------------------------------------------------------------
# PyArrow schema factory
# ---------------------------------------------------------------------------


def _build_schema(dimension: int) -> pa.Schema:
    """Build a strict PyArrow schema for a given embedding dimension.

    Every record is linked to the SQLite graph via node_id and scoped
    to an agent_id for row-level isolation.
    """
    return pa.schema(
        [
            pa.field("node_id", pa.string(), nullable=False),
            pa.field("agent_id", pa.string(), nullable=False),
            pa.field("embedding", pa.list_(pa.float32(), dimension), nullable=False),
            pa.field("content_hash", pa.string(), nullable=True),
            pa.field("created_at", pa.string(), nullable=False),
            pa.field("expired_at", pa.string(), nullable=True),
            pa.field("scope_key", pa.string(), nullable=True),
        ]
    )


# ---------------------------------------------------------------------------
# Core engine
# ---------------------------------------------------------------------------


class VectorEngine:
    """Async-safe, disk-backed vector storage engine using LanceDB.

    All LanceDB synchronous calls are offloaded to a bounded
    ``ThreadPoolExecutor`` via ``asyncio.run_in_executor`` to guarantee
    the main event loop is never blocked during disk I/O.

    Guarantees:
        1. Every record carries ``node_id`` (FK to SQLite nodes.id) and
           ``agent_id`` for mandatory row-level tenant isolation.
        2. Cosine distance metric for all similarity searches.
        3. Soft-delete via ``expired_at`` column — active records have
           ``expired_at IS NULL``.
        4. Dimension-partitioned tables (``mesa_vectors_{dim}``) to
           support heterogeneous embedding models.
    """

    def __init__(
        self,
        uri: str,
        *,
        max_workers: int = _MAX_WORKERS,
        metric: str = _DEFAULT_METRIC,
        allow_model_loading: bool = False,
        embedding_provider: EmbeddingProvider | None = None,
        local_embedding_model: str = "BAAI/bge-m3",
        embedding_service: EmbeddingServicePort | None = None,
        maintenance_enabled: bool = True,
        maintenance_mutation_threshold: int = _DEFAULT_MAINTENANCE_MUTATION_THRESHOLD,
        maintenance_min_interval_seconds: float = _DEFAULT_MAINTENANCE_MIN_INTERVAL_SECONDS,
        maintenance_cleanup_older_than: (
            timedelta | None
        ) = _DEFAULT_MAINTENANCE_CLEANUP_OLDER_THAN,
        maintenance_failure_retry_seconds: float = _DEFAULT_MAINTENANCE_FAILURE_RETRY_SECONDS,
    ) -> None:
        if maintenance_mutation_threshold < 1:
            raise ValueError("maintenance_mutation_threshold must be at least 1")
        if maintenance_min_interval_seconds < 0:
            raise ValueError("maintenance_min_interval_seconds cannot be negative")
        if maintenance_failure_retry_seconds < 0:
            raise ValueError("maintenance_failure_retry_seconds cannot be negative")
        self._uri = uri
        self._metric = metric
        self._max_workers = max_workers
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="mesa_vec",
        )
        self._db: lancedb.db.LanceDBConnection | None = None
        self._tables: dict[str, Any] = {}
        self._table_lock = threading.Lock()
        self._scoped_ids_cache: tuple[
            tuple[str, int, str, frozenset[str]], frozenset[str], bool
        ] | None = None
        self._mutation_lock = asyncio.Lock()
        # Public write paths hold _mutation_lock for the whole optimize, so
        # optimization cannot overlap a mutation in this engine. This separate
        # lock makes the accounting safe if a future path uses this seam too.
        self._maintenance_lock = asyncio.Lock()
        self._maintenance_enabled = maintenance_enabled
        self._maintenance_mutation_threshold = maintenance_mutation_threshold
        self._maintenance_min_interval_seconds = maintenance_min_interval_seconds
        self._maintenance_cleanup_older_than = maintenance_cleanup_older_than
        self._maintenance_failure_retry_seconds = maintenance_failure_retry_seconds
        self._mutations_since_maintenance: dict[str, int] = {}
        self._maintenance_last_attempt: dict[str, float] = {}
        self._maintenance_last_failure: dict[str, float] = {}
        self._initialized = False
        self._init_lock = asyncio.Lock()
        self._metrics = VectorMetrics()
        self._embedding_provider = embedding_provider
        self._embedding_provider_operational = False
        self._local_embedding_model = local_embedding_model
        self._embedding_service = embedding_service
        # Retained as a constructor compatibility argument only.  Service
        # composition belongs to the API/worker/rebuild boundary; storage must
        # never import or select an embedding implementation.
        _ = allow_model_loading

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def uri(self) -> str:
        return self._uri

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def semantic_configured(self) -> bool:
        """Whether semantic embedding service/provider has been configured."""
        return (
            self._embedding_provider is not None or self._embedding_service is not None
        )

    @property
    def semantic_operational(self) -> bool:
        """Whether this process can operationally create query embeddings."""
        if self._embedding_provider is not None:
            return self._embedding_provider_operational
        if self._embedding_service is not None:
            return getattr(self._embedding_service, "is_operational", True)
        return False

    @property
    def semantic_runtime_available(self) -> bool:
        """Whether this process can create query embeddings."""
        return self.semantic_operational

    @property
    def embedding_identity(self) -> Any | None:
        """Return the identity of the service that actually produces vectors."""
        if self._embedding_service is None:
            return None
        return self._embedding_service.identity()

    @property
    def metrics(self) -> VectorMetrics:
        return self._metrics

    # ------------------------------------------------------------------
    # Async context manager
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "VectorEngine":
        await self.initialize()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore[no-untyped-def]
        await self.close()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """Connect to LanceDB and prepare the storage directory.

        Idempotent — safe to call multiple times.
        """
        if self._initialized:
            return

        async with self._init_lock:
            if self._initialized:
                return

            loop = asyncio.get_running_loop()
            self._db = await loop.run_in_executor(self._executor, self._sync_connect)
            self._initialized = True
            logger.info(
                "VECTOR_ENGINE_INIT | uri=%s metric=%s workers=%d",
                self._uri,
                self._metric,
                self._max_workers,
            )

    def _sync_connect(self) -> "lancedb.db.LanceDBConnection":
        """Synchronous LanceDB connection (runs in executor)."""
        import lancedb

        Path(self._uri).mkdir(parents=True, exist_ok=True)

        return lancedb.connect(self._uri)

    def _sync_get_or_create_table(self, dimension: int) -> Any:
        """Get or create a dimension-partitioned table (thread-safe)."""
        table_name = f"{_DEFAULT_TABLE_PREFIX}{dimension}"
        schema = _build_schema(dimension)
        assert self._db is not None

        try:
            return self._db.open_table(table_name)
        except (FileNotFoundError, ValueError):
            return self._db.create_table(table_name, schema=schema)

    def _legacy_scope_tables(self) -> list[Any]:
        assert self._db is not None
        tables = [
            self._db.open_table(name)
            for name in self._list_table_names()
            if name.startswith(_DEFAULT_TABLE_PREFIX)
        ]
        return [table for table in tables if "scope_key" not in table.schema.names]

    async def needs_scope_backfill(self) -> bool:
        loop = asyncio.get_running_loop()
        return bool(await loop.run_in_executor(self._executor, self._legacy_scope_tables))

    async def backfill_scopes(self, scopes: dict[tuple[str, str], str]) -> None:
        """Add the scope column with one atomic replacement per legacy table."""
        loop = asyncio.get_running_loop()
        async with self._mutation_lock:
            await loop.run_in_executor(self._executor, self._sync_backfill_scopes, scopes)

    def _sync_backfill_scopes(self, scopes: dict[tuple[str, str], str]) -> None:
        assert self._db is not None
        for table in self._legacy_scope_tables():
            field = pa.field("scope_key", pa.string(), nullable=True)
            schema = table.schema.append(field)
            old_batches = table.search().to_batches(batch_size=_SCOPE_BACKFILL_BATCH_SIZE)

            def scoped_batches() -> typing.Iterator[pa.RecordBatch]:
                for batch in old_batches:
                    keys = [
                        scopes.get((node_id, agent_id))
                        for node_id, agent_id in zip(
                            batch.column("node_id").to_pylist(),
                            batch.column("agent_id").to_pylist(),
                            strict=True,
                        )
                    ]
                    yield batch.append_column(field, pa.array(keys, type=field.type))

            with pa.RecordBatchReader.from_batches(schema, scoped_batches()) as reader:
                self._db.create_table(table.name, reader, mode="overwrite")

    # ------------------------------------------------------------------
    # Embedding generation
    # ------------------------------------------------------------------

    async def compute_embedding(self, text: str) -> list[float]:
        """Compute an embedding with the canonical EmbeddingService or provider."""
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        if self._embedding_service is not None:
            return await self._embedding_service.aembed_document(text)

        if self._embedding_provider is not None:
            try:
                vector = await self._embedding_provider(text)
            except Exception as exc:
                self._embedding_provider_operational = False
                raise VectorSearchError("embedding provider failed") from exc
            if not vector:
                self._embedding_provider_operational = False
                raise VectorSearchError("embedding provider returned an empty vector")
            self._embedding_provider_operational = True
            return [float(value) for value in vector]

        raise SemanticRuntimeDisabledError(
            "semantic embedding runtime is disabled or no canonical embedding service is available"
        )

    async def compute_query_embedding(self, text: str) -> list[float]:
        """Compute a query embedding without letting storage choose a model."""
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")
        if self._embedding_service is not None:
            return await self._embedding_service.aembed_query(text)
        if self._embedding_provider is not None:
            try:
                vector = await self._embedding_provider(text)
            except Exception as exc:
                self._embedding_provider_operational = False
                raise VectorSearchError("query embedding provider failed") from exc
            if not vector:
                self._embedding_provider_operational = False
                raise VectorSearchError(
                    "query embedding provider returned an empty vector"
                )
            self._embedding_provider_operational = True
            return [float(value) for value in vector]
        raise SemanticRuntimeDisabledError(
            "semantic embedding runtime is disabled or no canonical embedding service is available"
        )

    def _sync_compute_embedding(self, text: str) -> list[float]:
        if self._embedding_service is not None:
            return self._embedding_service.embed_document(text)
        raise SemanticRuntimeDisabledError(
            "semantic embedding runtime is disabled or no canonical embedding service is available"
        )

    async def compute_embedding_batch(self, texts: list[str]) -> list[list[float]]:
        """Compute embeddings for a batch of texts."""
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        if not texts:
            return []

        if self._embedding_service is not None:
            return await self._embedding_service.aembed_batch(texts)

        if self._embedding_provider is not None:
            return list(
                await asyncio.gather(*(self.compute_embedding(text) for text in texts))
            )

        raise SemanticRuntimeDisabledError(
            "semantic embedding runtime is disabled or no canonical embedding service is available"
        )

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    async def upsert(
        self,
        node_id: str,
        agent_id: str,
        embedding: list[float],
        content_hash: str | None = None,
        *,
        scope_key: str | None = None,
    ) -> None:
        """Insert or update a vector record linked to a graph node.

        Uses LanceDB ``merge_insert`` on ``node_id`` for upsert
        semantics.  Falls back to ``add`` if merge_insert fails.

        Args:
            node_id: UUID linking to nodes.id in the SQLite graph.
            agent_id: Legacy agent partition key; V4 tenant/dataset authorization is owned by DAO (mandatory).
            embedding: Float32 embedding vector.
            content_hash: Optional SHA-256 of source content for dedup.
        """
        if not self._initialized:
            raise RuntimeError(
                "VectorEngine has not been initialized. "
                "Call await engine.initialize() first."
            )

        loop = asyncio.get_running_loop()
        async with self._mutation_lock:
            await loop.run_in_executor(
                self._executor,
                self._sync_upsert,
                node_id,
                agent_id,
                embedding,
                content_hash,
                scope_key,
            )
            await self._record_mutations_and_maybe_maintain(
                {f"{_DEFAULT_TABLE_PREFIX}{len(embedding)}": 1}
            )

    def _sync_upsert(
        self,
        node_id: str,
        agent_id: str,
        embedding: list[float],
        content_hash: str | None,
        scope_key: str | None = None,
    ) -> None:
        """Synchronous upsert (runs in executor thread)."""
        dimension = len(embedding)
        table = self._sync_get_or_create_table(dimension)
        now = datetime.now(timezone.utc).isoformat()

        record = {
            "node_id": node_id,
            "agent_id": agent_id,
            "embedding": embedding,
            "content_hash": content_hash,
            "created_at": now,
            "expired_at": None,
            "scope_key": scope_key,
        }

        try:
            table.merge_insert(
                ["node_id", "agent_id"]
            ).when_matched_update_all().when_not_matched_insert_all().execute([record])
        except (RuntimeError, OSError) as exc:
            logger.error(
                "VECTOR_UPSERT_REJECTED | node_id=%s merge_insert_error=%s",
                node_id,
                exc,
            )
            raise

        with self._metrics._lock:
            self._metrics.upserts += 1

    async def bulk_upsert(
        self,
        records: list[dict],
    ) -> int:
        """Insert or update multiple vector records in a single batch.

        Each dict must contain: node_id, agent_id, embedding.
        Optional: content_hash.

        Returns:
            Number of records processed.
        """
        if not records:
            return 0
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        loop = asyncio.get_running_loop()
        async with self._mutation_lock:
            total = await loop.run_in_executor(
                self._executor, self._sync_bulk_upsert, records
            )
            table_writes = {
                f"{_DEFAULT_TABLE_PREFIX}{len(record['embedding'])}": 1
                for record in records
            }
            await self._record_mutations_and_maybe_maintain(table_writes)
            return total

    def _sync_bulk_upsert(self, records: list[dict]) -> int:
        """Synchronous bulk upsert (runs in executor thread)."""
        now = datetime.now(timezone.utc).isoformat()

        # Group records by dimension for table partitioning
        by_dim: dict[int, list[dict]] = {}
        for r in records:
            dim = len(r["embedding"])
            by_dim.setdefault(dim, []).append(r)

        total = 0
        for dim, batch in by_dim.items():
            table = self._sync_get_or_create_table(dim)
            rows = [
                {
                    "node_id": r["node_id"],
                    "agent_id": r["agent_id"],
                    "embedding": r["embedding"],
                    "content_hash": r.get("content_hash"),
                    "created_at": now,
                    "expired_at": None,
                    "scope_key": r.get("scope_key"),
                }
                for r in batch
            ]
            try:
                table.merge_insert(
                    ["node_id", "agent_id"]
                ).when_matched_update_all().when_not_matched_insert_all().execute(rows)
            except (RuntimeError, OSError) as exc:
                logger.error(
                    "VECTOR_BULK_UPSERT_REJECTED | dim=%d merge_insert_error=%s",
                    dim,
                    exc,
                )
                raise
            total += len(rows)

        with self._metrics._lock:
            self._metrics.upserts += total

        return total

    # ------------------------------------------------------------------
    # LanceDB maintenance
    # ------------------------------------------------------------------

    async def _record_mutations_and_maybe_maintain(
        self, mutations_by_table: dict[str, int]
    ) -> None:
        """Coalesce successful writes and optimize a table only when due.

        ``merge_insert`` commits a new Lance dataset version for each call.
        We retain the normal version-safety window (and never set
        ``delete_unverified``) but periodically compact the current dataset so
        current readers do not carry an unbounded fragment set.

        Failures are best-effort: the successful vector write remains durable
        and the accumulated count is retained for a rate-limited retry.
        """
        if not self._maintenance_enabled:
            return

        async with self._maintenance_lock:
            for table_name, mutation_count in mutations_by_table.items():
                self._mutations_since_maintenance[table_name] = (
                    self._mutations_since_maintenance.get(table_name, 0)
                    + mutation_count
                )

            now = time.monotonic()
            due_tables = [
                table_name
                for table_name in sorted(self._mutations_since_maintenance)
                if self._mutations_since_maintenance.get(table_name, 0)
                >= self._maintenance_mutation_threshold
                and now - self._maintenance_last_attempt.get(table_name, float("-inf"))
                >= self._maintenance_min_interval_seconds
                and now - self._maintenance_last_failure.get(table_name, float("-inf"))
                >= self._maintenance_failure_retry_seconds
            ]
            if not due_tables:
                return

            loop = asyncio.get_running_loop()
            for table_name in due_tables:
                self._maintenance_last_attempt[table_name] = time.monotonic()
                started = time.monotonic()
                try:
                    await loop.run_in_executor(
                        self._executor, self._sync_optimize_table, table_name
                    )
                except Exception:
                    self._maintenance_last_failure[table_name] = time.monotonic()
                    with self._metrics._lock:
                        self._metrics.maintenance_failures += 1
                    logger.warning(
                        "VECTOR_MAINTENANCE_FAILED | table=%s pending_mutations=%d",
                        table_name,
                        self._mutations_since_maintenance.get(table_name, 0),
                        exc_info=True,
                    )
                    continue

                elapsed_ms = (time.monotonic() - started) * 1000.0
                self._mutations_since_maintenance[table_name] = 0
                self._maintenance_last_failure.pop(table_name, None)
                with self._metrics._lock:
                    self._metrics.maintenance_runs += 1
                    self._metrics.total_maintenance_time_ms += elapsed_ms
                logger.info(
                    "VECTOR_MAINTENANCE_COMPLETE | table=%s elapsed_ms=%.1f",
                    table_name,
                    elapsed_ms,
                )

    def _sync_optimize_table(self, table_name: str) -> None:
        """Compact one table while retaining the LanceDB version safety window."""
        assert self._db is not None
        table = self._db.open_table(table_name)
        table.optimize(
            cleanup_older_than=self._maintenance_cleanup_older_than,
            # Never delete unverified files: another process may have an
            # in-progress transaction or an active older-version reader.
            delete_unverified=False,
        )

    async def reclaim_versions(
        self,
        *,
        purged_node_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        """Compact LanceDB tables, remove old versions, and verify purged IDs (D130 b).

        Must only be invoked under exclusive storage ownership (explicit admin reclaim),
        never during hot-path document purge.
        """
        if not self._initialized:
            return {
                "tables_checked": 0,
                "tables_compacted": 0,
                "versions_removed": 0,
                "remaining_versions_by_table": {},
                "surviving_purged_vector_ids": [],
                "errors": [],
            }
        purged_set = {str(nid) for nid in purged_node_ids if nid}
        loop = asyncio.get_running_loop()
        async with self._maintenance_lock:
            async with self._mutation_lock:
                return await loop.run_in_executor(
                    self._executor, self._sync_reclaim_versions, purged_set
                )

    def _sync_reclaim_versions(self, purged_node_ids: set[str]) -> dict[str, Any]:
        assert self._db is not None
        tables_checked = 0
        tables_compacted = 0
        versions_removed = 0
        remaining_versions_by_table: dict[str, list[int]] = {}
        surviving_purged: set[str] = set()
        errors: list[str] = []

        for table_name in sorted(self._list_table_names()):
            if not table_name.startswith(_DEFAULT_TABLE_PREFIX):
                continue
            tables_checked += 1
            try:
                table = self._db.open_table(table_name)
                versions_before = [int(v["version"]) for v in table.list_versions()]
                if len(versions_before) > 1:
                    table.optimize(
                        cleanup_older_than=timedelta(0),
                        delete_unverified=True,
                    )
                    tables_compacted += 1
                    self._mutations_since_maintenance[table_name] = 0
                    with self._table_lock:
                        self._tables.pop(table_name, None)
                        self._scoped_ids_cache = None
                    table = self._db.open_table(table_name)
                versions_after = [int(v["version"]) for v in table.list_versions()]
                versions_removed += max(0, len(versions_before) - len(versions_after))
                remaining_versions_by_table[table_name] = versions_after

                if purged_node_ids:
                    for version in versions_after:
                        table.checkout(version)
                        arrow = table.to_arrow()
                        if "node_id" in arrow.column_names:
                            present = set(arrow.column("node_id").to_pylist())
                            surviving_purged.update(present & purged_node_ids)
                    table.checkout_latest()
            except Exception as exc:
                errors.append(f"{table_name}: {type(exc).__name__}")
                logger.warning(
                    "VECTOR_RECLAIM_FAILED | table=%s error=%s",
                    table_name,
                    type(exc).__name__,
                )

        return {
            "tables_checked": tables_checked,
            "tables_compacted": tables_compacted,
            "versions_removed": versions_removed,
            "remaining_versions_by_table": remaining_versions_by_table,
            "surviving_purged_vector_ids": sorted(surviving_purged),
            "errors": errors,
        }

    # ------------------------------------------------------------------
    # E1 FIX: Orphan reconciliation support
    # ------------------------------------------------------------------

    async def get_existing_node_ids(
        self,
        agent_id: str,
        node_ids: list[str],
    ) -> set[str]:
        """Return the subset of ``node_ids`` that have vector entries.

        Used by the DAO startup reconciliation scan to detect orphaned
        SQLite nodes that were never written to LanceDB (SIGKILL mid-saga).

        LanceDB tables are dimension-partitioned (``mesa_vectors_{dim}``),
        not agent-partitioned, so this method scans all ``mesa_vectors_*``
        tables and filters by ``agent_id`` in the WHERE clause.

        Args:
            agent_id: Legacy agent partition key; V4 tenant/dataset authorization is owned by DAO (used in WHERE filter).
            node_ids: List of node IDs to check.

        Returns:
            Set of node_ids that have at least one vector entry.
        """
        if not node_ids:
            return set()
        if not self.is_initialized:
            raise RuntimeError(
                "VectorEngine is unavailable for projection verification"
            )

        _validate_filter_value(agent_id, "agent_id")
        requested = {node_id for node_id in node_ids if _SAFE_FILTER_VALUE_RE.match(node_id)}
        if not requested:
            return set()
        loop = asyncio.get_running_loop()

        def _check() -> set[str]:
            if self._db is None:
                raise RuntimeError("VectorEngine database handle is not initialized")
            try:
                table_names = self._list_table_names()
            except Exception as exc:
                logger.error(
                    "get_existing_node_ids failed to list tables: %s", exc, exc_info=True
                )
                raise RuntimeError(f"get_existing_node_ids failed to list tables: {exc}") from exc

            found: set[str] = set()
            for table_name in table_names:
                if not table_name.startswith(_DEFAULT_TABLE_PREFIX):
                    continue
                try:
                    table = self._db.open_table(table_name)
                except (FileNotFoundError, ValueError, OSError) as exc:
                    raise RuntimeError(
                        f"get_existing_node_ids failed to open table {table_name}: {exc}"
                    ) from exc

                where = f"agent_id = '{agent_id}'"
                if len(requested) <= 100:
                    keys = ", ".join(f"'{key}'" for key in sorted(requested))
                    where += f" AND node_id IN ({keys})"
                try:
                    result = table.search().where(where).select(["node_id"]).to_arrow()
                    found.update(requested.intersection(result.column("node_id").to_pylist()))
                except Exception as exc:
                    raise RuntimeError(
                        f"get_existing_node_ids query failed for table {table_name}: {exc}"
                    ) from exc

            return found

        return await loop.run_in_executor(self._executor, _check)

    # ------------------------------------------------------------------
    # Search operations
    # ------------------------------------------------------------------

    async def search(
        self,
        query_vector: list[float],
        *,
        limit: int = 10,
        agent_id: str | None = None,
        allowed_node_ids: set[str] | None = None,
        include_expired: bool = False,
    ) -> list[dict]:
        """Execute a cosine similarity search against the vector index.

        Offloaded to the thread pool to prevent event loop blocking.

        Args:
            query_vector: The query embedding (float32).
            limit: Maximum number of nearest neighbors to return.
            agent_id: If provided, restricts the legacy agent partition. V4 tenant/dataset authorization is enforced by canonical DAO callers.
            allowed_node_ids: If provided, restricts candidates before ANN ranking.
            include_expired: If True, includes soft-deleted records.

        Returns:
            List of result dicts sorted by ascending cosine distance.
            Each dict includes node_id, agent_id, content_hash,
            created_at, and _distance.
        """
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")
        if allowed_node_ids == set():
            return []

        loop = asyncio.get_running_loop()
        rows, _ = await loop.run_in_executor(
            self._executor,
            self._sync_search,
            query_vector,
            limit,
            agent_id,
            allowed_node_ids,
            include_expired,
        )
        return rows

    async def search_scoped(
        self,
        query_vector: list[float],
        *,
        agent_id: str,
        scope_keys: set[str],
        allowed_node_ids: set[str],
        limit: int,
    ) -> tuple[list[dict], int]:
        """Rank only physical vectors that the SQLite snapshot authorizes."""
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")
        if not scope_keys or not allowed_node_ids:
            return [], 0
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            self._sync_search,
            query_vector,
            limit,
            agent_id,
            allowed_node_ids,
            False,
            scope_keys,
        )

    def _sync_search(
        self,
        query_vector: list[float],
        limit: int,
        agent_id: str | None,
        allowed_node_ids: set[str] | None,
        include_expired: bool,
        scope_keys: set[str] | None = None,
    ) -> tuple[list[dict], int]:
        """Synchronous cosine search (runs in executor thread)."""
        t_start = time.monotonic()

        dimension = len(query_vector)

        try:
            dimensions = {
                int(name.removeprefix(_DEFAULT_TABLE_PREFIX))
                for name in self._list_table_names()
                if name.startswith(_DEFAULT_TABLE_PREFIX)
                and name.removeprefix(_DEFAULT_TABLE_PREFIX).isdigit()
            }
        except Exception as exc:
            with self._metrics._lock:
                self._metrics.errors += 1
            raise VectorSearchError("could not inspect vector index schema") from exc
        if dimensions and (dimension not in dimensions or len(dimensions) > 1):
            with self._metrics._lock:
                self._metrics.errors += 1
            raise EmbeddingMigrationRequiredError(
                "active vector tables use incompatible embedding dimensions "
                f"{sorted(dimensions)}; complete re-embedding before serving "
                f"{dimension}-dimension queries"
            )

        try:
            table = self._sync_get_or_create_table(dimension)
        except (FileNotFoundError, ValueError):
            return [], 0

        physical_count = 0
        try:
            if scope_keys is not None:
                table.checkout(table.version)
            query = table.search(query_vector).metric(self._metric)
            if scope_keys is not None:
                assert agent_id is not None and allowed_node_ids is not None
                predicate, physical_count = self._scoped_search_predicate(
                    table, agent_id, scope_keys, allowed_node_ids
                )
                if not physical_count:
                    return [], 0
                if predicate is not None:
                    query = query.where(predicate, prefilter=True).where(
                        "expired_at IS NULL"
                    )
                query = query.select(
                    [
                        "node_id", "agent_id", "content_hash", "created_at", "expired_at",
                        "_distance",
                    ]
                )
            else:
                filters: list[str] = []
                if not include_expired:
                    filters.append("expired_at IS NULL")
                if agent_id is not None:
                    _validate_filter_value(agent_id, "agent_id")
                    filters.append(f"agent_id = '{agent_id}'")
                if allowed_node_ids is not None:
                    ordered_ids = sorted(allowed_node_ids)
                    for node_id in ordered_ids:
                        _validate_filter_value(node_id, "node_id")
                    quoted_ids = ", ".join(f"'{node_id}'" for node_id in ordered_ids)
                    filters.append(f"node_id IN ({quoted_ids})")
                if filters:
                    query = query.where(" AND ".join(filters))
            results = query.limit(limit).to_list()
        except Exception as exc:
            logger.error("VECTOR_SEARCH_ERROR", exc_info=exc)
            with self._metrics._lock:
                self._metrics.errors += 1
            raise VectorSearchError("vector search failed") from exc

        elapsed_ms = (time.monotonic() - t_start) * 1000.0
        with self._metrics._lock:
            self._metrics.searches += 1
            self._metrics.total_search_time_ms += elapsed_ms

        if scope_keys is None:
            for row in results:
                row.pop("embedding", None)
                row.pop("scope_key", None)
        return typing.cast(list[dict[typing.Any, typing.Any]], results), physical_count

    def _scoped_search_predicate(
        self, table: Any, agent_id: str, scope_keys: set[str], allowed_node_ids: set[str]
    ) -> tuple[Any, int]:
        from lancedb.expr import col

        scope_filter = (col("agent_id") == agent_id) & col("scope_key").isin(scope_keys)
        cache_key = (table.name, table.version, agent_id, frozenset(scope_keys))
        with self._table_lock:
            cached = self._scoped_ids_cache
        if cached is not None and cached[0] == cache_key:
            _, physical_ids, all_rows_live_in_scope = cached
        else:
            scoped = table.search().where(scope_filter).select(
                ["node_id", "expired_at"]
            ).to_arrow()
            physical_ids = frozenset(scoped.column("node_id").to_pylist())
            all_rows_live_in_scope = (
                scoped.num_rows == scoped.column("expired_at").null_count
                and scoped.num_rows == table.count_rows()
            )
            with self._table_lock:
                self._scoped_ids_cache = (cache_key, physical_ids, all_rows_live_in_scope)

        # The pinned Lance snapshot and the SQLite allowlist can prove that
        # every physical row is eligible before ranking the whole table.
        eligible_ids = physical_ids & allowed_node_ids
        excluded_ids = physical_ids - eligible_ids
        if not excluded_ids:
            return (None if all_rows_live_in_scope else scope_filter), len(eligible_ids)
        if len(excluded_ids) <= len(eligible_ids):
            return scope_filter & ~col("node_id").isin(excluded_ids), len(eligible_ids)
        return scope_filter & col("node_id").isin(eligible_ids), len(eligible_ids)

    # ------------------------------------------------------------------
    # Delete operations
    # ------------------------------------------------------------------


    async def hard_delete(self, node_id: str, agent_id: str) -> None:
        """Physically remove a vector record from disk."""
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        loop = asyncio.get_running_loop()
        async with self._mutation_lock:
            await loop.run_in_executor(
                self._executor, self._sync_hard_delete, node_id, agent_id
            )

    def _sync_hard_delete(self, node_id: str, agent_id: str) -> None:
        """Synchronous hard delete (runs in executor thread)."""
        assert self._db is not None

        for table_name in self._list_table_names():
            if not table_name.startswith(_DEFAULT_TABLE_PREFIX):
                continue
            try:
                table = self._db.open_table(table_name)
                _validate_filter_value(node_id, "node_id")
                _validate_filter_value(agent_id, "agent_id")
                table.delete(f"node_id = '{node_id}' AND agent_id = '{agent_id}'")
                # Invalidate cached handle — stale after mutation
                with self._table_lock:
                    self._tables.pop(table_name, None)
            except (RuntimeError, OSError) as exc:
                logger.error(
                    "VECTOR_HARD_DELETE_ERROR | node_id=%s error=%s",
                    node_id,
                    exc,
                )
                raise

    # ------------------------------------------------------------------
    # Query operations
    # ------------------------------------------------------------------

    async def get_active_node_ids(self, agent_id: str | None = None) -> set[str]:
        """Return all active (non-expired) node_ids in the vector index.

        Args:
            agent_id: If provided, scopes results to this tenant.

        Returns:
            Set of active node_id strings.
        """
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._sync_get_active_node_ids, agent_id
        )


    def _sync_get_active_node_ids(self, agent_id: str | None) -> set[str]:
        """Synchronous node ID retrieval (runs in executor thread)."""
        assert self._db is not None
        ids: set[str] = set()

        for table_name in self._list_table_names():
            if not table_name.startswith(_DEFAULT_TABLE_PREFIX):
                continue
            try:
                table = self._db.open_table(table_name)
                where = "expired_at IS NULL"
                if agent_id:
                    _validate_filter_value(agent_id, "agent_id")
                    where += f" AND agent_id = '{agent_id}'"
                # Purge verification must never silently truncate a large tenant.
                # The operational contract covers at least 150k vectors; failure
                # to inspect that complete bounded set is a fail-closed error.
                arrow_table = (
                    table.search()
                    .where(where)
                    .select(["node_id"])
                    .limit(1_000_000)
                    .to_arrow()
                )
                ids.update(arrow_table.column("node_id").to_pylist())
            except Exception as exc:
                raise RuntimeError(
                    f"active vector verification failed for table {table_name}"
                ) from exc

        return ids

    async def count_records(self, active_only: bool = True) -> dict[str, int]:
        """Return record counts per dimension table.

        Args:
            active_only: If True, count only non-expired records.

        Returns:
            Dict mapping table name to record count.
        """
        if not self._initialized:
            raise RuntimeError("VectorEngine has not been initialized.")

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._sync_count_records, active_only
        )

    def _sync_count_records(self, active_only: bool) -> dict[str, int]:
        assert self._db is not None
        counts: dict[str, int] = {}

        for table_name in self._list_table_names():
            if not table_name.startswith(_DEFAULT_TABLE_PREFIX):
                continue
            try:
                table = self._db.open_table(table_name)
                if active_only:
                    arrow_table = (
                        table.search()
                        .where("expired_at IS NULL")
                        .select(["node_id"])
                        .limit(1_000_000)
                        .to_arrow()
                    )
                    counts[table_name] = arrow_table.num_rows
                else:
                    counts[table_name] = table.count_rows()
            except Exception as exc:
                logger.warning("count_records error for %s: %s", table_name, exc)
                counts[table_name] = -1

        return counts

    # ------------------------------------------------------------------
    # Health & diagnostics
    # ------------------------------------------------------------------

    async def health_check(self) -> dict:
        """Return health status and diagnostic info."""
        result: dict = {
            "status": "unknown",
            "uri": self._uri,
            "initialized": self._initialized,
            "metrics": self._metrics.snapshot(),
        }

        if not self._initialized:
            result["status"] = "not_initialized"
            return result

        try:
            loop = asyncio.get_running_loop()
            tables = await loop.run_in_executor(self._executor, self._list_table_names)
            result["tables"] = [
                t for t in tables if t.startswith(_DEFAULT_TABLE_PREFIX)
            ]
            result["table_count"] = len(result["tables"])
            result["status"] = "healthy"
        except Exception as exc:
            result["status"] = "unhealthy"
            result["error"] = str(exc)

        return result

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Shut down the executor and reset state."""
        # Wait for the serialized mutation/maintenance path before releasing
        # engine state.  This does not make a cross-process lock, but it keeps
        # shutdown from racing an in-flight local optimize call.
        async with self._mutation_lock:
            if self._initialized:
                logger.info(
                    "VECTOR_ENGINE_CLOSED | uri=%s metrics=%s",
                    self._uri,
                    self._metrics.snapshot(),
                )
            import sys

            if sys.version_info >= (3, 9):
                self._executor.shutdown(wait=False, cancel_futures=True)
            else:
                self._executor.shutdown(wait=False)
            self._tables.clear()
            self._mutations_since_maintenance.clear()
            self._maintenance_last_attempt.clear()
            self._maintenance_last_failure.clear()
            self._db = None
            self._initialized = False

    # ------------------------------------------------------------------
    # Phase 4.3 — Blue/Green Vector Space Alignment
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Blue/Green sync helpers (run inside executor threads)
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _list_table_names(self) -> list[str]:
        """Return table names, handling LanceDB API version differences."""
        assert self._db is not None
        # LanceDB >=0.30 deprecated table_names() for list_tables()
        if hasattr(self._db, "list_tables"):
            result = self._db.list_tables()
        else:
            result = self._db.table_names()  # pragma: no cover
        if isinstance(result, list):
            return typing.cast(list[str], result)
        if hasattr(result, "tables"):
            return typing.cast(list[str], result.tables)
        return typing.cast(list[str], list(result))
