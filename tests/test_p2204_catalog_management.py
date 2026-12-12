"""P22-04 (D131) catalog management tests: dataset/document rename and retryable dataset delete."""

from __future__ import annotations

import sqlite3

import pytest

from mesa_client.client import AsyncMesaV4Client
from mesa_memory.api import server
from mesa_storage.dao import PurgeRetryPendingError
from tests.test_model_optional_runtime import _consume
from tests.test_model_optional_runtime import model_runtime as model_runtime
from tests.test_v4_document_privacy_runtime import (
    _grant_lifecycle_permissions,
    _insert_document,
    _purge_document,
    _sqlite_text_hits,
)


@pytest.mark.asyncio
async def test_dataset_rename_and_document_rename_with_conflict_and_purged_checks(
    model_runtime,
):
    async with model_runtime() as env:
        await _grant_lifecycle_permissions()
        await server.state.access_control.grant_scope_role(
            "model-principal", tenant_id="model-tenant", role="OWNER"
        )
        reader_key = await server.state.api_key_store.issue_key(principal_id="ds-reader")
        writer_key = await server.state.api_key_store.issue_key(principal_id="ds-writer")
        await server.state.access_control.grant_scope_role(
            "ds-reader",
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            role="READER",
        )
        await server.state.access_control.grant_scope_role(
            "ds-writer",
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            role="WRITER",
        )

        # Create a second dataset in the same workspace for conflict testing.
        ds2 = await env.client.post(
            "/v4/catalog/datasets",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "secondary",
                "dataset_name": "Secondary Collection",
            },
        )
        assert ds2.status_code == 201, ds2.text

        # Non-OWNER cannot rename dataset (403).
        denied_ds = await env.client.patch(
            "/v4/catalog/datasets/main",
            headers={"X-API-Key": writer_key},
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "name": "Unauthorized Rename",
            },
        )
        assert denied_ds.status_code == 403

        # OWNER renames dataset via AsyncMesaV4Client.
        sdk = AsyncMesaV4Client(base_url="http://test")
        await sdk._client.aclose()
        sdk._client = env.client
        renamed_ds = await sdk.rename_dataset(
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            name="Primary Legal Archive",
        )
        assert renamed_ds["dataset_id"] == "main"
        assert renamed_ds["name"] == "Primary Legal Archive"
        ds_list = await sdk.list_datasets(
            tenant_id="model-tenant", workspace_id="default"
        )
        main_entry = next(d for d in ds_list["datasets"] if d["dataset_id"] == "main")
        assert main_entry["name"] == "Primary Legal Archive"

        # Rename conflict against another dataset in the same workspace -> 409.
        conflict_ds = await env.client.patch(
            "/v4/catalog/datasets/main",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "name": "Secondary Collection",
            },
        )
        assert conflict_ds.status_code == 409

        # Unknown dataset -> 404.
        missing_ds = await env.client.patch(
            "/v4/catalog/datasets/nonexistent",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "name": "Missing",
            },
        )
        assert missing_ds.status_code == 404

        # Insert a document and test document title rename.
        await _insert_document(
            env, document="doc-rename", title="Old Title", content="Renameable content."
        )
        await _consume(env, 4)

        # READER cannot rename document (403).
        denied_doc = await env.client.patch(
            "/v4/documents/doc-rename",
            headers={"X-API-Key": reader_key},
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "title": "Reader Rename",
            },
        )
        assert denied_doc.status_code == 403

        # WRITER can rename document.
        writer_rename = await env.client.patch(
            "/v4/documents/doc-rename",
            headers={"X-API-Key": writer_key},
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "title": "Writer Updated Title",
            },
        )
        assert writer_rename.status_code == 200, writer_rename.text
        assert writer_rename.json()["title"] == "Writer Updated Title"

        # SDK rename_document also works and updates listings.
        sdk_rename = await sdk.rename_document(
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            document_id="doc-rename",
            title="Final Canonical Title",
        )
        assert sdk_rename["title"] == "Final Canonical Title"
        docs = await sdk.list_documents(
            tenant_id="model-tenant", workspace_id="default", dataset_id="main"
        )
        doc_entry = next(d for d in docs["documents"] if d["document_id"] == "doc-rename")
        assert doc_entry["title"] == "Final Canonical Title"

        # Purge document -> rename is refused with 409!
        await _purge_document(env, "doc-rename")
        purged_rename = await env.client.patch(
            "/v4/documents/doc-rename",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "main",
                "title": "Should Fail On Purged",
            },
        )
        assert purged_rename.status_code == 409
        assert "purged" in purged_rename.json()["detail"].lower()

        # SDK path-segment encoding handles reserved URL characters like '#' in SourceIdentifiers.
        await sdk.create_document(
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            document_id="doc#section-1",
            title="Initial Section Title",
        )
        hash_rename = await sdk.rename_document(
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            document_id="doc#section-1",
            title="Renamed Section Title",
        )
        assert hash_rename["document_id"] == "doc#section-1"
        assert hash_rename["title"] == "Renamed Section Title"
        hash_purge = await sdk.purge_document(
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="main",
            document_id="doc#section-1",
        )
        assert hash_purge["document_id"] == "doc#section-1"
        assert hash_purge["state"] == "PURGED"


