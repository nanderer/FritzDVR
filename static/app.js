const state = { events: [], selected: null, restoringScroll: false, pendingScrollRestore: null };
const $ = (selector) => document.querySelector(selector);
const statusEl = $('#status');
const dateInput = $('#date');
const searchInput = $('#search');
const guideEl = $('#guide');
const dialog = $('#event-dialog');
const manualDialog = $('#manual-dialog');
const UI_KEYS = {
  rememberTab: 'fritzEpg.rememberTab',
  rememberScroll: 'fritzEpg.rememberScroll',
  activeTab: 'fritzEpg.activeTab',
  scrollPrefix: 'fritzEpg.scroll.',
};
let lastScrollY = window.scrollY;
let lastScrollTime = performance.now();
let scrollJumpTimer;

function readBoolSetting(key, fallback = true) {
  const value = localStorage.getItem(key);
  return value === null ? fallback : value === '1';
}

function writeBoolSetting(key, value) {
  localStorage.setItem(key, value ? '1' : '0');
}

function currentView() {
  return document.querySelector('.tab.active')?.dataset.view || 'guide';
}

function syncCompactHeader() {
  const view = currentView();
  document.querySelectorAll('[data-compact-view]').forEach((button) => {
    button.classList.toggle('active', button.dataset.compactView === view);
  });
  const actions = $('#compact-actions');
  if (!actions) return;
  if (view === 'recordings') {
    actions.innerHTML = `
      <button data-compact-action="manual" class="primary">Manuelle Aufnahme</button>
      <button data-compact-action="now" class="secondary">Jetzt</button>
      <button data-compact-action="reload-recordings" class="secondary">Neu laden</button>
    `;
  } else if (view === 'conflicts') {
    actions.innerHTML = '<button data-compact-action="reload-conflicts" class="secondary">Neu berechnen</button>';
  } else {
    actions.innerHTML = `
      <button data-compact-action="refresh" class="secondary">EPG aktualisieren</button>
      <button data-compact-action="today" class="secondary">Heute</button>
    `;
  }
}

function runCompactAction(action) {
  if (action === 'manual') openManualRecording();
  if (action === 'now') scrollToCurrentRecording();
  if (action === 'reload-recordings') loadRecordings();
  if (action === 'reload-conflicts') loadConflicts();
  if (action === 'refresh') $('#refresh')?.click();
  if (action === 'today') {
    dateInput.value = new Date().toLocaleDateString('sv-SE');
    searchInput.value = '';
    renderWeek();
    loadGuide();
  }
}

function updateScrollUi() {
  const y = window.scrollY;
  const now = performance.now();
  const dt = Math.max(1, now - lastScrollTime);
  const speed = Math.abs(y - lastScrollY) / dt;
  const maxY = Math.max(0, document.documentElement.scrollHeight - window.innerHeight);
  document.body.classList.toggle('compact-ui', y > 130);
  const showJumps = y > 450 || speed > 1.1;
  document.body.classList.toggle('show-scroll-jumps', showJumps);
  $('#scroll-top')?.toggleAttribute('disabled', y < 40);
  $('#scroll-bottom')?.toggleAttribute('disabled', y > maxY - 40);
  if (showJumps) {
    clearTimeout(scrollJumpTimer);
    scrollJumpTimer = setTimeout(() => document.body.classList.remove('show-scroll-jumps'), 2400);
  }
  lastScrollY = y;
  lastScrollTime = now;
}

function rememberCurrentScroll() {
  if (!readBoolSetting(UI_KEYS.rememberScroll)) return;
  localStorage.setItem(`${UI_KEYS.scrollPrefix}${currentView()}`, String(Math.round(window.scrollY)));
}

