# Agent Playbook

> A condensed, example-first guide for AI agents using the `markdown_web_browser` API. Read `README.md` for marketing + setup; this file is the contract you program against.

## Canonical agent workflow

`mdwb agent` provides a common result contract for `capture`, `watch`, `search`,
`summarize`, `todos`, `extract`, and `cite`. Each command defaults to one JSON
object on stdout. Use `--text` for human-readable output. On the machine that runs
the server, `mdwb agent doctor` starts the browser, reads a test image and names
what to fix (`not_ready`).
Set `API_BASE_URL` and `MDWB_API_KEY` in the environment, or pass `--api-base`
to a command. Authentication and ownership checks are those of the public API.

```bash
# Submit, wait for completion, and include Markdown plus its SHA-256 digest.
mdwb agent capture https://example.com/report --ocr-policy focr > capture.json
JOB_ID=$(jq -r '.data.job_id' capture.json)

# Resume a pending capture, or inspect it once without waiting.
mdwb agent watch "$JOB_ID" --timeout 300
mdwb agent watch "$JOB_ID" --once

# Search all accessible captures, or scope the search to this capture.
mdwb agent search '"revenue grew"' --job-id "$JOB_ID" > search.json
jq -r '.next_actions[]' search.json

# Cite the exact returned excerpt against the same Markdown revision.
mdwb agent cite \
  --markdown-sha256 "$(jq -r '.data.matches[0].markdown_sha256' search.json)" \
  -- "$JOB_ID" "$(jq -r '.data.matches[0].quote' search.json)"

mdwb agent summarize "$JOB_ID" --sentences 5
mdwb agent todos "$JOB_ID" --limit 8
mdwb agent extract "$JOB_ID"
```

`capture --no-wait` returns immediately after submission. `watch` polls until a
terminal state or its wait budget expires; it emits one final result, rather
than an event stream. A wait timeout does not cancel the remote capture.
The returned job ID and `next_actions` let another process continue the work.
An explicit API endpoint is carried into continuation commands. URL userinfo,
query parameters, and fragments are omitted from those commands; keep
authentication in `MDWB_API_KEY` when following them.

### Keep a local OCR workflow across linked pages

An explicit `--ocr-policy` on `agent capture` is retained in its generated
`watch`, `links`, and `follow` continuations. A CPU-only workflow can therefore
capture another page without accidentally switching to the server's default
recognizer. You can also select the policy while inspecting an existing capture:

```bash
mdwb agent links "$JOB_ID" --ocr-policy tesseract --query report
mdwb agent follow "$JOB_ID" "$LINK_INDEX" --links-sha256 "$LINKS_SHA256" \
  --ocr-policy tesseract --profile research --priority high --no-cache
```

`links --ocr-policy` and `watch --ocr-policy` only configure their generated
navigation commands; they do not submit OCR work or modify the observed job.
Link pagination and stale-list recovery retain that selection. Without an
explicit selection, a new capture uses the server's normal policy.

`follow` accepts `--profile`, `--ocr-policy`, `--priority`, `--cache/--no-cache`,
and `--capture-mode` for the destination. A lost admission response produces a
retry command retaining the exact settings, link digest, and idempotency key.
Saved logins are selected explicitly for each destination: source metadata
cannot nominate a profile, and a successful capture's further navigation
commands do not automatically attach that login to another site.

### Envelope and exit codes

The Pydantic contract is `app.schemas.AgentEnvelope`. Its `schema` field is
`mdwb.agent.v1`; every result includes `verb`, `ok`, `status`, `started_at`,
`finished_at`, `elapsed_ms`, `data`, `diagnostics`, `warnings`, and `next_actions`.
`AgentEnvelope.model_json_schema(by_alias=True)` provides its JSON Schema.

| Exit | Status | Meaning |
|---|---|---|
| `0` | `complete` | The requested operation completed. |
| `2` | `partial` | Useful data or a continuation exists; inspect warnings. `ok` remains true. |
| `1` | `error` | The operation failed or refused the request. `ok` is false and `diagnostics.error` gives a code and message. |

