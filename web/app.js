import { renderSafeHtml, safeLink, setupAuthentication, setupProfiles } from './client.js';

const MAX_EVENT_ROWS = 50;
const EVENTS_RETRY_INTERVAL_MS = 2000;
const WARNING_LABELS = {
  'canvas-heavy': 'Canvas Heavy',
  'video-heavy': 'Video Heavy',
  'sticky-chrome': 'Sticky Overlay',
  'ocr-quota': 'OCR Quota',
};
const LOCAL_STORAGE_CRAWLED_KEY = 'mdwb:crawled-links';
const API_KEY_STORAGE_KEY = 'mdwb_api_key';
let apiKeyOverride = null;
const LINK_ACTION_EVENT = 'mdwb:link-open';
const crawledLinks = new Set(loadCrawledLinkIds());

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
    // Ignore storage errors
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
    if (typeof document !== 'undefined') {
      if (normalized) {
        document.cookie = `mdwb_api_key=${encodeURIComponent(normalized)}; path=/; SameSite=Lax`;
      } else {
        document.cookie = 'mdwb_api_key=; Max-Age=0; path=/; SameSite=Lax';
      }
    }
  } catch {
    // Ignore storage/cookie errors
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

function eventSourceUrl(url) {
  const apiKey = getApiKey();
  if (!apiKey) {
    return url;
  }
  const parsed = new URL(url, window.location.href);
  parsed.searchParams.set('api_key', apiKey);
  return `${parsed.pathname}${parsed.search}${parsed.hash}`;
}

function sanitizeUrl(rawUrl, baseUrl = null) {
  if (!rawUrl || typeof rawUrl !== 'string') {
    return '';
  }
  const cleaned = rawUrl.replace(/[\u0000-\u001F\u007F]+/g, '').trim();
  if (!cleaned) {
    return '';
  }
  if (cleaned.startsWith('#')) {
    return cleaned;
  }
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

  escaped = escaped.replace(/!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)/g, (_, alt, rawSrc) => {
    const safeSrc = sanitizeUrl(rawSrc.replace(/&amp;/g, '&'), baseUrl);
    if (!safeSrc) {
      return alt ? `[Image: ${alt}]` : '';
    }
    return `<img src="${escapeHtml(safeSrc)}" alt="${alt}" loading="lazy">`;
  });

  escaped = escaped.replace(/\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)/g, (_, label, rawHref) => {
    const safeHref = sanitizeUrl(rawHref.replace(/&amp;/g, '&'), baseUrl);
    if (!safeHref) {
      return label;
    }
    return `<a href="${escapeHtml(safeHref)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });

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
  const cleaned = markdown.replace(/<!--[\s\S]*?-->/g, '');
  const lines = cleaned.replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    const fenceMatch = line.match(/^```([a-zA-Z0-9_-]*)\s*$/);
    if (fenceMatch) {
      const lang = fenceMatch[1] ? ` class="language-${escapeHtml(fenceMatch[1])}"` : '';
      const codeLines = [];
      i++;
      while (i < lines.length && !/^```\s*$/.test(lines[i])) {
        codeLines.push(escapeHtml(lines[i]));
        i++;
      }
      if (i < lines.length) {
        i++;
      }
      out.push(`<pre><code${lang}>${codeLines.join('\n')}</code></pre>`);
      continue;
    }

    if (!line.trim()) {
      i++;
      continue;
    }

    if (/^(?:---|\*\*\*|___)\s*$/.test(line.trim())) {
      out.push('<hr>');
      i++;
      continue;
    }

    const headingMatch = line.match(/^(#{1,6})\s+(.+?)\s*$/);
    if (headingMatch) {
      const level = headingMatch[1].length;
      out.push(`<h${level}>${formatInlineMarkdown(headingMatch[2], baseUrl)}</h${level}>`);
      i++;
      continue;
    }

    if (/^>\s?/.test(line)) {
      const quoteLines = [];
      while (i < lines.length && /^>\s?/.test(lines[i])) {
        quoteLines.push(formatInlineMarkdown(lines[i].replace(/^>\s?/, ''), baseUrl));
        i++;
      }
      out.push(`<blockquote><p>${quoteLines.join('<br>')}</p></blockquote>`);
      continue;
    }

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
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        bodyRows.push(parseCells(lines[i]));
        i++;
      }
      const thead = `<thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead>`;
      const tbody = bodyRows.length
        ? `<tbody>${bodyRows.map((row) => `<tr>${row.map((c) => `<td>${c}</td>`).join('')}</tr>`).join('')}</tbody>`
        : '';
      out.push(`<table>${thead}${tbody}</table>`);
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*[-*+]\s+/, ''), baseUrl)}</li>`);
        i++;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${formatInlineMarkdown(lines[i].replace(/^\s*\d+\.\s+/, ''), baseUrl)}</li>`);
        i++;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }

    const paraLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,6}\s+|```|>\s?|(?:\s*[-*+]\s+)|(?:\s*\d+\.\s+)|(?:---|\*\*\*|___)\s*$)/.test(lines[i])
    ) {
      paraLines.push(formatInlineMarkdown(lines[i], baseUrl));
      i++;
    }
    out.push(`<p>${paraLines.join('<br>')}</p>`);
  }

  return out.join('\n');
}

function sanitizeRenderedDom(container, baseUrl = null) {
  if (!container || typeof container.querySelectorAll !== 'function') {
    return;
  }
  const blockedTags = 'script, iframe, object, embed, style, link, meta, base, form, input, button, textarea, select';
  container.querySelectorAll(blockedTags).forEach((node) => node.remove());

  container.querySelectorAll('*').forEach((el) => {
    const attrs = Array.from(el.attributes || []);
    for (const attr of attrs) {
      const name = attr.name.toLowerCase();
      if (name.startsWith('on') || name === 'style' || name === 'srcdoc') {
        el.removeAttribute(attr.name);
        continue;
      }
      if (name === 'href' || name === 'src' || name === 'xlink:href' || name === 'action') {
        const safe = sanitizeUrl(attr.value, baseUrl);
        if (!safe) {
          el.removeAttribute(attr.name);
        } else {
          el.setAttribute(attr.name, safe);
        }
      }
    }
    if (el.tagName === 'A') {
      el.setAttribute('rel', 'noopener noreferrer');
    }
  });
}

function setupTabs() {
  const tabButtons = Array.from(document.querySelectorAll('[data-tab-target]'));
  const panels = new Map(
    Array.from(document.querySelectorAll('[data-tab-panel]')).map((panel) => [
      panel.dataset.tabPanel,
      panel,
    ]),
  );

  if (!tabButtons.length || !panels.size) {
    return;
  }

  const activate = (id) => {
    tabButtons.forEach((btn) => {
      const isActive = btn.dataset.tabTarget === id;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-selected', String(isActive));
      btn.tabIndex = isActive ? 0 : -1;
    });
    panels.forEach((panel, key) => {
      panel.hidden = key !== id;
    });
  };

  tabButtons.forEach((button, index) => {
    const id = button.dataset.tabTarget;
    button.id = `tab-${id}`;
    button.setAttribute('aria-controls', `panel-${id}`);
    const panel = panels.get(id);
    if (panel) {
      panel.id = `panel-${id}`;
      panel.setAttribute('role', 'tabpanel');
      panel.setAttribute('aria-labelledby', button.id);
    }
    button.addEventListener('click', () => activate(button.dataset.tabTarget));
    button.addEventListener('keydown', (event) => {
      const next = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabButtons.length - 1 }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const target = tabButtons[(next + tabButtons.length) % tabButtons.length];
      activate(target.dataset.tabTarget);
      target.focus();
    });
  });

  activate(tabButtons[0].dataset.tabTarget);
}

