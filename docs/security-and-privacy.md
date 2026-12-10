# Security and privacy

## Threat model and deployment boundary

Core enforces authenticated principals, scoped catalog/session access and
ownership-aware storage operations. An operator with filesystem access or
control over the process/credentials is outside that application boundary.
Embedded SQLite and LanceDB data is not encrypted at rest by Core; use reviewed
volume encryption and restrict OS permissions, backups and network access.

V4 keys are `key_id.secret`; the registry stores salted scrypt hashes, supports
rotation/revocation and binds principal identity server-side. Provision tenant
roles, agent permission and dataset purge/rollback permission explicitly.
Revalidate roles for each request; user metadata grants no authority.

Tenant → workspace → dataset roles inherit downwards. Sessions bind immutable
dataset membership and agent context. Negative isolation contracts cover SQL,
vectors, graph and historical mutation management; passing tests is not an
absolute guarantee against every possible leak.

## Network and authentication

Versioned memory routes, `/v1/chat/completions`, `/health` and `/metrics`
require an API key. `/health/init` is a public readiness probe and is exempt
from rate limiting. OpenAPI, Swagger and Redoc are not protected by the
memory-router authentication dependency. Cross-origin browser access (CORS) is
disabled by default (no `Access-Control-Allow-Origin` header is emitted).
Per-minute (`MESA_RATE_LIMIT_PER_MINUTE`, default `60`), SQLite-backed daily
(`MESA_DAILY_REQUEST_LIMIT`, default `10000`) rate limits per authenticated
principal are enforced whenever `MESA_RATE_LIMIT_ENABLED=true` (enabled by
default in `docker-compose.v4.yml`). Failed logins are not throttled per IP, so
wrong keys from a shared proxy address never block valid keys; add IP limits at
the reverse proxy if needed. Configure an authenticated reverse proxy,
TLS and access policy for nonlocal deployments.
Compose publishes loopback only; the normal runtime launcher binds `0.0.0.0`
inside the process/container. Do not expose its port without a network boundary.

Control-plane routes require an active principal with `ADMIN`; MCP gateway
credentials additionally bind a client/workspace. Gateway encrypted approvals
and bridge spools are separate from canonical memory storage. Protect the
Fernet key and local XDG environment files; do not reuse a shared gateway token.

Approvals and the control-plane audit belong to the HTTP MCP gateway. Direct
`mesa-mcp` stdio creates no local database and relies on the MCP client's tool
approval and the MESA API key's grants for access to Core.

## Untrusted data and logs

Exact source content remains data. Context uses `UNTRUSTED_MEMORY_EVIDENCE`
JSON records; prompt injection detection/rendering is not proof that a downstream
model will ignore malicious instructions. Review consumers, tool authority and
output handling. API bounds and source-file containment checks reduce abuse;
they do not establish document truth or a legal opinion.

### Document purge and physical reclaim

`DELETE /v4/catalog/documents/{document_id}` (and `mesa delete` / `mesa_forget`)
performs **logical erasure** of the document from MESA's live stores:

- **Removed on purge and worker drain:**
  - Source text, extracted passages, titles, `external_ref` / `source_ref` paths
    and URIs, caller metadata, validity dates (`valid_from`, `valid_to`),
    content/declared/manifest hashes, chunk offsets and dispatch payload byte
    sizes, legal items and legal identities, error fields on raw logs / dispatch
    / mutations / pipeline runs / projections, and unshared entities, entity
    aliases, external IDs, assertions, FTS5 entries, and current-version LanceDB
    vectors.
  - Caller-supplied document/revision/chunk aliases in `v4_catalog_identities`
    and caller `idempotency_key` values in `v4_idempotency_receipts` are replaced
    with non-reversible per-store HMAC fences (revision/chunk aliases are deleted)
    so retries receive HTTP `409 document is purged` without exposing old
    admission identifiers or caller keys. Legacy upgraded stores whose physical
    IDs copied caller names verbatim are atomically rekeyed to random internal
    IDs.
  - Unreferenced original blobs under `originals/` are durably queued for unlink
    in the same transaction and retried automatically; stranded temp/orphan files
    are reconciled under the writer fence.
  - Every write path (document creation/backfill, revision creation, source-chunk
    admission, memory insert, whole-document upload, and late audit writes)
    refuses a purged parent.
