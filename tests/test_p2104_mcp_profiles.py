"""MCP profile dispatch, local credentials, and destructive confirmation."""

from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import ElicitResult

from mesa_mcp import cli
from mesa_mcp.configuration import (
    REMOVED_MCP_ENV_VARS,
    MCPSettings,
    profile_credentials_path,
    warn_removed_mcp_env_vars,
)
from mesa_mcp.local_cli import handle_local_command, provision_credentials
from mesa_mcp.server import create_mcp_server
from mesa_memory.config import REMOVED_IGNORED_MESA_ENV_VARS, warn_removed_env_vars
from mesa_memory.security.api_keys import APIKeyStore
from mesa_memory.security.rbac import AccessControl


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("profile", "hidden"),
    [
        (
            "read",
            {
                "mesa_remember",
                "mesa_improve",
                "mesa_forget",
                "mesa_rollback",
                "mesa_replay",
                "mesa_create_dataset",
            },
        ),
        (
            "write",
            {"mesa_forget", "mesa_rollback", "mesa_replay", "mesa_create_dataset"},
        ),
        ("admin", set()),
    ],
)
async def test_profile_lists_and_enforces_the_same_tools(profile, hidden):
    backend = AsyncMock()
    backend.v4_llm_available.return_value = True
    server = create_mcp_server(AsyncMock(), MCPSettings(profile=profile), backend)
    async with create_connected_server_and_client_session(server) as client:
        listed = {tool.name for tool in (await client.list_tools()).tools}
        assert (
            listed
            == {
                "mesa_health",
                "mesa_recall",
                "mesa_list_datasets",
                "mesa_list_documents",
                "mesa_get_document",
                "mesa_read_text",
                "mesa_read_passages",
                "mesa_get_mutation_status",
                "mesa_get_context",
                "mesa_ask",
                "mesa_summarize",
                "mesa_remember",
                "mesa_improve",
                "mesa_forget",
                "mesa_rollback",
                "mesa_replay",
                "mesa_create_dataset",
            }
            - hidden
        )
        for name in hidden:
            result = await client.call_tool(
                name, {"document_id": "doc", "content": "text", "mutation_id": "mut"}
            )
            assert result.isError
            assert json.loads(result.content[0].text)["error"]["code"] == "NOT_FOUND"
    backend.v4_remember.assert_not_awaited()
    backend.v4_forget.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "confirm", "expected_error"),
    [
        ("accept", True, None),
        ("accept", False, "CONFIRMATION_DECLINED"),
        ("decline", None, "CONFIRMATION_DECLINED"),
        ("cancel", None, "CONFIRMATION_DECLINED"),
        (None, None, "CONFIRMATION_UNAVAILABLE"),
    ],
)
@pytest.mark.parametrize(
    ("tool_name", "arguments", "method"),
    [
        ("mesa_forget", {"document_id": "doc"}, "v4_forget"),
        ("mesa_rollback", {"mutation_id": "mut"}, "v4_rollback"),
    ],
)
async def test_destructive_calls_require_confirmation(
    action, confirm, expected_error, tool_name, arguments, method
):
    backend = AsyncMock()
    operation = getattr(backend, method)
    response = (
        {"document_id": "doc", "state": "PURGED"}
        if tool_name == "mesa_forget"
        else {"pipeline_run_id": "pipeline", "state": "ROLLED_BACK"}
    )
    operation.return_value = response
    server = create_mcp_server(AsyncMock(), MCPSettings(profile="admin"), backend)
    prompts = []

    async def elicit(_context, params):
        prompts.append(params.message)
        operation.assert_not_awaited()
        return ElicitResult(
            action=action, content=None if confirm is None else {"confirm": confirm}
        )

    async with create_connected_server_and_client_session(
        server, elicitation_callback=elicit if action is not None else None
    ) as client:
        tools = (await client.list_tools()).tools
        assert next(
            tool for tool in tools if tool.name == tool_name
        ).annotations.destructiveHint
        result = await client.call_tool(tool_name, arguments)
    assert len(prompts) == int(action is not None)
    payload = json.loads(result.content[0].text)
    if expected_error:
        assert result.isError
        assert payload["error"]["code"] == expected_error
        operation.assert_not_awaited()
    else:
        assert not result.isError
        assert payload == response
        operation.assert_awaited_once()


