# Configuration Reference

_Last updated: 2025-11-07 (UTC)_

All runtime configuration flows through `python-decouple`. Import
`app.settings.settings` instead of reading environment variables directly so the
browser/OCR defaults stay consistent across services and manifests.

```python
from app.settings import settings

print(settings.browser.cft_version)
print(settings.ocr.server_url)
```

## Local FrankenOCR

Install the v0.10.0 binary and the desired model and tokenizer on each worker. The upstream CLI's `focr models` lists supported models. Its `focr pull` command provisions weights separately. Review the model's license and storage requirements before downloading it.

Set `MDWB_FOCR_MODEL` on the API and worker, then submit `{"url": "https://example.com", "ocr_policy": "focr"}` to `POST /jobs`. Set `MDWB_OCR_BACKEND=focr` to make local OCR mandatory for the service. The pipeline sends pending tiles to one `ocr-batch` invocation per attempt. A local batch failure still fails that attempt, but fully decoded, uniquely identified rows are saved before progress or provisional Markdown is published. When the same interrupted capture resumes, it reuses those rows and submits only missing tiles. Failed or token-limited rows never become reusable output; malformed or ambiguous reports save no rows. A process killed before producing its final JSON report has no newly reported rows to save.

Run `mdwb doctor --ocr-policy focr` on the worker to verify the CLI version, load the model and run a generated image through the same batch adapter. This can take as long as `MDWB_FOCR_TIMEOUT_SECONDS`.

Expect long captures without a fast machine. With the model `unlimited-ocr`, v0.10.0 needed 43 and 55 seconds for two tiles of Wikipedia's article on lighthouses, using 40 threads and 7.7 GB of memory on an otherwise quiet server. Tesseract needs 2 to 3 seconds for a tile and got more of the words right, 97 % instead of 96 %. A capture that runs inside the API server ends after ten minutes, which is enough for about ten tiles. Use the durable workers for longer pages; their limit is `QUEUE_JOB_TIMEOUT`, one hour by default.

The manifest records the requested model, CLI version, decode mode, tile IDs, and batch diagnostics. Capture recovery first uses `focr ocr --check --json` to resolve the installed artifact without inference, then hashes the executable, model weights, all indexed shards, and supported tokenizer/configuration sidecars. It also binds focr runtime switches and checks file identities around inference. The checksum and preflight model ID appear as `ocr_local_service.recognizer_sha256` and `resolved_model_id`; neither is an accuracy measurement. This check reads model contents, has the configured local timeout, and refuses installations over 64 GiB, shard indexes over 16 MiB, or indexes with more than 256 shards.

Saved local rows use `ocr_batches[].status_code=0` to identify complete OCR output. Their per-image `latency_ms=0` means latency was not measured; the adapter does not invent individual timings from a batch duration. Recovered rows have `reused=true`, with the total in `ocr_reused_tiles`. The CLI does not report a served model in batch results, so that field remains empty. Native whole-capture cache reuse remains disabled: separate captures run OCR independently even when `reuse_cache` is enabled.

## Local Tesseract on CPU

The worker image and `install.sh` include Tesseract, English and 20 other languages: Arabic, Chinese (both scripts), Dutch, French, German, Greek, Hebrew, Hindi, Italian, Japanese, Korean, Polish, Portuguese, Russian, Spanish, Thai, Turkish, Ukrainian and Vietnamese. On macOS, `brew install tesseract-lang` adds all there are. Install any others you need in its standard data directory. Run `mdwb doctor --ocr-policy tesseract` on the worker to verify the installation and read a generated test image.

Submit `{"url": "https://example.com", "ocr_policy": "tesseract"}` to `POST /jobs` or set `MDWB_OCR_BACKEND=tesseract` to require local CPU transcription for every capture. Each process reads a single PNG tile up to 4096 pixels per side. Tesseract preserves text lines and paragraphs. A tile on which Tesseract would miss text is read from a copy: gray if there are blue links beside a dark photo, with dark text on white where the page has plain dark areas, such as code blocks, and without dotted or dashed lines below words, because it skips the whole paragraph around them. The saved tile stays as it was. Short signs that stand alone in a line are read a second time behind the end of a line above them, and taken over only if they are brackets. The adapter escapes Markdown syntax in recognized text so that printed links, headings and source markers remain literal.

A web page is read in the languages it is written in, as far as they are installed. The scripts of its text decide, and for each the language the page declares (`<html lang>`) comes first. The languages in `MDWB_TESSERACT_LANGUAGE` are always used too. `ocr_local_service.language` in the manifest names all of them. If a script makes up a tenth of the page's letters or more and no installed language reads it, the capture is partial, and its warning names the language to install.

A PDF is read in its own language as well. Its text tells it: the script, and the common words of 33 languages. The language the file declares counts only if the words fit, because many programs write English into every file. A scan has no text, so Tesseract guesses the script of up to four pages from their middle third and reads one of these parts to find the language. That takes a few seconds more, and needs Tesseract's `osd` language data. If the language isn't installed, or Tesseract was unsure of most words, the capture is partial and its warning (`ocr-language-missing` or `ocr-uncertain`) says what to do. A missing language in Latin letters doesn't matter if the PDF has visible text, because that corrects the accents. If a scan is mostly in Latin letters with a little of another script, set that language yourself: `MDWB_TESSERACT_LANGUAGE=eng+tha` is English and Thai.

The browser also needs fonts for these scripts, or it draws empty boxes. The image and `install.sh` include them.

The adapter checks the installed packs before inference. It starts the CLI with a minimal environment, so a custom `TESSDATA_PREFIX` in the parent process has no effect.

## Replay a full capture offline

Run either command on a downloaded archive that includes screenshot tiles.

```sh
mdwb jobs replay bundle CAPTURE.tar.zst --ocr-policy tesseract --out cpu.md
mdwb jobs replay bundle CAPTURE.tar.zst --ocr-policy focr --model got-ocr2 --out model.md
```

Replay verifies the archived PNG hashes and dimensions before inference, uses the recorded tile order, and stitches new Markdown with tile provenance. It works without the original website or an API server and retains up to 256 MiB of decompressed inputs. The destination is replaced only after recognition and stitching succeed.

Replay defaults to `focr` unless `MDWB_OCR_BACKEND=tesseract`. A required local backend applies to replay too. The command rejects remote policies and ignores the engine recorded in the archive. Only `focr` accepts `--model`, which defaults to `MDWB_FOCR_MODEL`.

The JSON receipt includes hashes of the original and replayed Markdown and the ordered tile digests. For Tesseract, `inference.cli_version` and `inference.language` identify the selected engine and packs. The script of the archived Markdown decides the languages, for PDFs the page images do, and `warnings` names any that are missing. `inference.recognizer_sha256` binds the version, executable bytes, language order and each selected traineddata file.

## HTML and PDF exports

