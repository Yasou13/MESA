"""P22-01 (D132) tests: empty dataset listing, embedding load diagnostics, docstring."""

from __future__ import annotations

import builtins
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import huggingface_hub
import pytest
from fastapi.testclient import TestClient

from mesa_memory.api import server
from mesa_memory.config import config
from mesa_memory.embedding.service import (
    EMBEDDING_FAILURE_CACHED_REVISION_MISSING,
    EMBEDDING_FAILURE_DEPENDENCY_MISSING,
    EMBEDDING_FAILURE_LOAD_FAILED,
    EmbeddingCompositionError,
    EmbeddingIdentity,
    EmbeddingService,
    EmbeddingUnavailableError,
    classify_local_embedding_load_error,
    get_embedding_service,
    set_global_embedding_service,
)
from mesa_storage.sqlite_engine import AsyncEngine


def _configure_server_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("MESA_STORAGE_ROOT", str(tmp_path / "storage"))
    monkeypatch.setenv("MESA_RUNTIME_PROFILE", "combined")
    monkeypatch.setenv("MESA_LOAD_DOTENV", "false")
    monkeypatch.setenv("MESA_MODEL_ENABLED", "false")
    monkeypatch.setenv("MESA_EMBEDDING_ENABLED", "false")
    monkeypatch.setenv("MESA_EXTRACTION_ENABLED", "false")
    monkeypatch.setenv("MESA_EXTERNAL_PROVIDER_ENABLED", "false")
    monkeypatch.setenv("MESA_RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("MESA_API_KEY", "p2201-bootstrap-key")
    monkeypatch.setenv("MESA_PRINCIPAL_ID", "owner-one")


def test_list_documents_unprovisioned_empty_and_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_server_env(monkeypatch, tmp_path)
    with TestClient(server.app) as client:
        async def _setup() -> tuple[str, str]:
            reader_key = await server.state.api_key_store.issue_key(
                principal_id="reader-one"
            )
            denied_key = await server.state.api_key_store.issue_key(
                principal_id="denied-one"
            )
            await server.state.access_control.grant_scope_role(
                "reader-one",
                tenant_id="local",
                workspace_id="default",
                dataset_id="unprovisioned-ds",
                role="READER",
            )
            await server.state.access_control.grant_scope_role(
                "reader-one",
                tenant_id="local",
                workspace_id="default",
                dataset_id="provisioned-empty-ds",
                role="READER",
            )
            await server.state.access_control.grant_scope_role(
                "owner-one",
                tenant_id="local",
                role="OWNER",
            )
            return reader_key, denied_key

        reader_key, denied_key = client.portal.call(_setup)
        owner_headers = {"X-API-Key": "p2201-bootstrap-key"}
        reader_headers = {"X-API-Key": reader_key}
        denied_headers = {"X-API-Key": denied_key}

        # 1. Granted READER on an unprovisioned dataset -> 200 {"documents": []} (not 500).
        unprov = client.get(
            "/v4/catalog/documents",
            headers=reader_headers,
            params={
                "tenant_id": "local",
                "workspace_id": "default",
                "dataset_id": "unprovisioned-ds",
            },
        )
        assert unprov.status_code == 200
        assert unprov.json() == {"documents": []}

        # 2. Provisioned but empty dataset -> 200 {"documents": []}.
        created = client.post(
            "/v4/catalog/datasets",
            headers=owner_headers,
            json={
                "tenant_id": "local",
                "workspace_id": "default",
                "dataset_id": "provisioned-empty-ds",
            },
        )
        assert created.status_code == 201
        empty = client.get(
            "/v4/catalog/documents",
            headers=reader_headers,
            params={
                "tenant_id": "local",
                "workspace_id": "default",
                "dataset_id": "provisioned-empty-ds",
            },
        )
        assert empty.status_code == 200
        assert empty.json() == {"documents": []}

        # 3. Denied caller on both unprovisioned and provisioned datasets -> 403.
        for ds in ("unprovisioned-ds", "provisioned-empty-ds"):
            denied = client.get(
                "/v4/catalog/documents",
                headers=denied_headers,
                params={
                    "tenant_id": "local",
                    "workspace_id": "default",
                    "dataset_id": ds,
                },
            )
            assert denied.status_code == 403


def test_direct_constructor_normalizes_empty_model_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_st(model: str, **kwargs: Any) -> Any:
        calls.append((model, kwargs))
        return SimpleNamespace(encode=lambda text, **kw: [1.0, 0.0, 0.0, 0.0])

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=fake_st),
    )
    monkeypatch.setattr(config, "embedding_model_revision", "")
    monkeypatch.setattr(config, "embedding_model", "local:BAAI/bge-m3")
    monkeypatch.setattr(config, "embedding_dimension", 4)

    svc_from_config = EmbeddingService(allow_model_loading=True)
    assert svc_from_config.identity().model_revision is None
    assert calls[-1] == ("BAAI/bge-m3", {"local_files_only": True})

    ident_blank = EmbeddingIdentity(
        provider="local", model="BAAI/bge-m3", dimension=4, model_revision="   "
    )
    assert ident_blank.model_revision is None
    svc_from_ident = EmbeddingService(identity=ident_blank, allow_model_loading=True)
    assert svc_from_ident.identity().model_revision is None
    assert calls[-1] == ("BAAI/bge-m3", {"local_files_only": True})


