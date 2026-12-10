"""MCP tool metadata and JSON result contracts shared by both transports."""

from __future__ import annotations

import json
from typing import Any

from jsonschema import Draft202012Validator
from mcp import types

from .configuration import ADMIN_TOOLS, WRITE_TOOLS
from .errors import MCPError

LLM_TOOLS = frozenset({"mesa_ask", "mesa_summarize"})
_TITLES = {
    "mesa_health": "Check MESA status",
    "mesa_list_datasets": "List datasets",
    "mesa_list_documents": "List documents",
    "mesa_get_document": "Get document status",
    "mesa_read_text": "Read source text",
    "mesa_read_passages": "Read cited passages",
    "mesa_get_mutation_status": "Get mutation status",
    "mesa_get_operation_status": "Get operation status",
    "mesa_get_context": "Build evidence context",
    "mesa_recall": "Search for evidence",
    "mesa_ask": "Generate a cited answer",
    "mesa_summarize": "Summarize a document",
    "mesa_remember": "Store a note",
    "mesa_improve": "Correct a note",
    "mesa_forget": "Purge a document",
    "mesa_rollback": "Roll back a mutation",
    "mesa_replay": "Replay a mutation",
    "mesa_create_dataset": "Create a dataset",
}
_DATES = {
    "valid_at": "Use source revisions valid at this instant",
    "valid_from": "Start of the requested validity window",
    "valid_to": "End of the requested validity window",
}


