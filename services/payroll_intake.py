"""Payroll ticket intake (feature ``payroll_intake``): turn a plain-language payroll problem into a complete ticket.

Flow: classify the problem into an issue type -> ask only for that type's missing details -> show similar past
incidents (the associate's OWN ServiceNow access) -> draft a structured incident for them to raise.

Why: business-raised payroll incidents took a median of ~11 days to resolve (US Payroll Tech SAP-OPS, Jul-Nov 2026),
several arrived with no description, repeats were linked by hand and tickets bounced between teams. See
Downloads/jarvis-payroll-pain-points.md and jarvis-payroll-features-design.md.

Privacy (same rule the team's payroll-incident-agent follows):
  * SSNs and bank account / routing numbers are BLOCKED: nothing is stored, searched or sent to the AI;
  * WINs and other long numbers never go to the AI: they are replaced by placeholders ([WIN-1]) first and put back
    only in what is returned to the associate who typed them;
  * the server keeps no draft: only counts (issue type, fields filled) go to the audit trail.
"""
from __future__ import annotations

import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

from services import servicenow

log = logging.getLogger("jarvis.payroll_intake")

DEFAULT_TEAM = "US Payroll Tech SAP-OPS"
MAX_TEXT = 3000
SIMILAR_DAYS = 180
SIMILAR_PER_TERM = 50
SIMILAR_SHOWN = 3
NEW_INCIDENT_URL = (f"{(os.environ.get('SERVICENOW_INSTANCE_URL') or '').strip().rstrip('/')}"
                    "/incident.do?sys_id=-1&sysparm_query=") if os.environ.get("SERVICENOW_INSTANCE_URL") else ""

# ── issue types ──────────────────────────────────────────────────────────────────────────────────────────────────
# field kinds: win | date | text | longtext | number | money | choice | incidents
_F = {
    "win": {"label": "Associate WIN", "kind": "win", "hint": "9 digits (one example if several are affected)"},
    "ppe": {"label": "Pay period end date", "kind": "date"},
    "pay_date": {"label": "Pay date", "kind": "date"},
    "associates": {"label": "Associates affected", "kind": "number", "hint": "1 if just one"},
    "related": {"label": "Related INC / HRC numbers", "kind": "incidents", "hint": "e.g. INC55525869"},
    "pay_at_risk": {"label": "Will an associate miss pay this week if it isn't fixed?", "kind": "choice",
                    "options": ["No", "Yes", "Not sure"]},
}


def _field(fid: str, required: bool = False, **over) -> dict:
    base = dict(_F.get(fid, {}))
    base.update(over)
    return {"id": fid, "required": required, "kind": "text", "hint": "", "options": [], **base}


