"""Payroll week board (feature ``payroll_board``): one pay period's alert tickets, grouped by error, with readiness.

Why: every pay period brings a wave of alert tickets (94 for PPE 11/13 in US Payroll Tech SAP-OPS). The same few errors
repeat, false alarms are known to the team but not written down, and readiness is confirmed verbally.
See Downloads/jarvis-payroll-features-design.md (B) and jarvis-payroll-pain-points.md.

How tickets are read (checked against 500 real incidents, Jul-Nov 2026):
  * alert titles follow ``[PREFIX:] PPE mm/dd | Source | Interface | WINs Unique:n | message`` (194 of 500);
    sources: SAP Error Logs, TART Recon Report - ..., Workday;
  * other alerts carry no pay period: Control-M abends (``PVUS12BU (4fkx) abended with CTMERRJOBCC``,
    ``HRX1234D abended with U0001``), file transfer failures (``FTE ERROR``, ``BFGTR...E``) and TART
    "Missing source records detected"; they count for the pay week they were opened in;
  * tagged alerts for a pay period open from 13 days before to 2 days after its end date, so the pay week of an
    untagged ticket is [PPE - 13 days, PPE + 1 day].

Everything is read with the associate's OWN ServiceNow access. Nothing is written to ServiceNow. Phase 1 readiness is
based on tickets only; data validation / simulation results aren't in ServiceNow (phase 2, needs SAP tech).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from services import knowledge_base as kb
from services import servicenow
from services.memory import _PREFIX
from services.payroll_intake import _BANK_RE, _SSN_RE, redact

log = logging.getLogger("jarvis.payroll_board")

DEFAULT_GROUPS = ("US Payroll Tech SAP-OPS",)
MAX_GROUPS = 5
THRESHOLDS = (24, 48, 72, 120)         # hours an open ticket may age before readiness turns red
DEFAULT_THRESHOLD = 72                 # Jul-Nov 2026: median alert resolved in 55 h, 57% within 72 h, 22% within 24 h
IDLE_H = 48                            # open with no update for this long = stuck (median idle of open alerts: 33 h)
WINDOW_BEFORE, WINDOW_AFTER = 13, 1    # untagged tickets: opened PPE-13 .. PPE+1 (days)
DISCOVER_DAYS = 15                     # no pay period chosen: read this many days back to find the newest one
CHUNK_DAYS = 4                         # the window is read as parallel date chunks (ServiceNow pages one by one)
FETCH_MAX = servicenow.HARD_MAX
CACHE_TTL = 120
FIX_DAYS = 180
FIX_CACHE_S = 24 * 3600

SOURCES = {                            # readiness strip order
    "sap": "SAP error logs",
    "tart": "TART reconciliation",
    "workday": "Workday compare",
    "jobs": "Job and file transfer failures",
    "people": "Raised by people",
    "other": "Other alerts",
}
MAIN_SOURCES = ("sap", "tart", "workday", "jobs", "people")

_TITLE_RE = re.compile(r"^\s*(?:[A-Z][A-Z0-9 _-]{1,30}:\s*)?PPE\s+(\d{1,2})/(\d{1,2})\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|"
                       r"\s*WINs?\s*Unique\s*:\s*(\d+)\s*\|\s*(.*)$", re.I | re.S)
_LOOSE_RE = re.compile(r"^\s*(?:[A-Z][A-Z0-9 _-]{1,30}:\s*)?PPE\s+(\d{1,2})/(\d{1,2})\s*\|\s*([^|]*?)\s*\|(.*)$", re.I | re.S)
_JOB_RE = re.compile(r"\babended with\b|\bCTMERR\w*|\bFTE ERROR\b|\bBFG[A-Z]{2}\d{4}[EW]\b|\btransfer failed\b", re.I)
_TART_RE = re.compile(r"\bTART\b", re.I)
_JIRA_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,15}-\d{1,7}$")
_PPE_FULL_RE = re.compile(r"\bPPE[-_ ]?(20\d{2})(\d{2})(\d{2})\b", re.I)        # TART: "for pay period PPE-20261113"
_PPE_MENTION_RE = re.compile(r"\bPPE\s*(\d{1,2})/(\d{1,2})\b", re.I)          # people: "PPE11/13 Payroll run ..."


# ── reading one ticket ───────────────────────────────────────────────────────────────────────────────────────────
def parse_title(title: str) -> dict | None:
    """``PPE 11/27 | SAP Error Logs | PYI366 | WINs Unique:2 | DUPLICATE DATA`` -> its parts (None if not an alert)."""
    m = _TITLE_RE.match(title or "")
    if m:
        mo, dd, src, iface, wins, msg = m.groups()
        return {"month": int(mo), "day": int(dd), "source_text": src.strip(), "interface": iface.strip().upper(),
                "wins": int(wins), "message": msg.strip().strip('"').strip()}
    m = _LOOSE_RE.match(title or "")
    if m:
        mo, dd, src, rest = m.groups()
        parts = [p.strip() for p in rest.split("|")]
        return {"month": int(mo), "day": int(dd), "source_text": src.strip(),
                "interface": parts[0].upper() if len(parts) > 1 else "", "wins": 0,
                "message": parts[-1].strip('"').strip()}
    return None


def ppe_date(month: int, day: int, near: datetime | date | None) -> date | None:
    """The year isn't in the title: pick the date nearest to when the ticket was opened."""
    near_d = near.date() if isinstance(near, datetime) else (near or datetime.now(timezone.utc).date())
    best = None
    for year in (near_d.year - 1, near_d.year, near_d.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if best is None or abs((d - near_d).days) < abs((best - near_d).days):
            best = d
    return best


def normalise_message(message: str) -> str:
    """Numbers, WINs, dates, IDs and XXXX placeholders stripped, so the same error groups together.

    Only the digits go: ``gta_regular_sap_20261113_1114`` -> ``gta_regular_sap_#_#`` keeps the report name."""
    m = (message or "").lower()
    m = re.sub(r"x{2,}/x{2,}/x{2,}|\d{1,4}[/-]\d{1,2}[/-]\d{1,4}", " # ", m)
    m = re.sub(r"\([^)]*\d[^)]*\)", " ", m)                       # (G9EE9.12345/J1234567), (4fkx2)
    m = re.sub(r"\d+", "#", m)                                    # it0015 -> it#, 185 -> #
    m = re.sub(r"\bx{3,}\b", "#", m)
    m = re.sub(r"[\"'`]+", "", m)
    m = re.sub(r"#(?:[\s#,.:;/-]*#)+", "#", re.sub(r"\s+", " ", m))
    return re.sub(r"\s+", " ", m).strip(" .,:;-")


def display_message(message: str) -> str:
    """Run IDs in brackets dropped from what's shown: '(3lutv) abended with CTMERRJOBCC' -> 'abended with ...'."""
    m = re.sub(r"\s*\([^)]*\d[^)]*\)", "", message or "")
    return re.sub(r"\s+", " ", m).strip(" ,;:") or (message or "").strip()


def search_phrase(message: str) -> str:
    """The longest run of plain words in a message (no numbers / placeholders): what to search ServiceNow for."""
    runs, cur = [], []
    for word in re.split(r"\s+", message or ""):
        w = word.strip("\"'`.,:;()[]")
        if not w or re.search(r"\d", w) or re.fullmatch(r"(?i)x{2,}(/x{2,})*", w) or w in ("-", "|"):
            if cur:
                runs.append(cur)
            cur = []
        else:
            cur.append(w)
    if cur:
        runs.append(cur)
    best = max(runs, key=lambda r: len(" ".join(r)), default=[])
    phrase = " ".join(best)
    if len(best) < 2:
        phrase = re.sub(r"\s+", " ", re.sub(r"\d+", " ", message or "")).strip()
    return phrase[:60].strip()


def source_of(parsed: dict | None, title: str, contact_type: str) -> str:
    if (contact_type or "").lower() != "alert":           # a person wrote it, even if it mimics the alert format
        return "people"
    if parsed:
        st = parsed["source_text"].lower()
        if "sap error" in st:
            return "sap"
        if _TART_RE.search(parsed["source_text"]):
            return "tart"
        if "workday" in st:
            return "workday"
        return "other"
    if _TART_RE.search(title or ""):
        return "tart"
    if _JOB_RE.search(title or ""):
        return "jobs"
    return "other"


def _hours(since: datetime | None, now: datetime) -> float | None:
    return round((now - since).total_seconds() / 3600, 1) if since else None


def _mentioned_ppe(title: str, opened: datetime | None) -> date | None:
    """A pay period written in an untagged title: 'PPE-20261113' (TART) or 'PPE11/13 ...' (people)."""
    m = _PPE_FULL_RE.search(title or "")
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _PPE_MENTION_RE.search(title or "")
    return ppe_date(int(m.group(1)), int(m.group(2)), opened) if m else None


def read_ticket(row: dict, now: datetime) -> dict:
    """One normalised ServiceNow incident -> board ticket (source, pay period, error key, ages)."""
    title = row.get("short_description") or ""
    parsed = parse_title(title)
    opened = servicenow._parse_time(row.get("opened_at"))
    updated = servicenow._parse_time(row.get("updated_at")) or opened
    source = source_of(parsed, title, row.get("contact_type") or "")
    if parsed:
        ppe = ppe_date(parsed["month"], parsed["day"], opened)
        interface, wins, message = parsed["interface"], parsed["wins"], parsed["message"] or title
    else:
        ppe, wins, message, interface = _mentioned_ppe(title, opened), 0, title.strip(), ""
        if source == "jobs":                                        # the job / transfer name is the "interface"
            first = message.split(" ", 1)
            if len(first) == 2 and re.fullmatch(r"[A-Z0-9]{5,10}", first[0]):
                interface, message = first[0], first[1]
    if source == "people":
        interface = ""
    key = f"people|{row.get('number')}" if source == "people" else f"{source}|{normalise_message(message)}"
    is_open = row.get("state") in servicenow.OPEN_STATES
    return {
        "number": row.get("number") or "", "short_description": title, "url": row.get("url") or "",
        "state": row.get("state") or "", "open": is_open, "priority_code": row.get("priority_code") or 0,
        "priority": row.get("priority") or "", "assigned_to": row.get("assigned_to") or "",
        "opened_at": row.get("opened_at"), "updated_at": row.get("updated_at"),
        "age_h": _hours(opened, now), "idle_h": _hours(updated, now) if is_open else None,
        "source": source, "ppe": ppe.isoformat() if ppe else None, "interface": interface, "wins": wins,
        "message": (title.strip() if source == "people" else display_message(message))[:300], "key": key,
        "opened_date": opened.date().isoformat() if opened else None,
        "close_note": "" if is_open else re.sub(r"\s+", " ", str(row.get("close_notes") or "")).strip()[:300],
        "noise": None, "stuck": False, "duplicate": False,
    }


# ── one pay period ───────────────────────────────────────────────────────────────────────────────────────────────
def in_period(t: dict, ppe: date) -> bool:
    if t["ppe"]:
        return t["ppe"] == ppe.isoformat()
    if not t["opened_date"]:
        return False
    opened = date.fromisoformat(t["opened_date"])
    return ppe - timedelta(days=WINDOW_BEFORE) <= opened <= ppe + timedelta(days=WINDOW_AFTER)


def pay_periods(tickets: list[dict]) -> list[str]:
    return sorted({t["ppe"] for t in tickets if t["ppe"]}, reverse=True)


def match_rule(t: dict, rules: list[dict]) -> dict | None:
    title = t["short_description"].lower()
    for r in rules:
        if r.get("pattern") and r["pattern"].lower() in title and (not r.get("source") or r["source"] == t["source"]):
            return {"rule_id": r["rule_id"], "reason": r.get("reason") or "", "link": r.get("link") or "",
                    "pattern": r["pattern"]}
    return None


def _status(open_n: int, old_n: int, p12: int) -> str:
    return "red" if old_n or p12 else "amber" if open_n else "green"


def _sentence(label: str, s: dict, threshold: int) -> str:
    if s["status"] == "green":
        text = f"{label}: nothing open"
        if s["total"]:
            text += f" ({s['total'] - s['open'] - s['noise_open']} resolved)"
    elif s["status"] == "amber":
        text = f"{label}: {s['open']} open, all under {threshold} h"
    else:
        bits = [f"{s['open']} open"]
        if s["old"]:
            bits.append(f"{s['old']} older than {threshold} h")
        if s["p12"]:
            bits.append(f"{s['p12']} priority 1-2")
        text = f"{label}: {', '.join(bits)}: needs attention"
    if s["noise_open"]:
        text += f". {s['noise_open']} known false alarm{'s' if s['noise_open'] != 1 else ''} not counted"
    return text + "."


def build_board(rows: list[dict], ppe: date | None, now: datetime, threshold: int = DEFAULT_THRESHOLD,
                rules: list[dict] | None = None) -> dict:
    """Pure: incidents -> readiness, exception groups and flags for one pay period (None = newest found)."""
    tickets = [read_ticket(r, now) for r in rows]
    periods = pay_periods(tickets)
    if ppe is None:
        ppe = date.fromisoformat(periods[0]) if periods else upcoming_friday(now.date())
    mine = [t for t in tickets if in_period(t, ppe)]
    for t in mine:
        t["noise"] = match_rule(t, rules or [])
        t["stuck"] = t["open"] and ((t["age_h"] or 0) > threshold or (t["idle_h"] or 0) > IDLE_H)
    pairs = Counter((t["key"], t["interface"]) for t in mine if t["source"] != "people")
    for t in mine:
        t["duplicate"] = t["source"] != "people" and pairs[(t["key"], t["interface"])] > 1

    groups: dict[str, list[dict]] = defaultdict(list)
    for t in mine:
        groups[t["key"]].append(t)
    out_groups = []
    for key, ts in groups.items():
        ts.sort(key=lambda t: (not t["open"], -(t["age_h"] or 0)))
        open_ts = [t for t in ts if t["open"]]
        latest = max(ts, key=lambda t: t["opened_at"] or "")
        variants = len({t["message"] for t in ts})
        # one title for the group: merged variants ('Wage Type 8', 'Wage Type 185') show as 'Wage Type #'
        title = latest["message"] if variants == 1 else re.sub(r"\d+", "#", latest["message"])
        noise = all(t["noise"] for t in ts)
        dup_extra = sum(n - 1 for (k, _), n in pairs.items() if k == key and n > 1)
        out_groups.append({
            "id": hashlib.sha1(key.encode()).hexdigest()[:12], "key": key, "source": ts[0]["source"],
            "source_label": SOURCES[ts[0]["source"]], "message": title, "variants": variants,
            "count": len(ts), "open": len(open_ts), "stuck": sum(t["stuck"] for t in ts),
            "duplicates": dup_extra, "noise": noise,
            "noise_reason": ts[0]["noise"]["reason"] if noise else "",
            "noise_link": ts[0]["noise"]["link"] if noise else "",
            "oldest_open_h": max((t["age_h"] or 0 for t in open_ts), default=None),
            "wins": sum(t["wins"] for t in ts), "interfaces": sorted({t["interface"] for t in ts if t["interface"]}),
            "top_priority": min((t["priority_code"] for t in open_ts if t["priority_code"]), default=None),
            "fixed_now": [{"number": t["number"], "note": t["close_note"]} for t in ts if t["close_note"]][:2],
            "tickets": ts,
        })
    out_groups.sort(key=lambda g: (g["noise"], -g["open"], -g["stuck"], -g["count"], g["message"]))

    readiness = []
    for src, label in SOURCES.items():
        ts = [t for t in mine if t["source"] == src]
        if src not in MAIN_SOURCES and not ts:
            continue
        counted = [t for t in ts if t["open"] and not t["noise"]]
        s = {"source": src, "label": label, "total": len(ts), "open": len(counted),
             "old": sum((t["age_h"] or 0) > threshold for t in counted),
             "p12": sum(t["priority_code"] in (1, 2) for t in counted),
             "noise_open": sum(1 for t in ts if t["open"] and t["noise"])}
        s["status"] = _status(s["open"], s["old"], s["p12"])
        s["sentence"] = _sentence(label, s, threshold)
        readiness.append(s)

    worst = "red" if any(r["status"] == "red" for r in readiness) else \
        "amber" if any(r["status"] == "amber" for r in readiness) else "green"
    return {
        "ppe": ppe.isoformat(), "pay_periods": sorted(set(periods) | {ppe.isoformat()}, reverse=True),
        "window": {"from": (ppe - timedelta(days=WINDOW_BEFORE)).isoformat(),
                   "to": (ppe + timedelta(days=WINDOW_AFTER)).isoformat()},
        "threshold": threshold, "as_of": now.replace(microsecond=0).isoformat(), "status": worst,
        "readiness": readiness, "groups": out_groups,
        "totals": {"tickets": len(mine), "open": sum(t["open"] for t in mine),
                   "stuck": sum(t["stuck"] for t in mine), "duplicates": sum(g["duplicates"] for g in out_groups),
                   "noise": sum(1 for t in mine if t["noise"]), "groups": len(out_groups),
                   "wins": sum(t["wins"] for t in mine)},
    }


def upcoming_friday(today: date) -> date:
    return today + timedelta(days=(4 - today.weekday()) % 7)


# ── sharing: Teams text and Excel tables ─────────────────────────────────────────────────────────────────────────
_DOT = {"red": "[RED]", "amber": "[AMBER]", "green": "[GREEN]"}


def _short_ppe(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{d.month:02d}/{d.day:02d}"


def summary_text(board: dict, groups: list[str], top: int = 5) -> str:
    """Plain text for a Teams message (no ticket descriptions beyond the error, no WINs, no notes)."""
    as_of = datetime.fromisoformat(board["as_of"]).strftime("%d %b %H:%M UTC")
    lines = [f"Payroll week PPE {_short_ppe(board['ppe'])} ({', '.join(groups)}), as of {as_of}"]
    lines += [f"{_DOT[r['status']]} {r['sentence']}" for r in board["readiness"]]
    open_groups = [g for g in board["groups"] if g["open"] and not g["noise"] and g["source"] != "people"]
    if open_groups:
        lines += ["", "Top open errors:"]
        for g in open_groups[:top]:
            nums = ", ".join(t["number"] for t in g["tickets"] if t["open"])[:120]
            lines.append(f"- {g['message'][:90]}: {g['open']} open ({nums})")
    t = board["totals"]
    lines += ["", f"Tickets: {t['tickets']} | open: {t['open']} | stuck: {t['stuck']} | duplicates: {t['duplicates']}"
                  f" | known false alarms: {t['noise']}", "Sent from Jarvis Payroll Week."]
    return "\n".join(lines)[:3800]


def _cell(v) -> str:
    return re.sub(r"\s+", " ", str("" if v is None else v)).replace("|", "/").strip()


def export_markdown(board: dict) -> str:
    """Three tables (Readiness, Errors, Tickets) for excel_export.build_workbook."""
    thr = board["threshold"]
    out = ["## Readiness", "| Source | Status | Open | Older than threshold | Priority 1-2 | Summary |",
           "|---|---|---|---|---|---|"]
    out += [f"| {_cell(r['label'])} | {r['status']} | {r['open']} | {r['old']} | {r['p12']} | {_cell(r['sentence'])} |"
            for r in board["readiness"]]
    out += ["", "## Errors", "| Source | Error | Tickets | Open | Stuck | Duplicates | Oldest open (h) | WINs | "
            "Interfaces | Known false alarm |", "|---|---|---|---|---|---|---|---|---|---|"]
    out += [f"| {_cell(g['source_label'])} | {_cell(g['message'])} | {g['count']} | {g['open']} | {g['stuck']} | "
            f"{g['duplicates']} | {_cell(g['oldest_open_h'])} | {g['wins']} | {_cell(', '.join(g['interfaces']))} | "
            f"{_cell(g['noise_reason'] if g['noise'] else '')} |" for g in board["groups"]]
    out += ["", "## Tickets", f"| Number | Source | Interface | Error | State | Priority | Opened | Age (h) | "
            f"Assigned to | Stuck (>{thr} h or idle {IDLE_H} h) | Duplicate | Known false alarm | Link |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for g in board["groups"]:
        for t in g["tickets"]:
            out.append(f"| {t['number']} | {_cell(SOURCES[t['source']])} | {_cell(t['interface'])} | "
                       f"{_cell(t['message'])} | {_cell(t['state'])} | {_cell(t['priority'])} | "
                       f"{_cell((t['opened_at'] or '').replace('T', ' ').rstrip('Z')[:16])} | {_cell(t['age_h'])} | "
                       f"{_cell(t['assigned_to'])} | {'yes' if t['stuck'] else ''} | {'yes' if t['duplicate'] else ''}"
                       f" | {_cell(t['noise']['reason'] if t['noise'] else '')} | {_cell(t['url'])} |")
    return "\n".join(out)


# ── reading ServiceNow (associate's token, cached per user) ──────────────────────────────────────────────────────
_GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._&()/'-]{1,99}$")
_cache: dict[str, tuple[float, list[dict], bool]] = {}
_cache_lock = threading.Lock()


class BoardError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def clean_groups(groups: list[str] | None) -> list[str]:
    out = []
    for g in groups or []:
        g = re.sub(r"\s+", " ", str(g or "")).strip()
        if not g:
            continue
        if not _GROUP_NAME_RE.match(g):
            raise BoardError(f"'{g[:40]}' doesn't look like an assignment group name.")
        if g.lower() not in {x.lower() for x in out}:
            out.append(g)
    if len(out) > MAX_GROUPS:
        raise BoardError(f"Pick at most {MAX_GROUPS} teams.")
    return out or list(DEFAULT_GROUPS)


def clean_threshold(value) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_THRESHOLD
    return v if v in THRESHOLDS else DEFAULT_THRESHOLD


def clean_ppe(value: str | None) -> date | None:
    if not value:
        return None
    try:
        d = date.fromisoformat(str(value)[:10])
    except ValueError:
        raise BoardError("Pick a pay period end date like 2026-11-27.") from None
    if not date(2020, 1, 1) <= d <= date.today() + timedelta(days=40):
        raise BoardError("That pay period end date is out of range.")
    return d


def chunks(since: date, until: date, days: int = CHUNK_DAYS) -> list[tuple[date, date]]:
    """[since, until] as consecutive date ranges sharing their edge days (so nothing falls between them whether
    ServiceNow treats the end date as inclusive or not; duplicates are dropped by incident number)."""
    out, start = [], since
    while start < until:
        end = min(start + timedelta(days=days), until)
        out.append((start, end))
        start = end
    return out or [(since, until)]


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="jarvis-board")


def fetch_window(token: str, groups: list[str], since: date, until: date, fresh: bool = False) -> tuple[list[dict], bool]:
    """Incidents opened since..until in the teams, as the associate. Same user + same window reused for 2 minutes."""
    who = hashlib.sha256(token.encode()).hexdigest()[:24]
    key = json.dumps([who, sorted(g.lower() for g in groups), since.isoformat(), until.isoformat()])
    with _cache_lock:
        hit = _cache.get(key)
    if hit and hit[0] > time.time() and not fresh:
        return hit[1], hit[2]

    def one(group: str, start: date, end: date):
        return servicenow.fetch(token, {"assignment_group": group, "opened_date_from": start.isoformat(),
                                        "opened_date_to": end.isoformat()}, FETCH_MAX, keep=("close_notes",))
    futures = [_pool.submit(one, g, a, b) for g in groups for a, b in chunks(since, until)]
    rows, truncated, seen = [], False, set()
    for fut in futures:                      # any failure fails the whole read: a partial board would mislead
        got, cut = fut.result(timeout=120)
        truncated = truncated or cut
        for r in got:
            if r["number"] not in seen:
                seen.add(r["number"])
                rows.append(r)
    with _cache_lock:
        if len(_cache) > 200:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:60]:
                _cache.pop(k, None)
        _cache[key] = (time.time() + CACHE_TTL, rows, truncated)
    return rows, truncated


def load(token: str, groups: list[str], ppe: date | None, threshold: int, rules: list[dict],
         fresh: bool = False, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    today = now.date()
    if ppe is None:                        # find the newest pay period in the recent tickets
        since, until = today - timedelta(days=DISCOVER_DAYS), today + timedelta(days=1)
        rows, truncated = fetch_window(token, groups, since, until, fresh)
        board = build_board(rows, None, now, threshold, rules)
        chosen = date.fromisoformat(board["ppe"])
        covered = chosen - timedelta(days=WINDOW_BEFORE) >= since
        if covered:
            return {**board, "truncated": truncated, "groups_read": groups}
        ppe = chosen
    since = ppe - timedelta(days=WINDOW_BEFORE + 1)
    until = min(ppe + timedelta(days=WINDOW_AFTER + 2), today + timedelta(days=1))
    rows, truncated = fetch_window(token, groups, since, until, fresh)
    return {**build_board(rows, ppe, now, threshold, rules), "truncated": truncated, "groups_read": groups}


# ── "how it was fixed before" (per user, cached a day) ───────────────────────────────────────────────────────────
_fix_cache: dict[str, tuple[float, dict]] = {}


def clean_note(text: str) -> str:
    """Resolution note safe for the AI and the screen: SSN / bank numbers removed, long numbers -> [NUM-n]."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = _SSN_RE.sub("[removed]", t)
    t = _BANK_RE.sub("[removed]", t)
    return redact(t)[0][:300]


def fix_cache_key(token: str, groups: list[str], key: str) -> str:
    who = hashlib.sha256(token.encode()).hexdigest()[:24]
    return json.dumps([who, sorted(g.lower() for g in groups), key])


def cached_fixes(cache_key: str) -> dict | None:
    hit = _fix_cache.get(cache_key)
    return hit[1] if hit and hit[0] > time.time() else None


def remember_fixes(cache_key: str, value: dict) -> None:
    if len(_fix_cache) > 500:
        for k in sorted(_fix_cache, key=lambda k: _fix_cache[k][0])[:150]:
            _fix_cache.pop(k, None)
    _fix_cache[cache_key] = (time.time() + FIX_CACHE_S, value)


def past_examples(token: str, groups: list[str], source: str, message: str, now: datetime | None = None,
                  limit: int = 8) -> dict:
    """Resolved incidents (last FIX_DAYS) with the same normalised error, newest first, notes cleaned."""
    if source not in SOURCES or source == "people":
        raise BoardError("Past fixes are only looked up for alert errors.")
    message = str(message or "").strip()[:300]
    if len(message) < 3:
        raise BoardError("Which error?")
    now = now or datetime.now(timezone.utc)
    key = f"{source}|{normalise_message(message)}"
    phrase = search_phrase(message)
    since = (now - timedelta(days=FIX_DAYS)).date().isoformat()
    found, seen = [], set()
    for g in groups:
        rows, _ = servicenow.fetch(token, {"assignment_group": g, "description_contains": phrase,
                                           "opened_date_from": since}, 200, keep=("close_notes",))
        for r in rows:
            if r["number"] in seen:
                continue
            seen.add(r["number"])
            t = read_ticket(r, now)
            if t["key"] == key and not t["open"] and t["close_note"]:
                found.append({"number": t["number"], "url": t["url"], "resolved_at": r.get("resolved_at") or r.get("closed_at"),
                              "note": clean_note(r.get("close_notes"))})
    found.sort(key=lambda x: x["resolved_at"] or "", reverse=True)
    return {"key": key, "phrase": phrase, "count": len(found), "examples": found[:limit], "days": FIX_DAYS}


def fixes_prompt(message: str, examples: list[dict]) -> tuple[str, str]:
    system = ("You help a US payroll tech support team. Summarise how a recurring payroll alert was fixed in the past, "
              "from ServiceNow resolution notes. Plain English, practical steps, no ticket numbers, no names, no "
              "placeholders like [NUM-1].")
    notes = "\n".join(f"- {e['note']}" for e in examples)
    prompt = (f'Alert: "{message[:200]}"\n\nResolution notes from past incidents with this alert:\n{notes}\n\n'
              'Reply as JSON: {"summary": "<1-2 short sentences: the usual fix; if notes differ, the most common fix '
              'first, then the alternative>"}')
    return system, prompt


async def summarise_fixes(request, message: str, examples: list[dict], complete_json) -> str:
    if not examples:
        return ""
    system, prompt = fixes_prompt(message, examples)
    try:
        out = await complete_json(request, prompt, system, 400)
    except Exception as e:
        log.info("past-fix summary failed: %s", str(e)[:200])
        return ""
    text = str((out or {}).get("summary") or "") if isinstance(out, dict) else ""
    return re.sub(r"\s*\[(?:WIN|NUM)-\d+\]", "", text).strip()[:400]


# ── known false alarm ("noise") rules, shared by everyone with the board ─────────────────────────────────────────
T_NOISE = f"{_PREFIX}jarvis_payroll_noise_rules"
MAX_RULES = 200
RULES_SNAPSHOT_S = 60
_NOISE_SCHEMA = [
    {"name": "rule_id", "type": "TEXT", "unique": True, "nullable": False},
    {"name": "pattern", "type": "TEXT", "nullable": False},       # case-insensitive text in the ticket title
    {"name": "source", "type": "TEXT", "nullable": True},         # optional: only for this source
    {"name": "reason", "type": "TEXT", "nullable": False},
    {"name": "link", "type": "TEXT", "nullable": True},           # Jira key or https link explaining it
    {"name": "added_by", "type": "TEXT", "nullable": True},
    {"name": "added_at", "type": "TEXT", "nullable": True},
]
_rules_lock = threading.Lock()
_rules_snap: dict = {"rows": None, "at": float("-inf")}
_noise_ready = False


def _noise_db(request):
    global _noise_ready
    db = kb._client(request)
    if not _noise_ready:
        db.ensure_table(T_NOISE, _NOISE_SCHEMA, auto_migrate="add")
        _noise_ready = True
    return db


def list_rules(request, fresh: bool = False) -> list[dict] | None:
    """All rules (cached per pod for a minute). None if they can't be read (the board still works without them)."""
    with _rules_lock:
        rows, at = _rules_snap["rows"], _rules_snap["at"]
    if not fresh and time.monotonic() - at < RULES_SNAPSHOT_S:
        return rows
    try:
        rows = _noise_db(request).query_rows(T_NOISE, limit=MAX_RULES + 50)
    except Exception as e:
        log.warning("noise rules could not be read: %s", str(e)[:200])
        with _rules_lock:
            _rules_snap["at"] = time.monotonic() - RULES_SNAPSHOT_S + 20
            return _rules_snap["rows"]
    rows = sorted(rows, key=lambda r: r.get("added_at") or "")
    with _rules_lock:
        _rules_snap.update(rows=rows, at=time.monotonic())
    return rows


def clean_rule(pattern: str, source: str, reason: str, link: str) -> dict:
    pattern = re.sub(r"\s+", " ", str(pattern or "")).strip()
    reason = re.sub(r"\s+", " ", str(reason or "")).strip()
    link = str(link or "").strip()
    source = str(source or "").strip()
    if not 3 <= len(pattern) <= 120:
        raise BoardError("The text to match must be 3 to 120 characters.")
    if not 3 <= len(reason) <= 200:
        raise BoardError("Say why it's a false alarm (3 to 200 characters).")
    if source and source not in SOURCES:
        raise BoardError("Unknown source.")
    if link and not (_JIRA_KEY_RE.match(link.upper()) or re.match(r"^https://[^\s<>\"']{4,300}$", link)):
        raise BoardError("The link must be a Jira key like SAPPR-27790 or an https:// link.")
    if link and _JIRA_KEY_RE.match(link.upper()):
        link = link.upper()
    _ssn_or_bank = _SSN_RE.search(pattern + " " + reason) or _BANK_RE.search(pattern + " " + reason)
    if _ssn_or_bank or re.search(r"\b\d{9}\b", pattern + " " + reason):
        raise BoardError("Rules can't contain WINs, Social Security or bank numbers.")
    return {"pattern": pattern, "source": source, "reason": reason, "link": link}


def add_rule(request, email: str, pattern: str, source: str, reason: str, link: str) -> dict:
    rule = clean_rule(pattern, source, reason, link)
    current = list_rules(request, fresh=True)
    if current is None:
        raise kb.KBUnavailable("noise rules unavailable")
    if len(current) >= MAX_RULES:
        raise BoardError(f"There are already {MAX_RULES} rules. Remove some first.")
    if any(r.get("pattern", "").lower() == rule["pattern"].lower() and (r.get("source") or "") == rule["source"]
           for r in current):
        raise BoardError("That rule already exists.")
    row = {"rule_id": uuid.uuid4().hex[:16], **rule, "added_by": email,
           "added_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
    db = _noise_db(request)
    kb._db_call(lambda: db.upsert_rows(T_NOISE, [row], ["rule_id"]))
    list_rules(request, fresh=True)
    return row


def remove_rule(request, rule_id: str) -> dict | None:
    if not re.fullmatch(r"[a-f0-9]{16}", str(rule_id or "")):
        raise BoardError("Unknown rule.")
    current = list_rules(request, fresh=True) or []
    found = next((r for r in current if r.get("rule_id") == rule_id), None)
    if not found:
        return None
    db = _noise_db(request)
    kb._db_call(lambda: db.delete_rows(T_NOISE, [{"column": "rule_id", "op": "eq", "value": rule_id}]))
    list_rules(request, fresh=True)
    return found
