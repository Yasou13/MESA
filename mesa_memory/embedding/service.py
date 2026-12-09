"""Canonical Embedding Service for MESA V4.

Owns:
1. Document and query embedding generation.
2. Embedding-space identity management (truthful identity, no silent cross-family fallback).
3. Fail-closed error semantics on provider / model unavailability.
4. Hard external provider egress fence enforcement.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import math
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Literal, Sequence
from urllib.parse import urlsplit, urlunsplit

from mesa_memory.adapter.endpoints import is_local_endpoint
from mesa_memory.config import (
    NEMOTRON_EMBEDDING_DIMENSION,
    NEMOTRON_EMBEDDING_MODEL,
    NEMOTRON_EMBEDDING_VERSION,
    config,
    configured_embedding_identity,
    uses_nemotron_asymmetric_profile,
)

logger = logging.getLogger("MESA_EmbeddingService")


EmbeddingLoadFailureReason = Literal[
    "dependency_missing",
    "cached_revision_missing",
    "other",
]

EMBEDDING_FAILURE_DEPENDENCY_MISSING: Literal["dependency_missing"] = (
    "dependency_missing"
)
EMBEDDING_FAILURE_CACHED_REVISION_MISSING: Literal["cached_revision_missing"] = (
    "cached_revision_missing"
)
EMBEDDING_FAILURE_LOAD_FAILED: Literal["other"] = "other"

_CACHE_MISS_EXCEPTION_NAMES = frozenset(
    {
        "LocalEntryNotFoundError",
        "RevisionNotFoundError",
        "EntryNotFoundError",
    }
)
_CACHE_MISS_PHRASES = (
    "local_files_only",
    "cached snapshot",
    "cached files",
    "not cached",
    "not found in cache",
    "no cached",
    "cannot find an appropriate cached",
    "offline mode",
)


def classify_local_embedding_load_error(
    exc: BaseException,
) -> EmbeddingLoadFailureReason:
    """Classify a local embedding load failure into a bounded safe category."""
    seen: set[int] = set()
    current: BaseException | None = exc
    hops = 0
    while current is not None and id(current) not in seen and hops < 8:
        seen.add(id(current))
        hops += 1
        if isinstance(current, ImportError):
            return EMBEDDING_FAILURE_DEPENDENCY_MISSING
        if type(current).__name__ in _CACHE_MISS_EXCEPTION_NAMES or isinstance(
            current, FileNotFoundError
        ):
            return EMBEDDING_FAILURE_CACHED_REVISION_MISSING
        if isinstance(current, OSError):
            lowered = str(current).lower()
            if any(phrase in lowered for phrase in _CACHE_MISS_PHRASES):
                return EMBEDDING_FAILURE_CACHED_REVISION_MISSING
        current = current.__cause__ or current.__context__
    return EMBEDDING_FAILURE_LOAD_FAILED


def _safe_model_label(model: str) -> str:
    """Return a log/error-safe model label without exposing local filesystem paths."""
    cleaned = model.strip()
    is_drive_path = (
        len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":"
    )
    if (
        not cleaned
        or cleaned.startswith(("/", "\\", "~", "."))
        or "\\" in cleaned
        or is_drive_path
        or cleaned.count("/") > 1
    ):
        return "<local-path>"
    return cleaned


def _safe_probe_url(url: str) -> str:
    """Strip credentials and query strings from a probe URL before reporting."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "<invalid-url>"
    if not parsed.scheme or not parsed.netloc:
        return url
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port is not None else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class EmbeddingError(RuntimeError):
    """Base exception for all embedding service failures."""


class EmbeddingGenerationError(EmbeddingError):
    """Failed to compute vector embedding."""