@pytest.mark.asyncio
async def test_local_configs_use_distinct_least_privilege_keys(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "mesa"
    storage = tmp_path / "custom-data"
    monkeypatch.setenv("MESA_HOME", str(home))
    monkeypatch.delenv("MESA_API_KEY", raising=False)
    monkeypatch.delenv("MESA_STORAGE_ROOT", raising=False)
    monkeypatch.delenv("MESA_BASE_URL", raising=False)
    owner = await provision_credentials(home, storage, 8123)
    capsys.readouterr()
    keys = APIKeyStore(str(storage / "rbac_policy.db"))
    rbac = AccessControl(str(storage / "rbac_policy.db"))
    secrets = {owner["api_key"]}

    for profile, highest_role in (("lite", 0), ("read", 0), ("write", 1), ("admin", 2)):
        args = cli._parser().parse_args(
            ["mcp", "config", "claude-code", "--profile", profile]
        )
        await asyncio.to_thread(handle_local_command, args)
        output = capsys.readouterr().out
        assert "MESA_API_KEY" not in json.loads(output)["mcpServers"]["mesa"]["env"]
        path = profile_credentials_path(home, profile)
        if os.name == "posix":
            assert path.stat().st_mode & 0o777 == 0o600
        key = MCPSettings(profile=profile).api_key
        assert key and key not in secrets and key not in output
        secrets.add(key)
        assert (
            MCPSettings(profile=profile, base_url="https://elsewhere.test").api_key
            is None
        )
        principal = await keys.verify(key)
        assert principal is not None
        for level, role in enumerate(("READER", "WRITER", "OWNER")):
            assert await rbac.check_scope_role(
                principal.principal_id,
                tenant_id="local",
                workspace_id="default",
                dataset_id="default",
                required_role=role,
            ) is (level <= highest_role)
        for permission in ("PURGE", "ROLLBACK"):
            assert await rbac.check_dataset_permission(
                principal.principal_id,
                tenant_id="local",
                dataset_id="default",
                permission=permission,
            ) is (profile == "admin")
        assert await rbac.check_principal_permission(
            principal.principal_id, "local-agent", "SESSION_CREATE"
        )
        assert not await rbac.check_scope_role(
            principal.principal_id,
            tenant_id="other",
            workspace_id="default",
            dataset_id="default",
            required_role="READER",
        )
        await asyncio.to_thread(handle_local_command, args)
        assert MCPSettings(profile=profile).api_key == key
        capsys.readouterr()


@pytest.mark.asyncio
async def test_confirm_destructive_env_switch_skips_elicitation_and_keeps_hint(
    monkeypatch,
):
    monkeypatch.setenv("MESA_MCP_PROFILE", "admin")
    monkeypatch.setenv("MESA_MCP_CONFIRM_DESTRUCTIVE", "false")
    settings = MCPSettings()
    assert settings.profile == "admin"
    assert settings.confirm_destructive is False
    backend = AsyncMock()
    backend.v4_forget.return_value = {"document_id": "doc", "state": "PURGED"}
    backend.v4_rollback.return_value = {
        "pipeline_run_id": "pipeline",
        "state": "ROLLED_BACK",
    }
    server = create_mcp_server(AsyncMock(), settings, backend)
    async with create_connected_server_and_client_session(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        for name, args in (
            ("mesa_forget", {"document_id": "doc"}),
            ("mesa_rollback", {"mutation_id": "mut"}),
        ):
            assert tools[name].annotations.destructiveHint is True
            result = await client.call_tool(name, args)
            assert not result.isError
    backend.v4_forget.assert_awaited_once()
    backend.v4_rollback.assert_awaited_once()


def test_removed_mcp_env_vars_warn_and_are_ignored(monkeypatch, caplog):
    assert set(REMOVED_MCP_ENV_VARS) <= set(REMOVED_IGNORED_MESA_ENV_VARS)
    for var in REMOVED_MCP_ENV_VARS:
        monkeypatch.setenv(var, "legacy-value")
    settings = MCPSettings()
    assert settings.profile == "read"
    with caplog.at_level("WARNING"):
        warn_removed_mcp_env_vars()
    for var in REMOVED_MCP_ENV_VARS:
        assert f"'{var}' has been removed and is ignored" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        warn_removed_env_vars()
    for var in REMOVED_MCP_ENV_VARS:
        assert f"'{var}' has been removed and is ignored" in caplog.text
