'use strict';

let accessState;
let usbState;
let storagePending = false;
const protocols = ['smb', 'sftp'];
const disabledProtocolSelections = new WeakMap();
const roleLabels = { '': 'Kein Zugriff', ro: 'Lesen', rw: 'Lesen und schreiben' };
const usbCompatibilityFilesystems = ['exfat', 'ntfs'];
const usbMountableFilesystems = ['btrfs', 'ext4', 'crypto_LUKS', ...usbCompatibilityFilesystems];
const usbFilesystemLabels = { btrfs: 'Btrfs', exfat: 'exFAT', ntfs: 'NTFS', crypto_LUKS: 'LUKS' };
const usbActionLabels = {
  attach: 'Einbinden',
  partition: 'Neue GPT mit einer Partition',
  format: 'Formatieren',
  'ntfs-check': 'NTFS-Kurzprüfung',
  'ntfs-repair': 'NTFS reparieren',
  'add-key': 'Weiteren LUKS-Schlüssel hinzufügen'
};
const usbActionMessages = {
  autosuspend: 'Autosuspend-Einstellung gespeichert.',
  attach: 'USB-Volume eingebunden. Es steht jetzt für Freigaben zur Auswahl.',
  detach: 'USB-Volume ausgeworfen.',
  unregister: 'USB-Volume aus der Registrierung entfernt.',
  'add-key': 'Weiteren LUKS-Schlüssel hinzugefügt.'
};

function addOptions(select, options, value) {
  select.replaceChildren(...options.map(([id, label]) => new Option(label, id)));
  if (options.some(([id]) => id === value)) select.value = value;
}

function readProtocols(prefix, previous) {
  return Object.fromEntries(protocols.map((protocol) => {
    const field = el(`${prefix}-${protocol}`);
    return [protocol, field.disabled ? Boolean(previous?.[protocol]) : field.checked];
  }));
}

function setProtocols(prefix, settings) {
  for (const protocol of protocols) {
    const field = el(`${prefix}-${protocol}`);
    const checked = Boolean(settings?.[protocol]);
    if (field.disabled) {
      disabledProtocolSelections.set(field, checked);
    } else {
      field.checked = checked;
    }
  }
}

function updateProtocolOptions() {
  const enabled = readProtocols('service');
  for (const protocol of protocols) {
    const disabled = !enabled[protocol];
    for (const prefix of ['share', 'user']) {
      const field = el(`${prefix}-${protocol}`);
      if (field.disabled === disabled) continue;
      if (disabled) {
        disabledProtocolSelections.set(field, field.checked);
        field.checked = false;
      } else {
        field.checked = Boolean(disabledProtocolSelections.get(field));
        disabledProtocolSelections.delete(field);
      }
      field.disabled = disabled;
    }
  }
  el('user-password').disabled = !enabled.smb;
  el('user-key').disabled = !enabled.sftp;
}

function list(target, entries, empty) {
  el(target).replaceChildren(...(entries.length ? entries : [row(empty)]));
}

function row(title, details = '', actionLabel = '', action) {
  const item = document.createElement('li');
  const label = document.createElement('span');
  label.textContent = title;
  item.append(label);
  if (details) {
    const more = document.createElement('small');
    more.textContent = details;
    label.append(more);
  }
  if (action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'secondary';
    button.textContent = actionLabel;
    button.addEventListener('click', () => action(button));
    item.append(button);
  }
  return item;
}

function protocolSummary(settings) {
  return protocols.filter((p) => settings[p]).map((p) => p.toUpperCase()).join(' · ') || 'Deaktiviert';
}

function selectShare(name = '') {
  const entry = accessState.shares[name];
  el('share-name').value = name;
  el('share-name').setCustomValidity('');
  el('share-name').readOnly = Boolean(entry);
  const options = Object.entries(accessState.sources);
  addOptions(el('share-source'), options, entry?.source);
  el('share-source').disabled = Boolean(entry);
  setProtocols('share', entry || readProtocols('service'));
}

