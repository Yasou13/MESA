"""MCP-facing adapter for the MESA V4 HTTP application service."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from typing import Any

from mesa_client.client import (
    AsyncMesaV4Client,
    MesaAPIError,
    MesaNetworkError,
    MesaValidationError,
)

from .bounded_cache import BoundedAsyncKeyedLocks, BoundedLRUCache
from .configuration import MCPSettings
from .errors import MCPError


class RecallResults(list):
    """List of recall results that retains degraded_sources metadata."""

    def __init__(
        self,
        items: list[dict[str, Any]],
        degraded_sources: list[str] | None = None,
        has_more: bool = False,
    ) -> None:
        super().__init__(items)
        self.degraded_sources = list(degraded_sources or [])
        self.has_more = has_more


class MesaHttpV4Service:
    """Use MESA's V4 public API; this class never imports a storage backend."""

    def __init__(self, settings: MCPSettings):
        self._settings = settings
        self._session_cache: BoundedLRUCache[str, str] = BoundedLRUCache(
            max_size=512,
            default_ttl_seconds=3600.0,
        )
        self._session_locks = BoundedAsyncKeyedLocks[str](max_size=512)
        self._http_client = AsyncMesaV4Client(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=settings.read_timeout_seconds,
            max_retries=0,
        )
        self._llm_client = AsyncMesaV4Client(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=settings.llm_timeout_seconds,
            max_retries=0,
        )
        self._llm_availability: BoundedLRUCache[str, bool] = BoundedLRUCache(
            max_size=1, default_ttl_seconds=15.0
        )
        self._llm_probe_lock = asyncio.Lock()

    async def close(self) -> None:
        try:
            await self._http_client.aclose()
        finally:
            await self._llm_client.aclose()

    async def health(self) -> dict[str, Any]:
        try:
            return await self._http_client._request("GET", "/health")
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_capability(self) -> dict[str, Any]:
        """Return API-authored capability truth without adding MCP controls."""
        try:
            return await self._http_client.capability()
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_llm_available(self) -> bool:
        async with self._llm_probe_lock:
            cached = self._llm_availability.get("chat")
            if cached is not None:
                return cached
            enabled = await self._probe_llm_availability()
            self._llm_availability.put("chat", enabled)
            return enabled

    async def _probe_llm_availability(self) -> bool:
        # Core 0.11 has no chat flag on /v4/capability. Summary validates
        # the adapter before opening the revision. A scoped lookup of
        # fresh, absent IDs reaches 404 without making a provider call.
        try:
            catalog = await self.v4_list_datasets()
            datasets = [item["dataset_id"] for item in catalog["datasets"]]
        except (MCPError, KeyError, TypeError):
            return False
        if not datasets:
            return False
        preferred = self._settings.default_dataset_id
        dataset = preferred if preferred in datasets else datasets[0]
        try:
            async with asyncio.timeout(self._settings.read_timeout_seconds):
                await self._http_client.summarize_document(
                    **self._read_scope(dataset),
                    document_id=f"mesa-mcp-probe-{uuid.uuid4().hex}",
                    revision_id=f"mesa-mcp-probe-{uuid.uuid4().hex}",
                )
        except MesaAPIError as exc:
            return (
                exc.status_code == 404
                and exc.detail == "unknown document external identifier in tenant scope"
            )
        except (MesaNetworkError, MesaValidationError, TimeoutError):
            return False
        return False

    async def _get_session_id(
        self,
        client: AsyncMesaV4Client,
        dataset_id: str,
        *,
        tenant_id: str | None = None,
        workspace_id: str | None = None,
        actor_id: str | None = None,
    ) -> str:
        tenant_id = tenant_id or self._settings.default_tenant_id
        workspace_id = workspace_id or self._settings.default_workspace_id
        actor_id = actor_id or self._settings.actor_id
        cache_key = self._session_cache_key(
            tenant_id, workspace_id, actor_id, dataset_id
        )
        async with self._session_locks.hold(cache_key):
            cached = self._session_cache.get(cache_key)
            if cached is not None:
                return cached
            try:
                try:
                    resp = await client.start_session(
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        dataset_ids=[dataset_id],
                        agent_id=actor_id,
                    )
                except MesaAPIError as exc:
                    if exc.status_code != 400:
                        raise
                    for create in (
                        lambda: client.create_workspace(
                            tenant_id=tenant_id, workspace_id=workspace_id
                        ),
                        lambda: client.create_dataset(
                            tenant_id=tenant_id,
                            workspace_id=workspace_id,
                            dataset_id=dataset_id,
                        ),
                    ):
                        try:
                            await create()
                        except MesaAPIError as create_exc:
                            if create_exc.status_code != 409:
                                raise exc from create_exc
                    resp = await client.start_session(
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        dataset_ids=[dataset_id],
                        agent_id=actor_id,
                    )
                session_id = resp["session_id"]
                self._session_cache.put(cache_key, session_id)
                return session_id
            except Exception as exc:
                raise _map_exception(exc) from exc

    @staticmethod
    def _session_cache_key(
        tenant_id: str, workspace_id: str, actor_id: str, dataset_id: str
    ) -> str:
        return f"{tenant_id}:{workspace_id}:{actor_id}:{dataset_id}"

    def _invalidate_session(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        dataset_id: str,
        session_id: str,
    ) -> None:
        cache_key = self._session_cache_key(
            tenant_id, workspace_id, actor_id, dataset_id
        )
        if self._session_cache.get(cache_key) == session_id:
            self._session_cache.pop(cache_key, None)

    @staticmethod
    def _physical_identity_seed(
        *,
        tenant_id: str,
        workspace_id: str,
        dataset_id: str,
        actor_id: str,
        operation_type: str,
        idempotency_key: str,
    ) -> str:
        scope = "\x1f".join(
            (
                tenant_id,
                workspace_id,
                dataset_id,
                actor_id,
                operation_type,
                idempotency_key,
            )
        )
        return hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]

    @staticmethod
    def _is_inactive_session_conflict(exc: MesaAPIError) -> bool:
        return exc.status_code == 409 and exc.error == "SESSION_INACTIVE"

    async def _verify_existing_document(
        self,
        client: AsyncMesaV4Client,
        *,
        tenant_id: str,
        workspace_id: str,
        dataset_id: str,
        document_id: str,
        title: str,
    ) -> bool:
        response = await client.list_documents(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_id=dataset_id,
        )
        return any(
            isinstance(item, dict)
            and item.get("document_id") == document_id
            and item.get("tenant_id") == tenant_id
            and item.get("dataset_id") == dataset_id
            and item.get("title") == title
            for item in response.get("documents", [])
        )

    async def v4_remember(self, **kwargs: Any) -> dict[str, Any]:
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        actor_id = kwargs.get("actor_id") or self._settings.actor_id
        idempotency_key = kwargs.get("idempotency_key")
        if isinstance(idempotency_key, str) and idempotency_key:
            # V4 provenance IDs are global, while an MCP retry must retain the
            # same physical identities.  Derive all three from the durable
            # idempotency key instead of reusing `rev_1` / `chunk_1` across
            # unrelated documents.
            seed = self._physical_identity_seed(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                actor_id=actor_id,
                operation_type="REMEMBER",
                idempotency_key=idempotency_key,
            )
            document_id = kwargs.get("document_id") or f"doc_{seed}"
            revision_id = f"rev_{seed}"
            chunk_id = f"chunk_{seed}"
        else:
            seed = uuid.uuid4().hex
            document_id = kwargs.get("document_id") or f"doc_{seed[:24]}"
            revision_id = f"rev_{seed}"
            chunk_id = f"chunk_{seed}"
        content = kwargs["content"]

        client = self._http_client
        session_id = await self._get_session_id(
            client,
            dataset_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )

        title = kwargs.get("title") or f"Memory {document_id}"
        try:
            await client.create_document(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                document_id=document_id,
                title=title,
            )
        except MesaAPIError as exc:
            if exc.status_code != 409 or not await self._verify_existing_document(
                client,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                document_id=document_id,
                title=title,
            ):
                raise _map_exception(exc) from exc
        insert_arguments = {
            "dataset_id": dataset_id,
            "document_id": document_id,
            "revision_id": revision_id,
            "chunk_id": chunk_id,
            "title": title,
            "source_ref": kwargs.get("source_ref", "mcp_tool"),
            "evidence_span": kwargs.get("evidence_span", ""),
            "content": content,
            "metadata": kwargs.get("metadata", {}),
            "idempotency_key": kwargs.get("idempotency_key"),
        }
        try:
            receipt = await client.insert(session_id=session_id, **insert_arguments)
            receipt["document_id"] = document_id
            return receipt
        except MesaAPIError as exc:
            if not self._is_inactive_session_conflict(exc):
                raise _map_exception(exc) from exc
            self._invalidate_session(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                dataset_id=dataset_id,
                session_id=session_id,
            )
            session_id = await self._get_session_id(
                client,
                dataset_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
            )
            try:
                receipt = await client.insert(session_id=session_id, **insert_arguments)
                receipt["document_id"] = document_id
                return receipt
            except Exception as retry_exc:
                raise _map_exception(retry_exc) from retry_exc
        except Exception as exc:
            raise _map_exception(exc) from exc

    def _read_scope(self, dataset_id: str | None = None) -> dict[str, str]:
        return {
            "tenant_id": self._settings.default_tenant_id,
            "workspace_id": self._settings.default_workspace_id,
            "dataset_id": dataset_id or self._settings.default_dataset_id,
        }

    async def v4_list_datasets(self) -> dict[str, Any]:
        scope = self._read_scope()
        del scope["dataset_id"]
        try:
            return await self._http_client.list_datasets(**scope)
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_list_documents(self, dataset_id: str | None) -> dict[str, Any]:
        try:
            return await self._http_client.list_documents(
                **self._read_scope(dataset_id)
            )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_get_document(
        self, dataset_id: str | None, document_id: str
    ) -> dict[str, Any]:
        try:
            return await self._http_client.get_document(
                **self._read_scope(dataset_id), document_id=document_id
            )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_read_text(
        self,
        dataset_id: str | None,
        document_id: str,
        revision_id: str,
        start: int,
        end: int,
    ) -> dict[str, Any]:
        scope = self._read_scope(dataset_id)
        try:
            result = await self._http_client.get_document_text(
                **scope,
                document_id=document_id,
                revision_id=revision_id,
                start=start,
                end=end,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc
        return {"dataset_id": scope["dataset_id"], **result}

    async def v4_mutation_status(self, mutation_id: str) -> dict[str, Any]:
        """Return the durable V4 mutation state for an admitted write."""
        try:
            return await self._http_client.status(mutation_id)
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_recall(self, **kwargs: Any) -> list[dict[str, Any]]:
        dataset_ids_arg = kwargs.get("dataset_ids")
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        effective_datasets = (
            list(dataset_ids_arg) if dataset_ids_arg is not None else [dataset_id]
        )
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        actor_id = (
            kwargs.get("agent_id") or kwargs.get("actor_id") or self._settings.actor_id
        )
        client = self._http_client
        limit = kwargs.get("limit") or self._settings.search_default_limit
        search_arguments: dict[str, Any] = {
            "query": kwargs["query"],
            "dataset_ids": effective_datasets,
            "limit": limit + 1,
        }
        search_arguments.update(
            {
                key: kwargs[key]
                for key in (
                    "document_ids",
                    "jurisdiction",
                    "valid_at",
                    "valid_from",
                    "valid_to",
                )
                if kwargs.get(key) is not None
            }
        )
        try:
            resp = await client.search(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                agent_id=actor_id,
                **search_arguments,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc
        results = resp.get("results", [])
        hits = [_typed_result(item) for item in results[:limit]]
        if kwargs.get("include_titles", True):
            await self._add_search_titles(
                hits, tenant_id, workspace_id, cache=kwargs.get("title_cache")
            )
        return RecallResults(
            hits,
            degraded_sources=resp.get("degraded_sources", []),
            has_more=len(results) > limit,
        )

    async def _add_search_titles(
        self,
        hits: list[dict[str, Any]],
        tenant_id: str,
        workspace_id: str,
        *,
        cache: dict[tuple[str, str], str | None] | None = None,
    ) -> None:
        by_document: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for hit in hits:
            if (
                not hit.get("title")
                and hit.get("dataset_id")
                and hit.get("document_id")
            ):
                key = (hit["dataset_id"], hit["document_id"])
                if cache is not None and key in cache:
                    hit["title"] = cache[key]
                else:
                    by_document.setdefault(key, []).append(hit)
        if not by_document:
            return

        # Core search includes source IDs. Resolve each missing title once,
        # using the same key, tenant and workspace as the search.
        semaphore = asyncio.Semaphore(6)

        async def update_title(dataset_id: str, document_id: str) -> None:
            key = (dataset_id, document_id)
            async with semaphore:
                try:
                    doc = await self._http_client.get_document(
                        tenant_id=tenant_id,
                        workspace_id=workspace_id,
                        dataset_id=dataset_id,
                        document_id=document_id,
                    )
                except MesaAPIError as exc:
                    if exc.status_code != 404:
                        raise
                    if cache is not None:
                        cache[key] = None
                    return  # A source can be purged after search.
                title = doc.get("title")
                if cache is not None:
                    cache[key] = title
                for hit in by_document[key]:
                    hit["title"] = title

        try:
            await asyncio.gather(*(update_title(*key) for key in by_document))
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_ask(self, **kwargs: Any) -> dict[str, Any]:
        """Answer a question through POST /v4/ask (D103)."""
        dataset_ids_arg = kwargs.get("dataset_ids")
        dataset_id = (
            kwargs.get("dataset_id")
            or (dataset_ids_arg[0] if dataset_ids_arg else None)
            or self._settings.default_dataset_id
        )
        effective_datasets = (
            list(dataset_ids_arg) if dataset_ids_arg is not None else [dataset_id]
        )
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        actor_id = (
            kwargs.get("agent_id") or kwargs.get("actor_id") or self._settings.actor_id
        )
        client = self._llm_client
        ask_arguments: dict[str, Any] = {
            "question": kwargs["question"],
            "dataset_ids": effective_datasets,
            "limit": kwargs.get("limit") or 8,
        }
        ask_arguments.update(
            {
                key: kwargs[key]
                for key in (
                    "document_ids",
                    "jurisdiction",
                    "valid_at",
                    "valid_from",
                    "valid_to",
                    "expand",
                    "retrieval_mode",
                )
                if kwargs.get(key) is not None
            }
        )
        try:
            async with asyncio.timeout(self._settings.llm_timeout_seconds):
                return await client.ask(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    agent_id=actor_id,
                    **ask_arguments,
                )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_summarize(self, **kwargs: Any) -> dict[str, Any]:
        """Summarize one document revision through POST /v4/documents/{id}/summary (D105)."""
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        try:
            async with asyncio.timeout(self._settings.llm_timeout_seconds):
                return await self._llm_client.summarize_document(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    dataset_id=dataset_id,
                    document_id=kwargs["document_id"],
                    revision_id=kwargs.get("revision_id"),
                )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_context(self, **kwargs: Any) -> dict[str, Any]:
        """Build context through the canonical V4 ContextBuilder endpoint."""
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        actor_id = kwargs.get("actor_id") or self._settings.actor_id
        client = (
            self._llm_client
            if kwargs.get("retrieval_mode") == "adaptive"
            else self._http_client
        )
        context_arguments = {
            "query": kwargs.get("query", ""),
            "token_budget": kwargs.get(
                "token_budget", self._settings.context_default_token_budget
            ),
        }
        context_arguments.update(
            {
                key: kwargs[key]
                for key in (
                    "jurisdiction",
                    "valid_at",
                    "valid_from",
                    "valid_to",
                    "retrieval_mode",
                    "expand",
                )
                if kwargs.get(key) is not None
            }
        )
        timeout = (
            self._settings.llm_timeout_seconds
            if client is self._llm_client
            else self._settings.read_timeout_seconds
        )
        try:
            async with asyncio.timeout(timeout):
                return await client.get_context(
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    agent_id=actor_id,
                    dataset_ids=[dataset_id],
                    **context_arguments,
                )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_improve(self, **kwargs: Any) -> dict[str, Any]:
        """Admit a corrected revision through the same canonical write path."""
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        actor_id = kwargs.get("actor_id") or self._settings.actor_id
        document_id = kwargs["document_id"]
        content = kwargs["content"]
        idempotency_key = kwargs.get("idempotency_key")
        identity_seed = (
            self._physical_identity_seed(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                actor_id=actor_id,
                operation_type="IMPROVE",
                idempotency_key=str(idempotency_key),
            )
            if idempotency_key
            else uuid.uuid4().hex
        )
        revision_id = kwargs.get("revision_id") or f"rev_{identity_seed}"
        chunk_id = kwargs.get("chunk_id") or f"chunk_{identity_seed}"

        client = self._http_client
        try:
            document = await client.get_document(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                document_id=document_id,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc

        revisions = {item["revision_id"]: item for item in document["revisions"]}
        existing = revisions.get(revision_id)
        latest = max(
            (item for item in revisions.values() if item["status"] == "ACTIVE"),
            key=lambda item: item["revision_number"],
            default=None,
        )
        supersedes_revision_id = kwargs.get("supersedes_revision_id")
        if existing is not None:
            # Keep the original target and revision number on idempotent retries.
            if supersedes_revision_id and supersedes_revision_id != existing.get(
                "supersedes_revision_id"
            ):
                raise MCPError(
                    "CONFLICT",
                    "The requested revision was created with a different predecessor.",
                )
            supersedes_revision_id = existing.get("supersedes_revision_id")
        elif not supersedes_revision_id and latest is not None:
            supersedes_revision_id = latest["revision_id"]

        target = revisions.get(supersedes_revision_id)
        if target is None or target.get("total_chunks") != 1:
            raise MCPError(
                "UNSAFE_REVISION",
                "Improve requires a single-chunk source revision. Use document ingestion to replace the full document.",
            )
        if existing is None and target["status"] != "ACTIVE":
            raise MCPError(
                "CONFLICT", "The selected revision is no longer the active head."
            )
        revision_number = kwargs.get("revision_number")
        if revision_number is None:
            revision_number = (
                existing["revision_number"]
                if existing is not None
                else max(item["revision_number"] for item in revisions.values()) + 1
            )
        session_id = await self._get_session_id(
            client,
            dataset_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
        )
        try:
            return await client.insert(
                session_id=session_id,
                dataset_id=dataset_id,
                document_id=document_id,
                revision_id=revision_id,
                chunk_id=chunk_id,
                title=kwargs.get("title") or document["title"],
                source_ref=kwargs.get("source_ref", "mcp_correction"),
                content=content,
                evidence_span=kwargs.get("evidence_span", ""),
                revision_number=revision_number,
                metadata=kwargs.get("metadata", {}),
                idempotency_key=idempotency_key,
                supersedes_revision_id=supersedes_revision_id,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_forget(self, **kwargs: Any) -> dict[str, Any]:
        dataset_id = kwargs.get("dataset_id") or self._settings.default_dataset_id
        tenant_id = kwargs.get("tenant_id") or self._settings.default_tenant_id
        workspace_id = kwargs.get("workspace_id") or self._settings.default_workspace_id
        document_id = kwargs["document_id"]

        client = self._http_client
        try:
            return await client.purge_document(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                document_id=document_id,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_rollback(self, mutation_id: str) -> dict[str, Any]:
        try:
            return await self._http_client.rollback(mutation_id)
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_replay(self, mutation_id: str) -> dict[str, Any]:
        try:
            return await self._http_client.replay(mutation_id)
        except Exception as exc:
            raise _map_exception(exc) from exc

    async def v4_create_dataset(
        self, dataset_id: str, dataset_name: str | None
    ) -> dict[str, Any]:
        try:
            return await self._http_client.create_dataset(
                tenant_id=self._settings.default_tenant_id,
                workspace_id=self._settings.default_workspace_id,
                dataset_id=dataset_id,
                dataset_name=dataset_name,
            )
        except Exception as exc:
            raise _map_exception(exc) from exc


def _typed_result(item: dict[str, Any]) -> dict[str, Any]:
    entity = item.get("entity")
    entity = entity if isinstance(entity, dict) else {}
    raw_provenance = item.get("provenance")
    assertions = raw_provenance if isinstance(raw_provenance, list) else []
    evidence_id = item.get("evidence_id") or item.get("assertion_id")
    primary_assertion = next(
        (
            assertion
            for assertion in assertions
            if isinstance(assertion, dict)
            and (not evidence_id or assertion.get("assertion_id") == evidence_id)
        ),
        {},
    )
    metadata = item.get("metadata") or primary_assertion.get("metadata") or {}
    metadata = metadata if isinstance(metadata, dict) else {}
    provenance: dict[str, Any]
    if assertions:
        provenance = {
            "entity_id": entity.get("entity_id"),
            "assertions": assertions,
        }
    elif isinstance(raw_provenance, dict):
        provenance = raw_provenance
    else:
        provenance = {}
    revision_id = item.get("revision_id")
    if revision_id is None:
        revision_id = primary_assertion.get("revision_id")
    revision_number = item.get("revision_number")
    if revision_number is None:
        revision_number = primary_assertion.get("revision_number")
    span = item.get("span")
    if span is None:
        span = primary_assertion.get("span")
    valid_from = item.get("valid_from")
    if valid_from is None:
        valid_from = primary_assertion.get("valid_from")
    valid_to = item.get("valid_to")
    if valid_to is None:
        valid_to = primary_assertion.get("valid_to")
    return {
        "memory_id": item.get("memory_id")
        or evidence_id
        or entity.get("entity_id")
        or item.get("chunk_id"),
        "document_id": item.get("document_id") or primary_assertion.get("document_id"),
        "revision_id": revision_id,
        "chunk_id": item.get("source_chunk_id")
        or item.get("chunk_id")
        or primary_assertion.get("chunk_id"),
        "revision_number": revision_number,
        "span": span,
        **{
            key: item.get(key, primary_assertion.get(key))
            for key in ("page", "sheet", "row_start", "row_end", "dataset_id", "title")
            if item.get(key, primary_assertion.get(key)) is not None
        },
        "valid_from": str(valid_from or ""),
        "valid_to": str(valid_to or ""),
        "content": item.get("chunk_text")
        or primary_assertion.get("chunk_text")
        or item.get("content")
        or primary_assertion.get("content")
        or item.get("evidence_span")
        or primary_assertion.get("evidence_span")
        or item.get("fact_text")
        or primary_assertion.get("fact_text")
        or item.get("literal_value")
        or primary_assertion.get("literal_value")
        or " ".join(
            str(value)
            for value in (
                primary_assertion.get("subject_name") or entity.get("canonical_name"),
                primary_assertion.get("predicate"),
                primary_assertion.get("literal_value")
                or primary_assertion.get("object_name"),
            )
            if value
        ),
        "memory_type": metadata.get("memory_type", "unknown"),
        "status": item.get("status") or entity.get("status", "active"),
        "score": item.get("score")
        or item.get("final_score")
        or item.get("rrf_score", 0.0),
        "provenance": provenance,
        **(
            {"legal_items": item["retrieval_provenance"]["legal_items"]}
            if "legal_items" in (item.get("retrieval_provenance") or {})
            else {}
        ),
    }


_PROVIDER_NEXT_STEPS = {
    "provider_busy": "Wait for the retry interval, then retry or use recall and read the source.",
    "provider_quota": "Ask the server operator to check provider quota. Use recall to continue now.",
    "provider_auth": "Ask the server operator to check provider credentials. Use recall to continue now.",
    "provider_unreachable": "Retry after a delay or use recall while the provider is unavailable.",
}


def _map_exception(exc: Exception) -> MCPError:
    if isinstance(exc, MCPError):
        return exc
    if isinstance(exc, MesaValidationError):
        return MCPError(
            "INVALID_ARGUMENT",
            str(exc),
            details={"next_step": "Correct the tool arguments and retry."},
        )
    if isinstance(exc, (MesaNetworkError, TimeoutError)):
        return MCPError(
            "BACKEND_UNAVAILABLE",
            "MESA did not respond in time or could not be reached.",
            retryable=True,
            details={"next_step": "Check server availability and retry after a delay."},
        )
    if isinstance(exc, MesaAPIError):
        details: dict[str, Any] = {}
        if exc.retry_after is not None:
            details["retry_after"] = exc.retry_after
        provider_code = exc.error if exc.error in _PROVIDER_NEXT_STEPS else exc.detail
        if provider_code in _PROVIDER_NEXT_STEPS:
            details.update(
                detail=provider_code, next_step=_PROVIDER_NEXT_STEPS[provider_code]
            )
            return MCPError(
                provider_code,
                "The configured language model is unavailable.",
                retryable=provider_code in {"provider_busy", "provider_unreachable"},
                details=details,
            )
        if exc.status_code in {400, 422}:
            details.update(
                detail=exc.detail,
                next_step="Correct the field identified by MESA and retry.",
            )
            return MCPError(
                "INVALID_ARGUMENT", "MESA rejected the request.", details=details
            )
        if exc.status_code in {401, 403}:
            details["next_step"] = (
                "Use a credential with access to the requested scope."
            )
            return MCPError(
                "ACCESS_DENIED",
                "MESA denied access to the requested scope.",
                details=details,
            )
        if exc.status_code == 404:
            details["next_step"] = (
                "Check the identifier and dataset against the catalog or search results."
            )
            return MCPError(
                "NOT_FOUND", "The requested item was not found.", details=details
            )
        if exc.status_code == 409:
            details.update(
                detail=exc.detail,
                next_step="Read the current status before trying the operation again.",
            )
            return MCPError(exc.error or "CONFLICT", exc.detail, details=details)
        if exc.status_code in {408, 429, 502, 503, 504}:
            if exc.detail in {
                "queue_over_capacity",
                "queue_unavailable",
                "vector_backend_unavailable",
            }:
                details["detail"] = exc.detail
            details["next_step"] = "Wait for retry_after if provided, then retry."
            return MCPError(
                "BACKEND_UNAVAILABLE",
                "MESA service is temporarily unavailable.",
                retryable=True,
                details=details,
            )
    return MCPError("INTERNAL_ERROR", "MESA operation failed.")
