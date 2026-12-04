// Runs on this LeadDeck site only. It lets the page see that the extension is installed, connects the extension to
// the logged-in user automatically (the page hands over a token for that user), and starts queued runs at once.
document.documentElement.dataset.leaddeckExtension = '1';
const send = m => { try { chrome.runtime.sendMessage(m); } catch (e) { /* extension was reloaded */ } };
function hello(fresh) {
  try {
    chrome.runtime.sendMessage({type: 'whoami', fresh: !!fresh}, r => window.postMessage({source: 'leaddeck-ext', type: 'hello', email: (r && r.email) || '',
      url: (r && r.url) || '', version: (r && r.version) || '', rocketreach: (r && r.rocketreach) || 'unknown'}, location.origin));
  } catch (e) {}
}
window.addEventListener('message', e => {
  if (e.source !== window || e.origin !== location.origin || !e.data || e.data.source !== 'leaddeck') return;
  if (e.data.type === 'hi') hello(e.data.fresh);
  if (e.data.type === 'pair' && e.data.token) send({type: 'pair', url: location.origin, token: e.data.token, email: e.data.email});
  if (e.data.type === 'run-queued') send({type: 'pull'});
});
setInterval(() => { if (document.visibilityState === 'visible') send({type: 'pull'}); }, 10000);
hello();
