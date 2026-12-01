# MESA 0.11.0 release notes

MESA 0.11.0 adds scoped MCP profiles and tools for tracing search results back
to the exact source revision. Core also retains original uploads, reports
file locations and handles upload retries and provider failures more clearly.

## MCP

- `mesa-mcp` defaults to `read`. The `write` profile adds remember and improve.
  The `admin` profile adds purge, rollback, replay and dataset creation. Run
  `mesa mcp config <client> --profile <profile>` to generate a local client
  configuration with a separate scoped credential stored in `MESA_HOME`.
- List datasets and documents, inspect revision status and validity, and
  follow a search citation to its text range or batch up to ten passages.
  Recall includes document metadata, file locations, validity filters and
  legal items when available. Context responses include canonical citations.
  Mutation status reports whether a write committed or failed.
- Tools provide titles, annotations, output schemas, structured JSON and a
  JSON text fallback. The tool catalog exposes ask and summarize when Core
  has a language model configured. Model-backed operations default to a
  120-second MCP timeout.
- Purge and rollback request user confirmation through MCP elicitation by
  default; set `MESA_MCP_CONFIRM_DESTRUCTIVE=false` to skip server elicitation
  and rely on host tool approval. Corrections to multi-chunk documents are
  refused. The HTTP gateway enforces Host and Origin allowlists and dispatches
  the tools it advertises for its profile. The stdio bridge has been removed.

[MCP tools, profiles and client examples](../README_MCP.md)

## Core and SDK

- Sync and async file uploads rewind the file before retrying. Queue-capacity
  failures return `Retry-After`. Ask and summary provide safe provider
  busy, quota, authentication or connection errors and a retry interval
  when known.
- `MESA_ANSWER_MAX_TOKENS` controls answer and summary output length. It
  defaults to 1024 and accepts values from 256 to 8192. The OpenAI-compatible
  chat route also honors a bounded request `max_tokens`.
- Search, ask, context and text work with a reader key when the required
  scope permissions are present. The read helpers use existing catalog
  scope without creating sessions. Adaptive context works with a configured
  model even when extraction is off.
- Dataset listings add document and not-ready counts. Character-range reads
  include PDF page or spreadsheet sheet and row locations where available.
  CSV uploads retain headers with row groups. PDF uploads record total and
  empty pages, and report when all pages lack extractable text.
- Uploaded originals are stored by SHA-256 and linked to their revisions.
  A reader can stream a retained original from
  `GET /v4/documents/{document_id}/original`. Originals default on with
  `MESA_KEEP_ORIGINALS=true` and a configurable cap in `MESA_ORIGINAL_MAX_MB`
  (default 100). Purge deletes bytes when their last revision reference is
  removed. Backup, restore and rebuild carry retained originals forward.

[Core API reference](api-reference.md)

## Upgrade

Back up the existing MESA home and storage before starting 0.11.0. Startup
applies the storage migration. Existing revisions without retained originals
remain readable as text. Regenerate local MCP configurations to move from
embedded API keys to profile credential files. Choose `write` explicitly if
the client stores or corrects notes.

[Release procedure](release.md)
