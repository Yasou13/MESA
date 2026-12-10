from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mesa_mcp import cli
from mesa_mcp.local_cli import (
    add_command,
    delete_command,
    mcp_config_command,
    provision_credentials,
    search_command,
    start_command,
    status_command,
)
from mesa_memory.security.api_keys import APIKeyStore
from mesa_memory.security.rbac import AccessControl


@pytest.mark.asyncio
async def test_provision_credentials_lifecycle(tmp_path, capsys):
    home = tmp_path / "mesa_home"
    storage_root = tmp_path / "storage"
    port = 8899

    # 1. First run provisions new key and grants
    creds = await provision_credentials(home, storage_root, port=port)
    captured = capsys.readouterr()

    creds_path = home / "credentials.json"
    assert creds_path.is_file()

    # Mode must be 0600 on POSIX (Windows NTFS does not use POSIX mode bits)
    if sys.platform != "win32":
        file_mode = stat.S_IMODE(os.stat(creds_path).st_mode)
        assert file_mode == 0o600

    # Key must NOT be printed
    assert creds["api_key"] not in captured.out
    assert creds["api_key"] not in captured.err
    assert "Credentials written to" in captured.out

    # Content check
    assert creds["base_url"] == f"http://127.0.0.1:{port}"
    assert creds["tenant_id"] == "local"
    assert creds["workspace_id"] == "default"
    assert creds["dataset_id"] == "default"
    assert creds["agent_id"] == "local-agent"

    # Verify key is active in APIKeyStore
    policy_path = storage_root / "rbac_policy.db"
    key_store = APIKeyStore(str(policy_path))
    await key_store.initialize()
    verified = await key_store.verify(creds["api_key"])
    assert verified is not None
    assert verified.status == "active"
    assert verified.principal_id == "local-admin"

    # Verify grants in AccessControl
    access = AccessControl(str(policy_path))
    await access.initialize()
    # Check tenant OWNER
    assert await access.check_scope_role(
        "local-admin",
        tenant_id="local",
        workspace_id="default",
        dataset_id="default",
        required_role="OWNER",
    )
    # Check agent SESSION_CREATE
    assert await access.check_principal_permission("local-admin", "local-agent", "SESSION_CREATE")
    # Check dataset PURGE and ROLLBACK
    assert await access.check_dataset_permission("local-admin", tenant_id="local", dataset_id="default", permission="PURGE")
    assert await access.check_dataset_permission("local-admin", tenant_id="local", dataset_id="default", permission="ROLLBACK")

    # 2. Second run reuses the existing active key
    creds2 = await provision_credentials(home, storage_root, port=port)
    captured2 = capsys.readouterr()
    assert creds2["api_key"] == creds["api_key"]
    assert "Using existing active credentials" in captured2.out
    assert creds["api_key"] not in captured2.out

    # 3. A start on another port keeps the key and points clients at the new port
    creds3 = await provision_credentials(home, storage_root, port=8901)
    stored = json.loads(creds_path.read_text())
    assert creds3["api_key"] == stored["api_key"] == creds["api_key"]
    assert creds3["base_url"] == stored["base_url"] == "http://127.0.0.1:8901"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(creds_path).st_mode) == 0o600


def test_start_command_runs_natively_on_windows(tmp_path, monkeypatch):
    import uvicorn  # import on host platform before simulating win32

    monkeypatch.setattr(sys, "platform", "win32")
    home = tmp_path / "home"
    storage = tmp_path / "storage"
    args = cli._parser().parse_args(
        ["start", "--home", str(home), "--storage-root", str(storage), "--port", "8124"]
    )
    with patch.object(uvicorn, "run") as run:
        start_command(args)
    assert run.call_count == 1
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert run.call_args.kwargs["port"] == 8124
    creds = json.loads((home / "credentials.json").read_text(encoding="utf-8"))
    assert creds["base_url"] == "http://127.0.0.1:8124"


def test_resolve_mcp_server_entry_finds_exe_on_windows(tmp_path, monkeypatch):
    from mesa_mcp.local_cli import _resolve_mcp_server_entry

    scripts_dir = tmp_path / "Scripts"
    scripts_dir.mkdir()
    fake_python = scripts_dir / "python.exe"
    fake_python.write_text("", encoding="utf-8")
    fake_mcp = scripts_dir / "mesa-mcp.exe"
    fake_mcp.write_text("", encoding="utf-8")

    home = tmp_path / "home"
    home.mkdir()
    (home / "credentials.json").write_text(json.dumps({
        "base_url": "http://127.0.0.1:8000",
        "tenant_id": "local",
        "workspace_id": "default",
        "dataset_id": "default",
        "agent_id": "local-agent",
    }), encoding="utf-8")
    monkeypatch.setenv("MESA_HOME", str(home))
    monkeypatch.delenv("MESA_STORAGE_ROOT", raising=False)
    monkeypatch.setattr("mesa_mcp.local_cli._provision_mcp_profile", AsyncMock())
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr("shutil.which", lambda _name: None)

    cmd, _env = _resolve_mcp_server_entry("read")
    assert cmd == str(fake_mcp.resolve())


