'use strict';

let cloudState = null;

(() => {
  const endpoint = '/api/cloud';
  const labels = { drive: 'Google Drive', onedrive: 'OneDrive', nextcloud: 'Nextcloud' };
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
    const isDrive = provider.value === 'drive';
    const showMicrosoft = !settings && provider.value === 'onedrive';
    const showTenant = showMicrosoft && microsoftAccount.value === 'tenant';
    el('cloud-oauth-fields').hidden = settings || isNextcloud;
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
      el(id).required = mode === 'new' && !isNextcloud;
    }
    el('cloud-url').disabled = settings || !isNextcloud;
    submit.textContent = settings ? 'Speichern' : isNextcloud ? 'Verbinden'
      : isDrive ? 'Bei Google anmelden' : 'Bei Microsoft anmelden';
  }

  function open(nextMode, item) {
    form.reset();
    mode = nextMode;
    connection = item;
    provider.value = item?.provider || 'drive';
    el('cloud-provider-field').hidden = Boolean(item);
    el('cloud-settings-fields').hidden = mode === 'reconnect';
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
  el('cloud-cancel').addEventListener('click', () => dialog.close());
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
  dialog.addEventListener('close', () => form.reset());
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (pending) return;
    pending = true;
    submit.disabled = true;
    el('cloud-form-error').textContent = '';
    const settings = { action: mode === 'settings' ? 'settings' : 'connect', id: connection?.id,
      provider: provider.value, label: el('cloud-label').value.trim(), root: el('cloud-root').value,
      readOnly: el('cloud-read-only').checked };
    if (mode !== 'settings') {
      Object.assign(settings, provider.value === 'nextcloud'
        ? { url: el('cloud-url').value, username: el('cloud-username').value, password: el('cloud-password').value }
        : { origin: location.origin, clientId: el('cloud-client-id').value, clientSecret: el('cloud-client-secret').value });
      if (provider.value === 'onedrive') {
        settings.microsoftAuthority = microsoftAccount.value === 'tenant' ? microsoftTenant.value.trim() : microsoftAccount.value;
      }
    }
    try {
      const result = await request(endpoint, settings);
      if (result.authorization) {
        location.assign(result.authorization);
        return;
      }
      render(result);
      dialog.close();
    } catch (error) {
      el('cloud-form-error').textContent = error.message;
    } finally {
      pending = false;
      submit.disabled = false;
    }
  });
  el('refresh').addEventListener('click', () => { if (!el('cloud').hidden) refresh(); });
  window.addEventListener('hashchange', () => { if (!el('cloud').hidden) refresh(); });
  refresh();
})();
