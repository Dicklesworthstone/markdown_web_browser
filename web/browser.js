// Markdown Web Browser - Main logic
import { readSourceBytes, renderSafeHtml, setupAuthentication, setupProfiles, sourceHighlight, verifiedCitationTile, verifiedTile, writeInline } from './client.js';

// ============================================================================
// CONSTANTS & CONFIGURATION
// ============================================================================

const POLL_INTERVAL_MS = 1000; // Poll job status every second
const MAX_POLL_ATTEMPTS = 600; // Max 10 minutes (600 seconds)
const GOOGLE_SEARCH_URL = 'https://www.google.com/search?q=';
const READER_FIND_LIMIT = 25;
const READER_TOC_LIMIT = 50;
const DATA_PAGE_LIMIT = 25;
const DATA_EXPORT_PAGE_LIMIT = 200;
const DATA_EXPORT_MAX_BYTES = 32 * 1024 * 1024;
const DATA_EXPORT_MAX_RECORDS = 100000;
const CRAWL_LIST_LIMIT = 10;
const CRAWL_PAGE_LIMIT = 25;
const CRAWL_POLL_MS = 2000;
const CRAWL_STATES = ['pending', 'running', 'completed', 'failed', 'cancelled'];
const API_KEY_STORAGE_KEY = 'mdwb_api_key';
let apiKeyOverride = null;

// ============================================================================
// AUTH & SECURITY HELPERS
// ============================================================================

function getApiKey() {
    if (apiKeyOverride !== null) return apiKeyOverride;
    try {
        if (typeof window !== 'undefined' && window.location?.search) {
            const params = new URLSearchParams(window.location.search);
            const fromQuery = params.get('api_key');
            if (fromQuery && fromQuery.trim()) {
                setApiKey(fromQuery.trim());
                return fromQuery.trim();
            }
        }
        if (typeof localStorage !== 'undefined') {
            const stored = localStorage.getItem(API_KEY_STORAGE_KEY);
            if (stored && stored.trim()) {
                return stored.trim();
            }
        }
    } catch {
        // Ignore storage errors in restricted contexts
    }
    return '';
}

function setApiKey(apiKey) {
    const normalized = (apiKey || '').trim();
    apiKeyOverride = normalized;
    try {
        if (typeof localStorage !== 'undefined') {
            if (normalized) {
                localStorage.setItem(API_KEY_STORAGE_KEY, normalized);
            } else {
                localStorage.removeItem(API_KEY_STORAGE_KEY);
            }
        }
    } catch {
        // Ignore storage errors
    }
}

function authHeaders(extra = {}) {
    const headers = { ...extra };
    const apiKey = getApiKey();
    if (apiKey) {
        headers['X-API-Key'] = apiKey;
    }
    return headers;
}

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function sanitizeUrl(rawUrl, baseUrl = null) {
    if (!rawUrl || typeof rawUrl !== 'string') {
        return '';
    }
    // Strip ASCII control characters and surrounding whitespace
    const cleaned = rawUrl.replace(/[\u0000-\u001F\u007F]+/g, '').trim();
    if (!cleaned) {
        return '';
    }
    if (cleaned.startsWith('#')) {
        return cleaned;
    }
    // Reject dangerous schemes explicitly
    const compactSchemeCheck = cleaned.replace(/\s+/g, '').toLowerCase();
    if (
        compactSchemeCheck.startsWith('javascript:') ||
        compactSchemeCheck.startsWith('data:') ||
        compactSchemeCheck.startsWith('vbscript:') ||
        compactSchemeCheck.startsWith('file:') ||
        compactSchemeCheck.startsWith('blob:')
    ) {
        return '';
    }
    try {
        const base =
            baseUrl && /^https?:\/\//i.test(baseUrl)
                ? baseUrl
                : typeof window !== 'undefined' && window.location?.origin
                  ? window.location.origin
                  : 'https://example.com';
        const resolved = new URL(cleaned, base);
        const protocol = resolved.protocol.toLowerCase();
        if (protocol === 'http:' || protocol === 'https:' || protocol === 'mailto:') {
            return resolved.href;
        }
        return '';
    } catch {
        return '';
    }
}

function formatInlineMarkdown(text, baseUrl = null) {
    if (!text) {
        return '';
    }
    const codeSpans = [];
    const withPlaceholders = String(text).replace(/`([^`]+)`/g, (_, code) => {
        const idx = codeSpans.length;
        codeSpans.push(`<code>${escapeHtml(code)}</code>`);
        return `\u0000CODE_${idx}\u0000`;
    });

    let escaped = escapeHtml(withPlaceholders);

    // Images: ![alt](url)
    escaped = escaped.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)/g, (_, alt, rawSrc) => {
        const safeSrc = sanitizeUrl(rawSrc.replace(/&amp;/g, '&'), baseUrl);
        if (!safeSrc) {
            return alt ? `[Image: ${alt}]` : '';
        }
        return `<img src="${escapeHtml(safeSrc)}" alt="${alt}" loading="lazy">`;
    });

    // Links: [text](url)
    escaped = escaped.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)/g, (_, label, rawHref) => {
        const safeHref = sanitizeUrl(rawHref.replace(/&amp;/g, '&'), baseUrl);
        if (!safeHref) {
            return label;
        }
        return `<a href="${escapeHtml(safeHref)}" rel="noopener noreferrer">${label}</a>`;
    });

    // Bold & italic
    escaped = escaped.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    escaped = escaped.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    escaped = escaped.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    escaped = escaped.replace(/(^|[^_])_([^_\n]+)_(?!_)/g, '$1<em>$2</em>');

    return escaped.replace(/\u0000CODE_(\d+)\u0000/g, (_, idx) => codeSpans[Number(idx)] || '');
}

function parseMarkdownSafe(markdown, baseUrl = null) {
    if (!markdown || typeof markdown !== 'string') {
        return '';
    }
    // Strip HTML provenance comments (<!-- source: ... -->) from rendered output while keeping raw text safe.
    // Comments in code are content, and one of ours says that code goes on in the next screenshot.
    const cleaned = markdown.replace(/\r\n/g, '\n').replace(
        /(^[ \t]*(`{3,}|~{3,})[^\n]*\n(?:[\s\S]*?\n)??[ \t]*\2[`~]*[ \t]*$)|<!--(?! code-continued -->)[\s\S]*?-->/gm,
        (match, fenced) => fenced ?? '',
    );
    const lines = cleaned.split('\n');
    const out = [];
    let i = 0;
    let code = null; // the last code block: where it is in out, its language and lines
    let continued = false;

    while (i < lines.length) {
        const line = lines[i];

        if (line.trim() === '<!-- code-continued -->') {
            continued = true;
            i++;
            continue;
        }

        // Fenced code blocks, also inside a list
        const fenceMatch = line.match(/^(\s*)(`{3,}(?=[^`]*$)|~{3,})\s*(\S*)/);
        if (fenceMatch) {
            const [, indent, fence, language] = fenceMatch;
            const closing = new RegExp(`^\\s*${fence}${fence[0]}*\\s*$`);
            const margin = new RegExp(`^\\s{0,${indent.length}}`);
            const codeLines = [];
            i++;
            while (i < lines.length && !closing.test(lines[i])) {
                codeLines.push(escapeHtml(lines[i].replace(margin, '')));
                i++;
            }
            if (i < lines.length) {
                i++; // consume closing fence
            }
            if (continued && code) {
                code.lines = code.lines.concat(codeLines);
            } else {
                code = { place: out.length, language, lines: codeLines };
            }
            const lang = code.language ? ` class="language-${escapeHtml(code.language)}"` : '';
            out[code.place] = `<pre><code${lang}>${code.lines.join('\n')}</code></pre>`;
            continued = false;
            continue;
        }

        // Blank line
        if (!line.trim()) {
            i++;
            continue;
        }

        // Horizontal rule
        if (/^(?:---|\*\*\*|___)\s*$/.test(line.trim())) {
            out.push('<hr>');
            i++;
            continue;
        }

        // ATX Headings (# .. ######)
        const headingMatch = line.match(/^(#{1,6})\s+(.+?)\s*$/);
        if (headingMatch) {
            const level = headingMatch[1].length;
            out.push(`<h${level}>${formatInlineMarkdown(headingMatch[2], baseUrl)}</h${level}>`);
            i++;
            continue;
        }

        // Blockquotes
        if (/^>\s?/.test(line)) {
            const quoteLines = [];
            while (i < lines.length && /^>\s?/.test(lines[i])) {
                quoteLines.push(formatInlineMarkdown(lines[i].replace(/^>\s?/, ''), baseUrl));
                i++;
            }
            out.push(`<blockquote><p>${quoteLines.join('<br>')}</p></blockquote>`);
            continue;
        }

        // GFM Tables
        if (
            line.includes('|') &&
            i + 1 < lines.length &&
            /^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$/.test(lines[i + 1])
        ) {
            const parseCells = (rowText) =>
                rowText
                    .trim()
                    .replace(/^\||\|$/g, '')
                    .split('|')
                    .map((cell) => formatInlineMarkdown(cell.trim(), baseUrl));
            const headers = parseCells(line);
            i += 2; // skip header + separator
            const bodyRows = [];
            while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
                bodyRows.push(parseCells(lines[i]));
                i++;
            }
            const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`;
            const tbody = bodyRows.length
                ? `<tbody>${bodyRows
                      .map((row) => `<tr>${row.map((c) => `<td>${c}</td>`).join('')}</tr>`)
                      .join('')}</tbody>`
                : '';
            out.push(`<table>${thead}${tbody}</table>`);
            continue;
        }

        // Unordered list
        if (/^\s*[-*+]\s+/.test(line)) {
            const items = [];
            while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
                items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*[-*+]\s+/, ''), baseUrl)}</li>`);
                i++;
            }
            out.push(`<ul>${items.join('')}</ul>`);
            continue;
        }

        // Ordered list
        if (/^\s*\d+\.\s+/.test(line)) {
            const items = [];
            while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
                items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ''), baseUrl)}</li>`);
                i++;
            }
            out.push(`<ol start="${parseInt(line, 10)}">${items.join('')}</ol>`);
            continue;
        }

        // Paragraph. It takes its first line in any case, or the loop would never end.
        const paraLines = [];
        do {
            paraLines.push(formatInlineMarkdown(lines[i], baseUrl));
            i++;
        } while (
            i < lines.length &&
            lines[i].trim() &&
            !/^(#{1,6}\s+|\s*(?:```|~~~)|<!-- code-continued|>\s?|(?:\s*[-*+]\s+)|(?:\s*\d+\.\s+)|(?:---|\*\*\*|___)\s*$)/.test(lines[i])
        );
        out.push(`<p>${paraLines.join('<br>')}</p>`);
    }

    return out.join('\n');
}

function highlightMarkdownSafe(markdown) {
    const lines = String(markdown ?? '').replace(/\r\n/g, '\n').split('\n');
    return lines
        .map((line) => {
            const escaped = escapeHtml(line);
            if (/^&lt;!--[\s\S]*--&gt;$/.test(escaped.trim())) {
                return `<span class="token comment">${escaped}</span>`;
            }
            if (/^#{1,6}\s+/.test(escaped)) {
                return `<span class="token title important">${escaped}</span>`;
            }
            if (/^&gt;\s?/.test(escaped)) {
                return `<span class="token blockquote">${escaped}</span>`;
            }
            if (/^```/.test(escaped)) {
                return `<span class="token code keyword">${escaped}</span>`;
            }
            return escaped
                .replace(/(`[^`]+`)/g, '<span class="token code">$1</span>')
                .replace(/(\[[^\]]+\]\([^)]+\))/g, '<span class="token url">$1</span>');
        })
        .join('\n');
}

// ============================================================================
// STATE MANAGEMENT
// ============================================================================

class BrowserState {
    constructor() {
        this.history = [];
        this.currentIndex = -1;
        this.cache = new Map(); // Live captures only. Saved results are addressed by job ID.
        this.currentView = 'rendered'; // 'rendered' or 'raw'
        this.currentJobId = null;
        this.currentMarkdown = null;
        this.currentPreview = null;
        this.currentUrl = null;
        this.captureActive = false;
        this.cancelRequested = false;
        this.pendingCapture = null;
    }

    canGoBack() {
        return this.currentIndex > 0;
    }

    canGoForward() {
        return this.currentIndex < this.history.length - 1;
    }

    goBack() {
        if (this.canGoBack()) {
            this.currentIndex--;
            return this.history[this.currentIndex];
        }
        return null;
    }

    goForward() {
        if (this.canGoForward()) {
            this.currentIndex++;
            return this.history[this.currentIndex];
        }
        return null;
    }

    pushEntry(entry) {
        // Remove any forward history when navigating to new URL
        this.history = this.history.slice(0, this.currentIndex + 1);
        this.history.push(entry);
        this.currentIndex = this.history.length - 1;
    }

    getCached(url, mode = 'screenshot', ocrPolicy = '') {
        const key = JSON.stringify([mode, ocrPolicy, url]);
        const cached = this.cache.get(key);
        if (!cached) return null;

        // Optional: Implement cache expiration (e.g., 1 hour)
        const age = Date.now() - cached.timestamp;
        const MAX_CACHE_AGE = 60 * 60 * 1000; // 1 hour
        if (age > MAX_CACHE_AGE) {
            this.cache.delete(key);
            return null;
        }

        return cached;
    }

    setCached(url, markdown, jobId, mode = 'screenshot', ocrPolicy = '') {
        this.cache.set(JSON.stringify([mode, ocrPolicy, url]), {
            markdown,
            jobId,
            timestamp: Date.now()
        });
    }
}

const state = new BrowserState();
let navigationController = null;
let exportController = null;
let previewExport = null;
let savedController = null;
let comparisonController = null;
let sourceController = null;
let sourceObjectUrl = null;
let readerController = null;
let readerPage = null;
let readerHit = null;
let dataSession = null;
let dataPage = null;
let dataPageController = null;
let dataExportController = null;
let crawlListController = null;
let crawlStatusController = null;
let crawlSubmitController = null;
let crawlCancelController = null;
let crawlResumeController = null;
let crawlSearchController = null;
let crawlExportController = null;
let crawlPollTimer = null;
let bundleImportController = null;
let bundleImportOperation = null;
const crawlState = {
    admission: null, resumeAdmission: null, selectedId: null, snapshot: null,
    listOffset: 0, pageOffset: 0, pageSignature: '', view: 0,
};

class CaptureStoppedError extends Error {}

// ============================================================================
// DOM ELEMENTS
// ============================================================================

const elements = {
    // Navigation
    backBtn: null,
    forwardBtn: null,
    refreshBtn: null,
    urlInput: null,
    goBtn: null,
    stopCaptureBtn: null,
    captureControlStatus: null,
    profileSelect: null,
    captureMode: null,
    ocrPolicy: null,
    savedDialog: null,
    reprocessBtn: null,
    reprocessDialog: null,
    savedForm: null,
    savedStatus: null,
    savedResults: null,
    savedPrevious: null,
    savedNext: null,
    crawlDialog: null,
    compareDialog: null,
    sourceDialog: null,
    sourceBtn: null,
    citeBtn: null,
    readerFind: null,
    readerToc: null,
    readerPanel: null,
    readerForm: null,
    readerQuery: null,
    readerCase: null,
    readerStatus: null,
    readerResults: null,
    readerPrevious: null,
    readerNext: null,
    dataDialog: null,
    dataOpen: null,

    // View toggle
    renderedBtn: null,
    rawBtn: null,
    downloadMdBtn: null,
    previewHtmlBtn: null,
    exportPdfBtn: null,
    exportPreview: null,
    exportPreviewFrame: null,
    downloadHtmlBtn: null,
    closeExportBtn: null,

    // Status
    statusBar: null,
    statusText: null,
    loadingSpinner: null,
    loadingMessage: null,
    progressContainer: null,
    progressFill: null,
    progressText: null,

    // Content
    renderedView: null,
    rawView: null,
    errorView: null,
    renderedContent: null,
    rawContent: null,
    errorTitle: null,
    errorMessage: null,
    retryBtn: null
};

// ============================================================================
// INITIALIZATION
// ============================================================================