@pytest.mark.parametrize("host", [None, "0.0.0.0", "::1"])
def test_start_host_reaches_uvicorn_but_credentials_stay_loopback(tmp_path, monkeypatch, host):
    home = tmp_path / "home"
    storage = tmp_path / "storage"
    arguments = ["start", "--home", str(home), "--storage-root", str(storage), "--port", "8123"]
    if host is not None:
        arguments += ["--host", host]
    args = cli._parser().parse_args(arguments)
    assert args.host == (host or "127.0.0.1")
    with patch("uvicorn.run") as run:
        start_command(args)
    assert run.call_args.kwargs["host"] == (host or "127.0.0.1")
    assert run.call_args.kwargs["port"] == 8123
    creds = json.loads((home / "credentials.json").read_text())
    assert creds["base_url"] == "http://127.0.0.1:8123"


def test_mcp_config_output(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    creds_path = home / "credentials.json"
    creds_path.write_text(
        json.dumps({
            "base_url": "http://127.0.0.1:8123",
            "api_key": "sec-mcp-key",
            "tenant_id": "test-tenant",
            "workspace_id": "test-ws",
            "dataset_id": "test-ds",
            "agent_id": "test-actor",
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MESA_HOME", str(home))
    monkeypatch.delenv("MESA_STORAGE_ROOT", raising=False)
    provision = AsyncMock()
    monkeypatch.setattr("mesa_mcp.local_cli._provision_mcp_profile", provision)

    mcp_config_command(cli._parser().parse_args(["mcp-config"]))
    captured = capsys.readouterr()

    provision.assert_awaited_once()
    assert provision.await_args.args[2] == "read"
    assert "sec-mcp-key" not in captured.out and "sec-mcp-key" not in captured.err
    config = json.loads(captured.out)
    server_entry = config["mcpServers"]["mesa"]
    assert "command" in server_entry
    env = server_entry["env"]
    assert env["MESA_BASE_URL"] == "http://127.0.0.1:8123"
    assert "MESA_API_KEY" not in env
    assert env["MESA_MCP_PROFILE"] == "read"
    assert env["MESA_HOME"] == str(home)
    assert env["MESA_TENANT_ID"] == "test-tenant"
    assert env["MESA_WORKSPACE_ID"] == "test-ws"
    assert env["MESA_DATASET_ID"] == "test-ds"
    assert env["MESA_ACTOR_ID"] == "test-actor"


def test_status_command(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    creds_path = home / "credentials.json"
    creds_path.write_text(
        json.dumps({"base_url": "http://mock-server", "api_key": "key"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MESA_HOME", str(home))

    mock_client = MagicMock()
    mock_resp_init = MagicMock(status_code=200, json=lambda: {"status": "ready"})
    mock_resp_health = MagicMock(status_code=200, json=lambda: {"status": "healthy"})
    mock_client.get.side_effect = [mock_resp_init, mock_resp_health]

    with patch("httpx.Client") as mock_httpx:
        mock_httpx.return_value.__enter__.return_value = mock_client
        # Human-readable status
        status_command(argparse.Namespace(json=False))
        out, _ = capsys.readouterr()
        assert "MESA Server: http://mock-server" in out
        assert "Readiness (/health/init): ready" in out
        assert "Health (/health): healthy" in out

        # JSON status
        mock_client.get.side_effect = [mock_resp_init, mock_resp_health]
        status_command(argparse.Namespace(json=True))
        out_json, _ = capsys.readouterr()
        parsed = json.loads(out_json)
        assert parsed["init"]["status"] == "ready"
        assert parsed["health"]["status"] == "healthy"


def test_cli_add_search_delete(tmp_path, monkeypatch, capsys):
    # Mock Mesa client
    mock_mesa = MagicMock()
    mock_mesa.add_file.return_value = {
        "document_id": "doc-test-1",
        "revision_id": "rev-1",
        "chunk_count": 3,
        "duplicate": False,
    }
    mock_mesa.search.return_value = [
        {"memory_id": "m1", "score": 0.92, "content": "Evidence sentence."}
    ]
    mock_mesa.delete.return_value = {"status": "purged", "document_id": "doc-test-1"}

    with patch("mesa_client.Mesa", return_value=mock_mesa):
        # 1. add file
        test_file = tmp_path / "kira.txt"
        test_file.write_text("Kira sozlesmesi metni", encoding="utf-8")
        add_command(argparse.Namespace(file=str(test_file), source="file://kira.txt", title="Kira", json=False))
        out, _ = capsys.readouterr()
        assert "Added document doc-test-1 with 3 chunk(s)" in out

        # 2. search
        search_command(argparse.Namespace(query="kira", limit=5, json=False))
        out, _ = capsys.readouterr()
        assert "score: 0.920" in out
        assert "Evidence sentence." in out

        # 3. delete
        delete_command(argparse.Namespace(document_id="doc-test-1", json=False))
        out, _ = capsys.readouterr()
        assert "Purged document doc-test-1" in out


def test_cli_add_waits_by_default_and_prints_searchable(tmp_path, capsys):
    mock_mesa = MagicMock()
    mock_mesa.add_file.return_value = {
        "document_id": "doc-test-1",
        "revision_id": "rev-1",
        "chunk_count": 3,
        "duplicate": False,
    }
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        test_file = tmp_path / "doc.txt"
        test_file.write_text("sample content", encoding="utf-8")
        parser = cli._parser()
        args = parser.parse_args(["add", str(test_file), "--source", "file://doc.txt"])
        add_command(args)
        out, _ = capsys.readouterr()
        mock_mesa.add_file.assert_called_once_with(
            test_file, source="file://doc.txt", title=None, wait=True
        )
        assert "Added document doc-test-1 with 3 chunk(s)" in out
        assert "searchable" in out


def test_cli_add_no_wait_skips_searchable(tmp_path, capsys):
    mock_mesa = MagicMock()
    mock_mesa.add_file.return_value = {
        "document_id": "doc-test-1",
        "revision_id": "rev-1",
        "chunk_count": 3,
        "duplicate": False,
    }
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        test_file = tmp_path / "doc.txt"
        test_file.write_text("sample content", encoding="utf-8")
        parser = cli._parser()
        args = parser.parse_args(["add", str(test_file), "--source", "file://doc.txt", "--no-wait"])
        add_command(args)
        out, _ = capsys.readouterr()
        mock_mesa.add_file.assert_called_once_with(
            test_file, source="file://doc.txt", title=None, wait=False
        )
        assert "Added document doc-test-1 with 3 chunk(s)" in out
        assert "searchable" not in out


def test_cli_parser_routes_to_local_commands():
    parser = cli._parser()
    args_start = parser.parse_args(["start", "--port", "9000"])
    assert args_start.group == "start"
    assert args_start.port == 9000

    args_add = parser.parse_args(["add", "doc.txt", "--source", "file://doc.txt", "--json"])
    assert args_add.group == "add"
    assert args_add.file == "doc.txt"
    assert args_add.source == "file://doc.txt"
    assert args_add.json is True

    args_search = parser.parse_args(["search", "test query", "--limit", "3"])
    assert args_search.group == "search"
    assert args_search.query == "test query"
    assert args_search.limit == 3

    args_delete = parser.parse_args(["delete", "doc-123"])
    assert args_delete.group == "delete"
    assert args_delete.document_id == "doc-123"

    args_delete_source = parser.parse_args(["delete", "--source", "file://doc.txt"])
    assert args_delete_source.group == "delete"
    assert args_delete_source.document_id is None
    assert args_delete_source.source == "file://doc.txt"

    args_status = parser.parse_args(["status", "--json"])
    assert args_status.group == "status"
    assert args_status.json is True

    args_mcp = parser.parse_args(["mcp-config"])
    assert args_mcp.group == "mcp-config"


def test_real_server_answers_health_init(tmp_path, monkeypatch):
    import asyncio
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    from mesa_memory.api import server

    home = tmp_path / "home"
    storage = tmp_path / "storage"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    asyncio.run(provision_credentials(home, storage, port))

    monkeypatch.setenv("MESA_STORAGE_ROOT", str(storage))
    monkeypatch.setenv("MESA_RUNTIME_PROFILE", "combined")
    monkeypatch.setenv("MESA_MODEL_ENABLED", "false")
    monkeypatch.setenv("MESA_LOAD_DOTENV", "false")

    config = uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)

    t = threading.Thread(target=srv.run, daemon=True)
    t.start()

    ready = False
    for _ in range(50):
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/health/init", timeout=1.0)
            if r.status_code == 200 and r.json().get("status") == "ready":
                ready = True
                break
        except Exception:
            time.sleep(0.1)

    try:
        assert ready is True
    finally:
        srv.should_exit = True
        t.join(timeout=3.0)


def test_cli_search_prints_real_search_result_fields(capsys):
    # Shape returned by POST /v4/memory/search: no "score" or "content" keys.
    mock_mesa = MagicMock()
    mock_mesa.search.return_value = [
        {
            "document_id": "doc-kira",
            "source_chunk_id": "rev-1-c00000",
            "final_score": 0.0492,
            "rrf_score": 0.0492,
            "evidence_span": "Kiracı kira bedelini her ayın beşinci gününe kadar öder.",
        }
    ]
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        search_command(argparse.Namespace(query="kira", limit=5, json=False))
    out, _ = capsys.readouterr()
    assert "score: 0.049 | doc-kira" in out
    assert "beşinci gününe kadar öder." in out


def test_cli_add_prints_server_conflict_detail_without_traceback(tmp_path, capsys):
    from mesa_client.client import MesaAPIError
    from mesa_mcp.local_cli import handle_local_command

    detail = (
        "content equals revision 1 (SUPERSEDED); "
        "restoring an earlier revision is not supported in v0.9. "
        "Add it under a new document_id to store it again."
    )
    document = tmp_path / "a.txt"
    document.write_text("A")
    mock_mesa = MagicMock()
    mock_mesa.add_file.side_effect = MesaAPIError(409, "CONFLICT", detail)
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        with pytest.raises(SystemExit) as exit_info:
            handle_local_command(
                argparse.Namespace(
                    group="add", file=str(document), source="file://a.txt",
                    title=None, json=False,
                )
            )
    assert exit_info.value.code == 1
    _, err = capsys.readouterr()
    assert err == f"Error 409: {detail}\n"


def test_cli_add_prints_mutation_failure_without_traceback(tmp_path, capsys):
    from mesa_client.client import MesaClientError
    from mesa_mcp.local_cli import handle_local_command

    msg = "Mutation mut-1 entered terminal state DEAD_LETTER with error class Tier3Unavailable"
    document = tmp_path / "a.txt"
    document.write_text("A")
    mock_mesa = MagicMock()
    mock_mesa.add_file.side_effect = MesaClientError(msg)
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        with pytest.raises(SystemExit) as exit_info:
            handle_local_command(
                argparse.Namespace(
                    group="add",
                    file=str(document),
                    source="file://a.txt",
                    title=None,
                    json=False,
                )
            )
    assert exit_info.value.code == 1
    _, err = capsys.readouterr()
    assert err == f"Error: {msg}\n"


def test_cli_delete_by_source(capsys):
    from mesa_mcp import cli
    from mesa_mcp.local_cli import delete_command

    mock_mesa = MagicMock()
    mock_mesa.delete.return_value = {"status": "purged", "document_id": "doc-derived-123"}
    with patch("mesa_client.Mesa", return_value=mock_mesa):
        parser = cli._parser()
        args = parser.parse_args(["delete", "--source", "file://doc.txt"])
        delete_command(args)
        out, _ = capsys.readouterr()
        mock_mesa.delete.assert_called_once_with(document_id=None, source="file://doc.txt")
        assert "Purged document doc-derived-123" in out


def test_cli_delete_requires_exactly_one_of_id_or_source(capsys):
    from mesa_mcp.local_cli import handle_local_command

    # 1. Neither
    with pytest.raises(SystemExit) as exc_info:
        handle_local_command(
            argparse.Namespace(
                group="delete",
                document_id=None,
                source=None,
                json=False,
            )
        )
    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Exactly one" in err

    # 2. Both
    with pytest.raises(SystemExit) as exc_info:
        handle_local_command(
            argparse.Namespace(
                group="delete",
                document_id="doc-1",
                source="file://doc.txt",
                json=False,
            )
        )
    assert exc_info.value.code == 1
    _, err = capsys.readouterr()
    assert "Exactly one" in err


def test_cli_scoped_reads_download_and_catalog_commands(tmp_path, monkeypatch, capsys):
    import httpx

    home = tmp_path / "mesa"
    home.mkdir()
    (home / "credentials.json").write_text(
        json.dumps(
            {
                "base_url": "http://mesa.test",
                "api_key": "scope-test-key",
                "tenant_id": "tenant",
                "workspace_id": "workspace",
                "dataset_id": "saved",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MESA_HOME", str(home))
    for name in ("MESA_BASE_URL", "MESA_API_KEY", "MESA_DATASET_ID"):
        monkeypatch.delenv(name, raising=False)
    calls = []
    original = b"%PDF-1.7\x00\xff\x80\r\n"
    locations = [{"start": 1, "end": 4, "page": 3}]
    document = {"document_id": "doc#part", "title": "Sözleşme", "status": "ACTIVE"}

    def respond(request):
        assert request.url.host == "mesa.test"
        assert request.headers["X-API-Key"] == "scope-test-key"
        path = request.url.path
        arguments = (
            json.loads(request.content) if request.content else dict(request.url.params)
        )
        calls.append((request.method, path, arguments))
        if path == "/v4/catalog/datasets":
            return httpx.Response(
                200,
                json={
                    "datasets": [
                        {"dataset_id": "selected", "dataset_name": "Contracts"}
                    ]
                },
            )
        if path == "/v4/catalog/documents":
            return httpx.Response(200, json={"documents": [document]})
        if path.endswith("/text"):
            return httpx.Response(200, json={"text": "abc", "locations": locations})
        if path.endswith("/original"):
            return httpx.Response(
                200, content=original, headers={"Content-Type": "application/pdf"}
            )
        if path == "/v4/memory/search":
            return httpx.Response(200, json={"results": []})
        if path == "/v4/ask":
            return httpx.Response(200, json={"answer": "", "not_found": True})
        if path == "/v4/admin/reclaim":
            return httpx.Response(200, json={"wal_checkpoint": {"busy": 1}})
        assert path in {"/v4/documents/doc#part", "/v4/catalog/datasets/selected"}
        return httpx.Response(200, json={"status": "ok"})

    class ScopedHttpClient(httpx.Client):
        def __init__(self, **kwargs):
            super().__init__(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", ScopedHttpClient)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["mesa", *argv])
        cli.main()
        return capsys.readouterr().out

    assert "selected\tContracts" in run("datasets")
    assert json.loads(run("documents", "--json"))["documents"] == [document]
    monkeypatch.setenv("MESA_DATASET_ID", "env-dataset")
    assert "doc#part\tACTIVE\tSözleşme" in run("documents")
    assert "span 1..4, page 3" in run(
        "read", "doc#part", "--dataset", "selected", "--start", "1", "--end", "4"
    )
    assert (
        json.loads(run("read", "doc#part", "--dataset", "selected", "--json"))[
            "locations"
        ]
        == locations
    )
    destination = tmp_path / "original.pdf"
    assert "Saved" in run(
        "original",
        "doc#part",
        "--dataset",
        "selected",
        "--revision-id",
        "r1",
        "-o",
        str(destination),
    )
    assert destination.read_bytes() == original
    day = "2026-01-01T00:00:00Z"
    end = "2026-02-01T00:00:00Z"
    run(
        "search",
        "renewal",
        "--dataset",
        "selected",
        "--document-id",
        "doc#part",
        "--valid-at",
        day,
    )
    run(
        "ask",
        "renewal?",
        "--dataset",
        "selected",
        "--document-id",
        "doc#part",
        "--valid-from",
        day,
        "--valid-to",
        end,
    )
    run("rename-document", "doc#part", "New title", "--dataset", "selected")
    run("rename-dataset", "New name", "--dataset", "selected")
    run("delete-dataset", "--dataset", "selected")
    assert json.loads(run("reclaim"))["wal_checkpoint"]["busy"] == 1

    scope = {"tenant_id": "tenant", "workspace_id": "workspace"}
    assert calls[0] == ("GET", "/v4/catalog/datasets", scope)
    assert calls[1][2] == {**scope, "dataset_id": "saved"}
    assert calls[2][2] == {**scope, "dataset_id": "env-dataset"}
    selected = {**scope, "dataset_id": "selected"}
    assert calls[3] == (
        "GET",
        "/v4/documents/doc#part/text",
        {**selected, "start": "1", "end": "4"},
    )
    assert calls[5] == (
        "GET",
        "/v4/documents/doc#part/original",
        {**selected, "revision_id": "r1"},
    )
    search, ask = (request[2] for request in calls[6:8])
    assert search["valid_at"] == day and search["dataset_ids"] == ["selected"]
    assert ask["valid_from"] == day and ask["valid_to"] == end
    assert ask["dataset_ids"] == ["selected"] and ask["document_ids"] == ["doc#part"]
    assert calls[8:12] == [
        ("PATCH", "/v4/documents/doc#part", {**selected, "title": "New title"}),
        ("PATCH", "/v4/catalog/datasets/selected", {**scope, "name": "New name"}),
        ("DELETE", "/v4/catalog/datasets/selected", scope),
        ("POST", "/v4/admin/reclaim", {"tenant_id": "tenant"}),
    ]
