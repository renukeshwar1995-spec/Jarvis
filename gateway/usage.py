"""Per-user limits and usage counters (SQLite).

Daily token budget per user (UTC day) plus a simple requests-per-minute limit. One gateway replica with the database
on persistent storage (Azure Files) is enough for launch; move to Postgres when you need several replicas.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from gateway.config import settings

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_recent: dict[str, deque] = defaultdict(deque)


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        path = Path(settings().db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(path, check_same_thread=False)
        _conn.execute("""CREATE TABLE IF NOT EXISTS usage (
            user_id TEXT NOT NULL, day TEXT NOT NULL, alias TEXT NOT NULL,
            requests INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, day, alias))""")
        _conn.commit()
    return _conn


def reset_for_tests() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        _conn = None
        _recent.clear()


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def tokens_today(user_id: str) -> int:
    with _lock:
        row = _db().execute("SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage "
                            "WHERE user_id = ? AND day = ?", (user_id, _today())).fetchone()
    return int(row[0])


def check_limits(user_id: str) -> None:
    """Raise 429 when the user is over their per-minute or daily limit."""
    s = settings()
    if s.requests_per_minute:
        now = time.monotonic()
        with _lock:
            q = _recent[user_id]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= s.requests_per_minute:
                raise HTTPException(429, "Too many requests - wait a minute and try again.",
                                    headers={"Retry-After": "60"})
            q.append(now)
    if s.daily_token_limit and tokens_today(user_id) >= s.daily_token_limit:
        raise HTTPException(429, "You've reached today's Jarvis AI limit. It resets at midnight UTC.")


def record(user_id: str, alias: str, input_tokens: int, output_tokens: int) -> None:
    with _lock:
        _db().execute("""INSERT INTO usage (user_id, day, alias, requests, input_tokens, output_tokens)
                         VALUES (?, ?, ?, 1, ?, ?)
                         ON CONFLICT (user_id, day, alias) DO UPDATE SET requests = requests + 1,
                           input_tokens = input_tokens + excluded.input_tokens,
                           output_tokens = output_tokens + excluded.output_tokens""",
                      (user_id, _today(), alias, int(input_tokens or 0), int(output_tokens or 0)))
        _db().commit()
