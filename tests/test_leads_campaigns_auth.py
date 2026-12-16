import pytest
from backend import leads as L
from backend.auth import hash_password, verify_password, seed_admin, authenticate, create_user, RateLimiter
from backend.merge import upsert_records, NormalizedRecord


def seed(db):
    def P(tool, key, **f):
        return NormalizedRecord(tool, "person", key, {}, f)
    upsert_records(db, [
        P("talentpulse", "t1", full_name="Asha Rao", linkedin_url="https://www.linkedin.com/in/asha", lead_type="candidate", company_name="Globex", email="a@g.com", location="Pune"),
        P("hiringbadge", "h1", full_name="Asha Rao", linkedin_url="https://www.linkedin.com/in/asha", lead_type="employer_contact"),
        P("hiringbadge", "h2", full_name="Ravi K", linkedin_url="https://www.linkedin.com/in/ravi", lead_type="employer_contact", company_name="Umbrella", phone="+91 1", location="Mumbai"),
        P("commentminer", "c1", full_name="100%_Real", linkedin_url="https://www.linkedin.com/in/real", headline="Founder"),
    ])


def test_filters_each_and_combined(db):
    seed(db)
    n = lambda **f: L.list_leads(db, f)["total"]
    assert n() == 3
    assert n(q="asha") == 1 and n(q="founder") == 1 and n(q="umbrella") == 1
    assert n(tool="hiringbadge") == 2 and n(tool="talentpulse") == 1
    assert n(lead_type="candidate") == 1
    assert n(company="glob") == 1 and n(location="mumbai") == 1
    assert n(has_email="true") == 1 and n(has_phone="1") == 1
    assert n(tool="hiringbadge", lead_type="employer_contact", has_phone="true") == 1
    assert n(q="%") == 1 and n(q="100%_") == 1 and n(q="a%a") == 0 and n(q="_sha") == 0  # wildcards are literal, not patterns


def test_pagination_and_tools_attached(db):
    seed(db)
    r = L.list_leads(db, {}, page=1, page_size=2)
    assert len(r["items"]) == 2 and r["total"] == 3
    asha = [x for x in L.list_leads(db, {"q": "asha"})["items"]][0]
    assert asha["tools"] == ["hiringbadge", "talentpulse"]
    assert L.list_leads(db, {}, page=1, page_size=9999)["page_size"] == 200


def test_invalid_filter_values_rejected(db):
    with pytest.raises(ValueError):
        L.list_leads(db, {"lead_type": "nonsense"})
    with pytest.raises(ValueError):
        L.list_leads(db, {"tool": "nonsense"})


def test_campaign_add_by_filter_equals_filter_and_is_idempotent(db):
    seed(db)
    cid = L.create_campaign(db, "Q4 hiring managers", None, "admin@x.com")
    r = L.add_to_campaign(db, cid, filters={"lead_type": "employer_contact"})
    assert r["added"] == 1  # Asha keeps her first specific type (candidate), so only Ravi matches
    assert L.add_to_campaign(db, cid, filters={"lead_type": "employer_contact"})["added"] == 0
    ids = L.campaign_person_ids(db, cid)
    assert sorted(ids) == sorted(L.lead_ids(db, {"lead_type": "employer_contact"}))
    rows = L.export_rows(db, ids=ids)
    assert len(rows) == 1 and "hiringbadge" in rows[0]["tools"]


def test_campaign_by_ids_ignores_unknown_and_name_required(db):
    seed(db)
    cid = L.create_campaign(db, "X", "d", "u")
    assert L.add_to_campaign(db, cid, person_ids=[1, 9999])["added"] == 1
    with pytest.raises(ValueError):
        L.create_campaign(db, "  ", None, "u")
    with pytest.raises(KeyError):
        L.add_to_campaign(db, 777, person_ids=[1])


def test_deleting_membership_keeps_person(db):
    seed(db)
    cid = L.create_campaign(db, "X", None, "u")
    L.add_to_campaign(db, cid, person_ids=[1])
    db.execute("DELETE FROM campaign_leads WHERE campaign_id=? AND person_id=?", (cid, 1))
    assert db.one("SELECT COUNT(*) AS n FROM people")["n"] == 3


