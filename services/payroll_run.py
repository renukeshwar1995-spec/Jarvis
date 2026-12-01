"""Overnight payroll run companion (feature ``payroll_run``): a digital checklist for the post-payroll steps.

Why: after live payroll ends, a payroll manager starts, watches and confirms each downstream step overnight and
screenshots completion times for audit, under the Sunday 06:00 (Central) check-printing deadline. Notifications and
alerts are still "to be defined" in the SAP automation requirements (PAYROLL-34052).
See Downloads/jarvis-payroll-features-design.md (C).

Scope (phase 1): people tap Started / Done / Problem per step; Jarvis records who and when, shows live progress, a
projected finish against the deadline, optional Teams updates, and an audit export. It does NOT start or chain SAP
jobs (that's the SAP automation work) and has no automatic job status yet (needs Control-M or an SAP source).

Audit rules: runs and events are INSERT-ONLY. Nothing is updated or deleted: a run's state (open / completed /
cancelled) and each step's state are worked out from its events; a correction is a new event pointing at the one it
voids. Every event keeps the time the person claims ("done at 01:40") AND the time it was recorded.

REMOVING THIS FEATURE (it is self-contained):
  1. delete services/payroll_run.py, services/payroll_run_api.py, static/payroll-run.js, static/payroll-run.css,
     tests/test_payroll_run.py;
  2. delete the two lines marked "payroll_run (removable)" in app.py and the two in static/index.html;
  3. optional: remove "payroll_run" from services/feature_access.py FEATURES, and drop the three tables
     (<prefix>jarvis_payroll_runs / _run_events / _run_templates). They are kept by default because they are audit
     records; how long to keep them is for payroll and audit to decide.
The generic "jarvis:view" event in static/app.js is shared by any optional screen and can stay.
"""
from __future__ import annotations

import json
import logging
import re
import statistics
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

from services import knowledge_base as kb
from services.memory import _PREFIX

log = logging.getLogger("jarvis.payroll_run")

T_TEMPLATES = f"{_PREFIX}jarvis_payroll_run_templates"
T_RUNS = f"{_PREFIX}jarvis_payroll_runs"
T_EVENTS = f"{_PREFIX}jarvis_payroll_run_events"

STEP_EVENTS = ("started", "done", "problem")
NOTE_EVENTS = ("note",)
RUN_END_EVENTS = ("run_completed", "run_cancelled")
TEAMS_EVENTS = ("teams_on", "teams_off", "teams_sent")
ALL_EVENTS = STEP_EVENTS + NOTE_EVENTS + RUN_END_EVENTS + TEAMS_EVENTS + ("correction",)
MAX_TEAMS_RECIPIENTS = 3
HISTORY_RUNS = 5                  # expected step times = median of the last 5 completed runs (when there are 2+)
FUTURE_SLACK = timedelta(minutes=5)
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Steps from PAYROLL-34052 (Payroll Control Center PRD). The expected minutes are ESTIMATES: the PRD gives none.
# Edit them under Templates; once two runs are completed, Jarvis uses the median of the real durations instead.
_STEPS = [
    {"id": "live_payroll", "label": "Live payroll complete and released",
     "help": "Wage type totals and pay-period comparisons validated; live payroll ended and released.", "minutes": 15},
    {"id": "reports_1", "label": "US reports part 1", "help": "", "minutes": 45},
    {"id": "central_person", "label": "Central person (ZPY_CENTRALPERSON_US)", "help": "", "minutes": 30},
    {"id": "pre_dme", "label": "Pre-bank file (Pre-DME)", "help": "", "minutes": 30},
    {"id": "balancing", "label": "Balancing check", "help": "ACH + check totals = net pay.", "minutes": 20},
    {"id": "dme", "label": "Bank files (DME)", "help": "Check and ACH files created.", "minutes": 30},
    {"id": "reports_2", "label": "US reports part 2", "help": "", "minutes": 45},
    {"id": "jpm_confirm", "label": "Files confirmed at JPMorgan", "help": "", "minutes": 30},
]
DEFAULT_TEMPLATES = {
    "us_weekly": {"template_id": "us_weekly", "name": "US weekly payroll", "steps": _STEPS,
                  "deadline_weekday": 6, "deadline_time": "06:00"},
    "us_biweekly": {"template_id": "us_biweekly", "name": "US biweekly payroll", "steps": _STEPS,
                    "deadline_weekday": 6, "deadline_time": "06:00"},
}


