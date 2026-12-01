"""Request explicit user confirmation for a destructive MCP tool call."""

from __future__ import annotations

import json
from typing import Any

from mcp.server import Server
from mcp.shared.exceptions import McpError
from mcp.types import ElicitRequestedSchema

from .errors import MCPError

_CONFIRM_SCHEMA: ElicitRequestedSchema = {
    "type": "object",
    "properties": {"confirm": {"type": "boolean", "title": "Confirm operation"}},
    "required": ["confirm"],
}


async def confirm_destructive_call(
    server: Server, name: str, arguments: dict[str, Any]
) -> None:
    context = server.request_context
    session = context.session
    client = session.client_params
    elicitation = client.capabilities.elicitation if client else None
    if elicitation is None or (
        elicitation.form is None and elicitation.url is not None
    ):
        raise MCPError(
            "CONFIRMATION_UNAVAILABLE",
            "This operation requires confirmation. Use an MCP client that supports form elicitation.",
        )
    if name == "mesa_forget":
        document = json.dumps(arguments.get("document_id"))
        dataset = arguments.get("dataset_id")
        suffix = f" in dataset {json.dumps(dataset)}" if dataset else ""
        message = (
            f"Permanently purge document {document}{suffix} and all its revisions?"
        )
    else:
        message = f"Roll back mutation {json.dumps(arguments.get('mutation_id'))}?"
    try:
        result = await session.elicit_form(message, _CONFIRM_SCHEMA, context.request_id)
    except McpError as exc:
        raise MCPError(
            "CONFIRMATION_UNAVAILABLE",
            "The MCP client could not complete the confirmation request.",
        ) from exc
    if result.action != "accept" or (result.content or {}).get("confirm") is not True:
        raise MCPError("CONFIRMATION_DECLINED", "The operation was cancelled.")