def test_password_hash_roundtrip_and_salting():
    h1, h2 = hash_password("correct horse"), hash_password("correct horse")
    assert h1 != h2 and verify_password("correct horse", h1) and not verify_password("wrong", h1) and not verify_password("x", "garbage")


def test_seed_admin_once_and_authenticate(db):
    assert seed_admin(db, "Admin@Example.com", "supersecret1") is True
    assert seed_admin(db, "other@example.com", "supersecret1") is False
    assert authenticate(db, "admin@example.com", "supersecret1")["role"] == "admin"
    assert authenticate(db, "admin@example.com", "nope") is None and authenticate(db, "ghost@x.com", "supersecret1") is None
    with pytest.raises(ValueError):
        create_user(db, "short@x.com", "123")
    with pytest.raises(ValueError):
        create_user(db, "admin@example.com", "supersecret1")


def test_rate_limiter():
    r = RateLimiter(limit=5, window=60)
    assert [r.allow("ip") for _ in range(6)] == [True] * 5 + [False]
    assert r.allow("other-ip")


def test_reset_admin_changes_existing_admin_login(db):
    from backend.auth import reset_admin
    seed_admin(db, "old@example.com", "oldsecret1")
    create_user(db, "member@example.com", "membersecret1")
    assert reset_admin(db, "New@Example.com", "newsecret12") is True
    assert authenticate(db, "new@example.com", "newsecret12")["role"] == "admin"
    assert authenticate(db, "old@example.com", "oldsecret1") is None
    assert reset_admin(db, "new@example.com", "newsecret12") is False      # already set: no change
    assert reset_admin(db, "member@example.com", "x" * 10) is False      # email taken by another user
    assert reset_admin(db, "bad-email", "newsecret12") is False
    assert reset_admin(db, "new@example.com", "short") is False


def _people(db):
    def P(key, **f):
        return NormalizedRecord("jobharvest", "person", key, {}, f)
    upsert_records(db, [
        P("p1", full_name="Zara Khan", title="Java Developer Intern", headline="Aspiring dev | ex-Recruiter friendly | open to work",
          linkedin_url="https://www.linkedin.com/in/zara-khan"),
        P("p2", full_name="anil Mehta", title="Senior Recruiter", linkedin_url="https://www.linkedin.com/in/anil-mehta"),
        P("p3", full_name="Meena Iyer", headline="Technical Recruiter at Initech", linkedin_url="https://www.linkedin.com/in/meena-iyer"),
        P("p4", linkedin_url="https://www.linkedin.com/in/bharat-rao-4a5b6c"),         # no name: shown as "Bharat Rao · from link"
        P("p5", linkedin_url="https://in.linkedin.com/in/yusuf-ali-12"),               # no name: "Yusuf Ali · from link"
        P("p6", full_name="Chitra Das", title="HR Manager", linkedin_url="https://www.linkedin.com/in/chitra-das"),
    ])
    # a lead with no name and no LinkedIn link at all (nothing to show as a name)
    db.insert("people", {"full_name": None, "linkedin_url": None, "lead_type": "unknown", "match_confidence": "high", "last_seen": "2026-01-01"})


def test_title_filter_matches_job_title_not_headline(db):
    _people(db)
    names = {r["display_name"] for r in L.list_leads(db, {"title": "recruiter"})["items"]}
    assert "Zara Khan" not in names        # title "Java Developer Intern"; "Recruiter" is only in her headline
    assert "anil Mehta" in names           # title matches
    assert "Meena Iyer" in names           # no title at all: her headline still counts
    # general search may keep matching the headline
    assert "Zara Khan" in {r["display_name"] for r in L.list_leads(db, {"q": "recruiter"})["items"]}


