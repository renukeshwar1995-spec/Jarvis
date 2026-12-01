"""Personal dashboards: each associate builds, edits and keeps their own (Persistence Manager / Postgres).

Two kinds share this storage and the Dashboards screen: ServiceNow incident dashboards (this module) and Jira issue
dashboards (services/jira_dashboards.py, spec "kind": "jira"). ``clean_spec`` sends each kind to its own rules.

A dashboard is a saved *spec*, never saved incident data: every time it's opened, each widget re-runs its query with
the configured ServiceNow token (``services.servicenow.run_query``). So a shared link never leaks incidents: someone
opening it sees only what ServiceNow lets *them* see. Only the owner can change or delete a dashboard.

Spec (validated by ``clean_spec`` on every save, whatever wrote it: the UI editor, the AI builder or chat):
    {"name": str, "description": str, "refresh_minutes": 0 | 5 | 10 | 15 | 30 | 60,
     "widgets": [{"id": str, "title": str, "type": "kpi|bar|pie|line|table", "group_by": str | None,
                  "width": 1 | 2 (2 = full row), "query": {see servicenow.clean_query},
                  table only: "page_size": 5-100, "sort": servicenow.SORTS key, "columns": [TABLE_COLUMNS keys],
                  bar/pie only: "top": 3-30 (biggest groups shown, the rest become "Other")}]}
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone

from common.db import PersistenceDBClient
from services import servicenow as snow

log = logging.getLogger("jarvis.snow_dashboards")

_PREFIX = "local_" if os.getenv("LOCAL_DEV", "").lower() in ("1", "true", "yes") else ""
T_DASH = f"{_PREFIX}jarvis_snow_dashboards"
_SCHEMA = [
    {"name": "dashboard_id", "type": "TEXT", "unique": True, "nullable": False},
    {"name": "user_id", "type": "TEXT", "nullable": False},
    {"name": "name", "type": "TEXT", "nullable": False},
    {"name": "spec", "type": "TEXT", "nullable": False},
    {"name": "created_at", "type": "DATETIME", "nullable": False},
    {"name": "updated_at", "type": "TEXT", "nullable": False},
]
_ready = False
_lock = threading.Lock()

TYPES = ("kpi", "bar", "pie", "line", "table")
MAX_WIDGETS = 12
MAX_DASHBOARDS = 30
REFRESH_OPTIONS = (0, 5, 10, 15, 30, 60)
DEFAULT_PAGE_SIZE = 25


class DashboardError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ── validation ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _int(value, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return default


def clean_widget(w: dict) -> dict:
    if not isinstance(w, dict):
        raise DashboardError("Each widget must be an object.")
    kind = w.get("type") if w.get("type") in TYPES else "bar"
    group_by = w.get("group_by") if w.get("group_by") in snow.GROUP_BY else None
    if kind in ("kpi", "table"):
        group_by = None
    elif kind == "line":
        group_by = group_by if group_by in snow.TIME_GROUPS else "opened_week"
    elif kind == "pie":
        group_by = group_by if group_by and group_by not in snow.TIME_GROUPS else "state"
    else:
        group_by = group_by or "priority"
    try:
        query = snow.clean_query(w.get("query"))
    except snow.SnowError as e:
        raise DashboardError(f"Widget \"{str(w.get('title') or kind)[:40]}\": {e.message}") from None
    wid = str(w.get("id") or "")
    out = {"id": wid if re.fullmatch(r"[a-z0-9]{6,32}", wid) else uuid.uuid4().hex[:10],
           "title": (str(w.get("title") or "").strip() or snow.GROUP_BY.get(group_by or "", "Incidents"))[:80],
           "type": kind, "group_by": group_by,
           "width": 2 if w.get("width") == 2 or (kind == "table" and w.get("width") != 1) else 1,
           "query": query}
    if kind == "table":
        out["page_size"] = _int(w.get("page_size"), DEFAULT_PAGE_SIZE, 5, 100)
        out["sort"] = w.get("sort") if w.get("sort") in snow.SORTS else "priority"
        cols = []
        for c in w.get("columns") or []:
            if c in snow.TABLE_COLUMNS and c not in cols:
                cols.append(c)
        out["columns"] = (["number"] + [c for c in cols if c != "number"]) if cols else list(snow.DEFAULT_COLUMNS)
    if kind in ("bar", "pie"):
        out["top"] = _int(w.get("top"), 12, 3, 30)
    return out


def clean_spec(spec: dict) -> dict:
    if isinstance(spec, dict) and spec.get("kind") == "jira":
        from services import jira_dashboards          # late import: jira_dashboards builds on this module
        return jira_dashboards.clean_spec(spec)
    if not isinstance(spec, dict):
        raise DashboardError("That dashboard isn't in a format Jarvis understands.")
    widgets = [clean_widget(w) for w in (spec.get("widgets") or [])[:MAX_WIDGETS]]
    if not widgets:
        raise DashboardError("Add at least one widget.")
    seen, unique = set(), []
    for w in widgets:                      # ids must be unique for reorder/edit in the UI
        while w["id"] in seen:
            w["id"] = uuid.uuid4().hex[:10]
        seen.add(w["id"])
        unique.append(w)
    return {"name": (str(spec.get("name") or "").strip() or "My incidents")[:80],
            "description": str(spec.get("description") or "").strip()[:300],
            "refresh_minutes": spec.get("refresh_minutes") if spec.get("refresh_minutes") in REFRESH_OPTIONS else 0,
            "widgets": unique}


# ── what changed (computed, never taken from the AI's word) ────────────────────────────────────────────────────────────────────

def _query_text(q: dict) -> str:
    bits = [snow.SCOPES.get(q.get("scope"), "")]
    if q.get("groups"):
        bits = [", ".join(q["groups"])]
    if q.get("person"):
        bits = [f"assigned to {q['person']}"]
    if "active" in q:
        bits.append("open" if q["active"] else "closed/resolved")
    if q.get("priorities"):
        bits.append("P" + ",P".join(str(p) for p in q["priorities"]))
    if q.get("states"):
        bits.append("/".join(q["states"]))
    if q.get("opened_within_days"):
        bits.append(f"last {q['opened_within_days']} days")
    for k in ("category", "application", "text"):
        if q.get(k):
            bits.append(str(q[k]))
    return " | ".join(b for b in bits if b)


def describe_changes(old: dict, new: dict, vocab: dict | None = None) -> list[str]:
    """Plain-English list of what differs between two CLEANED specs (shown after "Apply"). ``vocab`` supplies the
    labels of another dashboard kind (Jira); default is ServiceNow's."""
    v = vocab or {"group_by": snow.GROUP_BY, "sorts": snow.SORTS, "columns": snow.TABLE_COLUMNS, "query_text": _query_text}
    out = []
    if old.get("name") != new.get("name"):
        out.append(f"Renamed the dashboard to \"{new['name']}\"")
    if old.get("description") != new.get("description"):
        out.append("Changed the description")
    if old.get("refresh_minutes", 0) != new.get("refresh_minutes", 0):
        mins = new.get("refresh_minutes", 0)
        out.append(f"Auto-refresh every {mins} minutes" if mins else "Turned auto-refresh off")
    before = {w["id"]: w for w in old.get("widgets", [])}
    after = {w["id"]: w for w in new.get("widgets", [])}
    for wid, w in after.items():
        if wid not in before:
            out.append(f"Added \"{w['title']}\" ({w['type']})")
    for wid, w in before.items():
        if wid not in after:
            out.append(f"Removed \"{w['title']}\"")
    labels = {"page_size": "rows per page", "sort": "sort order", "top": "groups shown", "group_by": "grouped by",
              "type": "shown as", "width": "width"}
    for wid, w in after.items():
        prev = before.get(wid)
        if not prev:
            continue
        name = f"\"{w['title']}\""
        if prev["title"] != w["title"]:
            out.append(f"Renamed \"{prev['title']}\" to {name}")
        for key, label in labels.items():
            if prev.get(key) != w.get(key) and w.get(key) is not None:
                val = {"width": {1: "normal", 2: "full row"}.get(w[key]), "sort": v["sorts"].get(w[key]),
                       "group_by": v["group_by"].get(w[key])}.get(key) or w[key]
                out.append(f"{name}: {label} {val}")
        if prev.get("columns") != w.get("columns") and w.get("columns"):
            out.append(f"{name}: columns " + ", ".join(v["columns"][c] for c in w["columns"]))
        if prev["query"] != w["query"]:
            out.append(f"{name}: now shows {v['query_text'](w['query'])}")
    common = [wid for wid in after if wid in before]
    if common != [wid for wid in before if wid in after]:
        out.append("Changed the widget order")
    return out


