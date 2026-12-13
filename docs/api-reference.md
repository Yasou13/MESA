# API reference

V4 provides tenant- and dataset-scoped routes for document ingestion, search
and agent memory. The optional chat adapter serves grounded answers and
summaries. Package version 0.11.0 is subject to the release gates.

Versioned memory, health ve metrics çağrıları `X-API-Key` ister. `/health/init`, OpenAPI, Swagger ve Redoc public yüzeylerdir; ağ/reverse-proxy politikası gerekir. V4 anahtarı
`mesa-v4-admin issue-key` ile üretilir; yalnız saltlı scrypt özeti saklanır.
The running server publishes its request and response schemas at `/openapi.json`.

## V4 capability

`GET /v4/capability` returns `api_version`, `features`, `capabilities` and
`limits`. `features` contains the capability names whose values are true.
The response depends on the configured and operational runtime; a sample
response must not be used as a fixed feature promise.

| Capability | Meaning |
|---|---|
| `canonical_ledger`, `projection_outbox`, `idempotent_ingestion` | Durable canonical work and projection contracts |
| `vector_retrieval` | Operational embedding generation, not merely configured identity |
| `lexical_retrieval`, `assertion_relational_lane` | SQLite lexical and assertion retrieval |
| `graph_projection`, `graph_neighbor_retrieval` | Always `false`; kept for client compatibility after the graph store was removed |
| `validity_interval_filtering` | Validity filtering, not bitemporal semantics |
| `durable_rebuild` | Enabled by `MESA_V4_REBUILD_ENABLED`; still offline and full-root |
| `associative_ppr`, `bitemporal_query`, `human_review` | Not advertised as implemented Core capabilities |

