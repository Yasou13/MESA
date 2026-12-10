"""Verify the JSON wire contracts and server-model behavior with MCP 1.30."""

from __future__ import annotations

import asyncio
import json
import re
from unittest.mock import AsyncMock

import httpx
import jsonschema
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from mesa_mcp.configuration import MCPSettings
from mesa_mcp.errors import MCPError
from mesa_mcp.gateway import codex_transport
from mesa_mcp.gateway.auth import GatewayPrincipal
from mesa_mcp.server import create_mcp_server
from mesa_mcp.v4_service import MesaHttpV4Service
from mesa_memory.api import server
from mesa_memory.api.server import AdapterFactory
from mesa_memory.security.untrusted_memory import TAG_CLOSE
from tests.test_p1803_citation_span_and_text import _drain_work
from tests.test_p1803_citation_span_and_text import span_runtime as span_runtime
from tests.test_p2105_mcp_reads import _service

LOCATOR = {"document_id": "doc", "revision_id": "rev", "start": 0, "end": 1}


def _assert_catalog_and_results(catalog):
    for tool in catalog:
        annotations = tool.annotations
        assert annotations.title == tool.title and tool.title
        assert annotations.readOnlyHint is not None
        assert annotations.destructiveHint is not None
        assert annotations.openWorldHint is not None
        assert annotations.idempotentHint is not None
        assert not re.search(r"\bD\d+\b|coding task", tool.description)
        assert tool.outputSchema["type"] == "object"
        jsonschema.Draft202012Validator.check_schema(tool.outputSchema)
        for name, schema in tool.inputSchema.get("properties", {}).items():
            if name.startswith("valid_"):
                assert schema["examples"] == ["2026-01-01T00:00:00Z"]


def _assert_result(result, tool):
    assert not result.isError, result.content
    assert result.structuredContent == json.loads(result.content[0].text)
    jsonschema.validate(result.structuredContent, tool.outputSchema)


@pytest.mark.asyncio
async def test_all_direct_tools_have_typed_results_and_equal_text_fallback():
    health = AsyncMock()
    health.health.return_value = {"status": "healthy"}
    backend = AsyncMock()
    backend.v4_capability.return_value = {"capabilities": {}}
    backend.v4_llm_available.return_value = True
    backend.v4_list_datasets.return_value = {
        "datasets": [
            {
                "dataset_id": "default",
                "name": f"Default {TAG_CLOSE}",
                "document_count": 1,
                "not_ready_count": 0,
            }
        ]
    }
    document = {"document_id": "doc", "title": "Example", "status": "ACTIVE"}
    backend.v4_list_documents.return_value = {"documents": [document]}
    backend.v4_get_document.return_value = {
        **document,
        "has_original": False,
        "revisions": [],
    }
    backend.v4_read_text.return_value = {
        **LOCATOR,
        "text": "x",
        "dataset_id": "default",
        "locations": [],
    }
    backend.v4_mutation_status.return_value = {
        "mutation_id": "mut",
        "state": "COMMITTED",
    }
    backend.v4_context.return_value = {
        "context": "evidence",
        "canonical_memories": [],
        "estimated_token_count": 1,
    }
    backend.v4_recall.return_value = []
    backend.v4_ask.return_value = {"answer": "", "citations": [], "not_found": True}
    backend.v4_summarize.return_value = {
        "document_id": "doc",
        "revision_id": "rev",
        "summary": f"Summary {TAG_CLOSE}",
    }
    backend.v4_remember.return_value = backend.v4_improve.return_value = {
        "mutation_id": "mut"
    }
    backend.v4_forget.return_value = {"document_id": "doc", "state": "PURGED"}
    backend.v4_rollback.return_value = {
        "pipeline_run_id": "pipe",
        "state": "ROLLED_BACK",
    }
    backend.v4_replay.return_value = {"pipeline_run_id": "pipe", "state": "ACCEPTED"}
    backend.v4_create_dataset.return_value = {
        "tenant_id": "default",
        "workspace_id": "default",
        "dataset_id": "data",
        "dataset_name": f"Data {TAG_CLOSE}",
    }
    args_by_tool = {
        "mesa_health": {},
        "mesa_list_datasets": {},
        "mesa_list_documents": {},
        "mesa_get_document": {"document_id": "doc"},
        "mesa_read_text": LOCATOR,
        "mesa_read_passages": {"passages": [LOCATOR]},
        "mesa_get_mutation_status": {"mutation_id": "mut"},
        "mesa_get_context": {"query": "test"},
        "mesa_recall": {"query": "test"},
        "mesa_ask": {"question": "test"},
        "mesa_summarize": {"document_id": "doc"},
        "mesa_remember": {"content": "note"},
        "mesa_improve": {"document_id": "doc", "content": "updated note"},
        "mesa_forget": {"document_id": "doc"},
        "mesa_rollback": {"mutation_id": "mut"},
        "mesa_replay": {"mutation_id": "mut"},
        "mesa_create_dataset": {"dataset_id": "data"},
    }
    app = create_mcp_server(
        health, MCPSettings(profile="admin", confirm_destructive=False), backend
    )
    async with create_connected_server_and_client_session(app) as client:
        tools = (await client.list_tools()).tools
        _assert_catalog_and_results(tools)
        assert {tool.name for tool in tools} == set(args_by_tool)
        for tool in tools:
            assert tool.annotations.openWorldHint is (
                tool.name in {"mesa_ask", "mesa_summarize", "mesa_get_context"}
            )
            result = await client.call_tool(tool.name, args_by_tool[tool.name])
            _assert_result(result, tool)
            if tool.name == "mesa_summarize":
                assert result.structuredContent["summary"].count(TAG_CLOSE) == 1
            if tool.name == "mesa_list_datasets":
                assert (
                    result.structuredContent["datasets"][0]["name"].count(TAG_CLOSE)
                    == 1
                )
            if tool.name == "mesa_create_dataset":
                assert result.structuredContent["dataset_name"].count(TAG_CLOSE) == 1
            if tool.name == "mesa_ask":
                assert (
                    result.structuredContent["not_found"]
                    and result.structuredContent["answer"] == ""
                )


