# API Reference

Complete reference for the Markdown Web Browser REST API.

## Base URL

```
Production: https://mdwb.example.com
Development: http://localhost:8000
```

## Capturing PDF documents

`POST /jobs` accepts `capture_mode`. The default `screenshot` opens the URL in
Chromium. If that shows a PDF or starts a download, the file is fetched again
with a GET, following the same redirects and with the profile's cookies, and its
pages are captured as in the other modes; `browser_transport` in the manifest is
then `pdfium`. A download that isn't a PDF fails the job.

Use `pdf` for a direct PDF download without the browser, including an opaque
URL such as `/download?id=7`. With `auto`, a decoded URL path ending in
`.pdf` (case insensitive) selects PDF input immediately. Other anonymous
URLs receive a bounded GET that checks the actual `%PDF-` signature, including
after redirects and when the server uses `application/octet-stream` or the
wrong content type. Detected PDFs continue downloading from that same response.
Other responses close early and proceed to Chromium; an ordinary HTML capture
therefore makes an additional GET in auto mode. Detection waits at most five
seconds before falling back to Chromium. After identifying a PDF, the full
download has a 30-second deadline and failures remain failures. A response
declaring `application/pdf` must contain a valid PDF signature.

Auto mode with a saved browser profile goes directly to Chromium for other
paths, without an anonymous detection request. Explicit PDF mode and `.pdf`
auto requests accept `profile_id` for cookie-authenticated downloads.

```json
{
  "url": "https://example.org/report.pdf",
  "capture_mode": "auto",
  "profile_id": "research",
  "long_side_px": 1200
}
```

The same field on `POST /jobs/batch` and `POST /jobs/crawl` applies to each child.
A crawl follows links from HTML pages to PDF documents in every mode but `pdf`;
`auto` starts no browser for links that end in `.pdf`.
PDF input uses an HTTP(S) GET with the owner's network restrictions and up to
five redirects. Browser viewport and color settings have no effect. Input must
be an unencrypted PDF served without HTTP content
compression. The service limits input to 32 MiB, 100 pages, a 4096-pixel
long side (or the lower OCR policy limit) and 128 MiB of rendered PNG data.
Failed or incomplete renders fail the job.

When `profile_id` is present, the download uses an immutable snapshot of that
owner's imported login cookies. Host-only, domain, path, Secure and expiration
restrictions apply separately to every redirect. Response cookies can establish
a session for later redirects; Cookie headers are rebuilt for each destination.
A response may set a parent-domain cookie only when that
domain is already an imported domain-cookie scope. Without browser site context,
`SameSite=Strict` cookies conservatively require every hop to remain within the
cookie's initial domain and scheme; returning after a cross-site hop does not
restore them. Anonymous downloads continue to ignore response cookies.

Direct PDF capture does not run JavaScript or exchange tokens from local storage
or IndexedDB. Partitioned cookies are omitted. A profile with no usable,
unexpired, unpartitioned cookies fails before downloading instead of silently
using an anonymous session. Login pages, rejected credentials and non-PDF
responses fail the PDF job; they are not captured as a PDF viewer or login-page
screenshot.

PDF requests never update saved profile state. The manifest records `profile_id`,
the admitted `profile_state_sha256`, and `profile_state_status: "read_only"`;
cache identity stays bound to that owner and revision even if another capture
or import refreshes the profile during the download. Cookies and browser storage
values are absent from manifests and events. A fresh profile import changes the
cache identity for the next capture.

Each PDF page becomes one PNG, in order, with no overlap. OCR reads those
pixels. After Tesseract, the visible text of the PDF corrects misread words, if
most of the line agrees with it; `dom_assists` in the manifest lists them, and
`artifact/dom_overlay.json` has the lines of that text, their places, font size,
whether they are bold, and the level of their bookmark in `heading` (`tag` is
`line`). The bookmarks and fonts tell the headings; these have the exact words
of the PDF, and the reason of such a correction is `heading`. The lines of a
paragraph are then joined, also in scans, which have no headings;
`artifact/ocr_layout.json` keeps them as they were read.

Tables with ruled lines or colored rows become Markdown tables, which
`/extract`, `/tables/{index}` and `/cite` can use. Their cells also have the
exact words of the PDF, with the reason `table`, but only if what Tesseract read
there agrees with most of them; otherwise, and if the columns aren't clear, the
lines stay as they are. In `artifact/dom_overlay.json` such a table is an entry
with the `tag` `table`, and each cell that isn't empty one with `th` or `td` and
its row and column in `cell`. Scans have no tables.

The service retains the page images and the original document hash.
The original PDF bytes are discarded. `/result.json` includes the final URL,
`pdf_sha256`, `pdf_bytes`, `pdf_pages` and renderer information under
`source_metadata`. A successful `POST /jobs/{id}/cite` for a PDF includes
the one-based `page_number` alongside the zero-based `tile_index`.
`POST /jobs/{id}/reprocess` runs OCR on the retained images without fetching
the URL again.

Visible HTTP(S) link annotations are available even if OCR misses their
destinations. Use `GET /jobs/{id}/navigation?source=pdf` or
`mdwb agent links JOB_ID --source pdf`. Each destination has a `pdf_pages`
list of one-based page numbers. Repeated links keep their first position.
An annotation also found in OCR is marked `PDF+OCR` in `links.json`.
The generated follow commands verify the link revision and select auto mode
for PDF paths. No link action runs during rendering.

Link collection examines up to 4096 annotations per page. It retains at most
1024 URI actions with a 4096-byte limit per URI and a 256 KiB total budget.
Hidden annotations, optional layers, same-document references and destinations
with embedded credentials are skipped.

## Downloading and verifying capture tiles

Use `GET /jobs/{job_id}/artifact/tiles.manifest.jsonl` to stream the tile
inventory in capture order. Each line contains one JSON object with the
zero-based index, relative PNG path, SHA-256 digest, dimensions, source
coordinates, crop and overlap data. Fetch the pixels with
`GET /jobs/{job_id}/artifact/{path}` using that object's path verbatim.

New captures bind the JSONL file and the existing `artifact/artifacts.json`
array to the hashes in `manifest.json`. Cache reuse, artifact inspection and
offline bundle verification check that both inventories agree. Older bundles
remain readable without the JSONL file.

## Restoring a portable capture

`POST /jobs/import` restores a full `.tar.zst` capture bundle as a new owned,
completed job. It preserves the archived Markdown, links, screenshot tiles,
and available DOM/OCR evidence without visiting the URL, running OCR, or
calling an embedding provider. The restored job is available through the
ordinary capture catalog, reading, citation, search, navigation, artifact,
and bundle-download endpoints.

Send the archive itself as the request body, with `Content-Type:
application/zstd` or `application/octet-stream`. Multipart uploads and HTTP
content compression are not accepted.

```bash
curl --fail-with-body http://localhost:8000/jobs/import \
  -H "X-API-Key: $MDWB_API_KEY" \
  -H "Content-Type: application/zstd" \
  -H "Idempotency-Key: restore-report-001" \
  --data-binary @report.tar.zst
```

The response uses schema `mdwb.bundle-import.v1`. HTTP 201 means a new import;
HTTP 200 with `reused: true` recovers the original import receipt. It includes
the new `job_id`, original `url`, state `DONE`, compressed `bundle_sha256`,
`source_manifest_sha256`, exact `markdown_sha256`, optional `source_job_id`,
`imported_at`, `restored_files`, `tiles_verified`, `partial`, and `warnings`.
Clients should compare `bundle_sha256` with their uploaded bytes and retain
`markdown_sha256` when reading or citing that revision.

Retain the same `Idempotency-Key` and exact archive bytes after a lost response
or timeout. The key is scoped to the current owner and bound to the SHA-256
of the compressed archive. Concurrent submissions and restarts recover the
same published job. Reusing the key with different bytes or another operation
returns 409; an unavailable original receipt or capture returns 410. Without
a key, every successful request creates a separate capture. A different
owner importing the same archive receives their own job and access grant.

Import requires a full bundle with at least one screenshot tile, the published
Markdown and evidence hashes, `artifact/artifacts.json`, and the matching
`tiles.manifest.jsonl`. Older archives without those publication hashes and
compact bundles are refused. Verification checks exact file hashes, contiguous
tile order, PNG integrity and dimensions, safe archive paths, and complete
inventories before publishing anything in the catalog. Archive-provided
ownership, profile, cache, checkpoint, queue, embedding, and export state is
not adopted.

The new manifest records provenance under `bundle_import`. The exact original
manifest remains at `artifact/imported_manifest.json`, and SQLite stores an
independent hash of the new publication. Files are staged privately; the
completed run, owner grant, event, and optional retry receipt are committed
together. Imported captures use the normal configured retention policy.

The import limits are 128 MiB compressed, 256 MiB expanded including tar
headers and padding, 8192 archive members/headers, 4096 screenshot tiles,
4 MiB per text or metadata file, and 64 MiB per PNG. Each process admits at
most two imports at once, including upload and verification. The request has
a 120-second deadline; cancellation signals and drains the active worker
before releasing capacity.

| HTTP status | Meaning |
| --- | --- |
| 400 | Empty, malformed, incomplete, changed, or unverifiable archive. |
| 408 | Import deadline expired; retry the same bytes and key to recover any completed publication. |
| 409 | Idempotency key conflicts with an earlier operation or archive. |
| 410 | The original import receipt or capture is no longer available. |
| 413 | Compressed, expanded, member, tile, or individual-file limit exceeded. |
| 415 | Unsupported content type or HTTP content encoding. |
| 429 | Import capacity is occupied; `Retry-After: 1` is returned. |
| 503 | Import storage is unavailable; retain the key for a retry. |

An import preserves the original capture's partial status and warnings. It
does not create a server reprocessing checkpoint: the manifest reports
`bundle_import.reprocess_available: false`, and the response explains that
local bundle replay can rerun OCR on the retained pixels. This informational
warning alone does not make the capture partial. To re-OCR locally, use
`mdwb jobs replay bundle report.tar.zst --ocr-policy focr --out replayed.md`.

## Reading by heading

Use `GET /jobs/{job_id}/toc` to discover section names, unique anchors and
the saved `markdown_sha256`. Read a matching section with
`GET /jobs/{job_id}/headings/{heading}?occurrence=0&markdown_sha256={digest}`.
URL-encode the rendered heading text. Matching ignores case and starts at
occurrence zero. If no heading has exactly this text, the number in front may
be missing: `Conclusion` finds `7 Conclusion`, and `heading` in the response has
its full text. The response includes `match_count`, the section's own body,
up to 200 distinct outbound links, and a separate list of descendant headings.
Tesseract returns text without links. The section then lists the page's links
whose visible text stands in it. A link whose text occurs elsewhere too is listed
only if the page and the article show that text equally often; otherwise you find
it only in `/links`. The endpoint returns 404 for a missing occurrence and 409 with `stale_capture`
when the supplied revision has changed.

The heading, TOC, `/sections` and `/result.json` views share character offsets
in the saved Markdown. Slice from `start_char` or `body_start_char` up to,
but excluding, `end_char` to recover the original section with or without
its heading. The normalized body may omit whitespace and source annotations.

Run `mdwb agent heading JOB_ID "Results" --occurrence 1` to read the second
match. Its JSON includes commands to open the source passage and, when
available, read the next matching heading in the same revision. Both
`mdwb agent heading` and `mdwb jobs headings` accept `--markdown-sha256`.

## Authentication

All requests require an API key (except health check endpoints).

### API Key Header

```http
X-API-Key: mdwb_your_api_key_here
```

### Generate API Key

```bash
# Using the CLI tool
python scripts/manage_api_keys.py create "my-application" --rate-limit 100

# Or via kubectl in Kubernetes
kubectl exec -it deployment/mdwb-web -n mdwb -- \
  python scripts/manage_api_keys.py create "my-app"
```

### Rate Limits

Default: 60 requests/minute per API key

Rate limit headers are included in all responses:

```http
X-RateLimit-Limit: 60
X-RateLimit-Remaining: 42
X-RateLimit-Reset: 1699876543
```

When rate limit is exceeded:

```http
HTTP/1.1 429 Too Many Requests
Retry-After: 30

{"detail": "Rate limit exceeded. Please try again later."}
```

## Endpoints


### Safely retry capture, reprocessing, batch, and crawl submissions

`POST /jobs`, `POST /jobs/{id}/reprocess`, `POST /jobs/batch`, and
`POST /jobs/crawl` accept an optional
`Idempotency-Key` header. Generate a new opaque key for each intended operation
and retain it before submitting. If the response is lost, repeat the same POST
with the same key and request body:

