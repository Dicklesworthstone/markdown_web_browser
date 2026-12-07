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
