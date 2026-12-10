# mypy: disable-error-code="no-untyped-def,untyped-decorator,no-any-return"
"""Versioned V4 full-cognitive API contract.

Admission creates a canonical mutation before background processing. Every
later operation is authorized against a verified principal-to-agent-to-session
binding.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from itertools import pairwise
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Callable, Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    WrapValidator,
    field_validator,
    model_validator,
)
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from mesa_api.admission import require_mutation_admission as _require_mutation_admission
from mesa_api.document_files import (
    MAX_DOCUMENT_BYTES,
    MAX_FILE_BYTES,
    DocumentFileError,
    DocumentTextTooLargeError,
    extract_document_file_with_metadata,
    sanitize_upload_filename,
)
from mesa_api.identifier_validation import PublicIdentifier, SourceIdentifier
from mesa_memory.adapter.base import LLMNotConfiguredError, LLMResponseError
from mesa_memory.adapter.factory import AdapterFactory
from mesa_memory.answering import (
    DocumentTooLongToSummarizeError,
    answer_from_results,
    summarize_document_text,
)
from mesa_memory.config import config, configured_embedding_identity
from mesa_memory.context_builder import ContextBuilder
from mesa_memory.document_chunking import (
    _ARTICLE_HEADING,
    _CASE_LAW_PREAMBLE,
    chunk_document,
    chunk_legal_document,
)
from mesa_memory.embedding.service import (
    EmbeddingGenerationError,
    EmbeddingIdentityMismatchError,
    EmbeddingUnavailableError,
    ExternalProviderForbiddenError,
)
from mesa_memory.retrieval.adaptive import (
    BoundedAdaptiveQueryRetriever,
    BoundedQueryPlanner,
)
from mesa_memory.security.input_validation import validate_write_payload
from mesa_memory.security.rbac import AccessControl
from mesa_storage.dao import (
    MemoryDAO,
    NonHeadRollbackConflictError,
    NonReplayableMutationConflictError,
    PurgeRetryPendingError,
    QueueOverCapacityError,
    QueueRecordTooLargeError,
    QueueUnavailableError,
)
from mesa_storage.document_locations import DocumentLocations, document_chunk_boundaries
from mesa_storage.legal_identity import canonicalize_trusted_legal_identity
from mesa_storage.originals import (
    OriginalTooLargeError,
    content_type_for_filename,
    delete_original,
    store_original_stream,
)
from mesa_storage.repositories.catalog import CatalogIdentityNotFoundError
from mesa_storage.repositories.operations import (
    OperationActiveConflictError,
    OperationIdempotencyConflictError,
    OperationNotFoundError,
    OperationStateError,
)
from mesa_storage.temporal import parse_iso8601_temporal as _parse_iso8601_temporal
from mesa_storage.vector_engine import (
    EmbeddingMigrationRequiredError,
    VectorSearchError,
)

logger = logging.getLogger("MESA_V4_API")


class V4MutationStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    mutation_id: str
    candidate_id: str
    state: str
    failure_class: str | None = None
    rejection_reason: str | None = None
    tier3_audit: dict | None = None
    pipeline_run: dict | None = None
    artifacts: list[dict] = Field(default_factory=list)
    projections: list[dict] = Field(default_factory=list)


class V4CapabilityFlags(BaseModel):
    model_config = ConfigDict(frozen=True)

    canonical_ledger: bool = True
    projection_outbox: bool = True
    idempotent_ingestion: bool = True
    vector_retrieval: bool = True
    lexical_retrieval: bool = True
    assertion_relational_lane: bool = True
    validity_interval_filtering: bool = True
    graph_projection: bool = False
    graph_neighbor_retrieval: bool = False
    associative_ppr: bool = False
    bitemporal_query: bool = False
    durable_rebuild: bool = False
    human_review: bool = False


class V4ValidationCapability(BaseModel):
    model_config = ConfigDict(frozen=True)

    mode: int = 0
    policy: str = "deterministic_only"
    llm_validation_enabled: bool = False
    validator_count: int = 0


class V4CapabilityLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    rebuild_kind: str = "projection"
    rebuild_scope: str = "storage_root"
    requires_offline_runner: bool = True


class V4CapabilityResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    api_version: str = "v4"
    features: list[str]
    capabilities: V4CapabilityFlags
    validation: V4ValidationCapability = Field(default_factory=V4ValidationCapability)
    limits: V4CapabilityLimits = Field(default_factory=V4CapabilityLimits)


class V4OperationProgress(BaseModel):
    model_config = ConfigDict(frozen=True)

    completed: int = Field(ge=0)
    total: int = Field(ge=0)


class V4ReclaimRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    tenant_id: PublicIdentifier | None = None


class V4OperationResponse(BaseModel):
    """Content-free control-plane view of one durable operation."""

    model_config = ConfigDict(frozen=True)

    operation_id: str
    operation_kind: str = "projection_rebuild"
    scope: str = "storage_root"
    state: str
    attempt: int = Field(ge=0)
    progress: V4OperationProgress
    error_class: str | None = None
    retry_available: bool
    cancel_available: bool
    created_at: str
    updated_at: str
    completed_at: str | None = None


class V4DatasetRenameRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    name: str = Field(min_length=1, max_length=256)


class V4DocumentRenameRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    title: str = Field(min_length=1, max_length=512)


class V4DatasetRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    tenant_name: str | None = Field(default=None, max_length=256)
    workspace_name: str | None = Field(default=None, max_length=256)
    dataset_name: str | None = Field(default=None, max_length=256)


class V4WorkspaceRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    tenant_name: str | None = Field(default=None, max_length=256)
    workspace_name: str | None = Field(default=None, max_length=256)


class V4DocumentRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    document_id: SourceIdentifier
    title: str = Field(min_length=1, max_length=512)
    external_ref: str | None = Field(default=None, max_length=2048)


class V4RevisionRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    document_id: SourceIdentifier
    revision_id: SourceIdentifier
    revision_number: int = Field(ge=1)
    content_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    supersedes_revision_id: SourceIdentifier | None = None


class V4SourceChunkRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    document_id: SourceIdentifier
    revision_id: SourceIdentifier
    chunk_id: SourceIdentifier
    title: str = Field(min_length=1, max_length=512)
    content: str = Field(min_length=1, max_length=32768)
    source_ref: str = Field(min_length=1, max_length=2048)
    revision_number: int = Field(default=1, ge=1)
    chunk_ordinal: int = Field(default=0, ge=0)
    finalize_revision: bool = True
    external_ref: str | None = Field(default=None, max_length=2048)
    supersedes_revision_id: SourceIdentifier | None = None


class V4SessionStartRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_ids: list[PublicIdentifier] = Field(min_length=1, max_length=64)
    agent_id: PublicIdentifier


class V4LegalIdentityRequest(BaseModel):
    """Typed, validated legal identity supplied by an authorized ingestion writer."""

    model_config = ConfigDict(strict=True, frozen=True)

    law_id: SourceIdentifier
    statute_code: SourceIdentifier | None = None
    article_id: str = Field(
        pattern=r"^(?:madde[- ]*)?\d+[A-Za-zÇĞİÖŞÜçğıöşü]?$", max_length=32
    )
    version_id: SourceIdentifier | None = None
    paragraph_id: SourceIdentifier | None = None
    clause_id: SourceIdentifier | None = None

    @model_validator(mode="after")
    def validate_legal_identity(self) -> "V4LegalIdentityRequest":
        canonicalize_trusted_legal_identity(
            {
                **self.model_dump(exclude_none=True),
                "identity_source": "verified_ingestion",
            }
        )
        return self


class V4MemoryInsertRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    session_id: PublicIdentifier
    dataset_id: PublicIdentifier
    document_id: SourceIdentifier
    revision_id: SourceIdentifier
    chunk_id: SourceIdentifier
    title: str = Field(min_length=1, max_length=512)
    source_ref: str = Field(min_length=1, max_length=2048)
    content: str = Field(min_length=1, max_length=32768)
    evidence_span: str = Field(default="", max_length=4096)
    revision_number: int = Field(default=1, ge=1)
    chunk_ordinal: int = Field(default=0, ge=0)
    finalize_revision: bool = True
    supersedes_revision_id: SourceIdentifier | None = None
    metadata: dict = Field(default_factory=dict)
    legal_identity: V4LegalIdentityRequest | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_write_boundary(self) -> "V4MemoryInsertRequest":
        normalized = validate_write_payload(self.content, self.metadata)
        object.__setattr__(self, "metadata", normalized)
        return self


DEFAULT_LOCAL_AGENT_ID = "local-agent"


class V4DocumentFields(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    session_id: PublicIdentifier | None = None
    tenant_id: PublicIdentifier | None = None
    workspace_id: PublicIdentifier | None = None
    agent_id: PublicIdentifier | None = None
    dataset_id: PublicIdentifier
    document_id: SourceIdentifier
    title: str = Field(min_length=1, max_length=512)
    source_ref: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def require_scope(self) -> "V4DocumentFields":
        if self.session_id is None and (
            self.tenant_id is None or self.workspace_id is None
        ):
            raise ValueError(
                "tenant_id and workspace_id are required when session_id is omitted"
            )
        return self


class V4DocumentUploadFields(V4DocumentFields):
    metadata: str | None = Field(
        default=None, description="JSON object encoded as a string"
    )
    valid_from: str | None = None
    valid_to: str | None = None


class V4DocumentIngestRequest(V4DocumentFields):
    content: str = Field(min_length=1)
    metadata: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_write_boundary(self) -> "V4DocumentIngestRequest":
        if len(self.content.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise HTTPException(
                status_code=413, detail="document exceeds 5,000,000 UTF-8 bytes"
            )
        if not self.content.strip():
            raise ValueError("content must not be empty")
        normalized = validate_write_payload(self.content, self.metadata)
        object.__setattr__(self, "metadata", normalized)
        return self


async def _bounded_upload_stream(request: Request) -> AsyncIterator[bytes]:
    # Leave room for the multipart fields and framing while bounding the
    # streamed request even when there is no Content-Length header.
    limit = MAX_FILE_BYTES + 1024 * 1024
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(413, "file exceeds 50 MB")
        yield chunk


def _upload_openapi() -> dict[str, Any]:
    schema = V4DocumentUploadFields.model_json_schema()
    schema["properties"]["file"] = {"type": "string", "format": "binary"}
    schema["required"].append("file")
    return {
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}},
        }
    }


class V4DocumentIngestResponse(BaseModel):
    document_id: str
    revision_id: str
    revision_number: int
    chunk_count: int
    mutation_ids: list[str]
    duplicate: bool
    page_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    empty_page_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class V4SearchRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)

    session_id: PublicIdentifier | None = None
    tenant_id: PublicIdentifier | None = None
    workspace_id: PublicIdentifier | None = None
    agent_id: PublicIdentifier | None = None
    dataset_ids: list[PublicIdentifier] | None = Field(
        default=None, min_length=1, max_length=64
    )
    document_ids: list[SourceIdentifier] | None = Field(
        default=None, min_length=1, max_length=64
    )
    query: str = Field(min_length=1, max_length=4096)
    limit: int = Field(default=10, ge=1, le=50)
    jurisdiction: str | None = Field(default=None, max_length=256)
    valid_at: datetime | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    graph_mode: Literal["enabled", "disabled"] = Field(
        default="enabled",
        description="Enable or disable only the graph retrieval lane for matched ablation.",
    )

    @field_validator("valid_at", "valid_from", "valid_to", mode="before")
    @classmethod
    def parse_iso8601_temporal(cls, value: Any) -> Any:
        if value is None:
            return None
        return _parse_iso8601_temporal(value)

    @model_validator(mode="after")
    def validate_temporal_range(self) -> "V4SearchRequest":
        if self.session_id is None:
            if self.tenant_id is None or self.workspace_id is None:
                raise ValueError(
                    "tenant_id and workspace_id are required when session_id is omitted"
                )
            if self.dataset_ids is None:
                raise ValueError("dataset_ids is required when session_id is omitted")
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("valid_from must not be after valid_to")
        return self


class V4ScopeAudit(BaseModel):
    """Versioned proof that the canonical candidate pool was scoped pre-rank."""

    model_config = ConfigDict(frozen=True)

    contract_version: str
    enforcement_stage: Literal["pre_rank"]
    requested_scope: dict[str, Any]
    requested_scope_identity: str
    query_identity: str
    evaluated_candidate_count: int = Field(ge=0)
    excluded_candidate_count: int = Field(ge=0)
    eligible_candidate_count: int = Field(ge=0)
    exclusion_audit_hash: str


class V4VectorLaneDiagnostics(BaseModel):
    """Bounded explanation of vector-lane availability for one search."""

    model_config = ConfigDict(frozen=True)

    contract_version: str
    status: str
    representation_version: str
    embedding_space_id: str | None = None
    registry_artifact_count: int = Field(ge=0)
    compatible_registry_artifact_count: int = Field(ge=0)
    allowed_vector_id_count: int = Field(ge=0)
    rejected_artifact_count: int = Field(ge=0)
    rejection_reasons: dict[str, int]
    search_executed: bool
    search_result_count: int = Field(ge=0)
    candidate_count: int = Field(ge=0)
    physical_vector_id_count: int = Field(ge=0)
    missing_vector_id_count: int = Field(ge=0)


class V4CitationSpan(BaseModel):
    """Character offsets of a chunk inside its revision's full text (D95)."""

    model_config = ConfigDict(frozen=True)

    start: int = Field(ge=0)
    end: int = Field(ge=0)


