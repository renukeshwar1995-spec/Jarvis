"""ServiceNow incidents for Jarvis, through a ServiceNow MCP server that you configure.

Configuration (.env):
    SERVICENOW_MCP_URL       - JSON-RPC MCP endpoint exposing the ``servicenow_incident_*`` tools (blank = not
                               configured: the ServiceNow features report "not connected")
    SERVICENOW_TOKEN         - bearer token for that endpoint (falls back to the caller's own token, if any)
    SERVICENOW_INSTANCE_URL  - your instance, e.g. https://dev12345.service-now.com (used for incident links)
    SERVICENOW_ALLOW_WRITES  - true to enable create/update/notes/assign/resolve (default: read-only)

Transport notes:
  * The server is stateless: no ``initialize`` handshake or session id is needed, a bare ``tools/call`` works.
  * Replies may come back as SSE (``data: {...}`` lines) with keep-alive pings; we keep the line whose ``id``
    matches the request.
  * ``servicenow_incident_lookup`` pages with ``first`` (max 100) + ``after`` cursor. ``total_count`` is the size of
    the PAGE, not the total, so counts mean paging until ``has_next_page`` is false.
  * A lookup by ``incident_number`` returns ``data`` as ONE object (not a list) and ignores ``my_incidents`` /
    ``created_by_me``.

Safety model for writes (enforced here, not in the browser):
  * create: the caller is always the signed-in user (the tool defaults caller to the token's user).
  * update / notes / assign / resolve: only on the user's OWN incidents: assigned to them, or raised by them.
    Re-checked right before every preview and every commit (see ``ownership``).
  * Nothing is written without an explicit commit from the UI after a preview; acknowledgement flags are only
    forwarded when the user ticked them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("jarvis.servicenow")

from common.tls import ca_verify

MCP_URL = (os.environ.get("SERVICENOW_MCP_URL") or "").strip()
INSTANCE_URL = (os.environ.get("SERVICENOW_INSTANCE_URL") or "").strip().rstrip("/")
INCIDENT_LINK = f"{INSTANCE_URL}/incident.do?sysparm_query=number=" if INSTANCE_URL else ""
_TIMEOUT = httpx.Timeout(90.0, connect=15.0)

PAGE = 100                 # the server's maximum page size
DEFAULT_MAX = 300          # rows fetched per widget query unless the spec asks for more
HARD_MAX = 500             # never page beyond this (5 sequential pages, can take ~30 s)
CACHE_TTL = 120            # seconds a widget query result is reused (same user + same query)

STATES = {1: "New", 2: "Work in Progress", 3: "On Hold", 6: "Resolved", 7: "Closed", 8: "Canceled",
          11: "Pending", 15: "Assigned"}
STATE_ORDER = ["New", "Assigned", "Work in Progress", "Pending", "On Hold", "Resolved", "Closed", "Canceled"]
PRIORITIES = {1: "1 - Critical", 2: "2 - High", 3: "3 - Moderate", 4: "4 - Low", 5: "5 - Very Low"}
OPEN_STATES = {"New", "Assigned", "Work in Progress", "Pending", "On Hold"}


class SnowError(Exception):
    """Plain-English failure safe to show the associate."""

    def __init__(self, message: str, status: int = 502, code: str = "snow_error", extra: dict | None = None):
        super().__init__(message)
        self.message, self.status, self.code, self.extra = message, status, code, extra or {}


# ── Write switch ────────────────────────────────────────────────────────────────────────────────────────────────────

def writes_enabled() -> bool:
    return (os.environ.get("SERVICENOW_ALLOW_WRITES") or "").strip().lower() in ("1", "true", "yes", "on")


WRITES_OFF = ("Changing incidents from Jarvis is switched off (set SERVICENOW_ALLOW_WRITES=true in .env to enable "
              "it). Nothing was changed. You can still preview the change here, or make it in ServiceNow directly.")


# ── MCP transport ───────────────────────────────────────────────────────────────────────────────────────────────────

def _parse_rpc(text: str, req_id: int) -> dict:
    found = None
    for line in (text or "").splitlines():
        if line.startswith("data:"):
            try:
                data = json.loads(line[5:].strip())
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("id") == req_id:
                found = data
    if found is None:
        try:
            found = json.loads(text)
        except ValueError:
            raise SnowError("ServiceNow sent a reply Jarvis couldn't read. Please try again.") from None
    return found


def _payload(result: dict) -> dict:
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for part in result.get("content") or []:
        if part.get("type") == "text":
            try:
                out = json.loads(part.get("text") or "")
                return out if isinstance(out, dict) else {"data": out}
            except ValueError:
                return {"success": False, "message": part.get("text", "")[:500]}
    return {}


def call_tool(token: str, name: str, arguments: dict, *, signed: bool = False) -> dict:
    """One ``tools/call`` as the user. ``signed`` marks write tools, which need SERVICENOW_ALLOW_WRITES=true."""
    if signed and not writes_enabled():
        raise SnowError(WRITES_OFF, 503, "writes_disabled")
    if not MCP_URL:
        raise SnowError("ServiceNow isn't connected: set SERVICENOW_MCP_URL in .env.", 503, "not_configured")
    token = token or (os.environ.get("SERVICENOW_TOKEN") or "").strip()
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req_id = int(time.time() * 1000) % 1_000_000_000
    body = {"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    try:
        with httpx.Client(timeout=_TIMEOUT, verify=ca_verify()) as client:
            r = client.post(MCP_URL, json=body, headers=headers)
    except httpx.TimeoutException:
        raise SnowError("ServiceNow took too long to answer. Please try again in a moment.", 504, "timeout") from None
    except httpx.HTTPError as e:
        log.warning("ServiceNow MCP unreachable: %s", e)
        raise SnowError("Jarvis couldn't reach ServiceNow just now. Please try again.", 502, "unreachable") from None
    if r.status_code in (401, 403):
        raise SnowError("ServiceNow didn't accept your sign-in. Refresh the page and try again.", 401, "auth")
    if r.status_code >= 400:
        log.warning("ServiceNow MCP HTTP %s for %s: %s", r.status_code, name, r.text[:300])
        raise SnowError("ServiceNow is having trouble right now. Please try again shortly.", 502, "http")
    rpc = _parse_rpc(r.text, req_id)
    if rpc.get("error"):
        log.warning("ServiceNow MCP error for %s: %s", name, str(rpc["error"])[:300])
        raise SnowError("ServiceNow couldn't run that request. Please try again.", 502, "rpc")
    out = _payload(rpc.get("result") or {})
    code = str(out.get("error_code") or out.get("code") or "")
    if code == "SR_HEADERS_MISSING":
        raise SnowError(WRITES_OFF, 503, "writes_disabled")
    return out


# ── reading incidents ───────────────────────────────────────────────────────────────────────────────────────────────

def _label(record: dict, key: str, table: dict) -> str:
    dv = record.get(f"{key}_dv")
    if dv:
        return str(dv)
    try:
        return table.get(int(record.get(key)), str(record.get(key) or ""))
    except (TypeError, ValueError):
        return str(record.get(key) or "")


def normalise(r: dict) -> dict:
    """Compact, UI-friendly incident (labels instead of codes, names instead of sys_ids)."""
    user, group = r.get("assigned_to_user") or {}, r.get("sys_user_group") or {}
    number = r.get("number") or ""
    try:
        priority_code = int(r.get("priority") or 0)
    except (TypeError, ValueError):
        priority_code = 0
    return {
        "number": number,
        "short_description": (r.get("short_description") or "")[:300],
        "state": _label(r, "state", STATES),
        "priority": _label(r, "priority", PRIORITIES),
        "priority_code": priority_code,
        "category": r.get("category") or "",
        "subcategory": r.get("subcategory") or "",
        "assigned_to": (user.get("name") or "").split(" (")[0],
        "assigned_to_user": user.get("user_name") or "",
        "group": group.get("name") or "",
        "contact_type": r.get("contact_type") or "",
        "opened_at": r.get("opened_at") or r.get("sys_created_on"),
        "resolved_at": r.get("resolved_at"),
        "closed_at": r.get("closed_at"),
        "updated_at": r.get("sys_updated_on"),
        "close_code": r.get("close_code") or "",
        "url": r.get("incident_url") or (INCIDENT_LINK + number if number and INCIDENT_LINK else ""),
    }


def lookup_page(token: str, args: dict) -> dict:
    out = call_tool(token, "servicenow_incident_lookup", args)
    if out.get("success") is False:
        msg = str(out.get("message") or out.get("error") or "")
        log.info("ServiceNow lookup refused: %s", msg[:300])
        raise SnowError("ServiceNow couldn't run that search" + (f": {msg[:200]}" if msg else "."), 400, "lookup")
    data = out.get("data")
    # an incident_number lookup returns ONE object, not a list (live probe): always hand callers a list
    out["data"] = [data] if isinstance(data, dict) else [r for r in (data or []) if isinstance(r, dict)]
    return out


def fetch(token: str, args: dict, max_rows: int = DEFAULT_MAX, keep: tuple = ()) -> tuple[list[dict], bool]:
    """All matching incidents up to ``max_rows`` (paging the cursor). Returns (rows, truncated).

    ``keep``: raw fields to carry over next to the normalised ones (e.g. ``("close_notes",)``)."""
    max_rows = max(1, min(int(max_rows or DEFAULT_MAX), HARD_MAX))
    rows: list[dict] = []
    after = None
    while True:
        page = lookup_page(token, {**args, "first": min(PAGE, max_rows - len(rows)), **({"after": after} if after else {})})
        rows.extend({**normalise(r), **{k: r.get(k) for k in keep}} for r in page.get("data") or [] if isinstance(r, dict))
        after = page.get("end_cursor")
        if len(rows) >= max_rows:
            return rows[:max_rows], bool(page.get("has_next_page")) or len(rows) > max_rows
        if not page.get("has_next_page") or not after:
            return rows, False


def get_incident(token: str, number: str) -> dict | None:
    data = lookup_page(token, {"incident_number": number, "first": 1})["data"]
    return normalise(data[0]) if data else None


def check_number(number: str) -> str:
    n = (number or "").strip().upper()
    if not (n.startswith("INC") and n[3:].isdigit() and 6 <= len(n) <= 15):
        raise SnowError("That doesn't look like an incident number (for example INC55869394).", 400, "bad_number")
    return n


def ownership(token: str, number: str) -> dict:
    """The associate's relationship to an incident: {"incident", "assigned_to_me", "raised_by_me", "own"}.

    SECURITY (live probe, Nov 2026): when ``incident_number`` is given, the lookup IGNORES ``my_incidents`` and
    ``created_by_me`` and returns the incident whoever it belongs to. So ownership is never read from those flags
    on a number lookup. Instead:
      * assigned: the record's assignee == the user ServiceNow itself resolves from the token (``whoami``);
      * raised: a ``created_by_me`` search WITHOUT a number (so the caller filter applies), narrowed to the days
        around the incident's opened date, must contain the number.
    """
    number = check_number(number)
    incident = get_incident(token, number)
    if not incident:
        return {"incident": None, "assigned_to_me": False, "raised_by_me": False, "own": False}
    me = whoami(token).lower()
    assigned = bool(incident["assigned_to_user"]) and incident["assigned_to_user"].lower() == me
    raised = _raised_by_me(token, incident)
    return {"incident": incident, "assigned_to_me": assigned, "raised_by_me": raised, "own": assigned or raised}


_identity: dict[str, tuple[float, str]] = {}


def whoami(token: str) -> str:
    """The associate's ServiceNow user name, as ServiceNow resolves it from their token (cached 30 min per token)."""
    key = hashlib.sha256(token.encode()).hexdigest()[:24]
    hit = _identity.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    page = lookup_page(token, {"my_incidents": True, "first": 1})
    me = str((page.get("filters_applied") or {}).get("assigned_to_user") or "").strip()
    if not me:
        raise SnowError("I couldn't confirm who you are in ServiceNow, so I can't change incidents right now.",
                        403, "identity")
    if len(_identity) > 500:
        _identity.clear()
    _identity[key] = (time.time() + 1800, me)
    return me


