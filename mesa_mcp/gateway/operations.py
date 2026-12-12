"""Durable operation module behind the Antigravity gateway interface."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from cryptography.fernet import Fernet, InvalidToken

from mesa_memory.security.input_validation import validate_write_payload
from mesa_memory.security.untrusted_memory import render_untrusted_memory
from mesa_storage.sqlite_engine import AsyncEngine

from ..adapter import wrap_evidence_fields
from ..bounded_cache import BoundedLRUCache
from ..errors import MCPError
from ..security import MEMORY_TYPES
from ..v4_service import MesaHttpV4Service
from .auth import GatewayPrincipal
from .middleware import ControlPlaneMiddleware, canonical_payload_hash

_WRITE_TOOLS = frozenset({"mesa_remember", "mesa_improve", "mesa_forget"})
_POLICY_OPERATIONS = {
    "mesa_remember": "WRITE",
    "mesa_improve": "UPDATE",
    "mesa_forget": "DELETE",
}
_ResultT = TypeVar("_ResultT")


class CircuitBreaker:
    """Small async circuit breaker for the gateway-to-MESA seam."""

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 10.0):
        self._failure_threshold = failure_threshold
        self._recovery_seconds = recovery_seconds
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_probe_in_flight = False
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        if self._opened_at is None:
            return "CLOSED"
        if time.monotonic() - self._opened_at >= self._recovery_seconds:
            return "HALF_OPEN"
        return "OPEN"

    async def call(self, operation: Callable[[], Awaitable[_ResultT]]) -> _ResultT:
        probe = False
        async with self._lock:
            st = self.state
            if st == "OPEN":
                raise MCPError(
                    "BACKEND_UNAVAILABLE",
                    "MESA circuit is open",
                    retryable=True,
                )
            if st == "HALF_OPEN":
                if self._half_open_probe_in_flight:
                    raise MCPError(
                        "BACKEND_UNAVAILABLE",
                        "MESA circuit probe is in progress",
                        retryable=True,
                    )
                self._half_open_probe_in_flight = True
                probe = True
        try:
            result = await operation()
        except MCPError as exc:
            async with self._lock:
                if exc.retryable:
                    if probe:
                        self._opened_at = time.monotonic()
                    else:
                        self._failures += 1
                        if self._failures >= self._failure_threshold:
                            self._opened_at = time.monotonic()
                self._half_open_probe_in_flight = False
            raise
        except BaseException:
            if probe:
                async with self._lock:
                    self._half_open_probe_in_flight = False
            raise
        else:
            async with self._lock:
                self._failures = 0
                self._opened_at = None
                self._half_open_probe_in_flight = False
            return result


class GatewayOperationService:
    """Coordinates policy, durable operations and V4 without leaking them to callers."""

    def __init__(
        self,
        *,
        engine: AsyncEngine,
        middleware: ControlPlaneMiddleware,
        v4_service: MesaHttpV4Service,
        encryption_key: str,
    ) -> None:
        self._engine = engine
        self._middleware = middleware
        self._v4 = v4_service
        self._key = encryption_key.encode()
        self._cipher = Fernet(self._key)
        self._write_lock = asyncio.Lock()
        self._breaker = CircuitBreaker()
        self._recall_cache: BoundedLRUCache[str, dict[str, Any]] = BoundedLRUCache(
            max_size=512, default_ttl_seconds=45.0
        )
        self._inflight_recalls: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def handshake(
        self, *, client_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        fingerprint = _required(payload, "workspace_fingerprint")
        binding = await self._middleware.client_repo.get_project_binding(
            client_id, fingerprint
        )
        if binding is None:
            raise MCPError("ACCESS_DENIED", "workspace is not bound for this client")
        connection_id = f"conn_{uuid.uuid4().hex}"
        await self._middleware.conn_repo.register_connection(
            connection_id,
            client_id,
            "HTTP",
            status="READY",
            protocol_version=str(payload.get("mcp_protocol_version", "unknown")),
            client_version=str(payload.get("bridge_version", "unknown")),
            project_id=fingerprint,
        )
        return {
            "connection_id": connection_id,
            "status": "READY",
            "heartbeat_interval_seconds": 20,
            "capabilities": {
                "read": True,
                "write": "require_approval",
                "delete": "require_approval",
                "max_context_tokens": 4000,
            },
        }

    async def handshake_for_principal(
        self, *, principal: GatewayPrincipal, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Bind a bridge connection to the credential's one durable scope."""
        fingerprint = _required(payload, "workspace_fingerprint")
        binding, _client = await self._scope_for_principal(principal)
        if binding["external_project_id"] != fingerprint:
            raise MCPError("ACCESS_DENIED", "workspace is not bound to credential")
        instance_id = _required(payload, "client_instance_id")
        connection_id = f"conn_{uuid.uuid4().hex}"
        await self._middleware.conn_repo.register_connection(
            connection_id,
            principal.client_id,
            "STDIO",
            status="READY",
            protocol_version=str(payload.get("mcp_protocol_version", "unknown")),
            client_version=str(payload.get("bridge_version", "unknown")),
            session_id=instance_id,
            project_id=fingerprint,
        )
        return {
            "connection_id": connection_id,
            "status": "READY",
            "heartbeat_interval_seconds": 20,
            "capabilities": {
                "read": True,
                "write": "require_approval",
                "delete": "require_approval",
                "max_context_tokens": 2500,
            },
        }

    async def health(self) -> dict[str, Any]:
        gateway = "HEALTHY"
        api = "HEALTHY"
        try:
            await self._breaker.call(self._v4.health)
        except MCPError:
            api = "UNAVAILABLE"
        status = "READY" if api == "HEALTHY" else "DEGRADED"
        return {
            "status": status,
            "components": {
                "gateway": gateway,
                "mesa_api": api,
                "circuit_breaker": self._breaker.state,
            },
            "capabilities": {
                "read": api == "HEALTHY",
                "write_queue": True,
                "delete": api == "HEALTHY",
            },
        }

    async def call_tool(
        self,
        *,
        client_id: str,
        connection_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        binding, client = await self._scope(client_id, connection_id)
        if tool_name == "mesa_health":
            return await self.health()
        if tool_name == "mesa_get_operation_status":
            return await self.operation_status(
                client_id, _required(arguments, "operation_id")
            )
        if tool_name == "mesa_recall":
            return await self._recall(binding, client, arguments)
        return await self._submit_operation(
            binding, client, connection_id, tool_name, arguments
        )

    async def _submit_operation(
        self,
        binding: dict[str, Any],
        client: dict[str, Any],
        connection_id: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if tool_name not in _WRITE_TOOLS:
            raise MCPError("NOT_FOUND", "unknown MCP tool")
        _validate_write_arguments(arguments)
        idempotency_key = _required(arguments, "idempotency_key")
        if tool_name == "mesa_forget":
            _required(arguments, "document_id")
        client_id = client["client_id"]
        async with self._write_lock:
            operation = await self._create_operation(
                client_id, binding, connection_id, tool_name, idempotency_key, arguments
            )
            operation_id = operation["operation_id"]
            if operation["status"] != "CREATED":
                return await self.operation_status(client_id, operation_id)
            effect = await self._middleware.policy_engine.evaluate(
                client_id, binding["external_project_id"], _POLICY_OPERATIONS[tool_name]
            )
            if effect == "DENY":
                await self._set_operation(operation_id, "DENIED", error_code="DENIED")
            elif effect == "REQUIRE_APPROVAL":
                approval_id = f"apr_{uuid.uuid4().hex}"
                host = (
                    "Codex"
                    if connection_id.startswith("credential:")
                    else "Antigravity"
                )
                await self._middleware.approval_repo.create_approval_request(
                    approval_id=approval_id,
                    call_id=operation_id,
                    client_id=client_id,
                    operation=_POLICY_OPERATIONS[tool_name],
                    request_summary=f"{tool_name} requested via {host}",
                    payload_hash=operation["payload_hash"],
                    payload_encrypted=operation["payload_encrypted"],
                )
                await self._set_operation(
                    operation_id, "PENDING_APPROVAL", approval_id=approval_id
                )
            else:
                return await self._run_operation(operation, binding, client)
            return await self.operation_status(client_id, operation_id)

    async def process_approved_operations(self) -> int:
        """Claim approved work and recover forgets interrupted by a restart."""
        async with self._write_lock:
            return await self._process_approved_operations()

    async def _process_approved_operations(self) -> int:
        async with self._engine.connection() as db:
            db.row_factory = __import__("aiosqlite").Row
            async with db.execute(
                "SELECT * FROM mcp_operations WHERE status IN ('PENDING_APPROVAL', 'APPROVED') "
                "OR (tool_name = 'mesa_forget' AND status IN ('COMMITTED', 'DISPATCHING') "
                "AND length(payload_encrypted) > 0)"
            ) as cursor:
                operations = [dict(row) for row in await cursor.fetchall()]
        completed = 0
        for operation in operations:
            if operation["status"] in {"COMMITTED", "DISPATCHING"}:
                binding, client = await self._scope_for_operation(operation)
                if operation["status"] == "COMMITTED":
                    payload = self._operation_payload(operation)
                    await self._scrub_purged_operations(
                        binding,
                        _required(payload, "document_id"),
                        operation["operation_id"],
                    )
                else:
                    try:
                        await self._run_operation(operation, binding, client)
                    except MCPError:
                        continue  # Operation remains retryable while Core is unavailable.
                completed += 1
                continue
            approval = await self._middleware.approval_repo.get_approval_request(
                str(operation["approval_id"])
            )
            if approval is None or approval["status"] == "PENDING":
                continue
            if operation["status"] == "PENDING_APPROVAL":
                target = "APPROVED" if approval["status"] == "APPROVED" else "REJECTED"
                transitioned = await self._transition_operation(
                    operation["operation_id"], "PENDING_APPROVAL", target
                )
                if not transitioned:
                    continue
                operation["status"] = target
                if target == "REJECTED":
                    completed += 1
                    continue
            elif approval["status"] != "APPROVED":
                continue
            if approval["payload_hash"] != operation["payload_hash"]:
                if await self._transition_operation(
                    operation["operation_id"],
                    "APPROVED",
                    "DENIED",
                    error_code="APPROVAL_PAYLOAD_MISMATCH",
                ):
                    completed += 1
                continue
            if not await self._transition_operation(
                operation["operation_id"], "APPROVED", "DISPATCHING"
            ):
                continue
            try:
                binding, client = await self._scope_for_operation(operation)
                await self._run_operation(operation, binding, client)
            except MCPError as exc:
                if operation["tool_name"] != "mesa_forget" or not exc.retryable:
                    await self._set_operation(
                        operation["operation_id"],
                        "FAILED",
                        error_code=exc.code,
                        error_message=exc.message,
                    )
            completed += 1
        return completed

    async def operation_status(
        self, client_id: str, operation_id: str
    ) -> dict[str, Any]:
        operation = await self._get_operation(operation_id)
        if operation is None or operation["client_id"] != client_id:
            raise MCPError("NOT_FOUND", "operation was not found")
        operation = await self._refresh_operation_finality(operation)
        return _operation_response(operation)

    async def operation_status_for_principal(
        self, principal: GatewayPrincipal, operation_id: str
    ) -> dict[str, Any]:
        operation = await self._get_operation(operation_id)
        if (
            operation is None
            or operation["client_id"] != principal.client_id
            or operation["binding_id"] != principal.binding_id
        ):
            raise MCPError("NOT_FOUND", "operation was not found")
        operation = await self._refresh_operation_finality(operation)
        return _operation_response(operation)

    async def call_tool_for_principal(
        self, *, principal: GatewayPrincipal, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Dispatch a direct MCP request without trusting caller scope fields."""
        binding, client = await self._scope_for_principal(principal)
        if tool_name == "mesa_health":
            return await self.health()
        if tool_name == "mesa_get_operation_status":
            return await self.operation_status_for_principal(
                principal, _required(arguments, "operation_id")
            )
        if tool_name == "mesa_recall":
            return await self._recall(binding, client, arguments)
        return await self._submit_operation(
            binding,
            client,
            f"credential:{principal.credential_id}",
            tool_name,
            arguments,
        )

    async def _scope(
        self, client_id: str, connection_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        connection = await self._middleware.conn_repo.get_connection(connection_id)
        if (
            connection is None
            or connection["client_id"] != client_id
            or connection["status"] == "REVOKED"
        ):
            raise MCPError("ACCESS_DENIED", "connection is not active")
        binding = await self._middleware.client_repo.get_project_binding(
            client_id, str(connection["project_id"])
        )
        client = await self._middleware.client_repo.get_client(client_id)
        if binding is None or client is None or not client.get("enabled", True):
            raise MCPError("ACCESS_DENIED", "client scope is unavailable")
        return binding, client

    async def _scope_for_principal(
        self, principal: GatewayPrincipal
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        binding = await self._middleware.client_repo.get_project_binding_by_id(
            principal.binding_id
        )
        client = await self._middleware.client_repo.get_client(principal.client_id)
        if (
            binding is None
            or binding["client_id"] != principal.client_id
            or client is None
            or not client.get("enabled", True)
        ):
            raise MCPError("ACCESS_DENIED", "credential scope is unavailable")
        return binding, client

    async def _scope_for_operation(
        self, operation: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self._engine.connection() as db:
            db.row_factory = __import__("aiosqlite").Row
            async with db.execute(
                "SELECT * FROM mcp_project_bindings WHERE binding_id = ? AND enabled = 1",
                (operation["binding_id"],),
            ) as cursor:
                row = await cursor.fetchone()
        client = await self._middleware.client_repo.get_client(operation["client_id"])
        if row is None or client is None or not client.get("enabled", True):
            raise MCPError("ACCESS_DENIED", "operation scope is no longer active")
        return dict(row), client

    async def _recall(
        self, binding: dict[str, Any], client: dict[str, Any], arguments: dict[str, Any]
    ) -> dict[str, Any]:
        query = _required(arguments, "query")
        mode = arguments.get("mode", "search")
        profile = await self._middleware.codex_profile_repo.get(binding["binding_id"])
        default_limit = profile["max_records"] if mode == "context" else 8
        default_budget = profile["max_tokens"] if mode == "context" else 2500
        limit = min(max(int(arguments.get("limit", default_limit)), 1), 8)
        token_budget = min(
            max(int(arguments.get("token_budget", default_budget)), 1), 2500
        )
        include_types = arguments.get("memory_types")
        if include_types is None and mode == "context":
            include_types = profile["memory_types"]
        if include_types is not None and (
            not isinstance(include_types, list)
            or any(not isinstance(item, str) for item in include_types)
        ):
            raise MCPError(
                "INVALID_ARGUMENT", "memory_types must be an array of strings"
            )
        temporal = {
            key: arguments[key] for key in ("valid_at", "valid_from", "valid_to")
            if arguments.get(key) is not None
        }
        policy_version = await self._policy_cache_version()
        key = hashlib.sha256(
            json.dumps(
                [
                    binding["binding_id"],
                    query.strip().casefold(),
                    mode,
                    limit,
                    token_budget,
                    sorted(include_types or []),
                    policy_version,
                    profile["revision"],
                    temporal,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        cached = self._recall_cache.get(key)
        if cached is not None:
            return {**cached, "cache_status": "HIT"}
        inflight = self._inflight_recalls
        task = inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                self._fetch_recall(
                    binding, client, query, limit, mode, token_budget, include_types, temporal
                )
            )
            inflight[key] = task
        try:
            result = await task
        finally:
            if task.done() and inflight.get(key) is task:
                inflight.pop(key, None)
        if inflight is self._inflight_recalls:
            self._recall_cache.put(key, result, ttl_seconds=45.0)
        return {**result, "cache_status": "MISS"}

    @staticmethod
    def _format_gateway_memory(memory: dict[str, Any]) -> dict[str, Any]:
        raw_content = str(memory.get("content") or "")
        wrapped = render_untrusted_memory(
            [("Retrieved Memory", [{"content": raw_content}])]
        )
        formatted: dict[str, Any] = {
            "memory_id": memory.get("memory_id") or memory.get("chunk_id"),
            "document_id": memory.get("document_id"),
            "revision_id": memory.get("revision_id"),
            "chunk_id": memory.get("chunk_id"),
            "revision_number": memory.get("revision_number"),
            "span": memory.get("span"),
            **{
                key: memory[key]
                for key in ("page", "sheet", "row_start", "row_end", "dataset_id", "title", "legal_items")
                if key in memory
            },
            "valid_from": str(memory.get("valid_from") or ""),
            "valid_to": str(memory.get("valid_to") or ""),
            "score": memory.get("score", 0.0),
            "content": wrapped,
        }
        if "provenance" in memory:
            # Assertion rows hold stored text; keep only their IDs (D23).
            formatted["provenance"] = _provenance_ids(memory["provenance"])
        if "memory_type" in memory:
            formatted["memory_type"] = memory["memory_type"]
        return wrap_evidence_fields({key: value for key, value in formatted.items() if key != "content"}) | {"content": wrapped}

    async def _fetch_recall(
        self,
        binding: dict[str, Any],
        client: dict[str, Any],
        query: str,
        limit: int,
        mode: str,
        token_budget: int,
        include_types: list[str] | None,
        temporal: dict[str, Any],
    ) -> dict[str, Any]:
        results = await self._breaker.call(
            lambda: self._v4.v4_recall(
                tenant_id=binding["tenant_id"],
                workspace_id=binding["workspace_id"],
                dataset_id=binding["dataset_id"],
                actor_id=client["principal_id"],
                query=query,
                limit=limit,
                **temporal,
            )
        )
        metadata = {
            "has_more": bool(getattr(results, "has_more", False)),
            "degraded_sources": list(getattr(results, "degraded_sources", [])),
        }
        memories = results if isinstance(results, list) else []
        if include_types is not None:
            memories = [
                memory
                for memory in memories
                if memory.get("memory_type") in include_types
            ]
        if mode != "context":
            wrapped_memories = [self._format_gateway_memory(m) for m in memories]
            return {
                "status": "SUCCESS",
                "memories": wrapped_memories,
                "total": len(wrapped_memories),
                **metadata,
            }
        seen: set[str] = set()
        packed: list[dict[str, Any]] = []
        remaining = token_budget * 4
        for memory in memories:
            content = str(memory.get("content") or "")
            digest = hashlib.sha256(content.encode()).hexdigest()
            if not content or digest in seen or len(content) > remaining:
                continue
            seen.add(digest)
            packed.append(memory)
            remaining -= len(content)
        context_text = render_untrusted_memory([
            ("Retrieved Project Memories", [{"content": memory["content"]} for memory in packed])
        ])
        wrapped_packed = [self._format_gateway_memory(m) for m in packed]
        return {
            "status": "SUCCESS",
            "context_text": context_text,
            "memories": wrapped_packed,
            "estimated_tokens": (token_budget * 4 - remaining + 3) // 4,
            "truncated": len(packed) < len(memories),
            **metadata,
        }

    async def _create_operation(
        self,
        client_id: str,
        binding: dict[str, Any],
        connection_id: str,
        tool_name: str,
        idempotency_key: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = canonical_payload_hash(payload)
        async with self._engine.transaction() as db:
            async with db.execute(
                "SELECT * FROM mcp_operations WHERE client_id = ? AND binding_id = ? "
                "AND tool_name = ? AND idempotency_key = ? AND length(payload_encrypted) = 0",
                (
                    client_id,
                    binding["binding_id"],
                    tool_name,
                    self._erased_key(idempotency_key),
                ),
            ) as cursor:
                erased = await cursor.fetchone()
            if erased is not None:
                return dict(erased)
            await db.execute(
                "INSERT OR IGNORE INTO mcp_operations (operation_id, client_id, binding_id, connection_id, tool_name, idempotency_key, payload_hash, payload_encrypted, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CREATED')",
                (
                    f"op_{uuid.uuid4().hex}",
                    client_id,
                    binding["binding_id"],
                    connection_id,
                    tool_name,
                    idempotency_key,
                    digest,
                    self._cipher.encrypt(canonical.encode()),
                ),
            )
            async with db.execute(
                "SELECT * FROM mcp_operations WHERE client_id = ? AND binding_id = ? AND tool_name = ? AND idempotency_key = ?",
                (client_id, binding["binding_id"], tool_name, idempotency_key),
            ) as cursor:
                row = await cursor.fetchone()
            await db.commit()
        if row is None:
            raise RuntimeError("operation ledger insert did not persist")
        operation = dict(row)
        if operation["payload_hash"] != digest:
            raise MCPError("INVALID_ARGUMENT", "idempotency_key payload mismatch")
        return operation

    def _erased_key(self, key: str) -> str:
        digest = hmac.digest(
            self._key, b"mesa-gateway-erased-key\0" + key.encode(), "sha256"
        )
        return f"erased:{digest.hex()}"

    def _operation_payload(self, operation: dict[str, Any]) -> dict[str, Any]:
        return json.loads(self._cipher.decrypt(operation["payload_encrypted"]))

    async def _scrub_purged_operations(
        self, binding: dict[str, Any], document_id: str, forget_id: str
    ) -> None:
        self._invalidate_recall_cache()
        async with self._engine.transaction() as db:
            async with db.execute(
                """
                SELECT o.*, b.tenant_id, b.workspace_id, b.dataset_id, c.principal_id
                FROM mcp_operations o JOIN mcp_project_bindings b USING (binding_id)
                JOIN mcp_clients c ON c.client_id = o.client_id
                WHERE b.tenant_id = ? AND b.dataset_id = ? AND length(o.payload_encrypted) > 0
                """,
                (binding["tenant_id"], binding["dataset_id"]),
            ) as cursor:
                operations = await cursor.fetchall()
            for row in operations:
                operation = dict(row)
                operation_id = operation["operation_id"]
                if operation_id == forget_id:
                    status = "COMMITTED"
                elif self._targets_document(operation, document_id):
                    status = operation["status"]
                    if status not in {"COMMITTED", "DENIED", "FAILED", "REJECTED"}:
                        status = "REJECTED"
                else:
                    continue
                await db.execute(
                    """
                    UPDATE mcp_operations SET status = ?, idempotency_key = ?, payload_hash = '',
                        payload_encrypted = X'', response_json = NULL, mutation_id = NULL,
                        approval_id = NULL, error_code = NULL, error_message = NULL,
                        updated_at = CURRENT_TIMESTAMP,
                        completed_at = COALESCE(completed_at, CURRENT_TIMESTAMP)
                    WHERE operation_id = ?
                    """,
                    (
                        status,
                        self._erased_key(operation["idempotency_key"]),
                        operation_id,
                    ),
                )
                await db.execute(
                    """
                    UPDATE mcp_approval_requests SET payload_hash = '', payload_encrypted = NULL,
                        decision_reason = NULL,
                        status = CASE WHEN status = 'PENDING' THEN 'REJECTED' ELSE status END
                    WHERE call_id = ?
                    """,
                    (operation_id,),
                )
            await db.commit()
        if hasattr(self._engine, "checkpoint"):
            await self._engine.checkpoint("TRUNCATE")

    def _targets_document(self, operation: dict[str, Any], document_id: str) -> bool:
        if _operation_result_payload(operation).get("document_id") == document_id:
            return True
        if operation["tool_name"] == "mesa_remember":
            # The gateway's remember path generates the ID from the scoped key
            # before Core admits the mutation, including on failed or pending writes.
            seed = MesaHttpV4Service._physical_identity_seed(
                tenant_id=operation["tenant_id"],
                workspace_id=operation["workspace_id"],
                dataset_id=operation["dataset_id"],
                actor_id=operation["principal_id"],
                operation_type="REMEMBER",
                idempotency_key=operation["idempotency_key"],
            )
            return document_id == f"doc_{seed}"
        try:
            payload = self._operation_payload(operation)
        except (InvalidToken, ValueError):
            return False
        target = payload.get("document_id")
        return isinstance(target, str) and target.strip() == document_id

    async def _run_operation(
        self, operation: dict[str, Any], binding: dict[str, Any], client: dict[str, Any]
    ) -> dict[str, Any]:
        payload = self._operation_payload(operation)
        if canonical_payload_hash(payload) != operation["payload_hash"]:
            await self._set_operation(
                operation["operation_id"],
                "DENIED",
                error_code="OPERATION_PAYLOAD_MISMATCH",
            )
            return await self.operation_status(
                str(operation["client_id"]), str(operation["operation_id"])
            )
        scope = {
            "tenant_id": binding["tenant_id"],
            "workspace_id": binding["workspace_id"],
            "dataset_id": binding["dataset_id"],
            "actor_id": client["principal_id"],
            "idempotency_key": operation["idempotency_key"],
        }
        purge = operation["tool_name"] == "mesa_forget"
        if purge:
            # The worker can repeat the idempotent Core call if the gateway
            # exits after Core accepts the purge and before the ledger is scrubbed.
            await self._set_operation(operation["operation_id"], "DISPATCHING")
        try:
            if operation["tool_name"] == "mesa_remember":
                provenance = _remember_provenance(payload)
                response = await self._breaker.call(
                    lambda: self._v4.v4_remember(
                        **scope,
                        content=_required(payload, "content"),
                        title=payload.get("title"),
                        **provenance,
                    )
                )
            elif operation["tool_name"] == "mesa_improve":
                correction = _remember_provenance(payload)
                response = await self._breaker.call(
                    lambda: self._v4.v4_improve(
                        **scope,
                        document_id=_required(payload, "document_id"),
                        content=_required(payload, "content"),
                        supersedes_revision_id=payload.get("supersedes_revision_id"),
                        **correction,
                    )
                )
            else:
                document_id = _required(payload, "document_id")
                await self._breaker.call(
                    lambda: self._v4.v4_forget(**scope, document_id=document_id)
                )
        except MCPError as exc:
            if purge and exc.retryable:
                raise
            await self._set_operation(
                operation["operation_id"],
                "FAILED",
                error_code=exc.code,
                error_message=exc.message,
            )
            raise
        if purge:
            await self._scrub_purged_operations(
                binding, document_id, operation["operation_id"]
            )
            return await self.operation_status(
                operation["client_id"], operation["operation_id"]
            )
        mutation_id = (
            response.get("mutation_id") if isinstance(response, dict) else None
        )
        # V4 returns 202 once the mutation is durably admitted, not when the
        # worker has committed it.  Do not expose that admission as success.
        status = "SUBMITTED" if mutation_id else "COMMITTED"
        await self._set_operation(
            operation["operation_id"],
            status,
            mutation_id=mutation_id,
            response=response,
        )
        self._invalidate_recall_cache()
        return await self.operation_status(
            operation["client_id"], operation["operation_id"]
        )

    async def _refresh_operation_finality(
        self, operation: dict[str, Any]
    ) -> dict[str, Any]:
        """Synchronize non-terminal MCP writes with the V4 mutation ledger.

        This deliberately happens when a caller polls rather than in a
        background task, so a gateway restart cannot lose or invent finality.
        ``ACCEPTED`` is a legacy admission status and is refreshed as well.
        """
        if operation["status"] not in {"SUBMITTED", "PROCESSING", "ACCEPTED"}:
            return operation

        mutation_id = operation.get("mutation_id")
        if not mutation_id:
            # Pre-finality versions used ACCEPTED for synchronous calls too.
            # A remember without a mutation ID cannot be proven committed.
            if operation["tool_name"] == "mesa_remember":
                await self._set_operation(
                    operation["operation_id"],
                    "FAILED",
                    error_code="FINALITY_UNAVAILABLE",
                    error_message="V4 mutation identifier is unavailable",
                )
            else:
                await self._set_operation(operation["operation_id"], "COMMITTED")
            refreshed = await self._get_operation(operation["operation_id"])
            return refreshed or operation

        try:
            mutation = await self._breaker.call(
                lambda: self._v4.v4_mutation_status(str(mutation_id))
            )
        except MCPError as exc:
            # The durable MCP ledger remains authoritative while V4 is
            # temporarily unreachable; callers can retry their status poll.
            if exc.retryable:
                return operation
            await self._set_operation(
                operation["operation_id"],
                "FAILED",
                error_code=exc.code,
                error_message=exc.message,
            )
        else:
            status, error_code, error_message = _mcp_status_from_mutation(mutation)
            response = _operation_result_payload(operation)
            rejection_reason = mutation.get("rejection_reason")
            if isinstance(rejection_reason, str) and rejection_reason:
                response["rejection_reason"] = rejection_reason[:120]
            await self._set_operation(
                operation["operation_id"],
                status,
                response=response,
                error_code=error_code,
                error_message=error_message,
            )
        refreshed = await self._get_operation(operation["operation_id"])
        return refreshed or operation

    async def _set_operation(
        self,
        operation_id: str,
        status: str,
        *,
        approval_id: str | None = None,
        mutation_id: str | None = None,
        response: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        terminal = status in {"COMMITTED", "REJECTED", "DENIED", "FAILED"}
        async with self._engine.transaction() as db:
            await db.execute(
                "UPDATE mcp_operations SET status = ?, approval_id = COALESCE(?, approval_id), mutation_id = COALESCE(?, mutation_id), response_json = COALESCE(?, response_json), error_code = COALESCE(?, error_code), error_message = COALESCE(?, error_message), updated_at = CURRENT_TIMESTAMP, completed_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE operation_id = ? AND length(payload_encrypted) > 0",
                (
                    status,
                    approval_id,
                    mutation_id,
                    json.dumps(response, sort_keys=True) if response else None,
                    error_code,
                    error_message,
                    terminal,
                    operation_id,
                ),
            )
            await db.commit()

    async def _transition_operation(
        self,
        operation_id: str,
        expected_status: str,
        status: str,
        *,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        terminal = status in {"COMMITTED", "REJECTED", "DENIED", "FAILED"}
        async with self._engine.transaction() as db:
            cursor = await db.execute(
                """
                UPDATE mcp_operations
                SET status = ?, error_code = COALESCE(?, error_code),
                    error_message = COALESCE(?, error_message),
                    updated_at = CURRENT_TIMESTAMP,
                    completed_at = CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END
                WHERE operation_id = ? AND status = ?
                """,
                (
                    status,
                    error_code,
                    error_message,
                    terminal,
                    operation_id,
                    expected_status,
                ),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def _get_operation(self, operation_id: str) -> dict[str, Any] | None:
        async with self._engine.connection() as db:
            db.row_factory = __import__("aiosqlite").Row
            async with db.execute(
                "SELECT * FROM mcp_operations WHERE operation_id = ?", (operation_id,)
            ) as cursor:
                row = await cursor.fetchone()
        return dict(row) if row else None

    def _invalidate_recall_cache(self) -> None:
        self._recall_cache.clear()
        self._inflight_recalls = {}

    async def _policy_cache_version(self) -> str:
        """Fold durable policy state into recall cache identity."""
        rules = await self._middleware.policy_repo.list_rules()
        defaults = [
            await self._middleware.settings_repo.get_setting("writes.default_policy"),
            await self._middleware.settings_repo.get_setting("deletes.default_policy"),
        ]
        canonical = json.dumps(
            {"rules": rules, "defaults": defaults},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


def _required(arguments: dict[str, Any], field: str) -> str:
    value = arguments.get(field)
    if not isinstance(value, str) or not value.strip():
        raise MCPError("INVALID_ARGUMENT", f"{field} is required")
    return value.strip()


def _validate_write_arguments(arguments: dict[str, Any]) -> None:
    content = arguments.get("content")
    metadata = arguments.get("metadata", {})
    if content is None:
        return
    if not isinstance(content, str) or not isinstance(metadata, dict):
        raise MCPError("INVALID_ARGUMENT", "content and metadata must be valid")
    try:
        validate_write_payload(content, metadata)
    except ValueError as exc:
        raise MCPError("INVALID_ARGUMENT", str(exc)) from exc


def _provenance_ids(value: Any) -> Any:
    """Keep only identifier fields of recall provenance."""
    if isinstance(value, list):
        return [_provenance_ids(item) for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return {}
    return {
        key: item if key.endswith(("_id", "_ids")) else _provenance_ids(item)
        for key, item in value.items()
        if key.endswith(("_id", "_ids")) or isinstance(item, (dict, list))
    }


def _remember_provenance(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate optional MCP provenance before forwarding it to V4."""
    metadata = payload.get("metadata", {})
    if not isinstance(metadata, dict):
        raise MCPError("INVALID_ARGUMENT", "metadata must be an object")
    normalized_metadata = dict(metadata)
    memory_type = payload.get("memory_type")
    if memory_type is not None:
        if not isinstance(memory_type, str) or memory_type not in MEMORY_TYPES:
            raise MCPError("INVALID_ARGUMENT", "memory_type is not supported")
        normalized_metadata["memory_type"] = memory_type
    importance = payload.get("importance")
    if importance is not None:
        if (
            isinstance(importance, bool)
            or not isinstance(importance, (int, float))
            or not 0 <= importance <= 1
        ):
            raise MCPError("INVALID_ARGUMENT", "importance must be between 0 and 1")
        normalized_metadata["importance"] = float(importance)
    result: dict[str, Any] = {"metadata": normalized_metadata}
    for field, limit in (("source_ref", 2048), ("evidence_span", 4096)):
        value = payload.get(field)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise MCPError("INVALID_ARGUMENT", f"{field} must be a non-empty string")
        result[field] = value.strip()
    return result


def _operation_result_payload(operation: dict[str, Any]) -> dict[str, Any]:
    raw = operation.get("response_json")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _operation_response(operation: dict[str, Any]) -> dict[str, Any]:
    if operation.get("payload_encrypted") == b"":
        return {
            "operation_id": operation["operation_id"],
            "status": operation["status"],
        }
    result = {
        "operation_id": operation["operation_id"],
        "status": operation["status"],
        "mutation_id": operation.get("mutation_id"),
        "approval_id": operation.get("approval_id"),
    }
    if operation.get("response_json"):
        response = json.loads(operation["response_json"])
        result["result"] = response
        if isinstance(response, dict) and isinstance(
            response.get("rejection_reason"), str
        ):
            result["rejection_reason"] = response["rejection_reason"]
    if operation.get("error_code"):
        result["error"] = {
            "code": operation["error_code"],
            "message": operation.get("error_message"),
        }
    if operation["status"] in {
        "PENDING_APPROVAL",
        "APPROVED",
        "DISPATCHING",
        "SUBMITTED",
        "PROCESSING",
    }:
        result["poll_after_ms"] = 2000
    return result


def _mcp_status_from_mutation(
    mutation: dict[str, Any],
) -> tuple[str, str | None, str | None]:
    """Map V4's durable mutation ledger to the public MCP operation state."""
    state = str(mutation.get("state", "")).upper()
    if state == "COMMITTED":
        return "COMMITTED", None, None
    if state == "REJECTED":
        reason = mutation.get("rejection_reason")
        if isinstance(reason, str) and reason:
            return (
                "REJECTED",
                "MUTATION_REJECTED",
                f"V4 rejected the mutation: {reason[:120]}",
            )
        return "REJECTED", "MUTATION_REJECTED", "V4 rejected the mutation"
    if state in {"DEAD_LETTER", "ROLLED_BACK", "BLOCKED", "FAILED"}:
        return "FAILED", "MUTATION_FAILED", f"V4 mutation ended as {state}"
    return "PROCESSING", None, None