function restoreScrollForView(view) {
  if (!readBoolSetting(UI_KEYS.rememberScroll)) return;
  const raw = localStorage.getItem(`${UI_KEYS.scrollPrefix}${view}`);
  if (raw === null) return;
  const y = Number(raw);
  if (!Number.isFinite(y)) return;
  state.restoringScroll = true;
  const restore = () => window.scrollTo(0, y);
  requestAnimationFrame(restore);
  setTimeout(restore, 100);
  setTimeout(restore, 500);
  setTimeout(() => { state.restoringScroll = false; }, 700);
}

function activateTab(view, { remember = true, restoreScroll = false } = {}) {
  const tab = document.querySelector(`.tab[data-view="${view}"]`);
  const target = $(`#${view}-view`);
  if (!tab || !target) return false;
  rememberCurrentScroll();
  document.querySelectorAll('.tab, .view').forEach((el) => el.classList.remove('active'));
  tab.classList.add('active');
  target.classList.add('active');
  if (remember && readBoolSetting(UI_KEYS.rememberTab)) localStorage.setItem(UI_KEYS.activeTab, view);
  syncCompactHeader();
  if (view === 'recordings') { loadRecordings(); loadRules(); }
  if (view === 'conflicts') loadConflicts();
  if (restoreScroll) {
    state.pendingScrollRestore = view;
    restoreScrollForView(view);
  }
  return true;
}

function finishPendingScrollRestore(view) {
  if (state.pendingScrollRestore !== view) return;
  restoreScrollForView(view);
  state.pendingScrollRestore = null;
}

function restoreInitialTab() {
  const rememberTab = readBoolSetting(UI_KEYS.rememberTab);
  const view = rememberTab ? (localStorage.getItem(UI_KEYS.activeTab) || 'guide') : 'guide';
  if (!activateTab(view, { remember: false, restoreScroll: true })) {
    activateTab('guide', { remember: false, restoreScroll: true });
  }
}

function initUiSettings() {
  const rememberTab = $('#remember-tab');
  const rememberScroll = $('#remember-scroll');
  if (rememberTab) {
    rememberTab.checked = readBoolSetting(UI_KEYS.rememberTab);
    rememberTab.addEventListener('change', () => {
      writeBoolSetting(UI_KEYS.rememberTab, rememberTab.checked);
      if (rememberTab.checked) localStorage.setItem(UI_KEYS.activeTab, currentView());
      else localStorage.removeItem(UI_KEYS.activeTab);
    });
  }
  if (rememberScroll) {
    rememberScroll.checked = readBoolSetting(UI_KEYS.rememberScroll);
    rememberScroll.addEventListener('change', () => {
      writeBoolSetting(UI_KEYS.rememberScroll, rememberScroll.checked);
      if (!rememberScroll.checked) {
        Object.keys(localStorage)
          .filter((key) => key.startsWith(UI_KEYS.scrollPrefix))
          .forEach((key) => localStorage.removeItem(key));
      } else {
        rememberCurrentScroll();
      }
    });
  }
}

function installFavicon() {
  document.querySelectorAll('link[rel~="icon"]').forEach((link) => link.remove());
  const icon = document.createElement('link');
  icon.rel = 'icon';
  icon.type = 'image/svg+xml';
  icon.href = `/favicon.svg?v=${Date.now()}`;
  document.head.appendChild(icon);
}

installFavicon();
dateInput.value = new Date().toLocaleDateString('sv-SE');

const dateValue = (date) => {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
};

const dateTimeLocalValue = (date) => `${dateValue(date)}T${String(date.getHours()).padStart(2, '0')}:${String(date.getMinutes()).padStart(2, '0')}`;

function renderWeek() {
  const selected = new Date(`${dateInput.value}T12:00:00`);
  const monday = new Date(selected);
  monday.setDate(selected.getDate() - ((selected.getDay() + 6) % 7));
  const today = dateValue(new Date());
  const names = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So'];
  $('#week-days').innerHTML = names.map((name, index) => {
    const day = new Date(monday);
    day.setDate(monday.getDate() + index);
    const value = dateValue(day);
    return `<button class="week-day ${value === dateInput.value ? 'active' : ''} ${value === today ? 'today' : ''}" data-date="${value}">
      <span>${name}</span><strong>${day.getDate()}</strong>
    </button>`;
  }).join('');
  document.querySelectorAll('.week-day').forEach((button) => button.addEventListener('click', () => {
    dateInput.value = button.dataset.date;
    searchInput.value = '';
    renderWeek();
    loadGuide();
  }));
}

