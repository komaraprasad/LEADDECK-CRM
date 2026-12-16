"""Every rule about a lead's emails, phones and contact quality. The only place these rules live: campaign boxes,
Analytics, Leads filters, the CRM, exports and "Needs Review" all use this module, so they cannot disagree.

Top half: pure functions (no database). Bottom: load(), the one place that reads what the rules need.
A value is only ever flagged or hidden here, never deleted from the database.
"""
from __future__ import annotations
import re
from backend.db import Database
from backend.normalize import normalize_name

# ---------------------------------------------------------------- word lists
# Free mailbox and home-internet domains.
PERSONAL_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.in", "yahoo.co.uk", "ymail.com", "rocketmail.com",
    "outlook.com", "hotmail.com", "live.com", "msn.com", "hotmail.co.in", "hotmail.co.uk", "live.in", "outlook.in",
    "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "pm.me",
    "rediffmail.com", "zoho.com", "zohomail.com", "zohomail.in", "gmx.com", "gmx.net", "mail.com",
    "yandex.com", "yandex.ru", "tutanota.com", "fastmail.com", "hey.com",
    "verizon.net", "comcast.net", "att.net", "sbcglobal.net", "bellsouth.net", "cox.net", "charter.net", "btinternet.com",
})
# First part of an email host that belongs to a job board or mailing system, not to a person's mailbox.
SYSTEM_EMAIL_LABELS = frozenset("greenhouse lever workable ashby smartrecruiters jobs careers mail email noreply notify bounce mg em".split())
# Companies whose staff use a domain that neither resembles the name nor matches the website: {name words: domains}.
COMPANY_DOMAIN_OVERRIDES = {"meta": ("fb.com",), "alphabet": ("google.com",), "facebook": ("meta.com", "fb.com")}
# Words that say nothing about which company it is, so they never prove that a domain belongs to it.
_GENERIC_WORDS = frozenset("the and of for inc llc llp ltd limited pvt private gmbh corp corporation company group holdings plc global "
                           "international india technologies technology tech solutions solution services service systems software consulting".split())
_SECOND_LEVEL = ("co", "com", "org", "net", "ac", "edu", "gov")   # example.co.in is a company's own domain, not a subdomain
_RANK = {"valid": 3, "unknown": 2, "unverified": 1, "invalid": 0}
_GRADE = {"A": 5, "A-": 4, "B": 3, "C": 2, "D": 1, "F": 0}
HIGH, MEDIUM = 50, 20   # quality bands: high from 50, medium from 20


# -------------------------------------------------------------------- email
def domain_of(value: str | None) -> str:
    """'https://www.Acme.com/x' or 'a@Acme.com' -> 'acme.com'."""
    v = (value or "").strip().lower()
    if "@" in v:
        v = v.rsplit("@", 1)[1]
    v = v.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0]
    return v[4:] if v.startswith("www.") else v


def same_site(domain: str, site: str) -> bool:
    """The same domain, or one is a subdomain of the other."""
    return bool(domain and site) and (domain == site or domain.endswith("." + site) or site.endswith("." + domain))


def _company_words(name: str | None) -> tuple[list[str], list[str]]:
    words = re.findall(r"[a-z0-9]+", normalize_name(name))
    return words, [w for w in words if w not in _GENERIC_WORDS] or words


def _short_for(label: str, words: list[str]) -> bool:
    """Is `label` a shortened company name? Either the start of every word in order ("sadv" for Sample Advantage), or one
    word's consonants, first and last included ("smpltn" or "sptn" for Sampleton). Strict, so chance matches stay rare."""
    def starts(rest: str, left: list[str]) -> bool:
        if not left:
            return not rest
        return any(rest[:n] == left[0][:n] and starts(rest[n:], left[1:]) for n in range(1, min(len(rest), len(left[0])) + 1))
    if len(label) >= 4 and len(words) > 1 and starts(label, words):
        return True
    if len(label) < 4 or re.search(r"[aeiou0-9]", label):
        return False
    for w in words:
        letters, bare = iter(w), re.sub(r"[aeiou]", "", w)
        if len(w) >= 6 and w[0] == label[0] and bare[-1:] == label[-1] and all(c in letters for c in label):
            return True
    return False