Rebuild limits are `rebuild_kind=projection`, `rebuild_scope=storage_root`, and
`requires_offline_runner=true`. Custom embedding providers are non-operational until a
successful embedding call. Configured backend failure is surfaced explicitly;
see [retrieval behavior](retrieval-and-graph.md) and [troubleshooting](RUNBOOK.md#troubleshooting).

## V4 administrative rebuild operations

Bu yüzey yalnız control-plane `ADMIN` principal içindir ve fiziksel path veya
canonical içerik kabul etmez:

| Method | Path | Başarı | İşlev |
|---|---|---|---|
| `POST` | `/v4/operations/rebuild` | `202` | Zorunlu `Idempotency-Key` ile storage-root operation submit eder |
| `GET` | `/v4/operations/{operation_id}` | `200` | Content-free state/progress döndürür |
| `POST` | `/v4/operations/{operation_id}/cancel` | `200` | Yalnız `PENDING`/`RETRYABLE_FAILED` operation'ı iptal eder |
| `POST` | `/v4/operations/{operation_id}/retry` | `202` | Güvenli `RETRYABLE_FAILED` checkpoint'ini tekrar pending yapar |
| `POST` | `/v4/rebuild` | `202` | Deprecated storage-root alias |

Flag kapalı submit/retry `501`, unsupported scoped alias `409`, invalid state
`409` döndürür. Yetkisiz status/cancel/retry operation varlığını sızdırmamak
için `404` olur. State akışı
`PENDING → CLAIMED → RUNNING → VERIFYING → READY_TO_CUTOVER → COMPLETED`;
yan durumlar `RETRYABLE_FAILED`, `FINAL_FAILED` ve `CANCELLED`'dır. Aktif veya
retryable operation sırasında mutation admission'ı `503 maintenance_pending`
olur. Offline işletim prosedürü
[`v4-rebuild-runbook.md`](v4-rebuild-runbook.md) içindedir.

## V4 catalog

| Method | Path | Gerekli yetki | İşlev |
|---|---|---|---|
| `POST` | `/v4/catalog/workspaces` | Tenant `OWNER` | Tenant/workspace oluşturur |
| `GET` | `/v4/catalog/workspaces` | Görünür kapsamda `READER` | Workspace listeler |
| `POST` | `/v4/catalog/datasets` | Dataset/workspace `OWNER` | Dataset oluşturur |
| `GET` | `/v4/catalog/datasets` | Görünür kapsamda `READER` | Dataset listeler (`document_count` ve `not_ready_count` dahil) |
| `PATCH` | `/v4/catalog/datasets/{dataset_id}` | Dataset `OWNER` | Dataset görünen adını (`name`) günceller (`409` çakışma veya silinen dataset için) |
| `DELETE` | `/v4/catalog/datasets/{dataset_id}` | Dataset `OWNER` veya `PURGE` | Dataset'i önce yazmaya kapatır (`DELETING`), tüm belgeleri D130 ile purge eder, FTS/session/grant/binding temizler (`DELETED`) |
| `POST` | `/v4/catalog/documents` | Dataset `WRITER` | Document oluşturur |
| `GET` | `/v4/catalog/documents` | Dataset `READER` | Document listeler |
| `PATCH` | `/v4/documents/{document_id}` | Dataset `WRITER` | Belgenin görünen başlığını (`title`) günceller (`409` purge edilmiş belge için) |
| `POST` | `/v4/catalog/revisions` | Dataset `WRITER` | Immutable revision oluşturur |
| `GET` | `/v4/catalog/revisions` | Dataset `READER` | Revision listeler |
| `POST` | `/v4/catalog/source-chunks` | Dataset `WRITER` | Exact source chunk oluşturur |
| `DELETE` | `/v4/catalog/documents/{document_id}` | Dataset `OWNER` + `PURGE` | Kaynak sahipli logical erasure (purge) başlatır |
| `POST` | `/v4/admin/reclaim` | Tenant `OWNER` veya control `ADMIN` | Fiziksel geri kazanım (LanceDB compaction/version cleanup, WAL `TRUNCATE` doğrulaması, eski rebuild kopyaları ve artık `kuzu_db` temizliği) |

Document purge performs logical erasure of all document-derived fields while
retaining only an allowlisted tombstone (opaque internal ID, state, timestamps,
acting principal); shared assertion/entity fields stay searchable for surviving
owners. Run `POST /v4/admin/reclaim` (or `mesa reclaim`) after purges when you
also need historical LanceDB versions, WAL pages, superseded rebuild
generations, rebuild backups, or legacy `kuzu_db` files physically removed and
verified. See [Security and privacy](security-and-privacy.md).

Catalog IDs are tenant-scoped public IDs; physical storage keys are not public
aliases. Revision/chunk identity, finalization and the distinction between
`declared_content_hash`, `manifest_hash` and chunk `content_hash` are defined in
[concepts and ingestion](concepts-and-ingestion.md).

## V4 sessions and agent memory

| Method | Path | İşlev |
|---|---|---|
| `POST` | `/v4/sessions/start` | Sunucu üretimli, dataset kapsamı değişmez session başlatır |
| `POST` | `/v4/memory/insert` | Exact source’u kabul edip mutation ve pipeline run oluşturur |
| `POST` | `/v4/memory/search` | Ranks authorized passages with BM25 and configured vector or assertion lanes |
| `POST` | `/v4/memory/context` | Builds session-optional wrapped context with `READER` + `SESSION_CREATE` access |
| `GET` | `/v4/mutations/{mutation_id}` | State, pipeline, artifact ve projection durumunu verir |
| `POST` | `/v4/mutations/{mutation_id}/replay` | Yetkili DLQ/retry işini yeniden kuyruğa alır |
| `POST` | `/v4/mutations/{mutation_id}/rollback` | Kaynak sahipli rollback başlatır |
| `GET` | `/v4/sessions/{session_id}/context` | Session context ve mutation provenance’ını verir |
| `POST` | `/v4/sessions/{session_id}/end` | Durable finalization ister ve session’ı kapatır |

Insert derives tenant/workspace/agent from the authorized session and returns
`202` with `mutation_id`, `candidate_id`, `pipeline_run_id` and `raw_log_id`.
This is admission; poll status and require `COMMITTED` before assuming success.
`wait_until_committed()` also returns failed terminal states.

For multiple chunks use distinct IDs/ordinals, `finalize_revision=false` until
the last insert, then `true`. Retry the exact payload with the same body
`idempotency_key`. Revision lifecycle, rejection/replay and rollback semantics
are defined in [concepts and ingestion](concepts-and-ingestion.md).

The HTTP insert contract accepts optional typed `legal_identity`: `law_id` and
`article_id` are required within that object; `statute_code`, `version_id`,
`paragraph_id` and `clause_id` are optional. Identity must resolve consistently
through the bounded legal aliases. Caller metadata cannot supply trusted
`_mesa_*` fields. The producer remains responsible for source truth.

Search responses include `degraded_sources`: `vector` when embedding is off or any in-scope committed record has an incomplete VECTOR lane; otherwise `[]`.

Search and context accept `jurisdiction`, `valid_at`, `valid_from` and
`valid_to`. Context defaults to `token_budget=2048`, `retrieval_mode=single` and
`expand=none`; use `GET /v4/sessions/{session_id}/context` with an active session
or `POST /v4/memory/context` with explicit `tenant_id`, `workspace_id` and
`dataset_ids` (`READER` + `SESSION_CREATE`, no `WRITER` required). Adaptive
retrieval runs the query planner whenever a chat LLM is configured, falling back
to single retrieval when no LLM is configured.
[Retrieval and context packing](retrieval-and-graph.md)

## LLM answers and summaries

Ingestion, search and context work with the chat model unset. Authorized calls
to ask, summarize or chat return HTTP `409` with `detail: "no LLM configured"`
when the server has no chat model. Upstream provider errors on ask and summary
return HTTP `503` with a safe machine-readable code (`provider_busy`,
`provider_quota`, `provider_auth`, or `provider_unreachable`) and optional
`Retry-After` / `retry_after` without exposing upstream response bodies or keys.
Output length defaults to `MESA_ANSWER_MAX_TOKENS` (`1024`, bounded `256`–`8192`).
Run `mesa setup` or configure the server's OpenAI-compatible adapter to enable
these routes. [Configuration](configuration.md#local-model-setup)

### Ask with citations

Send `POST /v4/ask` with a `question` and either an authorized `session_id`
or `tenant_id`, `workspace_id` and `dataset_ids`. Sessionless calls use the
dataset read grant and the actor's `SESSION_CREATE` permission. You can supply
`agent_id` in the sessionless request. Optional filters include `document_ids`,
`jurisdiction`, `valid_at`, `valid_from` and `valid_to`. Date values use ISO 8601
with a time zone offset. `limit` sets the number of passages, from 1 to 50
with a default of 8.

The response includes `answer`, `citations`, `citation_issues`, `not_found`,
`not_found_reason`, `usage`, `latency_ms`, `model` and `degraded_sources`.
Inline markers such as `[2]` point to the corresponding `source_number`.
Repeated citations appear once in the source list, in first-marker order.
Use consecutive markers such as `[2][4]` for multiple sources. Direct quotes
use straight double quotes or curly double quotes followed immediately by a
single marker, as in `“the notice period” [2]`. Bracketed numbers within a quote
are literal text.

MESA removes invalid markers and strips quote delimiters from text it cannot
verify verbatim against the cited revision span. The response preserves the
rest of the answer and reports each change in `citation_issues` with a `code`
and `source_number` when available. The codes include `unknown_source`,
`invalid_marker`, `quote_without_marker` and `quote_not_in_passage`. For
older model outputs with a valid flat source list and no inline markers,
MESA adds those references at the end and reports `missing_inline_citations`.

Retrieved text is wrapped as untrusted data in the prompt. An abstention
returns `not_found: true` with an empty answer and citations. Citations carry
a document ID, revision ID and revision number,
character span and available validity bounds or PDF/XLSX location. Reopen the
original passage through the document text endpoint using `revision_id`,
`span.start` and `span.end`. [Document text API](#document-text-get-v4documentsdocument_idtext)

Both ask and session context accept `expand=none` (default), `neighbors` or
`article`. Expansion supplies the adjacent chunks or, when available, the
legal article after ranking. The original passage span remains the citation
target. `retrieval_mode=single` is the default. `adaptive` can make one planner
call on weak retrieval and run up to two additional scoped searches. Search
at `/v4/memory/search` uses single-query retrieval. [Retrieval details](retrieval-and-graph.md)

Use `Mesa.ask`, `MesaV4Client.ask`, `AsyncMesaV4Client.ask`, `mesa ask`, or
`mesa_ask` over MCP. [Runnable example](getting-started.md#set-up-a-model-and-ask-a-question)

### Summarize a document

Send `POST /v4/documents/{document_id}/summary` with `tenant_id`,
`workspace_id` and `dataset_id`. Use `revision_id` to select a specific
revision. The active revision is the default. The request needs read access
to the dataset. MESA prompts the model to name relevant articles, sections or
pages in the summary text.

MESA makes one call when the text fits the configured token budget. For
longer text, it summarizes up to eight ordered parts and combines them in
one final call. A document that needs more than eight parts returns HTTP
`422` with `detail: "document too long to summarize"`. The response includes
the selected revision, `summary`, `parts`, `llm_calls`, token `usage`,
`latency_ms` and `model`.

Use `Mesa.summarize`, `MesaV4Client.summarize_document`,
`AsyncMesaV4Client.summarize_document`, `mesa summarize`, or `mesa_summarize`
over MCP. [Runnable example](getting-started.md#summarize-a-document)

### OpenAI-compatible chat

Send `POST /v1/chat/completions` with the MESA API key as a Bearer token or
in `X-API-Key`. Set `model` to `mesa` for the server's default scope or
`mesa:<tenant>/<workspace>/<dataset>` for one named dataset. MESA answers the
last user message that contains text through the same authorized ask path.
Optional MESA fields are `document_ids`, `valid_at`, `limit`, `max_tokens`
(bounded `256`–`8192`, defaulting to `MESA_ANSWER_MAX_TOKENS`), `expand` and
`retrieval_mode`.

The response includes an assistant message with a numbered source list,
top-level `mesa_citations`, `mesa_citation_issues` and `mesa_not_found`, and token `usage`. With
`stream: true`, the server sends one SSE chunk containing the assembled answer
and the same metadata, followed by `[DONE]`.
[Runnable example](getting-started.md#use-the-chat-endpoint)

## V4 Python SDK

For document ingestion and search without a session (recommended for apps and
document loaders; requires dataset `WRITER` to ingest and `READER` to search):

```python
from mesa_client import MesaV4Client

with MesaV4Client("http://127.0.0.1:8000", api_key=credential) as client:
    ingested = client.add_document(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        dataset_id="dataset-a",
        document_id="doc-a",
        title="Neutral source example",
        source_ref="demo://source-a",
        content="Exact source text",
    )
    client.wait_until_revision_active(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        dataset_id="dataset-a",
        document_id="doc-a",
        revision_id=ingested["revision_id"],
        mutation_ids=ingested["mutation_ids"],
    )
    result = client.search(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        dataset_ids=["dataset-a"],
        document_ids=[ingested["document_id"]],
        query="Exact source",
    )
```

For a local file, use `add_file(path, …)` with the same metadata and scope
arguments in place of `add_document(content=…)`. Both `MesaV4Client` and
`AsyncMesaV4Client` expose `add_file`, `get_document`, and
`get_document_text`. When a search result cites a span, pass its
`revision_id`, `span["start"]`, and `span["end"]` to
`get_document_text` to fetch the cited passage.

For agent memory sessions (`/v4/memory/insert`, context, and session end), start
a server-owned session first. The example uses an authorized `credential`, an
existing `tenant-a/workspace-a/dataset-a` catalog and `SESSION_CREATE` for
`agent-a`. It also works with models off. [Getting started](getting-started.md)

```python
from mesa_client import MesaV4Client

with MesaV4Client("http://127.0.0.1:8000", api_key=credential) as client:
    session = client.start_session(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        dataset_ids=["dataset-a"],
        agent_id="agent-a",
    )
    accepted = client.insert(
        session_id=session["session_id"],
        dataset_id="dataset-a",
        document_id="doc-a",
        revision_id="rev-1",
        chunk_id="chunk-1",
        title="Neutral source example",
        source_ref="demo://source-a",
        content="Exact source text",
    )
    terminal = client.wait_until_committed(accepted["mutation_id"])
    if terminal["state"] != "COMMITTED":
        raise RuntimeError(terminal["state"])
    result = client.search(session_id=session["session_id"], query="Exact source")
    for hit in result["results"]:
        print(hit["assertion_id"])
        for source in hit.get("provenance", []):
            print(source["source_ref"], source["dataset_id"], source["chunk_id"])
    context = client.get_context(session_id=session["session_id"], query="Exact source")
    print(context["context"])
    client.end_session(session_id=session["session_id"])
```

`accepted` is durable admission, not finished retrieval. `client.status(mutation_id)`
exposes `state`, `failure_class`, `rejection_reason`, `pipeline_run`, `artifacts`
and `projections`. Wait for `COMMITTED`; `REJECTED`, `DEAD_LETTER`, `BLOCKED` and
`ROLLED_BACK` are terminal outcomes too. A wait timeout raises `MesaNetworkError`
and leaves the mutation running. Recheck status; for an uncertain insert retry
the same payload with an explicit, unchanged `idempotency_key`.

`results=[]` on a successful search means no matching visible evidence. Provider,
storage and authorization failures raise errors instead. Each hit's
`assertion_id` identifies a canonical claim; `provenance` links it to the source
and dataset/chunk. A score ranks evidence; it is not a truth probability.
Context returns packed text in `context` and structured evidence in
`canonical_memories`; `mutations` holds bounded receipts (IDs and states) without raw evidence spans. Finish retrieval before `end_session`; closing the HTTP
client alone does not end the server session.

For async code use `async with AsyncMesaV4Client(...) as client` and `await` each
of these methods, including polling and `end_session`. Do not run the blocking
`MesaV4Client` inside an event loop. Async clients also support `await client.aclose()`;
sync clients support `client.close()`.

Çok chunk'lı revision için ilk çağrılarda `finalize_revision=False`, son
çağrıda varsayılan `True` kullanılır. `search` ve `get_context` metotları
`valid_at`, `valid_from` ve `valid_to` parametrelerinin üçünü de destekler.

`MesaV4Client` ve `AsyncMesaV4Client`; capability, catalog, session, insert,
search, status, wait, replay, rollback, purge, context ve end işlemlerinin
yanında `submit_rebuild`, `operation_status`, `cancel_operation` ve
`retry_operation` control-plane metotlarını sunar. Dataset-bound MCP yüzeyi
mutating global rebuild aracı sunmaz.

### OpenAI-format retrieval tools

`mesa_client.get_openai_tools()` returns a copy of the definitions in
`MESA_OPENAI_TOOLS`. Pass them to your application's model as its `tools`.
The functions are `search`, `read_text` and `list_documents`.

Call `execute_tool_call(client, tool_call)` for a model's tool call and pass
the returned JSON-compatible result back to your application. A `Mesa`
client supplies its configured scope. With `MesaV4Client` or
`aexecute_tool_call` and `AsyncMesaV4Client`, explicitly pass `tenant_id`,
`workspace_id` and `dataset_id`. The configured MESA API key and its read
permissions govern all three tools. The MESA runtime can serve them without
a chat model. [Runnable example](getting-started.md#give-your-application-llm-retrieval-tools)

## V4 authorization

Route katmanı şu bağlamı sunucu tarafında çözer:

```text
principal → tenant → workspace → dataset → agent → session
```

`OWNER`, `WRITER` ve `READER` rolleri aşağı doğru miras kalır. Purge ve
rollback için ayrıca dataset `PURGE` veya `ROLLBACK` izni gerekir. Agent bir
persona/hesaplama bağlamıdır; tek başına güvenlik sınırı değildir.
Rollback ve replay tarihsel yönetim işlemleridir; originating session kapalı
olabilir. Bununla birlikte principal/session ownership, mutation ile session'ın
tenant/workspace/dataset/agent scope eşleşmesi, dataset rolü ve açık
`ROLLBACK` izni her çağrıda doğrulanır.

Provision keys, roles and explicit dataset permissions using the
[operations runbook](RUNBOOK.md#credential-bootstrap); the
[CLI reference](api-reference.md#cli) identifies admin entry points. RBAC uses its
own schema version in the policy database, independently of Alembic migrations
for canonical storage. Lost grants from an old database cannot be inferred or
recreated automatically.

The architecture guide covers internal DAO ownership and vector projections.
[Architecture](architecture-v4.md)

## Health ve metrics

- `/health`: API anahtarıyla `status`, `version` (package version), `maintenance`, `rebuild_state` özeti
- `/health/init`: public readiness; hazırsa `200 {"status":"ready"}`, değilse `503`
- `/metrics`: API anahtarıyla Prometheus sayaçları ve gauge'ları

`/health` degraded veya maintenance durumunda da HTTP 200 dönebilir; yalnız
HTTP kodunu başarı saymayın, `status` alanını kontrol edin. Ayrıntılı kuyruk,
projection ve rebuild sayaçları `/metrics` üzerinden okunur.

V4 metrikleri projection backlog/DLQ/stuck lease, cleanup backlog/BLOCKED,
ownerless registry, shared artifact ve rebuild state/duration/progress,
parity-missing, staging-byte ve rollback sayılarını kapsar. Alert kuralları
`docs/prometheus_alerts.yml` içindedir.

## İstek/SDK ayrıntıları

V4 HTTP insert ve sync/async SDK insert için `title` zorunludur. `title` 1..512,
`content` 1..32768 karakter, `source_ref` 1..2048, `evidence_span` en çok 4096,
`idempotency_key` en çok 128 karakterdir. Dataset session üyeliğinde olmalıdır.
HTTP ve sync/async SDK `insert`, opsiyonel `legal_identity` parametresini destekler.
Public/source ID validator farkları için çalışan OpenAPI kullanılır.

Search requests can run **without a session** by passing `tenant_id`,
`workspace_id`, `dataset_ids` (1..64 dataset IDs), and `query` (optional
`agent_id` defaults to `local-agent`, matching CLI-ingested data); access is
authorized via dataset `READER` role plus the principal's `SESSION_CREATE`
permission for that `agent_id`, the same agent check as `/v4/sessions/start`.
Session-based search continues to work by
passing `session_id` (with optional `dataset_ids` subset). Mixing `session_id`
with disagreeing explicit scope fields returns HTTP 422. Optional
`document_ids` (1..64 caller document IDs) restricts every search lane to those
documents before ranking; unknown document IDs match nothing. `query` is 1..4096
characters, `limit` defaults to 10 (1..50), and `graph_mode` is accepted as a
compatibility no-op. ISO timestamp strings must include a timezone offset, and
`valid_from > valid_to` is rejected. Response carries `session_id` (`null` when
sessionless), `dataset_ids`, `results`, optional `scope_audit`, and
`vector_lane`. Sonuç provenance'ın varlığı source truth garantisi değildir.

SDK sync/async client timeout default 10s ve max_retries 3; yalnız güvenli
network retry boundary geçerlidir. API HTTP hata yanıtları `MesaAPIError`,
network `MesaNetworkError`, SDK schema `MesaValidationError` olur. Status
400/401/403/404/409/413/422/429/503 endpoint'e göre değişir; OpenAPI ve contract
testleri kaynak otoritesidir. Queue saturation, rebuild maintenance, and rate limiting return `Retry-After`.
Per-minute (`MESA_RATE_LIMIT_PER_MINUTE`, default `60`) and daily
(`MESA_DAILY_REQUEST_LIMIT`, default `10000`) request limits are enforced on
`/v4/*`, `/v1/chat/completions`, and `/control/*` when
`MESA_RATE_LIMIT_ENABLED=true` (off by default for localhost `mesa start`; on
by default in `docker-compose.v4.yml`).

### Whole documents: `POST /v4/documents`

A direct HTTP client must create the workspace and dataset through the catalog
routes before its first sessionless call: `POST /v4/catalog/workspaces`, then
`POST /v4/catalog/datasets`. Until they exist, sessionless ingest, upload and
search return HTTP 404 for the unknown workspace or dataset. The SDK's `Mesa`
client does this on first use, and a `409` from either route means the scope
already exists.

Sessionless form (recommended for document loaders and apps): send `tenant_id`,
`workspace_id`, `dataset_id`, `document_id`, `title`, `source_ref`, `content`,
optional `agent_id` (defaults to `local-agent`), and optional `metadata`. Access
requires the dataset `WRITER` role and `SESSION_CREATE` for that `agent_id`
(HTTP 403 otherwise). Session-based form continues to work by
sending `session_id` instead of `tenant_id`/`workspace_id` (the session requires
WRITE access to the dataset). Mixing `session_id` with disagreeing explicit
scope fields returns HTTP 422. The runtime must own the combined consumer, just
as for `/v4/memory/insert`.
The server splits content into consecutive slices of at most 512 cl100k tokens,
preferring blank lines, then sentence ends, then hard cuts. Joining the slices
reproduces the input exactly, including whitespace.

HTTP 202 returns `document_id`, `revision_id`, `revision_number`, `chunk_count`,
`mutation_ids` and `duplicate`. It means admission; poll each mutation until
`COMMITTED` before relying on the new revision in search. A changed document
gets the next revision number and supersedes the active revision when all its
chunks commit. Repeating the same document and content returns its existing IDs
with `duplicate: true` for an ACTIVE revision, using its stored chunk count and
mutation IDs without rechunking. Retrying an interrupted PENDING upload resumes
its missing chunks. Other matching revisions return 409 `content equals revision
<n> (<status>); restoring an earlier revision is not supported in v0.9`.

Revision IDs are `rev-` plus the first 32 hex characters of
`sha256(document_id + "\n" + sha256(content))`, with the inner hash represented
as lowercase hex and strings encoded as UTF-8. Chunk IDs append `-c` and a
zero-based five-digit ordinal. Per-chunk idempotency keys are these chunk IDs.

Errors: 409 `document is purged`; 413 for content over 5,000,000 UTF-8 bytes;
422 for empty or whitespace-only content. Secrets and metadata use the same
validation and errors as `/v4/memory/insert`. Queue and maintenance failures
use the existing admission errors below. See [Versioned documents](#versioned-documents)
for validity dates and out-of-order history rules.

### Upload a file with `POST /v4/documents/upload`

Send `multipart/form-data` with one `file` and the same scope, document ID,
title, and source fields as `POST /v4/documents`. Pass `metadata` as a
JSON-encoded object. You can also pass `valid_from` and `valid_to` as
individual form fields. Sessionless uploads require dataset `WRITER` access and
`SESSION_CREATE` for the `agent_id`.
The response is the same HTTP 202 admission receipt as for text documents.

Supported extensions are `.pdf`, `.docx`, `.udf`, `.xlsx`, `.csv`, `.txt`, and
`.md`. PDF uses the existing text layer and records `page_count` and
`empty_page_count`. DOCX preserves paragraph and table order. XLSX and CSV use
the first populated row as headers and render subsequent cells as `Header: value`
lines with 1-based row locations. TXT, CSV, and Markdown use UTF-8. The file
limit is 50 MB and the extracted text limit is 5,000,000 UTF-8 bytes. When
`MESA_KEEP_ORIGINALS=true` (the default), Core stores each uploaded file's
original bytes content-addressed by SHA-256 under the storage root (up to
`MESA_ORIGINAL_MAX_MB`, default `100` MB). Exceeding any size limit returns
HTTP 413. Unsupported, encrypted, malformed, and textless files return HTTP 422.

### Document original file: `GET /v4/documents/{document_id}/original`

Streams the retained original uploaded bytes for a revision (default: `ACTIVE`,
or specify `revision_id`) with its stored `Content-Type`, attachment
`Content-Disposition`, `X-Content-Type-Options: nosniff`, `ETag`, and
`X-MESA-Original-SHA256`. Pass query parameters `tenant_id`, `workspace_id`,
`dataset_id`, and optional `revision_id`. Requires dataset `READER` role.
Text-only ingests and uploads made with `MESA_KEEP_ORIGINALS=false` have no
original and return HTTP 404. Purged documents return HTTP 409, and purging a
document removes its original blob from disk once no other revision references
the same SHA-256. Original blobs are included in offline backups, restores, and
projection rebuilds.

### Document status: `GET /v4/documents/{document_id}`

Returns document metadata (`document_id`, `tenant_id`, `dataset_id`, `title`,
`status`, `has_original`, `created_at`) and every revision with its `status`,
validity dates (`valid_from`, `valid_to`), `has_original` (plus optional
`original_filename`, `original_content_type`, `original_size_bytes`, and
`original_sha256` when retained), chunk counts by state (`total_chunks`,
`chunks_by_state`), high-level `stage` (one of `admitted`, `processing`,
`indexed`, `active`, `failed`, `superseded`), and, when failed,
`error: {"code": ..., "message": ...}` carrying a plain-English message mapped
from the failure class (never stack traces or internal IDs). Pass query
parameters `tenant_id`, `workspace_id`, and `dataset_id`. Requires dataset
`READER` role. To delete/purge a document, use
`DELETE /v4/catalog/documents/{document_id}` (see [V4 catalog](#v4-catalog)).

### Document text: `GET /v4/documents/{document_id}/text`

Returns a revision's full text (default: `ACTIVE`) or a character slice
(`start` / `end`), rebuilt from `source_chunks` in ordinal order, together with
`locations`: a list of `{start, end, page, sheet, row_start, row_end}` entries
covering the returned character range for PDF, XLSX, and CSV uploads (empty
list when the revision has no file coordinates). Pass query
parameters `tenant_id`, `workspace_id`, `dataset_id`, optional `revision_id`
(including historical `SUPERSEDED` revisions), and optional `start` / `end`
non-negative character offsets (`start <= end`). Requires dataset `READER`
role. Purged documents return HTTP 409; unknown documents or revisions return
HTTP 404. To delete/purge a document, use
`DELETE /v4/catalog/documents/{document_id}` (see [V4 catalog](#v4-catalog)).

Each search result and context source item carries stable citation fields:
`document_id`, `revision_id`, `revision_number`, `chunk_id`, and
`span` (`{"start": int, "end": int}` character offsets inside the revision's
full text so `text[span.start:span.end]` reproduces the passage). Chunks
written through `/v4/memory/insert` carry `span` `0..len(chunk)`. PDF citations
include a 1-based `page` number. XLSX and CSV citations include `sheet` and the
inclusive 1-based `row_start` and `row_end` from the original file.

### Versioned documents

Documents that change over time (such as amended laws or policies) can carry
optional validity bounds in `metadata`:

- **Sending dates**: pass `metadata.valid_from` (and optional `metadata.valid_to`)
  on `POST /v4/documents` (or via SDK/MCP ingest) as ISO-8601 timestamps with a
  timezone offset (for example `"2024-01-01T00:00:00Z"` or
  `"2024-01-01T03:00:00+03:00"`). Date-only strings, naive timestamps, and
  `valid_from >= valid_to` are rejected with HTTP 422 before any chunk is
  written. Accepted timestamps are stored normalized to UTC.
- **Half-open intervals (`[valid_from, valid_to)`)**: a revision is valid at
  `valid_at` when `valid_from <= valid_at < valid_to` (empty `valid_from` means
  since always; empty `valid_to` means still in force). On an exact amendment
  instant `valid_at == T`, only the new revision starting at `T` matches. Range
  filters (`valid_from`, `valid_to`) use the same open-end overlap rule.
  Searches without a date return `ACTIVE` revisions only.
- **Revisions in any order**: when a document's revisions carry `valid_from`,
  validity order rather than upload order determines history:
  - A revision with a later `valid_from` supersedes the `ACTIVE` revision when
    all chunks commit and sets the predecessor's `valid_to` to the new
    `valid_from`.
  - A revision with an earlier `valid_from` is stored as history: its
    `supersedes_revision_id` stays `null` so the `ACTIVE` head does not move.
    When all chunks commit, it becomes `SUPERSEDED` with `valid_to` equal to the
    next revision's `valid_from`, and the preceding revision (if any) moves its
    `valid_to` to the new `valid_from`. History chunks never enter the undated
    persistent BM25 index; their vectors are eligible only for dated searches.
  - Uploading a new revision with a `valid_from` equal to an existing revision
    returns HTTP 409. Uploading an undated revision to a document that already
    has a dated revision returns HTTP 422. Undated documents behave as before.
- **Point-in-time search example**:

```json
{
  "session_id": "sess_012345",
  "dataset_ids": ["legislation"],
  "query": "TCK m. 1 gecikme faizi",
  "valid_at": "2023-06-01T00:00:00Z",
  "limit": 5
}
```

- **Result fields**: every search result (HTTP `/v4/memory/search`, SDK, and MCP
  `mesa_recall`) and every context source entry (`canonical_memories` on
  `GET /v4/sessions/{session_id}/context`) includes additive `revision_number`,
  `valid_from`, and `valid_to` fields (`""` when unset).

### Actionable errors

Catch `MesaAPIError` to inspect `status_code`, `error` and `detail`. HTTP bodies
also include `retryable`; the SDK does not automatically retry HTTP failures.
Rejected request values and internal route paths are omitted from validation
errors. For example, a non-string search query returns HTTP 422:

```json
{"error":"VALIDATION_ERROR","detail":"body.query: Input should be a valid string","status_code":422,"retryable":false}
```

| Response | Next step |
|---|---|
| 401 `UNAUTHORIZED` | Supply the issued MESA key, not the provider key |
| 403 `ACCESS_DENIED` | Check tenant/dataset roles, agent grant and session scope |
| 404 `NOT_FOUND` | Check the ID and credential scope; hidden objects may also return 404 |
| 409 `SESSION_INACTIVE` | Start an authorized active session before new writes |
| 409 `IDEMPOTENCY_CONFLICT` | Reuse the original payload with that key, or use a new key for new content |
| 409, detail `document is purged` | Re-using a purged document ID is not supported; use a new document ID |
| 422 `VALIDATION_ERROR` | Correct the named field/format; timestamps need a timezone |
| 503 `BACKEND_UNAVAILABLE`, detail `canonical_processing_unavailable` | Run one combined owner; non-combined profiles cannot ingest V4 |
| 503, detail `vector_backend_unavailable` | Check provider credentials, embedding identity and backend readiness |
| 503, detail `queue_over_capacity` / `maintenance_pending` | Respect `Retry-After` when present and wait for capacity/maintenance |

Failed background processing is reported by mutation status even when the insert
returned 202. Inspect its failure/projection fields; an admission response or an
empty early search does not establish successful processing. Startup
configuration errors appear in the server terminal before readiness; see
[configuration](configuration.md#environment-file-and-first-startup).

List catalog çağrıları burada açıkça belgelenmiş pagination garantisi sunmaz;
response/schema'yı inceleyin. İlk catalog/ACL ve credential ön koşulları dahil
çalıştırılabilir örnek [Getting started](getting-started.md) içindedir.

Canonical V4 insertion requires the combined processing consumer. With models
off, it stores records with a `SKIPPED` VECTOR lane and finds them through BM25.
Enabling embedding later backfills skipped lanes without hiding committed records.

The [OpenAPI snapshot](reference/openapi.json) is a generated reference.
Use the running app's `/openapi.json` and route/schema source for the exact
checkout; do not infer snapshot freshness from this page. Generating a schema
without server startup does not exercise authentication or runtime behavior.

<a id="cli"></a>

## CLI commands

The entry points are declared in `pyproject.toml`. Run `.venv/bin/<command>
--help` after the locked install. These commands do not have a universal
`--version`; read package metadata with:

```bash
.venv/bin/python -c "from importlib.metadata import version; print(version('mesa-memory'))"
```

| Command | Scope |
|---|---|
| `mesa-v4-admin` | Offline credentials and ACL provisioning; defaults to `MESA_STORAGE_ROOT/rbac_policy.db` |
| `mesa-recovery` | Trusted-root checksummed backup, validate and new-root restore |
| `mesa-v4-rebuild` | Offline full-root projection rebuild/adoption; never an online worker |
| `mesa-mcp` | Direct V4 stdio server; client tool approval and API key grants, no local control-plane database |
| `mesa-mcp-gateway` | Optional advanced HTTP/Streamable HTTP control gateway (policies, approvals, audit) |
| `mesa` | Local CLI (`start`, `setup`, `add`, `search`, `ask`, `summarize`, `delete`, `status`, `mcp-config`, `mcp config <client>`, `operations`) |

### Admin bootstrap

```bash
.venv/bin/mesa-v4-admin --help
.venv/bin/mesa-v4-admin grant-role --principal docs-principal --tenant docs-tenant --role OWNER
.venv/bin/mesa-v4-admin grant-agent --principal docs-principal --agent docs-agent --permission SESSION_CREATE
```

Use these only against the intended stopped/new policy database. `issue-key`
prints the credential once; `rotate-key --key-id` revokes/replaces it.
`grant-control` assigns `ADMIN`. `grant-dataset-permission` explicitly assigns
`PURGE`/`ROLLBACK`; role inheritance alone does not give those operations.
Dataset role grants require both `--workspace` and `--dataset`. Corresponding
`revoke-role`/`revoke-dataset-permission` remove authorization.

### Recovery, rebuild and MCP

Use [operations](RUNBOOK.md) and [rebuild](v4-rebuild-runbook.md) for safety,
trusted paths, locking, status, retry/lease, exit codes and retained generations.
Never use arbitrary raw-store cleanup as a CLI substitute.
[MCP](../README_MCP.md) describes binding credentials, encryption and local
operator approval. `mesa operations approve/reject` acts on durable operation
IDs with server-side ADMIN authority; it does not bypass gateway policy.

`python -m mesa_memory.runtime_entrypoint` selects the explicit runtime profile;
there is no `mesa serve` command. `mesa-benchmark` belongs to the separate
benchmark project and is not installed by this Core package.


<a id="mcp-control-api"></a>

## MCP control API

MCP istemcilerini, bağlantıları, credential özetlerini ve onayları yönetmek için
sunucu tarafı control API kullanılır. Kaynaklar `mesa_api/routers/control/router.py`,
`mesa_mcp/gateway/` ve `mesa_storage/control/` dizinlerindedir.

### Yetki ve erişim

API prefix'i `/control/mcp`'dir. Her çağrı aktif authenticated principal ve
server-side `ADMIN` rolü gerektirir. Loopback erişimi bu yetkiyi otomatik vermez.
Credential özetleri plaintext token içermez. Gateway transport/binding credential
ayrı bir yetki sınırıdır. Uzak erişimde authenticated reverse proxy kullanılır.

### Mevcut route'lar

| Method | `/control/mcp` altındaki path | İşlev |
|---|---|---|
| POST/GET | `/clients` | Client oluştur/listele |
| GET | `/clients/{client_id}` | Client ayrıntısı |
| PUT | `/clients/{client_id}/enabled` | Enable/disable (`enabled` query) |
| GET | `/clients/{client_id}/bindings` | Project/dataset bindings |
| GET | `/connections` | Aktif bağlantılar |
| GET/POST | `/settings` | Ayarlar; POST `key` ve `value` query alanları |
| GET/POST | `/policies` | Politika kuralları |
| GET | `/managed-clients` | Codex/Antigravity güvenli binding/credential özeti |
| POST | `/credentials/{credential_id}/revoke` | Credential iptali |
| GET | `/activity`, `/activity/{call_id}` | Bounded aktivite listesi/ayrıntısı |
| GET | `/approvals`, `/approvals/pending` | Onay listesi |
| POST | `/approvals/{approval_id}/decide` | Yetkili karar |
| GET | `/overview` | Aggregate durum |

Canlı OpenAPI, parametre ve şemaların son kaynağıdır. Bu API bir web arayüzü
sunmaz; kaldırılmış dashboard ve showcase uygulamalarını başlatmak gerekmez.

### Gateway ve onay yaşam döngüsü

Gateway, bağlantıya bağlı kimlik bilgileriyle `/mcp` üzerinden Streamable
HTTP sunar. `MESA_MCP_PROFILE` araç listesini ve kabul edilen çağrıları
belirler. HTTP Host ve Origin denetiminden geçen bağlantılarda Core izinleri
ve gateway politikası uygulanır.

Onay bekleyen yazma işlemi, bir `operation_id` ile döner. Etkin bir client
ve binding için `mesa operations approve` veya `mesa operations reject`
komutu, ADMIN rolüne sahip operatörün kararını kaydeder. Gateway onaylanan
işi yürütür. Aynı idempotency key, aynı işlemi döndürür. MCP araçları onay
kararı veremez.

Control API'nin `POST /control/mcp/approvals/{approval_id}/decide` yolu
`approval_id`, operatör CLI'si `operation_id` kullanır.
[Profiller ve bağlantı örnekleri](../README_MCP.md)

### Kanıt sınırı

Aktivite kaydı context yanıtının teslim edildiğini gösterebilir; modelin o
bilgiyi gerçekten kullandığını veya cevabın doğruluğunu kanıtlamaz. İnsan
onayı Core V4 `human_review` legal capability bayrağına eşit değildir.