function shiftWeek(days) {
  const selected = new Date(`${dateInput.value}T12:00:00`);
  selected.setDate(selected.getDate() + days);
  dateInput.value = dateValue(selected);
  searchInput.value = '';
  renderWeek();
  loadGuide();
}

const api = async (url, options = {}) => {
  const response = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options,
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
  return payload;
};

const formatTime = (timestamp) => new Intl.DateTimeFormat('de-DE', {
  hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Berlin',
}).format(new Date(timestamp * 1000));

const formatDateTime = (timestamp) => new Intl.DateTimeFormat('de-DE', {
  weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: 'Europe/Berlin',
}).format(new Date(timestamp * 1000));

const formatSearchTime = (start, end) => {
  const date = new Intl.DateTimeFormat('de-DE', {
    weekday: 'short', day: '2-digit', month: '2-digit', timeZone: 'Europe/Berlin',
  }).format(new Date(start * 1000));
  return `${date} · ${formatTime(start)}–${formatTime(end)}`;
};

const formatBytes = (bytes) => {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let value = Number(bytes) || 0;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 || unit === 0 ? 0 : 1)} ${units[unit]}`;
};

const escapeHtml = (value = '') => String(value).replace(/[&<>'"]/g, (char) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
})[char]);

const setText = (selector, value) => {
  const element = $(selector);
  if (element) element.textContent = value;
  return element;
};

function toast(message) {
  const el = $('#toast');
  el.textContent = message;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), 2500);
}

async function loadStatus() {
  try {
    const data = await api('/api/status');
    const last = data.metadata.last_import;
    const running = data.metadata.import_status?.state === 'running';
    if (data.hardware?.label) setText('#hardware-label', data.hardware.label);
    statusEl.className = `status ${last?.state === 'error' ? 'error' : 'ok'}`;
    statusEl.lastElementChild.textContent = running
      ? 'EPG wird aktualisiert …'
      : `${data.counts.channels} Sender · ${data.counts.events} Sendungen`;
    const diskStatus = $('#disk-status');
    if (diskStatus && data.disk) {
      diskStatus.hidden = false;
      diskStatus.textContent = `Platte: ${formatBytes(data.disk.free)} frei · ${data.disk.percent}% belegt`;
      diskStatus.classList.toggle('danger', data.disk.free < 2 * 1024 ** 3 || data.disk.percent >= 98);
      diskStatus.title = data.disk.path || '';
    }
    setText('#recording-count', data.counts.recordings);
    const conflictCount = data.counts.conflicts || 0;
    const conflictsTab = $('#conflicts-tab');
    const compactConflictsTab = $('#compact-conflicts-tab');
    const conflictBadge = setText('#conflict-count', conflictCount);
    conflictBadge?.classList.toggle('warning', Boolean(conflictCount));
    if (conflictsTab) conflictsTab.hidden = !conflictCount;
    if (compactConflictsTab) compactConflictsTab.hidden = !conflictCount;
    if (!conflictCount && conflictsTab?.classList.contains('active')) {
      activateTab('guide');
    }
  } catch (error) {
    statusEl.className = 'status error';
    statusEl.lastElementChild.textContent = error.message;
  }
}

async function loadGuide() {
  guideEl.innerHTML = '<div class="empty">Programmdaten werden geladen …</div>';
  const params = new URLSearchParams({ date: dateInput.value, q: searchInput.value.trim() });
  try {
    const data = await api(`/api/events?${params}`);
    state.events = data.events;
    state.globalSearch = data.global_search;
    const context = $('#search-context');
    context.hidden = !data.global_search;
    context.textContent = data.global_search ? `Suche in allen zukünftigen EPG-Daten · ${data.events.length} Treffer` : '';
    renderGuide();
    finishPendingScrollRestore('guide');
  } catch (error) {
    guideEl.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

function renderGuide() {
  guideEl.classList.toggle('global-search', Boolean(state.globalSearch));
  if (!state.events.length) {
    guideEl.innerHTML = '<div class="empty">Für diesen Tag wurden keine passenden Sendungen gefunden.</div>';
    return;
  }
  const groups = new Map();
  for (const event of state.events) {
    if (!groups.has(event.channel_name)) groups.set(event.channel_name, []);
    groups.get(event.channel_name).push(event);
  }
  guideEl.innerHTML = [...groups.entries()].map(([channel, events]) => `
    <article class="channel-row">
      <div class="channel-name">${escapeHtml(channel)}</div>
      <div class="events">
        ${events.map((event) => `
          <button class="event ${event.end_ts * 1000 <= Date.now() ? 'past' : ''}" data-event-id="${event.id}">
            <span class="event-time">${state.globalSearch ? formatSearchTime(event.start_ts, event.end_ts) : `${formatTime(event.start_ts)}–${formatTime(event.end_ts)}`}</span>
            <span class="event-title">${escapeHtml(event.title)}</span>
            ${event.scheduled ? '<span class="scheduled-mark">● geplant</span>' : ''}
          </button>`).join('')}
      </div>
    </article>`).join('');
  guideEl.querySelectorAll('.event').forEach((button) => button.addEventListener('click', () => openEvent(Number(button.dataset.eventId))));
}

function openEvent(id) {
  const event = state.events.find((item) => item.id === id);
  if (!event) return;
  state.selected = event;
  $('#dialog-channel').textContent = event.channel_name;
  $('#dialog-title').textContent = event.title;
  $('#dialog-time').textContent = `${formatDateTime(event.start_ts)}–${formatTime(event.end_ts)}`;
  $('#dialog-subtitle').textContent = event.subtitle || '';
  $('#dialog-description').textContent = event.description || 'Keine Beschreibung vorhanden.';
  $('#dialog-message').textContent = '';
  $('#schedule').disabled = Boolean(event.scheduled);
  $('#schedule').textContent = event.scheduled ? 'Aufnahme bereits geplant' : 'Aufnahme programmieren';
  $('#auto-record').disabled = Boolean(event.auto_rule);
  $('#auto-record').textContent = event.auto_rule ? 'Auto-Aufnahme ist aktiv' : 'Serie automatisch aufnehmen';
  dialog.showModal();
}

async function createAutoRule() {
  if (!state.selected) return;
  const button = $('#auto-record');
  button.disabled = true;
  try {
    const result = await api('/api/rules', {
      method: 'POST', body: JSON.stringify({ event_id: state.selected.id }),
    });
    state.selected.auto_rule = 1;
    button.textContent = 'Auto-Aufnahme ist aktiv';
    toast(`Auto-Aufnahme aktiv · ${result.scheduled} Termine geplant.`);
    loadStatus();
  } catch (error) {
    $('#dialog-message').textContent = error.message;
    button.disabled = false;
  }
}

async function scheduleRecording() {
  if (!state.selected) return;
  const button = $('#schedule');
  button.disabled = true;
  try {
    await api('/api/recordings', {
      method: 'POST',
      body: JSON.stringify({
        event_id: state.selected.id,
        padding_before: Number($('#padding-before').value),
        padding_after: Number($('#padding-after').value),
      }),
    });
    state.selected.scheduled = 1;
    dialog.close();
    renderGuide();
    loadStatus();
    toast('Aufnahme wurde programmiert.');
  } catch (error) {
    $('#dialog-message').textContent = error.message;
    button.disabled = false;
  }
}

async function openManualRecording() {
  const now = new Date();
  now.setSeconds(0, 0);
  const end = new Date(now.getTime() + 60 * 60 * 1000);
  $('#manual-start').value = dateTimeLocalValue(now);
  $('#manual-end').value = dateTimeLocalValue(end);
  $('#manual-title').value = '';
  $('#manual-message').textContent = '';
  try {
    const data = await api('/api/channels');
    const channels = data.channels.filter((channel) => !channel.blacklisted && channel.service_id);
    $('#manual-channel').innerHTML = channels.map((channel) =>
      `<option value="${channel.id}">${escapeHtml(channel.name)}</option>`).join('');
    manualDialog.showModal();
    $('#manual-title').focus();
  } catch (error) {
    toast(error.message);
  }
}

async function createManualRecording() {
  const button = $('#create-manual-recording');
  button.disabled = true;
  $('#manual-message').textContent = '';
  try {
    const result = await api('/api/recordings/manual', {
      method: 'POST',
      body: JSON.stringify({
        channel_id: Number($('#manual-channel').value),
        title: $('#manual-title').value.trim(),
        start: $('#manual-start').value,
        end: $('#manual-end').value,
        padding_before: Number($('#manual-padding-before').value),
        padding_after: Number($('#manual-padding-after').value),
      }),
    });
    manualDialog.close();
    toast(`Manuelle Aufnahme auf ${result.channel} programmiert.`);
    loadRecordings();
    loadStatus();
    loadConflicts();
  } catch (error) {
    $('#manual-message').textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

const stateLabels = {
  scheduled: 'Geplant', recording: 'Läuft', completed: 'Fertig', failed: 'Fehlgeschlagen',
  missed: 'Verpasst', interrupted: 'Unterbrochen', cancelled: 'Storniert',
};

function currentRecordingTarget(recordings) {
  const now = Math.floor(Date.now() / 1000);
  const candidates = recordings
    .filter((recording) => ['scheduled', 'recording', 'interrupted'].includes(recording.status))
    .map((recording) => ({
      ...recording,
      effectiveStart: recording.start_ts - (recording.padding_before || 0),
      effectiveEnd: recording.end_ts + (recording.padding_after || 0),
    }));
  return candidates.find((recording) => recording.effectiveStart <= now && recording.effectiveEnd >= now)
    || candidates.filter((recording) => recording.effectiveStart > now).sort((a, b) => a.effectiveStart - b.effectiveStart)[0]
    || recordings.slice().sort((a, b) => Math.abs(now - a.end_ts) - Math.abs(now - b.end_ts))[0];
}

function scrollToCurrentRecording() {
  const target = currentRecordingTarget(state.recordings || []);
  if (!target) {
    toast('Keine passende Aufnahme gefunden.');
    return;
  }
  const element = document.querySelector(`[data-recording-id="${target.id}"]`);
  if (!element) {
    toast('Aufnahme ist noch nicht geladen.');
    return;
  }
  element.scrollIntoView({ behavior: 'smooth', block: 'center' });
  element.classList.add('highlight');
  setTimeout(() => element.classList.remove('highlight'), 1800);
}

async function loadRecordings() {
  const el = $('#recordings');
  el.innerHTML = '<div class="empty">Aufnahmen werden geladen …</div>';
  try {
    const data = await api('/api/recordings');
    state.recordings = data.recordings;
    if (!data.recordings.length) {
      el.innerHTML = '<div class="empty">Noch keine Aufnahmen programmiert.</div>';
      finishPendingScrollRestore('recordings');
      return;
    }
    el.innerHTML = data.recordings.map((recording) => `
      <article class="recording" data-recording-id="${recording.id}" data-recording-start="${recording.start_ts}" data-recording-end="${recording.end_ts}">
        <div>
          <h3>${escapeHtml(recording.title)}</h3>
          <p class="recording-meta">${escapeHtml(recording.channel_name)} · ${formatDateTime(recording.start_ts)}–${formatTime(recording.end_ts)}</p>
          ${recording.file_path ? `<p class="recording-path">${escapeHtml(recording.file_path)}</p>` : ''}
          ${recording.error ? `<p class="recording-path">${escapeHtml(recording.error)}</p>` : ''}
          ${['recording', 'completed'].includes(recording.status) && recording.file_path ? `<p class="recording-links"><a class="play-link" href="/api/recordings/${recording.id}/playlist.m3u">Stream (.m3u)</a> <a class="play-link secondary-link" href="/api/recordings/${recording.id}/mobile.m3u">Mobil (.m3u)</a> ${recording.status === 'completed' ? `<a class="play-link secondary-link" href="/recordings/${encodeURIComponent(recording.file_path.split('/').pop())}">Download (${escapeHtml(recording.file_path.slice(recording.file_path.lastIndexOf('.')).toLowerCase())})</a>` : ''}</p>` : ''}
        </div>
        <div>
          <span class="state ${recording.status}">${stateLabels[recording.status] || escapeHtml(recording.status)}</span>
          ${['scheduled', 'interrupted'].includes(recording.status) ? `<button class="cancel-button" data-cancel="${recording.id}">Stornieren</button>` : ''}
        </div>
      </article>`).join('');
    el.querySelectorAll('[data-cancel]').forEach((button) => button.addEventListener('click', () => cancelRecording(button.dataset.cancel)));
    finishPendingScrollRestore('recordings');
  } catch (error) {
    el.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

async function loadRules() {
  const el = $('#rules');
  try {
    const data = await api('/api/rules');
    if (!data.rules.length) {
      el.innerHTML = '<div class="empty">Noch keine Auto-Aufnahmeregeln.</div>';
      return;
    }
    el.innerHTML = data.rules.map((rule) => `
      <article class="recording">
        <div><h3>${escapeHtml(rule.title)}</h3><p class="recording-meta">${escapeHtml(rule.channel_name)} · ${rule.recording_count} Aufnahmen geplant/erstellt</p></div>
        <button class="cancel-button" data-rule-delete="${rule.id}">Regel löschen</button>
      </article>`).join('');
    el.querySelectorAll('[data-rule-delete]').forEach((button) => button.addEventListener('click', () => deleteRule(button.dataset.ruleDelete)));
  } catch (error) {
    el.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

async function deleteRule(id) {
  try {
    await api(`/api/rules/${id}`, { method: 'DELETE' });
    toast('Auto-Aufnahmeregel wurde gelöscht. Bereits geplante Aufnahmen bleiben bestehen.');
    loadRules();
    loadGuide();
  } catch (error) { toast(error.message); }
}

async function cancelRecording(id) {
  try {
    await api(`/api/recordings/${id}`, { method: 'DELETE' });
    toast('Aufnahme wurde storniert.');
    loadRecordings();
    loadGuide();
  } catch (error) { toast(error.message); }
}

const priorityLabels = { 100: 'Hoch', 0: 'Normal', '-100': 'Niedrig' };

async function loadConflicts() {
  const el = $('#conflicts');
  el.innerHTML = '<div class="empty">Konflikte werden berechnet …</div>';
  try {
    const data = await api('/api/conflicts');
    const conflictBadge = setText('#conflict-count', data.conflicts.length);
    conflictBadge?.classList.toggle('warning', Boolean(data.conflicts.length));
    if (!data.conflicts.length) {
      el.innerHTML = `<div class="empty success-empty">Keine Konflikte. Maximal ${data.tuner_count} Tuner werden gleichzeitig benötigt.</div>`;
      finishPendingScrollRestore('conflicts');
      return;
    }
    el.innerHTML = data.conflicts.map((conflict) => `
      <article class="conflict-group">
        <header class="conflict-header">
          <div>
            <p class="eyebrow">${formatDateTime(conflict.start_ts)}–${formatTime(conflict.end_ts)}</p>
            <h3>${conflict.max_parallel} parallele Aufnahmen für ${conflict.tuner_count} sichere Streams</h3>
            <p class="recording-meta">Konservativ: ${conflict.max_parallel} Streams · müsste klappen mit Multiplex-Sharing: ${conflict.max_optimistic_streams} Streams</p>
          </div>
          <span class="conflict-excess">${conflict.max_parallel - conflict.tuner_count} zu viel</span>
        </header>
        <div class="conflict-recordings">
          ${conflict.recordings.map((recording) => `
            <div class="conflict-recording ${recording.priority > 0 ? 'preferred' : ''}">
              <div>
                <h4>${escapeHtml(recording.title)}</h4>
                <p>${escapeHtml(recording.channel_name)} · ${recording.frequency || '–'} MHz · ${formatDateTime(recording.effective_start)}–${formatTime(recording.effective_end)} ${recording.shares_frequency ? '· gleiche Frequenz' : ''}</p>
                <small>Vorlauf ${Math.round(recording.padding_before / 60)} Min. · Nachlauf ${Math.round(recording.padding_after / 60)} Min.</small>
              </div>
              <div class="conflict-actions">
                <label>Priorität
                  <select data-priority="${recording.id}">
                    ${[100, 0, -100].map((value) => `<option value="${value}" ${recording.priority === value ? 'selected' : ''}>${priorityLabels[value]}</option>`).join('')}
                  </select>
                </label>
                ${(recording.padding_before || recording.padding_after) ? `<button class="secondary compact" data-trim="${recording.id}">Puffer entfernen</button>` : ''}
                ${recording.status !== 'recording' ? `<button class="cancel-button compact" data-conflict-cancel="${recording.id}">Stornieren</button>` : '<span class="state recording">Läuft</span>'}
              </div>
            </div>`).join('')}
        </div>
      </article>`).join('');
    el.querySelectorAll('[data-priority]').forEach((select) => select.addEventListener('change', () => updateRecording(select.dataset.priority, { priority: Number(select.value) })));
    el.querySelectorAll('[data-trim]').forEach((button) => button.addEventListener('click', () => updateRecording(button.dataset.trim, { padding_before: 0, padding_after: 0 })));
    el.querySelectorAll('[data-conflict-cancel]').forEach((button) => button.addEventListener('click', () => cancelConflictRecording(button.dataset.conflictCancel)));
    finishPendingScrollRestore('conflicts');
  } catch (error) {
    el.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

async function updateRecording(id, changes) {
  try {
    await api(`/api/recordings/${id}`, { method: 'PATCH', body: JSON.stringify(changes) });
    toast('Aufnahmeplanung wurde aktualisiert.');
    if (Object.hasOwn(changes, 'priority')) {
      const select = document.querySelector(`[data-priority="${id}"]`);
      select?.closest('.conflict-recording')?.classList.toggle('preferred', changes.priority > 0);
    } else {
      const scrollPosition = window.scrollY;
      await loadConflicts();
      window.scrollTo(0, scrollPosition);
    }
    loadStatus();
  } catch (error) { toast(error.message); }
}

async function cancelConflictRecording(id) {
  try {
    await api(`/api/recordings/${id}`, { method: 'DELETE' });
    toast('Aufnahme wurde storniert.');
    loadConflicts();
    loadStatus();
  } catch (error) { toast(error.message); }
}

async function loadChannels() {
  const el = $('#channels');
  el.innerHTML = '<div class="empty">Sender werden geladen …</div>';
  try {
    const data = await api('/api/channels');
    state.channels = data.channels;
    renderChannels();
  } catch (error) {
    el.innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`;
  }
}

