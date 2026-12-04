chrome.storage.local.get(['url', 'token', 'email', 'last']).then(c => {
  const st = document.getElementById('status');
  if (c.token) { st.className = 'ok'; st.textContent = 'Connected as ' + c.email + ' · ' + new URL(c.url).host; }
  else { st.textContent = 'Open LeadDeck in this browser and log in: the extension connects itself.'; }
  document.getElementById('last').textContent = c.last || '';
});
