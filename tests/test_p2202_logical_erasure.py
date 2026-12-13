"""P22-02 (D130 a) logical erasure tests: allowlisted tombstones, fences, durable blob unlink."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from mesa_memory.api import server
from mesa_storage import dao as dao_mod
from mesa_storage.originals import original_path
from tests.test_model_optional_runtime import _consume
from tests.test_model_optional_runtime import model_runtime as model_runtime
from tests.test_v4_document_privacy_runtime import (
    _grant_lifecycle_permissions,
    _insert_document,
    _purge_document,
    _sqlite_text_hits,
    _vector_rows,
)


@pytest.mark.asyncio
async def test_logical_erasure_full_probe_after_202_drain_and_reopen(model_runtime):
    """Repeat Astra's full synthetic erasure probe after 202, after drain, and after reopen."""
    doc_marker = "SYNTH_DOC_ID_MARKER_991"
    title_marker = "SYNTH_TITLE_MARKER_992"
    path_marker = "SYNTH_PATH_MARKER_993"
    idem_marker = "SYNTH_IDEM_KEY_MARKER_994"
    body_marker = "SYNTH_BODY_MARKER_995"
    alias_marker = "SYNTH_ALIAS_MARKER_996"
    extid_marker = "SYNTH_EXTID_MARKER_997"
    error_marker = "SYNTH_ERROR_MARKER_998"
    valid_from = "2024-03-15T10:20:30+00:00"
    valid_to = "2025-04-16T11:21:31+00:00"
    content = f"{body_marker} confidential agreement clause."
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

    async with model_runtime(
        MESA_EMBEDDING_ENABLED=True, MESA_EXTRACTION_ENABLED=False
    ) as env:
        await _grant_lifecycle_permissions()
        insert_payload = {
            "session_id": env.session_id,
            "dataset_id": "main",
            "document_id": doc_marker,
            "revision_id": f"{doc_marker}-r1",
            "revision_number": 1,
            "chunk_id": f"{doc_marker}-c1",
            "title": title_marker,
            "source_ref": f"file:///vault/{path_marker}/agreement.txt",
            "content": content,
            "idempotency_key": idem_marker,
            "metadata": {
                "valid_from": valid_from,
                "valid_to": valid_to,
                "note": body_marker,
            },
        }
        resp = await env.client.post("/v4/memory/insert", json=insert_payload)
        assert resp.status_code == 202, resp.text
        mutation_id = resp.json()["mutation_id"]
        await _consume(env, 6)
        assert (await env.dao.get_mutation("model-agent", mutation_id))["state"] == "COMMITTED"

        # Add an entity alias, external ID, and synthetic error text on the raw log / dispatch.
        assertions = await env.dao.list_v4_assertions_for_mutation(mutation_id)
        assert assertions
        subject_id = assertions[0]["subject_id"]
        erased_vector_ids = {row["assertion_id"] for row in assertions}
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "INSERT INTO entity_aliases (tenant_id, entity_id, entity_type, alias, normalized_alias) "
                "VALUES ('model-tenant', ?, 'ENTITY', ?, ?)",
                (subject_id, alias_marker, alias_marker.lower()),
            )
            await db.execute(
                "INSERT INTO entity_external_ids "
                "(tenant_id, entity_id, entity_type, scheme, external_id, normalized_external_id) "
                "VALUES ('model-tenant', ?, 'ENTITY', 'custom', ?, ?)",
                (subject_id, extid_marker, extid_marker.lower()),
            )
            await db.execute(
                "UPDATE raw_logs SET last_error = ? WHERE id IN "
                "(SELECT raw_log_id FROM memory_mutations WHERE mutation_id = ?)",
                (error_marker, mutation_id),
            )
            await db.execute(
                "UPDATE dispatch_journal SET last_error = ? WHERE source_record_id IN "
                "(SELECT raw_log_id FROM memory_mutations WHERE mutation_id = ?)",
                (error_marker, mutation_id),
            )
            await db.commit()

        # Prime the search scope cache before purge to verify TEMP FTS invalidation.
        pre_search = await env.client.post(
            "/v4/memory/search",
            json={"session_id": env.session_id, "query": body_marker},
        )
        assert pre_search.status_code == 200
        assert pre_search.json()["results"]

        database = server.state.runtime_profile.storage_root / "mesa.db"
        all_markers = (
            doc_marker,
            title_marker,
            path_marker,
            idem_marker,
            body_marker,
            alias_marker,
            extid_marker,
            error_marker,
            "2024-03-15T10:20:30",
            "2025-04-16T11:21:31",
            content_hash,
        )
        for m in all_markers:
            assert _sqlite_text_hits(database, m), f"expected pre-purge hit for {m}"

        # Stage 1: immediately after HTTP 202 (before worker drain).
        purge_resp = await env.client.delete(
            f"/v4/catalog/documents/{doc_marker}",
            params={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
            },
        )
        assert purge_resp.status_code == 202, purge_resp.text
        tombstone_id = purge_resp.json()["tombstone_id"]
        assert doc_marker not in tombstone_id
        for m in all_markers:
            assert _sqlite_text_hits(database, m) == {}, f"leaked after 202: {m}"

        # Stage 2: after worker drain.
        await _consume(env, 20)
        for m in all_markers:
            assert _sqlite_text_hits(database, m) == {}, f"leaked after drain: {m}"
        assert not (erased_vector_ids & {row["node_id"] for row in _vector_rows(env.dao)})

        # Check tombstone allowlist columns and zeroed sizes.
        with sqlite3.connect(database) as conn:
            conn.row_factory = sqlite3.Row
            doc_row = conn.execute(
                "SELECT * FROM documents WHERE document_id = ?", (tombstone_id,)
            ).fetchone()
            assert doc_row is not None
            assert doc_row["status"] == "PURGED"
            assert doc_row["title"] == ""
            assert doc_row["external_ref"] is None
            assert doc_row["purged_at"]
            assert doc_row["purged_by_principal_id"] == "model-principal"

            chunk_row = conn.execute(
                "SELECT c.content_payload, c.content_hash, c.source_ref, c.char_start, c.char_end "
                "FROM source_chunks c JOIN document_revisions r ON r.revision_id = c.revision_id "
                "WHERE r.document_id = ?",
                (tombstone_id,),
            ).fetchone()
            assert dict(chunk_row) == {
                "content_payload": "",
                "content_hash": "",
                "source_ref": "",
                "char_start": 0,
                "char_end": 0,
            }
            dq_row = conn.execute(
                "SELECT payload_bytes, last_error_class FROM dispatch_queue "
                "WHERE payload_reference IN "
                "(SELECT raw_log_id FROM memory_mutations WHERE mutation_id = ?)",
                (mutation_id,),
            ).fetchone()
            assert dq_row["payload_bytes"] == 0
            assert dq_row["last_error_class"] is None

        # Retried insert with the SAME idempotency_key gets 409 purged, NOT old admission IDs!
        retry_idem = await env.client.post("/v4/memory/insert", json=insert_payload)
        assert retry_idem.status_code == 409, retry_idem.text
        assert "purged" in retry_idem.json()["detail"].lower()
        assert mutation_id not in retry_idem.text

        # Stage 3: after server restart / reopen.
        await env.restart()
        for m in all_markers:
            assert _sqlite_text_hits(database, m) == {}, f"leaked after reopen: {m}"
        post_search = await env.client.post(
            "/v4/memory/search",
            json={"session_id": env.session_id, "query": body_marker},
        )
        assert post_search.status_code == 200
        assert post_search.json()["results"] == []


