# LeadDeck

One workspace for the leads collected by four LinkedIn tools: **CommentMiner**, **TalentPulse**, **Hiring Badge Finder** and **JobHarvest**.
LeadDeck pulls each tool's data, de-duplicates people across tools, enriches contacts with RocketReach, and tracks every lead through a CRM pipeline.

**Stack:** Python 3.12, Flask, SQLite (local) / PostgreSQL (production), plain JavaScript front end (no build step), openpyxl for Excel.
**Hosting:** Render (web service) + Neon (Postgres). CI: GitHub Actions runs the full test suite on SQLite and on Postgres 16.

## Features

| Page | What it does |
|---|---|
| **Tools** | Live health of the four tools, with links to open each one |
| **Sync** | Pull data from each tool (dry run first, then live), import a tool's own CSV/Excel export, connect RocketReach, and (admins) add and list users |
| **Leads** | Search, filter, sort, saved views, lead detail panel, bulk add to a campaign or the CRM, assign owner, CSV/Excel export |
| **Campaigns** | Group leads, preview and run RocketReach enrichment with a lead cap, campaign stats, export; admins can delete a campaign (its leads are kept) |
| **CRM** | Kanban board by stage (drag or "Move to…" menu), tool and owner filters, idle-lead flags, notes, tasks, full timeline |
| **Tasks** | Follow-ups by Overdue / Today / Upcoming / Done |
| **Analytics** | Lead flow, contact coverage, pipeline funnel, per-tool comparison, enrichment results, lead types, top companies and locations |

