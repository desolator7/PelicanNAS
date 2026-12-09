'use strict';

let cloudState = null;

(() => {
  const endpoint = '/api/cloud';
  const labels = { drive: 'Google Drive', onedrive: 'OneDrive', nextcloud: 'Nextcloud', iclouddrive: 'iCloud Drive (experimentell)' };
  const dialog = el('cloud-dialog');
  const rootDialog = el('cloud-root-dialog');
  const rootList = el('cloud-root-list');
  const form = el('cloud-form');
  const provider = el('cloud-provider');
  const submit = el('cloud-submit');
  const guide = el('cloud-oauth-guide');
  const redirect = el('cloud-redirect');
  const copyStatus = el('cloud-copy-status');
  const microsoftAccount = el('cloud-microsoft-account');
  const microsoftTenant = el('cloud-microsoft-tenant');
  let connection;
  let mode;
  const appleId = el('cloud-apple-id');
  const applePassword = el('cloud-apple-password');
  const appleCode = el('cloud-apple-code');
  const applePhone = el('cloud-apple-phone');
  const appleSms = el('cloud-apple-sms');
  const cancel = el('cloud-cancel');
  let icloudLogin;
  let pending = false;
  let root = '';
  let next;
  let rootGeneration = 0;

  function message(value, error = false) {
    const line = el('cloud-message');
    line.textContent = value;
    line.classList.toggle('error', error);
  }

  function button(label, action, style = 'secondary') {
    const control = document.createElement('button');
    control.type = 'button';
    control.className = style;
    control.textContent = label;
    control.addEventListener('click', action);
    return control;
  }

  function render(status) {
    cloudState = status;
    const icloud = provider.querySelector('option[value="iclouddrive"]');
    icloud.disabled = !status.icloudAvailable;
    el('cloud-add').disabled = !status.available;
    const entries = status.connections.map((item) => {
      const row = document.createElement('li');
      const detail = document.createElement('div');
      const title = document.createElement('strong');
      const info = document.createElement('small');
      title.textContent = item.label;
      info.textContent = `${labels[item.provider]} · /${item.root}${item.readOnly ? ' · Schreibgeschützt' : ''}`;
      detail.append(title, info);
      const actions = document.createElement('div');
      actions.className = 'inline-form';
      actions.append(button('Testen', () => test(item)), button('Einstellungen', () => open('settings', item)),
        button('Erneut anmelden', () => open('reconnect', item)), button('Entfernen', () => remove(item), 'quiet'));
      row.append(detail, actions);
      return row;
    });
    el('cloud-connections').replaceChildren(...entries);
    if (!status.available) message('Installiere Rclone auf dem NAS, um Cloud-Speicher einzurichten.', true);
    else if (!entries.length) message('Es sind noch keine Cloud-Speicher verbunden.');
    else message('');
    document.dispatchEvent(new Event('pelican:cloud'));
  }

  async function refresh() {
    try {
      render(await request(endpoint));
    } catch (error) {
      message(error.message, true);
    }
  }

  async function test(item) {
    message(`„${item.label}“ wird geprüft …`);
    try {
      await request(endpoint, { action: 'test', id: item.id });
      message(`„${item.label}“ ist erreichbar.`);
    } catch (error) {
      message(error.message, true);
    }
  }

  async function remove(item) {
    if (!window.confirm(`Die Verbindung „${item.label}“ und ihre Zugangsdaten entfernen?`)) return;
    try {
      render(await request(endpoint, { action: 'remove', id: item.id, confirmed: true }));
      message(`„${item.label}“ wurde entfernt.`);
    } catch (error) {
      message(error.message, true);
    }
  }

  function showFields() {
    const settings = mode === 'settings';
    const isNextcloud = provider.value === 'nextcloud';
    const isICloud = provider.value === 'iclouddrive';
    const isDrive = provider.value === 'drive';
    const showMicrosoft = !settings && provider.value === 'onedrive';
    const showTenant = showMicrosoft && microsoftAccount.value === 'tenant';
    el('cloud-oauth-fields').hidden = settings || isNextcloud || isICloud;
    const appleCredentials = !settings && isICloud && !icloudLogin;
    el('cloud-icloud-fields').hidden = !appleCredentials;
    appleId.required = applePassword.required = appleCredentials;
    el('cloud-provider-field').hidden = Boolean(connection || icloudLogin);
    el('cloud-settings-fields').hidden = mode === 'reconnect' || Boolean(icloudLogin);
    el('cloud-oauth-reconnect').hidden = mode !== 'reconnect';
    el('cloud-oauth-guide-title').textContent = isDrive ? 'Google Drive einrichten' : 'OneDrive einrichten';
    el('cloud-drive-guide').hidden = !isDrive;
    el('cloud-onedrive-guide').hidden = isDrive;
    el('cloud-microsoft-fields').hidden = !showMicrosoft;
    el('cloud-microsoft-tenant-field').hidden = !showTenant;
    microsoftTenant.required = showTenant;
    const host = location.hostname.toLowerCase();
    const localAddress = !host.includes('.') || /^\d+(\.\d+){3}$/.test(host)
      || host.endsWith('.local') || host.endsWith('.home.arpa') || host.includes(':');
    el('cloud-drive-address').hidden = !isDrive || !localAddress;
    el('cloud-nextcloud-fields').hidden = settings || !isNextcloud;
    for (const id of ['cloud-url', 'cloud-username', 'cloud-password']) {
      el(id).required = !settings && isNextcloud;
    }
    for (const id of ['cloud-client-id', 'cloud-client-secret']) {
      el(id).required = mode === 'new' && !isNextcloud && !isICloud;
    }
    el('cloud-url').disabled = settings || !isNextcloud;
    const step = icloudLogin?.step;
    const expectsCode = step === 'device' || step === 'sms';
    el('cloud-icloud-challenge').hidden = !step;
    el('cloud-apple-code-field').hidden = !expectsCode;
    appleCode.required = expectsCode;
    appleCode.disabled = !expectsCode;
    el('cloud-apple-phone-field').hidden = step !== 'phone';
    applePhone.required = step === 'phone';
    appleSms.hidden = step !== 'device';
    submit.textContent = settings ? 'Speichern' : step === 'verify' ? 'Zugriff prüfen und verbinden'
      : step === 'phone' ? 'SMS-Code anfordern' : expectsCode ? 'Code bestätigen'
      : isICloud ? 'Bei Apple anmelden' : isNextcloud ? 'Verbinden'
      : isDrive ? 'Bei Google anmelden' : 'Bei Microsoft anmelden';
  }

  function open(nextMode, item) {
    form.reset();
    mode = nextMode;
    connection = item;
    provider.value = item?.provider || 'drive';
    el('cloud-choose-root').hidden = mode !== 'settings';
    el('cloud-label').value = item?.label || '';
    el('cloud-root').value = item?.root || '';
    el('cloud-read-only').checked = Boolean(item?.readOnly);
    const authority = item?.microsoftAuthority || (item ? 'common' : 'consumers');
    const namedTenant = !['common', 'consumers'].includes(authority);
    microsoftAccount.value = namedTenant ? 'tenant' : authority;
    microsoftTenant.value = namedTenant ? authority : '';
    el('cloud-dialog-title').textContent = mode === 'settings' ? 'Cloud-Einstellungen'
      : mode === 'reconnect' ? 'Cloud erneut anmelden' : 'Cloud verbinden';
    redirect.value = `${location.origin}/cloud/oauth/callback`;
    copyStatus.hidden = true;
    guide.open = mode === 'new';
    el('cloud-form-error').textContent = '';
    showFields();
    dialog.showModal();
  }

  async function browseRoot(path, after) {
    const generation = ++rootGeneration;
    const more = el('cloud-root-more');
    el('cloud-root-error').textContent = '';
    el('cloud-root-select').disabled = true;
    more.disabled = true;
    if (!after) {
      root = path;
      el('cloud-root-path').textContent = `/${path}`;
      rootList.replaceChildren();
      more.hidden = true;
      el('cloud-root-up').disabled = !path;
    }
    const query = new URLSearchParams({ id: connection.id, path, ...(after ? { after } : {}) });
    try {
      const result = await request(`${endpoint}?${query}`);
      if (rootGeneration !== generation) return;
      for (const name of result.folders) {
        const row = document.createElement('li');
        row.append(button(name, () => browseRoot(path ? `${path}/${name}` : name)));
        rootList.append(row);
      }
      next = result.next;
      more.hidden = !next;
      el('cloud-root-select').disabled = false;
    } catch (error) {
      if (rootGeneration === generation) el('cloud-root-error').textContent = error.message;
    } finally {
      if (rootGeneration === generation) more.disabled = false;
    }
  }

  el('cloud-add').addEventListener('click', () => open('new'));
  cancel.addEventListener('click', () => { if (!pending) dialog.close(); });
  dialog.addEventListener('cancel', (event) => { if (pending) event.preventDefault(); });
  provider.addEventListener('change', () => {
    copyStatus.hidden = true;
    guide.open = provider.value !== 'nextcloud';
    showFields();
  });
  microsoftAccount.addEventListener('change', showFields);
  el('cloud-copy-redirect').addEventListener('click', async () => {
    let status;
    try {
      await navigator.clipboard.writeText(redirect.value);
      status = 'Rückleitungsadresse kopiert.';
    } catch {
      redirect.focus();
      redirect.select();
      status = 'Rückleitungsadresse markiert. Du kannst sie jetzt kopieren.';
    }
    copyStatus.hidden = false;
    copyStatus.textContent = status;
  });
  el('cloud-choose-root').addEventListener('click', () => {
    rootDialog.showModal();
    browseRoot(el('cloud-root').value);
  });
  el('cloud-root-up').addEventListener('click', () => browseRoot(root.split('/').slice(0, -1).join('/')));
  el('cloud-root-more').addEventListener('click', () => browseRoot(root, next));
  el('cloud-root-cancel').addEventListener('click', () => rootDialog.close());
  el('cloud-root-select').addEventListener('click', () => {
    el('cloud-root').value = root;
    rootDialog.close();
  });
  rootDialog.addEventListener('close', () => { rootGeneration++; });
  dialog.addEventListener('close', () => {
    const login = icloudLogin;
    icloudLogin = undefined;
    form.reset();
    if (login) request(endpoint, { action: 'icloud-cancel', login: login.id }).catch(() => {});
  });

  function showICloudChallenge(login) {
    icloudLogin = login;
    const messages = {
      device: 'Gib den sechsstelligen Code von deinem vertrauenswürdigen Apple-Gerät ein.',
      phone: 'Wähle die vertrauenswürdige Telefonnummer für den Bestätigungscode.',
      sms: 'Gib den sechsstelligen Code ein, den Apple an deine Telefonnummer gesendet hat.',
      verify: 'Bestätige beim Prüfen des Zugriffs eine mögliche Anfrage von Apple auf deinem vertrauenswürdigen Gerät. Bei erweitertem Datenschutz muss der iCloud-Webzugriff erlaubt sein.',
    };
    el('cloud-icloud-instructions').textContent = messages[login.step];
    appleCode.value = '';
    applePhone.replaceChildren(...login.phones.map(({ value, label }) => new Option(label, value)));
    showFields();
    if (login.step === 'phone') applePhone.focus();
    else if (login.step === 'verify') submit.focus();
    else appleCode.focus();
  }
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    submit.disabled = cancel.disabled = appleSms.disabled = true;
    el('cloud-form-error').textContent = '';
    let settings = { action: mode === 'settings' ? 'settings' : 'connect', id: connection?.id,
      provider: provider.value, label: el('cloud-label').value.trim(), root: el('cloud-root').value,
      readOnly: el('cloud-read-only').checked };
    if (icloudLogin) {
      const answer = event.submitter === appleSms ? 'sms'
        : icloudLogin.step === 'phone' ? applePhone.value : appleCode.value;
      settings = { action: 'icloud-continue', login: icloudLogin.id, answer };
    } else if (mode !== 'settings' && provider.value === 'iclouddrive') {
      settings.appleId = appleId.value.trim();
      settings.applePassword = applePassword.value;
      applePassword.value = '';
    } else if (mode !== 'settings') {
      Object.assign(settings, provider.value === 'nextcloud'
        ? { url: el('cloud-url').value, username: el('cloud-username').value, password: el('cloud-password').value }
        : { origin: location.origin, clientId: el('cloud-client-id').value, clientSecret: el('cloud-client-secret').value });
      if (provider.value === 'onedrive') {
        settings.microsoftAuthority = microsoftAccount.value === 'tenant' ? microsoftTenant.value.trim() : microsoftAccount.value;
      }
    }
    try {
      const result = await request(endpoint, settings);
      if (result.icloud) {
        submit.disabled = false;
        showICloudChallenge(result.icloud);
        return;
      }
      if (result.authorization) {
        location.assign(result.authorization);
        return;
      }
      icloudLogin = undefined;
      render(result);
      dialog.close();
    } catch (error) {
      el('cloud-form-error').textContent = error.message;
    } finally {
      pending = false;
      submit.disabled = cancel.disabled = appleSms.disabled = false;
    }
  });
  el('refresh').addEventListener('click', () => { if (!el('cloud').hidden) refresh(); });
  window.addEventListener('hashchange', () => { if (!el('cloud').hidden) refresh(); });
  refresh();
})();
