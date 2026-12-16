"""CSV / xlsx export with spreadsheet-formula neutralization.

The xlsx is laid out for people: a Summary sheet, an All Leads sheet and one sheet per tool, each with only the
columns that tool can fill, grouped (Lead, Company, Contact, Location, Source, Status), with readable values,
widths, a frozen header, filters and clickable links. CSV keeps one fixed column set (machine-friendly)."""
from __future__ import annotations
import csv
import io
from datetime import datetime, timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from backend.config import TOOL_LABELS

# (key, header, group, width). Order = order in every sheet.
COLUMNS = [
    ("display_name", "Name", "lead", 24), ("name_source", "Name Source", "lead", 13), ("role", "Title", "lead", 30),
    ("headline", "Headline", "lead", 40), ("lead_type", "Lead Type", "lead", 16), ("linkedin_url", "LinkedIn", "lead", 16),
    ("company_name", "Company", "company", 26), ("company_industry", "Company Industry", "company", 24), ("company_size", "Company Size", "company", 13),
    ("email", "Email", "contact", 32), ("email_status", "Email Status", "contact", 12), ("needs_review", "Needs Review", "contact", 44), ("personal_email", "Personal Email", "contact", 28),
    ("all_emails", "All Emails", "contact", 42), ("comment_emails", "Other Emails In Comments", "contact", 34),
    ("phone", "Phone", "contact", 18), ("all_phones", "All Phones", "contact", 32), ("company_phone", "Company Phone", "contact", 18),
    ("search_role", "Searched Role", "candidate", 22), ("experience", "Experience", "candidate", 11), ("skills", "Skills", "candidate", 36),
    ("open_to_work", "Open To Work", "candidate", 22), ("qualification", "Qualification", "candidate", 14),
    ("location", "Location", "location", 24), ("job_location", "Job Location", "location", 26),
    ("tools", "Found By", "source", 18), ("hiring_for", "Hiring For", "source", 30), ("job_url", "Job Link", "source", 12),
    ("post_title", "Commented On Post", "source", 34), ("post_url", "Post Link", "source", 12), ("comment", "Their Comment", "source", 46),
    ("comment_count", "Comments (all posts)", "source", 12), ("all_comments", "All Comments", "source", 60),
    ("do_not_contact_text", "Do Not Contact", "status", 14), ("last_seen", "Last Seen (UTC)", "status", 17),
    ("latest_interaction", "Latest Interaction (UTC)", "status", 18),
    # sheet-specific: shown only where a tool sheet lists them (not in CSV / All Leads)
    ("headline_role", "Headline / Role", "lead", 42), ("company_website", "Company Website", "company", 26),
    ("company_url", "Company LinkedIn", "company", 14), ("tool_emails", "Email", "contact", 44),
    ("title_only", "Title", "lead", 28),
    ("hiring_status", "Hiring Status", "source", 16), ("first_seen", "Date Collected (UTC)", "status", 18),   # the person's title only (filled by enrichment for tools that give none)
]
_SHEET_ONLY = {"hiring_status", "first_seen", "title_only", "headline_role", "company_website", "company_url", "tool_emails", "all_comments", "latest_interaction"}
EXPORT_COLUMNS = [(k, h) for k, h, _, _ in COLUMNS if k not in _SHEET_ONLY]     # CSV / All Leads column set
_COL = {k: (h, g, w) for k, h, g, w in COLUMNS}

TOOL_COLUMNS = {
    # agreed from Hiring Badge Finder's own export; it gives no email/phone, so those are the enrichment group
    "hiringbadge": ["display_name", "title_only", "headline", "lead_type", "linkedin_url", "company_name", "company_industry",
                    "company_size", "company_website", "hiring_for", "hiring_status", "location", "first_seen", "last_seen",
                    "email", "email_status", "needs_review", "personal_email", "all_emails", "phone", "all_phones", "company_phone", "tools"],
    # agreed from JobHarvest's own export: contacts come as a link only, so Title / Location are enrichment
    "jobharvest": ["display_name", "name_source", "lead_type", "linkedin_url", "company_name", "company_industry", "company_size",
                   "company_url", "hiring_for", "job_location", "job_url", "first_seen", "last_seen",
                   "title_only", "location", "email", "email_status", "needs_review", "personal_email", "all_emails", "phone", "all_phones",
                   "company_phone", "tools"],
    # agreed with the user from CommentMiner's own export; enrichment columns kept (empty until enriched)
    "commentminer": ["display_name", "headline_role", "lead_type", "linkedin_url", "company_name", "company_website", "company_url",
                     "tool_emails", "comment_emails", "phone", "comment_count", "all_comments", "post_title", "post_url",
                     "latest_interaction", "email_status", "needs_review", "personal_email", "all_emails", "all_phones", "company_phone",
                     "title_only", "location", "tools"],   # Title / Location: CommentMiner gives none; enrichment fills them
    # agreed from TalentPulse's own export (candidates: no employer industry/size); phone & extra emails come
    # only from enrichment, so they close the sheet with the other enrichment columns
    "talentpulse": ["display_name", "title_only", "headline", "lead_type", "linkedin_url", "company_name", "experience", "location",
                    "open_to_work", "skills", "search_role", "qualification", "email", "email_status", "needs_review", "first_seen", "last_seen",
                    "phone", "personal_email", "all_emails", "all_phones", "company_phone", "tools"],
}
# Shown even when empty in a sheet: an empty Email/Phone column tells the reader what is still missing.
_ALWAYS = {"display_name", "role", "company_name", "email", "phone", "linkedin_url", "tools"}
_LINKS = {"linkedin_url": "Open profile", "job_url": "Open job", "post_url": "Open post", "company_url": "Open page"}
_GROUP_FILL = {"lead": "1E3A8A", "company": "0F766E", "contact": "7C3AED", "location": "B45309", "source": "BE185D", "status": "475569", "candidate": "0369A1"}
_DANGEROUS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(v: object) -> str:
    """Prefix a quote when Excel/Sheets would interpret the cell as a formula (CSV)."""
    if v is None:
        return ""
    s = str(v)
    return "'" + s if s.startswith(_DANGEROUS) else s


