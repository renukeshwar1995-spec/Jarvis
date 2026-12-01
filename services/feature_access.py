"""Which Jarvis features each associate can see (payroll ticket intake, payroll week board, overnight payroll run).

Editors manage this on /admin/knowledge ("Feature access"). A feature is visible to someone when ANY of these hold:
  * one of the feature's AD groups is in the groups the identity provider returns for THEIR token (userinfo ``memberOf``; direct
    memberships only, matched case-insensitively),
  * their verified email is listed on the feature (pilots, testing before a group exists),
  * they are a knowledge-base editor (editors are admins and always see every feature).

Nothing in the token is trusted on its own: email and groups come from the identity provider (or the local user in .env) for the caller's token
(``knowledge_base.verified_identity``). The browser only HIDES features; every feature API re-checks on the server.

Default groups: until an editor first changes a feature's list, DEFAULT_GROUPS apply to it. The first change writes the
defaults into the table together with a "seeded" marker, so a default group an editor removes stays removed.

Speed: the rules table is tiny and read at most every SNAPSHOT_S seconds per pod (re-read at once after an edit on the
pod that made it). If the table can't be read and no earlier copy exists, only editors get in (fail closed).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone

from services import knowledge_base as kb
from services.memory import _PREFIX

log = logging.getLogger("jarvis.features")

T_ACCESS = f"{_PREFIX}jarvis_feature_access"

# Order here is the order on the editor page.
FEATURES: dict[str, dict] = {
    "payroll_intake": {"label": "Payroll ticket intake",
                       "description": "Describe a payroll problem; Jarvis asks for the right details, shows similar "
                                      "past incidents and suggests the team."},
    "payroll_board": {"label": "Payroll week board",
                      "description": "The pay period's alert tickets grouped by error, with past fixes, stuck tickets, "
                                     "duplicates and known false alarms."},
    "payroll_run": {"label": "Overnight payroll run",
                    "description": "Checklist for the post-payroll steps with timestamps for audit, live status and "
                                   "Teams updates."},
}
DEFAULT_GROUPS = ("EBSPayrollTechAll",)

SNAPSHOT_S = 120         # re-read the rules at most this often per pod
RETRY_S = 30             # after a failed read, try again this soon
MAX_RULES = 50           # groups + emails per feature
KINDS = ("group", "email")
SEEDED = "seeded"
_GROUP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._&()'\-]{0,119}$")

_SCHEMA = [
    {"name": "rule_key", "type": "TEXT", "unique": True, "nullable": False},    # feature|kind|value (lower case)
    {"name": "feature_id", "type": "TEXT", "nullable": False},
    {"name": "kind", "type": "TEXT", "nullable": False},                        # group / email / seeded
    {"name": "value", "type": "TEXT", "nullable": False},
    {"name": "added_by", "type": "TEXT", "nullable": True},
    {"name": "added_at", "type": "TEXT", "nullable": True},
]

_lock = threading.Lock()
_snap: dict = {"rows": None, "at": float("-inf")}
_ready = False


class UnknownFeature(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def check_feature(feature_id: str) -> str:
    if feature_id not in FEATURES:
        raise UnknownFeature(f"Unknown feature '{str(feature_id)[:40]}'.")
    return feature_id


def rule_key(feature_id: str, kind: str, value: str) -> str:
    return f"{feature_id}|{kind}|{value.strip().lower()}"


def group_name(value: str) -> str:
    """'CN=EBSPayrollTechAll,OU=Groups,...' or ' ebspayrolltechall ' -> 'ebspayrolltechall' (comparison form)."""
    v = str(value or "").strip()
    m = re.match(r"(?i)^cn=([^,]+)", v)
    return (m.group(1) if m else v).strip().lower()


# ── reading the rules ──────────────────────────────────────────────────────────────────────────────────────
def _ensure(db) -> None:
    global _ready
    if not _ready:
        db.ensure_table(T_ACCESS, _SCHEMA, auto_migrate="add")
        _ready = True


def _load(request, fresh: bool = False) -> list[dict] | None:
    """All rule rows (cached per pod). None when they have never been readable on this pod."""
    with _lock:
        rows, at = _snap["rows"], _snap["at"]
    if not fresh and time.monotonic() - at < SNAPSHOT_S:     # also during an outage: wait RETRY_S between reads
        return rows
    try:
        db = kb._client(request)
        _ensure(db)
        rows = db.query_rows(T_ACCESS, limit=2000)
    except Exception as e:
        log.warning("feature access rules could not be read: %s", str(e)[:200])
        with _lock:
            _snap["at"] = time.monotonic() - SNAPSHOT_S + RETRY_S      # keep any earlier copy, retry soon
            return _snap["rows"]
    with _lock:
        _snap.update(rows=rows, at=time.monotonic())
    return rows


def rules(rows: list[dict] | None) -> dict[str, dict]:
    """{feature_id: {"groups": [names], "emails": [emails], "seeded": bool}} with defaults applied."""
    out = {}
    for fid in FEATURES:
        mine = [r for r in rows or [] if r.get("feature_id") == fid]
        seeded = any(r.get("kind") == SEEDED for r in mine)
        groups = [] if seeded else list(DEFAULT_GROUPS)
        groups += [str(r.get("value") or "") for r in mine if r.get("kind") == "group"]
        seen, uniq = set(), []
        for g in groups:
            if g and group_name(g) not in seen:
                seen.add(group_name(g))
                uniq.append(g)
        emails = sorted({str(r.get("value") or "").lower() for r in mine if r.get("kind") == "email"} - {""})
        out[fid] = {"groups": uniq, "emails": emails, "seeded": seeded}
    return out


def allowed_features(request) -> list[str]:
    """Feature ids the caller may see. Empty when the caller's identity can't be confirmed."""
    identity = kb.verified_identity(request)
    if not identity or not identity.get("email"):
        return []
    rows = _load(request)
    email = identity["email"].lower()
    mine = {group_name(g) for g in identity.get("groups") or []}
    allowed = []
    if rows is not None:                                   # rules never readable here: only editors (below)
        for fid, r in rules(rows).items():
            if email in r["emails"] or mine & {group_name(g) for g in r["groups"]}:
                allowed.append(fid)
    if len(allowed) < len(FEATURES) and kb.is_editor(request):
        return list(FEATURES)
    return allowed


def has_feature(request, feature_id: str) -> bool:
    return check_feature(feature_id) in allowed_features(request)


# ── editor operations (all editor-only) ────────────────────────────────────────────────────────────────────
def admin_view(request) -> dict:
    kb._require_editor(request)
    rows = _load(request, fresh=True)
    if rows is None:
        raise kb.KBUnavailable("feature access rules unavailable")
    identity = kb.verified_identity(request) or {}
    mine = {group_name(g) for g in identity.get("groups") or []}
    email = (identity.get("email") or "").lower()
    table = rules(rows)
    return {"features": [
        {"id": fid, "label": meta["label"], "description": meta["description"],
         "groups": [{"value": g, "mine": group_name(g) in mine,
                     "default": not table[fid]["seeded"] and g in DEFAULT_GROUPS} for g in table[fid]["groups"]],
         "emails": [{"value": e, "mine": e == email} for e in table[fid]["emails"]]}
        for fid, meta in FEATURES.items()],
        "default_groups": list(DEFAULT_GROUPS), "refresh_minutes": max(1, SNAPSHOT_S // 60)}


def clean_value(value: str) -> tuple[str, str]:
    """('group' | 'email', cleaned value). Raises ValueError with a plain-English message."""
    v = str(value or "").strip()
    if not v:
        raise ValueError("Enter an AD group name or an email address.")
    if "@" in v:
        v = v.lower()
        if not kb._EMAIL_RE.match(v):
            raise ValueError("Enter a valid email address.")
        return "email", v
    m = re.match(r"(?i)^cn=([^,]+)", v)          # a pasted distinguished name: keep the group's short name
    v = (m.group(1) if m else v).strip()
    if not _GROUP_RE.match(v):
        raise ValueError("AD group names can use letters, numbers, spaces and . _ - & ( ) ' (up to 120 characters).")
    return "group", v


def _materialize(db, fid: str, rows: list[dict], email: str) -> None:
    """Write the default groups + the seeded marker the first time an editor changes this feature."""
    if any(r.get("feature_id") == fid and r.get("kind") == SEEDED for r in rows):
        return
    seed = [{"rule_key": rule_key(fid, SEEDED, ""), "feature_id": fid, "kind": SEEDED, "value": "",
             "added_by": email, "added_at": _now()}]
    seed += [{"rule_key": rule_key(fid, "group", g), "feature_id": fid, "kind": "group", "value": g,
              "added_by": "default", "added_at": _now()} for g in DEFAULT_GROUPS]
    kb._db_call(lambda: db.upsert_rows(T_ACCESS, seed, ["rule_key"]))


def add_access(request, feature_id: str, value: str) -> dict:
    db, email = kb._require_editor(request)
    fid = check_feature(feature_id)
    kind, v = clean_value(value)
    _ensure(db)
    rows = kb._db_call(lambda: db.query_rows(T_ACCESS, limit=2000))
    current = rules(rows)[fid]
    if len(current["groups"]) + len(current["emails"]) >= MAX_RULES:
        raise ValueError(f"A feature can have at most {MAX_RULES} groups and emails.")
    _materialize(db, fid, rows, email)
    kb._db_call(lambda: db.upsert_rows(T_ACCESS, [{"rule_key": rule_key(fid, kind, v), "feature_id": fid,
                                                    "kind": kind, "value": v, "added_by": email,
                                                    "added_at": _now()}], ["rule_key"]))
    _load(request, fresh=True)
    return {"feature_id": fid, "kind": kind, "value": v}


def remove_access(request, feature_id: str, kind: str, value: str) -> int:
    db, email = kb._require_editor(request)
    fid = check_feature(feature_id)
    if kind not in KINDS:
        raise ValueError("Kind must be 'group' or 'email'.")
    _ensure(db)
    rows = kb._db_call(lambda: db.query_rows(T_ACCESS, limit=2000))
    _materialize(db, fid, rows, email)
    key = rule_key(fid, kind, group_name(value) if kind == "group" else value)
    n = kb._db_call(lambda: db.delete_rows(T_ACCESS, [{"column": "rule_key", "op": "eq", "value": key}]))
    _load(request, fresh=True)                   # live at once on this pod; other pods within SNAPSHOT_S
    return n
