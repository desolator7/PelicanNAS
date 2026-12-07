'use strict';

(() => {
  const root = document.getElementById('storage-health-tools');
  if (!root) return;
  const usbRoot = document.getElementById('storage-usb-volumes');
  const scrubLabels = { unmounted: 'ausgehängt', unavailable: 'nicht verfügbar', unknown: 'unbekannt',
    ready: 'bereit', finished: 'abgeschlossen', running: 'läuft', aborted: 'abgebrochen',
    canceled: 'abgebrochen', failed: 'fehlgeschlagen', never: 'noch kein Lauf' };
  let usbScrubRunning = false;
  let refreshing = false;
  const text = (tag, value, className = '') => {
    const node = document.createElement(tag);
    node.textContent = value;
    if (className) node.className = className;
    return node;
  };

  function ensure() {
    if (root.dataset.ready) return;
    root.dataset.ready = '1';
    const header = document.createElement('div');
    header.className = 'card-head';
    header.append(text('h3', 'Messwerte und Prüfplan'));
    const refresh = document.createElement('button');
    refresh.id = 'storage-health-refresh';
    refresh.className = 'secondary';
    refresh.type = 'button';
    refresh.textContent = 'Status aktualisieren';
    refresh.addEventListener('click', refreshData);
    header.append(refresh);
    root.append(header);
    const warning = document.createElement('ul');
    warning.id = 'storage-warnings';
    warning.className = 'manage-list';
    root.append(warning);
    const smart = document.createElement('div');
    smart.id = 'smart-history';
    smart.className = 'two-column-grid';
    root.append(smart);

    const form = document.createElement('form');
    form.id = 'scrub-settings';
    form.className = 'stack-form';
    const enabled = document.createElement('label');
    enabled.className = 'switch';
    const toggle = document.createElement('input');
    toggle.id = 'storage-health-scrub-enabled';
    toggle.type = 'checkbox';
    enabled.append(toggle, text('span', 'Btrfs-Scrub für SATA aktiv'));
    const scrubToggle = document.createElement('div');
    scrubToggle.className = 'label-line';
    scrubToggle.append(enabled, createHelp('Btrfs-Scrub', 'Btrfs-Scrub liest die Daten und prüft ihre Prüfsummen. Die Prüfung läuft im Lesemodus und repariert keine Fehler.'));
    form.append(scrubToggle);
    const day = document.createElement('label');
    day.append(text('span', 'Wochentag'));
    const daySelect = document.createElement('select');
    daySelect.id = 'storage-health-scrub-day';
    ['Montag', 'Dienstag', 'Mittwoch', 'Donnerstag', 'Freitag', 'Samstag', 'Sonntag'].forEach((label, index) => daySelect.add(new Option(label, index)));
    day.append(daySelect);
    form.append(day);
    const time = document.createElement('label');
    time.append(text('span', 'Uhrzeit'));
    const timeInput = document.createElement('input');
    timeInput.id = 'storage-health-scrub-time';
    timeInput.type = 'time';
    time.append(timeInput);
    form.append(time);
    const save = document.createElement('button');
    save.id = 'storage-health-scrub-save';
    save.type = 'submit';
    save.textContent = 'Zeitplan speichern';
    form.append(save);
    form.addEventListener('submit', saveSettings);
    root.append(form);

    const actions = document.createElement('div');
    actions.className = 'inline-form';
    for (const role of ['data', 'replica']) {
      const button = document.createElement('button');
      button.id = `scrub-${role}`;
      button.type = 'button';
      button.className = 'secondary';
      button.textContent = `Scrub auf ${role === 'data' ? 'SATA 1' : 'SATA 2'} starten`;
      button.addEventListener('click', () => startScrub(role, button));
      actions.append(button);
    }
    root.append(actions);
  }

  function showHistory(card, samples, detail) {
    if (!samples.length) return;
    const history = document.createElement('details');
    history.append(text('summary', 'Letzte Messungen'));
    const list = document.createElement('ul');
    list.className = 'manage-list';
    for (const sample of samples.slice(-12).reverse()) {
      const item = document.createElement('li');
      item.append(text('span', date(sample.checked)), text('small', detail(sample)));
      list.append(item);
    }
    history.append(list);
    card.append(history);
  }

  function usbButton(label, callback, disabled = false) {
    const button = text('button', label, 'secondary');
    button.type = 'button';
    button.disabled = disabled;
    button.addEventListener('click', () => callback(button));
    return button;
  }

  function renderUSBHealth(volumes, error) {
    usbScrubRunning = volumes.some((volume) => volume.scrub?.state === 'running');
    usbRoot.replaceChildren();
    for (const volume of volumes) {
      const card = text('article', '', 'card storage-usb-card');
      const header = text('header', '', 'storage-usb-head');
      header.append(createIcon('usb'), text('h3', volume.label));
      card.append(header);
      const format = { btrfs: 'Btrfs', ext4: 'ext4', exfat: 'exFAT', ntfs: 'NTFS',
        crypto_LUKS: 'LUKS' }[volume.filesystem];
      const state = volume.mounted ? (volume.readOnly ? 'Schreibgeschützt' : 'Lesen und schreiben')
        : volume.connected ? 'Nicht eingebunden' : 'Nicht angeschlossen';
      card.append(text('p', [volume.path, format, volume.encrypted && format !== 'LUKS' ? 'LUKS' : '', state]
        .filter(Boolean).join(' · ')));
      card.append(text('p', `S/N: ${volume.serial || '–'} · Label: ${volume.filesystemLabel || '–'}`));
      if (volume.mounted) card.append(text('p', `${size(volume.available)} frei von ${size(volume.total)}`));
      if (volume.filesystem === 'btrfs') {
        const scrub = volume.scrub;
        const status = scrubLabels[scrub?.state || 'unmounted'] || scrubLabels.unknown;
        const errors = scrub?.errors ? ` (${scrub.errors} Fehler)` : '';
        card.append(text('p', `Btrfs-Scrub: ${status}${errors}`, errors ? 'error' : ''));
        if (volume.mounted && scrub?.state !== 'unavailable') {
          card.append(usbButton('Scrub starten', (button) => startScrub(volume.id, button, true),
            scrub?.state === 'running'));
        }
      }
      if (volume.ntfs) {
        const { disk, path, check, repair } = volume.ntfs;
        const actions = text('div', '', 'inline-form');
        actions.append(
          usbButton('NTFS-Kurzprüfung', () => openUSBMaintenance(disk, path, 'ntfs-check'), !check),
          usbButton('NTFS reparieren', () => openUSBMaintenance(disk, path, 'ntfs-repair'), !repair)
        );
        if (!check) card.append(text('p', 'Zur Kurzprüfung auswerfen oder schreibgeschützt einbinden.'));
        else if (!repair) card.append(text('p', 'Zur Reparatur auswerfen.'));
        card.append(actions);
      }
      usbRoot.append(card);
    }
    if (!volumes.length) usbRoot.append(text('p', error || 'Keine USB-Volumes erkannt.'));
  }

  function render(value) {
    ensure();
    renderUSBHealth(value.usb || [], value.usbError);
    const warning = document.getElementById('storage-warnings');
    warning.replaceChildren();
    (value.warnings || []).forEach((entry) => warning.append(text('li', entry.text, entry.level === 'critical' ? 'warn' : '')));
    if (!warning.childElementCount) warning.append(text('li', 'Keine Auffälligkeiten erkannt.'));
    const smart = document.getElementById('smart-history');
    smart.replaceChildren();
    for (const [role, entries] of Object.entries(value.smart || {})) {
      if (role === 'emmc') continue;
      const card = document.createElement('article');
      card.className = 'card';
      card.append(text('h3', role === 'data' ? 'SMART-Verlauf für SATA 1' : 'SMART-Verlauf für SATA 2'));
      const latest = entries[entries.length - 1];
      card.append(text('p', !latest ? 'Noch keine SMART-Messung.' : latest.query === 'standby' ? 'Letzte Abfrage: Platte war im Standby.' : latest.passed === true ? 'Letzte Abfrage: bestanden.' : latest.passed === false ? 'Letzte Abfrage: Fehler gemeldet.' : 'Letzte Abfrage nicht vollständig möglich.'));
      if (latest?.checked) card.append(text('small', date(latest.checked)));
      const scrub = value.scrub?.[role];
      card.append(text('p', `Btrfs-Scrub: ${scrubLabels[scrub?.state] || 'noch kein Ergebnis'}${scrub?.errors ? ` (${scrub.errors} Fehler)` : ''}`));
      showHistory(card, entries, (sample) => {
        if (sample.query === 'standby') return 'Standby';
        if (sample.query !== 'ok') return 'Ohne SMART-Werte';
        return [sample.temp == null ? '' : `${sample.temp} °C`,
          sample.pending == null ? '' : `${sample.pending} ausstehend`,
          sample.uncorrectable == null ? '' : `${sample.uncorrectable} nicht korrigierbar`].filter(Boolean).join(', ');
      });
      smart.append(card);
    }
    const emmc = value.emmc;
    if (emmc) {
      const card = document.createElement('article');
      card.className = 'card';
      card.append(text('h3', 'eMMC-Verlauf'));
      card.append(text('p', `${Math.round(emmc.available / 1024 / 1024)} MiB frei von ${Math.round(emmc.total / 1024 / 1024)} MiB.`));
      const samples = value.smart?.emmc || [];
      card.append(text('small', `${samples.length} von 90 Messpunkten gespeichert`));
      if (emmc.life && Object.keys(emmc.life).length) card.append(text('p', `Lebensdauer-Schätzung: ${emmc.life.life_time || 'nicht verfügbar'}`));
      showHistory(card, samples, (sample) => `${size(sample.free?.available)} frei`);
      smart.append(card);
    }
    const settings = value.settings || {};
    document.getElementById('storage-health-scrub-enabled').checked = Boolean(settings.scrubEnabled);
    document.getElementById('storage-health-scrub-day').value = settings.scrubDay ?? 6;
    document.getElementById('storage-health-scrub-time').value = settings.scrubTime || '04:00';
  }

  async function refreshData() {
    if (refreshing) return;
    refreshing = true;
    try { render(await request('/api/storage-health')); }
    catch (error) {
      if (usbRoot.children.length === 1 && usbRoot.firstElementChild.tagName === 'P') {
        usbRoot.firstElementChild.textContent = error.message;
      }
      if (typeof window.message === 'function') window.message(error.message, true);
    }
    finally { refreshing = false; }
  }

  async function startScrub(target, button, usb = false) {
    button.disabled = true;
    try {
      const state = await request('/api/storage-health', usb ? { action: 'usb-scrub', volume: target }
        : { action: 'scrub', target });
      if (usb) usbScrubRunning = true;
      message(state.alreadyRunning ? 'Scrub läuft bereits.' : 'Scrub eingereiht.');
      await refreshData();
    }
    catch (error) { if (typeof window.message === 'function') window.message(error.message, true); }
    finally { button.disabled = false; }
  }

  async function saveSettings(event) {
    event.preventDefault();
    const button = document.getElementById('storage-health-scrub-save');
    button.disabled = true;
    try {
      const state = await request('/api/storage-health', {
        action: 'settings',
        scrubEnabled: document.getElementById('storage-health-scrub-enabled').checked,
        scrubDay: Number(document.getElementById('storage-health-scrub-day').value),
        scrubTime: document.getElementById('storage-health-scrub-time').value,
      });
      render(state);
      message('Scrub-Zeitplan gespeichert.');
    } catch (error) { if (typeof window.message === 'function') window.message(error.message, true); }
    finally { button.disabled = false; }
  }

  ensure();
  refreshData();
  window.addEventListener('hashchange', () => { if (!el('storage').hidden) refreshData(); });
  el('refresh').addEventListener('click', () => { if (!el('storage').hidden) refreshData(); });
  window.setInterval(() => {
    if (usbScrubRunning && !document.hidden && !el('storage').hidden) refreshData();
  }, 10000);
})();