function init() {
    // Pick up an API key from the query string or localStorage on startup.
    getApiKey();

    // Parse Markdown, then sanitize the final HTML at the rendering boundary.
    if (typeof marked !== 'undefined') {
        marked.setOptions({
            breaks: true,
            gfm: true
        });
        marked.use({
            walkTokens(token) {
                if (token.type === 'html') {
                    token.type = 'text';
                    token.raw = token.text;
                }
                if ((token.type === 'link' || token.type === 'image') && token.href) {
                    const safeHref = sanitizeUrl(token.href, state.currentUrl);
                    // As an image, "#" would load this page once more.
                    token.href = safeHref || (token.type === 'image' ? '' : '#');
                }
            }
        });
    }

    // Get all DOM elements
    elements.backBtn = document.getElementById('back-btn');
    elements.forwardBtn = document.getElementById('forward-btn');
    elements.refreshBtn = document.getElementById('refresh-btn');
    elements.urlInput = document.getElementById('url-input');
    elements.goBtn = document.getElementById('go-btn');
    elements.stopCaptureBtn = document.getElementById('stop-capture-btn');
    elements.captureControlStatus = document.getElementById('capture-control-status');
    elements.profileSelect = document.getElementById('profile');
    elements.captureMode = document.getElementById('capture-mode');
    elements.ocrPolicy = document.getElementById('ocr-policy');
    elements.savedDialog = document.getElementById('saved-captures');
    elements.savedForm = document.getElementById('saved-search');
    elements.reprocessBtn = document.getElementById('reprocess-btn');
    elements.reprocessDialog = document.getElementById('reprocess-dialog');
    elements.savedStatus = document.getElementById('saved-status');
    elements.savedResults = document.getElementById('saved-results');
    elements.savedPrevious = document.getElementById('saved-previous');
    elements.savedNext = document.getElementById('saved-next');
    elements.crawlDialog = document.getElementById('crawl-workspace');
    elements.compareDialog = document.getElementById('compare-captures');
    elements.sourceDialog = document.getElementById('source-preview');
    elements.sourceBtn = document.getElementById('source-open');
    elements.citeBtn = document.getElementById('cite-selection');
    elements.readerFind = document.getElementById('reader-find');
    elements.readerToc = document.getElementById('reader-toc');
    elements.readerPanel = document.getElementById('reader-panel');
    elements.readerForm = document.getElementById('reader-search');
    elements.readerQuery = document.getElementById('reader-query');
    elements.readerCase = document.getElementById('reader-case');
    elements.readerStatus = document.getElementById('reader-status');
    elements.readerResults = document.getElementById('reader-results');
    elements.readerPrevious = document.getElementById('reader-previous');
    elements.readerNext = document.getElementById('reader-next');
    elements.dataDialog = document.getElementById('data-inspector');
    elements.dataOpen = document.getElementById('data-open');

    elements.renderedBtn = document.getElementById('rendered-btn');
    elements.rawBtn = document.getElementById('raw-btn');
    elements.downloadMdBtn = document.getElementById('download-md-btn');
    elements.previewHtmlBtn = document.getElementById('preview-html-btn');
    elements.exportPdfBtn = document.getElementById('export-pdf-btn');
    elements.exportPreview = document.getElementById('export-preview');
    elements.exportPreviewFrame = document.getElementById('export-preview-frame');
    elements.downloadHtmlBtn = document.getElementById('download-html-btn');
    elements.closeExportBtn = document.getElementById('close-export-btn');

    elements.statusBar = document.getElementById('status-bar');
    elements.statusText = document.getElementById('status-text');
    elements.loadingSpinner = document.getElementById('loading-spinner');
    elements.loadingMessage = document.getElementById('loading-message');
    elements.progressContainer = document.getElementById('progress-container');
    elements.progressFill = document.getElementById('progress-fill');
    elements.progressText = document.getElementById('progress-text');

    elements.renderedView = document.getElementById('rendered-view');
    elements.rawView = document.getElementById('raw-view');
    elements.errorView = document.getElementById('error-view');
    elements.renderedContent = document.getElementById('rendered-content');
    elements.rawContent = document.getElementById('raw-content');
    elements.errorTitle = document.getElementById('error-title');
    elements.errorMessage = document.getElementById('error-message');
    elements.retryBtn = document.getElementById('retry-btn');

    // Attach event listeners
    attachEventListeners();

    // Set initial state
    updateNavigationButtons();
    setStatus('Ready');
    const profiles = setupProfiles({
        select: elements.profileSelect,
        host: document.querySelector('[data-profile-manager]'),
        headers: authHeaders,
        onChange: () => {
            clearCaptureDisplay();
            setStatus('Saved login changed. Load a page to continue.');
        },
    });
    setupAuthentication(() => {
        apiKeyOverride = '';
        profiles.reset();
        state.history = [];
        state.currentIndex = -1;
        state.currentUrl = null;
        elements.urlInput.value = '';
        elements.captureMode.value = 'screenshot';
        elements.ocrPolicy.value = '';
        updateNavigationButtons();
        clearCaptureDisplay();
        setStatus('Access changed. Load a page to continue.');
    }).catch(error => showError('Access settings unavailable', error.message));
}

function clearCaptureDisplay() {
    navigationController?.abort();
    closeDataInspector();
    resetCrawls();
    closeReader();
    readerHit = null;
    elements.readerQuery.value = '';
    elements.readerCase.checked = false;
    closeReprocess();
    closeSavedCaptures();
    resetCaptureControls();
    state.cache.clear();
    state.currentJobId = null;
    state.currentMarkdown = null;
    state.currentPreview = null;
    state.pendingCapture = null;
    clearExports();
    elements.renderedContent.textContent = '';
    elements.rawContent.textContent = '';
    elements.errorTitle.textContent = '';
    elements.errorMessage.textContent = '';
    hideError();
    setLoading(false);
}

function attachEventListeners() {
    // Navigation buttons
    elements.backBtn.addEventListener('click', handleBack);
    elements.forwardBtn.addEventListener('click', handleForward);
    elements.refreshBtn.addEventListener('click', handleRefresh);
    elements.goBtn.addEventListener('click', handleGo);
    elements.stopCaptureBtn?.addEventListener('click', handleStopCapture);
    document.getElementById('saved-btn').addEventListener('click', () => {
        document.getElementById('saved-compare-note').textContent = state.currentMarkdown !== null
            ? 'Compare any other capture with the open page.' : '';
        elements.savedDialog.showModal();
        listSavedCaptures();
    });
    document.getElementById('crawl-btn').addEventListener('click', openCrawls);
    crawlElement('close').addEventListener('click', closeCrawls);
    elements.crawlDialog.addEventListener('close', closeCrawls);
    crawlElement('create').addEventListener('submit', submitCrawl);
    crawlElement('recover').addEventListener('click', submitCrawl);
    crawlElement('list-refresh').addEventListener('click', () => listCrawls(crawlState.listOffset));
    crawlElement('refresh').addEventListener('click', () => openCrawl(crawlState.selectedId));
    crawlElement('cancel').addEventListener('click', cancelCrawl);
    crawlElement('resume-form').addEventListener('submit', resumeCrawl);
    crawlElement('export').addEventListener('click', exportCrawl);
    crawlElement('export-cancel').addEventListener('click', () => {
        stopCrawlExport();
        crawlElement('export-status').textContent = 'Download cancelled. The saved crawl is unchanged.';
        updateCrawlControls();
    });
    crawlElement('search').addEventListener('submit', event => {
        event.preventDefault();
        searchCrawl();
    });
    crawlElement('query').addEventListener('input', clearCrawlSearch);
    elements.reprocessBtn?.addEventListener('click', openReprocess);
    document.getElementById('reprocess-form')?.addEventListener('submit', startReprocess);
    document.getElementById('reprocess-cancel')?.addEventListener('click', closeReprocess);
    document.getElementById('saved-close').addEventListener('click', closeSavedCaptures);
    document.getElementById('bundle-import').addEventListener('submit', importSavedBundle);
    document.getElementById('bundle-import-reset').addEventListener('click', () => {
        const pending = bundleImportOperation !== null;
        resetBundleImport(true);
        if (pending) document.getElementById('bundle-import-status').textContent =
            'Stopped waiting. Any completed import remains in Saved captures.';
    });
    document.getElementById('bundle-import-file').addEventListener('change', () => resetBundleImport(false));
    document.getElementById('compare-close').addEventListener('click', closeComparison);
    document.getElementById('source-close').addEventListener('click', closeSource);
    elements.sourceBtn?.addEventListener('click', openSourceGallery);
    elements.citeBtn?.addEventListener('mousedown', event => event.preventDefault());
    elements.citeBtn?.addEventListener('click', verifySelectedText);
    elements.readerFind.addEventListener('click', () => openReader('find'));
    elements.readerToc.addEventListener('click', () => openReader('toc'));
    elements.dataOpen?.addEventListener('click', openDataInspector);
    elements.dataDialog?.addEventListener('close', closeDataInspector);
    dataElement('close')?.addEventListener('click', closeDataInspector);
    dataElement('kind')?.addEventListener('change', () => loadDataPage());
    dataElement('table-controls')?.addEventListener('submit', event => {
        event.preventDefault();
        loadDataPage();
    });
    dataElement('table-previous')?.addEventListener('click', () => changeDataTable(-1));
    dataElement('table-next')?.addEventListener('click', () => changeDataTable(1));
    dataElement('json')?.addEventListener('click', () => exportCapturedData('json'));
    dataElement('csv')?.addEventListener('click', () => exportCapturedData('csv'));
    dataElement('export-cancel')?.addEventListener('click', () => cancelDataExport(true));
    document.getElementById('reader-close').addEventListener('click', () => closeReader(true));
    elements.readerForm.addEventListener('submit', event => {
        event.preventDefault();
        findInPage();
    });
    elements.readerQuery.addEventListener('input', invalidateReaderQuery);
    elements.readerCase.addEventListener('change', invalidateReaderQuery);
    document.addEventListener('selectionchange', updateCitationControl);
    elements.compareDialog.addEventListener('close', () => {
        if (!elements.compareDialog.open) closeComparison();
    });
    elements.sourceDialog.addEventListener('close', () => {
        if (!elements.sourceDialog.open) closeSource();
    });
    elements.savedDialog.addEventListener('close', () => {
        if (!elements.savedDialog.open) closeSavedCaptures();
    });
    elements.savedForm.addEventListener('submit', event => {
        event.preventDefault();
        listSavedCaptures();
    });

    // URL input
    elements.urlInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            handleGo();
        }
    });

    // View toggle
    elements.renderedBtn.addEventListener('click', () => switchView('rendered'));
    elements.rawBtn.addEventListener('click', () => switchView('raw'));
    elements.downloadMdBtn.addEventListener('click', () => {
        if (!state.currentJobId || state.currentMarkdown === null) return;
        const blob = new Blob([state.currentMarkdown], { type: 'text/markdown;charset=utf-8' });
        downloadDocument(blob, state.currentJobId, 'md');
    });
    elements.previewHtmlBtn?.addEventListener('click', () => exportCapture('html'));
    elements.exportPdfBtn?.addEventListener('click', () => exportCapture('pdf'));
    elements.closeExportBtn?.addEventListener('click', closeExportPreview);
    elements.exportPreview?.addEventListener('close', () => {
        previewExport = null;
        if (elements.exportPreviewFrame) elements.exportPreviewFrame.srcdoc = '';
    });
    elements.downloadHtmlBtn?.addEventListener('click', () => {
        if (previewExport) downloadDocument(previewExport.blob, previewExport.jobId, 'html');
    });

    // Retry button
    elements.retryBtn.addEventListener('click', handleRetry);

    // Intercept link clicks inside rendered Markdown so navigation stays inside the browser UI
    elements.renderedContent.addEventListener('click', (e) => {
        const anchor = e.target.closest?.('a[href]');
        if (!anchor) {
            return;
        }
        const rawHref = anchor.getAttribute('href') || '';
        if (rawHref.startsWith('#')) {
            return;
        }
        const safeHref = sanitizeUrl(rawHref, state.currentUrl);
        if (!safeHref) {
            e.preventDefault();
            return;
        }
        if (/^https?:\/\//i.test(safeHref)) {
            e.preventDefault();
            loadUrl(safeHref);
        }
    });

    // Keyboard shortcuts
    document.addEventListener('keydown', handleKeyboardShortcuts);
}

// ============================================================================
// NAVIGATION HANDLERS
// ============================================================================

function closeSavedCaptures() {
    closeComparison();
    resetBundleImport(true);
    if (elements.savedDialog.open) elements.savedDialog.close();
    savedController?.abort();
    savedController = null;
    elements.savedForm.reset?.();
    elements.savedResults.textContent = '';
    elements.savedStatus.textContent = '';
    elements.savedPrevious.onclick = elements.savedNext.onclick = null;
}

function resetBundleImport(clearFile) {
    bundleImportController?.abort();
    bundleImportController = null;
    bundleImportOperation = null;
    const file = document.getElementById('bundle-import-file');
    if (clearFile) file.value = '';
    file.disabled = false;
    document.getElementById('bundle-import-submit').disabled = false;
    document.getElementById('bundle-import-submit').textContent = 'Import bundle';
    document.getElementById('bundle-import-reset').hidden = true;
    document.getElementById('bundle-import-status').textContent = '';
}

async function importSavedBundle(event) {
    event.preventDefault();
    if (bundleImportController) return;
    const fileInput = document.getElementById('bundle-import-file');
    const button = document.getElementById('bundle-import-submit');
    const reset = document.getElementById('bundle-import-reset');
    const status = document.getElementById('bundle-import-status');
    const file = bundleImportOperation?.file || fileInput.files?.[0];
    if (!file || !Number.isSafeInteger(file.size) || file.size <= 0 || file.size > 128 * 1024 * 1024) {
        status.textContent = 'Choose a nonempty full capture bundle of at most 128 MiB.';
        return;
    }
    bundleImportOperation ??= { file, key: newOperation({}).key, digest: null };
    const operation = bundleImportOperation;
    const controller = new AbortController();
    bundleImportController = controller;
    const { signal } = controller;
    fileInput.disabled = button.disabled = true;
    reset.hidden = false;
    reset.textContent = 'Stop waiting';
    status.textContent = 'Checking the archive and restoring its saved evidence…';
    try {
        operation.digest ??= await exportDigest(await operation.file.arrayBuffer());
        signal.throwIfAborted();
        const response = await fetch('/jobs/import', {
            method: 'POST',
            headers: authHeaders({ 'Content-Type': 'application/zstd', 'Idempotency-Key': operation.key }),
            body: operation.file, credentials: 'same-origin', redirect: 'error', cache: 'no-store', signal,
        });
        const receipt = await response.json();
        signal.throwIfAborted();
        if (!response.ok) {
            const message = response.status === 401 ? 'Sign in to import a capture bundle.'
                : receipt.detail?.message || (typeof receipt.detail === 'string' ? receipt.detail : `HTTP ${response.status}`);
            const error = new Error(message);
            error.refused = response.status < 500;
            throw error;
        }
        const hashes = ['bundle_sha256', 'source_manifest_sha256', 'markdown_sha256'];
        if (receipt.schema !== 'mdwb.bundle-import.v1' || receipt.state !== 'DONE' ||
            typeof receipt.job_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(receipt.job_id) ||
            typeof receipt.url !== 'string' || !hashes.every(key =>
                typeof receipt[key] === 'string' && /^[a-f0-9]{64}$/.test(receipt[key])) ||
            receipt.bundle_sha256 !== operation.digest || typeof receipt.reused !== 'boolean' ||
            ![200, 201].includes(response.status) || receipt.reused !== (response.status === 200) ||
            !Number.isSafeInteger(receipt.restored_files) || receipt.restored_files < 1 ||
            !Number.isSafeInteger(receipt.tiles_verified) || receipt.tiles_verified < 0 ||
            typeof receipt.partial !== 'boolean' || !Array.isArray(receipt.warnings) ||
            receipt.warnings.some(warning => typeof warning !== 'string') ||
            typeof receipt.imported_at !== 'string' || !Number.isFinite(Date.parse(receipt.imported_at))) {
            throw new Error('The API returned an invalid import receipt. Retry to recover the same import.');
        }
        crawlUrl(receipt.url);
        signal.throwIfAborted();
        closeSavedCaptures();
        await loadUrl(receipt.url, { savedJobId: receipt.job_id, markdownSha256: receipt.markdown_sha256 });
        if (state.currentJobId === receipt.job_id && state.currentMarkdown !== null) {
            const detail = receipt.warnings.length ? ` · ${receipt.warnings.join(' · ')}` : '';
            setStatus(`${receipt.reused ? 'Recovered' : 'Imported'} saved capture ${receipt.job_id}${detail}`);
        }
    } catch (error) {
        if (!signal.aborted && bundleImportOperation === operation) {
            status.textContent = error.message + (error.refused ? '' :
                ' The import may have completed. Retry this same file to recover it.');
            button.textContent = 'Retry import';
        }
    } finally {
        if (bundleImportController === controller) {
            bundleImportController = null;
            button.disabled = false;
            reset.textContent = 'Choose another file';
        }
    }
}

function savedCaptureRow(job, canCompare = true) {
    const row = document.createElement('li');
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'saved-open';
    button.textContent = job.url;
    const detail = document.createElement('small');
    const date = job.finished_at || job.created_at;
    detail.textContent = [
        date && new Date(date).toLocaleString(), job.id,
        job.hit && `Line ${job.hit.line_number}`,
        job.cache_hit && 'Cache hit', ...(job.tags || []),
    ].filter(Boolean).join(' · ');
    button.append(detail);
    if (job.hit) {
        const excerpt = textNode('span', job.hit.quote);
        excerpt.className = 'saved-excerpt';
        button.append(excerpt);
    }
    button.addEventListener('click', () => {
        closeSavedCaptures();
        loadUrl(job.url, { savedJobId: job.id, hit: job.hit });
    });
    row.append(button);
    if (canCompare && state.currentMarkdown !== null && job.id !== state.currentJobId) {
        const compare = textNode('button', 'Compare');
        compare.type = 'button';
        compare.className = 'export-btn';
        compare.setAttribute('aria-label', `Compare ${job.id} with the open capture`);
        compare.addEventListener('click', () => compareCaptures(job.id));
        row.append(compare);
    }
    return row;
}

async function listSavedCaptures(offset = 0, filters = new FormData(elements.savedForm), cursors = []) {
    const limit = 10;
    const params = new URLSearchParams({ state: 'DONE', limit, offset });
    for (const [name, value] of filters) {
        if (value.trim()) params.set(name, value.trim());
    }
    savedController?.abort();
    savedController = new AbortController();
    const { signal } = savedController;
    const { savedResults, savedStatus, savedPrevious, savedNext } = elements;
    savedResults.replaceChildren();
    savedPrevious.disabled = savedNext.disabled = true;
    savedStatus.textContent = 'Finding saved captures…';
    try {
        if (params.has('query')) {
            // Keep private queries out of history and URL logs. A page cursor
            // belongs to the submitted filters, even while the form is edited.
            const request = {
                ...Object.fromEntries(params), limit, mode: 'lexical', distinct_revisions: true,
                cursor: cursors.at(-1),
            };
            delete request.offset;
            const response = await fetch('/jobs/search', {
                method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }),
                body: JSON.stringify(request), signal, cache: 'no-store', redirect: 'error',
            });
            if (response.status === 409) throw new Error('Saved captures changed. Search again for current matches.');
            if (response.status === 401) throw new Error('Sign in to search saved captures.');
            if (!response.ok) throw new Error(`Could not search captures (HTTP ${response.status}).`);
            const page = await response.json();
            signal.throwIfAborted();
            savedResults.replaceChildren(...page.matches.map(hit => savedCaptureRow({
                id: hit.job_id, url: hit.url, hit,
            })));
            savedResults.scrollTop = 0;
            const end = offset + page.matches.length;
            const summary = page.matches.length ? `Matches ${offset + 1}–${end}` : 'No matching captures';
            savedStatus.textContent = [
                summary, `${page.total_scanned} scanned`,
                page.unreadable && `${page.unreadable} unreadable`,
                page.rank_window_exhausted && 'Refine your search for more results',
            ].filter(Boolean).join(' · ');
            savedPrevious.disabled = !cursors.length;
            savedNext.disabled = !page.next_cursor;
            savedPrevious.onclick = () => listSavedCaptures(Math.max(0, offset - limit), filters, cursors.slice(0, -1));
            savedNext.onclick = () => listSavedCaptures(end, filters, [...cursors, page.next_cursor]);
            return;
        }
        const response = await fetch(`/jobs?${params}`, { headers: authHeaders(), signal, cache: 'no-store' });
        if (response.status === 401) throw new Error('Sign in to find your saved captures.');
        if (!response.ok) throw new Error(`Could not list captures (HTTP ${response.status}).`);
        const { items, total } = await response.json();
        signal.throwIfAborted();
        const end = offset + items.length;
        savedResults.replaceChildren(...items.map(job => savedCaptureRow(job)));
        savedResults.scrollTop = 0;
        savedStatus.textContent = items.length ? `${offset + 1}–${end} of ${total}` : 'No completed captures found.';
        savedPrevious.disabled = offset === 0;
        savedNext.disabled = end >= total || !items.length;
        savedPrevious.onclick = () => listSavedCaptures(Math.max(0, offset - limit), filters);
        savedNext.onclick = () => listSavedCaptures(end, filters);
    } catch (error) {
        if (!signal.aborted) savedStatus.textContent = error.message;
    }
}