def _raised_by_me(token: str, incident: dict) -> bool:
    opened = _parse_time(incident.get("opened_at"))
    if not opened:
        return False
    args = {"created_by_me": True, "opened_date_from": (opened - timedelta(days=1)).strftime("%Y-%m-%d"),
            "opened_date_to": (opened + timedelta(days=1)).strftime("%Y-%m-%d")}
    after = None
    for _ in range(5):                       # at most 500 incidents raised by them within those three days
        page = lookup_page(token, {**args, "first": PAGE, **({"after": after} if after else {})})
        if any(r.get("number") == incident["number"] for r in page["data"]):
            return True
        after = page.get("end_cursor")
        if not page.get("has_next_page") or not after:
            return False
    return False


def require_own(token: str, number: str) -> dict:
    rel = ownership(token, number)
    if not rel["incident"]:
        raise SnowError(f"I couldn't find {check_number(number)} in ServiceNow, or you don't have access to it.",
                        404, "not_found")
    if not rel["own"]:
        raise SnowError(f"{rel['incident']['number']} isn't one of your incidents. From Jarvis you can only change "
                        "incidents assigned to you or raised by you.", 403, "not_owner")
    return rel


# ── dashboard queries ───────────────────────────────────────────────────────────────────────────────────────────────

SCOPES = {
    "assigned_to_me": "Assigned to me",
    "raised_by_me": "Raised by me",
    "my_reports": "My direct reports' incidents",
    "group": "Assigned to a team (assignment group)",
    "person": "Assigned to a person",
}
GROUP_BY = {
    "state": "State", "priority": "Priority", "assigned_to": "Assignee", "group": "Team", "category": "Category",
    "opened_day": "Opened (day)", "opened_week": "Opened (week)", "opened_month": "Opened (month)",
    "age": "Age of open incidents",
}
TIME_GROUPS = {"opened_day", "opened_week", "opened_month"}
TABLE_COLUMNS = {"number": "Number", "summary": "Summary", "priority": "Priority", "state": "State",
                 "assignee": "Assignee", "group": "Team", "category": "Category", "opened": "Opened",
                 "updated": "Updated"}
