'use strict';

(() => {
  const endpoint = '/api/files';
  const limit = 50;
  const volume = el('files-volume');
  const filter = el('files-filter');
  const table = el('files-entries');
  const all = el('files-all');
  const more = el('files-more');
  const empty = el('files-empty');
  const dialog = el('files-dialog');
  const rowPopup = el('files-row-popup');
  const createMenu = el('files-create-menu');
  const selected = new Map();
  const rows = new Map();
  const visible = () => !el('files').hidden;
  let path = [];
  let next = null;
  let ready = false;
  let readOnly = false;
  let loading = false;
  let pending = false;
  let inTrash = false;
  let placement;
  let generation = 0;
  let filterTimer;
  let nameAction;
  let openMenu;

  function locationFields() {
    return { volume: volume.value, path: path.join('/') };
  }

  function notice(text, errors = []) {
    const status = el('files-message');
    status.textContent = text;
    status.classList.toggle('error', Boolean(errors.length));
    const list = el('files-errors');
    list.replaceChildren(...errors.map(({ name, error }) => {
      const item = document.createElement('li');
      item.textContent = name ? `„${name}“ · ${error}` : error;
      return item;
    }));
    list.hidden = !errors.length;
  }

  function controls() {
    const disabled = pending || loading || !ready;
    const writable = !disabled && !readOnly;
    const edit = writable && !inTrash;
    const entries = [...selected.values()];
    const selectable = [...rows.values()].filter(({ entry }) => !entry.error).length;
    const changeable = entries.length > 0 && entries.every((entry) => !entry.protected);
    createMenu.disabled = !edit;
    el('files-bulk').hidden = !entries.length;
    el('files-browse').disabled = pending;
    el('files-rename').disabled = !edit || !changeable || entries.length !== 1;
    el('files-delete').disabled = !edit || !changeable;
    el('files-copy').disabled = !edit || !entries.length;
    el('files-move').disabled = !edit || !changeable;
    el('files-restore').disabled = !writable || !entries.length;
    el('files-purge').disabled = !writable || !entries.length;
    el('files-download').disabled = disabled || inTrash || !entries.length;
    el('files-trash').disabled = pending;
    el('files-download').textContent = entries.length > 1 || entries[0]?.folder
      ? 'Als ZIP herunterladen' : 'Herunterladen';
    const selection = el('files-selection');
    selection.textContent = entries.length ? `${entries.length} ausgewählt` : '';
    if (entries.some((entry) => entry.protected)) selection.textContent += ' · Verwalteter Ordner in der Auswahl';
    el('files-read-only').hidden = !ready || !readOnly;
    volume.disabled = pending;
    filter.disabled = pending;
    more.disabled = pending || loading;
    all.disabled = disabled || !selectable;
    all.checked = selectable > 0 && selected.size === selectable;
    all.indeterminate = selected.size > 0 && !all.checked;
    for (const [name, { entry, row, check, open, trigger }] of rows) {
      check.checked = selected.has(name);
      check.disabled = disabled || Boolean(entry.error);
      row.classList.toggle('is-selected', check.checked);
      if (trigger) trigger.disabled = disabled || (inTrash && readOnly);
      if (open instanceof HTMLButtonElement) open.disabled = pending;
    }
    el('files-path').querySelectorAll('button').forEach((button) => { button.disabled = pending; });
    placementControls(edit);
  }

  function placementControls(edit) {
    el('files-placement').hidden = !placement || inTrash;
    if (!placement || inTrash) return;
    const { action, source, entries } = placement;
    const local = locationFields();
    const copy = action === 'copy';
    const inside = entries.some(({ name, folder }) => {
      const childPath = [source.path, name].filter(Boolean).join('/');
      return folder && (local.path === childPath || local.path.startsWith(`${childPath}/`));
    });
    el('files-paste').textContent = copy ? 'Hier kopieren' : 'Hierher verschieben';
    el('files-paste').disabled = !edit || local.volume !== source.volume || local.path === source.path || inside;
    el('files-cancel-placement').disabled = pending;
    const count = `${entries.length} ausgewählt`;
    const instruction = local.volume !== source.volume ? 'Wechsle zurück zum Quelldatenträger.'
      : 'Öffne den Zielordner auf diesem Datenträger.';
    el('files-placement-text').textContent = `${copy ? 'Kopieren' : 'Verschieben'} · ${count}. ${instruction}`;
  }

  function downloadLink(names) {
    const query = new URLSearchParams(locationFields());
    for (const name of names) query.append('name', name);
    const link = document.createElement('a');
    link.href = `${endpoint}/download?${query}`;
    link.target = '_blank';
    link.rel = 'noopener';
    return link;
  }

  function closePopup(restoreFocus = false) {
    if (!openMenu) return;
    const { panel, trigger } = openMenu;
    openMenu = undefined;
    panel.hidden = true;
    trigger.setAttribute('aria-expanded', 'false');
    if (restoreFocus) trigger.focus({ preventScroll: true });
  }

  function showPopup(panel, trigger) {
    if (openMenu?.trigger === trigger) {
      closePopup(true);
      return;
    }
    closePopup();
    openMenu = { panel, trigger };
    trigger.setAttribute('aria-expanded', 'true');
    panel.hidden = false;
    const anchor = trigger.getBoundingClientRect();
    const { width, height } = panel.getBoundingClientRect();
    const viewport = document.documentElement;
    const left = Math.max(8, Math.min(anchor.right - width, viewport.clientWidth - width - 8));
    const top = anchor.bottom + height + 12 <= viewport.clientHeight
      ? anchor.bottom + 4 : Math.max(8, anchor.top - height - 4);
    panel.style.left = `${left}px`;
    panel.style.top = `${top}px`;
    panel.querySelector('button, a')?.focus({ preventScroll: true });
  }

  function menuButton(label, action, danger = false) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = danger ? 'quiet file-danger' : 'quiet';
    button.textContent = label;
    button.addEventListener('click', () => {
      closePopup(true);
      action();
    });
    return button;
  }

  function showRowMenu(entry, trigger) {
    if (openMenu?.trigger === trigger) {
      closePopup(true);
      return;
    }
    const single = [entry];
    if (inTrash) {
      rowPopup.replaceChildren(menuButton('Wiederherstellen', () => restoreEntries(single)),
        menuButton('Endgültig löschen', () => purgeEntries(single), true));
    } else {
      const link = downloadLink([entry.name]);
      link.textContent = entry.folder ? 'Als ZIP herunterladen' : 'Herunterladen';
      link.addEventListener('click', () => closePopup(true));
      rowPopup.replaceChildren(link);
      if (!readOnly) {
        rowPopup.append(menuButton('Kopieren', () => startPlacement('copy', single)));
        if (!entry.protected) {
          rowPopup.append(menuButton('Verschieben', () => startPlacement('move', single)),
            menuButton('Umbenennen', () => nameDialog('rename', entry.name)),
            menuButton('In den Papierkorb', () => trashEntries(single), true));
        }
      }
    }
    showPopup(rowPopup, trigger);
  }

  function breadcrumbs() {
    const label = volume.selectedOptions[0].textContent;
    const parts = inTrash ? ['Papierkorb'] : path;
    const crumbs = [label, ...parts].map((name, depth) => {
      const current = depth === parts.length;
      const crumb = document.createElement(current ? 'span' : 'button');
      crumb.textContent = name;
      if (current) crumb.setAttribute('aria-current', 'location');
      else {
        crumb.className = 'quiet';
        crumb.type = 'button';
        crumb.addEventListener('click', () => {
          if (inTrash) showTrash(false);
          else navigate(path.slice(0, depth));
        });
      }
      return crumb;
    });
    const trail = el('files-path');
    trail.replaceChildren(crumbs[0]);
    for (const crumb of crumbs.slice(1)) {
      const separator = document.createElement('span');
      separator.className = 'file-separator';
      separator.textContent = '/';
      separator.setAttribute('aria-hidden', 'true');
      trail.append(separator, crumb);
    }
  }

  function displaySize(bytes) {
    if (bytes < 1024) return `${number.format(bytes)} B`;
    if (bytes < 1024 ** 2) return `${number.format(bytes / 1024)} KiB`;
    return size(bytes);
  }

  function renderEntry(entry) {
    const key = entry.id || entry.name;
    const row = table.insertRow();
    const check = document.createElement('input');
    check.type = 'checkbox';
    const original = inTrash ? `/${entry.path}` : null;
    check.setAttribute('aria-label', `${entry.name}${original ? ` aus ${original}` : ''} auswählen`);
    check.addEventListener('change', () => {
      if (!check.checked) selected.delete(key);
      else if (selected.size < limit) selected.set(key, entry);
      else notice(`Pro Aktion kannst du bis zu ${limit} Einträge auswählen.`);
      controls();
    });
    row.insertCell().append(check);
    const nameCell = row.insertCell();
    const glyph = document.createElement('span');
    glyph.className = entry.folder ? 'file-glyph is-folder' : 'file-glyph';
    glyph.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = entry.name;
    let open;
    if (inTrash || entry.error) {
      const name = document.createElement('span');
      name.className = 'file-name';
      const detail = document.createElement('small');
      detail.className = entry.error ? 'file-entry-error' : 'file-origin';
      detail.textContent = entry.error || original;
      label.append(detail);
      name.append(glyph, label);
      nameCell.append(name);
    } else {
      open = entry.folder ? document.createElement('button') : downloadLink([entry.name]);
      open.className = entry.folder ? 'file-name file-folder-name' : 'file-name';
      open.append(glyph, label);
      open.setAttribute('aria-label', `${entry.name} ${entry.folder ? 'öffnen' : 'herunterladen'}`);
      if (entry.folder) {
        open.type = 'button';
        open.addEventListener('click', () => navigate([...path, entry.name]));
      }
      nameCell.append(open);
    }
    row.insertCell().textContent = entry.error || entry.folder ? '–' : displaySize(entry.size);
    row.insertCell().textContent = entry.error ? '–' : clock.format(entry.modified);
    const actions = row.insertCell();
    if (entry.error) {
      rows.set(key, { entry, row, check });
      return;
    }
    const trigger = document.createElement('button');
    trigger.className = 'quiet file-row-trigger';
    trigger.type = 'button';
    trigger.textContent = '⋯';
    trigger.setAttribute('aria-label', `Aktionen für ${entry.name}`);
    trigger.setAttribute('aria-expanded', 'false');
    trigger.setAttribute('aria-controls', rowPopup.id);
    trigger.addEventListener('click', () => showRowMenu(entry, trigger));
    actions.append(trigger);
    rows.set(key, { entry, row, check, open, trigger });
  }

  async function load(append = false) {
    closePopup();
    const token = ++generation;
    const location = inTrash ? { volume: volume.value } : locationFields();
    const query = new URLSearchParams({ ...location, q: filter.value });
    if (append) query.set('after', next);
    else {
      selected.clear();
      rows.clear();
      table.replaceChildren();
      empty.textContent = 'Dateien werden geladen …';
      empty.hidden = false;
      more.hidden = true;
      ready = false;
      breadcrumbs();
    }
    loading = true;
    controls();
    try {
      const result = await request(`${endpoint}${inTrash ? '/trash' : ''}?${query}`);
      if (token !== generation) return;
      for (const entry of result.entries) if (!rows.has(entry.id || entry.name)) renderEntry(entry);
      next = result.next;
      readOnly = result.readOnly;
      ready = true;
      more.hidden = !next;
      empty.textContent = !rows.size && next ? 'Weitere Einträge sind verfügbar.'
        : filter.value ? 'Keine passenden Einträge.'
        : inTrash ? 'Der Papierkorb ist leer.' : 'Keine Dateien oder Unterordner.';
      empty.hidden = Boolean(rows.size);
    } catch (error) {
      if (token !== generation) return;
      if (append) notice('', [{ error: error.message }]);
      else empty.textContent = error.message;
    } finally {
      if (token === generation) {
        loading = false;
        controls();
      }
    }
  }

  function navigate(parts) {
    clearTimeout(filterTimer);
    path = parts;
    filter.value = '';
    notice('');
    load();
  }

  function showTrash(show) {
    if (inTrash === show) return;
    inTrash = show;
    el('files-browse').setAttribute('aria-pressed', String(!inTrash));
    el('files-trash').setAttribute('aria-pressed', String(inTrash));
    el('files-trash-actions').hidden = !inTrash;
    el('files-actions').hidden = inTrash;
    createMenu.hidden = inTrash;
    el('files-time-heading').textContent = inTrash ? 'Gelöscht' : 'Geändert';
    navigate(path);
  }

  function startPlacement(action, entries = [...selected.values()]) {
    placement = { action, source: locationFields(), entries };
    notice('');
    controls();
  }

  async function mutateSelection(fields, summarize, entries = [...selected.values()]) {
    pending = true;
    controls();
    try {
      const result = await request(endpoint, fields);
      const labels = new Map(entries.map(({ id, name }) => [id || name, name]));
      const errors = result.errors.map(({ name, error }) => ({ name: labels.get(name) || name, error }));
      notice(summarize(result), errors);
    } catch (error) {
      notice('', [{ error: error.message }]);
    } finally {
      await load();
      pending = false;
      controls();
    }
  }

  function showVolumes() {
    if (pending) return;
    const previous = volume.value;
    const usb = usbState?.volumes.filter((entry) => entry.mounted) || [];
    const clouds = cloudState?.connections || [];
    addOptions(volume, [['sata', 'SATA 1'], ...usb.map(({ id, label }) => [id, `USB · ${label}`]),
      ...clouds.map(({ id, label }) => [id, `Cloud · ${label}`])], previous);
    if (visible()) {
      if (previous !== volume.value) navigate([]);
      else if (!loading) breadcrumbs();
    }
  }

  function nameDialog(action, previous) {
    const rename = action === 'rename';
    nameAction = { ...locationFields(), action, ...(rename ? { previous } : {}) };
    el('files-dialog-title').textContent = rename ? 'Umbenennen' : 'Neuer Ordner';
    el('files-name').value = rename ? previous : '';
    el('files-name-error').textContent = '';
    dialog.showModal();
    el('files-name').select();
  }

  function uploadFile(file, target, progress) {
    return new Promise((resolve, reject) => {
      const query = new URLSearchParams({ ...target, name: file.name });
      const upload = new XMLHttpRequest();
      upload.open('POST', `${endpoint}/upload?${query}`);
      upload.responseType = 'json';
      upload.setRequestHeader('Content-Type', 'application/octet-stream');
      upload.setRequestHeader('X-Pelican-Request', '1');
      upload.setRequestHeader('X-Pelican-Session', '1');
      upload.upload.addEventListener('progress', (event) => {
        progress.value = file.size ? event.loaded * 100 / file.size : 100;
      });
      upload.addEventListener('load', () => {
        if (upload.status === 401) location.replace('/login');
        if (upload.status === 200) resolve();
        else reject(new Error(upload.response?.error || 'Upload fehlgeschlagen.'));
      });
      upload.addEventListener('error', () => reject(new Error('Die Verbindung wurde unterbrochen.')));
      upload.send(file);
    });
  }

  volume.addEventListener('change', () => navigate([]));
  el('files-browse').addEventListener('click', () => showTrash(false));
  el('files-trash').addEventListener('click', () => showTrash(true));
  createMenu.addEventListener('click', () => showPopup(el('files-create-popup'), createMenu));
  el('files-transfer-link').addEventListener('click', () => {
    const panel = el('transfer-panel');
    panel.open = true;
    panel.scrollIntoView();
    panel.querySelector('summary').focus({ preventScroll: true });
  });
  function dismissOutside(event) {
    if (openMenu && !openMenu.panel.contains(event.target) && !openMenu.trigger.contains(event.target)) closePopup();
  }
  document.addEventListener('pointerdown', dismissOutside);
  document.addEventListener('focusin', dismissOutside);
  document.addEventListener('keydown', (event) => {
    if (!openMenu) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closePopup(true);
    } else if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
      const items = [...openMenu.panel.querySelectorAll('button, a')];
      const current = items.indexOf(document.activeElement);
      const next = event.key === 'ArrowDown' ? current + 1 : current < 0 ? items.length - 1 : current - 1;
      event.preventDefault();
      items[(next + items.length) % items.length]?.focus({ preventScroll: true });
    }
  });
  window.addEventListener('resize', () => closePopup());
  window.addEventListener('scroll', (event) => {
    if (openMenu && event.target !== openMenu.panel) closePopup();
  }, { capture: true, passive: true });
  el('files-copy').addEventListener('click', () => startPlacement('copy'));
  el('files-move').addEventListener('click', () => startPlacement('move'));
  el('files-cancel-placement').addEventListener('click', () => {
    placement = undefined;
    controls();
  });
  el('files-paste').addEventListener('click', () => {
    const { action, source, entries } = placement;
    const names = entries.map(({ name }) => name);
    notice(action === 'copy' ? 'Wird kopiert …' : 'Wird verschoben …');
    mutateSelection({ ...source, action, names, target: path.join('/') }, ({ placed, skipped }) => {
      const remaining = entries.filter(({ name }) => !placed.includes(name));
      placement = remaining.length ? { ...placement, entries: remaining } : undefined;
      const outcome = action === 'copy' ? 'kopiert' : 'verschoben';
      return `${placed.length} von ${names.length} ${outcome}.${skipped ? ` ${skipped} Links oder Spezialdateien übersprungen.` : ''}`;
    }, entries);
  });
  filter.addEventListener('input', () => {
    closePopup();
    clearTimeout(filterTimer);
    generation++;
    loading = true;
    controls();
    filterTimer = setTimeout(() => load(), 220);
  });
  more.addEventListener('click', () => load(true));
  all.addEventListener('change', () => {
    selected.clear();
    if (all.checked) {
      const selectable = [...rows].filter(([, { entry }]) => !entry.error);
      for (const [name, { entry }] of selectable.slice(0, limit)) selected.set(name, entry);
      if (selectable.length > limit) notice(`Die ersten ${limit} angezeigten Einträge wurden ausgewählt.`);
    }
    controls();
  });
  el('files-download').addEventListener('click', () => downloadLink(selected.keys()).click());
  el('files-new').addEventListener('click', () => {
    closePopup(true);
    nameDialog('mkdir');
  });
  el('files-rename').addEventListener('click', () => nameDialog('rename', selected.keys().next().value));
  el('files-name-cancel').addEventListener('click', () => { if (!pending) dialog.close(); });
  dialog.addEventListener('cancel', (event) => { if (pending) event.preventDefault(); });
  el('files-name-form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    const submit = el('files-name-submit');
    submit.disabled = true;
    controls();
    try {
      const name = el('files-name').value;
      await request(endpoint, { ...nameAction, name });
      dialog.close();
      notice(nameAction.action === 'mkdir' ? `Ordner „${name}“ angelegt.` : `In „${name}“ umbenannt.`);
      await load();
    } catch (error) {
      el('files-name-error').textContent = error.message;
    } finally {
      pending = false;
      submit.disabled = false;
      controls();
    }
  });
  function trashEntries(entries) {
    const names = entries.map(({ name }) => name);
    const subject = names.length === 1 ? `„${names[0]}“` : `${names.length} Einträge`;
    if (!window.confirm(`${subject} in den Papierkorb verschieben?`)) return;
    mutateSelection({ ...locationFields(), action: 'delete', names, confirmed: true },
      ({ deleted }) => `${deleted.length} von ${names.length} im Papierkorb.`, entries);
  }
  function restoreEntries(entries) {
    const names = entries.map(({ id }) => id);
    mutateSelection({ action: 'restore', volume: volume.value, names },
      ({ restored }) => `${restored.length} von ${names.length} wiederhergestellt.`, entries);
  }
  function purgeEntries(entries) {
    const names = entries.map(({ id }) => id);
    const subject = names.length === 1 ? `„${entries[0].name}“` : `${names.length} Einträge`;
    if (!window.confirm(`${subject} endgültig löschen? Ausgewählte Ordner werden samt Inhalt gelöscht.`)) return;
    mutateSelection({ action: 'purge', volume: volume.value, names, confirmed: true },
      ({ purged }) => `${purged.length} von ${names.length} endgültig gelöscht.`, entries);
  }
  el('files-delete').addEventListener('click', () => trashEntries([...selected.values()]));
  el('files-restore').addEventListener('click', () => restoreEntries([...selected.values()]));
  el('files-purge').addEventListener('click', () => purgeEntries([...selected.values()]));
  el('files-upload').addEventListener('click', () => {
    closePopup(true);
    el('files-input').click();
  });
  el('files-input').addEventListener('change', async (event) => {
    const files = [...event.target.files];
    event.target.value = '';
    if (!files.length || pending || !ready || readOnly) return;
    pending = true;
    controls();
    notice('');
    const target = locationFields();
    const progress = el('files-progress');
    const bar = el('files-progress-bar');
    const errors = [];
    progress.hidden = false;
    try {
      for (const [index, file] of files.entries()) {
        el('files-progress-label').textContent = `${index + 1} von ${files.length} · ${file.name}`;
        bar.value = 0;
        try {
          await uploadFile(file, target, bar);
        } catch (error) {
          errors.push({ name: file.name, error: error.message });
        }
      }
      notice(`${files.length - errors.length} von ${files.length} hochgeladen.`, errors);
      await load();
    } finally {
      progress.hidden = true;
      pending = false;
      controls();
    }
  });
  document.addEventListener('pelican:usb', showVolumes);
  document.addEventListener('pelican:cloud', showVolumes);
  document.addEventListener('pelican:transfer-finished', () => { if (visible() && !pending) load(); });
  window.addEventListener('hashchange', () => {
    closePopup();
    if (visible() && !pending) load();
  });
  el('refresh').addEventListener('click', () => {
    if (visible() && !pending) {
      refreshUSB();
      load();
    }
  });
  if (visible()) load();
})();