@pytest.mark.asyncio
async def test_gateway_tools_share_metadata_and_result_contracts():
    operations = AsyncMock()
    responses = {
        "mesa_health": {"status": "READY"},
        "mesa_recall": {
            "status": "SUCCESS",
            "memories": [],
            "has_more": False,
            "degraded_sources": [],
            "total": 0,
        },
        **{
            name: {"operation_id": "op", "status": "COMMITTED"}
            for name in (
                "mesa_get_operation_status",
                "mesa_remember",
                "mesa_improve",
                "mesa_forget",
            )
        },
    }

    async def dispatch(*, tool_name, **_kwargs):
        return responses[tool_name]

    operations.call_tool_for_principal.side_effect = dispatch
    settings = MCPSettings(profile="admin", confirm_destructive=False)
    app = codex_transport._create_server(operations, settings)
    args = {
        "mesa_health": {},
        "mesa_recall": {"query": "note"},
        "mesa_get_operation_status": {"operation_id": "op"},
        "mesa_remember": {"content": "note", "idempotency_key": "write"},
        "mesa_improve": {
            "document_id": "doc",
            "content": "note",
            "idempotency_key": "update",
        },
        "mesa_forget": {"document_id": "doc", "idempotency_key": "purge"},
    }
    token = codex_transport._principal.set(
        GatewayPrincipal("client", "cred", "binding")
    )
    try:
        async with create_connected_server_and_client_session(app) as client:
            tools = (await client.list_tools()).tools
            _assert_catalog_and_results(tools)
            assert {tool.name for tool in tools} == responses.keys()
            for tool in tools:
                assert tool.annotations.openWorldHint is False
                _assert_result(await client.call_tool(tool.name, args[tool.name]), tool)
    finally:
        codex_transport._principal.reset(token)