ISSUE_TYPES: list[dict] = [
    {"id": "payment", "label": "Payment replacement, void or reissue", "prefix": "Payment",
     "description": "A check or direct deposit was replaced, voided, reissued, stopped or returned, or was paid the "
                    "wrong way (e.g. ACH requested but a live check printed).",
     "keywords": ["replace", "replacement", "void", "reissue", "live check", "paper check", "direct deposit", "ach",
                  "stop payment", "returned", "check print", "pay card", "off-cycle", "offcycle"],
     "search": ["replacement", "live check", "void"],
     "fields": [_field("win", True), _field("pay_date", True),
                _field("payment_type", True, label="How it was paid", kind="choice",
                       options=["Direct deposit (ACH)", "Live check", "Pay card", "Not sure"]),
                _field("requested", True, label="What was requested", kind="longtext"),
                _field("happened", True, label="What happened instead", kind="longtext"),
                _field("check_number", label="Check or advice number"),
                _field("amount", label="Amount", kind="money"),
                _field("psa_request", label="Payroll Solution App request ID")]},
    {"id": "pay_missing", "label": "Missing or incorrect pay", "prefix": "Pay",
     "description": "Hours, holiday or premium pay, retro pay or a rate was not paid or paid wrongly.",
     "keywords": ["not paid", "missing pay", "short paid", "underpaid", "overpaid", "hours", "holiday", "premium",
                  "overtime", "retro", "rate", "time and a half", "shortage"],
     "search": ["not paid", "hours", "holiday"],
     "fields": [_field("win", True), _field("ppe", True),
                _field("what_wrong", True, label="What's wrong", kind="choice",
                       options=["Hours not paid", "Holiday or premium pay", "Retro pay", "Wrong rate", "Overpaid",
                                "Other"]),
                _field("expected", True, label="Expected hours or amount"),
                _field("paid", label="Paid hours or amount"),
                _field("time_system", label="Where the time was entered", kind="choice",
                       options=["GTA", "ATPS", "Workday", "Not sure"])]},
    {"id": "lifecycle", "label": "New hire, transfer, termination or final pay", "prefix": "Hire/Term",
     "description": "A new hire, rehire, transfer or termination is missing or wrong in a payroll system, or a final "
                    "payment was not made.",
     "keywords": ["new hire", "rehire", "transfer", "terminat", "final pay", "final check", "separation",
                  "not populating", "not showing", "missing in sap", "hire date"],
     "search": ["new hire", "termination", "final"],
     "fields": [_field("win", True),
                _field("event", True, label="Event", kind="choice",
                       options=["New hire", "Rehire", "Transfer", "Termination or final pay"]),
                _field("effective_date", True, label="Effective date", kind="date"),
                _field("missing_in", True, label="Where it's missing or wrong", kind="choice",
                       options=["SAP", "Workday", "GTA", "ATPS", "Payroll Solution App", "Not sure"]),
                _field("same_day_correction", label="Was the hire corrected on the same day?", kind="choice",
                       options=["No", "Yes", "Not sure"])]},
    {"id": "tax", "label": "Tax setup (W-4, state or local tax)", "prefix": "Tax",
     "description": "Federal W-4, state withholding, local tax, residency or work-location tax is set up wrongly, "
                    "or the Online W-4 app has a problem.",
     "keywords": ["w-4", "w4", "withholding", "state tax", "local tax", "residency", "resident", "tax setup",
                  "exempt", "filing status", "online w4"],
     "search": ["tax", "withholding", "W4"],
     "fields": [_field("win", True), _field("state", True, label="State or locality"),
                _field("tax_issue", True, label="Tax issue", kind="choice",
                       options=["Federal W-4", "State withholding", "Local tax", "Residency or work location",
                                "Online W-4 app"]),
                _field("tax_detail", label="What's wrong", kind="longtext"), _field("ppe")]},
    {"id": "garnishment", "label": "Garnishment", "prefix": "Garnishment",
     "description": "A garnishment (child support, tax levy, creditor, student loan, bankruptcy) is deducted wrongly "
                    "or not at all.",
     "keywords": ["garnish", "child support", "levy", "creditor", "student loan", "bankruptcy", "wage order",
                  "support order"],
     "search": ["garnishment"],
     "fields": [_field("win", True), _field("state", True, label="State"),
                _field("order_type", True, label="Order type", kind="choice",
                       options=["Child support", "Tax levy", "Creditor", "Student loan", "Bankruptcy", "Other"]),
                _field("ppe", True), _field("case_number", label="Case or order number")]},
    {"id": "year_end", "label": "Year-end or W-2", "prefix": "W-2",
     "description": "W-2 boxes are wrong or don't balance, or another year-end form or adjustment is needed.",
     "keywords": ["w-2", "w2", "year end", "year-end", "box 1", "box 12", "box 14", "w-2c", "w2c"],
     "search": ["W2", "year end"],
     "fields": [_field("tax_year", True, label="Tax year", kind="number"),
                _field("boxes", True, label="W-2 boxes affected"), _field("win"), _field("associates")]},
    {"id": "tech_request", "label": "Tech request (file move, data copy, report)", "prefix": "Request",
     "description": "A request rather than a defect: move or resend a file, copy associate data between systems or "
                    "environments, produce a report or extract, or give access.",
     "keywords": ["move file", "resend", "file move", "copy", "clone", "refresh", "report", "extract", "access",
                  "please provide", "request"],
     "search": ["file", "report", "clone"],
     "fields": [_field("request_kind", True, label="Request", kind="choice",
                       options=["Move or resend a file", "Copy associate data between systems",
                                "Report or extract", "Access", "Other"]),
                _field("system", True, label="System and environment"),
                _field("needed_by", label="Needed by", kind="date")]},
    {"id": "other", "label": "Something else", "prefix": "Payroll",
     "description": "Any other payroll problem.", "keywords": [], "search": [], "fields": []},
]
TYPES = {t["id"]: t for t in ISSUE_TYPES}
COMMON_FIELDS = [_field("associates"), _field("pay_at_risk"), _field("related")]


