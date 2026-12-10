"""Validation, scoping and output shaping between MCP tools and MESA."""

from __future__ import annotations

import re
from itertools import zip_longest
from typing import Any

from mesa_memory.security.input_validation import validate_write_payload
from mesa_memory.security.untrusted_memory import render_untrusted_memory

from . import __version__
from .configuration import MCPSettings
from .errors import MCPError
from .security import MEMORY_TYPES
from .service import MemoryServiceProtocol, V4MemoryServiceProtocol

_MAX_CONTENT_LENGTH = 20_000
MAX_QUERY_LENGTH = 2_000
MAX_RECALL_QUERIES = 4
MAX_RECALL_LIMIT = 49
MAX_DOCUMENTS_PAGE = 100
MAX_TEXT_CHARS = 20_000
MAX_PASSAGES = 10
_PUBLIC_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_EVIDENCE_FIELDS = frozenset(
    {
        "answer",
        "canonical_name",
        "chunk_text",
        "content",
        "dataset_name",
        "evidence_span",
        "external_ref",
        "fact_text",
        "literal_value",
        "message",
        "object_name",
        "original_filename",
        "rejection_reason",
        "predicate",
        "sheet",
        "source_ref",
        "subject",
        "subject_name",
        "summary",
        "text",
        "title",
        "value",
    }
)


