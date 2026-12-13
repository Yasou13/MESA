"""P22-03 (D130 b) physical reclaim tests: LanceDB versions, busy WAL, rebuild copies, kuzu_db, idempotency."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mesa_client.client import AsyncMesaV4Client
from mesa_memory.api import server
from mesa_storage.recovery import MANIFEST_NAME
from tests.test_model_optional_runtime import _consume
from tests.test_model_optional_runtime import model_runtime as model_runtime
from tests.test_v4_document_privacy_runtime import (
    _grant_lifecycle_permissions,
    _insert_document,
    _purge_document,
)


def _all_lance_versions_and_node_ids(dao) -> dict[str, dict[int, list[str]]]:
    """Read every node_id from every version of every mesa_vectors_* table."""
    out: dict[str, dict[int, list[str]]] = {}
    for table_name in dao._vec._list_table_names():
        if not table_name.startswith("mesa_vectors_"):
            continue
        tbl = dao._vec._db.open_table(table_name)
        by_ver: dict[int, list[str]] = {}
        for v in tbl.list_versions():
            ver = int(v["version"])
            tbl.checkout(ver)
            arrow = tbl.to_arrow()
            ids = (
                list(arrow.column("node_id").to_pylist())
                if "node_id" in arrow.column_names
                else []
            )
            by_ver[ver] = ids
        tbl.checkout_latest()
        out[table_name] = by_ver
    return out


@pytest.mark.asyncio
async def test_purge_then_reclaim_removes_all_old_lance_versions_and_is_noop_on_second_run(
    model_runtime, monkeypatch
):
    async with model_runtime(
        MESA_EMBEDDING_ENABLED=True, MESA_EXTRACTION_ENABLED=False
    ) as env:
        await _grant_lifecycle_permissions()
        await server.state.access_control.grant_scope_role(
            "model-principal", tenant_id="model-tenant", role="OWNER"
        )

        # Ingest two documents: one to purge, one to keep.
        purged_mut = await _insert_document(
            env, document="doc-erase-vec", content="ERASE_VECTOR_BODY unique passage."
        )
        kept_mut = await _insert_document(
            env, document="doc-keep-vec", content="KEEP_VECTOR_BODY surviving passage."
        )
        await _consume(env, 8)
        purged_aids = {
            row["assertion_id"]
            for row in await env.dao.list_v4_assertions_for_mutation(purged_mut)
        }
        kept_aids = {
            row["assertion_id"]
            for row in await env.dao.list_v4_assertions_for_mutation(kept_mut)
        }
        assert purged_aids and kept_aids

        # Confirm purge does NOT invoke reclaim_versions on the hot path.
        reclaim_called = {"count": 0}
        orig_reclaim = env.dao._vec.reclaim_versions

        async def spy_reclaim(*args, **kwargs):
            reclaim_called["count"] += 1
            return await orig_reclaim(*args, **kwargs)

        monkeypatch.setattr(env.dao._vec, "reclaim_versions", spy_reclaim)
        await _purge_document(env, "doc-erase-vec")
        assert reclaim_called["count"] == 0

        # Before reclaim: an older LanceDB version still contains the purged vector ID.
        before_versions = _all_lance_versions_and_node_ids(env.dao)
        assert any(
            purged_aids & set(ids)
            for by_ver in before_versions.values()
            for ids in by_ver.values()
        ), f"expected historical LanceDB version to still hold purged IDs: {before_versions}"

        # Plant a superseded RETAINED generation, a MESA rebuild backup, and leftover kuzu_db.
        storage_root = server.state.runtime_profile.storage_root
        superseded_vec_dir = storage_root / "projections" / "generations" / "old-gen-1" / "vector.lance"
        superseded_vec_dir.mkdir(parents=True)
        (superseded_vec_dir / "old.dat").write_bytes(b"old vector bytes")
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "INSERT INTO projection_generations "
                "(generation_id, generation_kind, lifecycle_state, vector_relative_path, graph_relative_path) "
                "VALUES ('old-gen-1', 'REBUILD', 'RETAINED', "
                "'projections/generations/old-gen-1/vector.lance', "
                "'projections/generations/old-gen-1/kuzu_db')"
            )
            await db.execute(
                "UPDATE projection_runtime SET previous_generation_id = 'old-gen-1' "
                "WHERE runtime_id = 1"
            )
            await db.commit()

        rebuild_backup_dir = storage_root / "rebuild-work" / "op-123" / "backup"
        rebuild_backup_dir.mkdir(parents=True)
        (rebuild_backup_dir / MANIFEST_NAME).write_text(
            json.dumps({"files": [{"path": "mesa.db"}]}), encoding="utf-8"
        )
        (rebuild_backup_dir / "mesa.db").write_bytes(b"backup copy")

        kuzu_dir = storage_root / "kuzu_db"
        kuzu_dir.mkdir()
        (kuzu_dir / "data.kz").write_bytes(b"legacy kuzu bytes")

        # Run POST /v4/admin/reclaim via AsyncMesaV4Client!
        sdk = AsyncMesaV4Client(base_url="http://test")
        await sdk._client.aclose()
        sdk._client = env.client
        report = await sdk.reclaim(tenant_id="model-tenant")

        assert reclaim_called["count"] == 1
        assert report["status"] == "completed", report
        assert report["verified"] is True
        assert report["removed"]["vector_tables_compacted"] >= 1
        assert report["removed"]["vector_versions_removed"] >= 1
        assert "old-gen-1" in report["removed"]["superseded_generations"]
        assert any("op-123/backup" in b for b in report["removed"]["rebuild_backups"])
        assert "kuzu_db" in report["removed"]["kuzu_paths"]
        assert report["wal_checkpoint"]["busy"] is False
        assert report["verification"]["surviving_purged_vector_ids"] == []
        assert report["verification"]["surviving_purged_sql_assertion_ids"] == []
        assert report["not_removed"] == []

        assert not superseded_vec_dir.exists()
        assert not rebuild_backup_dir.exists()
        assert not kuzu_dir.exists()

        # Verify by ID: NO remaining LanceDB version holds any purged vector,
        # while the surviving document's vector is still present and searchable.
        after_versions = _all_lance_versions_and_node_ids(env.dao)
        for table_name, by_ver in after_versions.items():
            assert len(by_ver) == 1, f"expected single version for {table_name}: {by_ver}"
            for ver, ids in by_ver.items():
                assert not (purged_aids & set(ids)), f"purged vector survived in {table_name} v{ver}"
                assert kept_aids <= set(ids)

        search = await env.client.post(
            "/v4/memory/search",
            json={"session_id": env.session_id, "query": "KEEP_VECTOR_BODY"},
        )
        assert search.status_code == 200
        assert any(
            prov["document_id"] == "doc-keep-vec"
            for r in search.json()["results"]
            for prov in r["provenance"]
        )

        # Second run is an idempotent no-op.
        second = await env.client.post("/v4/admin/reclaim", json={"tenant_id": "model-tenant"})
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert second_body["verified"] is True
        assert second_body["removed"]["vector_tables_compacted"] == 0
        assert second_body["removed"]["vector_versions_removed"] == 0
        assert second_body["removed"]["superseded_generations"] == []
        assert second_body["removed"]["rebuild_backups"] == []
        assert second_body["removed"]["kuzu_paths"] == []


@pytest.mark.asyncio
async def test_reclaim_reports_busy_wal_reader_and_enforces_owner_auth(model_runtime):
    async with model_runtime(MESA_EMBEDDING_ENABLED=False) as env:
        await _grant_lifecycle_permissions()
        # Non-OWNER principal must receive 403.
        reader_key = await server.state.api_key_store.issue_key(principal_id="reclaim-reader")
        await server.state.access_control.grant_scope_role(
            "reclaim-reader", tenant_id="model-tenant", role="WRITER"
        )
        denied = await env.client.post(
            "/v4/admin/reclaim",
            headers={"X-API-Key": reader_key},
            json={"tenant_id": "model-tenant"},
        )
        assert denied.status_code == 403

        # Grant tenant-level OWNER to model-principal.
        await server.state.access_control.grant_scope_role(
            "model-principal", tenant_id="model-tenant", role="OWNER"
        )
        await _insert_document(env, document="doc-wal", content="WAL reader lock test body.")
        await _consume(env, 4)

        # Hold an open SQLite read snapshot on a second connection BEFORE purging so WAL cannot truncate.
        db_path = Path(env.dao._sql.db_path)
        reader_conn = sqlite3.connect(db_path, isolation_level=None)
        try:
            reader_conn.execute("BEGIN")
            reader_conn.execute("SELECT COUNT(*) FROM documents").fetchone()

            await _purge_document(env, "doc-wal")

            busy_resp = await env.client.post(
                "/v4/admin/reclaim", json={"tenant_id": "model-tenant"}
            )
            assert busy_resp.status_code == 200, busy_resp.text
            busy_body = busy_resp.json()
            assert busy_body["wal_checkpoint"]["busy"] is True
            assert busy_body["verified"] is False
            assert busy_body["status"] == "incomplete"
            assert any(
                item["component"] == "sqlite_wal" and item["reason"] == "busy_reader"
                for item in busy_body["not_removed"]
            )
        finally:
            reader_conn.execute("ROLLBACK")
            reader_conn.close()

        # Once the reader releases its snapshot, reclaim succeeds and verifies cleanly.
        clean_resp = await env.client.post(
            "/v4/admin/reclaim", json={"tenant_id": "model-tenant"}
        )
        assert clean_resp.status_code == 200, clean_resp.text
        clean_body = clean_resp.json()
        assert clean_body["wal_checkpoint"]["busy"] is False
        assert clean_body["verified"] is True
        assert clean_body["status"] == "completed"
        assert clean_body["not_removed"] == []


@pytest.mark.asyncio
async def test_reclaim_removes_terminal_sibling_work_root_backups_and_protects_active_or_foreign(
    model_runtime,
):
    """Runbook rebuild backups live in sibling <trusted_root>/rebuild-work/<op_id>/backup."""
    async with model_runtime(MESA_EMBEDDING_ENABLED=False) as env:
        await _grant_lifecycle_permissions()
        await server.state.access_control.grant_scope_role(
            "model-principal", tenant_id="model-tenant", role="OWNER"
        )
        storage_root = server.state.runtime_profile.storage_root.resolve()
        sibling_work = storage_root.parent / "rebuild-work"

        done_backup = sibling_work / "op-completed-1" / "backup"
        active_backup = sibling_work / "op-running-2" / "backup"
        foreign_backup = sibling_work / "op-foreign-store" / "backup"
        unrelated_sibling = storage_root.parent / "unrelated-operator-dir"
        for bdir in (done_backup, active_backup, foreign_backup):
            bdir.mkdir(parents=True, exist_ok=True)
            (bdir / MANIFEST_NAME).write_text(
                json.dumps({"files": [{"path": "mesa.db"}]}), encoding="utf-8"
            )
            (bdir / "mesa.db").write_bytes(b"pre-purge snapshot")
        unrelated_sibling.mkdir(parents=True, exist_ok=True)
        (unrelated_sibling / "keep.txt").write_text("keep", encoding="utf-8")

        payload_hash = "a" * 64
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "INSERT INTO system_operations "
                "(operation_id, operation_kind, scope_kind, scope_key, "
                "requested_by_principal_id, idempotency_key, payload_hash, state) "
                "VALUES ('op-completed-1', 'PROJECTION_REBUILD', 'STORAGE_ROOT', 'default', "
                "'model-principal', 'idem-op-1', ?, 'COMPLETED')",
                (payload_hash,),
            )
            await db.execute(
                "INSERT INTO system_operations "
                "(operation_id, operation_kind, scope_kind, scope_key, "
                "requested_by_principal_id, idempotency_key, payload_hash, state) "
                "VALUES ('op-running-2', 'PROJECTION_REBUILD', 'STORAGE_ROOT', 'default', "
                "'model-principal', 'idem-op-2', ?, 'RUNNING')",
                (payload_hash,),
            )
            await db.commit()

        resp1 = await env.client.post(
            "/v4/admin/reclaim", json={"tenant_id": "model-tenant"}
        )
        assert resp1.status_code == 200, resp1.text
        body1 = resp1.json()
        assert "rebuild-work/op-completed-1/backup" in body1["removed"]["rebuild_backups"]
        assert not done_backup.exists()
        assert active_backup.is_dir()
        assert foreign_backup.is_dir()
        assert (unrelated_sibling / "keep.txt").is_file()
        assert body1["verified"] is False
        assert any(
            item["component"] == "rebuild_backup"
            and item["target"] == "rebuild-work/op-running-2/backup"
            and item["reason"] == "active_rebuild_operation"
            for item in body1["not_removed"]
        )

        # Once op-running-2 finishes, reclaim removes its backup while still leaving foreign/unrelated dirs untouched.
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "UPDATE system_operations SET state = 'COMPLETED' WHERE operation_id = 'op-running-2'"
            )
            await db.commit()
        resp2 = await env.client.post(
            "/v4/admin/reclaim", json={"tenant_id": "model-tenant"}
        )
        assert resp2.status_code == 200, resp2.text
        body2 = resp2.json()
        assert body2["verified"] is True
        assert "rebuild-work/op-running-2/backup" in body2["removed"]["rebuild_backups"]
        assert not active_backup.exists()
        assert foreign_backup.is_dir()
        assert (unrelated_sibling / "keep.txt").is_file()