function selectUser(name = '') {
  const entry = accessState.users[name];
  el('user-name').value = name;
  el('user-name').readOnly = Boolean(entry);
  setProtocols('user', entry);
  el('user-password').value = '';
  el('user-password').placeholder = entry?.smbSet ? 'Gesetzt · neues Passwort optional' : '';
  el('user-key').value = '';
  el('user-key').placeholder = entry?.keySet ? 'Gesetzt · neuen Schlüssel zum Ersetzen einfügen' : 'ssh-ed25519 …';
  const fields = Object.keys(accessState.shares).map((share) => {
    const label = document.createElement('label');
    label.textContent = share;
    const select = document.createElement('select');
    select.dataset.share = share;
    const source = accessState.shares[share].source;
    const roles = accessState.readOnlySources?.includes(source)
      ? { ...roleLabels, rw: 'Lesen und schreiben (Volume derzeit schreibgeschützt)' }
      : roleLabels;
    addOptions(select, Object.entries(roles), entry?.rights[share]);
    label.append(select);
    return label;
  });
  el('rights-fields').replaceChildren(...(fields.length ? fields : [document.createTextNode('Lege zuerst eine Freigabe an.')]));
}

function renderAccess(state, reset = false) {
  accessState = state;
  setProtocols('service', state.services);
  updateProtocolOptions();
  el('service-status').textContent = protocols.map((p) => {
    const status = !state.services[p] ? 'aus' : state.running[p] ? 'aktiv' : 'wartet auf eine nutzbare Freigabe';
    return `${p.toUpperCase()} ${status}`;
  }).join(' · ');
  list('shares-list', Object.entries(state.shares).map(([name, entry]) =>
    row(name, [state.sources[entry.source], protocolSummary(entry)].filter(Boolean).join(' · '), 'Bearbeiten', () => selectShare(name))
  ), 'Keine Freigaben eingerichtet.');
  list('users-list', Object.entries(state.users).map(([name, entry]) =>
    row(name, protocolSummary(entry), 'Bearbeiten', () => selectUser(name))
  ), 'Keine Dateibenutzer eingerichtet.');
  const share = el('share-name');
  const user = el('user-name');
  if (reset) {
    selectShare(share.readOnly ? share.value : '');
    selectUser(user.readOnly ? user.value : '');
  } else {
    addOptions(el('share-source'), Object.entries(state.sources), el('share-source').value);
  }
}

function usbCard(title, details, actionLabel, action) {
  const item = row(title, details, actionLabel, action);
  item.className = 'usb-device-card';
  const header = document.createElement('header');
  header.className = 'usb-device-header';
  const icon = document.createElement('span');
  icon.className = 'nav-icon icon-storage';
  icon.setAttribute('aria-hidden', 'true');
  header.append(icon, ...item.children);
  item.append(header);
  return item;
}