# ── storage (every query is scoped to the owner, except read-by-id for shared links) ────────────────────────────────

class Dashboards:
    def __init__(self, request, user_id: str):
        self.user_id = user_id
        self.db = PersistenceDBClient()._set_auth_token(request)
        global _ready
        if not _ready:
            with _lock:
                if not _ready:
                    self.db.ensure_table(T_DASH, _SCHEMA, auto_migrate="add")
                    _ready = True

    def _mine(self) -> list[dict]:
        return [{"column": "user_id", "op": "eq", "value": self.user_id}]

    def list(self) -> list[dict]:
        rows = self.db.query_rows(T_DASH, self._mine(), limit=MAX_DASHBOARDS * 2)
        out = []
        for r in rows:
            try:
                spec = json.loads(r.get("spec") or "{}")
            except ValueError:
                spec = {}
            out.append({"dashboard_id": r["dashboard_id"], "name": r.get("name") or "Dashboard",
                        "kind": "jira" if spec.get("kind") == "jira" else "snow",
                        "description": spec.get("description", ""), "widgets": len(spec.get("widgets") or []),
                        "updated_at": r.get("updated_at")})
        return sorted(out, key=lambda d: str(d.get("updated_at") or ""), reverse=True)

    def get(self, dashboard_id: str) -> dict | None:
        """Any associate may open a dashboard by id (shared link): the spec holds no incident data."""
        if not re.fullmatch(r"[a-f0-9]{32}", dashboard_id or ""):
            return None
        rows = self.db.query_rows(T_DASH, [{"column": "dashboard_id", "op": "eq", "value": dashboard_id}], limit=1)
        if not rows:
            return None
        r = rows[0]
        try:
            spec = json.loads(r.get("spec") or "{}")
        except ValueError:
            spec = {"name": r.get("name"), "widgets": []}
        try:
            spec = clean_spec(spec)      # dashboards saved before a setting existed get its default
        except DashboardError:
            pass
        return {"dashboard_id": r["dashboard_id"], "spec": spec, "owner": r.get("user_id") == self.user_id,
                "owner_id": r.get("user_id"), "updated_at": r.get("updated_at")}

    def save(self, spec: dict, dashboard_id: str | None = None) -> dict:
        spec = clean_spec(spec)
        now = _now()
        if dashboard_id:
            current = self.get(dashboard_id)
            if not current:
                raise DashboardError("That dashboard no longer exists.", 404)
            if not current["owner"]:
                raise DashboardError("Only the person who created this dashboard can change it. "
                                     "Use \"Save a copy\" to make your own.", 403)
            self.db.update_rows(T_DASH, [{"dashboard_id": dashboard_id, "user_id": self.user_id,
                                          "name": spec["name"], "spec": json.dumps(spec), "updated_at": now}],
                                ["dashboard_id", "user_id"])
        else:
            if len(self.db.query_rows(T_DASH, self._mine(), limit=MAX_DASHBOARDS + 1)) >= MAX_DASHBOARDS:
                raise DashboardError(f"You can keep up to {MAX_DASHBOARDS} dashboards. Delete one first.", 409)
            dashboard_id = uuid.uuid4().hex
            self.db.insert_rows(T_DASH, [{"dashboard_id": dashboard_id, "user_id": self.user_id, "name": spec["name"],
                                          "spec": json.dumps(spec), "created_at": now, "updated_at": now}])
        return {"dashboard_id": dashboard_id, "spec": spec, "owner": True, "updated_at": now}

    def delete(self, dashboard_id: str) -> int:
        return self.db.delete_rows(T_DASH, self._mine() + [{"column": "dashboard_id", "op": "eq",
                                                            "value": dashboard_id}])


