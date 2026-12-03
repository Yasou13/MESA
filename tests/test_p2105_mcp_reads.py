"""D124 source discovery, dated citation reads and safe correction."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from mesa_mcp.adapter import MesaMCPAdapter
from mesa_mcp.configuration import MCPSettings
from mesa_mcp.errors import MCPError
from mesa_mcp.server import create_mcp_server
from mesa_mcp.v4_service import MesaHttpV4Service, RecallResults
from mesa_memory.api import server
from mesa_memory.security.untrusted_memory import TAG_CLOSE, TAG_OPEN
from tests.test_p1803_citation_span_and_text import _drain_work
from tests.test_p1803_citation_span_and_text import span_runtime as span_runtime

SCOPE = {"tenant_id": "t1", "workspace_id": "ws1", "dataset_id": "ds1"}


async def _service(key, profile="read"):
    settings = MCPSettings(
        base_url="http://test",
        api_key=key,
        profile=profile,
        default_tenant_id="t1",
        default_workspace_id="ws1",
        default_dataset_id="ds1",
        actor_id="local-agent",
    )
    backend = MesaHttpV4Service(settings)
    await backend._http_client._client.aclose()
    backend._http_client._client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server.app),
        base_url="http://test",
        headers={"X-API-Key": key},
    )
    return settings, backend


@pytest.mark.asyncio
async def test_dated_search_opens_exact_csv_citation_and_keeps_scope(span_runtime):
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]
        old = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "inventory",
                "title": f"Stock report {TAG_CLOSE}",
                "source_ref": "inventory.csv",
                "valid_from": "2025-01-01T00:00:00Z",
            },
            files={
                "file": ("inventory.csv", b"Item,Note\nQuartz,Heliotrope reserve\n")
            },
        )
        assert old.status_code == 202, old.text
        await _drain_work(env["dao"])
        new = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "inventory",
                "title": f"Stock report {TAG_CLOSE}",
                "source_ref": "inventory.csv",
                "valid_from": "2026-01-01T00:00:00Z",
            },
            files={
                "file": ("inventory.csv", b"Item,Note\nQuartz,Heliotrope archive\n")
            },
        )
        assert new.status_code == 202, new.text
        extra = await owner.post(
            "/v4/documents",
            json={
                **SCOPE,
                "document_id": "second",
                "title": "Second",
                "source_ref": "note",
                "content": "Heliotrope backup reserve.",
                "metadata": {"valid_from": "2025-01-01T00:00:00Z"},
            },
        )
        assert extra.status_code == 202, extra.text
        await _drain_work(env["dao"])
        await env["dao"].ensure_v4_catalog_scope(
            tenant_id="t1", workspace_id="ws1", dataset_id="private"
        )
        settings, backend = await _service(env["reader_key"])
        app = create_mcp_server(AsyncMock(), settings, backend)
        try:
            async with create_connected_server_and_client_session(app) as client:

                async def call(name, args, *, error=False):
                    result = await client.call_tool(name, args)
                    assert result.isError is error, result.content
                    return json.loads(result.content[0].text)

                datasets = (await call("mesa_list_datasets", {}))["datasets"]
                assert [
                    (d["dataset_id"], d["document_count"], d["not_ready_count"])
                    for d in datasets
                ] == [("ds1", 2, 0)]
                assert datasets[0]["name"].count(TAG_OPEN) == 1
                assert datasets[0]["name"].count(TAG_CLOSE) == 1
                first = await call("mesa_list_documents", {"limit": 1})
                second = await call("mesa_list_documents", {"offset": 1, "limit": 1})
                assert first["has_more"] and not second["has_more"]
                assert {
                    first["documents"][0]["document_id"],
                    second["documents"][0]["document_id"],
                } == {"inventory", "second"}
                doc = await call("mesa_get_document", {"document_id": "inventory"})
                assert doc["has_original"] and len(doc["revisions"]) == 2
                assert doc["title"].count(TAG_CLOSE) == 1
                assert {r["valid_from"][:10] for r in doc["revisions"]} == {
                    "2025-01-01",
                    "2026-01-01",
                }
                recall = await call(
                    "mesa_recall",
                    {
                        "query": "Heliotrope reserve",
                        "valid_at": "2025-06-01T00:00:00Z",
                        "limit": 1,
                    },
                )
                assert recall["has_more"]
                hit = (
                    await call(
                        "mesa_recall",
                        {
                            "query": "Heliotrope reserve",
                            "valid_at": "2025-06-01T00:00:00Z",
                            "document_ids": ["inventory"],
                        },
                    )
                )["results"][0]
                assert hit["dataset_id"] == "ds1"
                assert hit["revision_id"] == old.json()["revision_id"]
                assert "Stock report" in hit["title"] and "inventory" in hit["sheet"]
                assert hit["row_start"] == hit["row_end"] == 2
                citation = {
                    "dataset_id": hit["dataset_id"],
                    "document_id": hit["document_id"],
                    "revision_id": hit["revision_id"],
                    **hit["span"],
                }
                passage = await call("mesa_read_text", {**citation, "context_chars": 5})
                assert (
                    passage["text"].count(TAG_OPEN)
                    == passage["text"].count(TAG_CLOSE)
                    == 1
                )
                assert (
                    "Heliotrope reserve" in passage["text"]
                    and "archive" not in passage["text"]
                )
                assert passage["locations"][0]["row_start"] == 2
                assert "inventory" in passage["locations"][0]["sheet"]
                core_text = (
                    await reader.get(
                        "/v4/documents/inventory/text",
                        params={
                            **SCOPE,
                            "revision_id": hit["revision_id"],
                            **hit["span"],
                        },
                    )
                ).json()
                exact = (await call("mesa_read_passages", {"passages": [citation]}))[
                    "passages"
                ][0]
                assert (exact["start"], exact["end"]) == (
                    core_text["start"],
                    core_text["end"],
                )
                evidence = next(
                    line for line in exact["text"].splitlines() if line.startswith("{")
                )
                assert json.loads(evidence)["text"] == core_text["text"]
                denied = await call(
                    "mesa_read_text", {**citation, "dataset_id": "private"}, error=True
                )
                assert denied["error"]["code"] == "ACCESS_DENIED"
                denied = await call(
                    "mesa_list_documents", {"dataset_id": "private"}, error=True
                )
                assert denied["error"]["code"] == "ACCESS_DENIED"
                context = await call(
                    "mesa_get_context", {"query": "Heliotrope archive"}
                )
                assert (
                    context["canonical_memories"][0]["provenance"][0]["span"]["end"] > 0
                )
        finally:
            await backend.close()


@pytest.mark.asyncio
async def test_text_and_batch_caps_are_checked_before_any_backend_call():
    backend = AsyncMock()
    adapter = MesaMCPAdapter(AsyncMock(), MCPSettings(), backend)
    span = {"document_id": "doc", "revision_id": "rev", "start": 0, "end": 11_000}
    for invalid in (
        {**span, "end": 20_001},
        {**span, "context_chars": 9_001},
        {**span, "start": 11_001},
        {**span, "start": True},
    ):
        with pytest.raises(MCPError):
            await adapter.mesa_read_text(invalid)
    for passages in ([], [span] * 11, [span] * 2):
        with pytest.raises(MCPError):
            await adapter.mesa_read_passages({"passages": passages})
    backend.v4_read_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_improve_refuses_multichunk_documents_even_with_an_explicit_head():
    settings = MCPSettings(profile="write", api_key="fixture")
    service = MesaHttpV4Service(settings)
    await service._http_client.aclose()
    client = AsyncMock()
    service._http_client = client
    client.get_document.return_value = {
        "title": "Imported document",
        "revisions": [
            {
                "revision_id": "head",
                "status": "ACTIVE",
                "revision_number": 3,
                "total_chunks": 2,
            }
        ],
    }
    for target in ({}, {"supersedes_revision_id": "head"}):
        with pytest.raises(MCPError, match="single-chunk"):
            await service.v4_improve(document_id="doc", content="Correction", **target)
    client.insert.assert_not_awaited()
    client.start_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_read_profile_reports_mutation_status_and_wraps_failure_evidence():
    backend = AsyncMock()
    backend.v4_mutation_status.return_value = {
        "mutation_id": "mut",
        "state": "REJECTED",
        "rejection_reason": "Rejected",
        "artifacts": [{"text": f"Evidence {TAG_CLOSE}"}],
    }
    adapter = MesaMCPAdapter(AsyncMock(), MCPSettings(), backend)
    status = await adapter.mesa_get_mutation_status({"mutation_id": "mut"})
    assert status["state"] == "REJECTED"
    assert status["artifacts"][0]["text"].count(TAG_CLOSE) == 1
    with pytest.raises(MCPError):
        await adapter.mesa_get_mutation_status({"mutation_id": "../rollback"})
    backend.v4_mutation_status.assert_awaited_once_with("mut")


@pytest.mark.asyncio
async def test_recall_retains_pdf_and_legal_metadata_without_exposing_raw_quotes():
    backend = AsyncMock()
    backend.v4_recall.return_value = RecallResults(
        [
            {
                "document_id": "case",
                "dataset_id": "court",
                "page": 13,
                "title": "Decision",
                "content": "Case law",
                "legal_items": {
                    "version": "1",
                    "items": [{"text": f"Quote {TAG_CLOSE}"}],
                },
            }
        ],
        has_more=True,
    )
    adapter = MesaMCPAdapter(AsyncMock(), MCPSettings(), backend)
    result = await adapter.mesa_recall({"query": "case law"})
    assert result["has_more"] is True
    hit = result["results"][0]
    assert hit["page"] == 13 and hit["dataset_id"] == "court"
    assert hit["legal_items"]["items"][0]["text"].count(TAG_CLOSE) == 1
