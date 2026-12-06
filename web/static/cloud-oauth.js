'use strict';

(async () => {
  const params = new URLSearchParams(location.search);
  history.replaceState(null, '', location.pathname);
  const output = document.getElementById('oauth-result');
  try {
    const response = await fetch('/api/cloud', {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-Pelican-Request': '1', 'X-Pelican-Session': '1' },
      body: JSON.stringify({
        action: 'oauth-finish', state: params.get('state'), code: params.get('code'), denied: params.has('error'),
        errorCode: /\bAADSTS700016\b/.test(params.get('error_description') || '') ? 'AADSTS700016' : undefined
      })
    });
    if (!response.ok) throw new Error((await response.json()).error || 'Die Cloud-Anmeldung ist fehlgeschlagen.');
    location.replace('/#cloud');
  } catch (error) {
    output.classList.add('error');
    output.textContent = error.message;
  }
})();