# ── AI builder: plain-English request -> spec ───────────────────────────────────────────────────────────────────────

BUILDER_SYSTEM = """You design and edit ServiceNow incident dashboards for one associate inside Jarvis.
Return ONLY JSON: {"spec": <dashboard spec>, "note": "" or one or two plain sentences (see below)}

<dashboard spec>:
{"name": short title, "description": one sentence, "refresh_minutes": 0|5|10|15|30|60 (auto-refresh while open),
 "widgets": [{"id": keep existing ids, "title": str, "type": "kpi"|"bar"|"pie"|"line"|"table",
              "group_by": str|null, "width": 1 (normal) | 2 (full row), "query": {...},
              table only: "page_size": 5..100 (rows per page, default 25),
                          "sort": "priority"|"newest"|"oldest"|"updated"|"state"|"assignee",
                          "columns": any of ["number","summary","priority","state","assignee","group","category",
                                             "opened","updated"],
              bar/pie only: "top": 3..30 (biggest groups shown; the rest are combined as "Other")}]}

query fields (all optional except scope):
- "scope": "assigned_to_me" | "raised_by_me" | "my_reports" (their direct reports) | "group" (a team / assignment
  group: also set "groups": [exact group names]) | "person" (also set "person": user id like "a0b12cd")
- "active": true = open incidents only (New, Assigned, Work in Progress, Pending, On Hold), false = resolved/closed/canceled only; omit for both
- "states": any of ["New","Assigned","Work in Progress","Pending","On Hold","Resolved","Closed","Canceled"]
- "priorities": list of 1..5 (1 Critical, 2 High, 3 Moderate, 4 Low, 5 Very Low). "P1-P3" -> [1,2,3]
- "opened_within_days": int (e.g. last week -> 7, last month -> 30, this quarter -> 90)
- "category": ServiceNow category value, e.g. "application", "database", "network"
- "text": words that must appear in the description
- "application": affected application name
- "max_rows": how many incidents to load, 1..500 (default 300)
group_by (bar/pie/line only): "state" | "priority" | "assigned_to" | "group" | "category" | "opened_day" |
  "opened_week" | "opened_month" | "age" (age buckets of OPEN incidents). line charts need opened_day/week/month.
types: kpi = one big count; bar/pie = counts per group_by; line = trend over time; table = list of incidents.

What Jarvis already does on its own (no setting needed): every table has Previous/Next page buttons, a
rows-per-page picker and click-to-sort column headers; every incident number links to ServiceNow; there is a
refresh button. So "show the next set", "add paging", "see all of them", "more rows" -> keep the table, raise its
page_size (50 or 100) and, if fewer incidents load than exist, raise query.max_rows; and use note to tell them
the table has Previous / Next buttons under it.

Rules:
- "my team" / "our team" / "my group" means their assignment group(s): use scope "group" with the KNOWN TEAMS
  below. If they name a team, use that exact name. "my reports" / "people who report to me" -> "my_reports".
- Default when unclear: open incidents (active true) for the chosen scope.
- New dashboards: 3-6 widgets usually: a KPI or two, a breakdown (priority/state/assignee), a trend if time
  matters, and a table of the open ones. Tables get width 2.
- Trends (line) should not set active (include resolved ones too) and should set opened_within_days (default 30).
- Never invent team names that aren't in KNOWN TEAMS or the request.
- If CURRENT DASHBOARD is given, apply the request as an EDIT: return the WHOLE dashboard, keep every widget
  (with its "id") and every setting exactly as it is unless the request asks to change it. Match widgets by the
  title the person uses. Change name/description only when asked.
- Only use the settings above. If the request needs anything else (new buttons, colours, exports, emails, alerts,
  filters on fields not listed), do NOT pretend: never write it into the description or a title. Leave that part
  unchanged and use note to say briefly what can't be done and the nearest thing that can.
- note is empty when everything asked for was done and there is nothing useful to add."""


