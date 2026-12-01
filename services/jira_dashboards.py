"""Personal Jira dashboards: the second kind of dashboard under "Dashboards" (next to ServiceNow incident dashboards).

Same model as services/snow_dashboards.py: a dashboard is a saved *spec* ({"kind": "jira", ...}), never saved issue
data. Each widget runs its JQL through the Productivity Apps Proxy (common.mcp, server "jira") with the VIEWER's own
token and Jira OAuth grant, so a shared link shows each person only what Jira lets them see. Read-only: the
only tool used is ``jql_based_search`` (the Jira server also has write tools; dashboards never call them).

Facts from live discovery (Nov 2026): ``jql_based_search(jql, consent="yes", offset, fields=[display names])`` returns
{success, total (exact), returned, issues: [{IssueKey, url, <field display name>: value}], metadata.pagination}; 25
issues per page, ~4.5 s per call; private projects (e.g. SAPPR) need consent "yes"; people come back as user IDs;
Created/Updated look like "2026-11-09T07:44:42.000-0800"; Sprint is a list of raw "...Sprint@x[...,name=...,...]".

Widget query (validated by ``clean_query``; ``build_jql`` turns it into JQL unless an explicit "jql" is given):
    {"projects": ["SAPPR"], "who": anyone|assigned_to_me|reported_by_me|unassigned|person, "person": "a0b12cd",
     "status": open|done (omit = both), "types": ["Bug"], "priorities": ["P1"], "labels": ["x"], "sprint": "current",
     "created_within_days": 30, "text": "words", "jql": "advanced: replaces all of the above", "max_rows": 25..500}
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone

from common.mcp import MCPOAuthRequired, mcp_call
from services import snow_dashboards as sd

TYPES = sd.TYPES
GROUP_BY = {"status": "Status", "priority": "Priority", "type": "Issue type", "assignee": "Assignee",
            "reporter": "Reporter", "sprint": "Sprint", "label": "Label", "component": "Component",
            "project": "Project", "created_day": "Created (day)", "created_week": "Created (week)",
            "created_month": "Created (month)", "age": "Age (since created)"}
TIME_GROUPS = {"created_day", "created_week", "created_month"}
TABLE_COLUMNS = {"key": "Key", "summary": "Summary", "type": "Type", "status": "Status", "priority": "Priority",
                 "assignee": "Assignee", "reporter": "Reporter", "sprint": "Sprint", "labels": "Labels",
                 "created": "Created", "updated": "Updated"}
DEFAULT_COLUMNS = ["key", "summary", "type", "status", "priority", "assignee", "updated"]
SORTS = {"updated": "Recently updated", "newest": "Newest first", "oldest": "Oldest first",
         "priority": "Highest priority first", "status": "By status", "assignee": "By assignee"}
WHO = {"anyone": "Everyone", "assigned_to_me": "Assigned to me", "reported_by_me": "Reported by me",
       "unassigned": "Unassigned", "person": "Assigned to a person"}
STATUS = {"open": "Not done", "done": "Done"}
COMMON_TYPES = ["Bug", "Story", "Task", "Sub-task", "Epic", "Spike", "Support Ticket", "Support Incident"]
COMMON_PRIORITIES = ["P1", "P2", "P3", "P4", "P5"]
DEFAULT_MAX, HARD_MAX, PAGE = 300, 500, 25
CACHE_TTL = 120
FIELDS = ["Summary", "Status", "Assignee", "Reporter", "Priority", "Issue Type", "Created", "Updated", "Sprint",
          "Labels", "Components"]
_PROJECT = re.compile(r"[A-Z][A-Z0-9_]{1,19}")
_USER = re.compile(r"[A-Za-z0-9._@-]{2,60}")
_VALUE = re.compile(r"[\w .:/&+()-]{1,60}")
_JIRA_BASE = (os.environ.get("JIRA_BASE_URL") or "").strip().rstrip("/")
_LINK = re.compile(rf"^{re.escape(_JIRA_BASE)}/[^\s\"'<>]*$") if _JIRA_BASE.startswith("https://") else re.compile(r"(?!)")
_AGE = [("< 1 week", 7), ("1-4 weeks", 30), ("1-3 months", 90), ("3-6 months", 180), ("> 6 months", 10**6)]


class JiraDashError(sd.DashboardError):
    """Plain-English problem with a Jira widget (bad settings, or Jira refused the search)."""


# ── query -> JQL ────────────────────────────────────────────────────────────────────────────────────────────────────

def _values(raw, pattern=_VALUE, cap=10) -> list[str]:
    out = []
    for v in raw if isinstance(raw, list) else ([raw] if raw else []):
        v = str(v or "").strip()
        if v and pattern.fullmatch(v) and v not in out:
            out.append(v)
    return out[:cap]


def clean_query(q) -> dict:
    q = q if isinstance(q, dict) else {}
    out: dict = {}
    jql = " ".join(str(q.get("jql") or "").split())[:1000]
    projects = [p.upper() for p in _values(q.get("projects") or q.get("project"), re.compile(r"[A-Za-z][A-Za-z0-9_]{1,19}"), 5)]
    if projects:
        out["projects"] = projects
    out["who"] = q.get("who") if q.get("who") in WHO else "anyone"
    if out["who"] == "person":
        person = str(q.get("person") or "").strip()
        if not _USER.fullmatch(person):
            raise JiraDashError("Enter the person's Jira user ID for this widget (for example a0b12cd).")
        out["person"] = person
    if q.get("status") in STATUS:
        out["status"] = q["status"]
    for key in ("types", "priorities", "labels"):
        vals = _values(q.get(key), re.compile(r"[\w.-]{1,60}") if key == "labels" else _VALUE)
        if vals:
            out[key] = vals
    if q.get("sprint") == "current":
        out["sprint"] = "current"
    days = sd._int(q.get("created_within_days"), 0, 0, 365)
    if days:
        out["created_within_days"] = days
    text = " ".join(str(q.get("text") or "").split())[:120]
    if text:
        out["text"] = text
    if jql:
        out["jql"] = jql
    elif not projects and out["who"] == "anyone":
        raise JiraDashError("Pick a Jira project (or whose issues) for this widget, so it doesn't search all of Jira.")
    out["max_rows"] = sd._int(q.get("max_rows"), DEFAULT_MAX, PAGE, HARD_MAX)
    return out


def _quote(v: str) -> str:
    return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_jql(q: dict) -> str:
    """JQL for a cleaned query. An explicit "jql" (advanced) wins over every other setting."""
    if q.get("jql"):
        return q["jql"]
    parts = []
    if q.get("projects"):
        parts.append(f"project in ({', '.join(_quote(p) for p in q['projects'])})")
    parts.append({"assigned_to_me": "assignee = currentUser()", "reported_by_me": "reporter = currentUser()",
                  "unassigned": "assignee is EMPTY", "person": f"assignee = {_quote(q.get('person', ''))}"}.get(q["who"], ""))
    parts.append({"open": "statusCategory != Done", "done": "statusCategory = Done"}.get(q.get("status"), ""))
    for key, field in (("types", "issuetype"), ("priorities", "priority"), ("labels", "labels")):
        if q.get(key):
            parts.append(f"{field} in ({', '.join(_quote(v) for v in q[key])})")
    if q.get("sprint") == "current":
        parts.append("sprint in openSprints()")
    if q.get("created_within_days"):
        parts.append(f"created >= -{q['created_within_days']}d")
    if q.get("text"):
        parts.append(f"text ~ {_quote(q['text'])}")
    return " AND ".join(p for p in parts if p) + " ORDER BY updated DESC"


def describe(q: dict) -> str:
    """Short label for a widget subtitle / change list."""
    if q.get("jql"):
        return "JQL: " + q["jql"][:120]
    bits = [", ".join(q.get("projects") or [])]
    if q.get("who") == "person":
        bits.append(f"assigned to {q['person']}")
    elif q.get("who") and q["who"] != "anyone":
        bits.append(WHO[q["who"]].lower())
    if q.get("status"):
        bits.append(STATUS[q["status"]].lower())
    for key in ("types", "priorities", "labels"):
        if q.get(key):
            bits.append("/".join(q[key]))
    if q.get("sprint"):
        bits.append("current sprint")
    if q.get("created_within_days"):
        bits.append(f"created in the last {q['created_within_days']} days")
    if q.get("text"):
        bits.append(f"\"{q['text']}\"")
    return " | ".join(b for b in bits if b)


# ── fetching (as the viewer) ───────────────────────────────────────────────────────────────────────────────────────

def _iso(value) -> str | None:
    if not value:
        return None
    s = str(value)
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _names(value) -> list[str]:
    items = value if isinstance(value, list) else ([value] if value else [])
    out = []
    for v in items:
        name = (v.get("name") or v.get("value") or "") if isinstance(v, dict) else str(v)
        if name and name not in out:
            out.append(str(name)[:80])
    return out


def _sprint(value) -> str:
    """Current (else latest) sprint name from Jira's raw sprint strings / objects."""
    best = ""
    for v in value if isinstance(value, list) else ([value] if value else []):
        if isinstance(v, dict):
            name, state = str(v.get("name") or ""), str(v.get("state") or "")
        else:
            s = str(v)
            m = re.search(r"name=(.*?),(?:startDate|endDate|completeDate|activatedDate|sequence|goal|autoStartStop)=", s)
            name = m.group(1) if m else (s if "[" not in s else "")
            state = (re.search(r"state=(\w+)", s) or [None, ""])[1]
        if name:
            best = name
            if state.upper() == "ACTIVE":
                return name[:80]
    return best[:80]


