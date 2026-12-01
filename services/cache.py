"""Tiny per-user, in-process TTL cache.

Used only to avoid re-fetching the same read-only data (Microsoft 365 status/profile, chat context)
on every chat turn. It's a performance cache, not storage: each pod keeps its own copy for seconds
to minutes, and anything that changes the data calls ``invalidate`` so the next read is fresh.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

_store: dict[tuple[str, str], tuple[float, Any]] = {}
_lock = threading.Lock()
_MAX = 5000


def get_or_set(user_id: str, key: str, ttl: float, producer: Callable[[], Any], keep: Callable[[Any], bool] = lambda v: True):
    """Return the cached value, or call ``producer`` and cache it for ``ttl`` seconds if ``keep(value)``."""
    now = time.monotonic()
    with _lock:
        hit = _store.get((user_id, key))
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    if keep(value):
        with _lock:
            if len(_store) > _MAX:   # crude bound: drop expired entries, then oldest
                for k in [k for k, (exp, _) in _store.items() if exp <= now] or list(_store)[: _MAX // 5]:
                    _store.pop(k, None)
            _store[(user_id, key)] = (now + ttl, value)
    return value


def invalidate(user_id: str, *keys: str) -> None:
    """Drop the given keys for this user (all of the user's keys if none given)."""
    with _lock:
        for k in [k for k in _store if k[0] == user_id and (not keys or k[1] in keys)]:
            _store.pop(k, None)


def invalidate_prefix(user_id: str, prefix: str) -> None:
    with _lock:
        for k in [k for k in _store if k[0] == user_id and k[1].startswith(prefix)]:
            _store.pop(k, None)