def _when(v) -> str:
    s = str(v or "")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return s


def _value(r: dict, k: str):
    """Readable value for one column."""
    if k == "display_name":
        return r.get("display_name") or r.get("full_name") or ""
    if k == "role":
        return r.get("role") or r.get("title") or r.get("headline") or ""
    if k == "headline":   # only when it says something the Title column does not already show
        t, h = (r.get("title") or "").strip(), (r.get("headline") or "").strip()
        return h if h and h.lower() != t.lower() else ""
    v = r.get(k)
    if k == "tools":
        names = v if isinstance(v, list) else [t.strip() for t in str(v or "").split(",") if t.strip()]
        return ", ".join(TOOL_LABELS.get(t, t) for t in names)
    if k == "lead_type":
        return (v or "unknown").replace("_", " ").capitalize()
    if k == "email_status":
        return (v or "").capitalize()
    if k == "needs_review":
        return (v or "")[:1].upper() + (v or "")[1:]
    if k == "title_only":
        return r.get("title") or ""
    if k == "headline_role":
        return r.get("headline") or r.get("title") or ""
    if k in ("last_seen", "latest_interaction", "first_seen"):
        return _when(v)
    if k == "comment_count":
        return v or ""
    return "" if v is None else v


def _rows(rows):
    for r in rows:
        yield [safe_cell(_value(r, k)) for k, _ in EXPORT_COLUMNS]


def build_csv(rows: list[dict]) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow([h for _, h in EXPORT_COLUMNS])
    w.writerows(_rows(rows))
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM so Excel reads Unicode correctly


def _tools_of(r) -> list[str]:
    v = r.get("tools")
    return v if isinstance(v, list) else [t.strip() for t in str(v or "").split(",") if t.strip()]


def _sheet(wb, title: str, rows: list[dict], keys: list[str], auto_hide: bool = False) -> None:
    if auto_hide:   # only the mixed All Leads sheet; a tool sheet shows exactly its agreed columns
        keys = [k for k in keys if k in _ALWAYS or any(str(_value(r, k) or "").strip() for r in rows)]
    ws = wb.create_sheet(title)
    ws.append([_COL[k][0] for k in keys])
    for c, k in enumerate(keys, 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor=_GROUP_FILL[_COL[k][1]])
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = _COL[k][2]
    for r in rows:
        ws.append([""] * len(keys))
        rn = ws.max_row
        for c, k in enumerate(keys, 1):
            v = _value(r, k)
            cell = ws.cell(row=rn, column=c)
            if k in _LINKS and v:
                cell.value, cell.hyperlink = _LINKS[k], str(v)
                cell.font = Font(color="2563EB", underline="single")
                continue
            cell.value = v if isinstance(v, int) else ("" if v is None else str(v))
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"  # text, never a formula (lead data is untrusted)
            if k in ("comment", "all_comments"):
                cell.alignment = Alignment(wrap_text=True, vertical="top")
            else:
                cell.alignment = Alignment(vertical="top")
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "B2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(keys))}{len(rows) + 1}"


JOB_COLUMNS = [  # (key, header, width) for the Jobs sheet: every JobHarvest job, with or without a contact
    ("title", "Job Title", 36), ("company_name", "Company", 26), ("location", "Location", 26), ("job_url", "Job Link", 12),
    ("company_industry", "Company Industry", 24), ("company_size", "Company Size", 13), ("company_url", "Company LinkedIn", 14),
    ("contact_count", "Contacts", 10), ("contact_names", "Contact Names", 30),
    ("first_seen", "Date Collected (UTC)", 18), ("last_seen", "Last Seen (UTC)", 17),
]


