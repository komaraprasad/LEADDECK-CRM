// Runs on the LeadDeck site: tells the extension to start at once when someone clicks Run enrichment,
// and checks for queued runs every 10 seconds while a LeadDeck tab is open.
const ping = () => { try { chrome.runtime.sendMessage({type: 'pull'}); } catch (e) { /* extension reloaded */ } };
window.addEventListener('message', e => { if (e.source === window && e.data && e.data.source === 'leaddeck' && e.data.type === 'run-queued') ping(); });
document.documentElement.dataset.leaddeckExtension = '1';  // lets the page show "extension installed"
setInterval(() => { if (document.visibilityState === 'visible') ping(); }, 10000);
ping();
