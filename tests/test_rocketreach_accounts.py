import io, json, zipfile
from backend import auth
from backend.config import Settings
from backend.db import Database
from backend.providers.rocketreach import RocketReach, parse_profile, parse_web_profile
from backend.web import create_app
from tests.test_phase2 import mkcamp, mkperson
from tests.test_web import Client, PW, routes
from backend.rocketreach_routes import EXTENSION_VERSION as EXT_V

# a RocketReach profile as the website returns it (same format as the paid API, plus office_phones)
PROFILE = {"id": 1, "status": "complete", "name": "Asha Rao", "current_employer": "Globex", "current_title": "Talent Lead",
           "emails": [{"email": "asha@globex.com", "smtp_valid": "valid", "grade": "A", "type": "professional"},
                      {"email": "rao@globex.com", "smtp_valid": "invalid", "grade": "F", "type": "professional"}],
           "phones": [{"number": "+91 90000 00001", "grade": "A-", "type": "mobile"}],
           "office_phones": [{"number": "+1 888-000-0000", "grade": "B"}]}


def setup():
    seen = []
    def http(url, headers):
        seen.append(headers.get("Api-Key"))
        if "/account" in url:
            return 200, json.dumps({"first_name": "Rocket"})
        return 200, json.dumps({**PROFILE, "status": "complete"})
    s = Settings(testing=True, secret_key="s1", admin_email="admin@example.com", admin_password=PW, rocketreach_api_key="")
    app = create_app(s, Database("sqlite:///:memory:"), http_get=routes(), provider=RocketReach("", http=http, sleep=lambda x: None))
    db = app.config["DB"]
    auth.create_user(db, "ana@example.com", "anapass123", "user"); auth.create_user(db, "ben@example.com", "benpass123", "user")
    ana, ben, admin = Client(app), Client(app), Client(app)
    ana.login("ana@example.com", "anapass123"); ben.login("ben@example.com", "benpass123"); admin.login()
    return app, db, ana, ben, admin, seen


def put(c, path, body):
    return c.c.put(path, json=body, headers=c.h())


def test_web_profile_reads_the_websites_validity_and_confidence_grade():
    web = {"status": "complete", "name": "Sara Example", "emails": [
        {"email": "s.example@gmail.example", "validity": "valid", "confidence_grade": "A", "type": "personal"},
        {"email": "sd@oldco.example", "validity": "invalid", "confidence_grade": "F", "type": "professional"},
        {"email": "x@oldco.example", "validity": "unknown", "confidence_grade": "B", "type": "professional"}]}
    r = parse_web_profile(web)
    assert [(e.value, e.verification, e.grade, e.line_type) for e in r.emails] == [
        ("s.example@gmail.example", "valid", "A", "personal"), ("sd@oldco.example", "invalid", "F", "work"), ("x@oldco.example", "unknown", "B", "work")]


def test_web_profile_parses_like_the_api_plus_office_lines():
    api, web = parse_profile(PROFILE), parse_web_profile(PROFILE)
    assert [(e.value, e.verification) for e in web.emails] == [(e.value, e.verification) for e in api.emails]
    assert [p.value for p in web.phones] == [p.value for p in api.phones] == ["+91 90000 00001"]
    assert [p.value for p in web.company_phones] == ["+1 888-000-0000"] and web.credits_used == 0
    assert parse_web_profile({"status": "complete", "name": "X", "office_phones": [{"number": "+1 555 000 1111"}]}).status == "matched"


def test_each_user_runs_with_their_own_key_and_falls_back_to_the_company_key():
    app, db, ana, ben, admin, seen = setup()
    assert ana.get("/api/enrich/config").get_json()["configured"] is False          # nobody has a key yet
    v = put(ana, "/api/me/rocketreach", {"api_key": "ANAKEY123456789"}).get_json()
    assert v["has_own_key"] and v["masked"] == "ANAK••••6789"
    assert "ANAKEY123456789" not in json.dumps(ana.get("/api/me/rocketreach").get_json())
    put(admin, "/api/settings/rocketreach", {"api_key": "COMPANYKEY000000"})
    cid = mkcamp(db, [mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha", "Globex")])
    ana.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 1, "include_done": True})
    ben.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 1, "include_done": True})
    assert seen == ["ANAKEY123456789", "COMPANYKEY000000"]                              # ana's key, then the company key for ben
    assert ben.get("/api/settings/rocketreach").status_code == 403                    # company key is admin-only
    assert ana.post("/api/me/rocketreach/test", json={}).get_json()["ok"] is True