DEFAULT_COLUMNS = ["number", "summary", "priority", "state", "assignee", "opened"]
SORTS = {"priority": "Open first, highest priority", "newest": "Newest first", "oldest": "Oldest first",
         "updated": "Recently updated", "state": "By state", "assignee": "By assignee"}


def clean_query(q: dict | None) -> dict:
    """Validate a dashboard widget's query. Unknown keys are dropped; values are length-capped."""
    q = q or {}
    scope = q.get("scope") if q.get("scope") in SCOPES else "assigned_to_me"
    out: dict = {"scope": scope}
    groups = q.get("groups") if isinstance(q.get("groups"), list) else ([q["group"]] if q.get("group") else [])
    groups = [str(g).strip()[:100] for g in groups if str(g or "").strip()][:5]
    if scope == "group":
        if not groups:
            raise SnowError("Pick at least one team (assignment group) for this widget.", 400, "bad_query")
        out["groups"] = groups
    if scope == "person":
        person = str(q.get("person") or "").strip()[:60]
        if not person:
            raise SnowError("Enter the person's user ID for this widget.", 400, "bad_query")
        out["person"] = person
    if q.get("active") in (True, False):
        out["active"] = q["active"]
    states = [s for s in (q.get("states") or []) if s in STATE_ORDER]
    if states:
        out["states"] = states
    prios = sorted({int(p) for p in (q.get("priorities") or []) if str(p).isdigit() and 1 <= int(p) <= 5})
    if prios:
        out["priorities"] = prios
    for key, cap in (("category", 60), ("text", 120), ("application", 120)):
        val = str(q.get(key) or "").strip()[:cap]
        if val:
            out[key] = val
    try:
        days = int(q.get("opened_within_days") or 0)
    except (TypeError, ValueError):
        days = 0
    if days > 0:
        out["opened_within_days"] = min(days, 365)
    try:
        out["max_rows"] = max(50, min(int(q.get("max_rows") or DEFAULT_MAX), HARD_MAX))
    except (TypeError, ValueError):
        out["max_rows"] = DEFAULT_MAX
    return out