function renderChannels() {
  const el = $('#channels');
  const query = ($('#channel-filter').value || '').trim().toLocaleLowerCase('de-DE');
  const channels = (state.channels || []).filter((channel) => channel.name.toLocaleLowerCase('de-DE').includes(query));
  if (!channels.length) {
    el.innerHTML = '<div class="empty">Keine passenden Sender.</div>';
    return;
  }
  el.innerHTML = channels.map((channel) => `
    <label class="managed-channel ${channel.blacklisted ? 'blacklisted' : ''}">
      <span><strong>${escapeHtml(channel.name)}</strong><small>${channel.frequency || '–'} MHz · ${channel.has_epg ? 'EPG vorhanden' : 'kein EPG'}</small></span>
      <span class="blacklist-toggle"><input type="checkbox" data-channel-blacklist="${channel.id}" ${channel.blacklisted ? 'checked' : ''}> ausblenden</span>
    </label>`).join('');
  el.querySelectorAll('[data-channel-blacklist]').forEach((checkbox) => checkbox.addEventListener('change', () => toggleChannel(checkbox.dataset.channelBlacklist, checkbox.checked)));
}

async function toggleChannel(id, blacklisted) {
  try {
    await api(`/api/channels/${id}`, { method: 'PATCH', body: JSON.stringify({ blacklisted }) });
    const channel = (state.channels || []).find((item) => item.id === Number(id));
    if (channel) channel.blacklisted = blacklisted ? 1 : 0;
    renderChannels();
    loadStatus();
    loadGuide();
  } catch (error) { toast(error.message); loadChannels(); }
}

