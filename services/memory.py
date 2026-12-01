"""Per-associate persistent memory for Jarvis (Persistence Manager / managed Postgres).

Every row is scoped by ``user_id`` so each associate has their own private
Jarvis — conversations, tasks, routines (trust levels) and an audit trail
(blueprint §5.6). Tables are created lazily on the first real request.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone

from common.db import PersistenceDBClient, PersistenceDBError

log = logging.getLogger("jarvis.memory")

_PREFIX = "local_" if os.getenv("LOCAL_DEV", "").lower() in ("1", "true", "yes") else ""
T_MESSAGES = f"{_PREFIX}jarvis_messages"
T_CONVOS = f"{_PREFIX}jarvis_conversations"
T_TASKS = f"{_PREFIX}jarvis_tasks"
T_ROUTINES = f"{_PREFIX}jarvis_routines"
T_AUDIT = f"{_PREFIX}jarvis_audit"

# Messages saved before conversations existed have no conversation_id; they're shown as one
# "Earlier conversation" under this reserved id, so nothing is lost.
LEGACY_CONVO = "legacy"

_SCHEMAS = {
    T_MESSAGES: [
        {"name": "msg_id", "type": "TEXT", "unique": True, "nullable": False},
        {"name": "user_id", "type": "TEXT", "nullable": False},
        {"name": "role", "type": "TEXT", "nullable": False},
        {"name": "content", "type": "TEXT", "nullable": False},
        {"name": "created_at", "type": "DATETIME", "nullable": False},
        {"name": "conversation_id", "type": "TEXT", "nullable": True},   # added: null = legacy
    ],
    T_CONVOS: [
        {"name": "conversation_id", "type": "TEXT", "unique": True, "nullable": False},
        {"name": "user_id", "type": "TEXT", "nullable": False},
        {"name": "title", "type": "TEXT", "nullable": False},
        {"name": "created_at", "type": "DATETIME", "nullable": False},
        {"name": "updated_at", "type": "TEXT", "nullable": False},
        {"name": "message_count", "type": "INTEGER", "nullable": False},
    ],
    T_TASKS: [
        {"name": "task_id", "type": "TEXT", "unique": True, "nullable": False},
        {"name": "user_id", "type": "TEXT", "nullable": False},
        {"name": "title", "type": "TEXT", "nullable": False},
        {"name": "source", "type": "TEXT", "nullable": True},
        {"name": "priority", "type": "TEXT", "nullable": True},
        {"name": "due", "type": "TEXT", "nullable": True},
        {"name": "done", "type": "BOOLEAN", "nullable": False},
        {"name": "created_at", "type": "DATETIME", "nullable": False},
    ],
    T_ROUTINES: [
        {"name": "routine_id", "type": "TEXT", "unique": True, "nullable": False},
        {"name": "user_id", "type": "TEXT", "nullable": False},
        {"name": "name", "type": "TEXT", "nullable": False},
        {"name": "description", "type": "TEXT", "nullable": True},
        {"name": "schedule", "type": "TEXT", "nullable": True},
        {"name": "level", "type": "INTEGER", "nullable": False},
        {"name": "enabled", "type": "BOOLEAN", "nullable": False},
        {"name": "created_at", "type": "DATETIME", "nullable": False},
        {"name": "last_run_at", "type": "TEXT", "nullable": True},
        {"name": "last_result", "type": "TEXT", "nullable": True},
        {"name": "dismissed_at", "type": "TEXT", "nullable": True},     # reminder closed with the x (not run)
    ],
    T_AUDIT: [
        {"name": "audit_id", "type": "TEXT", "unique": True, "nullable": False},
        {"name": "user_id", "type": "TEXT", "nullable": False},
        {"name": "intent", "type": "TEXT", "nullable": False},
        {"name": "target", "type": "TEXT", "nullable": True},
        {"name": "approved", "type": "BOOLEAN", "nullable": False},
        {"name": "detail", "type": "TEXT", "nullable": True},
        {"name": "created_at", "type": "DATETIME", "nullable": False},
    ],
}

_ready = False
_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Memory:
    """Thin per-request façade. All methods swallow DB errors and degrade gracefully."""

    def __init__(self, request, user_id: str):
        self.user_id = user_id
        self.db = PersistenceDBClient()._set_auth_token(request)
        self.ok = True
        global _ready
        if not _ready:
            with _lock:
                if not _ready:
                    try:
                        # one-time per pod: check all tables in parallel (was ~12 s sequentially)
                        from concurrent.futures import ThreadPoolExecutor
                        with ThreadPoolExecutor(max_workers=len(_SCHEMAS)) as ex:
                            list(ex.map(lambda kv: self.db.ensure_table(kv[0], kv[1], auto_migrate="add"), _SCHEMAS.items()))
                        _ready = True
                    except Exception as e:
                        log.warning("Memory unavailable (ensure_table): %s", e)
                        self.ok = False

    def _mine(self):
        return [{"column": "user_id", "op": "eq", "value": self.user_id}]

    def _safe(self, fn, default):
        if not self.ok:
            return default
        try:
            return fn()
        except (PersistenceDBError, Exception) as e:
            log.warning("Memory op failed: %s", e)
            return default

    # ── conversations ──
    def _all_messages(self) -> list[dict]:
        rows = self._safe(lambda: self.db.query_rows(T_MESSAGES, self._mine(), limit=5000), [])
        rows.sort(key=lambda r: str(r.get("created_at")))
        return rows

    @staticmethod
    def _cid(row: dict) -> str:
        return row.get("conversation_id") or LEGACY_CONVO

    @staticmethod
    def make_title(text: str) -> str:
        t = " ".join((text or "").split())
        return (t[:57].rstrip() + "...") if len(t) > 60 else (t or "New conversation")

    def add_message(self, role: str, content: str, conversation_id: str | None = None):
        row = {"msg_id": uuid.uuid4().hex, "user_id": self.user_id, "role": role,
               "content": content[:20000], "created_at": _now()}
        if conversation_id and conversation_id != LEGACY_CONVO:
            row["conversation_id"] = conversation_id
        return self._safe(lambda: self.db.insert_rows(T_MESSAGES, [row]), 0)

    def touch_conversation(self, conversation_id: str, first_message: str, added: int) -> None:
        """Create the conversation record on its first message; bump updated_at / count afterwards."""
        if not conversation_id or conversation_id == LEGACY_CONVO:
            return
        existing = self.get_conversation(conversation_id)
        row = {"conversation_id": conversation_id, "user_id": self.user_id,
               "title": existing["title"] if existing else self.make_title(first_message),
               "created_at": existing["created_at"] if existing else _now(), "updated_at": _now(),
               "message_count": int(existing.get("message_count") or 0) + added if existing else added}
        self._safe(lambda: self.db.upsert_rows(T_CONVOS, [row], ["conversation_id"]), 0)

    def get_conversation(self, conversation_id: str) -> dict | None:
        rows = self._safe(lambda: self.db.query_rows(
            T_CONVOS, self._mine() + [{"column": "conversation_id", "op": "eq", "value": conversation_id}], limit=1), [])
        return rows[0] if rows else None

    def conversations(self) -> list[dict]:
        """Newest first. Includes the legacy bucket if pre-conversation messages exist."""
        rows = self._safe(lambda: self.db.query_rows(T_CONVOS, self._mine(), limit=500), [])
        out = [{"id": r["conversation_id"], "title": r["title"], "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]), "message_count": int(r.get("message_count") or 0)} for r in rows]
        legacy = [m for m in self._all_messages() if not m.get("conversation_id")]
        if legacy:
            first_q = next((m["content"] for m in legacy if m["role"] == "user"), "")
            out.append({"id": LEGACY_CONVO, "title": "Earlier conversation: " + self.make_title(first_q)[:40],
                        "created_at": str(legacy[0]["created_at"]), "updated_at": str(legacy[-1]["created_at"]),
                        "message_count": len(legacy)})
        out.sort(key=lambda c: c["updated_at"], reverse=True)
        return out

    def history(self, conversation_id: str | None, limit: int = 40) -> list[dict]:
        """Messages of ONE conversation (oldest first). None/empty -> a brand-new chat with no history."""
        if not conversation_id:
            return []
        if conversation_id == LEGACY_CONVO:
            rows = [r for r in self._all_messages() if not r.get("conversation_id")]
        else:   # let the database filter: only this conversation's rows come back
            rows = self._safe(lambda: self.db.query_rows(T_MESSAGES, self._mine() + [
                {"column": "conversation_id", "op": "eq", "value": conversation_id}], limit=1000), [])
            rows.sort(key=lambda r: str(r.get("created_at")))
        return [{"role": r["role"], "content": r["content"]} for r in rows[-limit:]]

    def delete_conversation(self, conversation_id: str) -> int:
        """Delete one conversation and only its messages (always scoped to this associate)."""
        if conversation_id == LEGACY_CONVO:
            ids = [r["msg_id"] for r in self._all_messages() if not r.get("conversation_id")]
            n = 0
            for mid in ids:   # no IS NULL filter in the API: delete legacy rows one by one
                n += self._safe(lambda mid=mid: self.db.delete_rows(
                    T_MESSAGES, self._mine() + [{"column": "msg_id", "op": "eq", "value": mid}]), 0)
            return n
        n = self._safe(lambda: self.db.delete_rows(
            T_MESSAGES, self._mine() + [{"column": "conversation_id", "op": "eq", "value": conversation_id}]), 0)
        self._safe(lambda: self.db.delete_rows(
            T_CONVOS, self._mine() + [{"column": "conversation_id", "op": "eq", "value": conversation_id}]), 0)
        return n

    # ── tasks ──
    def tasks(self) -> list[dict]:
        rows = self._safe(lambda: self.db.query_rows(T_TASKS, self._mine(), limit=500), [])
        rows.sort(key=lambda r: (bool(r.get("done")), str(r.get("created_at"))))
        return rows

    def add_task(self, title: str, source: str = "manual", priority: str = "normal", due: str | None = None) -> dict:
        row = {"task_id": uuid.uuid4().hex, "user_id": self.user_id, "title": title[:500], "source": source,
               "priority": priority, "due": due, "done": False, "created_at": _now()}
        self._safe(lambda: self.db.insert_rows(T_TASKS, [row]), 0)
        return row

    def set_task_done(self, task_id: str, done: bool):
        return self._safe(lambda: self.db.update_rows(
            T_TASKS, [{"task_id": task_id, "user_id": self.user_id, "done": done}], ["task_id", "user_id"]), 0)

    def delete_task(self, task_id: str):
        return self._safe(lambda: self.db.delete_rows(
            T_TASKS, self._mine() + [{"column": "task_id", "op": "eq", "value": task_id}]), 0)

    # ── routines (trust model) ──
    def routines(self) -> list[dict]:
        return self._safe(lambda: self.db.query_rows(T_ROUTINES, self._mine(), limit=200), [])

    def upsert_routine(self, routine: dict) -> dict:
        row = {"routine_id": routine.get("routine_id") or uuid.uuid4().hex, "user_id": self.user_id,
               "name": routine["name"], "description": routine.get("description", ""),
               "schedule": routine.get("schedule", ""), "level": int(routine.get("level", 2)),
               "enabled": bool(routine.get("enabled", True)), "created_at": routine.get("created_at") or _now(),
               "last_run_at": routine.get("last_run_at"), "last_result": routine.get("last_result"),
               "dismissed_at": routine.get("dismissed_at")}
        self._safe(lambda: self.db.upsert_rows(T_ROUTINES, [row], ["routine_id"]), 0)
        return row

    def get_routine(self, routine_id: str) -> dict | None:
        rows = self._safe(lambda: self.db.query_rows(
            T_ROUTINES, self._mine() + [{"column": "routine_id", "op": "eq", "value": routine_id}], limit=1), [])
        return rows[0] if rows else None

    def delete_routine(self, routine_id: str) -> int:
        # scoped by user_id so an associate can only ever delete their own routines
        return self._safe(lambda: self.db.delete_rows(
            T_ROUTINES, self._mine() + [{"column": "routine_id", "op": "eq", "value": routine_id}]), 0)

    def record_routine_run(self, routine: dict, result: str) -> None:
        self.upsert_routine({**routine, "last_run_at": _now(), "last_result": result[:20000]})

    def dismiss_routine_reminder(self, routine: dict) -> None:
        """The associate closed the 'due' reminder without running it: quiet until the next scheduled slot."""
        self.upsert_routine({**routine, "dismissed_at": _now()})

    # ── audit (blueprint §5.6) ──
    def audit(self, intent: str, target: str = "", approved: bool = False, detail: dict | None = None):
        return self._safe(lambda: self.db.insert_rows(T_AUDIT, [{
            "audit_id": uuid.uuid4().hex, "user_id": self.user_id, "intent": intent, "target": target[:300],
            "approved": approved, "detail": json.dumps(detail or {})[:4000], "created_at": _now()}]), 0)

    def audit_log(self, limit: int = 50) -> list[dict]:
        rows = self._safe(lambda: self.db.query_rows(T_AUDIT, self._mine(), limit=500), [])
        rows.sort(key=lambda r: str(r.get("created_at")), reverse=True)
        return rows[:limit]
