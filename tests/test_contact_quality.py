"""The contact rules (backend/contact_quality.py), and proof that every screen and export gives the same numbers.
All people, addresses and companies here are made up. New data problem? See TESTING.md."""
import csv
import io
import json
import pathlib
import random
import pytest
from backend import analytics, contact_quality as CQ, crm, enrich as E, leads as L
from backend.exporter import build_csv, build_xlsx
from backend.providers.base import ContactValue, ProviderResult
from tests.fake_provider import FakeProvider
from tests.test_phase2 import logged, mkcamp, mkperson, wapp  # noqa: F401  (wapp is a fixture)

LEADS = json.loads((pathlib.Path(__file__).parent / "fixtures" / "synthetic_leads.json").read_text("utf-8"))


def point(value, verification="valid", kind="email", line_type=None, grade=None, **kw):
    return {"kind": kind, "value": value, "verification": verification, "line_type": line_type, "provider_grade": grade, **kw}


def lead(*points, **kw):
    return {"full_name": "Testa Person", "company_name": "Acme", "company_website": None, "lead_type": "employer_contact",
            "lookup_status": "matched", "points": list(points), **kw}


# ------------------------------------------------------------------ emails
@pytest.mark.parametrize("email, company, site, kind", [
    ("raja.test@yahoo.com", "Acme", "", "personal"), ("hr.x@gmail.com", "Acme", "", "personal"), ("t@verizon.net", "Acme", "", "personal"),
    ("test@yahoo.com", "Yahoo", "", "work"), ("test@live.com", "Delivery Sample", "", "personal"),
    ("t@acme.com", "Acme", "acme.com", "work"), ("t@uk.acme.com", "Other Name", "acme.com", "work"), ("t@examplo.net", "EXAMPLO GmbH", "examplo.ai", "work"),
    ("t@samplecloud.cloud", "Samplecloud", "samplecloud.com", "work"), ("t@sample.cloud", "Sample", "wrong-guess.com", "work"), ("t@sample.io", "Sample Labs", "", "work"),
    ("t@sampletonsolution.com", "Sampleton Solutions", "sampleton.co.in", "work"), ("t@tcs.com", "Tata Consultancy Services", "", "work"), ("t@fb.com", "Meta", "", "work"),
    ("t@anything.com", None, "", "work"),
    ("t@fadv.com", "First Advantage", "", "work"), ("t@e.fadv.com", "First Advantage", "", "work"), ("t@mdlz.com", "Mondelēz International", "", "work"),   # shortened names
    ("t@fadvx.com", "First Advantage", "", "mismatch"), ("t@mdlz.com", "Madison Sample", "", "mismatch"), ("t@smpl.com", "Simple", "", "work"), ("t@advance.com", "First Advantage", "", "mismatch"),
    ("t@greenhouse.acme.com", "Acme", "acme.com", "system"), ("t@jobs.acme.co.in", "Acme", "", "system"),
    ("t@lever.co", "Lever", "", "work"), ("t@jobs.co.in", "Jobs", "", "work"), ("t@results-cx.com", "ResultsCX", "", "work"),
    ("t@fb.com", "Examplo AI", "", "mismatch"), ("t@capgemini.com", "IBM", "ibm.com", "mismatch"), ("t@othertech.com", "Sampleton Technologies", "", "mismatch"),
    ("", "Acme", "", "none"), (None, None, None, "none")])
def test_classify_email(email, company, site, kind):
    assert CQ.classify_email(email, company, site) == kind


def test_provider_label_can_mark_an_address_personal():
    assert CQ.classify_email("t@own-site.example", "Acme", "", "personal") == "personal"
    assert CQ.classify_email("t@acme.com", "Acme", "", "personal") == "work"


def test_person_email_matches_name():
    for mail, name in (("marisol.r@gmail.com", "Marisol R"), ("rmarisol99@gmail.com", "Marisol R"), ("mari.test@gmail.com", "Marisol R"), ("tp1990@gmail.com", "Testa Person"),
                       ("x.person@gmail.com", "Testa Person"), ("anything@gmail.com", ""), ("anything@gmail.com", None), ("12345@gmail.com", "Testa Person")):
        assert CQ.person_email_matches_name(mail, name), (mail, name)
    for mail, name in (("zzsample1@gmail.com", "Marisol R"), ("zz.unrelated@yahoo.com", "Testa Person")):
        assert not CQ.person_email_matches_name(mail, name), (mail, name)