def test_embedding_load_failure_real_missing_hf_ref_and_configured_dimension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Real huggingface_hub cache layout with a snapshot but NO refs/main.
    hf_cache = tmp_path / "hf_cache"
    snapshot_dir = hf_cache / "models--org--demo" / "snapshots" / "deadbeef"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / "config.json").write_text("{}", encoding="utf-8")

    def real_hf_offline_loader(model: str, **kwargs: Any) -> Any:
        huggingface_hub.snapshot_download(
            model,
            cache_dir=str(hf_cache),
            local_files_only=kwargs.get("local_files_only", False),
            revision=kwargs.get("revision"),
        )
        raise AssertionError("snapshot_download must fail when refs/main is missing")

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=real_hf_offline_loader),
    )
    ident = EmbeddingIdentity(provider="local", model="org/demo", dimension=4)

    # Configured-dimension branch (detect_dimension=False): init stays non-raising,
    # emits ONE bounded WARNING, and preserves classification + cause on embed calls.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="MESA_EmbeddingService"):
        svc = EmbeddingService(
            identity=ident, allow_model_loading=True, detect_dimension=False
        )
    assert not svc.is_operational
    assert svc.load_failure_reason == EMBEDDING_FAILURE_CACHED_REVISION_MISSING
    assert isinstance(svc.load_error, huggingface_hub.errors.LocalEntryNotFoundError)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert EMBEDDING_FAILURE_CACHED_REVISION_MISSING in warnings[0].getMessage()
    assert str(hf_cache) not in warnings[0].getMessage()

    with pytest.raises(EmbeddingUnavailableError) as single_err:
        svc.embed_document("hello")
    assert single_err.value.reason == EMBEDDING_FAILURE_CACHED_REVISION_MISSING
    assert isinstance(
        single_err.value.__cause__, huggingface_hub.errors.LocalEntryNotFoundError
    )
    assert str(hf_cache) not in str(single_err.value)

    with pytest.raises(EmbeddingUnavailableError) as batch_err:
        svc.embed_batch(["hello"])
    assert batch_err.value.reason == EMBEDDING_FAILURE_CACHED_REVISION_MISSING
    assert isinstance(
        batch_err.value.__cause__, huggingface_hub.errors.LocalEntryNotFoundError
    )

    # Dimension-detection branch (detect_dimension=True): chains the real missing-ref cause.
    with pytest.raises(EmbeddingUnavailableError) as probe_err:
        EmbeddingService(
            identity=ident, allow_model_loading=True, detect_dimension=True
        )
    assert probe_err.value.reason == EMBEDDING_FAILURE_CACHED_REVISION_MISSING
    assert isinstance(
        probe_err.value.__cause__, huggingface_hub.errors.LocalEntryNotFoundError
    )
    assert str(hf_cache) not in str(probe_err.value)