def _fields(required: tuple[str, ...], **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


def _array(items: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": items}


_STRING = {"type": "string"}
_NULLABLE_STRING = {"type": ["string", "null"]}
_INT = {"type": "integer", "minimum": 0}
_BOOL = {"type": "boolean"}
_OBJECT = {"type": "object"}
_SPAN = _fields(("start", "end"), start=_INT, end=_INT)
_COORDINATES = {
    "page": {"type": ["integer", "null"], "minimum": 1},
    "sheet": _NULLABLE_STRING,
    "row_start": {"type": ["integer", "null"], "minimum": 1},
    "row_end": {"type": ["integer", "null"], "minimum": 1},
}
_CITATION = _fields(
    (),
    document_id=_NULLABLE_STRING,
    revision_id=_NULLABLE_STRING,
    revision_number={"type": ["integer", "null"]},
    chunk_id=_NULLABLE_STRING,
    span={"anyOf": [_SPAN, {"type": "null"}]},
    valid_from=_STRING,
    valid_to=_STRING,
    **_COORDINATES,
)
_HIT = _fields(
    ("document_id", "content"),
    **_CITATION["properties"],
    dataset_id=_NULLABLE_STRING,
    title=_NULLABLE_STRING,
    content=_STRING,
    score={"type": "number"},
    legal_items=_OBJECT,
)
_DOCUMENT = _fields(
    ("document_id", "title", "status"),
    document_id=_STRING,
    title=_STRING,
    dataset_id=_STRING,
    status=_STRING,
    external_ref=_NULLABLE_STRING,
    has_original=_BOOL,
)
_REVISION = _fields(
    ("revision_id", "revision_number", "status", "stage", "has_original"),
    revision_id=_STRING,
    revision_number=_INT,
    status=_STRING,
    stage=_STRING,
    valid_from=_STRING,
    valid_to=_STRING,
    has_original=_BOOL,
    error={"type": ["object", "null"]},
)
_LOCATION = _fields(("start", "end"), **_SPAN["properties"], **_COORDINATES)
_TEXT = _fields(
    ("dataset_id", "document_id", "revision_id", "start", "end", "text", "locations"),
    dataset_id=_STRING,
    document_id=_STRING,
    revision_id=_STRING,
    revision_number=_INT,
    start=_INT,
    end=_INT,
    total_length=_INT,
    status=_STRING,
    text=_STRING,
    locations=_array(_LOCATION),
)
_USAGE = _fields((), prompt_tokens=_INT, completion_tokens=_INT, total_tokens=_INT)
_MUTATION = _fields(
    ("mutation_id",),
    mutation_id=_STRING,
    document_id=_STRING,
    status=_STRING,
    pipeline_run_id=_STRING,
    duplicate=_BOOL,
)
_PIPELINE = _fields(
    ("pipeline_run_id", "state"),
    pipeline_run_id=_STRING,
    state=_STRING,
    cleanup_count=_INT,
)
_OPERATION = _fields(
    ("operation_id", "status"),
    operation_id=_STRING,
    status=_STRING,
    mutation_id=_NULLABLE_STRING,
    approval_id=_NULLABLE_STRING,
    result=_OBJECT,
    error=_OBJECT,
    poll_after_ms=_INT,
)
_OUTPUTS = {
    "mesa_health": _fields(
        ("status", "server_version", "mesa", "llm_available"),
        status=_STRING,
        server_version=_STRING,
        transport=_STRING,
        mesa=_OBJECT,
        v4_capability=_OBJECT,
        llm_available=_BOOL,
    ),
    "mesa_list_datasets": _fields(
        ("datasets",),
        datasets=_array(
            _fields(
                ("dataset_id", "document_count", "not_ready_count"),
                dataset_id=_STRING,
                name=_NULLABLE_STRING,
                dataset_name=_NULLABLE_STRING,
                document_count=_INT,
                not_ready_count=_INT,
            )
        ),
    ),
    "mesa_list_documents": _fields(
        ("documents", "limit", "offset", "has_more"),
        documents=_array(_DOCUMENT),
        limit=_INT,
        offset=_INT,
        has_more=_BOOL,
    ),
    "mesa_get_document": _fields(
        (*_DOCUMENT["required"], "has_original", "revisions"),
        **(_DOCUMENT["properties"] | {"revisions": _array(_REVISION)}),
    ),
    "mesa_read_text": _TEXT,
    "mesa_read_passages": _fields(("passages",), passages=_array(_TEXT)),
    "mesa_get_mutation_status": _fields(
        ("mutation_id", "state"),
        mutation_id=_STRING,
        state=_STRING,
        failure_class=_NULLABLE_STRING,
        rejection_reason=_NULLABLE_STRING,
        artifacts=_array(_OBJECT),
        projections=_array(_OBJECT),
    ),
    "mesa_get_context": _fields(
        ("context", "canonical_memories", "estimated_token_count"),
        context=_STRING,
        canonical_memories=_array(_CITATION),
        estimated_token_count=_INT,
        context_status=_STRING,
    ),
    "mesa_recall": _fields(
        ("results", "total", "has_more", "degraded_sources"),
        results=_array(_HIT),
        total=_INT,
        has_more=_BOOL,
        degraded_sources=_array(_STRING),
    ),
    "mesa_ask": _fields(
        ("answer", "citations", "not_found"),
        answer=_STRING,
        citations=_array(
            _fields(("source_number",), source_number=_INT, **_CITATION["properties"])
        ),
        citation_issues=_array(
            _fields(
                ("code", "source_number"),
                code=_STRING,
                source_number={"type": ["integer", "null"]},
            )
        ),
        not_found=_BOOL,
        not_found_reason=_NULLABLE_STRING,
        usage=_USAGE,
        model=_STRING,
        latency_ms={"type": "number"},
    ),
    "mesa_summarize": _fields(
        ("document_id", "revision_id", "summary"),
        document_id=_STRING,
        revision_id=_STRING,
        summary=_STRING,
        revision_number=_INT,
        parts=_INT,
        llm_calls=_INT,
        usage=_USAGE,
        model=_STRING,
    ),
    "mesa_remember": _MUTATION,
    "mesa_improve": _MUTATION,
    "mesa_forget": _fields(
        ("document_id", "state"),
        document_id=_STRING,
        state=_STRING,
        pipeline_runs=_array(_PIPELINE),
    ),
    "mesa_rollback": _PIPELINE,
    "mesa_replay": _PIPELINE,
    "mesa_create_dataset": _fields(
        ("tenant_id", "workspace_id", "dataset_id"),
        tenant_id=_STRING,
        workspace_id=_STRING,
        dataset_id=_STRING,
        dataset_name=_NULLABLE_STRING,
    ),
}
_GATEWAY_OUTPUTS = {
    "mesa_health": _fields(
        ("status",), status=_STRING, components=_OBJECT, capabilities=_OBJECT
    ),
    "mesa_recall": _fields(
        ("status", "memories", "has_more", "degraded_sources"),
        status=_STRING,
        memories=_array(_HIT),
        total=_INT,
        has_more=_BOOL,
        degraded_sources=_array(_STRING),
        context_text=_STRING,
        estimated_tokens=_INT,
        truncated=_BOOL,
    ),
    "mesa_remember": _OPERATION,
    "mesa_improve": _OPERATION,
    "mesa_forget": _OPERATION,
    "mesa_get_operation_status": _OPERATION,
}


def describe_tool(
    tool: types.Tool, *, gateway: bool = False, compact: bool = False
) -> types.Tool:
    name = tool.name
    read = name not in WRITE_TOOLS | ADMIN_TOOLS
    annotations = types.ToolAnnotations(
        title=_TITLES[name],
        readOnlyHint=read,
        destructiveHint=name in {"mesa_improve", "mesa_forget", "mesa_rollback"},
        idempotentHint=(gateway and not read)
        or name in {"mesa_forget", "mesa_create_dataset"},
        openWorldHint=name in LLM_TOOLS,
    )
    input_schema = tool.inputSchema
    for field, description in _DATES.items():
        if field in input_schema.get("properties", {}):
            input_schema["properties"][field] = {
                "type": "string",
                "maxLength": 64,
                "description": f"{description}. Use an ISO 8601 timestamp with a timezone.",
                "examples": ["2026-01-01T00:00:00Z"],
            }
    output_schema = (_GATEWAY_OUTPUTS if gateway else _OUTPUTS)[name]
    if compact and name == "mesa_recall":
        output_schema = {
            **output_schema,
            "properties": {
                **output_schema["properties"],
                "results": _array({**_HIT, "required": ["content"]}),
            },
        }
    return tool.model_copy(
        update={
            "title": _TITLES[name],
            "annotations": annotations,
            "outputSchema": output_schema,
        }
    )


def tool_content(
    value: dict[str, Any], *, compact: bool = False
) -> list[types.TextContent]:
    separators = (",", ":") if compact else None
    return [
        types.TextContent(
            type="text",
            text=json.dumps(value, ensure_ascii=False, separators=separators),
        )
    ]


def compact_read_result(name: str, value: dict[str, Any]) -> dict[str, Any]:
    if name == "mesa_recall":
        fields = {"memory_id", "title", "revision_number", "score"}
        value = {
            **value,
            "results": [
                {
                    key: item
                    for key, item in hit.items()
                    if key not in fields and item != ""
                }
                for hit in value["results"]
            ],
        }
    elif name == "mesa_list_documents":
        value = {
            **value,
            "documents": [
                {
                    key: document[key]
                    for key in (
                        "document_id",
                        "dataset_id",
                        "title",
                        "status",
                        "has_original",
                    )
                    if key in document
                }
                for document in value["documents"]
            ],
        }
    elif name == "mesa_read_text":
        value = _compact_text(value)
    elif name == "mesa_read_passages":
        value = {"passages": [_compact_text(passage) for passage in value["passages"]]}
    return _omit_nulls(value)


def _compact_text(passage: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item
        for key, item in passage.items()
        if key not in {"revision_number", "status"}
    }


def _omit_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _omit_nulls(item) for key, item in value.items() if item is not None
        }
    if isinstance(value, list):
        return [_omit_nulls(item) for item in value if item is not None]
    return value


def validate_tool_arguments(tool: types.Tool, arguments: dict[str, Any]) -> None:
    error = next(Draft202012Validator(tool.inputSchema).iter_errors(arguments), None)
    if error is None:
        return
    field = ".".join(str(part) for part in error.absolute_path) or "arguments"
    if error.validator == "required":
        missing = [name for name in error.validator_value if name not in error.instance]
        message = f"Missing required fields in {field}: {', '.join(missing)}."
    else:
        message = (
            f"{field} does not meet the tool schema's {error.validator} constraint."
        )
    raise MCPError(
        "INVALID_ARGUMENT",
        message,
        details={"next_step": "Check the tool's input schema and correct this field."},
    )


def tool_error(error: MCPError) -> types.CallToolResult:
    value = error.as_dict()
    return types.CallToolResult(
        isError=True, content=tool_content(value), structuredContent=value
    )
