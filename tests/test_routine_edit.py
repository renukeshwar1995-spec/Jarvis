"""Editing routines: POST /api/routines with a routine_id updates only the associate's own routine, keeps its run
history and created date, and audits what changed."""
import os
import threading
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    """Fake Memory over one shared table keyed by routine_id alone, exactly like the real Postgres table."""
    table: dict[str, dict] = {
        "theirs": {"routine_id": "theirs", "user_id": "u2", "name": "Their routine", "description": "private",
                   "schedule": "", "level": 2, "enabled": True, "created_at": "2026-01-01T00:00:00",
                   "last_run_at": None, "last_result": None},
        "mine": {"routine_id": "mine", "user_id": "u1", "name": "Weekly CR", "description": "List PH4 changes",
                 "schedule": "Wednesdays 10:45", "level": 2, "enabled": False, "created_at": "2026-09-01T08:00:00",
                 "last_run_at": "2026-10-15T05:00:00", "last_result": "| CHG | Summary |"},
    }
    audits, audited = [], threading.Event()
    user = {"id": "u1"}

    class FakeMemory:
        def __init__(self, request, user_id):
            self.user_id = user_id

        def get_routine(self, routine_id):
            row = table.get(routine_id)
            return dict(row) if row and row["user_id"] == self.user_id else None

        def upsert_routine(self, routine):
            row = {"routine_id": routine.get("routine_id") or f"new{len(table)}", "user_id": self.user_id,
                   "name": routine["name"], "description": routine.get("description", ""),
                   "schedule": routine.get("schedule", ""), "level": int(routine.get("level", 2)),
                   "enabled": bool(routine.get("enabled", True)),
                   "created_at": routine.get("created_at") or "2026-10-20T10:00:00",
                   "last_run_at": routine.get("last_run_at"), "last_result": routine.get("last_result")}
            table[row["routine_id"]] = row                     # upsert on routine_id, like the real table
            return row

        def audit(self, intent, target="", approved=False, detail=None):
            audits.append((self.user_id, intent, target, detail))
            audited.set()

    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: types.SimpleNamespace(user_id=user["id"]))
    c = TestClient(jarvis.app)
    c.table, c.audits, c.audited, c.user = table, audits, audited, user
    return c


def _edit(client, **changes):
    body = {"routine_id": "mine", "name": "Weekly CR", "description": "List PH4 changes",
            "schedule": "Wednesdays 10:45", "level": 2, "enabled": False, **changes}
    return client.post("/api/routines", json=body)


def test_edit_updates_the_inputs(client):
    r = _edit(client, name="  Weekly change tracker ", description="List PH4 and PH5 changes. Save as Excel.",
              schedule="weekdays 9am")
    assert r.status_code == 200
    row = client.table["mine"]
    assert (row["name"], row["description"], row["schedule"]) == (
        "Weekly change tracker", "List PH4 and PH5 changes. Save as Excel.", "weekdays 9am")


def test_edit_keeps_run_history_created_date_and_reminder_state(client):
    _edit(client, description="New instructions", created_at="1999-01-01T00:00:00")   # client can't rewrite history
    row = client.table["mine"]
    assert row["created_at"] == "2026-09-01T08:00:00"
    assert row["last_run_at"] == "2026-10-15T05:00:00" and row["last_result"] == "| CHG | Summary |"
    assert row["enabled"] is False and row["user_id"] == "u1"


def test_edit_is_audited_with_what_changed(client):
    _edit(client, description="New instructions", schedule="daily 17:00")
    assert client.audited.wait(3)
    assert client.audits == [("u1", "routine_updated", "Weekly CR", {"changed": ["description", "schedule"]})]


def test_reminder_toggle_still_works_and_is_audited(client):
    r = client.post("/api/routines", json={**client.table["mine"], "enabled": True, "due": False, "slot": "x"})
    assert r.status_code == 200 and client.table["mine"]["enabled"] is True
    assert client.audited.wait(3) and client.audits[0][3] == {"changed": ["enabled"]}


def test_saving_without_changes_writes_no_audit(client):
    assert _edit(client).status_code == 200
    assert not client.audited.wait(0.5)


def test_cannot_edit_someone_elses_routine(client):
    r = client.post("/api/routines", json={"routine_id": "theirs", "name": "Hijacked", "description": "x"})
    assert r.status_code == 404
    assert client.table["theirs"]["user_id"] == "u2" and client.table["theirs"]["name"] == "Their routine"


def test_editing_a_removed_routine_is_a_404_not_a_new_one(client):
    r = client.post("/api/routines", json={"routine_id": "gone", "name": "Ghost"})
    assert r.status_code == 404 and "gone" not in client.table


def test_new_routine_still_works(client):
    r = client.post("/api/routines", json={"name": " Daily digest ", "description": "Summarise", "schedule": ""})
    assert r.status_code == 200
    row = client.table[r.json()["routine_id"]]
    assert row["name"] == "Daily digest" and row["user_id"] == "u1" and row["last_result"] is None


@pytest.mark.parametrize("bad", [{"name": "   "}, {"name": "x" * 121}, {"description": "x" * 8001},
                                 {"schedule": "x" * 121}, {"level": 7}])
def test_invalid_input_is_rejected_and_nothing_changes(client, bad):
    before = dict(client.table["mine"])
    assert _edit(client, **bad).status_code == 422
    assert client.table["mine"] == before