def test_extension_signs_in_and_only_handles_its_own_users_runs():
    app, db, ana, ben, admin, _ = setup()
    put(ana, "/api/me/rocketreach", {"method": "extension"})
    cfg = ana.get("/api/enrich/config").get_json()
    assert cfg["extension"] and cfg["configured"] and cfg["extension_online"] is False
    a, b = mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha", "Globex"), mkperson(db, "Ravi K", "https://www.linkedin.com/sales/lead/x", "Initech")
    cid = mkcamp(db, [a, b])
    # not set up yet: told so, and Run is refused
    assert ana.get("/api/enrich/config").get_json()["extension_set_up"] is False
    assert ana.post(f"/api/campaigns/{cid}/enrich/estimate", json={}).get_json()["configured"] is False
    assert "Set up the LeadDeck extension" in ana.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5}).get_json()["error"]
    ext = app.test_client()
    assert app.test_client().post("/api/ext/pair").status_code in (302, 401)            # only a logged-in page can connect it
    tok = ana.post("/api/ext/pair").get_json()["token"]                                 # ana's LeadDeck page connects her extension
    assert ana.get("/api/me/rocketreach").get_json()["extension_connected"] is True       # set up: no download prompt any more
    assert ana.post(f"/api/campaigns/{cid}/enrich/estimate", json={}).get_json()["configured"] is True
    r = ana.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5})
    assert r.status_code == 202 and r.get_json()["status"] == "queued"
    ben_tok = ben.post("/api/ext/pair").get_json()["token"]
    H = lambda t: {"X-LeadDeck-Token": t, "X-LeadDeck-Ext-Version": EXT_V}
    assert ext.post("/api/ext/next", headers=H(ben_tok)).get_json()["job"] is None     # ben's browser never gets ana's run
    job = ext.post("/api/ext/next", headers=H(tok)).get_json()["job"]
    assert [p["id"] for p in job["people"]] == [a, b]
    assert ana.get("/api/enrich/config").get_json()["extension_online"] is True
    items = [{"person_id": a, "state": "ok", "profile": PROFILE}, {"person_id": b, "state": "none"}]
    assert ext.post("/api/ext/results", json={"run_id": job["run_id"], "items": items}, headers=H(ben_tok)).status_code == 403
    assert ext.post("/api/ext/results", json={"run_id": job["run_id"], "items": items}, headers=H(tok)).get_json()["saved"] == ["matched", "not_found"]
    assert ext.post("/api/ext/finish", json={"run_id": job["run_id"], "status": "ok", "note": "2 lead(s) in 9s"}, headers=H(tok)).get_json()["status"] == "ok"
    run = db.one("SELECT * FROM enrichment_runs WHERE id=?", (job["run_id"],))
    assert run["matched"] == 1 and run["not_found"] == 1 and run["credits_used"] == 0 and run["provider"] == "rocketreach-ext"
    assert db.one("SELECT email FROM people WHERE id=?", (a,))["email"] == "asha@globex.com"
    assert ext.post("/api/ext/next", headers=H("nope")).status_code == 401
    ext.post("/api/ext/logout", headers=H(tok))
    assert ext.post("/api/ext/next", headers=H(tok)).status_code == 401
    me = ana.get("/api/me/rocketreach").get_json()
    assert me["extension_connected"] is False and me["extension_online"] is False   # signed out: never shown as connected


def test_extension_download_contains_the_extension():
    app, db, ana, *_ = setup()
    r = ana.get("/extension.zip")
    names = zipfile.ZipFile(io.BytesIO(r.data)).namelist()
    assert r.status_code == 200 and "manifest.json" in names and "background.js" in names
    manifest = json.loads(zipfile.ZipFile(io.BytesIO(r.data)).read("manifest.json"))
    assert manifest["content_scripts"][0]["matches"] == ["http://localhost/*"]             # made for this site only
    assert "__LEADDECK_ORIGIN__" not in json.dumps(manifest)
    assert app.test_client().get("/extension.zip").status_code in (302, 401)          # login required


def test_extension_api_allows_only_extension_origins():
    app, *_ = setup()
    c = app.test_client()
    r = c.post("/api/ext/next", json={}, headers={"Origin": "chrome-extension://abcdef"})
    assert r.headers.get("Access-Control-Allow-Origin") == "chrome-extension://abcdef"
    assert c.post("/api/ext/next", json={}, headers={"Origin": "https://evil.example"}).headers.get("Access-Control-Allow-Origin") is None
    assert c.post("/api/leads", json={}, headers={"Origin": "chrome-extension://abcdef"}).headers.get("Access-Control-Allow-Origin") is None


def test_the_app_defaults_everyone_to_the_free_extension():
    from backend.config import get_settings
    assert get_settings({}).rocketreach_default_method == "extension"
    assert get_settings({"ROCKETREACH_DEFAULT_METHOD": "api"}).rocketreach_default_method == "api"


def test_a_run_the_browser_stopped_is_resumed_without_repeating_people():
    app, db, ana, *_ = setup()
    put(ana, "/api/me/rocketreach", {"method": "extension"})
    tok = ana.post("/api/ext/pair").get_json()["token"]
    a, b = mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha", "Globex"), mkperson(db, "Ravi K", "https://www.linkedin.com/in/ravi", "Initech")
    cid = mkcamp(db, [a, b])
    ana.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5})
    ext, H = app.test_client(), {"X-LeadDeck-Token": tok, "X-LeadDeck-Ext-Version": EXT_V}
    job = ext.post("/api/ext/next", headers=H).get_json()["job"]
    ext.post("/api/ext/results", json={"run_id": job["run_id"], "items": [{"person_id": a, "state": "ok", "profile": PROFILE}]}, headers=H)
    assert ext.post("/api/ext/next", headers=H).get_json()["job"] is None             # still running: not handed out twice
    from datetime import datetime, timedelta, timezone
    quiet = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    db.execute("UPDATE enrichment_runs SET progress_at=? WHERE id=?", (quiet, job["run_id"]))   # the browser went quiet 5 min ago
    again = ext.post("/api/ext/next", headers=H).get_json()["job"]
    assert again["run_id"] == job["run_id"] and [p["id"] for p in again["people"]] == [b]   # resumes with who is left


