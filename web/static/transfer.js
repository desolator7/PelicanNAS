'use strict';

(() => {
  const endpoint = '/api/transfer';
  const view = el('transfer');
  const panel = el('transfer-panel');
  const jobsEndpoint = '/api/transfer/jobs';
  const jobsPanel = el('transfer-jobs-panel');
  const schedule = el('transfer-schedule-dialog');
  const form = el('transfer-form');
  const sourceVolume = el('transfer-source-volume');
  const targetVolume = el('transfer-target-volume');
  const mode = el('transfer-mode');
  const strategy = el('transfer-copy-strategy');
  const policy = el('transfer-conflict-policy');
  const conflictsPanel = el('transfer-conflicts-panel');
  const conflictsEndpoint = '/api/transfer/conflicts';
  const verify = el('transfer-verify');
  const submit = el('transfer-submit');
  const dialog = el('transfer-folder-dialog');
  const statusLine = el('transfer-job');
  const selected = new Set();
  const modes = {
    copy: ['1-Weg-Kopieren', 'Legt die ausgewählten Ordner im Ziel an. Gleichnamige Zielordner führen zu einem Konflikt.'],
    move: ['1-Weg-Verschieben', 'Entfernt jeden Quellordner nach erfolgreicher Übertragung.'],
    bisync: ['2-Wege-Sync', 'Gleicht gleichnamige Ordner ab. Nach dem ersten Abgleich werden Änderungen und Löschungen in beide Richtungen übernommen.']
  };
  const copyOptions = {
    merge: ['Vorhandene Zielordner abgleichen', 'Ergänzt Dateien und übernimmt Änderungen aus der Quelle. Zusätzliche Zieldateien bleiben erhalten.'],
    mirror: ['Ziel spiegeln', 'Gleicht Änderungen ab und legt zusätzliche Dateien und Ordner im Ziel in den Papierkorb.']
  };
  const pickers = Object.fromEntries(['source', 'target'].map((side) => {
    const root = el(`transfer-${side}`);
    return [side, { side, path: '', root, list: root.querySelector('ul'), pathLabel: root.querySelector('.path'),
      up: root.querySelector('.transfer-up'), more: root.querySelector('.transfer-more'), generation: 0, names: [] }];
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
  let manualReport;

  const visible = () => panel.open && !view.hidden;
  const active = () => ['queued', 'running'].includes(job?.state);
  const parameters = () => ({ sourceVolume: sourceVolume.value, targetVolume: targetVolume.value });
  const append = (path, name) => path ? `${path}/${name}` : name;
  const parent = (path) => path.split('/').slice(0, -1).join('/');
  const endpointVolume = (side) => (side === 'source' ? sourceVolume : targetVolume).value;
  const storage = (id) => volumes.find((entry) => entry.id === id);
  const label = (id) => storage(id)?.label || id || 'Speicher';
  const definedRoute = () => sourceVolume.value && targetVolume.value && sourceVolume.value !== targetVolume.value;
  const twoWay = () => mode.value === 'bisync';
  const arrow = (action) => action === 'bisync' ? '↔' : '→';
  const copyStrategy = () => mode.value === 'copy' ? strategy.value : 'new';
  const legacySync = () => editing?.mode === 'sync' && copyStrategy() === 'merge' && policy.value === 'source';
  const inPlace = () => twoWay() || copyStrategy() !== 'new';
  const minutely = () => inPlace() && !legacySync();
  const needsConfirmation = (fields) => ['move', 'bisync'].includes(fields.mode) || fields.copyStrategy === 'mirror';
  const actionName = (fields) => fields.mode === 'sync' ? copyOptions.merge[0]
    : copyOptions[fields.copyStrategy]?.[0] || modes[fields.mode][0];
  const reportUrl = (id) => `/api/transfer/report?id=${encodeURIComponent(id)}`;
  const verifyFields = () => mode.value === 'move' && (editing?.mode !== 'move' || 'verify' in editing || verify.checked)
    ? { verify: verify.checked } : {};
  const transferFields = () => ({ ...parameters(), mode: legacySync() ? 'sync' : mode.value, source: pickers.source.path,
    target: pickers.target.path, folders: [...selected], ...verifyFields(),
    ...(!legacySync() && copyStrategy() !== 'new' && { copyStrategy: copyStrategy() }),
    ...(!legacySync() && !['stop', 'report'].includes(policy.value) && { conflictPolicy: policy.value }) });

  function policyOptions() {
    if (!inPlace()) return [['stop', 'Auftrag stoppen'], ['skip', 'Betroffenen Ordner überspringen']];
    const options = [['report', 'Konflikt melden'], ['source', twoWay() ? 'Erste Seite bevorzugen' : 'Quellversion übernehmen']];
    if (copyStrategy() !== 'mirror') {
      options.push(['target', twoWay() ? 'Zweite Seite bevorzugen' : 'Zielversion beibehalten'], ['newer', 'Neuere Version übernehmen']);
    }
    return options;
  }

  function notice(text, error = false) {
    el('transfer-message').textContent = text;
    el('transfer-message').classList.toggle('error', error);
  }

  function controls() {
    const targetLocked = storage(targetVolume.value)?.readOnly;
    const sourceLocked = (twoWay() || mode.value === 'move') && storage(sourceVolume.value)?.readOnly;
    const cloudRoute = (storage(sourceVolume.value)?.kind === 'cloud') !== (storage(targetVolume.value)?.kind === 'cloud');
    const routeInvalid = twoWay() && !cloudRoute;
    const [actionLabel, info] = copyOptions[copyStrategy()] || modes[mode.value];
    const options = policyOptions();
    if (JSON.stringify(options) !== policy.dataset.options) {
      policy.dataset.options = JSON.stringify(options);
      addOptions(policy, options, policy.value);
    }
    el('transfer-copy-field').hidden = mode.value !== 'copy';
    const validSelection = Boolean(definedRoute() && !routeInvalid && selected.size && selected.size <= 24);
    el('transfer-source-label').textContent = twoWay() ? 'Erster Speicher' : 'Quellspeicher';
    el('transfer-target-label').textContent = twoWay() ? 'Zweiter Speicher' : 'Zielspeicher';
    el('transfer-source-heading').textContent = twoWay() ? 'Ordner auf dem ersten Speicher' : 'Quellordner';
    el('transfer-target-heading').textContent = twoWay() ? 'Ordner auf dem zweiten Speicher' : 'Zielordner';
    el('transfer-mode-info').textContent = !definedRoute() ? 'Wähle zwei unterschiedliche Speicher.'
      : routeInvalid ? 'Wähle einen lokalen Speicher und einen Cloud-Speicher.' : targetLocked || sourceLocked
      ? 'Für diese Aktion müssen die beteiligten Speicher schreibbar sein.' : info;
    submit.textContent = selected.size ? `${actionLabel} · ${selected.size} Ordner` : actionLabel;
    submit.disabled = pending || !validSelection || !pickers.source.ready || !pickers.target.ready ||
      Boolean(targetLocked || sourceLocked);
    el('transfer-save').disabled = pending || !validSelection ||
      (!editing && (!pickers.source.ready || !pickers.target.ready || targetLocked || sourceLocked));
    el('transfer-save').textContent = editing ? 'Job-Einstellungen bearbeiten' : 'Automatischen Job einrichten';
    el('transfer-cancel-edit').hidden = !editing;
    el('transfer-new').disabled = pending || !pickers.target.ready || Boolean(targetLocked);
    el('transfer-verify-field').hidden = mode.value !== 'move';
  }

  function listEntry(picker, name) {
    const item = document.createElement('li');
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'secondary';
    const selectable = twoWay() || picker.side === 'source';
    open.textContent = selectable ? 'Öffnen' : name;
    open.setAttribute('aria-label', `Ordner ${name} öffnen`);
    open.addEventListener('click', () => browse(picker, append(picker.path, name)));
    if (selectable) {
      const label = document.createElement('label');
      label.className = 'transfer-choice';
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.value = name;
      check.checked = selected.has(name);
      check.addEventListener('change', () => {
        if (check.checked && selected.size === 24) {
          check.checked = false;
          notice('Pro Auftrag kannst du bis zu 24 Ordner auswählen.', true);
          return;
        }
        if (check.checked) selected.add(name);
        else selected.delete(name);
        for (const other of panel.querySelectorAll('.transfer-choice input')) {
          if (other.value === name) other.checked = check.checked;
        }
        controls();
      });
      label.append(check, document.createTextNode(name));
      item.append(label);
    }
    item.append(open);
    return item;
  }

  function renderPicker(picker) {
    picker.list.replaceChildren(...picker.names.map((name) => listEntry(picker, name)));
    if (!picker.names.length && picker.ready) {
      const empty = document.createElement('li');
      empty.textContent = 'Keine Unterordner';
      picker.list.append(empty);
    }
  }

  async function browse(picker, path, after) {
    if (!endpointVolume(picker.side)) return;
    const generation = ++picker.generation;
    if (!after) {
      if ((picker.side === 'source' || twoWay()) && picker.path !== path) {
        selected.clear();
        for (const other of panel.querySelectorAll('.transfer-choice input')) other.checked = false;
      }
      picker.path = path;
      picker.ready = false;
      picker.names = [];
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
      picker.names.push(...result.folders);
      renderPicker(picker);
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
      picker.names = [];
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
    const { state, completed, folders, missing, skipped, error, dated, progress, requested, skippedFolders, resolvedConflicts } = run;
    if (state === 'queued') return 'Wartet auf den Start.';
    const summary = run.resolution && completed ? 'Konflikt gelöst.' : `${completed} von ${folders.length} Ordnern fertig.`;
    if (state === 'running') {
      const stateLabel = requested === 'pause' ? 'Pausieren läuft' : requested === 'cancel' ? 'Abbrechen läuft' : 'Läuft';
      return `${stateLabel} · ${summary}${progress ? ` ${liveTransferText(progress)}` : ''}`;
    }
    if (state === 'paused') return `Pausiert · ${summary}${progress ? ` ${liveTransferText({ ...progress, speed: 0 })}` : ''}`;
    if (state === 'cancelled') return `Abgebrochen · ${summary}`;
    const metrics = state === 'done' && progress ? ` ${number.format(progress.files)} Dateien · ${transferBytes(progress.bytes)}.` : '';
    const missingLabel = run.mode === 'bisync' ? 'Ordner fehlen auf beiden Speichern' : 'Quellordner fehlen';
    const omitted = skippedFolders?.length ? ` Übersprungene Zielordner: ${skippedFolders.join(', ')}.` : '';
    const resolved = resolvedConflicts ? ` ${resolvedConflicts} Konflikte nach Regel gelöst.` : '';
    return `${summary}${metrics}${omitted}${resolved}${missing ? ` ${missing} ${missingLabel}.` : ''}${
      skipped ? ` ${skipped} Einträge übersprungen.` : ''}${dated && completed ? ` Zielordner „${dated}“.` : ''}${error ? ` ${error}` : ''}`;
  }

  function renderJob(next) {
    const previous = job;
    job = next;
    statusLine.hidden = !job;
    el('transfer-show-conflicts').hidden = !job?.conflicts;
    if (job?.resolution && ['done', 'failed', 'conflict'].includes(job.state)) {
      conflictNotice(job.error || 'Konflikt gelöst.', job.state !== 'done');
    }
    const report = el('transfer-report');
    manualReport = job?.hashReport && !job.savedJob ? job.id : job?.manualReport || manualReport;
    const reportId = job?.hashReport ? job.id : manualReport;
    report.hidden = !reportId;
    if (reportId) {
      report.href = reportUrl(reportId);
      report.textContent = job?.hashReport ? 'Hashbericht herunterladen' : 'Letzten manuellen Hashbericht herunterladen';
    }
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
      const text = `${job.label ? `„${job.label}“ · ` : ''}${label(jobSource)} ${arrow(job.mode)} ${label(jobTarget)} · ${runText(job)}`;
      statusLine.classList.toggle('error', ['failed', 'interrupted', 'conflict'].includes(job.state));
      if (statusLine.textContent !== text) statusLine.textContent = text;
    }
    const finished = previous && ['queued', 'running'].includes(previous.state) &&
      (!active() || previous.id !== job?.id);
    if (finished && visible() && !editing && previous.sourceVolume === sourceVolume.value &&
        previous.targetVolume === targetVolume.value) {
      if (!previous.resolution && previous.mode !== 'bisync' && !previous.copyStrategy) selected.clear();
      for (const picker of Object.values(pickers)) browse(picker, picker.path);
    }
    if (finished) {
      document.dispatchEvent(new Event('pelican:transfer-finished'));
      if (conflictsPanel.open) loadConflicts();
    }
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
  mode.addEventListener('change', () => {
    if (!twoWay()) {
      for (const name of selected) if (!pickers.source.names.includes(name)) selected.delete(name);
    }
    for (const picker of Object.values(pickers)) renderPicker(picker);
    controls();
  });
  strategy.addEventListener('change', controls);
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
    const fields = transferFields();
    const confirmed = needsConfirmation(fields);
    const warning = fields.copyStrategy === 'mirror'
      ? 'Ziel spiegeln? Dateien und Ordner, die nur im Ziel liegen, werden in den Papierkorb gelegt.'
      : twoWay()
      ? '2-Wege-Sync starten? Nach dem ersten Abgleich können Löschungen auf den jeweils anderen Speicher übertragen werden.'
      : `${selected.size} Ordner verschieben? Fertig übertragene Ordner werden aus der Quelle entfernt.`;
    if (confirmed && !window.confirm(warning)) return;
    pending = true;
    notice('');
    controls();
    try {
      renderJob(await request(endpoint, { ...fields, action: 'start', confirmed }));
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

  let conflictRows = [];
  let conflictAfter = null;
  let conflictBusy = false;
  let conflictPage = false;

  function conflictNotice(text, error = false) {
    const line = el('transfer-conflicts-message');
    line.textContent = text;
    line.classList.toggle('error', error);
  }

  function conflictEntry(item) {
    const row = document.createElement('li');
    const details = document.createElement('div');
    const title = document.createElement('strong');
    const reason = document.createElement('small');
    const path = item.path.join('/');
    title.textContent = path;
    reason.textContent = item.reason;
    details.append(title, reason);
    for (const [index, side] of ['source', 'target'].entries()) {
      const line = document.createElement('small');
      const entry = item.files[index];
      const folder = [item.job[side], path].filter(Boolean).join('/');
      let metadata = 'fehlt';
      if (entry) {
        metadata = entry.folder ? 'Ordner' : Number.isFinite(entry.size) ? transferBytes(entry.size) : 'Eintrag';
        if (entry.modified > 0) metadata += ` · ${timeFormat.format(entry.modified)}`;
      }
      const sideLabel = item.job.mode === 'bisync' ? (index ? 'Zweite Seite' : 'Erste Seite') : (index ? 'Ziel' : 'Quelle');
      line.textContent = `${sideLabel} · ${label(item.job[`${side}Volume`])} /${folder} · ${metadata}`;
      details.append(line);
    }
    row.append(details);
    if (item.choices.length) {
      const actions = document.createElement('div');
      actions.className = 'inline-form';
      for (const choice of item.choices) {
        const caption = item.job.mode === 'bisync' ? (choice === 'source' ? 'Erste Version übernehmen' : 'Zweite Version übernehmen')
          : (choice === 'source' ? 'Quellversion übernehmen' : 'Zielversion beibehalten');
        actions.append(jobButton(caption, () => resolveConflict(item, choice, caption)));
      }
      row.append(actions);
    }
    return row;
  }

  async function loadConflicts(after) {
    if (conflictBusy || !conflictsPanel.open || view.hidden) return;
    conflictBusy = true;
    try {
      const result = await request(after ? `${conflictsEndpoint}?after=${encodeURIComponent(after)}` : conflictsEndpoint);
      const rows = [...(after ? conflictRows : []), ...result.entries];
      const list = el('transfer-conflicts-list');
      const signature = JSON.stringify([rows, volumes.map(({ id, label }) => [id, label])]);
      if (list.dataset.rows !== signature) {
        list.dataset.rows = signature;
        const items = rows.map(conflictEntry);
        if (!items.length) {
          const empty = document.createElement('li');
          empty.textContent = 'Keine offenen Transferkonflikte.';
          items.push(empty);
        }
        list.replaceChildren(...items);
      }
      conflictRows = rows;
      conflictAfter = result.next;
      conflictPage = Boolean(after);
      el('transfer-conflicts-more').hidden = !conflictAfter;
    } catch (error) {
      conflictNotice(error.message, true);
    } finally {
      conflictBusy = false;
    }
  }

  async function resolveConflict(item, choice, caption) {
    if (conflictBusy) return;
    const keepTarget = item.job.mode === 'copy' && choice === 'target';
    const warning = keepTarget ? 'Die Zieldatei bleibt am bisherigen Ort.' : 'Die verdrängte Version landet im Papierkorb.';
    if (!window.confirm(`„${item.path.join('/')}“ · ${caption}? ${warning}`)) return;
    conflictBusy = true;
    try {
      const run = await request(conflictsEndpoint, { id: item.id, revision: item.revision, choice, confirmed: true });
      conflictNotice('Konfliktentscheidung wartet auf die Ausführung.');
      panel.open = true;
      renderJob(run);
    } catch (error) {
      conflictNotice(error.message, true);
    } finally {
      conflictBusy = false;
      loadConflicts();
    }
  }

  conflictsPanel.addEventListener('toggle', () => loadConflicts());
  window.addEventListener('hashchange', () => loadConflicts());
  el('transfer-show-conflicts').addEventListener('click', () => {
    conflictsPanel.open = true;
    conflictsPanel.querySelector('summary').focus();
    loadConflicts();
  });
  el('transfer-conflicts-refresh').addEventListener('click', () => {
    conflictNotice('');
    loadConflicts();
  });
  el('transfer-conflicts-more').addEventListener('click', () => {
    if (conflictAfter) loadConflicts(conflictAfter);
  });
  window.setInterval(() => {
    if (!conflictPage) loadConflicts();
  }, 6000);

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
      summary.textContent = `${label(item.sourceVolume)} /${item.source} ${arrow(item.mode)} ${label(item.targetVolume)} /${item.target} · ${actionName(item)}`;
      const when = item.frequency === 'daily' ? `Täglich um ${item.time}`
        : item.frequency === 'weekly' ? `${days[item.weekday]} um ${item.time}` : item.frequency === 'minutely' ? 'Jede Minute' : '';
      plan.textContent = [when, item.onUsb ? 'Beim USB-Anschluss' : '', !item.enabled ? 'Pausiert' : ''].filter(Boolean).join(' · ');
      details.append(title, summary, plan);
      for (const run of [item.pending, item.last].filter(Boolean)) {
        const status = document.createElement('small');
        status.textContent = `${timeFormat.format((run.finished || run.submitted) * 1000)} · ${triggerLabels[run.trigger]} · ${runText(run)}`;
        status.classList.toggle('error', ['failed', 'interrupted', 'conflict'].includes(run.state));
        details.append(status);
        if (run.hashReport) {
          const link = document.createElement('a');
          link.href = reportUrl(run.id);
          link.textContent = 'Hashbericht herunterladen';
          details.append(link);
        }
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
      empty.textContent = 'Wähle unter „Ordner übertragen“ Quelle, Ziel und Ordner aus, um einen Job einzurichten.';
      elements.push(empty);
    }
    el('transfer-jobs-list').replaceChildren(...elements);
  }

  async function pollJobs() {
    if (view.hidden || !jobsPanel.open || jobsPolling || jobsPending) return;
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
    mode.value = item.mode === 'sync' ? 'copy' : item.mode;
    strategy.value = item.mode === 'sync' ? 'merge' : item.copyStrategy || 'new';
    controls();
    policy.value = item.mode === 'sync' ? 'source' : item.conflictPolicy || policy.options[0].value;
    verify.checked = Boolean(item.verify);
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
    const fixedTime = ['daily', 'weekly'].includes(frequency);
    el('transfer-time-field').hidden = !fixedTime;
    el('transfer-time').required = fixedTime;
  }

  el('transfer-save').addEventListener('click', () => {
    el('transfer-job-name').value = editing?.label || '';
    el('transfer-frequency').querySelector('[value="minutely"]').hidden = !minutely();
    el('transfer-frequency').value = editing?.frequency === 'minutely' && !minutely() ? 'daily'
      : editing?.frequency || (minutely() ? 'minutely' : 'daily');
    el('transfer-weekday').value = editing?.weekday ?? 0;
    el('transfer-time').value = editing?.time || '03:00';
    el('transfer-enabled').checked = editing?.enabled ?? true;
    const usb = [sourceVolume.value, targetVolume.value].some((id) => storage(id)?.kind === 'usb');
    el('transfer-on-usb-field').hidden = !usb;
    el('transfer-on-usb').checked = usb && Boolean(editing?.onUsb);
    const dated = !inPlace() ? ' Jeder Lauf verwendet einen eigenen datierten Zielordner.' : '';
    el('transfer-schedule-summary').textContent = `${actionName(transferFields())} · ${selected.size} Ordner · ${label(sourceVolume.value)} ${arrow(mode.value)} ${label(targetVolume.value)}. ${policy.selectedOptions[0].textContent}.${dated}`;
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
    const changed = !editing || ['sourceVolume', 'targetVolume', 'mode', 'source', 'target', 'copyStrategy', 'conflictPolicy'].some((key) => fields[key] !== editing[key]) ||
      Boolean(fields.verify) !== Boolean(editing.verify) || JSON.stringify(fields.folders) !== JSON.stringify(editing.folders);
    const confirmed = needsConfirmation(fields) && changed;
    const warning = fields.copyStrategy === 'mirror'
      ? 'Automatische Spiegelung einrichten? Bei jedem Lauf werden Dateien und Ordner, die nur im Ziel liegen, in den Papierkorb gelegt.'
      : fields.mode === 'bisync'
      ? 'Automatischen 2-Wege-Sync einrichten? Nach dem ersten Abgleich werden Löschungen auf dem jeweils anderen Speicher übernommen.'
      : 'Automatisch verschieben? Fertig übertragene Ordner werden aus der Quelle entfernt.';
    if (confirmed && !window.confirm(warning)) return;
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
  if (visible()) showVolumes();
  poll();
})();
