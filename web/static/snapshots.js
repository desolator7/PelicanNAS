'use strict';

/* Snapshot controls are intentionally isolated from the general dashboard.
 * Loading the generation list is an explicit user action so a standby SATA
 * disk is not woken by the ordinary dashboard poll. */
(function () {
  const root = document.getElementById('snapshot-tools');
  if (!root) return;

  const by = (id) => document.getElementById(id);
  const state = { loaded: false, pending: false };

  function show(text, error = false) {
    if (typeof message === 'function') message(text, error);
  }

  function formatDate(value) {
    if (!value) return '–';
    try { return new Intl.DateTimeFormat('de-DE', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Europe/Berlin' }).format(new Date(value)); }
    catch (_) { return value; }
  }

  function clear(target) {
    if (target) target.replaceChildren();
  }

  function appendEmpty(target, text) {
    if (!target) return;
    const item = document.createElement('li');
    item.textContent = text;
    target.append(item);
  }

  function renderJobs(jobs) {
    const target = by('snapshot-jobs');
    clear(target);
    if (!jobs?.length) {
      appendEmpty(target, 'Keine Wiederherstellungsaufträge.');
      return;
    }
    for (const job of jobs) {
      const item = document.createElement('li');
      item.className = 'snapshot-job';
      const label = document.createElement('span');
      const stateLabel = { queued: 'eingereiht', running: 'läuft', done: 'abgeschlossen', failed: 'fehlgeschlagen' };
      label.textContent = `${job.generation || 'Snapshot'} · ${stateLabel[job.state] || 'unbekannt'}`;
      item.append(label);
      const detail = document.createElement('small');
      detail.textContent = job.state === 'done' && job.target
        ? `Ziel ${job.target}`
        : job.error || formatDate(job.finishedAt || job.createdAt);
      item.append(detail);
      target.append(item);
    }
  }

  function renderRetention(config) {
    const enabled = by('snapshot-retention-enabled');
    const keep = by('snapshot-retention-keep');
    if (enabled) enabled.checked = Boolean(config?.enabled);
    if (keep && Number.isInteger(config?.keep)) keep.value = config.keep;
  }

  function renderSnapshots(entries, loaded) {
    const target = by('snapshots-list');
    clear(target);
    if (!loaded) {
      appendEmpty(target, 'Noch keine Snapshots geladen.');
      return;
    }
    if (!entries?.length) {
      appendEmpty(target, 'Keine Snapshots gefunden.');
      return;
    }
    for (const entry of entries) {
      const item = document.createElement('li');
      item.className = 'snapshot-entry';
      const details = document.createElement('span');
      details.textContent = entry.name;
      const status = document.createElement('small');
      status.textContent = `${formatDate(entry.createdAt)} · ${entry.source ? 'SATA 1' : 'Quelle fehlt'} · ${entry.replica ? 'SATA 2' : 'Kopie fehlt'}${entry.confirmed ? ' · bestätigt' : ''}`;
      details.append(status);
      item.append(details);
      const actions = document.createElement('span');
      actions.className = 'inline-form';
      const browse = document.createElement('button');
      browse.type = 'button'; browse.className = 'secondary'; browse.textContent = 'Durchsuchen';
      browse.disabled = !entry.restorable;
      browse.addEventListener('click', () => browseSnapshot(entry.name, ''));
      actions.append(browse);
      const restore = document.createElement('button');
      restore.type = 'button'; restore.textContent = 'Wiederherstellen';
      restore.disabled = !entry.restorable;
      restore.addEventListener('click', () => restoreSnapshot(entry.name));
      actions.append(restore);
      item.append(actions);
      target.append(item);
    }
  }

  function renderBrowser(result) {
    const target = by('snapshot-browser');
    clear(target);
    if (!target || !result) return;
    const heading = document.createElement('p');
    heading.textContent = `${result.generation} · ${result.path || '/'}`;
    target.append(heading);
    if (result.path) {
      const up = document.createElement('button');
      up.type = 'button'; up.className = 'secondary'; up.textContent = 'Eine Ebene höher';
      const parent = result.path.split('/').slice(0, -1).join('/');
      up.addEventListener('click', () => browseSnapshot(result.generation, parent));
      target.append(up);
    }
    const list = document.createElement('ul');
    list.className = 'manage-list';
    for (const entry of result.entries || []) {
      const item = document.createElement('li');
      const label = document.createElement('span');
      label.textContent = entry.name;
      const detail = document.createElement('small');
      detail.textContent = entry.type === 'directory' ? 'Verzeichnis' : entry.type === 'symlink' ? 'Symlink nicht geöffnet' : `${entry.size ?? 0} Bytes`;
      label.append(detail);
      item.append(label);
      if (entry.type === 'directory' && entry.accessible) {
        const open = document.createElement('button');
        open.type = 'button'; open.className = 'secondary'; open.textContent = 'Öffnen';
        const next = result.path ? `${result.path}/${entry.name}` : entry.name;
        open.addEventListener('click', () => browseSnapshot(result.generation, next));
        item.append(open);
      }
      list.append(item);
    }
    target.append(list);
  }

  async function refresh() {
    try {
      const data = await request('/api/snapshots');
      renderRetention(data.config);
      renderJobs(data.jobs);
      if (!state.loaded) renderSnapshots([], false);
    } catch (error) { show(error.message, true); }
  }

  async function loadSnapshots() {
    if (state.pending) return;
    state.pending = true;
    show('Snapshots werden gelesen …');
    try {
      const data = await request('/api/snapshots', { action: 'list' });
      state.loaded = true;
      renderRetention(data.config); renderJobs(data.jobs); renderSnapshots(data.snapshots, true);
      show(`${data.snapshots.length} Snapshots geladen.`);
    } catch (error) { show(error.message, true); }
    finally { state.pending = false; }
  }

  async function browseSnapshot(generation, path) {
    try {
      const result = await request('/api/snapshots', { action: 'browse', generation, path });
      renderBrowser(result);
    } catch (error) { show(error.message, true); }
  }

  async function restoreSnapshot(generation) {
    if (state.pending || !window.confirm('Den gesamten Snapshot in einen neuen Ordner auf SATA 1 wiederherstellen?')) return;
    state.pending = true;
    try {
      const job = await request('/api/snapshots', { action: 'restore', generation });
      show(`Wiederherstellung ${job.id || ''} wurde eingereiht.`);
      await refresh();
    } catch (error) { show(error.message, true); }
    finally { state.pending = false; }
  }

  by('snapshot-load')?.addEventListener('click', loadSnapshots);
  by('snapshot-refresh')?.addEventListener('click', refresh);
  by('snapshot-retention-form')?.addEventListener('submit', async (event) => {
    event.preventDefault();
    const button = event.submitter;
    button.disabled = true;
    try {
      const data = await request('/api/snapshots', {
        action: 'retention',
        enabled: by('snapshot-retention-enabled').checked,
        keep: Number(by('snapshot-retention-keep').value),
      });
      renderRetention(data.config); show('Aufbewahrung gespeichert.');
    } catch (error) { show(error.message, true); }
    finally { button.disabled = false; }
  });
  refresh();
  window.setInterval(() => { if (!document.hidden && !state.pending) refresh(); }, 30000);
}());