function usbDiskRow(disk, previous, followUp, single, report) {
  const features = disk.features || {};
  const speed = Number(features.speedMbps);
  const link = speed > 0
    ? (speed >= 1000 ? `${number.format(speed / 1000)} Gbit/s` : `${number.format(speed)} Mbit/s`)
    : '';
  const item = usbCard(`${disk.path} · ${disk.model || 'USB-Datenträger'}`,
    [disk.serial, size(disk.size), link && `USB-Link ${link}`].filter(Boolean).join(' · '));
  const powerStates = { active: 'Aktiv', suspended: 'Im Energiesparzustand', suspending: 'Wechselt in Energiesparzustand',
    resuming: 'Wird aufgeweckt', unsupported: 'Nicht verfügbar', error: 'Fehler' };
  const lpmStates = { enabled: 'Aktiviert', disabled: 'Deaktiviert' };
  const delay = features.autosuspendDelayMs;
  const automatic = features.powerControl === 'auto' && delay != null && Number(delay) >= 0;
  const canConfigure = features.autosuspendSupported === '1' && delay != null &&
    ['auto', 'on'].includes(features.powerControl);
  const autosuspend = automatic ? `Automatisch nach ${number.format(Number(delay) / 1000)} s Leerlauf`
    : features.powerControl === 'on' || Number(delay) < 0 ? 'Aus'
    : features.powerControl === 'auto' ? 'Automatisch' : '';
  const driverSupport = { '1': 'Unterstützt', '0': 'Nicht unterstützt' };
  const details = [
    ['USB-Version laut Gerät', features.version?.replace(/(\.\d)0+$/, '$1')],
    ['Speichertransport', { uas: 'UAS', 'usb-storage': 'Bulk-Only (BOT)' }[features.driver] || features.driver],
    ['USB-Energiezustand', powerStates[features.powerStatus]],
    ['Autosuspend durch Speichertreiber', driverSupport[features.autosuspendSupported]],
    ['Autosuspend-Einstellung', canConfigure ? '' : autosuspend],
    ['USB-Link-Energiesparen L1', lpmStates[features.usb2Lpm]],
    ['USB-Link-Energiesparen U1', lpmStates[features.usb3U1]],
    ['USB-Link-Energiesparen U2', lpmStates[features.usb3U2]],
    ['Discard (TRIM/UNMAP)', features.discardMaxBytes == null ? '' :
      Number(features.discardMaxBytes) > 0 ? 'Verfügbar' : 'Nicht verfügbar'],
    ['Sektorgröße (logisch / physisch)', features.logicalBlockBytes && features.physicalBlockBytes
      ? `${features.logicalBlockBytes} / ${features.physicalBlockBytes} Byte` : '']
  ].filter(([, value]) => value);
  item.dataset.usbDisk = disk.id;
  const actions = el('usb-actions-template').content.firstElementChild.cloneNode(true);
  actions.open = Boolean(followUp) || (previous?.actionsOpen ?? single);
  configureUSBForm(actions.querySelector('form'), disk, followUp || previous, report);
  item.append(actions);
  if (!details.length && !canConfigure) return item;
  const panel = document.createElement('details');
  panel.className = 'usb-details';
  panel.open = Boolean(previous?.detailsOpen);
  const summary = document.createElement('summary');
  summary.textContent = 'USB-Details';
  const facts = document.createElement('dl');
  for (const [label, value] of details) {
    const fact = document.createElement('div');
    const term = document.createElement('dt');
    const definition = document.createElement('dd');
    term.textContent = label;
    definition.textContent = value;
    fact.append(term, definition);
    facts.append(fact);
  }
  panel.append(summary, facts);
  if (canConfigure) {
    const power = el('usb-power-template').content.firstElementChild.cloneNode(true);
    const { mode, delay: seconds } = power.elements;
    mode.value = automatic ? 'auto' : 'off';
    seconds.value = Number(delay) >= 0 ? Number(delay) / 1000 : 30;
    power.querySelector('p').hidden = features.autosuspendPersistent;
    const choosePowerMode = () => {
      seconds.disabled = mode.value === 'off';
      seconds.closest('label').hidden = seconds.disabled;
    };
    mode.addEventListener('change', choosePowerMode);
    choosePowerMode();
    power.addEventListener('submit', (event) => {
      event.preventDefault();
      storageAction(event.submitter, '/api/usb', { action: 'autosuspend', disk: disk.id, path: disk.path,
        delayMs: seconds.disabled ? null : Math.round(seconds.valueAsNumber * 1000) });
    });
    panel.append(power);
  }
  item.append(panel);
  return item;
}

function renderUSB(state, followUp) {
  const previous = new Map([...el('usb-disks').querySelectorAll('[data-usb-disk]')].map((item) => {
    const actions = item.querySelector('.usb-actions');
    const fields = actions.querySelector('form').elements;
    return [item.dataset.usbDisk, {
      path: fields.path.value, action: fields.action.value,
      actionsOpen: actions.open, detailsOpen: item.querySelector('.usb-details')?.open
    }];
  }));
  usbState = state;
  list('usb-disks', state.disks.map((disk) => usbDiskRow(disk, previous.get(disk.id),
    followUp?.disk === disk.id ? followUp : null, state.disks.length === 1,
    state.ntfsReport?.disk === disk.id ? state.ntfsReport : null)), 'Keine USB-Datenträger erkannt.');
  list('usb-volumes', state.volumes.map((volume) => {
    const details = [usbFilesystemLabels[volume.filesystem] || volume.filesystem, volume.encrypted ? 'LUKS' : '',
      volume.mounted ? 'eingebunden' : 'ausgehängt', volume.autoMount ? 'Einbinden automatisch' : 'Einbinden manuell'];
    if (volume.mounted) {
      details.push(volume.readOnly ? 'Nur Lesen' : 'Lesen und schreiben');
    }
    const item = usbCard(volume.label, details.filter(Boolean).join(' · '), 'Auswerfen',
      volume.mounted ? (button) => storageAction(button, '/api/usb', { action: 'detach', volume: volume.id }) : null);
    const actions = document.createElement('div');
    actions.className = 'usb-volume-actions';
    const header = item.firstElementChild;
    const eject = header.querySelector('button');
    if (eject) actions.append(eject);
    if (volume.autoMount || volume.mounted) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'secondary';
      button.textContent = volume.autoMount ? 'Automatik ausschalten' : 'Automatik einschalten';
      button.addEventListener('click', () => storageAction(button, '/api/usb', {
        action: 'automount', volume: volume.id, enabled: !volume.autoMount
      }));
      actions.append(button);
    }
    if (!volume.mounted) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'secondary';
      button.textContent = 'Registrierung entfernen';
      button.addEventListener('click', () => {
        const shares = volume.shares ?? [];
        const affected = shares.length ? `\n\nDiese Freigaben samt Zugriffsrechten ebenfalls entfernen? ${shares.join(', ')}` : '';
        if (window.confirm(`Registrierung für „${volume.label}“ (${volume.id}) entfernen? Dateien bleiben erhalten.${affected}`)) {
          storageAction(button, '/api/usb', { action: 'unregister', volume: volume.id, shares });
        }
      });
      actions.append(button);
    }
    header.append(actions);
    return item;
  }), 'Keine USB-Volumes registriert.');
  document.dispatchEvent(new Event('pelican:usb'));
}

