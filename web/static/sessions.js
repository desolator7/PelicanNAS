'use strict';

(() => {
  const policy = el('network-policy');
  const fields = el('network-fields');
  const networkStatus = el('network-status');
  const policyStatus = el('network-policy-status');
  const webStatus = el('web-session-status');
  const revokeOthers = el('security-revoke');
  const protocols = ['smb', 'sftp'];
  let policyDirty = false;
  let policyRevision = 0;
  let savingPolicy = false;
  let loadingNetwork = false;
  let loadingFiles = false;
  let loadingWeb = false;
  let webSessions = [];

  function showStatus(target, text, error = false) {
    target.textContent = text;
    target.classList.toggle('error', error);
  }

  async function loadFileSessions() {
    if (loadingFiles) return;
    loadingFiles = true;
    const status = el('file-session-status');
    try {
      const data = await request('/api/sessions');
      const rows = data.sessions.map((session) => {
        const shares = session.shares?.length ? 'Freigaben ' + session.shares.join(', ') : '';
        const details = ['Quelle ' + session.remote, shares, session.dialect].filter(Boolean).join(' · ');
        return row(`${session.protocol} (${session.user})`, details);
      });
      list('file-sessions', rows, data.errors.length ? 'Keine Sitzungsdaten verfügbar.' : 'Keine aktiven SMB- oder SFTP-Sitzungen.');
      showStatus(status, data.errors.join(' ') || `Zuletzt geprüft ${date(data.checked)}.`, data.errors.length > 0);
    } catch (error) {
      showStatus(status, error.message, true);
    } finally {
      loadingFiles = false;
    }
  }

  async function loadWebSessions(action, id) {
    if (loadingWeb) return;
    loadingWeb = true;
    const buttons = [...el('security-sessions').querySelectorAll('button'), revokeOthers];
    for (const button of buttons) button.disabled = true;
    try {
      const state = await request('/api/security', action ? { action, id } : undefined);
      webSessions = state.sessions;
      const rows = webSessions.map((session) => row(
        [state.username, session.browser, session.current ? 'Dieses Gerät' : ''].filter(Boolean).join(' · '),
        [session.address, `Angemeldet am ${date(session.time)}`].filter(Boolean).join(' · '),
        'Abmelden', session.current ? undefined : () => loadWebSessions('revoke', session.id)
      ));
      list('security-sessions', rows, 'Keine aktiven Websitzungen.');
      showStatus(webStatus, '');
      if (action) showStatus(el('security-session-result'), 'Sitzungsauswahl abgemeldet.');
    } catch (error) {
      showStatus(action ? el('security-session-result') : webStatus, error.message, true);
    } finally {
      for (const button of buttons) button.disabled = false;
      revokeOthers.disabled = !webSessions.some((session) => !session.current);
      loadingWeb = false;
    }
  }

  function renderDetails(id, entries) {
    el(id).replaceChildren(...entries.map(([label, values]) => {
      const group = document.createElement('div');
      const term = document.createElement('dt');
      const details = document.createElement('dd');
      term.textContent = label;
      const lines = Array.isArray(values) ? values : [values];
      for (const value of lines.filter(Boolean)) {
        const line = document.createElement('span');
        line.textContent = value;
        details.append(line);
      }
      if (!details.childElementCount) details.textContent = 'Nicht verfügbar';
      group.append(term, details);
      return group;
    }));
  }

  function renderNetwork(lan) {
    const auto = lan.autonegotiation == null ? null : lan.autonegotiation ? 'Aktiv' : 'Aus';
    const speed = lan.speedMbps >= 1000 ? `${number.format(lan.speedMbps / 1000)} Gbit/s`
      : lan.speedMbps ? `${number.format(lan.speedMbps)} Mbit/s` : null;
    const link = lan.carrier == null ? { UP: 'Verbunden', DOWN: 'Inaktiv', LOWERLAYERDOWN: 'Kein Link' }[lan.state]
      : lan.carrier ? 'Verbunden' : 'Kein Link';
    const mtuLimits = lan.minMtu && lan.maxMtu ? ` (${lan.minMtu}–${lan.maxMtu})` : '';
    renderDetails('lan-link', [
      ['Schnittstelle', lan.interface], ['Linkstatus', link], ['MAC-Adresse', lan.mac], ['Treiber', lan.driver],
      ['Geschwindigkeit', speed], ['Duplex', { full: 'Vollduplex', half: 'Halbduplex' }[lan.duplex]],
      ['Autonegotiation', auto], ['MTU', lan.mtu ? `${lan.mtu}${mtuLimits}` : null], ['Porttyp', lan.port],
    ]);
    const addresses = (family) => (lan.addresses ?? []).filter((entry) => entry.family === family).map((entry) => {
      const sources = { DHCPv4: 'DHCPv4', DHCPv6: 'DHCPv6', NDisc: 'Router Advertisement', static: 'Statisch' };
      const source = entry.scope === 'link' ? 'Link-lokal' : sources[entry.source] ?? 'Vergabe nicht verfügbar';
      return `${entry.address}/${entry.prefix} · ${source}`;
    });
    renderDetails('lan-config', [
      ['IPv4', addresses('inet')], ['IPv6', addresses('inet6')],
      ['IPv4-Standardgateway', lan.gateways?.ipv4], ['IPv6-Standardgateway', lan.gateways?.ipv6], ['DNS-Server', lan.dns],
    ]);
    showStatus(networkStatus, lan.available ? '' : 'LAN-Schnittstelle nicht verfügbar.', !lan.available);
  }

  function renderPolicy(networks) {
    for (const protocol of protocols) {
      policy.elements[protocol].value = networks[protocol].join('\n');
    }
    fields.disabled = false;
  }

  async function loadNetwork() {
    if (loadingNetwork) return;
    loadingNetwork = true;
    const revision = policyRevision;
    try {
      const data = await request('/api/sessions?view=network');
      renderNetwork(data.lan);
      if (!policyDirty && !savingPolicy && revision === policyRevision) renderPolicy(data.networks);
    } catch (error) {
      showStatus(networkStatus, error.message, true);
    } finally {
      loadingNetwork = false;
    }
  }

  policy.addEventListener('input', () => { policyDirty = true; });
  policy.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (savingPolicy || fields.disabled) return;
    const networks = Object.fromEntries(protocols.map((protocol) =>
      [protocol, policy.elements[protocol].value.split(/[\s,]+/).filter(Boolean)]
    ));
    savingPolicy = true;
    policyRevision++;
    fields.disabled = true;
    try {
      const data = await request('/api/sessions', { action: 'networks', networks });
      renderPolicy(data.networks);
      policyDirty = false;
      showStatus(policyStatus, 'Quellnetze gespeichert.');
    } catch (error) {
      showStatus(policyStatus, error.message, true);
    } finally {
      savingPolicy = false;
      fields.disabled = false;
    }
  });

  function refreshVisible() {
    if (!el('network').hidden) loadNetwork();
    if (!el('connections').hidden) {
      loadFileSessions();
      loadWebSessions();
    }
  }

  revokeOthers.addEventListener('click', () => loadWebSessions('revoke_others'));
  el('refresh').addEventListener('click', refreshVisible);
  window.addEventListener('hashchange', refreshVisible);
  refreshVisible();
})();
