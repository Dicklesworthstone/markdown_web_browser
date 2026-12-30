// Shared browser access and rendering boundaries. DOMPurify 3.4.16 is vendored
// in purify.min.js under the adjacent license; do not insert untrusted HTML
// before sanitizing it. Safe HTML tables, SVG and MathML retain their markup.
export function safeHtml(value) {
  if (!window.DOMPurify?.isSupported) {
    throw new Error('The HTML sanitizer could not load. Reload this page.');
  }
  const fragment = window.DOMPurify.sanitize(String(value), {
    RETURN_DOM_FRAGMENT: true,
    SANITIZE_NAMED_PROPS: true,
    FORBID_TAGS: ['style', 'form', 'button', 'textarea', 'select'],
    FORBID_ATTR: ['style', 'srcset'],
  });
  for (const element of fragment.querySelectorAll('*')) {
    if (element.tagName === 'INPUT') {
      if (element.type === 'checkbox') element.disabled = true;
      else element.remove();
    }
    for (const name of ['href', 'src', 'xlink:href', 'action', 'formaction', 'poster']) {
      if (!element.hasAttribute(name)) continue;
      try {
        const url = new URL(element.getAttribute(name), window.location.href);
        const allowed = name === 'href' ? ['http:', 'https:', 'mailto:', 'tel:'] : ['http:', 'https:'];
        if (!allowed.includes(url.protocol)) element.removeAttribute(name);
      } catch {
        element.removeAttribute(name);
      }
    }
    if (element.tagName === 'A') element.setAttribute('rel', 'noopener noreferrer');
  }
  return fragment;
}

// A block of code, or the comment in front of recognized text that tells where its links and code are.
const INLINE = /^[ \t]*(`{3,}|~{3,})[^\n]*\n(?:[\s\S]*?\n)??[ \t]*\1[`~]*[ \t]*$|<!-- inline: ([^<>\r\n]*) -->(?:\n\n)?/gm;
const ENTITIES = { amp: '&', lt: '<', gt: '>', '#46': '.', '#58': ':', '#64': '@' };