def _known_teams_text(groups: list[str]) -> str:
    return ", ".join(f'"{g}"' for g in groups) if groups else "(unknown: ask them to name the team)"


_CANT_BUILD = ("I couldn't turn that into a dashboard. Try describing which incidents and charts you want, "
               "for example \"open P1-P3 incidents for my team by assignee\".")


def _ask(prompt: str, groups: list[str], current: dict | None) -> str:
    ask = f"KNOWN TEAMS (their assignment groups): {_known_teams_text(groups)}\n"
    if current:
        ask += f"CURRENT DASHBOARD: {json.dumps(current)[:8000]}\n"
    return ask + f"REQUEST: {prompt.strip()[:2000]}"


def _result(raw, current: dict | None) -> dict:
    """{"spec": cleaned, "changes": [...computed...], "note": str}. Accepts the bare-spec shape too."""
    if not isinstance(raw, dict):
        raise DashboardError(_CANT_BUILD, 422)
    spec = raw.get("spec") if isinstance(raw.get("spec"), dict) else raw
    note = str(raw.get("note") or raw.get("not_possible") or "").strip()[:400]
    if not spec.get("widgets"):
        if current and note:                       # an edit it can't do at all: say so, change nothing
            return {"spec": clean_spec(current), "changes": [], "note": note}
        raise DashboardError(_CANT_BUILD, 422)
    spec = clean_spec(spec)
    changes = describe_changes(clean_spec(current), spec) if current else []
    if current and not changes and not note:
        note = "Nothing needed changing for that request. Try naming the widget and what to change about it."
    return {"spec": spec, "changes": changes, "note": note}


