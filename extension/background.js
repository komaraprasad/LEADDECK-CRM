// LeadDeck extension: picks up this user's queued enrichment runs from LeadDeck and looks the people up on
// RocketReach inside this browser, with this user's own RocketReach login, using the calls the RocketReach page
// makes for "Get Contact Info" (premium lookups; no Person Exports on unlimited plans). RocketReach's profiles go
// back to LeadDeck, which saves them with the same code as the paid API.
//
// The extension is only an engine: every job from LeadDeck carries the current "recipe" (which RocketReach calls to
// make, their request format, speed limits). Fixes and changes therefore reach every user from the server, with no
// reinstall. The extension reports its version so LeadDeck can ask for an update when the engine itself changes.
const VERSION = chrome.runtime.getManifest().version;
let busy = false;

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms.create('poll', {periodInMinutes: 0.5});
  // LeadDeck tabs that were already open still hold the old (now dead) content script after an install, update or
  // Reload: put a live one in, so they see the extension without a page refresh
  const cs = (chrome.runtime.getManifest().content_scripts || [])[0];
  if (cs) chrome.tabs.query({url: cs.matches}).then(tabs => tabs.forEach(t =>
    chrome.scripting.executeScript({target: {tabId: t.id}, files: cs.js}).catch(() => {})));
});
chrome.runtime.onStartup.addListener(() => chrome.alarms.create('poll', {periodInMinutes: 0.5}));
chrome.alarms.onAlarm.addListener(() => pull());
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m) return;
  if (m.type === 'pull') pull();
  if (m.type === 'whoami') {
    Promise.all([chrome.storage.local.get(['url', 'email', 'token']), rocketReachLogin(!!m.fresh)])
      .then(([c, rr]) => reply({email: c.token ? c.email : '', url: c.url || '', version: VERSION,
        rocketreach: rr.state, rr_reason: rr.reason, rr_at: rr.at}))
      .catch(() => reply({version: VERSION, rocketreach: 'unknown', rr_reason: 'check-failed', rr_at: Date.now()}));
    return true;
  }
  if (m.type === 'pair' && m.token) {   // sent by content.js, which runs only on this extension's LeadDeck site
    chrome.storage.local.set({url: m.url, token: m.token, email: m.email, last: ''}).then(() => pull());
  }
});

// every step has a time limit, so a stuck tab can never hang the extension (LeadDeck then resumes the run)
const withTimeout = (p, ms, what) => Promise.race([p, new Promise((_, no) => setTimeout(() => no(new Error(what + ' took too long')), ms))]);
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function api(path, body) {
  const c = await chrome.storage.local.get(['url', 'token']);
  if (!c.url || !c.token) throw new Error('not connected: open LeadDeck in this browser');
  const r = await withTimeout(fetch(c.url + path, {method: 'POST', headers: {'content-type': 'application/json', 'X-LeadDeck-Token': c.token, 'X-LeadDeck-Ext-Version': VERSION},
    body: JSON.stringify(body || {})}), 60000, 'LeadDeck');
  if (r.status === 401) {   // forget the refused token only: a page may have handed over a newer one meanwhile
    if ((await chrome.storage.local.get(['token'])).token === c.token) await chrome.storage.local.remove(['token']);
    throw new Error('disconnected from LeadDeck: open LeadDeck to reconnect');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || ('LeadDeck error ' + r.status));
  return d;
}
const setLast = t => chrome.storage.local.set({last: new Date().toLocaleTimeString() + ' · ' + t});

// Is this browser logged in to RocketReach? -> {state: 'in' | 'out' | 'unknown', reason, at}
// 'out' is reported ONLY when a rocketreach.co tab (which always has the login cookie) says so. The extension's own
// request can arrive without the cookie (tracking prevention, third-party cookie blocking), and then looks exactly
// like a logged-out visitor, so on its own it never counts as "logged out". Only 'in' is cached (for a minute).
let rrCache = {at: 0, value: null};
const isUser = u => !!(u && u.id && u.email);
async function rocketReachLogin(fresh) {
  if (!fresh && rrCache.value && Date.now() - rrCache.at < 60000) return rrCache.value;
  const done = (state, reason) => { const v = {state, reason: reason || '', at: Date.now()}; if (state === 'in') rrCache = {at: v.at, value: v}; return v; };
  try {
    const r = await withTimeout(fetch('https://rocketreach.co/v1/user', {credentials: 'include'}), 10000, 'RocketReach');
    if (r.ok && isUser(await r.json().catch(() => null))) return done('in');
  } catch (e) { /* network error or timeout: ask a tab below */ }
  let tabs = [];
  try { tabs = await chrome.tabs.query({url: 'https://rocketreach.co/*'}); } catch (e) {}
  if (!tabs.length) return done('unknown', 'no-tab');
  let sawOut = false;
  for (const t of tabs) {
    const res = await withTimeout(chrome.scripting.executeScript({target: {tabId: t.id}, world: 'MAIN',
      func: () => fetch('/v1/user', {credentials: 'include'}).then(r => r.json().then(u => ({status: r.status, user: !!(u && u.id && u.email)})).catch(() => ({status: r.status, user: null})))
        .catch(() => null)}), 10000, 'RocketReach').then(([x]) => x && x.result).catch(() => null);
    if (res && res.user === true) return done('in');
    if (res && res.user === false && (res.status === 200 || res.status === 401 || res.status === 403)) sawOut = true;
  }
  return sawOut ? done('out') : done('unknown', 'check-failed');
}

