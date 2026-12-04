"""RocketReach accounts: every user connects their own RocketReach, either way works on any host.

* API key (paid): each user saves their own key on the Sync page; their runs use it. An admin can also save a
  company key that users without their own key fall back to. Each person found uses one of the key owner's
  RocketReach Person Exports.
* LeadDeck extension (free on plans with unlimited lookups): the user installs the LeadDeck browser extension
  (downloaded from this site, so it works only with this site); it connects itself when the user opens LeadDeck. Run enrichment queues the job; the extension looks the people up inside that user's
  own browser, with that user's own RocketReach login, and sends RocketReach's profiles back. They are parsed by the
  same code as API results. No RocketReach password or session ever reaches this server.
"""
from __future__ import annotations
import hashlib
import hmac
import io
import pathlib
import secrets
import zipfile
from datetime import datetime, timezone
from flask import jsonify, request, send_file
from app import enrich as E, settings_store as SS
from app.db import now_iso
from app.providers.base import Provider
from app.providers.rocketreach import RocketReach, parse_web_profile

EXTENSION_DIR = pathlib.Path(__file__).resolve().parent.parent / "extension"
EXT_ONLINE_S = 90  # the extension checks in at least every 30 s while the browser is open
METHODS = ("api", "extension")


class ExtensionProvider(Provider):
    """Marks runs done by the user's browser extension (the lookups happen in the browser, not here)."""
    name = "rocketreach-ext"
    credits_per_lookup = 0


def _k(uid: int, name: str) -> str:
    return f"user:{uid}:{name}"


