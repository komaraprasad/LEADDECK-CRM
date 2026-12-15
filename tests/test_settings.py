import json
from backend import auth, settings_store as SS
from backend.config import Settings
from backend.db import Database
from backend.providers.rocketreach import RocketReach
from backend.web import create_app
from tests.test_web import Client, PW, routes

KEY = "rrkey1234567890abcdef"


def make(secret="s1", env_key="", db=None, http=None):
    calls = []
    def h(url, headers):
        calls.append((url, headers))
        return http(url, headers) if http else (200, json.dumps({"first_name": "Test", "last_name": "Account"}))
    s = Settings(testing=True, secret_key=secret, admin_email="admin@example.com", admin_password=PW, rocketreach_api_key=env_key)
    rr = RocketReach(env_key, http=h, sleep=lambda s: None)
    app = create_app(s, db or Database("sqlite:///:memory:"), http_get=routes(), provider=rr)
    c = Client(app); c.login()
    return app, c, rr, calls


def put(c, body):
    return c.c.put("/api/settings/rocketreach", json=body, headers=c.h())


def test_admin_saves_key_encrypted_masked_and_applied_without_restart():
    app, c, rr, _ = make()
    assert c.get("/api/settings/rocketreach").get_json()["configured"] is False
    v = put(c, {"api_key": KEY}).get_json()
    assert v["configured"] and v["source"] == "saved" and v["masked"] == "rrke••••cdef"
    stored = app.config["DB"].one("SELECT value FROM app_settings WHERE key='rocketreach_api_key'")["value"]
    assert KEY not in stored                                   # encrypted at rest
    assert KEY not in c.get("/api/settings/rocketreach").get_data(as_text=True)  # never sent back in full
    assert rr.configured() and c.get("/api/enrich/config").get_json()["configured"] is True
    v = c.delete("/api/settings/rocketreach/key").get_json()
    assert v["configured"] is False and not rr.configured()


def test_saved_key_wins_over_environment_and_env_is_the_fallback():
    _, c, rr, _ = make(env_key="envkey000000000000")
    assert c.get("/api/settings/rocketreach").get_json()["source"] == "environment"
    put(c, {"api_key": KEY})
    assert rr._key == KEY
    c.delete("/api/settings/rocketreach/key")
    assert rr._key == "envkey000000000000"


def test_plan_and_lookup_type_settings():
    _, c, rr, _ = make()
    assert put(c, {"unlimited": False, "lookup_type": "phone"}).get_json()["unlimited"] is False
    assert rr.credits_per_lookup == 1 and rr.lookup_type == "phone"
    assert put(c, {"lookup_type": "bogus"}).status_code == 400
    assert put(c, {"api_key": "has space"}).status_code == 400


def test_changed_secret_key_asks_for_reentry_instead_of_breaking():
    db = Database("sqlite:///:memory:")
    _, c, _, _ = make(secret="old", db=db)
    put(c, {"api_key": KEY})
    _, c2, rr2, _ = make(secret="new", db=db)
    v = c2.get("/api/settings/rocketreach").get_json()
    assert v["needs_reentry"] is True and v["configured"] is False and not rr2.configured()


def test_connection_check_uses_account_endpoint_and_hides_key():
    _, c, _, calls = make()
    r = c.post("/api/settings/rocketreach/test", json={"api_key": KEY}).get_json()
    assert r == {"ok": True, "account": "Test Account"} and calls[0][0].endswith("/account") and KEY not in calls[0][0]
    _, c, _, _ = make(http=lambda u, h: (401, "nope"))
    r = c.post("/api/settings/rocketreach/test", json={"api_key": KEY}).get_json()
    assert r["ok"] is False and KEY not in r["error"]


def test_only_admins_can_see_or_change_rocketreach_settings():
    app, _, _, _ = make()
    auth.create_user(app.config["DB"], "user@example.com", "userpass123", "user")
    u = Client(app); u.login("user@example.com", "userpass123")
    assert u.get("/api/settings/rocketreach").status_code == 403
    assert u.c.put("/api/settings/rocketreach", json={"api_key": KEY}, headers=u.h()).status_code == 403
    assert u.post("/api/settings/rocketreach/test", json={}).status_code == 403


def test_mask():
    assert SS.mask("") == "" and SS.mask("short") == "••••" and SS.mask(KEY) == "rrke••••cdef"


def test_encryption_round_trip_tamper_and_wrong_secret():
    t = SS.encrypt("s1", KEY)
    assert KEY not in t and SS.decrypt("s1", t) == KEY and SS.encrypt("s1", KEY) != t   # random nonce
    assert SS.decrypt("other", t) is None
    raw = bytearray(t.encode()); raw[10] = ord("A") if raw[10] != ord("A") else ord("B")
    assert SS.decrypt("s1", raw.decode()) is None and SS.decrypt("s1", "garbage") is None