Handle exit `2` explicitly in shell scripts using `set -e`. Examples include a
pending capture, a wait timeout, an incomplete capture manifest, unreadable
search artifacts, or a citation with tile support only. Invalid CLI syntax
is reported by the command parser before an operation begins.

### Evidence and limits

Search forwards the complete public search response, including `total_scanned`,
`total_matched`, `returned`, and `unreadable`. Each match carries the literal
`quote`, half-open character offsets `match_start` and `match_end`, and the
SHA-256 of the captured Markdown. Generated cite commands quote arguments for
a POSIX shell, protect option-like excerpts with `--`, and require that digest.
A changed capture produces `stale_capture`; search it again before citing.

A citation verifies its source tile and reports tile and Markdown digests.
Unique DOM support adds a pixel band and highlight URL. Tile-only support
returns a partial result and does not claim a precise DOM band.

`summarize` extracts the first sentences of the article, without the menus above it;
it does not perform model synthesis or fact checking. `todos` extracts unfinished
checkboxes, explicit task lines, and bullets under headings that announce tasks. It does not invent tasks
from ordinary navigation or background bullets. Both skip generated source
comments, fenced code, and the marked Links Appendix. They return the source
Markdown digest so downstream consumers can track their input.

`extract` forwards the public endpoint's links, tables, and code blocks.
Backend/browser diagnostics are included only when the capture manifest
actually records them. These commands do not establish production OCR quality,
provider availability, or a successful live browser capture by themselves.

## 1. Get oriented in one HTTP call

```bash
curl -s http://localhost:8000/schema | jq
```

Returns ~5 KB of grouped intent (capture / live / artifacts / embed / control / observability), invariants, CLI mapping, and `agent_tips`. **Do this first** before exploring the OpenAPI schema.

## 2. Capture one URL (and reuse the cache)

```bash
# Submit + (optionally) stream
curl -s -X POST http://localhost:8000/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "reuse_cache": true}'
# Returns 202 + {"id": "abc...", "state": "PENDING", "cache_hit": false}

# Poll status
curl -s http://localhost:8000/jobs/abc
# Once state == "DONE", fetch the structured result
curl -s http://localhost:8000/jobs/abc/result.json | jq
```

The `cache_key` is content-addressed: `url + CfT + viewport + DSF + OCR model + profile_id`. Identical requests return `cache_hit: true` instantly.

## 3. Capture many URLs (one round-trip)

```bash
curl -s -X POST http://localhost:8000/jobs/batch \
  -H 'Content-Type: application/json' \
  -d '{
    "urls": ["https://example.com", "https://news.ycombinator.com", "https://github.com/python/cpython"],
    "reuse_cache": true,
    "tags": ["dataset:2026-q1", "team:research"]
  }'
# Returns 202 + BatchJobResponse with per-URL cache_hit + job_id
```

Each URL becomes its own job (visible in `/jobs`), so you can `GET /jobs/{id}` on any of them independently. Use this for "process this list of pages" workflows where you want amortized HTTP overhead.

## 4. Tag a job (for scoped follow-up queries)

```bash
# Tag a job after the fact
curl -s -X POST http://localhost:8000/jobs/abc/tag \
  -H 'Content-Type: application/json' \
  -d '{"tag": "reviewed"}'

# The same on the command line, or right with the capture
mdwb jobs tag abc high-priority
mdwb fetch https://example.com --tag high-priority

# Then scope a follow-up query
curl -s "http://localhost:8000/jobs?tag=high-priority&state=DONE&limit=50" | jq
```

Tags are persisted on the SQLite `runs` row, so they survive restarts.

## 5. Get the structured result (TOC + outbound links)

```bash
curl -s http://localhost:8000/jobs/abc/result.json | jq
```

Returns:
```json
{
  "job_id": "abc",
  "url": "https://example.com",
  "state": "DONE",
  "word_count": 412,
  "char_count": 2403,
  "sections": [
    {"level": 1, "heading": "Example Domain", "body": "...", "anchor": "example-domain", "tile_indices": []}
  ],
  "links": [
    {"href": "https://iana.org/domains/example", "text": "IANA", "source": "dom", "delta": "match"}
  ],
  "cache_hit": false,
  "profile_id": null
}
```