def register(app, db, settings, provider, login_required, admin_required, current_user):
    ext_provider = ExtensionProvider()

    # ------------------------------------------------------------ company key (admin, optional fallback)
    def company() -> dict:
        key, unreadable = SS.get_secret(db, app.secret_key, "rocketreach_api_key")
        unl, lt = SS.get(db, "rocketreach_unlimited"), SS.get(db, "rocketreach_lookup_type")
        return {"api_key": key or settings.rocketreach_api_key, "saved": bool(key), "unreadable": unreadable,
                "unlimited": settings.rocketreach_unlimited if unl is None else unl == "1",
                "lookup_type": settings.rocketreach_lookup_type if lt is None else lt}

    def apply_company():
        if isinstance(provider, RocketReach):
            c = company()
            provider.reconfigure(c["api_key"], c["lookup_type"], c["unlimited"])

    apply_company()

    # ------------------------------------------------------------ per-user settings
    def user_key(uid: int) -> tuple[str | None, bool]:
        return SS.get_secret(db, app.secret_key, _k(uid, "rocketreach_api_key"))

    def user_method(uid: int) -> str:
        m = SS.get(db, _k(uid, "rocketreach_method"))
        return m if m in METHODS else settings.rocketreach_default_method

    def ext_online(uid: int) -> bool:
        """Signed in, and the extension checked in within the last 90 seconds."""
        if not SS.get(db, _k(uid, "ext_token_hash")):
            return False
        seen = SS.get(db, _k(uid, "ext_seen"))
        try:
            return bool(seen) and (datetime.now(timezone.utc) - datetime.fromisoformat(seen)).total_seconds() < EXT_ONLINE_S
        except ValueError:
            return False

    def provider_for(user: dict):
        """(provider, mode) for this user's runs: their extension, their own key, or the company key."""
        if user_method(user["id"]) == "extension":
            return ext_provider, "extension"
        key, _ = user_key(user["id"])
        if key and isinstance(provider, RocketReach):
            c = company()
            return RocketReach(key, http=provider._http, sleep=provider._sleep, lookup_type=c["lookup_type"], unlimited=c["unlimited"]), "api"
        return provider, "api"

    def me_view(user: dict) -> dict:
        key, unreadable = user_key(user["id"])
        c = company()
        return {"method": user_method(user["id"]), "has_own_key": bool(key), "masked": SS.mask(key),
                "needs_reentry": unreadable and not key, "company_key": bool(c["api_key"]),
                "extension_connected": bool(SS.get(db, _k(user["id"], "ext_token_hash"))), "extension_online": ext_online(user["id"])}

    @app.get("/api/me/rocketreach")
    @login_required
    def me_rr_get():
        return jsonify(me_view(current_user()))

    @app.put("/api/me/rocketreach")
    @login_required
    def me_rr_put():
        u, b = current_user(), request.get_json(silent=True) or {}
        if "api_key" in b:
            key = str(b.get("api_key") or "").strip()
            if not key or len(key) > 200 or any(ch.isspace() for ch in key):
                return jsonify(error="Enter the API key exactly as RocketReach shows it."), 400
            SS.put_secret(db, app.secret_key, _k(u["id"], "rocketreach_api_key"), key, u["email"])
        if "method" in b:
            if b["method"] not in METHODS:
                return jsonify(error="method must be api or extension"), 400
            SS.put(db, _k(u["id"], "rocketreach_method"), b["method"], u["email"])
        return jsonify(me_view(u))

    @app.delete("/api/me/rocketreach/key")
    @login_required
    def me_rr_delete():
        u = current_user()
        SS.delete(db, _k(u["id"], "rocketreach_api_key"))
        return jsonify(me_view(u))

    @app.post("/api/me/rocketreach/test")
    @login_required
    def me_rr_test():
        if not isinstance(provider, RocketReach):
            return jsonify(ok=True, account="test provider")
        b = request.get_json(silent=True) or {}
        key = str(b.get("api_key") or "").strip() or user_key(current_user()["id"])[0]
        return jsonify(provider.check(key or ""))

    # ------------------------------------------------------------ company key routes (admin)
    def company_view():
        c = company()
        return {"configured": bool(c["api_key"]), "source": "saved" if c["saved"] else ("environment" if c["api_key"] else None),
                "masked": SS.mask(c["api_key"]), "needs_reentry": c["unreadable"] and not c["api_key"],
                "unlimited": c["unlimited"], "lookup_type": c["lookup_type"]}

    @app.get("/api/settings/rocketreach")
    @admin_required
    def rr_get():
        return jsonify(company_view())

    @app.put("/api/settings/rocketreach")
    @admin_required
    def rr_put():
        b, user = request.get_json(silent=True) or {}, current_user()["email"]
        if b.get("api_key") is not None:
            key = str(b["api_key"]).strip()
            if not key or len(key) > 200 or any(ch.isspace() for ch in key):
                return jsonify(error="Enter the API key exactly as RocketReach shows it."), 400
            SS.put_secret(db, app.secret_key, "rocketreach_api_key", key, user)
        if "unlimited" in b:
            SS.put(db, "rocketreach_unlimited", "1" if b["unlimited"] else "0", user)
        if "lookup_type" in b:
            lt = str(b["lookup_type"] or "").strip()
            if lt not in ("premium", "phone", ""):
                return jsonify(error="lookup_type must be premium, phone or empty"), 400
            SS.put(db, "rocketreach_lookup_type", lt, user)
        apply_company()
        return jsonify(company_view())

    @app.delete("/api/settings/rocketreach/key")
    @admin_required
    def rr_delete_key():
        SS.delete(db, "rocketreach_api_key")
        apply_company()
        return jsonify(company_view())

    @app.post("/api/settings/rocketreach/test")
    @admin_required
    def rr_test():
        if not isinstance(provider, RocketReach):
            return jsonify(ok=True, account="test provider")
        b = request.get_json(silent=True) or {}
        return jsonify(provider.check(str(b["api_key"]).strip() if b.get("api_key") else None))

    # ------------------------------------------------------------ browser extension
    @app.get("/extension.zip")
    @login_required
    def extension_zip():
        # the extension is made for this LeadDeck site: its address goes into the manifest, so the extension runs
        # (and connects itself) only on this site and talks to no other LeadDeck
        origin = f"{request.headers.get('X-Forwarded-Proto', request.scheme)}://{request.host}"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(EXTENSION_DIR.rglob("*")):
                if f.is_file():
                    # files at the top of the zip: Windows "Extract All" then gives one folder with manifest.json in it
                    name = f.relative_to(EXTENSION_DIR).as_posix()
                    if name == "manifest.json":
                        z.writestr(name, f.read_text(encoding="utf-8").replace("__LEADDECK_ORIGIN__", origin))
                    else:
                        z.write(f, name)
        buf.seek(0)
        return send_file(buf, mimetype="application/zip", as_attachment=True, download_name="leaddeck-extension.zip")

    @app.post("/api/ext/pair")
    @login_required
    def ext_pair():
        """Connect the extension automatically: a logged-in LeadDeck page asks for a token for its user and hands it
        to the extension installed in the same browser (no separate sign-in)."""
        u = current_user()
        token = secrets.token_urlsafe(32)
        SS.put(db, _k(u["id"], "ext_token_hash"), hashlib.sha256(token.encode()).hexdigest(), u["email"])
        SS.put(db, _k(u["id"], "ext_seen"), now_iso(), u["email"])
        return jsonify(token=token, email=u["email"])

    def ext_user():
        sent = request.headers.get("X-LeadDeck-Token", "")
        if not sent:
            return None
        want = hashlib.sha256(sent.encode()).hexdigest()
        # the pattern goes in as a parameter: a literal % in the SQL text breaks the Postgres driver
        for row in db.query("SELECT key, value FROM app_settings WHERE key LIKE ?", ("user:%:ext_token_hash",)):
            if row["value"] and hmac.compare_digest(row["value"], want):
                uid = int(row["key"].split(":")[1])
                u = db.one("SELECT id, email, role FROM users WHERE id=?", (uid,))
                if u:
                    SS.put(db, _k(uid, "ext_seen"), now_iso(), u["email"])
                return u
        return None

    def ext_guard():
        u = ext_user()
        return (u, None) if u else (None, (jsonify(error="sign in to LeadDeck in the extension again"), 401))

    @app.post("/api/ext/logout")
    def ext_logout():
        u, err = ext_guard()
        if err:
            return err
        SS.delete(db, _k(u["id"], "ext_token_hash"))
        return jsonify(ok=True)

    @app.post("/api/ext/next")
    def ext_next():
        u, err = ext_guard()
        if err:
            return err
        return jsonify(email=u["email"], job=E.claim_next(db, owner=u["email"]))

    @app.post("/api/ext/results")
    def ext_results():
        """A batch of RocketReach profiles from the extension, saved like API results."""
        u, err = ext_guard()
        if err:
            return err
        b = request.get_json(silent=True) or {}
        items = b.get("items") or []
        if not isinstance(items, list) or len(items) > 100:
            return jsonify(error="items must be a list of at most 100 results"), 400
        try:
            run_id = int(b.get("run_id"))
        except (TypeError, ValueError):
            return jsonify(error="run_id is required"), 400
        if not db.one("SELECT 1 AS x FROM enrichment_runs WHERE id=? AND created_by=?", (run_id, u["email"])):
            return jsonify(error="not your run"), 403
        saved = []
        for it in items:
            try:
                saved.append(E.helper_result(db, ext_provider, run_id, int(it.get("person_id")), _result(it)))
            except (TypeError, ValueError, AttributeError) as e:
                saved.append("error: " + str(e)[:80])
        return jsonify(saved=saved)

    @app.post("/api/ext/finish")
    def ext_finish():
        u, err = ext_guard()
        if err:
            return err
        b = request.get_json(silent=True) or {}
        try:
            run_id = int(b.get("run_id"))
            if not db.one("SELECT 1 AS x FROM enrichment_runs WHERE id=? AND created_by=?", (run_id, u["email"])):
                return jsonify(error="not your run"), 403
            run = E.helper_finish(db, run_id, str(b.get("status") or ""), b.get("note"))
        except (TypeError, ValueError) as e:
            return jsonify(error=str(e)), 400
        return jsonify(status=run["status"])

    def queue(user: dict, cid: int, lead_cap: int, pids, include_done):
        if db.one("SELECT 1 AS x FROM enrichment_runs WHERE status IN ('queued','running') AND queue IS NOT NULL AND campaign_id=?", (cid,)):
            return None
        return E.queue_run(db, ext_provider, cid, lead_cap, user["email"], pids, include_done)

    class RR:
        pass
    rr = RR()
    rr.provider_for, rr.ext_online, rr.queue = provider_for, ext_online, queue
    rr.ext_set_up = lambda uid: bool(SS.get(db, _k(uid, "ext_token_hash")))
    return rr


def _result(item: dict):
    """One extension result: RocketReach's raw profile, parsed by the same code as the paid API."""
    from app.providers.base import ProviderResult
    state = item.get("state")
    if state == "ok" and isinstance(item.get("profile"), dict):
        return parse_web_profile(item["profile"])
    if state == "none":
        return ProviderResult("not_found", shape="extension")
    return ProviderResult("error", error=str(item.get("error") or state or "error")[:120], shape="extension")
