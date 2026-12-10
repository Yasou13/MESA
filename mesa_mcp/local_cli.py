"""Local CLI tools for MESA (D27, D30).

Provides the local server, model setup, and document commands.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from mesa_memory.security.api_keys import APIKeyStore
from mesa_memory.security.rbac import AccessControl

from .configuration import (
    MCP_PROFILES,
    MCPProfile,
    local_mesa_home,
    profile_credentials_path,
)


def resolve_local_paths(
    home: Path | None = None,
    storage_root: Path | None = None,
    port: int | None = None,
) -> tuple[Path, Path, int]:
    resolved_home = home or local_mesa_home()
    resolved_storage = (
        storage_root
        or (Path(os.environ["MESA_STORAGE_ROOT"]).expanduser() if "MESA_STORAGE_ROOT" in os.environ else resolved_home / "data")
    )
    resolved_port = port or int(os.environ.get("MESA_PORT", 8000))
    return resolved_home, resolved_storage, resolved_port


async def _ensure_local_catalog_scope(storage_root: Path) -> None:
    """Create the local workspace and `default` dataset if missing (D120 c).

    Runs at every start so stores made by an older `mesa start`, which never
    created them, list `default` too. `ensure_scope` is idempotent.
    """
    from mesa_storage.repositories.catalog import CatalogRepository
    from mesa_storage.schemas import initialize_schema
    from mesa_storage.sqlite_engine import AsyncEngine

    engine = AsyncEngine(str(storage_root / "mesa.db"))
    await engine.initialize()
    try:
        await initialize_schema(engine)
        await CatalogRepository(engine).ensure_scope(
            tenant_id="local",
            workspace_id="default",
            dataset_id="default",
        )
    finally:
        await engine.close()


async def provision_credentials(
    home: Path,
    storage_root: Path,
    port: int = 8000,
) -> dict[str, Any]:
    creds = await _issue_or_reuse_credentials(home, storage_root, port)
    await _ensure_local_catalog_scope(storage_root)
    return creds


async def _issue_or_reuse_credentials(
    home: Path,
    storage_root: Path,
    port: int,
) -> dict[str, Any]:
    creds_path = home / "credentials.json"
    policy_path = storage_root / "rbac_policy.db"

    if creds_path.is_file() and policy_path.is_file():
        try:
            with creds_path.open("r", encoding="utf-8") as f:
                creds = json.load(f)
            api_key = creds.get("api_key")
            if api_key:
                key_store = APIKeyStore(str(policy_path))
                await key_store.initialize()
                verified = await key_store.verify(api_key)
                if verified is not None:
                    base_url = f"http://127.0.0.1:{port}"
                    if (
                        creds.get("base_url") != base_url
                        or creds.get("storage_root") != str(storage_root.resolve())
                    ):
                        # Started on another port: keep the key, point clients here.
                        creds["base_url"] = base_url
                        creds["storage_root"] = str(storage_root.resolve())
                        fd = os.open(creds_path, os.O_WRONLY | os.O_TRUNC, 0o600)
                        with open(fd, "w", encoding="utf-8") as f:
                            json.dump(creds, f, indent=2)
                    print(f"Using existing active credentials from {creds_path}")
                    return creds
        except Exception:
            pass

    home.mkdir(parents=True, exist_ok=True)
    storage_root.mkdir(parents=True, exist_ok=True)

    key_store = APIKeyStore(str(policy_path))
    access = AccessControl(str(policy_path))
    await key_store.initialize()
    await access.initialize()

    credential = await key_store.issue_key(
        principal_id="local-admin",
        principal_type="SERVICE",
    )
    await access.grant_scope_role("local-admin", tenant_id="local", role="OWNER")
    await access.grant_principal_permission(
        "local-admin", "local-agent", "SESSION_CREATE"
    )
    await access.grant_dataset_permission(
        "local-admin", tenant_id="local", dataset_id="default", permission="PURGE"
    )
    await access.grant_dataset_permission(
        "local-admin", tenant_id="local", dataset_id="default", permission="ROLLBACK"
    )

    creds = {
        "base_url": f"http://127.0.0.1:{port}",
        "api_key": credential,
        "tenant_id": "local",
        "workspace_id": "default",
        "dataset_id": "default",
        "agent_id": "local-agent",
        "storage_root": str(storage_root.resolve()),
    }

    # Write credentials.json securely with mode 0600 on POSIX
    fd = os.open(creds_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        json.dump(creds, f, indent=2)
    if sys.platform != "win32":
        os.chmod(creds_path, 0o600)

    print(f"Credentials written to {creds_path}")
    return creds


def start_command(args: argparse.Namespace) -> None:
    home, storage_root, port = resolve_local_paths(
        home=getattr(args, "home", None),
        storage_root=getattr(args, "storage_root", None),
        port=getattr(args, "port", None),
    )

    asyncio.run(provision_credentials(home, storage_root, port))

    os.environ["MESA_RUNTIME_PROFILE"] = "combined"
    os.environ["MESA_STORAGE_ROOT"] = str(storage_root)
    if not any(
        var in os.environ
        for var in ("MESA_MODEL_ENABLED", "MESA_LLM_MODEL", "MESA_EMBEDDING_MODEL")
    ):
        os.environ["MESA_MODEL_ENABLED"] = "false"

    env_file = home / ".env"
    if env_file.is_file():
        os.environ["MESA_LOAD_DOTENV"] = "true"
        os.environ["MESA_DOTENV_PATH"] = str(env_file.resolve())

    import uvicorn

    uvicorn.run(
        "mesa_memory.api.server:app", host=getattr(args, "host", "127.0.0.1"),
        port=port, log_level="info",
    )


def add_command(args: argparse.Namespace) -> None:
    if args.file == "-":
        if args.source is None:
            sys.stderr.write("Error: --source is required when reading from stdin\n")
            sys.exit(1)
    else:
        file_path = Path(args.file)
        if not file_path.is_file():
            sys.stderr.write(f"File not found: {args.file}\n")
            sys.exit(1)

    from mesa_client import Mesa

    wait = not getattr(args, "no_wait", False)
    mesa = Mesa()
    try:
        if args.file == "-":
            res = mesa.add(sys.stdin.read(), source=args.source, title=args.title, wait=wait)
        else:
            res = mesa.add_file(file_path, source=args.source, title=args.title, wait=wait)
    finally:
        mesa.close()

    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        doc_id = res.get("document_id")
        chunks = res.get("chunk_count", 0)
        dup = res.get("duplicate", False)
        dup_str = " (duplicate)" if dup else ""
        print(f"Added document {doc_id} with {chunks} chunk(s){dup_str}")
        if wait:
            print("searchable")


def search_command(args: argparse.Namespace) -> None:
    from mesa_client import Mesa

    mesa = Mesa()
    try:
        results = mesa.search(args.query, limit=args.limit)
    finally:
        mesa.close()

    if getattr(args, "json", False):
        print(json.dumps(results, indent=2))
    else:
        if not results:
            print("No matching memories found.")
            return
        for i, item in enumerate(results, start=1):
            # /v4/memory/search returns final_score and evidence_span.
            score = item.get("final_score", item.get("score", 0.0))
            doc_id = item.get("document_id") or item.get("chunk_id") or "unknown"
            content = (item.get("evidence_span") or item.get("content") or "").strip()
            print(f"[{i}] score: {score:.3f} | {doc_id}")
            if content:
                for line in content.splitlines():
                    print(f"    {line}")


def ask_command(args: argparse.Namespace) -> None:
    from mesa_client import Mesa

    mesa = Mesa()
    try:
        resp = mesa.ask(
            args.question,
            document_ids=args.document_id or None,
            valid_at=args.valid_at,
            limit=args.limit,
            expand=args.expand,
            retrieval_mode=args.retrieval_mode,
        )
    finally:
        mesa.close()

    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return

    if resp.get("not_found"):
        reason = resp.get("not_found_reason")
        suffix = f" ({reason})" if reason else ""
        print(f"Not found{suffix}.")
        return

    print(resp.get("answer", ""))
    citations = resp.get("citations") or []
    if citations:
        print("\nCitations:")
        for cit in citations:
            num = cit.get("source_number", "?")
            doc_id = cit.get("document_id") or "unknown"
            rev = cit.get("revision_number")
            rev_str = f" rev {rev}" if rev is not None else ""
            span = cit.get("span")
            span_str = (
                f" span {span['start']}..{span['end']}"
                if isinstance(span, dict) and "start" in span and "end" in span
                else ""
            )
            loc_parts: list[str] = []
            if cit.get("page") is not None:
                loc_parts.append(f"p.{cit['page']}")
            if cit.get("sheet") is not None:
                rows = (
                    f" rows {cit.get('row_start')}..{cit.get('row_end')}"
                    if cit.get("row_start") is not None
                    else ""
                )
                loc_parts.append(f"sheet {cit['sheet']}{rows}")
            loc_str = f" ({', '.join(loc_parts)})" if loc_parts else ""
            print(f"  [{num}] {doc_id}{rev_str}{span_str}{loc_str}")


def summarize_command(args: argparse.Namespace) -> None:
    from mesa_client import Mesa

    mesa = Mesa()
    try:
        resp = mesa.summarize(
            args.document_id,
            revision_id=args.revision_id,
        )
    finally:
        mesa.close()

    if getattr(args, "json", False):
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return

    print(resp.get("summary", ""))
    doc_id = resp.get("document_id", args.document_id)
    rev_num = resp.get("revision_number")
    parts = resp.get("parts", 1)
    rev_str = f" rev {rev_num}" if rev_num is not None else ""
    print(f"\n[{doc_id}{rev_str}, {parts} part(s)]")


def delete_command(args: argparse.Namespace) -> None:
    from mesa_client import Mesa

    doc_arg = getattr(args, "document_id", None)
    source = getattr(args, "source", None)
    if (doc_arg is None and source is None) or (
        doc_arg is not None and source is not None
    ):
        sys.stderr.write("Error: Exactly one of document_id or --source is required\n")
        sys.exit(1)

    mesa = Mesa()
    try:
        res = mesa.delete(document_id=doc_arg, source=source)
    finally:
        mesa.close()

    if getattr(args, "json", False):
        print(json.dumps(res, indent=2))
    else:
        doc_id = res.get("document_id") or doc_arg or source
        print(f"Purged document {doc_id}")


def status_command(args: argparse.Namespace) -> None:
    home, _, _ = resolve_local_paths()
    creds_path = home / "credentials.json"
    if not creds_path.is_file():
        sys.stderr.write(
            f"No credentials found at {creds_path}. Run 'mesa start' first.\n"
        )
        sys.exit(1)

    try:
        with creds_path.open("r", encoding="utf-8") as f:
            creds = json.load(f)
    except Exception as exc:
        sys.stderr.write(f"Failed to read credentials: {exc}\n")
        sys.exit(1)

    base_url = (
        os.environ.get("MESA_BASE_URL")
        or creds.get("base_url")
        or "http://127.0.0.1:8000"
    ).rstrip("/")
    api_key = creds.get("api_key")

    try:
        with httpx.Client(timeout=5.0) as client:
            init_resp = client.get(f"{base_url}/health/init")
            init_data = (
                init_resp.json()
                if init_resp.status_code == 200
                else {"status": "unhealthy", "code": init_resp.status_code}
            )

            headers = {"X-API-Key": api_key} if api_key else {}
            health_resp = client.get(f"{base_url}/health", headers=headers)
            health_data = (
                health_resp.json()
                if health_resp.status_code == 200
                else {"status": "unhealthy", "code": health_resp.status_code}
            )
    except Exception as exc:
        sys.stderr.write(f"Failed to connect to MESA at {base_url}: {exc}\n")
        sys.exit(1)

    if getattr(args, "json", False):
        print(json.dumps({"init": init_data, "health": health_data}, indent=2))
    else:
        init_status = init_data.get("status", "unknown")
        health_status = health_data.get("status", "unknown")
        print(f"MESA Server: {base_url}")
        print(f"Readiness (/health/init): {init_status}")
        print(f"Health (/health): {health_status}")


MCP_CONFIG_CLIENTS = (
    "claude-code",
    "claude-desktop",
    "codex",
    "cursor",
    "gemini",
    "antigravity",
)


async def _provision_mcp_profile(
    home: Path, storage_root: Path, profile: MCPProfile, connection: dict[str, str]
) -> None:
    path = profile_credentials_path(home, profile)
    policy_path = storage_root / "rbac_policy.db"
    if not policy_path.is_file():
        raise FileNotFoundError(f"Local MESA policy database is missing: {policy_path}")
    key_store = APIKeyStore(str(policy_path))
    await key_store.initialize()
    principal_id = f"local-mcp-{profile}"
    api_key = None
    try:
        profile_creds = json.loads(path.read_text(encoding="utf-8"))
        previous_key = profile_creds["api_key"]
        verified = await key_store.verify(previous_key if isinstance(previous_key, str) else None)
        if verified is not None and verified.principal_id == principal_id:
            if all(profile_creds.get(key) == value for key, value in connection.items()):
                return
            api_key = previous_key
    except (OSError, ValueError, TypeError, KeyError):
        pass

    if api_key is None:
        access = AccessControl(str(policy_path))
        await access.initialize()
        role = {
            "lite": "READER",
            "read": "READER",
            "write": "WRITER",
            "admin": "OWNER",
        }[profile]
        await access.grant_scope_role(
            principal_id,
            tenant_id=connection["tenant_id"],
            workspace_id=connection["workspace_id"],
            role=role,
        )
        await access.grant_principal_permission(
            principal_id, connection["agent_id"], "SESSION_CREATE"
        )
        if profile == "admin":
            for permission in ("PURGE", "ROLLBACK"):
                await access.grant_dataset_permission(
                    principal_id,
                    tenant_id=connection["tenant_id"],
                    dataset_id=connection["dataset_id"],
                    permission=permission,
                )
        api_key = await key_store.issue_key(principal_id=principal_id)

    fd, name = tempfile.mkstemp(dir=home)
    temp_path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as temporary:
            json.dump({**connection, "api_key": api_key}, temporary, indent=2)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _resolve_mcp_server_entry(profile: MCPProfile) -> tuple[str, dict[str, str]]:
    home, storage_root, _ = resolve_local_paths()
    home = home.resolve()
    try:
        creds = json.loads((home / "credentials.json").read_text(encoding="utf-8"))
        connection = {
            key: str(creds[key])
            for key in ("base_url", "tenant_id", "workspace_id", "dataset_id", "agent_id")
        }
        if "MESA_STORAGE_ROOT" not in os.environ and creds.get("storage_root"):
            storage_root = Path(creds["storage_root"])
        asyncio.run(_provision_mcp_profile(home, storage_root, profile, connection))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise SystemExit("Could not provision MCP profile. Run 'mesa start' first.") from exc

    cmd = shutil.which("mesa-mcp")
    if not cmd:
        candidates = (
            ("mesa-mcp.exe", "mesa-mcp") if sys.platform == "win32" else ("mesa-mcp",)
        )
        resolved_candidate = next(
            (
                candidate
                for name in candidates
                if (candidate := Path(sys.executable).parent / name).is_file()
            ),
            None,
        )
        if resolved_candidate is not None:
            cmd = str(resolved_candidate.resolve())
        else:
            cmd = "mesa-mcp"
    else:
        cmd = str(Path(cmd).resolve())

    env = {
        "MESA_HOME": str(home),
        "MESA_MCP_PROFILE": profile,
        "MESA_BASE_URL": connection["base_url"],
        "MESA_TENANT_ID": connection["tenant_id"],
        "MESA_WORKSPACE_ID": connection["workspace_id"],
        "MESA_DATASET_ID": connection["dataset_id"],
        "MESA_ACTOR_ID": connection["agent_id"],
    }
    return cmd, env


def render_mcp_config(client: str, cmd: str, env: dict[str, str]) -> str:
    """Render a ready-to-paste MCP client configuration snippet without writing files (D97)."""
    if client == "codex":
        lines = [
            "[mcp_servers.mesa]",
            f"command = {json.dumps(cmd)}",
            "args = []",
            "",
            "[mcp_servers.mesa.env]",
        ]
        for key, value in env.items():
            lines.append(f"{key} = {json.dumps(value)}")
        return "\n".join(lines)

    entry: dict[str, Any] = {
        "command": cmd,
        "args": [],
        "env": env,
    }
    if client == "claude-code":
        entry = {"type": "stdio", **entry}
    return json.dumps({"mcpServers": {"mesa": entry}}, indent=2)


def mcp_config_command(args: argparse.Namespace) -> None:
    cmd, env = _resolve_mcp_server_entry(args.profile)
    client = getattr(args, "client", None)
    if client is not None:
        print(render_mcp_config(client, cmd, env))
        return
    config = {
        "mcpServers": {
            "mesa": {
                "command": cmd,
                "env": env,
            }
        }
    }
    print(json.dumps(config, indent=2))


def register_local_commands(subparsers: argparse._SubParsersAction) -> None:
    from .setup import register_setup_command

    register_setup_command(subparsers)
    start_parser = subparsers.add_parser(
        "start", help="start the local MESA server"
    )
    start_parser.add_argument("--port", type=int, default=None, help="port to bind (default: 8000)")
    start_parser.add_argument("--host", default="127.0.0.1", help="host to bind (default: 127.0.0.1)")
    start_parser.add_argument("--home", type=Path, default=None, help="MESA home directory (default: ~/.mesa)")
    start_parser.add_argument("--storage-root", type=Path, default=None, help="storage root directory")

    add_parser = subparsers.add_parser(
        "add", help="add a document to MESA"
    )
    add_parser.add_argument("file", help="PDF, DOCX, UDF, XLSX, TXT, MD, or '-' for stdin")
    add_parser.add_argument("--source", help="source URI (defaults to the file URI, required with stdin)")
    add_parser.add_argument("--title", default=None, help="document title")
    add_parser.add_argument("--json", action="store_true", help="output JSON")
    add_parser.add_argument(
        "--no-wait",
        action="store_true",
        help="do not wait for the document to become active/searchable",
    )

    search_parser = subparsers.add_parser(
        "search", help="search MESA memory"
    )
    search_parser.add_argument("query", help="search query")
    search_parser.add_argument("--limit", type=int, default=10, help="maximum results (default: 10)")
    search_parser.add_argument("--json", action="store_true", help="output JSON")

    ask_parser = subparsers.add_parser(
        "ask", help="ask a grounded question with citations"
    )
    ask_parser.add_argument("question", help="question to answer from MESA evidence")
    ask_parser.add_argument(
        "--document-id",
        action="append",
        default=None,
        help="restrict search to one or more document IDs (repeatable)",
    )
    ask_parser.add_argument(
        "--valid-at",
        default=None,
        help="ISO-8601 timestamp with timezone offset for point-in-time search",
    )
    ask_parser.add_argument(
        "--limit", type=int, default=8, help="maximum evidence passages (default: 8)"
    )
    ask_parser.add_argument(
        "--expand",
        choices=("none", "neighbors", "article"),
        default="none",
        help="context expansion mode (default: none)",
    )
    ask_parser.add_argument(
        "--retrieval-mode",
        choices=("single", "adaptive"),
        default="single",
        help="retrieval mode (default: single)",
    )
    ask_parser.add_argument("--json", action="store_true", help="output JSON")

    summarize_parser = subparsers.add_parser(
        "summarize", help="summarize a single document revision"
    )
    summarize_parser.add_argument("document_id", help="document ID to summarize")
    summarize_parser.add_argument(
        "--revision-id",
        default=None,
        help="optional revision ID (defaults to ACTIVE revision)",
    )
    summarize_parser.add_argument("--json", action="store_true", help="output JSON")

    delete_parser = subparsers.add_parser(
        "delete", help="purge a document from MESA"
    )
    delete_parser.add_argument(
        "document_id",
        nargs="?",
        default=None,
        help="document ID to purge",
    )
    delete_parser.add_argument(
        "--source",
        default=None,
        help="source reference to purge",
    )
    delete_parser.add_argument("--json", action="store_true", help="output JSON")

    status_parser = subparsers.add_parser(
        "status", help="check server health and readiness"
    )
    status_parser.add_argument("--json", action="store_true", help="output JSON")

    legacy_mcp_cfg = subparsers.add_parser(
        "mcp-config", help="print MCP client configuration JSON"
    )
    legacy_mcp_cfg.add_argument("--profile", choices=MCP_PROFILES, default="read")

    mcp_parser = subparsers.add_parser(
        "mcp", help="MCP client configuration helpers"
    )
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)
    mcp_cfg = mcp_sub.add_parser(
        "config", help="print a ready-to-paste MCP config snippet for a client"
    )
    mcp_cfg.add_argument(
        "client",
        choices=MCP_CONFIG_CLIENTS,
        help="target MCP client",
    )
    mcp_cfg.add_argument(
        "--profile", choices=MCP_PROFILES, default="read", help="MCP tool permissions"
    )


def handle_local_command(args: argparse.Namespace) -> None:
    from .setup import setup_command

    handlers = {
        "setup": setup_command,
        "start": start_command,
        "add": add_command,
        "search": search_command,
        "ask": ask_command,
        "summarize": summarize_command,
        "delete": delete_command,
        "status": status_command,
        "mcp-config": mcp_config_command,
        "mcp": mcp_config_command,
    }
    handler = handlers.get(args.group)
    if handler:
        from mesa_client.client import MesaAPIError, MesaClientError

        try:
            handler(args)
        except MesaAPIError as exc:
            # Show the server's detail as is (e.g. the D33 409), not a traceback.
            sys.stderr.write(f"Error {exc.status_code}: {exc.detail}\n")
            sys.exit(1)
        except MesaClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(1)
    else:
        raise ValueError(f"Unknown local command: {args.group}")
