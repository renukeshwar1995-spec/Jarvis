"""Local SQLite persistence with the same interface the app used for its hosted database.

The file lives at JARVIS_DB_PATH (default: ./data/jarvis.db) and is created on first use. Tables are created from
the column declarations passed to ensure_table(), so there are no migrations to run.

Usage:
    from common.db import PersistenceDBClient

    db = PersistenceDBClient()
    db.ensure_table("tasks", [
        {"name": "id",    "type": "INTEGER", "unique": True, "nullable": False},
        {"name": "title", "type": "TEXT",    "nullable": False},
        {"name": "done",  "type": "BOOLEAN", "nullable": False},
    ])
    db.insert_rows("tasks", [{"id": 1, "title": "Ship it", "done": False}])
    rows = db.query_rows("tasks", filters=[{"column": "done", "op": "eq", "value": False}])
    db.delete_rows("tasks", filters=[{"column": "id", "op": "eq", "value": 1}])

Filters are dicts {"column", "op", "value"} with op one of: eq, ne, gt, gte, lt, lte, in, not_in, like, is_null.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent
_lock = threading.RLock()
_conns: dict[str, sqlite3.Connection] = {}
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_OPS = {"eq": "=", "ne": "!=", "neq": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "like": "LIKE"}


class PersistenceDBError(Exception):
    """Raised for invalid requests (bad table/column names, missing tables, constraint errors)."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"[{status_code}] {detail}")


def _db_path() -> str:
    raw = os.environ.get("JARVIS_DB_PATH") or str(_ROOT / "data" / "jarvis.db")
    if raw != ":memory:":
        Path(raw).parent.mkdir(parents=True, exist_ok=True)
    return raw


def _conn() -> sqlite3.Connection:
    path = _db_path()
    with _lock:
        c = _conns.get(path)
        if c is None:
            c = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            _conns[path] = c
        return c


def _q(name: str) -> str:
    if not isinstance(name, str) or not _IDENT.match(name):
        raise PersistenceDBError(422, f"invalid identifier: {name!r}")
    return f'"{name.lower()}"'


def _to_sql(v: Any) -> Any:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return v