def test_name_sort_uses_displayed_name_ignores_case_empty_last(db):
    _people(db)
    shown = lambda d: [r["display_name"] for r in L.list_leads(db, {}, sort="name", direction=d)["items"]]
    assert shown("asc") == ["anil Mehta", "Chitra Das", "Meena Iyer", "Zara Khan", "Bharat Rao", "Yusuf Ali", None]   # names read from a link come last
    assert shown("desc") == ["Zara Khan", "Meena Iyer", "Chitra Das", "anil Mehta", "Yusuf Ali", "Bharat Rao", None]


def _email_cases(db):
    """Fictional leads, one per email situation."""
    def P(tool, key, **f):
        return NormalizedRecord(tool, "person", key, {}, f)
    upsert_records(db, [
        P("jobharvest", "e1", full_name="Tool Email", email="tool@acme.example", linkedin_url="https://www.linkedin.com/in/e1"),
        P("jobharvest", "e2", full_name="Valid Found", linkedin_url="https://www.linkedin.com/in/e2"),
        P("jobharvest", "e3", full_name="Unverified Found", linkedin_url="https://www.linkedin.com/in/e3"),
        P("talentpulse", "e4", full_name="Invalid Only", linkedin_url="https://www.linkedin.com/in/e4"),
        P("talentpulse", "e5", full_name="Tool Email Bounced", email="gone@acme.example", linkedin_url="https://www.linkedin.com/in/e5"),
        P("talentpulse", "e6", full_name="No Email", linkedin_url="https://www.linkedin.com/in/e6"),
        P("hiringbadge", "e7", full_name="Personal Unverified", linkedin_url="https://www.linkedin.com/in/e7"),
    ])
    pid = {r["full_name"]: r["id"] for r in db.query("SELECT id, full_name FROM people")}
    def cp(name, value, verification, primary=0, line_type=None):
        db.insert("contact_points", {"person_id": pid[name], "kind": "email", "value": value, "provider": "rocketreach",
                                     "verification": verification, "is_primary": primary, "line_type": line_type})
    cp("Valid Found", "valid@acme.example", "valid", 1); db.update("people", pid["Valid Found"], {"email": "valid@acme.example"})
    cp("Unverified Found", "maybe@acme.example", "unknown", 1)          # never copied to the Email field (not valid)
    cp("Invalid Only", "bad@acme.example", "invalid")
    cp("Tool Email Bounced", "gone@acme.example", "invalid")
    cp("Personal Unverified", "personal.u@gmail.example", "unverified", 1, "personal")
    return pid


def test_has_email_is_one_definition_everywhere(db):
    from backend import analytics as A
    pid = _email_cases(db)
    want = {"Tool Email", "Valid Found", "Unverified Found", "Personal Unverified"}
    got = {r["display_name"] for r in L.list_leads(db, {"has_email": "true"}, page_size=200)["items"]}
    assert got == want                                                   # Leads filter
    assert {r["display_name"] for r in L.export_rows(db, {"has_email": "true"})} == want   # exports
    ov = A.overview(db)
    assert ov["leads"]["has_email"] == len(want)                         # Analytics total
    per_tool = {s["tool"]: s.get("has_email") for s in ov["sources"]}
    for tool in ("jobharvest", "talentpulse", "hiringbadge"):            # Analytics per tool == Leads filter per tool
        assert per_tool[tool] == L.list_leads(db, {"has_email": "true", "tool": tool})["total"], tool
    assert per_tool["jobharvest"] == 3 and per_tool["talentpulse"] == 0 and per_tool["hiringbadge"] == 1


def test_unverified_email_is_shown_when_email_field_is_empty(db):
    _email_cases(db)
    rows = {r["display_name"]: r for r in L.list_leads(db, {}, page_size=200)["items"]}
    assert rows["Unverified Found"]["email"] == "maybe@acme.example" and rows["Unverified Found"]["email_status"] == "unknown"
    assert rows["Personal Unverified"]["email"] == "personal.u@gmail.example"
    assert rows["Invalid Only"]["email"] in (None, "")                   # an invalid email is never shown as the email
    assert rows["Tool Email"]["email"] == "tool@acme.example"            # a tool's email is unchanged
    assert db.one("SELECT email FROM people WHERE full_name='Unverified Found'")["email"] is None   # display only, nothing stored