- **Retained in the tombstone allowlist:**
  - Only the opaque random internal ID (not derived from content or URI),
    `PURGED` state, timestamps (`created_at`, `purged_at`), and the acting
    principal (`purged_by_principal_id`).
  - Fields and assertions still owned by another live document remain intact and
    searchable for that surviving owner, with provenance reassigned off the
    erased document.
  - On upgraded stores, legacy rows with `NULL` dataset/document provenance
    cannot be attributed safely; purge reports their counts in
    `unattributable_legacy_records` and never guesses by free-text matching.
- **Physical reclaim and out-of-scope copies:**
  - Logical erasure does not rewrite historical LanceDB table versions,
    pre-existing SQLite WAL pages held by concurrent readers, superseded rebuild
    generations, or rebuild backups during the hot purge request. Run explicit
    physical reclaim (`POST /v4/admin/reclaim`, requiring tenant `OWNER` or
    control `ADMIN`; SDK `client.reclaim()` / `Mesa.reclaim()`; CLI
    `mesa reclaim`) after purges and worker drain (typically during a quiet
    window or on a KVKK compliance schedule). Reclaim acquires exclusive
    ownership, compacts LanceDB and deletes old table versions, runs
    `PRAGMA wal_checkpoint(TRUNCATE)` and explicitly reports `busy` if another
    reader holds a snapshot, deletes superseded rebuild generations, MESA-made
    rebuild backups and leftover `kuzu_db` files, then verifies by ID that no
    purged row or vector remains readable in any remaining version. Re-running
    reclaim after a busy reader closes or when nothing remains is safe and
    idempotent.
  - Copies outside MESA's store (user-managed backups, filesystem snapshots,
    other machines, or text already sent to an external LLM provider or client)
    are outside Core's erasure boundary and must be governed by your own
    retention policy.

If you use the gateway, purge through the gateway; purges made directly
against Core (HTTP, CLI, stdio MCP) do not clean the gateway's own records.
A gateway-originated purge clears affected operation responses, caller keys,
document identifiers and approval payloads from its live ledger. Its operation
status retains the opaque operation ID and state needed for polling.

Avoid query/source content, credentials, raw model output and claim tokens in
logs. IDs and aggregate diagnostics still reveal operational metadata and need
access/retention policy. Historical reports may contain deployment details;
they are not public defaults or evidence that those endpoints are safe to use.

`MESA_EXTERNAL_PROVIDER_ENABLED=false` fences canonical external model/provider
calls; local model provisioning/download and browser fonts are separate network
concerns. `MESA_ZERO_COST_MODE` is provider selection, not a complete air-gap or
exfiltration guarantee. Preserve validation assurance when selecting local models.

With the external switch off, `ollama` and `openai_compatible` (LLM and
embedding) can use only HTTP(S) URLs whose host is `localhost`, `127.0.0.1`,
`::1` or `host.docker.internal`. The last name means the Docker host, allowing
a container to reach its host's model server. Other hosts, including private
LAN addresses, are blocked. The same rule checks the effective embedding URL,
including `MESA_EMBEDDING_BASE_URL` overrides and `MESA_LLM_BASE_URL` fallback.
Local `openai_compatible` endpoints need no API key; clients send `local` when
none is configured. `openai`, `claude`, `anthropic` and `hosted` remain blocked
regardless of URL. Enabling external providers permits remote model endpoints;
remote OpenAI-compatible endpoints still require a configured provider key.

## Responsible reporting and supply chain

Follow [SECURITY.md](../SECURITY.md) for private reporting. CI checks secrets,
dependency/image vulnerabilities and SBOMs; release requires same-commit evidence
and artifact attestation verification. A local string scan does not replace those
checks. Store real keys in a secret manager and keep `.env` out of Git.