```http
POST /jobs
Content-Type: application/json
Idempotency-Key: capture-2026-12-08-invoice-001

{"url":"https://example.com/invoice","reuse_cache":false}
```

The key must contain 1–200 visible ASCII characters without spaces. Invalid or
repeated headers return 400. The server binds the key to the authenticated owner,
the operation (including the source job for reprocessing), and the complete
validated request. Different owners can independently use the same key; keys
belonging to the same owner share one namespace across these endpoints.
Anonymous requests share the anonymous namespace, so use unguessable keys there.

An identical retry returns HTTP 202 and the original job ID, with its current
state. Concurrent callers and processes converge on that same admission. The
receipt is committed atomically with the job, ownership grant, initial event,
and durable dispatch request. This also covers forced captures, cache hits,
and OCR-only reprocessing. A retry reads the original receipt before checking
new admission capacity or rereading profiles, policies, or reprocessing source
files. Authentication and API rate limits still apply. New reprocessing work
requires the original source's ownership grant before copying and again at
commit; an admitted retry requires the independent target's grant, so it can
recover even after the original source was deleted or its grant revoked.

Reusing a key with a different validated request or operation returns 409 with
`detail.code: "idempotency-key-conflict"`. Completed, failed, and cancelled jobs
retain their key: retrying does not start them again. Deleting or pruning a job
retains its consumed key; a retry returns 410 with
`detail.code: "idempotency-result-unavailable"` instead of silently creating
another capture. A revoked target ownership grant also refuses recovery.
New reprocessing requests for an inaccessible source return 404. Use a new key when you intend
to perform new work. Receipts currently have no automatic expiration.

The guarantee is one durable job admission per owner and key. Worker recovery
and provider-call checkpointing govern execution separately. Requests without
the header retain their existing behavior and can create a new job on every
submission. Bulk capture and crawl admission use the same key namespace with
the collection semantics described below. Replay endpoints do not accept this
contract.

### Capture priority

`POST /jobs`, `POST /jobs/batch`, and `POST /jobs/crawl` accept `priority` with
one of `critical`, `high`, `normal`, or `low`. The default is `normal`. A batch
or crawl applies its selection to every child capture, including children
admitted after restart or temporary queue pressure.

```json
{"url":"https://example.com/urgent-report","priority":"high","reuse_cache":false}
```

The Redis backend dispatches each uncached job to its selected Arq queue. Workers
consume all four queues by default and rotate among ready queues to avoid
starving low-priority work; priority does not interrupt running captures. Local
execution retains its existing admission order. Queue selection is recorded
with the durable request and survives delivery failures and restart recovery.
It does not change the captured content's cache identity. Cache hits retain the
new job's accepted priority independently of the shared source artifacts.

Reprocessing and replay accept an optional `priority` override in their JSON
body. Rerun accepts the same override as a query parameter. Omitting it inherits
the source job's saved priority; explicitly selecting `normal` resets it. The
CLI exposes `--priority` on `fetch`, `agent capture`, `batch`, `crawl`, `rerun`,
`jobs retry`, `jobs reprocess`, and `jobs replay manifest`.

Priority participates in idempotent admission: repeating a key with a different
priority returns `409 idempotency-key-conflict`. Omitting the default and
explicitly selecting `normal` identify the same capture, batch, or crawl request.

### Durable bulk capture

Send `Idempotency-Key` to `POST /jobs/batch` to persist the entire ordered request
before any child capture is admitted. A batch accepts 1–200 URL positions:

```http
POST /jobs/batch
Content-Type: application/json
Idempotency-Key: documentation-2026-12-08

{"urls":["https://example.com/intro","https://example.com/api"],"reuse_cache":false,"tags":["docs"]}
```

The HTTP 202 response includes `batch_id`, `state`, and ordered `items`. Each
valid position receives a stable `job_id`, including positions still awaiting
capacity. Duplicate URLs retain separate positions and capture identities.
An invalid URL is a failed item; it does not discard valid siblings. The complete
serialized request and expanded member options are limited to 1 MiB. A batch with temporary capture queue
pressure retains its remaining items as `pending`, and the service admits them
as capacity becomes available. Restart recovery uses the same saved positions
and capture IDs. Parent admission is bounded separately by the capture admission
limit; a new batch can receive 503 when that many accessible batches still have
pending items. Retrying an existing batch remains possible at that limit.

Repeat the same ordered request and key to recover the original batch. Changes
to URL order, duplicate positions, profile, cache preference, OCR policy, priority, or tags
conflict with 409. A key already used for single capture, reprocessing, or crawl admission also
conflicts. The parent and all positions are committed together; each child is
then linked to its position in the same transaction that admits its durable
capture. Losing either HTTP response or process state cannot admit that position
twice. Runtime profiles and OCR configuration are resolved when a pending child
is admitted; an admitted child retains its saved capture request.

| Operation | Endpoint |
|---|---|
| Recover a batch and its current item states | `GET /batches/{batch_id}` |
| List the caller's saved batches | `GET /batches?limit=50&offset=0` |
| Cancel pending work and admitted active children | `POST /batches/{batch_id}/cancel` |

Each item reports `index`, `url`, `job_id`, `admission_status`, `state`,
`cache_hit`, and `error`. A pending job ID is reserved and is not yet available
through the individual job routes; observe the parent until that slot is
admitted. Once admitted, normal job status, events, artifacts, and search apply.

`state` is `running` while any position awaits admission or any accessible child
is active. It becomes `completed` only when every child succeeds, `failed` when
any item failed or became unavailable, or `cancelled` after requested cancellation
has stopped the remaining work. Counts include `pending`, `admitted`, `completed`,
`active`, `failed`, `cancelled`, and `unavailable`. `queued` counts admitted non-cache
captures, including their terminal outcomes; it is not a count of work currently
waiting. A completed batch can contain cache hits.

Cancellation commits the parent flag, unadmitted slot cancellations, and owned
active child cancellation intent together. `cancel_requested: true` acknowledges
that intent; a still-running child keeps the parent `running` until its writes
drain. Completed children remain readable. A removed or revoked child is reported
as `unavailable` and is never recaptured. An inaccessible parent returns 404 on
the status routes and 410 when its consumed key is retried. All catalog and
control routes enforce the authenticated owner.

Without a key, `POST /jobs/batch` retains its immediate per-URL submission
behavior and can return capacity errors. It does not create a durable parent.

#### Bulk CLI recovery and control

`mdwb batch` uses a durable operation key automatically. Retain the key printed
on stderr or provide `--idempotency-key` yourself. The command makes at most
three submission attempts after transport failures, with the same key and
payload. It waits on the parent by default, including positions admitted after
the first response; `--no-watch` or `--no-wait` returns the receipt immediately.

```bash
mdwb batch urls.txt --idempotency-key docs-import-001 --no-cache --json
mdwb batch --url https://example.com/intro --url https://example.com/api --no-wait
mdwb batches list --json
mdwb batches show <batch-id> --wait --json
mdwb batches cancel <batch-id> --json
```

`--watch` and `--wait` are equivalent; `--poll-interval` controls observation
spacing. JSON retains the parent snapshot, operation key, continuation commands,
and a `completion` object when waiting. A failed, cancelled, or unavailable
member causes a nonzero exit. A submission with an uncertain response prints a
recovery command containing the original ordered URLs, capture options, and key;
it does not depend on the original input file remaining unchanged. Once the
parent is acknowledged, continuation uses `batches show`, not another submission.
Recovery commands retain the API path and omit embedded credentials and query
parameters. Normal API authentication remains required.

The client validates ordered membership, reserved child IDs, counters, and
terminal outcomes on every observation. It retains the last valid snapshot
after an invalid response or repeated connection failures. Ctrl-C exits 130 and
prints recovery information without cancelling the server's batch. Explicit
`batches cancel` acknowledges durable cancellation; use `batches show --wait` to
observe active children finishing their cleanup. The command requires a server
with the durable batch endpoints described above.

#### CLI and browser recovery

`mdwb fetch`, `mdwb agent capture`, and `mdwb jobs reprocess` generate a key for
each operation and accept `--idempotency-key` to recover a previous one. They
make at most three attempts after transport failures, retaining the identical
key and payload. HTTP refusals, including 409 and 410, are returned without an
automatic retry. This requires a server implementing the admission contract
above. Other mutation commands keep their existing retry behavior.

```bash
mdwb fetch https://example.com/invoice --idempotency-key invoice-001
mdwb agent capture https://example.com/invoice --idempotency-key invoice-agent-001 --json
mdwb jobs reprocess <job-id> --ocr-policy luna --idempotency-key invoice-ocr-001 --json
```

The CLI prints the key when it cannot confirm admission, including a malformed
receipt. Agent JSON includes `data.idempotency_key` and a continuation command
preserving the capture options. Once the job is acknowledged, continuation
commands watch or read that job. Reprocess JSON includes `idempotency_key` with
its receipt or admission error.
Interrupting a reprocess watch retains the acknowledged receipt and key in JSON,
marks observation as interrupted, and exits with code 130; it does not cancel the
server's capture.

`fetch --resume` derives a stable key from the resolved resume directory, the
credential-free API address, and the complete validated capture request. Restart
the same command with the same directory and options to recover a lost admission
response. Existing completion markers still skip completed URLs. Failed or
cancelled admissions are recovered under the same key; supply a fresh explicit
key to intentionally start new work. Omit `--resume` when revisiting a URL whose
completion marker already exists.

The browser retains an in-progress operation's key and original capture options
while the page remains open. **Try Again** recovers an uncertain admission, or
resumes observing and downloading a known job without submitting another POST.
**Refresh** starts a new capture. Retrying a job confirmed as failed or cancelled
also starts a new capture. Account and saved-login changes clear the pending
operation, and the pending key is not retained across a browser page reload.


### Reprocess saved capture evidence

`POST /jobs/{id}/reprocess` creates a new job that runs OCR and subsequent processing
on the original captured PNG tiles, DOM, and geometry. It makes no browser request.
The source job must belong to the caller, have stopped, and retain a complete,
verified source checkpoint, either directly or through its recorded cache source.
Cache hits can be reprocessed even after a service restart: the server verifies
the complete cache-source chain and copies the original PNG tiles and DOM into
the new job before admission. The selected cache-hit job supplies its accepted
request options and current tags; the original capture supplies its frozen login
revision and evidence. Reprocessing does not reopen a browser or current login
credentials. This also lets a capture whose OCR failed be processed again after
fixing its provider configuration. The original jobs remain unchanged.

Send `{}` to inherit the source request, or provide these optional overrides:

```json
{
  "ocr_policy": "luna",
  "semantic_post_enabled": false,
  "semantic_post_max_chars": 50000
}
```

Omitted or null fields inherit their original values. An explicit `false` disables
semantic post-processing. The character limit accepts integers from 1 to 200000.
URL, profile, viewport, tile size, tags, and cache options are not accepted here;
the source evidence stays fixed. An OCR policy incompatible with the saved tile
size is rejected.

The HTTP 202 receipt identifies the new job and the exact frozen source:

