"""P2-03: model flags, skipped projections and backfill in the real runtime."""

from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from mesa_memory.api import server
from mesa_storage.rebuild_preparation import _backlog_counts
from tests.test_d008_model_enabled_runtime_e2e import _embedding_service
from tests.test_v4_retry_lifecycle import _FlakyProvider


@pytest.fixture
def model_runtime(tmp_path, monkeypatch):
    provider = _FlakyProvider()
    for key in (
        "MESA_MODEL_ENABLED",
        "MESA_EMBEDDING_ENABLED",
        "MESA_EXTRACTION_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "MESA_RUNTIME_PROFILE": "combined",
        "MESA_STORAGE_ROOT": str(tmp_path / "storage"),
        "MESA_LOAD_DOTENV": "false",
        "MESA_EXTERNAL_PROVIDER_ENABLED": "true",
        "MESA_EMBEDDING_DIMENSION": "384",
        "MESA_LLM_MODEL": "mock:test",
        "MESA_API_KEY": "model-test-key",
        "MESA_PRINCIPAL_ID": "model-principal",
        "MESA_PRINCIPAL_STATUS": "active",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(
        server.AdapterFactory, "get_adapter", staticmethod(lambda *a, **k: provider)
    )
    # An external service stays callable even when model loading is disabled.
    # Only the production runtime guards may prevent these provider calls.
    monkeypatch.setattr(
        server, "_get_embedding_service", lambda **kw: _embedding_service(provider)
    )

    async def hold_polling(*args, **kwargs):
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_run_combined_durable_consumer", hold_polling)

    @asynccontextmanager
    async def runtime(**flags):
        for name, value in flags.items():
            monkeypatch.setenv(
                name, str(value).lower() if isinstance(value, bool) else str(value)
            )
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(server.lifespan(server.app))
            dao = server.state.dao
            await dao.ensure_v4_catalog_scope(
                tenant_id="model-tenant", workspace_id="default", dataset_id="main"
            )
            access = server.state.access_control
            await access.grant_principal_permission(
                "model-principal", "model-agent", "SESSION_CREATE"
            )
            await access.grant_scope_role(
                "model-principal",
                tenant_id="model-tenant",
                workspace_id="default",
                dataset_id="main",
                role="WRITER",
            )
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server.app),
                    base_url="http://test",
                    headers={"X-API-Key": "model-test-key"},
                )
            )
            started = await client.post(
                "/v4/sessions/start",
                json={
                    "tenant_id": "model-tenant",
                    "workspace_id": "default",
                    "dataset_ids": ["main"],
                    "agent_id": "model-agent",
                },
            )
            assert started.status_code == 201, started.text
            env = SimpleNamespace(
                dao=dao,
                provider=provider,
                client=client,
                session_id=started.json()["session_id"],
            )

            async def restart(**new_flags):
                await stack.aclose()
                for name, value in new_flags.items():
                    monkeypatch.setenv(name, str(value).lower())
                await stack.enter_async_context(server.lifespan(server.app))
                env.dao = server.state.dao
                # The ASGI client has no lifespan ownership and can be reopened.
                env.client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=server.app),
                        base_url="http://test",
                        headers={"X-API-Key": "model-test-key"},
                    )
                )

            env.restart = restart
            env.stop = stack.aclose
            yield env

    return runtime


async def _insert(env):
    response = await env.client.post(
        "/v4/memory/insert",
        json={
            "session_id": env.session_id,
            "dataset_id": "main",
            "document_id": "model-doc",
            "revision_id": "model-rev",
            "chunk_id": "model-chunk",
            "title": "Durable memory",
            "source_ref": "model-test",
            "content": "MESA preserves durable memory.",
            "idempotency_key": "model-insert",
        },
    )
    assert response.status_code == 202, response.text
    env.mutation_id = response.json()["mutation_id"]


async def _consume(env, count=1):
    for _ in range(count):
        await server._consume_combined_durable_work_once(
            env.dao,
            fact_extraction_service=server.state.fact_extraction_service,
            model_processing_enabled=server.state.fact_extraction_service is not None,
        )


async def _lanes(env):
    async with env.dao._sql.connection() as db:
        async with db.execute(
            "SELECT projection_name, state FROM projection_outbox WHERE mutation_id = ?",
            (env.mutation_id,),
        ) as cursor:
            return dict(await cursor.fetchall())