def _lookup_args(q: dict, group: str | None = None) -> dict:
    """Server-side filters for one lookup. Multi-value state/priority lists are filtered after fetching."""
    args: dict = {}
    scope = q["scope"]
    if scope == "assigned_to_me":
        args["my_incidents"] = True
    elif scope == "raised_by_me":
        args["created_by_me"] = True
    elif scope == "my_reports":
        args["my_team"] = True
    elif scope == "group":
        args["assignment_group"] = group
    elif scope == "person":
        args["assigned_to_user"] = q["person"]
    if q.get("active") is True:                # ServiceNow "active" also includes Resolved: trimmed in _post_filter
        args["active"] = True
    if len(q.get("states", [])) == 1:
        args["state"] = q["states"][0]
    if len(q.get("priorities", [])) == 1:
        args["priority"] = q["priorities"][0]
    if q.get("category"):
        args["category"] = q["category"]
    if q.get("application"):
        args["affected_application"] = q["application"]
    if q.get("text"):
        args["description_contains"] = q["text"]
    if q.get("opened_within_days"):
        since = datetime.now(timezone.utc) - timedelta(days=q["opened_within_days"])
        args["opened_date_from"] = since.strftime("%Y-%m-%d")
    return args


def _lookups(q: dict, group: str | None = None) -> list[dict]:
    """The lookups one widget query needs. Jarvis's "open" = OPEN_STATES and "closed" = everything else, but
    ServiceNow's own active flag counts Resolved as active until it is closed. So "closed / resolved" is two
    lookups: inactive (Closed, Canceled) plus state=Resolved (the state must be its label; numbers are rejected)."""
    args = _lookup_args(q, group)
    if q.get("active") is not False or "state" in args:
        return [args]
    return [{**args, "active": False}, {**args, "state": "Resolved"}]


