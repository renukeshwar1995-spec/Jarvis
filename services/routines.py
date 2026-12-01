"""On-demand routine runner (option 1: no background scheduler).

A routine is a plain-English instruction such as "Capture all changes implemented in the
last week from emails with change request numbers where primary CI = PH4...".
Running it:
  1. LLM plans a mailbox search (keywords + look-back window) from the description.
  2. Jarvis searches the associate's own mailbox via MS Graph (their token, their data).
  3. LLM executes the instruction over the matching emails and returns markdown.

Runs only when the associate clicks "Run now", under their own sign-in, so it works for
every associate. Nothing runs in the background.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

from services import agent, excel_export, llm, m365

log = logging.getLogger("jarvis.routines")

MAX_EMAILS = 30          # emails handed to the LLM per run
BODY_CHARS = 2500        # per-email body budget
_DAYS = {d: i for i, d in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"])}


# ── schedule parsing (for the "due" reminder only) ───────────────────────

def parse_schedule(text: str | None) -> dict | None:
    """'Wednesdays 10:45' / 'Mon, Thu 9am' / 'weekdays 8:30' / 'daily 17:00' -> {'days': {0..6}, 'h': 10, 'm': 45}."""
    if not text:
        return None
    t = text.lower()
    tm = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    if not tm:
        return None
    h, m = int(tm.group(1)), int(tm.group(2) or 0)
    if tm.group(3) == "pm" and h < 12:
        h += 12
    if tm.group(3) == "am" and h == 12:
        h = 0
    if h > 23 or m > 59:
        return None
    if re.search(r"\b(daily|every ?day)\b", t):
        days = set(range(7))
    elif re.search(r"\bweekdays?\b", t):
        days = set(range(5))
    elif re.search(r"\bweekends?\b", t):
        days = {5, 6}
    else:
        days = {i for k, i in _DAYS.items() if re.search(rf"\b{k}", t)}
    return {"days": days, "h": h, "m": m} if days else None


def _local_naive(ts, tz_min: int) -> datetime | None:
    """A stored UTC timestamp as naive local time (comparable with the schedule slots), or None."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    dt = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc) + timedelta(minutes=tz_min)
    return dt.replace(tzinfo=None)


def due_status(routine: dict, tz_min: int) -> dict:
    """Is this routine's most recent scheduled slot (in the associate's local time) unrun and not dismissed?"""
    sch = parse_schedule(routine.get("schedule"))
    if not sch:
        return {"schedulable": False, "due": False}
    now_local = datetime.now(timezone.utc) + timedelta(minutes=tz_min)
    last_slot = None
    for back in range(0, 8):  # most recent slot within the past week
        d = now_local - timedelta(days=back)
        slot = d.replace(hour=sch["h"], minute=sch["m"], second=0, microsecond=0)
        if d.weekday() in sch["days"] and slot <= now_local:
            last_slot = slot
            break
    nxt = None
    for fwd in range(0, 8):
        d = now_local + timedelta(days=fwd)
        slot = d.replace(hour=sch["h"], minute=sch["m"], second=0, microsecond=0)
        if d.weekday() in sch["days"] and slot > now_local:
            nxt = slot
            break
    # handled = run, or the reminder closed with the x, at or after that slot; the next slot reminds again
    handled = [t for t in (_local_naive(routine.get("last_run_at"), tz_min),
                           _local_naive(routine.get("dismissed_at"), tz_min)) if t]
    # due if a slot has passed in the last 24h and it hasn't been run (or dismissed) since that slot
    due = bool(last_slot and (now_local - last_slot) <= timedelta(hours=24)
               and not any(t >= last_slot.replace(tzinfo=None) for t in handled))
    return {"schedulable": True, "due": due and bool(routine.get("enabled", True)),
            "slot": last_slot.strftime("%a %d %b, %I:%M %p") if last_slot else None,
            "next": nxt.strftime("%a %d %b, %I:%M %p") if nxt else None}


# ── mailbox search ───────────────────────────────────────────────────────

class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3"):
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    p = _Text()
    try:
        p.feed(html or "")
    except Exception:
        return re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"[ \t\xa0]+", " ", re.sub(r"\n\s*\n+", "\n", "".join(p.out))).strip()


