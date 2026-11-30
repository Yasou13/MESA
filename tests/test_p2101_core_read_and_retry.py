"""P21-01 tests: Core read and retry blockers (D122 a-g)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from mesa_client import AsyncMesaV4Client, Mesa, MesaAPIError, MesaV4Client
from mesa_client.tools import execute_tool_call
from mesa_memory.api import server
from mesa_memory.config import MesaConfig, config, refresh_config_from_environment
from tests.test_p1803_citation_span_and_text import _drain_work
from tests.test_p1803_citation_span_and_text import span_runtime as span_runtime
from tests.test_p1901_openai_compat_adapter import FakeOpenAIServer
from tests.test_p1902_ask import _drain_all_work
from tests.test_p1902_ask import ask_runtime as ask_runtime

FIXTURES = Path(__file__).parent / "fixtures" / "document_upload"
SCOPE = {"tenant_id": "t1", "workspace_id": "ws1", "dataset_id": "ds1"}


# ---------------------------------------------------------------------------
# D122(a): add_file rewinds seekable file before retry (sync & async)
# ---------------------------------------------------------------------------


def test_sync_add_file_rewinds_before_503_retry(monkeypatch) -> None:
    monkeypatch.setattr("mesa_client.client.time.sleep", lambda _s: None)
    sample_bytes = (FIXTURES / "sample.pdf").read_bytes()
    seen_bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                503,
                json={
                    "error": "BACKEND_UNAVAILABLE",
                    "detail": "queue_over_capacity",
                    "status_code": 503,
                    "retryable": True,
                },
                headers={"Retry-After": "1"},
            )
        return httpx.Response(202, json={"revision_id": "rev-ok", "chunk_count": 2})

    with MesaV4Client(base_url="http://test") as client:
        client._client.close()
        client._client = httpx.Client(
            base_url="http://test", transport=httpx.MockTransport(handler)
        )
        res = client.add_file(
            FIXTURES / "sample.pdf",
            tenant_id="t1",
            workspace_id="ws1",
            dataset_id="ds1",
            document_id="doc-rewind-sync",
            title="Rewind Sync",
            source_ref="file://sample.pdf",
        )

    assert res["revision_id"] == "rev-ok"
    assert len(seen_bodies) == 2
    assert sample_bytes in seen_bodies[0]
    assert sample_bytes in seen_bodies[1]


@pytest.mark.asyncio
async def test_async_add_file_rewinds_before_503_retry(monkeypatch) -> None:
    async def _no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr("mesa_client.client.asyncio.sleep", _no_sleep)
    sample_bytes = (FIXTURES / "sample.pdf").read_bytes()
    seen_bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            return httpx.Response(
                503,
                json={
                    "error": "BACKEND_UNAVAILABLE",
                    "detail": "queue_over_capacity",
                    "status_code": 503,
                    "retryable": True,
                },
                headers={"Retry-After": "1"},
            )
        return httpx.Response(202, json={"revision_id": "rev-async-ok", "chunk_count": 2})

    async with AsyncMesaV4Client(base_url="http://test") as client:
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            base_url="http://test", transport=httpx.MockTransport(handler)
        )
        res = await client.add_file(
            FIXTURES / "sample.pdf",
            tenant_id="t1",
            workspace_id="ws1",
            dataset_id="ds1",
            document_id="doc-rewind-async",
            title="Rewind Async",
            source_ref="file://sample.pdf",
        )

    assert res["revision_id"] == "rev-async-ok"
    assert len(seen_bodies) == 2
    assert sample_bytes in seen_bodies[0]
    assert sample_bytes in seen_bodies[1]


# ---------------------------------------------------------------------------
# D122(b): queue_over_capacity 503 carries Retry-After from config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_queue_over_capacity_503_carries_retry_after(
    span_runtime, monkeypatch
) -> None:
    from mesa_storage.dao import QueueOverCapacityError

    async with span_runtime() as env:
        monkeypatch.setattr(config, "queue_retry_after_seconds", 7)

        async def _over_capacity(*_a: Any, **_k: Any) -> dict[str, Any]:
            raise QueueOverCapacityError("tenant_in_flight_limit")

        monkeypatch.setattr(type(env["dao"]), "admit_v4_memory", _over_capacity)
        # Use /v4/memory/insert so we don't wait 5s in _ingest_document's retry loop.
        started = await env["owner"].post(
            "/v4/sessions/start",
            json={
                "tenant_id": "t1",
                "workspace_id": "ws1",
                "dataset_ids": ["ds1"],
                "agent_id": "local-agent",
            },
        )
        assert started.status_code == 201, started.text
        session_id = started.json()["session_id"]

        resp = await env["owner"].post(
            "/v4/memory/insert",
            json={
                "session_id": session_id,
                "dataset_id": "ds1",
                "document_id": "doc-cap",
                "revision_id": "rev-cap",
                "chunk_id": "chk-cap",
                "title": "Cap",
                "source_ref": "file://cap.txt",
                "content": "Queue capacity test.",
                "idempotency_key": "cap-key-1",
            },
        )
        assert resp.status_code == 503, resp.text
        assert resp.headers.get("Retry-After") == "7"
        body = resp.json()
        assert body["detail"] == "queue_over_capacity"
        assert body["retry_after"] == 7.0
        assert body["retryable"] is True


# ---------------------------------------------------------------------------
# D122(c): safe provider error codes + retry_after on ask and summary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upstream_status", "upstream_body", "upstream_headers", "expected_code", "expected_retryable", "expected_retry_after"),
    [
        (
            429,
            {"error": {"message": "Rate limit exceeded for org SECRET_UPSTREAM_BODY", "type": "rate_limit_error"}},
            {"Retry-After": "17"},
            "provider_busy",
            True,
            17.0,
        ),
        (
            429,
            {"error": {"message": "You exceeded your current quota SECRET_UPSTREAM_BODY", "code": "insufficient_quota"}},
            {},
            "provider_quota",
            False,
            None,
        ),
        (
            401,
            {"error": {"message": "Invalid API key sk-super-secret-upstream-token-12345"}},
            {},
            "provider_auth",
            False,
            None,
        ),
        (
            500,
            {"error": {"message": "Internal upstream failure SECRET_UPSTREAM_BODY"}},
            {},
            "provider_unreachable",
            True,
            None,
        ),
    ],
    ids=["busy", "quota", "auth", "unreachable"],
)
async def test_ask_and_summary_return_safe_provider_error_codes(
    ask_runtime,
    upstream_status: int,
    upstream_body: dict[str, Any],
    upstream_headers: dict[str, str],
    expected_code: str,
    expected_retryable: bool,
    expected_retry_after: float | None,
) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _HeaderAwareFakeOpenAI(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            raw = json.dumps(upstream_body).encode("utf-8")
            self.send_response(upstream_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in upstream_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    httpd = HTTPServer(("127.0.0.1", 0), _HeaderAwareFakeOpenAI)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    try:
        async with ask_runtime(llm_model="fake-err-llm", llm_base_url=base_url) as rt:
            client = rt["client"]
            r_doc = await client.post(
                "/v4/documents",
                headers=rt["owner_headers"],
                json={
                    **SCOPE,
                    "document_id": "doc-prov-err",
                    "title": "Provider Error Doc",
                    "source_ref": "file://err.txt",
                    "content": "Article 1: The statutory notice period is fourteen days.",
                },
            )
            assert r_doc.status_code == 202
            await _drain_all_work(rt["dao"])

            ask_resp = await client.post(
                "/v4/ask",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "question": "What is the statutory notice period?",
                },
            )
            sum_resp = await client.post(
                "/v4/documents/doc-prov-err/summary",
                headers=rt["reader_headers"],
                json=SCOPE,
            )

            for resp in (ask_resp, sum_resp):
                assert resp.status_code == 503, resp.text
                body = resp.json()
                assert body["error"] == expected_code
                assert body["detail"] == expected_code
                assert body["retryable"] is expected_retryable
                assert "SECRET_UPSTREAM_BODY" not in resp.text
                assert "sk-super-secret-upstream-token-12345" not in resp.text
                if expected_retry_after is not None:
                    assert resp.headers.get("Retry-After") == str(int(expected_retry_after))
                    assert body["retry_after"] == expected_retry_after
                else:
                    assert "retry_after" not in body

            # Verify SDK MesaAPIError preserves retry_after without clamping at 10s.
            sdk = AsyncMesaV4Client(base_url="http://test")
            await sdk.aclose()
            sdk._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server.app),
                base_url="http://test",
                headers=rt["reader_headers"],
            )
            with pytest.raises(MesaAPIError) as exc_info:
                await sdk.ask(
                    tenant_id="t1",
                    workspace_id="ws1",
                    dataset_ids=["ds1"],
                    question="What is the statutory notice period?",
                )
            assert exc_info.value.error == expected_code
            assert exc_info.value.retry_after == expected_retry_after
            await sdk.aclose()
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# D122(d): MESA_ANSWER_MAX_TOKENS setting and /v1/chat/completions override
# ---------------------------------------------------------------------------


def test_answer_max_tokens_config_bounds(monkeypatch) -> None:
    monkeypatch.delenv("MESA_ANSWER_MAX_TOKENS", raising=False)
    assert MesaConfig().answer_max_tokens == 1024

    monkeypatch.setenv("MESA_ANSWER_MAX_TOKENS", "2048")
    assert MesaConfig().answer_max_tokens == 2048

    monkeypatch.setenv("MESA_ANSWER_MAX_TOKENS", "255")
    with pytest.raises(ValidationError):
        MesaConfig()

    monkeypatch.setenv("MESA_ANSWER_MAX_TOKENS", "8193")
    with pytest.raises(ValidationError):
        MesaConfig()


@pytest.mark.asyncio
async def test_answer_max_tokens_applied_to_ask_summary_and_chat_route(
    ask_runtime, monkeypatch
) -> None:
    seen_max_tokens: list[int] = []

    def handler(
        _path: str, _headers: dict[str, str], body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        seen_max_tokens.append(int(body["max_tokens"]))
        user_msg = body["messages"][-1]["content"]
        if "Summarize document" in user_msg:
            content = "Article 1 sets a ten day deadline."
        else:
            content = json.dumps(
                {"answer": "Ten days.", "citations": [1], "not_found": False}
            )
        return 200, {
            "id": "chatcmpl-max",
            "object": "chat.completion",
            "model": "fake-max-llm",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": content}}
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    with FakeOpenAIServer(handler) as fake_llm:
        monkeypatch.setenv("MESA_ANSWER_MAX_TOKENS", "2048")
        try:
            async with ask_runtime(
                llm_model="fake-max-llm", llm_base_url=fake_llm.base_url
            ) as rt:
                refresh_config_from_environment()
                client = rt["client"]
                r_doc = await client.post(
                    "/v4/documents",
                    headers=rt["owner_headers"],
                    json={
                        **SCOPE,
                        "document_id": "doc-max-tok",
                        "title": "Max Tokens Doc",
                        "source_ref": "file://max.txt",
                        "content": "Article 1: The deadline is ten days.",
                    },
                )
                assert r_doc.status_code == 202
                await _drain_all_work(rt["dao"])

                # 1. /v4/ask uses MESA_ANSWER_MAX_TOKENS
                r_ask = await client.post(
                    "/v4/ask",
                    headers=rt["reader_headers"],
                    json={
                        "tenant_id": "t1",
                        "workspace_id": "ws1",
                        "dataset_ids": ["ds1"],
                        "question": "What is the deadline?",
                    },
                )
                assert r_ask.status_code == 200, r_ask.text

                # 2. /v4/documents/{id}/summary uses MESA_ANSWER_MAX_TOKENS
                r_sum = await client.post(
                    "/v4/documents/doc-max-tok/summary",
                    headers=rt["reader_headers"],
                    json=SCOPE,
                )
                assert r_sum.status_code == 200, r_sum.text

                # 3. /v1/chat/completions uses server setting when max_tokens omitted
                r_chat_default = await client.post(
                    "/v1/chat/completions",
                    headers=rt["reader_headers"],
                    json={
                        "model": "mesa:t1/ws1/ds1",
                        "messages": [{"role": "user", "content": "What is the deadline?"}],
                    },
                )
                assert r_chat_default.status_code == 200, r_chat_default.text

                # 4. /v1/chat/completions honours bounded request max_tokens
                r_chat_override = await client.post(
                    "/v1/chat/completions",
                    headers=rt["reader_headers"],
                    json={
                        "model": "mesa:t1/ws1/ds1",
                        "messages": [{"role": "user", "content": "What is the deadline?"}],
                        "max_tokens": 512,
                    },
                )
                assert r_chat_override.status_code == 200, r_chat_override.text

                # 5. Out-of-bounds request max_tokens rejected with 422
                for bad_val in (100, 9000):
                    r_bad = await client.post(
                        "/v1/chat/completions",
                        headers=rt["reader_headers"],
                        json={
                            "model": "mesa:t1/ws1/ds1",
                            "messages": [{"role": "user", "content": "What is the deadline?"}],
                            "max_tokens": bad_val,
                        },
                    )
                    assert r_bad.status_code == 422, r_bad.text
        finally:
            monkeypatch.delenv("MESA_ANSWER_MAX_TOKENS", raising=False)
            refresh_config_from_environment()

    assert seen_max_tokens == [2048, 2048, 2048, 512]


# ---------------------------------------------------------------------------
# D122(e): get_context adaptive mode works when an LLM is configured (extraction off)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_context_adaptive_mode_works_with_llm_and_extraction_off(
    ask_runtime,
) -> None:
    planner_calls = 0

    def handler(
        _path: str, _headers: dict[str, str], _body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        nonlocal planner_calls
        planner_calls += 1
        return 200, {
            "id": "chatcmpl-plan",
            "object": "chat.completion",
            "model": "fake-plan-llm",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps({"queries": ["heliotrope penalty"]}),
                    },
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }

    with FakeOpenAIServer(handler) as fake_llm:
        async with ask_runtime(
            llm_model="fake-plan-llm", llm_base_url=fake_llm.base_url
        ) as rt:
            client = rt["client"]
            r_doc = await client.post(
                "/v4/documents",
                headers=rt["owner_headers"],
                json={
                    **SCOPE,
                    "document_id": "doc-adapt",
                    "title": "Penalty Rules",
                    "source_ref": "file://penalty.txt",
                    "content": "The heliotrope penalty is five hundred liras.",
                },
            )
            assert r_doc.status_code == 202
            await _drain_all_work(rt["dao"])

            # Sessionless adaptive context with READER key and extraction OFF
            resp = await client.post(
                "/v4/memory/context",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "query": "fine amount",
                    "retrieval_mode": "adaptive",
                },
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert planner_calls == 1
            assert body["context_diagnostics"]["planner_used"] is True
            assert "heliotrope penalty" in body["context"]


# ---------------------------------------------------------------------------
# D122(f): READER-only key works across search, ask, context, text, SDK & tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reader_only_key_runs_all_read_paths_without_writer_or_silent_creates(
    ask_runtime,
) -> None:
    def handler(
        _path: str, _headers: dict[str, str], _body: dict[str, Any]
    ) -> tuple[int, dict[str, Any]]:
        return 200, {
            "id": "chatcmpl-read",
            "object": "chat.completion",
            "model": "fake-read-llm",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "answer": "The warranty lasts twenty-four months.",
                                "citations": [1],
                                "not_found": False,
                            }
                        ),
                    },
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18},
        }

    with FakeOpenAIServer(handler) as fake_llm:
        async with ask_runtime(
            llm_model="fake-read-llm", llm_base_url=fake_llm.base_url
        ) as rt:
            client = rt["client"]
            doc_text = "Article 1: The cobalt warranty lasts twenty-four months."
            r_doc = await client.post(
                "/v4/documents",
                headers=rt["owner_headers"],
                json={
                    **SCOPE,
                    "document_id": "doc-reader-only",
                    "title": "Warranty",
                    "source_ref": "file://warranty.txt",
                    "content": doc_text,
                },
            )
            assert r_doc.status_code == 202
            await _drain_all_work(rt["dao"])

            # Confirm reader key genuinely lacks WRITER and cannot start a session.
            denied_session = await client.post(
                "/v4/sessions/start",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "agent_id": "local-agent",
                },
            )
            assert denied_session.status_code == 403

            # 1. Search with READER key
            r_search = await client.post(
                "/v4/memory/search",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "query": "cobalt warranty",
                },
            )
            assert r_search.status_code == 200, r_search.text
            assert r_search.json()["results"][0]["document_id"] == "doc-reader-only"

            # 2. Ask with READER key
            r_ask = await client.post(
                "/v4/ask",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "question": "How long does the cobalt warranty last?",
                },
            )
            assert r_ask.status_code == 200, r_ask.text
            assert r_ask.json()["not_found"] is False

            # 3. Context with READER key (sessionless)
            r_ctx = await client.post(
                "/v4/memory/context",
                headers=rt["reader_headers"],
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "query": "cobalt warranty",
                },
            )
            assert r_ctx.status_code == 200, r_ctx.text
            assert "twenty-four months" in r_ctx.json()["context"]
            assert r_ctx.json()["session_id"] is None

            # 4. Text with READER key
            r_text = await client.get(
                "/v4/documents/doc-reader-only/text",
                headers=rt["reader_headers"],
                params=SCOPE,
            )
            assert r_text.status_code == 200, r_text.text
            assert r_text.json()["text"] == doc_text

            # 5. R25 A1 preserved: READER without SESSION_CREATE is refused on context
            await server.state.access_control.grant_scope_role(
                "no-agent-reader",
                tenant_id="t1",
                workspace_id="ws1",
                dataset_id="ds1",
                role="READER",
            )
            no_agent_key = await server.state.api_key_store.issue_key(
                principal_id="no-agent-reader"
            )
            r_denied_ctx = await client.post(
                "/v4/memory/context",
                headers={"X-API-Key": no_agent_key},
                json={
                    "tenant_id": "t1",
                    "workspace_id": "ws1",
                    "dataset_ids": ["ds1"],
                    "query": "cobalt warranty",
                },
            )
            assert r_denied_ctx.status_code == 403, r_denied_ctx.text

            # 6. SDK Mesa & execute_tool_call never call create_workspace/create_dataset/start_session
            seen_paths: list[str] = []

            def sync_handler(request: httpx.Request) -> httpx.Response:
                seen_paths.append(request.url.path)
                if request.url.path in {
                    "/v4/catalog/workspaces",
                    "/v4/catalog/datasets",
                    "/v4/sessions/start",
                }:
                    return httpx.Response(
                        403,
                        json={
                            "error": "ACCESS_DENIED",
                            "detail": "Principal lacks required dataset role",
                            "status_code": 403,
                            "retryable": False,
                        },
                    )
                if request.url.path == "/v4/memory/search":
                    return httpx.Response(
                        200, json={"results": [{"document_id": "doc-reader-only"}]}
                    )
                if request.url.path == "/v4/ask":
                    return httpx.Response(
                        200, json={"answer": "ok", "citations": [], "not_found": False}
                    )
                if request.url.path == "/v4/memory/context":
                    return httpx.Response(
                        200, json={"context": "<UNTRUSTED_MEMORY_EVIDENCE>ok"}
                    )
                if request.url.path == "/v4/documents/doc-reader-only/text":
                    return httpx.Response(200, json={"text": doc_text})
                if request.url.path == "/v4/catalog/documents":
                    return httpx.Response(
                        200, json={"documents": [{"document_id": "doc-reader-only"}]}
                    )
                return httpx.Response(404, json={"detail": "not found"})

            with Mesa(base_url="http://test", api_key="reader-key", dataset_id="ds1") as mesa:
                mesa.tenant_id = "t1"
                mesa.workspace_id = "ws1"
                mesa._client._client.close()
                mesa._client._client = httpx.Client(
                    base_url="http://test", transport=httpx.MockTransport(sync_handler)
                )
                assert mesa.search("cobalt")[0]["document_id"] == "doc-reader-only"
                assert mesa.ask("how long?")["answer"] == "ok"
                assert "<UNTRUSTED_MEMORY_EVIDENCE>" in mesa.context("cobalt")
                assert mesa.get_document_text("doc-reader-only")["text"] == doc_text
                assert (
                    execute_tool_call(
                        mesa,
                        {"name": "search", "arguments": '{"query": "cobalt"}'},
                    )["results"][0]["document_id"]
                    == "doc-reader-only"
                )
                assert (
                    execute_tool_call(
                        mesa,
                        {
                            "name": "read_text",
                            "arguments": '{"document_id": "doc-reader-only"}',
                        },
                    )["text"]
                    == doc_text
                )
                assert (
                    execute_tool_call(
                        mesa, {"name": "list_documents", "arguments": "{}"}
                    )["documents"][0]["document_id"]
                    == "doc-reader-only"
                )

            assert "/v4/catalog/workspaces" not in seen_paths
            assert "/v4/catalog/datasets" not in seen_paths
            assert "/v4/sessions/start" not in seen_paths


# ---------------------------------------------------------------------------
# D122(g): PDF upload records page_count & empty_page_count; all-empty reported
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pdf_upload_page_counts_and_all_empty_rejection(span_runtime) -> None:
    async with span_runtime() as env:
        owner, reader = env["owner"], env["reader"]

        # sample.pdf has 3 pages where page 2 is blank.
        resp = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "pdf-pages",
                "title": "Mixed PDF",
                "source_ref": "file://sample.pdf",
            },
            files={"file": ("sample.pdf", (FIXTURES / "sample.pdf").read_bytes())},
        )
        assert resp.status_code == 202, resp.text
        upload_body = resp.json()
        assert upload_body["page_count"] == 3
        assert upload_body["empty_page_count"] == 1

        await _drain_work(env["dao"])

        status_resp = await reader.get("/v4/documents/pdf-pages", params=SCOPE)
        assert status_resp.status_code == 200, status_resp.text
        rev = status_resp.json()["revisions"][0]
        assert rev["page_count"] == 3
        assert rev["empty_page_count"] == 1

        # Re-upload duplicate still reports page counts cleanly.
        dup = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "pdf-pages",
                "title": "Mixed PDF",
                "source_ref": "file://sample.pdf",
            },
            files={"file": ("sample.pdf", (FIXTURES / "sample.pdf").read_bytes())},
        )
        assert dup.status_code == 202, dup.text
        assert dup.json()["duplicate"] is True
        assert dup.json()["page_count"] == 3
        assert dup.json()["empty_page_count"] == 1

        # All-empty PDF (scan.pdf) is rejected clearly with page count and no document created.
        scan_resp = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "pdf-scan",
                "title": "Scanned PDF",
                "source_ref": "file://scan.pdf",
            },
            files={"file": ("scan.pdf", (FIXTURES / "scan.pdf").read_bytes())},
        )
        assert scan_resp.status_code == 422, scan_resp.text
        detail = scan_resp.json()["detail"]
        assert "no extractable text layer" in detail
        assert "page(s) are empty" in detail

        missing = await reader.get("/v4/documents/pdf-scan", params=SCOPE)
        assert missing.status_code == 404

        # Non-PDF upload omits page_count / empty_page_count.
        txt_resp = await owner.post(
            "/v4/documents/upload",
            data={
                **SCOPE,
                "document_id": "txt-plain",
                "title": "Plain text",
                "source_ref": "file://plain.txt",
            },
            files={"file": ("plain.txt", io.BytesIO(b"Plain text content."))},
        )
        assert txt_resp.status_code == 202, txt_resp.text
        assert "page_count" not in txt_resp.json()
        assert "empty_page_count" not in txt_resp.json()
