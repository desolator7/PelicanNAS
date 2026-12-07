'use strict';

const el = (id) => document.getElementById(id);
const number = new Intl.NumberFormat('de-DE', { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat('de-DE', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Europe/Berlin' });
let formDirty = false;
let loading = false;
let actionPending = false;
let replicationRunning = false;
let powerPending = false;
let sessionExpired = false;

const displayNumber = (value) => value == null ? '–' : number.format(value);
const date = (value) => value ? clock.format(new Date(value)) : '–';
const size = (value) => {
  if (!Number.isFinite(value)) return '–';
  if (value >= 1024 ** 4) return `${number.format(value / 1024 ** 4)} TiB`;
  if (value >= 1024 ** 3) return `${number.format(value / 1024 ** 3)} GiB`;
  return `${number.format(value / 1024 ** 2)} MiB`;
};

function usage(target, label, total, available) {
  target.value = total ? (total - available) * 100 / total : 0;
  label.textContent = total ? `${size(available)} frei / ${size(total)}` : '–';
}

function duration(seconds) {
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor(seconds / 3600) % 24;
  const minutes = Math.floor(seconds / 60) % 60;
  return `${days ? `${days} d ` : ''}${hours ? `${hours} h ` : ''}${minutes} min`;
}

function message(text, error = false) {
  el('message').textContent = text;
  el('message').classList.toggle('error', error);
}

async function request(path, body) {
  const options = { cache: 'no-store', headers: { 'X-Pelican-Session': '1' } };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers['Content-Type'] = 'application/json';
    options.headers['X-Pelican-Request'] = '1';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 401 && !sessionExpired) {
    sessionExpired = true;
    location.replace('/login');
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Anfrage fehlgeschlagen.');
  return result;
}

const smartLabels = new Map([
  [197, 'Ausstehende Sektoren'],
  [198, 'Nicht korrigierbare Sektoren'],
  [5, 'Neu zugewiesene Sektoren'],
  [196, 'Sektorneuzuweisungen'],
  [187, 'Gemeldete nicht korrigierbare Fehler'],
  [184, 'Ende-zu-Ende-Datenfehler'],
  [199, 'SATA-Übertragungsfehler (CRC)'],
  [10, 'Wiederholte Anlaufversuche'],
  [188, 'Zeitüberschreitungen'],
  [194, 'Temperatur'],
  [1, 'Lesefehlerrate'],
  [7, 'Suchfehlerrate'],
  [200, 'Schreibfehlerrate'],
  [3, 'Anlaufzeit'],
  [9, 'Betriebsstunden'],
  [4, 'Start-/Stopp-Zyklen'],
  [12, 'Einschaltvorgänge'],
  [193, 'Parkzyklen der Schreib-/Leseköpfe'],
  [192, 'Kopfparkvorgänge bei Stromverlust'],
  [11, 'Kalibrierungswiederholungen'],
]);
const smartPriority = new Map([...smartLabels.keys()].map((id, rank) => [id, rank]));
const smartErrorCounters = new Set([197, 198, 5, 196, 187, 184, 199, 10, 188]);

function smartWarning(attribute) {
  if (attribute.when_failed === 'now') return 0;
  if (attribute.when_failed === 'past') return 1;
  if (smartErrorCounters.has(attribute.id) && attribute.raw?.value > 0) return 2;
  return 3;
}

function smartAttribute(attribute) {
  const item = document.createElement('li');
  const label = document.createElement('strong');
  label.textContent = smartLabels.get(attribute.id) ?? (attribute.name?.replaceAll('_', ' ') || 'Herstellerattribut');
  const meta = document.createElement('small');
  meta.textContent = `ID ${attribute.id}`;
  if (attribute.name && smartLabels.has(attribute.id)) meta.textContent += ` (${attribute.name})`;
  item.append(label, meta);

  const warning = smartWarning(attribute);
  if (warning < 3) {
    const indicator = document.createElement('p');
    indicator.className = warning === 0 ? 'smart-alert critical' : 'smart-alert';
    indicator.textContent = ['Grenzwert erreicht', 'Grenzwert früher erreicht', 'Fehler gezählt'][warning];
    item.append(indicator);
  }

  const values = document.createElement('dl');
  for (const [heading, value] of [
    ['Rohwert', attribute.raw?.string ?? attribute.raw?.value],
    ['Normwert', attribute.value],
    ['Tiefstwert', attribute.worst],
    ['Grenzwert', attribute.thresh],
  ]) {
    const pair = document.createElement('div');
    const term = document.createElement('dt');
    const result = document.createElement('dd');
    term.textContent = heading;
    result.textContent = value ?? '–';
    pair.append(term, result);
    values.append(pair);
  }
  item.append(values);
  return item;
}

function renderSmartDetails(field, report, sleeping) {
  const attributes = report?.attributes ?? [];
  field('smart-summary').textContent = attributes.length ? `SMART-Attribute (${attributes.length})` : 'SMART-Attribute';
  const note = field('smart-note');
  const standby = sleeping ? 'Platte im Standby. ' : '';
  note.textContent = standby + (attributes.length
    ? `Messung vom ${date(report.checked)}. Auffällige Werte stehen zuerst.`
    : 'Noch keine SMART-Attribute gespeichert. Wähle bei aktiver Platte „SMART prüfen“.');

  const list = field('smart-attributes');
  const sample = JSON.stringify(attributes);
  if (list.dataset.sample === sample) return;
  list.dataset.sample = sample;
  const sorted = [...attributes].sort((a, b) => smartWarning(a) - smartWarning(b)
    || (smartPriority.get(a.id) ?? smartPriority.size) - (smartPriority.get(b.id) ?? smartPriority.size)
    || a.id - b.id);
  list.replaceChildren(...sorted.map(smartAttribute));
}

function renderDisk(card, disk) {
  card.dataset.role = disk.role;
  const field = (name) => card.querySelector(`[data-field="${name}"]`);
  field('name').textContent = disk.name;
  const mode = { 'active/idle': 'Aktiv', standby: 'Standby', sleeping: 'Standby' }[disk.mode] || 'Unbekannt';
  field('mode').textContent = disk.mounted ? mode : 'Ausgehängt';
  field('mode').classList.toggle('rest', mode === 'Standby');
  field('mode').classList.toggle('warn', !disk.mounted);
  field('mount').textContent = disk.mount;
  usage(card.querySelector('meter'), field('space'), disk.space?.total, disk.space?.available);
  const smart = disk.smart;
  if (smart) {
    field('health').textContent = smart.query === 'standby' ? 'Platte im Standby' :
      (smart.passed === true ? 'Bestanden' : smart.passed === false ? 'Fehler gemeldet' : 'Messung fehlgeschlagen');
    field('temp').textContent = smart.temp == null ? '–' : `${number.format(smart.temp)} °C`;
    field('pending').textContent = displayNumber(smart.pending);
    field('uncorrectable').textContent = displayNumber(smart.uncorrectable);
    field('checked').textContent = smart.checked ? `Letzte SMART-Messung ${date(smart.checked)}` : '';
  }
  renderSmartDetails(field, disk.smartDetails, mode === 'Standby');
}

function renderDisks(disks) {
  const list = el('disks');
  const cards = new Map([...list.children].map((card) => [card.dataset.role, card]));
  for (const [index, disk] of disks.entries()) {
    const card = cards.get(disk.role) ?? el('disk-card').content.firstElementChild.cloneNode(true);
    renderDisk(card, disk);
    if (list.children[index] !== card) list.insertBefore(card, list.children[index] ?? null);
    cards.delete(disk.role);
  }
  for (const card of cards.values()) card.remove();
}

function render(data) {
  el('connection').textContent = 'Online';
  el('connection').classList.remove('warn');
  el('connection').classList.add('online');
  el('model').textContent = data.model || 'WD My Cloud Home Duo';
  el('hostname').textContent = data.hostname;
  const counts = data.driveCounts;
  el('drive-counts').textContent = counts
    ? `Datenträger gesamt: ${counts.sata + counts.usb} · SATA: ${counts.sata} · USB: ${counts.usb} (${counts.usbMounted} eingebunden, ${counts.usb - counts.usbMounted} nicht eingebunden)`
    : 'Datenträgeranzahl nicht verfügbar.';
  el('os').textContent = data.os;
  el('kernel').textContent = `${data.kernel} (${data.arch})`;
  el('uptime').textContent = duration(data.uptime);
  el('temperature').textContent = displayNumber(data.sensors.soc == null ? null : data.sensors.soc / 1000);
  el('fan').textContent = `${displayNumber(data.sensors.rpm)} U/min`;
  el('pwm').textContent = displayNumber(data.sensors.pwm);
  usage(el('memory-meter'), el('memory-text'), data.memory.MemTotal, data.memory.MemAvailable);
  usage(el('system-meter'), el('system-text'), data.system_space.total, data.system_space.available);
  renderDisks(data.disks);

  const replication = data.replication;
  if (!formDirty) {
    el('enabled').checked = replication.enabled;
    el('time').value = replication.time;
  }
  el('next').textContent = replication.active ? date(replication.next) : 'Pausiert';
  replicationRunning = ['active', 'activating'].includes(replication.state);
  el('run').disabled = actionPending || replicationRunning;
  el('job-state').textContent = replicationRunning ? 'Läuft' : replication.result === 'success' ? 'Bereit' : 'Letzter Lauf fehlgeschlagen';
  const generations = el('generations');
  generations.replaceChildren();
  for (const id of replication.generations) {
    const item = document.createElement('li');
    const m = id.match(/^pelican-(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z-/);
    item.textContent = m ? date(`${m[1]}-${m[2]}-${m[3]}T${m[4]}:${m[5]}:${m[6]}Z`) : id;
    if (m) {
      const label = document.createElement('small');
      label.textContent = id;
      item.append(label);
    }
    generations.append(item);
  }
  if (!generations.childElementCount) {
    const empty = document.createElement('li');
    empty.textContent = 'Noch kein bestätigter Snapshot im Protokoll.';
    generations.append(empty);
  }
  el('checked').textContent = `Aktualisiert ${date(data.checked)}`;
}

async function refresh() {
  if (loading) return;
  loading = true;
  el('refresh').disabled = true;
  try {
    render(await request('/api/status'));
  } catch (error) {
    el('connection').textContent = 'Verbindung gestört';
    el('connection').classList.remove('online');
    el('connection').classList.add('warn');
    message(error.message, true);
  } finally {
    loading = false;
    el('refresh').disabled = false;
  }
}

async function action(button, path, body, success, after = () => {}) {
  if (actionPending) return;
  actionPending = true;
  button.disabled = true;
  message('Wird ausgeführt …');
  try {
    await request(path, body);
    after();
    message(success);
  } catch (error) {
    message(error.message, true);
  } finally {
    actionPending = false;
    button.disabled = button.id === 'run' && replicationRunning;
    await refresh();
  }
}

async function updatePower(body) {
  if (powerPending) return;
  powerPending = true;
  const standby = el('standby-minutes');
  const fan = el('fan-profile');
  const short = el('power-short');
  const long = el('power-long');
  const save = el('power-save');
  const result = el('power-result');
  let ready = !save.disabled;
  let buttonReady = !short.disabled;
  standby.disabled = fan.disabled = short.disabled = long.disabled = save.disabled = true;
  result.textContent = body ? 'Wird gespeichert …' : 'Einstellungen werden geladen …';
  try {
    const settings = await request('/api/power', body);
    standby.value = settings.standbyMinutes;
    fan.value = settings.fanProfile;
    short.value = settings.buttonShort;
    long.value = settings.buttonLong;
    buttonReady = settings.buttonAvailable;
    el('power-button-status').hidden = buttonReady;
    ready = true;
    result.textContent = body ? 'Gespeichert.' : '';
  } catch (error) {
    result.textContent = error.message;
  } finally {
    standby.disabled = fan.disabled = save.disabled = !ready;
    short.disabled = long.disabled = !buttonReady;
    powerPending = false;
  }
}

let eventRequest = 0;
let auditLinkActive = false;

async function loadEvents() {
  const category = el('event-category');
  const sourceName = category.value;
  const revision = ++eventRequest;
  el('event-result').textContent = 'Ereignisse werden geladen …';
  try {
    const audit = sourceName === 'audit';
    const events = audit ? await request('/api/security/audit')
      : (await request(`/api/system/events?${sourceName}`)).events;
    if (revision !== eventRequest) return;
    const rows = events.map((event) => {
      const row = document.createElement('li');
      const source = document.createElement('small');
      source.textContent = [date(event.time), event.unit].filter(Boolean).join(' · ');
      const detail = document.createElement('p');
      detail.textContent = audit ? [event.event, event.detail].filter(Boolean).join(' · ') : event.message;
      row.append(source, detail);
      return row;
    });
    el('event-list').replaceChildren(...rows);
    el('event-result').textContent = rows.length ? '' : 'Keine Ereignisse vorhanden.';
  } catch (error) {
    if (revision !== eventRequest) return;
    el('event-list').replaceChildren();
    el('event-result').textContent = error.message;
  }
}

function openEventView() {
  if (el('events').hidden) return;
  const fromAuditLink = location.hash === '#sicherheitsprotokoll';
  if (fromAuditLink || auditLinkActive) el('event-category').value = fromAuditLink ? 'audit' : 'services';
  auditLinkActive = fromAuditLink;
  loadEvents();
}

const systemDialog = el('system-power-dialog');
const systemButtons = [el('system-reboot'), el('system-poweroff')];
for (const button of systemButtons) {
  button.addEventListener('click', () => {
    systemDialog.returnValue = '';
    systemDialog.dataset.action = button.id.slice('system-'.length);
    el('system-power-title').textContent = `PelicanNAS ${button.textContent.toLowerCase()}?`;
    systemDialog.showModal();
  });
}
systemDialog.addEventListener('close', async () => {
  if (systemDialog.returnValue !== 'confirm') return;
  for (const button of systemButtons) button.disabled = true;
  const result = el('system-power-result');
  result.textContent = 'Wird geplant …';
  try {
    await request('/api/system/power', { action: systemDialog.dataset.action });
    result.textContent = 'Aktion geplant. Die Verbindung wird in wenigen Sekunden getrennt.';
    setTimeout(() => {
      for (const button of systemButtons) button.disabled = false;
    }, 10000);
  } catch (error) {
    result.textContent = error.message;
    for (const button of systemButtons) button.disabled = false;
  }
});

el('event-category').addEventListener('change', () => {
  if (auditLinkActive) {
    history.replaceState(null, '', '#events');
    auditLinkActive = false;
  }
  loadEvents();
});
window.addEventListener('hashchange', openEventView);
openEventView();

el('refresh').addEventListener('click', () => {
  refresh();
  updatePower();
  if (!el('events').hidden) loadEvents();
});
el('power-form').addEventListener('submit', (event) => {
  event.preventDefault();
  if (el('power-save').disabled) return;
  const settings = { standbyMinutes: Number(el('standby-minutes').value), fanProfile: el('fan-profile').value };
  if (!el('power-short').disabled) {
    settings.buttonShort = el('power-short').value;
    settings.buttonLong = el('power-long').value;
  }
  updatePower(settings);
});
el('health').addEventListener('click', () => action(el('health'), '/api/health/refresh', {}, 'SMART-Abfrage abgeschlossen.'));
el('run').addEventListener('click', () => action(el('run'), '/api/replication/run', {}, 'Replikation gestartet.'));
el('schedule').addEventListener('input', () => { formDirty = true; });
el('schedule').addEventListener('submit', (event) => {
  event.preventDefault();
  action(el('save'), '/api/replication/schedule', { time: el('time').value, enabled: el('enabled').checked },
    'Zeitplan gespeichert.', () => { formDirty = false; });
});

refresh();
updatePower();
setInterval(() => { if (!document.hidden && !actionPending) refresh(); }, 30000);