@pytest.mark.parametrize("best_first", [
    ["t@acme.com", "t@fb.com"], ["t@acme.com", "testa@gmail.com"],                                        # company first, whatever the order
    [("t@acme.com", "unverified"), "t@fb.com"],                                                           # even unverified, over an unrelated company
    ["testa@gmail.com", ("t@acme.com", "unverified")],                                                    # a verified personal one over a guess that may bounce
    ["t@othercorp.com", "testa@gmail.com"], ["t@acme.com", "t@greenhouse.acme.com"], ["t@acme.com", "zzsample1@gmail.com"]])
def test_choose_primary_email(best_first):
    cands = [point(*(c if isinstance(c, tuple) else (c,)), grade="B" if i == 0 else "A") for i, c in enumerate(best_first)]
    for order in (cands, cands[::-1]):
        assert CQ.choose_primary_email(order, "Acme", "acme.com", "Testa Person")["value"] == cands[0]["value"]


def test_choose_primary_email_never_picks_invalid_or_somebody_elses():
    assert CQ.choose_primary_email([point("t@acme.com", "invalid"), point("zzsample1@gmail.com")], "Acme", "", "Marisol R") is None
    assert CQ.choose_primary_email([]) is None


# ------------------------------------------------------------------ phones
def test_classify_phone():
    for n in ("+91 90000 12345", "+91 281 200 0000", "+91 512 200 0000", "+91 22 2000 0000", "+91 (0)80 2000 0000", "+91 1800 200 0000", "+91 90000 00000",
              "+1 512-555-0100", "+353 20 910 0000", "+1 512-555-0100 ext 12", "0091 90000 12345", "9000012345"):
        assert CQ.classify_phone(n) == ("valid", ""), n
    for n in ("+91 440000", "+91 90000 123456", "+91 90000 1234", "+1 5551", "+44 1234 5678 9012 3456", "12345"):
        assert CQ.classify_phone(n) == ("invalid", f"number looks invalid ({n}): check before calling"), n
    assert CQ.classify_phone("+91 99999 99999")[0] == "suspicious"
    assert CQ.classify_phone("90000 1234", "IN")[0] == "invalid" and CQ.classify_phone("90000 1234")[0] == "valid"     # the hint says which rule applies
    assert CQ.classify_phone("") == CQ.classify_phone(None) == ("none", "")


# ------------------------------------------------------- one lead as a whole
def test_personal_only_lead_is_flagged_and_never_high():
    a = CQ.assess(lead(point("testa@gmail.com", line_type="personal"), point("+91 90000 12345", "unverified", "phone"), tools={"a", "b"}))
    assert (a["email_kind"], a["valid_email_kind"], a["quality"], a["ready"]) == ("personal", "personal", "medium", False)
    assert a["reasons"] == ["main email is a personal address (gmail.com)"]
    assert CQ.assess(lead(point("testa@gmail.com"), lead_type="candidate"))["reasons"] == []     # normal for a candidate


def test_system_and_mismatch_leads_are_flagged_and_never_high():
    a = CQ.assess(lead(point("t@greenhouse.acme.com"), company_website="acme.com"))
    assert a["reasons"] == ["email subdomain looks like a job-board or system address (greenhouse.acme.com)"] and a["quality"] == "medium" and not a["ready"]
    a = CQ.assess(lead(point("t@fb.com"), company_name="Examplo AI"))
    assert a["reasons"] == ["main email is at fb.com, which does not look like Examplo AI: check before using"] and a["quality"] == "medium" and not a["ready"]


def test_company_on_another_top_level_domain_is_fine():
    a = CQ.assess(lead(point("t@sample.cloud"), company_name="Sample", company_website="sample.com"))
    assert a["reasons"] == [] and a["quality"] == "high" and a["ready"]