function initSseHandlers() {
  getApiKey();
  const root = document.querySelector('[data-stream-root]');
  const statusEl = document.getElementById('job-sse-status');
  if (!root || !statusEl) {
    return null;
  }

  const searchPanel = initSearchPanel((jobId) => connect(jobId));
  const eventsPanel = initEventsPanel(root);

  const fieldMap = new Map();
  root.querySelectorAll('[data-sse-field]').forEach((el) => {
    fieldMap.set(el.dataset.sseField, el);
  });
  const warningListEl = root.querySelector('[data-warning-list]');
  const blocklistHitsEl = root.querySelector('[data-blocklist-hits]');
  const sweepStatsEl = root.querySelector('[data-sweep-stats]');
  const validationListEl = root.querySelector('[data-validation-list]');
  const sweepSummaryEl = root.querySelector('[data-sweep-summary]');
  const validationSummaryEl = root.querySelector('[data-validation-summary]');
  const ocrQuotaEl = root.querySelector('[data-ocr-quota]');
  const ocrBatchesEl = root.querySelector('[data-ocr-batches]');
  const ocrAutotuneEl = root.querySelector('[data-ocr-autotune]');
  const seamSummaryEl = root.querySelector('[data-seam-summary]');
  const seamTableEl = root.querySelector('[data-seam-table]');
  const domAssistSummaryEl = root.querySelector('[data-dom-assist-summary]');
  const domAssistTableEl = root.querySelector('[data-dom-assist-table]');

  const setStatus = (value, variant = 'info') => {
    statusEl.textContent = value;
    statusEl.dataset.variant = variant;
  };

  const updateField = (field, payload) => {
    const el = fieldMap.get(field);
    if (!el) {
      return;
    }
    switch (field) {
      case 'manifest':
        renderManifest(el, payload, {
          warningListEl,
          blocklistHitsEl,
          sweepStatsEl,
          validationListEl,
          sweepSummaryEl,
          validationSummaryEl,
          seamSummaryEl,
          seamTableEl,
          domAssistSummaryEl,
          domAssistTableEl,
          ocrQuotaEl,
          ocrBatchesEl,
          ocrAutotuneEl,
        });
        break;
      case 'raw':
        el.textContent = payload ?? '';
        if (fieldMap.get('rendered') && typeof marked !== 'undefined' && typeof payload === 'string') {
          renderSafeHtml(fieldMap.get('rendered'), marked.parse(payload));
        }
        break;
      case 'rendered': {
        const html = parseMarkdownSafe(String(payload ?? ''));
        el.innerHTML = html || '<p class="placeholder">Rendered Markdown is empty.</p>';
        sanitizeRenderedDom(el);
        break;
      }
      case 'links':
        renderLinks(el, payload);
        break;
      case 'artifacts':
        renderArtifacts(el, payload);
        break;
      case 'state':
      case 'progress':
      case 'runtime':
      case 'profile':
        el.textContent = payload ?? '';
        break;
      default:
        if (payload == null || payload === '') {
          el.textContent = '';
        } else {
          renderSafeHtml(el, payload);
        }
        break;
    }
  };

  const fetchTemplateJson = async (template, jobId) => {
    const target = buildTemplateUrl(template, jobId);
    const response = await fetch(target, { headers: authHeaders() });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    return response.json();
  };

  const refreshLinks = async (jobId) => {
    const template = root.dataset.linksTemplate || '/jobs/{job_id}/links.json';
    try {
      const data = await fetchTemplateJson(template, jobId);
      updateField('links', JSON.stringify(data));
    } catch (error) {
      if (!(error?.message || '').includes('404')) {
        console.error('Failed to refresh links', error);
      }
    }
  };

  const refreshManifest = async (jobId) => {
    const template = root.dataset.manifestTemplate || '/jobs/{job_id}/manifest.json';
    try {
      const data = await fetchTemplateJson(template, jobId);
      updateField('manifest', JSON.stringify(data));
    } catch (error) {
      if (!(error?.message || '').includes('404')) {
        console.error('Failed to refresh manifest', error);
      }
    }
  };

  const refreshMarkdown = async (jobId) => {
    if (!jobId || jobId === 'demo') {
      return;
    }
    const activeSource = source;
    const mdUrl = buildTemplateUrl('/jobs/{job_id}/result.md', jobId);
    const rawUrl = buildTemplateUrl('/jobs/{job_id}/result.md/raw', jobId);
    try {
      const response = await fetch(mdUrl, { headers: authHeaders() });
      if (!response.ok) {
        if (response.status !== 404) {
          throw new Error(`HTTP ${response.status}`);
        }
        return;
      }
      const markdown = await response.text();
      if (state.jobId !== jobId || source !== activeSource) return;
      let rawMarkdown = markdown;
      try {
        const rawResp = await fetch(rawUrl, { headers: authHeaders() });
        if (rawResp.ok) {
          rawMarkdown = await rawResp.text();
        }
      } catch {
        // Fall back to result.md content
      }
      if (state.jobId !== jobId || source !== activeSource) return;
      previewComplete = true;
      updateField('rendered', markdown);
      updateField('raw', rawMarkdown);
    } catch (error) {
      if (!(error?.message || '').includes('404')) {
        console.error('Failed to refresh markdown', error);
      }
    }
  };

  const refreshArtifacts = async (jobId) => {
    if (!jobId || jobId === 'demo') {
      return;
    }
    const artifactsUrl = buildTemplateUrl('/jobs/{job_id}/artifacts', jobId);
    try {
      const response = await fetch(artifactsUrl, { headers: authHeaders() });
      if (!response.ok) {
        return;
      }
      const data = await response.json();
      if (Array.isArray(data)) {
        updateField('artifacts', JSON.stringify(data));
      }
    } catch (error) {
      console.error('Failed to refresh artifacts', error);
    }
  };

  const state = {
    jobId: root.dataset.jobId || 'demo',
    streamTemplate: root.dataset.streamTemplate || '/jobs/{job_id}/stream',
  };

  let previewSequence = -1;
  let previewComplete = false;
  let previewController = null;
  let previewRequest = null;
  let previewDirty = false;

  const refreshPreview = async () => {
    const jobId = state.jobId;
    if (!jobId || jobId === 'demo' || previewComplete) return;
    previewDirty = true;
    if (previewRequest) return;
    const controller = previewController;
    const activeSource = source;
    const task = (async () => {
      do {
        previewDirty = false;
        const url = `/jobs/${encodeURIComponent(jobId)}/preview?after=${previewSequence}`;
        const response = await fetch(url, { headers: authHeaders(), signal: controller.signal });
        if (controller.signal.aborted || state.jobId !== jobId || source !== activeSource) return;
        if (response.status === 204 || response.status === 404) continue;
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const preview = await response.json();
        if (controller.signal.aborted || state.jobId !== jobId || source !== activeSource) return;
        if (preview.job_id !== jobId || preview.sequence < previewSequence) continue;
        previewSequence = preview.sequence;
        if (preview.state === 'DONE' || previewComplete) return;
        if (!preview.generation) continue;
        const terminal = ['FAILED', 'CANCELLED'].includes(preview.state);
        let notice = terminal
          ? 'Incomplete capture. This provisional OCR text was not finalized.'
          : `Incomplete preview: ${preview.completed_tiles}/${preview.total_tiles} tiles. Text may change during stitching.`;
        if (preview.truncated) notice += ' Preview size limit reached.';
        updateField('rendered', preview.markdown || '');
        updateField('raw', `<!-- ${notice} -->\n\n${preview.markdown || ''}`);
        const rendered = fieldMap.get('rendered');
        if (rendered) {
          const label = document.createElement('p');
          label.setAttribute('role', 'status');
          label.className = 'capture-preview-notice';
          label.textContent = notice;
          rendered.prepend(label);
        }
      } while (previewDirty && !controller.signal.aborted);
    })();
    previewRequest = task;
    try {
      await task;
    } catch (error) {
      if (!controller.signal.aborted) console.error('Failed to refresh capture preview', error);
    } finally {
      if (previewRequest === task) previewRequest = null;
    }
  };

  let source = null;
  const setConnectUrl = (jobId) => {
    previewController?.abort();
    previewController = new AbortController();
    previewRequest = null;
    previewDirty = false;
    const url = eventSourceUrl(buildTemplateUrl(state.streamTemplate, jobId));
    source?.close();
    source = new EventSource(url);
    const activeSource = source;
    let lastSequence = null;
    source.addEventListener('job-event', (event) => {
      if (source === activeSource && /^\d+$/.test(event.lastEventId)) {
        lastSequence = Number(event.lastEventId);
      }
    });
    source.onopen = () => setStatus(`Connected (${state.jobId})`, 'success');
    source.onerror = async () => {
      if (source !== activeSource) return;
      setStatus('Disconnected — retrying…', 'warning');
      if (lastSequence === null || state.jobId === 'demo') return;
      try {
        const params = new URLSearchParams({ after: String(lastSequence) });
        const response = await fetch(buildTemplateUrl('/jobs/{job_id}/events.json', state.jobId, params), {
          headers: authHeaders(),
        });
        if (source !== activeSource) return;
        if (response.status === 409) {
          activeSource.close();
          refreshManifest(state.jobId);
          refreshLinks(state.jobId);
          setConnectUrl(state.jobId);
        } else if (response.status === 404) {
          activeSource.close();
          setStatus('Job is no longer available.', 'warning');
        }
      } catch (error) {
        // Native EventSource retries transient transport failures.
        console.error('Failed to check progress cursor', error);
      }
    };
    source.addEventListener('gap', () => {
      if (source !== activeSource) return;
      activeSource.close();
      setStatus('Progress history expired. Reloading the current job…', 'warning');
      refreshManifest(state.jobId);
      refreshLinks(state.jobId);
      // A fresh connection starts at retained history; never reuse the expired ID.
      setConnectUrl(state.jobId);
    });
    for (const [name, handler] of Object.entries(eventHandlers)) {
      source.addEventListener(name, event => {
        if (source === activeSource) handler(event.data);
      });
    }
    refreshPreview();
  };

  const connect = (jobId, options = {}) => {
    const resolved = jobId || 'demo';
    state.jobId = resolved;
    previewSequence = -1;
    previewComplete = false;
    updateField('raw', '');
    root.dataset.jobId = resolved;
    const jobField = document.getElementById('job-id');
    if (jobField) {
      jobField.value = resolved;
    }
    setStatus('Connecting…', 'pending');
    setConnectUrl(resolved);
    searchPanel?.setJobId(resolved, options);
    eventsPanel?.connect(resolved);
    refreshManifest(resolved);
    refreshLinks(resolved);
    refreshMarkdown(resolved);
    refreshArtifacts(resolved);
  };

  const parseJson = (value) => {
    if (!value || typeof value !== 'string') {
      return null;
    }
    try {
      return JSON.parse(value);
    } catch {
      return null;
    }
  };

  const handleDomAssist = (payload) => {
    const data = parseJson(payload) || {};
    eventsPanel?.appendSyntheticEvent?.({
      event: 'dom_assist',
      data,
    });
    renderDomAssistSummary(domAssistSummaryEl, domAssistTableEl, data);
  };

  const eventHandlers = {
    state: (data) => {
      updateField('state', data);
      const normalized = (data || '').trim().toUpperCase();
      searchPanel?.setJobState(normalized);
      if (['DONE', 'FAILED', 'CANCELLED'].includes(normalized)) {
        refreshManifest(state.jobId);
        refreshLinks(state.jobId);
        refreshArtifacts(state.jobId);
        if (normalized === 'DONE') {
          previewComplete = true;
          refreshMarkdown(state.jobId);
        } else {
          refreshPreview();
        }
      }
    },
    progress: (data) => updateField('progress', data),
    runtime: (data) => updateField('runtime', data),
    rendered: (data) => updateField('rendered', data),
    raw: (data) => updateField('raw', data),
    manifest: (data) => updateField('manifest', data),
    links: (data) => updateField('links', data),
    artifacts: (data) => updateField('artifacts', data),
    warnings: (data) => renderWarnings(warningListEl, data),
    blocklist: (data) => renderBlocklistHits(blocklistHitsEl, data),
    sweep: (data) => {
      const parsed = parseJson(data) || {};
      renderSweepStats(sweepStatsEl, parsed);
      updateSweepSummary(sweepSummaryEl, parsed);
    },
    validation: (data) => {
      const parsed = parseJson(data) || [];
      renderValidationFailures(validationListEl, parsed);
      updateValidationSummary(validationSummaryEl, parsed);
    },
    ocr_telemetry: (data) => {
      const parsed = parseJson(data);
      if (parsed) {
        renderOcrQuota(ocrQuotaEl, {
          limit: parsed.quota_limit,
          used: parsed.quota_used,
          warning_triggered: parsed.quota_warning,
        });
        renderOcrAutotune(ocrAutotuneEl, parsed.autotune);
      }
    },
    dom_assist: handleDomAssist,
    'markdown-reset': () => refreshPreview(),
    'markdown-chunk': () => refreshPreview(),
  };

  document.body.addEventListener('htmx:sseOpen', (event) => {
    if (event.target === root) {
      setStatus(`Connected (${state.jobId})`, 'success');
    }
  });

  document.body.addEventListener('htmx:sseError', (event) => {
    if (event.target === root) {
      setStatus('Disconnected — retrying…', 'warning');
    }
  });

  document.body.addEventListener('htmx:sseClose', (event) => {
    if (event.target === root) {
      setStatus('Connection closed', 'warning');
    }
  });

  document.body.addEventListener('htmx:sseBeforeMessage', (event) => {
    if (event.target !== root) {
      return;
    }
    const message = event.detail;
    const name = message?.type || message?.event || '';
    const handler = eventHandlers[name];
    if (!handler) {
      return;
    }
    event.preventDefault();
    handler(message.data);
  });

  connect(state.jobId);

  return { connect, refreshLinks, refreshMarkdown, refreshArtifacts };
}

