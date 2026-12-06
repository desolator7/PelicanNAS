'use strict';

/* The access page provides #sessions-tools.  Build this small panel here so
 * its status output never treats command output as markup. */
(function () {
  const root = document.getElementById('sessions-tools');
  if (!root) return;

  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const value = (entry, keys, fallback = '') => {
    for (const key of keys) {
      if (entry && entry[key] !== undefined && entry[key] !== null && entry[key] !== '') {
        return String(entry[key]);
      }
    }
    return fallback;
  };

  const heading = make('div', undefined, 'sessions-heading');
  heading.append(make('h2', 'Aktive Verbindungen'));
  const refresh = make('button', 'Aktualisieren', 'secondary');
  refresh.type = 'button';
  heading.append(refresh);
  root.append(heading);

  const message = make('p', 'Verbindungen werden geladen …', 'sessions-message');
  message.setAttribute('role', 'status');
  root.append(message);

  const list = make('ul', undefined, 'manage-list sessions-list');
  root.append(list);

  const policy = make('div', undefined, 'sessions-policy');
  const networkHeading = make('div', undefined, 'label-line');
  networkHeading.append(make('h2', 'Erlaubte Quellnetze'),
    createHelp('Quellnetze', 'Lege fest, aus welchen IPv4-Netzen SMB und SFTP erreichbar sind. Erlaubt sind Heimnetze und localhost. Gib mehrere Netze in CIDR-Schreibweise an, getrennt durch Zeilenumbrüche, Leerzeichen oder Kommas.'));
  policy.append(networkHeading);
  const form = make('form', undefined, 'sessions-policy-form');
  const fields = {};
  for (const protocol of ['smb', 'sftp']) {
    const label = make('label', protocol.toUpperCase());
    const input = document.createElement('textarea');
    input.rows = 2;
    input.required = true;
    input.spellcheck = false;
    input.autocomplete = 'off';
    input.setAttribute('aria-label', `${protocol.toUpperCase()}-Quellnetze`);
    label.append(input);
    fields[protocol] = input;
    form.append(label);
  }
  const save = make('button', 'Netze speichern');
  save.type = 'submit';
  form.append(save);
  policy.append(form);
  root.append(policy);

  const render = (data) => {
    const networks = data && data.networks;
    if (networks) {
      for (const protocol of ['smb', 'sftp']) {
        const values = Array.isArray(networks[protocol]) ? networks[protocol] : [];
        fields[protocol].value = values.join('\n');
      }
    }
    list.replaceChildren();
    const sessions = Array.isArray(data && data.sessions) ? data.sessions : [];
    if (!sessions.length) {
      list.append(make('li', 'Keine aktiven SMB- oder SFTP-Verbindungen.'));
    }
    for (const session of sessions) {
      const item = make('li');
      const label = make('span');
      const protocol = value(session, ['protocol'], 'Unbekannt');
      const user = value(session, ['user', 'username'], 'unbekannt');
      const source = value(session, ['remote', 'source', 'sourceAddress', 'remote_machine'], 'unbekannt');
      label.append(make('strong', `${protocol} (${user})`));
      label.append(make('small', `Quelle ${source}`));
      const shares = Array.isArray(session.shares) ? session.shares.filter(Boolean).join(', ') : '';
      const details = [shares ? `Freigaben ${shares}` : '', value(session, ['dialect'])].filter(Boolean).join(', ');
      if (details) label.append(make('small', details));
      item.append(label);
      list.append(item);
    }
    const errors = Array.isArray(data && data.errors) ? data.errors.filter(Boolean) : [];
    const checked = value(data, ['checked']);
    message.textContent = errors.length ? errors.join(' ') : `Zuletzt geprüft ${checked ? date(checked) : 'gerade eben'}.`;
    message.classList.toggle('error', errors.length > 0);
  };

  const refreshSessions = async () => {
    refresh.disabled = true;
    try {
      render(await request('/api/sessions'));
    } catch (error) {
      message.textContent = error.message;
      message.classList.add('error');
    } finally {
      refresh.disabled = false;
    }
  };

  const parseNetworks = (input) => input.value.split(/[\s,]+/).map((part) => part.trim()).filter(Boolean);

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    save.disabled = true;
    try {
      const result = await request('/api/sessions', {
        action: 'networks',
        networks: {
          smb: parseNetworks(fields.smb),
          sftp: parseNetworks(fields.sftp),
        },
      });
      render(result);
      message.classList.remove('error');
      message.textContent = 'Quellnetze gespeichert.';
    } catch (error) {
      message.textContent = error.message;
      message.classList.add('error');
    } finally {
      save.disabled = false;
    }
  });

  refresh.addEventListener('click', refreshSessions);
  refreshSessions();
}());