async def _search(env):
    response = await env.client.post(
        "/v4/memory/search",
        json={"session_id": env.session_id, "query": "durable memory"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"], response.text
    return response.json()


async def _assert_committed(env):
    mutation = await env.dao.get_mutation("model-agent", env.mutation_id)
    assert mutation["state"] == "COMMITTED"
    assert (await env.dao.get_pipeline_run(mutation["pipeline_run_id"]))[
        "state"
    ] == "COMMITTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [1, 2])
async def test_removed_settings_warn_once_and_start_in_mode_zero(
    model_runtime, mode, caplog, monkeypatch, tmp_path
):
    dotenv_path = tmp_path / "startup.env"
    dotenv_path.write_text("MESA_LEGAL_DOMAIN_MODE=obsolete-value\n", encoding="utf-8")
    monkeypatch.setenv("MESA_LEGAL_DOMAIN_MODE", "")
    monkeypatch.delenv("MESA_LEGAL_DOMAIN_MODE")
    with caplog.at_level("WARNING", logger="MESA_Config"):
        async with model_runtime(
            MESA_TIER3_MODE=mode,
            MESA_USE_V4="",
            MESA_LOAD_DOTENV=True,
            MESA_DOTENV_PATH=dotenv_path,
            MESA_EXTRACTION_ENABLED=False,
        ) as env:
            response = await env.client.get("/v4/capability")
            assert response.status_code == 200, response.text
            assert response.json()["validation"]["mode"] == 0
    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.name == "MESA_Config" and "has been removed" in rec.getMessage()
    ]
    for key in ("MESA_TIER3_MODE", "MESA_USE_V4", "MESA_LEGAL_DOMAIN_MODE"):
        assert sum(f"'{key}'" in warning for warning in warnings) == 1
    assert all("obsolete-value" not in warning for warning in warnings)


@pytest.mark.asyncio
async def test_no_model_flags_store_and_search_without_provider_calls(model_runtime):
    async with model_runtime() as env:
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        assert (await _lanes(env))["VECTOR"] == "SKIPPED"
        result = await _search(env)
        assert result["vector_lane"]["status"] == "semantic_runtime_disabled"
        assert env.provider.embeddings == env.provider.completions == 0


@pytest.mark.asyncio
async def test_embedding_enabled_without_extraction_commits_vectors(model_runtime):
    async with model_runtime(
        MESA_EMBEDDING_ENABLED=True, MESA_EXTRACTION_ENABLED=False
    ) as env:
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        assert (await _lanes(env))["VECTOR"] == "COMPLETED"
        assert env.provider.embeddings > 0
        assert env.provider.completions == 0
        assert (await _search(env))["vector_lane"]["search_executed"]


@pytest.mark.asyncio
async def test_extraction_enabled_without_embedding(model_runtime):
    async with model_runtime(MESA_EXTRACTION_ENABLED=True) as env:
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        assert (await _lanes(env))["VECTOR"] == "SKIPPED"
        await _search(env)
        assert env.provider.completions == 1 and env.provider.embeddings == 0


@pytest.mark.asyncio
async def test_disabling_embedding_guards_queries_with_existing_vectors(model_runtime):
    async with model_runtime(MESA_MODEL_ENABLED=True) as env:
        await _insert(env)
        await _consume(env, 3)
        before = env.provider.embeddings
        await env.restart(MESA_EMBEDDING_ENABLED=False, MESA_EXTRACTION_ENABLED=False)
        result = await _search(env)
        assert result["vector_lane"]["status"] == "semantic_runtime_disabled"
        assert env.provider.embeddings == before


@pytest.mark.asyncio
async def test_restart_backfills_skipped_vectors_without_hiding_records(model_runtime):
    async with model_runtime() as env:
        await _insert(env)
        await _consume(env, 3)
        await env.restart(MESA_EMBEDDING_ENABLED=True)
        assert (await _lanes(env))["VECTOR"] == "PENDING"
        await _assert_committed(env)
        await _search(env)
        await _consume(env)
        assert (await _lanes(env))["VECTOR"] == "COMPLETED"
        await _assert_committed(env)
        assert (await _search(env))["vector_lane"]["search_executed"]
        assert env.provider.completions == 0


@pytest.mark.asyncio
async def test_failing_backfill_keeps_committed_record_searchable(model_runtime):
    async with model_runtime() as env:
        await _insert(env)
        await _consume(env, 3)
        await env.restart(MESA_EMBEDDING_ENABLED=True)
        env.provider.fail_embeddings = 99
        for attempt in range(1, 6):
            await _consume(env)
            await _assert_committed(env)
            assert (await _lanes(env))["VECTOR"] == (
                "DEAD_LETTER" if attempt == 5 else "RETRY_PENDING"
            )
            await _search(env)
            async with env.dao._sql.transaction() as db:
                await db.execute(
                    "UPDATE projection_outbox SET lease_expires_at = datetime('now', '-1 second') "
                    "WHERE state = 'RETRY_PENDING'"
                )
                await db.commit()
        assert env.provider.completions == 0


@pytest.mark.asyncio
async def test_legacy_model_flag_enables_both_models(model_runtime):
    async with model_runtime(
        MESA_MODEL_ENABLED=True,
        MESA_EXTRACTION_ENABLED=True,
    ) as env:
        runtime = server.state.runtime_profile
        assert getattr(runtime, "embedding_enabled", None) is True
        assert getattr(runtime, "extraction_enabled", None) is True
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        assert set((await _lanes(env)).values()) == {"COMPLETED"}
        assert env.provider.embeddings > 0 and env.provider.completions == 1


@pytest.mark.asyncio
async def test_rebuild_preparation_excludes_skipped_outbox_rows(model_runtime):
    import sqlite3

    async with model_runtime(MESA_MODEL_ENABLED=True) as env:
        await _insert(env)
        await _consume(env, 3)
        async with env.dao._sql.transaction() as db:
            await db.execute(
                "UPDATE projection_outbox SET state = 'SKIPPED' WHERE projection_name = 'VECTOR'"
            )
            await db.commit()
        with sqlite3.connect(
            server.state.runtime_profile.storage_root / "mesa.db"
        ) as db:
            assert _backlog_counts(db)["projection"] == 0


@pytest.mark.asyncio
async def test_identity_change_rebuild_allows_skipped_vector_backfill(
    tmp_path, monkeypatch, model_runtime
):
    import argparse
    import hashlib

    from mesa_memory import rebuild_runner
    from mesa_storage.repositories.operations import OperationRepository
    from mesa_storage.sqlite_engine import AsyncEngine

    async with model_runtime(
        MESA_EMBEDDING_VERSION="v1",
        MESA_V4_REBUILD_ENABLED=True,
    ) as env:
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        assert (await _lanes(env))["VECTOR"] == "SKIPPED"

        storage_root = server.state.runtime_profile.storage_root
        # A vector-free generation now adopts the new identity without a rebuild.
        await env.restart(MESA_EMBEDDING_ENABLED=False, MESA_EMBEDDING_VERSION="v2")
        assert (await _lanes(env))["VECTOR"] == "SKIPPED"
        await _assert_committed(env)

        await env.stop()  # Offline rebuild needs the combined writer lock released.
        sql = AsyncEngine(str(storage_root / "mesa.db"))
        await sql.initialize()
        try:
            operations = OperationRepository(sql)
            submitted = await operations.submit(
                requested_by_principal_id="model-principal",
                idempotency_key="r6-identity-rebuild-backfill",
                payload_hash=hashlib.sha256(b"r6-identity-rebuild").hexdigest(),
            )
            operation_id = str(submitted["operation_id"])
        finally:
            await sql.close()

        work_root = tmp_path / "rebuild-work"
        work_root.mkdir()
        monkeypatch.setattr(
            rebuild_runner,
            "get_embedding_service",
            lambda **kw: _embedding_service(env.provider),
        )
        rc = await rebuild_runner.run_rebuild(
            argparse.Namespace(
                trusted_root=tmp_path,
                storage_root=storage_root,
                work_root=work_root,
                operation_id=operation_id,
                batch_size=100,
                lease_seconds=300,
            )
        )
        assert rc == rebuild_runner.EXIT_OK

        await env.restart(MESA_EMBEDDING_ENABLED=True, MESA_EMBEDDING_VERSION="v2")
        assert (await _lanes(env))["VECTOR"] == "PENDING"
        await _consume(env)
        assert (await _lanes(env))["VECTOR"] == "COMPLETED"
        await _assert_committed(env)
        result = await _search(env)
        assert result["vector_lane"]["search_executed"] is True
        assert result["degraded_sources"] == []

        vector_ids = await env.dao._vec.get_active_node_ids("model-agent")
        assert len(vector_ids) == 1
        await env.dao._vec.hard_delete(sorted(vector_ids)[0], "model-agent")
        repaired = await env.dao.reconcile_v4_projection_parity(repair=True)
        assert repaired["missing_artifacts"] == 1
        assert repaired["requeued_lanes"] == 1
        await _consume(env)
        assert (await env.dao.reconcile_v4_projection_parity())["missing_artifacts"] == 0
        await _assert_committed(env)


@pytest.mark.asyncio
async def test_rebuild_works_after_purge_and_rollback(
    tmp_path, monkeypatch, model_runtime
):
    import argparse
    import hashlib
    import sqlite3

    from mesa_memory import rebuild_runner
    from mesa_storage.repositories.operations import OperationRepository
    from mesa_storage.sqlite_engine import AsyncEngine

    async with model_runtime(MESA_V4_REBUILD_ENABLED=True) as env:
        res1 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-purge",
                "revision_id": "rev-purge",
                "chunk_id": "chunk-purge",
                "title": "Doc to purge",
                "source_ref": "ref-purge",
                "content": "This document will be purged.",
                "idempotency_key": "key-purge",
            },
        )
        assert res1.status_code == 202

        res2 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-rollback",
                "revision_id": "rev-rollback",
                "chunk_id": "chunk-rollback",
                "title": "Doc to rollback",
                "source_ref": "ref-rollback",
                "content": "This document will be rolled back.",
                "idempotency_key": "key-rollback",
            },
        )
        assert res2.status_code == 202
        mut2_id = res2.json()["mutation_id"]

        await _consume(env, 3)

        purge_res = await env.dao.purge_v4_document(
            tenant_id="model-tenant",
            dataset_id="main",
            document_id="doc-purge",
        )
        assert purge_res["state"] == "PURGED"

        mut2 = await env.dao.get_mutation("model-agent", mut2_id)
        rb_res = await env.dao.request_pipeline_rollback(mut2["pipeline_run_id"])
        assert rb_res["pipeline_run_id"] == mut2["pipeline_run_id"]

        await _consume(env, 5)

        storage_root = server.state.runtime_profile.storage_root

        with sqlite3.connect(storage_root / "mesa.db") as db:
            assert _backlog_counts(db)["projection"] == 0

        await env.stop()

        sql = AsyncEngine(str(storage_root / "mesa.db"))
        await sql.initialize()
        try:
            operations = OperationRepository(sql)
            submitted = await operations.submit(
                requested_by_principal_id="model-principal",
                idempotency_key="r8-purge-rollback-rebuild",
                payload_hash=hashlib.sha256(b"r8-rebuild").hexdigest(),
            )
            operation_id = str(submitted["operation_id"])
        finally:
            await sql.close()

        work_root = tmp_path / "rebuild-work"
        work_root.mkdir()
        monkeypatch.setattr(
            rebuild_runner,
            "get_embedding_service",
            lambda **kw: _embedding_service(env.provider),
        )
        rc = await rebuild_runner.run_rebuild(
            argparse.Namespace(
                trusted_root=tmp_path,
                storage_root=storage_root,
                work_root=work_root,
                operation_id=operation_id,
                batch_size=100,
                lease_seconds=300,
            )
        )
        assert rc == rebuild_runner.EXIT_OK


