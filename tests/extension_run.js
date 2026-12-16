// Runs extension/background.js against a fake RocketReach and LeadDeck with a fake clock (no network, no waiting).
// Prints {finish, results, calls, tabs, closed, seeded, starts}. Argument 1: the lookup recipe (ENGINE) as JSON.
// Argument 2: scenario: '' | 'stuck' (p2 hangs in the first tab) | 'dead' (p2 hangs in every tab) | 'logout' (p2 finds the login gone).
const fs = require('fs'), path = require('path'), vm = require('vm'), crypto = require('crypto');
const E = JSON.parse(process.argv[2]), scenario = process.argv[3] || '';
let now = 1e12; const timers = [];
class FakeDate extends Date { static now() { return now; } }
const setT = (f, ms) => { timers.push({at: now + (ms || 0), f}); return timers.length; };
const real = setImmediate;
const out = {finish: null, results: [], calls: [], tabs: 0, closed: [], seeded: [], starts: null}, seen = {}, polls = {};
const res = (status, body) => ({status, ok: status < 400, url: '', text: async () => JSON.stringify(body), json: async () => body});
async function fetch(url, o) {
  const b = o && o.body ? JSON.parse(o.body) : null;
  if (url.endsWith('/api/ext/results')) { await new Promise(r => setT(r, 3000)); out.results.push(...b.items); return res(200, {}); }
  if (url.endsWith('/api/ext/finish')) { out.finish = b; return res(200, {}); }
  out.calls.push(url);
  if (url === E.balance_path) return res(200, {credits: {9: {remaining: 100}}});
  if (url === E.search_path) {
    const id = b.link.split('/in/')[1];
    if (id === 'p2' && scenario === 'logout') return res(401, {});
    if (id === 'p2' && (scenario === 'dead' || (scenario === 'stuck' && out.tabs === 1))) return new Promise(() => {});
    if (id === 'p2' && !seen.p2) { seen.p2 = 1; return res(429, {}); }        // told to slow down once
    return res(200, {people: [{id, has_pii: false}]});
  }
  if (url === E.lookup_path) return res(200, {});
  const id = url.match(/profiles\/(\w+)/)[1]; polls[id] = (polls[id] || 0) + 1;
  return res(200, [{id, status: id === 'p3' && polls[id] < 9 ? 'searching' : 'complete'}]);   // p3 needs 8 waits
}
const on = {addListener() {}}, loaded = [];
const ctx = {console, URL, Math, JSON, Promise, Error, RegExp, Array, String, Number, crypto, fetch, Date: FakeDate, setTimeout: setT, clearTimeout() {}, setInterval() {}, clearInterval() {},
  document: {cookie: ''}, window: {}, chrome: {runtime: {getManifest: () => ({version: 'test'}), onInstalled: on, onStartup: on, onMessage: on}, alarms: {create() {}, onAlarm: on},
    storage: {local: {get: async () => ({url: 'https://leaddeck.test', token: 't', starts: [now - 90000, now - 5000]}), set: async o => { if (o.starts) out.starts = o.starts; }, remove: async () => {}}},
    tabs: {query: async () => [{id: 99}], remove: async id => { out.closed.push(id); }, update: async () => {},       // 99: a tab the user has open
      create: async () => { ctx.window = {}; const id = ++out.tabs; setT(() => loaded.forEach(f => f(id, {status: 'complete'})), 0); return {id}; },
      onUpdated: {addListener: f => loaded.push(f), removeListener: f => loaded.splice(loaded.indexOf(f), 1)}},
    scripting: {executeScript: async ({target, func, args}) => {
      if (target.tabId === 99) throw new Error('the user\'s own tab was used');
      if (func.name === 'seedStarts') out.seeded.push(args[0].length);
      return [{result: await func(...JSON.parse(JSON.stringify(args)))}]; }}}};   // copied, as the browser does
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'extension', 'background.js'), 'utf8') + '\nthis.runJob = runJob;', ctx);
const people = [1, 2, 3].map(i => ({id: i, full_name: 'Person ' + i, linkedin_url: 'https://www.linkedin.com/in/p' + i, company_name: 'Globex'}));
function pump() {
  if (out.finish) { console.log(JSON.stringify(out)); process.exit(0); }
  if (timers.length) { timers.sort((a, b) => a.at - b.at); const t = timers.shift(); now = Math.max(now, t.at); t.f(); }
  let n = 0; (function settle() { if (++n < 5) real(settle); else pump(); })();
}
ctx.runJob({run_id: 7, people}, E); real(() => real(pump));
