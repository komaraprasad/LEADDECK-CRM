"""Enrichment orchestration: eligibility, estimate, capped run, contact points, ledger, compliance."""
from __future__ import annotations
import re
from backend.db import Database, now_iso
from backend.leads import campaign_person_ids
from backend.normalize import normalize_name
from backend.providers.base import Provider, ProviderError, ProviderResult

_RANK = {"valid": 3, "unknown": 2, "unverified": 1, "invalid": 0}
_GRADE = {"A": 5, "A-": 4, "B": 3, "C": 2, "D": 1, "F": 0}


def _tokens(s: str | None) -> set[str]:
    return {t for t in normalize_name(s).replace(".", " ").replace(",", " ").split() if len(t) > 1}


def check_identity(person: dict, res: ProviderResult) -> tuple[bool, str | None]:
    """Wrong-person guard. Returns (is_same_person, note). A name that shares no word with ours is a mismatch;
    a different employer alone is only a note (people change jobs)."""
    if not res.matched_name:
        return True, None  # the provider gave no name to compare: cannot disprove
    ours, theirs = _tokens(person.get("full_name")), _tokens(res.matched_name)
    if ours and theirs and not (ours & theirs):
        return False, "name mismatch: provider returned a different person"
    note = None
    co, pe = _tokens(person.get("company_name")), _tokens(res.matched_employer)
    if co and pe and not (co & pe):
        note = f"employer differs from our record: provider lists {str(res.matched_employer).strip()[:80]} (job change or wrong match): review"
    return True, note


def _people(db: Database, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    ph = ",".join("?" for _ in ids)
    return db.query("SELECT p.id, p.full_name, p.linkedin_url, p.email, p.phone, p.do_not_contact, c.name AS company_name "
                    f"FROM people p LEFT JOIN companies c ON c.id = p.company_id WHERE p.id IN ({ph}) ORDER BY p.id", ids)


def eligible(db: Database, cid: int, provider: Provider, person_ids: list[int] | None = None, include_done: bool = False) -> dict:
    """Split a campaign into people we may look up and people we skip (with the reason)."""
    ids = campaign_person_ids(db, cid)
    if person_ids is not None:
        ids = [i for i in ids if i in set(person_ids)]
    people = _people(db, ids)
    done = {r["person_id"] for r in db.query(
        "SELECT person_id FROM enrichment_items WHERE provider=? AND status IN ('matched','not_found','mismatch')", (provider.name,))}
    has_valid = {r["person_id"] for r in db.query("SELECT person_id FROM contact_points WHERE kind='email' AND verification='valid'")}
    todo, skipped = [], {"do_not_contact": 0, "already_enriched": 0, "has_verified_email": 0, "cannot_match": 0}
    for p in people:
        if p["do_not_contact"]:
            skipped["do_not_contact"] += 1
        elif p["id"] in done and not include_done:
            skipped["already_enriched"] += 1
        elif p["id"] in has_valid and not include_done:
            skipped["has_verified_email"] += 1
        elif not (p["linkedin_url"] or (p["full_name"] and p["company_name"] and not getattr(provider, "needs_linkedin_url", False))):
            skipped["cannot_match"] += 1
        else:
            todo.append(p)
    return {"people": todo, "skipped": skipped, "total": len(people)}


def estimate(db: Database, cid: int, provider: Provider, lead_cap: int | None = None, person_ids: list[int] | None = None, include_done: bool = False) -> dict:
    e = eligible(db, cid, provider, person_ids, include_done)
    n = len(e["people"]) if not lead_cap else min(len(e["people"]), lead_cap)
    return {"provider": provider.name, "configured": provider.configured(), "campaign_leads": e["total"],
            "eligible": len(e["people"]), "would_look_up": n, "estimated_credits": provider.estimate(n), "skipped": e["skipped"]}


# Free/personal mailbox domains. On a tie, a work address beats these (B2B outreach should go to the work inbox).
PERSONAL_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "ymail.com", "rocketmail.com",
    "outlook.com", "hotmail.com", "live.com", "msn.com", "hotmail.co.in", "live.in", "outlook.in",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "pm.me",
    "rediffmail.com", "zoho.com", "zohomail.com", "zohomail.in", "gmx.com", "gmx.net", "mail.com",
    "yandex.com", "yandex.ru", "tutanota.com", "fastmail.com", "hey.com",
})