function renderManifest(
  element,
  payload,
  {
    warningListEl,
    blocklistHitsEl,
    sweepStatsEl,
    validationListEl,
    sweepSummaryEl,
    validationSummaryEl,
    seamSummaryEl,
    seamTableEl,
    domAssistSummaryEl,
    domAssistTableEl,
    ocrQuotaEl,
    ocrBatchesEl,
    ocrAutotuneEl,
  },
) {
  if (!element) {
    return;
  }
  let formatted = '';
  let parsedPayload = null;
  if (typeof payload === 'string') {
    formatted = payload;
    try {
      parsedPayload = JSON.parse(payload);
      formatted = JSON.stringify(parsedPayload, null, 2);
    } catch {
      // keep raw payload
    }
  } else if (payload) {
    parsedPayload = payload;
    formatted = JSON.stringify(payload, null, 2);
  } else {
    formatted = 'Manifest not available yet.';
  }
  if (parsedPayload?.warnings) {
    renderWarnings(warningListEl, parsedPayload.warnings);
  }
  if (parsedPayload?.blocklist_hits) {
    renderBlocklistHits(blocklistHitsEl, parsedPayload.blocklist_hits);
  }
  renderSweepStats(sweepStatsEl, parsedPayload);
  renderValidationFailures(validationListEl, parsedPayload?.validation_failures);
  updateSweepSummary(sweepSummaryEl, parsedPayload);
  updateValidationSummary(validationSummaryEl, parsedPayload?.validation_failures);
  renderSeamSummary(seamSummaryEl, parsedPayload?.seam_markers);
  renderSeamMarkers(seamTableEl, parsedPayload?.seam_markers);
  renderDomAssistSummary(domAssistSummaryEl, domAssistTableEl, parsedPayload?.dom_assist_summary);
  renderOcrQuota(ocrQuotaEl, parsedPayload?.ocr_quota);
  renderOcrBatches(ocrBatchesEl, parsedPayload?.ocr_batches);
  renderOcrAutotune(ocrAutotuneEl, parsedPayload?.ocr_autotune);
  element.textContent = formatted;
}

function renderSeamSummary(element, markers) {
  if (!element) {
    return;
  }
  const entries = Array.isArray(markers) ? markers.filter((entry) => entry && typeof entry === 'object') : [];
  if (!entries.length) {
    element.textContent = 'No seam markers recorded yet.';
    element.classList.add('placeholder');
    return;
  }
  const tiles = new Set();
  const hashes = new Set();
  entries.forEach((entry) => {
    if (entry.tile_index !== undefined && entry.tile_index !== null) {
      tiles.add(entry.tile_index);
    }
    if (entry.hash) {
      hashes.add(entry.hash);
    }
  });
  element.textContent = `${entries.length} marker${entries.length === 1 ? '' : 's'} · ${tiles.size} tile${tiles.size === 1 ? '' : 's'} · ${hashes.size} hash${hashes.size === 1 ? '' : 'es'}`;
  element.classList.remove('placeholder');
}

function renderSeamMarkers(container, markers) {
  if (!container) {
    return;
  }
  const rows = Array.isArray(markers) ? markers.filter((entry) => entry && typeof entry === 'object') : [];
  if (!rows.length) {
    container.innerHTML = '<p class="placeholder">No seam markers recorded yet.</p>';
    return;
  }
  const positionOrder = { top: 0, bottom: 1 };
  const normalized = rows
    .map((entry) => ({
      tile: entry.tile_index,
      position: typeof entry.position === 'string' ? entry.position : '—',
      hash: typeof entry.hash === 'string' ? entry.hash : '—',
    }))
    .sort((a, b) => {
      const aNum = Number(a.tile);
      const bNum = Number(b.tile);
      let tileCompare = 0;
      if (Number.isFinite(aNum) && Number.isFinite(bNum)) {
        tileCompare = aNum - bNum;
      } else {
        tileCompare = String(a.tile ?? '').localeCompare(String(b.tile ?? ''));
      }
      if (tileCompare !== 0) {
        return tileCompare;
      }
      const aOrder = positionOrder[a.position?.toLowerCase?.()] ?? 2;
      const bOrder = positionOrder[b.position?.toLowerCase?.()] ?? 2;
      return aOrder - bOrder;
    });
  const limit = 10;
  const table = document.createElement('table');
  table.innerHTML = `
    <thead>
      <tr>
        <th scope="col">Tile</th>
        <th scope="col">Position</th>
        <th scope="col">Hash</th>
      </tr>
    </thead>
    <tbody>
      ${normalized
        .slice(0, limit)
        .map(
          (entry) => `
        <tr>
          <td>${escapeHtml(String(entry.tile ?? '—'))}</td>
          <td>${escapeHtml(entry.position)}</td>
          <td><code>${escapeHtml(entry.hash)}</code></td>
        </tr>
      `,
        )
        .join('')}
    </tbody>
  `;
  container.innerHTML = '';
  container.appendChild(table);
  if (normalized.length > limit) {
    const note = document.createElement('p');
    note.className = 'seam-table__note';
    note.textContent = `Showing ${limit} of ${normalized.length} markers`;
    container.appendChild(note);
  }
}

function renderLinks(container, raw) {
  if (!container) {
    return;
  }
  let rows = raw;
  if (typeof raw === 'string') {
    try {
      rows = JSON.parse(raw);
    } catch {
      rows = null;
    }
  }
  if (rows && typeof rows === 'object' && !Array.isArray(rows) && Array.isArray(rows.links)) {
    rows = rows.links;
  }

  if (!Array.isArray(rows)) {
    container.innerHTML = `<p class="placeholder">Invalid links payload</p>`;
    return;
  }

  if (!rows.length) {
    container.innerHTML = `<p class="placeholder">No links yet.</p>`;
    return;
  }

  const groups = groupLinksByDomain(rows);
  const fragment = document.createDocumentFragment();
  groups.forEach((group) => {
    fragment.appendChild(createLinkGroup(group.label, group.entries));
  });

  container.innerHTML = '';
  container.appendChild(fragment);
  ensureLinkActionHandlers(container);
}

function ensureLinkActionHandlers(container) {
  if (container.dataset.linkActionsBound === 'true') {
    return;
  }
  container.addEventListener('click', (event) => handleLinkAction(event));
  container.dataset.linkActionsBound = 'true';
}

async function handleLinkAction(event) {
  const button = event.target.closest('[data-link-action]');
  if (!button) {
    return;
  }
  const action = button.dataset.linkAction;
  const href = button.dataset.href;
  if (!action || !href) {
    return;
  }
  if (action === 'open') {
    const safeHref = sanitizeUrl(href);
    if (!safeHref) {
      return;
    }
    document.dispatchEvent(
      new CustomEvent(LINK_ACTION_EVENT, {
        detail: { href: safeHref },
      }),
    );
    return;
  }
  if (action === 'copy') {
    const markdown = button.dataset.markdown || `[${button.dataset.linkText || href}](${href})`;
    const success = await copyTextToClipboard(markdown);
    if (success) {
      setButtonFeedback(button, 'Copied');
    }
    return;
  }
  if (action === 'crawled') {
    const row = button.closest('[data-link-row]');
    const nextState = !row?.classList.contains('link-row--crawled');
    setLinkCrawledFlag(href, nextState);
    updateRowCrawledState(row, button, nextState);
  }
}

function groupLinksByDomain(rows) {
  const map = new Map();
  rows.forEach((row) => {
    const label = row.domain || deriveDomain(row.href);
    const key = label.toLowerCase();
    if (!map.has(key)) {
      map.set(key, { label, entries: [] });
    }
    map.get(key).entries.push(row);
  });
  return Array.from(map.values()).sort((a, b) => a.label.localeCompare(b.label, undefined, { sensitivity: 'base' }));
}