def domain_fits_company(domain: str, company_website: str | None, company_name: str | None) -> bool:
    """Could this email domain be the company's? Same site, or a domain that resembles the name (sample.cloud for Sample Inc,
    tcs.com for Tata Consultancy Services). Deliberately generous: only a clearly different domain is a mismatch, and a
    website that does not match is never proof on its own (it may be wrong)."""
    site = domain_of(company_website)
    if same_site(domain, site):
        return True
    words, key = _company_words(company_name)
    if any(w in words and domain in domains for w, domains in COMPANY_DOMAIN_OVERRIDES.items()):
        return True
    labels = lambda d: [re.sub(r"[^a-z0-9]", "", x) for x in d.split(".")[:-1] if x not in (*_SECOND_LEVEL, "mail", "www")]
    mine = labels(domain)
    if set(mine) & {x for x in labels(site) if len(x) > 2}:
        return True
    if not words:
        return True  # nothing to compare with: cannot say it is wrong
    initials = {"".join(w[0] for w in ws) for ws in (words, key) if len(ws) > 1}
    whole = "".join(words)
    return any((len(x) > 2 and x in whole) or any(len(w) > 2 and w in x for w in key) or "".join(key) in x
               or any(x == i or (len(i) > 2 and x.startswith(i)) for i in initials) or _short_for(x, words) or _short_for(x, key) for x in mine)


def is_system_email_host(domain: str) -> bool:
    """greenhouse.acme.com -> True. Only in front of a company's domain: lever.co and jobs.co.in are domains themselves."""
    first, *rest = domain.split(".")
    return first in SYSTEM_EMAIL_LABELS and len(rest) >= 2 and not (len(rest) == 2 and rest[0] in _SECOND_LEVEL)


def classify_email(email: str | None, company_name: str | None = None, company_website: str | None = None, label: str | None = None) -> str:
    """none | personal | system | mismatch | work.
    personal: a free mailbox, or labelled personal by the provider (but someone working AT Yahoo has a work address there);
    system: on a job-board or mailing subdomain; mismatch: a work-looking domain that is not the company's."""
    if "@" not in (email or ""):
        return "none"
    d = domain_of(email)
    if d in PERSONAL_EMAIL_DOMAINS:
        own = domain_of(company_website) == d or "".join(_company_words(company_name)[1]) == d.split(".")[0]
        return "work" if own else "personal"
    fits = domain_fits_company(d, company_website, company_name)
    if (label or "").lower() == "personal" and not (fits and company_name):
        return "personal"
    if is_system_email_host(d):
        return "system"
    return "work" if fits else "mismatch"


def person_email_matches_name(email: str | None, person_name: str | None) -> bool:
    """Does the part before @ share a name (or part of one, or the initials) with the person?
    True when there is nothing to compare: a doubt needs evidence."""
    local = (email or "").split("@", 1)[0].lower()
    pieces, letters = re.findall(r"[a-z]+", local), re.sub(r"[^a-z]", "", local)
    names = re.findall(r"[a-z]+", normalize_name(person_name))
    if not names or not letters:
        return True
    if any((len(n) >= 3 and n in letters) or (len(n) >= 5 and n[:4] in letters) for n in names):
        return True
    if any(len(p) >= 3 and p in n for p in pieces for n in names):
        return True
    first = "".join(n[0] for n in names)
    return letters in (first, first[::-1]) or (len(first) > 1 and first in pieces)


def choose_primary_email(candidates: list[dict], company_name: str | None = None, company_website: str | None = None,
                         person_name: str | None = None) -> dict | None:
    """The best of `candidates` ({value, verification, provider_grade, line_type}), or None. Best first:
      1. verified address at the company
      2. verified address elsewhere (another employer, a system address) - only if none of the candidates is at the company
      3. verified personal address that matches the person's name
      4. unverified address at the company
      5. any other address
    So a company address always beats one at an unrelated company, and a verified personal address beats a guess that may
    bounce. Never chosen: invalid addresses, and personal ones that look like somebody else's. Ties: verification, then grade."""
    kind = {id(c): classify_email(c["value"], company_name, company_website, c.get("line_type")) for c in candidates}
    usable = [c for c in candidates if kind[id(c)] != "none" and c["verification"] != "invalid"
              and (kind[id(c)] != "personal" or person_email_matches_name(c["value"], person_name))]
    at_company = any(kind[id(c)] == "work" for c in usable)

    def rank(c):
        k, ok = kind[id(c)], c["verification"] == "valid"
        if k == "work":
            level = 5 if ok else 2
        elif k == "personal":
            level = 3 if ok else 1
        else:
            level = (4 if ok else 1) if not at_company else (1 if ok else 0)
        return (level, _RANK.get(c["verification"], 0), _GRADE.get((c.get("provider_grade") or "").upper(), -1), k != "system")
    return max(usable, key=rank) if usable else None   # max keeps the first of equals