def _domain(value: str | None) -> str:
    """'https://www.Acme.com/x' or 'a@Acme.com' -> 'acme.com'."""
    v = (value or "").strip().lower()
    if "@" in v:
        v = v.rsplit("@", 1)[1]
    v = v.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return v[4:] if v.startswith("www.") else v


def is_personal_email(value: str | None, label: str | None = None) -> bool:
    """A personal mailbox: on a personal domain, or labelled personal by the provider."""
    return _domain(value) in PERSONAL_EMAIL_DOMAINS or (label or "").lower() == "personal"


def split_valid_emails(points: list[dict]) -> tuple[set[int], set[int]]:
    """(people with a valid work email, people whose only valid email is personal) from contact_points rows.
    The one definition behind "Valid email" and "Personal email only" on campaigns, Analytics and exports."""
    work, personal = set(), set()
    for c in points:
        if c["kind"] == "email" and c["verification"] == "valid":
            (personal if is_personal_email(c["value"], c["line_type"]) else work).add(c["person_id"])
    return work, personal - work


def _email_pref(value: str | None, company_domain: str, label: str | None = None) -> int:
    """2 = on the lead's company domain (or a subdomain), 1 = other work domain, 0 = personal mailbox
    (a personal domain, or one the provider itself labelled personal)."""
    d = _domain(value)
    if company_domain and (d == company_domain or d.endswith("." + company_domain)):
        return 2
    return 0 if is_personal_email(value, label) else 1


# Words that say nothing about which company it is, so they never prove that a domain belongs to it.
_GENERIC_WORDS = frozenset("the and of for inc llc llp ltd limited pvt private gmbh corp corporation company group holdings plc global "
                           "international india technologies technology tech solutions solution services service systems software consulting".split())


def _domain_fits(domain: str, company_domain: str, company_name: str | None) -> bool:
    """Could this email domain be the company's? Same site, or a domain that resembles the name (drimco.net for DRIMCO GmbH,
    tcs.com for Tata Consultancy Services). Deliberately generous: only a clearly different domain should be flagged."""
    if company_domain and (domain == company_domain or domain.endswith("." + company_domain) or company_domain.endswith("." + domain)):
        return True
    labels = lambda d: [re.sub(r"[^a-z0-9]", "", x) for x in d.split(".")[:-1] if x not in ("co", "com", "org", "net", "ac", "edu", "gov", "mail", "www")]
    mine = labels(domain)
    if set(mine) & {x for x in labels(company_domain) if len(x) > 2}:
        return True
    words = re.findall(r"[a-z0-9]+", normalize_name(company_name))
    if not words:
        return True  # nothing to compare with: cannot say it is wrong
    key = [w for w in words if w not in _GENERIC_WORDS] or words
    initials = {"".join(w[0] for w in ws) for ws in (words, key) if len(ws) > 1}
    whole = "".join(words)
    return any((len(x) > 2 and x in whole) or any(len(w) > 2 and w in x for w in key) or "".join(key) in x
               or any(x == i or (len(i) > 2 and x.startswith(i)) for i in initials) for x in mine)


# First part of an email host that belongs to a job board or mailing system, not to a person's mailbox.
SYSTEM_EMAIL_LABELS = frozenset("greenhouse lever workable ashby smartrecruiters jobs careers mail email noreply notify bounce mg em".split())
_SECOND_LEVEL = ("co", "com", "org", "net", "ac", "edu", "gov")   # example.co.in is a company's own domain, not a subdomain


def is_system_email_host(domain: str) -> bool:
    """greenhouse.acme.com -> True. Only in front of a company's domain: lever.co and jobs.co.in are domains themselves."""
    first, *rest = domain.split(".")
    return first in SYSTEM_EMAIL_LABELS and len(rest) >= 2 and not (len(rest) == 2 and rest[0] in _SECOND_LEVEL)