def test_somebody_elses_personal_email_is_hidden_everywhere_but_kept():
    x = lead(point("l@acme.com"), point("zzsample1@gmail.com", line_type="personal"), full_name="Marisol R")
    a = CQ.assess(x)
    assert a["email"] == "l@acme.com" and a["personal_email"] == "" and [c["value"] for c in a["emails"]] == ["l@acme.com"]
    assert a["reasons"] == ["extra contact details look like another person's data (hidden)"] and len(x["points"]) == 2
    a = CQ.assess({**x, "tool_emails": {"zzsample1@gmail.com"}})                                   # a tool got it from them directly: theirs
    assert a["personal_email"] == "zzsample1@gmail.com" and a["reasons"] == []


def test_other_employer_reason_comes_first_and_only_for_matched_lookups():
    note = "employer differs from our record: provider lists Newco (job change or wrong match): review"
    assert CQ.assess(lead(point("testa@gmail.com"), lookup_note=note))["reasons"][0] == note
    assert CQ.assess(lead(point("testa@gmail.com"), lookup_note=note, lookup_status="not_found"))["reasons"] == []


def test_verified_direct_phone_alone_is_high_unless_wrong_person():
    phone = point("+91 90000 12345", "valid", "phone")
    assert CQ.assess(lead(phone))["quality"] == "high" and not CQ.assess(lead(phone))["ready"]
    assert CQ.assess(lead(phone, lookup_status="mismatch"))["quality"] == "medium"
    assert CQ.assess(lead(point("+91 440000", "valid", "phone")))["quality"] == "low"


def test_website_comes_from_evidence_never_from_the_name():
    assert CQ.assess(lead(point("t@sample.cloud"), company_name="Sample"))["company_website"] == "sample.cloud"
    for points in ([], [point("testa@gmail.com")], [point("t@sample.com", "unverified")], [point("t@fb.com")]):
        assert CQ.assess(lead(*points, company_name="Sample"))["company_website"] is None


def test_random_leads_are_never_high_without_a_verified_contact():
    rnd = random.Random(7)
    mails = ["t@acme.com", "testa@gmail.com", "zzsample1@gmail.com", "t@fb.com", "t@greenhouse.acme.com"]
    phones = ["+91 90000 12345", "+91 440000", "+1 512 555 0100"]
    checks, high = ["valid", "unknown", "unverified", "invalid"], 0
    for _ in range(3000):
        pts = [point(m, rnd.choice(checks)) for m in rnd.sample(mails, rnd.randint(0, 4))] + \
              [point(p, rnd.choice(checks), rnd.choice(["phone", "company_phone"])) for p in rnd.sample(phones, rnd.randint(0, 3))]
        a = CQ.assess(lead(*pts, email=rnd.choice([None, "t@acme.com", "testa@gmail.com"]), phone=rnd.choice([None, "+91 98765 43210"]),
                           tools=set(rnd.sample("abc", rnd.randint(0, 3))), lookup_status=rnd.choice(["matched", "not_found", "mismatch", None])))
        work = any(c["kind"] == "email" and c["verification"] == "valid" and c["value"] == "t@acme.com" for c in pts)
        phone = any(c["kind"] == "phone" and c["verification"] == "valid" and c["value"] != "+91 440000" for c in pts)
        assert a["quality"] != "high" or work or phone
        assert not a["ready"] or work
        assert a["quality"] == CQ.quality_band(a["score"]) and 0 <= a["score"] <= 100
        high += a["quality"] == "high"
    assert high > 100                                                                            # the check above was not empty