// Crawl observation has its own lifetime. Reading a child never submits it again,
// and closing the workspace stops polling without cancelling server-side work.
function crawlElement(name) {
    return document.getElementById(`crawl-${name}`);
}

function crawlActive(snapshot) {
    return ['pending', 'running'].includes(snapshot?.status);
}

function stopCrawlObservation() {
    crawlStatusController?.abort();
    crawlStatusController = null;
    clearTimeout(crawlPollTimer);
    crawlPollTimer = null;
}

function updateCrawlControls() {
    const pending = crawlState.admission !== null;
    crawlElement('options').disabled = pending || crawlSubmitController !== null;
    crawlElement('recover').hidden = !pending;
    crawlElement('recover').disabled = crawlSubmitController !== null;
    crawlElement('cancel').disabled = !crawlActive(crawlState.snapshot) ||
        crawlState.snapshot.cancel_requested || crawlCancelController !== null;
    crawlElement('cancel').textContent = crawlCancelController ||
        (crawlActive(crawlState.snapshot) && crawlState.snapshot.cancel_requested)
        ? 'Stopping crawl…' : 'Stop crawl';
    crawlElement('search-run').disabled = !crawlState.snapshot || crawlSearchController !== null;
    crawlElement('export').disabled = !crawlState.snapshot || crawlActive(crawlState.snapshot) || crawlExportController !== null;
    crawlElement('export-cancel').hidden = crawlExportController === null;
    const resumePending = crawlState.resumeAdmission !== null;
    const resumeAvailable = crawlState.snapshot && !crawlActive(crawlState.snapshot) &&
        (crawlState.snapshot.status !== 'completed' || crawlState.snapshot.pending > 0 || crawlState.snapshot.failed > 0);
    crawlElement('resume').disabled = crawlResumeController !== null || (!resumePending && !resumeAvailable);
    crawlElement('resume').textContent = crawlResumeController ? 'Continuing crawl…'
        : resumePending ? 'Recover continuation' : 'Continue unfinished pages';
    crawlElement('resume-limit').disabled = resumePending || crawlResumeController !== null || !resumeAvailable;
    const payload = crawlState.admission?.payload;
    const label = (control, value) => Array.from(control.options || []).find(option => option.value === value)?.textContent || value;
    const mode = payload?.capture_mode || (payload ? 'screenshot' : elements.captureMode.value);
    const policy = payload ? (payload.ocr_policy || '') : elements.ocrPolicy.value;
    const profile = payload ? payload.profile_id : elements.profileSelect.value;
    crawlElement('settings').textContent = [
        label(elements.captureMode, mode), label(elements.ocrPolicy, policy) || 'Server default OCR',
        profile ? `Saved login: ${profile}` : 'No saved login',
    ].filter(Boolean).join(' · ');
}

function clearCrawlSearch() {
    crawlSearchController?.abort();
    crawlSearchController = null;
    crawlElement('search-results').replaceChildren();
    crawlElement('search-status').textContent = '';
    for (const name of ['search-previous', 'search-next']) {
        crawlElement(name).disabled = true;
        crawlElement(name).onclick = null;
    }
    updateCrawlControls();
}

function closeCrawls() {
    stopCrawlObservation();
    crawlListController?.abort();
    crawlListController = null;
    if (crawlSubmitController && crawlState.admission) {
        crawlElement('start-status').textContent = 'Submission interrupted. Recover it with the original settings and operation key.';
    }
    crawlSubmitController?.abort();
    crawlSubmitController = null;
    crawlCancelController?.abort();
    crawlCancelController = null;
    clearCrawlSearch();
    if (crawlResumeController && crawlState.resumeAdmission) {
        crawlElement('resume-status').textContent = 'Continuation interrupted. Recover continuation to reuse the same request.';
    }
    crawlResumeController?.abort();
    crawlResumeController = null;
    stopCrawlExport();
    crawlState.view++;
    if (elements.crawlDialog.open) elements.crawlDialog.close();
    updateCrawlControls();
}

function resetCrawls() {
    closeCrawls();
    Object.assign(crawlState, {
        admission: null, resumeAdmission: null, selectedId: null, snapshot: null,
        listOffset: 0, pageOffset: 0, pageSignature: '',
    });
    crawlElement('detail').hidden = true;
    for (const name of ['list', 'pages', 'search-results']) crawlElement(name).replaceChildren();
    for (const name of ['start-status', 'list-status', 'selected', 'identity', 'status', 'counts', 'pages-status', 'search-status', 'export-status', 'resume-status']) {
        crawlElement(name).textContent = '';
    }
    for (const name of ['list-previous', 'list-next', 'pages-previous', 'pages-next']) {
        crawlElement(name).disabled = true;
        crawlElement(name).onclick = null;
    }
    crawlElement('url').value = '';
    crawlElement('query').value = '';
    crawlElement('limit').value = '10';
    crawlElement('depth').value = '1';
    crawlElement('parallel').value = '1';
    crawlElement('same-site').checked = true;
    updateCrawlControls();
    crawlElement('settings').textContent = '';
}

function openCrawls() {
    if (!crawlElement('url').value && /^https?:\/\//i.test(state.currentUrl || elements.urlInput.value)) {
        crawlElement('url').value = state.currentUrl || elements.urlInput.value;
    }
    if (!elements.crawlDialog.open) elements.crawlDialog.showModal();
    updateCrawlControls();
    listCrawls(crawlState.listOffset);
    if (crawlState.selectedId) openCrawl(crawlState.selectedId);
    else crawlElement('url').focus();
}