class V4SearchResultItem(BaseModel):
    """One ranked search or context source item with revision validity and span (D88, D95)."""

    model_config = ConfigDict(extra="allow", frozen=True)

    document_id: str | None = None
    revision_id: str | None = None
    revision_number: int | None = None
    chunk_id: str | None = None
    span: V4CitationSpan | None = None
    page: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    sheet: str | None = Field(default=None, exclude_if=lambda value: value is None)
    row_start: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    row_end: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    valid_from: str = ""
    valid_to: str = ""


class V4TextLocation(BaseModel):
    """File coordinate covering a character sub-range of a document text response (D126)."""

    model_config = ConfigDict(frozen=True)

    start: int = Field(ge=0)
    end: int = Field(ge=0)
    page: int | None = Field(default=None, ge=1)
    sheet: str | None = None
    row_start: int | None = Field(default=None, ge=1)
    row_end: int | None = Field(default=None, ge=1)


class V4DocumentTextResponse(BaseModel):
    """Rebuilt text (or character slice) for one document revision (D96, D126)."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    revision_id: str
    revision_number: int
    status: str
    total_length: int = Field(ge=0)
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    text: str
    locations: list[V4TextLocation] = Field(default_factory=list)


class V4DocumentError(BaseModel):
    """Plain-English failure summary for a failed document revision (D96)."""

    model_config = ConfigDict(frozen=True)

    code: str
    message: str


class V4DocumentRevisionStatus(BaseModel):
    """Revision status, validity dates, and ingest progress summary (D96)."""

    model_config = ConfigDict(frozen=True)

    revision_id: str
    revision_number: int
    status: str
    valid_from: str = ""
    valid_to: str = ""
    supersedes_revision_id: str | None = None
    created_at: str
    stage: Literal["admitted", "processing", "indexed", "active", "failed", "superseded"]
    total_chunks: int = Field(ge=0)
    chunks_by_state: dict[str, int]
    error: V4DocumentError | None = None
    has_original: bool = False
    original_sha256: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    original_filename: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    original_content_type: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    original_size_bytes: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    page_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    empty_page_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class V4DocumentStatusResponse(BaseModel):
    """Document metadata and per-revision ingest status for viewers (D96)."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    tenant_id: str
    dataset_id: str
    title: str
    status: str
    external_ref: str | None = None
    created_at: str
    has_original: bool = False
    revisions: list[V4DocumentRevisionStatus]


class V4SearchResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str | None = None
    dataset_ids: list[str]
    results: list[V4SearchResultItem]
    degraded_sources: list[str] = []
    scope_audit: V4ScopeAudit | None = None
    vector_lane: V4VectorLaneDiagnostics | None = None


class V4AskRequest(BaseModel):
    """Grounded question-answering request (D103)."""

    model_config = ConfigDict(strict=True, frozen=True)

    question: str = Field(min_length=1, max_length=4096)
    session_id: PublicIdentifier | None = None
    tenant_id: PublicIdentifier | None = None
    workspace_id: PublicIdentifier | None = None
    agent_id: PublicIdentifier | None = None
    dataset_ids: list[PublicIdentifier] | None = Field(
        default=None, min_length=1, max_length=64
    )
    document_ids: list[SourceIdentifier] | None = Field(
        default=None, min_length=1, max_length=64
    )
    jurisdiction: str | None = Field(default=None, max_length=256)
    valid_at: datetime | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    limit: int = Field(default=8, ge=1, le=50)
    expand: Literal["none", "neighbors", "article"] = "none"
    retrieval_mode: Literal["single", "adaptive"] = "single"

    @field_validator("valid_at", "valid_from", "valid_to", mode="before")
    @classmethod
    def parse_iso8601_temporal(cls, value: Any) -> Any:
        if value is None:
            return None
        return _parse_iso8601_temporal(value)

    @model_validator(mode="after")
    def validate_scope_and_temporal(self) -> "V4AskRequest":
        if not self.question.strip():
            raise ValueError("question must not be empty")
        if self.session_id is None:
            if self.tenant_id is None or self.workspace_id is None:
                raise ValueError(
                    "tenant_id and workspace_id are required when session_id is omitted"
                )
            if self.dataset_ids is None:
                raise ValueError("dataset_ids is required when session_id is omitted")
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("valid_from must not be after valid_to")
        return self


class V4AskCitation(BaseModel):
    """Exact source citation verified to come from the prompt context (D103)."""

    model_config = ConfigDict(frozen=True)

    source_number: int = Field(ge=1)
    document_id: str | None = None
    revision_id: str | None = None
    revision_number: int | None = None
    chunk_id: str | None = None
    span: V4CitationSpan | None = None
    page: int | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    sheet: str | None = Field(default=None, exclude_if=lambda value: value is None)
    row_start: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    row_end: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    valid_from: str = ""
    valid_to: str = ""


class V4AskUsage(BaseModel):
    """Token usage reported by the answering LLM (D103)."""

    model_config = ConfigDict(frozen=True)

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class V4AskCitationIssue(BaseModel):
    """An inline reference or direct quote that needed correction."""

    code: str
    source_number: int | None


class V4AskResponse(BaseModel):
    """Grounded answer with verified citations or explicit not_found (D103)."""

    model_config = ConfigDict(frozen=True)

    answer: str
    citations: list[V4AskCitation]
    citation_issues: list[V4AskCitationIssue] = Field(default_factory=list)
    not_found: bool
    not_found_reason: str | None = None
    usage: V4AskUsage
    latency_ms: float = Field(ge=0.0)
    model: str = ""
    degraded_sources: list[str] = Field(default_factory=list)


class V4DocumentSummaryRequest(BaseModel):
    """Single-document summary request (D105)."""

    model_config = ConfigDict(strict=True, frozen=True)

    tenant_id: PublicIdentifier
    workspace_id: PublicIdentifier
    dataset_id: PublicIdentifier
    revision_id: SourceIdentifier | None = None


class V4DocumentSummaryResponse(BaseModel):
    """Single-document summary response (D105)."""

    model_config = ConfigDict(frozen=True)

    document_id: str
    revision_id: str
    revision_number: int
    status: str
    summary: str
    parts: int = Field(ge=1)
    llm_calls: int = Field(ge=1)
    usage: V4AskUsage
    latency_ms: float = Field(ge=0.0)
    model: str = ""


class V4ContextRequest(BaseModel):
    """Session-optional context bundle request (D122)."""

    model_config = ConfigDict(strict=True, frozen=True)

    session_id: PublicIdentifier | None = None
    tenant_id: PublicIdentifier | None = None
    workspace_id: PublicIdentifier | None = None
    agent_id: PublicIdentifier | None = None
    dataset_ids: list[PublicIdentifier] | None = Field(
        default=None, min_length=1, max_length=64
    )
    query: str = Field(default="", max_length=4096)
    token_budget: int = Field(default=2048, ge=1)
    jurisdiction: str | None = Field(default=None, max_length=256)
    valid_at: datetime | None = None
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    retrieval_mode: Literal["single", "adaptive"] = "single"
    expand: Literal["none", "neighbors", "article"] = "none"

    @field_validator("valid_at", "valid_from", "valid_to", mode="before")
    @classmethod
    def parse_iso8601_temporal(cls, value: Any) -> Any:
        if value is None:
            return None
        return _parse_iso8601_temporal(value)

    @model_validator(mode="after")
    def validate_scope_and_temporal(self) -> "V4ContextRequest":
        if self.session_id is None:
            if self.tenant_id is None or self.workspace_id is None:
                raise ValueError(
                    "tenant_id and workspace_id are required when session_id is omitted"
                )
            if self.dataset_ids is None:
                raise ValueError("dataset_ids is required when session_id is omitted")
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("valid_from must not be after valid_to")
        return self


class V4ContextResponse(BaseModel):
    """Context bundle response carrying validity metadata on source items (D88)."""

    model_config = ConfigDict(extra="allow", frozen=True)

    tenant_id: str
    workspace_id: str
    dataset_ids: list[str]
    agent_id: str
    session_id: str | None = None
    context: str
    canonical_memories: list[V4SearchResultItem]
    estimated_token_count: int
    context_status: str
    context_diagnostics: dict[str, Any]
    mutations: list[dict[str, Any]]


def _active_principal(request: Request):
    principal = getattr(request.state, "principal", None)
    if principal is None or getattr(principal, "status", None) != "active":
        raise HTTPException(
            status_code=401, detail="Active authenticated principal required"
        )
    return principal


async def _require_reclaim_owner(
    request: Request,
    dao: MemoryDAO,
    access_control: AccessControl,
    *,
    tenant_id: str | None = None,
):
    principal = _active_principal(request)
    principal_id = str(principal.principal_id)
    if await access_control.check_control_role(principal_id, "ADMIN"):
        return principal
    tenant_ids = await dao.list_v4_tenant_ids()
    required_tenants: list[str] = list(tenant_ids)
    if tenant_id is not None and tenant_id not in required_tenants:
        required_tenants.append(tenant_id)
    if not required_tenants:
        required_tenants = ["local"]
    for tid in required_tenants:
        if not await access_control.check_scope_role(
            principal_id,
            tenant_id=tid,
            workspace_id="",
            dataset_id="",
            required_role="OWNER",
        ):
            raise HTTPException(
                status_code=403,
                detail="OWNER role required for physical reclaim",
            )
    return principal


