# MESA MCP

MESA lets an MCP client search a dataset, open the cited revision and verify the
source text. The local `mesa-mcp` server uses stdio. A separate HTTP gateway
supports deployments that need binding credentials and operator approvals.

## Connect Claude Code or Codex

Run `mesa start`, then generate the configuration for the profile you want.
Paste Claude Code's JSON into the project's `.mcp.json` or use the client's
MCP configuration workflow. Paste the Codex TOML into the Codex configuration
used for that session.

| Profile | Claude Code | Codex |
|---|---|---|
| `lite` | `mesa mcp config claude-code --profile lite` | `mesa mcp config codex --profile lite` |
| `read` (default) | `mesa mcp config claude-code --profile read` | `mesa mcp config codex --profile read` |
| `write` | `mesa mcp config claude-code --profile write` | `mesa mcp config codex --profile write` |
| `admin` | `mesa mcp config claude-code --profile admin` | `mesa mcp config codex --profile admin` |

The command creates a scoped credential for that profile in
`$MESA_HOME/mcp-<profile>.json` and prints a configuration without a key.
`MESA_HOME` defaults to `~/.mesa`. The local server loads that profile's key if
`MESA_API_KEY` is unset. For an explicitly configured API, supply a dedicated
key through the client's environment and set `MESA_BASE_URL`,
`MESA_TENANT_ID`, `MESA_WORKSPACE_ID`, `MESA_DATASET_ID` and `MESA_ACTOR_ID`
as needed. The profile and Core permissions both apply.

## Tools and permissions

| Profile | Tools | Local Core permissions |
|---|---|---|
| `lite` | `mesa_recall`, `mesa_read_passages`, `mesa_read_text`, `mesa_list_documents` | Same `READER` grants as `read` |
| `read` | `mesa_health`, `mesa_list_datasets`, `mesa_list_documents`, `mesa_get_document`, `mesa_recall`, `mesa_read_text`, `mesa_read_passages`, `mesa_get_context`, `mesa_get_mutation_status` | Workspace `READER` and the configured actor's `SESSION_CREATE` permission for sessionless retrieval |
| `write` | Read tools plus `mesa_remember` and `mesa_improve` | Workspace `WRITER` and `SESSION_CREATE` |
| `admin` | Write tools plus `mesa_forget`, `mesa_rollback`, `mesa_replay` and `mesa_create_dataset` | Workspace `OWNER`, `SESSION_CREATE`, and `PURGE` and `ROLLBACK` on the default dataset. Core grants those dataset permissions to the creator of each new dataset. |

`mesa_ask` and `mesa_summarize` are available in `read`, `write`, and `admin` when Core has a
language model configured for the authorized scope. They use that model to
generate the result. For a local installation, run `mesa setup` and restart
`mesa start` to configure it. `mesa_health` reports whether these tools are
available. [Model setup](docs/configuration.md#local-model-setup)

The host receives a destructive-action hint for purge, rollback and correction.
Hosts choose how to present tool approvals. Purge and rollback also require a
user response through MCP form elicitation by default. A client that cannot
show this prompt receives a refusal. Set `MESA_MCP_CONFIRM_DESTRUCTIVE=false`
in the MCP server environment to rely on host approval for these operations.
`mesa_improve` accepts corrections to single-chunk revisions. Use the Core
document ingestion command for a full replacement of a multi-chunk source.

## Verify a source

1. Use `mesa_list_datasets` to discover authorized datasets and their document
   counts. `mesa_list_documents` accepts `limit` (1–100) and `offset`, and
   returns `has_more`.
2. Use `mesa_recall` to search. A date like `2026-01-01T00:00:00Z` in
   `valid_at` selects the revision valid at that time. A hit can carry a
   document title, revision, character span and PDF page or spreadsheet rows.
3. Pass the hit's `dataset_id`, `document_id`, `revision_id`, `span.start` and
   `span.end` to `mesa_read_text` using top-level `start` and `end`. Add
   `context_chars` for adjacent text. `mesa_read_passages` accepts up to ten
   such locators. Both tools cap the total requested range at 20,000 characters
   including surrounding text.

Stdio recall accepts either `query` or `queries` with one to four strings of up
to 2,000 characters each. Batch results interleave the ranked hits under one
limit and keep the first occurrence of each passage. `has_more` reports truncation of any query or the
combined results, and `degraded_sources` combines diagnostics from every query.

`mesa_get_document` reports revision validity, readiness, any ingest failure,
and whether an original is retained. For bytes use the
[Core original-file endpoint](docs/api-reference.md). To ingest a file, use
`mesa add <file>`.

MCP results carry an object in `structuredContent` and the same JSON in a
text block. Text, titles, file labels and model prose are marked as untrusted
evidence. Character offsets refer to the underlying revision text before that
wrapping. For a failed call, read `error.code` and `error.details` for the
server detail, retry interval and next step when available.

Set `MESA_MCP_OUTPUT_MODE=compact` in the stdio server environment to shorten
results from recall, text and passage reads, and document listings. Compact
output keeps source locators and the same untrusted-evidence wrapping.

Non-LLM requests default to 10 seconds. Ask, summarize and adaptive context
default to 120 seconds. Set `MESA_MCP_READ_TIMEOUT_SECONDS` or
`MESA_MCP_LLM_TIMEOUT_SECONDS` in the MCP server environment to adjust them.

## HTTP gateway

`mesa-mcp-gateway` exposes Streamable HTTP at `/mcp`. It serves the
binding-scoped gateway catalog for the configured `MESA_MCP_PROFILE`. Gateway
writes use an idempotency key and return an operation ID. Use
`mesa_get_operation_status` to poll. A separate operator with the Core
`ADMIN` control role decides pending operations through
`mesa operations approve` or `mesa operations reject`.

If you use the gateway, purge through the gateway; purges made directly
against Core (HTTP, CLI, stdio MCP) do not clean the gateway's own records.
After a gateway purge, the affected operation status returns only the
operation ID and state.

Set `MESA_GATEWAY_CONTROL_DB` and `MESA_GATEWAY_ENCRYPTION_KEY` for the
deployment. Provision a client token with `mesa-mcp-gateway credential issue`
and pass it through the client's bearer-token configuration. Loopback hosts are
allowed by default. For other hosts or browser clients set
`MESA_GATEWAY_ALLOWED_HOSTS` and `MESA_GATEWAY_ALLOWED_ORIGINS` as JSON arrays.

[Gateway authorization and operator controls](docs/api-reference.md#mcp-control-api)
