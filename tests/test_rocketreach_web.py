from app import enrich as E
from app.providers.base import ProviderResult
from app.providers.rocketreach_web import RocketReachWeb, parse_card
from tests.test_phase2 import mkcamp, mkperson
from tests.test_settings import make, put

CARD = {"name": "Asha Rao", "company": "Globex", "title": "Talent Lead", "location": "Pune, IN", "contacts": [
    {"href": "mailto:asha@globex.com", "text": "asha@glob...", "grade": "A", "label": "Work Email"},
    {"href": "mailto:asha@globex.com", "text": "asha@glob...", "grade": "A", "label": ""},          # mobile + desktop copy
    {"href": "mailto:asha.r@gmail.com", "text": "", "grade": "B", "label": ""},
    {"href": "tel:919000000001", "text": "+91 90000 00001", "grade": "A-", "label": "Recommended Mobile Phone"},
    {"href": "tel:919000000001", "text": "+91 90000 00001", "grade": "A-", "label": "Recommended Mobile Phone"},
    {"href": "tel:18880000000", "text": "+1 888-000-0000", "grade": "B", "label": "Company HQ Phone"}]}


def test_parse_card_reads_full_contacts_grades_and_types():
    r = parse_card(CARD)
    assert r.status == "matched" and r.credits_used == 0 and r.matched_name == "Asha Rao" and r.matched_employer == "Globex"
    assert [(e.value, e.verification, e.line_type) for e in r.emails] == [("asha@globex.com", "valid", "work"), ("asha.r@gmail.com", "unknown", "personal")]
    assert [(p.value, p.line_type) for p in r.phones] == [("+91 90000 00001", "mobile")]
    assert [p.value for p in r.company_phones] == ["+1 888-000-0000"]
    assert parse_card({"name": "X", "contacts": []}).status == "not_found"


class FakeWeb(RocketReachWeb):
    def __init__(self):
        super().__init__(); self.seen, self.closed = [], 0
    def configured(self): return True
    def lookup(self, person):
        self.seen.append(person["linkedin_url"])
        return parse_card({**CARD, "name": person["full_name"]})
    def close(self): self.closed += 1


def test_method_switch_runs_enrichment_through_the_website_and_closes_browser():
    web = FakeWeb()
    app, _, _, _ = make()
    import app.web as W  # create a fresh app with the fake website provider on the same db
    from app.config import Settings
    from tests.test_web import Client, PW, routes
    s = Settings(testing=True, secret_key="s1", admin_email="admin@example.com", admin_password=PW)
    a = W.create_app(s, app.config["DB"], http_get=routes(), web_provider=web)
    cl = Client(a); cl.login()
    assert put(cl, {"method": "website"}).get_json()["method"] == "website"
    cfg = cl.get("/api/enrich/config").get_json()
    assert cfg["method"] == "website" and cfg["configured"] and cfg["unlimited"]
    db = a.config["DB"]
    with_url, without = mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha-rao", "Globex"), mkperson(db, "Ravi K", None, "Initech")
    cid = mkcamp(db, [with_url, without])
    est = cl.post(f"/api/campaigns/{cid}/enrich/estimate", json={}).get_json()
    assert est["would_look_up"] == 2 and est["skipped"]["cannot_match"] == 0 and est["estimated_credits"] == 0
    run = cl.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5}).get_json()
    assert run["status"] == "ok" and run["matched"] == 2 and run["credits_used"] == 0
    assert web.seen == ["https://www.linkedin.com/in/asha-rao", None] and web.closed == 1
    assert db.one("SELECT COUNT(*) AS n FROM contact_points WHERE person_id=?", (with_url,))["n"] >= 2
    assert put(cl, {"method": "nope"}).status_code == 400
    assert put(cl, {"method": "api"}).get_json()["method"] == "api"


def test_browser_closed_even_when_lookup_raises():
    class Boom(FakeWeb):
        def lookup(self, person): raise RuntimeError("x")
    web = Boom()
    app, _, _, _ = make()
    db = app.config["DB"]; cid = mkcamp(db, [mkperson(db, "A", "https://www.linkedin.com/in/a")])
    r = E.run_enrichment(db, web, cid, 5, 5)
    assert web.closed == 1 and r["errors"] == 1


def test_lookup_without_linkedin_url_is_an_error_not_a_browser_launch():
    r = RocketReachWeb().lookup({"full_name": "A", "linkedin_url": None})
    assert isinstance(r, ProviderResult) and r.status == "error"
    r = RocketReachWeb().lookup({"full_name": "A", "linkedin_url": "https://www.linkedin.com/sales/lead/x"})
    assert r.status == "error"   # Sales Navigator link and no company: nothing to search on


def test_sales_navigator_link_falls_back_to_name_and_company():
    went = []
    class Page:
        url = ""
        def goto(self, u, wait_until=None): went.append(u)
    w = RocketReachWeb(sleep=lambda s: None)
    w._open = lambda: Page()
    w._wait_for_results = lambda page: "none"
    r = w.lookup({"full_name": "joshna Maram", "company_name": "Wipro-Microsoft", "linkedin_url": "https://www.linkedin.com/sales/lead/ACw"})
    assert r.status == "not_found" and len(went) == 2
    assert "name=joshna%20Maram&current_employer=Wipro-Microsoft" in went[0] and went[1].split("current_employer=")[1].startswith("Wipro&")
