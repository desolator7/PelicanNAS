'use strict';

(() => {
  const mqtt = el('security-mqtt');
  const field = (name) => mqtt.elements.namedItem(name);
  let profile;

  const result = (id, value) => { el(id).textContent = value; };

  function renderAccount(state) {
    result('security-account', state.username + ' · ' + (state.argon2 ? 'Argon2id aktiv' : 'Passwortmigration ausstehend'));
  }

  function updateTransport() {
    const verified = field('tlsMode').value === 'verify';
    const unchecked = !verified;
    const customCA = verified && field('ca').value === 'custom';
    el('mqtt-ca-label').hidden = !verified;
    el('mqtt-pem-label').hidden = !customCA;
    field('caPem').required = customCA;
    el('mqtt-unsafe-label').hidden = !unchecked;
    field('confirmInsecure').required = unchecked;
    result('mqtt-unsafe-text', field('tlsMode').value === 'plain'
      ? 'Übermittlung von Zugangsdaten ohne Verschlüsselung zulassen'
      : 'Verbindung ohne Prüfung der Broker-Identität zulassen');
    field('powerEnabled').disabled = !verified || !profile?.powerSecretSet;
    if (field('powerEnabled').disabled) field('powerEnabled').checked = false;
    let help = 'Neustart und Herunterfahren erfordern eine gültige Befehlssignatur.';
    if (!verified) help = 'Nur Telemetrie und Discovery. Energieaktionen erfordern TLS mit geprüftem Broker-Zertifikat.';
    else if (!profile?.powerSecretSet) help = 'Für Energieaktionen ein gemeinsames Signaturgeheimnis auf NAS und Home Assistant einrichten.';
    result('mqtt-power-help', help);
  }

  function renderMqtt(state) {
    profile = state;
    const modes = { verify: 'TLS mit Zertifikatsprüfung', insecure: 'TLS ohne Zertifikatsprüfung', plain: 'Unverschlüsselt' };
    const states = { connected: 'Verbunden', offline: 'Offline', connecting: 'Verbindet …',
      tls_error: 'TLS-Fehler', auth_error: 'Anmeldung abgelehnt', unconfigured: 'Noch nicht eingerichtet' };
    result('security-broker', [states[state.state] || 'Status unbekannt', state.host, modes[state.tlsMode]].filter(Boolean).join(' · '));
    field('host').value = state.host;
    field('port').value = state.port;
    field('username').value = state.username;
    field('password').value = '';
    field('password').placeholder = state.passwordSet ? 'Gesetzt · leer lassen zum Beibehalten' : '';
    field('tlsMode').value = state.tlsMode;
    field('ca').value = 'keep';
    field('ca').options[0].textContent = state.caSet ? 'Hinterlegte CA behalten' : 'System-Zertifikate behalten';
    field('caPem').value = '';
    field('confirmInsecure').checked = state.configured && state.tlsMode !== 'verify';
    field('powerEnabled').checked = state.powerEnabled;
    el('mqtt-settings').disabled = false;
    updateTransport();
  }

  function load() {
    if (el('security').hidden) return;
    request('/api/security').then(renderAccount).catch((error) => result('security-account', error.message));
    if (!mqtt.closest('details').open || !profile) {
      request('/api/security/mqtt').then(renderMqtt).catch((error) => result('security-broker', error.message));
    }
  }

  el('refresh').addEventListener('click', load);
  field('ca').addEventListener('change', updateTransport);
  field('tlsMode').addEventListener('change', () => {
    field('confirmInsecure').checked = false;
    updateTransport();
  });
  mqtt.addEventListener('submit', async (event) => {
    event.preventDefault();
    const data = Object.fromEntries(new FormData(mqtt));
    data.action = event.submitter?.value || 'test';
    data.port = Number(data.port);
    data.revision = profile.revision;
    data.powerEnabled = field('powerEnabled').checked && !field('powerEnabled').disabled;
    data.confirmInsecure = field('confirmInsecure').checked;
    if (data.tlsMode !== 'verify' || data.ca === 'keep') delete data.caPem;
    else if (data.ca === 'system') data.caPem = '';
    delete data.ca;
    el('mqtt-settings').disabled = true;
    result('security-mqtt-result', 'Broker-Anmeldung wird geprüft …');
    try {
      const state = await request('/api/security/mqtt', data);
      if (data.action === 'apply') {
        renderMqtt(state);
        window.dispatchEvent(new Event('pelican-mqtt-updated'));
        await loadAudit();
      }
      result('security-mqtt-result', data.action === 'apply' ? 'Übernommen. Bridge ist verbunden.' : 'Broker-Anmeldung erfolgreich.');
    } catch (error) { result('security-mqtt-result', error.message); }
    finally { el('mqtt-settings').disabled = false; }
  });
  el('security-password').addEventListener('submit', async (event) => {
    event.preventDefault();
    const form = event.target;
    const fields = form.elements;
    if (fields.next.value !== fields.again.value) {
      result('security-password-result', 'Die neuen Passwörter stimmen nicht überein.');
      return;
    }
    const button = form.querySelector('button');
    button.disabled = true;
    try {
      await request('/api/security', { action: 'password', current: fields.current.value, password: fields.next.value });
      form.reset();
      location.replace('/login');
    } catch (error) { result('security-password-result', error.message); }
    finally { button.disabled = false; }
  });
  window.addEventListener('hashchange', () => {
    if (el('security').hidden) {
      field('password').value = '';
      el('security-password').reset();
    } else load();
  });
  load();
})();