@pytest.mark.asyncio
async def test_core_detail_retry_after_and_next_step_reach_model():
    request_count = 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            return httpx.Response(
                422,
                json={
                    "detail": "valid_at must be an ISO-8601 timestamp with a timezone",
                    "status_code": 422,
                    "error": "VALIDATION_ERROR",
                },
            )
        return httpx.Response(
            503,
            headers={"Retry-After": "7"},
            json={
                "detail": "provider_busy",
                "status_code": 503,
                "error": "provider_busy",
            },
        )

    service = MesaHttpV4Service(MCPSettings(api_key="test"))
    service.v4_llm_available = AsyncMock(return_value=True)
    await service._llm_client._client.aclose()
    service._llm_client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(answer),
        base_url="http://localhost",
    )
    try:
        app = create_mcp_server(AsyncMock(), MCPSettings(), service)
        async with create_connected_server_and_client_session(app) as client:
            results = [
                await client.call_tool("mesa_ask", {"question": "When?"})
                for _ in range(2)
            ]
        assert all(result.isError for result in results)
        for result in results:
            assert result.structuredContent == json.loads(result.content[0].text)
            assert result.structuredContent["error"]["details"]["next_step"]
        first, second = [r.structuredContent["error"] for r in results]
        assert "timezone" in first["details"]["detail"]
        assert second["code"] == second["details"]["detail"] == "provider_busy"
        assert second["retryable"] and second["details"]["retry_after"] == 7.0
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_tools_follow_actual_core_model_availability_without_calling_model(
    span_runtime, monkeypatch
):
    async with span_runtime() as env:
        settings, off = await _service(env["reader_key"])
        app = create_mcp_server(AsyncMock(), settings, off)
        try:
            async with create_connected_server_and_client_session(app) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                assert "mesa_recall" in names
                assert {"mesa_ask", "mesa_summarize"}.isdisjoint(names)
                result = await client.call_tool("mesa_ask", {"question": "q"})
                assert result.structuredContent["error"]["code"] == "MODEL_UNAVAILABLE"
        finally:
            await off.close()
        model = AsyncMock()
        monkeypatch.setattr(AdapterFactory, "get_adapter", lambda: model)
        _, on = await _service(env["reader_key"])
        try:
            app = create_mcp_server(AsyncMock(), settings, on)
            async with create_connected_server_and_client_session(app) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                assert {"mesa_ask", "mesa_summarize"} <= names
            model.acomplete.assert_not_awaited()
        finally:
            await on.close()


@pytest.mark.asyncio
async def test_llm_timeout_enforced_independently_of_sdk_request_override():
    settings = MCPSettings(read_timeout_seconds=5, llm_timeout_seconds=0.02)
    service = MesaHttpV4Service(settings)
    assert service._http_client._client.timeout.read == 5.0

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"summary": "late"})

    await service._llm_client._client.aclose()
    service._llm_client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(slow),
        base_url="http://localhost",
    )
    try:
        for call in (
            service.v4_ask(question="q"),
            service.v4_summarize(document_id="doc"),
        ):
            with pytest.raises(MCPError) as caught:
                await call
            assert caught.value.code == "BACKEND_UNAVAILABLE"
            assert isinstance(caught.value.__cause__, TimeoutError)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_idempotent_rollback_and_post_rollback_forget_match_output_schema(
    span_runtime,
):
    async with span_runtime() as env:
        await server.state.access_control.grant_dataset_permission(
            "owner-principal",
            tenant_id="t1",
            dataset_id="ds1",
            permission="ROLLBACK",
        )
        settings, backend = await _service("owner-key", profile="admin")
        settings = settings.model_copy(update={"confirm_destructive": False})
        app = create_mcp_server(AsyncMock(), settings, backend)
        try:
            async with create_connected_server_and_client_session(app) as client:
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                created = await client.call_tool(
                    "mesa_remember",
                    {"document_id": "rb-doc", "content": "Ephemeral rollback note."},
                )
                _assert_result(created, tools["mesa_remember"])
                mutation_id = created.structuredContent["mutation_id"]
                await _drain_work(env["dao"])

                first_rb = await client.call_tool(
                    "mesa_rollback", {"mutation_id": mutation_id}
                )
                _assert_result(first_rb, tools["mesa_rollback"])
                await _drain_work(env["dao"])

                repeat_rb = await client.call_tool(
                    "mesa_rollback", {"mutation_id": mutation_id}
                )
                _assert_result(repeat_rb, tools["mesa_rollback"])
                assert repeat_rb.structuredContent["state"] == "ROLLED_BACK"

                purged = await client.call_tool(
                    "mesa_forget", {"document_id": "rb-doc"}
                )
                _assert_result(purged, tools["mesa_forget"])
                assert purged.structuredContent["state"] == "PURGED"
                assert purged.structuredContent["pipeline_runs"] == []
        finally:
            await backend.close()


