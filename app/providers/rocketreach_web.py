"""RocketReach through its website instead of the API (free on plans with unlimited lookups; needs Microsoft Edge).

LeadDeck opens Edge with its own browser profile, so an admin logs in to RocketReach once and the session is
remembered. Lookups then use the same JSON calls the RocketReach page makes for "Get Contact Info" (see the fast
engine below): several people at once, results in the same format as the paid API, no Person Exports used.

Guard rails: one browser at a time, never more than RocketReach's website limit of 25 lookups a minute, and the run
stops (ProviderError) on a login page or a bot check. Requires `pip install playwright`; the hosted server has no
browser, so there the LeadDeck Helper on a PC does the lookups (scripts/rr_helper.py).
"""
from __future__ import annotations
import os
import pathlib
import re
import threading
import time
from app.providers.base import ContactValue, Provider, ProviderError, ProviderResult

LOGIN = "https://rocketreach.co/login"
_browser_lock = threading.Lock()  # the browser profile can be open in only one window at a time


def profile_dir() -> pathlib.Path:
    base = os.environ.get("LOCALAPPDATA") or str(pathlib.Path.home())
    return pathlib.Path(base) / "LeadDeck" / "rocketreach-profile"


def available() -> tuple[bool, str]:
    """Whether this machine can run the website method, and why not."""
    if os.environ.get("RENDER"):
        return False, "The website method runs only on a PC with Edge, not on the hosted server."
    import importlib.util
    if importlib.util.find_spec("playwright") is None:
        return False, "Playwright is not installed on this PC: run  pip install playwright"
    return True, ""


class RocketReachWeb(Provider):
    name = "rocketreach-web"
    credits_per_lookup = 0  # premium lookups are unlimited on the plan; no Person Exports are used

    def __init__(self, headless: bool = False, timeout_s: float = 25.0):
        self.headless, self.timeout_s = headless, timeout_s
        self._pw = self._ctx = self._page = None
        self._csrf = ""
        self.notice = ""

    def configured(self) -> bool:
        return available()[0]

    # ---------------------------------------------------------------- browser
    def _open(self):
        if self._page:
            return self._page
        ok, why = available()
        if not ok:
            raise ProviderError(why)
        if not _browser_lock.acquire(blocking=False):
            raise ProviderError("The RocketReach browser window is already in use (log-in window or another run). Close it and try again.")
        try:
            from playwright.sync_api import sync_playwright
            profile_dir().mkdir(parents=True, exist_ok=True)
            self._pw = sync_playwright().start()
            self._ctx = self._pw.chromium.launch_persistent_context(str(profile_dir()), channel="msedge", headless=self.headless,
                                                                    viewport={"width": 1400, "height": 900})
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            self._csrf = ""
            def grab(req):
                tok = req.headers.get("x-csrftoken")
                if tok:
                    self._csrf = tok
            self._page.on("request", grab)
        except Exception as e:
            self.close()
            raise ProviderError("Could not open Microsoft Edge for RocketReach (%s)." % type(e).__name__)
        return self._page

    # ------------------------------------------------------------ fast engine
    concurrency, per_minute = 8, 25

    def _ready(self):
        """Open the browser on RocketReach and pick up the page's security token (sent by its own first calls)."""
        page = self._open()
        if not getattr(self, "_csrf", "") or "rocketreach.co" not in (page.url or ""):
            page.goto("https://rocketreach.co/person", wait_until="domcontentloaded")
            end = time.time() + self.timeout_s
            while not self._csrf and time.time() < end:
                page.wait_for_timeout(300)
            low = page.inner_text("body").lower() if self._csrf else ""
            if not self._csrf or "already have an account? log in" in low or "create your free account" in low:
                raise ProviderError("Not logged in to RocketReach in LeadDeck's browser. Run helper.bat --login once.")
        return page

    def exports_left(self) -> int | None:
        """Person Exports remaining, read from RocketReach (to prove a run used none)."""
        try:
            page = self._ready()
            b = page.evaluate("async (c) => (await (await fetch('/v1/user/balance/', {headers: {'x-csrftoken': c}, credentials: 'include'})).json())", self._csrf)
            return int(b["credits"]["9"]["remaining"])
        except Exception:
            return None

    def lookup_many(self, people: list[dict]) -> list[ProviderResult]:
        """Look several people up at once (same matching as the API: LinkedIn link, else name + employer)."""
        if not people:
            return []
        page = self._ready()
        jobs = [{"key": i, "link": _clean_link(p.get("linkedin_url")), "name": (p.get("full_name") or "").strip(),
                 "employer": (p.get("company_name") or "").strip()} for i, p in enumerate(people)]
        todo = [j for j in jobs if j["link"] or (j["name"] and j["employer"])]
        args = {"csrf": self._csrf, "conc": self.concurrency, "perMin": self.per_minute, "pollMs": 1000, "pollMax": 25}
        raw = page.evaluate(_FAST_JS, {**args, "people": todo}) if todo else []
        by_key = {r["key"]: r for r in raw}
        again = [j for j in todo if by_key[j["key"]].get("error") == "ratelimit"]
        if again:  # RocketReach refused for speed: wait for its per-minute window, then try those people once more
            page.wait_for_timeout(20000)
            by_key.update({r["key"]: r for r in page.evaluate(_FAST_JS, {**args, "people": again})})
        out = []
        for j in jobs:
            r = by_key.get(j["key"])
            if r is None:
                out.append(ProviderResult("error", error="no LinkedIn URL or name+company to match on")); continue
            st = r.get("state")
            if st in ("login", "blocked"):
                raise ProviderError("Not logged in to RocketReach in LeadDeck's browser. Run helper.bat --login once." if st == "login"
                                    else "RocketReach showed a bot check. Stopped so the account is not flagged; try again later.")
            if st == "ok":
                out.append(result_from_profile(r.get("profile") or {}))
            elif st == "none":
                out.append(ProviderResult("not_found", shape="website"))
            else:
                out.append(ProviderResult("error", error=(r.get("error") or st or "error")[:120]))
        return out

    def close(self):
        for obj, fn in ((self._ctx, "close"), (self._pw, "stop")):
            try:
                if obj:
                    getattr(obj, fn)()
            except Exception:
                pass
        if self._pw or self._ctx or self._page:
            try:
                _browser_lock.release()
            except RuntimeError:
                pass
        self._pw = self._ctx = self._page = None

    def lookup(self, person: dict) -> ProviderResult:
        return self.lookup_many([person])[0]