def public_types() -> list[dict]:
    return [{"id": t["id"], "label": t["label"], "description": t["description"], "team": DEFAULT_TEAM,
             "fields": t["fields"] + COMMON_FIELDS} for t in ISSUE_TYPES]


def _fields_of(type_id: str) -> list[dict]:
    return TYPES[type_id]["fields"] + COMMON_FIELDS


class IntakeError(ValueError):
    """Plain-English problem with the associate's input (HTTP 400)."""

    def __init__(self, message: str, code: str = "bad_input", extra: dict | None = None):
        super().__init__(message)
        self.message, self.code, self.extra = message, code, extra or {}


# ── privacy ──────────────────────────────────────────────────────────────────────────────────────────────────────
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b(?:ssn|social security(?: number| no\.?)?)\D{0,20}\d[\d -]{7,10}\d",
                     re.I)
_BANK_RE = re.compile(r"\b(?:account|acct|a/c|routing|aba|iban)\b\D{0,20}\d[\d -]{4,20}\d", re.I)
# 7-10 digits standing alone. A sentence-ending full stop doesn't protect a number ("WIN 212345678."), only a
# decimal / date / code does ("1234567.89", "2026-11-14", "INC55525869").
_LONG_NUM_RE = re.compile(r"(?<![\w/-])(?<!\d\.)\d{7,10}(?![\w/-]|\.\d)")


def check_sensitive(*texts: str) -> None:
    """Refuse SSNs and bank account / routing numbers anywhere in the associate's input."""
    joined = "\n".join(t for t in texts if t)
    found = []
    if _SSN_RE.search(joined):
        found.append("a Social Security number")
    if _BANK_RE.search(joined):
        found.append("a bank account or routing number")
    if found:
        raise IntakeError(f"Please remove {' and '.join(found)} first. Jarvis never stores or sends them, and the "
                          f"payroll team doesn't need them in the ticket: the WIN is enough.", "sensitive")


def redact(text: str) -> tuple[str, dict[str, str]]:
    """Replace WINs / other 7-10 digit numbers with placeholders before anything goes to the AI."""
    mapping: dict[str, str] = {}

    def sub(m: re.Match) -> str:
        num = m.group(0)
        for ph, v in mapping.items():
            if v == num:
                return ph
        ph = f"[{'WIN' if len(num) == 9 else 'NUM'}-{len(mapping) + 1}]"
        mapping[ph] = num
        return ph
    return _LONG_NUM_RE.sub(sub, text or ""), mapping


def restore(value: str, mapping: dict[str, str]) -> str:
    for ph, num in mapping.items():
        value = value.replace(ph, num)
    return value


def _strip_placeholders(value: str) -> str:
    return re.sub(r"\s*\[(?:WIN|NUM)-\d+\]", "", value or "").strip(" ,;:-")


# ── classification ───────────────────────────────────────────────────────────────────────────────────────────────
_NUMBER_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve "
                                             "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
                                             .split())}


def as_number(value: str) -> str | None:
    """'12', '12 associates', 'Twelve store associates' -> '12'; anything else -> None."""
    m = re.search(r"\d{1,7}", value or "")
    if m:
        return m.group(0)
    for word in re.findall(r"[a-z]+", (value or "").lower()):
        if word in _NUMBER_WORDS:
            return str(_NUMBER_WORDS[word])
    return None


def keyword_type(text: str) -> tuple[str, float]:
    """Fallback when the AI isn't available: best keyword match (or 'other')."""
    low = (text or "").lower()
    scores = {t["id"]: sum(1 for k in t["keywords"] if k in low) for t in ISSUE_TYPES}
    best = max(scores, key=lambda k: scores[k])
    return (best, min(0.3 + 0.15 * scores[best], 0.7)) if scores[best] else ("other", 0.0)