# --------------------------------------------------- the same numbers everywhere
def build(db):
    """tests/fixtures/synthetic_leads.json as a database: 60 looked-up or untouched leads in one campaign."""
    cid = db.insert("companies", {"name": "Acme", "name_key": "acme"})
    ids, run = [], db.insert("enrichment_runs", {"campaign_id": 1, "provider": "fake", "status": "ok"})
    for n, x in enumerate(LEADS):
        pid = db.insert("people", {"full_name": x["name"], "linkedin_url": f"https://www.linkedin.com/in/{n}", "company_id": cid, "lead_type": x["lead_type"],
                                   "email": x.get("tool_email"), "phone": x.get("tool_phone"), "last_seen": "2026-01-01"})
        ids.append(pid)
        for t in [x["tool"]] + (["jobharvest"] if x["second_tool"] else []):
            db.insert("lead_sources", {"person_id": pid, "tool": t, "kind": "person", "source_key": f"{t}{n}", "raw_payload": "{}"})
        for value, check, label in x["emails"]:
            db.insert("contact_points", {"person_id": pid, "kind": "email", "value": value, "provider": "fake", "verification": check, "line_type": label, "found_at": "2026-01-02"})
        for kind, key in (("phone", "phone"), ("company_phone", "office")):
            if x.get(key):
                db.insert("contact_points", {"person_id": pid, "kind": kind, "value": x[key], "provider": "fake", "verification": "unverified", "is_primary": 1})
        if x["status"]:
            db.insert("enrichment_items", {"run_id": run, "person_id": pid, "provider": "fake", "status": x["status"], "match_note": x["note"]})
        for kind in ("email", "phone"):
            E._pick_primary(db, pid, kind)
    return ids


def test_every_screen_and_export_gives_the_same_numbers(db):
    from openpyxl import load_workbook
    ids = build(db)
    keys = ("has_email", "work_email_valid", "email_needs_checking", "personal_email_only", "direct_phone", "company_phone_only", "has_any_contact", "no_contact", "needs_review")
    # counted here by hand from the fixture, so the app is not only compared with itself
    usable = lambda x: [e for e in x["emails"] if e[1] != "invalid" and not e[0].startswith(("zzsample1", "zz."))]
    valid = lambda x: [e for e in usable(x) if e[1] == "valid"]
    mail, phone = (lambda x: bool(usable(x) or x.get("tool_email"))), (lambda x: bool(x.get("phone") or x.get("tool_phone")))
    want = dict(has_email=sum(map(mail, LEADS)), work_email_valid=sum(any(e[0].endswith("@acme.example") for e in valid(x)) for x in LEADS),
                email_needs_checking=sum(bool(valid(x)) and x["case"] in ("system", "elsewhere") for x in LEADS),
                personal_email_only=sum(bool(valid(x)) and all(e[2] == "personal" for e in valid(x)) for x in LEADS),
                direct_phone=sum(map(phone, LEADS)), company_phone_only=sum(bool(x.get("office")) and not phone(x) for x in LEADS))
    want["has_any_contact"] = sum(mail(x) or phone(x) or bool(x.get("office")) for x in LEADS)
    want["no_contact"] = len(LEADS) - want["has_any_contact"]
    want["needs_review"] = sum(x["status"] == "matched" and bool(
        x["note"] or x["case"] in ("system", "elsewhere", "someone_else", "only_someone_else") or (x["case"] == "personal" and x["lead_type"] != "candidate")
        or x.get("phone") == "+91 440000" or x.get("office") == "+91 12") for x in LEADS)
    assert len(LEADS) == 60 and all(want[k] for k in keys)                                       # every metric is really exercised
    assert {k: CQ.summarize(list(CQ.load(db).values()))[k] for k in keys} == want

    a = analytics.overview(db)["leads"]
    assert dict(has_email=a["has_email"], work_email_valid=a["valid_email"], email_needs_checking=a["email_needs_checking"], personal_email_only=a["personal_email_only"], direct_phone=a["has_phone"],
                company_phone_only=a["company_phone_only"], has_any_contact=a["has_any_contact"], no_contact=a["no_contact"], needs_review=a["needs_review"]) == want

    total = lambda **f: L.list_leads(db, f)["total"]
    assert (total(has_email="true"), total(has_phone="true")) == (want["has_email"], want["direct_phone"])
    assert len(L.lead_ids(db, {"has_email": "true"})) == want["has_email"]
    bands = analytics.overview(db)["quality"]
    assert {q: total(quality=q) for q in bands} == bands and sum(bands.values()) == 60
    listed = [r for p in (1, 2) for r in L.list_leads(db, {}, page=p, page_size=30, sort="score")["items"]]
    assert len({r["id"] for r in listed}) == 60 and [r["score"] for r in listed] == sorted((r["score"] for r in listed), reverse=True)

    rows = L.export_rows(db, {})
    table = list(csv.DictReader(io.StringIO(build_csv(rows).decode("utf-8-sig"))))
    reach = lambda r: r["Email"] or r["Phone"] or r["Company Phone"]
    got = dict(has_email=sum(bool(r["Email"]) for r in table), direct_phone=sum(bool(r["Phone"]) for r in table), needs_review=sum(bool(r["Needs Review"]) for r in table),
               company_phone_only=sum(bool(r["Company Phone"] and not r["Phone"]) for r in table), has_any_contact=sum(bool(reach(r)) for r in table), no_contact=sum(not reach(r) for r in table))
    assert got == {k: want[k] for k in got}
    ws = load_workbook(io.BytesIO(build_xlsx(rows)))["Summary"]
    x = dict(zip([c.value for c in ws[4]], [c.value for c in ws[5]]))
    assert dict(has_email=x["With email"], work_email_valid=x["Valid work email"], email_needs_checking=x["Email needs checking"], personal_email_only=x["Personal email only"], direct_phone=x["With phone"],
                company_phone_only=x["Company phone only"], has_any_contact=x["Any contact"], no_contact=x["No contact"], needs_review=x["Needs review"]) == want
    assert "zzsample1" not in build_csv(rows).decode("utf-8-sig") and db.one("SELECT COUNT(*) AS n FROM contact_points WHERE value LIKE ?", ("zzsample1%",))["n"]

    looked = [i for i, f in zip(ids, LEADS) if f["status"]]                                      # campaign boxes cover looked-up leads
    s = E.campaign_stats(db, mkcamp(db, looked))
    t = CQ.summarize(list(CQ.load(db, looked).values()))
    names = dict(has_email="has_email", work_email_valid="with_valid_email", email_needs_checking="email_needs_checking", personal_email_only="personal_email_only", direct_phone="with_direct_phone",
                 company_phone_only="company_phone_only", has_any_contact="has_any_contact", no_contact="no_contact", needs_review="needs_review")
    assert {k: s[v] for k, v in names.items()} == {k: t[k] for k in keys} and s["looked_up"] == len(looked)

    for pid in ids:
        crm.ensure_lead(db, pid)
    cards = [c for col in crm.board(db, per_stage=100)["columns"].values() for c in col["items"]]
    assert (sum(bool(c["email"]) for c in cards), sum(c["has_phone"] for c in cards)) == (want["has_email"], want["direct_phone"])


