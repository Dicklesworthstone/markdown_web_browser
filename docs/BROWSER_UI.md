# Markdown Web Browser UI

The **Markdown Web Browser** is a browser-like interface for viewing web pages converted to markdown. It provides a familiar browsing experience with navigation history, while displaying clean, readable markdown instead of HTML.

## Accessing the Browser

Once the server is running, navigate to:

```
http://localhost:8000/browser
```

## Features

### 🌐 Browser-Like Navigation

The interface mimics a traditional web browser with familiar controls:

- **Address Bar**: Enter any URL or search term
- **Back Button**: Navigate to previous pages (Alt+Left)
- **Forward Button**: Navigate to next pages (Alt+Right)
- **Refresh Button**: Reload the current page (Ctrl+R)
- **Navigation History**: Full browsing history with back/forward support

### 📄 Dual View Modes

Toggle between two markdown viewing modes:

1. **Rendered Markdown** - Beautiful, formatted HTML rendering using GitHub markdown styles
2. **Raw Markdown** - Syntax-highlighted source text with Prism.js

Switch views with the toolbar buttons or press **Ctrl+U**.

### 🔍 Smart URL Input

The address bar intelligently handles different input types:

- **Full URLs**: `https://example.com/article`
- **Bare domains**: `example.com` (automatically adds https://)
- **Search queries**: Any text without a URL format triggers Google search
  - Example: `markdown syntax` → searches Google

### ⌨️ Keyboard Shortcuts

| Shortcut | Action |
|----------|--------|
| `Alt+Left` | Go back |
| `Alt+Right` | Go forward |
| `Ctrl+R` | Refresh current page |
| `Ctrl+U` | Toggle raw/rendered view |
| `Ctrl+L` | Focus address bar |
| `Ctrl+F` / `Cmd+F` | Find visible text in the open, completed capture |
| `Escape` | Close Find or Contents and return focus to its toolbar button |
| `Enter` | Navigate to URL (when address bar focused) |

### 💾 Smart Caching

- Pages are cached for 1 hour after first load
- Use the refresh button to force reload and bypass cache
- Cache is stored in browser memory (cleared on page reload)

### 📊 Progress Indicators

Real-time feedback during page capture:

1. **Status Bar**: Shows current operation (loading, processing, complete)
2. **Loading Spinner**: Indicates active background processing
3. **Progress Bar**: Displays tile processing progress (e.g., "45/100 tiles")

### Stop an Active Capture

Once a submitted capture has a job ID, **Stop capture** appears beside its
progress. It sends a cancellation request to the server and keeps following the
job until its final state is known. **Stopping…** means the request has been
accepted or is in flight; capture and storage work may still be draining.

If cancellation fails, the control becomes available again and explains the
failure. If the capture finishes before cancellation takes effect, the browser
loads the completed result. Otherwise, any provisional OCR text remains visible
with an **Incomplete capture** notice. It is not added to the completed-page
cache, and HTML/PDF exports remain disabled.

Opening another page or switching accounts clears the old page's controls and
ignores late responses. Navigation alone does not request server cancellation.

### Search Saved Captures

Open the dashboard at `/` and select **Search captures** to search completed
captures belonging to the signed-in account. Search **All my captures**, or
attach a job and select **Current capture** to narrow the scope. Results show
exact excerpts from the saved Markdown, the original page URL, line numbers,
and the capture ID. **Open capture** loads that existing capture in the dashboard.

**Exact text** search works without an embedding index. **Text + similarity**
combines lexical and vector matches; **Similarity only** uses the selected embedding model. The model
picker lists the server's configured backends. The bundled `hash-bucket-v1`
model is a deterministic local text projection, with limited semantic matching;
its results should not be interpreted as a language model's understanding.

For a completed current capture, **Index current capture** explicitly rebuilds
its section embeddings from canonical Markdown with the selected model. This
replaces the capture's existing embedding index. Searching can refresh the local
source index; embedding generation remains explicit. Coverage notices identify missing, stale, incompatible, unreadable, or
oversized source data so an empty or partial result set is not mistaken for a
complete search of the collection.

Choose **Verify source** on a result to inspect its captured source tile. The
request includes the exact excerpt, character offset, and Markdown SHA-256 from
the search result. If the saved Markdown has changed, verification asks you to
search again. The dashboard checks the returned tile's SHA-256 before displaying
it. A source band is highlighted only when the server provides DOM element or
OCR line evidence; tile-level evidence is labeled without claiming an exact text location.

Changing the query, filters, current job, or account clears obsolete results and
source previews. Search results are displayed as literal text, including any
HTML examples contained in a captured page.

### Find and Navigate Within a Capture

In `/browser`, **Find in page** searches the completed capture that is already
open. Enter a word or phrase as the page shows it and optionally enable **Match case**.
Results follow source order, with line numbers and surrounding text. **Next
results** and **Previous results** page through 25 occurrences at a time; an
explicit end-of-results message distinguishes the last page. Generated source
comments and hidden link destinations are excluded, while literal code examples
remain searchable.

Choose a result to highlight its exact occurrence in Raw view, including
repeated passages and text following emoji. **Verify match** checks that
occurrence against the retained source image and can save its citation receipt.
Finding or opening a passage does not submit a new capture, alter the downloaded
Markdown, or change the selected login or recognition engine.

**Contents** lists the captured article's headings in source order, 50 per page,
with heading levels and occurrence numbers for repeated titles. Selecting a
heading jumps to and highlights it in Rendered view. If a rendered heading
cannot be matched reliably, the exact heading is highlighted in Raw view.
Fenced examples and headings inside quoted content do not become article
sections. Both Find and Contents are bound to the open Markdown revision;
changed source is refused with a message to reopen the saved capture. Navigation,
login changes and account changes cancel obsolete requests and clear the panel.

### Inspect and Export Captured Data

Open a completed capture and choose **Captured data**. The **Tables** view lists
all recognized Markdown tables by number, including those beyond the overview's
first 50 previews. Use **Previous table**, **Next table**, or enter a table number.
Rows appear 25 at a time with their original column positions, including empty
cells. The **Numbers**, **Dates**, and **Numbers and dates** views page through
every matching occurrence, including repeated values and results beyond the
overview's first 200. Values preserve the captured text; they are not inferred,
normalized, or corrected.

Expand a cell or value's **Source** details to see its source line and quotation.
**Show source text** highlights that exact occurrence in Raw view without
changing the Markdown or browsing history. **Verify screenshot** checks the
quotation against its retained source image and lets you save a citation receipt.
Formatted cells can have several source quotations because formatting or hidden
link destinations interrupt the visible text. Each quotation is verified
separately. Missing image evidence is reported by the source viewer; a text
position alone does not claim a precise screenshot location.

**Download complete JSON** and **Download complete CSV** retrieve every page of
the selected table or value filter, not just the currently displayed page.
Progress shows the number of records read. **Cancel export**, closing the
inspector, navigation, and account or saved-login changes cancel unfinished
downloads. Changed Markdown or inconsistent page totals stop the export without
saving a partial file. Browser exports are limited to 100,000 records and 32 MiB;
larger selections require the paginated API.

Both formats include the capture ID, URL, Markdown SHA-256, and any capture
completeness warnings. A complete export means every selected record in the
saved Markdown was included; the original capture can still be incomplete.
JSON preserves each cell or value's exact text and source positions. CSV flattens
table cells, keeps empty columns, and prefixes potentially executable spreadsheet
formulas with an apostrophe. Choose JSON when those literal prefixes matter to
another program. Exported table and row indexes are zero-based; the interface
shows table and row numbers starting at one.

The inspector uses the already saved capture and never starts a new capture.
Opening another page, changing saved logins, or signing out aborts outstanding
data requests and clears the inspector, including late responses from the
previous account.

### Capture and Search a Site

Choose **Site crawls** in `/browser` to capture several linked pages as one
durable operation. Enter the seed URL, the maximum number of pages (1–200),
link depth (0–2), and parallel captures (1–16). By default, links stay within
the seed hostname and its subdomains. Clear that restriction only when the
crawl should follow links to other sites. Crawls respect `robots.txt` and keep
at least 500 ms between starts on each hostname.

New crawls use the toolbar's capture mode, recognition engine, and saved login.
The selected settings are shown beside the form. Direct PDF downloads can use
saved login cookies; choose **PDF document** explicitly for a protected download
whose URL does not end in `.pdf`. PDF downloads do not run JavaScript or exchange
tokens from local storage or IndexedDB.

If the submission response is lost, **Recover submission** resends its original
operation key and settings. The form stays locked while acceptance is uncertain,
including after closing and reopening the workspace. Recovery does not admit
a second crawl. This pending request is kept in the current page's memory;
after a browser reload, use the saved crawl list to find accepted work.

The saved list contains only the current account's crawls, ten at a time.
Select one to reopen its live progress and captured pages. Closing the workspace
stops local polling while the server continues its work. **Stop crawl** requests
cancellation and follows the active captures until the server reports a terminal
state. Reaching a page limit can leave queued links; the completed status still
means that crawl has finished. Page outcomes are shown 25 at a time, with errors
beside failed pages and **Open capture** beside successful pages.

Search within the selected crawl's completed captures, with **Next results** and
**Previous results** to page through matches. Search warnings identify incomplete
coverage, including unreadable or oversized source files. An active crawl can
change between search pages; if that invalidates the cursor, the browser asks
for a fresh search instead of mixing revisions. Choosing a match opens its saved
Markdown without recapturing, verifies its revision and exact character offsets,
and highlights it in Raw view. **Verify match** opens the source screenshot and
allows downloading the citation receipt. Changing accounts or saved logins
aborts outstanding requests and clears crawl results and pending submissions.

### ⚠️ Error Handling

If a capture fails, you'll see:
- Clear error message explaining what went wrong
- **Try Again** button to retry the request
- Status bar updated with error details

## How It Works

1. **Enter URL**: Type a URL or search term in the address bar
2. **Job Submission**: Browser submits a capture job to the backend
3. **Page Capture**: Headless Chrome captures the page as tiled screenshots
4. **OCR Processing**: Screenshots are sent to OLMoCR for text extraction
5. **Markdown Generation**: Extracted text is stitched into clean markdown
6. **Display**: Markdown is rendered in your chosen view mode
7. **Caching**: Result is cached for faster subsequent visits

## Technical Details

### Architecture

```
┌─────────────────┐
│   Browser UI    │ (browser.html)
│  - Address bar  │
│  - Navigation   │
│  - View toggle  │
└────────┬────────┘
         │
    HTTP Requests
         │
┌────────▼────────┐
│  FastAPI Server │ (/jobs API)
│  - Job creation │
│  - Status poll  │
│  - Markdown API │
└────────┬────────┘
         │
    Job Queue
         │
┌────────▼────────┐
│ Capture Engine  │
│  - Playwright   │
│  - Tiling       │
│  - OCR client   │
└─────────────────┘
```

### Client-Side Libraries

- **marked.js** (v11.0.0) - Markdown to HTML rendering
- **Prism.js** (v1.29.0) - Syntax highlighting for raw markdown
- **GitHub Markdown CSS** - Styling for rendered markdown view

### Browser State Management

The browser maintains:
- **History Stack**: Array of visited URLs
- **Current Index**: Position in history (for back/forward)
- **Cache Map**: URL → { markdown, jobId, timestamp }
- **View State**: Current view mode (rendered/raw)

### API Endpoints Used

- `POST /jobs` - Submit new capture job
- `GET /jobs/{job_id}` - Poll job status and progress
- `POST /jobs/{job_id}/cancel` - Request cancellation and follow its final state
- `GET /jobs/{job_id}/preview` - Read provisional OCR text while capture is active
- `GET /jobs/{job_id}/result.md` - Fetch the finalized Markdown result
- `POST /jobs/crawl` - Admit an idempotent site crawl
- `GET /crawl` and `GET /crawl/{crawl_id}` - Reopen owned crawls and read progress
- `POST /crawl/{crawl_id}/cancel` - Stop a crawl and follow child cancellation
- `POST /jobs/search` - Search completed captures, optionally scoped to one crawl

## Comparison: Browser UI vs Dashboard UI

| Feature | Browser UI (`/browser`) | Dashboard UI (`/`) |
|---------|------------------------|-------------------|
| **Purpose** | Browse and read pages | Search saved captures and inspect jobs |
| **Navigation** | Back/forward, history | Job ID switching |
| **Views** | Rendered/Raw markdown | 7 tabs (rendered, raw, links, artifacts, etc.) |
| **Focus** | Reading experience | Job telemetry & debugging |
| **Progress** | Simple status bar | Detailed state machine, warnings, validation |
| **Saved-capture search** | Lexical search with verified reader matches | Lexical, hybrid, and vector search with verified source tiles |
| **Site crawls** | Start, reopen, stop, and search durable crawls | Capture/job inspection |
| **Target User** | End users, agents | Developers, operators |

## Use Cases

### For Humans
- Read web articles in clean markdown format
- Browse documentation without JavaScript/ads
- Archive web content as markdown
- Research with distraction-free reading

### For AI Agents
- Navigate web pages without vision models
- Extract structured content from complex layouts
- Follow links and explore websites programmatically
- Build knowledge graphs from web content

## Tips & Tricks

### Capturing Complex Pages
- Some pages with heavy JavaScript may take longer to render
- Progress bar shows tile processing in real-time
- Large pages (>100 tiles) may take several minutes

### Searching the Web from the Address Bar
- Enter natural language: `best markdown editors`
- Browser converts to: `https://www.google.com/search?q=best+markdown+editors`
- Captures and displays the search results page

To search previously captured content, use **Search captures** on the dashboard
instead of submitting a web search through the address bar.

### Managing Cache
- First visit: Full capture (slow)
- Repeat visit: Instant load from cache
- Forced refresh: Clears cache and re-captures

### Viewing Source
- Toggle to "Raw" view to see the actual markdown
- Syntax highlighting helps identify structure
- Copy raw markdown for use in other tools

## Troubleshooting

### "Job timeout" Error
- Page took >10 minutes to process
- Try a simpler URL or smaller page
- Check server logs for stuck jobs

### "Invalid or revoked API key" Error
- The hosted OCR service refused the key; run `mdwb doctor` on the server to see its answer
- Check `.env` file for `OLMOCR_API_KEY` and verify the key has sufficient quota
- Or read pages on the server itself with `MDWB_OCR_BACKEND=tesseract`

### Blank Page After Loading
- Check browser console for JavaScript errors
- Verify markdown was actually generated
- Try toggling to raw view to see if markdown exists

### Slow Performance
- First capture of any URL requires full processing
- Subsequent visits use cache
- Large pages (100+ tiles) naturally take longer
- Consider using simpler pages for testing

## Future Enhancements

Planned features:
- [ ] Bookmarks/favorites
- [x] Download markdown as .md file
- [ ] Print-friendly view
- [ ] Dark mode theme
- [ ] Reading time estimate
- [x] Table of contents with duplicate-safe heading navigation
- [x] Search saved captures and find exact occurrences in the open capture
- [ ] Export history as JSON
- [ ] Configurable cache TTL
- [ ] Offline mode with IndexedDB

## Development

To modify the browser UI:

1. **HTML**: Edit `web/browser.html`
2. **CSS**: Edit `web/browser.css`
3. **JavaScript**: Edit `web/browser.js`
4. **Reload**: Refresh browser (no server restart needed for static files)

The browser UI is completely client-side - all processing happens in the browser using vanilla JavaScript (no framework required).

## License

Same as the main project - see LICENSE file.