def phone_looks_valid(value: str | None) -> bool:
    """Could this number be dialled? Checks length and structure only, not whether it is in use.
    India (+91): 10 digits (a mobile, or area code + number), or a 1800/1860 toll-free number. Others: 8-15 digits (E.164)."""
    number = re.split(r"(?i)\s*(?:ext|x|#)", value or "", maxsplit=1)[0].strip()
    digits = re.sub(r"\D", "", number)
    if not (number.startswith("+91") or number.startswith("0091")):
        return 8 <= len(digits) <= 15
    national = digits[4:] if number.startswith("00") else digits[2:]
    if national.startswith("0"):
        national = national[1:]   # the 0 dialled inside India: "+91 (0)80 ..."
    if national.startswith(("1800", "1860")):
        return len(national) in (10, 11)
    return len(national) == 10 and national[0] != "0"


def contact_doubts(db: Database, ids: list[int]) -> dict[int, str]:
    """{person_id: why} for leads whose main email or phone (the ones shown and exported) should be checked before use:
    an email away from the company's domain or on a system address, a phone number that cannot be right.
    A personal mailbox is normal for a candidate, so it is mentioned only for other leads."""
    if not ids:
        return {}
    ph = ",".join("?" for _ in ids)
    found: dict[int, str] = {}
    office: dict[int, str] = {}
    for c in db.query(f"SELECT person_id, kind, value, is_primary FROM contact_points WHERE kind IN ('email','company_phone') AND verification <> 'invalid' "
                      f"AND person_id IN ({ph}) ORDER BY person_id, is_primary DESC, id", ids):
        if c["kind"] == "email":
            found.setdefault(c["person_id"], c["value"])
        elif c["is_primary"]:
            office[c["person_id"]] = c["value"]
    out = {}
    for p in db.query("SELECT p.id, p.email, p.phone, p.lead_type, c.name, c.domain, c.website FROM people p LEFT JOIN companies c ON c.id = p.company_id "
                      f"WHERE p.id IN ({ph})", ids):
        why = []
        email = (p["email"] or "").strip() or found.get(p["id"], "")
        d = _domain(email) if "@" in email else ""
        if d and not _domain_fits(d, _domain(p["domain"] or p["website"]), p["name"]):
            if d not in PERSONAL_EMAIL_DOMAINS:
                why.append(f"main email is at {d}, which does not look like {str(p['name']).strip()[:80]}: check before using")
            elif p["lead_type"] != "candidate":
                why.append(f"main email is a personal address ({d})")
        if is_system_email_host(d):
            why.append(f"email subdomain looks like a job-board or system address ({d})")
        for label, number in (("phone", (p["phone"] or "").strip()), ("company phone", office.get(p["id"], ""))):
            if number and not phone_looks_valid(number):
                why.append(f"{label} number looks invalid ({number}): check before calling")
        if why:
            out[p["id"]] = "; ".join(why)
    return out


def _best_first(cps: list[dict], company_domain: str = "") -> list[dict]:
    return sorted(cps, key=lambda c: (_RANK.get(c["verification"], 0), _GRADE.get((c.get("provider_grade") or "").upper(), -1),
                                      _email_pref(c["value"], company_domain, c.get("line_type")) if c.get("kind") == "email" else 0), reverse=True)


def _company_domain(db: Database, pid: int) -> str:
    c = db.one("SELECT c.domain, c.website FROM people p LEFT JOIN companies c ON c.id = p.company_id WHERE p.id=?", (pid,))
    return _domain((c or {}).get("domain") or (c or {}).get("website"))


