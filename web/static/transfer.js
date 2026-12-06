'use strict';

(() => {
  const endpoint = '/api/transfer';
  const panel = el('transfer-panel');
  const jobsEndpoint = '/api/transfer/jobs';
  const jobsPanel = el('transfer-jobs-panel');
  const schedule = el('transfer-schedule-dialog');
  const form = el('transfer-form');
  const sourceVolume = el('transfer-source-volume');
  const targetVolume = el('transfer-target-volume');
  const mode = el('transfer-mode');
  const submit = el('transfer-submit');
  const dialog = el('transfer-folder-dialog');
  const statusLine = el('transfer-job');
  const selected = new Set();
  const modes = {
    copy: ['Kopieren', 'Legt die ausgewählten Ordner im Ziel an. Bei Namenskonflikten wird der Auftrag abgelehnt.'],
    sync: ['Synchronisieren', 'Ergänzt fehlende und aktualisiert geänderte Dateien in gleichnamigen Zielordnern.'],
    move: ['Verschieben', 'Entfernt jeden Quellordner nach erfolgreicher Übertragung.']
  };
  const pickers = Object.fromEntries(['source', 'target'].map((side) => {
    const root = el(`transfer-${side}`);
    return [side, { side, path: '', root, list: root.querySelector('ul'), pathLabel: root.querySelector('.path'),
      up: root.querySelector('.transfer-up'), more: root.querySelector('.transfer-more'), generation: 0 }];
  }));
  let volumes = [];
  let pending = false;
  let polling = false;
  let job = null;
  let loaded = false;
  let editing;
  let jobsSignature = '';
  let jobsPolling = false;
  let jobsPending = false;

  const visible = () => panel.open && !el('files').hidden;
  const active = () => ['queued', 'running'].includes(job?.state);
  const parameters = () => ({ sourceVolume: sourceVolume.value, targetVolume: targetVolume.value });
  const append = (path, name) => path ? `${path}/${name}` : name;
  const parent = (path) => path.split('/').slice(0, -1).join('/');
  const endpointVolume = (side) => (side === 'source' ? sourceVolume : targetVolume).value;
  const storage = (id) => volumes.find((entry) => entry.id === id);
  const label = (id) => storage(id)?.label || id || 'Speicher';
  const definedRoute = () => sourceVolume.value && targetVolume.value && sourceVolume.value !== targetVolume.value;
  const transferFields = () => ({ ...parameters(), mode: mode.value, source: pickers.source.path,
    target: pickers.target.path, folders: [...selected] });

  function notice(text, error = false) {
    el('transfer-message').textContent = text;
    el('transfer-message').classList.toggle('error', error);
  }

  function controls() {
    const targetLocked = storage(targetVolume.value)?.readOnly;
    const moveLocked = mode.value === 'move' && storage(sourceVolume.value)?.readOnly;
    const [actionLabel, info] = modes[mode.value];
    const validSelection = Boolean(definedRoute() && selected.size && selected.size <= 24);
    el('transfer-mode-info').textContent = !definedRoute() ? 'Wähle zwei unterschiedliche Speicher.' : targetLocked || moveLocked
      ? 'Für diese Aktion müssen die beteiligten Speicher schreibbar sein.' : info;
    submit.textContent = selected.size ? `${selected.size} Ordner ${actionLabel.toLowerCase()}` : actionLabel;
    submit.disabled = pending || !validSelection || !pickers.source.ready || !pickers.target.ready ||
      Boolean(targetLocked || moveLocked);
    el('transfer-save').disabled = pending || !validSelection ||
      (!editing && (!pickers.source.ready || !pickers.target.ready || targetLocked || moveLocked));
    el('transfer-save').textContent = editing ? 'Job-Einstellungen bearbeiten' : 'Automatischen Job einrichten';
    el('transfer-cancel-edit').hidden = !editing;
    el('transfer-new').disabled = pending || !pickers.target.ready || Boolean(targetLocked);

  }

  function listEntry(picker, name) {
    const item = document.createElement('li');
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'secondary';
    open.textContent = picker.side === 'source' ? 'Öffnen' : name;
    open.setAttribute('aria-label', `Ordner ${name} öffnen`);
    open.addEventListener('click', () => browse(picker, append(picker.path, name)));
    if (picker.side === 'source') {
      const label = document.createElement('label');
      label.className = 'transfer-choice';
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.checked = selected.has(name);
      check.addEventListener('change', () => {
        if (check.checked && selected.size === 24) {
          check.checked = false;
          notice('Pro Auftrag kannst du bis zu 24 Ordner auswählen.', true);
          return;
        }
        if (check.checked) selected.add(name);
        else selected.delete(name);
        controls();
      });
      label.append(check, document.createTextNode(name));
      item.append(label);
    }
    item.append(open);
    return item;
  }

  async function browse(picker, path, after) {
    if (!endpointVolume(picker.side)) return;
    const generation = ++picker.generation;
    if (!after) {
      if (picker.side === 'source' && picker.path !== path) selected.clear();
      picker.path = path;
      picker.ready = false;
      picker.pathLabel.textContent = `${label(endpointVolume(picker.side))} /${path}`;
      picker.list.replaceChildren();
      picker.more.hidden = true;
      picker.up.disabled = !path;
      controls();
    }
    picker.more.disabled = true;
    const query = new URLSearchParams({ ...parameters(), side: picker.side, path });
    if (after) query.set('after', after);
    try {
      const result = await request(`${endpoint}?${query}`);
      if (picker.generation !== generation) return;
      picker.ready = true;
      if (result.folders.length) picker.list.append(...result.folders.map((name) => listEntry(picker, name)));
      else if (!after) {
        const empty = document.createElement('li');
        empty.textContent = 'Keine Unterordner';
        picker.list.append(empty);
      }
      picker.next = result.next;
      picker.more.hidden = !result.next;
    } catch (error) {
      if (picker.generation === generation) notice(error.message, true);
    } finally {
      if (picker.generation === generation) {
        picker.more.disabled = false;
        controls();
      }
    }
  }

  function reset() {
    selected.clear();
    notice('');
    for (const picker of Object.values(pickers)) {
      picker.generation++;
      picker.ready = false;
      if (visible() && endpointVolume(picker.side)) browse(picker, '');
    }
    controls();
  }

  function showVolumes() {
    const previous = parameters();
    volumes = [{ id: 'sata', label: 'SATA 1' },
      ...(usbState?.volumes || []).map((entry) => ({ ...entry, kind: 'usb',
        label: `USB · ${entry.label}${entry.mounted ? '' : ' (ausgehängt)'}` })),
      ...(cloudState?.connections || []).map((entry) => ({ ...entry, kind: 'cloud', label: `Cloud · ${entry.label}` }))];
    const options = volumes.map(({ id, label }) => [id, label]);
    addOptions(sourceVolume, options, previous.sourceVolume || 'sata');
    addOptions(targetVolume, options, previous.targetVolume || volumes[1]?.id);
    if (!loaded && targetVolume.value === sourceVolume.value && volumes.length > 1) targetVolume.value = volumes[1].id;
    form.hidden = volumes.length < 2;
    if (form.hidden) notice('Verbinde einen Cloud-Speicher oder registriere ein USB-Volume, um Ordner zu übertragen.');
    else if (!editing && (!loaded || previous.sourceVolume !== sourceVolume.value || previous.targetVolume !== targetVolume.value)) reset();
    loaded = visible() && !form.hidden;
    controls();
  }

  function transferBytes(bytes) {
    const units = ['B', 'kB', 'MB', 'GB', 'TB'];
    let index = 0;
    while (bytes >= 1000 && index < units.length - 1) {
      bytes /= 1000;
      index++;
    }
    return `${number.format(bytes)} ${units[index]}`;
  }

  function liveTransferText(progress) {
    const fields = [`${number.format(progress.files)} Dateien · ${transferBytes(progress.bytes)}`];
    if (progress.speed > 0) fields.push(`${transferBytes(progress.speed)}/s`);
    if (progress.phase === 'listing') fields.push(`„${progress.folder}“ wird gelesen`);
    if (progress.phase === 'verifying') fields.push(`„${progress.folder}“ wird geprüft`);
    if (progress.phase === 'copying' && Number.isFinite(progress.folderTotalFiles)) {
      fields.push(`„${progress.folder}“ · ${number.format(progress.folderFiles)} von ${number.format(progress.folderTotalFiles)} Dateien · ${transferBytes(progress.folderBytes)} von ${transferBytes(progress.folderTotalBytes)}`);
    }
    if (progress.reusedFiles > 0) fields.push(`${number.format(progress.reusedFiles)} Dateien aus dem Zwischenstand`);
    return fields.join(' · ');
  }

  function runText(run) {
    const { state, completed, folders, missing, skipped, error, dated, progress, requested } = run;
    if (state === 'queued') return 'Wartet auf den Start.';
    const summary = `${completed} von ${folders.length} Ordnern fertig.`;
    if (state === 'running') {
      const stateLabel = requested === 'pause' ? 'Pausieren läuft' : requested === 'cancel' ? 'Abbrechen läuft' : 'Läuft';
      return `${stateLabel} · ${summary}${progress ? ` ${liveTransferText(progress)}` : ''}`;
    }
    if (state === 'paused') return `Pausiert · ${summary}${progress ? ` ${liveTransferText({ ...progress, speed: 0 })}` : ''}`;
    if (state === 'cancelled') return `Abgebrochen · ${summary}`;
    const metrics = state === 'done' && progress ? ` ${number.format(progress.files)} Dateien · ${transferBytes(progress.bytes)}.` : '';
    return `${summary}${metrics}${missing ? ` ${missing} Quellordner fehlen.` : ''}${
      skipped ? ` ${skipped} Einträge übersprungen.` : ''}${dated && completed ? ` Zielordner „${dated}“.` : ''}${error ? ` ${error}` : ''}`;
  }

  function renderJob(next) {
    const previous = job;
    job = next;
    statusLine.hidden = !job;
    const controllable = job?.canControl && ['queued', 'running', 'paused'].includes(job.state);
    el('transfer-run-controls').hidden = !controllable;
    el('transfer-pause').hidden = job?.state === 'paused';
    el('transfer-resume').hidden = job?.state !== 'paused';
    for (const id of ['transfer-pause', 'transfer-resume', 'transfer-cancel-run']) {
      el(id).disabled = pending || Boolean(job?.requested);
    }
    if (job) {
      const jobSource = job.sourceVolume || (job.direction === 'import' ? job.volume : 'sata');
      const jobTarget = job.targetVolume || (job.direction === 'export' ? job.volume : 'sata');
      const text = `${job.label ? `„${job.label}“ · ` : ''}${label(jobSource)} → ${label(jobTarget)} · ${runText(job)}`;
      statusLine.classList.toggle('error', ['failed', 'interrupted'].includes(job.state));
      if (statusLine.textContent !== text) statusLine.textContent = text;
    }
    const finished = previous && ['queued', 'running'].includes(previous.state) &&
      (!active() || previous.id !== job?.id);
    if (finished && visible() && !editing && previous.sourceVolume === sourceVolume.value &&
        previous.targetVolume === targetVolume.value) {
      selected.clear();
      for (const picker of Object.values(pickers)) browse(picker, picker.path);
    }
    if (finished) document.dispatchEvent(new Event('pelican:transfer-finished'));
    controls();
  }

  async function changeRun(action) {
    if (pending || !job?.canControl || job.requested) return;
    if (action === 'cancel' && !window.confirm('Transfer abbrechen? Der Zwischenstand wird verworfen. Fertige Ordner bleiben im Ziel.')) return;
    pending = true;
    renderJob(job);
    try {
      const next = await request(endpoint, { action, id: job.id, confirmed: action === 'cancel' });
      pending = false;
      renderJob(next);
    } catch (error) {
      pending = false;
      renderJob(job);
      notice(error.message, true);
    }
  }

  el('transfer-pause').addEventListener('click', () => changeRun('pause'));
  el('transfer-resume').addEventListener('click', () => changeRun('resume'));
  el('transfer-cancel-run').addEventListener('click', () => changeRun('cancel'));

  async function poll() {
    if (!visible() || polling || pending) return;
    polling = true;
    try {
      const next = await request(endpoint);
      if (!pending) renderJob(next);
    } catch (error) {
      notice(error.message, true);
    } finally {
      polling = false;
    }
  }

  for (const picker of Object.values(pickers)) {
    picker.up.addEventListener('click', () => browse(picker, parent(picker.path)));
    picker.more.addEventListener('click', () => browse(picker, picker.path, picker.next));
  }
  for (const setting of [sourceVolume, targetVolume]) setting.addEventListener('change', reset);
  mode.addEventListener('change', controls);
  document.addEventListener('pelican:usb', showVolumes);
  document.addEventListener('pelican:cloud', showVolumes);
  panel.addEventListener('toggle', () => {
    if (panel.open) {
      showVolumes();
      poll();
    }
  });
  window.addEventListener('hashchange', () => {
    if (visible()) showVolumes();
    poll();
  });
  window.setInterval(poll, 2500);

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const confirmed = mode.value === 'move';
    if (confirmed && !window.confirm(`${selected.size} Ordner verschieben? Fertig übertragene Ordner werden aus der Quelle entfernt.`)) return;
    pending = true;
    notice('');
    controls();
    try {
      renderJob(await request(endpoint, { ...transferFields(), action: 'start', confirmed }));
    } catch (error) {
      notice(error.message, true);
    } finally {
      pending = false;
      controls();
    }
  });

  el('transfer-new').addEventListener('click', () => {
    el('transfer-folder-name').value = '';
    el('transfer-folder-error').textContent = '';
    dialog.showModal();
  });
  el('transfer-folder-cancel').addEventListener('click', () => dialog.close());
  el('transfer-folder-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    const button = event.submitter;
    button.disabled = true;
    el('transfer-folder-error').textContent = '';
    try {
      const { path } = pickers.target;
      const { name } = await request(endpoint, { ...parameters(), action: 'mkdir', target: path,
        name: el('transfer-folder-name').value });
      dialog.close();
      await browse(pickers.target, append(path, name));
    } catch (error) {
      el('transfer-folder-error').textContent = error.message;
    } finally {
      pending = false;
      button.disabled = false;
      controls();
    }
  });
  const days = ['Montag', 'Dienstag', 'Mittwoch', 'Donnerstag', 'Freitag', 'Samstag', 'Sonntag'];
  const triggerLabels = { manual: 'Manuell', schedule: 'Zeitplan', usb: 'USB-Anschluss' };
  const timeFormat = new Intl.DateTimeFormat('de-DE', { dateStyle: 'short', timeStyle: 'short', timeZone: 'Europe/Berlin' });

  function jobsNotice(value, error = false) {
    const line = el('transfer-jobs-message');
    line.textContent = value;
    line.classList.toggle('error', error);
  }

  function jobButton(label, action, disabled = false) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary';
    button.textContent = label;
    button.disabled = disabled;
    button.addEventListener('click', action);
    return button;
  }

  function renderJobs({ jobs }) {
    const signature = JSON.stringify([jobs, volumes.map(({ id, label }) => [id, label])]);
    if (jobsSignature === signature) return;
    jobsSignature = signature;
    const elements = jobs.map((item) => {
      const row = document.createElement('li');
      const details = document.createElement('div');
      const title = document.createElement('strong');
      const summary = document.createElement('small');
      const plan = document.createElement('small');
      title.textContent = item.label;
      summary.textContent = `${label(item.sourceVolume)} /${item.source} → ${label(item.targetVolume)} /${item.target} · ${modes[item.mode][0]}`;
      const when = item.frequency === 'daily' ? `Täglich um ${item.time}`
        : item.frequency === 'weekly' ? `${days[item.weekday]} um ${item.time}` : '';
      plan.textContent = [when, item.onUsb ? 'Beim USB-Anschluss' : '', !item.enabled ? 'Pausiert' : ''].filter(Boolean).join(' · ');
      details.append(title, summary, plan);
      for (const run of [item.pending, item.last].filter(Boolean)) {
        const status = document.createElement('small');
        status.textContent = `${timeFormat.format((run.finished || run.submitted) * 1000)} · ${triggerLabels[run.trigger]} · ${runText(run)}`;
        status.classList.toggle('error', ['failed', 'interrupted'].includes(run.state));
        details.append(status);
      }
      const actions = document.createElement('div');
      const waiting = ['queued', 'running', 'paused'].includes(item.pending?.state);
      actions.className = 'inline-form';
      actions.append(jobButton('Jetzt starten', () => changeJob({ action: 'run', id: item.id }), waiting),
        jobButton(item.enabled ? 'Pausieren' : 'Aktivieren',
          () => changeJob({ action: 'toggle', id: item.id, enabled: !item.enabled })),
        jobButton('Bearbeiten', () => editJob(item), waiting),
        jobButton('Entfernen', () => {
          if (window.confirm(`Den Job „${item.label}“ entfernen?`)) changeJob({ action: 'remove', id: item.id });
        }, waiting));
      row.append(details, actions);
      return row;
    });
    if (!elements.length) {
      const empty = document.createElement('li');
      empty.textContent = 'Wähle im Ordnertransfer Quelle, Ziel und Ordner aus, um einen Job einzurichten.';
      elements.push(empty);
    }
    el('transfer-jobs-list').replaceChildren(...elements);
  }

  async function pollJobs() {
    if (el('files').hidden || !jobsPanel.open || jobsPolling || jobsPending) return;
    jobsPolling = true;
    try {
      const status = await request(jobsEndpoint);
      if (!jobsPending) renderJobs(status);
    } catch (error) {
      jobsNotice(error.message, true);
    } finally {
      jobsPolling = false;
    }
  }

  async function changeJob(fields) {
    if (jobsPending) return;
    jobsPending = true;
    jobsNotice('');
    try {
      renderJobs(await request(jobsEndpoint, fields));
      if (fields.action === 'run') poll();
    } catch (error) {
      jobsNotice(error.message, true);
    } finally {
      jobsPending = false;
    }
  }

  function editJob(item) {
    editing = item;
    panel.open = true;
    let missingOption = false;
    for (const [select, id] of [[sourceVolume, item.sourceVolume], [targetVolume, item.targetVolume]]) {
      if (![...select.options].some((option) => option.value === id)) {
        select.add(new Option(`${id} (nicht registriert)`, id));
        missingOption = true;
      }
      select.value = id;
    }
    form.hidden = false;
    if (missingOption) notice('Eine Speicherverbindung des Jobs fehlt.', true);
    mode.value = item.mode;
    selected.clear();
    for (const name of item.folders) selected.add(name);
    for (const picker of Object.values(pickers)) {
      picker.path = item[picker.side];
      browse(picker, item[picker.side]);
    }
    controls();
    el('transfer-mode').focus();
  }

  function scheduleControls() {
    const frequency = el('transfer-frequency').value;
    el('transfer-weekday-field').hidden = frequency !== 'weekly';
    el('transfer-time-field').hidden = frequency === 'none';
    el('transfer-time').required = frequency !== 'none';
  }

  el('transfer-save').addEventListener('click', () => {
    el('transfer-job-name').value = editing?.label || '';
    el('transfer-frequency').value = editing?.frequency || 'daily';
    el('transfer-weekday').value = editing?.weekday ?? 0;
    el('transfer-time').value = editing?.time || '03:00';
    el('transfer-enabled').checked = editing?.enabled ?? true;
    const usb = [sourceVolume.value, targetVolume.value].some((id) => storage(id)?.kind === 'usb');
    el('transfer-on-usb-field').hidden = !usb;
    el('transfer-on-usb').checked = usb && Boolean(editing?.onUsb);
    const dated = mode.value !== 'sync' ? ' Jeder Lauf verwendet einen eigenen datierten Zielordner.' : '';
    el('transfer-schedule-summary').textContent = `${modes[mode.value][0]} · ${selected.size} Ordner · ${label(sourceVolume.value)} → ${label(targetVolume.value)}.${dated}`;
    el('transfer-schedule-error').textContent = '';
    scheduleControls();
    schedule.showModal();
  });
  el('transfer-cancel-edit').addEventListener('click', () => {
    editing = undefined;
    reset();
  });
  el('transfer-frequency').addEventListener('change', scheduleControls);
  el('transfer-schedule-cancel').addEventListener('click', () => schedule.close());
  el('transfer-schedule-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (jobsPending) return;
    const fields = transferFields();
    const changed = !editing || ['sourceVolume', 'targetVolume', 'mode', 'source', 'target'].some((key) => fields[key] !== editing[key]) ||
      JSON.stringify(fields.folders) !== JSON.stringify(editing.folders);
    const confirmed = fields.mode === 'move' && changed;
    if (confirmed && !window.confirm('Automatisch verschieben? Fertig übertragene Dateien und Ordner werden aus der Quelle entfernt.')) return;
    jobsPending = true;
    const submit = el('transfer-schedule-submit');
    submit.disabled = true;
    try {
      const next = await request(jobsEndpoint, { ...fields, action: 'save', id: editing?.id, confirmed,
        label: el('transfer-job-name').value.trim(), frequency: el('transfer-frequency').value,
        weekday: Number(el('transfer-weekday').value), time: el('transfer-time').value,
        onUsb: el('transfer-on-usb').checked, enabled: el('transfer-enabled').checked });
      editing = undefined;
      schedule.close();
      renderJobs(next);
      jobsPanel.open = true;
      jobsNotice('Transferjob gespeichert.');
      controls();
    } catch (error) {
      el('transfer-schedule-error').textContent = error.message;
    } finally {
      jobsPending = false;
      submit.disabled = false;
    }
  });
  jobsPanel.addEventListener('toggle', pollJobs);
  window.addEventListener('hashchange', pollJobs);
  window.setInterval(pollJobs, 3500);
  showVolumes();
})();
