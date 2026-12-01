"""Local SQLite persistence (common.db): same interface the services use."""
import pytest

from common.db import PersistenceDBClient, PersistenceDBError

COLS = [
    {"name": "id", "type": "TEXT", "unique": True, "nullable": False},
    {"name": "user_id", "type": "TEXT", "nullable": False},
    {"name": "done", "type": "BOOLEAN", "nullable": True},
    {"name": "n", "type": "INTEGER", "nullable": True},
]


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DB_PATH", str(tmp_path / "t.db"))
    d = PersistenceDBClient()._set_auth_token(None)
    d.ensure_table("t", COLS)
    return d


def eq(col, val):
    return [{"column": col, "op": "eq", "value": val}]


def test_insert_query_update_delete_round_trip(db):
    assert db.insert_rows("t", [{"id": "a", "user_id": "u1", "done": False, "n": 1},
                                {"id": "b", "user_id": "u2", "done": True, "n": 2}]) == 2
    rows = db.query_rows("t", eq("user_id", "u1"))
    assert rows == [{"id": "a", "user_id": "u1", "done": False, "n": 1}]          # BOOLEAN comes back as bool
    assert db.update_rows("t", [{"id": "a", "done": True}], key_columns=["id"]) == 1
    assert db.query_rows("t", eq("id", "a"))[0]["done"] is True
    assert db.delete_rows("t", eq("user_id", "u2")) == 1
    assert [r["id"] for r in db.query_rows("t")] == ["a"]


def test_upsert_inserts_then_updates(db):
    db.upsert_rows("t", [{"id": "a", "user_id": "u1", "n": 1}], conflict_columns=["id"])
    db.upsert_rows("t", [{"id": "a", "user_id": "u1", "n": 5}], conflict_columns=["id"])
    assert [r["n"] for r in db.query_rows("t")] == [5]


def test_ensure_table_is_idempotent_and_auto_adds_columns(db):
    db.ensure_table("t", COLS)
    live = db.ensure_table("t", COLS + [{"name": "extra", "type": "TEXT"}], auto_migrate="add")
    assert "extra" in [c["name"] for c in live["column_defs"]]


def test_unique_violation_and_unsafe_input_raise(db):
    db.insert_rows("t", [{"id": "a", "user_id": "u"}])
    with pytest.raises(PersistenceDBError) as e:
        db.insert_rows("t", [{"id": "a", "user_id": "u"}])
    assert e.value.status_code == 409
    with pytest.raises(PersistenceDBError):
        db.query_rows("t", [{"column": "id; DROP TABLE t", "op": "eq", "value": 1}])
    with pytest.raises(PersistenceDBError):
        db.delete_rows("t", [])                                                  # never a full-table delete
    with pytest.raises(PersistenceDBError) as e:
        db.query_rows("missing")
    assert e.value.status_code == 404
