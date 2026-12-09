'use strict';

(() => {
  const api = '/api/security/identities';
  const form = el('cert-form');
  const account = el('ssh-account');
  let state;
  let busy = false;
  let sequence = 0;
  let timer;
  const date = (value) => new Date(value).toLocaleString('de-DE', {dateStyle:'medium', timeStyle:'short'});

  function meta(target, cert) {
    target.replaceChildren();
    for (const [label, value] of [['Namen', cert.names.join(', ') || cert.subject], ['Aussteller', cert.issuer],
      ['Gültigkeit', date(cert.from) + ' – ' + date(cert.until)], ['SHA-256', cert.fingerprint]]) {
      const dt = document.createElement('dt');
      const dd = document.createElement('dd');
      dt.textContent = label;
      dd.textContent = value;
      target.append(dt, dd);
    }
  }

  function formMode() {
    const mode = form.elements.action.value;
    for (const [label, field, enabled] of [
      ['cert-names-label', 'names', ['csr','renew'].includes(mode)],
      ['cert-chain-label', 'certificate', ['import','signed'].includes(mode)],
      ['cert-key-label', 'key', mode === 'import'], ['cert-host-label','host',mode !== 'csr']
    ]) {
      el(label).hidden = !enabled;
      form.elements[field].required = enabled;
    }
  }

  function renderUser() {
    const name = account.value;
    const user = state.users[name];
    el('ssh-user-form').hidden = !user;
    const rows = (user?.keys || []).map(k => row(k.label || k.type, k.fingerprint, 'Widerrufen', () => {
      const disable = user.enabled && user.keys.length === 1;
      const question = disable ? 'Letzten Schlüssel entfernen und SFTP für ' + name + ' deaktivieren?' :
        'SFTP-Schlüssel ' + (k.label || k.fingerprint) + ' für ' + name + ' widerrufen?';
      if (confirm(question)) change({kind:'sftp',action:'remove',name,revision:user.revision,
        fingerprint:k.fingerprint,disableSftp:disable}, 'ssh-result', 'SFTP-Schlüssel widerrufen.');
    }));
    list('ssh-user-list', rows, user ? 'Keine SFTP-Schlüssel.' : 'Keine Dateikonten angelegt.');
  }

  function render(value) {
    state = value;
    const {tls, ssh, users} = value;
    const trial = tls.trial;
    const left = Math.ceil((Date.parse(tls.active.until) - Date.now()) / 86400000);
    el('cert-summary').textContent = left <= 0 ? 'HTTPS-Zertifikat abgelaufen.' :
      left <= 30 ? 'HTTPS-Zertifikat läuft in ' + left + ' Tagen ab.' : 'Aktives HTTPS-Zertifikat';
    meta(el('cert-meta'), tls.active);
    form.elements.host.value ||= location.hostname.replace(/^\[|\]$/g, '');
    form.elements.names.value ||= tls.active.names.join('\n');
    form.elements.action.querySelector('[value="signed"]').disabled = !tls.csr;
    form.hidden = Boolean(trial);
    el('csr-link').hidden = !tls.csr;
    el('cert-candidate').hidden = !tls.candidate || Boolean(trial);
    if (tls.candidate) meta(el('candidate-meta'), tls.candidate.certificate);
    el('cert-trial').hidden = !trial;
    clearTimeout(timer);
    if (trial) {
      el('cert-trial-until').textContent = 'Bestätigen bis ' + date(trial.until * 1000) + '.';
      const url = new URL(location.href);
      const host = tls.candidate.host;
      url.hostname = host.includes(':') ? '[' + host + ']' : host;
      url.hash = 'certificates-title';
      el('cert-reconnect').href = url.href;
      timer = setTimeout(refresh, Math.max(1000, trial.until * 1000 + 1000 - Date.now()));
    }
    const caText = tls.mqtt.cas.length ? 'Eigene CA' : 'System-Zertifikate';
    el('cert-mqtt-mode').textContent = tls.mqtt.error || (tls.mqtt.mode === 'verify' ? caText : caText + ' · Zertifikatsprüfung inaktiv');
    el('cert-ca-list').replaceChildren(...tls.mqtt.cas.map(c => {
      const dl = document.createElement('dl'); dl.className = 'identity-meta'; meta(dl,c); return dl;
    }));
    el('ssh-host-meta').textContent = 'Geräteidentität · ' + ssh.host.type + ' · ' + ssh.host.fingerprint;
    const count = ssh.admin.filter(k => !k.protected).length;
    list('ssh-admin-list', ssh.admin.map(k => row(k.label || k.type, k.fingerprint, 'Widerruf vormerken',
      k.protected || ssh.pending.id || count < 2 ? undefined : () => change({kind:'admin',action:'remove',
        revision:ssh.revision,fingerprint:k.fingerprint}, 'ssh-result', 'Widerruf zur SSH-Bestätigung vorgemerkt.'))), 'Keine Einträge.');
    el('ssh-pending').hidden = !ssh.pending.id;
    el('ssh-admin-form').hidden = Boolean(ssh.pending.id);
    if (ssh.pending.id) {
      el('ssh-order').textContent = (ssh.pending.action === 'add' ? 'Zulassen' : 'Widerrufen') + ' · ' + ssh.pending.label + ' · ' + ssh.pending.fingerprint;
      el('ssh-command').textContent = 'pelican-ssh-bestaetigen ' + ssh.pending.id;
      if (!trial) timer = setTimeout(refresh, 15000);
    }
    const selected = account.value;
    account.replaceChildren(...Object.keys(users).map(name => new Option(name,name)));
    if (Object.hasOwn(users, selected)) account.value = selected;
    renderUser();
    formMode();
  }

  async function refresh() {
    if (el('security').hidden) return;
    const id = ++sequence;
    try {
      const response = await request(api);
      if (id === sequence) render(response);
    } catch (error) {
      if (id === sequence) el('cert-result').textContent = error.message;
    }
  }

  async function change(data, target, success) {
    if (busy) return false;
    busy = true;
    el(target).textContent = 'Wird verarbeitet …';
    try {
      await request(api,data);
      el(target).textContent = success;
      return true;
    } catch (error) {
      el(target).textContent = error.message;
      return false;
    } finally { await refresh(); busy = false; }
  }

  form.addEventListener('submit',async e => {
    e.preventDefault();
    if (!state || busy) return;
    const f = form.elements;
    const action = f.action.value;
    const data = {kind:'tls',action,revision:state.tls.revision,host:f.host.value.trim(),csr:state.tls.csr};
    data.names = f.names.value.split(/[\s,]+/).filter(Boolean);
    try {
      for (const key of ['certificate','key']) {
        if (f[key].required) {
          const file = f[key].files[0];
          if (!file || file.size > 65536) throw new Error('PEM-Dateien dürfen höchstens 64 KiB groß sein.');
          data[key] = await file.text();
        }
      }
      if (new Blob([JSON.stringify(data)]).size > 98304) throw new Error('Zertifikat und Schlüssel überschreiten zusammen die Anfragegrenze von 96 KiB.');
      if (await change(data,'cert-result',action === 'csr' ? 'Signaturantrag steht zum Download bereit.' : 'Zertifikatsentwurf geprüft.')) {
        f.key.value = ''; f.certificate.value = '';
      }
    } catch (error) { el('cert-result').textContent = error.message; }
  });
  form.elements.action.addEventListener('change',formMode);
  el('cert-activate').onclick = () => change({kind:'tls',action:'activate',id:state.tls.candidate.id,revision:state.tls.revision},
    'cert-result','Neue HTTPS-Verbindung öffnen und den Wechsel bestätigen.');
  for (const [id,action,success] of [['cert-confirm','confirm','Zertifikat bestätigt.'],['cert-rollback','rollback','Vorheriges Zertifikat aktiv.']]) {
    el(id).onclick = () => change({kind:'tls',action,id:state.tls.trial.id},'cert-result',success);
  }
  el('cert-edit-ca').onclick = () => {
    const details = el('security-mqtt').closest('details');
    details.open = true; details.scrollIntoView({block:'center'});
    el('security-mqtt').elements.tlsMode.focus();
  };
  account.addEventListener('change',renderUser);
  for (const [id,kind] of [['ssh-user-form','sftp'],['ssh-admin-form','admin']]) {
    el(id).addEventListener('submit',async e => {
      e.preventDefault(); if (!state || busy) return;
      const f = e.target;
      const data = Object.fromEntries(new FormData(f));
      const revision = kind === 'admin' ? state.ssh.revision : state.users[account.value].revision;
      if (await change({...data,kind,action:'add',revision,name:account.value},'ssh-result',
        kind === 'admin' ? 'Zulassung zur SSH-Bestätigung vorgemerkt.' : 'SFTP-Schlüssel hinzugefügt.')) f.reset();
    });
  }
  el('ssh-cancel').onclick = () => change({kind:'admin',action:'cancel',revision:state.ssh.revision,id:state.ssh.pending.id},'ssh-result','Auftrag verworfen.');
  el('refresh').addEventListener('click',refresh);
  window.addEventListener('hashchange',refresh);
  window.addEventListener('pelican-mqtt-updated',refresh);
  refresh();
})();