def classify_prompt(redacted: str) -> tuple[str, str]:
    catalog = "\n".join(
        f'- "{t["id"]}": {t["label"]}. {t["description"]} Detail fields: '
        + ", ".join(f'{f["id"]} ({f["label"]}{"; one of " + " / ".join(f["options"]) if f["options"] else ""})'
                    for f in _fields_of(t["id"]))
        for t in ISSUE_TYPES)
    system = ("You sort US payroll problems reported by associates into issue types and pull out the details "
              "they already gave. Placeholders like [WIN-1] stand for numbers that were removed: copy a placeholder "
              "into a field when that number belongs there, never invent numbers, dates or names. Dates as "
              "YYYY-MM-DD only when the year is clear, otherwise leave them out.")
    prompt = f"""Issue types:
{catalog}

Problem as the associate wrote it:
\"\"\"{redacted}\"\"\"

Reply as JSON:
{{"type": "<one issue type id>", "confidence": <0..1>,
  "summary": "<what is wrong, max 70 characters, no placeholders, no names>",
  "fields": {{"<field id>": "<value they actually gave>"}},
  "search_terms": ["<1-3 short phrases (1-2 words) likely to appear in similar past incidents>"]}}"""
    return system, prompt


def _clean_ai(raw, redacted: str, mapping: dict[str, str]) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    type_id = raw.get("type") if raw.get("type") in TYPES else None
    if not type_id:
        type_id, conf = keyword_type(redacted)
    else:
        try:
            conf = max(0.0, min(float(raw.get("confidence") or 0), 1.0))
        except (TypeError, ValueError):
            conf = 0.5
    allowed = {f["id"]: f for f in _fields_of(type_id)}
    fields = {}
    for k, v in (raw.get("fields") or {}).items() if isinstance(raw.get("fields"), dict) else []:
        if k in allowed and isinstance(v, (str, int, float)) and str(v).strip():
            val = restore(str(v).strip()[:300], mapping)
            if allowed[k]["kind"] == "choice" and val not in allowed[k]["options"]:
                continue
            if allowed[k]["kind"] == "number":
                val = as_number(val)
                if val is None:
                    continue
            if _check_value(allowed[k], val):           # the AI's guess doesn't fit the field: let them type it
                continue
            fields[k] = val
    summary = _strip_placeholders(str(raw.get("summary") or ""))[:70]
    terms = [str(t).strip()[:30] for t in (raw.get("search_terms") or []) if isinstance(t, str) and t.strip()]
    terms = [t for t in terms if "[" not in t][:3]
    return {"type": type_id, "confidence": round(conf, 2), "summary": summary, "fields": fields, "search_terms": terms}


def fallback_summary(text: str) -> str:
    first = re.split(r"(?<=[.!?])\s|\n", (text or "").strip())[0]
    first = _strip_placeholders(redact(first)[0])
    return (first[:67] + "...") if len(first) > 70 else first


async def classify(request, text: str, complete_json) -> dict:
    """{type, confidence, summary, fields, search_terms, missing, ai} for the associate's description."""
    text = (text or "").strip()
    if len(text) < 10:
        raise IntakeError("Describe the problem in a sentence or two first.")
    text = text[:MAX_TEXT]
    check_sensitive(text)
    redacted, mapping = redact(text)
    system, prompt = classify_prompt(redacted)
    ai = True
    try:
        raw = await complete_json(request, prompt, system, 900)
    except Exception as e:                      # the intake still works without the AI: keyword match, empty fields
        log.warning("payroll intake classify failed: %s", str(e)[:200])
        raw, ai = None, False
    out = _clean_ai(raw, redacted, mapping)
    out["ai"] = ai and isinstance(raw, dict)
    if not out["summary"]:
        out["summary"] = fallback_summary(text)
    out["missing"] = missing_fields(out["type"], out["fields"])
    return out


# ── field validation ─────────────────────────────────────────────────────────────────────────────────────────────
_INC_RE = re.compile(r"^(?:INC|HRC|CHG|RITM|TASK|PRB)\d{6,9}$", re.I)


