"""RocketReach through its website instead of the API (optional; runs only on a PC with Microsoft Edge).

LeadDeck opens rocketreach.co/person?link=<LinkedIn URL> in an Edge window that uses its own browser profile,
so the admin logs in to RocketReach once and the session is remembered. The result card is read the way a person
would read it: name, company, title, and every email/phone link with its grade.

Guard rails: one browser at a time, a 4-8 second pause between people, and the run stops (ProviderError) when
the page shows a login screen or a bot check instead of results. Requires `pip install playwright`; it is not
installed on the hosted server, where this method reports itself as unavailable.
"""
from __future__ import annotations
import os
import pathlib
import random
import re
import threading
import time
from urllib.parse import quote
from app.providers.base import ContactValue, Provider, ProviderError, ProviderResult

SEARCH = "https://rocketreach.co/person?link={}&start=1&pageSize=10"
SEARCH_NAME = "https://rocketreach.co/person?name={}&current_employer={}&start=1&pageSize=10"
LOGIN = "https://rocketreach.co/login"
_browser_lock = threading.Lock()  # the browser profile can be open in only one window at a time

PERSONAL_DOMAINS = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "hotmail.com", "outlook.com", "live.com",
                    "icloud.com", "me.com", "aol.com", "protonmail.com", "proton.me", "rediffmail.com", "zoho.com", "gmx.com"}

# Runs in the page: one entry per email/phone link in the first result card, with the grade and label of its row.
_READ_CARD = r"""
card => {
  const q = (s) => card.querySelector(s);
  const out = { name: (q('#profile-name') || {}).innerText || '', company: '', title: '', location: '', contacts: [], noInfo: '' };
  const co = card.querySelector('a[href^="/company"] span'); if (co) out.company = co.innerText.trim();
  const ps = [...card.querySelectorAll('p')].map(p => p.innerText.trim()).filter(Boolean);
  const i = ps.indexOf(out.name.trim()); if (i >= 0 && ps[i + 1] && ps[i + 1] !== out.company) out.title = ps[i + 1];
  const loc = [...card.querySelectorAll('span')].map(s => s.innerText.trim()).find(s => /, [A-Z]{2}\b|, IN$/.test(s)); if (loc) out.location = loc;
  out.noInfo = card.innerText.includes('No valid contact information found') ? 'none' : '';
  for (const a of card.querySelectorAll('a[href^="mailto:"], a[href^="tel:"]')) {
    let row = a.parentElement, grade = '', label = '';
    while (row && row !== card) {
      const g = row.querySelector('[data-testid="contact-grade-text"]');
      if (g) { grade = g.innerText.trim(); const b = row.querySelector('button[title]'); label = b ? b.title : ''; break; }
      row = row.parentElement;
    }
    out.contacts.push({ href: a.getAttribute('href'), text: a.innerText.trim(), grade, label });
  }
  return out;
}
"""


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


def _grade_verification(g: str) -> str:
    g = (g or "").strip().upper()
    return "valid" if g in ("A", "A-") else "unknown" if g.startswith("B") else "unverified"


def _label_type(label: str, value: str, is_email: bool) -> str | None:
    lab = (label or "").lower()
    if is_email:
        if "personal" in lab:
            return "personal"
        if "work" in lab or "professional" in lab:
            return "work"
        return "personal" if value.split("@")[-1] in PERSONAL_DOMAINS else "work"
    for word, kind in (("mobile", "mobile"), ("direct", "direct dial"), ("office", "office"), ("company", "office"), ("hq", "office")):
        if word in lab:
            return kind
    return None


def parse_card(card: dict) -> ProviderResult:
    """Turn what _READ_CARD returned into a ProviderResult (pure; tested without a browser)."""
    emails, phones, company, seen = [], [], [], set()
    for c in card.get("contacts") or []:
        href = c.get("href") or ""
        if href.startswith("mailto:"):
            v = href[7:].split("?")[0].strip().lower()
            if "@" in v and v not in seen:
                seen.add(v)
                emails.append(ContactValue(v, _grade_verification(c.get("grade")), c.get("grade") or None, _label_type(c.get("label"), v, True)))
        elif href.startswith("tel:"):
            v = (c.get("text") or href[4:]).strip()
            key = re.sub(r"\D", "", v)[-10:]
            if key and key not in seen:
                seen.add(key)
                cv = ContactValue(v, _grade_verification(c.get("grade")), c.get("grade") or None, _label_type(c.get("label"), v, False))
                (company if cv.line_type == "office" else phones).append(cv)
    common = dict(matched_name=(card.get("name") or "").strip() or None, matched_employer=card.get("company") or None,
                  matched_title=card.get("title") or None, matched_location=card.get("location") or None, shape="website")
    if emails or phones or company:
        return ProviderResult("matched", emails, phones, company, credits_used=0, **common)
    return ProviderResult("not_found", shape="website")


