"""Apply today's contact rules to leads that were looked up earlier. Uses stored data only: no RocketReach lookups.

Run from the project folder:
  python scripts/recompute_contact_quality.py            only prints what would change (the default, --dry-run)
  python scripts/recompute_contact_quality.py --apply    makes those changes and logs each one in the lead's timeline

Works on DATABASE_URL (.env). The rules are in backend/enrich.py, recheck_contacts(). On the live site an admin does the
same from the Sync page: Re-check existing leads.
"""
from __future__ import annotations
import argparse
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.config import Settings, load_dotenv   # noqa: E402
from backend.db import Database                    # noqa: E402
from backend.enrich import recheck_contacts        # noqa: E402


def main(argv=None, db: Database | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="only print what would change (default)")
    mode.add_argument("--apply", action="store_true", help="make the changes")
    a = ap.parse_args(argv)
    if db is None:
        load_dotenv()
        db = Database(os.environ.get("DATABASE_URL") or Settings().database_url)
    changes = recheck_contacts(db, apply=a.apply, actor="recompute script")
    for c in changes:
        print(f"lead {c['lead']}: {c['field']}: {c['old'] or '(blank)'} -> {c['new'] or '(blank)'}  [{c['company'] or 'no company'}; {c['email'] or 'no email'}; {c['reason']}]")
    leads = len({c["lead"] for c in changes})
    print(f"{leads} lead(s) changed." if a.apply else f"{leads} lead(s) would change. Nothing was written" + ("; add --apply to make the changes." if leads else "."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