**Prefer this over `/result.md`** when you want a TOC or outbound-link list without re-parsing Markdown.

## 6. Depth-1 crawl (one seed → many pages)

```bash
curl -s -X POST http://localhost:8000/jobs/crawl \
  -H 'Content-Type: application/json' \
  -d '{
    "url": "https://news.ycombinator.com",
    "max_pages": 10,
    "max_depth": 1,
    "domain_allowlist": ["news.ycombinator.com", "ycombinator.com"],
    "respect_robots_txt": true
  }'
# Returns 202 + {"crawl_id": "crawl_abc", "queued_urls": [...]}

# Poll crawl status
curl -s http://localhost:8000/crawl/crawl_abc | jq
```

Each visited URL becomes its own job; depth-1 expansion reads the seed's `links.json` so anchors are the same ones the dashboard shows.

## 7. Embeddings search (semantic)

```bash
# You compute a 1536-dim float32 vector, then:
curl -s -X POST http://localhost:8000/jobs/abc/embeddings/search \
  -H 'Content-Type: application/json' \
  -d '{"vector": [0.012, -0.034, ...], "top_k": 5}'
```

Returns sections ranked by cosine distance. Sections are auto-extracted from the stitched Markdown at job time and persisted in `sqlite-vec`.

## 8. Webhooks beat polling for long captures

```bash
curl -s -X POST http://localhost:8000/jobs/abc/webhooks \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://myagent.com/cb", "events": ["DONE", "FAILED"]}'
```

POSTed to your URL on state transitions. HMAC-SHA256 signed with `WEBHOOK_SECRET` if configured.

## 9. Live event stream (SSE or NDJSON)

```bash
# Server-Sent Events (one event per state/manifest change)
curl -N http://localhost:8000/jobs/abc/stream

# NDJSON (cursor-based; great for tailing long captures)
curl -N "http://localhost:8000/jobs/abc/events?since=2026-01-01T00:00:00Z"
```

## 10. Recipes

### Bulk-archive a list of research papers

```bash
mdwb batch urls.txt --tag dataset:2026-q1 --reuse-cache --watch
# urls.txt: one URL per line, or use `-` for stdin.
```

### Watch a long crawl, then summarize when done

```bash
mdwb crawl https://example.com --max-pages 50 --watch --domain-allowlist example.com
# Each child is its own job. After it finishes:
mdwb jobs result <job_id> --json | jq '.sections[].heading'  # TOC
mdwb jobs embeddings search <job_id> --vector @query.vec.json  # semantic
```

### Tag-and-summarize for a specific question

```bash
# 1. Capture
mdwb fetch https://blog.example.com --tag q:pricing --watch
# 2. Get the structured result + a short agent summary
mdwb jobs result <id> --json
# 3. (Optional) Search for the most relevant section
mdwb jobs embeddings search <id> --vector @query.vec.json
```

## 11. CLI vs API quick reference

| You want | CLI | API |
|---|---|---|
| Submit one URL | `mdwb fetch URL --watch` | `POST /jobs` |
| Submit many URLs | `mdwb batch urls.txt --tag X` | `POST /jobs/batch` |
| Depth-1 crawl | `mdwb crawl URL --max-pages N` | `POST /jobs/crawl` |
| List jobs | `mdwb jobs list --tag X` | `GET /jobs?tag=X` |
| Tag a job | `mdwb jobs tag ID LABEL` | `POST /jobs/{id}/tag` |
| Structured result | `mdwb jobs result ID --json` | `GET /jobs/{id}/result.json` |
| Raw Markdown | `mdwb show ID` or `GET /jobs/ID/result.md` | `GET /jobs/{id}/result.md` |
| Live events | `mdwb events ID --follow` | `GET /jobs/{id}/events?since=...` |
| Embeddings | `mdwb jobs embeddings search ID --vector @v.json` | `POST /jobs/{id}/embeddings/search` |
| Schema discovery | `mdwb schema` | `GET /schema` |
| SLO rollup | `mdwb slo --json` | `GET /metrics/slo` |

## 12. Invariants (read these)