function createLinkGroup(domain, entries) {
  const section = document.createElement('section');
  section.className = 'link-group';
  const header = document.createElement('header');
  header.className = 'link-group__header';
  const title = document.createElement('h3');
  title.textContent = domain;
  const count = document.createElement('span');
  count.className = 'link-group__count';
  count.textContent = `${entries.length} link${entries.length === 1 ? '' : 's'}`;
  header.append(title, count);
  section.appendChild(header);

  const table = document.createElement('table');
  table.className = 'link-group__table';
  const thead = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['Link', 'Coverage', 'Attributes', 'Actions'].forEach((label) => {
    const th = document.createElement('th');
    th.textContent = label;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);
  const tbody = document.createElement('tbody');

  const sorted = [...entries].sort((a, b) => {
    const left = (a.text || a.href || '').toLowerCase();
    const right = (b.text || b.href || '').toLowerCase();
    if (left === right) return 0;
    return left > right ? 1 : -1;
  });

  sorted.forEach((entry) => tbody.appendChild(createLinkRow(entry)));
  table.appendChild(tbody);
  section.appendChild(table);
  return section;
}

function createLinkRow(entry) {
  const row = document.createElement('tr');
  row.dataset.linkRow = 'true';
  row.dataset.href = entry.href || '';
  const isCrawled = isLinkCrawled(entry.href);
  row.classList.toggle('link-row--crawled', isCrawled);

  const linkCell = document.createElement('td');
  const title = document.createElement('div');
  title.className = 'link-entry__text';
  title.textContent = entry.text || '(no text)';
  const href = document.createElement('a');
  href.className = 'link-entry__href';
  const cleanedHref = sanitizeUrl(entry.href);
  href.href = cleanedHref ? safeLink(cleanedHref) : '#';
  href.target = '_blank';
  href.rel = 'noreferrer noopener';
  href.textContent = entry.href || '—';
  linkCell.append(title, href);

  const coverageCell = document.createElement('td');
  buildCoverageBadges(entry, isCrawled).forEach((badge) => coverageCell.appendChild(badge));

  const attributesCell = document.createElement('td');
  buildAttributeBadges(entry).forEach((badge) => attributesCell.appendChild(badge));
  if (!attributesCell.childElementCount) {
    attributesCell.textContent = '—';
  }

  const actionsCell = document.createElement('td');
  actionsCell.className = 'link-actions';
  const actionButtons = [
    createActionButton('Open in new job', 'open', entry),
    createActionButton('Copy Markdown', 'copy', entry),
    createActionButton('Mark crawled', 'crawled', entry),
  ];
  const crawlButton = actionButtons[2];
  if (isCrawled) {
    crawlButton.textContent = 'Unmark';
  }
  actionButtons.forEach((button) => actionsCell.appendChild(button));

  [linkCell, coverageCell, attributesCell, actionsCell].forEach((cell) => row.appendChild(cell));
  return row;
}

function buildCoverageBadges(entry, isCrawled) {
  const badges = [];
  const coverageLabel = getCoverageLabel(entry.source);
  badges.push(createBadge(coverageLabel, getCoverageVariant(entry.source)));
  const delta = (entry.delta || '').toLowerCase();
  if (entry.delta && entry.delta !== '✓' && delta !== 'dom only' && delta !== 'ocr only') {
    const variant = delta.includes('mismatch') ? 'error' : 'warning';
    badges.push(createBadge(entry.delta, variant));
  }
  if (entry.kind === 'form') {
    badges.push(createBadge('Form', 'info'));
  } else if (entry.kind === 'markdown' && entry.source === 'OCR') {
    badges.push(createBadge('OCR text', 'muted'));
  }
  const crawledBadge = createBadge('Crawled', 'muted');
  crawledBadge.dataset.crawledBadge = 'true';
  crawledBadge.hidden = !isCrawled;
  badges.push(crawledBadge);
  return badges;
}

function buildAttributeBadges(entry) {
  const badges = [];
  if (entry.target) {
    badges.push(createBadge(`target ${entry.target}`, 'info'));
  }
  const relTokens = Array.isArray(entry.rel)
    ? entry.rel
    : entry.rel
    ? String(entry.rel).split(/\s+/)
    : [];
  relTokens
    .map((token) => token.trim())
    .filter(Boolean)
    .forEach((token) => badges.push(createBadge(`rel ${token}`, 'muted')));
  return badges;
}

function createActionButton(label, action, entry) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'link-action';
  button.textContent = label;
  button.dataset.linkAction = action;
  button.dataset.href = entry.href || '';
  button.dataset.markdown = entry.markdown || `[${entry.text || entry.href || 'link'}](${entry.href || '#'})`;
  button.dataset.linkText = entry.text || '';
  button.dataset.defaultLabel = label;
  return button;
}

function createBadge(label, variant = 'muted') {
  const span = document.createElement('span');
  span.className = `link-badge link-badge--${variant}`;
  span.textContent = label;
  return span;
}

function getCoverageLabel(source = '') {
  const normalized = source.toUpperCase();
  if (normalized === 'DOM+OCR') return 'DOM+OCR';
  if (normalized === 'DOM') return 'DOM only';
  if (normalized === 'OCR') return 'OCR only';
  return normalized || 'Unknown';
}

function getCoverageVariant(source = '') {
  const normalized = source.toUpperCase();
  if (normalized === 'DOM+OCR') return 'success';
  if (normalized === 'DOM') return 'info';
  if (normalized === 'OCR') return 'warning';
  return 'muted';
}

function deriveDomain(href) {
  if (!href) {
    return '(unknown)';
  }
  const match = href.match(/^https?:\/\/([^/]+)/i);
  if (match) {
    return match[1].toLowerCase();
  }
  if (href.startsWith('#')) {
    return '(fragment)';
  }
  const schemeMatch = href.match(/^([a-z0-9+.-]+):/i);
  if (schemeMatch) {
    return `${schemeMatch[1].toLowerCase()}:`;
  }
  return '(relative)';
}

function setLinkCrawledFlag(href, isCrawled) {
  if (!href) {
    return;
  }
  if (isCrawled) {
    crawledLinks.add(href);
  } else {
    crawledLinks.delete(href);
  }
  persistCrawledLinks();
}

function isLinkCrawled(href) {
  if (!href) {
    return false;
  }
  return crawledLinks.has(href);
}

function updateRowCrawledState(row, button, isCrawled) {
  if (!row || !button) {
    return;
  }
  row.classList.toggle('link-row--crawled', isCrawled);
  button.textContent = isCrawled ? 'Unmark' : button.dataset.defaultLabel || 'Mark crawled';
  const badge = row.querySelector('[data-crawled-badge]');
  if (badge) {
    badge.hidden = !isCrawled;
  }
}

function loadCrawledLinkIds() {
  if (typeof localStorage === 'undefined') {
    return [];
  }
  try {
    const stored = localStorage.getItem(LOCAL_STORAGE_CRAWLED_KEY);
    if (!stored) {
      return [];
    }
    const parsed = JSON.parse(stored);
    return Array.isArray(parsed) ? parsed.filter(Boolean) : [];
  } catch {
    return [];
  }
}

function persistCrawledLinks() {
  if (typeof localStorage === 'undefined') {
    return;
  }
  try {
    localStorage.setItem(LOCAL_STORAGE_CRAWLED_KEY, JSON.stringify(Array.from(crawledLinks)));
  } catch (error) {
    console.warn('Failed to persist crawled link state', error);
  }
}