The Excel export has a sheet per tool with that tool's own columns (built from each tool's original export), an All Leads sheet, a Jobs sheet for JobHarvest, and a Summary. **Needs Review** gives the reason when the latest lookup lists a different employer than ours, or when the main email or phone should be checked before use (not on the company's domain, a system address, a number that cannot be right).

## How data flows

1. **Sync** reads each tool's API (read-only; LeadDeck never writes to the tools). One tool failing never stops the others; one bad row is skipped, never fatal.
2. **Mappers** (`backend/mappers/`) turn each tool's payload into common records. Placeholder text such as "Not available" is treated as empty; timestamps are converted to UTC.
3. **Merge** (`backend/merge.py`) matches people on the normalized LinkedIn URL. A value is never replaced by a blank; the newer non-empty value wins; every source row is kept in `lead_sources`. Matches on name + company only stay within one tool and are marked "low match".
4. **Enrichment** (`backend/enrich.py`, `backend/providers/rocketreach.py`) looks up selected leads. Existing contact data is never overwritten; every value found is stored with its provider, grade and verification. A wrong-person guard compares names before anything is saved.
5. **CRM** (`backend/crm.py`) moves leads forward automatically (New → Enriched → Ready to contact) and records every change in the lead's timeline.
   **Ready** needs a verified email at the lead's own company. A lead with no contact found stays **New**. Candidates TalentPulse rejected are tagged and never become Ready automatically.

## What the numbers mean

Every contact rule and number comes from `backend/contact_quality.py`. Campaign boxes cover the campaign's looked-up leads; Analytics covers all leads.

| Number | Meaning |
|---|---|
| Looked up | RocketReach was asked about the lead at least once |
| Profile matched | The latest lookup found the person's profile, with or without contact details |
| Not found | The latest lookup did not find the person. They are not looked up again automatically; use **Re-check** on the lead's row in the campaign |
| Has any contact / No contact | There is / is not an email, a direct phone or a company phone |
| Has email | A usable email of their own, from a tool or RocketReach; invalid ones and other people's are left out |
| Valid email (verified work email) | RocketReach checked an address at the lead's own company |
| Email needs checking | No such address, but a verified one at another company or on a system address such as `greenhouse.company.com` |
| Personal email only | A verified email, but only a personal one such as Gmail |
| Direct phone (Has phone) / Company phone only | A number of their own / only the employer's number |
| Wrong person | RocketReach returned somebody else; nothing was saved |
| Needs review | Another employer, a main email that is personal, a system address or away from the company, a doubtful phone number, or details hidden because they look like another person's |
| Contact quality | High: a verified email at the company or a verified direct phone (score 50+). Medium: 20-49. Low: under 20 |
| Idle (Needs attention) | No activity for 7 days (2 days for Replied) in Ready, Contacted, Replied, Interested or Meeting. New, Enriched and closed leads are never idle. Set in `backend/crm.py` (`IDLE_DAYS`) |

When a rule changes, scores and counts follow at once. Stored main emails and Ready stages follow after an admin uses **Sync → Re-check existing leads**
(preview first), or `python scripts/recompute_contact_quality.py` (`--apply` to save). Both use stored data only and log every change.

## Project layout

```
frontend/           What users see: the HTML pages, app.js, app.css
backend/            The Python code
  web.py            Flask app: auth, leads, campaigns, sync, enrichment, export routes
  auth.py           Password hashing, users, admin reset
  rocketreach_routes.py  Each user's RocketReach connection and the browser extension's API
  settings_store.py Encrypted keys and settings kept in the database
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
  providers/        RocketReach adapter
  contact_quality.py  Every email, phone and quality rule, and every contact number shown
  crm.py            Pipeline rules, tasks, notes, timeline, board
  analytics.py      Read-only analytics
  exporter.py       CSV / Excel export; importer.py reads a tool's own export file
extension/          The LeadDeck browser extension (Chrome / Edge), downloaded by users from the Sync page
scripts/            init_env.py (local .env), manage_user.py (add user / reset password),
                    recompute_contact_quality.py (re-check existing leads),
                    ci_failures_to_annotations.py (CI)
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
| `ADMIN_RESET` | set to `1` for one deploy to apply `ADMIN_EMAIL` / `ADMIN_PASSWORD` to the existing admin, then delete it |
| `ROCKETREACH_API_KEY` | optional company key; admins can paste it on the Sync page instead, and every user can add their own |
| `ROCKETREACH_LOOKUP_TYPE` | default `premium` (includes phones) |
| `ROCKETREACH_UNLIMITED` | default `true`: the plan has unlimited lookups, so lookups count 0 credits and the credit cap is hidden. Set `false` on a per-credit plan |
| `ENRICH_DEFAULT_CREDIT_CAP`, `ENRICH_DEFAULT_LEAD_CAP` | default caps per enrichment run (25 / 10) |
| `SYNC_TOKEN` | optional; enables `POST /api/sync/cron` (header `X-Sync-Token`) for a scheduler |
| `CRM_EVENT_TOKEN` | optional; enables `POST /api/crm/events` (header `X-Event-Token`) for an outreach tool |
| `TOOL_URL_<TOOL>` | optional overrides of the four tool URLs |
| `TOOL_UTC_OFFSET` | time zone of tool timestamps that carry none (default `+05:30`) |


### RocketReach: every user connects their own

On the Sync page, **My RocketReach** lets each user choose how Run enrichment looks people up for them:

* **My RocketReach API key**: paste your own key (stored encrypted, shown masked). Works on any host. Each person
  found uses one of your RocketReach Person Exports. Admins can also save a **company key** that users without
  their own key fall back to (`ROCKETREACH_API_KEY` in the environment works as well).
* **LeadDeck browser extension (free, the default and the only way shown in the UI)**: download it from the Sync
  page (`/extension.zip`, made for this site: its address is written into the manifest), load it in Chrome or Edge
  (Developer mode → Load unpacked) and open LeadDeck. The extension connects itself to the logged-in user (the page
  asks `/api/ext/pair` for a token and hands it over). Run enrichment then queues the job and the extension looks the
  people up in your browser with your own RocketReach login, using the same calls as RocketReach's "Get Contact
  Info" (premium lookups: no Person Exports on unlimited plans). It sends RocketReach's profiles back and LeadDeck saves
  them with the same parser as the API. It starts at most 25 new lookups a minute, RocketReach's own website limit,
  and stops on a login page or a bot check. Each run works in its own background
  RocketReach tab, saves people as they are found, and retries once in a new tab if that tab stops answering. Each run's note records the Person Exports before and after, and where
  the time went.
  No RocketReach password or session reaches the server. The extension is a generic engine: every job carries the lookup recipe (`ENGINE` in
  `backend/rocketreach_routes.py`: RocketReach paths, request body, field names, speed), so most changes reach every user
  from the server with no reinstall. When the engine itself changes, LeadDeck shows "Update available" (extract the
  new download over the old folder and click Reload on the extension). Automating the website may be against RocketReach's terms.

## Security

- Login with scrypt-hashed passwords, rate-limited sign-in, CSRF token on every write, HttpOnly/SameSite cookies (Secure on Render).
- Roles: admin and user. Erasing a lead is admin-only and blocks the same profile from returning on a later sync.
- Do-not-contact leads are never enriched or moved to Contacted.
- Excel/CSV cells are protected against formula injection.

## Tests

```
python -m pytest -q
```

See `TESTING.md` for what to do when a new data problem turns up. The suite runs offline on SQLite. Set `LEADDECK_TEST_PG_URL` to also run it against Postgres (CI does this on every push).

## Known limits

- One web worker (sync and enrichment locks are in-process); fine for a small team.
- The CRM board shows the 50 newest leads per stage; search and filters reach the rest.
- Outreach numbers (sent, replies, bounces) appear once an outreach tool posts events to `/api/crm/events`.
- Render's free plan sleeps after 15 minutes idle (about a minute to wake); `GET /healthz` wakes it.
