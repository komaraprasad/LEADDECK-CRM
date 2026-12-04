// LeadDeck extension: picks up this user's queued enrichment runs from LeadDeck and looks the people up on
// RocketReach inside this browser, with this user's own RocketReach login. It uses the same calls the
// RocketReach page makes for "Get Contact Info" (premium lookups; no Person Exports on unlimited plans) and sends
// RocketReach's profiles to LeadDeck, which saves them with the same code as the paid API.
const BATCH = 10;          // people per call into the RocketReach tab (keeps each call short)
const PER_MINUTE = 25;     // RocketReach's own website limit for lookups; never exceeded
let busy = false;

chrome.runtime.onInstalled.addListener(() => chrome.alarms.create('poll', {periodInMinutes: 0.5}));
chrome.runtime.onStartup.addListener(() => chrome.alarms.create('poll', {periodInMinutes: 0.5}));
chrome.alarms.onAlarm.addListener(() => pull());
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m) return;
  if (m.type === 'pull') pull();
  if (m.type === 'whoami') { chrome.storage.local.get(['url', 'email', 'token']).then(c => reply({email: c.token ? c.email : '', url: c.url || ''})); return true; }
  if (m.type === 'pair' && m.token) {   // sent by content.js, which runs only on this extension's LeadDeck site
    chrome.storage.local.set({url: m.url, token: m.token, email: m.email, last: ''}).then(() => pull());
  }
});

async function api(path, body) {
  const c = await chrome.storage.local.get(['url', 'token']);
  if (!c.url || !c.token) throw new Error('not signed in');
  const r = await withTimeout(fetch(c.url + path, {method: 'POST', headers: {'content-type': 'application/json', 'X-LeadDeck-Token': c.token}, body: JSON.stringify(body || {})}), 60000, 'LeadDeck');
  if (r.status === 401) { await chrome.storage.local.remove(['token']); throw new Error('signed out of LeadDeck: sign in again in the extension'); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.error || ('LeadDeck error ' + r.status));
  return d;
}
const setLast = t => chrome.storage.local.set({last: new Date().toLocaleTimeString() + ' · ' + t});

async function pull() {
  if (busy) return;
  const c = await chrome.storage.local.get(['url', 'token']);
  if (!c.url || !c.token) return;
  busy = true;
  const keepAlive = setInterval(() => chrome.runtime.getPlatformInfo(() => {}), 20000);  // stay awake during a run
  try {
    for (;;) { const r = await api('/api/ext/next'); if (!r.job) break; await runJob(r.job); }
  } catch (e) { setLast('Error: ' + e.message); }
  finally { clearInterval(keepAlive); busy = false; }
}

async function rocketReachTab() {
  const open = await chrome.tabs.query({url: 'https://rocketreach.co/*'});
  if (open.length) return {id: open[0].id, created: false};
  const t = await chrome.tabs.create({url: 'https://rocketreach.co/person', active: false});
  await new Promise(res => {
    const done = (id, info) => { if (id === t.id && info.status === 'complete') { chrome.tabs.onUpdated.removeListener(done); res(); } };
    chrome.tabs.onUpdated.addListener(done); setTimeout(res, 20000);
  });
  return {id: t.id, created: true};
}
// every step has a time limit, so a stuck tab can never hang the extension (LeadDeck then resumes the run)
const withTimeout = (p, ms, what) => Promise.race([p, new Promise((_, no) => setTimeout(() => no(new Error(what + ' took too long')), ms))]);
async function inTab(tabId, func, arg) {
  const [r] = await withTimeout(chrome.scripting.executeScript({target: {tabId}, world: 'MAIN', func, args: [arg === undefined ? null : arg]}), 150000, 'RocketReach');
  return r && r.result;
}
const cleanLink = u => (u && /linkedin\.com\/in\//.test(u) && !/\/sales\//.test(u)) ? u : '';

async function runJob(job) {
  const t0 = Date.now(), people = job.people || [];
  let status = 'ok', note = '', tab = null;
  try {
    tab = await rocketReachTab();
    const before = await inTab(tab.id, exportsLeft);
    if (before === 'login') {
      status = 'failed'; note = 'Not logged in to RocketReach in this browser: open rocketreach.co, log in, then run again.';
    } else {
      const jobs = people.map(p => ({key: p.id, link: cleanLink(p.linkedin_url), name: (p.full_name || '').trim(), employer: (p.company_name || '').trim()}));
      for (let i = 0; i < jobs.length && status === 'ok'; i += BATCH) {
        const chunk = jobs.filter((j, k) => k >= i && k < i + BATCH);
        const ready = chunk.filter(j => j.link || (j.name && j.employer));
        let res = ready.length ? await inTab(tab.id, lookupBatch, {people: ready, conc: 8, perMin: PER_MINUTE, pollMs: 1000, pollMax: 25}) : [];
        const slow = res.filter(x => x.error === 'ratelimit');
        if (slow.length) {  // RocketReach asked to slow down: wait for its per-minute window, then retry those once
          await new Promise(r => setTimeout(r, 20000));
          const again = await inTab(tab.id, lookupBatch, {people: ready.filter(j => slow.some(s => s.key === j.key)), conc: 4, perMin: PER_MINUTE, pollMs: 1000, pollMax: 25});
          res = res.map(x => again.find(a => a.key === x.key) || x);
        }
        const stop = res.find(x => x.state === 'login' || x.state === 'blocked');
        if (stop) {
          status = 'failed';
          note = stop.state === 'login' ? 'RocketReach logged this browser out: log in to rocketreach.co again.' : 'RocketReach showed a bot check: stopped so the account is not flagged. Try again later.';
        }
        const items = chunk.map(j => {
          const x = res.find(r => r.key === j.key);
          if (!x) return {person_id: j.key, state: 'error', error: 'no LinkedIn URL or name+company to match on'};
          return {person_id: j.key, state: x.state, profile: x.profile, error: x.error};
        }).filter(it => it.state !== 'login' && it.state !== 'blocked' && it.state !== 'skipped');
        if (items.length) await api('/api/ext/results', {run_id: job.run_id, items});
      }
      const after = await inTab(tab.id, exportsLeft);
      note = (note ? note + ' · ' : '') + `${people.length} lead(s) in ${Math.round((Date.now() - t0) / 1000)}s` +
        (typeof before === 'number' && typeof after === 'number' ? `; RocketReach Person Exports ${before} before, ${after} after` : '');
    }
  } catch (e) { status = 'failed'; note = 'Browser error: ' + e.message; }
  finally {
    try { await api('/api/ext/finish', {run_id: job.run_id, status, note}); } catch (e) {}
    if (tab && tab.created) chrome.tabs.remove(tab.id).catch(() => {});
    setLast(`Run ${job.run_id}: ${status}${note ? ' (' + note + ')' : ''}`);
  }
}

// ---------------------------------------------------------------- run inside the RocketReach tab
// (these two functions are copied into the page, so they must not use anything from this file; the page keeps
// its security token in the validation_token cookie)

async function exportsLeft() {
  const csrf = decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith('validation_token=')) || '').split('=')[1] || '');
  try {
    const r = await fetch('/v1/user/balance/', {headers: {'x-csrftoken': csrf}, credentials: 'include'});
    if (r.status === 401 || r.status === 403 || /\/login/.test(r.url)) return 'login';
    const b = await r.json();
    return b && b.credits && b.credits['9'] ? b.credits['9'].remaining : null;
  } catch (e) { return null; }
}