function openUSBMaintenance(disk, path, action) {
  const found = usbState?.disks.some((entry) => entry.id === disk &&
    (entry.path === path || entry.children?.some((part) => part.path === path)));
  if (!found) {
    message('Das USB-Volume ist nicht mehr verfügbar. Aktualisiere den Speicherzustand.', true);
    return;
  }
  renderUSB(usbState, { disk, path, action });
  window.addEventListener('hashchange', () => {
    const target = [...el('usb-disks').children].find((item) => item.dataset.usbDisk === disk);
    target?.scrollIntoView({ block: 'start' });
    target?.querySelector('.usb-actions summary')?.focus({ preventScroll: true });
  }, { once: true });
  location.hash = 'usb';
}

function configureUSBForm(form, disk, selection, report) {
  const { path, action, filesystem, keyMode, key, newKey, repeat, confirm, write, autoMount } = form.elements;
  const submit = form.querySelector('button[type=submit]');
  const reportPanel = form.querySelector('.usb-report');
  if (report) {
    reportPanel.querySelector('pre').textContent = report.output;
    reportPanel.open = true;
  }
  const choices = [...(disk.children || []).filter((entry) => entry.type === 'part'), disk];
  addOptions(path, choices.map((entry) => {
    const fs = usbFilesystemLabels[entry.fstype] || entry.fstype ||
      (entry === disk ? 'Gesamtes Laufwerk' : 'ohne Dateisystem');
    return [entry.path, `${entry.path} · ${fs} · ${size(entry.size)}`];
  }), selection?.path);

  for (const hint of form.querySelectorAll('[data-control]')) {
    const control = form.elements.namedItem(hint.dataset.control);
    control.id = `usb-${control.name}-${disk.id}`;
    hint.id = `${control.id}-help`;
    hint.previousElementSibling.htmlFor = control.id;
    control.setAttribute('aria-describedby', hint.id);
    prepareHelp(hint);
  }

  const device = () => choices.find((entry) => entry.path === path.value);
  const chooseKey = () => {
    const existing = action.value === 'attach' && device().fstype === 'crypto_LUKS';
    const additional = action.value === 'add-key';
    const format = action.value === 'format';
    const passphrase = (existing || additional || format) && keyMode.value === 'passphrase';
    key.closest('label').hidden = !(key.required = passphrase);
    key.minLength = format ? 12 : 1;
    newKey.closest('label').hidden = !(newKey.required = additional);
    repeat.closest('label').hidden = !(repeat.required = additional || (format && passphrase));
    autoMount.disabled = action.value !== 'attach' || (existing && keyMode.value !== 'smb');
    autoMount.closest('label').hidden = autoMount.disabled;
  };

  function chooseAction() {
    const selected = device();
    const format = action.value === 'format';
    const partition = action.value === 'partition';
    const repair = action.value === 'ntfs-repair';
    const mounted = repair && ((selected.mountpoints || []).some(Boolean) || selected.children?.length);
    const encrypted = selected.fstype === 'crypto_LUKS';
    const keys = [['passphrase', 'Eigene LUKS-Passphrase'], ['smb', 'Vorhandener SATA-1-Schlüssel vom SMB-Schlüsselserver']];
    if (format) keys.unshift(['none', 'Unverschlüsselt']);
    addOptions(keyMode, keys, 'passphrase');
    form.querySelector('.usb-key-mode').hidden = !(format || action.value === 'add-key' ||
      (action.value === 'attach' && encrypted));
    filesystem.closest('label').hidden = !format;
    confirm.required = partition || format || (repair && !mounted);
    confirm.closest('label').hidden = !confirm.required;
    confirm.value = '';
    const warning = form.querySelector('.usb-confirmation');
    warning.hidden = !confirm.required && !mounted;
    let warningText = `Alle Daten auf ${selected.path} gehen verloren.`;
    if (partition) warningText = `Alle Partitionen und Daten auf ${selected.path} gehen verloren.`;
    if (repair) warningText = mounted
      ? 'Wirf das Volume vor der Reparatur unter „Registrierte USB-Volumes“ aus.'
      : `Die Reparatur ändert NTFS-Metadaten auf ${selected.path} und kann die Prüfmarkierung löschen. Sichere wichtige Daten vorher.`;
    warning.querySelector('p').textContent = warningText;
    reportPanel.hidden = report?.path !== selected.path || !report.output;
    const writeLabel = write.closest('label');
    writeLabel.hidden = action.value !== 'attach';
    write.checked = action.value === 'attach';
    const registered = usbState.volumes.find((volume) => volume.id === selected.uuid?.toLowerCase());
    autoMount.checked = Boolean(registered?.autoMount);
    submit.textContent = usbActionLabels[action.value];
    submit.disabled = Boolean(mounted);
    for (const field of [key, newKey, repeat]) field.value = '';
    chooseKey();
  }

  function chooseDevice(preferred) {
    const selected = device();
    const options = [];
    if (selected !== disk || choices.length === 1) {
      if (usbMountableFilesystems.includes(selected.fstype)) options.push('attach');
      if (selected.fstype === 'ntfs') options.push('ntfs-check', 'ntfs-repair');
      if (selected === disk) options.push('partition');
      options.push('format');
      if (selected.fstype === 'crypto_LUKS') options.push('add-key');
    } else {
      options.push('partition');
    }
    addOptions(action, options.map((name) => [name, usbActionLabels[name]]), preferred);
    chooseAction();
  }

  path.addEventListener('change', () => chooseDevice());
  action.addEventListener('change', chooseAction);
  keyMode.addEventListener('change', chooseKey);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (storagePending) return;
    if (repeat.required && (action.value === 'add-key' ? newKey.value : key.value) !== repeat.value) {
      message('Die neuen LUKS-Passphrasen stimmen nicht überein.', true);
      return;
    }
    await storageAction(event.submitter, '/api/usb', {
      action: action.value, disk: disk.id, path: path.value, filesystem: filesystem.value,
      keyMode: keyMode.value, key: key.value, newKey: newKey.value, confirm: confirm.value, write: write.checked,
      autoMount: autoMount.disabled ? undefined : autoMount.checked
    });
    for (const field of [key, newKey, repeat]) field.value = '';
  });
  const retainedAction = path.value === selection?.path ? selection.action : undefined;
  chooseDevice(retainedAction);
}

