from app import enrich as E
from app.providers.rocketreach_web import RocketReachWeb, _clean_link, result_from_profile
from tests.test_phase2 import mkcamp, mkperson
from tests.test_settings import make, put

# what RocketReach's website returns for a revealed person (same format as the paid API)
PROFILE = {"id": 1, "status": "complete", "name": "Asha Rao", "current_employer": "Globex", "current_title": "Talent Lead",
           "location": "Pune, MH, IN",
           "emails": [{"email": "asha@globex.com", "smtp_valid": "valid", "grade": "A", "type": "professional"},
                      {"email": "asha.r@gmail.com", "smtp_valid": "inconclusive", "grade": "B", "type": "personal"},
                      {"email": "rao@globex.com", "smtp_valid": "invalid", "grade": "F", "type": "professional"}],
           "phones": [{"number": "+91 90000 00001", "grade": "A-", "type": "mobile"}],
           "office_phones": [{"number": "+1 888-000-0000", "grade": "B"}]}


def test_website_profile_parses_exactly_like_the_paid_api():
    r = result_from_profile(PROFILE)
    assert r.status == "matched" and r.credits_used == 0 and r.matched_name == "Asha Rao" and r.matched_employer == "Globex"
    assert [(e.value, e.verification, e.line_type) for e in r.emails] == [
        ("asha@globex.com", "valid", "work"), ("asha.r@gmail.com", "unknown", "personal"), ("rao@globex.com", "invalid", "work")]
    assert [(p.value, p.verification, p.line_type) for p in r.phones] == [("+91 90000 00001", "valid", "mobile")]
    assert [p.value for p in r.company_phones] == ["+1 888-000-0000"]
    assert result_from_profile({"status": "complete", "name": "X", "emails": [], "phones": []}).status == "not_found"
    only_office = result_from_profile({"status": "complete", "name": "X", "office_phones": [{"number": "+1 555 000 1111"}]})
    assert only_office.status == "matched" and only_office.company_phones


def test_only_public_profile_links_are_searched_by_link():
    assert _clean_link("https://www.linkedin.com/in/asha") == "https://www.linkedin.com/in/asha"
    assert _clean_link("https://www.linkedin.com/sales/lead/ACw") == "" and _clean_link(None) == ""


class FakeWeb(RocketReachWeb):
    def __init__(self):
        super().__init__(); self.batches, self.closed = [], 0
    def configured(self): return True
    def lookup_many(self, people):
        self.batches.append([p["full_name"] for p in people])
        return [result_from_profile({**PROFILE, "name": p["full_name"]}) for p in people]
    def close(self): self.closed += 1


def test_method_switch_runs_enrichment_in_batches_and_closes_browser():
    web = FakeWeb()
    app, _, _, _ = make()
    import app.web as W
    from app.config import Settings
    from tests.test_web import Client, PW, routes
    s = Settings(testing=True, secret_key="s1", admin_email="admin@example.com", admin_password=PW)
    a = W.create_app(s, app.config["DB"], http_get=routes(), web_provider=web)
    cl = Client(a); cl.login()
    assert put(cl, {"method": "website"}).get_json()["method"] == "website"
    cfg = cl.get("/api/enrich/config").get_json()
    assert cfg["method"] == "website" and cfg["configured"] and cfg["unlimited"]
    db = a.config["DB"]
    with_url = mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha-rao", "Globex")
    sales = mkperson(db, "Ravi K", "https://www.linkedin.com/sales/lead/x", "Initech")
    cid = mkcamp(db, [with_url, sales])
    est = cl.post(f"/api/campaigns/{cid}/enrich/estimate", json={}).get_json()
    assert est["would_look_up"] == 2 and est["estimated_credits"] == 0
    run = cl.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5}).get_json()
    assert run["status"] == "ok" and run["matched"] == 2 and run["credits_used"] == 0
    assert web.batches == [["Asha Rao", "Ravi K"]] and web.closed == 1     # one batch, not one call per lead
    assert db.one("SELECT COUNT(*) AS n FROM contact_points WHERE person_id=?", (with_url,))["n"] >= 3
    assert put(cl, {"method": "nope"}).status_code == 400
    assert put(cl, {"method": "api"}).get_json()["method"] == "api"


def test_browser_closed_and_run_failed_when_rocketreach_logs_out():
    from app.providers.base import ProviderError
    class LoggedOut(FakeWeb):
        def lookup_many(self, people): raise ProviderError("Not logged in to RocketReach")
    web = LoggedOut()
    app, _, _, _ = make()
    db = app.config["DB"]; cid = mkcamp(db, [mkperson(db, "A", "https://www.linkedin.com/in/a")])
    r = E.run_enrichment(db, web, cid, 5, 5)
    assert web.closed == 1 and r["status"] == "failed" and "Not logged in" in r["note"]