def _check_value(f: dict, value: str) -> str | None:
    """Error message for one field value, or None."""
    kind = f["kind"]
    if kind == "win" and not re.fullmatch(r"\d{9}", value):
        return "A WIN is 9 digits."
    if kind == "date":
        try:
            d = date.fromisoformat(value)
        except ValueError:
            return "Use a date like 2026-11-13."
        if not date(2015, 1, 1) <= d <= date.today() + timedelta(days=400):
            return "That date looks wrong."
    if kind == "number" and not re.fullmatch(r"\d{1,7}", value):
        return "Enter a whole number."
    if kind == "money" and not re.fullmatch(r"\$?\s?\d{1,3}(?:,?\d{3})*(?:\.\d{1,2})?", value):
        return "Enter an amount like 1,234.56."
    if kind == "choice" and value not in f["options"]:
        return "Pick one of the options."
    if kind == "incidents":
        bad = [x for x in re.split(r"[\s,;]+", value) if x and not _INC_RE.match(x)]
        if bad:
            return f"Not a ticket number: {bad[0][:20]}"
    return None


def clean_fields(type_id: str, fields: dict | None) -> tuple[dict, dict]:
    """(cleaned values, {field id: error}) for one issue type. Unknown fields are dropped."""
    cleaned, errors = {}, {}
    for f in _fields_of(type_id):
        raw = (fields or {}).get(f["id"])
        value = re.sub(r"\s+", " ", str(raw)).strip()[:1000 if f["kind"] == "longtext" else 200] if raw else ""
        if not value:
            continue
        err = _check_value(f, value)
        if err:
            errors[f["id"]] = err
        else:
            cleaned[f["id"]] = value.upper() if f["kind"] == "incidents" else value
    return cleaned, errors


def missing_fields(type_id: str, fields: dict) -> list[str]:
    return [f["id"] for f in _fields_of(type_id) if f["required"] and not str(fields.get(f["id"]) or "").strip()]


def check_type(type_id: str) -> str:
    if type_id not in TYPES:
        raise IntakeError("Pick an issue type first.")
    return type_id


# ── similar past incidents (associate's own ServiceNow access) ───────────────────────────────────────────────────
_ALERT_RE = re.compile(r"\bPPE\s+\d{1,2}/\d{1,2}\s*\||\bWINs Unique\s*:|\|\s*SAP Error Logs\s*\||^\s*\[?alert\]?\b", re.I)
_STOP = set("""a an the of to for in on at is are was were be been do does did i me my we our you your it its this that
these those he she they them his her and or but if so than then there here into out up down over off not no yes has
have had with about from by as can could will would should please associate associates payroll issue
problem ticket incident help need want get got pay paid""".split())
_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="jarvis-intake")


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9-]{2,}", (text or "").lower()) if w not in _STOP}


def search_terms(type_id: str, ai_terms: list[str] | None, text: str) -> list[str]:
    terms = [t for t in (ai_terms or []) if t and len(t) <= 30]
    terms += TYPES[type_id]["search"]
    if not terms:                               # "other": the most specific words they used
        terms = sorted(_words(redact(text)[0]), key=len, reverse=True)[:3]
    seen, out = set(), []
    for t in terms:
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:3]


def _compact(r: dict) -> dict:
    n = servicenow.normalise(r)
    notes = re.sub(r"\s+", " ", str(r.get("close_notes") or "")).strip()
    return {**{k: n[k] for k in ("number", "short_description", "state", "group", "opened_at", "resolved_at", "url")},
            "resolution": (notes[:237] + "...") if len(notes) > 240 else notes,
            "_text": f"{n['short_description']} {str(r.get('description') or '')[:600]}"}


def rank_similar(rows: list[dict], text: str, limit: int = SIMILAR_SHOWN) -> list[dict]:
    """Highest word overlap first (resolved ones with a resolution note win ties). Alerts are dropped."""
    want = _words(redact(text)[0])
    scored = []
    for r in rows:
        if _ALERT_RE.search(r["short_description"] or ""):
            continue
        overlap = len(want & _words(r["_text"]))
        if overlap:
            scored.append((overlap, bool(r["resolution"]), r.get("opened_at") or "", r))
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [{k: v for k, v in r.items() if k != "_text"} | {"match": s} for s, _, _, r in scored[:limit]]