async function crawlRequest(path, signal, { body, key } = {}) {
    const response = await fetch(path, {
        method: body === undefined ? 'GET' : 'POST',
        headers: authHeaders({
            ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
            ...(key ? { 'Idempotency-Key': key } : {}),
        }),
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
    });
    const data = await response.json();
    signal.throwIfAborted();
    if (!response.ok) {
        const message = response.status === 401 ? 'Sign in to access your crawls.'
            : data.detail?.message || (typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`);
        const error = new Error(message);
        error.status = response.status;
        throw error;
    }
    return data;
}

function crawlUrl(value) {
    const url = new URL(value);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
        throw new Error('Use an HTTP or HTTPS URL without embedded credentials.');
    }
    return url;
}

function validCrawlId(value) {
    return typeof value === 'string' && value.trim().length > 0;
}

function validateCrawlSummary(data, id = null) {
    if (!data || !validCrawlId(data.crawl_id) || (id !== null && data.crawl_id !== id) ||
        !CRAWL_STATES.includes(data.status) || typeof data.seed_url !== 'string' ||
        !['completed', 'failed', 'active', 'pending', 'max_pages', 'max_depth', 'max_concurrency'].every(
            key => Number.isSafeInteger(data[key]) && data[key] >= 0,
        )) throw new Error('The crawl response has an invalid identity or progress.');
    crawlUrl(data.seed_url);
}

async function submitCrawl(event) {
    event?.preventDefault();
    if (crawlSubmitController || !elements.crawlDialog.open) return;
    let operation = crawlState.admission;
    try {
        if (!operation) {
            const url = crawlUrl(crawlElement('url').value.trim());
            const integer = (name, min, max) => {
                const raw = crawlElement(name).value;
                const value = Number(raw);
                if (!raw.trim() || !Number.isSafeInteger(value) || value < min || value > max) {
                    throw new Error(`Choose ${name} between ${min} and ${max}.`);
                }
                return value;
            };
            const payload = {
                url: url.href, max_pages: integer('limit', 1, 200), max_depth: integer('depth', 0, 2),
                max_concurrency: integer('parallel', 1, 16),
                domain_allowlist: crawlElement('same-site').checked ? [url.hostname] : [],
                respect_robots_txt: true, crawl_delay_ms: 500, reuse_cache: true,
            };
            if (elements.captureMode.value !== 'screenshot') payload.capture_mode = elements.captureMode.value;
            if (elements.ocrPolicy.value) payload.ocr_policy = elements.ocrPolicy.value;
            if (elements.profileSelect.value) payload.profile_id = elements.profileSelect.value;
            operation = newOperation(payload);
            crawlState.admission = operation;
        }
    } catch (error) {
        crawlElement('start-status').textContent = `Could not start crawl. ${error.message}`;
        return;
    }
    const controller = new AbortController();
    crawlSubmitController = controller;
    const { signal } = controller;
    const view = crawlState.view;
    updateCrawlControls();
    crawlElement('start-status').textContent = 'Submitting crawl…';
    try {
        const data = await crawlRequest('/jobs/crawl', signal, { body: operation.payload, key: operation.key });
        if (!validCrawlId(data.crawl_id) || !CRAWL_STATES.includes(data.status) ||
            crawlUrl(data.seed_url).href !== operation.payload.url) {
            throw new Error('The server did not return a valid crawl receipt.');
        }
        crawlState.admission = null;
        crawlElement('start-status').textContent = `Crawl accepted · ${data.crawl_id}`;
        listCrawls(0);
        if (crawlState.view === view) await openCrawl(data.crawl_id);
    } catch (error) {
        if (signal.aborted) return;
        // Explicit request refusals can be corrected. Network errors, malformed
        // receipts and retryable HTTP responses retain the exact operation.
        if ([400, 401, 403, 404, 410, 422].includes(error.status)) {
            crawlState.admission = null;
            crawlElement('start-status').textContent = `Crawl refused. ${error.message}`;
        } else {
            crawlElement('start-status').textContent = `Could not confirm submission. ${error.message} Recover submission to reuse the same request.`;
        }
    } finally {
        if (crawlSubmitController === controller) {
            crawlSubmitController = null;
            updateCrawlControls();
        }
    }
}

async function listCrawls(offset = 0) {
    if (!elements.crawlDialog.open) return;
    crawlListController?.abort();
    const controller = new AbortController();
    crawlListController = controller;
    const { signal } = controller;
    crawlState.listOffset = offset;
    const previous = crawlElement('list-previous'), next = crawlElement('list-next');
    previous.disabled = next.disabled = true;
    previous.onclick = next.onclick = null;
    crawlElement('list').replaceChildren();
    crawlElement('list-status').textContent = 'Reading saved crawls…';
    try {
        const data = await crawlRequest(`/crawl?limit=${CRAWL_LIST_LIMIT}&offset=${offset}`, signal);
        if (!Array.isArray(data.items) || data.items.length > CRAWL_LIST_LIMIT ||
            !Number.isSafeInteger(data.total) || data.total < 0) throw new Error('Invalid crawl list.');
        data.items.forEach(item => validateCrawlSummary(item));
        for (const item of data.items) {
            const row = textNode('li', '');
            const button = textNode('button', item.seed_url);
            button.type = 'button';
            button.className = 'crawl-open';
            button.append(textNode('small', `${item.status} · ${item.completed} completed · ${item.failed} failed · ${item.crawl_id}`));
            button.addEventListener('click', () => openCrawl(item.crawl_id, true));
            row.append(button);
            crawlElement('list').append(row);
        }
        const end = offset + data.items.length;
        crawlElement('list-status').textContent = data.items.length ? `Crawls ${offset + 1}–${end} of ${data.total}` : 'No saved crawls on this page.';
        previous.disabled = offset === 0;
        next.disabled = end >= data.total || !data.items.length;
        previous.onclick = () => listCrawls(Math.max(0, offset - CRAWL_LIST_LIMIT));
        next.onclick = () => listCrawls(end);
    } catch (error) {
        if (!signal.aborted) crawlElement('list-status').textContent = `Could not list crawls. ${error.message}`;
    }
}

function renderCrawlPages(offset = crawlState.pageOffset) {
    const snapshot = crawlState.snapshot;
    if (!snapshot) return;
    const rows = snapshot.results;
    offset = Math.max(0, Math.min(offset, Math.floor(Math.max(0, rows.length - 1) / CRAWL_PAGE_LIMIT) * CRAWL_PAGE_LIMIT));
    crawlState.pageOffset = offset;
    const page = rows.slice(offset, offset + CRAWL_PAGE_LIMIT);
    const signature = JSON.stringify([offset, page]);
    // Leave focused page buttons in place when a poll changes only counters.
    if (signature !== crawlState.pageSignature) {
        crawlState.pageSignature = signature;
        crawlElement('pages').replaceChildren();
        for (const item of page) {
            const row = textNode('li', '');
            row.append(textNode('p', item.url));
            row.append(textNode('small', `${item.status === 'pending' ? 'Capturing' : item.status} · depth ${item.depth}`));
            if (item.error) row.append(textNode('p', item.error));
            if (item.status === 'success' && validCrawlId(item.job_id)) {
                const button = textNode('button', 'Open capture');
                button.type = 'button';
                button.className = 'export-btn';
                button.addEventListener('click', () => loadUrl(item.url, { savedJobId: item.job_id }));
                row.append(button);
            }
            crawlElement('pages').append(row);
        }
    }
    crawlElement('pages-status').textContent = page.length ? `Pages ${offset + 1}–${offset + page.length} of ${rows.length}` : 'No page captures have started yet.';
    const previous = crawlElement('pages-previous'), next = crawlElement('pages-next');
    previous.disabled = offset === 0;
    next.disabled = offset + page.length >= rows.length;
    previous.onclick = () => renderCrawlPages(offset - CRAWL_PAGE_LIMIT);
    next.onclick = () => renderCrawlPages(offset + CRAWL_PAGE_LIMIT);
}

function renderCrawlSnapshot(data) {
    validateCrawlSummary(data, crawlState.selectedId);
    if (!Array.isArray(data.results) || data.results.length > 200 || data.results.some(item =>
        typeof item.url !== 'string' || !['success', 'failed', 'cancelled', 'pending', 'skipped'].includes(item.status)
    )) throw new Error('Invalid crawl page outcomes.');
    if (!crawlState.resumeAdmission && crawlState.snapshot?.crawl_id !== data.crawl_id) {
        crawlElement('resume-limit').value = String(data.max_pages);
    }
    crawlState.snapshot = data;
    crawlElement('selected').textContent = data.seed_url;
    crawlElement('identity').textContent = `${data.crawl_id} · page limit ${data.max_pages} · depth ${data.max_depth} · parallel captures ${data.max_concurrency}`;
    if (data.source_crawl_id) {
        crawlElement('identity').textContent += ` · continued from ${data.source_crawl_id} · ${data.reused_pages} reused pages`;
    }
    crawlElement('status').textContent = [
        data.status, data.cancel_requested && crawlActive(data) && 'Cancellation requested; waiting for active captures to stop', data.error,
    ].filter(Boolean).join(' · ');
    crawlElement('counts').textContent = `${data.completed} completed · ${data.failed} failed · ${data.active} active · ${data.pending} queued`;
    renderCrawlPages();
    updateCrawlControls();
}

async function pollCrawl(id, controller) {
    const { signal } = controller;
    try {
        const data = await crawlRequest(`/crawl/${encodeURIComponent(id)}`, signal);
        if (crawlState.selectedId !== id) return;
        renderCrawlSnapshot(data);
        if (crawlActive(data)) crawlPollTimer = setTimeout(() => pollCrawl(id, controller), CRAWL_POLL_MS);
    } catch (error) {
        if (!signal.aborted) crawlElement('status').textContent = `Progress updates paused. ${error.message} Use Refresh progress to retry.`;
    }
}

async function openCrawl(id, focus = false) {
    if (!id || !elements.crawlDialog.open) return;
    stopCrawlObservation();
    crawlCancelController?.abort();
    crawlCancelController = null;
    crawlState.view++;
    if (crawlState.selectedId !== id) {
        stopCrawlExport();
        crawlElement('export-status').textContent = '';
        clearCrawlSearch();
        crawlElement('query').value = '';
        crawlState.snapshot = null;
        crawlState.pageOffset = 0;
        crawlState.pageSignature = '';
        crawlElement('pages').replaceChildren();
        crawlElement('selected').textContent = 'Selected crawl';
        crawlElement('identity').textContent = '';
        crawlElement('counts').textContent = '';
        crawlElement('pages-status').textContent = '';
    }
    crawlState.selectedId = id;
    crawlElement('detail').hidden = false;
    crawlElement('status').textContent = 'Reading crawl progress…';
    updateCrawlControls();
    const controller = new AbortController();
    crawlStatusController = controller;
    await pollCrawl(id, controller);
    if (focus && !controller.signal.aborted) crawlElement('selected').focus();
}

async function cancelCrawl() {
    if (!crawlActive(crawlState.snapshot) || crawlState.snapshot.cancel_requested || crawlCancelController) return;
    const id = crawlState.selectedId;
    stopCrawlObservation();
    const controller = new AbortController();
    crawlCancelController = controller;
    const { signal } = controller;
    crawlElement('status').textContent = 'Requesting cancellation…';
    updateCrawlControls();
    try {
        const data = await crawlRequest(`/crawl/${encodeURIComponent(id)}/cancel`, signal, { body: {} });
        if (crawlState.selectedId !== id) return;
        renderCrawlSnapshot(data);
        crawlCancelController = null;
        if (crawlActive(data)) await openCrawl(id);
        listCrawls(crawlState.listOffset);
    } catch (error) {
        if (!signal.aborted) crawlElement('status').textContent = `Could not confirm cancellation. ${error.message} Refresh progress or retry Stop crawl.`;
    } finally {
        if (crawlCancelController === controller) crawlCancelController = null;
        if (!signal.aborted) updateCrawlControls();
    }
}

async function resumeCrawl(event) {
    event?.preventDefault();
    if (crawlResumeController || !elements.crawlDialog.open) return;
    let operation = crawlState.resumeAdmission;
    try {
        if (!operation) {
            const source = crawlState.snapshot;
            if (!source || crawlActive(source)) throw new Error('Wait for the crawl to stop before continuing.');
            const raw = crawlElement('resume-limit').value;
            const limit = Number(raw);
            if (!raw.trim() || !Number.isSafeInteger(limit) || limit < source.max_pages || limit > 200 || limit <= source.completed) {
                throw new Error('Choose a total page limit from the original limit through 200, with room beyond completed pages.');
            }
            operation = { ...newOperation({ max_pages: limit }), sourceId: source.crawl_id };
            crawlState.resumeAdmission = operation;
        }
    } catch (error) {
        crawlElement('resume-status').textContent = error.message;
        return;
    }
    const controller = new AbortController();
    crawlResumeController = controller;
    const { signal } = controller;
    const view = crawlState.view;
    updateCrawlControls();
    crawlElement('resume-status').textContent = `Continuing unfinished pages from ${operation.sourceId}…`;
    try {
        const data = await crawlRequest(`/crawl/${encodeURIComponent(operation.sourceId)}/resume`, signal, {
            body: operation.payload, key: operation.key,
        });
        validateCrawlSummary(data);
        if (data.crawl_id === operation.sourceId || data.source_crawl_id !== operation.sourceId ||
            data.max_pages !== operation.payload.max_pages || !Number.isSafeInteger(data.reused_pages) ||
            data.reused_pages < 0 || data.reused_pages > data.completed) {
            throw new Error('The server did not return a valid continuation receipt.');
        }
        crawlState.resumeAdmission = null;
        crawlElement('resume-status').textContent = `Continuation accepted · ${data.crawl_id} · ${data.reused_pages} completed pages reused`;
        listCrawls(0);
        if (crawlState.view === view) await openCrawl(data.crawl_id);
    } catch (error) {
        if (signal.aborted) return;
        if ([400, 401, 403, 404, 409, 410, 413, 422].includes(error.status)) {
            crawlState.resumeAdmission = null;
            crawlElement('resume-status').textContent = `Continuation refused. ${error.message}`;
        } else {
            crawlElement('resume-status').textContent = `Could not confirm continuation. ${error.message} Recover continuation to reuse the same request.`;
        }
    } finally {
        if (crawlResumeController === controller) {
            crawlResumeController = null;
            updateCrawlControls();
        }
    }
}

function stopCrawlExport() {
    if (crawlExportController) crawlElement('export-status').textContent = 'Download stopped. Start it again to save the corpus.';
    crawlExportController?.abort();
    crawlExportController = null;
}

async function verifyCrawlCorpus(content, id, signal) {
    const text = new TextDecoder('utf-8', { fatal: true }).decode(content);
    if (!text.endsWith('\n')) throw new Error('The crawl export is missing its final record.');
    const lines = text.slice(0, -1).split('\n');
    if (lines.length < 2 || lines.length > 10002) throw new Error('Invalid crawl export record count.');
    const header = JSON.parse(lines[0]);
    const summary = JSON.parse(lines.at(-1));
    if (header.schema !== 'mdwb.crawl-export.v1' || header.type !== 'crawl' || header.crawl_id !== id ||
        !['completed', 'failed', 'cancelled'].includes(header.status) ||
        header.binary_artifacts_included !== false ||
        summary.type !== 'summary' || summary.crawl_id !== id ||
        !Number.isSafeInteger(header.page_count) || header.page_count !== lines.length - 2 ||
        summary.page_count !== header.page_count || summary.capture_count !== header.capture_count ||
        typeof summary.partial !== 'boolean') {
        throw new Error('The export does not identify a complete corpus for this crawl.');
    }
    const counts = { success: 0, failed: 0, cancelled: 0, skipped: 0, pending: 0 };
    if ((Object.hasOwn(header, 'source_crawl_id') || Object.hasOwn(header, 'reused_pages')) &&
        (!validCrawlId(header.source_crawl_id) || header.source_crawl_id === id ||
            !Number.isSafeInteger(header.reused_pages) || header.reused_pages < 0 ||
            header.reused_pages > header.capture_count)) {
        throw new Error('The export has an invalid crawl continuation identity.');
    }
    const urls = new Set();
    const captures = new Set();
    let markdownBytes = 0;
    let partial = header.status !== 'completed';
    for (let index = 1; index < lines.length - 1; index++) {
        signal.throwIfAborted();
        const row = JSON.parse(lines[index]);
        if (row.type !== 'page' || row.crawl_id !== id || typeof row.url !== 'string' || !row.url ||
            !Object.hasOwn(counts, row.status) || urls.has(row.url) ||
            !Number.isSafeInteger(row.depth) || row.depth < 0) {
            throw new Error('The export contains an invalid or repeated page outcome.');
        }
        urls.add(row.url);
        counts[row.status]++;
        partial ||= ['failed', 'cancelled', 'pending'].includes(row.status);
        if (row.status === 'success') {
            if (counts.success > 200 || typeof row.markdown !== 'string' || !validCrawlId(row.job_id) ||
                captures.has(row.job_id) || !Array.isArray(row.warnings) ||
                row.warnings.some(warning => typeof warning !== 'string') ||
                !/^[0-9a-f]{64}$/.test(row.markdown_sha256)) {
                throw new Error('A captured page is missing its source identity.');
            }
            captures.add(row.job_id);
            partial ||= row.warnings.length > 0;
            const bytes = new TextEncoder().encode(row.markdown);
            if (bytes.byteLength > 4 * 1024 * 1024 || bytes.byteLength !== row.markdown_bytes ||
                await exportDigest(bytes) !== row.markdown_sha256 ||
                row.artifact_sha256?.['out.md'] !== row.markdown_sha256) {
                throw new Error('A captured page does not match its source revision.');
            }
            markdownBytes += bytes.byteLength;
        } else if (row.markdown !== undefined) {
            throw new Error('An unsuccessful page was presented as captured text.');
        }
    }
    if (counts.success !== header.capture_count || markdownBytes !== summary.markdown_bytes ||
        Object.entries(counts).some(([name, value]) => summary.counts?.[name] !== value)) {
        throw new Error('The export summary does not account for every page.');
    }
    if (partial && !summary.partial) {
        throw new Error('The export omits its incomplete capture warning.');
    }
    return summary;
}

async function exportCrawl() {
    const id = crawlState.selectedId;
    if (!id || !crawlState.snapshot || crawlActive(crawlState.snapshot) || crawlExportController) return;
    const controller = new AbortController();
    crawlExportController = controller;
    const { signal } = controller;
    updateCrawlControls();
    crawlElement('export-status').textContent = 'Preparing and verifying the captured pages…';
    try {
        const response = await fetch(`/crawl/${encodeURIComponent(id)}/export.jsonl`, {
            headers: authHeaders(), credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
        });
        await requireExportResponse(response);
        signal.throwIfAborted();
        const declaredSize = response.headers.get('Content-Length') || '';
        const expectedHash = response.headers.get('X-Content-SHA256') || '';
        if (!/^[0-9]{1,10}$/.test(declaredSize) || Number(declaredSize) < 1 ||
            Number(declaredSize) > 32 * 1024 * 1024 || !/^[0-9a-f]{64}$/.test(expectedHash) ||
            response.headers.get('Content-Type')?.split(';')[0] !== 'application/x-ndjson' || !response.body) {
            throw new Error('The server returned an invalid crawl export receipt.');
        }
        const reader = response.body.getReader();
        const parts = [];
        let size = 0;
        try {
            while (true) {
                const { value, done } = await reader.read();
                signal.throwIfAborted();
                if (done) break;
                size += value.byteLength;
                if (size > Number(declaredSize)) throw new Error('The export exceeds its declared size.');
                parts.push(value);
            }
        } finally {
            await reader.cancel().catch(() => {});
            reader.releaseLock();
        }
        const blob = new Blob(parts, { type: 'application/x-ndjson' });
        const content = await blob.arrayBuffer();
        if (size !== Number(declaredSize) || await exportDigest(content) !== expectedHash) {
            throw new Error('The download is incomplete or does not match the verified corpus.');
        }
        const summary = await verifyCrawlCorpus(content, id, signal);
        signal.throwIfAborted();
        if (crawlState.selectedId !== id || !elements.crawlDialog.open) return;
        downloadDocument(blob, id, 'jsonl');
        crawlElement('export-status').textContent = summary.partial
            ? 'Verified crawl downloaded. Its summary records capture warnings or pages left incomplete.'
            : 'Verified crawl downloaded with all captured pages and source evidence.';
    } catch (error) {
        if (!signal.aborted) crawlElement('export-status').textContent = `Could not export crawl. ${error.message}`;
    } finally {
        if (crawlExportController === controller) {
            crawlExportController = null;
            updateCrawlControls();
        }
    }
}

async function searchCrawl(offset = 0, query = crawlElement('query').value.trim(), cursors = []) {
    const id = crawlState.selectedId;
    if (!id || !query || !elements.crawlDialog.open) return;
    clearCrawlSearch();
    const controller = new AbortController();
    crawlSearchController = controller;
    const { signal } = controller;
    updateCrawlControls();
    crawlElement('search-status').textContent = 'Searching completed captures in this crawl…';
    try {
        const data = await crawlRequest('/jobs/search', signal, { body: {
            query, crawl_id: id, state: 'DONE', mode: 'lexical', distinct_revisions: true,
            limit: CRAWL_LIST_LIMIT, context_chars: 100, cursor: cursors.at(-1),
        } });
        if (crawlState.selectedId !== id) return;
        if (data.query !== query || !Array.isArray(data.matches) || data.matches.length > CRAWL_LIST_LIMIT ||
            (data.next_cursor != null && (typeof data.next_cursor !== 'string' || !data.next_cursor))) {
            throw new Error('Invalid crawl search response.');
        }
        for (const hit of data.matches) {
            if (!validCrawlId(hit.job_id) || hit.state !== 'DONE' || typeof hit.url !== 'string' ||
                typeof hit.quote !== 'string' || !hit.quote || !/^[a-f0-9]{64}$/.test(hit.markdown_sha256) ||
                !Number.isSafeInteger(hit.match_start) || hit.match_start < 0 ||
                !Number.isSafeInteger(hit.match_end) || hit.match_end <= hit.match_start) {
                throw new Error('A search result has no verifiable source.');
            }
        }
        crawlElement('search-results').replaceChildren(...data.matches.map(hit => savedCaptureRow({
            id: hit.job_id, url: hit.url, hit,
        }, false)));
        const end = offset + data.matches.length;
        crawlElement('search-status').textContent = [
            data.matches.length ? `Matches ${offset + 1}–${end}` : 'No matches in this crawl’s completed captures.',
            `${data.total_scanned} captures searched`, data.unreadable && `${data.unreadable} unreadable`,
            data.oversized && `${data.oversized} exceed the source size limit`,
            (data.partial || data.unreadable || data.oversized) && 'Results may be incomplete',
            data.rank_window_exhausted && 'Refine your search for more results',
            ...(Array.isArray(data.warnings) ? data.warnings.filter(warning => typeof warning === 'string') : []),
        ].filter(Boolean).join(' · ');
        const previous = crawlElement('search-previous'), next = crawlElement('search-next');
        previous.disabled = !cursors.length;
        next.disabled = !data.next_cursor;
        previous.onclick = () => searchCrawl(Math.max(0, offset - CRAWL_LIST_LIMIT), query, cursors.slice(0, -1));
        next.onclick = () => searchCrawl(end, query, [...cursors, data.next_cursor]);
    } catch (error) {
        if (!signal.aborted) crawlElement('search-status').textContent = error.status === 409
            ? 'The crawl’s captured content changed. Search again for current results.'
            : `Could not search this crawl. ${error.message}`;
    } finally {
        if (crawlSearchController === controller) {
            crawlSearchController = null;
            updateCrawlControls();
        }
    }
}

// Keep comparison content separate from Markdown rendering. Headings, excerpts
// and link targets can all include literal HTML from a captured page.
function dataElement(name) {
    return document.getElementById(`data-${name}`);
}

function dataStillCurrent(context) {
    return dataSession === context && !context.signal.aborted && elements.dataDialog?.open &&
        context.jobId === state.currentJobId && context.markdown === state.currentMarkdown;
}

function updateDataControls() {
    if (!elements.dataDialog) return;
    const ready = Boolean(dataSession?.ready);
    const exporting = dataExportController !== null;
    const busy = exporting || dataPageController !== null;
    const tables = dataElement('kind').value === 'tables';
    const table = Number(dataElement('table-index').value);
    dataElement('kind').disabled = !ready || exporting;
    dataElement('table-controls').hidden = !tables;
    dataElement('table-index').disabled = !ready || !dataSession.totalTables || exporting;
    dataElement('table-go').disabled = !ready || !dataSession.totalTables || busy;
    dataElement('table-previous').disabled = !ready || busy || table <= 1;
    dataElement('table-next').disabled = !ready || busy || table >= dataSession.totalTables;
    dataElement('previous').disabled = !dataPage || busy || dataPage.data.offset === 0;
    dataElement('next').disabled = !dataPage || busy || dataPage.data.next_offset === null;
    dataElement('json').disabled = !dataPage || busy;
    dataElement('csv').disabled = !dataPage || busy;
    dataElement('export-cancel').hidden = !exporting;
}

function cancelDataExport(announce = false) {
    dataExportController?.abort();
    dataExportController = null;
    if (announce && dataSession) dataElement('export-status').textContent = 'Export cancelled. No file was saved.';
    updateDataControls();
}

function closeDataInspector() {
    if (!dataSession && !elements.dataDialog?.open) return;
    dataSession?.controller.abort();
    dataPageController?.abort();
    dataPageController = null;
    cancelDataExport();
    dataSession = null;
    dataPage = null;
    for (const name of ['identity', 'warnings', 'status', 'content', 'export-status']) {
        dataElement(name).textContent = '';
    }
    dataElement('kind').value = 'tables';
    dataElement('table-index').value = '1';
    dataElement('table-index').removeAttribute('max');
    dataElement('table-total').textContent = '0';
    dataElement('previous').onclick = null;
    dataElement('next').onclick = null;
    dataElement('export-scope').textContent = 'Downloads include every row of the selected table, or every value matching the selected filter.';
    if (elements.dataDialog.open) elements.dataDialog.close();
    updateDataControls();
}

async function dataRequest(context, path, signal = context.signal, optional = false) {
    const response = await fetch(`/jobs/${encodeURIComponent(context.jobId)}/${path}`, {
        headers: authHeaders(), signal, cache: 'no-store', redirect: 'error',
    });
    signal.throwIfAborted();
    context.signal.throwIfAborted();
    if (optional && response.status === 404) return null;
    if (!response.ok) {
        const { detail } = await response.json().catch(() => ({}));
        throw new Error(response.status === 409
            ? 'This capture changed or is incomplete. Reopen the saved capture before extracting data.'
            : (detail?.message || (typeof detail === 'string' && detail) || `Captured data unavailable (HTTP ${response.status}).`));
    }
    const bytes = await readSourceBytes(response, signal, 16, 'Captured data');
    context.signal.throwIfAborted();
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
}

async function openDataInspector() {
    if (!state.currentJobId || state.currentMarkdown === null || elements.dataDialog.open) return;
    closeDataInspector();
    const controller = new AbortController();
    const context = {
        jobId: state.currentJobId, markdown: state.currentMarkdown,
        controller, signal: controller.signal, ready: false, totalTables: 0,
        warnings: [], partial: false,
    };
    dataSession = context;
    elements.dataDialog.showModal();
    dataElement('status').textContent = 'Reading captured data…';
    updateDataControls();
    try {
        context.digest = await exportDigest(new TextEncoder().encode(context.markdown));
        context.signal.throwIfAborted();
        const [overview, manifest] = await Promise.all([
            dataRequest(context, 'extract?table_preview_rows=0'),
            dataRequest(context, 'manifest.json', context.signal, true),
        ]);
        if (!dataStillCurrent(context)) return;
        if (overview.job_id !== context.jobId || overview.markdown_sha256 !== context.digest ||
            typeof overview.url !== 'string' || !Number.isSafeInteger(overview.total_tables) || overview.total_tables < 0) {
            throw new Error('The extracted data does not match the open Markdown. Reopen the saved capture.');
        }
        if (manifest?.artifact_sha256?.['out.md'] && manifest.artifact_sha256['out.md'] !== context.digest) {
            throw new Error('The open Markdown differs from the saved capture. Reopen it before extracting data.');
        }
        if (!manifest) context.warnings.push('Capture completeness could not be checked because its manifest is unavailable.');
        if (manifest?.sweep_stats?.truncated_by_max_steps) {
            context.partial = true;
            context.warnings.push('Capture reached its viewport-sweep limit; the document may be incomplete.');
        }
        if (manifest?.validation_failures?.length) {
            context.partial = true;
            const failures = manifest.validation_failures.map(String);
            context.warnings.push(`Capture completed with validation failures: ${failures.slice(0, 3).map((text) => text.slice(0, 400)).join(' ')}${failures.length > 3 ? ` ${failures.length - 3} more are in its manifest.` : ''}`);
        }
        context.url = overview.url;
        context.totalTables = overview.total_tables;
        context.ready = true;
        dataElement('identity').textContent = `${context.jobId} · ${context.url} · Markdown SHA-256 ${context.digest}`;
        dataElement('table-total').textContent = String(context.totalTables);
        dataElement('table-index').max = String(Math.max(1, context.totalTables));
        await loadDataPage();
    } catch (error) {
        if (dataStillCurrent(context)) dataElement('status').textContent = `Could not read captured data. ${error.message}`;
    } finally {
        if (dataStillCurrent(context)) updateDataControls();
    }
}

function dataSelection() {
    const mode = dataElement('kind').value;
    if (mode === 'tables') {
        const number = Number(dataElement('table-index').value);
        if (!Number.isSafeInteger(number) || number < 1 || number > dataSession.totalTables) {
            throw new Error(`Choose a table from 1 to ${dataSession.totalTables}.`);
        }
        return { mode, tableIndex: number - 1 };
    }
    if (!['values', 'number', 'date'].includes(mode)) throw new Error('Choose tables, numbers or dates.');
    return { mode: 'values', kind: mode === 'values' ? null : mode };
}

function changeDataTable(direction) {
    if (!dataPage || dataPage.selection.mode !== 'tables') return;
    dataElement('table-index').value = String(dataPage.selection.tableIndex + 1 + direction);
    loadDataPage();
}

function validateDataSpans(context, spans) {
    // Walk the source once per page. API positions count Unicode characters,
    // while browser string offsets count UTF-16 units, including surrogate pairs.
    let characters = 0, units = 0, previousEnd = 0;
    for (const span of spans) {
        if (!Number.isSafeInteger(span.start_char) || span.start_char < previousEnd ||
            !Number.isSafeInteger(span.end_char) || !Number.isSafeInteger(span.source_line) || span.source_line < 1 ||
            typeof span.quote !== 'string' || !span.quote || Array.from(span.quote).length > 8192 ||
            span.end_char !== span.start_char + Array.from(span.quote).length) {
            throw new Error('An extracted source position is invalid.');
        }
        while (characters < span.start_char && units < context.markdown.length) {
            units += context.markdown.codePointAt(units) > 0xffff ? 2 : 1;
            characters++;
        }
        if (characters !== span.start_char || !context.markdown.startsWith(span.quote, units)) {
            throw new Error('An extracted quotation does not match the open Markdown. Reopen the saved capture.');
        }
        previousEnd = span.end_char;
    }
}

async function fetchDataPage(context, selection, offset, limit, signal) {
    const tables = selection.mode === 'tables';
    const params = new URLSearchParams({ offset, limit, markdown_sha256: context.digest });
    if (!tables && selection.kind) params.set('kind', selection.kind);
    const path = tables ? `tables/${selection.tableIndex}` : 'values';
    const page = await dataRequest(context, `${path}?${params}`, signal);
    signal.throwIfAborted();
    if (page.job_id !== context.jobId || page.url !== context.url || page.markdown_sha256 !== context.digest || page.offset !== offset) {
        throw new Error('The data page does not match the selected capture and revision.');
    }
    const records = tables ? page.rows : page.values;
    const total = tables ? page.total_rows : page.total_values;
    if (!Number.isSafeInteger(total) || total < 0 || !Array.isArray(records) ||
        records.length !== Math.min(limit, Math.max(0, total - offset)) ||
        page.next_offset !== (offset + records.length < total ? offset + records.length : null)) {
        throw new Error('The data page has an invalid count or continuation.');
    }
    const spans = [];
    if (tables) {
        if (page.table_index !== selection.tableIndex || !Number.isSafeInteger(page.source_line) ||
            page.source_line < 1 || !Array.isArray(page.headers) || !page.headers.length) {
            throw new Error('The table page does not match the selected table.');
        }
        for (const row of [page.headers, ...page.rows]) {
            if (!Array.isArray(row)) throw new Error('The table contains an invalid row.');
            for (const cell of row) {
                if (typeof cell.text !== 'string' || !Array.isArray(cell.spans)) throw new Error('The table contains an invalid cell.');
                spans.push(...cell.spans);
            }
        }
    } else {
        if (page.kind !== selection.kind || page.limit !== limit || typeof page.partial !== 'boolean' ||
            !Array.isArray(page.warnings) || !page.warnings.every(warning => typeof warning === 'string')) {
            throw new Error('The value page does not match the selected filter.');
        }
        for (const value of page.values) {
            if (!['number', 'date'].includes(value.kind) || (selection.kind && value.kind !== selection.kind)) {
                throw new Error('The page contains a value outside the selected filter.');
            }
            spans.push({ ...value, quote: value.text });
        }
    }
    validateDataSpans(context, spans);
    return page;
}

function dataWarnings(context, page = {}) {
    return [...new Set([...context.warnings, ...(page.warnings || [])])];
}

async function loadDataPage(offset = 0, selection = null) {
    const context = dataSession;
    if (!context?.ready || !dataStillCurrent(context)) return;
    dataPageController?.abort();
    cancelDataExport();
    const controller = new AbortController();
    dataPageController = controller;
    dataPage = null;
    dataElement('content').replaceChildren();
    dataElement('export-status').textContent = '';
    dataElement('status').textContent = 'Reading captured data…';
    dataElement('warnings').textContent = context.warnings.join(' ');
    dataElement('previous').onclick = null;
    dataElement('next').onclick = null;
    updateDataControls();
    try {
        if (dataElement('kind').value === 'tables' && context.totalTables === 0) {
            dataElement('status').textContent = 'No Markdown tables were found in this capture. Choose numbers or dates to inspect values.';
            return;
        }
        selection ??= dataSelection();
        const page = await fetchDataPage(context, selection, offset, DATA_PAGE_LIMIT, controller.signal);
        if (!dataStillCurrent(context) || dataPageController !== controller) return;
        dataPage = { context, selection, data: page };
        renderDataPage(dataPage);
    } catch (error) {
        if (dataStillCurrent(context) && !controller.signal.aborted) {
            dataElement('status').textContent = `Could not read captured data. ${error.message}`;
        }
    } finally {
        if (dataPageController === controller) {
            dataPageController = null;
            updateDataControls();
        }
    }
}

function dataSourceAction(view, span, screenshot) {
    if (dataPage !== view || !dataStillCurrent(view.context)) return;
    if (screenshot) {
        inspectExcerpt(view.context.jobId, view.context.digest, span);
    } else {
        const context = view.context;
        closeDataInspector();
        highlightSourceSpan(context, span);
    }
}

function dataCell(view, cell, tag = 'td') {
    const node = document.createElement(tag);
    const text = textNode('span', cell.text);
    text.className = 'data-cell-text';
    node.append(text);
    if (!cell.text) node.setAttribute('aria-label', 'Empty cell');
    if (cell.spans.length) {
        const details = document.createElement('details');
        details.className = 'data-cell-sources';
        details.append(textNode('summary', cell.spans.length === 1 ? 'Source' : `Sources (${cell.spans.length})`));
        for (const span of cell.spans) {
            const actions = document.createElement('div');
            actions.className = 'data-source-actions';
            actions.append(textNode('small', `Line ${span.source_line} · ${span.quote.length > 120 ? span.quote.slice(0, 120) + '…' : span.quote}`));
            for (const [label, screenshot] of [['Show source text', false], ['Verify screenshot', true]]) {
                const button = textNode('button', label);
                button.type = 'button';
                button.className = 'export-btn';
                button.addEventListener('click', () => dataSourceAction(view, span, screenshot));
                actions.append(button);
            }
            details.append(actions);
        }
        node.append(details);
    }
    return node;
}

function renderDataPage(view) {
    const { context, selection, data: page } = view;
    const tables = selection.mode === 'tables';
    const records = tables ? page.rows : page.values;
    const total = tables ? page.total_rows : page.total_values;
    const label = tables ? 'Rows' : 'Values';
    const description = tables ? `Table ${selection.tableIndex + 1} of ${context.totalTables}`
        : selection.kind === 'number' ? 'Numbers' : selection.kind === 'date' ? 'Dates' : 'Numbers and dates';
    const range = records.length ? `${label} ${page.offset + 1}–${page.offset + records.length} of ${total}` : `No ${label.toLowerCase()}`;
    dataElement('status').textContent = `${description} · ${range}`;
    dataElement('warnings').textContent = (context.partial || page.partial ? 'The original capture may be incomplete. ' : '') + dataWarnings(context, page).join(' ');
    dataElement('export-scope').textContent = tables
        ? `Downloads include all ${total} rows of table ${selection.tableIndex + 1}, with capture identity. JSON also includes each cell's source positions.`
        : `Downloads include all ${total} ${description.toLowerCase()} with exact source positions and capture identity.`;
    dataElement('previous').textContent = tables ? 'Previous rows' : 'Previous values';
    dataElement('next').textContent = tables ? 'Next rows' : 'Next values';
    dataElement('previous').onclick = () => loadDataPage(Math.max(0, page.offset - DATA_PAGE_LIMIT), selection);
    dataElement('next').onclick = () => loadDataPage(page.next_offset, selection);
    const table = document.createElement('table');
    table.append(textNode('caption', `${description} · ${range}`));
    const head = document.createElement('thead');
    const header = document.createElement('tr');
    if (tables) {
        header.append(textNode('th', 'Row'));
        for (const cell of page.headers) header.append(dataCell(view, cell, 'th'));
    } else {
        for (const label of ['Kind', 'Value and source', 'Line']) header.append(textNode('th', label));
    }
    head.append(header);
    table.append(head);
    const body = document.createElement('tbody');
    records.forEach((record, index) => {
        const row = document.createElement('tr');
        if (tables) {
            const number = textNode('th', String(page.offset + index + 1));
            number.setAttribute('scope', 'row');
            row.append(number);
            for (const cell of record) row.append(dataCell(view, cell));
        } else {
            row.append(textNode('td', record.kind), dataCell(view, {
                text: record.text, spans: [{ ...record, quote: record.text }],
            }), textNode('td', String(record.source_line)));
        }
        body.append(row);
    });
    table.append(body);
    dataElement('content').replaceChildren(table);
}

function dataCsvRow(values) {
    return values.map(value => {
        let text = String(value ?? '');
        // Quoting alone does not prevent spreadsheet formulas. JSON is the
        // lossless alternative when a consumer needs these literal prefixes.
        if (/^[\s\uFEFF]*[=+\-@]|^[\t\r\n]/.test(text)) text = "'" + text;
        return `"${text.replace(/"/g, '""')}"`;
    }).join(',') + '\r\n';
}

async function exportCapturedData(format) {
    const view = dataPage;
    if (!view || dataExportController || dataPageController || !dataStillCurrent(view.context) || !['json', 'csv'].includes(format)) return;
    const { context, selection } = view;
    const controller = new AbortController();
    dataExportController = controller;
    const { signal } = controller;
    const tables = selection.mode === 'tables';
    const total = tables ? view.data.total_rows : view.data.total_values;
    const warnings = dataWarnings(context, view.data);
    const partial = context.partial || Boolean(view.data.partial);
    const parts = [];
    let bytes = 0, offset = 0, written = 0;
    const append = text => {
        bytes += new TextEncoder().encode(text).byteLength;
        if (bytes > DATA_EXPORT_MAX_BYTES) throw new Error('The complete export exceeds 32 MiB. Use the paginated API for this capture.');
        parts.push(text);
    };
    updateDataControls();
    dataElement('export-status').textContent = `Preparing all ${total} ${tables ? 'rows' : 'values'}…`;
    try {
        if (total > DATA_EXPORT_MAX_RECORDS) throw new Error('The complete export exceeds 100,000 records. Use the paginated API for this capture.');
        do {
            signal.throwIfAborted();
            const page = await fetchDataPage(context, selection, offset, DATA_EXPORT_PAGE_LIMIT, signal);
            if (!dataStillCurrent(context)) return;
            if ((tables ? page.total_rows : page.total_values) !== total ||
                (tables && JSON.stringify(page.headers) !== JSON.stringify(view.data.headers)) ||
                JSON.stringify(dataWarnings(context, page)) !== JSON.stringify(warnings) ||
                (context.partial || Boolean(page.partial)) !== partial) {
                throw new Error('The selected data changed during export. Reopen the saved capture.');
            }
            const records = tables ? page.rows : page.values;
            const identity = [context.jobId, context.url, context.digest, partial, warnings.join(' ')];
            if (offset === 0) {
                if (format === 'json') {
                    const metadata = {
                        export_type: tables ? 'table' : 'values', job_id: context.jobId, url: context.url,
                        markdown_sha256: context.digest, complete: true, capture_partial: partial, warnings,
                        ...(tables ? { table_index: selection.tableIndex, source_line: page.source_line, headers: page.headers, total_rows: total }
                            : { kind: selection.kind, total_values: total }),
                    };
                    append(JSON.stringify(metadata, null, 2).slice(0, -1) + `,\n  "${tables ? 'rows' : 'values'}": [\n`);
                } else {
                    append(dataCsvRow(['job_id', 'url', 'markdown_sha256', 'capture_partial', 'capture_warnings',
                        ...(tables ? ['table_index', 'row_index', ...page.headers.map(cell => cell.text)]
                            : ['kind', 'text', 'source_line', 'start_char', 'end_char'])]));
                }
            }
            records.forEach((record, index) => {
                if (format === 'json') {
                    append((written ? ',\n' : '') + '    ' + JSON.stringify(record));
                } else {
                    append(dataCsvRow([...identity, ...(tables
                        ? [selection.tableIndex, offset + index, ...record.map(cell => cell.text)]
                        : [record.kind, record.text, record.source_line, record.start_char, record.end_char])]));
                }
                written++;
            });
            dataElement('export-status').textContent = `Read ${written} of ${total} ${tables ? 'rows' : 'values'}…`;
            offset = page.next_offset;
        } while (offset !== null);
        if (written !== total) throw new Error('The export did not include every selected record.');
        if (format === 'json') append('\n  ]\n}\n');
        signal.throwIfAborted();
        context.signal.throwIfAborted();
        if (!dataStillCurrent(context)) return;
        const suffix = tables ? `table-${selection.tableIndex + 1}` : selection.kind || 'values';
        downloadDocument(new Blob(parts, { type: format === 'json' ? 'application/json' : 'text/csv;charset=utf-8' }), `${context.jobId}-${suffix}`, format);
        dataElement('export-status').textContent = `Saved all ${total} ${tables ? 'rows' : 'values'} as ${format.toUpperCase()}.${partial ? ' The original capture may be incomplete; its warnings are included.' : ''}`;
    } catch (error) {
        if (!signal.aborted && dataStillCurrent(context)) dataElement('export-status').textContent = `Export failed. No file was saved. ${error.message}`;
    } finally {
        if (dataExportController === controller) {
            dataExportController = null;
            updateDataControls();
        }
    }
}

function textNode(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

function closeReader(focus = false) {
    readerController?.abort();
    readerController = null;
    readerPage = null;
    if (!elements.readerPanel) return;
    const button = elements.readerPanel.dataset.mode === 'toc' ? elements.readerToc : elements.readerFind;
    elements.readerPanel.hidden = true;
    elements.readerFind.setAttribute('aria-expanded', 'false');
    elements.readerToc.setAttribute('aria-expanded', 'false');
    elements.readerResults.replaceChildren();
    elements.readerStatus.textContent = '';
    elements.readerPrevious.disabled = true;
    elements.readerNext.disabled = true;
    elements.readerPrevious.onclick = null;
    elements.readerNext.onclick = null;
    if (focus) button.focus();
}

function openReader(mode) {
    if (!state.currentJobId || state.currentMarkdown === null) return;
    closeReader();
    elements.readerPanel.dataset.mode = mode;
    elements.readerPanel.hidden = false;
    elements.readerForm.hidden = mode !== 'find';
    elements.readerFind.setAttribute('aria-expanded', String(mode === 'find'));
    elements.readerToc.setAttribute('aria-expanded', String(mode === 'toc'));
    document.getElementById('reader-title').textContent = mode === 'find' ? 'Find in page' : 'Contents';
    if (mode === 'find') {
        elements.readerStatus.textContent = 'Find visible text in this saved capture. Matching passages open at their exact position.';
        elements.readerQuery.focus();
        elements.readerQuery.select();
        if (elements.readerQuery.value.trim()) findInPage();
    } else {
        loadReaderContents();
    }
}

function invalidateReaderQuery() {
    readerController?.abort();
    readerController = null;
    readerPage = null;
    elements.readerResults.replaceChildren();
    elements.readerPrevious.disabled = true;
    elements.readerNext.disabled = true;
    elements.readerPrevious.onclick = null;
    elements.readerNext.onclick = null;
    elements.readerStatus.textContent = 'Press Enter to find matching passages.';
}

function readerRequest(message) {
    readerController?.abort();
    const controller = new AbortController();
    readerController = controller;
    readerPage = null;
    elements.readerResults.replaceChildren();
    elements.readerPrevious.disabled = true;
    elements.readerNext.disabled = true;
    elements.readerPrevious.onclick = null;
    elements.readerNext.onclick = null;
    elements.readerStatus.textContent = message;
    return { jobId: state.currentJobId, markdown: state.currentMarkdown, signal: controller.signal };
}

function readerStillCurrent(context) {
    return !context.signal.aborted && context.jobId === state.currentJobId &&
        context.markdown === state.currentMarkdown && !elements.readerPanel.hidden;
}

function markdownOffset(markdown, position) {
    if (!Number.isSafeInteger(position) || position < 0) throw new Error('Invalid source position.');
    let count = 0, units = 0;
    for (const character of markdown) {
        if (count === position) break;
        units += character.length;
        count++;
    }
    if (count !== position) throw new Error('The source position is outside this capture.');
    return units;
}

function readerSpanOffset(markdown, span) {
    const offset = markdownOffset(markdown, span.start_char);
    if (typeof span.quote !== 'string' || !span.quote || !markdown.startsWith(span.quote, offset) ||
        span.end_char !== span.start_char + Array.from(span.quote).length) {
        throw new Error('The passage does not match the open capture. Reopen the saved capture.');
    }
    return offset;
}

function highlightReaderSpan(context, span) {
    if (!readerStillCurrent(context)) return;
    highlightSourceSpan(context, span);
}

function highlightSourceSpan(context, span) {
    const offset = readerSpanOffset(context.markdown, span);
    const mark = textNode('mark', span.quote);
    mark.tabIndex = -1;
    elements.rawContent.replaceChildren(
        context.markdown.slice(0, offset), mark, context.markdown.slice(offset + span.quote.length),
    );
    readerHit = {
        jobId: context.jobId, markdown: context.markdown,
        hit: { markdown_sha256: context.digest, quote: span.quote, match_start: span.start_char, match_end: span.end_char },
    };
    window.getSelection()?.removeAllRanges();
    switchView('raw');
    mark.focus({ preventScroll: true });
    mark.scrollIntoView({ block: 'center' });
    setStatus(`Verified passage · Line ${span.source_line} · ${context.jobId}`);
}

async function findInPage(start = 0, previous = []) {
    if (!state.currentJobId || state.currentMarkdown === null || elements.readerPanel.hidden) return;
    const query = elements.readerQuery.value;
    if (!query.trim()) {
        invalidateReaderQuery();
        return;
    }
    const caseSensitive = elements.readerCase.checked;
    const context = readerRequest('Finding matching passages…');
    try {
        context.digest = await exportDigest(new TextEncoder().encode(context.markdown));
        context.signal.throwIfAborted();
        const data = await postCaptureQuery(context.jobId, 'find', {
            query, case_sensitive: caseSensitive, start_char: start, limit: READER_FIND_LIMIT,
            context_chars: 80, markdown_sha256: context.digest,
        }, context.signal);
        if (!readerStillCurrent(context)) return;
        if (data.job_id !== context.jobId || data.markdown_sha256 !== context.digest ||
            data.query !== query || data.case_sensitive !== caseSensitive || data.start_char !== start ||
            !Array.isArray(data.matches) || data.matches.length > READER_FIND_LIMIT) {
            throw new Error('The find response does not match this capture. Reopen it and search again.');
        }
        let end = start;
        for (const match of data.matches) {
            readerSpanOffset(context.markdown, match);
            if (match.start_char < end) throw new Error('The find results are out of source order.');
            end = match.end_char;
        }
        const next = data.next_start_char;
        if (next != null && (!data.matches.length || !Number.isSafeInteger(next) || next < end || next <= start)) {
            throw new Error('The next result position is invalid.');
        }
        readerPage = { ...context, mode: 'find', start, previous, data };
        const first = previous.length * READER_FIND_LIMIT + 1;
        elements.readerStatus.textContent = (data.matches.length
            ? `Matches ${first}–${first + data.matches.length - 1}${next != null ? ' · More results available' : ' · End of results'}`
            : 'No matching visible text in this capture.') +
            (data.partial ? ' · The original capture may be incomplete.' : '') +
            (data.warnings?.length ? ` ${data.warnings.join(' ')}` : '');
        for (const match of data.matches) {
            const item = document.createElement('li');
            const button = textNode('button', match.context);
            button.type = 'button';
            button.className = 'reader-match';
            button.append(textNode('small', `Line ${match.source_line} · Open exact occurrence`));
            button.addEventListener('click', () => highlightReaderSpan(context, match));
            item.append(button);
            elements.readerResults.append(item);
        }
        elements.readerPrevious.disabled = !previous.length;
        elements.readerPrevious.onclick = () => findInPage(previous.at(-1), previous.slice(0, -1));
        elements.readerNext.disabled = next == null;
        elements.readerNext.onclick = () => findInPage(next, [...previous, start]);
    } catch (error) {
        if (readerStillCurrent(context)) elements.readerStatus.textContent = `Could not find text. ${error.message}`;
    }
}

async function loadReaderContents() {
    const context = readerRequest('Reading the captured headings…');
    try {
        context.digest = await exportDigest(new TextEncoder().encode(context.markdown));
        context.signal.throwIfAborted();
        const response = await fetch(`/jobs/${encodeURIComponent(context.jobId)}/sections`, {
            headers: authHeaders(), signal: context.signal, cache: 'no-store', redirect: 'error',
        });
        if (!response.ok) throw new Error(`Could not read headings (HTTP ${response.status}).`);
        const data = await response.json();
        if (!readerStillCurrent(context)) return;
        if (data.job_id !== context.jobId || data.markdown_sha256 !== context.digest || !Array.isArray(data.sections)) {
            throw new Error('This capture changed. Reopen it before using the contents.');
        }
        let sourceChars = 0;
        for (const _character of context.markdown) sourceChars++;
        let end = -1;
        for (const section of data.sections) {
            if (!Number.isSafeInteger(section.start_char) || section.start_char <= end ||
                !Number.isSafeInteger(section.body_start_char) || section.body_start_char <= section.start_char ||
                section.body_start_char > sourceChars ||
                !Number.isSafeInteger(section.occurrence) || section.occurrence < 0 ||
                !Number.isInteger(section.level) || section.level < 1 || section.level > 6 ||
                typeof section.heading !== 'string' || !section.heading) {
                throw new Error('A heading has no valid source position.');
            }
            end = section.start_char;
        }
        readerPage = { ...context, mode: 'toc', sections: data.sections };
        renderReaderContents(0);
    } catch (error) {
        if (readerStillCurrent(context)) elements.readerStatus.textContent = `Could not read contents. ${error.message}`;
    }
}

function renderReaderContents(offset) {
    const context = readerPage;
    if (!context || context.mode !== 'toc' || !readerStillCurrent(context)) return;
    context.navigation = (context.navigation || 0) + 1;
    const sections = context.sections.slice(offset, offset + READER_TOC_LIMIT);
    elements.readerResults.replaceChildren();
    elements.readerStatus.textContent = sections.length
        ? `Headings ${offset + 1}–${offset + sections.length} of ${context.sections.length}`
        : 'This capture has no article headings.';
    sections.forEach((section, index) => {
        const item = document.createElement('li');
        const button = textNode('button', section.heading);
        button.type = 'button';
        button.className = 'reader-section';
        button.style.setProperty('--reader-level', section.level);
        button.append(textNode('small', `Level ${section.level}${section.occurrence ? ` · Occurrence ${section.occurrence + 1}` : ''}`));
        button.addEventListener('click', () => jumpReaderHeading(context, section, offset + index));
        item.append(button);
        elements.readerResults.append(item);
    });
    elements.readerPrevious.disabled = offset === 0;
    elements.readerPrevious.onclick = () => renderReaderContents(offset - READER_TOC_LIMIT);
    elements.readerNext.disabled = offset + sections.length >= context.sections.length;
    elements.readerNext.onclick = () => renderReaderContents(offset + READER_TOC_LIMIT);
}

async function jumpReaderHeading(context, section, index) {
    if (!readerStillCurrent(context)) return;
    const navigation = context.navigation = (context.navigation || 0) + 1;
    try {
        const params = new URLSearchParams({ occurrence: section.occurrence, markdown_sha256: context.digest });
        const response = await fetch(`/jobs/${encodeURIComponent(context.jobId)}/headings/${encodeURIComponent(section.heading)}?${params}`, {
            headers: authHeaders(), signal: context.signal, cache: 'no-store', redirect: 'error',
        });
        if (!response.ok) throw new Error(response.status === 409
            ? 'This capture changed. Reopen it before following a heading.' : `Heading unavailable (HTTP ${response.status}).`);
        const data = await response.json();
        if (!readerStillCurrent(context) || context.navigation !== navigation) return;
        if (data.job_id !== context.jobId || data.markdown_sha256 !== context.digest ||
            data.start_char !== section.start_char || data.body_start_char !== section.body_start_char ||
            data.heading !== section.heading || data.occurrence !== section.occurrence) {
            throw new Error('The heading no longer matches this capture.');
        }
        const headings = Array.from(elements.renderedContent.children).filter(node => /^H[1-6]$/.test(node.tagName));
        const normalize = text => text.replace(/\s+/g, ' ').trim();
        const mapped = context.sections.slice(0, index + 1).every((item, position) =>
            headings[position]?.tagName === `H${item.level}` &&
            normalize(headings[position].textContent) === normalize(item.heading));
        if (state.currentView === 'rendered' && mapped) {
            readerHit = { jobId: context.jobId, markdown: context.markdown, hit: null };
            window.getSelection()?.removeAllRanges();
            updateCitationControl();
            elements.renderedContent.querySelectorAll('.reader-target').forEach(node => node.classList.remove('reader-target'));
            const heading = headings[index];
            heading.classList.add('reader-target');
            heading.tabIndex = -1;
            heading.focus({ preventScroll: true });
            heading.scrollIntoView({ block: 'start' });
            setStatus(`Heading: ${section.heading} · Occurrence ${section.occurrence + 1}`);
        } else {
            const start = markdownOffset(context.markdown, section.start_char);
            const end = markdownOffset(context.markdown, section.body_start_char);
            highlightReaderSpan(context, {
                quote: context.markdown.slice(start, end), start_char: section.start_char,
                end_char: section.body_start_char, source_line: context.markdown.slice(0, start).split('\n').length,
            });
        }
    } catch (error) {
        if (readerStillCurrent(context) && context.navigation === navigation) {
            elements.readerStatus.textContent = `Could not open heading. ${error.message}`;
        }
    }
}

async function postCaptureQuery(jobId, action, body, signal) {
    const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/${action}`, {
        method: 'POST', headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(body), signal, redirect: 'error', cache: 'no-store',
    });
    if (!response.ok) {
        const { detail } = await response.json().catch(() => ({}));
        throw new Error(detail?.message || (typeof detail === 'string' && detail) || `HTTP ${response.status}`);
    }
    return response.json();
}

function clearSourceImage() {
    sourceController?.abort();
    sourceController = null;
    if (sourceObjectUrl) URL.revokeObjectURL(sourceObjectUrl);
    sourceObjectUrl = null;
    const citationDownload = document.getElementById('citation-download');
    if (citationDownload) {
        citationDownload.hidden = true;
        citationDownload.onclick = null;
    }
    const download = document.getElementById('source-download');
    if (download) {
        download.disabled = true;
        download.onclick = null;
    }
    document.getElementById('source-content').textContent = '';
    document.getElementById('source-status').textContent = '';
}

function closeSource() {
    if (!elements.sourceDialog?.open && !sourceController) return;
    if (elements.sourceDialog.open) elements.sourceDialog.close();
    clearSourceImage();
    const controls = document.getElementById('source-controls');
    if (controls) {
        controls.hidden = true;
        controls.onsubmit = null;
        document.getElementById('source-prev').onclick = null;
        document.getElementById('source-next').onclick = null;
        document.getElementById('source-position').value = '';
        document.getElementById('source-position').removeAttribute('max');
        document.getElementById('source-count').textContent = '';
    }
}

async function displaySourceImage(blob, citation, signal) {
    signal.throwIfAborted();
    sourceObjectUrl = URL.createObjectURL(blob);
    const image = document.createElement('img');
    image.alt = `Verified screenshot from tile ${citation.tile_index}`;
    image.src = sourceObjectUrl;
    await image.decode();
    signal.throwIfAborted();
    const frame = document.createElement('figure');
    frame.append(image);
    if (['dom_element', 'ocr_line'].includes(citation.support)) frame.append(sourceHighlight(citation, image.naturalHeight));
    document.getElementById('source-content').append(frame);
}

async function loadSourceIndex(jobId, markdown, signal) {
    const root = `/jobs/${encodeURIComponent(jobId)}`;
    const options = { signal, headers: authHeaders(), cache: 'no-store', redirect: 'error' };
    const read = async (path, label) => readSourceBytes(await fetch(root + path, options), signal, 8, label);
    const [manifestBytes, indexBytes] = await Promise.all([
        read('/manifest.json', 'Capture manifest'),
        read('/artifact/artifact/artifacts.json', 'Screenshot index'),
    ]);
    const decoder = new TextDecoder('utf-8', { fatal: true });
    const manifest = JSON.parse(decoder.decode(manifestBytes));
    const hashes = manifest.artifact_sha256;
    const published = hashes && Object.keys(hashes).length > 0;
    if (published) {
        const [textHash, indexHash] = await Promise.all([
            exportDigest(new TextEncoder().encode(markdown)), exportDigest(indexBytes),
        ]);
        if (hashes['out.md'] !== textHash || hashes['artifact/artifacts.json'] !== indexHash) {
            throw new Error('The open Markdown or screenshot index differs from the saved capture.');
        }
    }
    const tiles = JSON.parse(decoder.decode(indexBytes));
    if (!Array.isArray(tiles) || !tiles.length) throw new Error('No screenshots were retained for this capture.');
    if (manifest.tiles_total != null && tiles.length !== manifest.tiles_total) {
        throw new Error('The screenshot index has an unexpected number of images.');
    }
    return { tiles, published, pdf: manifest.browser_transport === 'pdfium' };
}

async function openSourceGallery() {
    const jobId = state.currentJobId;
    if (!jobId || state.currentMarkdown === null) return;
    closeSource();
    sourceController = new AbortController();
    const { signal } = sourceController;
    const status = document.getElementById('source-status');
    const prev = document.getElementById('source-prev');
    const next = document.getElementById('source-next');
    const position = document.getElementById('source-position');
    const download = document.getElementById('source-download');
    const controls = document.getElementById('source-controls');
    status.textContent = 'Checking the saved capture…';
    elements.sourceDialog.showModal();
    try {
        const { tiles, published, pdf } = await loadSourceIndex(jobId, state.currentMarkdown, signal);
        signal.throwIfAborted();
        document.getElementById('source-count').textContent = tiles.length;
        position.max = tiles.length;
        controls.hidden = false;

        // Fetch just the visible image, releasing the previous one even when
        // the user advances while its bytes are still in flight.
        async function show(index) {
            if (!Number.isInteger(index) || index < 0 || index >= tiles.length) return;
            clearSourceImage();
            sourceController = new AbortController();
            const { signal: imageSignal } = sourceController;
            position.value = index + 1;
            prev.disabled = index === 0;
            next.disabled = index + 1 === tiles.length;
            prev.onclick = () => show(index - 1);
            next.onclick = () => show(index + 1);
            status.textContent = 'Verifying screenshot…';
            try {
                const tile = tiles[index];
                const blob = await verifiedTile(jobId, tile, authHeaders(), imageSignal);
                await displaySourceImage(blob, { tile_index: tile.index }, imageSignal);
                imageSignal.throwIfAborted();
                const label = pdf ? `PDF page ${tile.index + 1}` : `Web page tile ${tile.index}`;
                status.textContent = `${label} · ` + (published
                    ? 'Verified against the saved capture.'
                    : 'Image hash verified. This older capture has no published Markdown hash.');
                download.onclick = () => downloadDocument(blob, `${jobId}-tile-${tile.index}`, 'png');
                download.disabled = false;
            } catch (error) {
                if (!imageSignal.aborted) status.textContent = `Cannot show screenshot. ${error.message}`;
            }
        }
        controls.onsubmit = event => {
            event.preventDefault();
            show(position.valueAsNumber - 1);
        };
        await show(0);
    } catch (error) {
        if (!signal.aborted) status.textContent = `Cannot open source images. ${error.message}`;
    }
}

function selectedTextRange() {
    const selection = window.getSelection?.();
    if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return null;
    const range = selection.getRangeAt(0);
    const root = state.currentView === 'raw' ? elements.rawContent : elements.renderedContent;
    return root.contains(range.commonAncestorContainer) ? range : null;
}

function currentSearchHit() {
    if (readerHit?.jobId === state.currentJobId && readerHit.markdown === state.currentMarkdown) return readerHit.hit;
    const entry = state.history[state.currentIndex];
    return entry?.savedJobId === state.currentJobId ? entry.hit : null;
}

function updateCitationControl() {
    if (!elements.citeBtn) return;
    const ready = state.currentJobId && state.currentMarkdown !== null;
    const selected = ready && selectedTextRange();
    elements.citeBtn.hidden = !ready || (!selected && !currentSearchHit());
    elements.citeBtn.textContent = selected ? 'Verify selection' : 'Verify match';
}

function verifySelectedText() {
    const markdown = state.currentMarkdown;
    if (markdown === null || !state.currentJobId) return;
    const range = selectedTextRange();
    if (!range) {
        const hit = currentSearchHit();
        if (hit) inspectExcerpt(state.currentJobId, hit.markdown_sha256, {
            quote: hit.quote, start_char: hit.match_start, end_char: hit.match_end,
        });
        return;
    }
    const raw = range.toString();
    const quote = raw.trim();
    if (!quote || quote.length > 16384 || Array.from(quote).length > 8192) {
        setStatus('Select between 1 and 8,192 characters of article text.');
        return;
    }
    let offset = -1;
    if (state.currentView === 'raw') {
        // Preserve the selected occurrence even if syntax highlighting splits
        // it across spans or the same sentence occurs on several PDF pages.
        const before = document.createRange();
        before.selectNodeContents(elements.rawContent);
        before.setEnd(range.startContainer, range.startOffset);
        const prefix = before.toString();
        const index = prefix.length + raw.indexOf(quote);
        if (markdown.startsWith(prefix) && markdown.startsWith(quote, index)) offset = index;
    } else {
        const visible = elements.renderedContent.textContent;
        const index = markdown.indexOf(quote);
        if (index >= 0 && index === markdown.lastIndexOf(quote) &&
            visible.indexOf(quote) === visible.lastIndexOf(quote)) offset = index;
    }
    if (offset < 0) {
        setStatus('This passage is repeated or formatted. Select its exact occurrence in the raw Markdown view.');
        return;
    }
    let start = 0;
    for (let units = 0; units < offset; start++) {
        units += markdown.codePointAt(units) > 0xffff ? 2 : 1;
    }
    inspectExcerpt(state.currentJobId, null, {
        quote, start_char: start, end_char: start + Array.from(quote).length,
    });
}

async function inspectExcerpt(jobId, hash, span) {
    closeSource();
    sourceController = new AbortController();
    const { signal } = sourceController;
    const status = document.getElementById('source-status');
    status.textContent = 'Checking the excerpt and screenshot…';
    document.getElementById('source-content').append(textNode('blockquote', span.quote));
    elements.sourceDialog.showModal();
    try {
        hash ??= await exportDigest(new TextEncoder().encode(state.currentMarkdown));
        signal.throwIfAborted();
        const citation = await postCaptureQuery(jobId, 'cite', {
            span: span.quote, start_char: span.start_char, markdown_sha256: hash,
        }, signal);
        const blob = await verifiedCitationTile(citation, jobId, hash, span, authHeaders(), signal);
        await displaySourceImage(blob, citation, signal);
        signal.throwIfAborted();
        const tile = citation.page_number ? `Page ${citation.page_number}` : `Tile ${citation.tile_index}`;
        const download = document.getElementById('citation-download');
        download.hidden = false;
        download.onclick = () => downloadDocument(
            new Blob([JSON.stringify(citation, null, 2) + '\n'], { type: 'application/json' }),
            `${jobId}-citation-${citation.start_char}`, 'json',
        );
        status.textContent = `${jobId} · ${tile} · ` + (['dom_element', 'ocr_line'].includes(citation.support)
            ? 'The highlighted band matches the excerpt.'
            : 'Verified screenshot. The exact position of the text is unknown.');
    } catch (error) {
        if (!signal.aborted) status.textContent = `Source could not be verified. ${error.message}`;
    }
}

function closeComparison() {
    closeSource();
    if (elements.compareDialog.open) elements.compareDialog.close();
    comparisonController?.abort();
    comparisonController = null;
    document.getElementById('compare-status').textContent = '';
    document.getElementById('compare-content').textContent = '';
    document.getElementById('compare-previous').onclick = null;
    document.getElementById('compare-next').onclick = null;
}

function renderComparison(data, content) {
    const { added, removed, changed, unchanged } = data.counts;
    const labels = { a: 'Selected', b: 'Open' };
    const headings = document.createElement('div');
    headings.className = 'compare-pair';
    for (const side of ['a', 'b']) {
        const title = document.createElement('div');
        title.append(textNode('strong', `${labels[side]} · ${data[side + '_job_id']}`),
            textNode('p', data[side + '_url']), textNode('small', `${data[side + '_word_count']} words`));
        headings.append(title);
    }
    content.append(headings, textNode('p',
        `${changed} changed · ${added} added · ${removed} removed · ${unchanged} unchanged`));
    if (data.partial) content.append(textNode('strong', 'One or both captures may be incomplete.'));
    for (const warning of data.warnings) content.append(textNode('p', warning));
    for (const [label, links] of [['Added links', data.links_b_only], ['Removed links', data.links_a_only]]) {
        if (!links.length) continue;
        const details = document.createElement('details');
        details.append(textNode('summary', `${label} (${links.length})`), textNode('p', links.join('\n')));
        content.append(details);
    }
    for (const section of data.sections) {
        const number = section.occurrence ? ` (${section.occurrence + 1})` : '';
        content.append(textNode('h3', `${section.state} · ${section.heading || 'Introduction'}${number}`));
        const pair = document.createElement('div');
        pair.className = 'compare-pair';
        for (const side of ['a', 'b']) {
            const span = section[side + '_source'];
            const column = document.createElement('div');
            pair.append(column);
            if (!span && !section[side + '_chars']) continue;
            column.append(textNode('small', labels[side] + (span ? ` · Line ${span.source_line}` : '')));
            column.append(textNode('blockquote', span?.quote || 'No visible excerpt available.'));
            if (span?.tile_index == null) continue;
            const button = textNode('button', 'Show source');
            button.type = 'button';
            button.className = 'export-btn';
            button.addEventListener('click', () => inspectExcerpt(
                data[side + '_job_id'], data[side + '_markdown_sha256'], span,
            ));
            column.append(button);
        }
        content.append(pair);
    }
}

async function compareCaptures(selectedId, offset = 0, revisions = null) {
    const openId = state.currentJobId;
    if (!openId || state.currentMarkdown === null) return;
    comparisonController?.abort();
    comparisonController = new AbortController();
    const { signal } = comparisonController;
    const limit = 10;
    const status = document.getElementById('compare-status');
    const content = document.getElementById('compare-content');
    const previous = document.getElementById('compare-previous');
    const next = document.getElementById('compare-next');
    previous.disabled = next.disabled = true;
    content.replaceChildren();
    status.textContent = 'Comparing saved captures…';
    if (!elements.compareDialog.open) elements.compareDialog.showModal();
    try {
        // Bind the first page to the Markdown visible in this tab, then pin
        // both revisions so paging cannot quietly mix two different results.
        if (!globalThis.crypto?.subtle) throw new Error('Verifying revisions needs HTTPS or localhost.');
        const pins = revisions || { b_markdown_sha256: await exportDigest(new TextEncoder().encode(state.currentMarkdown)) };
        signal.throwIfAborted();
        const data = await postCaptureQuery(selectedId, 'diff', {
            other_job_id: openId, changes_only: true, limit, offset, max_chars_per_section: 420, ...pins,
        }, signal);
        signal.throwIfAborted();
        const { a_markdown_sha256, b_markdown_sha256 } = data;
        if (data.a_job_id !== selectedId || data.b_job_id !== openId || data.offset !== offset ||
            !/^[a-f0-9]{64}$/.test(a_markdown_sha256) || b_markdown_sha256 !== pins.b_markdown_sha256 ||
            (revisions && a_markdown_sha256 !== pins.a_markdown_sha256)) {
            throw new Error('The comparison does not match the selected captures.');
        }
        renderComparison(data, content);
        content.scrollTop = 0;
        status.textContent = data.total ? `Changes ${offset + 1}–${offset + data.sections.length} of ${data.total}`
            : 'No section changes.';
        const hashes = { a_markdown_sha256, b_markdown_sha256 };
        previous.disabled = offset === 0;
        next.disabled = data.next_offset == null;
        previous.onclick = () => compareCaptures(selectedId, Math.max(0, offset - limit), hashes);
        next.onclick = () => compareCaptures(selectedId, data.next_offset, hashes);
    } catch (error) {
        if (signal.aborted) return;
        content.replaceChildren();
        status.textContent = `Could not compare. ${error.message}`;
    }
}

async function handleBack() {
    const entry = state.goBack();
    if (entry) {
        await loadUrl(entry.url, { ...entry, skipHistory: true });
    }
}

async function handleForward() {
    const entry = state.goForward();
    if (entry) {
        await loadUrl(entry.url, { ...entry, skipHistory: true });
    }
}

async function handleRefresh() {
    if (state.currentUrl) {
        // Clear client cache and instruct backend to bypass server cache (reuse_cache: false)
        await loadUrl(state.currentUrl, { skipHistory: true, reuseCache: false });
    }
}

async function handleGo() {
    const input = elements.urlInput.value.trim();
    if (!input) {
        return;
    }

    const url = normalizeInput(input);
    await loadUrl(url);
}

function closeReprocess() {
    if (elements.reprocessDialog?.open) elements.reprocessDialog.close();
    const source = document.getElementById('reprocess-source');
    if (source) source.textContent = '';
}

function openReprocess() {
    if (!state.currentJobId || state.captureActive || state.history[state.currentIndex]?.reprocessAvailable === false) return;
    const policy = document.getElementById('reprocess-policy');
    policy.replaceChildren(new Option('Use original OCR settings', ''));
    for (const option of elements.ocrPolicy.options) {
        if (option.value) policy.append(new Option(option.textContent, option.value));
    }
    document.getElementById('reprocess-source').textContent = `Source · ${state.currentJobId}`;
    elements.reprocessDialog.showModal();
}

function startReprocess(event) {
    event.preventDefault();
    if (!elements.reprocessDialog.open || !state.currentJobId || state.captureActive) return;
    const choice = document.getElementById('reprocess-policy').value;
    const source = state.history[state.currentIndex];
    const sourceJobId = state.currentJobId;
    if (!source || source.reprocessAvailable === false) return;
    // Back must reopen the parent by ID even after the live cache expires.
    // If OCR failed, keep the parent's failure tied to that job as well.
    source.savedJobId = sourceJobId;
    closeReprocess();
    loadUrl(source.url, {
        mode: source.mode, ocrPolicy: choice || source.ocrPolicy,
        reprocess: newReprocessOperation(sourceJobId, choice),
    });
}

async function handleRetry() {
    if (state.currentUrl) {
        const pending = state.pendingCapture;
        const entry = state.history[state.currentIndex];
        if (entry?.reprocess) {
            const op = entry.reprocess;
            const retry = ['FAILED', 'CANCELLED'].includes(op.state)
                ? newReprocessOperation(op.sourceJobId, op.payload.ocr_policy) : op;
            await loadUrl(entry.url, { ...entry, reprocess: retry, skipHistory: true });
        } else if (entry?.savedJobId) {
            await loadUrl(entry.url, { ...entry, skipHistory: true });
        } else if (pending && !['FAILED', 'CANCELLED'].includes(pending.state) && pending.payload.url === state.currentUrl) {
            await loadUrl(state.currentUrl, { skipHistory: true, resumeCapture: pending });
        } else {
            await loadUrl(state.currentUrl, { ...entry, skipHistory: true, reuseCache: false });
        }
    }
}

async function handleStopCapture() {
    const jobId = state.currentJobId;
    const controller = navigationController;
    if (!jobId || !state.captureActive || state.cancelRequested || !controller) return;
    state.cancelRequested = true;
    updateCaptureControls('Requesting cancellation…');
    try {
        const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/cancel`, {
            method: 'POST',
            headers: authHeaders(),
            signal: controller.signal,
        });
        if (!response.ok) {
            let detail;
            try {
                const body = await response.json();
                detail = typeof body.detail === 'string' ? body.detail : body.detail?.message;
            } catch { /* The HTTP status is sufficient when no error body is available. */ }
            throw new Error(detail || `HTTP ${response.status}`);
        }
        const snapshot = await response.json();
        controller.signal.throwIfAborted();
        if (navigationController !== controller || state.currentJobId !== jobId || !state.captureActive) return;
        if (snapshot.state?.toUpperCase() === 'DONE') {
            state.captureActive = false;
            updateCaptureControls('Capture completed before cancellation. Loading the final result…');
        } else {
            updateCaptureControls('Cancellation requested. Waiting for capture work to stop…');
        }
        // Admitted writes may still be draining. Keep polling the canonical
        // state instead of treating a cancellation acknowledgement as terminal.
    } catch (error) {
        if (controller.signal.aborted || navigationController !== controller || state.currentJobId !== jobId || !state.captureActive) return;
        state.cancelRequested = false;
        updateCaptureControls(`Could not stop capture: ${error.message}. You can retry.`);
    }
}

// ============================================================================
// URL PROCESSING
// ============================================================================

function normalizeInput(input) {
    // Check if it's a URL
    if (input.match(/^https?:\/\//i)) {
        return input;
    }

    // Check if it looks like a domain
    if (input.match(/^[a-z0-9]+([\-\.]{1}[a-z0-9]+)*\.[a-z]{2,}(:[0-9]{1,5})?(\/.*)?$/i)) {
        return 'https://' + input;
    }

    // Otherwise, treat as search query
    return GOOGLE_SEARCH_URL + encodeURIComponent(input);
}

// ============================================================================
// MAIN LOAD FUNCTION
// ============================================================================

async function verifiedExcerptOffset(markdown, hit) {
    const digest = await exportDigest(new TextEncoder().encode(markdown));
    if (digest !== hit.markdown_sha256) throw new Error('This capture changed. Search again for the current text.');
    // API offsets count Unicode code points. Convert to UTF-16 without
    // materializing an array of every character in a multi-megabyte document.
    let index = 0, units = 0;
    for (const character of markdown) {
        if (index === hit.match_start) break;
        units += character.length;
        index++;
    }
    if (index !== hit.match_start || !hit.quote || !markdown.startsWith(hit.quote, units) ||
        index + Array.from(hit.quote).length !== hit.match_end) {
        throw new Error('The saved passage could not be verified. Search again.');
    }
    return units;
}

async function loadUrl(url, options = {}) {
    closeDataInspector();
    if (elements.crawlDialog?.open) closeCrawls();
    closeReader();
    readerHit = null;
    const { skipHistory = false, reuseCache = true, resumeCapture = null, savedJobId = null } = options;
    const reprocess = options.reprocess || null;
    if (elements.reprocessDialog?.open) closeReprocess();
    // A lost admission response must recover the original request even when
    // the selector has since changed. Keep history and the cache on that mode.
    const mode = resumeCapture ? (resumeCapture.payload.capture_mode || 'screenshot')
        : (options.mode || elements.captureMode.value || 'screenshot');
    const ocrPolicy = resumeCapture ? (resumeCapture.payload.ocr_policy || '')
        : (options.ocrPolicy ?? elements.ocrPolicy.value ?? '');
    elements.captureMode.value = mode;
    elements.ocrPolicy.value = ocrPolicy;
    if (!reuseCache) state.cache.delete(JSON.stringify([mode, ocrPolicy, url]));
    navigationController?.abort();
    if (elements.savedDialog.open) closeSavedCaptures();
    resetCaptureControls();
    const controller = new AbortController();
    navigationController = controller;
    const signal = controller.signal;
    state.currentJobId = null;
    state.pendingCapture = resumeCapture;

    state.currentMarkdown = null;
    state.currentPreview = null;
    clearExports();

    // Update URL input
    elements.urlInput.value = url;

    // Update history
    const entry = { url, mode, ocrPolicy, savedJobId, hit: options.hit, reprocess, markdownSha256: options.markdownSha256 };
    if (!skipHistory) {
        state.pushEntry(entry);
    } else if (state.currentIndex >= 0) {
        state.history[state.currentIndex] = entry;
    }
    state.currentUrl = url;

    // Update navigation buttons
    updateNavigationButtons();

    // Hide error view
    hideError();

    // Check cache first
    // Profile state may be refreshed by another tab or capture. Let the server
    // compare the current revision before reusing an authenticated result.
    const cached = !savedJobId && !resumeCapture && !reprocess && reuseCache && !elements.profileSelect?.value
        ? state.getCached(url, mode, ocrPolicy) : null;
    if (cached) {
        state.currentJobId = cached.jobId;
        setStatus(`Loaded from cache: ${url}`);
        displayMarkdown(cached.markdown);
        setLoading(false);
        return;
    }

    // Start loading
    try {
        if (savedJobId) {
            setLoading(true, 'Opening saved capture…');
            const [markdown, settings] = await Promise.all([
                fetchMarkdown(savedJobId, signal),
                savedCaptureSettings(savedJobId, signal),
            ]);
            signal.throwIfAborted();
            if (entry.markdownSha256 && await exportDigest(new TextEncoder().encode(markdown)) !== entry.markdownSha256) {
                throw new Error('The restored Markdown does not match the import receipt.');
            }
            signal.throwIfAborted();
            const offset = entry.hit ? await verifiedExcerptOffset(markdown, entry.hit) : null;
            signal.throwIfAborted();
            Object.assign(entry, settings);
            elements.captureMode.value = entry.mode;
            elements.ocrPolicy.value = entry.ocrPolicy;
            state.currentJobId = savedJobId;
            displayMarkdown(markdown);
            setLoading(false);
            if (offset !== null) {
                const mark = textNode('mark', entry.hit.quote);
                elements.rawContent.replaceChildren(
                    markdown.slice(0, offset), mark, markdown.slice(offset + entry.hit.quote.length),
                );
                switchView('raw');
                mark.scrollIntoView({ block: 'center' });
                setStatus(`Verified match · Line ${entry.hit.line_number} · ${savedJobId}`);
            } else {
                setStatus(`Saved capture ${savedJobId} · ${url}`);
            }
            return;
        }
        setLoading(true, reprocess ? 'Verifying saved images…' : 'Submitting capture job...');
        setStatus(`Loading: ${url}`);

        // Retain the original options and operation key before the first POST.
        // A lost response is uncertain admission, including an HTTP 5xx from a
        // proxy. Retry must recover this operation without changing cache policy.
        const operation = reprocess || resumeCapture || newCaptureOperation(url, reuseCache, mode, ocrPolicy);
        state.pendingCapture = operation;
        const jobId = operation.jobId || await submitCaptureJob(operation, signal);
        signal.throwIfAborted();
        operation.jobId = jobId;
        state.currentJobId = jobId;
        state.captureActive = true;
        updateCaptureControls();

        setStatus(`Job ${jobId} submitted, waiting for completion...`);

        // Poll for completion
        const job = await pollJobCompletion(jobId, signal);

        // Fetch markdown
        setLoading(true, 'Fetching markdown...');
        const markdown = await fetchMarkdown(jobId, signal);
        signal.throwIfAborted();

        if (reprocess) {
            entry.savedJobId = jobId;
            entry.reprocess = null;
        } else {
            state.setCached(url, markdown, jobId, mode, ocrPolicy);
        }

        // Display
        displayMarkdown(markdown);
        state.pendingCapture = null;
        resetCaptureControls();
        setStatus(reprocess ? `Reran OCR · ${jobId} · from ${reprocess.sourceJobId}`
            : job.cache_hit ? `Successfully loaded a saved copy, up to 24 hours old. Refresh to load the page again: ${url}`
                : `Successfully loaded: ${url}`);
        setLoading(false);

    } catch (error) {
        if (signal.aborted) return;
        resetCaptureControls();
        updateReprocessButton();
        if (savedJobId) {
            showError('Could not open saved capture', error.message);
            setLoading(false);
            return;
        }
        const stopped = error instanceof CaptureStoppedError;
        if (!stopped) console.error('Failed to load URL:', error);
        if (state.currentPreview?.markdown) {
            displayMarkdownPreview(state.currentPreview);
            setStatus((stopped ? 'Capture stopped: ' : 'Capture incomplete: ') + error.message);
        } else {
            showError(stopped ? 'Capture stopped' : reprocess ? 'Could not rerun OCR' : 'Failed to load page', error.message);
            if (stopped) setStatus('Capture stopped. No finalized Markdown was saved.');
        }
        setLoading(false);
    }
}

// ============================================================================
// API CALLS
// ============================================================================

async function savedCaptureSettings(jobId, signal) {
    const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/manifest.json`, {
        headers: authHeaders(), signal, cache: 'no-store',
    });
    // Older captures can retain Markdown after the manifest has been pruned.
    const manifest = response.ok ? await response.json() : {};
    const request = manifest.request_options || {};
    const mode = request.capture_mode || (manifest.browser_transport === 'pdfium' ? 'pdf' : 'screenshot');
    const ocrPolicy = String(request.ocr_policy ?? manifest.requested_ocr_policy ??
        (['focr', 'tesseract'].includes(manifest.backend_id) ? manifest.backend_id : '')).toLowerCase();
    // Only restore supported controls. A saved login remains a user's explicit choice.
    return {
        mode: Array.from(elements.captureMode.options).some(o => o.value === mode) ? mode : 'screenshot',
        ocrPolicy: Array.from(elements.ocrPolicy.options).some(o => o.value === ocrPolicy) ? ocrPolicy : '',
        reprocessAvailable: manifest.bundle_import?.reprocess_available !== false,
    };
}

function newCaptureOperation(url, reuseCache, mode, ocrPolicy) {
    const payload = { url, reuse_cache: reuseCache };
    if (mode !== 'screenshot') payload.capture_mode = mode;
    if (ocrPolicy) payload.ocr_policy = ocrPolicy;
    if (elements.profileSelect?.value) payload.profile_id = elements.profileSelect.value;
    return newOperation(payload);
}

function newReprocessOperation(sourceJobId, policy) {
    return { ...newOperation(policy ? { ocr_policy: policy } : {}), sourceJobId };
}

function newOperation(payload) {
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    const key = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    return { key, payload, jobId: null, state: null };
}

async function submitCaptureJob(operation, signal) {
    const path = operation.sourceJobId
        ? `/jobs/${encodeURIComponent(operation.sourceJobId)}/reprocess` : '/jobs';
    const response = await fetch(path, {
        method: 'POST',
        redirect: 'error',
        headers: authHeaders({
            'Content-Type': 'application/json',
            'Idempotency-Key': operation.key,
        }),
        body: JSON.stringify(operation.payload),
        signal,
    });

    if (!response.ok) {
        const text = await response.text();
        throw new Error(text || `HTTP ${response.status}`);
    }

    const data = await response.json();
    if (operation.sourceJobId) {
        if (data?.original_job_id !== operation.sourceJobId || !/^[a-f0-9]{64}$/.test(data.source_checkpoint_sha256) ||
            typeof data.new_job_id !== 'string' || !data.new_job_id.trim() || data.new_job_id === operation.sourceJobId) {
            throw new Error('Could not verify the saved-image job receipt.');
        }
        return data.new_job_id;
    }
    if (typeof data?.id !== 'string' || !data.id.trim()) {
        throw new Error('No valid job ID in response');
    }

    return data.id;
}

async function pollJobCompletion(jobId, signal) {
    let attempts = 0;
    let previewSequence = -1;

    while (attempts < MAX_POLL_ATTEMPTS) {
        signal?.throwIfAborted();
        const response = await fetch(`/jobs/${encodeURIComponent(jobId)}`, {
            headers: authHeaders(),
            signal,
        });

        if (!response.ok) {
            throw new Error(`Failed to fetch job status: HTTP ${response.status}`);
        }

        const job = await response.json();
        signal?.throwIfAborted();
        const jobState = job.state?.toUpperCase();
        if (['DONE', 'FAILED', 'CANCELLED'].includes(jobState)) {
            state.captureActive = false;
            if (state.pendingCapture?.jobId === jobId) state.pendingCapture.state = jobState;
            updateCaptureControls();
        }

        // Update progress
        const progress = job.progress || {};
        const done = progress.done || 0;
        const total = progress.total || 0;

        if (total > 0) {
            const percentage = Math.round((done / total) * 100);
            updateProgress(percentage, `${done}/${total} tiles processed`);
        }

        if (jobState === 'DONE') {
            setLoading(true, 'Capture complete!');
            return job;
        }

        if (['OCR_WAITING', 'STITCHING', 'PERSISTING', 'FAILED', 'CANCELLED'].includes(jobState)) {
            try {
                const preview = await fetchMarkdownPreview(jobId, previewSequence, signal);
                signal?.throwIfAborted();
                if (preview && state.currentJobId === jobId) {
                    previewSequence = preview.sequence;
                    displayMarkdownPreview(preview);
                }
            } catch (error) {
                signal?.throwIfAborted();
                // Preview delivery is optional; keep following the canonical job.
                console.warn('Capture preview is temporarily unavailable:', error);
            }
        }
        if (jobState === 'FAILED' || jobState === 'CANCELLED') {
            if (state.currentPreview?.job_id === jobId) {
                state.currentPreview = { ...state.currentPreview, state: jobState };
            }
            if (jobState === 'CANCELLED') {
                throw new CaptureStoppedError(job.error || 'Job cancelled');
            }
            throw new Error(job.error || 'Job failed');
        }

        // Update status message based on current state
        if (jobState) {
            setLoading(true, state.cancelRequested
                ? `Stopping capture — ${jobState}: ${done}/${total} tiles`
                : `${jobState}: ${done}/${total} tiles`);
        }

        // Wait before next poll
        await sleep(POLL_INTERVAL_MS, signal);
        attempts++;
    }

    throw new Error('Job timeout - took longer than expected');
}

async function fetchMarkdownPreview(jobId, after, signal) {
    const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/preview?after=${after}`, {
        headers: authHeaders(),
        signal,
    });
    if (response.status === 204 || response.status === 404) return null;
    if (!response.ok) throw new Error(`Failed to fetch capture preview: HTTP ${response.status}`);
    const preview = await response.json();
    signal?.throwIfAborted();
    return preview;
}

async function fetchMarkdown(jobId, signal) {
    const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/result.md`, {
        headers: authHeaders(),
        cache: 'no-store',
        signal,
    });

    if (!response.ok) {
        // Handle 404 specifically - job might not have markdown yet
        if (response.status === 404) {
            throw new Error(`Markdown not available yet for job ${jobId}`);
        }
        throw new Error(`Failed to fetch markdown: HTTP ${response.status}`);
    }

    // Preserve UTF-8 BOMs and line endings: the imported receipt hashes the
    // original bytes, and source offsets are measured in this exact text.
    const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(await response.arrayBuffer());
    if (!text || text.trim().length === 0) {
        throw new Error('Markdown content is empty');
    }

    return text;
}

// ============================================================================
// DISPLAY FUNCTIONS
// ============================================================================

function displayMarkdownPreview(preview) {
    if (!preview.generation || preview.job_id !== state.currentJobId) return;
    state.currentPreview = preview;
    state.currentMarkdown = null;
    updateExportButtons();
    renderMarkdown(preview.markdown || '');
    const note = document.createElement('p');
    note.className = 'capture-preview-notice';
    note.setAttribute('role', 'status');
    const terminal = ['FAILED', 'CANCELLED'].includes(preview.state);
    note.textContent = terminal
        ? 'Incomplete capture. This provisional OCR text was not finalized.'
        : `Incomplete preview: ${preview.completed_tiles}/${preview.total_tiles} tiles. Text may change during stitching.`;
    if (preview.truncated) note.textContent += ' Preview size limit reached.';
    elements.renderedContent.prepend(note);
    renderRawMarkdown(`<!-- ${note.textContent} -->\n\n${preview.markdown || ''}`);
    showContentView();
}

function displayMarkdown(markdown) {
    state.currentMarkdown = markdown;
    state.currentPreview = null;
    updateExportButtons();
    // Render for both views
    renderMarkdown(markdown);
    renderRawMarkdown(markdown);

    // Show the current active view
    showContentView();
}

function updateReprocessButton() {
    const failed = ['FAILED', 'CANCELLED'].includes(state.pendingCapture?.state);
    if (elements.reprocessBtn) {
        elements.reprocessBtn.hidden = !state.currentJobId || (state.currentMarkdown === null && !failed) ||
            state.history[state.currentIndex]?.reprocessAvailable === false;
    }
}

function updateExportButtons() {
    updateReprocessButton();
    updateCitationControl();
    const disabled = !state.currentJobId || state.currentMarkdown === null || exportController !== null;
    if (elements.readerFind) elements.readerFind.disabled = !state.currentJobId || state.currentMarkdown === null;
    if (elements.readerToc) elements.readerToc.disabled = !state.currentJobId || state.currentMarkdown === null;
    if (elements.dataOpen) elements.dataOpen.disabled = !state.currentJobId || state.currentMarkdown === null;
    if (elements.sourceBtn) elements.sourceBtn.hidden = disabled;
    elements.downloadMdBtn.disabled = disabled;
    if (elements.previewHtmlBtn) elements.previewHtmlBtn.disabled = disabled;
    if (elements.exportPdfBtn) elements.exportPdfBtn.disabled = disabled;
}

function closeExportPreview() {
    elements.exportPreview?.close?.();
    previewExport = null;
    if (elements.exportPreviewFrame) elements.exportPreviewFrame.srcdoc = '';
}

function clearExports() {
    closeSource();
    exportController?.abort();
    exportController = null;
    closeExportPreview();
    updateExportButtons();
}

async function exportDigest(bytes) {
    if (!globalThis.crypto?.subtle) {
        throw new Error('Use HTTPS or localhost to verify the Markdown revision in the browser.');
    }
    const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

async function requireExportResponse(response) {
    if (response.ok) return;
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail?.message || (typeof error.detail === 'string' && error.detail) || `Export request failed (${response.status}).`);
}

function downloadDocument(blob, jobId, format) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `mdwb-${jobId}.${format}`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function exportCapture(format) {
    if (!['html', 'pdf'].includes(format) || !state.currentJobId || state.currentMarkdown === null || exportController) return;
    const jobId = state.currentJobId;
    const controller = new AbortController();
    exportController = controller;
    updateExportButtons();
    setLoading(true, `Rendering ${format.toUpperCase()} export...`);
    try {
        const sourceHash = await exportDigest(new TextEncoder().encode(state.currentMarkdown));
        const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/exports`, {
            method: 'POST', signal: controller.signal,
            headers: authHeaders({ 'Content-Type': 'application/json' }),
            body: JSON.stringify({ format, markdown_sha256: sourceHash })
        });
        await requireExportResponse(response);
        const receipt = await response.json();
        const digestPattern = /^[0-9a-f]{64}$/;
        if (receipt.job_id !== jobId || receipt.format !== format ||
            !digestPattern.test(receipt.source_sha256) || !digestPattern.test(receipt.sha256) ||
            sourceHash !== receipt.source_sha256 ||
            !Number.isInteger(receipt.size_bytes) || receipt.size_bytes <= 0 || receipt.size_bytes > 32 * 1024 * 1024) {
            throw new Error('The export receipt does not match this captured page.');
        }
        // Keep authenticated continuations on this server, independent of URLs in the receipt.
        const download = await fetch(`/jobs/${encodeURIComponent(jobId)}/exports/${format}?markdown_sha256=${receipt.source_sha256}&download=true`, {
            signal: controller.signal, headers: authHeaders()
        });
        await requireExportResponse(download);
        const content = await download.arrayBuffer();
        const digest = await exportDigest(content);
        if (content.byteLength !== receipt.size_bytes || digest !== receipt.sha256) {
            throw new Error('The downloaded export does not match its receipt.');
        }
        controller.signal.throwIfAborted();
        if (state.currentJobId !== jobId) return;
        const blob = new Blob([content], { type: format === 'html' ? 'text/html' : 'application/pdf' });
        if (format === 'html' && elements.exportPreview?.showModal && elements.exportPreviewFrame) {
            // No script, same-origin, forms, popups or top-navigation permissions.
            elements.exportPreviewFrame.setAttribute('sandbox', '');
            elements.exportPreviewFrame.srcdoc = new TextDecoder('utf-8', { fatal: true }).decode(content);
            previewExport = { blob, jobId };
            elements.exportPreview.showModal();
            setStatus('HTML preview ready. Download it from the preview window.');
        } else {
            downloadDocument(blob, jobId, format);
            setStatus(`${format.toUpperCase()} export downloaded.`);
        }
        const omitted = Object.entries({
            unresolved_image: 'Unavailable or external images were omitted.',
            right_to_left_text: 'Right-to-left text is only named here; the HTML export shows it.',
            missing_glyphs: 'Some characters appear as boxes; the HTML export shows them.'
        }).filter(([code]) => receipt.warnings?.includes(code)).map(([, note]) => note);
        if (omitted.length) {
            setStatus(`${format.toUpperCase()} export ready. ${omitted.join(' ')}`);
        }
    } catch (error) {
        if (!controller.signal.aborted) setStatus(`Export failed: ${error.message}`);
    } finally {
        if (exportController === controller) {
            exportController = null;
            updateExportButtons();
            setLoading(false);
        }
    }
}