- `cache_key` = `url + CfT + viewport + DSF + OCR model + profile_id` (content-addressed; identical requests return instantly)
- OCR: Tesseract on the server after a default install; `olmOCR-2-7B-1025-FP8` (hosted) with a key; local vLLM/SGLang supported
- `long_side_px` = 1288 (2560 for Tesseract), `viewport_overlap_px` = 120
- Embedding dim = 1536 (float32)
- CfT (Chrome for Testing) is pinned; reduced motion + animations frozen for determinism
- Rate limit 429: honor `Retry-After` (2-4 s)

## 13. Common errors and what they mean

| Status | Cause | Fix |
|---|---|---|
| 404 | job_id not found | Confirm via `GET /jobs?url_contains=...` or `mdwb jobs list` |
| 409 | duplicate cache_key under active run | Wait for the active run or pass `reuse_cache=false` |
| 422 | URL validation failed | Must be `http://` or `https://`; non-empty; valid domain |
| 429 | rate limit | Honor `Retry-After`; for big batches add `crawl_delay_ms` or stagger |
| 500 | OCR backend unreachable | Run `mdwb doctor` on the server; it sends a test image through the engine and names the fix |
| 502 | host unreachable (during capture) | Network; retry with `reuse_cache=true` once the host recovers |

## 15. Round-4 surfaces (new in this round)

### Tag, compare, search, embed, slice — without re-rolling the job

```bash
# Multi-tag in one call
curl -X POST http://localhost:8000/jobs/$ID/tags -d '{"tags":["a","b","c"]}' -H 'Content-Type: application/json'

# Single-tag delete
curl -X DELETE http://localhost:8000/jobs/$ID/tag/some-tag

# Cancel an in-flight job
curl -X POST http://localhost:8000/jobs/$ID/cancel?reason=user+stop

# Diff two captures (sections + link sets)
curl -X POST http://localhost:8000/jobs/$A/diff -d '{"other_job_id":"$B"}' -H 'Content-Type: application/json'

# Full-text search across all stored Markdown
curl -X POST http://localhost:8000/jobs/search -d '{"query":"pricing","tag":"dataset:2026-q1"}' -H 'Content-Type: application/json'

# Deterministic embedding (no model weights)
curl -X POST http://localhost:8000/embeddings/text -d '{"text":"hello"}' -H 'Content-Type: application/json'
# Returns 1536-dim L2-normalized float32 vector
```

### Per-job surfaces

```bash
# Raw Markdown (no provenance comments) — perfect for LLM input
curl 'http://localhost:8000/jobs/$ID/result.md?raw=true'
curl 'http://localhost:8000/jobs/$ID/result.md/raw'   # alias

# Per-job SLO (vs. the global /metrics/slo)
curl http://localhost:8000/jobs/$ID/slo
curl http://localhost:8000/jobs/$ID/slo.json   # alias

# Per-source link breakdown (dom | ocr | both | other)
curl http://localhost:8000/jobs/$ID/links | jq '.counts, .by_source | keys'

# Single-shot event log dump
curl http://localhost:8000/jobs/$ID/events.json | jq '.count, (.events | length)'

# Artifact inventory (every file produced)
curl http://localhost:8000/jobs/$ID/artifacts | jq '.files[] | .path'
```

### Batch / multi-job ops

```bash
# Poll N job ids in one call (N <= 500) — replaces N HTTP round-trips for dashboards
curl -X POST http://localhost:8000/jobs/batch/status -d '{"job_ids":["a","b","c"]}' -H 'Content-Type: application/json'

# CLI equivalents
mdwb tags $ID list
mdwb tags $ID add high-priority
mdwb tags $ID rm high-priority
mdwb cancel $ID
mdwb batch-status a b c
mdwb events-json $ID > events.json
mdwb links $ID --json | jq '.counts'
mdwb artifacts $ID --json
mdwb schema.json --out /tmp/schema.json   # offline reference
```

## 17. Round-6 surfaces (TOC + summary + observability + ops polish)

### Text-only table of contents (for agents that just want structure)

```bash
# Compact headings + a bounded outbound link list
curl http://localhost:8000/jobs/$ID/toc | jq '.sections[].heading, .outbound_links | .'
# CLI: mdwb jobs toc <id>
```

### Source-grounded article summary and tasks