async def _require_control_admin(
    request: Request,
    access_control: AccessControl,
    *,
    hide_existence: bool = False,
):
    principal = _active_principal(request)
    if not await access_control.check_control_role(
        str(principal.principal_id), "ADMIN"
    ):
        if hide_existence:
            raise HTTPException(status_code=404, detail="Operation not found")
        raise HTTPException(
            status_code=403, detail="Control administrator role required"
        )
    return principal


def _public_operation(operation: dict) -> V4OperationResponse:
    """Whitelist bounded operation fields safe to expose outside storage."""
    state = str(operation["state"])
    return V4OperationResponse(
        operation_id=str(operation["operation_id"]),
        state=state,
        attempt=int(operation["attempt_count"]),
        progress=V4OperationProgress(
            completed=int(operation["progress_completed"]),
            total=int(operation["progress_total"]),
        ),
        error_class=(
            str(operation["last_error_class"])
            if operation.get("last_error_class") is not None
            else None
        ),
        retry_available=state == "RETRYABLE_FAILED",
        cancel_available=state in {"PENDING", "RETRYABLE_FAILED"},
        created_at=str(operation["created_at"]),
        updated_at=str(operation["updated_at"]),
        completed_at=(
            str(operation["completed_at"])
            if operation.get("completed_at") is not None
            else None
        ),
    )


async def _require_session_access(
    request: Request,
    access_control: AccessControl,
    *,
    agent_id: str,
    session_id: str,
    level: str,
    allow_closed: bool = False,
) -> None:
    principal = _active_principal(request)
    if not await access_control.check_principal_session_access(
        principal.principal_id, agent_id, session_id, level
    ):
        raise HTTPException(status_code=403, detail="Principal/session access denied")
    if not allow_closed and not await access_control.check_access(
        agent_id, session_id, level
    ):
        raise HTTPException(
            status_code=403, detail="Session is not active for requested operation"
        )


async def _require_dataset_roles(
    request: Request,
    access_control: AccessControl,
    *,
    tenant_id: str,
    workspace_id: str,
    dataset_ids: list[str],
    required_role: str,
) -> None:
    principal = _active_principal(request)
    for dataset_id in sorted(set(dataset_ids)):
        if not await access_control.check_scope_role(
            principal.principal_id,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_id=dataset_id,
            required_role=required_role,
        ):
            raise HTTPException(
                status_code=403,
                detail="Principal lacks required dataset role",
            )