function renderMarkdown(markdown) {
    // Prefer vendored marked; fall back to the offline parser. Its output needs
    // the sanitizer too: a link inside an image's alt text breaks its quoting.
    markdown = writeInline(markdown);
    const html = typeof marked !== 'undefined' && typeof marked.parse === 'function'
        ? marked.parse(markdown) : parseMarkdownSafe(markdown, state.currentUrl);
    renderSafeHtml(elements.renderedContent, html);
    elements.renderedContent.classList.add('markdown-body');
}

function renderRawMarkdown(markdown) {
    try {
        if (typeof Prism !== 'undefined' && Prism.languages?.markdown) {
            const highlighted = Prism.highlight(markdown, Prism.languages.markdown, 'markdown');
            renderSafeHtml(elements.rawContent, highlighted);
        } else {
            elements.rawContent.innerHTML = highlightMarkdownSafe(markdown);
        }
    } catch (error) {
        console.error('Error highlighting markdown:', error);
        elements.rawContent.textContent = markdown;
    }
}

function switchView(viewName) {
    state.currentView = viewName;
    updateCitationControl();

    if (viewName === 'rendered') {
        elements.renderedBtn.classList.add('active');
        elements.rawBtn.classList.remove('active');
        elements.renderedView.classList.add('active');
        elements.rawView.classList.remove('active');
    } else {
        elements.rawBtn.classList.add('active');
        elements.renderedBtn.classList.remove('active');
        elements.rawView.classList.add('active');
        elements.renderedView.classList.remove('active');
    }
}