@pytest.mark.asyncio
async def test_time_qualified_search_supersession_without_dates(model_runtime):
    from datetime import datetime, timezone

    async with model_runtime() as env:
        # r1, no dates
        res1 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-rev-time",
                "revision_id": "r1",
                "chunk_id": "c1",
                "title": "Tax Rate",
                "source_ref": "ref-1",
                "content": "Kira vergisi yüzde on oranındadır.",
                "idempotency_key": "k-r1",
            },
        )
        assert res1.status_code == 202
        await _consume(env, 3)

        # r2 superseding r1, no dates
        res2 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-rev-time",
                "revision_id": "r2",
                "revision_number": 2,
                "supersedes_revision_id": "r1",
                "chunk_id": "c2",
                "title": "Tax Rate",
                "source_ref": "ref-2",
                "content": "Kira vergisi yüzde yirmi oranındadır.",
                "idempotency_key": "k-r2",
            },
        )
        assert res2.status_code == 202
        await _consume(env, 3)

        now_iso = datetime.now(timezone.utc).isoformat()
        search_now = await env.client.post(
            "/v4/memory/search",
            json={
                "session_id": env.session_id,
                "query": "Kira vergisi yüzde",
                "valid_at": now_iso,
            },
        )
        assert search_now.status_code == 200
        results_now = search_now.json()["results"]
        assert len(results_now) == 1
        assert results_now[0]["provenance"][0]["revision_id"] == "r2"

        search_2000 = await env.client.post(
            "/v4/memory/search",
            json={
                "session_id": env.session_id,
                "query": "Kira vergisi yüzde",
                "valid_at": "2000-01-01T00:00:00Z",
            },
        )
        assert search_2000.status_code == 200
        results_2000 = search_2000.json()["results"]
        assert len(results_2000) == 1
        assert results_2000[0]["provenance"][0]["revision_id"] == "r2"


