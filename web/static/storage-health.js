'use strict';

(() => {
  const root = document.getElementById('storage-health-tools');
  if (!root) return;
  const usbRoot = document.getElementById('storage-usb-volumes');
  const scrubLabels = { unmounted: 'ausgehängt', unavailable: 'nicht verfügbar', unknown: 'unbekannt',
    ready: 'bereit', finished: 'abgeschlossen', running: 'läuft', aborted: 'abgebrochen',
    canceled: 'abgebrochen', failed: 'fehlgeschlagen', never: 'noch kein Lauf' };
  const smartSources = { manual: 'Manuell', periodic: 'Tägliche Abfrage',
    replication: 'Replikation', scrub: 'Btrfs-Scrub' };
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

  function emmcFreeTrend(emmc, samples, checked) {
    const day = 24 * 60 * 60 * 1000;
    const period = 30 * day;
    const current = Date.parse(checked);
    let baseline;
    for (const sample of samples) {
      const age = current - Date.parse(sample?.checked);
      if (!(age >= day && age <= period + day) || !Number.isFinite(sample?.free?.available)
          || sample.free.total !== emmc.total) continue;
      if (!baseline || Math.abs(age - period) < Math.abs(baseline.age - period)) {
        baseline = { age, available: sample.free.available };
      }
    }
    if (!baseline) return 'Für den Vergleich fehlen ältere Messungen zur aktuellen Partitionsgröße.';

    const days = Math.round(baseline.age / day);
    const span = days === 1 ? 'einem Tag' : `${days} Tagen`;
    const difference = (emmc.available - baseline.available) / 1024 ** 2;
    const magnitude = Math.round(Math.abs(difference));
    const change = magnitude === 0 ? 'unverändert viel Platz frei'
      : `${number.format(magnitude)} MiB ${difference > 0 ? 'mehr' : 'weniger'} frei`;
    return `Seit der Messung vor ${span} ${change}.`;
  }

  function emmcWear(value) {
    const lifeRange = (code) => {
      if (!/^0x0[1-9ab]$/i.test(code)) return '';
      const level = Number(code);
      return level === 11 ? 'über 100 %' : `${(level - 1) * 10}–${level * 10} %`;
    };
    const [typeA, typeB] = (value || '').trim().split(/\s+/, 2).map(lifeRange);
    if (!typeA && !typeB) return 'Geschätzter Verschleiß nicht verfügbar.';
    if (typeA === typeB) return `Geschätzter Verschleiß ${typeA}.`;
    const types = [typeA && `Typ A ${typeA}`, typeB && `Typ B ${typeB}`].filter(Boolean);
    return `Geschätzter Verschleiß (${types.join(', ')}).`;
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
      const format = { btrfs: 'Btrfs', ext4: 'ext4', vfat: 'FAT (VFAT)', exfat: 'exFAT', ntfs: 'NTFS',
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
    for (const [role, label] of [['data', 'SATA 1'], ['replica', 'SATA 2']]) {
      const measurements = (value.smart?.[role] || []).filter((entry) => entry.query === 'ok');
      const card = document.createElement('article');
      card.className = 'card';
      card.append(text('h3', `SMART-Verlauf für ${label}`));
      const latest = measurements.at(-1);
      card.append(text('p', !latest ? 'Noch keine SMART-Messung.' : latest.passed
        ? 'Letzte Messung bestanden.' : 'Letzte Messung meldet einen Fehler.'));
      if (latest?.checked) card.append(text('small', date(latest.checked)));
      const scrub = value.scrub?.[role];
      card.append(text('p', `Btrfs-Scrub: ${scrubLabels[scrub?.state] || 'noch kein Ergebnis'}${scrub?.errors ? ` (${scrub.errors} Fehler)` : ''}`));
      showHistory(card, measurements, (sample) => {
        return [smartSources[sample.source], sample.passed ? 'Bestanden' : 'Fehler gemeldet',
          sample.temp == null ? '' : `${sample.temp} °C`,
          sample.reallocated == null ? '' : `${sample.reallocated} neu zugewiesen`,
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
      card.append(text('p', emmcFreeTrend(emmc, samples, value.checked)));
      card.append(text('p', emmcWear(emmc.life?.life_time)));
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

  async function checkSmart() {
    const button = el('health');
    button.disabled = true;
    message('SMART-Werte werden erfasst …');
    try {
      const samples = await request('/api/health/refresh', {});
      await Promise.all([refresh(), refreshData()]);
      const failed = [samples.data?.query !== 'ok' && 'SATA 1', samples.replica?.query !== 'ok' && 'SATA 2']
        .filter(Boolean);
      if (failed.length) message(`SMART-Werte für ${failed.join(' und ')} konnten nicht gelesen werden.`, true);
      else message('SMART-Werte für beide SATA-Platten gespeichert.');
    } catch (error) {
      message(error.message, true);
    } finally {
      button.disabled = false;
    }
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
  el('health').addEventListener('click', checkSmart);
  window.addEventListener('hashchange', () => { if (!el('storage').hidden) refreshData(); });
  el('refresh').addEventListener('click', () => { if (!el('storage').hidden) refreshData(); });
  window.setInterval(() => {
    if (usbScrubRunning && !document.hidden && !el('storage').hidden) refreshData();
  }, 10000);
})();