function showContentView() {
    // Don't use inline styles - let CSS classes control display
    // Remove any inline display styles that might override CSS
    elements.renderedView.style.display = '';
    elements.rawView.style.display = '';
    elements.errorView.style.display = 'none';

    // Apply current view (this adds/removes .active class)
    switchView(state.currentView);
}

function showError(title, message) {
    elements.errorTitle.textContent = title;
    elements.errorMessage.textContent = message;
    elements.errorView.style.display = 'flex';
    elements.renderedView.style.display = 'none';
    elements.rawView.style.display = 'none';
    setStatus('Error: ' + title);
}

function hideError() {
    elements.errorView.style.display = 'none';
}

// ============================================================================
// UI STATE FUNCTIONS
// ============================================================================

function updateNavigationButtons() {
    elements.backBtn.disabled = !state.canGoBack();
    elements.forwardBtn.disabled = !state.canGoForward();
}

function setStatus(text) {
    elements.statusText.textContent = text;
}

function updateCaptureControls(message = '') {
    if (elements.stopCaptureBtn) {
        elements.stopCaptureBtn.hidden = !state.captureActive;
        elements.stopCaptureBtn.disabled = !state.captureActive || state.cancelRequested;
        elements.stopCaptureBtn.textContent = state.cancelRequested ? 'Stopping…' : 'Stop capture';
    }
    if (elements.captureControlStatus) {
        elements.captureControlStatus.textContent = message;
        elements.captureControlStatus.hidden = !message;
    }
}