class RunError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


# ── US Central time (no tz database needed: the pod image and Windows venv don't ship one) ──────────────────────
def _nth_sunday(year: int, month: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def central_offset(utc: datetime) -> timedelta:
    """-5 h (CDT) from the 2nd Sunday of March 02:00 local to the 1st Sunday of November 02:00 local, else -6 h."""
    utc = utc.astimezone(timezone.utc)
    start = datetime.combine(_nth_sunday(utc.year, 3, 2), datetime.min.time(), timezone.utc) + timedelta(hours=8)
    end = datetime.combine(_nth_sunday(utc.year, 11, 1), datetime.min.time(), timezone.utc) + timedelta(hours=7)
    return timedelta(hours=-5) if start <= utc < end else timedelta(hours=-6)


def to_central(utc: datetime) -> datetime:
    """Naive Central wall-clock time."""
    return (utc.astimezone(timezone.utc) + central_offset(utc)).replace(tzinfo=None)


def from_central(local: datetime) -> datetime:
    """Central wall-clock time -> aware UTC (standard time assumed first, then corrected)."""
    guess = local.replace(tzinfo=timezone.utc) + timedelta(hours=6)
    return local.replace(tzinfo=timezone.utc) - central_offset(guess)


def central_label(utc: datetime | None) -> str:
    if not utc:
        return ""
    c = to_central(utc)
    zone = "CDT" if central_offset(utc) == timedelta(hours=-5) else "CST"
    return f"{c.strftime('%a %d %b %H:%M')} {zone}"


def deadline_after(start_utc: datetime, weekday: int = 6, hhmm: str = "06:00") -> datetime:
    """The next <weekday> <hh:mm> Central at or after start_utc."""
    h, m = (int(x) for x in hhmm.split(":"))
    local = to_central(start_utc)
    day = local.date() + timedelta(days=(weekday - local.weekday()) % 7)
    when = from_central(datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m))
    return when if when >= start_utc else from_central(
        datetime.combine(day + timedelta(days=7), datetime.min.time()).replace(hour=h, minute=m))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)


def iso(d: datetime | None) -> str | None:
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z") if d else None


# ── input checks ─────────────────────────────────────────────────────────────────────────────────────────────────
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_TEXT_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|\b\d{9}\b")      # SSN shapes / bare WINs never belong in a run log


def clean_text(value, cap: int, what: str = "Note") -> str:
    v = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(v) > cap:
        raise RunError(f"{what} is too long (at most {cap} characters).")
    if _TEXT_RE.search(v):
        raise RunError(f"{what} can't contain WINs or Social Security numbers.")
    return v


def clean_steps(steps) -> list[dict]:
    if not isinstance(steps, list) or not 1 <= len(steps) <= 25:
        raise RunError("A template needs 1 to 25 steps.")
    out, seen = [], set()
    for i, s in enumerate(steps):
        s = s if isinstance(s, dict) else {}
        label = clean_text(s.get("label"), 80, "Step name")
        if len(label) < 2:
            raise RunError(f"Step {i + 1} needs a name.")
        sid = str(s.get("id") or "").strip().lower() or re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:30]
        sid = sid if _ID_RE.match(sid or "") else f"step_{i + 1}"
        while sid in seen:
            sid = f"{sid[:34]}_{i + 1}"
        seen.add(sid)
        try:
            minutes = int(s.get("minutes"))
        except (TypeError, ValueError):
            raise RunError(f"Step {i + 1}: expected minutes must be a whole number.") from None
        if not 0 <= minutes <= 600:
            raise RunError(f"Step {i + 1}: expected minutes must be between 0 and 600.")
        out.append({"id": sid, "label": label, "help": clean_text(s.get("help"), 200, "Step help"), "minutes": minutes})
    return out


def clean_template(template_id: str, body: dict) -> dict:
    if not _ID_RE.match(str(template_id or "")):
        raise RunError("Unknown template.")
    name = clean_text(body.get("name"), 60, "Template name")
    if len(name) < 3:
        raise RunError("The template needs a name.")
    try:
        weekday = int(body.get("deadline_weekday"))
    except (TypeError, ValueError):
        weekday = -1
    if not 0 <= weekday <= 6:
        raise RunError("Pick the deadline day.")
    hhmm = str(body.get("deadline_time") or "")
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hhmm):
        raise RunError("Deadline time must look like 06:00.")
    return {"template_id": template_id, "name": name, "steps": clean_steps(body.get("steps")),
            "deadline_weekday": weekday, "deadline_time": hhmm}