# -------------------------------------------------------------------- phone
def classify_phone(phone: str | None, country_hint: str | None = None) -> tuple[str, str]:
    """(valid | suspicious | invalid | none, reason). Length and structure only, not whether the number is in use.
    India (+91, or no country code and country_hint "IN"): 10 digits (a mobile, or area code + number), or 1800/1860 toll-free.
    Others: 8-15 digits (E.164). Suspicious: one repeated digit, i.e. a placeholder."""
    number = re.split(r"(?i)\s*(?:ext|x|#)", phone or "", maxsplit=1)[0].strip()
    digits = re.sub(r"\D", "", number)
    if not digits:
        return "none", ""
    coded = number.startswith(("+", "00"))
    if number.startswith("00"):
        digits = digits[2:]
    if (coded and digits.startswith("91")) or (not coded and country_hint == "IN" and len(digits) <= 11):
        national = digits[2:] if coded else digits
        if national.startswith("0"):
            national = national[1:]   # the 0 dialled inside India: "+91 (0)80 ..."
        good = len(national) in (10, 11) if national.startswith(("1800", "1860")) else len(national) == 10 and national[0] != "0"
    else:
        national, good = digits, 8 <= len(digits) <= 15
    if not good:
        return "invalid", f"number looks invalid ({phone}): check before calling"
    if len(set(national)) == 1:
        return "suspicious", f"number looks like a placeholder ({phone}): check before calling"
    return "valid", ""


def choose_primary_phone(candidates: list[dict]) -> dict | None:
    """The best of `candidates`: one that can be dialled first, then verification, then the provider's grade. Never an invalid one."""
    usable = [c for c in candidates if c["verification"] != "invalid"]
    return max(usable, key=lambda c: (classify_phone(c["value"])[0] == "valid", _RANK.get(c["verification"], 0),
                                      _GRADE.get((c.get("provider_grade") or "").upper(), -1))) if usable else None


# --------------------------------------------------------------- one lead
def assess(lead: dict) -> dict:
    """Everything the app says about one lead's contact details. `lead` is a row from load().

    email / email_status / email_kind   the main email, shown everywhere
    emails, hidden_emails               all usable addresses, main first / personal ones that look like another person's
    phone, phones, company_phone        direct numbers (main first) / the employer's switchboard
    verified_work_email                 a verified address at the lead's own company (needed for High and Ready)
    valid_email_kind                    what the verified addresses are worth: "work" when one is at the company; else "check" when one
                                        is on a system subdomain or at another company; else "personal"; "" when none is verified
    score, quality, ready, reasons      see contact_score() and review_reasons()"""
    name, company, site = lead.get("full_name"), lead.get("company_name"), lead.get("company_website")
    points = lead.get("points") or []
    kind_of = lambda c: classify_email(c["value"], company, site, c.get("line_type"))
    provided = [c for c in points if c["kind"] == "email"]
    stored = (lead.get("email") or "").strip()
    known = {(c["value"] or "").lower(): c for c in provided}
    hidden, usable = [], []
    for c in provided:
        if c["verification"] == "invalid":
            continue
        someone_else = kind_of(c) == "personal" and not person_email_matches_name(c["value"], name)
        if someone_else and (c["value"] or "").lower() in (lead.get("tool_emails") or ()):
            someone_else = False   # a tool got the same address from the person's own profile or comment
        (hidden if someone_else else usable).append(c)
    main = known.get(stored.lower())
    if stored and main is None:
        main = {"kind": "email", "value": stored, "verification": "", "line_type": None, "from_tool": True}
        usable.insert(0, main)
    elif main is None or main not in usable:
        main = choose_primary_email(usable, company, site, None)
    emails = ([main] if main else []) + [c for c in usable if c is not main]
    valid = [c for c in usable if c["verification"] == "valid"]

    phones = [c for c in points if c["kind"] == "phone" and c["verification"] != "invalid"]
    own = (lead.get("phone") or "").strip()
    if own and not any(c["kind"] == "phone" and c["value"] == own for c in points):
        phones.insert(0, {"kind": "phone", "value": own, "verification": "", "line_type": None, "from_tool": True})
    phones.sort(key=lambda c: c["value"] != own)
    office = [c["value"] for c in points if c["kind"] == "company_phone" and c["verification"] != "invalid"]
    if not site:   # the domain of a verified address at the company is its website; a guess from the name never is
        site = next((domain_of(c["value"]) for c in valid if company and kind_of(c) == "work"), None)
    a = {"email": main["value"] if main else "", "email_status": main["verification"] if main else "", "email_kind": kind_of(main) if main else "none",
         "emails": emails, "hidden_emails": hidden, "personal_email": next((c["value"] for c in emails if kind_of(c) == "personal"), ""),
         "phone": phones[0]["value"] if phones else "", "phones": phones, "company_phone": office[0] if office else "", "company_website": site,
         "verified_work_email": any(kind_of(c) == "work" for c in valid),
         "valid_email_kind": next((k for k, kinds in (("work", {"work"}), ("check", {"system", "mismatch"}), ("personal", {"personal"}))
                                   if kinds & {kind_of(c) for c in valid}), "")}
    a["verified_phone"] = any(c["verification"] == "valid" and classify_phone(c["value"])[0] == "valid" for c in phones)
    a["score"], a["quality"] = contact_score(a, lead)
    a["ready"] = a["verified_work_email"] and not lead.get("do_not_contact") and lead.get("lookup_status") != "mismatch"
    a["reasons"] = review_reasons(a, lead)
    return a