async function copyTextToClipboard(text) {
  if (!text) {
    return false;
  }
  try {
    if (typeof navigator !== 'undefined' && navigator?.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (error) {
    console.warn('Clipboard API failed, falling back', error);
  }
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.style.position = 'fixed';
  textarea.style.top = '-1000px';
  document.body.appendChild(textarea);
  textarea.focus();
  textarea.select();
  let success = false;
  try {
    success = document.execCommand('copy');
  } catch (error) {
    console.warn('Fallback copy failed', error);
    success = false;
  }
  document.body.removeChild(textarea);
  return success;
}

function setButtonFeedback(button, label) {
  const original = button.dataset.defaultLabel || button.textContent;
  button.textContent = label;
  setTimeout(() => {
    button.textContent = original;
  }, 1500);
}

function renderArtifacts(container, raw) {
  if (!container) {
    return;
  }
  let rows = raw;
  if (typeof raw === 'string') {
    try {
      rows = JSON.parse(raw);
    } catch {
      rows = null;
    }
  }

  if (!Array.isArray(rows)) {
    container.innerHTML = `<li class="placeholder">Invalid artifact payload</li>`;
    return;
  }

  if (!rows.length) {
    container.innerHTML = `<li class="placeholder">No artifacts yet.</li>`;
    return;
  }

  container.innerHTML = '';
  rows.forEach((artifact) => {
    const li = document.createElement('li');
    const left = document.createElement('div');
    const idEl = document.createElement('strong');
    const fallbackId =
      artifact.index !== undefined && artifact.index !== null
        ? `tile_${String(artifact.index).padStart(4, '0')}`
        : artifact.path || 'tile';
    idEl.textContent = artifact.id ?? fallbackId;
    const offsetEl = document.createElement('small');
    const fallbackOffset =
      artifact.source_y_offset !== undefined && artifact.source_y_offset !== null
        ? `y=${artifact.source_y_offset}px`
        : artifact.viewport_y_offset !== undefined && artifact.viewport_y_offset !== null
          ? `y=${artifact.viewport_y_offset}px`
          : '';
    offsetEl.textContent = artifact.offset ?? fallbackOffset;
    left.append(idEl);
    left.append(document.createElement('br'));
    left.append(offsetEl);
    const right = document.createElement('div');
    right.textContent = artifact.sha ?? artifact.sha256 ?? '';
    li.append(left, right);
    container.appendChild(li);
  });
}

function renderWarnings(container, payload) {
  if (!container) {
    return;
  }
  let warnings = payload;
  if (typeof payload === 'string') {
    try {
      warnings = JSON.parse(payload);
    } catch {
      warnings = null;
    }
  }
  container.innerHTML = '';
  if (!Array.isArray(warnings) || warnings.length === 0) {
    const span = document.createElement('span');
    span.className = 'warning-empty';
    span.textContent = 'None detected.';
    container.appendChild(span);
    return;
  }
  warnings.forEach((warning) => {
    const pill = document.createElement('div');
    pill.className = 'warning-pill';
    const code = document.createElement('span');
    code.className = 'warning-pill__code';
    code.textContent = WARNING_LABELS[warning.code] || warning.code;
    const meta = document.createElement('span');
    meta.className = 'warning-pill__meta';
    const count = warning.count ?? '?';
    const threshold = warning.threshold ?? '?';
    meta.textContent = `${count} hits (>= ${threshold})`;
    const message = document.createElement('span');
    message.textContent = warning.message || '';
    pill.append(code, meta, message);
    container.appendChild(pill);
  });
}

function renderBlocklistHits(container, payload) {
  if (!container) {
    return;
  }
  let hits = payload;
  if (typeof payload === 'string') {
    try {
      hits = JSON.parse(payload);
    } catch {
      hits = null;
    }
  }
  container.innerHTML = '';
  if (!hits || !Object.keys(hits).length) {
    const p = document.createElement('p');
    p.className = 'placeholder';
    p.textContent = 'No selectors matched during this run.';
    container.appendChild(p);
    return;
  }
  Object.entries(hits).forEach(([selector, count]) => {
    const row = document.createElement('div');
    row.className = 'blocklist-entry';
    const left = document.createElement('span');
    left.className = 'blocklist-entry__selector';
    left.textContent = selector;
    const right = document.createElement('strong');
    right.textContent = count.toString();
    row.append(left, right);
    container.appendChild(row);
  });
}

function renderOcrQuota(container, payload) {
  if (!container) {
    return;
  }
  let quota = payload;
  if (typeof payload === 'string') {
    try {
      quota = JSON.parse(payload);
    } catch {
      quota = null;
    }
  }
  container.innerHTML = '';
  if (!quota || Object.values(quota).every((value) => value === null || value === undefined)) {
    const p = document.createElement('p');
    p.className = 'placeholder';
    p.textContent = 'Quota data will appear once OCR completes.';
    container.appendChild(p);
    return;
  }

  const limit = quota.limit ?? '—';
  const used = quota.used ?? '—';
  const thresholdRatio = quota.threshold_ratio ?? 0;
  const warning = Boolean(quota.warning_triggered);
  const summary = document.createElement('div');
  summary.className = 'ocr-quota__pill';
  summary.textContent = `Limit: ${limit} • Used: ${used}`;
  const threshold = document.createElement('div');
  threshold.className = 'ocr-quota__pill';
  threshold.textContent = `Warning at ${(Number(thresholdRatio) * 100).toFixed(0)}%`;
  container.append(summary, threshold);
  if (warning) {
    const alert = document.createElement('strong');
    alert.className = 'ocr-quota__warning';
    alert.textContent = '⚠ 70% quota threshold exceeded';
    container.append(alert);
  }
}

function renderOcrBatches(container, payload) {
  if (!container) {
    return;
  }
  let batches = payload;
  if (typeof payload === 'string') {
    try {
      batches = JSON.parse(payload);
    } catch {
      batches = null;
    }
  }
  container.innerHTML = '';
  if (!Array.isArray(batches) || !batches.length) {
    const p = document.createElement('p');
    p.className = 'placeholder';
    p.textContent = 'No OCR batch data yet.';
    container.appendChild(p);
    return;
  }
  const table = document.createElement('table');
  const thead = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['Tile IDs', 'Latency (ms)', 'Status', 'Attempts', 'Request ID', 'Payload (bytes)'].forEach((label) => {
    const th = document.createElement('th');
    th.textContent = label;
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);
  const tbody = document.createElement('tbody');
  batches.forEach((batch) => {
    const tr = document.createElement('tr');
    const cells = [
      Array.isArray(batch.tile_ids) ? batch.tile_ids.join(', ') : '—',
      batch.latency_ms ?? '—',
      batch.status_code ?? '—',
      batch.attempts ?? '—',
      batch.request_id ?? '—',
      batch.payload_bytes ?? '—',
    ];
    cells.forEach((value) => {
      const td = document.createElement('td');
      td.textContent = String(value);
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  table.appendChild(tbody);
  container.appendChild(table);
}

function renderOcrAutotune(container, payload) {
  if (!container) {
    return;
  }
  let data = payload;
  if (typeof payload === 'string') {
    try {
      data = JSON.parse(payload);
    } catch {
      data = null;
    }
  }
  container.innerHTML = '';
  if (!data) {
    const p = document.createElement('p');
    p.className = 'placeholder';
    p.textContent = 'No concurrency adjustments recorded yet.';
    container.appendChild(p);
    return;
  }
  const summary = document.createElement('div');
  summary.className = 'ocr-autotune__summary';
  const metrics = [
    ['Initial', data.initial_limit ?? '—'],
    ['Peak', data.peak_limit ?? '—'],
    ['Final', data.final_limit ?? '—'],
  ];
  metrics.forEach(([label, value]) => {
    const block = document.createElement('div');
    const labelSpan = document.createElement('span');
    labelSpan.textContent = label;
    const valueEl = document.createElement('strong');
    valueEl.textContent = String(value);
    block.append(labelSpan, valueEl);
    summary.appendChild(block);
  });
  container.appendChild(summary);

  const events = Array.isArray(data.events) && data.events.length
    ? data.events
    : data.last_event
    ? [data.last_event]
    : [];
  if (!events.length) {
    const note = document.createElement('p');
    note.className = 'placeholder';
    note.textContent = 'No autotune events yet.';
    container.appendChild(note);
    return;
  }
  const list = document.createElement('ul');
  list.className = 'ocr-autotune__events';
  events.slice(-5).reverse().forEach((event) => {
    if (!event) {
      return;
    }
    const item = document.createElement('li');
    const left = document.createElement('span');
    left.className = 'ocr-autotune__event-reason';
    left.textContent = `${event.previous_limit ?? '—'}→${event.new_limit ?? '—'} (${event.reason || 'change'})`;
    const right = document.createElement('span');
    const latency = event.latency_ms != null ? `${event.latency_ms} ms` : '—';
    right.textContent = `${event.status_code ?? '—'} • ${latency}`;
    item.append(left, right);
    list.appendChild(item);
  });
  container.appendChild(list);
}

function renderSweepStats(container, manifest) {
  if (!container) {
    return;
  }
  container.innerHTML = '';
  if (!manifest) {
    container.innerHTML = `<p class="placeholder">No sweep data yet.</p>`;
    return;
  }
  const stats = manifest.sweep_stats || {};
  const ratio =
    manifest.overlap_match_ratio ?? stats.overlap_match_ratio ?? null;
  const entries = [
    ['Sweeps', stats.sweep_count],
    ['Shrink events', stats.shrink_events],
    ['Retries', stats.retry_attempts],
    ['Overlap pairs', stats.overlap_pairs],
  ];
  if (ratio !== null && ratio !== undefined) {
    entries.push(['Overlap ratio', Number(ratio).toFixed(2)]);
  }
  const hasData = entries.some(([, value]) => value !== undefined && value !== null);
  if (!hasData) {
    container.innerHTML = `<p class="placeholder">No sweep data yet.</p>`;
    return;
  }
  entries.forEach(([label, value]) => {
    const row = document.createElement('div');
    row.className = 'sweep-entry';
    const left = document.createElement('span');
    left.textContent = label;
    const right = document.createElement('strong');
    right.textContent =
      value === undefined || value === null ? '—' : value.toString();
    row.append(left, right);
    container.appendChild(row);
  });
}

function renderValidationFailures(container, payload) {
  if (!container) {
    return;
  }
  container.innerHTML = '';
  if (!Array.isArray(payload) || !payload.length) {
    const p = document.createElement('p');
    p.className = 'placeholder';
    p.textContent = 'No validation issues detected.';
    container.appendChild(p);
    return;
  }
  const list = document.createElement('ul');
  list.className = 'validation-list';
  payload.forEach((entry) => {
    const item = document.createElement('li');
    item.textContent = entry;
    list.appendChild(item);
  });
  container.appendChild(list);
}

function updateSweepSummary(element, manifest) {
  if (!element) {
    return;
  }
  if (!manifest) {
    element.textContent = 'No sweep data yet.';
    return;
  }
  const stats = manifest.sweep_stats || {};
  const ratio =
    manifest.overlap_match_ratio ?? stats.overlap_match_ratio ?? null;
  const shrink = stats.shrink_events ?? 0;
  const retries = stats.retry_attempts ?? 0;
  if (
    shrink === undefined &&
    retries === undefined &&
    (ratio === null || ratio === undefined)
  ) {
    element.textContent = 'No sweep data yet.';
    return;
  }
  const parts = [];
  if (ratio !== null && ratio !== undefined) {
    parts.push(`ratio ${Number(ratio).toFixed(2)}`);
  }
  if (shrink) {
    parts.push(`shrink ${shrink}`);
  }
  if (retries) {
    parts.push(`retries ${retries}`);
  }
  element.textContent = parts.length ? parts.join(' · ') : 'Sweep stable';
}

function updateValidationSummary(element, payload) {
  if (!element) {
    return;
  }
  if (!Array.isArray(payload) || payload.length === 0) {
    element.textContent = 'No validation issues.';
    return;
  }
  if (payload.length === 1) {
    element.textContent = payload[0];
    return;
  }
  element.textContent = `${payload.length} validation issues`;
}

function initSearchPanel(openJob) {
  const panel = document.querySelector('[data-search-panel]');
  if (!panel) return null;
  const find = (name) => panel.querySelector(`[data-search-${name}]`);
  const form = find('form');
  const query = find('query');
  const scope = find('scope');
  const mode = find('mode');
  const model = find('model');
  const limit = find('limit');
  const run = find('run');
  const index = find('index');
  const status = find('status');
  const warnings = find('warnings');
  const results = find('results');
  const source = find('source');
  const sourceStatus = find('source-status');
  const sourceContent = find('source-content');
  let currentJobId = '';
  let currentState = '';
  let searchController = null;
  let sourceController = null;
  let indexController = null;
  let contextController = null;
  let sourceObjectUrl = null;
  let sourceTrigger = null;
  let modelsLoaded = false;

  const node = (tag, text, className = '') => {
    const element = document.createElement(tag);
    element.textContent = text;
    element.className = className;
    return element;
  };
  const report = (text, failed = false) => {
    status.textContent = text;
    status.dataset.variant = failed ? 'error' : 'info';
  };
  const request = async (url, signal, body) => {
    const response = await fetch(url, {
      method: body === undefined ? 'GET' : 'POST',
      headers: authHeaders(body === undefined ? {} : { 'Content-Type': 'application/json' }),
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
    });
    const data = await response.json();
    signal.throwIfAborted();
    if (!response.ok) {
      if (response.status === 401) throw new Error('Sign in to access your captures.');
      if (data.detail?.code === 'embedding-unavailable') {
        throw new Error('This similarity model is unavailable. Use Exact text or check the model configuration.');
      }
      throw new Error(data.detail?.message || (typeof data.detail === 'string' ? data.detail : `Request failed (HTTP ${response.status}).`));
    }
    return data;
  };
  const clearSource = () => {
    sourceController?.abort();
    sourceController = null;
    if (sourceObjectUrl) URL.revokeObjectURL(sourceObjectUrl);
    sourceObjectUrl = null;
    sourceContent.replaceChildren();
    sourceStatus.textContent = '';
    source.hidden = true;
  };
  const updateControls = () => {
    run.disabled = searchController !== null;
    index.disabled = !currentJobId || currentState !== 'DONE' || !modelsLoaded || indexController !== null;
    index.textContent = indexController ? 'Indexing…' : 'Index current capture';
    scope.querySelector('[value="current"]').disabled = !currentJobId;
    find('current').textContent = currentJobId
      ? `Current capture: ${currentJobId} · ${currentState || 'checking status…'}. Indexing replaces its similarity index using the selected model.`
      : 'Attach to a completed capture to build its similarity index.';
    find('method-help').textContent = {
      lexical: 'Matches every word or quoted phrase. Exact text works without a similarity index.',
      hybrid: 'Combines exact text with similar indexed sections. Missing or outdated indexes are reported.',
      vector: 'Ranks indexed sections by similarity. The index must use the selected model.',
    }[mode.value];
    if (modelsLoaded) {
      find('model-help').textContent = {
        'hash-bucket-v1': 'Local concept matching is a deterministic projection with curated word groups, not a learned language model.',
        'openai-compatible': 'Uses the configured embedding service. Queries and indexed text are sent to that service.',
        'sentence-transformers': 'Uses the configured local semantic model; its optional dependencies and weights must be installed.',
      }[model.value] || 'Used for similarity search and explicit indexing.';
    }
  };
  const invalidate = () => {
    searchController?.abort();
    searchController = null;
    indexController?.abort();
    indexController = null;
    clearSource();
    results.replaceChildren();
    results.setAttribute('aria-busy', 'false');
    warnings.replaceChildren();
    warnings.hidden = true;
    updateControls();
  };

  const loadModels = async (controller) => {
    try {
      const data = await request('/embedders', controller.signal);
      if (contextController !== controller) return;
      const names = data.embedders;
      if (!Array.isArray(names) || !names.length || names.some(name => typeof name !== 'string')) {
        throw new Error('No similarity models were returned. Exact text is still available.');
      }
      const preferred = model.value || data.capture_default || data.default;
      model.replaceChildren(...names.map(name => {
        const option = node('option', name === 'hash-bucket-v1' ? 'Local concept matching' : name);
        option.value = name;
        return option;
      }));
      model.value = names.includes(preferred) ? preferred : names[0];
      model.disabled = false;
      modelsLoaded = true;
      updateControls();
    } catch (error) {
      if (controller.signal.aborted) return;
      find('model-help').textContent = error.message;
    }
  };
  const setJobState = (value) => {
    currentState = value;
    updateControls();
  };
  const setJobId = (jobId, { accountChanged = false } = {}) => {
    currentJobId = jobId && jobId !== 'demo' ? jobId : '';
    currentState = '';
    invalidate();
    contextController?.abort();
    const controller = new AbortController();
    contextController = controller;
    if (accountChanged) {
      query.value = '';
      scope.value = 'all';
      model.replaceChildren(node('option', 'Loading models…'));
      model.options[0].value = '';
      model.disabled = true;
      modelsLoaded = false;
    }
    if (!currentJobId) scope.value = 'all';
    if (!modelsLoaded) loadModels(controller);
    if (currentJobId) {
      request(`/jobs/${encodeURIComponent(currentJobId)}`, controller.signal).then(snapshot => {
        if (contextController === controller && !['DONE', 'FAILED', 'CANCELLED'].includes(currentState)) {
          setJobState(snapshot.state || 'UNKNOWN');
        }
      }).catch(error => {
        if (!controller.signal.aborted && !['DONE', 'FAILED', 'CANCELLED'].includes(currentState)) {
          setJobState('unavailable');
          find('current').textContent = `Current capture unavailable: ${error.message}`;
        }
      });
    }
    updateControls();
    report(accountChanged ? 'Access changed. Search your captures again.' : 'Search your completed captures. Exact text works without an index.');
  };

  // Keep the source download bounded even when an intermediary omits Content-Length.
  const readTile = async (response, signal) => {
    if (!response.ok) throw new Error(`Source screenshot unavailable (HTTP ${response.status}).`);
    const maxBytes = 32 * 1024 * 1024;
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    try {
      while (true) {
        const { value, done } = await reader.read();
        signal.throwIfAborted();
        if (done) break;
        size += value.byteLength;
        if (size > maxBytes) throw new Error('Source screenshot exceeds the 32 MiB preview limit.');
        chunks.push(value);
      }
    } finally {
      await reader.cancel();
      reader.releaseLock();
    }
    return new Blob(chunks, { type: 'image/png' });
  };
  const inspectSource = async (match, trigger) => {
    clearSource();
    sourceTrigger = trigger;
    const controller = new AbortController();
    sourceController = controller;
    source.hidden = false;
    source.focus();
    sourceStatus.textContent = 'Checking the captured text and its screenshot…';
    const quote = node('blockquote', match.quote, 'search-quote');
    sourceContent.append(quote);
    try {
      const citation = await request(`/jobs/${encodeURIComponent(match.job_id)}/cite`, controller.signal, {
        span: match.quote, start_char: match.match_start, markdown_sha256: match.markdown_sha256,
      });
      if (citation.job_id !== match.job_id || citation.span !== match.quote
        || citation.start_char !== match.match_start || citation.end_char !== match.match_end
        || citation.markdown_sha256 !== match.markdown_sha256
        || !Number.isSafeInteger(citation.tile_index) || citation.tile_index < 0
        || !/^[a-f0-9]{64}$/.test(citation.tile_sha256)
        || !['tile', 'dom_element'].includes(citation.support)) {
        throw new Error('The source response does not match this search result. Search again.');
      }
      const path = `artifact/tiles/tile_${String(citation.tile_index).padStart(4, '0')}.png`;
      if (citation.path !== path) throw new Error('The source screenshot path is invalid.');
      const response = await fetch(`/jobs/${encodeURIComponent(match.job_id)}/artifact/${path}`, {
        headers: authHeaders(), credentials: 'same-origin', cache: 'no-store',
        redirect: 'error', signal: controller.signal,
      });
      const blob = await readTile(response, controller.signal);
      const bytes = await blob.arrayBuffer();
      const signature = new Uint8Array(bytes, 0, Math.min(8, bytes.byteLength));
      if (signature.length !== 8 || ![137, 80, 78, 71, 13, 10, 26, 10].every((value, i) => value === signature[i])) {
        throw new Error('The source screenshot is not a PNG.');
      }
      if (!window.crypto?.subtle) throw new Error('Screenshot verification needs HTTPS or localhost.');
      const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)))
        .map(value => value.toString(16).padStart(2, '0')).join('');
      if (digest !== citation.tile_sha256) throw new Error('The screenshot changed after source verification. Search again.');
      controller.signal.throwIfAborted();
      sourceObjectUrl = URL.createObjectURL(blob);
      const image = document.createElement('img');
      image.dataset.searchSourceImage = '';
      image.alt = `Verified source tile ${citation.tile_index} for the selected excerpt`;
      image.src = sourceObjectUrl;
      await image.decode();
      controller.signal.throwIfAborted();
      const figure = node('figure', '', 'search-source-figure');
      const frame = node('div', '', 'search-source-frame');
      frame.append(image);
      if (citation.support === 'dom_element') {
        if (!Number.isInteger(citation.y0_px) || !Number.isInteger(citation.y1_px)
          || citation.y0_px < 0 || citation.y1_px <= citation.y0_px || citation.y1_px > image.naturalHeight) {
          throw new Error('The source highlight has invalid screenshot coordinates.');
        }
        const band = node('div', '', 'search-source-band');
        band.dataset.searchSourceBand = '';
        band.style.top = `${100 * citation.y0_px / image.naturalHeight}%`;
        band.style.height = `${100 * (citation.y1_px - citation.y0_px) / image.naturalHeight}%`;
        band.setAttribute('aria-label', 'Matching DOM element band');
        frame.append(band);
      }
      figure.append(frame, node('figcaption', `Tile ${citation.tile_index} · SHA-256 ${citation.tile_sha256}`));
      sourceContent.append(figure);
      sourceStatus.textContent = citation.support === 'dom_element'
        ? 'Verified source tile. The highlighted band is corroborated by a matching DOM element.'
        : 'Verified source tile. An exact text location is not available; the whole tile is shown.';
    } catch (error) {
      if (controller.signal.aborted || sourceController !== controller) return;
      if (sourceObjectUrl) URL.revokeObjectURL(sourceObjectUrl);
      sourceObjectUrl = null;
      sourceContent.replaceChildren(quote);
      sourceStatus.textContent = `Source could not be verified: ${error.message}`;
    }
  };

  const renderResults = (data, requestedMode) => {
    const matches = Array.isArray(data.matches) ? data.matches : [];
    for (const match of matches) {
      const card = node('article', '', 'search-result');
      card.dataset.searchResult = '';
      const title = node('h3', match.url || match.job_id);
      const meta = node('p', `Capture ${match.job_id} · line ${match.line_number}`, 'search-result-meta');
      const quote = node('blockquote', match.quote, 'search-quote');
      const actions = node('div', '', 'search-result-actions');
      const open = node('button', 'Open capture', 'search-button');
      open.type = 'button';
      open.dataset.searchOpen = '';
      open.addEventListener('click', () => {
        openJob(match.job_id);
        const renderedTab = document.querySelector('[data-tab-target="rendered"]');
        renderedTab?.click();
        renderedTab?.focus();
      });
      const cite = node('button', 'Verify source', 'search-button');
      cite.type = 'button';
      cite.dataset.searchCite = '';
      cite.disabled = typeof match.quote !== 'string' || !match.quote
        || !/^[a-f0-9]{64}$/.test(match.markdown_sha256)
        || !Number.isSafeInteger(match.match_start) || match.match_start < 0
        || !Number.isSafeInteger(match.match_end) || match.match_end <= match.match_start;
      cite.addEventListener('click', () => inspectSource(match, cite));
      actions.append(open, cite);
      // Original sites are navigation only: no key parameters, headers or referrer.
      try {
        const original = new URL(match.url);
        if (['https:', 'http:'].includes(original.protocol) && !original.username && !original.password) {
          const link = node('a', 'Original page', 'search-original');
          link.href = original.href;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
          link.referrerPolicy = 'no-referrer';
          actions.append(link);
        }
      } catch { /* A non-URL title remains plain captured text. */ }
      card.append(title, meta, quote, actions);
      results.append(card);
    }
    if (!matches.length) {
      results.append(node('p', data.total_scanned
        ? 'No matches in this scope. Try different words, Exact text, or index the current capture for similarity search.'
        : 'No completed captures in this scope. Run a capture or search all your captures.', 'placeholder'));
    }
    const notes = [];
    for (const [key, explanation] of Object.entries({
      unindexed: 'have no source-bound similarity index',
      stale: 'have an outdated similarity index',
      incompatible: 'use a different model or model configuration',
      unreadable: 'could not be read',
      oversized: 'exceed the source size limit',
    })) {
      if (data[key] > 0) notes.push(`${data[key]} capture(s) ${explanation}.`);
    }
    if (data.partial && !notes.length) notes.push('Search coverage is incomplete. Some captures were omitted.');
    if (notes.length && requestedMode === 'hybrid') notes.push('Exact text matches can still appear for captures without a usable similarity index.');
    warnings.replaceChildren(...notes.map(text => node('li', text)));
    warnings.hidden = !notes.length;
    const unit = requestedMode === 'lexical' ? 'captures' : 'sections';
    report(`${notes.length ? 'Partial results. ' : ''}Showing ${matches.length} of ${data.total_matched ?? matches.length} matching ${unit} across ${data.total_scanned ?? 0} captures.`);
  };

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!query.value.trim()) {
      report('Enter a search query.', true);
      query.focus();
      return;
    }
    if (scope.value === 'current' && !currentJobId) {
      report('Attach to a capture or search all your captures.', true);
      return;
    }
    if (mode.value !== 'lexical' && !modelsLoaded) {
      report('Choose an available model, or use Exact text.', true);
      return;
    }
    invalidate();
    const controller = new AbortController();
    searchController = controller;
    const body = {
      query: query.value.trim(), mode: mode.value, state: 'DONE',
      limit: Math.min(100, Math.max(1, Number(limit.value) || 25)), context_chars: 160,
    };
    if (scope.value === 'current') body.job_id = currentJobId;
    if (body.mode !== 'lexical') body.model = model.value;
    results.setAttribute('aria-busy', 'true');
    updateControls();
    report('Searching captures…');
    try {
      const data = await request('/jobs/search', controller.signal, body);
      if (searchController === controller) renderResults(data, body.mode);
    } catch (error) {
      if (!controller.signal.aborted) report(error.message || 'Search failed.', true);
    } finally {
      if (searchController === controller) {
        searchController = null;
        results.setAttribute('aria-busy', 'false');
        updateControls();
      }
    }
  });
  index.addEventListener('click', async () => {
    if (index.disabled) return;
    invalidate();
    const controller = new AbortController();
    indexController = controller;
    updateControls();
    report('Indexing the current capture…');
    try {
      const data = await request(`/jobs/${encodeURIComponent(currentJobId)}/embeddings/store`, controller.signal, {
        model: model.value, replace: true,
      });
      if (indexController === controller) {
        report(`Indexed ${data.stored} sections for capture ${data.job_id}. Run a similarity search to use this index.`);
      }
    } catch (error) {
      if (!controller.signal.aborted) report(`Indexing failed: ${error.message}`, true);
    } finally {
      if (indexController === controller) {
        indexController = null;
        updateControls();
      }
    }
  });
  for (const input of [query, scope, mode, model, limit]) {
    input.addEventListener('input', () => {
      invalidate();
      report('Search settings changed. Submit your query to refresh results.');
    });
  }
  const closeSource = () => {
    clearSource();
    (sourceTrigger?.isConnected ? sourceTrigger : query).focus();
  };
  find('source-close').addEventListener('click', closeSource);
  source.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeSource();
    }
  });
  window.addEventListener('pagehide', () => {
    invalidate();
    contextController?.abort();
  });
  return { setJobId, setJobState };
}

