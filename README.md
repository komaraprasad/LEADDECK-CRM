# LeadDeck

One workspace for the leads collected by four LinkedIn tools: **CommentMiner**, **TalentPulse**, **Hiring Badge Finder** and **JobHarvest**.
LeadDeck pulls each tool's data, de-duplicates people across tools, enriches contacts with RocketReach, and tracks every lead through a CRM pipeline.

**Stack:** Python 3.12, Flask, SQLite (local) / PostgreSQL (production), plain JavaScript front end (no build step), openpyxl for Excel.
**Hosting:** Render (web service) + Neon (Postgres). CI: GitHub Actions runs the full test suite on SQLite and on Postgres 16.

## Features

| Page | What it does |
|---|---|
| **Tools** | Live health of the four tools, with links to open each one |
| **Sync** | Pull data from each tool (dry run first, then live), or import a tool's own CSV/Excel export |
| **Leads** | Search, filter, sort, saved views, lead detail panel, bulk add to a campaign or the CRM, assign owner, CSV/Excel export |
| **Campaigns** | Group leads, estimate and run RocketReach enrichment with credit and lead caps, campaign stats |
| **CRM** | Kanban board by stage (drag or "Move to…" menu), tool and owner filters, idle-lead flags, notes, tasks, full timeline |
| **Tasks** | Follow-ups by Overdue / Today / Upcoming / Done |
| **Analytics** | Lead flow, contact coverage, pipeline funnel, per-tool comparison, enrichment results, lead types, top companies and locations |

The Excel export has a sheet per tool with that tool's own columns (built from each tool's original export), an All Leads sheet, a Jobs sheet for JobHarvest, and a Summary.

## How data flows

1. **Sync** reads each tool's API (read-only; LeadDeck never writes to the tools). One tool failing never stops the others; one bad row is skipped, never fatal.
2. **Mappers** (`app/mappers/`) turn each tool's payload into common records. Placeholder text such as "Not available" is treated as empty; timestamps are converted to UTC.
3. **Merge** (`app/merge.py`) matches people on the normalized LinkedIn URL. A value is never replaced by a blank; the newer non-empty value wins; every source row is kept in `lead_sources`. Matches on name + company only stay within one tool and are marked "low match".
4. **Enrichment** (`app/enrich.py`, `app/providers/rocketreach.py`) looks up selected leads. Existing contact data is never overwritten; every value found is stored with its provider, grade and verification. A wrong-person guard compares names before anything is saved.
5. **CRM** (`app/crm.py`) moves leads forward automatically (New → Enriched → Ready to contact) and records every change in the lead's timeline.

## Project layout

```
app/
  web.py            Flask app: auth, leads, campaigns, sync, enrichment, export routes
  crm_routes.py     CRM routes (board, stages, notes, tasks, outreach event intake)
  views.py          Saved views
  config.py         Settings from environment variables
  db.py, schema.py  Small SQL layer (SQLite + Postgres) and versioned migrations
  sync.py           Pulls each tool's API
  mappers/          One mapper per tool
  merge.py          De-duplication and upsert
  normalize.py      LinkedIn URL / domain / name normalization
  leads.py          Lead queries, filters, display context
  enrich.py         Enrichment runs, primary-email choice, do-not-contact, erase
  providers/        RocketReach adapter (+ a fake provider used by tests)
  crm.py            Pipeline rules, tasks, notes, timeline, board
  analytics.py      Read-only analytics
  exporter.py       CSV / Excel export; importer.py reads a tool's own export file
  static/           HTML pages, app.js, app.css
scripts/            init_env.py (local .env), manage_user.py (add user / reset password),
                    fix_primary_emails.py (re-pick primary emails), ci_failures_to_annotations.py (CI)
tests/              pytest suite (offline; network is blocked in tests)
```

## Run locally (Windows)

Double-click `run.bat`. It creates a virtual environment, installs `requirements.txt`, creates `.env` with a random secret and admin password (printed once), and opens http://localhost:3000.

Other systems:

```
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python scripts/init_env.py
python wsgi.py
```

## Configuration

Set in `.env` locally, or in the Render dashboard in production (see `.env.example`). Never commit secrets.

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | `sqlite:///leaddeck.db` locally; Neon connection string in production (required on Render) |
| `SECRET_KEY` | long random string; the app refuses to start without one |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | first admin, created only when there are no users |
| `ROCKETREACH_API_KEY` | optional: an admin can instead paste the key on the Sync page (stored encrypted; the saved key wins) |
| `ROCKETREACH_LOOKUP_TYPE` | default `premium` (includes phones) |
| `ROCKETREACH_UNLIMITED` | default `true`: the plan has unlimited lookups, so lookups count 0 credits and the credit cap is hidden. Set `false` on a per-credit plan |
| `ENRICH_DEFAULT_CREDIT_CAP`, `ENRICH_DEFAULT_LEAD_CAP` | default caps per enrichment run (25 / 10) |
| `SYNC_TOKEN` | optional; enables `POST /api/sync/cron` (header `X-Sync-Token`) for a scheduler |
| `CRM_EVENT_TOKEN` | optional; enables `POST /api/crm/events` (header `X-Event-Token`) for an outreach tool |
| `TOOL_URL_<TOOL>` | optional overrides of the four tool URLs |
| `TOOL_UTC_OFFSET` | time zone of tool timestamps that carry none (default `+05:30`) |


### RocketReach website method (free on plans with unlimited lookups)

Run enrichment can look people up through the RocketReach website instead of the API: an admin picks
**Look up through → RocketReach website** on the Sync page. LeadDeck then uses the same JSON calls the RocketReach
page makes for "Get Contact Info", inside Edge logged in with LeadDeck's own browser profile. Results come back in the
paid API's format and are saved by the same code; premium lookups are unlimited on the plan and no Person Exports are
used (each run's note shows the Person Exports balance before and after).

Speed: about 25 new people a minute, which is RocketReach's own website limit (people already revealed are faster).
LeadDeck never goes over it, waits and retries when RocketReach asks it to slow down, and stops on a login page or a
bot check. Requires `pip install playwright` and Edge.

On the hosted site the server has no browser, so the **LeadDeck Helper** does it: an admin clicks
**Create helper token** on the Sync page and puts `LEADDECK_URL` and `LEADDECK_HELPER_TOKEN` in `.env` on a PC, then
runs `helper.bat` (first time `helper.bat --login`). Run enrichment on the site queues the job; the helper looks the
people up in batches and sends the results back. Automating the website may be against RocketReach's terms.

## Security

- Login with scrypt-hashed passwords, rate-limited sign-in, CSRF token on every write, HttpOnly/SameSite cookies (Secure on Render).
- Roles: admin and user. Erasing a lead is admin-only and blocks the same profile from returning on a later sync.
- Do-not-contact leads are never enriched or moved to Contacted.
- Excel/CSV cells are protected against formula injection.

## Tests

```
python -m pytest -q
```

The suite runs offline on SQLite. Set `LEADDECK_TEST_PG_URL` to also run it against Postgres (CI does this on every push).

## Known limits

- One web worker (sync and enrichment locks are in-process); fine for a small team.
- The CRM board shows the 50 newest leads per stage; search and filters reach the rest.
- Outreach numbers (sent, replies, bounces) appear once an outreach tool posts events to `/api/crm/events`.
- Render's free plan sleeps after 15 minutes idle (about a minute to wake); `GET /healthz` wakes it.