function resetCaptureControls() {
    state.captureActive = false;
    state.cancelRequested = false;
    updateCaptureControls();
}

function setLoading(isLoading, message = 'Loading...') {
    if (isLoading) {
        elements.loadingSpinner.style.display = 'flex';
        elements.loadingMessage.textContent = message;
        elements.statusText.style.display = 'none';
        elements.progressContainer.style.display = 'none';
    } else {
        elements.loadingSpinner.style.display = 'none';
        elements.statusText.style.display = 'block';
        elements.progressContainer.style.display = 'none';
    }
}

function updateProgress(percentage, text = '') {
    elements.progressContainer.style.display = 'flex';
    elements.loadingSpinner.style.display = 'none';
    elements.statusText.style.display = 'none';

    elements.progressFill.style.width = percentage + '%';
    elements.progressText.textContent = text || percentage + '%';
}

// ============================================================================
// KEYBOARD SHORTCUTS
// ============================================================================

function handleKeyboardShortcuts(e) {
    if (elements.dataDialog?.open) return;
    if (elements.crawlDialog?.open) return;
    if (elements.reprocessDialog?.open) return;
    if (elements.savedDialog.open || elements.exportPreview?.open || elements.sourceDialog?.open) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f' && state.currentMarkdown !== null) {
        e.preventDefault();
        openReader('find');
    }
    if (e.key === 'Escape' && !elements.readerPanel.hidden) {
        e.preventDefault();
        closeReader(true);
    }
    // Alt + Left Arrow = Back
    if (e.altKey && e.key === 'ArrowLeft') {
        e.preventDefault();
        handleBack();
    }

    // Alt + Right Arrow = Forward
    if (e.altKey && e.key === 'ArrowRight') {
        e.preventDefault();
        handleForward();
    }

    // Ctrl/Cmd + R = Refresh
    if ((e.ctrlKey || e.metaKey) && e.key === 'r') {
        e.preventDefault();
        handleRefresh();
    }

    // Ctrl/Cmd + U = Toggle Raw View
    if ((e.ctrlKey || e.metaKey) && e.key === 'u') {
        e.preventDefault();
        switchView(state.currentView === 'rendered' ? 'raw' : 'rendered');
    }

    // Ctrl/Cmd + L = Focus URL bar
    if ((e.ctrlKey || e.metaKey) && e.key === 'l') {
        e.preventDefault();
        elements.urlInput.focus();
        elements.urlInput.select();
    }
}

// ============================================================================
// UTILITY FUNCTIONS
// ============================================================================

function sleep(ms, signal) {
    return new Promise((resolve, reject) => {
        signal.throwIfAborted();
        const abort = () => {
            clearTimeout(timer);
            reject(signal.reason);
        };
        const timer = setTimeout(() => {
            signal.removeEventListener('abort', abort);
            resolve();
        }, ms);
        signal.addEventListener('abort', abort, { once: true });
    });
}

// ============================================================================
// STARTUP
// ============================================================================

// Initialize when DOM is ready
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
} else {
    init();
}

// Export for debugging and testing
window.mdwbBrowser = {
    state,
    loadUrl,
    elements,
    sanitizeUrl,
    parseMarkdownSafe,
    setApiKey,
    getApiKey,
    exportCapture
};