class EmbeddingUnavailableError(EmbeddingError):
    """The requested embedding provider or model is unavailable (fail-closed)."""

    def __init__(
        self,
        message: str = "",
        *,
        reason: EmbeddingLoadFailureReason | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason


class ExternalProviderForbiddenError(EmbeddingError):
    """External provider egress is blocked by MESA_EXTERNAL_PROVIDER_ENABLED=false."""


class EmbeddingIdentityMismatchError(EmbeddingError):
    """Vector dimension or space does not match the configured embedding identity."""


class EmbeddingCompositionError(EmbeddingUnavailableError):
    """Configured embedding identity has no supported executable backend."""


# ---------------------------------------------------------------------------
# Truthful Embedding Identity
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EmbeddingIdentity:
    """Truthful, immutable description of the embedding space."""

    provider: str
    model: str
    dimension: int
    version: str = "v1"
    normalized: bool = True
    model_revision: str | None = None
    embedding_space_id: str = field(init=False)

    def __post_init__(self) -> None:
        normalized_revision = (
            self.model_revision.strip()
            if isinstance(self.model_revision, str)
            else None
        ) or None
        object.__setattr__(self, "model_revision", normalized_revision)
        space_id = (
            f"{self.provider.strip()}:{self.model.strip()}:"
            f"{(normalized_revision or self.version).strip()}:{self.dimension}:"
            f"norm={str(self.normalized).lower()}"
        )
        object.__setattr__(self, "embedding_space_id", space_id)

    def as_dict(self) -> dict[str, Any]:
        return {
            "embedding_space_id": self.embedding_space_id,
            "provider": self.provider,
            "model": self.model,
            "dimension": self.dimension,
            "version": self.version,
            "normalized": self.normalized,
            "model_revision": self.model_revision,
        }


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    """Return L2-normalized float list."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm < 1e-12:
        return [0.0] * len(vec)
    return [float(x / norm) for x in vec]


def _deterministic_mock_vector(
    text: str, dimension: int, normalized: bool = True
) -> list[float]:
    """Generate a deterministic pseudo-embedding for testing."""
    h = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [((h[i % len(h)] + i * 31) % 256) / 255.0 - 0.5 for i in range(dimension)]
    if normalized:
        return _l2_normalize(raw)
    return raw


# ---------------------------------------------------------------------------
# Canonical EmbeddingService
# ---------------------------------------------------------------------------
class EmbeddingService:
    """Canonical owner of embedding generation and embedding-space identity."""

    def __init__(
        self,
        *,
        identity: EmbeddingIdentity | None = None,
        provider_fn: Callable[[str], list[float]] | None = None,
        async_provider_fn: Callable[[str], Any] | None = None,
        query_provider_fn: Callable[[str], list[float]] | None = None,
        async_query_provider_fn: Callable[[str], Any] | None = None,
        allow_model_loading: bool = True,
        external_enabled: bool | None = None,
        detect_dimension: bool = False,
    ) -> None:
        if identity is not None:
            self._identity = identity
        else:
            # Build default Round 5 identity
            self._identity = EmbeddingIdentity(
                provider="local",
                model=getattr(
                    config, "local_embedding_model", "BAAI/bge-m3"
                ),
                dimension=getattr(config, "embedding_dimension", 1024),
                version=getattr(config, "embedding_version", "v1"),
                normalized=getattr(config, "embedding_normalized", True),
                model_revision=(
                    getattr(config, "embedding_model_revision", None) or None
                ),
            )

        self._external_enabled = (
            external_enabled
            if external_enabled is not None
            else getattr(config, "external_provider_enabled", False)
        )
        self._allow_model_loading = allow_model_loading
        self._provider_fn = provider_fn
        self._async_provider_fn = async_provider_fn
        self._query_provider_fn = query_provider_fn
        self._async_query_provider_fn = async_query_provider_fn

        self._local_model: Any = None
        self._is_mock = False
        self._operational = False
        self._load_error: Exception | None = None
        self._load_failure_reason: EmbeddingLoadFailureReason | None = None
        self._missing_st_error: ImportError | None = None

        # Validate external provider egress fence
        self._validate_egress_fence()
        if not detect_dimension:
            self._validate_known_identity_contract()

        # Initialize backend if needed
        self._init_backend()
        if detect_dimension:
            self._detect_dimension()
            self._validate_known_identity_contract()

    def _detect_dimension(self) -> None:
        """Probe once before vector storage is opened or an identity is persisted."""
        if self._missing_st_error is not None:
            raise EmbeddingCompositionError(
                'Local embedding support requires: pip install "mesa-memory[ml]"',
                reason=EMBEDDING_FAILURE_DEPENDENCY_MISSING,
            ) from self._missing_st_error
        if self._load_error is not None:
            reason = self._load_failure_reason or EMBEDDING_FAILURE_LOAD_FAILED
            raise EmbeddingUnavailableError(
                f"Cannot detect embedding dimension for {self._identity.provider}:"
                f"{_safe_model_label(self._identity.model)} at local model cache; "
                f"embedding backend is unavailable ({reason})",
                reason=reason,
            ) from self._load_error
        try:
            text = "MESA embedding dimension probe"
            if self._provider_fn is not None:
                vector = self._provider_fn(text)
            elif self._local_model is not None:
                vector = self._local_model.encode(
                    text, normalize_embeddings=self._identity.normalized,
                    show_progress_bar=False,
                )
            elif self._is_mock:
                vector = _deterministic_mock_vector(text, self.dimension)
            else:
                raise EmbeddingUnavailableError(
                    "embedding backend is unavailable",
                    reason=self._load_failure_reason,
                )
            if not len(vector) or not all(math.isfinite(float(x)) for x in vector):
                raise EmbeddingGenerationError("probe returned an empty or nonfinite vector")
            self._identity = replace(self._identity, dimension=len(vector))
            self._operational = True
        except Exception as exc:
            raw_url = (
                _embedding_base_url(self._identity) or "https://api.openai.com/v1"
                if self._identity.provider.lower() in {"ollama", "openai", "openai_compatible"}
                else "local model cache"
            )
            url = (
                _safe_probe_url(raw_url)
                if raw_url != "local model cache"
                else raw_url
            )
            raise EmbeddingUnavailableError(
                f"Cannot detect embedding dimension for {self._identity.provider}:"
                f"{_safe_model_label(self._identity.model)} at {url}; "
                f"embedding probe failed ({type(exc).__name__})",
                reason=self._load_failure_reason,
            ) from exc

    def _validate_egress_fence(self) -> None:
        """Enforce external provider egress fence."""
        _require_permitted_embedding_provider(self._identity, self._external_enabled)

    def _validate_known_identity_contract(self) -> None:
        """Fail closed on known asymmetric model identity misconfiguration."""
        if not uses_nemotron_asymmetric_profile(
            self._identity.provider, self._identity.model
        ):
            return
        if self._identity.dimension != NEMOTRON_EMBEDDING_DIMENSION:
            raise EmbeddingIdentityMismatchError(
                f"{NEMOTRON_EMBEDDING_MODEL} requires configured identity dimension "
                f"{NEMOTRON_EMBEDDING_DIMENSION}; got {self._identity.dimension}"
            )
        if self._identity.version != NEMOTRON_EMBEDDING_VERSION:
            raise EmbeddingIdentityMismatchError(
                f"{NEMOTRON_EMBEDDING_MODEL} requires embedding version "
                f"{NEMOTRON_EMBEDDING_VERSION!r} to fence corrected query/passage "
                "vectors from the legacy embedding space"
            )

    def _record_local_load_failure(
        self,
        exc: Exception,
        *,
        reason: EmbeddingLoadFailureReason,
    ) -> None:
        """Record the first local load failure and emit one bounded diagnostic."""
        self._local_model = None
        self._operational = False
        if self._load_error is not None:
            return
        self._load_error = exc
        self._load_failure_reason = reason
        logger.warning(
            "EMBEDDING_BACKEND_INIT_FAILED | provider=%s model=%s "
            "revision_set=%s reason=%s error_type=%s",
            self._identity.provider,
            _safe_model_label(self._identity.model),
            bool(self._identity.model_revision),
            reason,
            type(exc).__name__,
        )

    def _init_backend(self) -> None:
        """Initialize the local or mock model backend."""
        if any(
            provider is not None
            for provider in (
                self._provider_fn,
                self._async_provider_fn,
                self._query_provider_fn,
                self._async_query_provider_fn,
            )
        ):
            return

        provider = self._identity.provider.lower()

        if provider in ("mock", "deterministic", "test"):
            self._is_mock = True
            self._operational = True
            return

        if provider in ("local", "sentence-transformers", "sentence_transformers"):
            if not self._allow_model_loading:
                logger.info(
                    "Local embedding model loading is disabled by configuration."
                )
                return

            try:
                from sentence_transformers import SentenceTransformer

                # Model acquisition is explicit operator work; canonical
                # runtime loading must never reach out to download a model.
                options: dict[str, Any] = {"local_files_only": True}
                if self._identity.model_revision:
                    options["revision"] = self._identity.model_revision
                self._local_model = SentenceTransformer(
                    self._identity.model, **options
                )
                self._operational = True
            except ImportError as exc:
                self._record_local_load_failure(
                    exc, reason=EMBEDDING_FAILURE_DEPENDENCY_MISSING
                )
                self._missing_st_error = exc
            except Exception as exc:
                # Do NOT silently switch to another model!
                reason = classify_local_embedding_load_error(exc)
                self._record_local_load_failure(exc, reason=reason)

    @property
    def load_failure_reason(self) -> EmbeddingLoadFailureReason | None:
        """Safe classification of the initial local backend load failure, if any."""
        return self._load_failure_reason

    @property
    def load_error(self) -> Exception | None:
        """Original exception from the initial local backend load failure, if any."""
        return self._load_error

    def identity(self) -> EmbeddingIdentity:
        """Return the truthful identity of this embedding service."""
        return self._identity

    @property
    def identity_spec(self) -> EmbeddingIdentity:
        return self._identity

    @property
    def dimension(self) -> int:
        return self._identity.dimension

    @property
    def is_configured(self) -> bool:
        """Return whether an embedding identity/backend was configured."""
        return bool(self._identity.provider.strip())

    @property
    def is_operational(self) -> bool:
        """Return whether this service is operationally ready to generate embeddings."""
        return self._operational

    def _validate_vector_shape(self, vec: Sequence[float]) -> list[float]:
        """Ensure vector conforms to identity dimension and normalization."""
        if len(vec) != self._identity.dimension:
            raise EmbeddingIdentityMismatchError(
                f"Generated vector dimension {len(vec)} does not match "
                f"configured identity dimension {self._identity.dimension}"
            )
        result = [float(x) for x in vec]
        if self._identity.normalized:
            result = _l2_normalize(result)
        return result

    # -----------------------------------------------------------------------
    # Synchronous API
    # -----------------------------------------------------------------------
    def embed_document(self, text: str) -> list[float]:
        """Embed a document synchronously."""
        return self._embed_single_sync(text, self._provider_fn)

    def embed_query(self, text: str) -> list[float]:
        """Embed a search query synchronously."""
        provider_fn = self._query_provider_fn
        if provider_fn is None:
            provider_fn = self._provider_fn
        return self._embed_single_sync(text, provider_fn)

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts synchronously."""
        if not texts:
            return []

        if self._is_mock:
            self._operational = True
            return [
                _deterministic_mock_vector(
                    t, self._identity.dimension, self._identity.normalized
                )
                for t in texts
            ]

        if self._provider_fn is not None:
            try:
                result = [
                    self._validate_vector_shape(self._provider_fn(t)) for t in texts
                ]
            except EmbeddingError:
                self._operational = False
                raise
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Custom provider batch failed: {exc}"
                ) from exc
            self._operational = True
            return result

        if self._local_model is not None:
            try:
                embeddings = self._local_model.encode(
                    texts,
                    normalize_embeddings=self._identity.normalized,
                    show_progress_bar=False,
                )
                result = [
                    self._validate_vector_shape(
                        e.tolist() if hasattr(e, "tolist") else e
                    )
                    for e in embeddings
                ]
                self._operational = True
                return result
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Batch embedding generation failed on local model '{self._identity.model}': {exc}"
                ) from exc

        self._operational = False
        reason = self._load_failure_reason
        reason_suffix = f" [reason={reason}]" if reason else ""
        raise EmbeddingUnavailableError(
            f"Embedding model '{_safe_model_label(self._identity.model)}' "
            f"({self._identity.provider}) is unavailable and no silent fallback "
            f"is permitted (fail-closed).{reason_suffix}",
            reason=reason,
        ) from self._load_error

    def _embed_single_sync(
        self,
        text: str,
        provider_fn: Callable[[str], list[float]] | None,
    ) -> list[float]:
        """Compute single text embedding synchronously."""
        if self._is_mock:
            self._operational = True
            return _deterministic_mock_vector(
                text, self._identity.dimension, self._identity.normalized
            )

        if provider_fn is not None:
            try:
                raw = provider_fn(text)
            except EmbeddingError:
                self._operational = False
                raise
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Custom provider function failed: {exc}"
                ) from exc
            result = self._validate_vector_shape(raw)
            self._operational = True
            return result

        if self._local_model is not None:
            try:
                vec = self._local_model.encode(
                    text,
                    normalize_embeddings=self._identity.normalized,
                    show_progress_bar=False,
                )
                raw_list = vec.tolist() if hasattr(vec, "tolist") else list(vec)
                result = self._validate_vector_shape(raw_list)
                self._operational = True
                return result
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Embedding generation failed on local model '{self._identity.model}': {exc}"
                ) from exc

        self._operational = False
        reason = self._load_failure_reason
        reason_suffix = f" [reason={reason}]" if reason else ""
        raise EmbeddingUnavailableError(
            f"Embedding model '{_safe_model_label(self._identity.model)}' "
            f"({self._identity.provider}) is unavailable and no silent fallback "
            f"is permitted (fail-closed).{reason_suffix}",
            reason=reason,
        ) from self._load_error

    # -----------------------------------------------------------------------
    # Asynchronous API
    # -----------------------------------------------------------------------
    async def aembed_document(self, text: str) -> list[float]:
        """Embed a document asynchronously."""
        return await self._embed_single_async(
            text, self._async_provider_fn, self._provider_fn
        )

    async def aembed_query(self, text: str) -> list[float]:
        """Embed a search query asynchronously."""
        async_provider_fn = self._async_query_provider_fn
        if async_provider_fn is None:
            async_provider_fn = self._async_provider_fn
        sync_provider_fn = self._query_provider_fn
        if sync_provider_fn is None:
            sync_provider_fn = self._provider_fn
        return await self._embed_single_async(
            text,
            async_provider_fn,
            sync_provider_fn,
        )

    async def _embed_single_async(
        self,
        text: str,
        async_provider_fn: Callable[[str], Any] | None,
        sync_provider_fn: Callable[[str], list[float]] | None,
    ) -> list[float]:
        if async_provider_fn is not None:
            try:
                raw = await async_provider_fn(text)
                result = self._validate_vector_shape(raw)
            except EmbeddingError:
                self._operational = False
                raise
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Custom async provider function failed: {exc}"
                ) from exc
            self._operational = True
            return result

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self._embed_single_sync, text, sync_provider_fn)
        )

    async def aembed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts asynchronously."""
        if not texts:
            return []

        if self._async_provider_fn is not None:
            try:
                raw_list = await asyncio.gather(
                    *(self._async_provider_fn(t) for t in texts)
                )
                result = [self._validate_vector_shape(r) for r in raw_list]
            except EmbeddingError:
                self._operational = False
                raise
            except Exception as exc:
                self._operational = False
                raise EmbeddingGenerationError(
                    f"Custom async provider batch failed: {exc}"
                ) from exc
            self._operational = True
            return result

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, functools.partial(self.embed_batch, texts)
        )


def _embedding_base_url(identity: EmbeddingIdentity) -> str | None:
    if config.embedding_base_url:
        return config.embedding_base_url
    if identity.provider.lower() == "ollama":
        return config.ollama_url.rstrip("/") + "/v1"
    return config.llm_base_url


def _require_permitted_embedding_provider(
    identity: EmbeddingIdentity, external_enabled: bool
) -> None:
    if external_enabled:
        return
    provider = identity.provider.lower()
    local = is_local_endpoint(_embedding_base_url(identity) or "")
    if provider == "ollama" and not local:
        raise ValueError(
            "Remote Ollama embedding is forbidden when "
            "MESA_EXTERNAL_PROVIDER_ENABLED=false. Use a local endpoint."
        )
    if provider in {"openai", "openai_compatible", "claude", "anthropic", "hosted"} and not (
        provider == "openai_compatible" and local
    ):
        raise ExternalProviderForbiddenError(
            f"External embedding provider '{identity.provider}' is forbidden "
            "when MESA_EXTERNAL_PROVIDER_ENABLED=false."
        )


class _OpenAICompatibleEmbeddingBackend:
    """Narrow OpenAI-compatible embedding transport, separate from LLM adapters."""

    def __init__(self, identity: EmbeddingIdentity) -> None:
        try:
            import openai
        except ImportError as exc:
            label = "Ollama" if identity.provider.lower() == "ollama" else "OpenAI-compatible"
            raise EmbeddingCompositionError(
                f"{label} embedding requires the openai dependency. "
                "Repair the mesa-memory installation to restore it."
            ) from exc
        api_key = (
            getattr(config, "embedding_api_key", None)
            or getattr(config, "llm_api_key", None)
            or ("ollama" if identity.provider.lower() == "ollama" else None)
            or (
                "local" if identity.provider.lower() == "openai_compatible"
                and is_local_endpoint(_embedding_base_url(identity) or "") else None
            )
        )
        if not api_key:
            raise EmbeddingCompositionError(
                "OpenAI-compatible embedding configuration requires "
                "MESA_EMBEDDING_API_KEY or MESA_LLM_API_KEY"
            )
        options = {
            "api_key": api_key,
            "base_url": _embedding_base_url(identity),
            "timeout": float(getattr(config, "llm_timeout_seconds", 20.0)),
            "max_retries": 0,
        }
        self._identity = identity
        self._sync = openai.OpenAI(**options)
        self._async = openai.AsyncOpenAI(**options)

    def _request_kwargs(
        self, text: str, input_type: Literal["passage", "query"]
    ) -> dict[str, Any]:
        request: dict[str, Any] = {"model": self._identity.model, "input": text}
        if uses_nemotron_asymmetric_profile(
            self._identity.provider, self._identity.model
        ):
            request["extra_body"] = {
                "input_type": input_type,
                "truncate": "END",
            }
        return request

    def _request_sync(
        self, text: str, input_type: Literal["passage", "query"]
    ) -> list[float]:
        try:
            response = self._sync.embeddings.create(
                **self._request_kwargs(text, input_type)
            )
            return list(response.data[0].embedding)
        except Exception as exc:
            raise EmbeddingGenerationError(
                f"OpenAI-compatible embedding request failed: {exc}"
            ) from exc

    async def _request_async(
        self, text: str, input_type: Literal["passage", "query"]
    ) -> list[float]:
        try:
            response = await self._async.embeddings.create(
                **self._request_kwargs(text, input_type)
            )
            return list(response.data[0].embedding)
        except Exception as exc:
            raise EmbeddingGenerationError(
                f"OpenAI-compatible embedding request failed: {exc}"
            ) from exc

    def embed_document(self, text: str) -> list[float]:
        return self._request_sync(text, "passage")

    def embed_query(self, text: str) -> list[float]:
        return self._request_sync(text, "query")

    async def aembed_document(self, text: str) -> list[float]:
        return await self._request_async(text, "passage")

    async def aembed_query(self, text: str) -> list[float]:
        return await self._request_async(text, "query")

    # Private transport compatibility for tests and integrations that used the
    # original document-oriented backend methods directly.
    def embed(self, text: str) -> list[float]:
        return self.embed_document(text)

    async def aembed(self, text: str) -> list[float]:
        return await self.aembed_document(text)


def _compose_external_backend(
    identity: EmbeddingIdentity,
) -> tuple[
    Callable[[str], list[float]],
    Callable[[str], Any],
    Callable[[str], list[float]],
    Callable[[str], Any],
]:
    """Compose a real, explicit external embedding transport at startup."""
    if identity.provider.lower() not in {"ollama", "openai", "openai_compatible"}:
        raise EmbeddingCompositionError(
            f"External embedding provider '{identity.provider}' is unsupported"
        )
    backend = _OpenAICompatibleEmbeddingBackend(identity)
    return (
        backend.embed_document,
        backend.aembed_document,
        backend.embed_query,
        backend.aembed_query,
    )


# Global singleton holder
_GLOBAL_EMBEDDING_SERVICE: EmbeddingService | None = None


def get_embedding_service(
    *,
    identity: EmbeddingIdentity | None = None,
    allow_model_loading: bool = True,
    force_refresh: bool = False,
    external_enabled: bool | None = None,
    detect_dimension: bool = False,
    external_backend_factory: (
        Callable[
            [EmbeddingIdentity],
            tuple[Callable[[str], list[float]], Callable[[str], Any]],
        ]
        | None
    ) = None,
) -> EmbeddingService:
    """Factory and dependency injector for EmbeddingService."""
    global _GLOBAL_EMBEDDING_SERVICE
    if _GLOBAL_EMBEDDING_SERVICE is None or force_refresh:
        if identity is None:
            configured = configured_embedding_identity()
            identity = EmbeddingIdentity(
                provider=configured.provider,
                model=configured.model,
                dimension=configured.dimension,
                version=configured.version,
                normalized=configured.normalized,
                model_revision=configured.model_revision,
            )
        effective_external_enabled = (
            getattr(config, "external_provider_enabled", False)
            if external_enabled is None
            else external_enabled
        )
        _require_permitted_embedding_provider(identity, effective_external_enabled)
        provider_fn: Callable[[str], list[float]] | None = None
        async_provider_fn: Callable[[str], Any] | None = None
        query_provider_fn: Callable[[str], list[float]] | None = None
        async_query_provider_fn: Callable[[str], Any] | None = None
        if identity.provider.lower() in {"ollama", "openai", "openai_compatible"}:
            if external_backend_factory is not None:
                # Preserve the legacy two-callable custom factory contract.
                provider_fn, async_provider_fn = external_backend_factory(identity)
            else:
                (
                    provider_fn,
                    async_provider_fn,
                    query_provider_fn,
                    async_query_provider_fn,
                ) = _compose_external_backend(identity)
        _GLOBAL_EMBEDDING_SERVICE = EmbeddingService(
            identity=identity,
            provider_fn=provider_fn,
            async_provider_fn=async_provider_fn,
            query_provider_fn=query_provider_fn,
            async_query_provider_fn=async_query_provider_fn,
            allow_model_loading=allow_model_loading,
            external_enabled=effective_external_enabled,
            detect_dimension=detect_dimension,
        )
        if (
            allow_model_loading
            and getattr(_GLOBAL_EMBEDDING_SERVICE, "_missing_st_error", None) is not None
        ):
            raise EmbeddingCompositionError(
                'Local embedding support requires: pip install "mesa-memory[ml]"',
                reason=EMBEDDING_FAILURE_DEPENDENCY_MISSING,
            ) from _GLOBAL_EMBEDDING_SERVICE._missing_st_error
        if detect_dimension:
            config.embedding_dimension = _GLOBAL_EMBEDDING_SERVICE.dimension
    return _GLOBAL_EMBEDDING_SERVICE


def set_global_embedding_service(service: EmbeddingService | None) -> None:
    """Set or reset the global embedding service instance."""
    global _GLOBAL_EMBEDDING_SERVICE
    _GLOBAL_EMBEDDING_SERVICE = service