def similar(token: str, type_id: str, text: str, ai_terms: list[str] | None = None,
            team: str = DEFAULT_TEAM) -> dict:
    check_type(type_id)
    check_sensitive(text)
    terms = search_terms(type_id, ai_terms, text)
    since = (datetime.now(timezone.utc) - timedelta(days=SIMILAR_DAYS)).strftime("%Y-%m-%d")

    def one(term: str) -> list[dict]:
        page = servicenow.lookup_page(token, {"assignment_group": team, "description_contains": term,
                                              "opened_date_from": since, "first": SIMILAR_PER_TERM})
        return [_compact(r) for r in page.get("data") or []]
    rows, failed = {}, 0
    for fut in [_pool.submit(one, t) for t in terms]:
        try:
            for r in fut.result(timeout=60):
                if r["number"] not in rows or (r["resolution"] and not rows[r["number"]]["resolution"]):
                    rows[r["number"]] = r
        except Exception as e:
            failed += 1
            log.info("similar-incident search failed: %s", str(e)[:200])
    if terms and failed == len(terms):
        raise servicenow.SnowError("ServiceNow couldn't be searched just now. You can still draft the ticket.", 502,
                                   "similar_failed")
    groups = Counter(r["group"] for r in rows.values() if r["group"])
    return {"incidents": rank_similar(list(rows.values()), text), "searched": len(rows), "terms": terms,
            "team": team, "days": SIMILAR_DAYS, "teams_seen": [g for g, _ in groups.most_common(3)]}


# ── the draft ────────────────────────────────────────────────────────────────────────────────────────────────────
def _short_date(value: str) -> str:
    try:
        d = date.fromisoformat(value)
        return f"{d.month:02d}/{d.day:02d}"
    except (TypeError, ValueError):
        return value


def draft(type_id: str, text: str, fields: dict, summary: str = "", checked: list[str] | None = None,
          team: str = DEFAULT_TEAM) -> dict:
    """The incident text. Raises IntakeError with per-field errors / missing required fields."""
    check_type(type_id)
    text = (text or "").strip()[:MAX_TEXT]
    check_sensitive(text, *(str(v) for v in (fields or {}).values()), summary)
    cleaned, errors = clean_fields(type_id, fields)
    missing = missing_fields(type_id, cleaned)
    if errors or missing:
        labels = {f["id"]: f["label"] for f in _fields_of(type_id)}
        msg = ("Please fill in: " + ", ".join(labels[m] for m in missing) + "." if missing else
               "Please check the highlighted details.")
        raise IntakeError(msg, "fields", {"errors": errors, "missing": missing})
    t = TYPES[type_id]
    summary = _strip_placeholders(redact(summary or "")[0]) or fallback_summary(text)
    parts = [f"[{t['prefix']}] {summary}"]
    if cleaned.get("ppe"):
        parts.append(f"PPE {_short_date(cleaned['ppe'])}")
    try:
        many = int(cleaned.get("associates") or 1)
    except ValueError:
        many = 1
    if many > 1:
        parts.append(f"{many} associates")
    short = " | ".join(parts)
    short = short if len(short) <= 160 else short[:157] + "..."

    labels = {f["id"]: f["label"] for f in _fields_of(type_id)}
    lines = [f"Issue type: {t['label']}", "", "Problem (in the requester's words):", text, "", "Details:"]
    lines += [f"- {labels[k]}: {v}" for k, v in cleaned.items()] or ["- (none given)"]
    checked = [c for c in (checked or []) if _INC_RE.match(str(c))][:5]
    if checked:
        lines += ["", "Similar past incidents the requester checked (not the same issue): " + ", ".join(checked)]
    lines += ["", "Raised with Jarvis payroll intake."]
    description = "\n".join(lines)[:4000]
    urgent = cleaned.get("pay_at_risk") == "Yes"
    return {"short_description": short, "description": description, "assignment_group": team,
            "impact": 2 if many > 1 else 3, "urgency": 2 if urgent else 3,
            "servicenow_url": (NEW_INCIDENT_URL + quote(f"short_description={short}", safe="=")) if NEW_INCIDENT_URL else "",
            "writes_enabled": servicenow.writes_enabled(),
            "filled": len(cleaned), "required": sum(1 for f in _fields_of(type_id) if f["required"])}