class MesaMCPAdapter:
    def __init__(
        self,
        service: MemoryServiceProtocol,
        settings: MCPSettings,
        v4_service: V4MemoryServiceProtocol | None = None,
    ):
        self._service = service
        self._settings = settings
        self._v4_service = v4_service

    async def llm_available(self) -> bool:
        if self._v4_service is None:
            return False
        check = getattr(self._v4_service, "v4_llm_available", None)
        return check is not None and await check() is True

    async def health(self) -> dict[str, Any]:
        health = await self._service.health()
        response = {
            "status": health.get("status", "healthy"),
            "server_version": __version__,
            "mesa": health,
            "transport": "stdio",
            "llm_available": await self.llm_available(),
        }
        if self._v4_service is not None:
            response["v4_capability"] = await self._v4_service.v4_capability()
        return response

    async def get_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = _required_string(arguments, "query", max_length=MAX_QUERY_LENGTH)
        retrieval_mode = arguments.get("retrieval_mode", "single")
        if not isinstance(retrieval_mode, str) or retrieval_mode not in {
            "single",
            "adaptive",
        }:
            raise MCPError(
                "INVALID_ARGUMENT",
                "retrieval_mode must be 'single' or 'adaptive'",
            )
        token_budget = arguments.get(
            "token_budget", self._settings.context_default_token_budget
        )
        if (
            isinstance(token_budget, bool)
            or not isinstance(token_budget, int)
            or not 1 <= token_budget <= self._settings.context_max_token_budget
        ):
            raise MCPError(
                "INVALID_ARGUMENT",
                f"token_budget must be between 1 and {self._settings.context_max_token_budget}",
            )
        include_types = arguments.get("include_types")
        if include_types is not None and (
            not isinstance(include_types, list)
            or any(item not in MEMORY_TYPES for item in include_types)
        ):
            raise MCPError(
                "INVALID_ARGUMENT", "include_types contains an unsupported value"
            )
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "context requires the V4 service")

        context_arguments = {
            "dataset_id": arguments.get("dataset_id"),
            "query": query,
            "token_budget": token_budget,
            "jurisdiction": arguments.get("jurisdiction"),
            "valid_at": arguments.get("valid_at"),
            "valid_from": arguments.get("valid_from"),
            "valid_to": arguments.get("valid_to"),
        }
        if retrieval_mode == "adaptive":
            context_arguments["retrieval_mode"] = retrieval_mode
        expand = arguments.get("expand", "none")
        if not isinstance(expand, str) or expand not in {
            "none",
            "neighbors",
            "article",
        }:
            raise MCPError(
                "INVALID_ARGUMENT", "expand must be 'none', 'neighbors', or 'article'"
            )
        if expand != "none":
            context_arguments["expand"] = expand
        raw = await self._v4_service.v4_context(**context_arguments)
        response = {
            key: raw[key]
            for key in (
                "tenant_id",
                "workspace_id",
                "dataset_ids",
                "agent_id",
                "session_id",
                "context",
                "context_status",
                "estimated_token_count",
            )
            if key in raw
        }

        if "canonical_memories" in raw:
            response["canonical_memories"] = wrap_evidence_fields(
                raw["canonical_memories"]
            )
        return response

    async def mesa_remember(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        dataset_id = arguments.get("dataset_id")
        content = _required_string(arguments, "content", max_length=_MAX_CONTENT_LENGTH)
        metadata = arguments.get("metadata", {})
        if not isinstance(metadata, dict):
            raise MCPError("INVALID_ARGUMENT", "metadata must be an object")
        try:
            metadata = validate_write_payload(content, metadata)
        except ValueError as exc:
            raise MCPError("INVALID_ARGUMENT", str(exc)) from exc
        return await self._v4_service.v4_remember(
            dataset_id=dataset_id,
            content=content,
            metadata=metadata,
            **{
                key: arguments[key]
                for key in (
                    "title",
                    "source_ref",
                    "evidence_span",
                    "document_id",
                    "idempotency_key",
                )
                if arguments.get(key) is not None
            },
        )

    async def mesa_recall(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        dataset_id = arguments.get("dataset_id")
        dataset_ids = arguments.get("dataset_ids")
        if dataset_ids is not None:
            if (
                not isinstance(dataset_ids, list)
                or not 1 <= len(dataset_ids) <= 64
                or any(
                    not isinstance(item, str) or not item.strip() or len(item) > 128
                    for item in dataset_ids
                )
            ):
                raise MCPError(
                    "INVALID_ARGUMENT",
                    "dataset_ids must be a list of 1 to 64 dataset identifiers",
                )
            if dataset_id is not None and dataset_id not in dataset_ids:
                raise MCPError(
                    "INVALID_ARGUMENT", "dataset_id and dataset_ids disagree"
                )
        document_ids = arguments.get("document_ids")
        if document_ids is not None and (
            not isinstance(document_ids, list)
            or not 1 <= len(document_ids) <= 64
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 256
                for item in document_ids
            )
        ):
            raise MCPError(
                "INVALID_ARGUMENT",
                "document_ids must be a list of 1 to 64 document identifiers",
            )
        if arguments.get("use_session") not in (None, False):
            raise MCPError("INVALID_ARGUMENT", "This tool uses sessionless reads.")
        multi_query = "queries" in arguments
        if multi_query == ("query" in arguments):
            raise MCPError(
                "INVALID_ARGUMENT", "Provide exactly one of query or queries."
            )
        if multi_query:
            values = arguments["queries"]
            if (
                not isinstance(values, list)
                or not 1 <= len(values) <= MAX_RECALL_QUERIES
            ):
                raise MCPError(
                    "INVALID_ARGUMENT",
                    f"queries must contain 1 to {MAX_RECALL_QUERIES} queries.",
                )
            queries = [
                _required_string({"query": value}, "query", max_length=MAX_QUERY_LENGTH)
                for value in values
            ]
        else:
            queries = [
                _required_string(arguments, "query", max_length=MAX_QUERY_LENGTH)
            ]
        recall_kwargs: dict[str, Any] = {
            "dataset_id": dataset_id,
            "limit": (
                _bounded_int(arguments, "limit", 1, MAX_RECALL_LIMIT)
                if arguments.get("limit") is not None
                else None
            ),
            "jurisdiction": arguments.get("jurisdiction"),
            "valid_at": arguments.get("valid_at"),
            "valid_from": arguments.get("valid_from"),
            "valid_to": arguments.get("valid_to"),
        }
        if dataset_ids is not None:
            recall_kwargs["dataset_ids"] = dataset_ids
        if document_ids is not None:
            recall_kwargs["document_ids"] = document_ids
        if self._settings.output_mode == "compact":
            recall_kwargs["include_titles"] = False
        elif multi_query:
            recall_kwargs["title_cache"] = {}
        result_batches = []
        degraded_sources = []
        has_more = False
        for query in dict.fromkeys(queries):
            raw = await self._v4_service.v4_recall(query=query, **recall_kwargs)
            if isinstance(raw, dict):
                result_batches.append(raw.get("results", []))
                degraded_sources.extend(raw.get("degraded_sources", []))
                has_more |= bool(raw.get("has_more", False))
            else:
                result_batches.append(raw)
                degraded_sources.extend(getattr(raw, "degraded_sources", []))
                has_more |= bool(getattr(raw, "has_more", False))
        if multi_query:
            unique = {}
            for rank in zip_longest(*result_batches):
                for item in rank:
                    if item is not None:
                        unique.setdefault(_passage_key(item), item)
            limit = recall_kwargs["limit"] or self._settings.search_default_limit
            has_more |= len(unique) > limit
            raw_results = list(unique.values())[:limit]
            degraded_sources = list(dict.fromkeys(degraded_sources))
        else:
            raw_results = result_batches[0]

        wrapped_results = []
        for item in raw_results:
            chunk_text = str(item.get("content") or "")
            # Stored text is always wrapped, even when it already looks like one.
            wrapped = render_untrusted_memory(
                [("Retrieved Memory", [{"content": chunk_text}])]
            )
            title = item.get("title")
            source_dataset, document = item.get("dataset_id"), item.get("document_id")
            coordinates = wrap_evidence_fields(
                {
                    key: item[key]
                    for key in ("page", "sheet", "row_start", "row_end")
                    if key in item
                }
            )
            wrapped_results.append(
                {
                    "memory_id": item.get("memory_id") or item.get("chunk_id"),
                    "document_id": document,
                    "dataset_id": source_dataset,
                    "title": _wrap_text("title", title) if title is not None else None,
                    **coordinates,
                    **(
                        {"legal_items": wrap_evidence_fields(item["legal_items"])}
                        if "legal_items" in item
                        else {}
                    ),
                    "revision_id": item.get("revision_id"),
                    "chunk_id": item.get("chunk_id"),
                    "revision_number": item.get("revision_number"),
                    "span": item.get("span"),
                    "valid_from": str(item.get("valid_from") or ""),
                    "valid_to": str(item.get("valid_to") or ""),
                    "score": item.get("score", 0.0),
                    "content": wrapped,
                }
            )
        return {
            "results": wrapped_results,
            "total": len(wrapped_results),
            "has_more": has_more,
            "degraded_sources": degraded_sources,
        }

    async def mesa_list_datasets(self, _arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        raw = await self._v4_service.v4_list_datasets()
        datasets = [
            {
                **wrap_evidence_fields(item),
                **(
                    {"name": _wrap_text("name", item["name"])}
                    if isinstance(item.get("name"), str) and item["name"]
                    else {}
                ),
            }
            for item in raw["datasets"]
        ]
        return {"datasets": datasets}

    async def mesa_list_documents(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        limit = _bounded_int(arguments, "limit", 1, MAX_DOCUMENTS_PAGE, default=20)
        offset = _bounded_int(arguments, "offset", 0, 2**53 - 1, default=0)
        raw = await self._v4_service.v4_list_documents(_dataset_id(arguments))
        documents = raw["documents"]
        return {
            "documents": wrap_evidence_fields(documents[offset : offset + limit]),
            "offset": offset,
            "limit": limit,
            "has_more": offset + limit < len(documents),
        }

    async def mesa_get_document(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        raw = await self._v4_service.v4_get_document(
            _dataset_id(arguments),
            _required_string(arguments, "document_id", max_length=256),
        )
        return wrap_evidence_fields(raw)

    async def mesa_read_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        return await self._read_text(_text_request(arguments))

    async def mesa_read_passages(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        passages = arguments.get("passages")
        if not isinstance(passages, list) or not 1 <= len(passages) <= MAX_PASSAGES:
            raise MCPError(
                "INVALID_ARGUMENT",
                f"passages must contain 1 to {MAX_PASSAGES} locators",
            )
        requests = [_text_request(passage) for passage in passages]
        if sum(end - start for _, _, _, start, end in requests) > MAX_TEXT_CHARS:
            raise MCPError(
                "INVALID_ARGUMENT",
                f"Requested passages exceed {MAX_TEXT_CHARS} characters in total",
            )
        return {"passages": [await self._read_text(request) for request in requests]}

    async def _read_text(
        self, request: tuple[str | None, str, str, int, int]
    ) -> dict[str, Any]:
        assert self._v4_service is not None
        raw = await self._v4_service.v4_read_text(*request)
        return wrap_evidence_fields(raw)

    async def mesa_get_mutation_status(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        raw = await self._v4_service.v4_mutation_status(
            _public_id(arguments, "mutation_id")
        )
        return wrap_evidence_fields(raw)

    async def mesa_ask(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        question = _required_string(arguments, "question", max_length=MAX_QUERY_LENGTH)
        dataset_id = arguments.get("dataset_id")
        dataset_ids = arguments.get("dataset_ids")
        if dataset_ids is not None:
            if (
                not isinstance(dataset_ids, list)
                or not 1 <= len(dataset_ids) <= 64
                or any(
                    not isinstance(item, str) or not item.strip() or len(item) > 128
                    for item in dataset_ids
                )
            ):
                raise MCPError(
                    "INVALID_ARGUMENT",
                    "dataset_ids must be a list of 1 to 64 dataset identifiers",
                )
            if dataset_id is not None and dataset_id not in dataset_ids:
                raise MCPError(
                    "INVALID_ARGUMENT", "dataset_id and dataset_ids disagree"
                )
        document_ids = arguments.get("document_ids")
        if document_ids is not None and (
            not isinstance(document_ids, list)
            or not 1 <= len(document_ids) <= 64
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 256
                for item in document_ids
            )
        ):
            raise MCPError(
                "INVALID_ARGUMENT",
                "document_ids must be a list of 1 to 64 document identifiers",
            )
        expand = arguments.get("expand", "none")
        if not isinstance(expand, str) or expand not in {
            "none",
            "neighbors",
            "article",
        }:
            raise MCPError(
                "INVALID_ARGUMENT", "expand must be 'none', 'neighbors', or 'article'"
            )
        retrieval_mode = arguments.get("retrieval_mode", "single")
        if not isinstance(retrieval_mode, str) or retrieval_mode not in {
            "single",
            "adaptive",
        }:
            raise MCPError(
                "INVALID_ARGUMENT", "retrieval_mode must be 'single' or 'adaptive'"
            )
        if arguments.get("use_session") not in (None, False):
            raise MCPError("INVALID_ARGUMENT", "This tool uses sessionless reads.")
        ask_kwargs: dict[str, Any] = {
            "question": question,
            "dataset_id": dataset_id,
            "limit": arguments.get("limit"),
            "jurisdiction": arguments.get("jurisdiction"),
            "valid_at": arguments.get("valid_at"),
            "valid_from": arguments.get("valid_from"),
            "valid_to": arguments.get("valid_to"),
            "expand": expand,
            "retrieval_mode": retrieval_mode,
        }
        if dataset_ids is not None:
            ask_kwargs["dataset_ids"] = dataset_ids
        if document_ids is not None:
            ask_kwargs["document_ids"] = document_ids
        return await self._v4_service.v4_ask(**ask_kwargs)

    async def mesa_summarize(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        document_id = _required_string(arguments, "document_id", max_length=256)
        revision_id = arguments.get("revision_id")
        if revision_id is not None and (
            not isinstance(revision_id, str)
            or not revision_id.strip()
            or len(revision_id) > 256
        ):
            raise MCPError("INVALID_ARGUMENT", "revision_id must be a non-empty string")
        return await self._v4_service.v4_summarize(
            dataset_id=arguments.get("dataset_id"),
            document_id=document_id,
            revision_id=revision_id,
        )

    async def mesa_improve(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        dataset_id = arguments.get("dataset_id")
        document_id = _required_string(arguments, "document_id", max_length=256)
        content = _required_string(arguments, "content", max_length=_MAX_CONTENT_LENGTH)
        metadata = arguments.get("metadata", {})
        if not isinstance(metadata, dict):
            raise MCPError("INVALID_ARGUMENT", "metadata must be an object")
        try:
            metadata = validate_write_payload(content, metadata)
        except ValueError as exc:
            raise MCPError("INVALID_ARGUMENT", str(exc)) from exc
        return await self._v4_service.v4_improve(
            dataset_id=dataset_id,
            document_id=document_id,
            content=content,
            metadata=metadata,
            **{
                key: arguments[key]
                for key in (
                    "revision_id",
                    "chunk_id",
                    "supersedes_revision_id",
                    "idempotency_key",
                    "title",
                    "source_ref",
                    "evidence_span",
                    "revision_number",
                )
                if arguments.get(key) is not None
            },
        )

    async def mesa_forget(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        dataset_id = arguments.get("dataset_id")
        document_id = _required_string(arguments, "document_id", max_length=256)
        return await self._v4_service.v4_forget(
            dataset_id=dataset_id, document_id=document_id
        )

    async def mesa_rollback(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        return await self._v4_service.v4_rollback(_public_id(arguments, "mutation_id"))

    async def mesa_replay(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        return await self._v4_service.v4_replay(_public_id(arguments, "mutation_id"))

    async def mesa_create_dataset(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._v4_service:
            raise MCPError("UNIMPLEMENTED", "V4 service is not enabled")
        raw = await self._v4_service.v4_create_dataset(
            _required_string(arguments, "dataset_id", max_length=128),
            arguments.get("dataset_name"),
        )
        return wrap_evidence_fields(raw)


def _required_string(arguments: dict[str, Any], field: str, *, max_length: int) -> str:
    value = arguments.get(field)
    if not isinstance(value, str) or not (value := value.strip()):
        raise MCPError("INVALID_ARGUMENT", f"{field} is required")
    if len(value) > max_length:
        raise MCPError("INVALID_ARGUMENT", f"{field} exceeds {max_length} characters")
    return value


def _public_id(arguments: dict[str, Any], field: str) -> str:
    value = _required_string(arguments, field, max_length=128)
    if not _PUBLIC_ID.fullmatch(value) or value in {
        ".",
        "..",
        "__system__",
        "__unset__",
    }:
        raise MCPError("INVALID_ARGUMENT", f"{field} is not a valid identifier")
    return value


def _dataset_id(arguments: dict[str, Any]) -> str | None:
    return _public_id(arguments, "dataset_id") if "dataset_id" in arguments else None


def _bounded_int(
    arguments: dict[str, Any],
    field: str,
    minimum: int,
    maximum: int,
    *,
    default: int | None = None,
) -> int:
    value = arguments.get(field, default)
    if type(value) is not int or not minimum <= value <= maximum:
        raise MCPError(
            "INVALID_ARGUMENT", f"{field} must be between {minimum} and {maximum}"
        )
    return value


def _text_request(arguments: Any) -> tuple[str | None, str, str, int, int]:
    if not isinstance(arguments, dict):
        raise MCPError("INVALID_ARGUMENT", "Each passage needs a locator object")
    document = _required_string(arguments, "document_id", max_length=256)
    revision = _required_string(arguments, "revision_id", max_length=256)
    start = _bounded_int(arguments, "start", 0, 2**53 - 1)
    end = _bounded_int(arguments, "end", start + 1, 2**53 - 1)
    context = _bounded_int(arguments, "context_chars", 0, MAX_TEXT_CHARS, default=0)
    start, end = max(0, start - context), end + context
    if end - start > MAX_TEXT_CHARS:
        raise MCPError(
            "INVALID_ARGUMENT",
            f"The requested range exceeds {MAX_TEXT_CHARS} characters",
        )
    return _dataset_id(arguments), document, revision, start, end


def _wrap_text(field: str, value: str) -> str:
    return render_untrusted_memory([("Source Evidence", [{field: value}])])


def _passage_key(item: dict[str, Any]) -> tuple[Any, ...]:
    scope = (item.get("dataset_id"), item.get("document_id"), item.get("revision_id"))
    span = item.get("span")
    if (
        scope[1]
        and scope[2]
        and isinstance(span, dict)
        and {"start", "end"} <= span.keys()
    ):
        return (*scope, "span", span["start"], span["end"])
    if item.get("chunk_id"):
        return (*scope, "chunk", item["chunk_id"])
    return (*scope, "content", item.get("content"))


def wrap_evidence_fields(value: Any) -> Any:
    if isinstance(value, list):
        return [wrap_evidence_fields(item) for item in value]
    if isinstance(value, dict):
        return {
            key: _wrap_text(key, item)
            if key in _EVIDENCE_FIELDS and isinstance(item, str) and item
            else wrap_evidence_fields(item)
            for key, item in value.items()
        }
    return value