@pytest.mark.asyncio
async def test_all_write_paths_refuse_purged_parent_including_source_chunks_and_backfill(
    model_runtime,
):
    async with model_runtime() as env:
        await _grant_lifecycle_permissions()
        mutation_id = await _insert_document(env, document="fenced-doc", content="Initial body.")
        await _consume(env, 4)
        await _purge_document(env, "fenced-doc")

        # 1. Source-chunk catalog writer refuses purged parent (409).
        chunk_resp = await env.client.post(
            "/v4/catalog/source-chunks",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "document_id": "fenced-doc",
                "revision_id": "fenced-doc-r2",
                "chunk_id": "fenced-doc-c2",
                "title": "Sneaky resurrection",
                "content": "Should never persist.",
                "source_ref": "file:///sneaky.txt",
                "revision_number": 2,
                "chunk_ordinal": 0,
            },
        )
        assert chunk_resp.status_code == 409, chunk_resp.text
        assert "purged" in chunk_resp.json()["detail"].lower()

        # 2. Catalog document create & external_ref backfill refuse purged parent.
        doc_resp = await env.client.post(
            "/v4/catalog/documents",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "document_id": "fenced-doc",
                "title": "Backfill attempt",
                "external_ref": "file:///repopulated-path.txt",
            },
        )
        assert doc_resp.status_code == 409, doc_resp.text
        with pytest.raises(ValueError, match="document is purged"):
            await env.dao.create_v4_document(
                tenant_id="model-tenant",
                dataset_id="main",
                document_id="fenced-doc",
                title="Backfill attempt",
                default_external_ref="file:///repopulated-default.txt",
            )

        # 3. Whole-document upload refuses purged parent without backfilling external_ref.
        upload_resp = await env.client.post(
            "/v4/documents/upload",
            data={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "fenced-doc",
                "title": "Upload retry",
                "source_ref": "file:///upload-backfill.txt",
            },
            files={"file": ("retry.txt", b"retry bytes", "text/plain")},
        )
        assert upload_resp.status_code == 409, upload_resp.text
        database = server.state.runtime_profile.storage_root / "mesa.db"
        assert _sqlite_text_hits(database, "repopulated") == {}
        assert _sqlite_text_hits(database, "upload-backfill") == {}
        assert _sqlite_text_hits(database, "Should never persist") == {}

        # 4. Revision writer refuses purged parent.
        rev_resp = await env.client.post(
            "/v4/catalog/revisions",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "document_id": "fenced-doc",
                "revision_id": "fenced-doc-r3",
                "revision_number": 3,
                "content_sha256": hashlib.sha256(b"x").hexdigest(),
            },
        )
        assert rev_resp.status_code == 409, rev_resp.text

        # 5. Late tier3 audit write against purged mutation is rejected.
        wrote = await env.dao.record_mutation_tier3_audit(
            "model-agent",
            mutation_id,
            {"justifications": {"primary": "LATE_AUDIT_LEAK"}},
        )
        assert wrote is False
        assert _sqlite_text_hits(database, "LATE_AUDIT_LEAK") == {}