# ------------------------------------------------------------------- fast engine
# The RocketReach page itself gets its data from JSON calls. Calling them from inside the logged-in browser gives the
# same data as "Get Contact Info" (the same profile format as the paid API) without loading or reading pages:
#   POST /v2/services/search/person          find the person (by LinkedIn link, or by name)
#   POST /v1/profileList/-1/lookup           = clicking "Get Contact Info" (a premium lookup: unlimited on the plan,
#                                              no Person Export; checked with /v1/user/balance/ before and after)
#   GET  /v1/profiles/<id>?pii=true&poll=true the full profile once ready
# RocketReach allows 25 lookups a minute from the website; the engine never goes over that.
_FAST_JS = r"""
async ({people, csrf, conc, perMin, pollMs, pollMax}) => {
  const H = {'content-type': 'application/json', 'x-csrftoken': csrf};
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const stamps = [];
  async function slot() {                       // at most perMin lookups in any 60 seconds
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
      if (!r.ok) throw {kind: 'http', status: r.status + ' ' + method + ' ' + url.split('?')[0].replace(/[0-9]{5,}/g, '<id>')};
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
      if (p.link) {
        const r = await call('POST', '/v2/services/search/person', {...base, link: p.link});
        found = (r.people || [])[0] || null;
      }
      if (!found && p.name) {
        const r = await call('POST', '/v2/services/search/person', {...base, name: p.name});
        const list = r.people || [];
        const want = (p.employer || '').toLowerCase().split(/[^a-z0-9]+/).filter(w => w.length > 2);
        found = list.find(x => want.some(w => (x.current_employer || '').toLowerCase().includes(w))) || (list.length === 1 ? list[0] : null);
      }
      if (!found) return {key: p.key, state: 'none'};
      let prof = null;
      if (found.has_pii) prof = (await call('GET', '/v1/profiles/' + found.id + '?pii=true&poll=true'))[0];
      if (!prof || prof.status !== 'complete') {
        await slot();
        await call('POST', '/v1/profileList/-1/lookup', {profile_ids: [found.id], tag_ids: []});
        for (let i = 0; i < pollMax; i++) {
          prof = (await call('GET', '/v1/profiles/' + found.id + '?pii=true&poll=true'))[0];
          if (prof && (prof.status === 'complete' || prof.status === 'failed')) break;
          await sleep(pollMs);
        }
      }
      return {key: p.key, state: prof && prof.status === 'complete' ? 'ok' : 'error', profile: prof, error: prof ? '' : 'no profile'};
    } catch (e) {
      if (e && (e.kind === 'login' || e.kind === 'blocked')) return {key: p.key, state: e.kind};
      return {key: p.key, state: 'error', error: e && e.kind ? e.kind + (e.status ? ' ' + e.status : '') : String(e).slice(0, 80)};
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
"""