# ── working out where a run stands (pure) ────────────────────────────────────────────────────────────────────────
def voided_ids(events: list[dict]) -> set[str]:
    return {e.get("corrects_event_id") for e in events if e.get("event") == "correction" and e.get("corrects_event_id")}


def _sorted(events: list[dict]) -> list[dict]:
    return sorted(events, key=lambda e: (e.get("at_utc") or "", e.get("recorded_at") or ""))


def step_times(steps: list[dict], events: list[dict]) -> dict[str, dict]:
    """Per step: state, started/done/problem times from the valid (not corrected) step events."""
    void = voided_ids(events)
    valid = [e for e in _sorted(events) if e.get("event") in STEP_EVENTS and e.get("event_id") not in void]
    out, prev_done = {}, None
    for s in steps:
        mine = [e for e in valid if e.get("step_id") == s["id"]]
        last = mine[-1] if mine else None
        started = next((parse_time(e["at_utc"]) for e in reversed(mine) if e["event"] == "started"), None)
        done = next((parse_time(e["at_utc"]) for e in reversed(mine) if e["event"] == "done"), None)
        problem = next((e for e in reversed(mine) if e["event"] == "problem"), None)
        state = {"started": "running", "done": "done", "problem": "problem"}[last["event"]] if last else "pending"
        began = started or (prev_done if done else None)
        out[s["id"]] = {"state": state, "started_at": started, "done_at": done if state == "done" else None,
                        "began": began, "problem_note": (problem or {}).get("note") if state == "problem" else "",
                        "problem_at": parse_time(problem["at_utc"]) if problem and state == "problem" else None,
                        "minutes": round((done - began).total_seconds() / 60) if state == "done" and done and began else None,
                        "by": (last or {}).get("recorded_by_name") or (last or {}).get("recorded_by") or ""}
        if state == "done" and done:
            prev_done = done
    return out


def learned_minutes(steps: list[dict], history: list[tuple[list[dict], list[dict]]]) -> dict[str, dict]:
    """Expected minutes per step: median of real durations in completed runs (2+ of them), else the template's."""
    out = {}
    for s in steps:
        actual = []
        for h_steps, h_events in history[:HISTORY_RUNS]:
            t = step_times(h_steps, h_events).get(s["id"])
            if t and t["minutes"] is not None and t["minutes"] >= 0:
                actual.append(t["minutes"])
        if len(actual) >= 2:
            out[s["id"]] = {"minutes": round(statistics.median(actual)), "source": f"median of {len(actual)} runs"}
        else:
            out[s["id"]] = {"minutes": s["minutes"], "source": "template estimate"}
    return out