@pytest.mark.asyncio
async def test_failed_original_unlink_retries_concurrent_dedup_and_orphan_reconciliation(
    model_runtime, monkeypatch
):
    pdf_bytes = b"Unique original content for durable unlink and dedup tests."
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    async with model_runtime() as env:
        await _grant_lifecycle_permissions()
        storage_root = server.state.runtime_profile.storage_root

        # 1. Upload doc-orig-1, fail unlink on first attempt during purge, then recover via retry.
        up1 = await env.client.post(
            "/v4/documents/upload",
            data={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-orig-1",
                "title": "Original 1",
                "source_ref": "file:///orig1.txt",
            },
            files={"file": ("orig1.txt", pdf_bytes, "text/plain")},
        )
        assert up1.status_code == 202, up1.text
        await _consume(env, 4)
        blob = original_path(storage_root, pdf_sha)
        assert blob.is_file()

        real_delete = dao_mod.delete_original
        fail_once = {"armed": True}

        def flaky_delete(root: Path, sha: str) -> bool:
            if fail_once["armed"]:
                fail_once["armed"] = False
                raise PermissionError("simulated transient file lock")
            return real_delete(root, sha)

        monkeypatch.setattr(dao_mod, "delete_original", flaky_delete)
        purge1 = await env.client.delete(
            "/v4/catalog/documents/doc-orig-1",
            params={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
            },
        )
        assert purge1.status_code == 202, purge1.text
        # Failed unlink was durably recorded and blob is still on disk.
        assert blob.is_file()
        async with env.dao._sql.connection() as db:
            row = await (
                await db.execute(
                    "SELECT sha256, attempt_count, last_error_class FROM pending_original_deletes "
                    "WHERE sha256 = ?",
                    (pdf_sha,),
                )
            ).fetchone()
        assert row is not None
        assert row["attempt_count"] == 1
        assert row["last_error_class"] == "PermissionError"

        # Worker drain retries and removes the blob and clears pending_original_deletes.
        await _consume(env, 4)
        assert not blob.exists()
        async with env.dao._sql.connection() as db:
            pending = await (
                await db.execute("SELECT COUNT(*) FROM pending_original_deletes")
            ).fetchone()
        assert pending[0] == 0

        # 2. Dedup race: if a pending delete is queued for a SHA and another upload attaches
        #    the same bytes before drain, the pending delete is cancelled and the blob survives.
        up2 = await env.client.post(
            "/v4/documents/upload",
            data={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-orig-live",
                "title": "Original Live",
                "source_ref": "file:///orig_live.txt",
            },
            files={"file": ("orig_live.txt", pdf_bytes, "text/plain")},
        )
        assert up2.status_code == 202, up2.text
        await _consume(env, 4)
        assert blob.is_file()
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "INSERT OR IGNORE INTO pending_original_deletes (sha256) VALUES (?)",
                (pdf_sha,),
            )
            await db.commit()
        drain_res = await env.dao.process_pending_original_deletes()
        assert drain_res["skipped_referenced"] == 1
        assert blob.is_file()

        # 3. Orphan temp and promoted blob reconciliation under writer fence.
        originals_dir = storage_root / "originals"
        stranded_tmp = originals_dir / ".tmp-crashed-upload"
        stranded_tmp.write_bytes(b"partial upload")
        orphan_sha = hashlib.sha256(b"orphaned promoted blob").hexdigest()
        orphan_blob = original_path(storage_root, orphan_sha)
        orphan_blob.parent.mkdir(parents=True, exist_ok=True)
        orphan_blob.write_bytes(b"orphaned promoted blob")

        report = await env.dao.reconcile_orphan_originals()
        assert report["removed_temp_files"] >= 1
        assert report["removed_orphan_blobs"] >= 1
        assert not stranded_tmp.exists()
        assert not orphan_blob.exists()
        assert blob.is_file()  # Live referenced blob stays untouched!