def _post_filter(rows: list[dict], q: dict) -> list[dict]:
    states, prios = set(q.get("states") or []), set(q.get("priorities") or [])
    if q.get("active") is True:
        rows = [r for r in rows if r["state"] in OPEN_STATES]
    elif q.get("active") is False:
        rows = [r for r in rows if r["state"] not in OPEN_STATES]
    if len(states) > 1:
        rows = [r for r in rows if r["state"] in states]
    if len(prios) > 1:
        rows = [r for r in rows if r["priority_code"] in prios]
    return rows


_cache: dict[str, tuple[float, list[dict], bool, int]] = {}
_key_locks: dict[str, threading.Lock] = {}
_cache_lock = threading.Lock()
_fetch_seq = [0]          # increases with every real fetch (wall-clock ticks are too coarse on Windows)


def run_query(token: str, q: dict, fresh: bool = False) -> tuple[list[dict], bool]:
    """Rows for a (cleaned) widget query, as the associate. Widgets sharing a query share one fetch for 2 minutes.

    ``fresh`` (the Refresh button) skips the cached copy but still refreshes it for the other widgets.
    """
    who = hashlib.sha256(token.encode()).hexdigest()[:24]       # per user token: never shared across associates
    key = who + json.dumps(q, sort_keys=True)
    with _cache_lock:
        lock = _key_locks.setdefault(key, threading.Lock())
        asked_at = _fetch_seq[0]
    with lock:                                                   # a second widget with the same query waits, then reuses
        hit = _cache.get(key)
        # fresh: reuse only a copy fetched AFTER this request arrived (another widget refreshing the same query)
        if hit and hit[0] > time.time() and (not fresh or hit[3] > asked_at):
            return hit[1], hit[2]
        groups = q.get("groups") or [None]
        rows, truncated, seen = [], False, set()
        for group in groups:
            for args in _lookups(q, group):
                got, cut = fetch(token, args, q.get("max_rows", DEFAULT_MAX))
                truncated = truncated or cut
                for r in got:
                    if r["number"] not in seen:
                        seen.add(r["number"])
                        rows.append(r)
        rows = _post_filter(rows, q)
        with _cache_lock:
            if len(_cache) > 300:
                for k in sorted(_cache, key=lambda k: _cache[k][0])[:100]:
                    _cache.pop(k, None)
            _fetch_seq[0] += 1
            _cache[key] = (time.time() + CACHE_TTL, rows, truncated, _fetch_seq[0])
        return rows, truncated