async function pull() {
  if (busy) return;
  const c = await chrome.storage.local.get(['url', 'token']);
  if (!c.url || !c.token) return;
  busy = true;
  const keepAlive = setInterval(() => chrome.runtime.getPlatformInfo(() => {}), 20000);  // stay awake during a run
  try {
    for (;;) { const r = await api('/api/ext/next'); if (!r.job) break; await runJob(r.job, r.engine); }
  } catch (e) { setLast('Error: ' + e.message); }
  finally { clearInterval(keepAlive); busy = false; }
}

// Every run works in its own new RocketReach tab. Browsers slow down or freeze tabs that stay in the background, so a
// tab the user opened earlier can hang; for the same reason a long run moves to a new tab every few minutes.
const TAB_MAX_MS = 240000;
async function openTab(E) {
  const t = await chrome.tabs.create({url: E.origin + E.start_page, active: false});
  await new Promise(res => {
    const done = (id, info) => { if (id === t.id && info.status === 'complete') { chrome.tabs.onUpdated.removeListener(done); res(); } };
    chrome.tabs.onUpdated.addListener(done); setTimeout(res, 20000);
  });
  await chrome.tabs.update(t.id, {autoDiscardable: false}).catch(() => {});
  return {id: t.id, at: Date.now()};
}
async function inTab(tabId, func, arg, ms) {
  const [r] = await withTimeout(chrome.scripting.executeScript({target: {tabId}, world: 'MAIN', func, args: [arg === undefined ? null : arg]}), ms || 150000, 'RocketReach');
  return r && r.result;
}

// Where a run's time went, for its note. Measuring only: nothing here changes how lookups are made.
function timingNote(T) {
  const s = ms => Math.round(ms / 1000) + 's', w = T.slowest;
  return `lookups ${s(T.lookup)}, retry pause ${s(T.pause)}, saving ${s(T.save)}; RocketReach slow-downs (429): ${T.limited}` +
    (w ? `; slowest person ${s(w.ms)} (429 waits ${s(w.wait429)}, speed limit ${s(w.waitSlot)}, waiting for profile ${s(w.waitProfile)})` : '');
}