def run_state(run: dict, events: list[dict], now: datetime, expected: dict[str, dict] | None = None) -> dict:
    """Pure: steps, progress, projected finish and RAG status for one run."""
    steps = run["steps"]
    expected = expected or {s["id"]: {"minutes": s["minutes"], "source": "template estimate"} for s in steps}
    void = voided_ids(events)
    times = step_times(steps, events)
    deadline = parse_time(run["deadline_utc"])
    end = next((e for e in reversed(_sorted(events)) if e.get("event") in RUN_END_EVENTS
                and e.get("event_id") not in void), None)
    out_steps, cursor, overrun, problems = [], now, [], []
    all_done = all(times[s["id"]]["state"] == "done" for s in steps)
    for s in steps:
        t, exp = times[s["id"]], expected[s["id"]]["minutes"]
        elapsed = round((now - t["started_at"]).total_seconds() / 60) if t["state"] == "running" and t["started_at"] else None
        late = elapsed is not None and elapsed > exp
        if late:
            overrun.append(s["label"])
        if t["state"] == "problem":
            problems.append(s["label"])
        if not end and t["state"] != "done":
            cursor += timedelta(minutes=max(exp - (elapsed or 0), 0) if t["state"] == "running" else exp)
        out_steps.append({**s, "state": t["state"], "started_at": iso(t["started_at"]), "done_at": iso(t["done_at"]),
                          "began": iso(t["began"]), "actual_minutes": t["minutes"], "elapsed_minutes": elapsed,
                          "expected_minutes": exp, "expected_source": expected[s["id"]]["source"], "overrun": late,
                          "problem_note": t["problem_note"], "problem_at": iso(t["problem_at"]), "by": t["by"],
                          "started_ct": central_label(t["started_at"]), "done_ct": central_label(t["done_at"])})
    last_done = max((times[s["id"]]["done_at"] for s in steps if times[s["id"]]["done_at"]), default=None)
    finish = last_done if all_done else (None if end else cursor)
    if end:
        status = "cancelled" if end["event"] == "run_cancelled" else "completed"
        rag = "grey" if status == "cancelled" else ("red" if last_done and deadline and last_done > deadline else "green")
    else:
        status = "open"
        rag = "red" if problems or (finish and deadline and finish > deadline) else "amber" if overrun else "green"
    current = next((x for x in out_steps if x["state"] != "done"), None)
    done_n = sum(x["state"] == "done" for x in out_steps)
    if status == "open":
        if problems:
            headline = f"Problem at {problems[0]}."
        elif all_done:
            headline = "All steps done. Mark the run complete when you're ready."
        elif finish and deadline and finish > deadline:
            headline = (f"Projected to finish {central_label(finish)}, "
                        f"{_mins((finish - deadline).total_seconds() / 60)} after the deadline.")
        elif overrun:
            headline = f"{overrun[0]} is taking longer than expected."
        else:
            headline = f"On track: projected finish {central_label(finish)}." if finish else "On track."
    elif status == "completed":
        headline = f"Completed {central_label(last_done)}." if last_done else "Marked complete."
    else:
        headline = "Cancelled."
    return {"status": status, "rag": rag, "headline": headline, "steps": out_steps, "done": done_n,
            "total": len(out_steps), "current_step": current["id"] if current and status == "open" else None,
            "projected_finish": iso(finish), "projected_finish_ct": central_label(finish),
            "deadline": iso(deadline), "deadline_ct": central_label(deadline),
            "minutes_to_deadline": round((deadline - now).total_seconds() / 60) if deadline and status == "open" else None,
            "ended_at": end.get("at_utc") if end else None, "ended_by": (end or {}).get("recorded_by_name") or "",
            "end_note": (end or {}).get("note") or ""}


def _mins(m: float) -> str:
    m = int(round(m))
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def teams_state(events: list[dict], email: str) -> dict:
    """Is this person's Teams updating on for the run, and to whom (their latest teams_on / teams_off)."""
    void = voided_ids(events)
    mine = [e for e in _sorted(events) if e.get("event") in ("teams_on", "teams_off") and e.get("event_id") not in void
            and (e.get("recorded_by") or "").lower() == (email or "").lower()]
    if not mine or mine[-1]["event"] == "teams_off":
        return {"on": False, "recipients": []}
    try:
        people = json.loads(mine[-1].get("data") or "{}").get("recipients") or []
    except (TypeError, ValueError):
        people = []
    return {"on": bool(people), "recipients": people}


def teams_message(run: dict, step: dict, event: str, who: str, state: dict, note: str = "") -> str:
    """The fixed Teams update (previewed once per run, then sent for each Done / Problem that person records)."""
    when = central_label(_now())
    verb = {"done": "DONE", "problem": "PROBLEM"}[event]
    lines = [f"Payroll run {run['template_name']}, PPE {run['ppe']}: {step['label']} - {verb} ({when}, recorded by {who})"]
    if note:
        lines.append(f"Note: {note}")
    lines.append(f"Progress {state['done']}/{state['total']}. "
                 + (f"Projected finish {state['projected_finish_ct']}. " if state.get("projected_finish_ct") else "")
                 + f"Deadline {state['deadline_ct']}.")
    lines.append("Sent from Jarvis payroll run.")
    return "\n".join(lines)