```json
{
  "original_job_id": "source-job",
  "new_job_id": "new-job",
  "url": "https://example.com/article",
  "state": "QUEUED",
  "source_checkpoint_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

Poll or watch `new_job_id` for completion. Missing and foreign jobs return 404.
An active source, absent or corrupt checkpoint, invalid cache-source chain, or
incompatible processing configuration returns 409. A legacy cache hit that lacks
its own retained accepted request also returns 409; its original capture can be
reprocessed directly if that job still has a valid checkpoint. Invalid or
unsupported request fields return 422;
unavailable admission capacity returns 503. Without an `Idempotency-Key`, each
successful POST admits a distinct new job. Its checkpoint copy remains independent of the original job's lifetime,
and its cache identity includes the frozen source revision.

```bash
mdwb jobs reprocess <job-id> --ocr-policy luna --json
mdwb jobs reprocess <job-id> --no-semantic-post --semantic-post-max-chars 25000
mdwb jobs reprocess <job-id> --no-watch --json
```

The command waits for the new job's final outcome by default and exits nonzero
when it fails, is cancelled, or becomes unavailable. `--no-watch` returns the
admission receipt immediately. JSON output contains one object, with a
`completion` field when watching.

### Optional semantic cleanup preserves rejected input

Set `semantic_post_enabled` on a capture or reprocessing request to run the
configured semantic cleanup service after OCR and stitching. The service can
return a direct `markdown` field or an OpenAI-compatible completion. The
`SEMANTIC_POST_TIMEOUT_MS` setting bounds the request, and
`semantic_post_max_chars` limits the input eligible for cleanup.
Inputs larger than 20 MiB in UTF-8 are retained without cleanup even when no
character limit is configured.

Cleanup is optional: a failed or rejected response leaves the original stitched
Markdown intact. Explicit truncation, refusal, tool calls, provider errors,
malformed responses, empty output, and responses exceeding the 20 MiB limit are
rejected. The replacement must also preserve the ordered provenance comments and
literal code spans. Producer comments embedded in tables or across OCR code
fences are retained; the service cannot rewrite their source hashes or move them
into a different sequence.

The manifest's `semantic_post_summary` records `status: "error"`,
`applied: false`, `preserved_original: true`, and a stable `error`/`reason` code
when cleanup is rejected. The capture can still finish successfully using its
original Markdown. Provider response bodies and exception text are not copied
into this failure summary.

Accepted changes set `applied: true`. Structural validation does not establish
that a model preserved every fact. Citations for semantically rewritten text
continue to require independent DOM support; retaining source comments alone
does not qualify the rewritten text as literal screenshot evidence.


### Search across captured pages

`POST /jobs/search` scans every capture belonging to the caller that matches the filters; it does not stop at the newest 500 jobs. Matching runs off the API event loop and retains bounded ranking windows while streaming database rows. The default `mode` is `lexical`.

```json
{
  "query": "\"Revenue grew\" 12%",
  "job_id": "optional-owned-job-id",
  "state": "DONE",
  "tag": "research",
  "url_contains": "example.com",
  "limit": 25,
  "context_chars": 80
}
```

Omit `job_id` to search the caller's corpus. Terms are AND-combined, the words of a quoted phrase must follow each other, and matching is case insensitive. Write names, addresses and signs as the page shows them (`model_dump`, `@types/node`, `<main>`). Provenance comments, the generated Links Appendix, and Markdown link destinations are excluded. A page whose best line holds more of the terms comes first; among equals, the line with fewer other words. The excerpt begins where the terms of that line stand closest together. `context_chars` controls the context around the first of them; the excerpt stays within the same source segment and line.

Set `crawl_id` to search a crawl as a collection. Only captures reserved by that
owned crawl and currently marked `DONE` are eligible. Completed captures are
searchable while the parent is still running, paused, or cancelled, including
after an API restart and before the parent records a child's completion.
`job_id`, state, tag, and URL filters all intersect with this collection. Ranks,
revision grouping, result limits, and counts are computed within that scope.
An empty crawl returns an empty result. Unknown and other owners' crawl IDs both
return HTTP 404; semantic requests reject those scopes before generating a query
embedding. `crawl_id` and `job_id` also work with `POST /jobs/search/text`.

Each result includes `job_id`, `url`, `state`, `score`, `line_number`, `matched_line`, `quote`, `markdown_sha256`, `match_start`, and `match_end`. `quote` is an exact substring of the stored Markdown. Its character offsets are half-open: `markdown[match_start:match_end] == quote`. The SHA-256 identifies the full UTF-8 Markdown revision. Pass `quote` as `span`, `match_start` as `start_char`, and `markdown_sha256` to `POST /jobs/{id}/cite` to select that exact occurrence and require the same revision. `mdwb agent search` includes all three in its citation continuation command.

In lexical mode, `total_scanned` counts all owned/filter-matching runs examined, `total_matched` counts matching documents before the result limit, `returned` counts emitted hits, and `unreadable` counts runs whose Markdown is missing or cannot be read. Equal scores are ordered by job ID.

Set `mode` to `vector` to rank by embedding similarity, or `hybrid` to combine lexical and vector ranks with reciprocal rank fusion. Both use the same owner, job, tag, URL, and state filters; their default state is `DONE`. An explicit `state` selects that state. Advanced results rank sections and expose `section_id`, `lexical_rank`, `vector_rank`, `vector_similarity`, and exact quote/hash/offset fields. `total_matched` counts eligible sections, and `candidate_limit` reports the bounded rank window. Final ties are deterministic.

```json
{
  "query": "tariff fee payment plan",
  "mode": "hybrid",
  "model": "hash-bucket-v1",
  "crawl_id": "crawl_example",
  "tag": "research",
  "limit": 10
}
```

Set `distinct_revisions: true` to group repeat captures of the same URL with byte-identical Markdown before applying rank windows and the result limit. Different URLs, edits, and distinct sections remain separate. Each result identifies a concrete owned capture and its exact citation offsets. Equal scores favor completed captures. A vector hit identifies the copy with the strongest compatible vector for that section. `total_scanned` and `total_matched` count the original captures and eligible matches before grouping. The API defaults to individual capture results. The dashboard's all-captures scope and both search CLIs group revisions by default. Pass `--all-captures` to either CLI to return every capture individually.

Omitting `model` uses the server's configured `EMBEDDING_MODEL`, matching automatic capture indexing. Both `mdwb search` and `mdwb agent search` follow this default when `--model` is omitted. An explicit `model` or `--model` always selects that backend, including when it is incompatible with a capture's existing index; the response reports those indexes as incomplete coverage.

The default `hash-bucket-v1` embedder is a deterministic local projection with curated concept clusters; it has no learned model weights. Configured `openai-compatible` and `sentence-transformers` backends can also be selected. Query vectors must match the indexed backend, actual model, endpoint identity, and dimension. A requested backend failure returns HTTP 503 with `embedding-unavailable`; it does not silently change the search mode.

Capture indexing now binds each vector to the full Markdown revision, original section offsets, and embedding input. Changed files, incompatible embedding spaces, and historical unbound indexes are excluded from vector ranking and reported by `stale`, `incompatible`, and `unindexed`. Hybrid search can retain exact lexical matches from those captures while reporting `partial: true`. Reads are limited to 4 MiB per capture; `oversized` and `unreadable` report skipped sources. These are SQLite-backed search results; tile evidence is still verified separately by `/cite`.

Reindex an existing capture with `POST /jobs/{id}/embeddings/store` and `{"replace":true}` to add current source bindings. Its omitted `model` uses the configured capture backend, as does `mdwb store-embeddings <job-id> --replace`; an explicit model still selects that backend. Omitting `sections` uses canonical Markdown. Supplying arbitrary `sections` produces unbound vectors and cannot assert captured-source provenance. Use the bounded rebuild endpoint below to repair a crawl or corpus over resumable pages.

Canonical indexing excludes hidden link destinations, titles, reference definitions, comments, and the generated Links Appendix. Literal code remains searchable, including example headings and source comments, without changing the enclosing section's tile provenance. Existing vectors whose inputs included excluded metadata are reported as stale until reindexed. Replacing an empty or metadata-only document clears its prior vectors and source bindings; `replace:false` preserves them. A document with no visible sections and no remaining stale vectors returns a complete empty search result.

Sections larger than 8 KiB of visible UTF-8 text are indexed as bounded passages, including documents with no headings and very long code lines. Splits prefer paragraphs, lines, and words, preserve Unicode and original source offsets, and do not truncate the remaining article. Small sections retain their existing IDs; passage IDs use `<section_id>::p1`, `::p2`, and so on, with tile ranges from each passage's actual source. The byte budget controls input size and does not guarantee compatibility with every provider's token limit. Capture indexing and canonical `embeddings/store` rebuilds use the same passages, and provider failures leave the previous complete index intact. Old whole-section vectors for oversized sections are reported as stale until rebuilt with `replace:true`.

```bash
mdwb search 'tariff fee payment plan' --mode hybrid --tag research
mdwb agent search 'tariff fee payment plan' --mode vector --model hash-bucket-v1
mdwb search 'tariff fee payment plan' --crawl-id crawl_example --mode hybrid
mdwb agent search 'tariff fee payment plan' --crawl-id crawl_example --mode hybrid
```

The agent command offers revision-bound citation continuations for the first
five hits on each page. It exits with status 2 and a `partial` envelope when requested
search coverage is incomplete; its diagnostics identify the omitted indexes or
sources. Suggested retry and lexical-search commands preserve the crawl and
other filters. A semantic-to-lexical continuation explicitly retains the default
`DONE` state filter. These are suggested commands; the requested search mode is
never changed automatically.

#### Continue a ranked search

Both search endpoints return `next_cursor`. To fetch another page, repeat the
same request with that token in `cursor`. Keep the query, filters, mode, model,
revision grouping, `limit` (1–200), `context_chars` and optional `rank_window`
the same. The server applies ownership and crawl membership on every request.
Each page scans the current scope again, including a new query embedding for
vector or hybrid mode. A cursor remains usable after a server restart.

```bash
mdwb search 'annual fee' --tag research --limit 20 --json
mdwb search 'annual fee' --tag research --limit 20 --cursor "$next_cursor" --json
mdwb agent search 'annual fee' --mode hybrid --crawl-id crawl_example --limit 20 --rank-window 500
```

The agent envelope includes a ready-to-run next-page command with the same
scope, effective embedding model and ranking options. A successful page exits
0 even when another page is available. The API returns HTTP 400 with
`invalid_cursor` if the token does not match this caller or search. It returns
HTTP 409 with `stale_search` when scoped captures, Markdown revisions or vector
rankings have changed. Restart without the cursor to see the new ranking.
The agent supplies that restart command after a stale response.

Follow `next_cursor` until it is null. Duplicate captures can share a single
ranked result, so `total_matched` cannot tell you whether more pages exist.
Lexical search defaults to a maximum of 2,000 ranked results. Vector and hybrid
search retain the best `max(100, 4 × limit)` candidates per ranking tier by
default. Hybrid search orders the union of its lexical and vector candidates.
Keeping these windows fixed preserves earlier ranks as you turn pages.

Set `rank_window` or `--rank-window` to 200–2,000 to choose a fixed budget for
each tier. If a tier dropped candidates, the last available page reports
`rank_window_exhausted: true` and the agent exits 2 with a warning. A larger
window requires a fresh search because it can change the fused order. At the
maximum, use a narrower tag, URL, crawl or job filter to inspect more sources.

### Rebuild captured search indexes

#### Local lexical source index

`POST /source-index/rebuild` repairs the local source index without loading an
embedding backend, calling a provider, or recapturing pages. It stores the current
Markdown revision, canonical passage locations, source evidence, and local FTS
terms where SQLite supports them. Select exactly one `job_id`, `crawl_id`, or
`all: true`, with `limit` from 1 to 5 (default 1). Collection scopes include only
the caller's completed captures and require an active access grant; a crawl scope
also requires access to that crawl. Each capture is bounded to 4 MiB of Markdown
and 4,096 canonical passages. An oversized or unavailable source reports a
per-capture failure.

```json
{"crawl_id": "crawl_example", "limit": 2}
```

The response identifies the index format with `version`. Each item includes the
capture ID, URL, format version, `status` (`rebuilt` or `failed`), and `stored`, the
number of canonical passages indexed. Successful items include the SHA-256 of the
canonical Markdown; failures include a safe `error_code` and `error` message.

```json
{
  "version": 1,
  "items": [{
    "job_id": "capture_one",
    "url": "https://example.org/article",
    "version": 1,
    "status": "rebuilt",
    "markdown_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "stored": 3
  }],
  "next_cursor": "opaque-continuation-token"
}
```

Only one bounded page runs per request. Continue with `next_cursor` and the same
scope. The cursor binds the owner, source-index format version, and the first
page's completion cutoff; captures completed later do not enter the remaining
pages. Every page checks current access again. Source-index and embedding-rebuild
cursors are separate and cannot be interchanged. A null `next_cursor` means the
selected collection is exhausted. The request does not accept `model`.

```bash
mdwb agent reindex --lexical --job-id capture_one
mdwb agent reindex --lexical --crawl-id crawl_example --limit 2
mdwb agent reindex --lexical --all --limit 5
```

The CLI retains `--lexical`, scope, page size, API endpoint, and custom timeout in
its continuation and retry commands. It rejects `--lexical` with `--model` before
sending a request. A successful page exits 0 even when another page remains;
per-capture failures exit 2 and provide individual retry commands. Request errors
exit 1. The commands in `next_actions` are suggestions and never run automatically.

#### Embedding indexes

`POST /embeddings/rebuild` rebuilds current, source-bound passage indexes without
recapturing pages. Select exactly one scope: `job_id`, `crawl_id`, or `all: true`.
Collection scopes include only the caller's completed captures; a crawl scope
also requires access to that crawl. A request processes one page with `limit`
from 1 to 5, defaulting to 1. Each capture is limited to 4 MiB of Markdown and
1,024 canonical passages; a source exceeding either rebuild limit reports an
item failure and retains its previous index.

```json
{
  "crawl_id": "crawl_example",
  "limit": 2
}
```

Omit `model` to select the server's configured `EMBEDDING_MODEL`, or supply it to
select a specific backend. The response reports the effective model even for an
empty page. A continuation pins that model and the original selection cutoff;
captures completed after the first request do not enter the remaining pages.
The opaque cursor belongs to the original owner and scope. Submit the returned
`next_cursor` with the same scope and model to continue. A null cursor means the
selected collection has been exhausted. Replacing indexes does not move captures
between pages.

```json
{
  "model": "hash-bucket-v1",
  "items": [
    {
      "job_id": "capture_one",
      "url": "https://example.org/article",
      "model": "hash-bucket-v1",
      "status": "rebuilt",
      "markdown_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "stored": 3,
      "replaced": 1
    },
    {
      "job_id": "capture_two",
      "url": "https://example.org/another-article",
      "model": "hash-bucket-v1",
      "status": "failed",
      "stored": 0,
      "replaced": 0,
      "error_code": "embedding_failed",
      "error": "Embedding generation failed; the previous index was preserved"
    }
  ],
  "next_cursor": "opaque-continuation-token"
}
```

Each item reports `rebuilt` or `failed`, the capture identity, the selected model,
and the numbers of vectors stored and replaced. Successful items include the
SHA-256 of the indexed Markdown. Failed items can include that digest when the
source was readable, plus a safe error code and message. A provider or source
failure leaves the previous complete index intact. Successful replacement commits
vectors, source bindings, and index metadata together; empty visible Markdown
clears the prior index. Rebuilding does not rewrite the captured Markdown or its
publication evidence.

```bash
mdwb agent reindex --job-id capture_one
mdwb agent reindex --crawl-id crawl_example --limit 2
mdwb agent reindex --all --model sentence-transformers --limit 5
```

`--all` selects the owned corpus; every invocation still processes only one page.
The JSON agent envelope preserves every item and provides `next_actions` for the
next page and for individual failed captures. Continuations retain the scope,
effective model, page size, API endpoint, and any custom timeout. Failure retries
select one capture without carrying the collection cursor. These commands are
suggestions and are never executed automatically.

A successful page returns `complete` and exit code 0, including when more pages
remain. Any failed item returns `partial` and exit code 2. Request failures return
`error` and exit code 1; temporary HTTP or transport failures include a retry of
the same page because a lost response does not establish which writes completed.
The CLI read timeout defaults to 300 seconds and can be changed with `--timeout`.
Use `--text` for a readable result instead of the default JSON envelope.

### Reading a captured article

The article endpoints `/read`, `/find`, `/cite`, `/extract`, `/code`, `/tables/{index}`,
`/values`, `/summary`, `/todos`, and `/queries` consume a common verified source
from a `DONE` capture. A batch query uses one source revision for all its sections,
links, contents, and summary results.
The server checks the exact manifest bytes against a publication receipt recorded
in the capture's SQLite row, then verifies the Markdown, artifact inventory, and
published links against that manifest. Updating a Markdown file and its on-disk
manifest together does not create a valid publication. Source revisions and
current access are checked again after processing, before returning the result.
Quotes and hashes preserve the original UTF-8 content and line endings. Citations
also verify the selected PNG and any published DOM or OCR evidence used to
locate the quotation, and include those files in the final revision check.

Each Markdown or metadata file is limited to 4 MiB; a cited PNG is limited to
64 MiB. Two article operations may
read and process sources concurrently per server process; a cancelled request
retains its slot until its worker exits. Refusals include:

| Status and code | Meaning |
| --- | --- |
| `409 source_unverified` | The capture lacks an independent publication receipt or required published artifact hashes. |
| `409 source_mismatch` | The saved bytes disagree with the recorded publication or contain invalid source metadata. |
| `409 source_changed` | The capture or its evidence changed during processing. |
| `413 source_too_large` | A source exceeds the bounded reader's limit. |
| `429 article_capacity` | Both article processing slots stayed occupied for ten seconds; retry after `Retry-After`. |
| `404` | The capture is absent or current access is unavailable. |

The database migration preserves older captures without inventing publication
receipts from their current files. Raw artifact downloads remain available;
reprocess or recapture an older source to use these verified operations. New
cache hits and crawl reuse also require the independent receipt.

`POST /jobs/{id}/read` accepts a JSON body with optional `start_char` (default 0), `max_chars` (default 4096, range 1–8192), and `markdown_sha256`. The response returns up to 64 ordered `spans`. Joining their `quote` fields in order reconstructs the visible Markdown for this page. The character budget covers those quotations. The original Markdown can contain gaps between spans for link destinations, comments, or tile markers. A generated links appendix is excluded. Literal code examples remain readable.

Each span gives inclusive `start_char`, exclusive `end_char`, one-based `source_line`, and an optional `tile_index`. Offsets count Unicode characters in the original Markdown, whose length is `source_chars`. Submit `next_start_char` and the returned SHA-256 to continue. A null cursor means the article is exhausted. The API returns `409 stale_capture` for a changed revision and `409 capture_incomplete` for an unfinished capture. Use a span and revision with `/cite` for screenshot verification.

```bash
mdwb agent read <job-id> --max-chars 2000
mdwb agent watch <job-id> --once --read-chars 2000
```

### Browse the links in a saved capture

`GET /jobs/{id}/navigation` lists links from a completed capture without
visiting any destination. Filter with `q` for a substring in a label or URL,
and `source` for `dom`, `ocr`, `both` or `other`. The default page size is
25 and `limit` accepts 1–100.

Each link has an absolute, zero-based `index` in the original list. The page's
`offset`, `total` and `next_offset` count filtered links. To continue, repeat
the filters and supply `offset=next_offset` and the returned `links_sha256`.
A null `next_offset` ends the list. To inspect one selected link, omit the
filters and send its absolute index as `offset` with `limit=1` and the same
digest.

The digest covers the job, requested and effective document URLs, and the
full stored link data. Any change, even in a row outside the current filter,
causes HTTP 409 `stale_links` on a pinned request. Restart the list and review
the selection again. A nonzero offset without a digest returns HTTP 422.

`target_url` resolves relative HTTP(S) links against the captured document URL.
It is null for forms, ordinary local fragments and unsupported destinations.
Capture still applies its normal network policy when visiting a target.
For a fragment lookup in the article itself, use
`GET /jobs/{id}/follow?anchor=pricing`. That endpoint returns the original
Markdown destination and accepts `markdown_sha256` to pin the article revision.
It skips examples, images and the generated links appendix.

### Follow a selected link from the CLI

```bash
mdwb agent links "$job_id" --query fee --source dom --limit 10
mdwb agent follow "$job_id" "$index" --links-sha256 "$links_sha256" --read-chars 2000
```

The first command offers a continuation for the next page and up to five
`follow` commands. Review the returned labels and targets before selecting one.
Use the link's `index` and the page's `links_sha256` even if filtering leaves
just one result. The follow command verifies the selection, then submits a
capture through `POST /jobs`. It does not copy the source profile or cookies.
The result includes `source_job_id`, `links_sha256`, `selected_link` and the
new job receipt. Use `--no-wait` to receive the job ID and a watch command.

If the admission response is lost, the CLI retries with the same idempotency
key. When the outcome remains uncertain, use the returned retry command.
A stale link list stops the command before a new submission. Inspect the
updated list and choose the link again.

### Find every occurrence in one capture

`POST /jobs/{id}/find` searches the visible Markdown of a completed capture in document order.
Write the text as the page shows it, with all its signs: `open_gate()` also finds
`open\_gate()`, the way that name is stored outside of code, and a space also matches a
single line break. Inside code only the exact text matches. Text copied from
`result.md?raw=true` can keep its links and backticks. Matching is case-insensitive by
default. It skips link destinations, source comments and the generated links appendix.

```json
{"query": "annual fee", "limit": 10, "context_chars": 50}
```

Each match contains its exact `quote`, `start_char`, `end_char`, one-based `source_line`,
and surrounding `context` beginning at `context_start`. Character offsets count Unicode
characters in the original Markdown. A recorded `tile_index` identifies the source marker.
Use the quote, offset and response `markdown_sha256` with `/cite` to verify the stored PNG.

To continue, submit the same options with `start_char` set to `next_start_char` and
`markdown_sha256` set to the returned digest. A null cursor marks the last page. An
edited capture returns HTTP 409 with `stale_capture`. The page default is 25 matches
and the maximum is 100. Set `case_sensitive` to true for case-sensitive matching.

```bash
mdwb agent find <job-id> "annual fee" --limit 10
```

### Compare two saved captures

`POST /jobs/{id}/diff` compares the completed capture in the path (A) to
`other_job_id` (B). Both must be accessible to the caller. The comparison uses
the saved Markdown and makes no network request to the original page.

```json
{
  "other_job_id": "later-capture",
  "changes_only": true,
  "include_links": false,
  "limit": 10,
  "max_chars_per_section": 240
}
```

Sections appear in B's order, followed by removals in A's order. Matching uses
the case-folded heading and its zero-based `occurrence`. The preamble has an
empty heading. A change to the heading's case, level or body counts as a change.
Source comments and the generated links appendix are excluded. Literal code
examples remain part of their sections.

- `counts` gives `added`, `removed`, `changed` and `unchanged` totals across both
  documents. `total` counts sections matching the current filter before paging.
- Each changed section can include `a_source` and `b_source`. These contain the
  exact `quote`, half-open Unicode offsets `start_char` and `end_char`, a one-based
  `source_line` and an optional `tile_index`. The comparison looks for the first
  visible difference even deep in a long section. A missing side or a change
  confined to a hidden link target can leave a source null.
- With `changes_only: true`, each excerpt shows the corresponding quotation,
  up to the smaller of `max_chars_per_section` and 512 characters. Use zero for
  counts and section metadata without quotations.
- Resume with the same filters, `offset` set to `next_offset`, and both returned
  digests `a_markdown_sha256` and `b_markdown_sha256`. A null `next_offset` marks
  the end. A stale digest returns HTTP 409 with `stale_capture`. Nonzero offsets
  without both hashes return HTTP 422. The page limit is 1–100 and defaults
  to 25 in changes-only mode.

By default the API includes unchanged sections, prefix excerpts and the full
link sets (`links_a_only`, `links_b_only` and `links_common`). Omit `limit` for
the full comparison or use `include_links: false` to keep each page small.
Each Markdown input can be up to 4 MiB. Check `partial` and `warnings` before
interpreting a missing section as a removal from the original page.

### Review and verify changes from the CLI

```bash
mdwb agent diff "$before" "$after" --limit 10
mdwb agent diff "$before" "$after" --limit 10 --offset "$next_offset" \
  --a-markdown-sha256 "$a_markdown_sha256" --b-markdown-sha256 "$b_markdown_sha256"