// Write them into the text, as write_inline in app/citations.py does.
export function writeInline(markdown) {
  const comments = [...markdown.matchAll(INLINE)].filter(match => match[2] !== undefined);
  let result = markdown.slice(0, comments[0]?.index);
  comments.forEach((match, number) => {
    const comment = match[0].trimEnd().length;
    // Places are counted in characters, and some of them are two in a string.
    const text = Array.from(markdown.slice(match.index + comment, comments[number + 1]?.index));
    let cursor = match[0].length - comment;
    let link = null; // one that has begun: where it ends and leads
    const write = until => {
      result += text.slice(cursor, until).join('');
      cursor = until;
    };
    const close = () => {
      write(link.end);
      result += `](${link.target.replace(/[()]/g, '\\$&')})`;
      link = null;
    };
    for (const [, offset, length, target] of match[2].matchAll(/(?<!\S)(\d{1,9})\+(\d{1,9})=(code|https?:\/\/\S+|mailto:\S+)(?!\S)/gi)) {
      const start = Number(offset);
      const end = start + Number(length);
      if (link && link.end <= start) close();
      let code = text.slice(start, end).join('');
      if (start < cursor || end > text.length || !code.trim() || code.includes('\n') || code.includes('<!--')) continue;
      if (target !== 'code') {
        if (link) continue;
        write(start);
        result += '[';
        link = { end, target };
      } else if (!link || end <= link.end) {
        write(start);
        code = code.replace(/&(amp|lt|gt|#46|#58|#64);/g, (_, name) => ENTITIES[name]).replace(/\\(.)/g, '$1');
        const line = text.lastIndexOf('\n', Math.max(start - 1, 0));
        const first = line < 0 ? markdown[markdown.lastIndexOf('\n', match.index) + 1] : text[line + 1];
        if (first === '|') code = code.replaceAll('|', '\\|'); // A table divides its cells first.
        const ticks = '`'.repeat(1 + Math.max(0, ...(code.match(/`+/g) ?? []).map(run => run.length)));
        const space = code.startsWith('`') || code.endsWith('`') ? ' ' : '';
        result += ticks + space + code + space + ticks;
        cursor = end;
      }
    }
    if (link) close();
    write(text.length);
  });
  return result;
}

export function safeLink(value) {
  try {
    const url = new URL(value, window.location.href);
    return ['http:', 'https:', 'mailto:', 'tel:'].includes(url.protocol) ? url.href : '#';
  } catch {
    return '#';
  }
}

export function renderSafeHtml(element, value) {
  try {
    element.replaceChildren(safeHtml(value));
  } catch (error) {
    // A missing dependency must never turn into an unsafe fallback.
    element.textContent = String(value);
    console.error(error);
  }
}

// Bound reads even when an intermediary omits Content-Length.
export async function readSourceBytes(response, signal, maxMiB, label) {
  if (!response.ok) throw new Error(`${label} unavailable (HTTP ${response.status}).`);
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { value, done } = await reader.read();
      signal.throwIfAborted();
      if (done) break;
      size += value.byteLength;
      if (size > maxMiB * 1024 * 1024) throw new Error(`${label} exceeds the ${maxMiB} MiB preview limit.`);
      chunks.push(value);
    }
  } finally {
    await reader.cancel();
    reader.releaseLock();
  }
  return new Blob(chunks).arrayBuffer();
}

// Resolve a PNG only on our authenticated origin. A source record is never
// authority to send credentials to a URL supplied in capture metadata.
export async function verifiedTile(jobId, tile, headers, signal) {
  const path = `artifact/tiles/tile_${String(tile.index).padStart(4, '0')}.png`;
  if (!Number.isSafeInteger(tile.index) || tile.index < 0 || tile.path !== path ||
      !/^[a-f0-9]{64}$/.test(tile.sha256)) {
    throw new Error('The source screenshot metadata is invalid.');
  }
  if (!window.crypto?.subtle) throw new Error('Screenshot verification needs HTTPS or localhost.');
  const response = await fetch(`/jobs/${encodeURIComponent(jobId)}/artifact/${path}`, {
    headers, credentials: 'same-origin', cache: 'no-store', redirect: 'error', signal,
  });
  const bytes = await readSourceBytes(response, signal, 32, 'Source screenshot');
  const signature = new Uint8Array(bytes, 0, Math.min(8, bytes.byteLength));
  if (signature.length !== 8 || ![137, 80, 78, 71, 13, 10, 26, 10].every((value, i) => value === signature[i])) {
    throw new Error('The source screenshot is not a PNG.');
  }
  const digest = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)))
    .map(value => value.toString(16).padStart(2, '0')).join('');
  if (digest !== tile.sha256) throw new Error('The screenshot changed after source verification. Try again.');
  const png = new DataView(bytes);
  if (bytes.byteLength < 24 || png.getUint32(12) !== 0x49484452 ||
      png.getUint32(16) * png.getUint32(20) > 32 * 1024 * 1024) {
    throw new Error('Invalid PNG header or screenshot above the 32 megapixel preview limit.');
  }
  signal.throwIfAborted();
  return new Blob([bytes], { type: 'image/png' });
}

export function verifiedCitationTile(citation, jobId, hash, span, headers, signal) {
  if (citation.job_id !== jobId || citation.span !== span.quote ||
      citation.start_char !== span.start_char || citation.end_char !== span.end_char ||
      citation.markdown_sha256 !== hash || !['tile', 'dom_element', 'ocr_line'].includes(citation.support)) {
    throw new Error('The source response does not match the selected excerpt.');
  }
  return verifiedTile(jobId, {
    index: citation.tile_index, sha256: citation.tile_sha256, path: citation.path,
  }, headers, signal);
}

export function sourceHighlight(citation, height) {
  if (!Number.isInteger(citation.y0_px) || !Number.isInteger(citation.y1_px)
    || citation.y0_px < 0 || citation.y1_px <= citation.y0_px || citation.y1_px > height) {
    throw new Error('The source highlight has invalid screenshot coordinates.');
  }
  const band = document.createElement('div');
  band.style.top = `${100 * citation.y0_px / height}%`;
  band.style.height = `${100 * (citation.y1_px - citation.y0_px) / height}%`;
  band.setAttribute('aria-label', citation.support === 'ocr_line' ? 'Matching OCR line band' : 'Matching DOM element band');
  return band;
}

function clearLegacyApiKey() {
  // Session changes must not leave an older header credential in another
  // browser source. Consumers also clear their in-memory override so blocked
  // storage or history access cannot restore the previous account.
  try {
    localStorage.removeItem('mdwb_api_key');
  } catch {
    // Storage may be unavailable in restricted browser contexts.
  }
  try {
    document.cookie = 'mdwb_api_key=; Max-Age=0; path=/; SameSite=Lax';
  } catch {
    // The separate HttpOnly mdwb_session cookie is managed by the server.
  }
  try {
    const url = new URL(window.location.href);
    if (url.searchParams.has('api_key')) {
      url.searchParams.delete('api_key');
      window.history.replaceState(window.history.state, '', url.href);
    }
  } catch {
    // Consumers still disable legacy lookup for this page after onChange.
  }
}

export async function setupAuthentication(onChange = () => {}) {
  const response = await fetch('/auth/config');
  if (!response.ok) throw new Error('Could not load authentication settings');
  const config = await response.json();
  if (!config.required) return;
  // The HttpOnly session cookie changes for every tab on this origin.
  // Broadcast only an invalidation, never the credential or account identity.
  const sessionChannel = typeof BroadcastChannel === 'function'
    ? new BroadcastChannel('mdwb-session-change') : null;
  const resetAccess = () => {
    clearLegacyApiKey();
    onChange();
  };
  const sessionChanged = () => {
    sessionChannel?.postMessage('changed');
    resetAccess();
  };
  const form = document.createElement('form');
  form.setAttribute('aria-label', 'API access');
  const label = document.createElement('label');
  label.textContent = 'API key ';
  const input = document.createElement('input');
  input.type = 'password';
  input.autocomplete = 'off';
  input.required = true;
  input.setAttribute('aria-label', 'API key');
  const button = document.createElement('button');
  button.type = 'submit';
  button.textContent = 'Sign in';
  const logout = document.createElement('button');
  logout.type = 'button';
  logout.textContent = 'Sign out';
  const message = document.createElement('span');
  message.setAttribute('role', 'status');
  const resetOtherSession = () => {
    input.value = '';
    message.textContent = ' Access changed. Using the current session.';
    resetAccess();
  };
  if (sessionChannel) sessionChannel.onmessage = resetOtherSession;
  window.addEventListener('pageshow', event => {
    if (event.persisted) resetOtherSession();
  });
  label.append(input);
  form.append(label, button, logout, message);
  document.body.prepend(form);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const key = input.value;
    input.value = '';
    const result = await fetch('/auth/session', {
      method: 'POST', headers: { [config.header]: key },
    });
    message.textContent = result.ok ? ' Signed in' : ' Sign-in failed';
    if (result.ok) sessionChanged();
  });
  logout.addEventListener('click', async () => {
    const result = await fetch('/auth/session', { method: 'DELETE' });
    message.textContent = result.ok ? ' Signed out' : ' Sign-out failed';
    if (result.ok) sessionChanged();
  });
}

export function setupProfiles({ select, host, headers = value => value, onChange = () => {} }) {
  if (!select || !host) return { reset() {}, refresh() {} };
  let profiles = new Map();
  let account = 0;
  let listController = null;
  let importController = null;
  const details = document.createElement('details');
  details.className = 'profile-import';
  const summary = document.createElement('summary');
  summary.textContent = 'Import saved login';
  const form = document.createElement('form');
  form.setAttribute('aria-label', 'Import saved login');
  const explanation = document.createElement('p');
  explanation.textContent = 'Upload Playwright storage-state JSON with your cookies, local storage, and IndexedDB. Importing an existing name replaces the revision shown in this list.';
  const nameLabel = document.createElement('label');
  nameLabel.textContent = 'Profile name ';
  const name = document.createElement('input');
  name.name = 'profile_id';
  name.required = true;
  name.maxLength = 128;
  name.pattern = '[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}';
  name.autocomplete = 'off';
  name.setAttribute('aria-label', 'Profile name');
  nameLabel.append(name);
  const fileLabel = document.createElement('label');
  fileLabel.textContent = 'Storage-state file ';
  const file = document.createElement('input');
  file.type = 'file';
  file.accept = '.json,application/json';
  file.required = true;
  file.setAttribute('aria-label', 'Storage-state file');
  fileLabel.append(file);
  const submit = document.createElement('button');
  submit.type = 'submit';
  submit.textContent = 'Import login';
  const reload = document.createElement('button');
  reload.type = 'button';
  reload.textContent = 'Refresh profiles';
  const message = document.createElement('span');
  message.className = 'profile-message';
  message.setAttribute('role', 'status');
  message.setAttribute('aria-live', 'polite');
  form.append(explanation, nameLabel, fileLabel, submit);
  details.append(summary, form);
  host.append(details, reload, message);

  function options(selected = '') {
    const empty = document.createElement('option');
    empty.value = '';
    empty.textContent = 'No saved login';
    const choices = [...profiles.values()].map(profile => {
      const option = document.createElement('option');
      option.value = profile.id;
      option.textContent = `${profile.id} (${profile.cookie_count} cookies, ${profile.origin_count} origins)`;
      return option;
    });
    select.replaceChildren(empty, ...choices);
    select.value = profiles.has(selected) ? selected : '';
  }

  async function refresh(selected = select.value) {
    listController?.abort();
    const controller = new AbortController();
    listController = controller;
    const observedAccount = account;
    select.disabled = true;
    reload.disabled = true;
    try {
      const response = await fetch('/profiles', { headers: headers({}), signal: controller.signal });
      if (!response.ok) throw new Error(response.status === 401 ? 'Sign in to load saved logins.' : 'Could not load saved logins.');
      const body = await response.json();
      if (controller.signal.aborted || observedAccount !== account) return;
      if (!Array.isArray(body.profiles)) throw new Error('Could not load saved logins.');
      const previous = select.value;
      const previousRevision = profiles.get(previous)?.revision;
      profiles = new Map(body.profiles.map(profile => [profile.id, profile]));
      options(selected);
      message.textContent = profiles.size ? `${profiles.size} saved login${profiles.size === 1 ? '' : 's'}.` : 'No saved logins yet.';
      if (previous !== select.value || previousRevision !== profiles.get(select.value)?.revision) onChange();
    } catch (error) {
      if (!controller.signal.aborted && observedAccount === account) message.textContent = error.message;
    } finally {
      if (listController === controller && observedAccount === account) {
        select.disabled = false;
        reload.disabled = false;
      }
    }
  }

  select.addEventListener('change', () => {
    name.value = select.value;
    file.value = '';
    onChange();
  });
  reload.addEventListener('click', () => refresh());
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const chosen = file.files?.[0];
    const profileId = name.value.trim();
    if (!chosen || !/^[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}$/.test(profileId) || profileId.endsWith('.')) {
      message.textContent = 'Choose a JSON file and a valid profile name.';
      return;
    }
    if (chosen.size > 2 * 1024 * 1024) {
      message.textContent = 'Storage-state files must be at most 2 MiB.';
      return;
    }
    importController?.abort();
    const controller = new AbortController();
    importController = controller;
    const observedAccount = account;
    const revision = profiles.get(profileId)?.revision ?? null;
    submit.disabled = true;
    message.textContent = 'Importing saved login…';
    try {
      let storageState;
      try {
        storageState = JSON.parse(await chosen.text());
      } catch {
        throw new Error('Choose a valid Playwright storage-state JSON file.');
      }
      if (controller.signal.aborted || observedAccount !== account) return;
      const response = await fetch(`/profiles/${encodeURIComponent(profileId)}`, {
        method: 'PUT', headers: headers({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ storage_state: storageState, expected_revision: revision }),
        signal: controller.signal,
      });
      if (controller.signal.aborted || observedAccount !== account) return;
      if (!response.ok) {
        const errors = {
          401: 'Sign in before importing a saved login.',
          409: 'This profile changed. Refresh profiles, review the name, and import again.',
          413: 'Storage state exceeds the 2 MiB limit.',
          422: 'Invalid Playwright storage state. Export cookies, local storage, and IndexedDB.',
          503: 'Saved login storage is temporarily unavailable.',
        };
        throw new Error(errors[response.status] || `Import failed (HTTP ${response.status}).`);
      }
      file.value = '';
      // Even replacement of the selected ID changes the login revision.
      onChange();
      await refresh(profileId);
      if (controller.signal.aborted || observedAccount !== account) return;
      message.textContent = `Saved login ${profileId} imported.`;
      details.open = false;
    } catch (error) {
      if (!controller.signal.aborted && observedAccount === account) message.textContent = error.message;
    } finally {
      if (importController === controller && observedAccount === account) submit.disabled = false;
    }
  });

  function reset() {
    account += 1;
    listController?.abort();
    importController?.abort();
    profiles.clear();
    options();
    form.reset();
    name.value = '';
    file.value = '';
    submit.disabled = false;
    details.open = false;
    message.textContent = '';
    onChange();
    return refresh();
  }

  options();
  refresh();
  return { reset, refresh };
}