def result_from_profile(prof: dict) -> ProviderResult:
    """A website profile has the same format as the paid API's: reuse its parser so both give the same result."""
    from app.providers.rocketreach import parse_profile
    res = parse_profile(prof)
    seen = {re.sub(r"\D", "", c.value)[-10:] for c in res.phones + res.company_phones}
    for op in prof.get("office_phones") or []:
        num = str((op.get("number") if isinstance(op, dict) else op) or "").strip()
        if num and re.sub(r"\D", "", num)[-10:] not in seen:
            g = op.get("grade") if isinstance(op, dict) else None
            res.company_phones.append(ContactValue(num, "valid" if str(g or "").upper() in ("A", "A-") else "unverified", g, "office"))
            seen.add(re.sub(r"\D", "", num)[-10:])
    if res.status == "not_found" and res.company_phones:
        res.status = "matched"
    res.credits_used, res.shape = 0, "website"
    return res


def _clean_link(url: str | None) -> str:
    url = (url or "").strip()
    return url if url and "/sales/" not in url and "linkedin.com/in/" in url else ""


# ------------------------------------------------------------------- log-in window
_login_state = {"status": "idle", "message": ""}  # idle | waiting | logged_in | failed


def login_status() -> dict:
    return dict(_login_state)


def start_login_window(wait_s: int = 600) -> dict:
    """Open Edge on the RocketReach login page in the background; remember the session once the user logs in."""
    ok, why = available()
    if not ok:
        return {"status": "failed", "message": why}
    if _login_state["status"] == "waiting":
        return login_status()
    if not _browser_lock.acquire(blocking=False):
        return {"status": "failed", "message": "The RocketReach browser window is busy (an enrichment run is using it)."}
    _login_state.update(status="waiting", message="Log in to RocketReach in the Edge window that just opened.")

    def work():
        try:
            from playwright.sync_api import sync_playwright
            profile_dir().mkdir(parents=True, exist_ok=True)
            with sync_playwright() as p:
                ctx = p.chromium.launch_persistent_context(str(profile_dir()), channel="msedge", headless=False)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(LOGIN, wait_until="domcontentloaded")
                end = time.time() + wait_s
                while time.time() < end:
                    try:
                        txt = page.inner_text("body")
                    except Exception:
                        txt = ""
                    if "login" not in page.url and "Log In" not in txt and "Sign Up" not in txt and txt:
                        _login_state.update(status="logged_in", message="Logged in to RocketReach. The window will close.")
                        page.wait_for_timeout(1500)
                        break
                    time.sleep(2)
                else:
                    _login_state.update(status="failed", message="Log-in window timed out. Try again.")
                ctx.close()
        except Exception as e:
            _login_state.update(status="failed", message="Could not open Edge (%s)." % type(e).__name__)
        finally:
            _browser_lock.release()

    threading.Thread(target=work, daemon=True).start()
    return login_status()