def _pick_primary(db: Database, pid: int, kind: str, company_domain: str) -> None:
    """Mark the best contact point primary and fill the person's field. The person's email is replaced only when blank
    or when it was the previous enrichment primary (i.e. we set it); an email from a tool or a user is never overwritten."""
    old = db.one("SELECT value FROM contact_points WHERE person_id=? AND kind=? AND is_primary=1", (pid, kind))
    cps = _best_first(db.query("SELECT * FROM contact_points WHERE person_id=? AND kind=?", (pid, kind)), company_domain)
    db.execute("UPDATE contact_points SET is_primary=0 WHERE person_id=? AND kind=?", (pid, kind))
    if not cps or cps[0]["verification"] == "invalid":
        return
    db.update("contact_points", cps[0]["id"], {"is_primary": 1})
    cur = db.one("SELECT email, phone FROM people WHERE id=?", (pid,))
    if kind == "email" and cps[0]["verification"] == "valid":
        ours = old is not None and cur["email"] == old["value"]
        if not cur["email"] or (ours and cur["email"] != cps[0]["value"]):
            db.update("people", pid, {"email": cps[0]["value"]})
    if kind == "phone" and not cur["phone"]:
        db.update("people", pid, {"phone": cps[0]["value"]})


def _store(db: Database, person: dict, provider: Provider, res: ProviderResult) -> None:
    ts = now_iso()
    # a lead a tool gave only as a profile link (no name/title): take them from the matched profile, blanks only
    cur = db.one("SELECT full_name, title, location FROM people WHERE id=?", (person["id"],))
    fill = {}
    if not (cur["full_name"] or "").strip() and (res.matched_name or "").strip():
        fill.update(full_name=res.matched_name.strip(), name_key=normalize_name(res.matched_name) or None)
    if not (cur["title"] or "").strip() and (getattr(res, "matched_title", None) or "").strip():
        fill["title"] = res.matched_title.strip()
    if not (cur["location"] or "").strip() and (getattr(res, "matched_location", None) or "").strip():
        fill["location"] = res.matched_location.strip()
    if fill:
        db.update("people", person["id"], fill)
    for kind, vals in (("email", res.emails), ("phone", res.phones), ("company_phone", res.company_phones)):
        for v in vals:
            row = db.one("SELECT * FROM contact_points WHERE person_id=? AND kind=? AND value=?", (person["id"], kind, v.value))
            if row is None:
                db.insert("contact_points", {"person_id": person["id"], "kind": kind, "value": v.value, "provider": provider.name,
                                             "provider_grade": v.grade, "verification": v.verification,
                                             "verified_at": ts if v.verification in ("valid", "invalid") else None, "found_at": ts,
                                             "line_type": getattr(v, "line_type", None)})
            else:
                if _RANK.get(v.verification, 0) > _RANK.get(row["verification"], 0):
                    db.update("contact_points", row["id"], {"verification": v.verification, "provider_grade": v.grade, "verified_at": ts})
                if getattr(v, "line_type", None) and not row.get("line_type"):
                    db.update("contact_points", row["id"], {"line_type": v.line_type})
    dom = _company_domain(db, person["id"])
    for kind in ("email", "phone", "company_phone"):
        _pick_primary(db, person["id"], kind, dom)


def run_enrichment(db: Database, provider: Provider, cid: int, credit_cap: int, lead_cap: int, user: str = "",
                   person_ids: list[int] | None = None, include_done: bool = False) -> dict:
    if not provider.configured():
        raise ProviderError("The %s API key is not set." % provider.name)
    e = eligible(db, cid, provider, person_ids, include_done)
    todo = e["people"][: max(0, lead_cap)]
    run_id = db.insert("enrichment_runs", {"campaign_id": cid, "provider": provider.name, "status": "running",
                                           "estimated_credits": provider.estimate(len(todo)), "credit_cap": credit_cap,
                                           "lead_cap": lead_cap, "created_by": user, "started": now_iso(),
                                           "skipped": sum(e["skipped"].values())})
    try:
        used, matched, not_found, errors, mismatched, status, note = _lookup_all(db, provider, todo, run_id, credit_cap)
    finally:
        close = getattr(provider, "close", None)
        if close:
            close()  # the website method shuts its browser window after each run
    with db.transaction():
        if used:
            db.insert("credit_ledger", {"provider": provider.name, "run_id": run_id, "credits": used,
                                        "note": "credits counted by LeadDeck (1 per lookup that returned data); compare with your provider account",
                                        "created_at": now_iso()})
        db.update("enrichment_runs", run_id, {"status": status, "credits_used": used, "matched": matched, "not_found": not_found,
                                              "errors": errors + mismatched, "finished": now_iso(), "note": note or getattr(provider, "notice", "") or (f"{mismatched} lookup(s) returned a different person and were not saved" if mismatched else None)})
    return db.one("SELECT * FROM enrichment_runs WHERE id=?", (run_id,))