def _rank(priority: str) -> int:
    p = (priority or "").strip()
    m = re.match(r"^P(\d)", p, re.I)
    if m:
        return int(m.group(1))
    return {"blocker": 1, "highest": 1, "critical": 1, "high": 2, "major": 2, "medium": 3, "low": 4, "minor": 4,
            "lowest": 5, "trivial": 5}.get(p.lower(), 9)


def normalise(r: dict) -> dict:
    key = str(r.get("IssueKey") or r.get("key") or "")
    url = str(r.get("url") or (f"{_JIRA_BASE}/browse/{key}" if key and _JIRA_BASE else ""))
    priority = str(r.get("Priority") or "")
    return {"key": key, "url": url if _LINK.match(url) else "", "summary": str(r.get("Summary") or "")[:300],
            "type": str(r.get("Issue Type") or ""), "status": str(r.get("Status") or ""), "priority": priority,
            "priority_rank": _rank(priority), "assignee": str(r.get("Assignee") or ""),
            "reporter": str(r.get("Reporter") or ""), "sprint": _sprint(r.get("Sprint")),
            "labels": _names(r.get("Labels")), "components": _names(r.get("Components")),
            "project": key.split("-")[0] if "-" in key else "",
            "created": _iso(r.get("Created")), "updated": _iso(r.get("Updated"))}