async function applyBlacklistPreset(preset) {
  try {
    const result = await api('/api/channels/blacklist-presets', { method: 'POST', body: JSON.stringify({ preset }) });
    toast(`${result.changed} Sender aktualisiert.`);
    loadChannels();
    loadStatus();
    loadGuide();
  } catch (error) { toast(error.message); }
}

document.querySelectorAll('.tab').forEach((tab) => tab.addEventListener('click', () => activateTab(tab.dataset.view)));
document.querySelectorAll('[data-compact-view]').forEach((button) => button.addEventListener('click', () => activateTab(button.dataset.compactView)));
$('#compact-actions')?.addEventListener('click', (event) => {
  const target = event.target instanceof Element ? event.target : event.target.parentElement;
  const button = target?.closest('[data-compact-action]');
  if (button) runCompactAction(button.dataset.compactAction);
});
window.addEventListener('scroll', () => {
  if (!state.restoringScroll) rememberCurrentScroll();
  updateScrollUi();
}, { passive: true });
window.addEventListener('beforeunload', rememberCurrentScroll);
$('#scroll-top')?.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
$('#scroll-bottom')?.addEventListener('click', () => window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'smooth' }));

dateInput.addEventListener('change', () => { searchInput.value = ''; renderWeek(); loadGuide(); });
let searchTimer;
searchInput.addEventListener('input', () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadGuide, 300);
});
$('#schedule').addEventListener('click', scheduleRecording);
$('#auto-record').addEventListener('click', createAutoRule);
$('#reload-recordings').addEventListener('click', loadRecordings);
$('#scroll-current-recording').addEventListener('click', scrollToCurrentRecording);
$('#manual-recording').addEventListener('click', openManualRecording);
$('#create-manual-recording').addEventListener('click', createManualRecording);
$('#reload-conflicts').addEventListener('click', loadConflicts);
$('#channel-settings').addEventListener('toggle', () => {
  if ($('#channel-settings').open && !state.channels) loadChannels();
});
$('#channel-filter').addEventListener('input', renderChannels);
document.querySelectorAll('[data-blacklist-preset]').forEach((button) => button.addEventListener('click', () => applyBlacklistPreset(button.dataset.blacklistPreset)));
$('#previous-week').addEventListener('click', () => shiftWeek(-7));
$('#next-week').addEventListener('click', () => shiftWeek(7));
$('#refresh').addEventListener('click', async () => {
  try {
    await api('/api/import', { method: 'POST', body: '{}' });
    toast('EPG-Aktualisierung wurde gestartet.');
    loadStatus();
  } catch (error) { toast(error.message); }
});

initUiSettings();
syncCompactHeader();
updateScrollUi();
loadStatus();
renderWeek();
loadGuide();
loadConflicts();
restoreInitialTab();
setInterval(loadStatus, 15000);