async function lookupBatch({people, conc, perMin, pollMs, pollMax}) {
  const csrf = decodeURIComponent((document.cookie.split('; ').find(c => c.startsWith('validation_token=')) || '').split('=')[1] || '');
  const H = {'content-type': 'application/json', 'x-csrftoken': csrf};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const stamps = window.__leaddeckStamps = window.__leaddeckStamps || [];   // shared across batches in this tab
  async function slot() {
    for (;;) {
      const now = Date.now(); while (stamps.length && now - stamps[0] > 60000) stamps.shift();
      if (stamps.length < perMin) { stamps.push(now); return; }
      await sleep(60000 - (now - stamps[0]) + 50);
    }
  }
  async function call(method, url, body) {
    for (let attempt = 0; attempt < 4; attempt++) {
      const r = await fetch(url, {method, headers: H, credentials: 'include', body: body ? JSON.stringify(body) : undefined});
      if (r.status === 429) { await sleep(5000 * (attempt + 1)); continue; }
      const text = await r.text();
      if (r.status === 401 || /\/login/.test(r.url)) throw {kind: 'login'};
      if (r.status === 403 || /<html/i.test(text.slice(0, 200))) throw {kind: /challenge|captcha|cf-/i.test(text) ? 'blocked' : 'login'};
      if (!r.ok) throw {kind: 'http', status: r.status};
      return text ? JSON.parse(text) : {};
    }
    throw {kind: 'ratelimit'};
  }
  // the full search body the RocketReach page sends (a shorter body gets HTTP 500 for link searches)
  const base = {pageSize: 10, start: 1, search_events_session_id: crypto.randomUUID(), name: '', id: [], geo: [], current_title: [],
    normalized_title: [], department: [], management_levels: [], skills: [], health_specialization: [], health_npi: '', health_license: '',
    health_credentials: [], employer: [], company_geo: [], company_intent: [], company_competitors: [], company_id: [],
    company_news_timestamp: [], company_industry: [], company_industry_keywords: [], company_sic_code: [], company_naics_code: [],
    job_change_signal: [], company_news_signal: [], company_job_posting_signal: [], contact_method: '', email_grade: '', phone_grade: '',
    major: [], school: [], degree: [], contact_info: '', link: '', keyword: '', exclude_contacts: false, limit_to_contacts: false};
  async function one(p) {
    try {
      let found = null;
      if (p.link) found = ((await call('POST', '/v2/services/search/person', {...base, link: p.link})).people || [])[0] || null;
      if (!found && p.name) {   // same as the API: no public LinkedIn link -> name + current employer
        const list = (await call('POST', '/v2/services/search/person', {...base, name: p.name})).people || [];
        const want = (p.employer || '').toLowerCase().split(/[^a-z0-9]+/).filter(w => w.length > 2);
        found = list.find(x => want.some(w => (x.current_employer || '').toLowerCase().includes(w))) || (list.length === 1 ? list[0] : null);
      }
      if (!found) return {key: p.key, state: 'none'};
      let prof = null;
      if (found.has_pii) prof = (await call('GET', '/v1/profiles/' + found.id + '?pii=true&poll=true'))[0];
      if (!prof || prof.status !== 'complete') {
        await slot();
        await call('POST', '/v1/profileList/-1/lookup', {profile_ids: [found.id], tag_ids: []});   // = "Get Contact Info"
        for (let i = 0; i < pollMax; i++) {
          prof = (await call('GET', '/v1/profiles/' + found.id + '?pii=true&poll=true'))[0];
          if (prof && (prof.status === 'complete' || prof.status === 'failed')) break;
          await sleep(pollMs);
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
      const i = next++; out[i] = await one(people[i]);
      if (out[i].state === 'login' || out[i].state === 'blocked') stop = true;
    }
  }
  await Promise.all(Array.from({length: Math.min(conc, people.length)}, worker));
  return out.map((x, i) => x || {key: people[i].key, state: 'skipped'});
}