def _lookup_all(db: Database, provider: Provider, todo: list[dict], run_id: int, credit_cap: int):
    used = matched = not_found = errors = mismatched = 0
    status, note = "ok", None
    for p in todo:
        if used + provider.credits_per_lookup > credit_cap:
            status, note = "capped", "stopped before exceeding the credit cap"
            break
        try:
            res = provider.lookup(p)
        except ProviderError as ex:  # key/plan/rate-limit problems repeat for every person: stop the run
            status, note = "failed", str(ex)
            break
        except Exception as ex:
            res = ProviderResult("error", error="%s" % type(ex).__name__)
        used += res.credits_used
        kind = record_one(db, provider, p, res, run_id)
        matched += kind == "matched"; not_found += kind == "not_found"; mismatched += kind == "mismatch"; errors += kind == "error"
    return used, matched, not_found, errors, mismatched, status, note


def record_one(db: Database, provider: Provider, p: dict, res: ProviderResult, run_id: int) -> str:
    """Save one lookup result exactly the same way for every method (API or browser extension). Returns its status."""
    item_note = None
    if res.status == "matched":
        same, item_note = check_identity(p, res)
        if not same:
            res = ProviderResult("mismatch", credits_used=res.credits_used, error=item_note, shape=res.shape)
    if res.status not in ("matched", "not_found", "mismatch"):
        res.status = "error"
    with db.transaction():
        if res.status == "matched":
            _store(db, p, provider, res)
        from backend import crm
        crm.ensure_lead(db, p["id"])
        db.insert("enrichment_items", {"run_id": run_id, "person_id": p["id"], "provider": provider.name, "status": res.status,
                                       "credits_used": res.credits_used, "error": res.error, "raw_shape": res.shape, "match_note": item_note, "created_at": now_iso()})
        crm.refresh_readiness(db, p["id"])
    return res.status


# ------------------------------------------------- runs done by the user's browser extension
HELPER_STALE_MIN = 15  # a browser run with no progress for this long is marked failed
RESUME_S = 90          # a browser run silent this long is handed back to the same user's extension (it resumes)
MAX_RUN_MIN = 30       # and a run is never retried for longer than this in total


def queue_run(db: Database, provider: Provider, cid: int, lead_cap: int, user: str = "",
              person_ids: list[int] | None = None, include_done: bool = False) -> dict:
    import json
    e = eligible(db, cid, provider, person_ids, include_done)
    todo = [p["id"] for p in e["people"][: max(0, lead_cap)]]
    run_id = db.insert("enrichment_runs", {"campaign_id": cid, "provider": provider.name, "status": "queued", "estimated_credits": 0,
                                           "credit_cap": 0, "lead_cap": lead_cap, "created_by": user, "started": now_iso(),
                                           "skipped": sum(e["skipped"].values()), "queue": json.dumps(todo),
                                           "note": "waiting for your LeadDeck extension" if todo else "nobody to look up"})
    if not todo:
        db.update("enrichment_runs", run_id, {"status": "ok", "finished": now_iso()})
    return db.one("SELECT * FROM enrichment_runs WHERE id=?", (run_id,))