async def _authorized_v4_session(
    request: Request,
    dao: MemoryDAO,
    access_control: AccessControl,
    session_id: str,
    *,
    level: str,
    allow_closed: bool = False,
) -> dict:
    principal = _active_principal(request)
    session = await dao.get_v4_session(
        session_id,
        principal_id=str(principal.principal_id),
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Unknown session")
    await _require_session_access(
        request,
        access_control,
        agent_id=str(session["agent_id"]),
        session_id=session_id,
        level=level,
        allow_closed=allow_closed,
    )
    await _require_dataset_roles(
        request,
        access_control,
        tenant_id=str(session["tenant_id"]),
        workspace_id=str(session["workspace_id"]),
        dataset_ids=list(session["dataset_ids"]),
        required_role="WRITER" if level == "WRITE" else "READER",
    )
    if not allow_closed and session["status"] != "ACTIVE" and level == "WRITE":
        raise HTTPException(status_code=409, detail="Session is not active")
    return session


async def _resolve_v4_scope(
    request: Request,
    dao: MemoryDAO,
    access_control: AccessControl,
    *,
    session_id: str | None,
    tenant_id: str | None,
    workspace_id: str | None,
    agent_id: str | None,
    dataset_ids: list[str] | None,
    level: str,
) -> tuple[str, str, str, list[str], str]:
    """Authorize either a session or explicit dataset-role scope (D94).

    Returns ``(tenant_id, workspace_id, agent_id, dataset_ids, effective_session_id)``.
    """
    if session_id is not None:
        session = await _authorized_v4_session(
            request, dao, access_control, session_id, level=level
        )
        session_tenant = str(session["tenant_id"])
        session_workspace = str(session["workspace_id"])
        session_agent = str(session["agent_id"])
        if tenant_id is not None and tenant_id != session_tenant:
            raise HTTPException(
                status_code=422, detail="tenant_id does not match session scope"
            )
        if workspace_id is not None and workspace_id != session_workspace:
            raise HTTPException(
                status_code=422, detail="workspace_id does not match session scope"
            )
        if agent_id is not None and agent_id != session_agent:
            raise HTTPException(
                status_code=422, detail="agent_id does not match session scope"
            )
        datasets = list(dataset_ids) if dataset_ids is not None else list(session["dataset_ids"])
        if not set(datasets).issubset(set(session["dataset_ids"])):
            raise HTTPException(
                status_code=403, detail="Dataset is outside session scope"
            )
        return (session_tenant, session_workspace, session_agent, datasets, session_id)

    if tenant_id is None or workspace_id is None or not dataset_ids:
        raise HTTPException(
            status_code=422,
            detail="tenant_id, workspace_id and dataset scope are required when session_id is omitted",
        )
    datasets = list(dataset_ids)
    effective_agent = agent_id or DEFAULT_LOCAL_AGENT_ID
    # R25 amendment A1: the same agent check as /v4/sessions/start.
    if not await access_control.check_principal_permission(
        _active_principal(request).principal_id, effective_agent, "SESSION_CREATE"
    ):
        raise HTTPException(
            status_code=403, detail="Principal lacks SESSION_CREATE permission"
        )
    await _require_dataset_roles(
        request,
        access_control,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        dataset_ids=datasets,
        required_role="WRITER" if level == "WRITE" else "READER",
    )
    try:
        await dao.verify_v4_workspace_datasets(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=datasets,
        )
    except CatalogIdentityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return (tenant_id, workspace_id, effective_agent, datasets, "")


async def _close_adapter(adapter: Any) -> None:
    aclose = getattr(adapter, "aclose", None)
    if callable(aclose):
        await aclose()
        return
    close = getattr(adapter, "close", None)
    if callable(close):
        close()


def _extract_provider_retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is None or not hasattr(headers, "get"):
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            seconds = float(text)
            if math.isfinite(seconds) and seconds >= 0.0:
                return min(seconds, 3600.0)
        except ValueError:
            pass
        try:
            target = parsedate_to_datetime(text)
            if target is not None:
                if target.tzinfo is None:
                    target = target.replace(tzinfo=timezone.utc)
                delta = (target - datetime.now(timezone.utc)).total_seconds()
                if math.isfinite(delta):
                    return max(0.0, min(delta, 3600.0))
        except (TypeError, ValueError):
            pass
    raw_ms = headers.get("retry-after-ms") or headers.get("Retry-After-Ms")
    if isinstance(raw_ms, str) and raw_ms.strip():
        try:
            seconds = float(raw_ms.strip()) / 1000.0
            if math.isfinite(seconds) and seconds >= 0.0:
                return min(seconds, 3600.0)
        except ValueError:
            pass
    return None


def _classify_provider_error(exc: Exception) -> tuple[str, float | None]:
    """Map an upstream LLM exception to a safe code and optional retry_after (D122)."""
    type_name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    retry_after = _extract_provider_retry_after(exc)

    hints: list[str] = []
    exc_code = getattr(exc, "code", None)
    if exc_code:
        hints.append(str(exc_code).lower())
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        inner: dict[Any, Any] = nested if isinstance(nested, dict) else body
        for key in ("code", "type", "message"):
            val = inner.get(key)
            if val:
                hints.append(str(val).lower())
    hint_blob = " ".join(hints)

    if type_name in {"AuthenticationError", "PermissionDeniedError"} or status in {401, 403}:
        return "provider_auth", None
    if status == 402 or any(
        token in hint_blob
        for token in (
            "insufficient_quota",
            "quota",
            "billing_hard_limit",
            "credit_balance",
        )
    ):
        return "provider_quota", None
    if (
        type_name == "RateLimitError"
        or status in {429, 503, 529}
        or any(
            token in hint_blob
            for token in (
                "rate_limit",
                "overloaded",
                "too_many_requests",
                "server_overloaded",
            )
        )
    ):
        return "provider_busy", retry_after
    return "provider_unreachable", retry_after


def _provider_http_exception(exc: Exception) -> HTTPException:
    code, retry_after = _classify_provider_error(exc)
    headers: dict[str, str] | None = None
    if retry_after is not None:
        delay = math.ceil(retry_after) if retry_after > 0 else 0
        headers = {"Retry-After": str(delay)}
    return HTTPException(status_code=503, detail=code, headers=headers)


async def execute_v4_ask(
    *,
    request: Request,
    payload: V4AskRequest,
    dao: MemoryDAO,
    access_control: AccessControl,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Shared D103 ask pipeline used by POST /v4/ask and POST /v1/chat/completions."""
    tenant_id, _workspace_id, agent_id, datasets, _effective_session_id = (
        await _resolve_v4_scope(
            request,
            dao,
            access_control,
            session_id=payload.session_id,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            agent_id=payload.agent_id,
            dataset_ids=payload.dataset_ids,
            level="READ",
        )
    )

    async def read_passage(citation: dict[str, Any], item: dict[str, Any]) -> str:
        provenance = item.get("provenance")
        first = provenance[0] if isinstance(provenance, list) and provenance else {}
        dataset_id = item.get("dataset_id") or (
            first.get("dataset_id") if isinstance(first, dict) else None
        )
        if dataset_id is None and len(datasets) == 1:
            dataset_id = datasets[0]
        span = citation["span"]
        if (
            dataset_id not in datasets
            or not citation["document_id"]
            or not citation["revision_id"]
            or not span
            or not 0 <= span["start"] < span["end"]
        ):
            return ""
        try:
            passage = await dao.get_v4_document_text(
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_id=citation["document_id"],
                revision_id=citation["revision_id"],
                start=span["start"],
                end=span["end"],
            )
        except (CatalogIdentityNotFoundError, ValueError):
            return ""
        return str(passage["text"])

    try:
        adapter = AdapterFactory.get_adapter()
    except LLMNotConfiguredError as exc:
        raise HTTPException(status_code=409, detail="no LLM configured") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    try:
        try:
            certification_metadata: dict[str, Any] = {}
            principal = _active_principal(request)
            valid_at_iso = (
                payload.valid_at.astimezone(timezone.utc).isoformat()
                if payload.valid_at
                else None
            )
            valid_from_iso = (
                payload.valid_from.astimezone(timezone.utc).isoformat()
                if payload.valid_from
                else None
            )
            valid_to_iso = (
                payload.valid_to.astimezone(timezone.utc).isoformat()
                if payload.valid_to
                else None
            )
            if payload.retrieval_mode == "adaptive":
                planner = BoundedQueryPlanner(adapter)
                retriever = BoundedAdaptiveQueryRetriever(dao, planner)
                adaptive_result = await retriever.retrieve(
                    tenant_id=tenant_id,
                    agent_id=agent_id,
                    dataset_ids=datasets,
                    query=payload.question,
                    limit=payload.limit,
                    document_ids=payload.document_ids,
                    jurisdiction=payload.jurisdiction,
                    valid_at=valid_at_iso,
                    valid_from=valid_from_iso,
                    valid_to=valid_to_iso,
                    request_principal_id=str(principal.principal_id),
                    certification_metadata=certification_metadata,
                )
                results = adaptive_result.candidates[: payload.limit]
            else:
                search_kwargs: dict[str, Any] = {
                    "tenant_id": tenant_id,
                    "agent_id": agent_id,
                    "dataset_ids": datasets,
                    "query": payload.question,
                    "limit": payload.limit,
                    "jurisdiction": payload.jurisdiction,
                    "valid_at": valid_at_iso,
                    "valid_from": valid_from_iso,
                    "valid_to": valid_to_iso,
                    "request_principal_id": str(principal.principal_id),
                    "certification_metadata": certification_metadata,
                }
                if payload.document_ids is not None:
                    search_kwargs["document_ids"] = payload.document_ids
                results = await dao.search_v4_memory(**search_kwargs)
        except EmbeddingMigrationRequiredError:
            raise HTTPException(
                status_code=409,
                detail="embedding_migration_required",
            )
        except (
            VectorSearchError,
            EmbeddingUnavailableError,
            EmbeddingGenerationError,
            ExternalProviderForbiddenError,
            EmbeddingIdentityMismatchError,
        ):
            raise HTTPException(
                status_code=503,
                detail="vector_backend_unavailable",
            )

        expanded_texts: dict[int, str] | None = None
        if payload.expand != "none" and results:
            expanded_texts = await dao.expand_v4_passages(
                tenant_id=tenant_id,
                agent_id=agent_id,
                dataset_ids=datasets,
                results=results,
                expand=payload.expand,
                document_ids=payload.document_ids,
                jurisdiction=payload.jurisdiction,
                valid_at=valid_at_iso,
                valid_from=valid_from_iso,
                valid_to=valid_to_iso,
            )

        degraded = list(certification_metadata.get("degraded_sources", []))
        effective_max_tokens = (
            int(config.answer_max_tokens) if max_tokens is None else int(max_tokens)
        )
        try:
            return await answer_from_results(
                question=payload.question,
                results=results,
                adapter=adapter,
                read_passage=read_passage,
                degraded_sources=degraded,
                expanded_texts=expanded_texts,
                max_tokens=effective_max_tokens,
            )
        except LLMResponseError as exc:
            raise HTTPException(
                status_code=503, detail=f"LLM provider returned malformed response: {exc}"
            ) from exc
        except Exception as exc:
            raise _provider_http_exception(exc) from exc
    finally:
        await _close_adapter(adapter)


async def _authorize_mutation_access(
    request: Request,
    dao: MemoryDAO,
    access_control: AccessControl,
    mutation: dict,
    *,
    level: str,
    allow_closed: bool = False,
) -> tuple[str, dict | None]:
    """Authorize mutation reads/actions for both session and sessionless writes."""
    mutation_session = str(mutation.get("session_id") or "")
    if mutation_session:
        session = await _authorized_v4_session(
            request,
            dao,
            access_control,
            mutation_session,
            level=level,
            allow_closed=allow_closed,
        )
        return str(session["tenant_id"]), session
    tenant_id = str(mutation.get("tenant_id") or "")
    workspace_id = str(mutation.get("workspace_id") or "")
    dataset_id = str(mutation.get("dataset_id") or "")
    if not tenant_id or not workspace_id or not dataset_id:
        raise HTTPException(status_code=403, detail="Mutation scope is incomplete")
    await _require_dataset_roles(
        request,
        access_control,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        dataset_ids=[dataset_id],
        required_role="WRITER" if level == "WRITE" else "READER",
    )
    return tenant_id, None


def _require_historical_mutation_scope(mutation: dict, session: dict) -> None:
    """Bind historical administration to the mutation's immutable session scope."""
    mutation_workspace = mutation.get("workspace_id")
    if (
        str(mutation.get("tenant_id") or "") != str(session["tenant_id"])
        or str(mutation.get("agent_id") or "") != str(session["agent_id"])
        or str(mutation.get("dataset_id") or "")
        not in {str(item) for item in session["dataset_ids"]}
        or (
            mutation_workspace
            and str(mutation_workspace) != str(session["workspace_id"])
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Mutation is outside historical session scope",
        )


def create_v4_router(
    get_dao: Callable[[], MemoryDAO],
    *,
    get_access_control: Callable[[], AccessControl],
    get_extraction_enabled: Callable[[], bool] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/v4", tags=["v4-full-cognitive"])
    # ponytail: serialize document uploads; use per-document locks if throughput requires it.
    document_admission_lock = asyncio.Lock()
    _ = get_extraction_enabled

    @router.post("/catalog/workspaces", status_code=201)
    async def create_workspace(
        request: Request,
        payload: V4WorkspaceRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[""],
            required_role="OWNER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.create_v4_workspace(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                tenant_name=payload.tenant_name,
                workspace_name=payload.workspace_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/catalog/workspaces")
    async def list_workspaces(
        tenant_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        workspaces = await dao.list_v4_workspaces(tenant_id=tenant_id)
        visible = []
        for workspace in workspaces:
            try:
                await _require_dataset_roles(
                    request,
                    access_control,
                    tenant_id=tenant_id,
                    workspace_id=str(workspace["workspace_id"]),
                    dataset_ids=[""],
                    required_role="READER",
                )
            except HTTPException:
                continue
            visible.append(workspace)
        return {"workspaces": visible}

    @router.post("/catalog/datasets", status_code=201)
    async def create_dataset(
        request: Request,
        payload: V4DatasetRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="OWNER",
        )
        await _require_mutation_admission(dao)
        try:
            created = await dao.ensure_v4_catalog_scope(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                dataset_id=payload.dataset_id,
                tenant_name=payload.tenant_name,
                workspace_name=payload.workspace_name,
                dataset_name=payload.dataset_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        if created is True:
            creator_principal = _active_principal(request).principal_id
            for permission in ("PURGE", "ROLLBACK"):
                await access_control.grant_dataset_permission(
                    creator_principal,
                    tenant_id=payload.tenant_id,
                    dataset_id=payload.dataset_id,
                    permission=permission,
                )
        return payload.model_dump()

    @router.get("/catalog/datasets")
    async def list_datasets(
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        try:
            datasets = await dao.list_v4_datasets(
                tenant_id=tenant_id, workspace_id=workspace_id
            )
        except CatalogIdentityNotFoundError:
            return {"datasets": []}
        visible = []
        for dataset in datasets:
            try:
                await _require_dataset_roles(
                    request,
                    access_control,
                    tenant_id=tenant_id,
                    workspace_id=workspace_id,
                    dataset_ids=[str(dataset["dataset_id"])],
                    required_role="READER",
                )
            except HTTPException:
                continue
            visible.append(dataset)
        return {"datasets": visible}

    @router.patch("/catalog/datasets/{dataset_id}")
    async def rename_dataset(
        dataset_id: PublicIdentifier,
        request: Request,
        payload: V4DatasetRenameRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[dataset_id],
            required_role="OWNER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.rename_v4_dataset(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                dataset_id=dataset_id,
                name=payload.name,
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.delete("/catalog/datasets/{dataset_id}", status_code=202)
    async def delete_dataset(
        dataset_id: PublicIdentifier,
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        principal = _active_principal(request)
        is_owner = await access_control.check_scope_role(
            str(principal.principal_id),
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_id=dataset_id,
            required_role="OWNER",
        )
        has_purge = await access_control.check_dataset_permission(
            str(principal.principal_id),
            tenant_id=tenant_id,
            dataset_id=dataset_id,
            permission="PURGE",
        )
        if not (is_owner or has_purge):
            raise HTTPException(
                status_code=403,
                detail="OWNER role or PURGE permission required",
            )
        await _require_mutation_admission(dao)
        try:
            result = await dao.delete_v4_dataset(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                acting_principal_id=str(principal.principal_id),
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PurgeRetryPendingError as exc:
            raise HTTPException(
                status_code=503,
                detail="dataset_delete_pending",
                headers={"Retry-After": "5"},
            ) from exc
        if result.get("state") == "DELETED":
            result["grants_revoked"] = await access_control.purge_dataset_grants(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
            )
        return result

    @router.patch("/documents/{document_id}")
    async def rename_document(
        document_id: SourceIdentifier,
        request: Request,
        payload: V4DocumentRenameRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="WRITER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.rename_v4_document(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                dataset_id=payload.dataset_id,
                document_id=document_id,
                title=payload.title,
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/catalog/documents", status_code=201)
    async def create_document(
        request: Request,
        payload: V4DocumentRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="WRITER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.create_v4_document(
                tenant_id=payload.tenant_id,
                dataset_id=payload.dataset_id,
                document_id=payload.document_id,
                title=payload.title,
                external_ref=payload.external_ref,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/catalog/documents")
    async def list_documents(
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="READER",
        )
        try:
            documents = await dao.list_v4_documents(
                tenant_id=tenant_id, dataset_id=dataset_id
            )
        except CatalogIdentityNotFoundError:
            return {"documents": []}
        return {"documents": documents}

    @router.post("/catalog/revisions", status_code=201)
    async def create_revision(
        request: Request,
        payload: V4RevisionRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="WRITER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.create_v4_revision(
                tenant_id=payload.tenant_id,
                dataset_id=payload.dataset_id,
                document_id=payload.document_id,
                revision_id=payload.revision_id,
                revision_number=payload.revision_number,
                content_hash=payload.content_sha256,
                supersedes_revision_id=payload.supersedes_revision_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/catalog/revisions")
    async def list_revisions(
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        document_id: SourceIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="READER",
        )
        try:
            return {
                "revisions": await dao.list_v4_revisions(
                    tenant_id=tenant_id,
                    dataset_id=dataset_id,
                    document_id=document_id,
                )
            }
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/catalog/source-chunks", status_code=201)
    async def create_source_chunk(
        request: Request,
        payload: V4SourceChunkRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="WRITER",
        )
        await _require_mutation_admission(dao)
        try:
            return await dao.create_v4_source_chunk(
                tenant_id=payload.tenant_id,
                dataset_id=payload.dataset_id,
                document_id=payload.document_id,
                revision_id=payload.revision_id,
                chunk_id=payload.chunk_id,
                title=payload.title,
                content_payload=payload.content,
                source_ref=payload.source_ref,
                revision_number=payload.revision_number,
                chunk_ordinal=payload.chunk_ordinal,
                finalize_revision=payload.finalize_revision,
                external_ref=payload.external_ref,
                supersedes_revision_id=payload.supersedes_revision_id,
            )
        except ValueError as exc:
            msg = str(exc)
            if any(
                term in msg
                for term in (
                    "collides",
                    "finalized",
                    "immutable",
                    "superseded",
                    "belong",
                    "purged",
                    "deleting",
                    "deleted",
                )
            ):
                raise HTTPException(status_code=409, detail=msg) from exc
            raise HTTPException(status_code=422, detail=msg) from exc

    @router.delete("/catalog/documents/{document_id}", status_code=202)
    async def purge_document(
        document_id: SourceIdentifier,
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="OWNER",
        )
        principal = _active_principal(request)
        if not await access_control.check_dataset_permission(
            principal.principal_id,
            tenant_id=tenant_id,
            dataset_id=dataset_id,
            permission="PURGE",
        ):
            raise HTTPException(status_code=403, detail="PURGE permission required")
        await _require_mutation_admission(dao)
        try:
            return await dao.purge_v4_document(
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_id=document_id,
                acting_principal_id=str(principal.principal_id),
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PurgeRetryPendingError as exc:
            raise HTTPException(
                status_code=503,
                detail="purge_cleanup_pending",
                headers={"Retry-After": "5"},
            ) from exc

    @router.post("/sessions/start", status_code=201)
    async def start_session(
        request: Request,
        payload: V4SessionStartRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        principal = _active_principal(request)
        if not await access_control.check_principal_permission(
            principal.principal_id, payload.agent_id, "SESSION_CREATE"
        ):
            raise HTTPException(
                status_code=403, detail="Principal lacks SESSION_CREATE permission"
            )
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=payload.dataset_ids,
            required_role="WRITER",
        )
        await _require_mutation_admission(dao)
        try:
            session = await dao.create_v4_session(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                dataset_ids=payload.dataset_ids,
                agent_id=payload.agent_id,
                principal_id=principal.principal_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        session_id = str(session["session_id"])
        await access_control.grant_access(payload.agent_id, session_id, "WRITE")
        await access_control.grant_principal_session_access(
            principal.principal_id, payload.agent_id, session_id, "WRITE"
        )
        return {"status": "started", **session}

    @router.get("/capability", status_code=200)
    async def get_capability(
        dao: MemoryDAO = Depends(get_dao),
    ) -> V4CapabilityResponse:
        """Return bounded capability truth without implying planned behaviour."""
        vector_available = getattr(
            getattr(dao, "_vec", None),
            "semantic_operational",
            getattr(getattr(dao, "_vec", None), "semantic_runtime_available", False),
        )
        vector_contract_available = True
        if callable(getattr(type(dao), "vector_consumer_status", None)):
            vector_consumer = await dao.vector_consumer_status()
            vector_contract_available = (
                vector_consumer.get("compatible_registry_artifacts", 0) > 0
            )
        canonical_writes_available = dao.canonical_v4_writes_enabled is not False
        capabilities = V4CapabilityFlags(
            projection_outbox=canonical_writes_available,
            idempotent_ingestion=canonical_writes_available,
            durable_rebuild=config.v4_rebuild_enabled,
            vector_retrieval=(
                vector_available and vector_contract_available
                if isinstance(vector_available, bool)
                else False
            ),
            graph_projection=False,
            graph_neighbor_retrieval=False,
        )
        val_cap = V4ValidationCapability(
            mode=0,
            policy="deterministic_only",
            llm_validation_enabled=False,
            validator_count=0,
        )

        return V4CapabilityResponse(
            features=[
                name for name, enabled in capabilities.model_dump().items() if enabled
            ],
            capabilities=capabilities,
            validation=val_cap,
        )

    async def submit_rebuild_operation(
        request: Request,
        idempotency_key: str,
        dao: MemoryDAO,
        access_control: AccessControl,
    ) -> V4OperationResponse:
        principal = await _require_control_admin(request, access_control)
        if (
            not idempotency_key
            or idempotency_key.strip() != idempotency_key
            or len(idempotency_key) > 128
            or any(ord(char) < 32 for char in idempotency_key)
        ):
            raise HTTPException(status_code=422, detail="Idempotency-Key is invalid")
        if not config.v4_rebuild_enabled:
            raise HTTPException(status_code=501, detail="Durable rebuild is disabled")
        payload_hash = hashlib.sha256(
            b'{"kind":"projection","scope":"storage_root","version":1}'
        ).hexdigest()
        try:
            operation = await dao.operations.submit(
                requested_by_principal_id=str(principal.principal_id),
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
            )
        except OperationIdempotencyConflictError as exc:
            raise HTTPException(
                status_code=409, detail="Idempotency key conflicts with request"
            ) from exc
        except OperationActiveConflictError as exc:
            raise HTTPException(
                status_code=409, detail="A projection rebuild is already active"
            ) from exc
        return _public_operation(operation)

    @router.post("/admin/reclaim", status_code=200)
    async def reclaim_storage(
        request: Request,
        payload: V4ReclaimRequest | None = None,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_reclaim_owner(
            request,
            dao,
            access_control,
            tenant_id=payload.tenant_id if payload is not None else None,
        )
        return await dao.reclaim_storage()

    @router.post(
        "/operations/rebuild",
        response_model=V4OperationResponse,
        status_code=202,
    )
    async def create_rebuild_operation(
        request: Request,
        idempotency_key: str = Header(
            ...,
            alias="Idempotency-Key",
            min_length=1,
            max_length=128,
        ),
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4OperationResponse:
        return await submit_rebuild_operation(
            request, idempotency_key, dao, access_control
        )

    @router.get(
        "/operations/{operation_id}",
        response_model=V4OperationResponse,
        status_code=200,
    )
    async def get_rebuild_operation(
        operation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4OperationResponse:
        await _require_control_admin(request, access_control, hide_existence=True)
        operation = await dao.operations.get(operation_id)
        if operation is None:
            raise HTTPException(status_code=404, detail="Operation not found")
        return _public_operation(operation)

    @router.post(
        "/operations/{operation_id}/cancel",
        response_model=V4OperationResponse,
        status_code=200,
    )
    async def cancel_rebuild_operation(
        operation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4OperationResponse:
        await _require_control_admin(request, access_control, hide_existence=True)
        try:
            operation = await dao.operations.cancel(operation_id)
        except OperationNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Operation not found") from exc
        except OperationStateError as exc:
            raise HTTPException(
                status_code=409, detail="Operation cannot be cancelled"
            ) from exc
        return _public_operation(operation)

    @router.post(
        "/operations/{operation_id}/retry",
        response_model=V4OperationResponse,
        status_code=202,
    )
    async def retry_rebuild_operation(
        operation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4OperationResponse:
        await _require_control_admin(request, access_control, hide_existence=True)
        if not config.v4_rebuild_enabled:
            raise HTTPException(status_code=501, detail="Durable rebuild is disabled")
        try:
            operation = await dao.operations.retry(operation_id)
        except OperationNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Operation not found") from exc
        except OperationStateError as exc:
            raise HTTPException(
                status_code=409, detail="Operation cannot be retried"
            ) from exc
        return _public_operation(operation)

    @router.post(
        "/rebuild",
        response_model=V4OperationResponse,
        status_code=202,
        deprecated=True,
    )
    async def rebuild_index(
        request: Request,
        tenant_id: PublicIdentifier | None = None,
        workspace_id: PublicIdentifier | None = None,
        dataset_id: PublicIdentifier | None = None,
        idempotency_key: str = Header(
            ...,
            alias="Idempotency-Key",
            min_length=1,
            max_length=128,
        ),
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4OperationResponse:
        await _require_control_admin(request, access_control)
        if tenant_id is not None or workspace_id is not None or dataset_id is not None:
            raise HTTPException(
                status_code=409,
                detail="Scoped projection rebuild is not supported",
            )
        return await submit_rebuild_operation(
            request, idempotency_key, dao, access_control
        )

    @router.post("/memory/insert", status_code=202, name="insert_memory")
    async def insert_memory_request(
        request: Request,
        payload: V4MemoryInsertRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        return await insert_memory(request, payload, dao, access_control)

    async def _admit_chunk(
        dao: MemoryDAO,
        *,
        tenant_id: str,
        workspace_id: str,
        dataset_id: str,
        agent_id: str,
        session_id: str,
        document_id: str,
        revision_id: str,
        chunk_id: str,
        title: str,
        content: str,
        source_ref: str,
        evidence_span: str,
        revision_number: int,
        chunk_ordinal: int,
        supersedes_revision_id: str | None,
        metadata: dict[str, Any],
        legal_identity: dict[str, Any] | None,
        idempotency_key: str | None,
        payload_hash: str | None,
        finalize_revision: bool,
        document_chunk: bool = False,
        char_start: int | None = None,
        char_end: int | None = None,
    ) -> dict:
        await _require_mutation_admission(dao, require_projection_consumer=True)
        embedding_identity = configured_embedding_identity()
        try:
            admission = await dao.admit_v4_memory(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_id=dataset_id,
                agent_id=agent_id,
                session_id=session_id,
                document_id=document_id,
                revision_id=revision_id,
                chunk_id=chunk_id,
                title=title,
                content_payload=content,
                source_ref=source_ref,
                evidence_span=evidence_span,
                revision_number=revision_number,
                chunk_ordinal=chunk_ordinal,
                supersedes_revision_id=supersedes_revision_id,
                metadata=metadata,
                document_chunk=document_chunk,
                legal_identity=legal_identity,
                embedding_provider=embedding_identity.provider,
                embedding_model=embedding_identity.model,
                embedding_version=embedding_identity.version,
                embedding_dimension=embedding_identity.dimension,
                embedding_space_id=embedding_identity.embedding_space_id,
                embedding_model_revision=embedding_identity.model_revision,
                embedding_normalized=embedding_identity.normalized,
                policy=config.queue_admission_policy,
                validation_mode=0,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash if idempotency_key else None,
                finalize_revision=finalize_revision,
                char_start=char_start,
                char_end=char_end,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except QueueRecordTooLargeError:
            raise HTTPException(status_code=413, detail="queue_record_too_large")
        except QueueOverCapacityError:
            raise HTTPException(
                status_code=503,
                detail="queue_over_capacity",
                headers={"Retry-After": str(config.queue_retry_after_seconds)},
            )
        except QueueUnavailableError:
            raise HTTPException(status_code=503, detail="queue_unavailable")
        if admission["outcome"] == "IN_PROGRESS":
            raise HTTPException(
                status_code=409, detail="idempotency_key is in progress"
            )
        response = dict(admission["response"])
        if admission["outcome"] == "DUPLICATE":
            response["duplicate"] = True
        return response

    async def insert_memory(
        request: Request,
        payload: V4MemoryInsertRequest,
        dao: MemoryDAO,
        access_control: AccessControl,
        *,
        document_chunk: bool = False,
    ) -> dict:
        session = await _authorized_v4_session(
            request,
            dao,
            access_control,
            payload.session_id,
            level="WRITE",
        )
        if payload.dataset_id not in session["dataset_ids"]:
            raise HTTPException(
                status_code=403, detail="Dataset is outside session scope"
            )
        payload_hash = hashlib.sha256(
            payload.model_dump_json(exclude={"session_id", "idempotency_key"}).encode()
        ).hexdigest()
        return await _admit_chunk(
            dao,
            tenant_id=str(session["tenant_id"]),
            workspace_id=str(session["workspace_id"]),
            dataset_id=payload.dataset_id,
            agent_id=str(session["agent_id"]),
            session_id=payload.session_id,
            document_id=payload.document_id,
            revision_id=payload.revision_id,
            chunk_id=payload.chunk_id,
            title=payload.title,
            content=payload.content,
            source_ref=payload.source_ref,
            evidence_span=payload.evidence_span,
            revision_number=payload.revision_number,
            chunk_ordinal=payload.chunk_ordinal,
            supersedes_revision_id=payload.supersedes_revision_id,
            metadata=payload.metadata,
            legal_identity=(
                payload.legal_identity.model_dump(exclude_none=True)
                if payload.legal_identity is not None
                else None
            ),
            idempotency_key=payload.idempotency_key,
            payload_hash=payload_hash if payload.idempotency_key else None,
            finalize_revision=payload.finalize_revision,
            document_chunk=document_chunk,
        )

    async def _validate_document_payload(payload: Any) -> V4DocumentIngestRequest:
        # Defer, rather than omit, the same model validation. The annotation
        # retains its public schema; no payload is used before validation.
        try:
            return await asyncio.to_thread(
                V4DocumentIngestRequest.model_validate, payload
            )
        except ValidationError as exc:
            errors = exc.errors()
            for error in errors:
                error["loc"] = ("body", *error["loc"])
            raise RequestValidationError(errors) from exc
    async def _resolve_document_scope(
        request: Request,
        payload: V4DocumentFields,
        dao: MemoryDAO,
        access_control: AccessControl,
    ) -> tuple[str, str, str, list[str], str]:
        return await _resolve_v4_scope(
            request,
            dao,
            access_control,
            session_id=payload.session_id,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            agent_id=payload.agent_id,
            dataset_ids=[payload.dataset_id],
            level="WRITE",
        )

    @router.post("/documents", response_model=V4DocumentIngestResponse, status_code=202)
    async def ingest_document(
        request: Request,
        payload: Annotated[
            V4DocumentIngestRequest, WrapValidator(lambda value, _handler: value)
        ],
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        payload = await _validate_document_payload(payload)
        resolved_scope = await _resolve_document_scope(
            request, payload, dao, access_control
        )
        return await _ingest_document(request, payload, dao, resolved_scope)

    @router.post(
        "/documents/upload",
        response_model=V4DocumentIngestResponse,
        status_code=202,
        responses={
            413: {"description": "File or extracted text exceeds its size limit"},
            422: {"description": "Invalid fields or unsupported document"},
        },
        openapi_extra=_upload_openapi(),
    )
    async def upload_document(
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        """Upload a file and admit its extracted text as a document revision."""
        _active_principal(request)
        content_type = request.headers.get("content-type", "").partition(";")[0]
        if content_type.strip().lower() != "multipart/form-data":
            raise HTTPException(422, "A multipart/form-data upload is required.")
        try:
            form = await MultiPartParser(
                request.headers,
                _bounded_upload_stream(request),
                max_files=1,
                max_fields=len(V4DocumentUploadFields.model_fields),
                max_part_size=16 * 1024,
            ).parse()
        except (MultiPartException, MultipartParseError) as exc:
            raise HTTPException(422, "The multipart upload could not be read.") from exc
        try:
            if len(form.multi_items()) != len(form):
                raise HTTPException(422, "Upload fields must not be repeated.")
            fields = dict(form)
            file = fields.pop("file", None)
            if not isinstance(file, UploadFile) or not file.filename:
                raise HTTPException(422, "A file is required.")
            if file.size is not None and file.size > MAX_FILE_BYTES:
                raise HTTPException(413, "file exceeds 50 MB")
            original_max_bytes = int(config.original_max_mb) * 1024 * 1024
            if (
                config.keep_originals
                and file.size is not None
                and file.size > original_max_bytes
            ):
                raise HTTPException(
                    413,
                    f"file exceeds original size limit ({config.original_max_mb} MB)",
                )
            if fields.keys() - V4DocumentUploadFields.model_fields.keys():
                raise HTTPException(422, "Unknown upload field.")
            try:
                upload = V4DocumentUploadFields.model_validate(fields)
            except ValidationError as exc:
                errors = exc.errors()
                for error in errors:
                    error["loc"] = ("body", *error["loc"])
                raise RequestValidationError(errors) from exc
            metadata = {}
            if upload.metadata is not None:
                try:
                    metadata = json.loads(upload.metadata)
                except (ValueError, RecursionError) as exc:
                    raise HTTPException(422, "metadata must be a JSON object.") from exc
                if not isinstance(metadata, dict):
                    raise HTTPException(422, "metadata must be a JSON object.")
            for field in ("valid_from", "valid_to"):
                value = getattr(upload, field)
                if value is not None:
                    if field in metadata:
                        raise HTTPException(
                            422, f"Provide {field} once, as a form field or in metadata."
                        )
                    metadata[field] = value
            resolved_scope = await _resolve_document_scope(
                request, upload, dao, access_control
            )
            await _require_mutation_admission(dao, require_projection_consumer=True)
            try:
                content, locations, file_metadata = await asyncio.to_thread(
                    extract_document_file_with_metadata, file.file, file.filename
                )
            except DocumentTextTooLargeError as exc:
                raise HTTPException(
                    413, "document exceeds 5,000,000 UTF-8 bytes"
                ) from exc
            except DocumentFileError as exc:
                raise HTTPException(422, str(exc)) from exc
            if file_metadata:
                metadata = {**metadata, **file_metadata}
            payload = await _validate_document_payload(
                {
                    **upload.model_dump(exclude={"metadata", "valid_from", "valid_to"}),
                    "metadata": metadata,
                    "content": content,
                }
            )
            original_upload: tuple[BinaryIO, str, str, int] | None = None
            if config.keep_originals:
                safe_name = sanitize_upload_filename(file.filename)
                original_upload = (
                    file.file,
                    safe_name,
                    content_type_for_filename(safe_name),
                    original_max_bytes,
                )
            return await _ingest_document(
                request,
                payload,
                dao,
                resolved_scope,
                locations,
                default_external_ref=payload.source_ref,
                file_metadata=file_metadata,
                original_upload=original_upload,
            )
        finally:
            await form.close()

    async def _ingest_document(
        request: Request,
        payload: V4DocumentIngestRequest,
        dao: MemoryDAO,
        resolved_scope: tuple[str, str, str, list[str], str],
        source_locations: DocumentLocations | None = None,
        *,
        default_external_ref: str | None = None,
        file_metadata: dict[str, int] | None = None,
        original_upload: tuple[BinaryIO, str, str, int] | None = None,
    ) -> dict:
        tenant_id, workspace_id, agent_id, _datasets, effective_session_id = resolved_scope
        await _require_mutation_admission(dao, require_projection_consumer=True)
        content_hash = hashlib.sha256(payload.content.encode("utf-8")).hexdigest()
        revision_id = (
            "rev-"
            + hashlib.sha256(
                (payload.document_id + "\n" + content_hash).encode("utf-8")
            ).hexdigest()[:32]
        )
        scope = {
            "tenant_id": tenant_id,
            "dataset_id": payload.dataset_id,
        }
        configured_plan = config.chunking
        new_valid_from = str(payload.metadata.get("valid_from") or "")
        async with document_admission_lock:
            try:
                document = await dao.create_v4_document(
                    **scope,
                    document_id=payload.document_id,
                    title=payload.title,
                    default_external_ref=default_external_ref,
                )
                if document["status"] == "PURGED":
                    raise ValueError("document is purged")
                revisions = await dao.list_v4_revisions(
                    **scope,
                    document_id=payload.document_id,
                    include_chunking_plan=True,
                    include_temporal=True,
                )
                revision = next(
                    (r for r in revisions if r["revision_id"] == revision_id), None
                )
                if revision is None:
                    live_revisions = [
                        r
                        for r in revisions
                        if r["status"] in {"ACTIVE", "SUPERSEDED", "PENDING"}
                    ]
                    dated_revisions = [
                        (r, str(r.get("valid_from") or ""))
                        for r in live_revisions
                        if r.get("valid_from")
                    ]
                    if dated_revisions and not new_valid_from:
                        raise HTTPException(
                            status_code=422,
                            detail="valid_from is required for a document that already has dated revisions",
                        )
                    new_vf_dt = (
                        _parse_iso8601_temporal(new_valid_from).astimezone(timezone.utc)
                        if new_valid_from
                        else None
                    )
                    if new_vf_dt is not None and dated_revisions:
                        for existing_rev, existing_vf in dated_revisions:
                            try:
                                existing_dt = _parse_iso8601_temporal(
                                    existing_vf
                                ).astimezone(timezone.utc)
                            except ValueError:
                                continue
                            if existing_dt == new_vf_dt:
                                raise ValueError(
                                    f"revision {existing_rev['revision_number']} "
                                    f"already has valid_from {new_valid_from}"
                                )
                    active = next(
                        (r for r in revisions if r["status"] == "ACTIVE"), None
                    )
                    supersedes_id: str | None = None
                    if active is not None:
                        active_vf = str(active.get("valid_from") or "")
                        active_vf_dt = None
                        if active_vf:
                            try:
                                active_vf_dt = _parse_iso8601_temporal(
                                    active_vf
                                ).astimezone(timezone.utc)
                            except ValueError:
                                active_vf_dt = None
                        if (
                            new_vf_dt is not None
                            and active_vf_dt is not None
                            and new_vf_dt < active_vf_dt
                        ):
                            # D87 history revision: inserted behind the ACTIVE head;
                            # supersedes_revision_id stays None so ACTIVE does not move.
                            supersedes_id = None
                        else:
                            supersedes_id = active["revision_id"]
                    stored_original = None
                    orig_filename: str | None = None
                    orig_content_type: str | None = None
                    if original_upload is not None:
                        orig_stream, orig_filename, orig_content_type, orig_max_bytes = (
                            original_upload
                        )
                        async with dao.original_blob_lock:
                            try:
                                stored_original = await asyncio.to_thread(
                                    store_original_stream,
                                    dao.storage_root,
                                    orig_stream,
                                    max_bytes=orig_max_bytes,
                                )
                            except OriginalTooLargeError as exc:
                                raise HTTPException(
                                    413,
                                    f"file exceeds original size limit ({config.original_max_mb} MB)",
                                ) from exc
                            try:
                                revision = await dao.create_v4_revision(
                                    **scope,
                                    document_id=payload.document_id,
                                    revision_id=revision_id,
                                    revision_number=max(
                                        (r["revision_number"] for r in revisions), default=0
                                    )
                                    + 1,
                                    content_hash=content_hash,
                                    supersedes_revision_id=supersedes_id,
                                    chunking_plan=configured_plan,
                                    source_locations=source_locations,
                                    original_sha256=stored_original.sha256,
                                    original_filename=orig_filename,
                                    original_content_type=orig_content_type,
                                    original_size_bytes=stored_original.size_bytes,
                                )
                            except Exception:
                                if not stored_original.deduplicated:
                                    delete_original(
                                        dao.storage_root, stored_original.sha256
                                    )
                                raise
                    else:
                        revision = await dao.create_v4_revision(
                            tenant_id=tenant_id,
                            dataset_id=payload.dataset_id,
                            document_id=payload.document_id,
                            revision_id=revision_id,
                            revision_number=max(
                                (r["revision_number"] for r in revisions), default=0
                            )
                            + 1,
                            content_hash=content_hash,
                            supersedes_revision_id=supersedes_id,
                            chunking_plan=configured_plan,
                            source_locations=source_locations,
                        )
                elif revision["status"] == "PENDING":
                    existing_pending_vf = str(revision.get("valid_from") or "")
                    if existing_pending_vf and existing_pending_vf != new_valid_from:
                        raise ValueError(
                            "admitted chunks for this pending revision already have a different valid_from"
                        )
                if revision["status"] not in {"ACTIVE", "PENDING"}:
                    raise ValueError(
                        f"content equals revision {revision['revision_number']} "
                        f"({revision['status']}); restoring an earlier revision "
                        "is not supported in v0.9. Add it under a new document_id "
                        "to store it again."
                    )
                admitted = await dao.list_v4_revision_mutations(
                    **scope, revision_id=revision_id
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if revision["status"] == "ACTIVE":
                active_resp: dict[str, Any] = {
                    "document_id": payload.document_id,
                    "revision_id": revision_id,
                    "revision_number": revision["revision_number"],
                    "chunk_count": len(admitted),
                    "mutation_ids": [admitted[i] for i in sorted(admitted)],
                    "duplicate": True,
                }
                if file_metadata:
                    active_resp.update(file_metadata)
                return active_resp
            stored_plan = revision.get("chunking_plan")
            chunking_plan = stored_plan or configured_plan
            legal_plan = chunking_plan == "auto"
            chunk_text = chunk_legal_document if legal_plan else chunk_document
            boundaries = list(
                document_chunk_boundaries(revision.get("source_locations") or [])
            )

            def chunk_revision() -> list[str]:
                if not boundaries:
                    return chunk_text(payload.content)
                return [
                    part
                    for start, end in pairwise([0, *boundaries])
                    for part in chunk_text(payload.content[start:end])
                ]

            chunks = await asyncio.to_thread(chunk_revision)
            for ordinal, mutation_id in admitted.items():
                mutation = await dao.get_projection_mutation(mutation_id)
                if mutation is None:
                    raise HTTPException(409, "admitted chunk is unavailable")
                if ordinal >= len(chunks) or chunks[ordinal] != mutation["content_payload"]:
                    raise HTTPException(
                        409,
                        "admitted chunks do not match a supported chunking plan. "
                        "Retry with the MESA_CHUNKING value used when this revision was "
                        "first added, or add the content under a new document_id.",
                    )
            if stored_plan is None:
                try:
                    await dao.record_v4_revision_chunking_plan(
                        **scope, revision_id=revision_id, chunking_plan=chunking_plan
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            identities: list[dict[str, str] | None] = [None] * len(chunks)
            if config.legal_rules_enabled and legal_plan:
                headings = list(_ARTICLE_HEADING.finditer(payload.content))
                header = re.search(
                    r"\bKanun(?:un)?\s+(?:Numarası\s*:|No\.?\s*:?)\s*([0-9]{3,5})\b",
                    payload.content[:3000],
                    re.IGNORECASE,
                )
                law_number = str(
                    payload.metadata.get("law_number") or (header[1] if header else "")
                )
                if (
                    re.fullmatch(r"[0-9]{3,5}", law_number)
                    and len(headings) >= 3
                    and not _CASE_LAW_PREAMBLE.search(
                        payload.content[: headings[0].start()]
                    )
                ):
                    heading_index = -1
                    offset = 0
                    for ordinal, chunk in enumerate(chunks):
                        while (
                            heading_index + 1 < len(headings)
                            and headings[heading_index + 1].start() <= offset
                        ):
                            heading_index += 1
                        if heading_index >= 0:
                            # Special/range/suffixed articles have no ordinary article identity.
                            ordinary = re.fullmatch(
                                r"\s*MADDE\s+([0-9]+)\s*[-–—−:]",
                                headings[heading_index][0],
                                re.IGNORECASE,
                            )
                            if ordinary:
                                identities[ordinal] = {
                                    "law_id": law_number,
                                    "article_id": ordinary[1],
                                }
                        offset += len(chunk)
            duplicate = len(admitted) == len(chunks)
            chunk_spans: list[tuple[int, int]] = []
            span_cursor = 0
            for chunk in chunks:
                span_end = span_cursor + len(chunk)
                chunk_spans.append((span_cursor, span_end))
                span_cursor = span_end
            for ordinal, chunk in enumerate(chunks):
                if ordinal in admitted:
                    continue
                chunk_id = f"{revision_id}-c{ordinal:05d}"
                char_start, char_end = chunk_spans[ordinal]
                chunk_legal = (
                    V4LegalIdentityRequest.model_validate(identities[ordinal]).model_dump(
                        exclude_none=True
                    )
                    if identities[ordinal] is not None
                    else None
                )
                chunk_hash = hashlib.sha256(
                    json.dumps(
                        {
                            "dataset_id": payload.dataset_id,
                            "document_id": payload.document_id,
                            "revision_id": revision_id,
                            "chunk_id": chunk_id,
                            "title": payload.title,
                            "source_ref": payload.source_ref,
                            "content": chunk,
                            "evidence_span": "",
                            "revision_number": revision["revision_number"],
                            "chunk_ordinal": ordinal,
                            "finalize_revision": ordinal == len(chunks) - 1,
                            "supersedes_revision_id": revision["supersedes_revision_id"],
                            "metadata": payload.metadata,
                            "legal_identity": chunk_legal,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                capacity_deadline = asyncio.get_running_loop().time() + 5.0
                while True:
                    try:
                        response = await _admit_chunk(
                            dao,
                            tenant_id=tenant_id,
                            workspace_id=workspace_id,
                            dataset_id=payload.dataset_id,
                            agent_id=agent_id,
                            session_id=effective_session_id,
                            document_id=payload.document_id,
                            revision_id=revision_id,
                            chunk_id=chunk_id,
                            title=payload.title,
                            content=chunk,
                            source_ref=payload.source_ref,
                            evidence_span="",
                            revision_number=revision["revision_number"],
                            chunk_ordinal=ordinal,
                            supersedes_revision_id=revision["supersedes_revision_id"],
                            metadata=payload.metadata,
                            legal_identity=chunk_legal,
                            idempotency_key=chunk_id,
                            payload_hash=chunk_hash,
                            finalize_revision=ordinal == len(chunks) - 1,
                            document_chunk=True,
                            char_start=char_start,
                            char_end=char_end,
                        )
                        break
                    except HTTPException as exc:
                        if (
                            exc.status_code != 503
                            or exc.detail != "queue_over_capacity"
                            or asyncio.get_running_loop().time() >= capacity_deadline
                            or await request.is_disconnected()
                        ):
                            raise
                        # Retain the plan and current ordinal while the durable
                        # consumer makes room. Other errors keep their contract.
                        await asyncio.sleep(0.05)
                admitted[ordinal] = response["mutation_id"]
            ingest_resp: dict[str, Any] = {
                "document_id": payload.document_id,
                "revision_id": revision_id,
                "revision_number": revision["revision_number"],
                "chunk_count": len(chunks),
                "mutation_ids": [admitted[i] for i in range(len(chunks))],
                "duplicate": duplicate,
            }
            if file_metadata:
                ingest_resp.update(file_metadata)
            return ingest_resp

    @router.get(
        "/documents/{document_id}",
        response_model=V4DocumentStatusResponse,
    )
    async def get_document_status(
        document_id: SourceIdentifier,
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="READER",
        )
        try:
            await dao.verify_v4_workspace_datasets(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_ids=[dataset_id],
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            return await dao.get_v4_document_status(
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_id=document_id,
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get(
        "/documents/{document_id}/original",
        response_model=None,
    )
    async def get_document_original(
        document_id: SourceIdentifier,
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        request: Request,
        revision_id: SourceIdentifier | None = None,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> StreamingResponse:
        """Stream the stored original uploaded file bytes for a revision (D127)."""
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="READER",
        )
        try:
            await dao.verify_v4_workspace_datasets(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_ids=[dataset_id],
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            original = await dao.get_v4_document_original(
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_id=document_id,
                revision_id=revision_id,
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        blob_path: Path = original["path"]
        filename = str(original["filename"])
        ascii_fallback = re.sub(r"[^A-Za-z0-9._ -]", "_", filename).strip() or "document"
        disposition = (
            f'attachment; filename="{ascii_fallback}"; '
            f"filename*=UTF-8''{quote(filename, safe='')}"
        )

        def _iter_blob() -> Iterator[bytes]:
            with blob_path.open("rb") as stream:
                while True:
                    chunk = stream.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk

        return StreamingResponse(
            _iter_blob(),
            media_type=str(original["content_type"]),
            headers={
                "Content-Length": str(int(original["size_bytes"])),
                "Content-Disposition": disposition,
                "X-Content-Type-Options": "nosniff",
                "ETag": f'"{original["sha256"]}"',
                "X-MESA-Original-SHA256": str(original["sha256"]),
            },
        )

    @router.get(
        "/documents/{document_id}/text",
        response_model=V4DocumentTextResponse,
    )
    async def get_document_text(
        document_id: SourceIdentifier,
        tenant_id: PublicIdentifier,
        workspace_id: PublicIdentifier,
        dataset_id: PublicIdentifier,
        request: Request,
        revision_id: SourceIdentifier | None = None,
        start: int | None = None,
        end: int | None = None,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        if start is not None and start < 0:
            raise HTTPException(status_code=422, detail="start must be non-negative")
        if end is not None and end < 0:
            raise HTTPException(status_code=422, detail="end must be non-negative")
        if start is not None and end is not None and start > end:
            raise HTTPException(status_code=422, detail="start must not exceed end")
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=[dataset_id],
            required_role="READER",
        )
        try:
            await dao.verify_v4_workspace_datasets(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                dataset_ids=[dataset_id],
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        try:
            return await dao.get_v4_document_text(
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_id=document_id,
                revision_id=revision_id,
                start=start,
                end=end,
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post(
        "/documents/{document_id}/summary",
        response_model=V4DocumentSummaryResponse,
    )
    async def summarize_document(
        document_id: SourceIdentifier,
        payload: V4DocumentSummaryRequest,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict[str, Any]:
        await _require_dataset_roles(
            request,
            access_control,
            tenant_id=payload.tenant_id,
            workspace_id=payload.workspace_id,
            dataset_ids=[payload.dataset_id],
            required_role="READER",
        )
        try:
            await dao.verify_v4_workspace_datasets(
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                dataset_ids=[payload.dataset_id],
            )
        except CatalogIdentityNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

        try:
            adapter = AdapterFactory.get_adapter()
        except LLMNotConfiguredError as exc:
            raise HTTPException(status_code=409, detail="no LLM configured") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        try:
            try:
                doc_text = await dao.get_v4_document_text(
                    tenant_id=payload.tenant_id,
                    dataset_id=payload.dataset_id,
                    document_id=document_id,
                    revision_id=payload.revision_id,
                )
            except CatalogIdentityNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

            try:
                return await summarize_document_text(
                    document_id=str(doc_text["document_id"]),
                    revision_id=str(doc_text["revision_id"]),
                    revision_number=int(doc_text["revision_number"]),
                    status=str(doc_text["status"]),
                    text=str(doc_text["text"]),
                    adapter=adapter,
                    context_token_budget=int(config.context_window_limit),
                    max_output_tokens=int(config.answer_max_tokens),
                )
            except DocumentTooLongToSummarizeError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except LLMResponseError as exc:
                # LLMResponseError is a ValueError; catch it before the 422 branch.
                raise HTTPException(
                    status_code=503,
                    detail=f"LLM provider returned malformed response: {exc}",
                ) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except Exception as exc:
                raise _provider_http_exception(exc) from exc
        finally:
            await _close_adapter(adapter)

    @router.post("/memory/search", response_model=V4SearchResponse)
    async def search_memory(
        request: Request,
        payload: V4SearchRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        tenant_id, _workspace_id, agent_id, datasets, _effective_session_id = (
            await _resolve_v4_scope(
                request,
                dao,
                access_control,
                session_id=payload.session_id,
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                agent_id=payload.agent_id,
                dataset_ids=payload.dataset_ids,
                level="READ",
            )
        )
        try:
            certification_metadata: dict[str, Any] = {}
            principal = _active_principal(request)
            search_kwargs: dict[str, Any] = {
                "tenant_id": tenant_id,
                "agent_id": agent_id,
                "dataset_ids": datasets,
                "query": payload.query,
                "limit": payload.limit,
                "jurisdiction": payload.jurisdiction,
                "valid_at": (
                    payload.valid_at.astimezone(timezone.utc).isoformat()
                    if payload.valid_at
                    else None
                ),
                "valid_from": (
                    payload.valid_from.astimezone(timezone.utc).isoformat()
                    if payload.valid_from
                    else None
                ),
                "valid_to": (
                    payload.valid_to.astimezone(timezone.utc).isoformat()
                    if payload.valid_to
                    else None
                ),
                "request_principal_id": str(principal.principal_id),
                "certification_metadata": certification_metadata,
            }
            if payload.document_ids is not None:
                search_kwargs["document_ids"] = payload.document_ids
            results = await dao.search_v4_memory(**search_kwargs)
        except EmbeddingMigrationRequiredError:
            raise HTTPException(
                status_code=409,
                detail="embedding_migration_required",
            )
        except (
            VectorSearchError,
            EmbeddingUnavailableError,
            EmbeddingGenerationError,
            ExternalProviderForbiddenError,
            EmbeddingIdentityMismatchError,
        ):
            raise HTTPException(
                status_code=503,
                detail="vector_backend_unavailable",
            )
        return {
            "session_id": payload.session_id,
            "dataset_ids": datasets,
            "results": results,
            **certification_metadata,
        }

    @router.post("/ask", response_model=V4AskResponse)
    async def ask_memory(
        request: Request,
        payload: V4AskRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict[str, Any]:
        return await execute_v4_ask(
            request=request,
            payload=payload,
            dao=dao,
            access_control=access_control,
        )

    @router.get("/mutations/{mutation_id}", response_model=V4MutationStatusResponse)
    async def mutation_status(
        mutation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> V4MutationStatusResponse:
        mutation = await dao.get_mutation_summary(mutation_id)
        if mutation is None:
            raise HTTPException(status_code=404, detail="Unknown mutation")
        await _authorize_mutation_access(
            request,
            dao,
            access_control,
            mutation,
            level="READ",
        )
        pipeline = (
            await dao.get_pipeline_run(str(mutation["pipeline_run_id"]))
            if mutation.get("pipeline_run_id")
            else None
        )
        return V4MutationStatusResponse(
            mutation_id=str(mutation["mutation_id"]),
            candidate_id=str(mutation["candidate_id"]),
            state=str(mutation["state"]),
            failure_class=mutation.get("failure_class"),
            rejection_reason=mutation.get("rejection_reason"),
            tier3_audit=mutation.get("tier3_audit"),
            pipeline_run=pipeline,
            artifacts=mutation["artifacts"],
            projections=mutation["projections"],
        )

    @router.post("/mutations/{mutation_id}/rollback", status_code=202)
    async def rollback_mutation(
        mutation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        mutation = await dao.get_mutation_summary(mutation_id)
        if mutation is None:
            raise HTTPException(status_code=404, detail="Unknown mutation")
        tenant_id, session = await _authorize_mutation_access(
            request,
            dao,
            access_control,
            mutation,
            level="WRITE",
            allow_closed=True,
        )
        if session is not None:
            _require_historical_mutation_scope(mutation, session)
        principal = _active_principal(request)
        if not await access_control.check_dataset_permission(
            principal.principal_id,
            tenant_id=tenant_id,
            dataset_id=str(mutation["dataset_id"]),
            permission="ROLLBACK",
        ):
            raise HTTPException(status_code=403, detail="ROLLBACK permission required")
        await _require_mutation_admission(dao)
        try:
            return await dao.request_pipeline_rollback(str(mutation["pipeline_run_id"]))
        except NonHeadRollbackConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail="NON_HEAD_ROLLBACK_CONFLICT",
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/mutations/{mutation_id}/replay", status_code=202)
    async def replay_mutation(
        mutation_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        mutation = await dao.get_mutation_summary(mutation_id)
        if mutation is None:
            raise HTTPException(status_code=404, detail="Unknown mutation")
        tenant_id, session = await _authorize_mutation_access(
            request,
            dao,
            access_control,
            mutation,
            level="WRITE",
            allow_closed=True,
        )
        if session is not None:
            _require_historical_mutation_scope(mutation, session)
        principal = _active_principal(request)
        if not await access_control.check_dataset_permission(
            principal.principal_id,
            tenant_id=tenant_id,
            dataset_id=str(mutation["dataset_id"]),
            permission="ROLLBACK",
        ):
            raise HTTPException(status_code=403, detail="ROLLBACK permission required")
        await _require_mutation_admission(dao)
        try:
            return await dao.replay_pipeline_run(
                str(mutation["pipeline_run_id"]),
                target_mutation_id=mutation_id,
            )
        except NonReplayableMutationConflictError as exc:
            raise HTTPException(status_code=409, detail="NON_REPLAYABLE") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def _build_v4_context(
        *,
        dao: MemoryDAO,
        tenant_id: str,
        workspace_id: str,
        dataset_ids: list[str],
        agent_id: str,
        session_id: str | None,
        query: str,
        token_budget: int,
        jurisdiction: str | None,
        valid_at: datetime | None,
        valid_from: datetime | None,
        valid_to: datetime | None,
        retrieval_mode: Literal["single", "adaptive"],
        expand: Literal["none", "neighbors", "article"],
    ) -> dict[str, Any]:
        adaptive_retriever = None
        planner_adapter = None
        if retrieval_mode == "adaptive":
            planner = None
            try:
                planner_adapter = AdapterFactory.get_adapter()
                planner = BoundedQueryPlanner(planner_adapter)
            except Exception as exc:
                logger.warning(
                    "QUERY_PLANNER_COMPOSITION_UNAVAILABLE | exception_type=%s",
                    type(exc).__name__,
                )
            adaptive_retriever = BoundedAdaptiveQueryRetriever(dao, planner)
        builder = ContextBuilder(dao, adaptive_retriever=adaptive_retriever)
        try:
            ctx = await builder.build_context(
                tenant_id=tenant_id,
                agent_id=agent_id,
                dataset_ids=dataset_ids,
                query=query,
                session_id=session_id,
                token_budget=token_budget,
                jurisdiction=jurisdiction,
                valid_at=(
                    valid_at.astimezone(timezone.utc).isoformat() if valid_at else None
                ),
                valid_from=(
                    valid_from.astimezone(timezone.utc).isoformat()
                    if valid_from
                    else None
                ),
                valid_to=(
                    valid_to.astimezone(timezone.utc).isoformat() if valid_to else None
                ),
                retrieval_mode=retrieval_mode,
                expand=expand,
            )
        except EmbeddingMigrationRequiredError:
            raise HTTPException(
                status_code=409,
                detail="embedding_migration_required",
            )
        except (
            VectorSearchError,
            EmbeddingUnavailableError,
            EmbeddingGenerationError,
            ExternalProviderForbiddenError,
            EmbeddingIdentityMismatchError,
        ):
            raise HTTPException(
                status_code=503,
                detail="vector_backend_unavailable",
            )
        finally:
            if planner_adapter is not None:
                await _close_adapter(planner_adapter)
        mutations = (
            await dao.list_session_mutation_summaries(agent_id, session_id, limit=20)
            if session_id
            else []
        )
        return {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "dataset_ids": dataset_ids,
            "agent_id": agent_id,
            "session_id": session_id,
            "context": ctx["formatted_context"],
            "canonical_memories": ctx["canonical_memories"],
            "estimated_token_count": ctx["estimated_token_count"],
            "context_status": ctx["context_status"],
            "context_diagnostics": ctx["context_diagnostics"],
            "mutations": mutations,
        }

    @router.post("/memory/context", response_model=V4ContextResponse)
    async def get_memory_context(
        request: Request,
        payload: V4ContextRequest,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict[str, Any]:
        tenant_id, workspace_id, agent_id, datasets, effective_session_id = (
            await _resolve_v4_scope(
                request,
                dao,
                access_control,
                session_id=payload.session_id,
                tenant_id=payload.tenant_id,
                workspace_id=payload.workspace_id,
                agent_id=payload.agent_id,
                dataset_ids=payload.dataset_ids,
                level="READ",
            )
        )
        return await _build_v4_context(
            dao=dao,
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            dataset_ids=datasets,
            agent_id=agent_id,
            session_id=effective_session_id or None,
            query=payload.query,
            token_budget=payload.token_budget,
            jurisdiction=payload.jurisdiction,
            valid_at=payload.valid_at,
            valid_from=payload.valid_from,
            valid_to=payload.valid_to,
            retrieval_mode=payload.retrieval_mode,
            expand=payload.expand,
        )

    @router.get("/sessions/{session_id}/context", response_model=V4ContextResponse)
    async def get_context(
        session_id: PublicIdentifier,
        request: Request,
        query: str = "",
        token_budget: int = 2048,
        jurisdiction: str | None = None,
        valid_at: datetime | None = None,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
        retrieval_mode: Literal["single", "adaptive"] = "single",
        expand: Literal["none", "neighbors", "article"] = "none",
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        session = await _authorized_v4_session(
            request, dao, access_control, session_id, level="READ"
        )
        if token_budget <= 0:
            raise HTTPException(
                status_code=422, detail="token_budget must be positive"
            )
        for value in (valid_at, valid_from, valid_to):
            if value is not None and (
                value.tzinfo is None or value.utcoffset() is None
            ):
                raise HTTPException(
                    status_code=422,
                    detail="temporal value must include a timezone offset (e.g. 'Z' or '+00:00')",
                )
        if valid_from and valid_to and valid_from > valid_to:
            raise HTTPException(
                status_code=422, detail="valid_from must not be after valid_to"
            )
        return await _build_v4_context(
            dao=dao,
            tenant_id=str(session["tenant_id"]),
            workspace_id=str(session["workspace_id"]),
            dataset_ids=list(session.get("dataset_ids", [])),
            agent_id=str(session["agent_id"]),
            session_id=session_id,
            query=query,
            token_budget=token_budget,
            jurisdiction=jurisdiction,
            valid_at=valid_at,
            valid_from=valid_from,
            valid_to=valid_to,
            retrieval_mode=retrieval_mode,
            expand=expand,
        )

    @router.post("/sessions/{session_id}/end")
    async def end_session(
        session_id: PublicIdentifier,
        request: Request,
        dao: MemoryDAO = Depends(get_dao),
        access_control: AccessControl = Depends(get_access_control),
    ) -> dict:
        session = await _authorized_v4_session(
            request, dao, access_control, session_id, level="WRITE"
        )
        await _require_mutation_admission(dao)
        finalization = await dao.request_session_finalization(
            str(session["agent_id"]), session_id
        )
        await dao.end_v4_session(session_id)
        return {
            "status": "ended" if finalization["state"] == "COMPLETED" else "pending",
            "session_id": session_id,
            "finalization_id": finalization["finalization_id"],
        }

    return router