async function runJob(job, E) {
  const t0 = Date.now(), people = job.people || [];
  let status = 'ok', note = '', tab = null, step = 'opening RocketReach', saved = 0;
  const T = {lookup: 0, pause: 0, save: 0, limited: 0, restarts: 0, slowest: null};
  const timed = async (k, f) => { const s = Date.now(); try { return await f(); } finally { T[k] += Date.now() - s; } };

  // when recent lookups started: the per-minute limit must hold across tabs and across runs, so it is kept here, not in the page
  let starts = (await chrome.storage.local.get(['starts'])).starts || [];
  const recent = () => (starts = starts.filter(t => Date.now() - t < 60000));
  const newTab = async () => {
    if (tab) { chrome.tabs.remove(tab.id).catch(() => {}); tab = null; }
    tab = await openTab(E);
    await inTab(tab.id, seedStarts, recent(), 30000);
  };

  // results are saved as they arrive, one request at a time, so a problem later in the run never loses them
  const pending = []; let saving = Promise.resolve(), saveError = null;
  const save = item => {
    pending.push(item);
    saving = saving.then(async () => {
      const items = pending.splice(0);
      if (!items.length || saveError) return;
      await timed('save', () => api('/api/ext/results', {run_id: job.run_id, items}));
      saved += items.length;
    }).catch(e => { saveError = saveError || e; });
  };

  // Look up `list`, a few at a time. Returns who was told to slow down, who got no answer (stuck tab), and a login/bot stop.
  async function look(list, concurrency, last) {
    const r = {slow: [], stuck: [], stop: null}, session = crypto.randomUUID(); let next = 0;
    const worker = async () => {
      while (next < list.length && !r.stop && !r.stuck.length && !saveError) {
        const j = list[next++]; let x;
        try {
          x = ((await inTab(tab.id, lookupBatch, {people: [j], E: {...E, session}})) || [])[0];
          if (!x) throw new Error('RocketReach page closed');
        } catch (e) { starts.push(Date.now()); r.stuck.push(j); continue; }   // it may have started a lookup: count it
        if (x.t) { T.limited += x.t.limited; if (x.t.started) starts.push(x.t.started); if (!T.slowest || x.t.ms > T.slowest.ms) T.slowest = x.t; }
        if (x.state === 'login' || x.state === 'blocked') r.stop = x.state;
        else if (x.error === 'ratelimit' && !last) r.slow.push(j);
        else save({person_id: j.key, state: x.state, profile: x.profile, error: x.error});
      }
    };
    await timed('lookup', () => Promise.all(Array.from({length: Math.min(concurrency, list.length)}, worker)));
    if (r.stuck.length) r.stuck.push(...list.slice(next));
    return r;
  }
  // the same, and if the tab stops answering: one more try for the unanswered people, in a new tab
  async function lookTwice(list, concurrency, last) {
    const r = await look(list, concurrency, last);
    if (!r.stuck.length || r.stop || saveError) return r;
    T.restarts++;
    await newTab();
    const again = await look(r.stuck, Math.min(4, concurrency), last);
    if (again.stuck.length && !again.stop) throw new Error('RocketReach stopped answering, also in a new tab');
    return {slow: r.slow.concat(again.slow), stuck: [], stop: again.stop};
  }

  try {
    if (!E) throw new Error('LeadDeck sent no lookup recipe');
    let before;
    try { await newTab(); before = await inTab(tab.id, exportsLeft, E, 30000); }
    catch (e) { T.restarts++; await newTab(); before = await inTab(tab.id, exportsLeft, E, 30000); }
    if (before === 'login') {
      status = 'failed'; note = 'Not logged in to RocketReach in this browser: open rocketreach.co, log in, then run again.';
    } else {
      const link = new RegExp(E.link_pattern), skip = new RegExp(E.skip_link_pattern);
      const jobs = people.map(p => ({key: p.id, link: (p.linkedin_url && link.test(p.linkedin_url) && !skip.test(p.linkedin_url)) ? p.linkedin_url : '',
        name: (p.full_name || '').trim(), employer: (p.company_name || '').trim()}));
      step = 'looking people up';
      for (let i = 0; i < jobs.length && status === 'ok'; i += E.batch) {
        if (Date.now() - tab.at > TAB_MAX_MS) await newTab();
        const chunk = jobs.slice(i, i + E.batch), able = j => j.link || (j.name && j.employer);
        chunk.filter(j => !able(j)).forEach(j => save({person_id: j.key, state: 'error', error: 'no LinkedIn URL or name+company to match on'}));
        const ready = chunk.filter(able);
        let r = ready.length ? await lookTwice(ready, E.concurrency) : {slow: [], stop: null};
        if (r.slow.length && !r.stop) {  // RocketReach asked to slow down: wait for its per-minute window, then retry those once
          await timed('pause', () => sleep(E.retry_wait_ms));
          r = await lookTwice(r.slow, Math.min(4, E.concurrency), true);
        }
        if (r.stop) {
          status = 'failed';
          note = r.stop === 'login' ? 'RocketReach logged this browser out: log in to rocketreach.co again.' : 'RocketReach showed a bot check: stopped so the account is not flagged. Try again later.';
        }
        await saving;
        if (saveError) { step = 'saving to LeadDeck'; throw saveError; }
      }
      const after = await inTab(tab.id, exportsLeft, E, 30000).catch(() => null);   // everyone is saved: never fail the run for this
      note = (note ? note + ' · ' : '') + `${people.length} lead(s) in ${Math.round((Date.now() - t0) / 1000)}s` +
        (typeof before === 'number' && typeof after === 'number' ? `; RocketReach Person Exports ${before} before, ${after} after` : '') + '; ' + timingNote(T) +
        (T.restarts ? `; RocketReach tab reopened ${T.restarts} time(s)` : '');
    }
  } catch (e) {
    await saving;
    status = 'failed';
    note = `Stopped while ${step}: ${e.message}. ${saved} of ${people.length} lead(s) saved` + (saved < people.length ? '; run again for the rest.' : '.');
  } finally {
    await chrome.storage.local.set({starts: recent()});
    try { await api('/api/ext/finish', {run_id: job.run_id, status, note}); } catch (e) {}
    if (tab) chrome.tabs.remove(tab.id).catch(() => {});
    setLast(`Run ${job.run_id}: ${status}${note ? ' (' + note + ')' : ''}`);
  }
}

// ---------------------------------------------------------------- run inside the RocketReach tab
// These functions are copied into the page, so they use nothing from this file; E is LeadDeck's recipe.

function seedStarts(starts) { window.__leaddeckStamps = starts; }   // lookups already started in the last minute