async def _page(request, jql: str, offset: int, fields: bool = True) -> dict:
    """One page of 25. fields=False uses the light tool (key, summary, status, people, priority, updated): enough for
    counts and project keys."""
    tool = "jql_based_search" if fields else "jql_search_basic_fields"
    args = {"jql": jql, "consent": "yes", "offset": offset}
    if fields:
        args["fields"] = FIELDS
    res = await mcp_call("jira", tool, args, request)
    if not isinstance(res, dict) or res.get("success") is False or "issues" not in res:
        detail = str((res or {}).get("message") or (res or {}).get("error") or (res or {}).get("text") or "").strip()[:240]
        if detail and detail[-1] not in ".!?":
            detail += "."
        raise JiraDashError("Jira couldn't run this widget's search" + (f": {detail}" if detail else ".")
                            + " Check the project key and filters (or the JQL).", 400)
    return res


_cache: dict[str, tuple[float, dict]] = {}
_inflight: dict[str, tuple[object, asyncio.Task]] = {}


def _key(token: str, jql: str, max_rows: int) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:24] + f"|{max_rows}|{jql}"     # per viewer, never shared


async def _fetch_all(request, jql: str, max_rows: int) -> dict:
    first = await _page(request, jql, 0)
    total = int(first.get("total") or 0)
    issues = list(first.get("issues") or [])
    per = len(issues) or PAGE
    gate = asyncio.Semaphore(5)                       # several pages at once: ~5 s per page from Jira

    async def page(offset: int) -> list:
        async with gate:
            return (await _page(request, jql, offset)).get("issues") or []
    for chunk in await asyncio.gather(*(page(o) for o in range(len(issues), min(total, max_rows), per))):
        issues.extend(chunk)
    rows, seen = [], set()
    for r in issues:
        n = normalise(r)
        if n["key"] and n["key"] not in seen:
            seen.add(n["key"])
            rows.append(n)
    rows = rows[:max_rows]
    return {"rows": rows, "total": max(total, len(rows)), "truncated": total > len(rows)}


