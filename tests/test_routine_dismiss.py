"""Closing a routine's 'due' reminder with the x: no run, quiet until the next scheduled slot, only your own routine."""
import os
import threading
import types
from datetime import datetime, timedelta, timezone

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import memory, routines  # noqa: E402


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


@pytest.fixture
def slot():
    """A daily routine whose latest slot was an hour ago (UTC, tz offset 0)."""
    s = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(second=0, microsecond=0)
    return s, {"name": "Daily digest", "schedule": f"daily {s.hour:02d}:{s.minute:02d}", "enabled": True}


# ── due status ───────────────────────────────────────────────────────────────────────────────────────────

def test_unrun_slot_is_due(slot):
    _, r = slot
    assert routines.due_status(r, 0)["due"] is True


def test_dismissed_after_the_slot_is_not_due(slot):
    s, r = slot
    assert routines.due_status({**r, "dismissed_at": _iso(s + timedelta(minutes=5))}, 0)["due"] is False


def test_dismissing_an_earlier_slot_does_not_silence_this_one(slot):
    s, r = slot
    assert routines.due_status({**r, "dismissed_at": _iso(s - timedelta(days=1))}, 0)["due"] is True


def test_running_still_clears_it_and_old_runs_still_do_not(slot):
    s, r = slot
    assert routines.due_status({**r, "last_run_at": _iso(s + timedelta(minutes=1))}, 0)["due"] is False
    assert routines.due_status({**r, "last_run_at": _iso(s - timedelta(days=1)),
                                "dismissed_at": _iso(s - timedelta(hours=2))}, 0)["due"] is True


def test_dismissal_respects_the_associates_time_zone(slot):
    s, r = slot      # same instant, viewed from IST: the slot moves, the stored UTC timestamps don't
    ist = 330
    local = s + timedelta(minutes=ist)
    r = {**r, "schedule": f"daily {local.hour:02d}:{local.minute:02d}"}
    assert routines.due_status(r, ist)["due"] is True
    assert routines.due_status({**r, "dismissed_at": _iso(s + timedelta(minutes=5))}, ist)["due"] is False


def test_unreadable_dismissed_at_is_ignored(slot):
    _, r = slot
    assert routines.due_status({**r, "dismissed_at": "not a date"}, 0)["due"] is True


# ── storage: the real Memory code keeps dismissed_at, and dismissing never touches the run history ──────────

def test_memory_dismiss_keeps_run_history_and_sets_dismissed_at(monkeypatch):
    written = []
    m = memory.Memory.__new__(memory.Memory)
    m.user_id, m.ok = "u1", True
    m.db = types.SimpleNamespace(upsert_rows=lambda table, rows, keys: written.extend(rows))
    m.dismiss_routine_reminder({"routine_id": "r1", "name": "Weekly CR", "schedule": "Wednesdays 10:45",
                                "level": 2, "enabled": True, "created_at": "2026-09-01T08:00:00",
                                "last_run_at": "2026-10-15T05:00:00", "last_result": "| CHG |"})
    row = written[0]
    assert row["dismissed_at"] and row["last_run_at"] == "2026-10-15T05:00:00" and row["last_result"] == "| CHG |"
    assert row["user_id"] == "u1" and row["routine_id"] == "r1"
    m.upsert_routine({**row, "name": "Renamed"})                 # a later save keeps the dismissal
    assert written[1]["dismissed_at"] == row["dismissed_at"]


# ── endpoint ─────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    table = {
        "mine": {"routine_id": "mine", "user_id": "u1", "name": "Weekly CR", "description": "List PH4 changes",
                 "schedule": "Wednesdays 10:45", "level": 2, "enabled": True, "created_at": "2026-09-01T08:00:00",
                 "last_run_at": "2026-10-15T05:00:00", "last_result": "| CHG |", "dismissed_at": None},
        "theirs": {"routine_id": "theirs", "user_id": "u2", "name": "Their routine", "description": "private",
                   "schedule": "daily 9am", "level": 2, "enabled": True, "created_at": "2026-01-01T00:00:00",
                   "last_run_at": None, "last_result": None, "dismissed_at": None},
    }
    audits, audited = [], threading.Event()

    class FakeMemory:
        def __init__(self, request, user_id):
            self.user_id = user_id

        def get_routine(self, routine_id):
            row = table.get(routine_id)
            return dict(row) if row and row["user_id"] == self.user_id else None

        def upsert_routine(self, routine):
            table[routine["routine_id"]] = {**routine, "user_id": self.user_id}
            return table[routine["routine_id"]]

        def dismiss_routine_reminder(self, routine):
            self.upsert_routine({**routine, "dismissed_at": "2026-10-21T06:00:00"})

        def audit(self, intent, target="", approved=False, detail=None):
            audits.append((self.user_id, intent, target))
            audited.set()

    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: types.SimpleNamespace(user_id="u1"))
    c = TestClient(jarvis.app)
    c.table, c.audits, c.audited = table, audits, audited
    return c


def test_dismiss_marks_only_the_reminder_and_is_audited(client, monkeypatch):
    ran = []
    monkeypatch.setattr(jarvis.routines, "run_routine", lambda *a, **k: ran.append(1))
    r = client.post("/api/routines/mine/dismiss")
    assert r.status_code == 200 and r.json() == {"ok": True}
    row = client.table["mine"]
    assert row["dismissed_at"] == "2026-10-21T06:00:00"
    assert row["last_run_at"] == "2026-10-15T05:00:00" and row["last_result"] == "| CHG |" and not ran   # not run
    assert client.audited.wait(3) and client.audits == [("u1", "routine_reminder_dismissed", "Weekly CR")]


def test_cannot_dismiss_someone_elses_or_a_missing_routine(client):
    assert client.post("/api/routines/theirs/dismiss").status_code == 404
    assert client.post("/api/routines/gone/dismiss").status_code == 404
    assert client.table["theirs"]["dismissed_at"] is None and "gone" not in client.table


def test_editing_a_routine_keeps_its_dismissal(client):
    client.post("/api/routines/mine/dismiss")
    body = {k: client.table["mine"][k] for k in ("routine_id", "name", "description", "schedule", "level", "enabled")}
    assert client.post("/api/routines", json={**body, "description": "List PH4 and PH5"}).status_code == 200
    assert client.table["mine"]["dismissed_at"] == "2026-10-21T06:00:00"