def _jobs_sheet(wb, jobs: list[dict]) -> None:
    ws = wb.create_sheet("Jobs")
    ws.append([h for _, h, _ in JOB_COLUMNS])
    links = {"job_url": "Open job", "company_url": "Open page"}
    for c, (k, _, w) in enumerate(JOB_COLUMNS, 1):
        cell = ws.cell(row=1, column=c)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="BE185D" if k in ("title", "job_url", "contact_count", "contact_names") else "0F766E")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = w
    for j in jobs:
        ws.append([""] * len(JOB_COLUMNS))
        rn = ws.max_row
        for c, (k, _, _) in enumerate(JOB_COLUMNS, 1):
            v, cell = j.get(k), ws.cell(row=rn, column=c)
            if k in links and v:
                cell.value, cell.hyperlink = links[k], str(v)
                cell.font = Font(color="2563EB", underline="single")
                continue
            if k in ("first_seen", "last_seen"):
                v = _when(v)
            cell.value = v if isinstance(v, int) else ("" if v is None else str(v))
            if isinstance(cell.value, str) and cell.value.startswith("="):
                cell.data_type = "s"
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(JOB_COLUMNS))}{len(jobs) + 1}"


def build_xlsx(rows: list[dict], jobs: list[dict] | None = None) -> bytes:
    wb = Workbook()
    summary = wb.active
    summary.title = "Summary"
    per_tool = {t: [r for r in rows if t in _tools_of(r)] for t in TOOL_COLUMNS}
    tools_present = [t for t in TOOL_COLUMNS if per_tool[t]]
    # an export of one tool only: its sheet already is every lead, so no duplicate "All Leads" sheet
    with_all = not (len(tools_present) == 1 and len(per_tool[tools_present[0]]) == len(rows))
    has = lambda rs, k: sum(1 for r in rs if str(_value(r, k) or "").strip())
    summary.append(["LeadDeck export"])
    summary.append(["Exported " + datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC") + "  ·  " + str(len(rows)) + " leads"
                    + ("  ·  " + ", ".join(TOOL_LABELS.get(t, t) for t in tools_present) if tools_present else "")])
    summary.append([])
    summary.append(["Sheet", "Leads", "With email", "With phone", "Employer contacts", "Valid work email", "Email needs checking", "Personal email only",
                    "Company phone only", "Any contact", "No contact", "Needs review"])
    sheets = ([("All Leads", rows)] if with_all else []) + [(TOOL_LABELS.get(t, t), per_tool[t]) for t in tools_present]
    for name, rs in sheets:
        kinds = [r.get("valid_email_kind") for r in rs]
        office_only = sum(1 for r in rs if r.get("company_phone") and not r.get("phone"))
        reach = sum(1 for r in rs if r.get("email") or r.get("phone") or r.get("company_phone"))
        summary.append([name, len(rs), has(rs, "email"), has(rs, "phone"), sum(1 for r in rs if r.get("lead_type") == "employer_contact"),
                        kinds.count("work"), kinds.count("check"), kinds.count("personal"), office_only, reach, len(rs) - reach, has(rs, "needs_review")])
    if jobs:
        summary.append(["Jobs (JobHarvest)", str(len(jobs)) + " jobs", "", "", str(sum(1 for j in jobs if j.get("contact_count"))) + " with a contact"])
    summary.append([])
    notes = ["The other tabs list the leads; header colours: blue = lead, green = company, purple = contact, "
             "amber = location, light blue = candidate details, pink = where it was found, grey = status.",
             "Each tool sheet has a fixed set of columns (empty until there is data, e.g. after enrichment); All Leads leaves out columns no lead has. Links say Open profile / Open job / Open post / Open page."]
    if with_all and len(tools_present) > 1:
        notes.insert(0, "A lead found by several tools is on each of those tools' sheets.")
    for n in notes:
        summary.append([n])
        rn = summary.max_row
        summary.merge_cells(start_row=rn, start_column=1, end_row=rn, end_column=5)
        summary.cell(row=rn, column=1).alignment = Alignment(wrap_text=True, vertical="top")
        summary.row_dimensions[rn].height = 32
    summary["A1"].font = Font(bold=True, size=14)
    summary["A2"].font = Font(color="475569")
    summary.merge_cells("A2:E2")
    for c in range(1, 13):
        summary.cell(row=4, column=c).font = Font(bold=True, color="FFFFFF")
        summary.cell(row=4, column=c).fill = PatternFill("solid", fgColor="1E3A8A")
    for col, w in zip("ABCDEFGHIJKL", (26, 10, 12, 12, 18, 17, 21, 19, 19, 12, 11, 13)):
        summary.column_dimensions[col].width = w
    if with_all:
        _sheet(wb, "All Leads", rows, [k for k, _ in EXPORT_COLUMNS], auto_hide=True)
    for t in tools_present:
        _sheet(wb, TOOL_LABELS.get(t, t)[:31], per_tool[t], TOOL_COLUMNS[t])
    if jobs:
        _jobs_sheet(wb, jobs)
    # the leads open first; the summary is the last tab
    wb.move_sheet(summary, offset=len(wb.sheetnames) - 1)
    wb.active = 0
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