@pytest.mark.asyncio
async def test_dataset_delete_recovers_after_midway_failure_and_isolates_sibling(
    model_runtime, monkeypatch
):
    async with model_runtime(MESA_EMBEDDING_ENABLED=True) as env:
        await _grant_lifecycle_permissions()
        await server.state.access_control.grant_scope_role(
            "model-principal", tenant_id="model-tenant", role="OWNER"
        )
        writer_key = await server.state.api_key_store.issue_key(principal_id="ds-writer-only")
        await server.state.access_control.grant_scope_role(
            "ds-writer-only",
            tenant_id="model-tenant",
            workspace_id="default",
            dataset_id="doomed",
            role="WRITER",
        )

        # Create 'doomed' dataset and 'sibling' dataset.
        for ds_id in ("doomed", "sibling"):
            res = await env.client.post(
                "/v4/catalog/datasets",
                json={
                    "tenant_id": "model-tenant",
                    "workspace_id": "default",
                    "dataset_id": ds_id,
                    "dataset_name": f"Dataset {ds_id}",
                },
            )
            assert res.status_code == 201, res.text

        # Start an active session bound to 'doomed' and one bound to 'sibling'.
        doomed_sess = (
            await env.client.post(
                "/v4/sessions/start",
                json={
                    "tenant_id": "model-tenant",
                    "workspace_id": "default",
                    "dataset_ids": ["doomed"],
                    "agent_id": "model-agent",
                },
            )
        ).json()["session_id"]
        sibling_sess = (
            await env.client.post(
                "/v4/sessions/start",
                json={
                    "tenant_id": "model-tenant",
                    "workspace_id": "default",
                    "dataset_ids": ["sibling"],
                    "agent_id": "model-agent",
                },
            )
        ).json()["session_id"]

        # Plant an active MCP project binding pointing at 'doomed'.
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "INSERT INTO mcp_clients (client_id, display_name, client_type, principal_id, "
                "enabled, created_at, updated_at) "
                "VALUES ('c-doomed', 'Client', 'codex', 'model-principal', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await db.execute(
                "INSERT INTO mcp_project_bindings "
                "(binding_id, client_id, external_project_id, tenant_id, workspace_id, dataset_id, enabled) "
                "VALUES ('b-doomed', 'c-doomed', 'proj-1', 'model-tenant', 'default', 'doomed', 1)"
            )
            await db.commit()

        # Ingest 3 documents into 'doomed' and 1 into 'sibling'.
        markers = ("DOOMED_MARKER_ONE", "DOOMED_MARKER_TWO", "DOOMED_MARKER_THREE")
        for idx, marker in enumerate(markers, start=1):
            resp = await env.client.post(
                "/v4/memory/insert",
                json={
                    "session_id": doomed_sess,
                    "dataset_id": "doomed",
                    "document_id": f"doomed-doc-{idx}",
                    "revision_id": f"doomed-doc-{idx}-r1",
                    "revision_number": 1,
                    "chunk_id": f"doomed-doc-{idx}-c1",
                    "title": f"Doomed {idx}",
                    "source_ref": f"file:///doomed/{idx}.txt",
                    "content": f"{marker} confidential clause.",
                },
            )
            assert resp.status_code == 202, resp.text
        sib_resp = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": sibling_sess,
                "dataset_id": "sibling",
                "document_id": "sibling-doc-1",
                "revision_id": "sibling-doc-1-r1",
                "revision_number": 1,
                "chunk_id": "sibling-doc-1-c1",
                "title": "Sibling Doc",
                "source_ref": "file:///sibling/1.txt",
                "content": "SIBLING_SURVIVOR_MARKER protected text.",
            },
        )
        assert sib_resp.status_code == 202, sib_resp.text
        await _consume(env, 12)

        # Prime persistent dataset FTS on 'doomed' via a search.
        pre = await env.client.post(
            "/v4/memory/search",
            json={"session_id": doomed_sess, "query": "DOOMED_MARKER_ONE"},
        )
        assert pre.status_code == 200 and pre.json()["results"]

        # WRITER without PURGE cannot delete dataset (403).
        denied = await env.client.delete(
            "/v4/catalog/datasets/doomed",
            headers={"X-API-Key": writer_key},
            params={"tenant_id": "model-tenant", "workspace_id": "default"},
        )
        assert denied.status_code == 403

        # Force a mid-way failure on the 2nd document purge!
        orig_purge = type(env.dao).purge_v4_document
        purged_order: list[str] = []
        fail_once = {"armed": True}

        async def flaky_purge(self, **kwargs):
            doc_id = kwargs["document_id"]
            if len(purged_order) == 1 and fail_once["armed"]:
                fail_once["armed"] = False
                raise PurgeRetryPendingError("simulated mid-delete interruption")
            res = await orig_purge(self, **kwargs)
            purged_order.append(doc_id)
            return res

        monkeypatch.setattr(type(env.dao), "purge_v4_document", flaky_purge)

        first_attempt = await env.client.delete(
            "/v4/catalog/datasets/doomed",
            params={"tenant_id": "model-tenant", "workspace_id": "default"},
        )
        assert first_attempt.status_code == 503, first_attempt.text
        assert first_attempt.json()["detail"] == "dataset_delete_pending"
        assert len(purged_order) == 1

        # Already durably non-writable (DELETING) & absent from listings!
        mid_list = await env.client.get(
            "/v4/catalog/datasets",
            params={"tenant_id": "model-tenant", "workspace_id": "default"},
        )
        assert "doomed" not in {d["dataset_id"] for d in mid_list.json()["datasets"]}
        assert "sibling" in {d["dataset_id"] for d in mid_list.json()["datasets"]}

        # New writes & sessions into 'doomed' are refused immediately!
        new_sess = await env.client.post(
            "/v4/sessions/start",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_ids": ["doomed"],
                "agent_id": "model-agent",
            },
        )
        assert new_sess.status_code in (400, 403, 409, 422)
        new_doc = await env.client.post(
            "/v4/catalog/documents",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "doomed",
                "document_id": "late-doc",
                "title": "Late Doc",
            },
        )
        assert new_doc.status_code == 409

        # Retry completes the remaining 2 documents (never re-purging doc 1)!
        sdk = AsyncMesaV4Client(base_url="http://test")
        await sdk._client.aclose()
        sdk._client = env.client
        retry_res = await sdk.delete_dataset(
            tenant_id="model-tenant", workspace_id="default", dataset_id="doomed"
        )
        assert retry_res["state"] == "DELETED"
        assert retry_res["purged_documents"] == 2
        assert retry_res["remaining_documents"] == 0
        assert len(purged_order) == 3
        assert len(set(purged_order)) == 3

        await _consume(env, 20)

        # Verify all 3 doomed markers are gone from SQLite, session ended, binding disabled,
        # dataset-level RBAC revoked, and dataset still absent & unwritable.
        database = server.state.runtime_profile.storage_root / "mesa.db"
        for marker in markers:
            assert _sqlite_text_hits(database, marker) == {}

        with sqlite3.connect(database) as conn:
            sess_status = conn.execute(
                "SELECT status FROM v4_sessions WHERE session_id = ?", (doomed_sess,)
            ).fetchone()[0]
            assert sess_status == "ENDED"
            bind_enabled = conn.execute(
                "SELECT enabled FROM mcp_project_bindings WHERE binding_id = 'b-doomed'"
            ).fetchone()[0]
            assert bind_enabled == 0

        assert (
            await server.state.access_control.check_scope_role(
                "ds-writer-only",
                tenant_id="model-tenant",
                workspace_id="default",
                dataset_id="doomed",
                required_role="WRITER",
            )
            is False
        )
        recreate = await env.client.post(
            "/v4/catalog/datasets",
            json={
                "tenant_id": "model-tenant",
                "workspace_id": "default",
                "dataset_id": "doomed",
            },
        )
        assert recreate.status_code == 409

        # Sibling dataset is 100% untouched and searchable!
        sib_search = await env.client.post(
            "/v4/memory/search",
            json={"session_id": sibling_sess, "query": "SIBLING_SURVIVOR_MARKER"},
        )
        assert sib_search.status_code == 200
        assert any(
            prov["document_id"] == "sibling-doc-1"
            for r in sib_search.json()["results"]
            for prov in r["provenance"]
        )

        # Idempotent retry on already-deleted dataset returns DELETED.
        again = await sdk.delete_dataset(
            tenant_id="model-tenant", workspace_id="default", dataset_id="doomed"
        )
        assert again["state"] == "DELETED"
        assert again["purged_documents"] == 0