async function refreshUSB() {
  if (storagePending) return;
  const previous = usbState;
  try {
    const [access, usb] = await Promise.all([request('/api/access'), request('/api/usb')]);
    if (storagePending || usbState !== previous) return;
    renderAccess(access, !accessState);
    renderUSB(usb);
  } catch (error) {
    message(error.message, true);
  }
}

function renderUSBChange(state, body) {
  const report = state.ntfsReport;
  if (report) {
    const repaired = body.action === 'ntfs-repair';
    renderUSB(state, { disk: body.disk, path: body.path, action: repaired && report.ok ? 'attach' : body.action });
    const dirty = report.dirty === null ? '' : report.dirty
      ? ' Die NTFS-Prüfmarkierung ist gesetzt.' : ' Die NTFS-Prüfmarkierung ist nicht gesetzt.';
    if (repaired) return report.ok
      ? `NTFS-Reparatur auf ${body.path} abgeschlossen. Du kannst den Schreibzugriff beim Einbinden erneut wählen.`
      : `Die NTFS-Reparatur auf ${body.path} konnte nicht bestätigt werden.${dirty} Siehe NTFS-Prüfbericht.`;
    const summary = report.ok ? 'NTFS-Kurzprüfung abgeschlossen.' : 'Die NTFS-Kurzprüfung meldet Fehler.';
    return `${summary}${dirty}`;
  }
  const disk = state.disks.find((entry) => entry.id === body.disk);
  const parts = disk?.children?.filter((part) => part.type === 'part') || [];
  if (body.action === 'partition') {
    if (parts.length !== 1) {
      renderUSB(state);
      throw new Error('Die neue Partition konnte in der Geräteliste nicht bestätigt werden. Wähle „USB neu erkennen“.');
    }
    const [part] = parts;
    renderUSB(state, { disk: disk.id, path: part.path, action: 'format' });
    return `Partition ${part.path} angelegt. Wähle ein Dateisystem zum Formatieren.`;
  }
  if (body.action === 'format') {
    const device = body.path === disk?.path ? disk : parts.find((part) => part.path === body.path);
    const expected = body.keyMode === 'none' ? body.filesystem : 'crypto_LUKS';
    renderUSB(state, { disk: body.disk, path: body.path, action: 'attach' });
    if (device?.fstype !== expected) {
      throw new Error('Das neue Dateisystem oder der LUKS-Container ist noch nicht sichtbar. Wähle „USB neu erkennen“.');
    }
    return `${body.path} wurde formatiert. Das Volume kann jetzt eingebunden werden.`;
  }
  renderUSB(state);
  if (body.action === 'automount') {
    return body.enabled ? 'Automatisches Einbinden aktiviert.' : 'Automatisches Einbinden deaktiviert.';
  }
  return usbActionMessages[body.action];
}