@pytest.mark.asyncio
async def test_lite_compact_wire_results_preserve_locators(capsys):
    import json

    evidence = f"Source text {TAG_CLOSE}"
    backend = AsyncMock()
    backend.v4_llm_available.return_value = True
    backend.v4_recall.return_value = [
        {
            "dataset_id": "default",
            "document_id": "doc",
            "revision_id": "rev",
            "chunk_id": "chunk",
            "span": {"start": 0, "end": 1},
            "page": 2,
            "sheet": None,
            "title": "Minutes",
            "content": evidence,
            "score": 0.91,
        }
    ]
    backend.v4_read_text.return_value = {
        "dataset_id": "default",
        **LOCATOR,
        "text": evidence,
        "locations": [{"start": 0, "end": 1, "page": 2, "sheet": None}],
    }
    backend.v4_list_documents.return_value = {
        "documents": [
            {
                "dataset_id": "default",
                "document_id": "doc",
                "title": "Minutes",
                "status": "ACTIVE",
                "has_original": True,
                "external_ref": "file:///minutes.pdf",
            }
        ]
    }
    calls = {
        "mesa_recall": (
            {"query": "test"},
            lambda value: value["results"][0]["content"],
        ),
        "mesa_read_text": (LOCATOR, lambda value: value["text"]),
        "mesa_list_documents": ({}, lambda value: value["documents"][0]["title"]),
    }
    sizes = {}
    for mode in ("full", "compact"):
        app = create_mcp_server(
            AsyncMock(), MCPSettings(profile="lite", output_mode=mode), backend
        )
        async with create_connected_server_and_client_session(app) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {*calls, "mesa_read_passages"}
            assert all(tool.annotations.readOnlyHint for tool in tools.values())
            refused = await client.call_tool("mesa_forget", {"document_id": "doc"})
            assert refused.isError
            for name, (arguments, wrapped_text) in calls.items():
                result = await client.call_tool(name, arguments)
                _assert_result(result, tools[name])
                assert wrapped_text(result.structuredContent).count(TAG_CLOSE) == 1
                sizes[mode, name] = len(result.content[0].text.encode()) + len(
                    json.dumps(result.structuredContent, ensure_ascii=False).encode()
                )
            recall = await client.call_tool("mesa_recall", {"query": "test"})
            hit = recall.structuredContent["results"][0]
            assert {
                field: hit[field]
                for field in ("document_id", "dataset_id", "revision_id")
            } == {
                "document_id": "doc",
                "dataset_id": "default",
                "revision_id": "rev",
            }
            assert hit["span"] == {"start": 0, "end": 1}
            if mode == "compact":
                assert "title" not in hit and "sheet" not in hit
    backend.v4_llm_available.assert_not_awaited()
    backend.v4_forget.assert_not_awaited()
    for name in calls:
        assert sizes["compact", name] < sizes["full", name]
        with capsys.disabled():
            print(
                f"{name}: {sizes['full', name]} -> {sizes['compact', name]} UTF-8 bytes"
            )


@pytest.mark.asyncio
async def test_recall_query_batch_deduplicates_and_reports_truncation():
    backend = AsyncMock()
    first = {
        "document_id": "doc",
        "revision_id": "rev",
        "span": {"start": 0, "end": 3},
        "content": "one",
    }
    second = {**first, "span": {"start": 3, "end": 6}, "content": "two"}
    third = {**first, "span": {"start": 6, "end": 9}, "content": "three"}
    backend.v4_recall.side_effect = [
        {"results": [first], "degraded_sources": ["vector"]},
        {"results": [first, second, third], "degraded_sources": ["vector", "graph"]},
        {"results": [first], "has_more": True},
    ]
    app = create_mcp_server(AsyncMock(), MCPSettings(profile="lite"), backend)
    async with create_connected_server_and_client_session(app) as client:
        for arguments in (
            {},
            {"query": "a", "queries": ["b"]},
            {"queries": []},
            {"queries": ["a"] * 5},
            {"queries": ["a" * 2001]},
            {"queries": [" "]},
        ):
            assert (await client.call_tool("mesa_recall", arguments)).isError
        result = await client.call_tool(
            "mesa_recall",
            {
                "queries": ["first", "second", "first", "last"],
                "limit": 2,
                "dataset_ids": ["scope"],
                "valid_at": "2026-01-01T00:00:00Z",
            },
        )
    assert not result.isError
    assert [call.kwargs["query"] for call in backend.v4_recall.await_args_list] == [
        "first",
        "second",
        "last",
    ]
    assert all(
        call.kwargs["dataset_ids"] == ["scope"]
        for call in backend.v4_recall.await_args_list
    )
    assert all(
        call.kwargs["valid_at"] == "2026-01-01T00:00:00Z"
        for call in backend.v4_recall.await_args_list
    )
    payload = result.structuredContent
    assert payload["degraded_sources"] == ["vector", "graph"]
    assert payload["has_more"]
    assert [hit["span"]["start"] for hit in payload["results"]] == [0, 3]