def claim_next(db: Database, owner: str | None = None) -> dict | None:
    """Give the extension its user's oldest queued run (and fail runs whose browser stopped reporting)."""
    import json
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=HELPER_STALE_MIN)).isoformat(timespec="seconds")
    too_old = (datetime.now(timezone.utc) - timedelta(minutes=MAX_RUN_MIN)).isoformat(timespec="seconds")
    db.execute("UPDATE enrichment_runs SET status='failed', finished=?, note='the browser extension stopped reporting' "
               "WHERE status='running' AND queue IS NOT NULL AND (COALESCE(progress_at, started) < ? OR started < ?)", (now_iso(), cutoff, too_old))
    if owner is None:
        run = db.one("SELECT * FROM enrichment_runs WHERE status='queued' AND queue IS NOT NULL ORDER BY id LIMIT 1")
    else:
        run = db.one("SELECT * FROM enrichment_runs WHERE status='queued' AND queue IS NOT NULL AND created_by=? ORDER BY id LIMIT 1", (owner,))
        if not run:  # the browser stopped mid-run (closed, or the extension was paused): give it back and resume
            silent = (datetime.now(timezone.utc) - timedelta(seconds=RESUME_S)).isoformat(timespec="seconds")
            run = db.one("SELECT * FROM enrichment_runs WHERE status='running' AND queue IS NOT NULL AND created_by=? "
                         "AND COALESCE(progress_at, started) < ? ORDER BY id LIMIT 1", (owner, silent))
    if not run:
        return None
    db.update("enrichment_runs", run["id"], {"status": "running", "progress_at": now_iso(), "note": "your browser is looking people up"})
    done = {r["person_id"] for r in db.query("SELECT person_id FROM enrichment_items WHERE run_id=?", (run["id"],))}
    ids = [i for i in json.loads(run["queue"] or "[]") if i not in done]
    people = {p["id"]: p for p in _people(db, ids)}
    return {"run_id": run["id"], "people": [{k: people[i].get(k) for k in ("id", "full_name", "linkedin_url", "company_name")} for i in ids if i in people]}


def helper_result(db: Database, provider: Provider, run_id: int, person_id: int, res: ProviderResult) -> str:
    import json
    run = db.one("SELECT * FROM enrichment_runs WHERE id=?", (run_id,))
    if not run or run["status"] != "running" or not run["queue"]:
        raise ValueError("this run is not running")
    if person_id not in json.loads(run["queue"]):
        raise ValueError("this person is not part of the run")
    if db.one("SELECT 1 AS x FROM enrichment_items WHERE run_id=? AND person_id=?", (run_id, person_id)):
        return "duplicate"
    p = (_people(db, [person_id]) or [None])[0]
    if not p:
        raise ValueError("person not found")
    res.credits_used = 0
    kind = record_one(db, provider, p, res, run_id)
    col = {"matched": "matched", "not_found": "not_found"}.get(kind, "errors")
    db.execute(f"UPDATE enrichment_runs SET {col} = {col} + 1, progress_at=? WHERE id=?", (now_iso(), run_id))
    return kind


def helper_finish(db: Database, run_id: int, status: str, note: str | None = None) -> dict:
    run = db.one("SELECT * FROM enrichment_runs WHERE id=?", (run_id,))
    if not run or run["status"] != "running":
        raise ValueError("this run is not running")
    status = status if status in ("ok", "failed") else "failed"
    mism = db.one("SELECT COUNT(*) AS n FROM enrichment_items WHERE run_id=? AND status='mismatch'", (run_id,))["n"]
    db.update("enrichment_runs", run_id, {"status": status, "finished": now_iso(), "progress_at": now_iso(),
                                          "note": (note or "")[:500] or (f"{mism} lookup(s) returned a different person and were not saved" if mism else None)})
    return db.one("SELECT * FROM enrichment_runs WHERE id=?", (run_id,))


# ---------------------------------------------------------------- compliance
def set_do_not_contact(db: Database, pid: int, flag: bool, reason: str | None = None) -> None:
    if not db.one("SELECT 1 AS x FROM people WHERE id=?", (pid,)):
        raise KeyError(pid)
    db.update("people", pid, {"do_not_contact": 1 if flag else 0, "dnc_reason": (reason or "").strip() or None if flag else None})
    if db.one("SELECT 1 AS x FROM crm_leads WHERE person_id=?", (pid,)):
        from backend import crm
        crm.refresh_readiness(db, pid)