@pytest.mark.asyncio
async def test_time_qualified_search_supersession_with_dates(model_runtime):
    async with model_runtime() as env:
        # r1 with valid_to=2020-01-01T00:00:00Z
        res1 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-rev-dated",
                "revision_id": "r1-dated",
                "chunk_id": "c1-dated",
                "title": "Tax Rate Dated",
                "source_ref": "ref-1-dated",
                "content": "Kira bedeli yüzde on beş.",
                "idempotency_key": "k-r1-dated",
                "metadata": {"valid_to": "2020-01-01T00:00:00Z"},
            },
        )
        assert res1.status_code == 202
        await _consume(env, 3)

        # r2 with valid_from=2020-01-01T00:00:00Z
        res2 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "doc-rev-dated",
                "revision_id": "r2-dated",
                "revision_number": 2,
                "supersedes_revision_id": "r1-dated",
                "chunk_id": "c2-dated",
                "title": "Tax Rate Dated",
                "source_ref": "ref-2-dated",
                "content": "Kira bedeli yüzde yirmi beş.",
                "idempotency_key": "k-r2-dated",
                "metadata": {"valid_from": "2020-01-01T00:00:00Z"},
            },
        )
        assert res2.status_code == 202
        await _consume(env, 3)

        # valid_at=2019-06-01 returns r1
        search_2019 = await env.client.post(
            "/v4/memory/search",
            json={
                "session_id": env.session_id,
                "query": "Kira bedeli yüzde",
                "valid_at": "2019-06-01T00:00:00Z",
            },
        )
        assert search_2019.status_code == 200
        results_2019 = search_2019.json()["results"]
        assert len(results_2019) == 1
        assert results_2019[0]["provenance"][0]["revision_id"] == "r1-dated"

        # valid_at=2021-06-01 returns r2
        search_2021 = await env.client.post(
            "/v4/memory/search",
            json={
                "session_id": env.session_id,
                "query": "Kira bedeli yüzde",
                "valid_at": "2021-06-01T00:00:00Z",
            },
        )
        assert search_2021.status_code == 200
        results_2021 = search_2021.json()["results"]
        assert len(results_2021) == 1
        assert results_2021[0]["provenance"][0]["revision_id"] == "r2-dated"