@pytest.mark.asyncio
async def test_upgraded_legacy_ids_rekeyed_and_unattributable_legacy_reported(model_runtime):
    """Upgraded stores with verbatim physical IDs are rekeyed; unattributable rows are reported, not guessed."""
    legacy_id = "LEGACY_CLIENT_SECRET_FILE_777"
    legacy_rev = f"{legacy_id}-r1"
    legacy_chunk = f"{legacy_id}-c1"
    legacy_body = "LEGACY_BODY_MARKER_777 durable text."
    unattr_marker = "UNATTRIBUTABLE_LEGACY_ROW_888"

    async with model_runtime() as env:
        await _grant_lifecycle_permissions()
        # Simulate pre-0a7b8c9d0e1f upgraded rows where physical_id == external_id verbatim.
        async with env.dao._sql.transaction() as db:
            p_ds = await env.dao._catalog.resolve_id_in_tx(
                db, tenant_id="model-tenant", kind="dataset", external_id="main"
            )
            await db.execute(
                "INSERT INTO v4_catalog_identities (tenant_id, kind, external_id, physical_id) "
                "VALUES ('model-tenant', 'document', ?, ?)",
                (legacy_id, legacy_id),
            )
            await db.execute(
                "INSERT INTO v4_catalog_identities (tenant_id, kind, external_id, physical_id) "
                "VALUES ('model-tenant', 'revision', ?, ?)",
                (legacy_rev, legacy_rev),
            )
            await db.execute(
                "INSERT INTO v4_catalog_identities (tenant_id, kind, external_id, physical_id) "
                "VALUES ('model-tenant', 'chunk', ?, ?)",
                (legacy_chunk, legacy_chunk),
            )
            await db.execute(
                "INSERT INTO documents (document_id, tenant_id, dataset_id, external_ref, title, status) "
                "VALUES (?, 'model-tenant', ?, ?, ?, 'ACTIVE')",
                (legacy_id, p_ds, f"file:///{legacy_id}.pdf", f"Title {legacy_id}"),
            )
            await db.execute(
                "INSERT INTO document_revisions "
                "(revision_id, tenant_id, document_id, revision_number, content_hash, status) "
                "VALUES (?, 'model-tenant', ?, 1, ?, 'ACTIVE')",
                (legacy_rev, legacy_id, hashlib.sha256(legacy_body.encode()).hexdigest()),
            )
            await db.execute(
                "INSERT INTO source_chunks "
                "(chunk_id, tenant_id, dataset_id, revision_id, ordinal, content_payload, content_hash, source_ref) "
                "VALUES (?, 'model-tenant', ?, ?, 0, ?, ?, ?)",
                (
                    legacy_chunk,
                    p_ds,
                    legacy_rev,
                    legacy_body,
                    hashlib.sha256(legacy_body.encode()).hexdigest(),
                    f"file:///{legacy_id}.pdf",
                ),
            )
            # Also insert an unattributable legacy mutation + artifact_source (NULL dataset/document).
            await db.execute(
                "INSERT INTO memory_mutations "
                "(mutation_id, candidate_id, tenant_id, agent_id, session_id, content_payload, state) "
                "VALUES ('legacy-unattr-mut', 'legacy-unattr-cand', 'model-tenant', 'model-agent', ?, ?, 'COMMITTED')",
                (env.session_id, f"{unattr_marker} {legacy_body}"),
            )
            await db.execute(
                "INSERT INTO artifact_registry "
                "(registry_id, tenant_id, agent_id, dataset_id, store_name, artifact_kind, physical_artifact_id, state) "
                "VALUES ('legacy-unattr-reg', 'model-tenant', 'model-agent', NULL, 'SQL', 'ENTITY', 'legacy-ent', 'ACTIVE')"
            )
            await db.execute(
                "INSERT INTO artifact_sources "
                "(source_ownership_id, registry_id, mutation_id, dataset_id, document_id, source_ref, evidence_span, state) "
                "VALUES ('legacy-unattr-src', 'legacy-unattr-reg', 'legacy-unattr-mut', NULL, NULL, '', ?, 'ACTIVE')",
                (unattr_marker,),
            )
            await db.commit()

        database = server.state.runtime_profile.storage_root / "mesa.db"
        assert _sqlite_text_hits(database, legacy_id)

        purge_resp = await env.client.delete(
            f"/v4/catalog/documents/{legacy_id}",
            params={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
            },
        )
        assert purge_resp.status_code == 202, purge_resp.text
        body = purge_resp.json()
        assert body["state"] == "PURGED"
        assert legacy_id not in body["tombstone_id"]
        assert body["unattributable_legacy_records"] == {
            "artifact_sources": 1,
            "memory_mutations": 1,
            "artifact_registry": 1,
        }

        await _consume(env, 10)
        # Legacy physical ID was rekeyed across all tables: ZERO hits remain!
        assert _sqlite_text_hits(database, legacy_id) == {}
        # Unattributable legacy record was reported, NOT guessed/deleted by free-text match.
        assert _sqlite_text_hits(database, unattr_marker) != {}


