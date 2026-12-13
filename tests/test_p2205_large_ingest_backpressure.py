"""P22-05 (D133): headroom-aware combined worker claim and backpressure contracts."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass

import pytest

from mesa_memory.api import server
from mesa_memory.config import QueueAdmissionPolicy, config
from mesa_storage.dao import MemoryDAO, QueueOverCapacityError
from mesa_storage.schemas import initialize_schema
from mesa_storage.sqlite_engine import AsyncEngine
from tests.test_document_ingestion import _payload
from tests.test_model_optional_runtime import model_runtime as model_runtime


@dataclass
class _StubVector:
    async def get_active_node_ids(self, agent_id=None):
        return set()


async def _make_dao(tmp_path):
    sql = AsyncEngine(str(tmp_path / "p2205.db"), max_connections=4)
    await sql.initialize()
    await initialize_schema(sql)
    return MemoryDAO(sql, _StubVector()), sql


@pytest.mark.asyncio
async def test_headroom_claim_leaves_room_below_default_caps(tmp_path):
    """Single-tenant worker claim keeps in_flight strictly below the 8/32 caps."""
    dao, sql = await _make_dao(tmp_path)
    policy = QueueAdmissionPolicy()
    assert policy.queue_max_in_flight_records == 32
    assert policy.queue_max_in_flight_records_per_tenant == 8
    try:
        for idx in range(25):
            await dao.admit_raw_log(
                "agent-a",
                {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": f"row-{idx}"},
                policy=policy,
                tenant_id="tenant-a",
            )

        claimed = await dao.claim_dispatch_queue(
            worker_id="combined-runtime",
            limit=50,
            max_global_in_flight=policy.queue_max_in_flight_records,
            max_per_tenant_in_flight=policy.queue_max_in_flight_records_per_tenant,
        )
        assert len(claimed) == 7

        # A second claim while 7 are already IN_FLIGHT for tenant-a must not push it to 8.
        second = await dao.claim_dispatch_queue(
            worker_id="combined-runtime",
            limit=50,
            max_global_in_flight=policy.queue_max_in_flight_records,
            max_per_tenant_in_flight=policy.queue_max_in_flight_records_per_tenant,
        )
        assert second == []

        # Admission for tenant-a succeeds immediately with zero QueueOverCapacityError!
        admitted = await dao.admit_raw_log(
            "agent-a",
            {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": "row-extra"},
            policy=policy,
            tenant_id="tenant-a",
        )
        assert admitted["admission"] == "DEFERRED"
    finally:
        await sql.close()


@pytest.mark.asyncio
async def test_headroom_claim_mixed_tenants_fair_and_bounded_globally(tmp_path):
    """Mixed tenants share global headroom fairly even behind a >200-row burst."""
    dao, sql = await _make_dao(tmp_path)
    policy = QueueAdmissionPolicy()
    try:
        # Tenant 0 submits a deep 300-row burst (>200 rows) first, followed by 5 other tenants.
        for idx in range(300):
            await dao.admit_raw_log(
                "agent-0",
                {"agent_id": "agent-0", "tenant_id": "tenant-0", "content": f"t0-{idx}"},
                policy=policy,
                tenant_id="tenant-0",
            )
        for t in range(1, 6):
            tid = f"tenant-{t}"
            aid = f"agent-{t}"
            for idx in range(10):
                await dao.admit_raw_log(
                    aid,
                    {"agent_id": aid, "tenant_id": tid, "content": f"t{t}-{idx}"},
                    policy=policy,
                    tenant_id=tid,
                )

        claimed = await dao.claim_dispatch_queue(
            worker_id="combined-runtime",
            limit=50,
            max_global_in_flight=policy.queue_max_in_flight_records,
            max_per_tenant_in_flight=policy.queue_max_in_flight_records_per_tenant,
        )
        # Global cap is 32 -> ceiling 31; per-tenant cap is 8 -> ceiling 7.
        assert len(claimed) == 31
        by_tenant = Counter(row["tenant_id"] for row in claimed)
        assert all(count <= 7 for count in by_tenant.values())
        # Every active tenant gets fair round-robin progress despite tenant-0's 300-row head-of-line burst.
        assert len(by_tenant) == 6
        assert all(by_tenant[f"tenant-{t}"] >= 5 for t in range(6))

        # While 31 rows are IN_FLIGHT globally, every tenant still has admission headroom.
        admitted = await dao.admit_raw_log(
            "agent-0",
            {"agent_id": "agent-0", "tenant_id": "tenant-0", "content": "t0-new"},
            policy=policy,
            tenant_id="tenant-0",
        )
        assert admitted["admission"] == "DEFERRED"

        # Another claim sees global_in_flight == 31 == ceiling -> claims nothing.
        assert (
            await dao.claim_dispatch_queue(
                worker_id="combined-runtime",
                limit=50,
                max_global_in_flight=policy.queue_max_in_flight_records,
                max_per_tenant_in_flight=policy.queue_max_in_flight_records_per_tenant,
            )
            == []
        )
    finally:
        await sql.close()


@pytest.mark.asyncio
async def test_small_explicit_limits_still_apply_backpressure_and_isolate_tenants(
    tmp_path,
):
    """Explicit small in-flight and pending caps still raise QueueOverCapacityError."""
    dao, sql = await _make_dao(tmp_path)
    small_in_flight = QueueAdmissionPolicy(
        queue_max_in_flight_records=4,
        queue_max_in_flight_records_per_tenant=1,
    )
    try:
        await dao.admit_raw_log(
            "agent-a",
            {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": "a-1"},
            policy=small_in_flight,
            tenant_id="tenant-a",
        )
        await dao.admit_raw_log(
            "agent-a",
            {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": "a-2"},
            policy=small_in_flight,
            tenant_id="tenant-a",
        )
        # With per-tenant cap = 1, worker still claims 1 row to make progress.
        claimed = await dao.claim_dispatch_queue(
            worker_id="combined-runtime",
            limit=50,
            max_global_in_flight=small_in_flight.queue_max_in_flight_records,
            max_per_tenant_in_flight=small_in_flight.queue_max_in_flight_records_per_tenant,
        )
        assert len(claimed) == 1

        # Tenant A now has 1 IN_FLIGHT >= cap 1 -> backpressure enforced!
        with pytest.raises(QueueOverCapacityError) as exc_info:
            await dao.admit_raw_log(
                "agent-a",
                {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": "a-3"},
                policy=small_in_flight,
                tenant_id="tenant-a",
            )
        assert exc_info.value.scope == "tenant"

        # Tenant B (0 IN_FLIGHT, global 1 < 4) is unaffected and admitted!
        b_res = await dao.admit_raw_log(
            "agent-b",
            {"agent_id": "agent-b", "tenant_id": "tenant-b", "content": "b-1"},
            policy=small_in_flight,
            tenant_id="tenant-b",
        )
        assert b_res["admission"] == "DEFERRED"

        # Explicit small pending limit also enforces backpressure.
        small_pending = QueueAdmissionPolicy(
            queue_max_pending_records=4,
            queue_max_pending_records_per_tenant=2,
            queue_max_in_flight_records=4,
            queue_max_in_flight_records_per_tenant=2,
            queue_max_retry_pending_records=4,
            queue_max_retry_pending_records_per_tenant=2,
        )
        with pytest.raises(QueueOverCapacityError) as pending_exc:
            await dao.admit_raw_log(
                "agent-a",
                {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": "a-4"},
                policy=small_pending,
                tenant_id="tenant-a",
            )
        assert pending_exc.value.scope == "tenant"
    finally:
        await sql.close()


@pytest.mark.asyncio
async def test_expired_in_flight_leases_still_reclaimed_when_at_cap(tmp_path):
    """Expired IN_FLIGHT leases remain reclaimable even when in_flight >= cap."""
    dao, sql = await _make_dao(tmp_path)
    policy = QueueAdmissionPolicy(
        queue_max_in_flight_records=4,
        queue_max_in_flight_records_per_tenant=2,
    )
    try:
        for idx in range(2):
            await dao.admit_raw_log(
                "agent-a",
                {"agent_id": "agent-a", "tenant_id": "tenant-a", "content": f"row-{idx}"},
                policy=policy,
                tenant_id="tenant-a",
            )
        # Simulate another worker claiming both rows and crashing (expired lease).
        stale = await dao.claim_dispatch_queue(worker_id="crashed-worker", limit=2)
        assert len(stale) == 2
        async with sql.transaction() as db:
            await db.execute(
                "UPDATE dispatch_queue SET lease_expires_at = datetime('now', '-60 seconds')"
            )
            await db.commit()

        reclaimed = await dao.claim_dispatch_queue(
            worker_id="combined-runtime",
            limit=50,
            max_global_in_flight=policy.queue_max_in_flight_records,
            max_per_tenant_in_flight=policy.queue_max_in_flight_records_per_tenant,
        )
        assert len(reclaimed) >= 1
    finally:
        await sql.close()


@pytest.mark.asyncio
async def test_multi_chunk_http_ingest_with_concurrent_consumer_has_zero_capacity_errors(
    model_runtime, monkeypatch
):
    """Multi-chunk document ingest under default caps triggers zero QueueOverCapacityError."""
    async with model_runtime() as env:
        orig_admit = env.dao.admit_v4_memory
        capacity_errors = 0

        async def _spy_admit(self, *args, **kwargs):
            nonlocal capacity_errors
            try:
                return await orig_admit(*args, **kwargs)
            except QueueOverCapacityError:
                capacity_errors += 1
                raise

        monkeypatch.setattr(type(env.dao), "admit_v4_memory", _spy_admit)

        stop = asyncio.Event()

        async def _consumer():
            while not stop.is_set():
                await server._consume_combined_durable_work_once(
                    env.dao, fact_extraction_service=None, model_processing_enabled=False
                )
                await asyncio.sleep(0.01)

        consumer_task = asyncio.create_task(_consumer())
        try:
            # ~25+ chunks — previously caused combined worker to claim up to 50 and self-block >= 8.
            large_text = ("Section paragraph with durable contract clauses. " * 25 + "\n\n") * 25
            resp = await env.client.post(
                "/v4/documents", json=_payload(env, large_text, document_id="doc-large-p2205")
            )
            assert resp.status_code == 202, resp.text
            assert resp.json()["chunk_count"] >= 12
            assert capacity_errors == 0
        finally:
            stop.set()
            await consumer_task


@pytest.mark.asyncio
async def test_http_small_explicit_pending_limit_returns_503_with_retry_after(
    model_runtime, monkeypatch
):
    """Explicit small pending cap surfaces HTTP 503 queue_over_capacity + Retry-After."""
    async with model_runtime() as env:
        monkeypatch.setattr(config, "queue_max_pending_records", 2)
        monkeypatch.setattr(config, "queue_max_pending_records_per_tenant", 2)
        monkeypatch.setattr(config, "queue_max_in_flight_records", 2)
        monkeypatch.setattr(config, "queue_max_in_flight_records_per_tenant", 2)
        monkeypatch.setattr(config, "queue_max_retry_pending_records", 2)
        monkeypatch.setattr(config, "queue_max_retry_pending_records_per_tenant", 2)
        monkeypatch.setattr(config, "queue_retry_after_seconds", 4)

        for idx in range(2):
            ok = await env.client.post(
                "/v4/memory/insert",
                json={
                    "session_id": env.session_id,
                    "dataset_id": "main",
                    "document_id": f"doc-cap-{idx}",
                    "revision_id": f"rev-cap-{idx}",
                    "chunk_id": f"chk-cap-{idx}",
                    "title": f"Cap {idx}",
                    "source_ref": f"file://cap-{idx}.txt",
                    "content": f"Pending chunk {idx}",
                    "idempotency_key": f"cap-k-{idx}",
                },
            )
            assert ok.status_code == 202, ok.text

        over = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-cap-2",
                "revision_id": "rev-cap-2",
                "chunk_id": "chk-cap-2",
                "title": "Cap 2",
                "source_ref": "file://cap-2.txt",
                "content": "Pending chunk 2",
                "idempotency_key": "cap-k-2",
            },
        )
        assert over.status_code == 503, over.text
        assert over.json()["detail"] == "queue_over_capacity"
        assert over.headers.get("Retry-After") == "4"