def test_jobs_carry_the_lookup_recipe_and_old_extensions_are_asked_to_update():
    from backend.rocketreach_routes import ENGINE, EXTENSION_VERSION
    app, db, ana, *_ = setup()
    put(ana, "/api/me/rocketreach", {"method": "extension"})
    tok = ana.post("/api/ext/pair").get_json()["token"]
    cid = mkcamp(db, [mkperson(db, "Asha Rao", "https://www.linkedin.com/in/asha", "Globex")])
    ana.post(f"/api/campaigns/{cid}/enrich", json={"confirm": True, "lead_cap": 5})
    ext = app.test_client()
    old = ext.post("/api/ext/next", headers={"X-LeadDeck-Token": tok, "X-LeadDeck-Ext-Version": "1.1.0"}).get_json()
    assert old["job"] is None and old["update_required"] is True                      # run stays queued, not lost
    me = ana.get("/api/me/rocketreach").get_json()
    assert me["extension_outdated"] is True and me["extension_version"] == "1.1.0" and me["extension_latest"] == EXTENSION_VERSION
    assert ana.get("/api/enrich/config").get_json()["extension_outdated"] is True
    new = ext.post("/api/ext/next", headers={"X-LeadDeck-Token": tok, "X-LeadDeck-Ext-Version": EXTENSION_VERSION}).get_json()
    assert new["job"] and new["engine"] == ENGINE                                     # the recipe comes from the server
    assert ana.get("/api/me/rocketreach").get_json()["extension_outdated"] is False


def _extension_run(scenario=""):
    """Run the real background.js against a fake RocketReach (tests/extension_run.js)."""
    import json, pathlib, shutil, subprocess
    import pytest
    from backend.rocketreach_routes import ENGINE
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = pathlib.Path(__file__).with_name("extension_run.js")
    r = subprocess.run([node, str(js), json.dumps(ENGINE), scenario], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout), ENGINE


def test_extension_run_note_says_where_the_time_went():
    """p2 gets one 429 (5 s wait), p3's profile needs 8 polls."""
    out, ENGINE = _extension_run()
    assert out["finish"]["status"] == "ok" and [x["state"] for x in out["results"]] == ["ok"] * 3
    assert all(set(x) <= {"person_id", "state", "profile", "error"} for x in out["results"])   # timings stay out of the data
    note = out["finish"]["note"]
    assert note.startswith("3 lead(s) in 11s; RocketReach Person Exports 100 before, 100 after; ")
    assert "lookups 8s, retry pause 0s, saving 9s; RocketReach slow-downs (429): 1; " in note
    assert "slowest person 8s (429 waits 0s, speed limit 0s, waiting for profile 8s)" in note
    assert len(note) < 500
    assert out["calls"].count(ENGINE["search_path"]) == 4 and out["calls"].count(ENGINE["lookup_path"]) == 3   # no extra calls


def test_extension_works_in_its_own_tab_and_keeps_the_speed_limit():
    out, _ = _extension_run()
    assert out["tabs"] == 1 and out["closed"] == [1]        # its own tab, closed afterwards; the user's tab is never used
    assert out["seeded"] == [1]                             # a lookup from 5 s ago still counts, one from 90 s ago does not
    assert len(out["starts"]) == 4                          # ... and these 3 lookups count for the next run


def test_extension_retries_a_stuck_tab_once_and_loses_nothing():
    out, _ = _extension_run("stuck")
    assert out["finish"]["status"] == "ok" and "RocketReach tab reopened 1 time(s)" in out["finish"]["note"]
    assert sorted((x["person_id"], x["state"]) for x in out["results"]) == [(1, "ok"), (2, "ok"), (3, "ok")]
    assert out["tabs"] == 2 and out["closed"] == [1, 2]


def test_extension_that_stays_stuck_keeps_what_it_found_and_says_so():
    out, _ = _extension_run("dead")
    assert out["finish"]["status"] == "failed" and sorted(x["person_id"] for x in out["results"]) == [1, 3]
    assert out["finish"]["note"] == ("Stopped while looking people up: RocketReach stopped answering, also in a new tab. "
                                     "2 of 3 lead(s) saved; run again for the rest.")
    assert out["tabs"] == 2                                 # one retry, not an endless loop


def test_extension_stops_when_logged_out():
    out, _ = _extension_run("logout")
    assert out["finish"]["status"] == "failed" and "log in to rocketreach.co again" in out["finish"]["note"]
    assert 2 not in [x["person_id"] for x in out["results"]] and out["tabs"] == 1
