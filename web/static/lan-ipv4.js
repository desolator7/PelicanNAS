'use strict';

(() => {
  const panel = document.getElementById('ipv4-editor');
  if (!panel) return;
  panel.innerHTML = `
    <h2>IPv4-Einstellungen</h2>
    <form class="stack-form section-gap">
      <fieldset class="stack-form" disabled>
        <label>Adressvergabe
          <select name="mode"><option value="dhcp">DHCP</option><option value="manual">Manuell</option></select>
        </label>
        <fieldset class="stack-form" data-manual hidden disabled>
          <div class="two-column-grid">
            <label>IPv4-Adresse <input name="address" maxlength="15" placeholder="192.0.2.10" required></label>
            <label>Präfixlänge <input name="prefix" type="number" min="1" max="32" required></label>
          </div>
          <div class="two-column-grid">
            <label>Gateway (optional) <input name="gateway" maxlength="15"></label>
            <label>IPv4-DNS-Server (optional) <input name="dns" maxlength="48"></label>
          </div>
        </fieldset>
        <button type="submit">IPv4-Einstellungen speichern</button>
      </fieldset>
    </form>
    <p class="section-gap" data-ipv4-help></p>
    <p data-ipv4-result role="status">IPv4-Einstellungen werden geladen …</p>`;
  const form = panel.querySelector('form');
  const fields = form.firstElementChild;
  const manual = form.querySelector('[data-manual]');
  const help = panel.querySelector('[data-ipv4-help]');
  const result = panel.querySelector('[data-ipv4-result]');
  const mode = form.elements.mode;
  const emergency = panel.hasAttribute('data-emergency');
  let dirty = false;
  let saving = false;
  let loading = false;

  function showResult(message, failed = false) {
    result.textContent = message;
    result.classList.toggle('error', failed);
  }

  async function send(data) {
    const options = { cache: 'no-store' };
    if (data) Object.assign(options, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Pelican-Request': '1' },
      body: JSON.stringify(data),
    });
    const response = await fetch('/api/lan/ipv4', options);
    const status = await response.json();
    if (!response.ok) throw new Error(status.error || 'Anfrage fehlgeschlagen.');
    return status;
  }

  function showMode() {
    manual.hidden = mode.value !== 'manual';
    manual.disabled = manual.hidden;
  }

  async function load() {
    if (loading || saving || document.getElementById('network')?.hidden) return;
    loading = true;
    try {
      const data = await send();
      const rescue = data.emergencyAddress;
      help.textContent = emergency
        ? 'Hier kannst du die Hauptadresse wieder auf DHCP stellen oder manuell korrigieren.'
        : `Notfallzugang: Client auf 169.254.77.2/16 stellen und https://${rescue}:8443/ öffnen.`;
      if (dirty || saving) return;
      const active = data.lan.addresses?.find(entry =>
        entry.family === 'inet' && entry.address !== rescue);
      const config = data.settings;
      mode.value = config.mode;
      form.elements.address.value = config.address ?? active?.address ?? '';
      form.elements.prefix.value = config.prefix ?? active?.prefix ?? 24;
      form.elements.gateway.value = config.gateway ?? data.lan.gateways?.ipv4?.[0] ?? '';
      form.elements.dns.value = (config.dns ?? data.lan.dns?.filter(value => !value.includes(':')) ?? []).join(', ');
      showMode();
      fields.disabled = false;
      if (result.textContent === 'IPv4-Einstellungen werden geladen …' || result.classList.contains('error')) showResult('');
    } catch (error) {
      showResult(error.message, true);
    } finally {
      loading = false;
    }
  }

  form.addEventListener('input', () => { dirty = true; });
  mode.addEventListener('change', showMode);
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (saving || fields.disabled) return;
    const data = { mode: mode.value };
    if (data.mode === 'manual') {
      Object.assign(data, {
        address: form.elements.address.value.trim(),
        prefix: form.elements.prefix.valueAsNumber,
        gateway: form.elements.gateway.value.trim(),
        dns: form.elements.dns.value.trim().split(/[\s,]+/).filter(Boolean),
      });
    }
    saving = true;
    fields.disabled = true;
    try {
      const response = await send(data);
      dirty = false;
      showResult(response.changed ? 'IPv4-Einstellungen gespeichert. Die Verbindung kann kurz unterbrochen werden.'
        : 'Diese IPv4-Einstellungen sind bereits gespeichert.');
    } catch (error) {
      showResult(error.message, true);
    } finally {
      saving = false;
      fields.disabled = false;
    }
  });

  window.addEventListener('hashchange', load);
  document.getElementById('refresh')?.addEventListener('click', load);
  load();
})();