```

The agent command returns ten changes per page by default, omits link sets
and limits excerpts to 240 characters. Add `--all-sections` to see unchanged
sections and prefix excerpts. If another page is available, the first entry
in `next_actions` is the complete continuation command. Each available source
also has an `agent read` command and, when a source tile is identified, an
`agent cite` command to verify the quotation against the saved PNG. These
commands carry the digest and source offset for the correct side of the
comparison. A partial capture returns exit status 2 with its warnings.

### Page through extracted numbers and dates

`GET /jobs/{id}/values` returns visible numeric and date occurrences from a
completed capture, in source order. It uses the same visibility rules as
citation resolution: hidden link destinations and titles, reference definitions,
source comments, and the generated links appendix cannot become extracted facts.
Code examples are excluded from numeric/date extraction. Values are literal
source text, without inferred units or normalization.

| Query | Default | Meaning |
|---|---|---|
| `offset` | `0` | Zero-based occurrence index within the selected kind |
| `limit` | `25` | Maximum returned occurrences, from 1 to 200 |
| `kind` | omitted | All values, or only `number` or `date` |
| `markdown_sha256` | omitted | Require this exact captured revision |

The response contains `job_id`, `url`, `markdown_sha256`, the effective `kind`,
`offset`, `limit`, exact `total_values`, `values`, and `next_offset`. Each value
includes `kind`, literal `text`, one-based `source_line`, and inclusive
`start_char` / exclusive `end_char` Unicode offsets in the original Markdown.
Repeated values remain separate occurrences. An offset at or beyond the end
returns an empty page; `next_offset: null` indicates exhaustion. Paging retains
only the requested value payloads while counting all eligible occurrences.

```bash
mdwb agent extract <job-id> --values --limit 25
mdwb agent extract <job-id> --values --kind date --offset 25 --limit 25
```

CLI `next_actions` preserve the kind, page size, and Markdown digest, and offer
an exact citation command for each returned value. Pass the returned digest on
subsequent requests: a changed capture returns `409 stale_capture`. An unfinished
capture returns `409 capture_incomplete`. Authorization is the same as for other
capture artifacts.

The overview at `/jobs/{id}/extract` still returns at most 200 values and reports
`values_truncated`. Its CLI continuation now resumes through `/values` after
those 200 occurrences. A complete value page exits 0 even when more pages remain;
source capture truncation or validation failures set `partial`, include warnings,
and cause the CLI to exit 2. Request failures exit 1. Select `--values` separately
from table preview or `--table` options.

The overview and `/jobs/{id}/result.json` return the first 200 links and report
the number of all links as `total_links`. `/jobs/{id}/toc` returns `max_links`
of them (50, at most 200) and reports `total_outbound_links`.
`/jobs/{id}/links.json`, `mdwb links` and `mdwb agent links` have them all.

### Page through code blocks

`GET /jobs/{id}/code` returns the fenced code blocks of a completed capture in
source order, each with its whole text. It takes `offset`, `limit` (25, at most
200) and `markdown_sha256` with the same meaning as for values. The response
contains `job_id`, `url`, `markdown_sha256`, `offset`, `limit`,
`total_code_blocks`, `code_blocks` and `next_offset`. Each block has its
`language` (or `null`), its `content` without the indentation of a list or
quotation around it, the one-based `source_line` of its fence, and
`total_chars`.

```bash
mdwb agent extract <job-id> --code --limit 25
mdwb jobs extract <job-id> --only code
```

The first command prints one page and the command for the next one; the second
prints every block. The overview at `/jobs/{id}/extract` reports
`total_code_blocks` and returns the first 50, each cut after 2,000 characters
with `content_truncated: true`.

Code that is longer than one screenshot has a block of its own per screenshot
in the stored Markdown, so that each part stays beside the `source` comment of
its tile. `<!-- code-continued -->` stands in front of every part after the
first. `/code`, `/extract`, `/export.md`, `result.md?raw=true`, HTML and PDF
exports and the web pages put the parts together again; do the same if you
process the stored Markdown yourself.

### Links and inline code of Tesseract captures

Tesseract returns words without their links. In the Markdown for readers
(`result.md?raw=true`, `/export.md`, HTML and PDF exports and the web pages)
links and inline code stand at their words:

```markdown
Call [`open_gate()`](https://a.example/api#gate) before the [pilot](https://a.example/pilot) leaves.
```

A link is written only if the words read at its place in the screenshot are those
of the page, and if it leads to an `http`, `https` or `mailto` address. In the
stored Markdown the sentence stays whole, so that it can be found and cited. A
comment after the `source` comment says where the links and the code are:

```markdown
<!-- inline: 7+12=https://a.example/api#gate 7+12=code 31+5=https://a.example/pilot -->

Call open\_gate() before the pilot leaves.
```

Each entry is a start, a length and an address or `code`. Both count Unicode
characters, from the end of the comment. `links.json` calls such links `DOM only`,
because nothing read them from the picture. `/read`, `/find` and search return the
sentence without them. The optional semantic pass gets the links written out, and
its answer is stored that way.

### Citations from exact captured occurrences

`POST /jobs/{id}/cite` accepts a quotation and optional occurrence and revision checks:

```json
{
  "span": "Revenue grew 12%.",
  "start_char": 184,
  "markdown_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

`start_char` is a zero-based Unicode character offset in the original stored Markdown, including source comments and original line endings. It is not a UTF-8 byte offset or an offset in `?raw=true` output. The server verifies `markdown[start_char:start_char + len(span)] == span`; a mismatch returns HTTP 409 with `code: span_mismatch`. Supplying the SHA-256 rejects a changed document with HTTP 409 and `code: stale_capture` before resolving any evidence. Search returns the matching offset as `match_start`; numeric/date extraction returns it as `start_char`. Both return the document digest.

The fields remain optional. Without `start_char`, the quotation can be written as the page shows it or as `result.md?raw=true` has it, with links and backticks (see `/find`); `span` in the answer is the stored text. It must occur exactly once in eligible captured content; repeated text returns HTTP 409 and `code: ambiguous_span`. With an offset, repeated text can resolve to its particular source tile. Selecting generated provenance comments, crossing a provenance boundary, or selecting a generated link destination still fails with `source_unavailable`. Source-like comments and appendix headings inside fenced code are literal captured examples and do not change provenance. When code contains a marker matching an actual captured tile, the server refuses uncertain attribution with `source_unavailable` rather than assigning text to the preceding tile.

Successful responses include the verified document/tile SHA-256 values, the selected half-open `start_char`/`end_char` range, the tile path, and `support`. `dom_element` support includes a corroborated pixel band and highlight URL; in a PDF with text it is the lines that the quotation runs over. Local Tesseract captures can return `ocr_line`, with `y0_px` and `y1_px` bounding the matching recognized line in the saved PNG, or all lines that the quotation runs over. This also works for scanned PDF pages and frozen-source OCR reruns. It identifies whole lines, not individual characters or words.

OCR line evidence is saved in `artifact/ocr_layout.json` and bound to the image and published artifact hashes. Altered evidence returns `409 source_mismatch`. Text that the tile shows more than once and selections cutting through generated Markdown escapes or entities do not receive an OCR line highlight. `tile` support verifies the whole source tile when a unique visual band is unavailable. Tile bytes and geometry must agree with stored provenance. The CLI preserves the same checks:

```bash
mdwb agent cite --start-char 184 --markdown-sha256 <sha256> -- <job-id> 'Revenue grew 12%.'
```

### Source-grounded summaries and tasks

`GET /jobs/{id}/summary?sentences=5` returns the first visible article sentences
from a completed capture. `sentences` accepts 1–12. Menus, buttons and link lists
are skipped: a paragraph counts if it holds whole sentences, and if the page has a
single top heading with most of its prose below, the summary begins there. Notices of
fewer than eight words before the first full paragraph ("For other uses, see …") are
left out. Notices inside the article can still appear, such as a sponsor's line. The existing `summary` string
contains the selected prose; URL, section count, character count, outbound-link
count, embedding model, and generation time remain separate fields. The method
is explicitly `extractive-first-sentences`: it selects source sentences without
generating interpretations or new claims. The `summary` query in
`POST /jobs/{id}/queries` uses the same implementation.

`GET /jobs/{id}/todos?limit=8` extracts unfinished checkboxes, explicit `TODO:` /
`Task:` / `Action:` markers, and list items beneath headings that announce tasks, such
as “Next Steps” or “Action items.” Headings that only mention them, such as “GitHub
Actions” or “Next article,” don't count. Web captures read with Tesseract keep the
page's checkboxes as `- [ ]` and `- [x]`. `limit` accepts 1–200. Completed checkboxes, generic explanatory
paragraphs, and fenced/indented examples do not become tasks. The `todos` array
contains only extracted source actions; its method is `source-task-extraction`.

Both responses include the exact `markdown_sha256` revision and a `sources`
array. Each entry has its display `text` and one or more exact source `spans`:

```json
{
  "text": "Revenue grew 12%.",
  "spans": [
    {"quote": "Revenue grew 12%.", "start_char": 184, "end_char": 201, "source_line": 7}
  ]
}
```

Offsets count Unicode characters in the original Markdown, including its
original line endings: `markdown[start_char:end_char] == quote`. Each span
stays within visible source evidence. A sentence containing a Markdown link may
have several spans so its hidden destination/title is never presented as visual
evidence. Real comments, capture provenance, and the generated Links Appendix
are excluded. Inline code remains literal article text.

Pass a span's `quote` and `start_char`, together with the response's
`markdown_sha256`, to `POST /jobs/{id}/cite` for tile/DOM verification. An exact
Markdown binding does not itself claim a DOM highlight; citation verification
determines the available support and refuses stale or unsupported evidence.

Both endpoints enforce capture ownership and return `409 capture_incomplete`
until the capture reaches `DONE`. Responses expose `partial` and `warnings` for
capture truncation, validation failures, overlong clipped quotations, or a task
limit that omitted additional actions. A summary with no extractable prose is
empty and partial; a completed capture with no explicit unfinished tasks returns
an empty `todos` array. Selecting the requested number of summary sentences is
normal completion. Individual quotations are bounded to 8,192 characters.

```bash
mdwb agent summarize <job-id> --sentences 5
mdwb agent todos <job-id> --limit 8
```

These canonical commands call the same public endpoints, retain the complete
response in their versioned agent envelope, and include safely quoted,
revision-bound `cite` continuation commands. Exit 0 means complete, exit 2 means
partial, and exit 1 means an error or refusal.

### Job event cursors

`GET /jobs/{id}/events` streams NDJSON entries with a per-job `sequence`.
Reconnect with `?after=<last sequence received>` to resume strictly after that
entry. `?after=-1` requests history from the first entry. `?since=<ISO timestamp>`
is a timestamp filter; use the sequence cursor for exact reconnection.
`GET /jobs/{id}/events.json` returns the same retained entries in one response.

Use `mdwb events JOB` to export that history as NDJSON or `mdwb watch JOB --once` to print it once. Both accept `--after SEQUENCE` (exclusive) and `--since TIMESTAMP`. A live watch resumes from its last journal sequence after a disconnect and exits on `DONE`, `FAILED`, or `CANCELLED`. `mdwb events JOB --follow` continues tailing the journal. If the requested sequence has expired, the CLI exits with an error so a caller can inspect the current job before choosing a new cursor.
Unknown jobs return 404. Invalid cursors return 400/422; expired or future cursors
return 409 with `code: event-history-gap`, the available sequence range and the
job snapshot URL to reload.

History retains 500 events and each subscription queues at most 128. The stream
replays a subscriber's missed entries while they remain in history. If they have
expired, it emits an `event: gap` NDJSON entry and closes, so clients can reload
the snapshot instead of silently losing progress. Canonical entries and both
cursor sequences are stored atomically in SQLite before publication. Reopening
the API preserves the same IDs and replays the same retained suffix. The active
replay window remains500 entries; older journal rows are retained as storage,
with retention/purge policy still pending. No history is regenerated for results
created before journaling. SSE can display their current stored result without
issuing a fabricated sequence ID.

`GET /jobs/{id}/stream` uses the same event history and replay rules. Supply
`?after=<sequence>` or the native EventSource `Last-Event-ID` header (the header
takes precedence on reconnect). Each entry sends its HTML progress and, for
DONE, Markdown first; the final `job-event` frame carries the canonical JSON
entry and `id: <sequence>`. A disconnect before this final frame replays the
entire update. Heartbeats do not advance the cursor. Expiration returns 409
before streaming, or an SSE `gap` event followed by closure during streaming.

`GET /jobs/stream` streams canonical JSON entries across this owner's jobs.
Its SSE ID is an opaque owner-scoped cursor; supply it unchanged as
`Last-Event-ID` or `?after=<cursor>`. A new subscription starts at the current
tail, then receives live events; reconnect replays strictly after the ID.
Each owner retains up to 500 entries, independently of other owners' traffic.
Cursors from another owner, expired history or a future position return409;
malformed cursors return400. A valid cursor survives process restart. A bounded subscriber recovers drops from retained history
or receives an explicit `gap`. Reload `/jobs` after a gap. The dashboard event
panel also reconnects NDJSON by sequence rather than timestamp.

Both transports poll committed history every second while idle, so another
process writing to the same database is observed without needing a reconnect.
The writer admits at most1024 pending events; each subscriber queues at most128.
Storage failure returns503 with `code: event-journal-unavailable` before a feed
opens, or an `error` entry followed by closure after streaming has started.
Uncommitted events never advance a client cursor.

A crash after a terminal run write but before its event commit is reconciled
under the same SQLite write lock. The journal records one new current snapshot
with `data.reason: terminal-record-recovery`; it does not invent missing earlier
stages. An already acknowledged cancellation/failure reconciles the run's
terminal status without duplicating its event. New uncached captures persist
their request, owner, execution backend and initial event before admission is
acknowledged. The API recovers local captures after restart; Redis captures
retain their separate worker delivery. Recovery keeps the job ID and starts a
fresh artifact directory after obtaining the exclusive writer lock. An active
peer process is never treated as an abandoned capture merely because its last
event is old.

### Resume completed OCR tiles after a crash

For HTTP OCR backends, each validated tile response is saved durably before its
completion is published. Recovery of the same admitted job reuses those complete
responses and submits only missing tiles. Saved responses retain the full text
and original provider request metadata; the limited live Markdown preview is
not the recovery source. Recovered and newly completed tiles are assembled in
their original screenshot order before stitching.

A tile receipt is bound to the job owner, immutable screenshot checkpoint, tile
index and SHA-256, and the effective provider request identity. That identity
includes the backend, endpoint, model and alias policy, prompt, and output
options. Another backend's partial output is never mixed into a failover result.
Changed inputs cannot reuse an incompatible receipt, and corrupt receipts stop
recovery with an explicit checkpoint error. Each complete receipt is limited to
20 MiB of serialized JSON; output is never truncated to make it reusable.

The final manifest reports `ocr_reused_tiles`, and `ocr_batches[].reused` marks
original provider receipts recovered by this attempt. Reused receipts do not
increase this attempt's OCR request, payload, latency, or quota accounting. A
response lost before its checkpoint commits can still require another provider
request; checkpointing does not provide exactly-once execution at the provider.

Recovery is automatic for interrupted jobs. Explicit `/reprocess` creates a new
job with its own OCR receipts and performs the requested new processing. The
local `focr` CLI reports all tiles together at the end. If it is stopped before
that, no tile of this run is saved; otherwise a resumed job reuses the finished ones.

### Health Check

```http
GET /health
```

Check if the service is healthy. No authentication required.

**Response 200 OK**:
```json
{
  "status": "healthy",
  "version": "0.1.0",
  "timestamp": "2024-11-09T12:00:00Z"
}
```

---

### Saved Browser Logins

The following endpoints use the current API owner's profile namespace. An
administrator's key does not expose another owner's login state. Responses
contain metadata and set `Cache-Control: private, no-store`.

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/profiles` | `{"profiles": [...]}` with this owner's saved logins |
| `GET` | `/profiles/{id}` | Metadata for one saved login, or `404` |
| `PUT` | `/profiles/{id}` | Import Playwright storage state and return metadata |

An import accepts `Content-Type: application/json` and this body:

```json
{
  "storage_state": {"cookies": [], "origins": []},
  "expected_revision": null
}
```

Omitting `expected_revision` (or setting it to `null`) creates a new profile.
To replace an existing profile, supply the exact `revision` returned by its
metadata endpoint. Comparison and atomic publication share one process-safe
profile lock; a concurrent change returns `409` without replacing the current
state. A successful import returns:

```json
{
  "id": "research",
  "revision": "<64 lowercase hexadecimal SHA-256 characters>",
  "updated_at": "2026-01-01T00:00:00+00:00",
  "cookie_count": 0,
  "origin_count": 0
}
```

Imported state supports cookies, local storage, and IndexedDB, with a 2 MiB
canonical JSON limit and bounded nesting/entry counts. Empty newer Playwright
OPFS/passkey placeholders are accepted, but nonempty unsupported state returns
`422`. Invalid state/IDs/revisions return `422`, oversized state returns `413`,
and unavailable storage returns `503`. Validation errors never echo the
submitted cookies or tokens. No endpoint exports stored credentials.

Use the saved ID in `POST /jobs` as `profile_id`, or with CLI `--profile`.
Each active capture keeps a private copy of the input state. Its manifest
records the input `profile_state_sha256` and a refresh status of `saved`,
`conflict`, `invalid_state`, `invalid_profile`, `too_large`, or `unavailable`. A late capture cannot replace
newer state, and its cache identity continues to describe the login it used.
Credentials are not copied into durable dispatch payloads. If a queued request
is reconstructed after its profile changes, input-identity verification rejects
it; resubmit under the new revision.

CLI equivalents are `mdwb profiles list --json`, `mdwb profiles show <id> --json`,
and `mdwb profiles import <id> <state.json> --json`. Replacement additionally
requires `--expected-revision <revision>`.

### Create Capture Job

```http
POST /jobs
```

Submit a URL for capture and conversion to Markdown.

**Headers**:
```http
Content-Type: application/json
X-API-Key: mdwb_your_api_key
```

**Request Body**:
```json
{
  "url": "https://example.com/article",
  "profile_id": "default",
  "reuse_cache": true
}
```

**Parameters**:
- `url` (required): URL to capture
- `profile_id` (optional): Browser profile ID for authenticated captures
- `reuse_cache` (optional, default: true): Use cached result if available

**Response 202 Accepted**:
```json
{
  "id": "job_abc123def456",
  "state": "BROWSER_STARTING",
  "url": "https://example.com/article",
  "created_at": "2024-11-09T12:00:00Z",
  "cache_hit": false
}
```

**Response 200 OK** (Cache Hit):
```json
{
  "id": "job_abc123def456",
  "state": "DONE",
  "url": "https://example.com/article",
  "created_at": "2024-11-09T11:55:00Z",
  "cache_hit": true,
  "cache_source_job_id": "job_xyz789",
  "manifest": { ... }
}
```

---

### Get Job Status

```http
GET /jobs/{job_id}
```

Get the current status and details of a capture job.

**Path Parameters**:
- `job_id`: Job identifier returned from POST /jobs

**Response 200 OK**:
```json
{
  "id": "job_abc123def456",
  "state": "OCR_RUNNING",
  "url": "https://example.com/article",
  "progress": {
    "done": 5,
    "total": 10
  },
  "manifest": {
    "tiles_total": 10,
    "capture_ms": 3421,
    "ocr_ms": null,
    "stitch_ms": null
  }
}
```

**Job States**:
- `BROWSER_STARTING`: Launching browser
- `NAVIGATING`: Loading page
- `SCROLLING`: Performing viewport sweeps
- `CAPTURING`: Taking screenshots
- `TILING`: Processing images
- `OCR_SUBMITTING`: Submitting tiles to OCR
- `OCR_WAITING`: Waiting for OCR completion
- `STITCHING`: Assembling Markdown
- `DONE`: Completed successfully
- `FAILED`: Job failed (check `error` field)

---

### Read Markdown while OCR is running

`GET /jobs/{id}/preview` returns the current provisional OCR text before the capture finishes. Both browser views display it automatically. The response includes `state`, `generation`, `sequence`, `total_tiles`, `completed_tiles`, `truncated`, `markdown`, and ordered `chunks`. Each chunk identifies its source tile, SHA-256, vertical offset, dimensions, and scale. Text is not yet stitched or deduplicated and always carries `incomplete: true`.

The preview contains at most the first 64 tiles and 8 KiB of UTF-8 per tile. These preview limits do not truncate the final capture output. `?after=<sequence>` returns HTTP 204 if the projection has not changed. Responses are owner-scoped and use `Cache-Control: no-store`.

`markdown-reset` and `markdown-chunk` events are published through both SSE and NDJSON as tiles succeed, with normal durable event cursors. A backend retry starts a new generation and discards earlier preview text. The native `focr` CLI exposes its batch output after the batch returns. Reconnecting clients can fetch `/preview` to recover text even when its events have left the normal 500-entry replay window.

Failed and cancelled captures retain their last provisional text with an incomplete status. Previews never become cache hits, final result artifacts, search indexes, citations, or HTML/PDF exports. Once the capture reaches `DONE`, `final_url` identifies its canonical Markdown; clients should replace the preview with that result.

### Get Markdown Output

```http
GET /jobs/{job_id}/out.md
```

Download the generated Markdown for a completed job.

**Response 200 OK**:
```markdown
# Example Page

This is the content of the captured page...

<!-- tile_id=0 sha256=abc123... -->
More content from first tile...

---

## Links

### Internal Links
- [Home](https://example.com/)
...
```

**Response 404 Not Found**:
```json
{
  "detail": "Job not found or not completed"
}
```

---

### Export a captured page to HTML or PDF

```http
POST /jobs/{job_id}/exports
Content-Type: application/json
X-API-Key: mdwb_your_api_key

{"format": "pdf"}
```

This opt-in endpoint renders a `DONE` capture with **fmd 0.11.1**, which `install.sh`
and the Docker image bring. `format` is `html` (the default) or `pdf`. Add `markdown_sha256` to require
an exact captured revision; a mismatch returns 409. The same job ownership and
authentication rules apply to rendering, downloading, and the receipt.
Cookie-authenticated POST requests require the existing same-origin protection.
See [configuration](config.md#html-and-pdf-exports) for the renderer.

The 200 response contains `job_id`, `format`, `source_sha256`, `source_bytes`,
`sha256` (the document digest), `size_bytes`, `renderer`, `renderer_version`,
`schema_version: "mdwb.export.v1"`, `source_date_epoch: 0`,
`remote_images: false`, warning codes, and `reused`. `artifact_url` downloads the
document, `receipt_url` downloads its JSON receipt, and `preview_url` is provided
for HTML. `artifact_path` locates the derived document inside the capture:
`exports/<source_sha256>/fmd-0.11.1-v2/<format>/out.<format>`.

```http
GET /jobs/{job_id}/exports/html?markdown_sha256=<source_sha256>
GET /jobs/{job_id}/exports/pdf?markdown_sha256=<source_sha256>&download=true
```

GET validates the current source and the stored document against its receipt.
It returns 404 until an export exists; it never starts the renderer. HTML is
inline unless `download=true`; PDF is always an attachment. Responses include
`X-MDWB-Source-SHA256`, an output-digest ETag, `Cache-Control: private, no-store`,
`X-Content-Type-Options: nosniff`, and a sandbox content security policy.
Downloaded HTML also embeds its restrictive resource/script policy and source
digest. The browser preview uses an empty-sandbox iframe, preserving the existing
Markdown browsing view and its links.

Native config, local file includes/assets, and remote image fetching are disabled.
External HTML images are blocked by the document policy; missing PDF images use
their alt text and produce `unresolved_image` warnings. A PDF can't show
right-to-left scripts: it names them, as in `(Arabic script)`, with the warning
`right_to_left_text`. The warning `missing_glyphs` says that other characters
appear as boxes. HTML exports show both. Both formats give the Links Appendix as
one paragraph, without links to places on the captured page itself and without
the notes on how each link was found. The original Markdown,
tiles, capture manifest, and provenance are retained. Derived files and receipts
appear in artifact inventories and refreshed bundles.

The server accepts at most two concurrent renders and four downloads
per process, caps input at 4 MiB and output at 32 MiB, and enforces
`MDWB_EXPORT_TIMEOUT_SECONDS` (default 30). Processes are killed and reaped on
cancellation or timeout; admitted disk work drains before capacity is reused.
The document and receipt are published atomically, and repeated requests reuse
only hash-verified outputs. Errors use `{"detail": {"code": "...", "message": "..."}}`:

| Status | Meaning |
| --- | --- |
| 404 | Job is unknown/not owned, or export has not been generated. |
| 409 | Capture is unfinished, the source changed, or the export receipt/path is invalid. |
| 413 | Captured Markdown exceeds the input limit. |
| 422 | Invalid format/request, renderer failure, or output-limit violation. |
| 429 | Render/download slots are busy; retry after the supplied `Retry-After`. |
| 502 | The renderer returned an invalid document. |
| 503 | fmd is missing, cannot start, has the wrong version, or export storage is unavailable. |
| 504 | Rendering exceeded its deadline and the renderer was stopped. |

The CLI verifies the downloaded byte count and SHA-256 before replacing `--out`:

```bash
mdwb export JOB_ID --format html --out article.html
mdwb export JOB_ID --format pdf --out article.pdf --json
mdwb export JOB_ID --format pdf --markdown-sha256 SHA256 --out article.pdf
```

`--json` prints the receipt metadata and saved path. A failed request or integrity
check preserves an existing output file. `--timeout` controls the CLI HTTP budget
(default 65 seconds); increase it if the server's export deadline is longer.

---

### Get Links JSON

```http
GET /jobs/{job_id}/links.json
```

Download extracted links as JSON.

**Response 200 OK**:
```json
{
  "links": [
    {
      "href": "https://example.com/about",
      "text": "About Us",
      "rel": "",
      "source": "dom"
    }
  ],
  "by_domain": {
    "example.com": [
      {
        "href": "https://example.com/about",
        "text": "About Us"
      }
    ]
  },
  "total": 42,
  "internal": 30,
  "external": 12
}
```

---

### Get Manifest

```http
GET /jobs/{job_id}/manifest.json
```

Download complete capture metadata and provenance information.

**Response 200 OK**:
```json
{
  "url": "https://example.com/article",
  "started_at": "2024-11-09T12:00:00Z",
  "finished_at": "2024-11-09T12:01:23Z",
  "metadata": {
    "cft_version": "chrome-130.0.6723.69",
    "playwright_version": "1.48.0",
    "ocr_model": "olmOCR-2-7B-1025-FP8",
    "viewport": {
      "width": 1280,
      "height": 2000,
      "device_scale_factor": 2
    }
  },
  "tiles_total": 10,
  "capture_ms": 3421,
  "ocr_ms": 8765,
  "stitch_ms": 234,
  "sweep_stats": {
    "sweep_count": 10,
    "total_scroll_height": 18500,
    "shrink_events": 0
  },
  "warnings": [],
  "seam_markers": [
    {
      "prev_tile": 0,
      "next_tile": 1,
      "overlap_hash": "abc123"
    }
  ]
}
```

---

### List Jobs

```http
GET /jobs?limit=20&offset=0&status=DONE
```

List recent jobs (newest first).

**Query Parameters**:
- `limit` (optional, default: 20): Max results
- `offset` (optional, default: 0): Pagination offset
- `status` (optional): Filter by job state

**Response 200 OK**:
```json
{
  "jobs": [
    {
      "id": "job_abc123",
      "url": "https://example.com/article",
      "state": "DONE",
      "created_at": "2024-11-09T12:00:00Z",
      "cache_hit": false
    }
  ],
  "total": 156,
  "limit": 20,
  "offset": 0
}
```

---

### Cancel Job

```http
POST /jobs/{job_id}/cancel
```

Request cancellation of a pending or running job. The response is the current
job snapshot. A queued capture can become `CANCELLED` immediately; an active
capture may still report `CAPTURING` or `PERSISTING` while its capture and admitted writes drain.
Poll the job or follow its event stream for the final state.

Cancellation is recorded in the shared SQLite journal, including for ordinary
local captures handled by another API process. The process doing the capture
observes that intent and holds its per-job writer lock until capture cleanup,
admitted storage work, and final events have drained. Cache-hit copies and
captures waiting on an in-flight cache source follow the same rule. Cancelling
a cache follower does not cancel its source capture.

For both durable backends, cancellation is recorded before notifying the
executor. Redis abort delivery is an optimization; the intent survives a lost
abort or Redis outage. An accepted request
emits a `cancellation_requested` journal entry and prevents a late result from
changing that capture to `DONE`. Repeated requests preserve the original reason.
Completion and cancellation are ordered by their database transactions: a
completed capture keeps its terminal state if completion committed first.

**Response 200 OK** (active capture; additional snapshot fields omitted):
```json
{
  "id": "job_abc123",
  "state": "CAPTURING",
  "url": "https://example.com"
}
```

**Response 404 Not Found**:
```json
{
  "detail": "Job not found"
}
```

---

### Start Crawl

```http
POST /jobs/crawl
```

Start a crawl from a seed URL. Each page uses the normal capture pipeline and
the requesting API key's owner. Discovered links expand breadth-first, subject
to the page limit, depth limit, domain allowlist, and robots policy.

If the main document returns HTTP 4xx or 5xx, the crawl records that URL as
`failed` with its HTTP status and skips its outbound links. The result's
`job_id` still opens the captured error page, including its Markdown and manifest.
Other pages already in the crawl continue.

`max_concurrency` controls active page captures within this crawl (default 1,
range 1–16). Shared capture and OCR capacity limits still apply. Pages at one
depth finish before deeper pages are admitted. `crawl_delay_ms` sets minimum
spacing between admissions, including after a restart; overlapping captures
do not bypass that pacing or the exact `max_pages` budget.

The parent, frontier, owner, child IDs, and capture options are committed to the
runs database. Admission reserves each child's ID before capture starts, and
commits a page outcome together with its discovered URLs. The capture profile,
OCR policy, and cache preference are retained for recovery. Active crawls count
toward a shared admission limit; a full queue returns HTTP 503 with `Retry-After`.

Send `Idempotency-Key` to make initial crawl admission recoverable. The same
owner, key, and validated request recover the original crawl and its current
child IDs; the parent, seed, ownership grant, and receipt are committed together.
An interrupted response can therefore be retried without launching another
traversal. A receipt is replayed before current capacity or capture settings are
checked. Completed and cancelled parents stay terminal and keep their existing
frontier; replay never adds the seed again.

The key shares the capture, reprocess, and batch namespace. Reusing it for a
different operation, seed, limit, domain scope, or capture option returns HTTP
409 (`idempotency-key-conflict`). A missing, revoked, or damaged saved parent
returns HTTP 410 (`idempotency-result-unavailable`), consuming the old key rather
than silently recapturing pages. The key uses the same 1–200 visible ASCII
character validation as capture admission. Unkeyed requests continue to create
new crawls. Revoked crawl grants prevent new page admission and exclude the
parent from status, catalog, recovery, and capacity accounting.

**Request Body**:
```json
{
  "url": "https://example.com/index.html",
  "max_pages": 10,
  "max_depth": 1,
  "max_concurrency": 3,
  "domain_allowlist": ["example.com"],
  "respect_robots_txt": true,
  "crawl_delay_ms": 500,
  "reuse_cache": true
}
```

**Response 202 Accepted**:
```json
{
  "crawl_id": "crawl_xyz789",
  "seed_url": "https://example.com/index.html",
  "status": "running",
  "started_at": "2026-01-01T12:00:00+00:00",
  "max_concurrency": 3,
  "child_job_ids": [],
  "queued_urls": ["https://example.com/index.html"]
}
```

`mdwb crawl` generates a key automatically and prints it before making a request.
Use `--idempotency-key` to retain an operation across separate invocations:

```bash
mdwb crawl https://example.com/index.html --max-pages 100 --max-depth 2 --idempotency-key site-import-001 --json
mdwb crawl https://example.com/index.html --idempotency-key site-import-002 --no-watch --json
mdwb crawls show crawl_xyz789 --json
```

Transport failures retry the identical payload and key at most three times.
An uncertain submission includes a recovery command with the original options;
an acknowledged parent includes a `crawls show` continuation. These commands
preserve the API path and omit embedded API credentials and query parameters.
JSON output retains the observed crawl fields and adds `idempotency_key` and
`next_actions`. Ctrl-C stops observation without cancelling the crawl and exits
130 with recovery information. A terminal crawl with any failed or cancelled
member exits nonzero, including when the parent's traversal status is
`completed`. An already-completed `--no-watch` replay reads its final status once
to distinguish a successful import from a traversal that recorded page failures.

---

### List Crawls

```http
GET /crawl?status=running&limit=50&offset=0
```

Find persisted crawls owned by the requesting API key, including crawls admitted
by another API process or recovered after restart. Anonymous requests see only
anonymous crawls. The catalog uses the same shared runs database as crawl status
and cancellation.

`status` is optional and accepts `pending`, `running`, `completed`, `failed`, or
`cancelled`. `limit` defaults to 50 and accepts 1–100; `offset` defaults to 0 and
must be nonnegative. Invalid filters return 422. Results are ordered by
`started_at` descending, then `crawl_id` ascending for stable ties.

The response contains `items`, `total`, `filtered`, and `filters`. `total` counts
this owner's crawls matching the status filter before pagination; `filtered` is
the number of items on this page. `filters` echoes the applied values as strings.
An empty or out-of-range page returns an empty `items` array, without changing
the matching `total`.

Each item contains the scalar fields shown in the crawl status response below,
including `active`, `pending`, `completed`, `failed`, `max_concurrency`, and
`cancel_requested`. Page outcomes and queued URLs are available through
`GET /crawl/{crawl_id}`. Listing computes counters in the database and reads one
consistent snapshot for the page and its total, keeping the response bounded
even when a crawl has a large discovered frontier.

Counters describe the persisted traversal journal: `visited` counts admitted
pages, including active and cancelled children; `completed` counts successful
pages, and `failed` counts failed pages. `pending` counts discovered pages that
have not been admitted, which can remain after a page budget is reached or a
crawl is cancelled. A terminal parent can therefore retain pending URLs.

The CLI provides the corresponding inspection and cancellation commands:

```bash
mdwb crawls list --status running --limit 20 --json
mdwb crawls show crawl_xyz789 --json
mdwb crawls cancel crawl_xyz789 --json
```

`show` and `cancel` return a single status snapshot. After requesting cancellation,
inspect `status` and `cancel_requested`; a running parent can still be draining
active children. Once captures are available, use the same crawl ID with
`mdwb search "query" --crawl-id crawl_xyz789 --mode hybrid --json`.

---

### Get Crawl Status

```http
GET /crawl/{crawl_id}
```

Get persisted traversal status and per-page outcomes from any API process using
the same runs database. Startup and periodic reconciliation resume unfinished
crawls. A completed child is reused even when its parent stopped before recording
the result; every interrupted local child resumes with its original ID. Redis workers
retain their separate execution lifetime while the API recovers its traversal.
Processes must share the runs database, artifact storage, and capture lock paths;
Redis alone does not replicate those files.

Graceful service shutdown pauses durable crawls and durable local captures,
including ordinary `/jobs` submissions and crawl children, without requesting
user cancellation. Completed results and unvisited URLs remain available after
restart. Profile access and owner-scoped capture policy still apply to resumed
work. A changed capture configuration that disagrees with the admitted identity
fails the capture rather than producing a different result under the same ID.

**Response 200 OK**:
```json
{
  "crawl_id": "crawl_xyz789",
  "seed_url": "https://example.com/index.html",
  "status": "completed",
  "started_at": "2026-01-01T12:00:00+00:00",
  "finished_at": "2026-01-01T12:00:05+00:00",
  "error": null,
  "cancel_requested": false,
  "max_pages": 10,
  "max_depth": 1,
  "max_concurrency": 3,
  "visited": 1,
  "completed": 1,
  "failed": 0,
  "active": 0,
  "pending": 0,
  "queued_urls": [],
  "results": [
    {
      "url": "https://example.com/index.html",
      "job_id": "job_abc123",
      "status": "success",
      "depth": 0,
      "discovered_links": 0,
      "error": null
    }
  ]
}
```

---

### Continue a Partial Crawl

```http
POST /crawl/{crawl_id}/resume
Idempotency-Key: continue-research-2026-12-14
Content-Type: application/json

{"max_pages": 30}
```

Continue a terminal crawl in a **new parent**. The original journal, child
identities, and exported corpus remain unchanged. The continuation copies its
verified successful captures under their existing job IDs and retries failed,
cancelled, and pending URLs with new child IDs. Skipped URLs remain skipped.
Saved links from successful pages also recover discovery that cancellation may
have interrupted. The saved profile, OCR policy, capture mode, priority, domain
scope, depth, pacing, and concurrency remain in effect.

`max_pages` is an optional integer from 1 through 200. It is the new crawl's total
page budget, **including reused successful pages**. Omission keeps the source
budget; an explicit value may increase it but cannot reduce it. When the source
already filled its budget with successes, increase the limit before continuing.
The operation refuses an active source, an exhausted budget, or a source with
no unfinished work.

The response is **202 Accepted** with the full crawl status shape plus
`source_crawl_id` and `reused_pages`. `crawl_id` identifies the new parent. Poll
that ID through `GET /crawl/{crawl_id}`, scope search to it, and export its corpus
after completion. Those operations include both reused and newly captured pages.

Use the same `Idempotency-Key`, source ID, and JSON request to recover a lost
response. A repeated key returns the originally admitted continuation, including
its terminal state; changing the source or page budget with that key returns
409. An independently owned admitted target remains recoverable if the original
source is later retired. A new continuation still requires current access to
its source and every reused capture. Retain the operation key: a fresh key is
an intentional new continuation.

Reuse requires the bounded publication checks used by corpus export: terminal
capture state, current owner grants, matching saved requests, published Markdown
and artifact hashes, links, tile metadata, and an unchanged source journal at
admission. Unavailable resources return 404; invalid state, changed evidence, or
an unusable budget returns 409; oversized sources return 413. Existing admission
capacity limits still apply. This operation starts no browser or OCR work for
the reused pages.

```bash
mdwb crawls resume crawl_xyz789 --max-pages 30 --idempotency-key continue-research --json
mdwb crawls show <returned-crawl-id> --json
mdwb crawls export <returned-crawl-id> --out continued.jsonl --json
```

The browser's **Site crawls** dialog exposes **Continue unfinished pages** and a
total page limit. An interrupted response retains its original request and key
behind **Recover continuation**. Changing the current toolbar's capture settings
does not change the saved crawl's continuation settings.

---

### Cancel Crawl

```http
POST /crawl/{crawl_id}/cancel
```

Stop admitting pages and request cancellation of every active child capture. The
endpoint requires the same owner as the crawl and returns the same response
shape as `GET /crawl/{crawl_id}`. Unknown and other owners' crawl IDs return 404.
An already completed crawl remains completed.

Cancellation intent is committed before the response. A crawl with active
children may still report `status: "running"` with `cancel_requested: true` while
its writer drains. Poll the parent until it reports `cancelled`; each active
child's reserved ID is included in `results` and can also be polled through
`GET /jobs/{job_id}`. Cancellation works from a different API process and survives
restart. A completed child keeps its successful result if it wins the cancellation
race, and the cancelled parent does not admit further pages.

A child that exceeds the capture wait deadline is cancelled and counted as a
failed page with a timeout error. This does not set the parent's user-cancellation
flag. Completed pages remain available in both timeout and cancellation cases.

---

### Export a Crawl Corpus

```http
GET /crawl/{crawl_id}/export.jsonl
```

Download the saved results of a `completed`, `failed`, or `cancelled` crawl as
`application/x-ndjson`. The response has an attachment disposition,
`Cache-Control: private, no-store`, an exact `Content-Length`, and
`X-Content-SHA256` containing the SHA-256 of the complete response bytes. The
quoted `ETag` contains the same digest. Active crawls return 409; wait for the
terminal state, including the draining of cancelled children, before exporting.

The first record identifies schema `mdwb.crawl-export.v1`, the crawl ID, seed URL,
terminal state, timestamps, and page/capture counts. Each following `page` record
contains its URL, depth, outcome, reserved capture ID when present, error, and
discovered-link count. Successful pages also include:

- Exact `markdown`, its UTF-8 `markdown_bytes` and `markdown_sha256`.
- `manifest_sha256`, capture timestamps and URL, and published `artifact_sha256` evidence.
- Saved `links` and `artifacts` metadata, including tile paths and digest references.
- `warnings` identifying capture truncation or validation failures.

The final `summary` record gives `page_count`, `capture_count`, total
`markdown_bytes`, counts for `success`, `failed`, `cancelled`, `skipped`, and
`pending`, and a `partial` flag. A terminal crawl can still contain pending URLs
after reaching its page budget. Failed or cancelled traversal, unsuccessful or
unvisited pages, and capture warnings make `partial` true. These outcomes remain
in the corpus; they are never silently dropped. A successful export of a partial
corpus means its recorded results were verified, not that every discovered URL
was captured.

Binary screenshots are not embedded: the header explicitly sets
`binary_artifacts_included` to false. Tile references come from the verified
published artifact metadata; the export does not independently read the PNG
bytes. Use the existing authorized artifact endpoints to retrieve those files.

Before exposing any response bytes, the server verifies the complete corpus
against manifests bound to independent database publication receipts and their
published source hashes, and checks current access to both the parent
crawl and every successful child. It rechecks the journal, capture identities,
grants and source revisions after reading the files. Missing or revoked access
returns 404. Missing publication hashes, corrupted source files, or concurrent
changes return 409 with a controlled error; legacy captures without publication
receipts or published hashes need reprocessing or recapture before this export
can verify them.

Exports are bounded to 32 MiB, 200 successful captures and 10,000 frontier page
outcomes, with a 4 MiB limit per Markdown or metadata file. Exceeding a limit
returns 413 instead of truncating the dataset. At most two exports are prepared
or downloaded concurrently per process; additional requests return 429. A
cancelled request drains its file reader before returning that capacity.

```bash
mdwb crawls export crawl_xyz789 --out corpus.jsonl --json
```

The CLI checks response length, the complete response digest, record identities,
counts, Markdown bytes and revision hashes before atomically replacing `--out`.
An interrupted or invalid download leaves an existing output file intact.
`--json` prints the summary plus the saved path, byte length and digest. A verified
partial corpus exits successfully and retains `partial: true` in that receipt.
The browser's **Site crawls** dialog exposes the same download for terminal
crawls and verifies its receipt and Markdown revisions before saving it. Closing
the dialog, changing accounts, or choosing **Cancel download** stops the download.

---

### Metrics

```http
GET /metrics
```

Prometheus metrics endpoint. No authentication required.

**Response 200 OK** (Prometheus format):
```
# HELP http_requests_total Total HTTP requests
# TYPE http_requests_total counter
http_requests_total{method="POST",endpoint="/jobs"} 1234

# HELP capture_duration_seconds_sum Total capture time
# TYPE capture_duration_seconds_sum counter
capture_duration_seconds_sum 45678.9

# HELP ocr_tiles_processed_total Total OCR tiles processed
# TYPE ocr_tiles_processed_total counter
ocr_tiles_processed_total 56789
```

---

## Error Responses

### 400 Bad Request

```json
{
  "detail": "Invalid URL format"
}
```

### 401 Unauthorized

```json
{
  "detail": "Missing API key. Provide X-API-Key header."
}
```

### 404 Not Found

```json
{
  "detail": "Job not found"
}
```

### 429 Too Many Requests

```json
{
  "detail": "Rate limit exceeded. Please try again later."
}
```

### 500 Internal Server Error

```json
{
  "detail": "Internal server error",
  "error_id": "err_abc123"
}
```

---

## Client Examples

### Python

```python
import httpx

API_KEY = "mdwb_your_api_key"
BASE_URL = "https://mdwb.example.com"


async def capture_url(url: str) -> dict:
    headers = {"X-API-Key": API_KEY}

    async with httpx.AsyncClient() as client:
        # Submit job
        response = await client.post(
            f"{BASE_URL}/jobs",
            json={"url": url},
            headers=headers,
        )
        job = response.json()

        # Poll for completion
        while job["state"] not in ["DONE", "FAILED"]:
            await asyncio.sleep(2)
            response = await client.get(
                f"{BASE_URL}/jobs/{job['id']}",
                headers=headers,
            )
            job = response.json()

        # Get markdown
        if job["state"] == "DONE":
            response = await client.get(
                f"{BASE_URL}/jobs/{job['id']}/out.md",
                headers=headers,
            )
            return response.text

        raise Exception(f"Job failed: {job.get('error')}")
```

### cURL

```bash
# Submit job
curl -X POST https://mdwb.example.com/jobs \
  -H "X-API-Key: mdwb_your_api_key" \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/article"}'

# Get job status
curl https://mdwb.example.com/jobs/job_abc123 \
  -H "X-API-Key: mdwb_your_api_key"

# Download markdown
curl https://mdwb.example.com/jobs/job_abc123/out.md \
  -H "X-API-Key: mdwb_your_api_key" \
  -o article.md
```

### JavaScript

```javascript
const API_KEY = "mdwb_your_api_key";
const BASE_URL = "https://mdwb.example.com";

async function captureUrl(url) {
  const headers = {
    "X-API-Key": API_KEY,
    "Content-Type": "application/json",
  };

  // Submit job
  const jobResponse = await fetch(`${BASE_URL}/jobs`, {
    method: "POST",
    headers,
    body: JSON.stringify({ url }),
  });
  let job = await jobResponse.json();

  // Poll for completion
  while (!["DONE", "FAILED"].includes(job.state)) {
    await new Promise(resolve => setTimeout(resolve, 2000));

    const statusResponse = await fetch(
      `${BASE_URL}/jobs/${job.id}`,
      { headers }
    );
    job = await statusResponse.json();
  }

  // Get markdown
  if (job.state === "DONE") {
    const mdResponse = await fetch(
      `${BASE_URL}/jobs/${job.id}/out.md`,
      { headers }
    );
    return await mdResponse.text();
  }

  throw new Error(`Job failed: ${job.error}`);
}
```

---

## Webhooks

Register callbacks for job state changes, including captures that finish before
the client has time to subscribe.

### Subscribe from the first event

Include `webhooks` in `POST /jobs` to register callbacks in the transaction
that creates the job and records its first event. For example, the following
request sends the first snapshot to one destination and completion to another.

```json
{
  "url": "https://example.org/article",
  "webhooks": [
    {"url": "https://your-app.com/started", "events": ["QUEUED"]},
    {"url": "https://your-app.com/finished"}
  ]
}
```

Supply up to 32 subscriptions. An invalid entry rejects the entire request.
Identical URL and event sets count as one subscription. An immediate cache hit
has its own callbacks. Reprocessing a job does not inherit its subscriptions.

Send an `Idempotency-Key` header to recover the same job after a lost response.
Reordering destinations or events is safe. Changing destinations or event sets
with that key returns HTTP 409. Replaying the admission never recreates a
subscription you have since removed. The CLI uses this request for
`mdwb fetch --webhook-url` and retries transport failures with the same key.

### Subscribe to an existing job

Send `POST /jobs/{id}/webhooks` with the callback URL and desired job states:

```json
{
  "url": "https://your-app.com/webhooks/mdwb",
  "events": ["DONE", "FAILED", "CANCELLED"]
}
```

Omitting `events` subscribes to `DONE` and `FAILED`. A successful registration
returns HTTP 202 with `{"job_id":"...","registered":true}`. Registering the
same URL and event set again is idempotent, including when the event names are
reordered or repeated.

If the job has already finished in a subscribed state, registration atomically
queues its original persisted terminal snapshot. This covers immediate cache
hits, fast captures, and registration after an API restart. Later tag changes
do not create another completion callback for that subscription. A subscription
to another state does not replay unrelated history.

When the callback backlog is full, terminal registration returns HTTP 503 with
`{"detail":"webhook-backlog-full"}` and `Retry-After: 1`. If the terminal event
has not yet been persisted or cannot be recovered from legacy history, it returns
503 with `{"detail":"terminal-event-unavailable"}`. A new subscription is not
saved in either case; retry the same registration after the condition clears.
A service already shutting down returns 503 with
`{"detail":"webhook-service-unavailable"}` before admitting a registration.

Inspect subscriptions with `GET /jobs/{id}/webhooks`, and delivery status with
`GET /jobs/{id}/webhooks/deliveries?limit=100&offset=0`. These endpoints are scoped
to the job's owner. To deliberately request a new completion delivery, delete
the subscription and register it again; the previous delivery receipts remain
available. The CLI registers the same subscriptions through
`mdwb fetch <url> --webhook-url https://your-app.com/webhooks/mdwb`.

Configure the server's signing secret:

```bash
WEBHOOK_SECRET=your_secret_key
```

### Webhook Payload

```json
{
  "delivery_id": "d036a69589c850e299cb304d193b0227",
  "job_id": "job_abc123",
  "state": "DONE",
  "event_sequence": 12,
  "timestamp": "2026-12-11T12:01:23Z",
  "snapshot": {
    "id": "job_abc123",
    "url": "https://example.com/article",
    "state": "DONE"
  }
}
```

The snapshot contains the fields saved with the subscribed event. Each attempt
for the same delivery uses the same `delivery_id`, also sent in the
`X-MDWB-Delivery-ID` header. Deduplicate by that ID: a receiver may see a retry
after accepting a request if the sender could not persist its acknowledgment.
Use `event_sequence` to order events, since concurrent deliveries can arrive out
of order. See [delivery limits and retries](config.md#api-access) for
the bounded retry and backlog behavior.

### Signature Verification

Verify `X-MDWB-Signature` against the raw request body before parsing its JSON.
The signature is an HMAC-SHA256 digest prefixed with `v1=`:

```python
import hmac
import hashlib


def verify_webhook(payload: bytes, signature: str, secret: str) -> bool:
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"v1={expected}", signature)
```

---

## Best Practices

### 1. Use Cache

Enable `reuse_cache: true` to avoid redundant captures:

```json
{
  "url": "https://example.com",
  "reuse_cache": true
}
```

### 2. Handle Rate Limits

Implement exponential backoff when hitting rate limits:

```python
async def capture_with_retry(url: str, max_retries: int = 3):
    for attempt in range(max_retries):
        try:
            return await capture_url(url)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 429:
                retry_after = int(e.response.headers.get("Retry-After", 60))
                await asyncio.sleep(retry_after * (2**attempt))
            else:
                raise
    raise Exception("Max retries exceeded")
```

### 3. Implement Timeouts

Always set client timeouts:

```python
client = httpx.AsyncClient(timeout=httpx.Timeout(300.0))  # 5 minutes
```

### 4. Monitor Rate Limit Headers

Track your usage:

```python
remaining = int(response.headers["X-RateLimit-Remaining"])
if remaining < 10:
    # Slow down requests
    await asyncio.sleep(5)
```

---

## Support

- **Documentation**: https://github.com/Dicklesworthstone/markdown_web_browser/tree/main/docs
- **Issues**: https://github.com/Dicklesworthstone/markdown_web_browser/issues
- **API Status**: https://mdwb.example.com/health
