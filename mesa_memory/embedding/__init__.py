"""MESA Canonical Embedding Subsystem."""

from mesa_memory.embedding.service import (
    EMBEDDING_FAILURE_CACHED_REVISION_MISSING,
    EMBEDDING_FAILURE_DEPENDENCY_MISSING,
    EMBEDDING_FAILURE_LOAD_FAILED,
    EmbeddingError,
    EmbeddingGenerationError,
    EmbeddingIdentity,
    EmbeddingLoadFailureReason,
    EmbeddingService,
    EmbeddingUnavailableError,
    ExternalProviderForbiddenError,
    classify_local_embedding_load_error,
    get_embedding_service,
)

__all__ = [
    "EMBEDDING_FAILURE_CACHED_REVISION_MISSING",
    "EMBEDDING_FAILURE_DEPENDENCY_MISSING",
    "EMBEDDING_FAILURE_LOAD_FAILED",
    "EmbeddingError",
    "EmbeddingGenerationError",
    "EmbeddingIdentity",
    "EmbeddingLoadFailureReason",
    "EmbeddingService",
    "EmbeddingUnavailableError",
    "ExternalProviderForbiddenError",
    "classify_local_embedding_load_error",
    "get_embedding_service",
]