async def run_query(request, token: str, q: dict, fresh: bool = False) -> dict:
    """{"rows", "total", "truncated", "jql"} for a cleaned query, as the viewer. 2-minute per-viewer cache; widgets
    with the same query that load at the same moment share one fetch."""
    jql = build_jql(q)
    key = _key(token, jql, q["max_rows"])
    hit = _cache.get(key)
    if hit and hit[0] > time.time() and not fresh:
        return {**hit[1], "jql": jql}
    loop = asyncio.get_running_loop()
    running = _inflight.get(key)
    if running and running[0] is loop and not running[1].done():
        return {**await asyncio.shield(running[1]), "jql": jql}
    task = loop.create_task(_fetch_all(request, jql, q["max_rows"]))
    _inflight[key] = (loop, task)
    try:
        data = await task
    finally:
        if _inflight.get(key, (None, None))[1] is task:
            _inflight.pop(key, None)
    if len(_cache) > 300:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
            _cache.pop(k, None)
    _cache[key] = (time.time() + CACHE_TTL, data)
    return {**data, "jql": jql}


async def count(request, token: str, q: dict, fresh: bool = False) -> int:
    """Exact number of matching issues: one call (Jira reports the total), or the cached full fetch."""
    jql = build_jql(q)
    hit = _cache.get(_key(token, jql, q["max_rows"]))
    if hit and hit[0] > time.time() and not fresh:
        return hit[1]["total"]
    return int((await _page(request, jql, 0, fields=False)).get("total") or 0)


# ── shaping ─────────────────────────────────────────────────────────────────────────────────────────────────────────

