"""Enrichment orchestration: eligibility, estimate, capped run, contact points, ledger, compliance."""
from __future__ import annotations
from backend import contact_quality as CQ
from backend.db import Database, now_iso
from backend.leads import campaign_person_ids
from backend.normalize import normalize_name
from backend.providers.base import Provider, ProviderError, ProviderResult

_RANK = {"valid": 3, "unknown": 2, "unverified": 1, "invalid": 0}   # a stored check is only ever replaced by a stronger one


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
    done = {r["person_id"]: r["status"] for r in db.query(   # the latest answer per person
        "SELECT person_id, status FROM enrichment_items WHERE provider=? AND status IN ('matched','not_found','mismatch') ORDER BY id", (provider.name,))}
    has_valid = {r["person_id"] for r in db.query("SELECT person_id FROM contact_points WHERE kind='email' AND verification='valid'")}
    missed = 0   # of the already looked up: RocketReach did not find them then
    todo, skipped = [], {"do_not_contact": 0, "already_enriched": 0, "has_verified_email": 0, "cannot_match": 0}
    for p in people:
        if p["do_not_contact"]:
            skipped["do_not_contact"] += 1
        elif p["id"] in done and not include_done:
            skipped["already_enriched"] += 1
            missed += done[p["id"]] == "not_found"
        elif p["id"] in has_valid and not include_done:
            skipped["has_verified_email"] += 1
        elif not (p["linkedin_url"] or (p["full_name"] and p["company_name"] and not getattr(provider, "needs_linkedin_url", False))):
            skipped["cannot_match"] += 1
        else:
            todo.append(p)
    return {"people": todo, "skipped": skipped, "skipped_not_found": missed, "total": len(people)}


def estimate(db: Database, cid: int, provider: Provider, lead_cap: int | None = None, person_ids: list[int] | None = None, include_done: bool = False) -> dict:
    e = eligible(db, cid, provider, person_ids, include_done)
    n = len(e["people"]) if not lead_cap else min(len(e["people"]), lead_cap)
    return {"provider": provider.name, "configured": provider.configured(), "campaign_leads": e["total"],
            "eligible": len(e["people"]), "would_look_up": n, "estimated_credits": provider.estimate(n), "skipped": e["skipped"],
            "skipped_not_found": e["skipped_not_found"]}


def _pick_primary(db: Database, pid: int, kind: str) -> None:
    """Mark the best contact point primary and fill the person's field. The person's email is replaced only when blank
    or when it was the previous enrichment primary (i.e. we set it); an email from a tool or a user is never overwritten."""
    old = db.one("SELECT value FROM contact_points WHERE person_id=? AND kind=? AND is_primary=1", (pid, kind))
    cps = db.query("SELECT * FROM contact_points WHERE person_id=? AND kind=? ORDER BY id", (pid, kind))
    if kind == "email":
        who = CQ.load(db, [pid])[pid]
        best = CQ.choose_primary_email(cps, who["company_name"], who["company_website"], who["full_name"])
    else:
        best = CQ.choose_primary_phone(cps)
    db.execute("UPDATE contact_points SET is_primary=0 WHERE person_id=? AND kind=?", (pid, kind))
    if not best:
        return
    db.update("contact_points", best["id"], {"is_primary": 1})
    cur = db.one("SELECT email, phone FROM people WHERE id=?", (pid,))
    if kind == "email":
        ours = old is not None and cur["email"] == old["value"]
        if (not cur["email"] and best["verification"] == "valid") or (ours and cur["email"] != best["value"]):
            db.update("people", pid, {"email": best["value"]})
    if kind == "phone" and not cur["phone"]:
        db.update("people", pid, {"phone": best["value"]})