async def draft_spec(request, llm, prompt: str, groups: list[str], current: dict | None = None) -> dict:
    """The AI builder / editor: {"spec": CLEANED spec (unsaved), "changes": [...], "note": str}."""
    raw = await llm.complete_json(request, _ask(prompt, groups, current), BUILDER_SYSTEM, max_tokens=3500)
    return _result(raw, current)


def draft_spec_sync(request, llm, prompt: str, groups: list[str]) -> dict:
    """Blocking variant for the chat approval path (already runs in a worker thread). Returns the spec only."""
    raw = llm.complete_json_sync(request, _ask(prompt, groups, None), BUILDER_SYSTEM, max_tokens=3500)
    return _result(raw, None)["spec"]


# ── widget data ─────────────────────────────────────────────────────────────────────────────────────────────────────

def widget_data(token: str, widget: dict, fresh: bool = False) -> dict:
    """Run one widget as the viewer and shape it for the chart: count, buckets or rows."""
    w = clean_widget(widget)
    rows, truncated = snow.run_query(token, w["query"], fresh)
    out = {"id": w["id"], "type": w["type"], "count": len(rows), "truncated": truncated,
           "group_by": w["group_by"], "label": snow.GROUP_BY.get(w["group_by"] or "", "")}
    if w["type"] == "table":
        out["rows"] = snow.table_rows(rows, w["sort"])           # all of them: the browser pages through
    elif w["type"] != "kpi":
        out["buckets"] = snow.summarise(rows, w["group_by"], w.get("top", 12))
    return out


def quick_summary(token: str, spec: dict) -> str:
    """One line for chat after the dashboard is built: the first KPI (or the first widget's total)."""
    w = next((x for x in spec["widgets"] if x["type"] == "kpi"), spec["widgets"][0])
    try:
        rows, truncated = snow.run_query(token, w["query"])
    except snow.SnowError:
        return ""
    count = f"{len(rows)}+" if truncated else str(len(rows))
    return f"{w['title']}: {count} right now."
