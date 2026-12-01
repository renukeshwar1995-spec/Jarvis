"""Optional bearer-token resolution.

Jarvis runs as a single local user by default and needs no token. If you put it behind your own identity provider,
the caller's token is taken from (first non-empty wins):

1. ``Authorization`` header
2. ``AccessToken`` cookie
3. ``AUTH_TOKEN`` env var (``ACCESS_TOKEN`` is accepted too)

The ``Bearer `` prefix is stripped so callers always receive the raw token.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)


def resolve_token(request) -> str:
    """Return the caller's bare token. Raises RuntimeError when there is none (the normal local case)."""
    raw = (request.headers.get("Authorization") or request.headers.get("authorization") or "").strip()
    if not raw:
        raw = (request.cookies.get("AccessToken") or "").strip()
    if not raw:
        raw = (os.environ.get("AUTH_TOKEN") or os.environ.get("ACCESS_TOKEN") or "").strip()
    if not raw:
        log.debug("No auth token on the request (local single-user mode).")
        raise RuntimeError("No auth token found.")
    return raw[7:].strip() if raw.lower().startswith("bearer ") else raw


class BareTokenRequest:
    """Minimal request-like shim wrapping a bare access token (exposes ``.headers`` and ``.cookies``)."""

    def __init__(self, access_token: str) -> None:
        self.headers = {"Authorization": f"Bearer {access_token}"}
        self.cookies: dict = {}


def wrap_bare_token(token: str) -> BareTokenRequest:
    raw = (token or "").strip()
    if not raw:
        raise RuntimeError("No auth token found.")
    return BareTokenRequest(raw[7:].strip() if raw.lower().startswith("bearer ") else raw)
