"""The MESA stdio MCP server."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any, Awaitable, Callable

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from mesa_client import RECOMMENDED_SYSTEM_PROMPT

from .adapter import (
    MAX_DOCUMENTS_PAGE,
    MAX_PASSAGES,
    MAX_QUERY_LENGTH,
    MAX_RECALL_LIMIT,
    MAX_RECALL_QUERIES,
    MAX_TEXT_CHARS,
    MesaMCPAdapter,
    wrap_evidence_fields,
)
from .configuration import (
    CONFIRM_TOOLS,
    LITE_TOOLS,
    MCPSettings,
    tool_in_profile,
    warn_removed_mcp_env_vars,
)
from .confirmation import confirm_destructive_call
from .contracts import (
    LLM_TOOLS,
    compact_read_result,
    describe_tool,
    tool_content,
    tool_error,
    validate_tool_arguments,
)
from .errors import MCPError
from .http_service import MesaHttpMemoryService
from .service import MemoryServiceProtocol, V4MemoryServiceProtocol
from .v4_service import MesaHttpV4Service

MESA_BASE_URL = (
    "http://localhost:8000"  # Compatibility constant; runtime uses MCPSettings.
)


def create_mcp_server(
    service: MemoryServiceProtocol,
    settings: MCPSettings,
    v4_service: V4MemoryServiceProtocol | None = None,
) -> Server:
    """Create an MCP server with injectable MESA services for testability."""
    app = Server("mesa-memory", instructions=RECOMMENDED_SYSTEM_PROMPT)
    # Kept on the server only for process-lifecycle ownership.  Tool handlers
    # still depend on the injected adapters, which keeps tests isolated.
    app._mesa_service = service  # type: ignore[attr-defined]
    app._mesa_v4_service = v4_service  # type: ignore[attr-defined]
    adapter = MesaMCPAdapter(service, settings, v4_service)

    tools = [
        tool
        for tool in _tools(compact=settings.output_mode == "compact")
        if tool_in_profile(tool.name, settings.profile)
    ]
    available = {tool.name: tool for tool in tools}

    @app.list_tools()  # type: ignore[untyped-decorator]
    async def list_tools() -> list[types.Tool]:
        llm_available = settings.profile != "lite" and await adapter.llm_available()
        listed = []
        for tool in tools:
            if tool.name in LLM_TOOLS and not llm_available:
                continue
            if tool.name == "mesa_get_context" and llm_available:
                tool = tool.model_copy(
                    update={
                        "annotations": tool.annotations.model_copy(
                            update={"openWorldHint": True}
                        )
                    }
                )
            listed.append(tool)
        return listed

    @app.call_tool(validate_input=False)  # type: ignore[untyped-decorator]
    async def call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> types.CallToolResult | tuple[list[types.TextContent], dict[str, Any]]:
        handlers: dict[str, Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = {
            "mesa_get_context": adapter.get_context,
            "mesa_list_datasets": adapter.mesa_list_datasets,
            "mesa_list_documents": adapter.mesa_list_documents,
            "mesa_get_document": adapter.mesa_get_document,
            "mesa_read_text": adapter.mesa_read_text,
            "mesa_read_passages": adapter.mesa_read_passages,
            "mesa_get_mutation_status": adapter.mesa_get_mutation_status,
            "mesa_remember": adapter.mesa_remember,
            "mesa_recall": adapter.mesa_recall,
            "mesa_ask": adapter.mesa_ask,
            "mesa_summarize": adapter.mesa_summarize,
            "mesa_improve": adapter.mesa_improve,
            "mesa_forget": adapter.mesa_forget,
            "mesa_rollback": adapter.mesa_rollback,
            "mesa_replay": adapter.mesa_replay,
            "mesa_create_dataset": adapter.mesa_create_dataset,
        }
        try:
            if name not in available:
                raise MCPError("NOT_FOUND", "Tool is unavailable in this MCP profile.")
            if name in LLM_TOOLS and not await adapter.llm_available():
                raise MCPError(
                    "MODEL_UNAVAILABLE",
                    "The server language model is unavailable for this scope.",
                    details={"next_step": "Use recall and read the cited source text."},
                )
            validate_tool_arguments(available[name], arguments or {})
            if settings.confirm_destructive and name in CONFIRM_TOOLS:
                await confirm_destructive_call(app, name, arguments or {})
            if name == "mesa_health":
                result = await adapter.health()
            elif name in handlers:
                result = await handlers[name](arguments or {})
            else:
                raise MCPError("NOT_FOUND", "unknown MCP tool")
        except MCPError as exc:
            return tool_error(exc)
        except Exception:
            logging.getLogger(__name__).exception(
                "MCP tool failed", extra={"tool": name}
            )
            return tool_error(MCPError("INTERNAL_ERROR", "MESA operation failed."))
        if name in LLM_TOOLS:
            result = wrap_evidence_fields(result)
        compact = settings.output_mode == "compact" and name in LITE_TOOLS
        if compact:
            result = compact_read_result(name, result)
        return tool_content(result, compact=compact), result

    return app


def create_application() -> tuple[Server, MCPSettings]:
    settings = MCPSettings()
    logging.basicConfig(stream=sys.stderr, level=settings.log_level)
    warn_removed_mcp_env_vars()

    v4_svc = MesaHttpV4Service(settings)

    return (
        create_mcp_server(MesaHttpMemoryService(settings), settings, v4_svc),
        settings,
    )


def _tools(*, compact: bool = False) -> list[types.Tool]:
    public_id = {
        "type": "string",
        "minLength": 1,
        "maxLength": 128,
        "pattern": "^[a-zA-Z0-9._-]+$",
    }
    source_id = {"type": "string", "minLength": 1, "maxLength": 256}
    mutation_schema = {
        "type": "object",
        "properties": {"mutation_id": public_id},
        "required": ["mutation_id"],
    }
    document_fields = {"dataset_id": public_id, "document_id": source_id}
    span_schema = {
        "type": "object",
        "properties": {
            **document_fields,
            "revision_id": source_id,
            "start": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
            "end": {"type": "integer", "minimum": 1, "maximum": 2**53 - 1},
            "context_chars": {
                "type": "integer",
                "minimum": 0,
                "maximum": MAX_TEXT_CHARS,
            },
        },
        "required": ["document_id", "revision_id", "start", "end"],
    }
    tools = [
        types.Tool(
            name="mesa_health",
            description="Check server readiness and whether cited-answer and summary tools are available.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="mesa_list_datasets",
            description="List datasets visible in the configured workspace.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="mesa_list_documents",
            description="List documents in a dataset with limit and offset pagination.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": public_id,
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_DOCUMENTS_PAGE,
                    },
                    "offset": {"type": "integer", "minimum": 0, "maximum": 2**53 - 1},
                },
            },
        ),
        types.Tool(
            name="mesa_get_document",
            description="Get a document's status, revisions, validity and file availability.",
            inputSchema={
                "type": "object",
                "properties": document_fields,
                "required": ["document_id"],
            },
        ),
        types.Tool(
            name="mesa_read_text",
            description="Open an exact revision range, with optional surrounding text and file locations.",
            inputSchema=span_schema,
        ),
        types.Tool(
            name="mesa_read_passages",
            description="Open up to ten cited ranges in one call.",
            inputSchema={
                "type": "object",
                "properties": {
                    "passages": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_PASSAGES,
                        "items": span_schema,
                    }
                },
                "required": ["passages"],
            },
        ),
        types.Tool(
            name="mesa_get_mutation_status",
            description="Check whether a memory write committed or failed.",
            inputSchema=mutation_schema,
        ),
        types.Tool(
            name="mesa_get_context",
            description="Assemble evidence and citations within a token budget. Adaptive mode uses the server language model when available.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "dataset_id": public_id,
                    "token_budget": {"type": "integer", "minimum": 1, "maximum": 8000},
                    "jurisdiction": {"type": "string", "maxLength": 256},
                    "valid_at": {"type": "string"},
                    "valid_from": {"type": "string"},
                    "valid_to": {"type": "string"},
                    "retrieval_mode": {
                        "type": "string",
                        "enum": ["single", "adaptive"],
                        "default": "single",
                    },
                    "expand": {
                        "type": "string",
                        "enum": ["none", "neighbors", "article"],
                        "default": "none",
                    },
                },
                "required": ["query"],
            },
        ),
        types.Tool(
            name="mesa_remember",
            description="Store a note as a new document.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "content": {"type": "string", "minLength": 1, "maxLength": 20000},
                    "document_id": source_id,
                    "title": {"type": "string", "minLength": 1, "maxLength": 512},
                    "metadata": {"type": "object"},
                    "source_ref": {"type": "string", "maxLength": 2048},
                    "evidence_span": {"type": "string", "maxLength": 4096},
                    "idempotency_key": {"type": "string", "maxLength": 128},
                },
                "required": ["content"],
            },
        ),
        types.Tool(
            name="mesa_recall",
            description="Search authorized source passages. Use the returned document, revision and span to verify a match.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "dataset_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                            "pattern": "^[a-zA-Z0-9._-]+$",
                        },
                    },
                    "document_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 256,
                        },
                    },
                    "query": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_QUERY_LENGTH,
                    },
                    "queries": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_RECALL_QUERIES,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_QUERY_LENGTH,
                        },
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": MAX_RECALL_LIMIT,
                    },
                    "jurisdiction": {"type": "string", "maxLength": 256},
                    "valid_at": {"type": "string"},
                    "valid_from": {"type": "string"},
                    "valid_to": {"type": "string"},
                },
                "oneOf": [{"required": ["query"]}, {"required": ["queries"]}],
            },
        ),
        types.Tool(
            name="mesa_ask",
            description="Use the server language model to answer a question from retrieved sources and cite the supporting passages.",
            inputSchema={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "dataset_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 128,
                            "pattern": "^[a-zA-Z0-9._-]+$",
                        },
                    },
                    "document_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 64,
                        "items": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 256,
                        },
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "jurisdiction": {"type": "string", "maxLength": 256},
                    "valid_at": {"type": "string"},
                    "valid_from": {"type": "string"},
                    "valid_to": {"type": "string"},
                    "expand": {
                        "type": "string",
                        "enum": ["none", "neighbors", "article"],
                        "default": "none",
                    },
                    "retrieval_mode": {
                        "type": "string",
                        "enum": ["single", "adaptive"],
                        "default": "single",
                    },
                },
                "required": ["question"],
            },
        ),
        types.Tool(
            name="mesa_summarize",
            description="Use the server language model to summarize the active or specified document revision.",
            inputSchema={
                "type": "object",
                "properties": {
                    "document_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "revision_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                },
                "required": ["document_id"],
            },
        ),
        types.Tool(
            name="mesa_improve",
            description="Correct a single-chunk note by creating a new revision.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "document_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                    "content": {"type": "string", "minLength": 1, "maxLength": 20000},
                    "metadata": {"type": "object"},
                    "revision_id": source_id,
                    "chunk_id": source_id,
                    "revision_number": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2**53 - 1,
                    },
                    "title": {"type": "string", "minLength": 1, "maxLength": 512},
                    "source_ref": {"type": "string", "maxLength": 2048},
                    "evidence_span": {"type": "string", "maxLength": 4096},
                    "supersedes_revision_id": {"type": "string", "maxLength": 256},
                    "idempotency_key": {"type": "string", "maxLength": 128},
                },
                "required": ["document_id", "content"],
            },
        ),
        types.Tool(
            name="mesa_forget",
            description="Permanently purge a document and all its revisions.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "document_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                },
                "required": ["document_id"],
            },
        ),
        types.Tool(
            name="mesa_rollback",
            description="Roll back a committed mutation when it is still the head.",
            inputSchema=mutation_schema,
        ),
        types.Tool(
            name="mesa_replay",
            description="Retry a failed mutation.",
            inputSchema=mutation_schema,
        ),
        types.Tool(
            name="mesa_create_dataset",
            description="Create a dataset in the configured workspace.",
            inputSchema={
                "type": "object",
                "properties": {
                    "dataset_id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 128,
                        "pattern": "^[a-zA-Z0-9._-]+$",
                    },
                    "dataset_name": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 256,
                    },
                },
                "required": ["dataset_id"],
            },
        ),
    ]

    return [describe_tool(tool, compact=compact) for tool in tools]


async def _run() -> None:
    app, _settings = create_application()
    try:
        async with stdio_server() as (read_stream, write_stream):
            await app.run(
                read_stream, write_stream, app.create_initialization_options()
            )
    finally:
        for service in (
            getattr(app, "_mesa_service", None),
            getattr(app, "_mesa_v4_service", None),
        ):
            close = getattr(service, "close", None)
            if close is not None:
                await close()


def main() -> None:
    """Console-script entry point for the stdio server."""
    asyncio.run(_run())


if __name__ == "__main__":
    main()