def erase_person(db: Database, pid: int) -> None:
    """Delete a person and everything linked to them; remember the profile URL so a later sync cannot recreate them."""
    row = db.one("SELECT linkedin_url FROM people WHERE id=?", (pid,))
    if not row:
        raise KeyError(pid)
    with db.transaction():
        if row["linkedin_url"]:
            db.execute("INSERT INTO erasures (linkedin_url, erased_at) VALUES (?, ?) ON CONFLICT (linkedin_url) DO NOTHING", (row["linkedin_url"], now_iso()))
        for t in ("contact_points", "enrichment_items", "campaign_leads", "lead_sources", "crm_leads", "notes", "tasks", "lead_events"):
            db.execute(f"DELETE FROM {t} WHERE person_id=?", (pid,))
        db.execute("DELETE FROM people WHERE id=?", (pid,))


# --------------------------------------------------------------------- stats
def campaign_stats(db: Database, cid: int, provider_name: str | None = None) -> dict:
    """Measured results for one campaign: what the provider found, and what it cost per useful contact."""
    ids = campaign_person_ids(db, cid)
    out = {"campaign_leads": len(ids), "looked_up": 0, "matched": 0, "not_found": 0, "errors": 0, "wrong_person": 0, "needs_review": 0, "credits_used": 0,
           "with_valid_email": 0, "personal_email_only": 0, "with_direct_phone": 0, "company_phone_only": 0, "no_phone_at_all": 0,
           "credits_per_valid_email": None, "match_rate": None, "valid_email_rate": None, "direct_phone_rate": None}
    if not ids:
        return out
    ph = ",".join("?" for _ in ids)
    q = f"SELECT person_id, status, credits_used, match_note FROM enrichment_items WHERE person_id IN ({ph})"
    params = list(ids)
    if provider_name:
        q, params = q + " AND provider=?", params + [provider_name]
    latest: dict[int, dict] = {}
    for r in db.query(q + " ORDER BY id", params):  # last lookup per person decides status; credits add up
        prev = latest.get(r["person_id"], {"credits": 0})
        latest[r["person_id"]] = {"status": r["status"], "credits": prev["credits"] + (r["credits_used"] or 0), "review": bool(r["match_note"]) and r["status"] == "matched"}
    out["looked_up"] = len(latest)
    out["credits_used"] = sum(v["credits"] for v in latest.values())
    for v in latest.values():
        key = {"matched": "matched", "not_found": "not_found", "mismatch": "wrong_person"}.get(v["status"], "errors")
        out[key] += 1
    looked = list(latest)
    doubts = contact_doubts(db, [pid for pid, v in latest.items() if v["status"] == "matched"])
    out["needs_review"] = sum(1 for pid, v in latest.items() if v["review"] or pid in doubts)   # the same leads as the export's Needs Review
    if not looked:   # leads, but none looked up yet: all zeros ("IN ()" is not valid SQL)
        return out
    lph = ",".join("?" for _ in looked)
    kinds: dict[int, set] = {}
    points = db.query(f"SELECT person_id, kind, value, line_type, verification FROM contact_points WHERE person_id IN ({lph})", looked)
    for c in points:
        kinds.setdefault(c["person_id"], set()).add(c["kind"])
    work, personal = split_valid_emails(points)
    out["with_valid_email"], out["personal_email_only"] = len(work), len(personal)
    for pid in looked:
        k = kinds.get(pid, set())
        out["with_direct_phone"] += "phone" in k
        out["company_phone_only"] += ("company_phone" in k and "phone" not in k)
        out["no_phone_at_all"] += not ({"phone", "company_phone"} & k)
    n = out["looked_up"]
    if n:
        out["match_rate"] = round(out["matched"] / n, 3)
        out["valid_email_rate"] = round(out["with_valid_email"] / n, 3)
        out["direct_phone_rate"] = round(out["with_direct_phone"] / n, 3)
    if out["with_valid_email"]:
        out["credits_per_valid_email"] = round(out["credits_used"] / out["with_valid_email"], 2)
    return out