def _monday(d: datetime) -> str:
    return (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")


def summarise(rows: list[dict], group_by: str | None, top: int = 12, now: datetime | None = None) -> list[dict]:
    if not group_by or group_by not in GROUP_BY:
        return []
    now = now or datetime.now(timezone.utc)
    counts: Counter = Counter()
    if group_by == "age":
        for r in rows:
            if r["created"]:
                days = (now - datetime.fromisoformat(r["created"].replace("Z", "+00:00"))).total_seconds() / 86400
                counts[next(label for label, limit in _AGE if days < limit)] += 1
        return [{"label": label, "value": counts.get(label, 0)} for label, _ in _AGE]
    if group_by in TIME_GROUPS:
        for r in rows:
            if r["created"]:
                d = datetime.fromisoformat(r["created"].replace("Z", "+00:00"))
                counts[{"created_day": d.strftime("%Y-%m-%d"), "created_week": _monday(d),
                        "created_month": d.strftime("%Y-%m")}[group_by]] += 1
        return [{"label": k, "value": counts[k]} for k in sorted(counts)[-60:]]
    for r in rows:
        if group_by in ("label", "component"):
            vals = r["labels" if group_by == "label" else "components"] or ["(none)"]
        else:
            vals = [r.get(group_by) or {"assignee": "(unassigned)", "sprint": "(no sprint)"}.get(group_by, "(none)")]
        for v in vals:
            counts[v] += 1
    if group_by == "priority":
        return [{"label": k, "value": counts[k]} for k in sorted(counts, key=lambda k: (_rank(k), k))]
    ranked = counts.most_common()
    out = [{"label": k, "value": v} for k, v in ranked[:top]]
    rest = sum(v for _, v in ranked[top:])
    if rest:
        out.append({"label": "Other", "value": rest})
    return out


def table_rows(rows: list[dict], sort: str = "updated") -> list[dict]:
    by_updated = sorted(rows, key=lambda r: r["updated"] or "", reverse=True)       # tie-break: recently updated
    keys = {
        "updated": None, "newest": lambda r: r["created"] or "", "oldest": lambda r: r["created"] or "9",
        "priority": lambda r: r["priority_rank"], "status": lambda r: r["status"].lower(),
        "assignee": lambda r: (r["assignee"] or "~").lower(),
    }
    key = keys.get(sort, None)
    return sorted(by_updated, key=key, reverse=sort == "newest") if key else by_updated


# ── spec validation ─────────────────────────────────────────────────────────────────────────────────────────────────

def clean_widget(w: dict) -> dict:
    if not isinstance(w, dict):
        raise JiraDashError("Each widget must be an object.")
    kind = w.get("type") if w.get("type") in TYPES else "bar"
    group_by = w.get("group_by") if w.get("group_by") in GROUP_BY else None
    if kind in ("kpi", "table"):
        group_by = None
    elif kind == "line":
        group_by = group_by if group_by in TIME_GROUPS else "created_week"
    elif kind == "pie":
        group_by = group_by if group_by and group_by not in TIME_GROUPS else "status"
    else:
        group_by = group_by or "status"
    try:
        query = clean_query(w.get("query"))
    except JiraDashError as e:
        raise JiraDashError(f"Widget \"{str(w.get('title') or kind)[:40]}\": {e.message}") from None
    wid = str(w.get("id") or "")
    out = {"id": wid if re.fullmatch(r"[a-z0-9]{6,32}", wid) else uuid.uuid4().hex[:10],
           "title": (str(w.get("title") or "").strip() or GROUP_BY.get(group_by or "", "Jira issues"))[:80],
           "type": kind, "group_by": group_by,
           "width": 2 if w.get("width") == 2 or (kind == "table" and w.get("width") != 1) else 1, "query": query}
    if kind == "table":
        out["page_size"] = sd._int(w.get("page_size"), sd.DEFAULT_PAGE_SIZE, 5, 100)
        out["sort"] = w.get("sort") if w.get("sort") in SORTS else "updated"
        cols = [c for c in dict.fromkeys(w.get("columns") or []) if c in TABLE_COLUMNS]
        out["columns"] = (["key"] + [c for c in cols if c != "key"]) if cols else list(DEFAULT_COLUMNS)
    if kind in ("bar", "pie"):
        out["top"] = sd._int(w.get("top"), 12, 3, 30)
    return out


def clean_spec(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise JiraDashError("That dashboard isn't in a format Jarvis understands.")
    widgets = [clean_widget(w) for w in (spec.get("widgets") or [])[:sd.MAX_WIDGETS]]
    if not widgets:
        raise JiraDashError("Add at least one widget.")
    seen = set()
    for w in widgets:
        while w["id"] in seen:
            w["id"] = uuid.uuid4().hex[:10]
        seen.add(w["id"])
    return {"kind": "jira", "name": (str(spec.get("name") or "").strip() or "My Jira issues")[:80],
            "description": str(spec.get("description") or "").strip()[:300],
            "refresh_minutes": spec.get("refresh_minutes") if spec.get("refresh_minutes") in sd.REFRESH_OPTIONS else 0,
            "widgets": widgets}


VOCAB = {"group_by": GROUP_BY, "sorts": SORTS, "columns": TABLE_COLUMNS, "query_text": describe}


async def widget_data(request, token: str, widget: dict, fresh: bool = False) -> dict:
    w = clean_widget(widget)
    out = {"id": w["id"], "type": w["type"], "group_by": w["group_by"], "label": GROUP_BY.get(w["group_by"] or "", ""),
           "jql": build_jql(w["query"])}
    if w["type"] == "kpi":
        return {**out, "count": await count(request, token, w["query"], fresh), "truncated": False}
    data = await run_query(request, token, w["query"], fresh)
    out.update(count=len(data["rows"]), total=data["total"], truncated=data["truncated"])
    if w["type"] == "table":
        out["rows"] = table_rows(data["rows"], w["sort"])
    else:
        out["buckets"] = summarise(data["rows"], w["group_by"], w.get("top", 12))
    return out


# ── AI builder ─────────────────────────────────────────────────────────────────────────────────────────────────────

_projects_cache: dict[str, tuple[float, list[str]]] = {}


async def known_projects(request, token: str) -> list[str]:
    """Projects of the issues the viewer is assigned / reported recently (one search, cached for an hour)."""
    who = hashlib.sha256(token.encode()).hexdigest()[:24]
    hit = _projects_cache.get(who)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        res = await _page(request, "assignee = currentUser() OR reporter = currentUser() ORDER BY updated DESC", 0, False)
        projects = list(dict.fromkeys(str(i.get("IssueKey", "")).split("-")[0] for i in res.get("issues") or []
                                      if "-" in str(i.get("IssueKey", ""))))[:8]
    except MCPOAuthRequired:
        raise                                          # Jira not allowed yet: ask for permission before building
    except Exception:                                   # Jira slow / odd reply: build without hints
        return []
    _projects_cache[who] = (time.time() + 3600, projects)
    return projects


BUILDER_SYSTEM = """You design and edit Jira issue dashboards for one associate inside Jarvis.
Return ONLY JSON: {"spec": <dashboard spec>, "note": "" or one or two plain sentences (see below)}

<dashboard spec>:
{"kind": "jira", "name": short title, "description": one sentence, "refresh_minutes": 0|5|10|15|30|60,
 "widgets": [{"id": keep existing ids, "title": str, "type": "kpi"|"bar"|"pie"|"line"|"table",
              "group_by": str|null, "width": 1 (normal) | 2 (full row), "query": {...},
              table only: "page_size": 5..100 (default 25), "sort": "updated"|"newest"|"oldest"|"priority"|"status"|"assignee",
                          "columns": any of ["key","summary","type","status","priority","assignee","reporter","sprint",
                                             "labels","created","updated"],
              bar/pie only: "top": 3..30}]}

query fields (prefer these; every widget needs "projects" or a "who" other than "anyone", or "jql"):
- "projects": Jira project keys, e.g. ["SAPPR"]
- "who": "anyone" | "assigned_to_me" | "reported_by_me" | "unassigned" | "person" (also "person": user id like "a0b12cd")
- "status": "open" (not done) | "done"; omit for both
- "types": issue types, e.g. ["Bug"], ["Story","Task"]   - "priorities": e.g. ["P1","P2"]
- "labels": ["label"]   - "sprint": "current" (only issues in an open sprint)
- "created_within_days": int   - "text": words to search for   - "max_rows": issues to load, 25..500 (default 300)
- "jql": ONLY when the request needs something the fields above can't express (fixVersion, epic links, components,
  status names, dates other than created). It replaces every other query field, so put the whole condition in it.
group_by (bar/pie/line only): "status" | "priority" | "type" | "assignee" | "reporter" | "sprint" | "label" |
  "component" | "project" | "created_day" | "created_week" | "created_month" | "age". line needs created_day/week/month.
types: kpi = one big count; bar/pie = counts per group_by; line = trend over time; table = list of issues.

Jarvis already gives every table Previous/Next buttons, a rows-per-page picker, click-to-sort headers and links to
Jira, plus a refresh button. "Show more / next set" -> raise page_size (50 or 100) and, if needed, query.max_rows.

Rules:
- "my issues" / "assigned to me" -> who "assigned_to_me". "my team's" / "our project" -> the KNOWN PROJECTS below
  (or the project they name) with who "anyone". Never invent project keys that aren't in KNOWN PROJECTS or the request;
  if none is known, use who "assigned_to_me" and say in note which project key to add.
- Default when unclear: status "open".
- New dashboards: 3-6 widgets: a KPI or two, a breakdown (status/priority/assignee/type), a trend if time matters,
  and a table. Tables get width 2. Trends (line) should not set status and should set created_within_days (30-90).
- If CURRENT DASHBOARD is given, apply the request as an EDIT: return the WHOLE dashboard, keep every widget (with its
  "id") and every setting unless the request asks to change it. Match widgets by the title the person uses.
- Only use the settings above. If the request needs anything else (changing issues, emails, alerts, colours), do NOT
  pretend: leave it out and use note to say briefly what can't be done and the nearest thing that can.
- note is empty when everything asked for was done."""

_CANT_BUILD = ("I couldn't turn that into a Jira dashboard. Try naming the project and the charts you want, for example "
               "\"open SAPPR bugs by priority and the current sprint as a table\".")


def _ask(prompt: str, projects: list[str], current: dict | None) -> str:
    ask = f"KNOWN PROJECTS (from their recent issues): {', '.join(projects) or '(unknown)'}\n"
    if current:
        ask += f"CURRENT DASHBOARD: {json.dumps(current)[:8000]}\n"
    return ask + f"REQUEST: {prompt.strip()[:2000]}"


def _result(raw, current: dict | None) -> dict:
    if not isinstance(raw, dict):
        raise JiraDashError(_CANT_BUILD, 422)
    spec = raw.get("spec") if isinstance(raw.get("spec"), dict) else raw
    note = str(raw.get("note") or "").strip()[:400]
    if not spec.get("widgets"):
        if current and note:
            return {"spec": clean_spec(current), "changes": [], "note": note}
        raise JiraDashError(_CANT_BUILD, 422)
    spec = clean_spec(spec)
    changes = sd.describe_changes(clean_spec(current), spec, VOCAB) if current else []
    if current and not changes and not note:
        note = "Nothing needed changing for that request. Try naming the widget and what to change about it."
    return {"spec": spec, "changes": changes, "note": note}


async def draft_spec(request, llm, prompt: str, projects: list[str], current: dict | None = None) -> dict:
    raw = await llm.complete_json(request, _ask(prompt, projects, current), BUILDER_SYSTEM, max_tokens=3500)
    return _result(raw, current)


async def quick_summary(request, token: str, spec: dict) -> str:
    w = next((x for x in spec["widgets"] if x["type"] == "kpi"), spec["widgets"][0])
    try:
        return f"{w['title']}: {await count(request, token, w['query'])} right now."
    except Exception:
        return ""