def contact_score(a: dict, lead: dict) -> tuple[int, str]:
    """(0-100, high | medium | low): how reachable the lead is.
    Verified work email 50, any other email 20; direct phone 35, only a company phone 10; found by 2+ tools 15.
    High needs a verified email at the lead's company, or a verified direct phone of the right person; anything else stops at 49."""
    s = 50 if a["verified_work_email"] else 20 if a["email"] else 0
    s += 35 if any(classify_phone(c["value"])[0] == "valid" for c in a["phones"]) else 10 if a["company_phone"] else 0
    s += 15 if len(lead.get("tools") or ()) >= 2 else 0
    if a["verified_work_email"] or (a["verified_phone"] and lead.get("lookup_status") != "mismatch"):
        s = max(s, HIGH)
    else:
        s = min(s, HIGH - 1)
    return s, quality_band(s)


def quality_band(score: int) -> str:
    return "high" if score >= HIGH else "medium" if score >= MEDIUM else "low"


def review_reasons(a: dict, lead: dict) -> list[str]:
    """Why someone should check this lead before using it. Only for leads whose latest lookup found the person.
    A personal mailbox is normal for a candidate, so it is mentioned only for other leads."""
    if lead.get("lookup_status") != "matched":
        return []
    why, d = [lead["lookup_note"]] if lead.get("lookup_note") else [], domain_of(a["email"])
    if a["email_kind"] == "personal" and lead.get("lead_type") != "candidate":
        why.append(f"main email is a personal address ({d})")
    if a["email_kind"] in ("mismatch", "system") and not domain_fits_company(d, lead.get("company_website"), lead.get("company_name")):
        why.append(f"main email is at {d}, which does not look like {str(lead['company_name']).strip()[:80]}: check before using")
    if a["email_kind"] == "system":
        why.append(f"email subdomain looks like a job-board or system address ({d})")
    if a["hidden_emails"]:
        why.append("extra contact details look like another person's data (hidden)")
    hint = "IN" if "india" in (lead.get("location") or "").lower() else None
    for label, number, where in (("phone", a["phone"], hint), ("company phone", a["company_phone"], None)):
        status, reason = classify_phone(number, where)
        if status in ("invalid", "suspicious"):
            why.append(f"{label} {reason}")
    return why


def why_no_work_email(a: dict, lead: dict) -> str:
    """In words: why this lead has no verified email at its own company ("" when it has one)."""
    if a["verified_work_email"]:
        return ""
    kind_of = lambda c: classify_email(c["value"], lead.get("company_name"), lead.get("company_website"), c.get("line_type"))
    valid = [c for c in a["emails"] if c["verification"] == "valid"]
    domains = lambda *kinds: ", ".join(dict.fromkeys(domain_of(c["value"]) for c in valid if kind_of(c) in kinds))
    if domains("mismatch"):
        return f"verified email is at {domains('mismatch')}, which does not look like {lead.get('company_name')}"
    if domains("system"):
        return f"verified email is on a job-board or system address ({domains('system')})"
    if domains("personal"):
        return f"the only verified email is personal ({domains('personal')})"
    if a["hidden_emails"]:
        return "the only email found looks like another person's"
    return "no email is verified" if a["email"] else "no usable email"