```bash
curl "http://localhost:8000/jobs/$ID/summary?sentences=5"
curl "http://localhost:8000/jobs/$ID/todos?limit=8"
mdwb agent summarize "$ID" --sentences 5
mdwb agent todos "$ID" --limit 8
```

Summaries select the first visible article sentences. Tasks are unfinished
checkboxes, explicit task markers, or list items under headings that announce
tasks ("Next steps"); generic prose and completed tasks are excluded. Both endpoints read the canonical
Markdown and return `markdown_sha256` plus `sources: [{text, spans: [{quote,
start_char, end_char, source_line}]}]`. Multiple spans preserve readable text
without citing hidden link destinations or titles. Pass each span and the
revision to `/cite`; the canonical commands include those continuation commands.
Check `partial`/`warnings` before treating capture coverage or task enumeration
as complete. See [the full extraction contract](api.md#source-grounded-summaries-and-tasks).

### Embed N texts in one call

```bash
curl -X POST http://localhost:8000/embeddings/text/batch   -d '{"texts":["a","b","c"], "model":"hash-bucket-v1"}' -H 'Content-Type: application/json'
# Returns {model, dim, count, vectors:[{text, dim, vector}, ...]}
```

### Dashboard-friendly metrics

```bash
# Per-state + per-day counts (last 30 days)
curl http://localhost:8000/metrics/job-counts | jq '.total, .by_state, .by_day'

# Per-embedder usage counts
curl http://localhost:8000/metrics/embedders | jq '.counts'

# CLI: mdwb metrics  (combines both)
```

### k8s-style health probes

```bash
# Liveness: 200 as long as the process is alive
curl http://localhost:8000/health/live

# Readiness: 200 only if the watchdog is running; 503 otherwise
curl http://localhost:8000/health/ready

# CLI: mdwb health [--ready]
```

### Replay vs Rerun (subtle distinction)

- `mdwb jobs retry <id>`  → POST /jobs/{id}/replay   (honors request body, returns 202)
- `mdwb rerun <id>`       → POST /jobs/{id}/rerun    (uses query params, returns 202)
- Both re-emit the same URL + profile + tags; differ only in the API contract.

### Delete (irreversible)

```bash
# CLI confirms unless --yes
mdwb jobs delete <id>
mdwb jobs delete <id> --yes     # skip the prompt

# Underlying route: DELETE /jobs/{id}
# Returns {deleted, artifacts_removed, bytes_freed}
```

### Search alias

```bash
# POST /jobs/search/text is an alias for POST /jobs/search (UX clarity)
curl -X POST http://localhost:8000/jobs/search/text   -d '{"query":"pricing", "tag":"dataset:2026-q1"}' -H 'Content-Type: application/json'
```

## 18. Round-7 surfaces (sections, extract, global stream, admin)

### Lightweight TOC + extract

```bash
# Flat section list (cheaper than /toc; no outbound links)
curl http://localhost:8000/jobs/$ID/sections | jq '.sections[].heading'
# CLI: mdwb jobs sections <id>

# Extract structured data: links, tables, code blocks
curl http://localhost:8000/jobs/$ID/extract | jq '.tables, .code_blocks | length'
# CLI: mdwb jobs extract <id> [--only links|tables|code]

# Every code block, whole; /extract has the first 50, up to 2,000 characters each
curl "http://localhost:8000/jobs/$ID/code?offset=0&limit=25" | jq '.code_blocks[].content'
# CLI: mdwb agent extract <id> --code
```

### Resolve a link by text/anchor

```bash
# Fuzzy lookup: "docs" matches "Documentation" by text
curl 'http://localhost:8000/jobs/$ID/links/docs' | jq '.matches'
```

### Global event stream (SSE)

```bash
# Subscribe to ALL job state changes in one persistent connection
curl -N http://localhost:8000/jobs/stream
# Each event: data: {"job_id": "...", "state": "DONE", "ts": "..."}
# Heartbeats every 15s keep the connection open through proxies.
```

### Admin / ops

```bash
# Per-day + per-state + per-embedder counts
curl http://localhost:8000/admin/stats | jq '.total, .by_state, .embedder_counts'
# CLI: mdwb admin stats

# Bulk-delete jobs older than N days (defaults to dry-run)
curl -X POST http://localhost:8000/admin/jobs/prune   -d '{"older_than_days":30, "dry_run":true}' -H 'Content-Type: application/json'
# CLI: mdwb admin prune --older-than-days 30        # dry-run by default
# CLI: mdwb admin prune --older-than-days 30 --yes  # actually delete

# Clear the in-process capture cache
curl -X POST http://localhost:8000/admin/cache/clear
# CLI: mdwb admin cache-clear
```

### Tip: agent loop pattern

```bash
# 1. List section headings for a job
curl http://localhost:8000/jobs/$ID/sections | jq -r '.sections[].heading'

# 2. Pick a heading you want to drill into
# 3. Resolve the link behind it
curl "http://localhost:8000/jobs/$ID/links/Pricing" | jq '.matches[0].href'
# -> "https://example.com/pricing"

# 4. Capture that URL as a new job
mdwb fetch https://example.com/pricing --tag dataset:research
```

## 19. Round-8 surfaces (headings, follow, export, batch queries)

### Drill into a specific heading

```bash
# GET body + sub-sections for a single heading (case-insensitive)
curl http://localhost:8000/jobs/$ID/headings/Pricing | jq '.body, .subsections'
# CLI: mdwb jobs headings <id> Pricing
```

### Resolve an in-page anchor to a link

```bash
# Given an anchor like #pricing-table, find the link that uses it
curl "http://localhost:8000/jobs/$ID/follow?anchor=pricing-table" | jq '.resolved_href'
# CLI: mdwb jobs follow <id> pricing-table
```

### Export cleaned Markdown

```bash
# Single-shot JSON export (provenance comments stripped)
curl http://localhost:8000/jobs/$ID/export.md | jq -r '.markdown'
# CLI: mdwb jobs export <id> [--out FILE] [--max-chars N] [--keep-provenance]
```

### Batch queries (avoid N round-trips)

```bash
# Fetch sections + links + summary + toc in one call
curl -X POST http://localhost:8000/jobs/$ID/queries \
  -d '{"queries":["sections","links","summary","toc"]}' -H 'Content-Type: application/json'
# Returns {results: {sections: [...], links: [...], summary: {...}, toc: {...}}}
```

### Cache + queue metrics (for ops dashboards)

```bash
curl http://localhost:8000/metrics/cache | jq '.entries, .hit_rate, .ttl_seconds'
curl http://localhost:8000/metrics/queue | jq '.by_state, .in_flight, .watchdog_running'
```

### Invalidate a specific cache entry

```bash
# POST /admin/cache/invalidate?url=...
curl -X POST 'http://localhost:8000/admin/cache/invalidate?url=https%3A%2F%2Fexample.com%2Fpage'
# CLI: mdwb admin cache-invalidate <url>
```

### Tip: the agent "follow the TOC" pattern

```bash
# 1. Get section headings
curl http://localhost:8000/jobs/$ID/sections | jq -r '.sections[].heading'

# 2. Drill into one section
curl http://localhost:8000/jobs/$ID/headings/Pricing | jq '.body'

# 3. Follow any anchor within that section
curl "http://localhost:8000/jobs/$ID/follow?anchor=pricing-table" | jq '.resolved_href'

# 4. Batch-fetch whatever else you need
curl -X POST http://localhost:8000/jobs/$ID/queries \
  -d '{"queries":["summary","links"]}' -H 'Content-Type: application/json'
```

## 14. Where to read next

- `README.md` — vision + setup + quickstart
- `docs/GALLERY.md` — copy-pasteable examples
- `docs/architecture.md` — system design
- `docs/api.md` — full API reference
- `docs/ops.md` — operational playbooks
- `GET /schema` — live, agent-oriented API surface
- `GET /openapi.json` — full Swagger schema for code-gen clients

## 16. Round-5 surfaces (real embedders + sharing + bead health)

### Pluggable embedders (no model weights required)

```bash
# List available embedders + which is the default
curl http://localhost:8000/embedders
# {"embedders": ["hash-bucket-v1", "openai-compatible", "sentence-transformers"], "default": "hash-bucket-v1"}

# Get a vector for arbitrary text
curl -X POST http://localhost:8000/embeddings/text -d '{"text":"hello"}' -H 'Content-Type: application/json'

# The openai-compatible backend reads OPENAI_BASE_URL + OPENAI_API_KEY
export OPENAI_BASE_URL=https://api.openai.com
export OPENAI_API_KEY=sk-...
curl -X POST http://localhost:8000/embeddings/text -d '{"text":"x","model":"openai-compatible"}' -H 'Content-Type: application/json'
```

### Re-embed + re-store sections (use a different model mid-flight)

```bash
curl -X POST http://localhost:8000/jobs/$ID/embeddings/store   -d '{"model":"hash-bucket-v1","replace":true}' -H 'Content-Type: application/json'
# Returns {"job_id":..., "stored": N, "replaced": N, "dim": 1536}
```

### Share a run with a no-API-key public URL

```bash
# Mint a signed token (HMAC-SHA256, WEBHOOK_SECRET-bound, default 24h)
curl -X POST http://localhost:8000/jobs/$ID/share -d '{}' -H 'Content-Type: application/json'
# Returns {"token": "...", "share_url": "/jobs/share/...", "expires_at": "..."}

# Anyone with the token can GET the redacted public snapshot
curl http://localhost:8000/jobs/share/$TOKEN
# No API key needed; 404 on bad/expired token
```

### Single-shot raw events (vs. streaming NDJSON)

```bash
# /jobs/$ID/events  streams NDJSON (one line per event as they happen)
# /jobs/$ID/raw     returns a single JSON array (one round-trip)
curl http://localhost:8000/jobs/$ID/raw | jq '.events | length'
```

### Bead health telemetry (auto-skips on missing `br`)

```bash
# Append a fresh snapshot to ops/bead_health.jsonl
mdwb beads health
mdwb beads health --out /tmp/agent_beads.jsonl

# Read the most recent snapshot
mdwb beads health --read

# Exposed over HTTP for dashboards
curl http://localhost:8000/health/beads | jq '.open_age, .by_status'
```

### CLI quick reference (R5 additions)

```bash
mdwb embedders                                 # list available embedders
mdwb share <id> [--ttl N]                      # mint share token
mdwb store-embeddings <id> [--model X] [--replace]
mdwb jobs compare <a> <b>                      # alias for `mdwb diff`
mdwb jobs tree <id>                            # ASCII TOC from /result.json
```

### Repair local search indexes for saved captures

Use the provider-independent rebuild when repairing or backfilling local lexical
search. This reads saved Markdown and publishes its current source revision,
canonical passages, evidence, and available local FTS terms. It does not submit
capture, OCR, or embedding work.

```bash
mdwb agent reindex --lexical --job-id <id>
mdwb agent reindex --lexical --crawl-id <crawl_id> --limit 5
mdwb agent reindex --lexical --all --limit 5
```

Choose exactly one scope. `--all` selects only your completed captures and still
processes one page of at most five captures. Inspect `data.items` for each source
digest, index version, passage count, and failure. A complete page exits 0; any
failed capture makes the envelope `partial` and exits 2. Run the desired command
from `next_actions` explicitly to continue or retry an individual capture. These
commands preserve `--lexical`, the API endpoint, and any custom timeout. A resumed
collection keeps its original completion cutoff and checks access again; newer
captures can be included by starting a fresh traversal.

The equivalent API is `POST /source-index/rebuild` with exactly one `job_id`,
`crawl_id`, or `all: true`, plus optional `limit` and `cursor`. Local rebuilds do
not accept an embedding model. Use `mdwb agent reindex --model <backend>` for
embedding replacement; the two rebuild modes have separate continuation tokens.

### Tip: capture → re-embed pipeline

```bash
# 1. Capture (default embedder: hash-bucket-v1)
mdwb fetch https://example.com --watch

# 2. Re-embed with openai-compatible (if you have OPENAI_API_KEY)
mdwb store-embeddings <id> --model openai-compatible --replace

# 3. Now searches use the new embeddings
curl -X POST http://localhost:8000/jobs/<id>/embeddings/search   -d '{"vector":[...]}'
```