@pytest.mark.asyncio
async def test_pre_drain_purge_finalizes_dispatch_and_hashes_purged_prefixed_ids(
    model_runtime,
):
    """Purging before cold-path drain finalizes queued dispatches and hashes 'purged:' caller IDs."""
    caller_doc = "purged:SECRET_CALLER_DOC_999"
    caller_idem = "purged:SECRET_CALLER_IDEM_999"
    body_marker = "SECRET_PRE_DRAIN_BODY_999"

    async with model_runtime() as env:
        await _grant_lifecycle_permissions()
        ingest = await env.client.post(
            "/v4/documents",
            headers={"Idempotency-Key": caller_idem},
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": caller_doc,
                "title": "Pre-Drain Secret",
                "source_ref": "file:///pre_drain_secret_999.txt",
                "content": f"{body_marker} confidential text.",
            },
        )
        assert ingest.status_code == 202, ingest.text

        # Purge immediately BEFORE running _consume so dispatch_queue is still ENQUEUED.
        purge1 = await env.client.delete(
            f"/v4/catalog/documents/{caller_doc}",
            params={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
            },
        )
        assert purge1.status_code == 202, purge1.text

        # Idempotent re-purge succeeds without double-hashing the fenced tombstone key.
        purge2 = await env.client.delete(
            f"/v4/catalog/documents/{caller_doc}",
            params={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
            },
        )
        assert purge2.status_code == 202, purge2.text

        await _consume(env, 6)

        database = server.state.runtime_profile.storage_root / "mesa.db"
        assert _sqlite_text_hits(database, "SECRET_CALLER_") == {}
        assert _sqlite_text_hits(database, body_marker) == {}

        async with env.dao._sql.connection() as db:
            bad_dispatches = await (
                await db.execute(
                    "SELECT COUNT(*) FROM dispatch_queue WHERE state != 'FINALIZED'"
                )
            ).fetchone()
        assert bad_dispatches[0] == 0

        # Fenced write with either the caller document ID or caller idempotency key still returns 409.
        resurrect = await env.client.post(
            "/v4/documents",
            headers={"Idempotency-Key": caller_idem},
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": caller_doc,
                "title": "Resurrect",
                "source_ref": "file:///resurrect.txt",
                "content": "Should be fenced.",
            },
        )
        assert resurrect.status_code == 409, resurrect.text
