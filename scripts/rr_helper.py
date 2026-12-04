"""LeadDeck Helper: does RocketReach website lookups on this PC for the hosted LeadDeck site.

When an admin picks "Look up through -> RocketReach website" and someone clicks Run enrichment on the live site,
the site queues the job. This helper picks it up, opens Edge (logged in to RocketReach with LeadDeck's own
browser profile), searches each LinkedIn URL, and sends every result back. The site saves results with the same
rules as the paid API (best email, wrong-person check, CRM stage).

Setup (once):  in .env set  LEADDECK_URL=https://<your LeadDeck site>  and  LEADDECK_HELPER_TOKEN=<token from the Sync page>
Run:           helper.bat   (or: python -m scripts.rr_helper)      Log in to RocketReach once:  python -m scripts.rr_helper --login
"""
from __future__ import annotations
import dataclasses
import os
import sys
import time
import requests
from app.config import load_dotenv
from app.providers.base import ProviderError
from app.providers.rocketreach_web import RocketReachWeb, login_status, start_login_window

POLL_S = 5


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Site:
    def __init__(self, url: str, token: str):
        self.url, self.s = url.rstrip("/"), requests.Session()
        self.s.headers["X-Helper-Token"] = token

    def post(self, path: str, body: dict | None = None) -> dict:
        r = self.s.post(self.url + path, json=body or {}, timeout=60)
        if r.status_code == 401:
            raise SystemExit("The site rejected the helper token. Create a new one on the Sync page and update LEADDECK_HELPER_TOKEN.")
        r.raise_for_status()
        return r.json()


def run_job(site: Site, job: dict, web: RocketReachWeb) -> None:
    rid, people = job["run_id"], job["people"]
    log(f"Run {rid}: {len(people)} lead(s)")
    status, note = "ok", None
    try:
        for i, p in enumerate(people, 1):
            try:
                res = web.lookup(p)
            except ProviderError as e:  # login page / bot check / browser problem: stop like the API does
                status, note = "failed", str(e)
                log("Stopped:", e)
                break
            except Exception as e:
                log(f"  {i}/{len(people)} error: {type(e).__name__}")
                site.post("/api/helper/result", {"run_id": rid, "person_id": p["id"], "result": {"status": "error", "error": type(e).__name__}})
                continue
            out = site.post("/api/helper/result", {"run_id": rid, "person_id": p["id"], "result": dataclasses.asdict(res)})
            log(f"  {i}/{len(people)} {p.get('full_name') or p['id']}: {out.get('saved')}")
    finally:
        web.close()
        site.post("/api/helper/finish", {"run_id": rid, "status": status, "note": note})
        log(f"Run {rid}: {status}")


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    load_dotenv()
    if "--login" in argv:
        log(start_login_window()["message"])
        while login_status()["status"] == "waiting":
            time.sleep(2)
        log(login_status()["message"])
        return 0
    url, token = os.environ.get("LEADDECK_URL", "").strip(), os.environ.get("LEADDECK_HELPER_TOKEN", "").strip()
    if not url or not token:
        print("Set LEADDECK_URL and LEADDECK_HELPER_TOKEN in .env (the token comes from the Sync page).")
        return 1
    site, web = Site(url, token), RocketReachWeb()
    log(f"LeadDeck Helper connected to {url}. Waiting for jobs (Ctrl+C to stop).")
    while True:
        try:
            job = site.post("/api/helper/next").get("job")
            if job:
                run_job(site, job, web)
                continue
        except requests.RequestException as e:
            log("Site not reachable:", type(e).__name__)
        time.sleep(POLL_S)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
