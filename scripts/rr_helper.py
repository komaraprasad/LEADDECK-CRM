"""LeadDeck Helper: does RocketReach website lookups on this PC for the hosted LeadDeck site.

When an admin picks "Look up through -> RocketReach website" and someone clicks Run enrichment on the live site,
the site queues the job. This helper picks it up, looks the people up in batches through Edge (logged in to
RocketReach with LeadDeck's own browser profile) and sends the results back. The site saves them with the same rules
as the paid API (best email, wrong-person check, CRM stage). Each run notes RocketReach's Person Exports before and
after, so it is visible that the run used none.

Setup (once):  in .env set  LEADDECK_URL=https://<your LeadDeck site>  and  LEADDECK_HELPER_TOKEN=<token from the Sync page>
Run:           helper.bat   (or: python -m scripts.rr_helper)      Log in to RocketReach once:  helper.bat --login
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

POLL_S = 3
IDLE_CLOSE_S = 600  # keep Edge open between runs (faster start); close it after 10 idle minutes
BATCH = 25  # RocketReach's website allows 25 lookups a minute


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Site:
    def __init__(self, url: str, token: str):
        self.url, self.s = url.rstrip("/"), requests.Session()
        self.s.headers["X-Helper-Token"] = token

    def post(self, path: str, body: dict | None = None) -> dict:
        r = self.s.post(self.url + path, json=body or {}, timeout=120)
        if r.status_code == 401:
            raise SystemExit("The site rejected the helper token. Create a new one on the Sync page and update LEADDECK_HELPER_TOKEN.")
        r.raise_for_status()
        return r.json()


def run_job(site: Site, job: dict, web: RocketReachWeb) -> None:
    rid, people = job["run_id"], job["people"]
    log(f"Run {rid}: {len(people)} lead(s)")
    status, note, t0 = "ok", None, time.time()
    before = web.exports_left()
    try:
        for i in range(0, len(people), BATCH):
            chunk = people[i:i + BATCH]
            try:
                results = web.lookup_many(chunk)
            except ProviderError as e:  # login page / bot check / browser problem: stop like the API does
                status, note = "failed", str(e)
                log("Stopped:", e)
                break
            out = site.post("/api/helper/results", {"run_id": rid, "items": [
                {"person_id": p["id"], "result": dataclasses.asdict(r)} for p, r in zip(chunk, results)]})
            for p, saved in zip(chunk, out.get("saved") or []):
                log(f"  {p.get('full_name') or p['id']}: {saved}")
    finally:
        after = web.exports_left()
        took = f"{len(people)} lead(s) in {time.time() - t0:.0f}s"
        if before is not None and after is not None:
            took += f"; RocketReach Person Exports {before} before, {after} after"
        site.post("/api/helper/finish", {"run_id": rid, "status": status, "note": (note + " · " if note else "") + took})
        log(f"Run {rid}: {status} ({took})")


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
    last = time.time()
    try:
        while True:
            try:
                job = site.post("/api/helper/next").get("job")
                if job:
                    try:
                        run_job(site, job, web)
                    except ProviderError as e:
                        log("Could not run:", e)
                        web.close()
                    last = time.time()
                    continue
            except requests.RequestException as e:
                log("Site not reachable:", type(e).__name__)
            if web._page and time.time() - last > IDLE_CLOSE_S:
                web.close()
            time.sleep(POLL_S)
    finally:
        web.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        pass