def recheck_contacts(db: Database, apply: bool = False, actor: str = "system") -> list[dict]:
    """Apply today's rules to leads looked up earlier, from stored data only (no lookups). Returns every change as
    {lead, name, company, email, field, old, new, reason}; nothing is written unless apply=True. Running it again changes nothing.
      - main email: only one that came from enrichment is ever replaced, never one a tool gave; all addresses are kept
      - stage: only Ready -> Enriched, when the lead has no verified email at its company. No other stage is touched
      - quality, score and valid email kind are computed when shown, so they are reported here but not stored
    Each write is logged in the lead's timeline."""
    from backend import crm
    leads = CQ.load(db)
    ready = {r["person_id"]: r["id"] for r in db.query("SELECT id, person_id FROM crm_leads WHERE stage='ready'")}
    swaps = {}
    for pid, x in leads.items():
        stored, cps = (x["email"] or "").strip(), [c for c in x["points"] if c["kind"] == "email"]
        best = CQ.choose_primary_email(cps, x["company_name"], x["company_website"], x["full_name"])
        if not best or best["value"].lower() == stored.lower():
            continue
        if (stored and any(c["value"].lower() == stored.lower() for c in cps)) or (not stored and best["verification"] == "valid"):
            swaps[pid] = best
    if swaps:   # leave an address alone when a tool gave it too
        for s in db.query(f"SELECT person_id, raw_payload FROM lead_sources WHERE person_id IN ({CQ.id_list(swaps)})"):
            stored = (leads[s["person_id"]]["email"] or "").strip().lower()
            if stored and stored in (s["raw_payload"] or "").lower():
                swaps.pop(s["person_id"], None)
    changes, todo = [], []
    for pid, x in sorted(leads.items()):
        a = x["contact"]
        b = CQ.assess({**x, "email": swaps[pid]["value"]}) if pid in swaps else a
        demote = pid in ready and not b["verified_work_email"]
        if pid not in swaps and not demote:
            continue
        diff = [(f, o, n) for f, o, n in (("main email", x["email"] or "", b["email"]), *((k, a[k], b[k]) for k in ("valid_email_kind", "quality", "score")),
                                          ("stage", "ready" if demote else "", "enriched" if demote else "")) if o != n]
        # `email` is the main one after the change; `reason` lets a person judge each change before applying it
        why = lambda f: CQ.why_no_work_email(b, x) if f == "stage" else "a better address is already saved for this lead" if f == "main email" else "follows from the new main email"
        changes += [{"lead": pid, "name": x["full_name"] or "", "company": x["company_name"] or "", "email": b["email"], "field": f, "old": o, "new": n,
                     "reason": why(f)} for f, o, n in diff]
        todo.append((pid, demote, diff))
    if apply and todo:
        with db.transaction():
            for pid, demote, diff in todo:
                if pid in swaps:
                    db.execute("UPDATE contact_points SET is_primary=0 WHERE person_id=? AND kind='email'", (pid,))
                    db.update("contact_points", swaps[pid]["id"], {"is_primary": 1})
                    db.update("people", pid, {"email": swaps[pid]["value"]})
                    crm._event(db, pid, crm.RECHECK, {"changes": [list(d) for d in diff if d[0] != "stage"]}, actor)
                if demote:
                    db.update("crm_leads", ready[pid], {"stage": "enriched", "stage_changed_at": now_iso()})
                    crm._event(db, pid, "stage_change", {"from": "ready", "to": "enriched", "auto": True, "reason": "re-check: no verified work email"}, actor)
    return changes


def _store_website(db: Database, pid: int, res: ProviderResult) -> None:
    """Keep the employer's own domain, as the provider reports it. Only for the same employer, and only when ours is
    blank or came from Hiring Badge Finder, which may have guessed it from the company's name."""
    domain = CQ.domain_of(getattr(res, "matched_domain", None))
    c = db.one("SELECT c.id, c.name, c.website, c.domain FROM people p JOIN companies c ON c.id = p.company_id WHERE p.id=?", (pid,))
    if not c or "." not in domain or domain in CQ.PERSONAL_EMAIL_DOMAINS or not _tokens(c["name"]) & _tokens(res.matched_employer):
        return
    now = CQ.domain_of(c["website"] or c["domain"])
    guessed = now and db.one("SELECT 1 AS x FROM lead_sources WHERE person_id=? AND tool='hiringbadge'", (pid,))
    if not now or (guessed and not CQ.same_site(now, domain)):
        db.update("companies", c["id"], {"website": domain, "domain": domain})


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
    _store_website(db, person["id"], res)
    for kind in ("email", "phone", "company_phone"):
        _pick_primary(db, person["id"], kind)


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
def campaign_stats(db: Database, cid: int) -> dict:
    """The campaign's result boxes: contact_quality.summarize() over its looked-up leads, plus what the lookups cost."""
    ids = campaign_person_ids(db, cid)
    looked = [x for x in CQ.load(db, ids).values() if x["lookup_status"]]
    t, n = CQ.summarize(looked), len(looked)
    credits = db.one(f"SELECT COALESCE(SUM(credits_used),0) AS n FROM enrichment_items WHERE person_id IN ({CQ.id_list(ids)})")["n"]
    rate = lambda k: round(t[k] / n, 3) if n else None
    return {"campaign_leads": len(ids), "looked_up": n, "matched": t["profile_matched"], "not_found": t["not_found"], "errors": t["errors"],
            "wrong_person": t["wrong_person"], "needs_review": t["needs_review"], "credits_used": int(credits),
            "with_valid_email": t["work_email_valid"], "personal_email_only": t["personal_email_only"], "email_needs_checking": t["email_needs_checking"], "with_direct_phone": t["direct_phone"],
            "company_phone_only": t["company_phone_only"], "no_phone_at_all": t["no_phone"], "no_contact": t["no_contact"],
            "has_any_contact": t["has_any_contact"], "has_email": t["has_email"],
            "credits_per_valid_email": round(credits / t["work_email_valid"], 2) if t["work_email_valid"] else None,
            "match_rate": rate("profile_matched"), "any_contact_rate": rate("has_any_contact"),
            "valid_email_rate": rate("work_email_valid"), "direct_phone_rate": rate("direct_phone")}