def _parse_time(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


_AGE_BUCKETS = [("< 1 day", 1), ("1-3 days", 3), ("3-7 days", 7), ("1-4 weeks", 30), ("> 30 days", 10**6)]


def summarise(rows: list[dict], group_by: str | None, top: int = 12) -> list[dict]:
    """[{label, value}] buckets in a natural order: priority/state order, chronological for dates, else by count."""
    if not group_by or group_by not in GROUP_BY:
        return []
    if group_by == "age":
        now, counts = datetime.now(timezone.utc), Counter()
        for r in rows:
            opened = _parse_time(r.get("opened_at"))
            if r["state"] in OPEN_STATES and opened:
                days = (now - opened).total_seconds() / 86400
                counts[next(label for label, limit in _AGE_BUCKETS if days < limit)] += 1
        return [{"label": label, "value": counts[label]} for label, _ in _AGE_BUCKETS]
    if group_by in TIME_GROUPS:
        counts = Counter()
        for r in rows:
            d = _parse_time(r.get("opened_at"))
            if not d:
                continue
            if group_by == "opened_day":
                counts[d.strftime("%Y-%m-%d")] += 1
            elif group_by == "opened_week":
                counts[(d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")] += 1
            else:
                counts[d.strftime("%Y-%m")] += 1
        return [{"label": k, "value": counts[k]} for k in sorted(counts)][-60:]
    field = {"assigned_to": "assigned_to", "group": "group", "category": "category",
             "state": "state", "priority": "priority"}[group_by]
    counts = Counter((r.get(field) or "(none)") for r in rows)
    if group_by == "state":
        keys = [s for s in STATE_ORDER if s in counts] + sorted(k for k in counts if k not in STATE_ORDER)
        return [{"label": k, "value": counts[k]} for k in keys]
    if group_by == "priority":
        return [{"label": k, "value": counts[k]} for k in sorted(counts)]
    ranked = counts.most_common()
    out = [{"label": k, "value": v} for k, v in ranked[:top]]
    rest = sum(v for _, v in ranked[top:])
    if rest:
        out.append({"label": "Other", "value": rest})
    return out


def table_rows(rows: list[dict], sort: str = "priority") -> list[dict]:
    """Every row, sorted for a table widget and slimmed to what the table can show. The browser pages through them."""
    def ts(r, key):
        d = _parse_time(r.get(key))
        return d.timestamp() if d else 0

    keys = {
        "priority": lambda r: (r["state"] not in OPEN_STATES, r["priority_code"] or 9, -ts(r, "opened_at")),
        "newest": lambda r: -ts(r, "opened_at"),
        "oldest": lambda r: ts(r, "opened_at"),
        "updated": lambda r: -ts(r, "updated_at"),
        "state": lambda r: (STATE_ORDER.index(r["state"]) if r["state"] in STATE_ORDER else 99, r["priority_code"] or 9),
        "assignee": lambda r: ((r.get("assigned_to") or "~").lower(), r["priority_code"] or 9),
    }
    keep = ("number", "url", "short_description", "priority", "priority_code", "state", "assigned_to", "group",
            "category", "opened_at", "updated_at")
    return [{k: r.get(k) for k in keep} for r in sorted(rows, key=keys.get(sort, keys["priority"]))]


def my_groups(token: str) -> list[str]:
    """Teams the associate works in, inferred from the groups on their most recent assigned incidents."""
    try:
        page = lookup_page(token, {"my_incidents": True, "first": PAGE})
    except SnowError:
        return []
    counts = Counter(((r.get("sys_user_group") or {}).get("name") or "") for r in page.get("data") or [])
    return [g for g, _ in counts.most_common(5) if g]


# ── writes: preview + commit ────────────────────────────────────────────────────────────────────────────────────────

OPS = ("create", "update", "notes", "assign", "resolve")
_TEXT_CAPS = {"short_description": 160, "description": 4000, "comments": 4000, "work_notes": 4000,
              "status_note": 4000, "close_notes": 4000}
_FIELDS = {
    "create": ("short_description", "description", "assignment_group", "category", "subcategory", "u_ci_class_name",
               "u_knowledge_id", "impact", "urgency", "cmdb_ci", "u_affected_application", "comments", "work_notes",
               "watch_list"),
    "update": ("short_description", "description", "category", "subcategory", "impact", "urgency", "cmdb_ci",
               "u_affected_application", "watch_list"),
    "notes": ("comments", "work_notes"),
    "assign": ("assignee", "assignment_group", "work_notes"),
    "resolve": ("status_note", "close_code", "u_resolution_type", "subcategory", "category", "close_notes"),
}
_REQUIRED = {"create": ("short_description",), "resolve": ("status_note", "close_code", "u_resolution_type",
                                                            "subcategory")}
_ACKS = {"acknowledge_assignee_conflict", "acknowledge_group_membership_gap", "acknowledge_suspicious_text"}
_TOOLS = {"create": "servicenow_incident_create", "update": "servicenow_incident_update",
          "notes": "servicenow_incident_add_notes", "assign": "servicenow_incident_assign",
          "resolve": "servicenow_incident_resolve"}


def clean_fields(op: str, fields: dict | None) -> dict:
    if op not in OPS:
        raise SnowError("Unknown incident change.", 400, "bad_op")
    out = {}
    for key in _FIELDS[op]:
        val = (fields or {}).get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if key in ("impact", "urgency"):
            try:
                val = int(val)
            except (TypeError, ValueError):
                continue
            if not 1 <= val <= 3:
                continue
        else:
            val = str(val).strip()[:_TEXT_CAPS.get(key, 200)]
        out[key] = val
    missing = [k for k in _REQUIRED.get(op, ()) if k not in out]
    if missing:
        raise SnowError("Please fill in: " + ", ".join(m.replace("_", " ").replace("u ", "") for m in missing) + ".",
                        400, "missing_fields", {"missing": missing})
    if op == "notes" and not out:
        raise SnowError("Write a comment or a work note first.", 400, "missing_fields")
    if op == "update" and not out:
        raise SnowError("Change at least one field first.", 400, "missing_fields")
    if op == "assign" and not (out.get("assignee") or out.get("assignment_group")):
        raise SnowError("Choose a person or a team to assign it to.", 400, "missing_fields")
    return out


def choices(token: str, number: str | None = None, category: str | None = None) -> dict:
    """Valid dropdown values (categories, subcategories for a category, close codes) from the preflight tools.

    Read-only: both preflights only validate. For an existing incident it uses the incident's own category unless
    ``category`` is given.
    """
    cat = str(category or "").strip()[:60]
    if number:
        out = call_tool(token, "servicenow_incident_update_preflight",
                        {"incident_number": check_number(number), "fields": {"category": cat} if cat else {}})
    else:
        out = call_tool(token, "servicenow_incident_create_preflight", {"category": cat or "application"})
    avail = out.get("available_choices") or {}
    subs = avail.get("subcategories") or {}
    return {"categories": avail.get("categories") or [], "close_codes": avail.get("close_codes") or [],
            "subcategories": subs.get("values") if isinstance(subs, dict) else subs or [],
            "for_category": subs.get("for_category") if isinstance(subs, dict) else cat}


def _tool_args(op: str, number: str | None, fields: dict) -> dict:
    if op == "create":
        return dict(fields)
    if op == "update":
        return {"incident_number": number, "fields": fields}
    if op == "resolve":
        return {"incident_number": number, **fields}
    return {"incident_number": number, **fields}       # notes / assign take flat args


def preview(token: str, op: str, number: str | None, fields: dict | None) -> dict:
    """What would happen, without writing anything. Ownership is checked for every change to an existing incident."""
    fields = clean_fields(op, fields)
    incident, relation = None, None
    if op != "create":
        rel = require_own(token, number or "")
        incident, number = rel["incident"], rel["incident"]["number"]
        relation = {"assigned_to_me": rel["assigned_to_me"], "raised_by_me": rel["raised_by_me"]}
        if op in ("update", "notes", "assign") and incident["state"] in ("Closed", "Canceled"):
            raise SnowError(f"{number} is {incident['state'].lower()}, so it can't be changed any more.", 409, "closed")
        if op == "resolve" and incident["state"] in ("Resolved", "Closed", "Canceled"):
            raise SnowError(f"{number} is already {incident['state'].lower()}.", 409, "already_resolved")
    signed = writes_enabled()
    if signed:
        # the real write tool without confirm=true returns its own preflight (exact checks, acknowledgement needs)
        check = call_tool(token, _TOOLS[op], _tool_args(op, number, fields), signed=True)
    elif op == "create":
        check = call_tool(token, "servicenow_incident_create_preflight", fields)
    else:
        # no write-tool preflight without SR headers: the update preflight still checks state, assignee conflicts and
        # returns the valid choices (categories, subcategories, close codes)
        upd = ({"assigned_to": fields.get("assignee"), "assignment_group": fields.get("assignment_group")}
               if op == "assign" else {k: v for k, v in fields.items() if k in ("subcategory", "category")}
               if op == "resolve" else {} if op == "notes" else fields)
        check = call_tool(token, "servicenow_incident_update_preflight",
                          {"incident_number": number, "fields": {k: v for k, v in upd.items() if v}})
    return {"op": op, "number": number, "fields": fields, "incident": incident, "relation": relation,
            "check": _summarise_check(check), "writes_enabled": signed}


_ACK_RE = re.compile(r"acknowledge_[a-z_]+")


def _summarise_check(check: dict) -> dict:
    """The preflight reply minus ids, plus the acknowledgement flags it asks for (``needs_ack`` checks).

    Shape (live probe): {verdict: proceed | blocked | blocked_pending_ack, error, error_code, state_check,
    predicted_transition, assignee_conflict_check: {status, message}, available_choices: {categories, close_codes,
    subcategories: {values}}, duplicate_risk, duplicate_recommendation, resolved_fields, current_state}.
    """
    data = check.get("data") if isinstance(check.get("data"), dict) else check
    out = {k: v for k, v in data.items() if k not in ("success", "sys_id") and v not in (None, "", [], {})}
    needs = set()
    for key, val in out.items():
        if isinstance(val, dict) and str(val.get("status", "")).lower() == "needs_ack":
            found = [a for a in _ACK_RE.findall(str(val.get("message") or "")) if a in _ACKS]
            needs.update(found or [{"assignee_conflict_check": "acknowledge_assignee_conflict",
                                    "group_membership_check": "acknowledge_group_membership_gap",
                                    "suspicious_text_check": "acknowledge_suspicious_text"}.get(key, "")])
    out["needs_ack"] = sorted(a for a in needs if a in _ACKS)
    out.setdefault("verdict", "proceed" if check.get("success", True) else "blocked")
    text = json.dumps(out, default=str)
    return json.loads(text) if len(text) <= 30000 else {"verdict": out.get("verdict"), "error": out.get("error"),
                                                         "needs_ack": out["needs_ack"]}


def commit(token: str, op: str, number: str | None, fields: dict | None, acks: dict | None = None,
           idempotency_key: str | None = None, override_duplicates: bool = False) -> dict:
    """Write the change as the associate. Re-checks ownership right before writing; refuses while writes are off."""
    if not writes_enabled():
        raise SnowError(WRITES_OFF, 503, "writes_disabled")
    fields = clean_fields(op, fields)
    if op != "create":
        number = require_own(token, number or "")["incident"]["number"]
    args = {**_tool_args(op, number, fields), "confirm": True,
            **{k: True for k, v in (acks or {}).items() if k in _ACKS and v is True}}
    if op == "create":
        if idempotency_key:
            args["idempotency_key"] = str(idempotency_key)[:80]
        if override_duplicates:
            args["override_duplicate_check"] = True
    out = call_tool(token, _TOOLS[op], args, signed=True)
    if out.get("success") is False:
        summary = _summarise_check(out)
        raise SnowError(str(out.get("message") or "ServiceNow didn't accept the change. Nothing was written.")[:400],
                        409, "rejected", {"check": summary})
    data = out.get("data") if isinstance(out.get("data"), dict) else out
    new_number = data.get("number") or number
    return {"number": new_number, "url": data.get("incident_url") or (INCIDENT_LINK + new_number if new_number and INCIDENT_LINK else ""),
            "state": data.get("state_dv") or data.get("state"), "message": str(out.get("message") or "")[:300]}