# -------------------------------------------------------- stages and storing
def found(*emails, phones=(), employer="Acme", domain=None):
    r = ProviderResult("matched", [ContactValue(*(e if isinstance(e, tuple) else (e, "valid"))) for e in emails], [ContactValue(p) for p in phones], credits_used=1)
    r.matched_employer, r.matched_domain = employer, domain
    return r


def test_stage_after_enrichment(db):
    cases = {"ready": found("t@acme.com"), "personal": found("testa@gmail.com"), "system": found("t@greenhouse.acme.com"), "elsewhere": found("t@fb.com"),
             "phone": found(phones=["+91 90000 12345"]), "nothing": found(), "invalid": found(("t@acme.com", "invalid")), "missing": ProviderResult("not_found")}
    ids = {k: mkperson(db, "Testa Person", f"u-{k}", "Acme") for k in cases}
    E.run_enrichment(db, FakeProvider({ids[k]: r for k, r in cases.items()}), mkcamp(db, list(ids.values())), 50, 50)
    stage = {k: db.one("SELECT stage FROM crm_leads WHERE person_id=?", (i,))["stage"] for k, i in ids.items()}
    assert stage == {"ready": "ready", "personal": "enriched", "system": "enriched", "elsewhere": "enriched", "phone": "enriched",
                     "nothing": "new", "invalid": "new", "missing": "new"}                       # no contact found = New, matched or not