# --------------------------------------------------------------- many leads
def summarize(leads: list[dict]) -> dict:
    """Every contact number the app shows, for any group of leads (rows from load()):

    leads                all of them
    looked_up            RocketReach was asked about them at least once (any result)
    profile_matched      the latest lookup found the person's profile, with or without contact details
    not_found / wrong_person / errors   the latest lookup found nobody / somebody else (not saved) / failed
    has_any_contact      a usable email, a direct phone or a company phone
    has_email            a usable email of their own: from a tool or RocketReach, not marked invalid, not another person's
    work_email_valid     a verified email at the lead's own company
    email_needs_checking no such email, but a verified one on a system subdomain or at another company
    personal_email_only  a verified email, but only personal ones
    direct_phone         a phone number of their own
    company_phone_only   only the employer's number
    no_phone             neither
    no_contact           no email and no phone of any kind
    needs_review         has a Needs Review reason
    high / medium / low  contact quality, see contact_score()"""
    out = dict.fromkeys(("leads", "looked_up", "profile_matched", "not_found", "wrong_person", "errors", "has_any_contact", "has_email", "work_email_valid",
                         "email_needs_checking", "personal_email_only", "direct_phone", "company_phone_only", "no_phone", "no_contact", "needs_review", "high", "medium", "low"), 0)
    for lead in leads:
        a, st = lead.get("contact") or assess(lead), lead.get("lookup_status")
        out["leads"] += 1
        out["looked_up"] += bool(st)
        if st:
            out[{"matched": "profile_matched", "not_found": "not_found", "mismatch": "wrong_person"}.get(st, "errors")] += 1
        contact = bool(a["email"] or a["phone"] or a["company_phone"])
        out["has_any_contact"] += contact
        out["no_contact"] += not contact
        out["has_email"] += bool(a["email"])
        out["work_email_valid"] += a["valid_email_kind"] == "work"
        out["email_needs_checking"] += a["valid_email_kind"] == "check"
        out["personal_email_only"] += a["valid_email_kind"] == "personal"
        out["direct_phone"] += bool(a["phone"])
        out["company_phone_only"] += bool(a["company_phone"] and not a["phone"])
        out["no_phone"] += not (a["phone"] or a["company_phone"])
        out["needs_review"] += bool(a["reasons"])
        out[a["quality"]] += 1
    return out


# ------------------------------------------------------------- the database
def id_list(ids) -> str:
    """Ids as SQL text. Integers only, so it is safe, and it has no limit on how many (bound parameters do)."""
    return ",".join(str(int(i)) for i in ids) or "NULL"


def load(db: Database, ids=None) -> dict[int, dict]:
    """{person_id: lead} with everything the rules need and the result, lead["contact"] = assess(lead). ids=None: everyone."""
    if ids is not None and not ids:
        return {}
    only = lambda col: "" if ids is None else f" AND {col} IN ({id_list(ids)})"
    leads = {r["id"]: {**r, "points": [], "tools": set(), "lookup_status": None, "lookup_note": None, "tool_emails": set()} for r in db.query(
        "SELECT p.id, p.full_name, p.email, p.phone, p.lead_type, p.location, p.do_not_contact, c.name AS company_name, "
        f"COALESCE(NULLIF(c.website,''), c.domain) AS company_website FROM people p LEFT JOIN companies c ON c.id = p.company_id WHERE 1=1{only('p.id')}")}
    for c in db.query("SELECT id, person_id, kind, value, verification, provider_grade, line_type, is_primary, found_at FROM contact_points "
                      f"WHERE 1=1{only('person_id')} ORDER BY person_id, is_primary DESC, id"):
        if c["person_id"] in leads:
            leads[c["person_id"]]["points"].append(c)
    for i in db.query(f"SELECT person_id, status, match_note FROM enrichment_items WHERE 1=1{only('person_id')} ORDER BY id"):   # the latest lookup decides
        if i["person_id"] in leads:
            leads[i["person_id"]].update(lookup_status=i["status"], lookup_note=i["match_note"])
    for s in db.query(f"SELECT DISTINCT person_id, tool FROM lead_sources WHERE person_id IS NOT NULL{only('person_id')}"):
        if s["person_id"] in leads:
            leads[s["person_id"]]["tools"].add(s["tool"])
    doubtful = {}   # addresses assess() would hide: keep those a tool also gave for this person
    for pid, lead in leads.items():
        lead["contact"] = assess(lead)
        if lead["contact"]["hidden_emails"]:
            doubtful[pid] = {c["value"].lower() for c in lead["contact"]["hidden_emails"]}
    if doubtful:
        for s in db.query(f"SELECT person_id, raw_payload FROM lead_sources WHERE person_id IN ({id_list(doubtful)})"):
            raw = (s["raw_payload"] or "").lower()
            leads[s["person_id"]]["tool_emails"] |= {e for e in doubtful[s["person_id"]] if e in raw}
        for pid in doubtful:
            if leads[pid]["tool_emails"]:
                leads[pid]["contact"] = assess(leads[pid])
    return leads