def test_embedding_load_failure_distinguishes_dependency_and_other_and_redacts_paths_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1. ImportError raised inside SentenceTransformer constructor is classified as dependency_missing.
    def constructor_import_error(model: str, **kwargs: Any) -> Any:
        raise ImportError("No module named 'einops' in /secret/venv/path")

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=constructor_import_error),
    )
    ident = EmbeddingIdentity(provider="local", model="BAAI/bge-m3", dimension=4)
    try:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="MESA_EmbeddingService"):
            with pytest.raises(EmbeddingCompositionError) as comp_err:
                get_embedding_service(
                    identity=ident, allow_model_loading=True, force_refresh=True
                )
        assert comp_err.value.reason == EMBEDDING_FAILURE_DEPENDENCY_MISSING
        assert isinstance(comp_err.value.__cause__, ImportError)
        assert "/secret/venv/path" not in str(comp_err.value)
        assert all("/secret/venv/path" not in r.getMessage() for r in caplog.records)
    finally:
        set_global_embedding_service(None)

    # 2. Missing sentence_transformers package itself -> dependency_missing.
    real_import = builtins.__import__

    def blocked_st(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "sentence_transformers":
            raise ImportError("No module named 'sentence_transformers'")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "sentence_transformers", raising=False)
    monkeypatch.setattr(builtins, "__import__", blocked_st)
    svc_missing = EmbeddingService(identity=ident, allow_model_loading=True)
    assert svc_missing.load_failure_reason == EMBEDDING_FAILURE_DEPENDENCY_MISSING
    monkeypatch.setattr(builtins, "__import__", real_import)

    # 3. Other failure with raw path, secret token and provider body -> classified "other",
    # bounded single warning, zero leakage in log or raised error message.
    secret = "sk-live-secret-token-98765"
    raw_path = "/home/private-user/models/corrupt-bge"
    provider_text = "upstream-provider-body-xyz"

    def corrupt_loader(model: str, **kwargs: Any) -> Any:
        raise RuntimeError(
            f"failed loading {raw_path} with {secret}: {provider_text}"
        )

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=corrupt_loader),
    )
    local_path_ident = EmbeddingIdentity(
        provider="local", model=raw_path, dimension=4
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="MESA_EmbeddingService"):
        svc_other = EmbeddingService(
            identity=local_path_ident,
            allow_model_loading=True,
            detect_dimension=False,
        )
    assert svc_other.load_failure_reason == EMBEDDING_FAILURE_LOAD_FAILED
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    log_msg = warnings[0].getMessage()
    for forbidden in (secret, raw_path, provider_text):
        assert forbidden not in log_msg

    with pytest.raises(EmbeddingUnavailableError) as err:
        svc_other.embed_query("test")
    assert err.value.reason == EMBEDDING_FAILURE_LOAD_FAILED
    assert isinstance(err.value.__cause__, RuntimeError)
    for forbidden in (secret, raw_path, provider_text):
        assert forbidden not in str(err.value)

    # Direct classifier helper check: OSError permission error is "other", not cache miss.
    assert (
        classify_local_embedding_load_error(PermissionError("Permission denied"))
        == EMBEDDING_FAILURE_LOAD_FAILED
    )


def test_http_search_with_configured_dimension_load_failure_never_leaks_secret_or_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "sk-http-secret-54321"
    raw_path = "/srv/private/cache/bge"
    provider_text = "provider-internal-error-body"

    def failing_st(model: str, **kwargs: Any) -> Any:
        raise RuntimeError(f"cannot load {raw_path} token={secret} body={provider_text}")

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=failing_st),
    )
    _configure_server_env(monkeypatch, tmp_path)
    monkeypatch.setenv("MESA_MODEL_ENABLED", "true")
    monkeypatch.setenv("MESA_EMBEDDING_ENABLED", "true")
    monkeypatch.setenv("MESA_EMBEDDING_MODEL", "local:BAAI/bge-m3")
    monkeypatch.setenv("MESA_EMBEDDING_DIMENSION", "1024")
    monkeypatch.setenv("MESA_EMBEDDING_MODEL_REVISION", "")

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="MESA_EmbeddingService"):
        with TestClient(server.app) as client:
            async def _setup() -> None:
                await server.state.access_control.grant_scope_role(
                    "owner-one", tenant_id="local", role="OWNER"
                )
                await server.state.access_control.grant_principal_permission(
                    "owner-one", "local-agent", "SESSION_CREATE"
                )

            client.portal.call(_setup)
            headers = {"X-API-Key": "p2201-bootstrap-key"}
            created = client.post(
                "/v4/catalog/datasets",
                headers=headers,
                json={
                    "tenant_id": "local",
                    "workspace_id": "default",
                    "dataset_id": "default",
                },
            )
            assert created.status_code == 201
            resp = client.post(
                "/v4/memory/search",
                headers=headers,
                json={
                    "tenant_id": "local",
                    "workspace_id": "default",
                    "dataset_ids": ["default"],
                    "query": "test query",
                },
            )
            assert resp.status_code in (200, 503)
            body = resp.text
            for forbidden in (secret, raw_path, provider_text):
                assert forbidden not in body

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    for forbidden in (secret, raw_path, provider_text):
        assert forbidden not in warnings[0].getMessage()


def test_sqlite_engine_docstring_matches_15s_busy_timeout() -> None:
    doc = AsyncEngine.__doc__ or ""
    assert "15-second busy timeout" in doc
    assert " 5-second busy timeout" not in doc
