import dataclasses
from app.config import Settings
from app.db import Database
from app.providers.base import ProviderError
from app.providers.rocketreach_web import RocketReachWeb, result_from_profile
from app.web import create_app
from scripts import rr_helper
from tests.test_phase2 import mkcamp, mkperson
from tests.test_rocketreach_web import PROFILE
from tests.test_web import Client, PW, routes


class ServerWeb(RocketReachWeb):  # the hosted site: cannot open Edge itself
    def configured(self): return False


def setup():
    s = Settings(testing=True, secret_key="s1", admin_email="admin@example.com", admin_password=PW)
    app = create_app(s, Database("sqlite:///:memory:"), http_get=routes(), web_provider=ServerWeb())
    c = Client(app); c.login()
    c.c.put("/api/settings/rocketreach", json={"method": "website"}, headers=c.h())
    token = c.post("/api/settings/rocketreach/helper-token").get_json()["token"]
    db = app.config["DB"]
    a = mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha-rao", "Globex")
    b = mkperson(db, "Ravi Kumar", "https://www.linkedin.com/in/ravi", "Initech")
    nourl = mkperson(db, "No Url", None, "Acme")
    return app, c, token, db, mkcamp(db, [a, b, nourl]), a, b


def hp(app, token, path, body=None):
    return app.test_client().post(path, json=body or {}, headers={"X-Helper-Token": token})


def test_live_site_queues_and_helper_saves_results_like_the_api():
    app, c, token, db, cid, a, b = setup()
    cfg = c.get("/api/enrich/config").get_json()
    assert cfg["helper"] and cfg["configured"] and cfg["helper_online"] is False
    assert c.post(f"/api/campaigns/{cid}/enrich/estimate", json={}).get_json()["configured"] is True  # Run button enabled
    r = c.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 10})
    assert r.status_code == 202 and r.get_json()["status"] == "queued"
    assert c.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 10}).status_code == 409  # one at a time
    job = hp(app, token, "/api/helper/next").get_json()["job"]
    assert [p["id"] for p in job["people"]][:2] == [a, b]                # name+company leads are looked up too
    assert c.get("/api/enrich/config").get_json()["helper_online"] is True
    rid = job["run_id"]
    found = dataclasses.asdict(result_from_profile({**PROFILE, "name": "Asha Rao"}))
    assert hp(app, token, "/api/helper/result", {"run_id": rid, "person_id": a, "result": found}).get_json()["saved"] == "matched"
    assert hp(app, token, "/api/helper/result", {"run_id": rid, "person_id": a, "result": found}).get_json()["saved"] == "duplicate"
    wrong = dataclasses.asdict(result_from_profile({**PROFILE, "name": "Somebody Else"}))
    assert hp(app, token, "/api/helper/result", {"run_id": rid, "person_id": b, "result": wrong}).get_json()["saved"] == "mismatch"
    assert hp(app, token, "/api/helper/finish", {"run_id": rid, "status": "ok"}).get_json()["status"] == "ok"
    run = db.one("SELECT * FROM enrichment_runs WHERE id=?", (rid,))
    assert run["matched"] == 1 and run["errors"] == 1 and run["credits_used"] == 0 and "different person" in run["note"]
    emails = [r["value"] for r in db.query("SELECT value FROM contact_points WHERE person_id=? AND kind='email'", (a,))]
    assert "asha@globex.com" in emails and db.one("SELECT email FROM people WHERE id=?", (a,))["email"] == "asha@globex.com"
    assert not db.query("SELECT 1 AS x FROM contact_points WHERE person_id=?", (b,))   # wrong person never saved
    assert db.one("SELECT 1 AS x FROM crm_leads WHERE person_id=?", (a,))


def test_helper_routes_need_the_token_and_validate_input():
    app, c, token, db, cid, a, b = setup()
    assert hp(app, "wrong", "/api/helper/next").status_code == 401
    assert app.test_client().post("/api/helper/next", json={}).status_code == 401
    assert hp(app, token, "/api/helper/next").get_json()["job"] is None
    c.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 1})
    rid = hp(app, token, "/api/helper/next").get_json()["job"]["run_id"]
    assert hp(app, token, "/api/helper/result", {"run_id": rid, "person_id": b, "result": {"status": "not_found"}}).status_code == 400  # not in run
    assert hp(app, token, "/api/helper/result", {"run_id": "x", "person_id": a}).status_code == 400
    old = token
    token = c.post("/api/settings/rocketreach/helper-token").get_json()["token"]
    assert hp(app, old, "/api/helper/next").status_code == 401 and hp(app, token, "/api/helper/next").status_code == 200


def test_batch_results_route_saves_many_at_once():
    app, c, token, db, cid, a, b = setup()
    c.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 10})
    rid = hp(app, token, "/api/helper/next").get_json()["job"]["run_id"]
    items = [{"person_id": a, "result": dataclasses.asdict(result_from_profile({**PROFILE, "name": "Asha Rao"}))},
             {"person_id": b, "result": {"status": "not_found"}}]
    assert hp(app, token, "/api/helper/results", {"run_id": rid, "items": items}).get_json()["saved"] == ["matched", "not_found"]
    assert hp(app, token, "/api/helper/results", {"run_id": rid, "items": [{}] * 101}).status_code == 400


def test_helper_script_runs_a_job_in_batches_and_stops_on_login_page():
    sent = []
    class FakeSite:
        def post(self, path, body=None):
            sent.append((path, body))
            return {"saved": ["matched"] * len((body or {}).get("items") or [])}
    class Web(RocketReachWeb):
        calls = 0
        def exports_left(self): return 1325
        def lookup_many(self, people):
            Web.calls += 1
            if Web.calls == 2: raise ProviderError("Not logged in to RocketReach")
            return [result_from_profile({**PROFILE, "name": p["full_name"]}) for p in people]
    people = [{"id": i, "full_name": f"P{i}"} for i in range(30)]          # 30 people = 2 batches of 25 + 5
    rr_helper.run_job(FakeSite(), {"run_id": 7, "people": people}, Web())
    assert [p for p, _ in sent] == ["/api/helper/results", "/api/helper/finish"]
    assert len(sent[0][1]["items"]) == 25 and sent[0][1]["items"][0]["result"]["emails"][0]["value"] == "asha@globex.com"
    fin = sent[-1][1]
    assert fin["status"] == "failed" and "Not logged in" in fin["note"] and "Person Exports 1325 before, 1325 after" in fin["note"]