def test_rejected_candidates_are_tagged_and_never_ready(db):
    a, b = mkperson(db, "Testa Person", "u1", "Acme"), mkperson(db, "Testb Person", "u2", "Acme")
    for i, q in ((a, "Rejected"), (b, "Qualified")):
        db.insert("lead_sources", {"person_id": i, "tool": "talentpulse", "kind": "person", "source_key": f"k{i}", "raw_payload": json.dumps({"qualification_status": q})})
    E.run_enrichment(db, FakeProvider(lambda p: found(f"p{p['id']}@acme.com")), mkcamp(db, [a, b]), 5, 5)
    cards = {c["person_id"]: (c["rejected"], st) for st, col in crm.board(db)["columns"].items() for c in col["items"]}
    assert cards == {a: (True, "enriched"), b: (False, "ready")}


def test_company_address_is_chosen_and_stored(db):
    a = mkperson(db, "Testa Person", "u1", "Examplo AI")
    E.run_enrichment(db, FakeProvider({a: found("t@fb.com", ("testa@examplo.ai", "unknown"), employer="Examplo AI")}), mkcamp(db, [a]), 5, 5)
    r = L.list_leads(db, {})["items"][0]
    assert r["email"] == "testa@examplo.ai" and r["email_status"] == "unknown" and r["needs_review"] == ""


def test_lead_panel_hides_somebody_elses_email(db):
    a = mkperson(db, "Marisol R", "u1", "Acme")
    E.run_enrichment(db, FakeProvider({a: found("l@acme.com", "zzsample1@gmail.com")}), mkcamp(db, [a]), 5, 5)
    d = L.get_lead(db, a)
    assert [c["value"] for c in d["contact_points"]] == ["l@acme.com"] and "hidden" in d["needs_review"]
    assert db.one("SELECT COUNT(*) AS n FROM contact_points")["n"] == 2


def test_provider_domain_replaces_a_guessed_website_only(db):
    from backend.mappers.hiringbadge import map_payload
    rec = map_payload({"leads": [{"name": "Testa Person", "company": "Sample Programming", "company_website": "sample.com"}]}).records[0]
    assert "company_website" not in rec.fields                                                   # the tool's guess is not imported
    site = lambda i: db.one("SELECT c.website FROM people p JOIN companies c ON c.id=p.company_id WHERE p.id=?", (i,))["website"]
    guess, real, blank, moved = (mkperson(db, "Testa Person", f"u{n}", f"Sample{n} Programming") for n in range(4))
    for i, w in ((guess, "sample.com"), (real, "https://real.example"), (moved, None)):
        db.execute("UPDATE companies SET website=? WHERE id=(SELECT company_id FROM people WHERE id=?)", (w, i))
    db.insert("lead_sources", {"person_id": guess, "tool": "hiringbadge", "kind": "person", "source_key": "k"})
    E.run_enrichment(db, FakeProvider(lambda p: found(employer="Newco" if p["id"] == moved else p["company_name"], domain="sampleprogramming.com")),
                     mkcamp(db, [guess, real, blank, moved]), 9, 9)
    assert [site(i) for i in (guess, real, blank, moved)] == ["sampleprogramming.com", "https://real.example", "sampleprogramming.com", None]


def test_rules_live_in_one_module_only():
    """A copy of a rule elsewhere is how the numbers drifted apart before."""
    root = pathlib.Path(__file__).resolve().parent.parent
    for f in [*(root / "backend").rglob("*.py"), root / "frontend" / "app.js"]:
        if f.name == "contact_quality.py":
            continue
        text = f.read_text("utf-8")
        for mark in ("gmail.com", "hotmail", "greenhouse", "kind='phone'", 'verification"] == "valid" and c["kind"]', "SCORE_SQL", "HAS_EMAIL_SQL"):
            assert mark not in text, f"{mark} in {f.name}: contact rules belong in contact_quality.py"


def test_flagged_verified_emails_are_not_work_emails():
    kind = lambda *mails: CQ.assess(lead(*map(point, mails)))["valid_email_kind"]
    assert kind("t@acme.com") == kind("t@fb.com", "t@acme.com") == "work"
    assert kind("t@fb.com") == kind("t@greenhouse.acme.com") == kind("t@fb.com", "testa@gmail.com") == "check"
    assert kind("testa@gmail.com") == "personal" and kind() == ""