function initEventsPanel(root) {
  const logEl = root.querySelector('[data-events-log]');
  if (!logEl) {
    return null;
  }
  const statusEl = root.querySelector('[data-events-status]');
  const pauseButton = root.querySelector('[data-events-pause]');
  const resumeButton = root.querySelector('[data-events-resume]');
  let abortController = null;
  let streamTask = null;
  let activeJobId = root.dataset.jobId || 'demo';
  let cursor = null;

  const setStatus = (text, variant = 'info') => {
    if (!statusEl) {
      return;
    }
    statusEl.textContent = text;
    statusEl.dataset.variant = variant;
  };

  const resetLog = () => {
    logEl.innerHTML = '';
  };

  const appendEntry = (entry) => {
    const item = document.createElement('li');
    const meta = document.createElement('div');
    meta.className = 'event-feed__meta';
    meta.textContent = `${formatEventTimestamp(entry.timestamp)} · #${entry.sequence ?? '—'}`;
    const summary = document.createElement('div');
    summary.className = 'event-feed__summary';
    const snapshot = entry.snapshot || {};
    let details = snapshot.state || entry.event || 'snapshot';
    const progress = snapshot.progress || {};
    const done = progress.done ?? null;
    const total = progress.total ?? null;
    if (Number.isFinite(done) && Number.isFinite(total) && (done || total)) {
      details += ` · ${done}/${total} tiles`;
    }
    if (snapshot.error) {
      details += ` · ${snapshot.error}`;
    }
    if (!snapshot.state && entry.event && entry.event !== 'snapshot') {
      details = `${entry.event}${entry.data?.count ? ` #${entry.data.count}` : ''}`;
    }
    summary.textContent = details;
    item.append(meta, summary);
    logEl.prepend(item);
    while (logEl.children.length > MAX_EVENT_ROWS) {
      logEl.removeChild(logEl.lastChild);
    }
  };

  const formatEventData = (data) => {
    if (data === undefined || data === null) {
      return '';
    }
    if (typeof data === 'string') {
      return data;
    }
    try {
      return JSON.stringify(data);
    } catch {
      return String(data);
    }
  };

  const appendEventLine = (entry) => {
    const item = document.createElement('li');
    const meta = document.createElement('div');
    meta.className = 'event-feed__meta';
    meta.textContent = `${formatEventTimestamp(entry.timestamp)} · ${
      entry.event || 'event'
    }`;
    const summary = document.createElement('div');
    summary.className = 'event-feed__summary';
    let details = entry.event || 'event';
    if (entry.data) {
      const formatted = formatEventData(entry.data);
      if (formatted) {
        details += ` · ${formatted}`;
      }
    }
    summary.textContent = details;
    item.append(meta, summary);
    logEl.prepend(item);
    while (logEl.children.length > MAX_EVENT_ROWS) {
      logEl.removeChild(logEl.lastChild);
    }
  };

  const handleLine = (line) => {
    const trimmed = line.trim();
    if (!trimmed) {
      return;
    }
    try {
      const entry = JSON.parse(trimmed);
      const kind = entry.event || 'snapshot';
      if (kind === 'gap') {
        cursor = null;
        setStatus('Event history expired. Reloading retained progress…', 'warning');
        return;
      }
      if (Number.isInteger(entry.sequence) && cursor !== null && entry.sequence <= cursor) {
        return;
      }
      if (kind === 'heartbeat') {
        setStatus(`Heartbeat ${entry.data?.count ?? ''}`.trim(), 'pending');
      } else if (entry.snapshot) {
        appendEntry(entry);
        setStatus(`Event ${entry.sequence ?? '—'} received.`, 'success');
      } else if (entry.event) {
        appendEventLine(entry);
        setStatus(`Event ${entry.event}`, 'info');
      }
      if (Number.isInteger(entry.sequence)) {
        cursor = entry.sequence;
      }
    } catch (error) {
      console.error('Failed to parse events payload', error);
    }
  };

  const streamOnce = async (controller, jobId) => {
    const params = new URLSearchParams();
    if (cursor !== null) {
      params.set('after', String(cursor));
    }
    const template = root.dataset.eventsTemplate || '/jobs/{job_id}/events';
    const response = await fetch(buildTemplateUrl(template, jobId, params), {
      headers: authHeaders(),
      signal: controller.signal,
    });
    if (controller !== abortController || controller.signal.aborted) return;
    if (response.status === 404) {
      setStatus('Events feed not available yet.', 'warning');
      await sleep(EVENTS_RETRY_INTERVAL_MS);
      return;
    }
    if (response.status === 409) {
      cursor = null;
      setStatus('Event history expired. Reloading retained progress…', 'warning');
      return;
    }
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    if (!(response.body?.getReader)) {
      const text = await response.text();
      if (controller !== abortController || controller.signal.aborted) return;
      text.split('\n').forEach(handleLine);
      return;
    }
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    setStatus(`Streaming events for ${jobId}…`, 'success');
    while (controller === abortController && !controller.signal.aborted) {
      const { value, done } = await reader.read();
      if (controller !== abortController || controller.signal.aborted) return;
      if (done) {
        buffer += decoder.decode();
        if (buffer) {
          buffer.split('\n').forEach(handleLine);
        }
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      let newlineIndex = buffer.indexOf('\n');
      while (newlineIndex >= 0) {
        const line = buffer.slice(0, newlineIndex);
        handleLine(line);
        buffer = buffer.slice(newlineIndex + 1);
        newlineIndex = buffer.indexOf('\n');
      }
    }
  };

  const streamLoop = async (controller, jobId) => {
    while (controller === abortController && !controller.signal.aborted) {
      try {
        await streamOnce(controller, jobId);
      } catch (error) {
        if (controller !== abortController || controller.signal.aborted) {
          return;
        }
        console.error('Events feed failed', error);
        setStatus(error.message || 'Events feed error', 'error');
      }
      if (controller !== abortController || controller.signal.aborted) {
        break;
      }
      await sleep(EVENTS_RETRY_INTERVAL_MS);
    }
  };

  const connect = (jobId, { resetCursor = true } = {}) => {
    activeJobId = jobId || 'demo';
    if (resetCursor) {
      cursor = null;
    }
    resetLog();
    stop();
    abortController = new AbortController();
    setStatus(`Connecting to events for ${activeJobId}…`, 'pending');
    if (pauseButton) {
      pauseButton.disabled = false;
    }
    if (resumeButton) {
      resumeButton.disabled = true;
    }
    const controller = abortController;
    streamTask = streamLoop(controller, activeJobId).catch((error) => {
      if (controller === abortController && !controller.signal.aborted) {
        console.error('Events stream crashed', error);
        setStatus(error.message || 'Events feed error', 'error');
        if (resumeButton) {
          resumeButton.disabled = false;
        }
      }
    });
  };

  const stop = () => {
    if (abortController) {
      abortController.abort();
      abortController = null;
    }
    streamTask = null;
    if (pauseButton) {
      pauseButton.disabled = true;
    }
    if (resumeButton) {
      resumeButton.disabled = false;
    }
  };

  pauseButton?.addEventListener('click', () => {
    stop();
    setStatus('Stream paused.', 'warning');
  });

  resumeButton?.addEventListener('click', () => {
    if (resumeButton.disabled) {
      return;
    }
    connect(activeJobId, { resetCursor: false });
  });

  const appendSyntheticEvent = ({ event, data }) => {
    appendEventLine({
      event,
      data,
      timestamp: new Date().toISOString(),
    });
  };

  return { connect, stop, appendSyntheticEvent };
}

function initStreamControls(sse) {
  const runButton = document.getElementById('run-job');
  const urlInput = document.getElementById('job-url');
  const jobInput = document.getElementById('job-id');
  const profileSelect = document.getElementById('profile');
  const ocrSelect = document.getElementById('ocr-policy');
  const root = document.querySelector('[data-stream-root]');
  const statusEl = document.querySelector('[data-run-status]');
  if (!runButton || !jobInput || !root || !sse?.connect) {
    return;
  }

  const setRunStatus = (text, variant = 'info') => {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.dataset.variant = variant;
  };

  const submitJob = async () => {
    const urlValue = urlInput?.value.trim();
    if (!urlValue) {
      const existingJob = jobInput.value.trim();
      if (existingJob) {
        setRunStatus(`Attaching to job ${existingJob}…`);
        sse.connect(existingJob);
      } else {
        setRunStatus('Provide a URL or job id first.', 'error');
      }
      return;
    }

    const payload = { url: urlValue };
    if (profileSelect?.value) {
      payload.profile_id = profileSelect.value;
    }
    if (ocrSelect?.value) {
      payload.ocr_policy = ocrSelect.value;
    }

    runButton.disabled = true;
    setRunStatus('Submitting capture job…');
    try {
      const response = await fetch('/jobs', {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        const text = await response.text();
        throw new Error(text || `HTTP ${response.status}`);
      }
      const job = await response.json();
      if (job?.id) {
        jobInput.value = job.id;
        if (root) {
          root.dataset.jobId = job.id;
        }
        setRunStatus(`Job ${job.id} submitted. Connecting to stream…`, 'success');
        sse.connect(job.id);
      } else {
        setRunStatus('Submission succeeded but response missing job id.', 'error');
      }
    } catch (error) {
      console.error('Job submission failed', error);
      setRunStatus(error.message || 'Failed to submit job', 'error');
    } finally {
      runButton.disabled = false;
    }
  };

  runButton.addEventListener('click', submitJob);

  document.addEventListener(LINK_ACTION_EVENT, (event) => {
    const href = event?.detail?.href;
    if (!href || !urlInput) {
      return;
    }
    urlInput.value = href;
    if (runButton.disabled) {
      setRunStatus('A capture is already running. Please wait for it to finish.', 'warning');
      return;
    }
    setRunStatus(`Submitting capture for ${href}…`);
    submitJob();
  });

  const refreshButton = document.querySelector('[data-links-refresh]');
  if (refreshButton) {
    const manualRefresh = async () => {
      const template = root.dataset.linksTemplate || '/jobs/{job_id}/links.json';
      const jobId = root.dataset.jobId || jobInput.value.trim() || 'demo';
      const url = buildTemplateUrl(template, jobId);
      try {
        const response = await fetch(url, { headers: authHeaders() });
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        const data = await response.json();
        const target = root.querySelector('[data-sse-field=\"links\"]');
        renderLinks(target, JSON.stringify(data));
      } catch (error) {
        console.error('Failed to refresh links', error);
      }
    };

    refreshButton.addEventListener('click', () => {
      const jobId = root.dataset.jobId || jobInput.value.trim() || 'demo';
      if (sse?.refreshLinks) {
        sse.refreshLinks(jobId);
        return;
      }
      manualRefresh();
    });
  }

}

function init() {
  setupTabs();
  const sse = initSseHandlers();
  initStreamControls(sse);
  const profiles = setupProfiles({
    select: document.getElementById('profile'),
    host: document.querySelector('[data-profile-manager]'),
    headers: authHeaders,
  });
  setupAuthentication(() => {
    apiKeyOverride = '';
    profiles.reset();
    document.querySelectorAll('[data-sse-field]').forEach(el => { el.textContent = ''; });
    sse?.connect('demo', { accountChanged: true });
  }).catch(error => console.error('Authentication settings unavailable', error));
}

init();

function buildTemplateUrl(template, jobId, params) {
  const target = template.replace('{job_id}', encodeURIComponent(jobId || 'demo'));
  if (!params || !params.toString()) {
    return target;
  }
  const separator = target.includes('?') ? '&' : '?';
  return `${target}${separator}${params.toString()}`;
}

function formatEventTimestamp(value) {
  if (!value) {
    return '—';
  }
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

function sleep(ms) {
  return new Promise((resolve) => {
    setTimeout(resolve, ms);
  });
}
function renderDomAssistSummary(summaryEl, tableEl, summary) {
  const hasData = summary && typeof summary.count === 'number' && summary.count > 0;
  if (summaryEl) {
    if (!hasData) {
      summaryEl.textContent = 'No DOM assists recorded yet.';
      summaryEl.classList.add('placeholder');
    } else {
      const reasonCount = summary.reasons?.length || 0;
      const density = typeof summary.assist_density === 'number' ? ` · density ${(summary.assist_density * 100).toFixed(1)}%` : '';
      summaryEl.textContent = `${summary.count} assist${summary.count === 1 ? '' : 's'} · ${reasonCount} reason${reasonCount === 1 ? '' : 's'}${density}`;
      summaryEl.classList.remove('placeholder');
    }
  }
  if (!tableEl) {
    return;
  }
  if (!hasData) {
    tableEl.innerHTML = '<p class="placeholder">DOM assist reasons will appear here once assists trigger.</p>';
    return;
  }
  const rows = Array.isArray(summary.reason_counts) && summary.reason_counts.length
    ? summary.reason_counts
    : (summary.reasons || []).map((reason) => ({ reason, count: '' }));
  const sample = summary.sample || {};
  const sampleRow = sample.dom_text
    ? `<div class="dom-assist-table__note">Sample (${escapeHtml(sample.reason || 'unknown')}): <code>${escapeHtml(sample.dom_text)}</code></div>`
    : '';
  const table = [
    '<table>',
    '<thead><tr><th>Reason</th><th>Count</th><th>Ratio</th></tr></thead>',
    '<tbody>',
    ...rows.map((entry) => `<tr><td>${escapeHtml(String(entry.reason ?? 'unknown'))}</td><td>${entry.count ?? ''}</td><td>${formatRatio(entry.ratio)}</td></tr>`),
    '</tbody></table>',
    sampleRow,
  ].join('');
  tableEl.innerHTML = table;
}

function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatRatio(value) {
  if (typeof value !== 'number') {
    return '';
  }
  return `${(value * 100).toFixed(1)}%`;
}