class PersistenceDBClient:
    """Synchronous SQLite client. Thread-safe (one shared connection, serialised by a lock)."""

    _AUTO_MIGRATE_STRATEGIES = ("none", "add")

    def __init__(self, app_id: str | None = None, environment: str | None = None, base_url: str | None = None) -> None:
        self.app_id = app_id or os.environ.get("APP_ID", "jarvis-local")

    # Auth is a no-op for a local file database; kept so existing call sites work unchanged.
    def _set_auth_token(self, request: Any) -> "PersistenceDBClient":
        return self

    def set_scheduler_auth(self) -> "PersistenceDBClient":
        return self

    # -- helpers --------------------------------------------------------------

    def _exec(self, sql: str, params: list | tuple = ()) -> sqlite3.Cursor:
        try:
            with _lock:
                return _conn().execute(sql, params)
        except sqlite3.IntegrityError as e:
            raise PersistenceDBError(409, str(e)) from e
        except sqlite3.OperationalError as e:
            status = 404 if "no such table" in str(e) else 422
            raise PersistenceDBError(status, str(e)) from e

    def _columns(self, table: str) -> dict[str, str]:
        rows = self._exec(f"PRAGMA table_info({_q(table)})").fetchall()
        return {r["name"]: (r["type"] or "TEXT").upper() for r in rows}

    def _from_sql(self, table: str, row: sqlite3.Row, types: dict[str, str]) -> dict:
        out = {}
        for k in row.keys():
            v = row[k]
            if v is not None and types.get(k) == "BOOLEAN":
                v = bool(v)
            out[k] = v
        return out

    @staticmethod
    def _where(filters: list[dict] | None) -> tuple[str, list]:
        if not filters:
            return "", []
        parts, params = [], []
        for f in filters:
            col, op, val = _q(f["column"]), str(f.get("op", "eq")).lower(), f.get("value")
            if op in ("in", "not_in"):
                vals = list(val or [])
                if not vals:
                    parts.append("0" if op == "in" else "1")
                    continue
                parts.append(f"{col} {'NOT IN' if op == 'not_in' else 'IN'} ({','.join('?' * len(vals))})")
                params += [_to_sql(v) for v in vals]
            elif op == "is_null":
                parts.append(f"{col} IS {'' if val in (None, True) else 'NOT '}NULL")
            elif op in ("eq", "ne", "neq") and val is None:
                parts.append(f"{col} IS {'NOT ' if op != 'eq' else ''}NULL")
            elif op in _OPS:
                parts.append(f"{col} {_OPS[op]} ?")
                params.append(_to_sql(val))
            else:
                raise PersistenceDBError(422, f"unsupported filter op: {op}")
        return " WHERE " + " AND ".join(parts), params

    # -- DDL ------------------------------------------------------------------

    def ensure_table(self, table_name: str, columns: list[dict], auto_migrate: str = "none") -> dict:
        if auto_migrate not in self._AUTO_MIGRATE_STRATEGIES:
            raise ValueError(f"auto_migrate must be one of {self._AUTO_MIGRATE_STRATEGIES}, got {auto_migrate!r}")
        live = self._columns(table_name)
        if not live:
            defs = []
            for c in columns:
                d = f"{_q(c['name'])} {str(c.get('type', 'TEXT')).upper()}"
                if c.get("unique") or c.get("primary_key"):
                    d += " UNIQUE"
                if c.get("nullable") is False:
                    d += " NOT NULL"
                defs.append(d)
            self._exec(f"CREATE TABLE IF NOT EXISTS {_q(table_name)} ({', '.join(defs)})")
        elif auto_migrate == "add":
            missing = [c for c in columns if c["name"].lower() not in live]
            if missing:
                self.alter_table(table_name, [{"action": "add", "column": c} for c in missing])
        return self.get_table(table_name)

    def list_tables(self) -> list[dict]:
        rows = self._exec("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        return [{"table_name": r["name"]} for r in rows]

    def get_table(self, table_name: str) -> dict:
        cols = self._columns(table_name)
        if not cols:
            raise PersistenceDBError(404, f"table {table_name} not found")
        return {"table_name": table_name.lower(), "column_defs": [{"name": k, "type": v} for k, v in cols.items()]}

    def alter_table(self, table_name: str, operations: list[dict]) -> dict:
        if not operations:
            raise ValueError("alter_table requires at least one operation.")
        t = _q(table_name)
        for op in operations:
            a = op.get("action")
            if a == "add":
                c = op["column"]
                self._exec(f"ALTER TABLE {t} ADD COLUMN {_q(c['name'])} {str(c.get('type', 'TEXT')).upper()}")
            elif a == "drop":
                self._exec(f"ALTER TABLE {t} DROP COLUMN {_q(op['column_name'])}")
            elif a == "rename":
                self._exec(f"ALTER TABLE {t} RENAME COLUMN {_q(op['old_name'])} TO {_q(op['new_name'])}")
            elif a == "modify":
                log.warning("alter_table(%s): 'modify' ignored (SQLite columns are dynamically typed)", table_name)
            else:
                raise PersistenceDBError(422, f"unsupported alter action: {a}")
        return self.get_table(table_name)

    def drop_table(self, table_name: str) -> dict:
        self._exec(f"DROP TABLE IF EXISTS {_q(table_name)}")
        return {"dropped": table_name}

    # -- DML ------------------------------------------------------------------

    def insert_rows(self, table_name: str, rows: list[dict]) -> int:
        n = 0
        for r in rows:
            cols = list(r)
            self._exec(f"INSERT INTO {_q(table_name)} ({','.join(_q(c) for c in cols)}) "
                       f"VALUES ({','.join('?' * len(cols))})", [_to_sql(r[c]) for c in cols])
            n += 1
        return n

    def query_rows(self, table_name: str, filters: list[dict] | None = None, columns: list[str] | None = None,
                   limit: int = 1000, offset: int = 0) -> list[dict]:
        types = self._columns(table_name)
        if not types:
            raise PersistenceDBError(404, f"table {table_name} not found")
        sel = ",".join(_q(c) for c in columns) if columns else "*"
        where, params = self._where(filters)
        rows = self._exec(f"SELECT {sel} FROM {_q(table_name)}{where} ORDER BY rowid LIMIT ? OFFSET ?",
                          [*params, int(limit), int(offset)]).fetchall()
        return [self._from_sql(table_name, r, types) for r in rows]

    def upsert_rows(self, table_name: str, rows: list[dict], conflict_columns: list[str],
                    update_columns: list[str] | None = None) -> int:
        if not conflict_columns:
            raise PersistenceDBError(422, "conflict_columns is required")
        t = _q(table_name)
        idx = "ux_" + table_name.lower() + "_" + "_".join(c.lower() for c in conflict_columns)
        self._exec(f"CREATE UNIQUE INDEX IF NOT EXISTS {_q(idx)} ON {t} ({','.join(_q(c) for c in conflict_columns)})")
        n = 0
        for r in rows:
            cols = list(r)
            upd = [c for c in (update_columns or cols) if c not in conflict_columns and c in r]
            set_sql = ",".join(f"{_q(c)}=excluded.{_q(c)}" for c in upd)
            action = f"DO UPDATE SET {set_sql}" if set_sql else "DO NOTHING"
            self._exec(f"INSERT INTO {t} ({','.join(_q(c) for c in cols)}) VALUES ({','.join('?' * len(cols))}) "
                       f"ON CONFLICT ({','.join(_q(c) for c in conflict_columns)}) {action}",
                       [_to_sql(r[c]) for c in cols])
            n += 1
        return n

    def update_rows(self, table_name: str, rows: list[dict], key_columns: list[str]) -> int:
        if not key_columns:
            raise PersistenceDBError(422, "key_columns is required")
        n = 0
        for r in rows:
            sets = [c for c in r if c not in key_columns]
            if not sets:
                continue
            where, params = self._where([{"column": k, "op": "eq", "value": r.get(k)} for k in key_columns])
            cur = self._exec(f"UPDATE {_q(table_name)} SET {','.join(f'{_q(c)}=?' for c in sets)}{where}",
                             [*(_to_sql(r[c]) for c in sets), *params])
            n += cur.rowcount
        return n

    def delete_rows(self, table_name: str, filters: list[dict]) -> int:
        if not filters:
            raise PersistenceDBError(422, "delete_rows requires at least one filter")
        where, params = self._where(filters)
        return self._exec(f"DELETE FROM {_q(table_name)}{where}", params).rowcount