def test_why_no_work_email():
    def why(*points, **kw):
        x = lead(*points, **kw)
        return CQ.why_no_work_email(CQ.assess(x), x)
    assert why(point("t@acme.com")) == ""
    assert why(point("t@fb.com"), point("testa@gmail.com")) == "verified email is at fb.com, which does not look like Acme"
    assert why(point("t@greenhouse.acme.com")) == "verified email is on a job-board or system address (greenhouse.acme.com)"
    assert why(point("testa@gmail.com")) == "the only verified email is personal (gmail.com)"
    assert why(point("zzsample1@gmail.com"), full_name="Marisol R") == "the only email found looks like another person's"
    assert why(point("t@acme.com", "unknown")) == "no email is verified" and why() == "no usable email"


# ---------------------------------------------------- re-check existing leads
def old_lead(db, n, mails, main, stage="ready", raw="{}"):
    """A lead as an earlier version left it: `main` is both the stored email and the primary one."""
    pid = mkperson(db, "Testa Person", f"u{n}", "Acme")
    db.execute("UPDATE people SET email=?, lead_type='employer_contact' WHERE id=?", (main, pid))
    db.insert("lead_sources", {"person_id": pid, "tool": "hiringbadge", "kind": "person", "source_key": f"k{n}", "raw_payload": raw})
    for m in mails:
        db.insert("contact_points", {"person_id": pid, "kind": "email", "value": m, "provider": "fake", "verification": "valid", "is_primary": int(m == main)})
    db.insert("enrichment_items", {"run_id": 1, "person_id": pid, "provider": "fake", "status": "matched"})
    crm.ensure_lead(db, pid)
    db.execute("UPDATE crm_leads SET stage=? WHERE person_id=?", (stage, pid))
    return pid


def everything(db):
    return {t: db.query(f"SELECT * FROM {t} ORDER BY id") for t in ("people", "contact_points", "crm_leads", "lead_events", "companies", "enrichment_items")}


def test_recompute_script(db, capsys):
    import importlib.util
    path = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "recompute_contact_quality.py"
    spec = importlib.util.spec_from_file_location("recompute", path)
    script = importlib.util.module_from_spec(spec); spec.loader.exec_module(script)
    all3 = ["t@fb.com", "testa.person@acme.com", "testa@gmail.com"]
    wrong = old_lead(db, 1, all3, "t@fb.com")
    flagged, personal = old_lead(db, 2, ["t@fb.com"], "t@fb.com"), old_lead(db, 3, ["testa@gmail.com"], "testa@gmail.com")
    good = old_lead(db, 4, ["t@acme.com"], "t@acme.com")
    from_tool = old_lead(db, 5, all3, "testa@gmail.com", raw=json.dumps({"email": "Testa@gmail.com"}))
    busy = {st: old_lead(db, 10 + n, ["t@fb.com"], "t@fb.com", st) for n, st in enumerate(("contacted", "replied", "interested", "meeting", "won", "lost"))}
    before = everything(db)

    assert script.main([], db=db) == 0 and everything(db) == before                       # dry run is the default
    text = capsys.readouterr().out
    assert f"lead {wrong}: main email: t@fb.com -> testa.person@acme.com" in text and f"lead {flagged}: stage: ready -> enriched" in text
    assert script.main(["--dry-run"], db=db) == 0 and everything(db) == before
    assert "3 lead(s) would change. Nothing was written" in capsys.readouterr().out

    assert script.main(["--apply"], db=db) == 0
    stage = {r["person_id"]: r["stage"] for r in db.query("SELECT person_id, stage FROM crm_leads")}
    email = {r["id"]: r["email"] for r in db.query("SELECT id, email FROM people")}
    assert email[wrong] == "testa.person@acme.com" and stage[wrong] == "ready"
    assert stage[flagged] == stage[personal] == "enriched" and stage[good] == stage[from_tool] == "ready"
    assert {st: stage[i] for st, i in busy.items()} == {st: st for st in busy}            # contacted and later: untouched
    assert email[from_tool] == "testa@gmail.com"                                          # a tool's email is never replaced
    after = everything(db)
    assert len(after["contact_points"]) == len(before["contact_points"])                  # nothing deleted
    new = [(e["person_id"], e["type"]) for e in after["lead_events"][len(before["lead_events"]):]]
    assert sorted(new) == [(wrong, "contact_recheck"), (flagged, "stage_change"), (personal, "stage_change")]
    capsys.readouterr()
    assert script.main(["--apply"], db=db) == 0 and everything(db) == after               # the second time changes nothing
    assert "0 lead(s) changed" in capsys.readouterr().out
    rows = {r["id"]: r for r in L.export_rows(db, {})}
    assert all(rows[i]["quality"] != "high" for i in (flagged, personal)) and rows[wrong]["quality"] == "high"