async function storageAction(button, path, body) {
  if (storagePending) return;
  storagePending = true;
  button.disabled = true;
  message('Wird ausgeführt …');
  try {
    const result = await request(path, body);
    if (path === '/api/access') {
      if (body.section !== 'services') {
        el(`${body.section}-name`).readOnly = true;
        el(`${body.section}-name`).value = body.name;
      }
      renderAccess(result, body.section !== 'services');
      message('Änderung übernommen.');
    } else {
      const summary = renderUSBChange(result, body);
      if (['attach', 'detach', 'unregister'].includes(body.action)) {
        renderAccess(await request('/api/access'));
      }
      message(summary, result.ntfsReport?.ok === false);
    }
  } catch (error) {
    message(error.message, true);
  } finally {
    storagePending = false;
    button.disabled = false;
    if (path === '/api/access' && body.section === 'user') {
      el('user-password').value = '';
    }
  }
}

for (const protocol of protocols) {
  el(`service-${protocol}`).addEventListener('change', updateProtocolOptions);
}
el('share-name').addEventListener('input', ({ target }) => target.setCustomValidity(''));
el('share-name').addEventListener('invalid', ({ target }) => {
  if (target.validity.patternMismatch) {
    target.setCustomValidity('Der Name muss mit einem Buchstaben beginnen und 2–24 Zeichen lang sein. Erlaubt sind A–Z, a–z, Ziffern, Bindestriche und Unterstriche.');
  }
});

for (const section of ['services', 'share', 'user']) {
  el(`${section}-form`).addEventListener('submit', (event) => {
    event.preventDefault();
    if (!accessState) return;
    const data = { section };
    if (section === 'services') Object.assign(data, readProtocols('service'));
    if (section === 'share') {
      const name = el('share-name');
      data.name = name.value.toLowerCase();
      if (!name.readOnly && Object.hasOwn(accessState.shares, data.name)) {
        name.setCustomValidity('Eine Freigabe mit diesem Namen existiert bereits.');
        name.reportValidity();
        return;
      }
      data.source = el('share-source').value;
      Object.assign(data, readProtocols('share', accessState.shares[data.name]));
    }
    if (section === 'user') {
      data.name = el('user-name').value;
      Object.assign(data, readProtocols('user', accessState.users[data.name]));
      if (!el('user-key').disabled) data.key = el('user-key').value;
      if (!el('user-password').disabled) data.password = el('user-password').value;
      data.rights = Object.fromEntries([...el('rights-fields').querySelectorAll('select')]
        .map((select) => [select.dataset.share, select.value]));
    }
    storageAction(event.submitter, '/api/access', data);
  });
}
el('new-share').addEventListener('click', () => { if (accessState) selectShare(); });
el('new-user').addEventListener('click', () => { if (accessState) selectUser(); });
el('scan-usb').addEventListener('click', refreshUSB);

refreshUSB();