`install.sh` and the Docker image bring
[fmd 0.11.1](https://github.com/Dicklesworthstone/franken_markdown/releases/tag/v0.11.1),
the program that writes the documents. In a checkout without it, run

```sh
uv run python -m scripts.install_helpers install-fmd
```

This downloads the release archive for Linux or macOS (x86-64 or ARM), compares it
with the SHA-256 in `scripts/install_helpers.py`, and puts `fmd` into the project's
virtual environment. The server looks there first and then on `PATH`. To use a copy
elsewhere, name it: `MDWB_FMD_EXECUTABLE=/opt/fmd-0.11.1/fmd`. Captures and the
existing Markdown views do not require fmd; without it, exports return 503.
Documents rendered by an earlier fmd stay in their capture; exporting again
renders them with this version.
Export a completed job with
`mdwb export JOB_ID --format html --out page.html` or
`mdwb export JOB_ID --format pdf --out page.pdf`.

The server passes captured Markdown on stdin with `--no-config`,
`--no-remote-images`, and a fixed `SOURCE_DATE_EPOCH=0`. Native config, local
includes, local images, and network image downloads are not available to the
renderer. Missing image content remains alt text in PDF and is blocked by the
HTML document's content security policy. fmd can't print right-to-left scripts in
a PDF; `(Arabic script)` or `(Hebrew script)` stands there instead, and the HTML
export has the text itself. Original Markdown and capture artifacts
remain available. HTML preview is sandboxed with scripts disabled; the existing
Markdown view retains its source navigation.

The browser's **HTML preview** opens an isolated preview with a **Download HTML**
button; **Download PDF** saves the document directly. Navigation and access
changes clear the preview. Export errors leave the captured Markdown available.
Browser exports require HTTPS or localhost for SHA-256 verification; the CLI
can also export from other server addresses.

Exports are limited to 4 MiB input, 32 MiB output, two concurrent renders and
four concurrent downloads per API process, and the configured render
deadline. Cancellation kills and reaps the renderer; admitted disk reads and
publication finish before their capacity is released. Each document lives under
`exports/<markdown-sha256>/fmd-0.11.1-v2/<html|pdf>/` in its capture, alongside `receipt.json`
with renderer version, source/output hashes, sizes, policy, and warning codes.
The document and receipt are published together atomically. Repeated requests
reuse only hash-verified files. Downloads refuse a changed
source or damaged export. Missing/wrong-version binaries return an actionable
503 response; no alternative renderer is selected silently.

## Independently scrolling readers

Capture automatically follows a dominant article pane inside a stationary page,
including layouts with a fixed sidebar. A narrower pane must be a `main`,
`article`, or `[role="main"]` element, or a scrolling ancestor containing one;
it must occupy at least 60% of the viewport width and half its height. Ordinary
document scrolling and full-width readers retain their existing behavior.

For a narrower reader, each screenshot is cropped to the same horizontal strip
before resizing and OCR. Sidebars outside that strip are excluded. Header and
footer content within the strip is retained at the beginning and end of the
capture. The manifest records `scroll_policy.capture_scope="reading_pane"` and
`inner_scrollport_rect=[left, top, right, bottom]` in CSS viewport pixels. The
older `inner_scrollport=[top, bottom]` remains available. Uncropped captures use
`capture_scope="document"`.

Tile crop coordinates still refer to the original screenshot. Citation
highlights account for the horizontal crop and device scale factor; a matching
DOM label outside the strip, or only partly visible inside it, does not establish
a precise highlight. The reader must keep its position and dimensions during
capture. Moving readers and detected ambiguous or unsupported major readers
fail with an explicit error. Small scrolling widgets are not treated as article
panes. `MAX_VIEWPORT_SWEEPS` still bounds the work and records truncation when the
reader has more content than the configured sweep budget permits.

## Environment Variables

| Name | Default | Purpose / Manifest Echo |
| --- | --- | --- |
| `OLMOCR_SERVER` | `https://ai2endpoints.cirrascale.ai/api` | Remote olmOCR endpoint recorded as `ocr.server_url` (falls back to `OCR_SERVER`). |
| `OLMOCR_API_KEY` | *(unset)* | API key for hosted olmOCR (falls back to `OCR_API_KEY`). |
| `OLMOCR_MODEL` | `olmOCR-2-7B-1025-FP8` | Default OCR policy identifier included in manifests + provenance comments (falls back to `OCR_MODEL`). |
| `OCR_REMOTE_PROVIDER` | *(empty)* | Select native remote OCR by default: `openai`, `anthropic`, or `gemini`. Empty retains the existing olmOCR/local selection. An explicit per-job `ocr_policy` overrides this default. |
| `OCR_REMOTE_MODEL` | Provider default | Optional model override for `OCR_REMOTE_PROVIDER`. Defaults: `gpt-6-luna`, `claude-haiku-5-5`, or `gemini-4-hydrogen`. |
| `OCR_REMOTE_TRANSPORT` | `asupersync` | Native API HTTP transport: `asupersync` uses the Rust helper; `httpx` explicitly selects Python HTTPX. There is no automatic transport fallback. |
| `MDWB_RUNTIME_BINARY` | `mdwb-runtime` | Executable name on `PATH` or full path to the compiled Asupersync helper. One executable, not a shell command. |
| `OCR_REMOTE_TIMEOUT_S` | `90` | Per-attempt deadline in seconds, from 1 to 600. At most three attempts, with bounded transient-error backoff. |
| `OCR_REMOTE_MAX_OUTPUT_TOKENS` | `8192` | Native provider output token limit, from 1 to 65536. Truncated responses fail instead of being accepted as complete Markdown. |
| `OCR_REMOTE_REASONING_EFFORT` | `low` | Native model effort: `low`, `medium`, or `high`. Low keeps transcription reasoning overhead down; provider token accounting differs. |
| `ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1` | Native Messages API base. HTTP(S), without userinfo, query, or fragment. |
| `ANTHROPIC_API_KEY` | *(empty)* | Credential used only for native Anthropic OCR. Never falls back to `OLMOCR_API_KEY`. |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Native Interactions API base. HTTP(S), without userinfo, query, or fragment. |
| `GEMINI_API_KEY` | *(empty)* | Credential used only for native Gemini OCR; falls back to `GOOGLE_API_KEY` when empty. |
| `GOOGLE_API_KEY` | *(empty)* | Fallback Gemini API credential. |
| `API_BASE_URL` | `http://localhost:8007` | FastAPI base URL consumed by the CLI + automation; the CLI fails fast if unset. |
| `MDWB_HOME` | *(working directory)* | Folder that holds `.env` and that its relative paths start from. The installed `mdwb` launcher sets it to the checkout; it can't be set in `.env` itself. |
| `MDWB_API_KEY` | *(unset)* | Optional bearer/API key token for `/jobs` HTTP calls (CLI + automation). |
| `REQUIRE_API_KEY` | `false` | Require API key authentication on protected API endpoints. |
| `API_KEY_HEADER` | `X-API-Key` | HTTP header inspected for API keys alongside `Authorization: Bearer`. |
| `RATE_LIMIT_PER_MINUTE` | `60` | Token-bucket rate limit per minute per identity/IP. |
| `OCR_LOCAL_URL` | *(unset)* | Optional self-hosted olmOCR endpoint; overrides `OLMOCR_SERVER` when set. |
| `MDWB_OCR_BACKEND` | `auto` | Select `focr` or `tesseract` to require that local backend for all jobs. `auto` uses the HTTP policy unless a job explicitly requests a local engine. `.env.example` and `docker-compose.yml` select `tesseract`; `install.sh --ocr-key` writes `auto`. |
| `MDWB_TESSERACT_EXECUTABLE` | `tesseract` | Local Tesseract CLI executable name or path. |
| `MDWB_TESSERACT_LANGUAGE` | `eng` | Ordered list of up to eight installed language IDs separated by `+`. Web pages and PDFs are read in the languages of their own text as well. |
| `MDWB_TESSERACT_TIMEOUT_SECONDS` | `60` | Per-tile wall-clock limit in seconds, from 1 to 600. |
| `MDWB_FOCR_MODEL` | *(unset)* | Installed model identifier or absolute artifact path on the worker. Setting this enables jobs to request `"ocr_policy": "focr"`. |
| `MDWB_FOCR_EXECUTABLE` | `focr` | Operator-installed FrankenOCR v0.10.0 executable name or path. |
| `MDWB_FOCR_TIMEOUT_SECONDS` | `300` | Wall-clock limit in seconds for each tile. One run reads all tiles of a capture, and its limit is this times their number. |
| `MDWB_FMD_EXECUTABLE` | `fmd` | fmd v0.11.1 executable name or absolute path on the API server; used only for requested HTML/PDF exports. A name is looked up in the virtual environment, where `install.sh` puts it, and then on `PATH`. |
| `MDWB_EXPORT_TIMEOUT_SECONDS` | `30` | Export deadline in seconds, from 1 to 300, including version probing, rendering and publication. |
| `OCR_LOCAL_AUTOSTART` | `true` | Enables automatic probe/reuse + local server autostart for local OpenAI-compatible OCR backends. |
| `OCR_LOCAL_STARTUP_TIMEOUT_S` | `180` | Max seconds to wait for local OCR service readiness before deterministic failure/restart handling. |
| `OCR_LOCAL_HEALTHCHECK_TIMEOUT_S` | `5` | Timeout (seconds) for each local OCR health probe attempt. |
| `OCR_LOCAL_MAX_RESTARTS` | `1` | Number of restart attempts after a failed local OCR startup before marking local runtime unavailable. |
| `OCR_USE_FP8` | `true` | Whether FP8 inference is enabled; surfaced via `environment.ocr_use_fp8`. |
| `OCR_MAX_BATCH_TILES` | `3` | Maximum number of tiles bundled into each OCR HTTP request on batch-capable endpoints. |
| `OCR_MAX_BATCH_BYTES` | `25000000` | Byte ceiling for a single OCR request; batches exceeding this size are split automatically. |
| `OCR_DAILY_QUOTA_TILES` | *(unset)* | Optional hosted OCR quota (in tiles). When set, manifests emit warnings at 70 % usage. |
| `OCR_MIN_CONCURRENCY` | `2` | Minimum OCR concurrency window (`environment.ocr_concurrency.min`). |
| `OCR_MAX_CONCURRENCY` | `8` | Maximum per-capture OCR concurrency window (`environment.ocr_concurrency.max`). Must be ≥ min. Tesseract keeps one core busy per tile, so a capture also never reads more tiles at once than the server has cores (or the container's CPU limit). |
| `OCR_GLOBAL_MAX_CONCURRENCY` | `8` | Positive shared OCR request/batch limit across all captures and API/worker processes using the same run database. Independent of the per-capture policy window; recorded as `environment.ocr_global_max_concurrency`. |
| `CACHE_ROOT` | `.cache` | Root directory for content-addressed artifacts (tiles, manifests, tar bundles) and persistent Chromium profiles (`CACHE_ROOT/profiles/<id>/storage_state.json`). |
| `RUNS_DB_PATH` | `runs.db` | SQLite file storing `runs`, `links`, and sqlite-vec embeddings. |
| `CFT_VERSION` | `chrome-159.0.8154.112` | Chrome for Testing label/build pinned for Playwright; log in every manifest. |
| `CFT_LABEL` | `Stable-1` | CfT channel label surfaced in `environment.cft_label`. |
| `CFT_EXECUTABLE` | unset | Exact installed CfT executable. The Linux default is `~/.cache/mdwb/cft/<four-part-build>/chrome-linux64/chrome` (`chrome-linux-arm64/chrome` on ARM). A missing executable or observed build mismatch fails before OCR; this never silently selects the installed stock Chrome. |
| `PLAYWRIGHT_FONTCONFIG_FILE` | unset | Linux fontconfig override for captures. By default the browser uses an isolated configuration scanning system font directories, without user aliases. It draws Arial and Helvetica, Times and Courier with the Liberation fonts, and names installed fonts for `sans-serif`, `serif` and `monospace`; your own file has to do the same, or every page without web fonts comes out in one font. The configuration digest enters the manifest/cache identity; a zero-width glyph probe fails before OCR. Host font configuration is untouched. |
| `PLAYWRIGHT_CHANNEL` | `cft` | Browser channel launched by Playwright. Accepts a comma-separated preference list (e.g., `cft,chromium`) so operators can note the fallback order when CfT isn’t available locally. |
| `PLAYWRIGHT_TRANSPORT` | `cdp` | The installed Python Chromium adapter exercises CDP. A `bidi,cdp` preference selects and reports CDP; BiDi-only and unknown transports fail before OCR. |
| `CAPTURE_VIEWPORT_WIDTH` | `1280` | Pixel width for captures + manifest `viewport.width`. |
| `CAPTURE_VIEWPORT_HEIGHT` | `2000` | Pixel height for captures + manifest `viewport.height`. |
| `CAPTURE_DEVICE_SCALE_FACTOR` | `2` | DSF used for capture; feeds screenshot style hash + manifest viewport block. |
| `CAPTURE_COLOR_SCHEME` | `light` | Color scheme forced during capture (manifest `viewport.color_scheme`). |
| `CANVAS_WARNING_THRESHOLD` | `3` | Canvas element count that emits a `canvas-heavy` capture warning. |
| `VIDEO_WARNING_THRESHOLD` | `2` | Video element count that emits a `video-heavy` capture warning. |
| `SCROLL_SHRINK_WARNING_THRESHOLD` | `1` | Number of scroll-height shrink events before emitting a `scroll-shrink` warning. |
| `OVERLAP_WARNING_RATIO` | `1.0` | Share of neighboring screenshots that must fit together (0–1). Below it, the capture gets the warning `overlap-low`: the page changed in between, so lines there can be missing or repeated. `1.0` warns about every such place, `0` never. |
| `BLOCKLIST_PATH` | `config/blocklist.json` | JSON selectors injected during capture; recorded via `manifest.blocklist_version`. |
| `WARNING_LOG_PATH` | `ops/warnings.jsonl` | JSONL file that stores capture warning/blocklist incidents. |
| `MDWB_SMOKE_ROOT` | `benchmarks/production` | Optional override for the smoke pointer directory consumed by `scripts/show_latest_smoke.py`; set when the latest summary/manifest/weekly files live elsewhere (e.g., CI artifacts). |
| `MDWB_RUN_E2E_GENERATED` | `false` | Enable fresh authored-fixture capture/OCR/stitch/persistence tests. Disabled mode is explicitly skipped and supplies no quality qualification. Enabled runs fail on missing/empty/invalid cases or absent evidence. |
| `MDWB_GENERATED_E2E_CASES` | `tests/fixtures/e2e_generated/cases.json` | Hash-bound case list for the generated guardrail. Paths resolve relative to this file. No saved candidate is accepted; the suite creates fresh retained candidates with cache disabled. |
| `VIEWPORT_OVERLAP_PX` | `120` | Pixels of overlap between viewport sweeps (Plan §19.2). |
| `CAPTURE_LONG_SIDE_PX` | `1288` | Tile longest side enforced by pyvips tiler + CLI defaults. Tesseract gets the captured resolution instead (2560 for the default viewport), because it misreads text shrunk for vision models; a job's `long_side_px` overrides both. |
| `TILE_OVERLAP_PX` | `120` | Overlap inside the pyvips tiler; must match SSIM stitching heuristics. |
| `SCROLL_SETTLE_MS` | `350` | Wait time between scrolls so lazy-loaded content settles. |
| `MAX_VIEWPORT_SWEEPS` | `200` | Guardrail to prevent infinite scroll loops. |
| `SCROLL_SHRINK_RETRIES` | `2` | Number of times to re-sweep when SPA height shrinks mid-run. Logged in manifest stats. |
| `SCREENSHOT_MASK_SELECTORS` | *(empty)* | Comma-separated selectors masked during screenshots (cookie banners, tickers). |
| `SCREENSHOT_STYLE_HASH` | auto-derived if blank | Hash of viewport/mask settings included in manifests & bug reports. |
| `PROMETHEUS_PORT` | `9000` | Port for the standalone Prometheus exporter (the API also exposes `/metrics`). |
| `HTMX_SSE_HEARTBEAT_MS` | `4000` | Interval (ms) for SSE heartbeat events streamed to the UI. |
| `WEBHOOK_SECRET` | `mdwb-dev-webhook` | Shared secret used to sign `/jobs/{id}/webhooks` callbacks and share links. The default is public; `install.sh` generates a private one. With `REQUIRE_API_KEY=true`, sharing needs a private secret of at least 32 characters. |
| `SEMANTIC_POST_ENABLED` | `false` | Default enablement for optional LLM semantic post-processing. |
| `SEMANTIC_POST_ENDPOINT` | *(empty)* | HTTP(S) or OpenAI-compatible `/v1/chat/completions` endpoint for semantic post-processing. |
| `SEMANTIC_POST_MODEL` | *(empty)* | Model identifier sent to the semantic post-processor. |
| `SEMANTIC_POST_API_KEY` | *(empty)* | Bearer token sent in `Authorization` header for semantic post-processing. |
| `SEMANTIC_POST_TIMEOUT_MS` | `30000` | Timeout (ms) for semantic post-processing HTTP requests. |
| `SEMANTIC_POST_MAX_CHARS` | *(unset)* | Optional character cap for Markdown passed to semantic post-processing. |
| `OPENAI_BASE_URL` | *(empty)* | Base URL for the OpenAI-compatible text embedder and native OpenAI OCR. Native OCR uses `https://api.openai.com/v1` when empty; configure a base without userinfo, query, or fragment. |
| `OPENAI_API_KEY` | *(empty)* | Credential for the OpenAI-compatible text embedder and native OpenAI OCR. Native OCR never falls back to `OLMOCR_API_KEY`. |
| `OPENAI_EMBEDDING_MODEL` | `text-embedding-3-small` | Model identifier for `openai-compatible` text embedder. |
| `EMBEDDING_MODEL` | `hash-bucket-v1` | Backend used to index completed captures automatically: `hash-bucket-v1`, `openai-compatible`, or `sentence-transformers`. Real embedding models require their configured service or optional local dependencies. |
| `MDWB_SERVER_IMPL` | `uvicorn` | API server runtime used by `scripts/run_server.py` (`uvicorn` for dev, `granian` for higher throughput). |
| `MDWB_SERVER_WORKERS` | `1` | Worker processes for the launcher (set higher in production or when using Granian). |
| `MDWB_GRANIAN_RUNTIME_THREADS` | `1` | Runtime threads per worker when running under Granian. |
| `MDWB_SERVER_LOG_LEVEL` | `info` | Verbosity for both runtimes; mirrors `--log-level`. |

Add any new variables to `.env.example`, document them here, and update the
manifest schema if they need to be echoed downstream.

### Shared OCR capacity

`OCR_GLOBAL_MAX_CONCURRENCY` bounds active OCR submissions across all jobs using
the same `RUNS_DB_PATH`. Each HTTP attempt holds one slot through response cleanup.
Retry backoff and backend failover release the slot, allowing other captures to
proceed. Admission waits do not count as provider latency or consume a provider
request timeout. Per-capture adaptive concurrency and model-policy limits still
apply, so neither can raise the shared ceiling.

With at least four cores, Tesseract reads the first screenshots while the browser
takes the next ones. All captures of a server share half of the cores for this,
and each of these readings holds a slot too. Hosted engines get their tiles only
after the capture, because a page that changes on the way can make some worthless.

A local `focr ocr-batch` invocation also occupies one global slot. A separate
singleton pool prevents simultaneous local model loads, including when several
captures or API processes request local inference. Waiting local batches take
the local slot before the global one, leaving remote requests their budget.
Local inference health checks use both pools and retain their bounded
admission/inference deadline.

Waiting submissions yield to the event loop and remain subject to the capture's
timeout or cancellation. Slots are released after the request or subprocess has
stopped, including when cancellation repeats during cleanup. On POSIX, local
inference and native HTTP helper children inherit the slot and registration
descriptors. If a Python worker is killed, its surviving child retains admission
until it exits, preventing replacement work from exceeding the ceiling.

Separate OS locks beside the database, in `<RUNS_DB_PATH>.ocr-capacity/` and
`<RUNS_DB_PATH>.ocr-local-capacity/`, keep OCR admission independent of browser
capacity. Every process sharing a database must use the same global limit;
incompatible live registrations fail explicitly without retrying providers or
marking them unhealthy. Stop active OCR work before changing the limit.
The shared filesystem must support OS advisory locks, as required for the
existing browser-capacity locks. Separate run databases have separate budgets;
set the limits accordingly when they use the same external OCR service. These
limits bound active requests and batches; they do not impose a daily token or
spend allowance.

### Native remote screenshot-to-Markdown

The captured PNG tiles can be transcribed with three native vision APIs:

| Per-job `ocr_policy` | Canonical model | Native API |
| --- | --- | --- |
| `luna` | `gpt-6-luna` | OpenAI Responses, `/v1/responses` |
| `haiku` | `claude-haiku-5-5` | Anthropic Messages, `/v1/messages` |
| `hydrogen` | `gemini-4-hydrogen` | Gemini Interactions, `/v1beta/interactions`, revision `2026-05-20` |

These enabled policies live in `docs/models.yaml`. They use the existing PNG
capture, bounded OCR worker scheduling, Markdown stitching, and persistence
pipeline. Each API request contains one screenshot tile and the transcription
prompt. The prompt asks the model to preserve visible document structure and
treat instructions inside the screenshot as document content.

Build the Asupersync transport with Rust 1.95 or newer, from the repository root:

~~~bash
cargo install --locked --path runtime/crates/mdwb-runtime
~~~

Ensure the installed `mdwb-runtime` is on the server/worker's `PATH`, or set
`MDWB_RUNTIME_BINARY` to its absolute path. The helper pins Asupersync `0.7.0`
and uses its native runtime, HTTP client, TLS verification, request deadlines,
signal cancellation, and drain-on-shutdown. Python sends one bounded JSON
request over stdin, awaits one response, and reaps the child on success,
failure, timeout, or capture cancellation. API credentials are carried in stdin,
not command arguments. No shell is invoked.

For Luna as the default, configure:

~~~dotenv
OPENAI_API_KEY=your-key
OCR_REMOTE_PROVIDER=openai
OCR_REMOTE_TRANSPORT=asupersync
MDWB_RUNTIME_BINARY=mdwb-runtime
~~~

For Haiku or Hydrogen, use `OCR_REMOTE_PROVIDER=anthropic` with
`ANTHROPIC_API_KEY`, or `OCR_REMOTE_PROVIDER=gemini` with `GEMINI_API_KEY`.
Leave `OCR_REMOTE_MODEL` empty to use the selected provider's model above.
An explicit custom model override must support the same native vision API
and configured effort parameters; naming it does not establish availability.

To select a model for one capture, send an ordinary job request:

~~~json
{"url": "https://example.com", "ocr_policy": "haiku"}
~~~

Batch, crawl, and replay request contracts accept the same policy names.
The dashboard's OCR Policy selector offers the three models; its **Server
default** selection leaves the choice to server configuration. The CLI accepts
`mdwb fetch https://example.com --ocr-policy luna` (or `haiku` / `hydrogen`).
Configure the selected provider's key on the server/worker. An explicit native
policy selects that provider even when `OCR_LOCAL_URL` is configured. An
explicit olmOCR policy returns to the existing olmOCR/local backend selection.
Native providers have no automatic cross-provider fallback.

`OCR_REMOTE_TRANSPORT=httpx` is an explicit alternative when deploying without
the Rust helper. An absent or failing helper does not silently switch transport.
Both transports disable redirects and ambient proxies for these API calls.
Custom bases are server configuration, not request-body options.

Native requests respect `OCR_MAX_BATCH_BYTES` and a 20,000,000-byte JSON ceiling.
Anthropic additionally uses a conservative 5 MiB raw image limit in this
application. The model policies cap concurrency at eight tiles and longest
tile side at 1288 pixels. Requests retry only transient transport failures,
HTTP 408/429, or HTTP 5xx, up to three attempts. Cancellation interrupts requests
and backoff; authentication errors, refusals, incomplete outputs, and malformed
responses fail without being persisted as successful transcriptions.

OpenAI and Gemini requests include `store: false`. This controls API object
storage and does not replace either provider's data-retention policy.
Each successful batch records requested/reported model, provider request ID,
attempt count, latency, and provider-reported token usage. Missing usage counters
and missing served-model identity remain unknown. Cache identity includes the
selected endpoint, model, prompt, effort, and output limit, excluding credentials.

Protocol tests with authored PNGs and controlled responses establish request
formatting, error handling, and integration behavior. They do not establish
hosted model quality or account access. Verify those with an explicitly
credentialed capture before treating a provider as qualified for a corpus.

Model/API references, checked 2026-11-28:
[OpenAI Luna](https://developers.openai.com/api/docs/models/gpt-6-luna),
[Anthropic Haiku](https://platform.claude.com/docs/en/models/haiku-5-5/overview),
[Gemini Hydrogen](https://aistudio.google.com/docs/models/gemini-4-hydrogen),
[Gemini Interactions](https://aistudio.google.com/api-reference/interactions-api).

### Hosted model identity

The selected model is a request, not proof of the provider's deployed model.
Each manifest batch records `requested_model`, `served_model` and `request_id`.
An `ocr-model-substitution` warning identifies a different reported model.
Missing provider model metadata leaves served identity unverified.

On 2026-10-13, the configured DeepInfra endpoint returned
`google/gemma-4-31B-it` for `allenai/olmOCR-2-7B-1025` requests, consistent
with the [deprecation notice recorded in the olmOCR repository](https://github.com/allenai/olmocr/issues/460).
A successful extraction through that endpoint does not qualify olmOCR quality
or availability. To exercise olmOCR, configure a provider or local deployment
that actually serves the selected model; verify its reported identity and the
resulting content before advertising availability. Existing `.env` is preserved.

### Generated capture cases

Enable `MDWB_RUN_E2E_GENERATED=1` and set `MDWB_GENERATED_E2E_CASES` to a
nonempty JSON array. Each case names an authored HTML fixture, immutable expected
Markdown, the corresponding capture manifest and ordered expected PNG tiles.
Every file descriptor contains `path` and its actual64-character lowercase
`sha256`. Relative paths resolve against the cases file's directory. For example
(replace each digest placeholder with the reviewed file's actual digest):

```json
[
  {
    "name": "long-table",
    "scenario_author": "author/model and date of the authored scenario",
    "fixture": {"path": "long-table.html", "sha256": "REAL_64_HEX_SHA256"},
    "baseline": {"path": "expected/out.md", "sha256": "REAL_64_HEX_SHA256"},
    "baseline_manifest": {"path": "expected/manifest.json", "sha256": "REAL_64_HEX_SHA256"},
    "baseline_job_id": "RECORDED_32_HEX_JOB_ID",
    "baseline_tiles": [
      {"path": "expected/tile_0000.png", "sha256": "REAL_64_HEX_SHA256"},
      {"path": "expected/tile_0001.png", "sha256": "REAL_64_HEX_SHA256"}
    ],
    "request": {"viewport_width": 1280, "viewport_height": 2000, "device_scale_factor": 2},
    "tolerance": 0.02,
    "ssim_min": 0.99,
    "min_sweeps": 2,
    "timeout_seconds": 300.0
  }
]
```

Expected captures must have verified CfT/CDP and actual Playwright/style/font/
viewport/model/backend identity. The suite checks that identity against the new
candidate, requires genuine scrolling and pipeline stages/timings/OCR request IDs,
and refuses cache reuse. `request` accepts supported `JobCreateRequest` options;
it cannot provide a URL or cache flag. The fixture runs on an isolated local HTTP
listener; the actual configured OCR service processes its captured PNGs.

Each invocation retains its candidate database, Markdown, manifest, PNGs, DOM and
`candidate-evidence.json` beneath pytest's unique retained temporary root (shown
in failures). Supply a new `--basetemp` path for a predictable retained directory;
an existing path is refused. Expected files are never rewritten. To refresh a
baseline, inspect the fresh artifacts against the independently expected content
and approve a new immutable baseline separately; do not copy failures into expected
output merely to obtain a passing result. To generate a new candidate for review
without an existing baseline:

```bash
uv run --python 3.13 python -m tests.test_e2e_generated \
  --fixture path/to/authored.html --out path/to/new-candidate \
  --viewport-height 500 --scenario-author "author/model and date"
```

This development tool requires the dev dependency group, uses the real configured
OCR service and refuses an existing output path. It creates fresh candidate data;
it never approves or rewrites a baseline. Default local checks skip this real-
provider suite explicitly; enabled missing/invalid evidence fails. Production
corpus accuracy, hosted-model availability and48-hour smoke remain separate gates.

The Markdown limit remains at most2%. The comparison validates provenance
highlight ownership against `baseline_job_id`/the actual candidate ID and
neutralizes only that execution nonce inside producer provenance comments. Raw
and compared differences are both reported. Text, body links, fenced code,
geometry, hashes and all other provenance remain unchanged and count toward the
limit. This addresses the observed false loss from a fresh random job ID; it does
not excuse content changes or provenance pointing at another job.

Tile comparisons require SSIM≥0.99 without
resampling: valid Gaussian windows are11×11 or the largest odd window fitting a
short final tile; strips under3px require exact decoded pixels. Mismatched tile
cardinality/geometry or unverified identities fail before quality can pass.

### GLM-OCR Contract Notes (bd-361.1.2)
- No new environment keys are required for contract validation work.
- For **local OpenAI-compatible GLM-OCR** serving, existing `OCR_LOCAL_URL` can point at
  a `/v1` endpoint (for example vLLM/SGLang with `glm-ocr` served model name).
  - The adapter now preserves configured served model names for local OpenAI endpoints
    (it no longer force-prefixes `allenai/` in local mode).
  - If a local server returns model-not-found errors (`400/404`) the client
    automatically retries with known GLM aliases (for example `glm-ocr`,
    `GLM-4.1V-9B-Thinking`, `THUDM/GLM-4.1V-9B-Thinking`) before consuming
    transport retry budget.
  - Local GPU runtime exposes adaptive concurrency hints in backend probe metadata
    (`tuning_profile=local-gpu-adaptive` and effective min/max concurrency).
  - Local CPU runtime uses conservative defaults (`tuning_profile=local-cpu-conservative`)
    so OCR requests do not starve capture/stitch workloads on CPU-only hosts.
  - Local lifecycle manager now performs probe/reuse first, then optional autostart with
    bounded restart policy; lifecycle metadata is emitted under `ocr_local_service`.
  - CPU local retries/latency spikes now emit policy reevaluation signals in submit
    results (`reevaluate_policy`, `reevaluation_reason_code`) so failover orchestration
    can switch to alternate backends automatically.
- For **GLM MaaS** contract validation, treat the request as a separate provider contract:
  `{"model":"glm-ocr","file":"<url-or-data-uri>"}` where `file` is URL or data URI.
- During adapter rollout beads, manifest metadata must explicitly capture
  backend mode (`maas` vs `openai-compatible`) and normalized reason codes.

### Validating configuration
- Run `uv run python scripts/check_env.py` to verify all required variables are present.
  Use `--json` for machine-readable output in CI.
- The script fails (exit code 1) when a required setting is missing, helping catch
  misconfigured environments before capture jobs run.

## Manifest Metadata

`app.settings.Settings.manifest_environment()` returns the canonical dictionary
used by the capture pipeline when building `manifest.json`. The Pydantic models
in `app/schemas.py` (see `ManifestEnvironment`, `ManifestTimings`, and
`ManifestMetadata`) ensure each manifest records:

* CfT version + Playwright channel/version
* Browser transport (CDP vs BiDi)
* Viewport + overlap metadata (width/height/DSF, long-side policy, settle timers, mask selectors)
* Screenshot style hash for the masked/blocked CSS bundle
* Warning entries (canvas/video-heavy) with counts + thresholds so Ops can escalate overlays
* Sweep stats (`sweep_stats`) that show shrink events, retry attempts, and overlap match ratios to explain seam trims or viewport restarts
* `overlap_match_ratio` shortcut so dashboards/CLIs can summarize seam health without unpacking the stats block
* `validation_failures` array that records any tile integrity errors caught by `validate_tiles()` and feeds the warning log even when no other warnings fired
* OCR model + FP8 status + concurrency window
* OCR backend provenance (`backend_id`, `backend_mode`, `hardware_path`, `fallback_chain`) so adapters/policy decisions are auditable per run
* Policy trace metadata (`backend_reason_codes`, `backend_reevaluate_after_s`) so failover behavior is explainable and replayable
* Host hardware capability snapshot (`hardware_capabilities`) so policy decisions can be replayed against the detected CPU/GPU inventory
* OCR request telemetry (`ocr_batches`) including latency, HTTP status, request IDs, and payload sizes, plus hosted quota status (`ocr_quota`) so ops can correlate throttling with DOM complexity
* Failover telemetry (`ocr_failover_events`) with backend failure/skip/selection events and stable reason codes for runtime transitions
* Runtime policy suppression metadata in `ocr_autotune` (`reevaluation_reason_code`, suppression counters, switch-window count) so anti-flap behavior is auditable in events/manifests
* Timing metrics (`capture_ms`, `ocr_ms`, `stitch_ms`, `total_ms`) once stages
  execute. `ocr_ms` starts when the capture is over; Tesseract may have read
  screenshots before (`ocr_batches[].latency_ms` has the time for each)
* Cache metadata (`cache_hit`, `cache_seed`, `cache_key`) so dashboards/CLI output can distinguish fresh captures from cache replays and confirm runtime backend-specific cache partitioning
* DOM assist overlays (`dom_assists`) plus the summary fields (`dom_assist_summary`) that report counts, assist density (assists ÷ tiles_total), and per-reason ratios so ops/debuggers can monitor hybrid recovery health

```jsonc
{
  "environment": {
    "cft_version": "chrome-130.0.6723.69",
    "cft_label": "Stable-1",
    "playwright_channel": "cft",
    "playwright_version": "1.50.0",
    "browser_transport": "cdp",
    "viewport": {
      "width": 1280,
      "height": 2000,
      "device_scale_factor": 2,
      "color_scheme": "light"
    },
    "viewport_overlap_px": 120,
    "tile_overlap_px": 120,
    "scroll_settle_ms": 350,
    "max_viewport_sweeps": 200,
    "screenshot_style_hash": "dev-sweeps-v1",
    "screenshot_mask_selectors": [],
    "ocr_model": "olmOCR-2-7B-1025-FP8",
    "ocr_use_fp8": true,
    "ocr_concurrency": { "min": 2, "max": 8 }
  },
  "timings": {
    "capture_ms": 1480,
    "ocr_ms": 4230,
    "stitch_ms": 510,
    "total_ms": 6220
  },
  "backend_id": "olmocr-remote-openai",
  "backend_mode": "openai-compatible",
  "hardware_path": "remote",
  "backend_reason_codes": ["policy.remote.fallback"],
  "backend_reevaluate_after_s": 120,
  "fallback_chain": ["olmocr-remote-openai"],
  "hardware_capabilities": {
    "cpu_logical_cores": 16,
    "gpu_count": 1,
    "has_gpu": true,
    "preferred_hardware_path": "gpu"
  },
  "sweep_stats": {
    "sweep_count": 6,
    "total_scroll_height": 13200,
    "shrink_events": 1,
    "retry_attempts": 1,
    "overlap_pairs": 8,
    "overlap_match_ratio": 0.94
  },
  "overlap_match_ratio": 0.94,
  "validation_failures": [],
  "dom_assists": [
    {"tile_index": 0, "line": 3, "reason": "low-alpha", "dom_text": "Revenue Q4", "original_text": "Rev3nue?" }
  ],
  "cache_hit": false,
  "cache_seed": "<backend-agnostic-sha256>",
  "cache_key": "<runtime-backend-sha256>"
}
```

## Operational Defaults & Notes

* Always run Playwright with `viewport=1280×2000`, `deviceScaleFactor=2`,
  `colorScheme="light"`, reduced motion, and animation disabling so CfT output
  is deterministic. The shared `playwright.config.mjs` (used by `scripts/run_checks.sh`
  and `npx playwright test`) encodes these defaults and respects
  `PLAYWRIGHT_TRANSPORT` (cdp/bidi) plus mask selectors from env.
* Tiling policy: longest side ≤1288 px (2560 px for Tesseract) with ≈120 px overlap (Plan §§3, 19.3).
* Use HTTP/2 (`httpx.AsyncClient(http2=True)`) when sending many OCR tiles to
  the same host; document rate limits + concurrency in manifests so Ops can
  correlate spikes.
* Prometheus + HTMX SSE heartbeat intervals come directly from this config—keep
  dashboards/tests in sync with any changes.
* `MDWB_SERVER_IMPL` controls whether `scripts/run_server.py` launches uvicorn or Granian. The chosen runtime is echoed into manifests (`environment.server_runtime`) and stored in SQLite so cache hits/logs can be filtered by server type.
* The warning/blocklist JSONL log now includes `sweep_stats`, overlap ratios, and any `validation_failures`, so Ops can spot retries or seam duplication even when DOM warnings don’t fire. Ensure the log rotation/search tooling ingests the new keys.
* Prometheus scraping now covers capture/OCR/stitch latencies, warning/blocklist totals, SSE heartbeats, and job completions. Scrape `/metrics` directly or hit the exporter bound to `PROMETHEUS_PORT` when you need a dedicated port.
* OCR runtime hysteresis defaults are currently fixed in policy code: cooldown `45s`, flap window `180s`, threshold `3` switches/window. Suppression reason codes use `policy.reeval.suppressed.cooldown` and `policy.reeval.suppressed.flapping`.
* Persistent Chromium profiles live under `CACHE_ROOT/profiles/<owner-sha256>/<id>/storage_state.json` (`anonymous` with authentication disabled). Import Playwright cookies, local storage, and IndexedDB with `mdwb profiles import <id> <state.json>` or either UI's **Import saved login** control. State is capped at 2 MiB and atomically published with mode `0600`. Listing/inspection returns metadata only. Replacing an existing profile requires its current revision; capture refreshes use the same comparison to preserve newer imports. Manifests record the profile ID and input revision, never credentials. Pending work reconstructed after that revision changes fails the durable input-identity check; submit a new capture for the new login.
* OCR manifests now include `ocr_autotune` (initial/final/peak concurrency plus the most recent adjustments). The CLI + UI render this block so operators know when the controller scaled up/down; set `OCR_MIN_CONCURRENCY`/`OCR_MAX_CONCURRENCY` to shape the window and override via env when debugging throttling.
# API access

Set `REQUIRE_API_KEY=true` to require a stored API key for API routes. Health,
static UI shells and signed public shares remain public. `API_KEY_HEADER`
defaults to `X-API-Key`; the CLI's `Authorization: Bearer` header is also accepted.
`RATE_LIMIT_PER_MINUTE` defaults to 60 and must be positive. A key's explicit
positive rate overrides the default. Quotas are atomic SQLite token buckets
shared by API workers; exhausted buckets return 429 with `Retry-After`.

Create keys locally with `uv run python -c "from app.auth import cli_generate_key;
cli_generate_key('research', owner='research-team')"`. Add `is_admin=True` only
for keys that need `/admin/` operations. Keys sharing an owner can access that
owner's jobs; unowned keys have separate namespaces. Existing keys have no
administrator privilege after migration. Existing anonymous jobs remain outside
authenticated namespaces. Profiles, cache identity, listing and artifact access
are scoped to the authenticated owner. Profile IDs use 1–128 ASCII letters,
digits, periods, underscores or hyphens and cannot start with a period.

Both browser pages offer a password field when authentication is required.
Sign-in uses the configured header and sets a session cookie marked HttpOnly
and SameSite=Strict (Secure over HTTPS); the key is not written to browser
storage or URLs. The cookie is verified on every request, so revocation applies
to API calls and new SSE connections immediately. Cookie-authenticated writes
require the same Origin. Sign out clears the session and rendered content.

Signed public views omit profile IDs, tags, URL credentials/query strings and
private manifest fields. Authenticated deployments must configure a private
`WEBHOOK_SECRET` of at least 32 characters before minting shares.

Capture connections use an ephemeral fixed HTTP proxy. It resolves
the target once, checks every IPv4/IPv6 answer, then connects to a validated
numeric address and verifies the actual peer. Browser redirects, subresources
and WebSockets use the same proxy, with loopback bypass, QUIC and direct WebRTC
traffic disabled.
Webhook delivery uses HTTPcore's public network-backend interface with the same
all-answer validation and numeric connection pinning, preserving the original
HTTP Host and TLS SNI. It ignores ambient proxy variables and refuses redirects; configured
OCR and embedding endpoints remain separate operator-owned service clients.

| Variable | Default | Effect |
| --- | --- | --- |
| `NETWORK_PRIVATE_CIDRS` | empty | Strict, comma-separated CIDRs available only to explicitly trusted subjects. |
| `NETWORK_TRUSTED_OWNERS` | empty | Exact server-owned identities such as `owner:research-team` or `key:12` eligible for those CIDRs. Administrator role alone grants no network access. |
| `NETWORK_TRUST_LOCAL_OPERATOR` | false | Enables the same CIDRs for anonymous local operation only when `REQUIRE_API_KEY=false`. |

To capture a site on the server itself, such as `http://localhost:3000`, set
`NETWORK_PRIVATE_CIDRS=127.0.0.1/32,::1/128` and restart the server. Without API
keys also set `NETWORK_TRUST_LOCAL_OPERATOR=true`; with them, list the owner in
`NETWORK_TRUSTED_OWNERS`. Pages you capture can then reach those addresses too.
The machine's own public addresses need a grant as well, because connections from
the machine to itself bypass its firewall. A container knows only its own
addresses, not the public one of its host: keep other services on that host bound
to `127.0.0.1`, as `docker-compose.yml` does, or block them for the container
network in the host's firewall. Tenant request/profile fields cannot
grant network access. Link-local and cloud metadata destinations, mapped IPv6 and
transition addresses stay denied even with grants. Mixed allowed/disallowed DNS
answers are refused together before any target connection. URL credentials are
refused; use owner-scoped browser profiles for intentional authenticated sites.

The capture manifest records policy mode, grant count, policy digest and how many
connections were opened and how many were refused or failed. A refused address and
one that doesn't exist look alike there and in capture errors, so that a tenant
can't list private names; the server log has the reasons. Policy identity
participates in the cache key, so withdrawing a grant cannot reuse a previously granted capture.
Webhook events use the stored job owner's policy; logs omit destination URLs and
resolved addresses. Proxy headers are limited to64KiB, concurrent connections
to64, establishment to15s and relay lifetime to120s. Capture connection-boundary
tests do not establish container isolation or protection from a compromised
browser process; broader deployment qualification remains open.

`DELETE /jobs/{id}` removes a stopped run's metadata and retains files by
default. Filesystem purging requires `?purge_artifacts=true`; it refuses paths
outside the configured cache and artifacts shared with another run. Add
`dry_run=true` to preview candidate file counts, sizes, sharing, and retention
without removing metadata or files. Preview and deletion perform storage work
outside the API event loop; runs still recorded as active cannot be removed.
Metadata-only cleanup remains available after cache relocation or file loss;
`inventory_complete=false` identifies an unavailable or incomplete file estimate.

Request `ocr_policy` selects an enabled entry from `docs/models.yaml` (names are
case insensitive). It controls the provider model, FP8 preference, tile limit
and maximum concurrency. Disabled/unknown policies and unsupported request
fields are rejected. `long_side_px` may lower a policy's size limit. Manifests
record requested policy, selected model and any served model reported by the
provider; an omitted provider model remains unknown.

`EMBEDDING_MODEL` selects automatic capture indexing: `hash-bucket-v1` (the
default, without model weights), `openai-compatible`, or `sentence-transformers`.
The remote backend reads `OPENAI_BASE_URL`, `OPENAI_API_KEY`, and
`OPENAI_EMBEDDING_MODEL` (default `text-embedding-3-small`). The local semantic
backend requires the optional sentence-transformers package and model weights.
Remote inputs are batched up to 64 sections and 128 KiB of UTF-8 text per request;
connections are reused, and all outputs are validated before replacing an index.

Canonical Markdown is saved before indexing, including empty output. A provider
failure preserves that artifact and records an `embedding-failed` warning.
Manifests record the capture-time `embedding_requested_model`, `embedding_status`
(`indexed`, `empty`, or `failed`), and the actual committed model, dimension, and
section count. Failed automatic indexing prevents capture-cache reuse. These
manifest fields describe the capture-time attempt; a later explicit reindex
updates the current index without rewriting that historical outcome.

`GET /embedders` exposes `capture_default` separately from the text/index APIs'
`default`. Vector and hybrid `POST /jobs/search` requests use the configured
capture backend when `model` is omitted; an explicit model selects another
backend. Explicit text embedding and reindex requests retain their own default
of `hash-bucket-v1`. Backend, remote model, and endpoint changes participate in
capture cache identity; credential rotation does not.

Natural-language `POST /jobs/{id}/embeddings/search` queries verify that the
saved vectors match the current canonical Markdown and the actual embedding
model, endpoint, and dimension. Stale or unbound indexes return HTTP 409 with
`embedding-index-conflict`; regenerate them from canonical Markdown with
`POST /jobs/{id}/embeddings/store` and `replace=true`. Supplied query vectors
retain the caller's responsibility for embedding-space compatibility.

Semantic Markdown processing uses `SEMANTIC_POST_ENDPOINT`,
`SEMANTIC_POST_MODEL`, and `SEMANTIC_POST_API_KEY`. All of these settings use the
application's python-decouple loader.

Queue configuration reads `REDIS_URL` and `QUEUE_MAX_JOBS` (10),
`MAX_CONCURRENT_BROWSERS` (4), `QUEUE_JOB_TIMEOUT` (3600 seconds),
`QUEUE_KEEP_RESULT` (3600 seconds), `QUEUE_MAX_RETRIES` (3), and
`QUEUE_RETRY_DELAY` (60 seconds). Concurrency and timeout must be positive;
retention/retry counts/delay must be nonnegative.
Set `MDWB_JOB_BACKEND=redis` on the API to submit uncached captures to the Arq
queue selected by the request's `priority`: `critical`, `high`, `normal` (the
default), or `low`. Batch and crawl requests carry their selection through to
every child, including recovered admissions. Reprocessing and replay inherit
the saved selection unless overridden. Priority affects Redis dispatch, not
content cache identity or local execution order.
Run `uv run --python 3.13 python scripts/run_worker.py` with the same
Redis URL, SQLite database, cache root, capture settings and profile directory
as the API. The launcher consumes critical, high, normal and low queues by
default, rotating admission among ready queues so low-priority jobs progress
under load. Use `--priority normal` (or another named priority) for an explicit
single-queue worker. Programmatic callers use `create_arq_worker` for one queue
or `run_arq_workers` for the supervised group. Bare
`arq app.queue.WorkerSettings` refuses capture startup because it cannot reserve
shared capacity before claiming jobs.

Across workers sharing the canonical run database, at most
`min(QUEUE_MAX_JOBS, MAX_CONCURRENT_BROWSERS)` jobs execute at once. This includes
the entire capture or sequential crawl and its callback/cleanup drain. Capacity
is acquired before Arq takes a job lease, starts its execution timeout, or
increments its retry counter. Waiting for capacity therefore keeps the job
queued without consuming retries. OCR tile concurrency still follows the
selected capture policy and the separate shared OCR request budget described
above.

`MAX_CONCURRENT_BROWSERS` also limits browser lifetimes across local API
processes, direct CLI captures and Redis workers that share the run database.
This separate browser budget is acquired before Playwright starts and released
only after browser/driver cleanup finishes, including repeated cancellation.
Waiting captures remain cancellable without launching a browser. Within one
process, browser and OCR slots go out in the order of asking; between processes
the order isn't fixed. Browser slots
are released before OCR and artifact persistence so slow inference does not
hold unused browser capacity. Manifests record `browser_max_concurrency` and
`browser_capacity_wait_ms` separately from `capture_ms`. The executing Store
defines the database identity for API/worker jobs; direct captures use
`RUNS_DB_PATH`. Locks live in `<RUNS_DB_PATH>.browser-capacity/`; overlapping
captures must agree on the limit. The worker-job and browser budgets are
independent, so a worker never has to reacquire its own job slot.

Execution slots and live-worker registrations use OS file locks in
`<RUNS_DB_PATH>.worker-capacity/`, next to the resolved database path. All workers
must share that filesystem and its native locking semantics; separate database
copies do not share a limit. Live workers must agree on the effective capacity.
Stop existing workers before changing that limit. Lock files are retained and
reused so their inode identity remains stable. Process death releases capacity
immediately; Arq's existing in-progress lease separately determines when a
crashed job can be redelivered. Graceful shutdown drains admitted work before
releasing capacity, including when shutdown is cancelled repeatedly.

API and Redis workers commit webhook delivery obligations in the same SQLite
transaction as each subscribed snapshot event. A background dispatcher starts
with the API or worker and recovers pending callbacks even when no new captures
arrive. Publishing capture progress or completion never waits for a network
callback. Transient capture managers drain only their own jobs' callbacks;
unrelated retries do not hold their worker capacity.

Registering a webhook after a job reaches a subscribed terminal state atomically
queues the original persisted terminal snapshot, including for immediate cache
hits and cold API processes. Repeating the same URL and event set reuses the
subscription and its existing completion delivery. Later terminal metadata
updates do not generate another completion callback. If no terminal event is
available yet or the outbox has no capacity, registration returns retryable HTTP
503 and rolls back a new subscription; the client can safely retry it.

Each database permits 32 subscriptions per job, 1,024 pending/sending deliveries,
and four simultaneous delivery attempts across processes. Attempts hold stable
OS file locks until HTTP and SQLite cleanup finishes. Each delivery permits at
most five attempts, retrying network/protocol interruptions, timeouts, HTTP 408,
425, 429 and 5xx responses. Backoff starts at 1 second and doubles; numeric
`Retry-After` delays are honored up to 300 seconds. Other unsuccessful statuses,
redirects and network-policy denials fail permanently. Each HTTP attempt has a
10-second total deadline and uses the stored job owner's network grants and
pinned transport. The existing `WEBHOOK_SECRET` signs the complete JSON body.

Inspect `GET /jobs/{id}/webhooks/deliveries?limit=100&offset=0` for owner-scoped
delivery receipts: pending, sending, delivered, failed or cancelled, with attempt
counts, HTTP status and destination-free error codes. An exhausted backlog
records `failed` with `last_error=backlog_full` without blocking capture event
persistence. Removing a subscription cancels its outstanding work; an already
admitted request may have reached the receiver. Completed receipts remain
available for inspection.

Every attempt for one event/subscription carries the same JSON `delivery_id`
and `X-MDWB-Delivery-ID` header. Use `event_sequence` to order observations because
concurrent attempts and retries can arrive out of order. Receivers should
deduplicate by the delivery ID: a crash
after remote acceptance but before local acknowledgment can cause redelivery.
Delivery therefore has at-least-once crash semantics, subject to the bounded
retry/backlog limits.

The default `MDWB_JOB_BACKEND=local` runs captures in the API process. Both local
and Redis modes commit an uncached job's complete normalized request, owner,
capture identity, execution backend and initial `QUEUED` event atomically in
SQLite before acknowledging admission. Ordinary local captures therefore survive
API restart without requiring Redis. A completed cache hit still returns through
the immediate cache path.

The API checks local requests on startup, after local work completes, and at
one-second intervals. Recovery is bounded and skips captures whose writer lock
is held by a live process. An interrupted capture keeps its job ID, owner, tags
and requested options, and restarts in a fresh artifact directory; the previous
partial files remain intact. Recovery uses the saved owner's current grants and
checks the saved capture identity against the current configuration. A changed
profile or incompatible capture configuration fails the request instead of
silently changing its meaning. Redis-owned requests remain assigned to Redis;
the API checks their delivery on startup and every minute.

Graceful shutdown pauses unfinished durable local captures. An explicit cancel
request remains durable and wins over a later result. Captures coalesced onto an
in-flight cache source retain independent job IDs and cancellation; their saved
source relationship also survives restart. Historical ordinary local jobs whose
requests were never persisted remain readable and cancellable, but cannot be
automatically reconstructed. Existing Redis admissions retain their backend
when the database is upgraded.

Unfinished durable captures across API processes and both backends share an
admission limit of `QUEUE_MAX_JOBS + QUEUE_MAX_WAITING` (`QUEUE_MAX_WAITING`
defaults to 64). Recovery setup counts toward the local process's admitted work,
so a restart does not create an unbounded task backlog. The local dispatcher
executes up to `QUEUE_MAX_JOBS` captures per process, subject to the separate
shared browser and OCR budgets above. Waiting runs appear as `QUEUED` and can be
cancelled before Chromium starts. On saturation, an individual submission
receives HTTP 503 with `Retry-After`. All participating processes must share the
run database, artifact storage, lock paths and compatible settings.