def export_markdown(run: dict, state: dict, events: list[dict]) -> str:
    """Steps + full event log (corrections included) for excel_export.build_workbook."""
    cell = lambda v: re.sub(r"\s+", " ", str("" if v is None else v)).replace("|", "/").strip()
    by_id = {e["event_id"]: e for e in events}
    void = voided_ids(events)
    out = ["## Steps", "| # | Step | Started (UTC) | Started (Central) | Done (UTC) | Done (Central) | Minutes | "
           "Expected | State | Last recorded by | Problem note |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    for i, s in enumerate(state["steps"], 1):
        out.append(f"| {i} | {cell(s['label'])} | {cell(s['started_at'])} | {cell(s['started_ct'])} | {cell(s['done_at'])}"
                   f" | {cell(s['done_ct'])} | {cell(s['actual_minutes'])} | {s['expected_minutes']} | {s['state']} | "
                   f"{cell(s['by'])} | {cell(s['problem_note'])} |")
    labels = {s["id"]: s["label"] for s in run["steps"]}
    out += ["", "## Event log", "| Event ID | Step | Event | Time (UTC) | Time (Central) | Recorded at (UTC) | "
            "Recorded by | Note | Corrects event | Voided by a correction |", "|---|---|---|---|---|---|---|---|---|---|"]
    for e in _sorted(events):
        corrects = e.get("corrects_event_id") or ""
        target = by_id.get(corrects)
        out.append(f"| {e['event_id']} | {cell(labels.get(e.get('step_id'), e.get('step_id') or ''))} | {e['event']} | "
                   f"{cell(e.get('at_utc'))} | {cell(central_label(parse_time(e.get('at_utc'))))} | {cell(e.get('recorded_at'))}"
                   f" | {cell(e.get('recorded_by_name') or e.get('recorded_by'))} ({cell(e.get('recorded_by'))}) | "
                   f"{cell(e.get('note'))} | {cell(corrects + (' (' + target['event'] + ')' if target else ''))} | "
                   f"{'yes' if e['event_id'] in void else ''} |")
    return "\n".join(out)


# ── storage (Persistence Manager Postgres; insert-only for runs and events) ──────────────────────────────────────
def _schema(cols: list[str], unique: str) -> list[dict]:
    return [{"name": c, "type": "TEXT", "nullable": c != unique, **({"unique": True} if c == unique else {})} for c in cols]


_SCHEMAS = {
    T_TEMPLATES: _schema(["template_id", "name", "steps", "deadline_weekday", "deadline_time", "updated_by",
                          "updated_at"], "template_id"),
    T_RUNS: _schema(["run_id", "template_id", "template_name", "steps", "ppe", "payroll_area", "deadline_utc",
                     "started_by", "started_by_name", "started_at"], "run_id"),
    T_EVENTS: _schema(["event_id", "run_id", "step_id", "event", "at_utc", "recorded_at", "recorded_by",
                       "recorded_by_name", "source", "note", "corrects_event_id", "data"], "event_id"),
}
_ready: set[str] = set()
_hist_cache: dict[str, tuple[float, list]] = {}
_lock = threading.Lock()


class Store:
    def __init__(self, request):
        self.db = kb._client(request)

    def _t(self, table: str) -> str:
        if table not in _ready:
            self.db.ensure_table(table, _SCHEMAS[table], auto_migrate="add")
            _ready.add(table)
        return table

    def _q(self, table: str, filters: list[dict] | None = None, limit: int = 5000) -> list[dict]:
        return kb._db_call(lambda: self.db.query_rows(self._t(table), filters or [], limit=limit))

    # templates
    def templates(self) -> list[dict]:
        saved = {r["template_id"]: r for r in self._q(T_TEMPLATES, limit=100)}
        out = []
        for tid in list(DEFAULT_TEMPLATES) + [t for t in saved if t not in DEFAULT_TEMPLATES]:
            r = saved.get(tid)
            if r:
                out.append({"template_id": tid, "name": r["name"], "steps": json.loads(r["steps"]),
                            "deadline_weekday": int(r["deadline_weekday"]), "deadline_time": r["deadline_time"],
                            "updated_by": r.get("updated_by"), "updated_at": r.get("updated_at"), "default": False})
            else:
                out.append({**DEFAULT_TEMPLATES[tid], "updated_by": None, "updated_at": None, "default": True})
        return out

    def template(self, template_id: str) -> dict:
        found = next((t for t in self.templates() if t["template_id"] == template_id), None)
        if not found:
            raise RunError("Unknown template.", 404)
        return found

    def save_template(self, tpl: dict, email: str) -> dict:
        row = {"template_id": tpl["template_id"], "name": tpl["name"], "steps": json.dumps(tpl["steps"]),
               "deadline_weekday": str(tpl["deadline_weekday"]), "deadline_time": tpl["deadline_time"],
               "updated_by": email, "updated_at": iso(_now())}
        kb._db_call(lambda: self.db.upsert_rows(self._t(T_TEMPLATES), [row], ["template_id"]))
        return self.template(tpl["template_id"])

    # runs + events (insert only)
    @staticmethod
    def _run(r: dict) -> dict:
        return {**r, "steps": json.loads(r["steps"])}

    def runs(self, limit: int = 500) -> list[dict]:
        rows = [self._run(r) for r in self._q(T_RUNS, limit=limit)]
        return sorted(rows, key=lambda r: r.get("started_at") or "", reverse=True)

    def run(self, run_id: str) -> dict:
        if not re.fullmatch(r"[a-f0-9]{16}", str(run_id or "")):
            raise RunError("Unknown run.", 404)
        rows = self._q(T_RUNS, [{"column": "run_id", "op": "eq", "value": run_id}], limit=1)
        if not rows:
            raise RunError("That run doesn't exist.", 404)
        return self._run(rows[0])

    def events(self, run_id: str) -> list[dict]:
        return self._q(T_EVENTS, [{"column": "run_id", "op": "eq", "value": run_id}])

    def end_events(self) -> list[dict]:
        out = []
        for kind in RUN_END_EVENTS + ("correction",):
            out += self._q(T_EVENTS, [{"column": "event", "op": "eq", "value": kind}])
        return out

    def insert_run(self, row: dict) -> None:
        kb._db_call(lambda: self.db.insert_rows(self._t(T_RUNS), [row]))

    def add_event(self, row: dict) -> dict:
        kb._db_call(lambda: self.db.insert_rows(self._t(T_EVENTS), [row]))
        return row

    def history(self, template_id: str, exclude: str) -> list[tuple[list[dict], list[dict]]]:
        """(steps, events) of the last completed runs of a template, newest first (cached 10 min per pod)."""
        with _lock:
            hit = _hist_cache.get(template_id)
        if hit and hit[0] > time.time():
            return [(s, e) for s, e, rid in hit[1] if rid != exclude][:HISTORY_RUNS]
        ends = self.end_events()
        void = voided_ids(ends)
        completed = {e["run_id"] for e in ends if e["event"] == "run_completed" and e["event_id"] not in void}
        runs = [r for r in self.runs() if r["template_id"] == template_id and r["run_id"] in completed][:HISTORY_RUNS + 1]
        hist = [(r["steps"], self.events(r["run_id"]), r["run_id"]) for r in runs]
        with _lock:
            _hist_cache[template_id] = (time.time() + 600, hist)
        return [(s, e) for s, e, rid in hist if rid != exclude][:HISTORY_RUNS]


def forget_history(template_id: str) -> None:
    with _lock:
        _hist_cache.pop(template_id, None)


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def event_row(run_id: str, event: str, who: dict, *, step_id: str = "", at: datetime | None = None, note: str = "",
              corrects: str = "", data: dict | None = None, source: str = "manual") -> dict:
    now = _now()
    return {"event_id": new_id(), "run_id": run_id, "step_id": step_id, "event": event, "at_utc": iso(at or now),
            "recorded_at": iso(now), "recorded_by": who["email"], "recorded_by_name": who.get("name") or "",
            "source": source, "note": note, "corrects_event_id": corrects,
            "data": json.dumps(data) if data else ""}


def check_claimed_time(value, run: dict) -> datetime | None:
    """An optional 'it actually happened at' time: not in the future, not long before the run started."""
    if not value:
        return None
    at = parse_time(value)
    if not at:
        raise RunError("That time isn't valid.")
    if at > _now() + FUTURE_SLACK:
        raise RunError("That time is in the future.")
    started = parse_time(run["started_at"])
    if started and at < started - timedelta(hours=24):
        raise RunError("That time is more than a day before the run was started.")
    return at


def summary(run: dict, state: dict) -> dict:
    return {"run_id": run["run_id"], "template_id": run["template_id"], "template_name": run["template_name"],
            "ppe": run["ppe"], "payroll_area": run.get("payroll_area") or "", "started_by": run.get("started_by_name")
            or run.get("started_by"), "started_at": run["started_at"], "status": state["status"], "rag": state["rag"],
            "headline": state["headline"], "done": state["done"], "total": state["total"],
            "deadline_ct": state["deadline_ct"]}
