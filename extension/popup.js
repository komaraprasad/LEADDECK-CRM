const $ = id => document.getElementById(id);
const say = (t, ok) => { $('msg').textContent = t || ''; $('msg').className = 'mut ' + (ok ? 'ok' : 'err'); };

async function show() {
  const c = await chrome.storage.local.get(['url', 'token', 'email', 'last']);
  $('out').classList.toggle('hide', !!c.token); $('in').classList.toggle('hide', !c.token);
  if (c.token) { $('who').textContent = 'Signed in as ' + c.email + ' · ' + new URL(c.url).host; $('last').textContent = c.last || ''; }
  else { $('url').value = c.url || ''; }
}

$('signin').onclick = async () => {
  say('');
  let url = $('url').value.trim().replace(/\/+$/, '');
  if (!/^https?:\/\//.test(url)) url = 'https://' + url;
  let origin;
  try { origin = new URL(url).origin; } catch (e) { return say('Enter the LeadDeck address, for example https://leaddeck.example.com'); }
  // optional: lets runs start the moment you click Run enrichment (without it they start within 30 seconds)
  let instant = false;
  try { instant = await chrome.permissions.request({origins: [origin + '/*']}); } catch (e) {}
  try {
    const r = await fetch(origin + '/api/ext/login', {method: 'POST', headers: {'content-type': 'application/json'},
      body: JSON.stringify({email: $('email').value.trim(), password: $('pw').value})});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) return say(d.error || ('Sign-in failed (' + r.status + ')'));
    await chrome.storage.local.set({url: origin, token: d.token, email: d.email, last: ''});
    try { await chrome.scripting.unregisterContentScripts({ids: ['leaddeck']}); } catch (e) {}
    if (instant) await chrome.scripting.registerContentScripts([{id: 'leaddeck', matches: [origin + '/*'], js: ['content.js'], runAt: 'document_idle'}]);
    $('pw').value = ''; say(instant ? 'Signed in. Reload your LeadDeck tab once.' : 'Signed in. Runs start within 30 seconds.', true); show();
    chrome.runtime.sendMessage({type: 'pull'});
  } catch (e) { say('Could not reach ' + origin + ' (' + e.message + ')'); }
};

$('signout').onclick = async () => {
  const c = await chrome.storage.local.get(['url', 'token']);
  try { await fetch(c.url + '/api/ext/logout', {method: 'POST', headers: {'X-LeadDeck-Token': c.token}}); } catch (e) {}
  try { await chrome.scripting.unregisterContentScripts({ids: ['leaddeck']}); } catch (e) {}
  await chrome.storage.local.remove(['token', 'email', 'last']); say('Signed out.', true); show();
};

show();