@pytest.mark.asyncio
async def test_external_openai_compatible_provider_makes_zero_embedding_calls_when_disabled(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI

    from mesa_memory.config import config
    from mesa_memory.embedding import service as embedding_service_mod

    original_config = {
        field: getattr(config, field)
        for field in (
            "external_provider_enabled",
            "embedding_model",
            "embedding_dimension",
            "embedding_version",
            "embedding_model_revision",
            "embedding_normalized",
        )
    }
    calls: list[tuple[str, str]] = []

    class CountingExternalTransport:
        def __init__(self, identity) -> None:
            self.identity = identity

        def embed_document(self, text: str) -> list[float]:
            calls.append(("document", text))
            return [1.0, 0.0, 0.0, 0.0]

        async def aembed_document(self, text: str) -> list[float]:
            calls.append(("document", text))
            return [1.0, 0.0, 0.0, 0.0]

        def embed_query(self, text: str) -> list[float]:
            calls.append(("query", text))
            return [1.0, 0.0, 0.0, 0.0]

        async def aembed_query(self, text: str) -> list[float]:
            calls.append(("query", text))
            return [1.0, 0.0, 0.0, 0.0]

    for key, value in {
        "MESA_RUNTIME_PROFILE": "combined",
        "MESA_STORAGE_ROOT": str(tmp_path / "external-disabled-storage"),
        "MESA_LOAD_DOTENV": "false",
        "MESA_MODEL_ENABLED": "false",
        "MESA_EMBEDDING_ENABLED": "false",
        "MESA_EXTRACTION_ENABLED": "false",
        "MESA_EXTERNAL_PROVIDER_ENABLED": "true",
        "MESA_EMBEDDING_MODEL": "openai_compatible:external-test-model",
        "MESA_EMBEDDING_DIMENSION": "4",
        "MESA_EMBEDDING_VERSION": "v1",
        "MESA_EMBEDDING_NORMALIZED": "true",
        "MESA_LLM_API_KEY": "test-only-key",
        "MESA_EMBEDDING_API_KEY": "test-only-key",
        "MESA_API_KEY": "model-test-key",
        "MESA_PRINCIPAL_ID": "model-principal",
        "MESA_PRINCIPAL_STATUS": "active",
    }.items():
        monkeypatch.setenv(key, value)

    monkeypatch.setattr(
        embedding_service_mod,
        "_OpenAICompatibleEmbeddingBackend",
        CountingExternalTransport,
    )

    async def hold_polling(*args, **kwargs):
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(server, "_run_combined_durable_consumer", hold_polling)

    try:
        async with server.lifespan(FastAPI()):
            dao = server.state.dao
            await dao.ensure_v4_catalog_scope(
                tenant_id="model-tenant", workspace_id="default", dataset_id="main"
            )
            access = server.state.access_control
            await access.grant_principal_permission(
                "model-principal", "model-agent", "SESSION_CREATE"
            )
            await access.grant_scope_role(
                "model-principal",
                tenant_id="model-tenant",
                workspace_id="default",
                dataset_id="main",
                role="WRITER",
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://test",
                headers={"X-API-Key": "model-test-key"},
            ) as client:
                started = await client.post(
                    "/v4/sessions/start",
                    json={
                        "tenant_id": "model-tenant",
                        "workspace_id": "default",
                        "dataset_ids": ["main"],
                        "agent_id": "model-agent",
                    },
                )
                assert started.status_code == 201, started.text
                env = SimpleNamespace(
                    dao=dao,
                    client=client,
                    session_id=started.json()["session_id"],
                )
                await _insert(env)
                await _consume(env, 3)
                await _assert_committed(env)
                assert (await _lanes(env))["VECTOR"] == "SKIPPED"
                result = await _search(env)
                assert result["vector_lane"]["status"] == "semantic_runtime_disabled"
                assert result["degraded_sources"] == ["vector"]
                assert calls == []
    finally:
        embedding_service_mod.set_global_embedding_service(None)
        for field, value in original_config.items():
            object.__setattr__(config, field, value)


@pytest.mark.asyncio
async def test_backfill_keeps_identity_of_skipped_mutation_with_vectors(model_runtime):
    async with model_runtime(MESA_EMBEDDING_ENABLED=True) as env:
        await _insert(env)
        await _consume(env, 3)
        await _assert_committed(env)
        # A committed record with vectors reaches a SKIPPED VECTOR lane: parity
        # repair requeues the lane, then the runtime restarts with embedding off.
        vector_ids = await env.dao._vec.get_active_node_ids("model-agent")
        await env.dao._vec.hard_delete(sorted(vector_ids)[0], "model-agent")
        assert (await env.dao.reconcile_v4_projection_parity(repair=True))[
            "requeued_lanes"
        ] == 1
        await env.restart(MESA_EMBEDDING_ENABLED=False)
        await _consume(env)
        assert (await _lanes(env))["VECTOR"] == "SKIPPED"
        await _assert_committed(env)

        async def identity():
            async with env.dao._sql.connection() as db:
                async with db.execute(
                    "SELECT embedding_version, metadata_json FROM memory_mutations "
                    "WHERE mutation_id = ?",
                    (env.mutation_id,),
                ) as cursor:
                    return tuple(await cursor.fetchone())

        async with env.dao._sql.transaction() as db:
            await db.execute(
                "UPDATE memory_mutations SET embedding_version = 'v0' "
                "WHERE mutation_id = ?",
                (env.mutation_id,),
            )
            await db.commit()
        before = await identity()

        await env.restart(MESA_EMBEDDING_ENABLED=True)
        assert await identity() == before
        assert (await _lanes(env))["VECTOR"] == "PENDING"
        await _consume(env)
        # The durable identity still differs, so the lane fails closed.
        assert (await _lanes(env))["VECTOR"] == "RETRY_PENDING"
        await _assert_committed(env)
        assert (await _search(env))["degraded_sources"] == ["vector"]


@pytest.mark.asyncio
async def test_adaptive_retrieval_uses_configured_llm_even_when_extraction_is_off(
    model_runtime,
    monkeypatch,
):
    from mesa_memory.adapter.base import LLMNotConfiguredError

    async with model_runtime(MESA_EXTRACTION_ENABLED=False) as env:
        completions_before = env.provider.completions
        response = await env.client.get(
            f"/v4/sessions/{env.session_id}/context",
            params={"query": "weak query", "retrieval_mode": "adaptive"},
        )
        assert response.status_code == 200, response.text
        assert env.provider.completions == completions_before + 1

        # Without a configured LLM, adaptive context falls back cleanly to single retrieval.
        def _no_llm(*_a, **_k):
            raise LLMNotConfiguredError("no LLM configured")

        monkeypatch.setattr(server.AdapterFactory, "get_adapter", staticmethod(_no_llm))
        completions_after = env.provider.completions
        fallback = await env.client.get(
            f"/v4/sessions/{env.session_id}/context",
            params={"query": "weak query", "retrieval_mode": "adaptive"},
        )
        assert fallback.status_code == 200, fallback.text
        assert env.provider.completions == completions_after
        diagnostics = fallback.json().get("context_diagnostics", {})
        assert diagnostics.get("planner_status") == "planner_unavailable_fallback_single"


@pytest.mark.asyncio
async def test_restart_resumes_in_flight_projection_and_dispatch_at_once(
    model_runtime,
):
    async with model_runtime(MESA_EMBEDDING_ENABLED=True) as env:
        await _insert(env)
        await _consume(env, 1)

        claimed_projections = await env.dao.claim_projection_outbox(
            worker_id="combined-runtime", limit=10, lease_seconds=300
        )
        assert len(claimed_projections) >= 1
        assert claimed_projections[0]["state"] == "IN_FLIGHT"

        resp2 = await env.client.post(
            "/v4/memory/insert",
            json={
                "session_id": env.session_id,
                "dataset_id": "main",
                "document_id": "model-doc-2",
                "revision_id": "model-rev-2",
                "chunk_id": "model-chunk-2",
                "title": "Durable memory 2",
                "source_ref": "model-test",
                "content": "Second document text.",
                "idempotency_key": "model-insert-2",
            },
        )
        assert resp2.status_code == 202
        claimed_dispatches = await env.dao.claim_dispatch_queue(
            worker_id="combined-runtime", limit=10, lease_seconds=300
        )
        assert len(claimed_dispatches) >= 1
        assert claimed_dispatches[0]["state"] == "IN_FLIGHT"

        await env.restart(MESA_EMBEDDING_ENABLED=True)

        async with env.dao._sql.connection() as db:
            p_row = await (
                await db.execute(
                    "SELECT state, claimed_by, lease_expires_at FROM projection_outbox WHERE projection_id = ?",
                    (claimed_projections[0]["projection_id"],),
                )
            ).fetchone()
            d_row = await (
                await db.execute(
                    "SELECT state, claimed_by, lease_expires_at FROM dispatch_queue WHERE queue_record_id = ?",
                    (claimed_dispatches[0]["queue_record_id"],),
                )
            ).fetchone()
        assert p_row["state"] == "RETRY_PENDING"
        assert p_row["claimed_by"] is None
        assert p_row["lease_expires_at"] is None
        assert d_row["state"] == "RETRY_PENDING"
        assert d_row["claimed_by"] is None
        assert d_row["lease_expires_at"] is None

        # Work resumes at once and records commit without waiting for 300s lease
        await _consume(env, 6)
        mutation1 = await env.dao.get_mutation("model-agent", env.mutation_id)
        assert mutation1["state"] == "COMMITTED"