def _search(request, keywords: list[str], days: int) -> list[dict]:
    """Search the associate's whole mailbox; filter to the look-back window client-side
    ($search can't be combined with $filter/$orderby on messages)."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    seen, found = set(), []
    for kw in keywords[:4]:
        kw = kw.replace('"', "").strip()
        if not kw:
            continue
        data = m365._get(request, "me/messages", {
            "$search": f'"{kw}"', "$top": "40",
            "$select": "id,subject,from,receivedDateTime,body,webLink",
        }, headers={"Prefer": 'outlook.body-content-type="html"'})
        for msg in data.get("value", []):
            if msg["id"] in seen:
                continue
            try:
                rcv = datetime.fromisoformat(msg["receivedDateTime"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                continue
            if rcv < since:
                continue
            seen.add(msg["id"])
            found.append(msg)
    found.sort(key=lambda x: x["receivedDateTime"], reverse=True)
    return found[:MAX_EMAILS]


async def _plan(request, routine: dict) -> dict:
    plan = await llm.complete_json(request, (
        f"Routine: {routine.get('name')}\nInstruction: {routine.get('description')}\n\n"
        "Plan an Outlook mailbox search that finds the emails this instruction needs. "
        'Return JSON: {"keywords": [1-4 short search terms, most specific first, e.g. "CHG", "PH4", "change request"], '
        '"days": integer look-back window (default 7)}'),
        "You plan Microsoft Graph mailbox searches. Keywords are matched against subject and body.")
    if not isinstance(plan, dict):
        plan = {}
    kws = [str(k) for k in (plan.get("keywords") or []) if str(k).strip()][:4] or [routine.get("name", "")]
    try:
        days = max(1, min(60, int(plan.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7
    return {"keywords": kws, "days": days}


async def run_routine(request, profile, routine: dict, tz_min: int, connected: bool) -> dict:
    if not connected:
        return {"ok": False, "needs_microsoft": True,
                "message": "Reconnect Microsoft 365 so I can read your mailbox for this routine."}
    plan = await _plan(request, routine)
    emails = _search(request, plan["keywords"], plan["days"])
    payload = [{
        "subject": e.get("subject"),
        "from": ((e.get("from") or {}).get("emailAddress") or {}).get("name"),
        "received": agent.to_local(e.get("receivedDateTime"), tz_min),
        "body": html_to_text((e.get("body") or {}).get("content", ""))[:BODY_CHARS],
    } for e in emails]
    now_local = (datetime.now(timezone.utc) + timedelta(minutes=tz_min)).strftime("%A %d %B %Y, %I:%M %p")
    prompt = (
        f"Today is {now_local} ({agent.tz_label(tz_min)}).\n"
        f"ROUTINE: {routine.get('name')}\nINSTRUCTION: {routine.get('description')}\n\n"
        f"I searched the associate's mailbox for {plan['keywords']} over the last {plan['days']} days and found "
        f"{len(payload)} email(s):\n{json.dumps(payload, ensure_ascii=False)}\n\n"
        "Carry out the instruction using ONLY these emails. Prefer a markdown table when listing items. "
        + ("The associate wants this as an Excel file: put ALL the data in ONE markdown pipe table with clear "
           "column headers (dates as YYYY-MM-DD HH:MM where known), one row per item, no merged or multi-line cells. "
           "Do not say you can't create files; Jarvis converts your table to Excel and saves it to OneDrive. "
           if excel_export.wants_excel(routine.get("description")) else "")
        + "Deduplicate items that appear in several emails (e.g. the same CHG number). "
        "If a requested field isn't in the emails, write 'not stated'. If nothing matches, say so plainly and "
        "suggest a better search term. End with one line: 'Sources: N emails searched'."
    )
    text = await llm.complete(request, [{"role": "user", "content": prompt}],
                              agent.system_prompt(profile, "home_office", {"source": "routine", "data": {}}, tz_min),
                              temperature=0.2, max_tokens=2500)
    out = {"ok": True, "result": text, "searched": len(payload), "plan": plan, "file": None}
    if excel_export.wants_excel(routine.get("description")):
        out["file"] = export_excel(request, routine, text, tz_min, searched=len(payload), plan=plan)
    return out


def export_excel(request, routine: dict, markdown: str, tz_min: int, searched: int | None = None,
                 plan: dict | None = None) -> dict:
    """Build the workbook in memory and upload it to OneDrive/Jarvis. Returns file info or an error dict."""
    meta = {"Routine instruction": routine.get("description", ""),
            "Generated (local time)": (datetime.now(timezone.utc) + timedelta(minutes=tz_min)).strftime("%Y-%m-%d %H:%M")
                                      + f" {agent.tz_label(tz_min)}"}
    if searched is not None:
        meta["Emails searched"] = searched
    if plan:
        meta["Search terms"] = ", ".join(plan.get("keywords", [])) + f" (last {plan.get('days')} days)"
    data, rows = excel_export.build_workbook(routine.get("name", "Jarvis report"), markdown, meta)
    try:
        info = excel_export.upload_to_onedrive(request, excel_export.file_name(routine.get("name"), tz_min), data)
    except excel_export.OneDriveError as e:  # keep the text result even if the upload fails
        log.warning("OneDrive upload failed: %s", e)
        return {"ok": False, "error": e.user_message}
    except Exception as e:
        log.warning("OneDrive upload failed: %s", e)
        return {"ok": False, "error": "OneDrive didn't accept the file. Please try again."}
    return {"ok": True, "rows": rows, **info}