def test_recheck_on_the_site_is_admin_only_and_needs_confirmation(wapp):
    from backend import auth
    from tests.test_web import Client
    app, _ = wapp
    db = app.config["DB"]
    old_lead(db, 1, ["t@fb.com"], "t@fb.com")
    admin = logged(app)
    d = admin.get("/api/contacts/recheck").get_json()
    assert d["applied"] is False and {"field": "stage", "lead": 1, "name": "Testa Person", "company": "Acme", "email": "t@fb.com", "new": "enriched", "old": "ready",
                                    "reason": "verified email is at fb.com, which does not look like Acme"} in d["changes"]
    assert admin.post("/api/contacts/recheck", json={}).status_code == 400
    assert db.one("SELECT stage FROM crm_leads")["stage"] == "ready"
    auth.create_user(db, "plain@example.com", "plainpass123", "user")
    plain = Client(app)
    plain.c.post("/api/auth/login", json={"email": "plain@example.com", "password": "plainpass123"})
    assert plain.c.get("/api/contacts/recheck").status_code == 403
    assert admin.post("/api/contacts/recheck", json={"confirm": True}).get_json()["applied"] is True
    assert db.one("SELECT stage FROM crm_leads")["stage"] == "enriched" and admin.get("/api/contacts/recheck").get_json()["changes"] == []


# ---------------------------------------------------------------------- idle
def test_idle_is_one_number_everywhere(db):
    from datetime import datetime, timedelta, timezone
    ago = lambda d: (datetime.now(timezone.utc) - timedelta(days=d, minutes=5)).isoformat(timespec="seconds")
    def at(days, stage):
        pid = mkperson(db, "Testa Person", f"u{days}-{stage}-{len(db.query('SELECT id FROM people'))}", "Acme")
        crm.ensure_lead(db, pid)
        db.execute("UPDATE crm_leads SET stage=?, stage_changed_at=? WHERE person_id=?", (stage, ago(days), pid))
        db.execute("UPDATE lead_events SET created_at=? WHERE person_id=?", (ago(days), pid))
        return pid
    idle = set()
    for stage in crm.STAGES:
        for days in (1, 6, 8, 30):
            pid = at(days, stage)
            if days >= {"ready": 7, "contacted": 7, "replied": 2, "interested": 7, "meeting": 7}.get(stage, 999):
                idle.add(pid)
    assert len(idle) == 11                                                                # 8 and 30 days in five stages, and 6 days in Replied
    for _ in range(60):
        at(0, "ready")                                                                    # newer leads used to push the idle ones off the board
    crm._event(db, min(idle), crm.RECHECK, {}, "system")                                  # LeadDeck's own correction is not activity
    full, only = crm.board(db), crm.board(db, idle_only=True)
    shown = {i["person_id"] for c in only["columns"].values() for i in c["items"]}
    assert set(crm.idle_leads(db)) == shown == idle                                       # "Idle only" lists exactly these
    assert full["summary"]["idle"] == only["summary"]["idle"] == len(idle)                # "Needs attention"
    assert sum(c["stale"] for c in full["columns"].values()) == len(idle)
    assert analytics.overview(db)["crm"]["stale"] == len(idle)                            # Analytics message
    assert full["columns"]["ready"]["count"] == only["columns"]["ready"]["count"] == 64