class RocketReachWeb(Provider):
    name = "rocketreach-web"
    credits_per_lookup = 0  # website lookups are counted by RocketReach as unlimited lookups, not API credits

    def __init__(self, headless: bool = False, pause=(4.0, 8.0), sleep=time.sleep, timeout_s: float = 25.0):
        self.headless, self.pause, self._sleep, self.timeout_s = headless, pause, sleep, timeout_s
        self._pw = self._ctx = self._page = None
        self._looked = 0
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
        except Exception as e:
            self.close()
            raise ProviderError("Could not open Microsoft Edge for RocketReach (%s)." % type(e).__name__)
        return self._page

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
        self._looked = 0

    # ---------------------------------------------------------------- lookup
    def lookup(self, person: dict) -> ProviderResult:
        """Same matching as the API: a public LinkedIn URL first, otherwise name + current employer
        (Sales Navigator links such as linkedin.com/sales/lead/... cannot be searched on RocketReach)."""
        url = (person.get("linkedin_url") or "").strip()
        name, company = (person.get("full_name") or "").strip(), (person.get("company_name") or "").strip()
        if url and "/sales/" not in url:
            searches = [SEARCH.format(quote(url, safe=""))]
        elif name and company:
            short = re.split(r"[-–,(|/]| pvt| private| ltd| limited| inc| llc", company, flags=re.I)[0].strip()
            searches = [SEARCH_NAME.format(quote(name), quote(company))]
            if short and short.lower() != company.lower():
                searches.append(SEARCH_NAME.format(quote(name), quote(short)))  # "Wipro-Microsoft" -> "Wipro"
        else:
            return ProviderResult("error", error="no LinkedIn URL or name+company to match on")
        page = self._open()
        state = "none"
        for target in searches:
            if self._looked:
                self._sleep(random.uniform(*self.pause))
            self._looked += 1
            try:
                page.goto(target, wait_until="domcontentloaded")
            except Exception as e:
                return ProviderResult("error", error="page did not load (%s)" % type(e).__name__)
            state = self._wait_for_results(page)
            if state != "none":
                break
        if state == "login":
            raise ProviderError("Not logged in to RocketReach in LeadDeck's browser. An admin can click 'Log in to RocketReach' on the Sync page.")
        if state == "blocked":
            raise ProviderError("RocketReach showed a bot check. Stopped so the account is not flagged; open RocketReach yourself, then try again later.")
        if state == "none":
            return ProviderResult("not_found", shape="website")
        if state == "timeout":
            return ProviderResult("error", error="RocketReach results did not load in time")
        card = page.locator("[data-profile-card-id]").first
        card = self._reveal(page, card)
        try:  # 'View More' reveals the extra emails/phones ("+1 phone")
            more = card.get_by_text("View More", exact=True)
            if more.count():
                more.first.click(timeout=3000)
                page.wait_for_timeout(800)
        except Exception:
            pass
        try:
            data = card.evaluate(_READ_CARD)
        except Exception as e:
            return ProviderResult("error", error="could not read the result card (%s)" % type(e).__name__)
        return parse_card(data)

    def _reveal(self, page, card):
        """New people show masked contacts (+91 91004 6XXXX) behind 'Get Contact Info'. On this plan that click is
        an unlimited lookup (no Person Export). Click it, wait until real email/phone links appear (or RocketReach
        says it has none); if the card is still loading, reload the search once (the reveal is kept). Returns the card."""
        try:
            btn = card.get_by_text("Get Contact Info", exact=True)
            visible = [btn.nth(i) for i in range(btn.count()) if btn.nth(i).is_visible()]
            if not visible:
                return card
            visible[0].click(timeout=5000)
        except Exception:
            return card
        if self._wait_revealed(page):
            return page.locator("[data-profile-card-id]").first
        try:
            page.reload(wait_until="domcontentloaded")
            if self._wait_for_results(page) == "card":
                self._wait_revealed(page)
        except Exception:
            pass
        return page.locator("[data-profile-card-id]").first

    def _wait_revealed(self, page) -> bool:
        end = time.time() + self.timeout_s
        while time.time() < end:
            page.wait_for_timeout(1000)
            try:
                card = page.locator("[data-profile-card-id]").first
                txt = card.inner_text()
                links = card.evaluate("""c => [...c.querySelectorAll('a[href^="mailto:"],a[href^="tel:"]')].map(a => a.innerText)""")
            except Exception:
                continue
            if "Get Contact Info" in txt:
                continue
            if any(l and "X" not in l.upper().replace("MAILTO", "") for l in links) or "No valid contact information found" in txt:
                page.wait_for_timeout(500)
                return True
        return False

    empty_wait_s = 6.0

    def _wait_for_results(self, page) -> str:
        end, empty_since = time.time() + self.timeout_s, None
        while time.time() < end:
            try:
                if page.locator("[data-profile-card-id]").count():
                    return "card"
                text = page.inner_text("body")
            except Exception:
                text = ""
            low = text.lower()
            if "already have an account? log in" in low or "create your free account" in low or "/login" in page.url:
                return "login"
            if "captcha" in low or "verify you are human" in low or "unusual activity" in low:
                return "blocked"
            if re.search(r"\b0 results?\b|no results found", low):
                # the page says "0 results" for a moment while it is still searching: trust it only once it stays
                empty_since = empty_since or time.time()
                if time.time() - empty_since >= self.empty_wait_s:
                    return "none"
            else:
                empty_since = None
            page.wait_for_timeout(700)
        return "timeout"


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
