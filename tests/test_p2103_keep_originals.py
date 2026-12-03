"""P21-03 tests: retain uploaded original files per revision (D127)."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import httpx
import pytest

from mesa_client import AsyncMesaV4Client, Mesa, MesaV4Client
from mesa_memory.api import server
from mesa_memory.config import config, refresh_config_from_environment
from mesa_storage.originals import original_path
from mesa_storage.recovery import (
    RecoveryError,
    create_backup,
    restore_backup,
    validate_snapshot,
)
from tests.test_p1803_citation_span_and_text import _drain_work
from tests.test_p1803_citation_span_and_text import span_runtime as span_runtime

FIXTURES = Path(__file__).parent / "fixtures" / "document_upload"
SCOPE = {"tenant_id": "t1", "workspace_id": "ws1", "dataset_id": "ds1"}


async def _upload(
    client: httpx.AsyncClient,
    name: str,
    raw: bytes,
    *,
    document_id: str,
) -> httpx.Response:
    return await client.post(
        "/v4/documents/upload",
        data={
            **SCOPE,
            "document_id": document_id,
            "title": f"Title {document_id}",
            "source_ref": f"file://{name}",
        },
        files={"file": (name, raw)},
    )


@pytest.mark.asyncio
async def test_original_download_by_reader_history_sdk_and_scope_denial(
    span_runtime,
) -> None:
    pdf_bytes = (FIXTURES / "sample.pdf").read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    txt_bytes = "Sözleşme madde 1: Kira süresi bir yıldır.\n".encode("utf-8")
    txt_sha = hashlib.sha256(txt_bytes).hexdigest()

    async with span_runtime() as env:
        owner, reader, outsider = env["owner"], env["reader"], env["outsider"]

        # 1. Upload rev 1 (PDF) and drain
        r1 = await _upload(owner, "sample.pdf", pdf_bytes, document_id="doc-orig")
        assert r1.status_code == 202, r1.text
        rev1_id = r1.json()["revision_id"]
        await _drain_work(env["dao"])

        # Blob exists on disk with 0600 permissions on POSIX
        blob = original_path(env["dao"].storage_root, pdf_sha)
        assert blob.is_file()
        assert blob.read_bytes() == pdf_bytes
        if os.name != "nt":
            assert stat.S_IMODE(blob.stat().st_mode) == 0o600

        # Status shows has_original=True on document and revision
        st = await reader.get("/v4/documents/doc-orig", params=SCOPE)
        assert st.status_code == 200, st.text
        st_body = st.json()
        assert st_body["has_original"] is True
        assert st_body["revisions"][0]["has_original"] is True
        assert st_body["revisions"][0]["original_sha256"] == pdf_sha
        assert st_body["revisions"][0]["original_filename"] == "sample.pdf"
        assert st_body["revisions"][0]["original_content_type"] == "application/pdf"
        assert st_body["revisions"][0]["original_size_bytes"] == len(pdf_bytes)

        # READER downloads active original
        dl = await reader.get("/v4/documents/doc-orig/original", params=SCOPE)
        assert dl.status_code == 200, dl.text
        assert dl.content == pdf_bytes
        assert dl.headers["content-type"] == "application/pdf"
        assert 'filename="sample.pdf"' in dl.headers["content-disposition"]
        assert dl.headers["x-content-type-options"] == "nosniff"
        assert dl.headers["x-mesa-original-sha256"] == pdf_sha

        # Outsider is refused (403)
        denied = await outsider.get("/v4/documents/doc-orig/original", params=SCOPE)
        assert denied.status_code == 403

        # Upload rev 2 (UTF-8 filename) superseding rev 1
        r2 = await _upload(owner, "sözleşme.txt", txt_bytes, document_id="doc-orig")
        assert r2.status_code == 202, r2.text
        rev2_id = r2.json()["revision_id"]
        await _drain_work(env["dao"])

        # Default download returns rev 2; explicit revision_id returns rev 1
        dl_active = await reader.get("/v4/documents/doc-orig/original", params=SCOPE)
        assert dl_active.status_code == 200
        assert dl_active.content == txt_bytes
        assert dl_active.headers["x-mesa-original-sha256"] == txt_sha
        assert "filename*=UTF-8''" in dl_active.headers["content-disposition"]

        dl_hist = await reader.get(
            "/v4/documents/doc-orig/original",
            params={**SCOPE, "revision_id": rev1_id},
        )
        assert dl_hist.status_code == 200
        assert dl_hist.content == pdf_bytes
        assert dl_hist.headers["content-type"] == "application/pdf"

        # Text-only ingest (/v4/documents) has has_original=False and 404 on /original
        r_text_only = await owner.post(
            "/v4/documents",
            json={
                **SCOPE,
                "document_id": "doc-text-only",
                "title": "Text only",
                "source_ref": "mem://text-only",
                "content": "No binary upload attached.",
            },
        )
        assert r_text_only.status_code == 202
        await _drain_work(env["dao"])
        st_text = await reader.get("/v4/documents/doc-text-only", params=SCOPE)
        assert st_text.json()["has_original"] is False
        assert st_text.json()["revisions"][0]["has_original"] is False
        no_orig = await reader.get("/v4/documents/doc-text-only/original", params=SCOPE)
        assert no_orig.status_code == 404

        # Async SDK get_document_original
        async with AsyncMesaV4Client(base_url="http://test") as async_sdk:
            await async_sdk._client.aclose()
            async_sdk._client = reader
            orig_v2 = await async_sdk.get_document_original(
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                document_id="doc-orig",
            )
            assert orig_v2["content"] == txt_bytes
            assert orig_v2["filename"] == "sözleşme.txt"
            assert orig_v2["sha256"] == txt_sha
            assert orig_v2["size_bytes"] == len(txt_bytes)

            orig_v1 = await async_sdk.get_document_original(
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                document_id="doc-orig",
                revision_id=rev1_id,
            )
            assert orig_v1["content"] == pdf_bytes
            assert orig_v1["filename"] == "sample.pdf"
            assert orig_v1["content_type"] == "application/pdf"
            assert rev2_id != rev1_id

        # Sync SDK & Mesa facade get_document_original
        def _mock_sync(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v4/documents/doc-orig/original"
            return httpx.Response(
                200,
                content=pdf_bytes,
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="sample.pdf"; filename*=UTF-8\'\'sample.pdf',
                    "X-MESA-Original-SHA256": pdf_sha,
                },
            )

        with MesaV4Client(base_url="http://test") as sync_sdk:
            sync_sdk._client.close()
            sync_sdk._client = httpx.Client(
                base_url="http://test", transport=httpx.MockTransport(_mock_sync)
            )
            got = sync_sdk.get_document_original(
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                document_id="doc-orig",
            )
            assert got["content"] == pdf_bytes
            assert got["filename"] == "sample.pdf"

        with Mesa(base_url="http://test", api_key="k", dataset_id="ds1") as mesa:
            mesa._client._client.close()
            mesa._client._client = httpx.Client(
                base_url="http://test", transport=httpx.MockTransport(_mock_sync)
            )
            got2 = mesa.get_document_original("doc-orig")
            assert got2["content"] == pdf_bytes
            assert got2["sha256"] == pdf_sha


@pytest.mark.asyncio
async def test_shared_original_bytes_and_refcounted_purge(span_runtime) -> None:
    pdf_bytes = (FIXTURES / "sample.pdf").read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        storage_root = env["dao"].storage_root

        # Two documents uploading identical bytes share one blob on disk
        ra = await _upload(owner, "copy_a.pdf", pdf_bytes, document_id="doc-share-a")
        rb = await _upload(owner, "copy_b.pdf", pdf_bytes, document_id="doc-share-b")
        assert ra.status_code == 202 and rb.status_code == 202
        await _drain_work(env["dao"])

        blob = original_path(storage_root, pdf_sha)
        assert blob.is_file()
        all_blobs = [p for p in (storage_root / "originals").rglob("*") if p.is_file()]
        assert all_blobs == [blob]

        # Purging doc-share-a keeps the shared blob because doc-share-b still references it
        purge_a = await owner.delete("/v4/catalog/documents/doc-share-a", params=SCOPE)
        assert purge_a.status_code in {200, 202}, purge_a.text
        assert blob.is_file()
        assert (
            await reader.get("/v4/documents/doc-share-a/original", params=SCOPE)
        ).status_code == 409
        dl_b = await reader.get("/v4/documents/doc-share-b/original", params=SCOPE)
        assert dl_b.status_code == 200
        assert dl_b.content == pdf_bytes

        # Purging doc-share-b removes the now-unshared blob from disk
        purge_b = await owner.delete("/v4/catalog/documents/doc-share-b", params=SCOPE)
        assert purge_b.status_code in {200, 202}, purge_b.text
        assert not blob.exists()


@pytest.mark.asyncio
async def test_original_cap_exceeded_and_setting_off(span_runtime, monkeypatch) -> None:
    pdf_bytes = (FIXTURES / "sample.pdf").read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    # 1. Cap exceeded: MESA_ORIGINAL_MAX_MB=1 with a 1.1 MiB text upload -> 413
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        monkeypatch.setattr(config, "original_max_mb", 1)
        big_txt = b"a" * (1024 * 1024 + 1024)
        over = await _upload(owner, "big.txt", big_txt, document_id="doc-over-cap")
        assert over.status_code == 413, over.text
        assert "original size limit" in over.json()["detail"]
        missing = await reader.get("/v4/documents/doc-over-cap", params=SCOPE)
        assert missing.status_code == 404

    # 2. Setting off: MESA_KEEP_ORIGINALS=false -> upload succeeds with no original stored
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        monkeypatch.setattr(config, "keep_originals", False)
        resp = await _upload(owner, "sample.pdf", pdf_bytes, document_id="doc-no-orig")
        assert resp.status_code == 202, resp.text
        await _drain_work(env["dao"])

        st = await reader.get("/v4/documents/doc-no-orig", params=SCOPE)
        assert st.status_code == 200
        assert st.json()["has_original"] is False
        assert st.json()["revisions"][0]["has_original"] is False
        assert not original_path(env["dao"].storage_root, pdf_sha).exists()
        dl = await reader.get("/v4/documents/doc-no-orig/original", params=SCOPE)
        assert dl.status_code == 404


@pytest.mark.asyncio
async def test_backup_restore_and_rebuild_include_originals(
    tmp_path: Path, monkeypatch
) -> None:
    trusted = tmp_path / "trusted"
    source_root = trusted / "storage"
    backup_root = trusted / "backup"
    restore_root = trusted / "restored"
    work_root = trusted / "work"
    trusted.mkdir(parents=True)
    work_root.mkdir(parents=True)

    pdf_bytes = (FIXTURES / "sample.pdf").read_bytes()
    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()

    for key in (
        "MESA_MODEL_ENABLED",
        "MESA_EMBEDDING_ENABLED",
        "MESA_EXTRACTION_ENABLED",
        "MESA_KEEP_ORIGINALS",
        "MESA_ORIGINAL_MAX_MB",
    ):
        monkeypatch.delenv(key, raising=False)
    for k, v in {
        "MESA_RUNTIME_PROFILE": "combined",
        "MESA_STORAGE_ROOT": str(source_root),
        "MESA_LOAD_DOTENV": "false",
        "MESA_API_KEY": "orig-backup-key-123456",
        "MESA_PRINCIPAL_ID": "orig-owner",
        "MESA_PRINCIPAL_STATUS": "active",
        "MESA_RATE_LIMIT_ENABLED": "false",
        "MESA_V4_REBUILD_ENABLED": "true",
    }.items():
        monkeypatch.setenv(k, v)
    refresh_config_from_environment()

    async def _hold_polling(*_a, **_k) -> None:
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_run_combined_durable_consumer", _hold_polling)

    # 1. Start runtime, upload PDF, drain, then shut down cleanly.
    async with server.lifespan(server.app):
        dao = server.state.dao
        ac = server.state.access_control
        await dao.ensure_v4_catalog_scope(
            tenant_id="t1", workspace_id="ws1", dataset_id="ds1"
        )
        await ac.grant_scope_role(
            "orig-owner", tenant_id="t1", workspace_id="ws1", dataset_id="ds1", role="OWNER"
        )
        await ac.grant_principal_permission(
            "orig-owner", "local-agent", "SESSION_CREATE"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://test",
            headers={"X-API-Key": "orig-backup-key-123456"},
        ) as client:
            r = await _upload(client, "sample.pdf", pdf_bytes, document_id="doc-bak")
            assert r.status_code == 202, r.text
            await _drain_work(dao)

    # 2. Backup, validate, and restore round trip
    backup_report = create_backup(source_root, backup_root, trusted, stores_stopped=True)
    assert backup_report["valid"] is True
    assert backup_report["sqlite"]["mesa.db"]["originals"]["originals_verified"] == 1
    assert original_path(backup_root, pdf_sha).read_bytes() == pdf_bytes

    restored = restore_backup(backup_root, restore_root, trusted)
    assert restored["restored"] is True
    assert original_path(restore_root, pdf_sha).read_bytes() == pdf_bytes

    # 3. Missing/corrupt original in backup fails validate_snapshot fail-closed
    tampered_backup = trusted / "tampered_backup"
    restore_backup(backup_root, tampered_backup, trusted)
    original_path(tampered_backup, pdf_sha).unlink()
    with pytest.raises(RecoveryError):
        validate_snapshot(tampered_backup)

    # 4. Offline rebuild preparation includes and validates the original in its backup
    from mesa_storage.projection_generations import ProjectionGenerationRepository
    from mesa_storage.rebuild_preparation import OfflineRebuildPreparer
    from mesa_storage.repositories.operations import OperationRepository
    from mesa_storage.sqlite_engine import AsyncEngine
    from mesa_storage.writer_lock import StorageWriterLock

    engine = AsyncEngine(str(source_root / "mesa.db"))
    await engine.initialize()
    try:
        ops = OperationRepository(engine)
        gens = ProjectionGenerationRepository(engine)
        op = await ops.submit(
            requested_by_principal_id="orig-owner",
            idempotency_key="rebuild-orig-1",
            payload_hash="a" * 64,
        )
        claimed = await ops.claim(op["operation_id"], runner_id="runner-1", lease_seconds=300)
        with StorageWriterLock.acquire(source_root, owner="runner-1") as writer_lock:
            prep = await OfflineRebuildPreparer(ops, gens).prepare(
                trusted_root=trusted,
                storage_root=source_root,
                work_root=work_root,
                operation=claimed,
                runner_id="runner-1",
                writer_lock=writer_lock,
                provider_manifest={"embedding_space_id": "local:BAAI/bge-m3:v1:1024:norm=true"},
            )
        assert original_path(prep.backup_root, pdf_sha).read_bytes() == pdf_bytes
        assert original_path(source_root, pdf_sha).read_bytes() == pdf_bytes
    finally:
        await engine.close()

    # 5. Boot from the restored root and download the original via HTTP
    monkeypatch.setenv("MESA_STORAGE_ROOT", str(restore_root))
    refresh_config_from_environment()
    async with server.lifespan(server.app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://test",
            headers={"X-API-Key": "orig-backup-key-123456"},
        ) as client:
            dl = await client.get("/v4/documents/doc-bak/original", params=SCOPE)
            assert dl.status_code == 200, dl.text
            assert dl.content == pdf_bytes
            assert dl.headers["x-mesa-original-sha256"] == pdf_sha