async function exportsLeft(E) {
  const csrf = decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith(E.csrf_cookie + '=')) || '').split('=')[1] || '');
  try {
    const r = await fetch(E.balance_path, {headers: {[E.csrf_header]: csrf}, credentials: 'include'});
    if (r.status === 401 || r.status === 403 || /\/login/.test(r.url)) return 'login';
    const b = await r.json();
    return b && b.credits && b.credits[E.exports_credit] ? b.credits[E.exports_credit].remaining : null;
  } catch (e) { return null; }
}

async function lookupBatch({people, E}) {
  const csrf = decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith(E.csrf_cookie + '=')) || '').split('=')[1] || '');
  const H = {'content-type': 'application/json', [E.csrf_header]: csrf};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const stamps = window.__leaddeckStamps = window.__leaddeckStamps || [];   // shared by all lookups in this tab
  async function slot(t) {                                                  // never more than E.per_minute lookups a minute
    for (;;) {
      const now = Date.now(); while (stamps.length && now - stamps[0] > 60000) stamps.shift();
      if (stamps.length < E.per_minute) { stamps.push(now); t.started = now; return; }
      await sleep(60000 - (now - stamps[0]) + 50); t.waitSlot += Date.now() - now;
    }
  }
  async function call(t, method, url, body) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const r = await fetch(url, {method, headers: H, credentials: 'include', body: body ? JSON.stringify(body) : undefined});
      if (r.status === 429) { const s = Date.now(); t.limited++; await sleep(5000 * (attempt + 1)); t.wait429 += Date.now() - s; continue; }
      const text = await r.text();
      if (r.status === 401 || /\/login/.test(r.url)) throw {kind: 'login'};
      if (r.status === 403 || /<html/i.test(text.slice(0, 200))) throw {kind: /challenge|captcha|cf-/i.test(text) ? 'blocked' : 'login'};
      if (!r.ok) throw {kind: 'http', status: r.status};
      return text ? JSON.parse(text) : {};
    }
    throw {kind: 'ratelimit'};
  }
  const base = {...E.search_base, search_events_session_id: E.session || crypto.randomUUID()};
  const profileUrl = id => E.profile_path.replace('{id}', id);
  async function one(p, t) {
    try {
      let found = null;
      if (p.link) found = ((await call(t, 'POST', E.search_path, {...base, [E.search_link_field]: p.link})).people || [])[0] || null;
      if (!found && p.name) {   // same as the API: no public LinkedIn link -> name + current employer
        const list = (await call(t, 'POST', E.search_path, {...base, [E.search_name_field]: p.name})).people || [];
        const want = (p.employer || '').toLowerCase().split(/[^a-z0-9]+/).filter(w => w.length > 2);
        found = list.find(x => want.some(w => (x.current_employer || '').toLowerCase().includes(w))) || (list.length === 1 ? list[0] : null);
      }
      if (!found) return {key: p.key, state: 'none'};
      let prof = null;
      if (found.has_pii) prof = (await call(t, 'GET', profileUrl(found.id)))[0];
      if (!prof || prof.status !== 'complete') {
        await slot(t);
        await call(t, 'POST', E.lookup_path, {...E.lookup_extra, [E.lookup_ids_field]: [found.id]});   // = "Get Contact Info"
        for (let i = 0; i < E.poll_max; i++) {
          prof = (await call(t, 'GET', profileUrl(found.id)))[0];
          if (prof && (prof.status === 'complete' || prof.status === 'failed')) break;
          const s = Date.now(); await sleep(E.poll_ms); t.waitProfile += Date.now() - s;
        }
      }
      return {key: p.key, state: prof && prof.status === 'complete' ? 'ok' : 'error', profile: prof, error: prof ? '' : 'no profile'};
    } catch (e) {
      if (e && (e.kind === 'login' || e.kind === 'blocked')) return {key: p.key, state: e.kind};
      return {key: p.key, state: 'error', error: e && e.kind ? (e.kind === 'ratelimit' ? 'ratelimit' : e.kind + ' ' + (e.status || '')) : String(e).slice(0, 80)};
    }
  }
  const out = new Array(people.length); let next = 0, stop = false;
  async function worker() {
    while (!stop && next < people.length) {
      const i = next++, s = Date.now(), t = {ms: 0, limited: 0, wait429: 0, waitSlot: 0, waitProfile: 0};
      out[i] = await one(people[i], t); t.ms = Date.now() - s; out[i].t = t;
      if (out[i].state === 'login' || out[i].state === 'blocked') stop = true;
    }
  }
  await Promise.all(Array.from({length: Math.min(E.concurrency, people.length)}, worker));
  return out.map((x, i) => x || {key: people[i].key, state: 'skipped'});
}
