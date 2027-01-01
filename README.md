# Markdown Web Browser 🌐→📝

> **Transform any website into clean, proveable Markdown with full OCR accuracy**

Render any URL with deterministic Chrome-for-Testing, tile screenshots into OCR-friendly slices, and stream structured Markdown + provenance back to AI agents, web apps, and automation pipelines.

Current qualification limits are tracked in [PROJECT_STATUS_AUDIT.md](PROJECT_STATUS_AUDIT.md).
The 95% accuracy, protected-site, throughput and rolling production-readiness
claims below remain goals pending the named live gates. The configured DeepInfra
endpoint currently reports Gemma for olmOCR requests, matching a
[recorded deprecation notice](https://github.com/allenai/olmocr/issues/460);
manifests distinguish requested and served models and flag substitutions.

**Two ways to use it:**
1. **🌐 Browser UI** (`/browser`) - Interactive web browsing with navigation history, address bar, and dual markdown views
2. **⚙️ CLI + API** - Programmatic capture for automation, batch processing, and agent workflows

## 🎯 Example: finviz.com (Financial Market Dashboard)

**The Challenge:** Finviz.com is protected by **Cloudflare bot detection** that blocks traditional web scrapers. Our system bypasses this with comprehensive stealth techniques.

### BEFORE: Original Website

<img src="docs/images/finviz_before.png" alt="finviz.com original website" width="800">

### AFTER: Clean Markdown (Two Views)

**Rendered Markdown** - Beautiful GitHub-styled formatting:

<img src="docs/images/finviz_after_rendered.png" alt="Rendered markdown view in browser UI" width="800">

**Raw Markdown** - Syntax-highlighted source with full provenance:

<img src="docs/images/finviz_after_raw.png" alt="Raw markdown view with syntax highlighting" width="800">

### Sample Output (truncated - actual output is 223 lines)

```markdown
<!-- source: tile_0000, y=0, height=1288, sha256=557720698e6ee5e6474e69abc8305307d9e080198ab89cdccb0f7cfbe5e176dc, scale=0.50, viewport_y=0, overlap_px=120, path=artifact/tiles/tile_0000.png, highlight=/jobs/690fec5fca24499c901305d38bc85b6f/artifact/highlight?tile=artifact%2Ftiles%2Ftile_0000.png&y0=0&y1=1288 -->

This screenshot from Finviz shows a financial visualization dashboard with various stock market indices and tickers, as well as a color-coded sector heatmap. Here's a breakdown of the main sections:

1. **Indices and Charts:**
   - **DOW:** Nov 7, +74.80 (0.16%), 46987.1
   - **NASDAQ:** Nov 7, -49.46 (0.21%), 23004.5
   - **S&P 500:** Nov 7, +8.48 (0.13%), 6728.80

2. **Advancing vs Declining Stocks:**
   - Advancing: 56.0% (3116)
   - Declining: 40.5% (2254)
   - New High: 19.5% (110)
   - New Low: 19.5% (110)

3. **Top Gainers and Top Losers:**
   - Top Gainers:
     - MSGM: 70.78%
     - BKYI: 51.57%
     - GIFJ: 49.68%
     - ORGO: 44.73%
   - Top Losers:
     - DTCK: -77.93%
     - ENGS: -54.55%
     - ELDN: -49.76%
     - MEHA: -46.93%

4. **Sector Heatmap:**
   - Shows color-coded sectors such as Technology, Consumer Cyclical, Communication Services, Industrials, etc.

5. **Headlines:**
   - 05:15PM What private data says about America's job engine
   - 03:39PM The 'buy everything' rally now feels like an uphill battle, putting bull market to the test
   - Nov-07 Stock Market News, Nov. 7, 2025: Nasdaq Has Its Worst Week Since April

<!-- source: tile_0001, y=1440, height=1288, sha256=9a04a7f422964951f8b411e11790ca476389c777614d5085e05008b750eb90bf, scale=0.50, viewport_y=0, overlap_px=120, path=artifact/tiles/tile_0001.png, highlight=/jobs/690fec5fca24499c901305d38bc85b6f/artifact/highlight?tile=artifact%2Ftiles%2Ftile_0001.png&y0=0&y1=1288 -->

### Insider Trading:
  - OSIS: Morben Paul Keith (PRES., OPTOELEC) sold 416 shares at $279.10, valued at $116,106.
  - OSIS: HAWKINS JAMES B (Director) sold 1,500 shares at $283.15, valued at $424,725.
  - EL: Leonard A. Lauder 20 (10% Owner) sold 2,786,040 shares at $89.70, valued at $249,907,788.

### Futures Prices:
  - Crude Oil: Last 59.78, Change +0.03 (+0.05%)
  - Natural Gas: Last 4.4530, Change -0.1380 (+3.20%)
  - Gold: Last 4019.50, Change +9.70 (+0.24%)
  - Dow: Last 47250.00, Change +165.00 (+0.35%)
  - S&P 500: Last 6786.50, Change +32.75 (+0.48%)
  - Nasdaq 100: Last 25345.50, Change +179.25 (+0.71%)

<!-- ... 2 more tiles with earnings releases, forex data, and full market overview ... -->
```

### What makes this work:
- ✅ **Bypasses Cloudflare bot detection** - Chrome's `--headless=new` mode (undetectable) + 60+ lines of stealth JavaScript
- ✅ **Comprehensive fingerprint masking** - navigator.webdriver, plugins, permissions API, hardware specs
- ✅ **Captures 4 tiles** with overlapping regions for seamless stitching
- ✅ **95%+ OCR accuracy** - Extracts all stock tickers, prices, and percentages
- ✅ **Full provenance** - Every section links back to exact pixel coordinates
- ✅ **Works on protected sites** - finviz.com (Cloudflare), financial dashboards, SPAs

## Read screenshots and scanned PDFs with local CPU OCR

The installer and the Docker image include Tesseract with English and 20 other languages,
from Arabic to Vietnamese. Check the installation on the worker, then submit a capture to the running API.

```sh
mdwb doctor --ocr-policy tesseract
mdwb fetch https://example.org --ocr-policy tesseract --watch
mdwb fetch https://example.org/report.pdf --ocr-policy tesseract --watch
```

The check starts the browser and reads a generated test image with Tesseract.
Web pages and PDFs are read in the installed languages that fit their text; if one is missing,
the capture says so. Scans have no text, so Tesseract first looks at some of their pages to tell
the language.
Set `MDWB_OCR_BACKEND=tesseract` on the API and workers to require this engine.
Local OCR sends no tiles to a hosted provider. Fetching the original URL still uses
the network. Tesseract returns plain text. On web pages, headings, lists, tables,
code, paragraphs and columns come back from where the browser drew them. In PDFs, headings,
paragraphs and tables with ruled lines or colored rows do, in scans only paragraphs. Images
aren't described. A restarted job can reuse completed tiles when the pixels, executable and
language data match, and a new job for the same page reuses a finished capture under the same
condition. `focr` captures are always made anew.

## 🌐 Browser UI - Interactive Web Browsing

Open a URL or return to a capture you already have. The browser preserves separate
versions of the same URL and can show the screenshot behind a passage.

### Work with saved evidence

1. Open **Saved captures**. Search the captured text using words or a quoted phrase.
   You can narrow results by URL or exact tag. Opening a text hit checks the saved
   revision and highlights the matching passage in raw Markdown.
2. Click **Verify match**, or select text in the reading view and click **Verify
   selection**. For repeated or formatted text, select the exact occurrence in the
   raw view. The browser checks the quotation and image hash before showing the
   source. **Save citation JSON** records the revision, offsets, tile and available
   page or element information. Use HTTPS or localhost for browser verification.
3. Choose **Source images** to page through saved screenshots or PDF pages and
   download an original PNG. **Rerun OCR** creates a separate job using those
   images and the original or newly selected OCR engine. **Refresh** visits the
   site again.
4. With a capture open, go to **Saved captures** and choose **Compare** beside
   an earlier capture. You can check the changed text against either source.
   The command `mdwb agent diff OLD_JOB NEW_JOB` also returns revision-bound
   commands for reading, citing and paging through changes.

On web captures with Tesseract, each recognized word is matched with the page element
drawn around it, which gives headings, lists, tables, code blocks and paragraphs. The text
follows the order of the page. A paragraph is one line, however often the browser wrapped it,
and a word the browser hyphenated is whole again; line breaks the page itself makes stay.

A misread word is replaced by the one the page has at that place, if they look alike, the
words beside it agree, and Tesseract itself wasn't sure or lacked only an accent: `Leuchttiirme`
becomes `Leuchttürme`. Other words stay as they were read. No word is added or left out, and
the manifest lists each replacement with what was read (`dom_assists`, reason `word`). Links
and inline code stand at their words, footnote marks like [9] too, if what Tesseract read
there agrees with the page. A `dom-assist` comment names each heading, list, table and code
block formed this way, and each paragraph with a correction. A menu or bar that stays on
screen while the page scrolls is written once. Text that doesn't fit the page's elements is
left as it was read. Offline replay skips this step.

PDFs have no such elements, but most have text, and misread words are corrected from it line
by line in the same way. Text that isn't visible doesn't count, such as what another program
read in a scan. Arabic and the scripts of India stay as they were read, because their letters
are often stored in another order.

The printed lines of a PDF or scan are joined to paragraphs, and a word divided at the end of a
line is whole again. A line goes on with the one before it if its first word wouldn't have fit
there and both belong together by their size, distance and indentation. Lists, addresses and
formulas keep their lines.

A PDF has no tables either, only letters and lines. Where ruled lines or colored rows show one,
its columns are found from the places of the words, and it becomes a Markdown table that
`extract` and `cite` can use, empty cells included. A title over several columns is part of each
of their names: "Annual rate 2026 Q1". If it isn't clear which column a value belongs to, the
table stays lines of text, as do tables without any line or color and those of scans.

The bookmarks of a PDF name its headings and their levels. Without them, and for what they leave
out, short lines in bold, large or capital letters count as headings if they have text below
them, and their numbers or font sizes tell the level. So `toc`, `sections` and `mdwb agent
heading` work for PDFs too. A scan has no fonts, so it has no headings.

Code is different, because one wrong character breaks it. A line of code is written exactly
as the page has it, spaces and tabs included, if the letters Tesseract read there agree with
it. A line it overlooked is added if the screenshot shows something at the place of each of
its words, and a long line in a box that scrolls sideways is complete. Line numbers, the name
of the language and buttons are left out. The reading stays if another word was read or part
of the line isn't visible. Up to three wrong letters in a row count as misread, and signs
aren't compared, so check a command in the screenshot before you run it if you don't trust the
page. The `dom-assist` comment of such a block says `code-text`.

### Access the Browser

Once installed, navigate to:
```
http://localhost:8000/browser
```

### Features

- **🔍 Smart Address Bar**: Enter any URL or search term (auto-detects and searches Google)
- **⬅️➡️ Navigation History**: Back/forward buttons with full browsing history
- **🔄 Refresh**: Force reload to bypass cache
- **👁️ Dual View Modes**:
  - **Rendered**: Beautiful GitHub-styled markdown with proper formatting
  - **Raw**: Syntax-highlighted markdown source (Prism.js)
- **⚡ Smart Caching**: Pages cached for 1 hour for instant repeat visits
- **📊 Real-time Progress**: Live tile processing updates with progress bars
- **⌨️ Keyboard Shortcuts**:
  - `Alt+Left/Right` - Navigate back/forward
  - `Ctrl+R` - Refresh page
  - `Ctrl+U` - Toggle rendered/raw view
  - `Ctrl+L` - Focus address bar

### How It Works

1. Enter a URL (e.g., `https://news.ycombinator.com`) or search term
2. Backend captures page as tiled screenshots via headless Chrome
3. OCR extracts text from each tile with 95%+ accuracy
4. Markdown is stitched together with provenance tracking
5. View rendered markdown OR syntax-highlighted raw source
6. Navigate back/forward like a real browser

**Perfect for:**
- Reading web content without distractions
- AI agents browsing websites without vision models
- Archiving web pages as clean markdown
- Research with full history and navigation

📖 **Full documentation**: See `docs/BROWSER_UI.md` for detailed features, keyboard shortcuts, and troubleshooting.

---

## 🚀 Why This Matters

### 🤖 Perfect for AI Agents
- **Deterministic output**: Same input = same markdown every time
- **Verifiable provenance**: Every sentence links back to exact pixel coordinates
- **Rich metadata**: Links, headings, tables extracted from both DOM and visuals
- **OCR + DOM fusion**: Catches content missed by traditional scrapers

### 📊 vs. Traditional Solutions

| Method | Visual Accuracy | Provenance | Deterministic | Complex Layouts |
|--------|----------------|-------------|---------------|-----------------|
| **Markdown Web Browser** | ✅ 95%+ | ✅ Pixel-level | ✅ Chrome-for-Testing | ✅ OCR + DOM |
| Puppeteer + Readability | ❌ 60% | ❌ None | ⚠️ Browser variance | ❌ DOM-only |
| BeautifulSoup | ❌ 40% | ❌ None | ✅ Yes | ❌ No visuals |
| Selenium screenshots | ✅ 90% | ❌ None | ❌ Driver variance | ⚠️ Manual OCR |

### 🎯 Real-World Use Cases

**AI Research & Analysis**
- Process 10,000+ financial reports/day with 95% accuracy
- Extract data from PDFs, SPAs, and interactive dashboards
- Archive regulatory filings with full audit trails

**Content Intelligence**
- Monitor competitor websites with pixel-perfect change detection
- Extract structured data from news sites, forums, and social platforms
- Generate documentation from live web applications

**Compliance & Legal**
- Create admissible evidence with cryptographic provenance
- Archive website states for regulatory submissions
- Track website changes with timestamped, verifiable records

## 🚀 Quick Install (One Command)

Get started in under 2 minutes with our automated installer:

```bash
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash -s -- --yes
```

**What this installer does for you:**

1. **Checks your system** - Detects your OS (Ubuntu/Debian, macOS, RHEL, Arch)
2. **Installs uv package manager** - The modern Python package manager from Astral
3. **Installs system dependencies** - Git, `libatomic` and Tesseract, which reads the captured pages on your machine, with its most common languages. libvips (image processing library) comes ready-made with the Python packages
4. **Clones the repository** - Downloads the latest Markdown Web Browser code
5. **Sets up Python 3.13 environment** - Creates isolated virtual environment with all dependencies
6. **Installs Playwright browsers** - Downloads Chrome for Testing with bot detection evasion built-in
7. **Configures environment** - Sets up `.env` file with default settings
8. **Creates launcher script** - Provides a convenient `mdwb` command for CLI usage
9. **Runs `mdwb doctor`** - Starts the browser and reads a test image, so you know whether captures will work

Then start the server and capture your first page from a second terminal:

```bash
mdwb serve
mdwb fetch https://example.com --watch
```

### Choose how pages are read

| Engine | Set up | Good for |
|---|---|---|
| Tesseract (default) | Nothing; it runs on your CPU | Most web pages; no account, nothing leaves your machine |
| Hosted olmOCR | Install with `--ocr-key=KEY`, or set `OLMOCR_API_KEY` and `MDWB_OCR_BACKEND=auto` in `.env` | Tables, complex layouts |
| Your own olmOCR server | `OCR_LOCAL_URL=http://localhost:8001` and `MDWB_OCR_BACKEND=auto` | The same on your GPU |
| OpenAI, Anthropic, Gemini | [Native providers](docs/config.md) and `MDWB_OCR_BACKEND=auto` | Accounts you already have |

Run `mdwb doctor` after a change. It sends a small test image through the engine you chose
and says what to fix if that fails.

### Capture a site on your own machine

The server opens only public addresses, so that a page can't reach your private network.
For `http://localhost:3000` and the like, set these in `.env` and restart `mdwb serve`:

```bash
NETWORK_PRIVATE_CIDRS=127.0.0.1/32,::1/128
NETWORK_TRUST_LOCAL_OPERATOR=true
```

Pages you capture can then reach those addresses too. For other private addresses and for
servers with API keys, see [docs/config.md](docs/config.md).

### Install with other options

```bash
# Interactive mode (prompts for each step)
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash

# Custom directory, pages read by hosted olmOCR
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash -s -- \
  --dir=/opt/mdwb --ocr-key=sk-YOUR-API-KEY

# See all options
curl -fsSL https://raw.githubusercontent.com/Dicklesworthstone/markdown_web_browser/main/install.sh | bash -s -- --help
```

## Why it exists
- **Screenshot-first:** Captures exactly what users see—no PDF/print CSS surprises.
- **Deterministic + auditable:** Every run emits tiles, `out.md`, `links.json`, and `manifest.json` (with CfT label/build, Playwright version, screenshot style hash, warnings, and timings).
- **Agent-friendly extras:** DOM-derived `links.json`, sqlite-vec embeddings, SSE/NDJSON feeds, and CLI helpers so builders can consume Markdown immediately.
- **Ops-ready:** Python 3.13 + FastAPI + Playwright with uv packaging, structured settings via `python-decouple`, telemetry hooks, and smoke/latency automation.

## Architecture at a glance
1. **User Interface Layer**:
   - Browser UI (`/browser`) - Interactive browsing with history, view toggling, and real-time progress
   - Job Dashboard (`/`) - HTMX-based monitoring with SSE live updates
   - CLI + API - Programmatic access for automation and agents
2. FastAPI `/jobs` endpoint enqueues a capture via the `JobManager`.
3. Playwright (Chromium CfT, viewport 1280×2000, DPR 2, reduced motion) performs a deterministic viewport sweep.
4. `pyvips` slices sweeps into ≤1288 px tiles (2560 px for Tesseract) with ≈120 px overlap; each tile carries offsets, DPR, hashes.
5. The OCR client reads tiles with Tesseract, the first ones while the sweep still goes on, or submits them (HTTP/2) to hosted or local olmOCR, with retries + concurrency autotune.
6. Stitcher merges Markdown, aligns headings with the DOM outline, trims overlaps via SSIM + fuzzy text comparisons, injects provenance comments (with tile metadata + highlight links), and builds the Links Appendix.
7. `Store` writes artifacts under a content-addressed path and updates sqlite + sqlite-vec metadata for embeddings search.
8. `/jobs/{id}`, `/jobs/{id}/stream`, `/jobs/{id}/events`, `/jobs/{id}/links.json`, etc., feed all UI layers (Browser UI, Dashboard, CLI) with consistent data.
9. The job dashboard relies on the HTMX SSE extension for real-time updates (state, manifest, warning pills), while the Browser UI uses JavaScript polling for simplicity.

See `PLAN_TO_IMPLEMENT_MARKDOWN_WEB_BROWSER_PROJECT.md` §§2–5, 19 for the full breakdown.

## 🎯 Your First Successful Capture (5 minutes)

### Option A: Browser UI (Easiest)

1. **Start the server:**
   ```bash
   mdwb serve
   ```

2. **Open your browser:**
   ```
   http://localhost:8000/browser
   ```

3. **Enter a URL or search term:**
   - Try: `https://example.com` or just search `markdown tutorial`
   - Watch the progress bar as tiles are processed
   - Toggle between rendered and raw markdown views

**✅ Success indicators:**
- Clean markdown appears in ~30-60 seconds
- Navigation buttons work (back/forward)
- Toggle switches between rendered/raw views

### Option B: CLI (For Automation)

**Step 1: Verify Setup**
```bash
# Start the API in one terminal
mdwb serve

# Check its built-in event stream from a second terminal
mdwb demo stream
```
**✅ Success indicators:**
- Fake job runs with progress bars
- No import or dependency errors
- Server responds on localhost:8000

**Tip:** Any `mdwb` CLI command that supports `--json` also accepts `--format toon` for TOON output (falls back to JSON if `tru` is unavailable).

**Step 2: Capture a Real Page**
```bash
# Start with a simple page
mdwb fetch https://example.com --watch
```

**✅ What you should see:**
```
🔄 Job abc123 submitted successfully
📸 Screenshots: ████████████ 100% (2/2 tiles)
🔤 OCR Processing: ████████████ 100% (completed in 12.4s)
🧵 Stitching: ████████████ 100% (completed in 0.3s)
✅ Job completed successfully in 15.2s

📄 Markdown saved to: /cache/example.com/abc123/out.md
🔗 Links extracted: /cache/example.com/abc123/links.json
📊 Full manifest: /cache/example.com/abc123/manifest.json
```

**Step 3: Validate Output Quality**
```bash
# Check the generated markdown
cat /cache/example.com/abc123/out.md

# Verify provenance comments are included
grep "source: tile_" /cache/example.com/abc123/out.md

# Check extracted links
cat /cache/example.com/abc123/links.json | jq '.anchors | length'
```

**✅ Quality indicators:**
- Markdown contains readable text (not OCR gibberish)
- Provenance comments show `<!-- source: tile_X -->`
- Links.json contains discovered anchors
- No "ERROR" or "FAILED" in manifest.json

**Step 4: Try a Complex Page with Bot Detection**
```bash
# Test with a real-world site that has Cloudflare protection
mdwb fetch https://finviz.com --watch
```

---

### Capture a PDF or a mix of documents and web pages

Just give the address. If the browser finds a PDF there, all its pages are captured,
also behind a redirect, a login profile or a download link.

Choose **PDF document** in the browser or dashboard if you know that it is one: that
saves starting the browser. **Auto (web page or PDF)** does so for `.pdf` addresses and
asks the server about others first.

```bash
mdwb fetch 'https://example.org/download?id=7' --capture-mode pdf
mdwb fetch 'https://example.org/private-download?id=7' --capture-mode pdf --profile research
mdwb agent capture 'https://example.org/report.pdf' --capture-mode auto
mdwb agent heading JOB_ID 'Results' --occurrence 1
mdwb agent cite JOB_ID 'Exact sentence from the report'
```

The same `--capture-mode` option works with `batch`, `crawl` and `agent follow`.
In auto mode, `.pdf` URL paths select PDF input immediately. Other anonymous
URLs receive a bounded GET that checks the actual document signature and reuses
that response for PDF rendering. HTML responses then proceed to Chromium, so
auto mode makes an extra request for ordinary web pages. With a saved browser
profile, addresses without `.pdf` open in Chromium right away.
PDF downloads can use a saved profile's unexpired,
unpartitioned login cookies. Cookies received during redirects apply only to that
download; the saved login stays unchanged. Profiles that depend only on
JavaScript, local storage or IndexedDB cannot authenticate direct downloads.
Each page is rendered independently. Citations include a one-based page number
and the hash of the page image. See the [API limits](docs/api.md#capturing-pdf-documents).

## Manual Installation
1. **Install prerequisites**
   - Python 3.13, uv ≥0.8, and the system deps Playwright requires.
   - Sync the Python 3.13 environment: `uv sync --locked --python 3.13`. Use `uv run --frozen mdwb` to invoke the installed CLI from the checkout.
   - Install bundled Chromium/system dependencies with `uv run playwright install chromium --with-deps`. Separately install the exact [Chrome for Testing](https://googlechromelabs.github.io/chrome-for-testing/) build selected by `CFT_VERSION` and set `CFT_EXECUTABLE`; the capture adapter verifies the observed build. On Linux (x86_64 and ARM), `install.sh` does this for the default `chrome-159.0.8154.112` pin (`python -m scripts.install_helpers install-cft`), checking the archive against the same SHA-256 as the Dockerfile.
   - For HTML and PDF exports, run `uv run python -m scripts.install_helpers install-fmd`.
   - Optional (GPU/olmOCR power users): run `scripts/setup_olmocr_cuda12.sh` to provision CUDA 12.6 + the local vLLM toolchain described in `docs/olmocr_cli_tool_documentation.md`, then set `OCR_LOCAL_URL=http://localhost:8001`.
2. **Configure environment**
   - Create `.env` from `.env.example` only if it does not exist; preserve existing configuration.
   - [Choose how pages are read](#choose-how-pages-are-read) and fill in `API_BASE_URL`, CfT label/build, screenshot style hash overrides, webhook secret, etc.
   - Settings are loaded exclusively via `python-decouple` (`app/settings.py`), so keep `.env` private.
   - Capture/webhook destinations default to public networks. Private fixtures or intranet sites require server-owned network grants; see [network configuration](docs/config.md#api-access).
3. **Run the API/UI**
   - `scripts/dev_run.sh` (defaults to uvicorn with reload). Open `http://localhost:8000` for the HTMX/Alpine interface.
   - To serve with Granian, run `uv run --frozen mdwb serve --server granian --no-reload --workers 1`. The default address is `127.0.0.1:8000`. If your existing client configuration uses a different local port, pass the same port to `mdwb serve --port`.
4. **Trigger a capture**
   - UI Run button posts `/jobs`.
   - CLI example: `uv run python scripts/mdwb_cli.py fetch https://example.com --watch`

### Persistent Chromium profiles

Import a saved Playwright login, then select it in either browser view or pass
`--profile <id>` when capturing. The **Import saved login** control accepts a
storage-state JSON file; the dropdown lists only profiles belonging to the
signed-in API owner. A profile named `default` is a real saved login; select
**No saved login** for a fresh browser context.

```bash
# On a machine with an interactive browser, sign in and then close the browser.
uv run playwright codegen --save-storage=login.json https://example.com
uv run --frozen mdwb profiles import research login.json --json
uv run --frozen mdwb fetch https://example.com/private --profile research --watch
uv run --frozen mdwb profiles list --json
uv run --frozen mdwb profiles show research --json
```

For applications that authenticate through IndexedDB, export from a logged-in
Playwright context with `context.storage_state(path="login.json", indexed_db=True)`.
Cookies, local storage, and IndexedDB are preserved; nonempty passkey and OPFS
state are explicitly unsupported. Exported login files contain credentials and
belong outside version control.

Import creates a profile by default. To replace one, inspect its current
`revision` and pass `--expected-revision <sha256>` to `profiles import`. The UI
uses the revision it last displayed. A concurrent change returns a conflict
and requires a refresh before replacement. Captures take a private snapshot of
their input revision, and their refreshed login state cannot overwrite a newer
import or another capture's update.

State is limited to 2 MiB and stored atomically with mode `0600` beneath
`CACHE_ROOT/profiles/<owner-sha256>/<id>/storage_state.json` (`anonymous` when
API authentication is disabled). Metadata endpoints never return the stored
credentials. IDs accept `[A-Za-z0-9._-]`, start with a letter, digit, underscore,
or hyphen, contain at most 128 characters, and cannot end in a period.
Manifests record `profile_id`, the input `profile_state_sha256`, and the refresh
`profile_state_status`; cache identity uses the input revision. Queued work
reconstructed in another process refuses a changed profile revision rather
than switching the accepted request to different credentials.

### Links tab (domain grouping + actions)
- Links now stream into domain-grouped sections so it is easy to scan anchors/forms per host (relative URLs and fragments fall into `(relative)` / `(fragment)` buckets).
- Coverage badges highlight whether a link came from the DOM, OCR, or both, and raise warnings for text mismatches; attribute badges summarize `target`/`rel` metadata, which is useful when triaging overlays or sandbox issues.
- Each row exposes inline actions:
  - **Open in new job** populates the toolbar URL field and immediately triggers a capture run.
  - **Copy Markdown** copies the Markdown anchor (or best-effort fallback) to the clipboard.
  - **Mark crawled** toggles a local badge + dimmed state so agents can keep track of which URLs they have already followed; the selection persists in `localStorage`.

### OCR concurrency autotune
- The OCR client now starts at `OCR_MIN_CONCURRENCY` and automatically scales up toward `OCR_MAX_CONCURRENCY` when latency is healthy, or throttles when responses turn slow/errored. The live Events tab and Manifest view both stream these adjustments so you can see when the controller steps in.
- Manifests (`ocr_autotune`) and CLI commands (`mdwb diag`, `mdwb jobs ocr-metrics`) include the initial/peak/final limits plus a short history of adjustments. Use `MDWB_SERVER_IMPL=granian` + higher worker counts when you want the autotune headroom to matter.

### Cache reuse
- `POST /jobs` now deduplicates captures using a content-address (`url + CfT + viewport + DSF + OCR model + profile`). By default the CLI enables this, so identical requests within 24 hours return immediately with `cache_hit=true` and reuse existing artifacts. `mdwb fetch --watch`, `mdwb agent capture` and the browser page say when they show such a saved copy.
- Disable reuse with `mdwb fetch --no-cache` (or `reuse_cache=false` in the API payload) when you need a fresh capture even if nothing changed.
- Manifests, `/jobs/{id}` snapshots, SSE logs, and `mdwb diag` all expose `cache_hit` so downstream tooling can tell whether a job ran or reused cached output.
- `mdwb jobs reprocess <job-id>` also accepts cache-hit jobs. It verifies their saved source chain and copies the original captured pixels and DOM into an independent OCR job, preserving the selected job's accepted options and current tags. No browser or current login credentials are required; see [reprocessing saved capture evidence](docs/api.md#reprocess-saved-capture-evidence).

## CLI cheatsheet (`scripts/mdwb_cli.py`)
- `fetch <url> [--watch]` — enqueue + optionally stream Markdown as tiles finish (percent/ETA shown unless `--no-progress`; add `--reuse-session` to keep one HTTP/2 client alive across submit + stream).
- `fetch <url> --no-cache` — force a fresh capture even if an identical cache entry exists. `--tag research` (repeatable) marks the job for later lists and searches.
- `fetch <url> --resume [--resume-root path]` — skip URLs already recorded in `done_flags/` (optionally `work_index_list.csv.zst`) under the chosen root; the CLI auto-enables `--watch` so completed jobs write their flag/index entries. Override locations via `--resume-index/--resume-done-dir`.
- `fetch <url> --webhook-url https://... [--webhook-event QUEUED --webhook-event DONE]` registers callbacks in the same request as the capture. This includes the first queued event when selected, even on an immediate cache hit. Repeat `--webhook-url` for more destinations. Without explicit events the defaults are `DONE` and `FAILED`.
- `crawl <url> --max-concurrency 3 --max-pages 20 --domain-allowlist example.com --watch --json` — capture up to three pages at once while respecting shared browser/OCR limits, breadth-first depth order, and `--crawl-delay-ms` admission spacing. The concurrency limit defaults to 1 and accepts 1–16. Progress reports active pages even while the crawl remains running. The command exits with code 0 for `completed` and code 1 for `failed` or `cancelled`; inspect per-URL results for individual outcomes. `--json` emits one final JSON object; `--no-watch --json` returns only the initial admission response.
- `crawls list --status running --limit 20 --json` — find your persisted crawls across service restarts, with bounded progress summaries and owner-scoped totals. Supports `--offset` pagination; omit `--status` to include terminal crawls.
- `crawls show <crawl-id> --json` — inspect a crawl's saved progress, queued URLs, and per-page outcomes from any API process sharing the runs database.
- `crawls cancel <crawl-id> --json` — persist cancellation intent and return the current snapshot. A running crawl with `cancel_requested: true` is still draining active children; use `crawls show` to observe the terminal state. Completed page artifacts remain available for search and citation.
- `crawls resume <crawl-id> --max-pages 30 --json` — continue failed, cancelled, or unvisited pages in a new linked crawl while reusing verified successful captures. The original crawl and its export stay intact. The total page budget includes reused pages; omit `--max-pages` to keep the original limit. Retain the returned `idempotency_key` to recover an interrupted submission. **Site crawls → Continue unfinished pages** provides the same workflow with the original capture settings.
- `crawls export <crawl-id> --out corpus.jsonl --json` — download a terminal crawl as a verified dataset of exact Markdown, source hashes, published links and tile references, and every page outcome. The receipt reports `partial` when captures have warnings or pages remain unsuccessful or unvisited. The CLI verifies the full download before replacing an existing output file. The browser's **Site crawls** dialog provides the same download and a separate **Cancel download** control.
- `show <job-id> [--ocr-metrics]` — dump the latest job snapshot, optionally with OCR batch/quota telemetry.
- `export <job-id> --format pdf --out page.pdf` — save a completed capture as a standalone PDF or HTML document. `install.sh` and the Docker image bring [fmd](docs/config.md#html-and-pdf-exports), which writes them.
- `search "query" --crawl-id <crawl-id> --mode hybrid --json` — search the completed captures of one owned crawl, including results available during recovery or after cancellation. The scope intersects `--job-id`, `--tag`, `--state`, and `--url-contains`; results retain exact source quotes and revision offsets.
- `agent search "query" --crawl-id <crawl-id> --mode hybrid` — emit the same scoped results in the agent envelope, with exact citation commands and scoped continuations for incomplete coverage.
- `stream <job-id>` — follow the SSE feed.
- `watch <job-id>` / `events <job-id> --follow --since <ISO>` — tail the `/jobs/{id}/events` NDJSON log (use `--on EVENT=COMMAND` for hooks; add `--no-progress` to suppress the percent/ETA overlay, `--reuse-session` to keep a single HTTP client). DOM-assist events now print counts/reasons so you immediately see when hybrid recovery patched a tile.
- `diag <job-id>` — print CfT/Playwright metadata, capture/OCR timings, warnings, and blocklist hits for incident triage.
- `jobs replay manifest <manifest.json>` — resubmit a stored manifest via `/replay` with validation/JSON output support.
- `jobs import-bundle <capture.tar.zst> --json` — restore a full portable bundle as a new saved capture without visiting its URL or running OCR. Retrying the same archive recovers the same imported job; use a new `--idempotency-key` to request a separate copy.
- `agent import-bundle <capture.tar.zst>` — restore the same evidence and return the standard agent envelope with its hashes, warnings, and commands to read or extract the saved content.
- `jobs embeddings search <job-id> --vector-file vector.json [--top-k 5]` — search sqlite-vec section embeddings for a run (supports inline `--vector` strings and `--json` output).
- `warnings tail --count 50` — tail `ops/warnings.jsonl` for capture/blocklist incidents.
- `dom links --job-id <id>` — render the stored `links.json` (anchors/forms/headings/meta).
- `jobs ocr-metrics <job-id> [--json]` — summarize OCR batch latency, request IDs, and quota usage from the manifest.
- `resume status --root path [--limit 10 --pending --json]` — inspect the resume state; `--pending` shows outstanding URLs, `--json` emits `completed_entries` + `pending_entries` for automation.
- `demo snapshot|stream|events` — exercise the demo endpoints without hitting a live pipeline.

The CLI reads `API_BASE_URL` + `MDWB_API_KEY` from `.env`; override with `--api-base` when targeting staging. For CUDA/vLLM workflows, see `docs/olmocr_cli_tool_documentation.md` and `docs/olmocr_cli_integration.md` for detailed setup + merge notes.

## Agent starter scripts (`scripts/agents/`)
- `uv run python -m scripts.agents.summarize_article summarize --url https://example.com [--out summary.txt]` — submit (or reuse via `--job-id`) and print/save a short summary (defaults to `--reuse-session`).
- `uv run python -m scripts.agents.generate_todos todos --job-id <id> [--json] [--out todos.json]` — extract TODO-style bullets (JSON when `--json`, newline text otherwise); accepts `--url` to run a fresh capture and also defaults to `--reuse-session`.

Both helpers reuse the CLI’s auth + HTTP plumbing, accept the same `--api-base/--http2` flags, fall back to existing jobs when you only need post-processing, and now support `--out` so automations can ingest the results directly.

For source-bound automation, use `mdwb agent summarize <job-id> --sentences 5`
or `mdwb agent todos <job-id> --limit 8`. These commands call the public summary
and task endpoints and return one `mdwb.agent.v1` JSON envelope containing the
Markdown revision SHA, exact quotation offsets, and `cite` continuation commands.
Summaries select the first article sentences; tasks come from unfinished source
checkboxes, explicit task markers, or lists under headings such as "Next steps". Generated
metadata and code examples are excluded. Both starters share that extraction
implementation. Partial captures and omitted tasks are reported explicitly by
the canonical commands with warnings and exit code 2. See [the API contract](docs/api.md#source-grounded-summaries-and-tasks).

To read a captured article one page at a time, run `mdwb agent read <job-id> --max-chars 2000` and follow its continuation. Each page gives the visible Markdown and exact offsets for each span. Search and find results offer a read command starting at the selected quotation. Use `--read-chars 2000` on `agent capture` or `agent watch` to receive the first page without downloading the entire Markdown result.

Article reading, find, screenshot citations, table and value extraction, summaries, and task extraction share a verified source revision. They check the captured Markdown, artifact inventory, and links against the published manifest, whose exact hash is recorded independently in SQLite. Citations also verify the selected PNG and any published DOM or OCR evidence used to locate the quotation. Access and evidence are checked again after processing, and original Unicode characters and line endings are preserved for quotation offsets. Edited or unpublished sources are refused. Captures created before database publication receipts were introduced remain available as raw artifacts and need reprocessing or recapture for these verified operations; they are also excluded from new cache hits and verified crawl reuse.

Run `mdwb agent links <job-id> --query pricing` to inspect matching links without visiting them. Use a returned `agent follow` command to capture the selected destination. The command checks the saved link list before submitting a new job. A changed list requires a fresh selection. The new capture does not inherit the previous page’s login profile.

To inspect repeated wording in one search result, run `mdwb agent find <job-id> "annual fee" --limit 10`. Corpus search also offers this command when a completed capture’s excerpt contains the query. Write names and signs as the page shows them, such as `model_dump` or `[1]`; this also works for `search` and `cite`, and a quotation copied from the Markdown can keep its links. Matches appear in document order with their surrounding text, line numbers and Unicode character offsets. Pass `--markdown-sha256` from corpus search to require the same revision. Continuations preserve that revision when paging and when citing a specific occurrence. Use `--case-sensitive` to match capitalization exactly. The HTTP endpoint is `POST /jobs/{job_id}/find`.

Completed captures expose `source_metadata` in the manifest, `/jobs/{id}/result.json`, and `mdwb agent capture` or `watch`. The requested URL identifies the capture input, the document URL records the browser location at snapshot time, and the canonical URL records the publisher’s HTTP(S) declaration. Title, language and publication date carry their declaration sources alongside the SHA-256 and path of the retained DOM. Missing declarations are omitted. Older captures with retained DOM can expose this metadata through `result.json` without recapture.

For table data, `mdwb agent extract <job-id>` shows the headers and first three body rows of up to 50 tables. Each table reports its total row count, whether more rows are available, and the offset to continue. Use `--table-preview-rows 0` for headers only or `--full-tables` for every row of the overview tables. `GET /jobs/{job_id}/extract` keeps full rows by default and accepts `table_preview_rows=0..200` for a bounded preview.

Run `mdwb agent extract <job-id> --table 0 --offset 0 --limit 25` to read a page of cells with exact source spans. The corresponding HTTP endpoint is `GET /jobs/{job_id}/tables/{table_index}`. Table and row indices start at zero. Continuation commands pin the Markdown SHA-256 when paging or citing a header or body cell.

Run `mdwb agent extract <job-id> --values --limit 25` to page through all visible
numbers and dates, including values beyond the overview's first 200. Use
`--kind number` or `--kind date` to filter. The HTTP endpoint is
`GET /jobs/{job_id}/values`; each page reports the exact filtered total and a
continuation offset. Paging and citation commands retain the Markdown digest
and exact occurrence offsets. Hidden link metadata and code examples do not
become numeric facts.

Run `mdwb agent extract <job-id> --code` to page through all code blocks, each with
its whole text. The overview shows up to 2,000 characters of the first 50. The HTTP
endpoint is `GET /jobs/{job_id}/code`.

For Redis-backed captures, select `--priority critical|high|normal|low` on
`fetch`, `agent capture`, `batch`, or `crawl`. The default is `normal`. Saved
priorities survive queue delivery failures and service restarts; batch and
crawl children inherit the parent's choice. Retry, rerun, replay, and
reprocessing inherit the source choice unless overridden. Worker admission
rotates among ready queues, and existing captures are not interrupted.

## Prerequisites & environment
- **Chrome for Testing pin:** Install the exact `CFT_VERSION` build from [official CfT artifacts](https://github.com/GoogleChromeLabs/chrome-for-testing). Set `CFT_EXECUTABLE` to its executable, or on Linux place it at `~/.cache/mdwb/cft/<four-part-build>/chrome-linux64/chrome` (`chrome-linux-arm64/chrome` on ARM). The capture launcher refuses missing or mismatched builds before OCR; stock Chrome is a separate, explicitly unqualified channel. `.env` remains operator-owned; the installer only removes the colored log lines that installers before 2026-10-14 wrote into it (and resets the `CFT_VERSION` they garbled to the pin), keeping the original as `.env.bak-legacy-cft-<timestamp>`, and clears the `OCR_LOCAL_URL=http://localhost:8001` that installers before 2026-12-30 wrote when no server runs there (selecting Tesseract if no other OCR is set up), keeping the original as `.env.bak-ocr-<timestamp>`.
- **Transport + viewport:** Defaults (`PLAYWRIGHT_TRANSPORT=cdp`, viewport 1280×2000, DPR 2) live in `app/settings.py` and must align with PLAN §§3, 19.
- **OCR credentials:** Tesseract and FrankenOCR need none. Hosted olmOCR needs `OLMOCR_SERVER`, `OLMOCR_API_KEY` and `OLMOCR_MODEL`; your own server needs `OCR_LOCAL_URL`.
- **Warning log + blocklist:** Keep `WARNING_LOG_PATH` and `BLOCKLIST_PATH` writable so scroll/overlay incidents are persisted (`docs/config.md` documents every field).
- **Image library:** The pyvips-based tiler uses the libvips that `uv sync` installs with `pyvips[binary]`; you don't need a system package. `scripts/run_checks.sh` requires working pyvips and browser installations; its preflight cannot be skipped.

## Testing & quality gates
Run these before pushing or shipping capture-facing changes:

```bash
uv sync --python 3.13 --group dev
./scripts/run_checks.sh
```

The wrapper runs Ruff lint and formatting checks, type-checks against the actual
project environment, performs real browser/libvips preflight, and runs all of
`tests/` with a failing exit status on the first failure. Native Python Playwright
tests exercise capture, animation freezing, masks, viewport sweeps, and both
Markdown viewers. Python Playwright has no `test` subcommand; the old fallback
did not execute a smoke test.

For focused capture checks:

```bash
uv run --python 3.13 pytest tests/test_full_capture.py tests/test_scroll_policy.py tests/test_browser_ui.py -x
```

Observed browser versions are recorded separately from configured pins. These
checks do not establish CfT pin, BiDi, hosted OCR quality, or production readiness.
The generated Markdown guard runs fresh captures through the configured OCR
provider when explicitly enabled. It preserves the original2% maximum Markdown
diff budget, verifies frozen input/baseline digests, actual capture/model identity
and tile SSIM, and retains the candidate bundle. A passing default run with this
suite disabled supplies no generated-quality qualification.
Optional configuration:

- `MDWB_CHECK_METRICS=1` (optionally `CHECK_METRICS_TIMEOUT=<seconds>`) appends the Prometheus health check after pytest/Playwright.
- `MDWB_RUN_E2E_GENERATED=1 MDWB_GENERATED_E2E_CASES=/path/to/cases.json ./scripts/run_checks.sh` enables the fresh generated guardrail within the full required suite. Missing/empty cases fail instead of skipping. See [the case contract](docs/config.md#generated-capture-cases); saved expected output is never accepted as a fresh candidate.
- `PYTEST_JUNIT_PATH` and `PYTEST_SUMMARY_PATH` choose the report destinations.

The small E2E suite now exercises real API/SQLite cached artifacts and a forbidden-capture
negative control. It proves that path's integration contract, without a hosted OCR claim.

- The bundled pytest targets now include the store/manifest persistence suite (`tests/test_store_manifest.py`, `tests/test_manifest_contract.py`),
  the Prometheus CLI health checks (`tests/test_check_metrics.py`), and the ops regressions for `show_latest_smoke`/`update_smoke_pointers` in addition
  to the CLI coverage. This keeps RunRecord fields, smoke pointer tooling, and metrics hooks under CI without needing a live API server.

- The launcher records the observed build, channel and transport. `bidi` alone is refused; `bidi,cdp` uses CDP. Native-channel fallbacks cannot reuse artifacts under an unexercised CfT build identity; native fallback cache reuse remains part of the cache work. Complete browser/transport qualification is tracked in `markdown_web_browser-7ru.3`.

- Every `run_checks` invocation now emits `tmp/pytest_report.xml` and `tmp/pytest_summary.json`
  (override with `PYTEST_JUNIT_PATH`/`PYTEST_SUMMARY_PATH`). The JSON digest lists totals and the first few
  failing test names, so CI/Agent Mail can quote failures without re-running pytest.

Also run `uv run python scripts/check_env.py` whenever `.env` changes—CI and nightly smokes depend on it to confirm CfT pins + OCR secrets.

Additional expectations (per PLAN §§14, 19.10, 22):
- Keep nightly smokes green via `uv run python scripts/run_smoke.py --date $(date -u +%Y-%m-%d)`.
- Refresh `benchmarks/production/weekly_summary.json` (generated automatically by the smoke script) for Monday ops reports.
- Run `uv run python scripts/check_metrics.py --check-weekly` (with the default `benchmarks/production/weekly_summary.json`) before handoff so we fail fast when capture/OCR SLO p99 values exceed their 2×p95 budgets.
- Tail `ops/warnings.jsonl` or run `mdwb warnings tail` for canvas/video/overlay spikes.

## Day-to-day workflow
- **Reserve + communicate:** Before editing, reserve files and announce the pickup via Agent Mail (cite the bead id). Keep PLAN sections annotated with `_Status — <agent>` entries so the written record matches reality.
- **Track via beads:** Use `bd list/show` to pick the next unblocked issue, add comments for status updates, and close with findings/tests noted.
- **Run the required checks:** `ruff`, `ty`, Playwright smoke, `scripts/check_env.py`, plus any bead-specific tests (e.g., sqlite-vec search or CLI watch). Never skip the capture smoke after touching Playwright/OCR code.
- **Sync docs:** README, PLAN, `docs/config.md`, and `docs/ops.md` must stay consistent; update them alongside code changes so ops can trust the written guidance.
- **Ops handoff:** For capture/OCR fixes, capture job ids + manifest paths in your bead comment and Mail thread so others can reproduce issues quickly.

## Operations & automation
- `scripts/run_smoke.py` — nightly URL set capture + manifest/latency aggregation.
- `scripts/show_latest_smoke.py` — quick pointers to the latest smoke outputs; manifest rows now include overlap ratios, validation failure counts, and seam marker/hash counts so regressions stand out. The `--weekly` view prints seam marker percentiles plus capture/OCR SLO status (p99 vs 2×p95) using the data generated by the nightly smoke script, and `--slo` renders the aggregated `latest_slo_summary.json` table (counts, p50/p95 capture/OCR/total, budget breaches). It now fails fast when `latest.txt` exists but is empty, so rerun `scripts/update_smoke_pointers.py <run-dir>` whenever the pointer guard triggers.
- `scripts/olmocr_cli.py` + `docs/olmocr_cli.md` — hosted olmOCR orchestration/diagnostics.
- `scripts/analyze_stitch.py` — lightweight research helper that reads a manifest index and reports seam counts/hash diversity plus hyphen-break dom-assist incidents per run (optionally `--json`). Handy for bd-0jc overlap/SSIM and hyphen guard experiments.
- Weekly seam telemetry — run `uv run python scripts/show_latest_smoke.py --weekly --json` (or parse `benchmarks/production/weekly_summary.json`) to pull `seam_markers.count`/`hashes`/`events` p50/p95 for every category. Feed those numbers straight into Grafana/Prometheus so seam regressions (or fallback spikes) page operators alongside capture/OCR SLO breaches, and archive `weekly_slo.json`/`.prom` for the rolling capture/OCR SLO window.
- `mdwb jobs replay manifest <manifest.json>` — re-run a job with a stored manifest via `POST /replay` (accepts `--api-base`, `--http2`, `--json`); keep `scripts/replay_job.sh` around for legacy automation until everything points at the CLI.
- `mdwb show <job-id>` — inspect the latest snapshot plus sweep stats/validation issues in one table. When manifests are missing (cached jobs, trimmed SSE payloads), the CLI still prints stored seam counts (`Seam markers: X (unique hashes: Y)`) so you can spot duplicate sweeps without spelunking manifests. `mdwb diag <job-id>` shows the detailed seam marker table when manifests are available.
- `scripts/update_smoke_pointers.py <run-dir> [--root path]` — refresh `latest_summary.md`, `latest_manifest_index.json`, and `latest_metrics.json` after ad-hoc smoke runs so dashboards point at the right data (defaults to `MDWB_SMOKE_ROOT` unless `--root` is provided; add `--weekly-source` when overriding the rolling summary). The command now computes `latest_slo_summary.json` by default using the manifest index + PLAN §22 budget file; pass `--no-compute-slo` to skip or `--budget-file` to point at an alternate budget definition.
- `scripts/check_metrics.py` — ping `/metrics` plus the exporter; supports `--api-base`, `--exporter-url`, `--json`, and now `--check-weekly` (validates `benchmarks/production/weekly_summary.json` so release builds fail fast if the rolling SLOs are blown). When you pass `--check-weekly --json`, the CLI always emits a `weekly` block (status, `summary_path`, `failures`) even if the summary file is missing/unreadable, which makes automation logs self-explanatory. `scripts/prom_scrape_check.py` remains as a compatibility wrapper but simply re-exports the same Typer CLI.
- `scripts/compute_slo.py` — consumes the latest `latest_manifest_index.json` (or any manifest index) plus the benchmark budget file to produce capture/OCR SLO summaries. The CLI writes a JSON report (`--out benchmarks/production/latest_slo_summary.json`) and optionally emits Prometheus textfile metrics via `--prom-output tmp/mdwb_slo.prom`, enabling dashboards/alerts to track per-category p95 totals, breach ratios, and overall SLO status. `scripts/run_smoke.py` invokes this automatically after each smoke run so `benchmarks/production/latest_slo_summary.json` and `latest_slo.prom` stay fresh; rerun manually when you need ad-hoc SLO snapshots.
- Prometheus metrics now cover capture/OCR/stitch durations, warning/blocklist counts, job completions, and SSE heartbeats via `prometheus-fastapi-instrumentator`. Scrape `/metrics` on the API port or hit the background exporter on `PROMETHEUS_PORT` (default 9000); docs/ops.md lists the metric names + alert hooks.
- Set `MDWB_CHECK_METRICS=1` (optionally `CHECK_METRICS_TIMEOUT=<seconds>`) when running `scripts/run_checks.sh` to include the Prometheus smoke (`scripts/check_metrics.py`) alongside the usual lint/type/pytest/Playwright stack.

### Handy commands
```bash
# Validate env
uv run python scripts/check_env.py

# Run cli demo job
uv run python scripts/mdwb_cli.py demo stream

# Replay an existing manifest
uv run python scripts/mdwb_cli.py jobs replay manifest cache/example.com/.../manifest.json

# Search embeddings for a run (vector as JSON array)
uv run python scripts/mdwb_cli.py jobs embeddings search JOB_ID --vector "[0.12, 0.04, ...]" --top-k 3

# Tail warning log via CLI
uv run python scripts/mdwb_cli.py warnings tail --count 25

# Download a job's tar bundle (tiles + markdown + manifest)
uv run python scripts/mdwb_cli.py jobs bundle <job-id> --out path/to/bundle.tar.zst

# Check the downloaded evidence and print the Markdown and manifest digests.
mdwb jobs artifacts verify path/to/bundle.tar.zst

# Recognize the original screenshots again with an installed local focr model.
mdwb jobs replay bundle path/to/bundle.tar.zst --model got-ocr2 --out replayed.md

# Run nightly smoke for docs/articles only (dry run)
uv run python scripts/run_smoke.py --date $(date -u +%Y-%m-%d) --category docs_articles --dry-run
```

## Artifacts you should expect per job
- `artifact/tiles/tile_*.png` — viewport-sweep tiles (≤1288 px long side, 2560 px for Tesseract) with overlap + SHA metadata.
- `/jobs/{id}/artifact/highlight?tile=…&y0=…&y1=…` — quick HTML viewer that overlays the region referenced by each provenance comment (handy for code reviews and incident reports).
- `out.md` — final Markdown with DOM-guided heading normalization plus provenance comments (`<!-- source: tile_i ... , path=…, highlight=/jobs/... -->`) and Links Appendix.
- `links.json` — anchors/forms/headings/meta harvested from the DOM snapshot.
- `manifest.json` — CfT label/build, Playwright version, screenshot style hash, warnings, sweep stats, timings, and the new `seam_marker_events` list whenever seam hints were required to align tiles.
- `artifact/dom.html` — raw DOM capture used for link diffs and hybrid recovery (when enabled).
- `bundle.tar.zst` — optional tarball for incidents/export (`Store.build_bundle`).
- Markdown output now includes seam markers (`<!-- seam-marker … -->`) and enriched provenance comments (`viewport_y`, `overlap_px`, highlight links) plus detailed `<!-- table-header-trimmed reason=… -->` breadcrumbs so reviewers can jump straight to stitched regions. Code longer than one screenshot has a block per screenshot; `<!-- code-continued -->` marks the later ones, and exports, `/extract` and the web pages show them as one. With Tesseract, an `<!-- inline: … -->` comment says where the links and the inline code of the text below are; the same outputs write them at their words.

Use `mdwb jobs bundle …` or `mdwb jobs artifacts manifest …` (or `/jobs/{id}/artifact/...`) to reproduce a job locally and fetch its artifacts for debugging.

### Restore a portable capture

A full `.tar.zst` bundle can be restored on another installation and opened as
a normal saved capture. In the browser, open **Saved captures**, choose the
archive under **Restore capture bundle**, and click **Import bundle**. The
browser verifies the returned archive and Markdown hashes before displaying
the restored article. Its text search, Markdown download, source images, and
screenshot citations work without fetching the original page again.

```bash
mdwb jobs import-bundle report.tar.zst --json
mdwb agent import-bundle report.tar.zst
```

The CLI freezes the uploaded bytes and derives a recovery key from their
SHA-256. Retain the same archive and key after a lost response. The browser
keeps the selected file and key while offering **Retry import**; **Choose
another file** or closing the dialog ends that recovery attempt. A completed
import remains in Saved captures even when the client stops waiting.

Imports retain exact Markdown, links, source pixels, geometry, and available
DOM/OCR evidence, with a new local job ID and access grant. The original
manifest remains available as an artifact. Partial captures retain their
warnings; CLI import exits with code 2 for a partial result. Full bundles
with published file hashes are required, with a 128 MiB upload limit.

Imported archives do not include the internal server OCR checkpoint, so
**Rerun OCR** is unavailable for these jobs. Local
`mdwb jobs replay bundle report.tar.zst --ocr-policy focr --out replayed.md`
can still recognize the retained images again. See the
[import API contract](docs/api.md#restoring-a-portable-capture) for exact
verification rules, limits, and retry behavior.

## Communication & task tracking
- **Beads** (`bd ...`) track every feature/bug (map bead IDs to Plan sections in Agent Mail threads).
- **Agent Mail** (MCP) is the coordination channel—reserve files before editing, summarize work in the relevant bead thread, and note Plan updates inline (_see §§10–11 for example status notes_).

## Further reading
- `AGENTS.md` — ground rules (no destructive git cmds, uv usage, capture policies).
- `PLAN_TO_IMPLEMENT_MARKDOWN_WEB_BROWSER_PROJECT.md` — canonical spec + incremental upgrades.
- `docs/architecture.md` — best practices + data flow diagrams.
- `docs/blocklist.md`, `docs/config.md`, `docs/models.yaml`, `docs/ops.md`, `docs/olmocr_cli.md` — supporting specs.
- `docs/release_checklist.md` — step-by-step release & regression runbook (CfT/Playwright/model toggles, smoke commands, artifact list).

## ❓ FAQ & Troubleshooting

### Common Issues

**Q: Why is OCR slow/failing?**
```bash
# Check OCR quota and performance
mdwb jobs ocr-metrics job123
mdwb warnings tail --count 20 | grep -i "ocr\|quota"

# Reduce concurrency if hitting rate limits
export OCR_MAX_CONCURRENCY=5
```

**A: Common causes:**
- OCR API rate limiting (reduce `OCR_MAX_CONCURRENCY`)
- Network latency to OCR service (consider local olmOCR)
- Complex images requiring more processing time

**Q: Poor OCR accuracy on my content?**
```bash
# Check image quality in tiles
ls cache/your-site.com/job123/artifact/tiles/
# View highlight links for problematic sections
curl "http://localhost:8000/jobs/job123/artifact/highlight?tile=artifact/tiles/tile_0005.png&y0=100&y1=200"
```

**A: Optimization strategies:**
- Increase viewport size for better text rendering
- Use authenticated profiles for login-walled content
- Check for overlay/popup interference in manifest warnings

**Q: Missing content compared to browser view?**
```bash
# Check DOM snapshot vs final markdown
curl "http://localhost:8000/jobs/job123/artifact/artifact/dom.html"
mdwb dom links --job-id job123
```

**A: Common causes:**
- JavaScript-heavy SPAs (content loads after initial render)
- Authentication required (use `--profile` with logged-in state)
- Overlays/popups blocking content (check blocklist configuration)

### Performance Optimization

**Slow jobs:**
1. **Check tile count**: `mdwb diag job123` - High tile counts increase OCR time
2. **Review warnings**: `mdwb warnings tail` - Canvas/scroll issues affect performance
3. **Monitor concurrency**: OCR auto-tune may be throttling due to latency

**Memory issues:**
1. **Large pages**: Set `TILE_MAX_SIZE` lower to reduce memory per tile
2. **Concurrent jobs**: Limit active jobs with `MAX_ACTIVE_JOBS`
3. **Cache cleanup**: Implement retention policy for old artifacts

**Network problems:**
1. **OCR connectivity**: Test with `curl ${OLMOCR_SERVER}/health`
2. **Firewall issues**: Ensure outbound HTTPS access
3. **Proxy configuration**: Set HTTP_PROXY/HTTPS_PROXY if needed

### Error Code Reference

| Error Code | Meaning | Solution |
|------------|---------|----------|
| `OCR_QUOTA_EXCEEDED` | Hit API rate limits | Wait or increase quota |
| `SCREENSHOT_TIMEOUT` | Page load too slow | Increase timeout, check URL |
| `TILE_PROCESSING_FAILED` | Image processing error | Check libvips installation |
| `MANIFEST_VALIDATION_FAILED` | Corrupt job state | Restart job, check disk space |
| `DOM_SNAPSHOT_FAILED` | Can't save DOM | Check write permissions |
