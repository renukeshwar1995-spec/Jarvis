"""Direct Microsoft Graph client (personal Microsoft 365 / Outlook.com account or your own Entra ID app).

Configuration (.env):
    MS_GRAPH_TOKEN     - a delegated access token for https://graph.microsoft.com (e.g. copied from Graph Explorer
                         at https://developer.microsoft.com/graph/graph-explorer, or issued by your own app
                         registration). Tokens expire after about an hour; paste a new one and restart, or leave it
                         blank to run Microsoft 365 features on demo data.
    MS_GRAPH_BASE_URL  - optional, defaults to https://graph.microsoft.com/v1.0

Usage::

    from common.msgraph import graph_request, check_connection
    resp = graph_request(request, "GET", "me/messages", params={"$top": "10"})
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

from common.tls import ca_verify

log = logging.getLogger(__name__)

_MAX_RETRIES = 3
_BACKOFF_SECONDS = [1, 2, 4]
_http_client = httpx.Client(timeout=30, verify=ca_verify())

GRAPH_EXPLORER_URL = "https://developer.microsoft.com/graph/graph-explorer"


class MSGraphError(Exception):
    """Non-success response from Microsoft Graph (401 = no/expired token)."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"[{status_code}] {detail}")


def _base() -> str:
    return (os.environ.get("MS_GRAPH_BASE_URL") or "https://graph.microsoft.com/v1.0").rstrip("/")


def _token() -> str:
    """The signed-in user's token (Connect Microsoft 365), else a pasted MS_GRAPH_TOKEN (developer fallback)."""
    from common import ms_auth
    if ms_auth.configured():
        tok = ms_auth.graph_token()
        if tok:
            return tok
    tok = (os.environ.get("MS_GRAPH_TOKEN") or "").strip()
    return tok[7:].strip() if tok.lower().startswith("bearer ") else tok


def _raise_on_error(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    try:
        err = resp.json().get("error", {})
        detail = err.get("message") if isinstance(err, dict) else str(err)
    except Exception:
        detail = resp.text
    raise MSGraphError(resp.status_code, str(detail or resp.text))


def graph_request_with_token(access_token: str, method: str, path: str, *, params: dict | None = None,
                             content: bytes | None = None, headers: dict | None = None) -> httpx.Response:
    if not access_token:
        raise MSGraphError(401, "Microsoft 365 isn't connected: set MS_GRAPH_TOKEN in .env.")
    url = path if path.startswith("https://") else f"{_base()}/{path.lstrip('/')}"
    merged = {"Authorization": f"Bearer {access_token}", **(headers or {})}
    resp = None
    for attempt in range(_MAX_RETRIES + 1):
        resp = _http_client.request(method.upper(), url, headers=merged, params=params, content=content)
        if resp.status_code not in (429, 502, 503, 504) or attempt == _MAX_RETRIES:
            break
        delay = int(resp.headers.get("Retry-After") or _BACKOFF_SECONDS[attempt])
        log.warning("Microsoft Graph returned %d (attempt %d); retrying in %ds", resp.status_code, attempt + 1, delay)
        time.sleep(delay)
    _raise_on_error(resp)  # type: ignore[arg-type]
    return resp  # type: ignore[return-value]


def graph_request(request: Any, method: str, path: str, *, params: dict | None = None, content: bytes | None = None,
                  headers: dict | None = None, ensure_connected: bool = True) -> httpx.Response:
    """Call any Microsoft Graph v1.0 path (e.g. ``"me/messages"``) with the configured token."""
    return graph_request_with_token(_token(), method, path, params=params, content=content, headers=headers)


def check_connection(request: Any) -> dict:
    """{"connected", "upn", "reauth_required"}: connected when MS_GRAPH_TOKEN is set and accepted by Graph."""
    if not _token():
        from common import ms_auth
        signed_in_before = ms_auth.configured() and ms_auth.account() is not None
        return {"connected": False, "upn": None, "reauth_required": signed_in_before}
    try:
        me = graph_request(request, "GET", "me", params={"$select": "userPrincipalName,mail"}).json()
        return {"connected": True, "upn": me.get("userPrincipalName") or me.get("mail"), "reauth_required": False}
    except MSGraphError as e:
        if e.status_code == 401:
            return {"connected": False, "upn": None, "reauth_required": True}
        raise


def callback_url(request: Any) -> str:
    """Where Microsoft sends the user back after sign-in. Always 'localhost' (that is what the app registration
    allows for desktop apps, on any port)."""
    port = getattr(getattr(request, "url", None), "port", None) or int(os.environ.get("JARVIS_PORT", "8081"))
    return f"http://localhost:{port}/auth/callback"


def get_connect_url(request: Any, return_url: str, kind: str = "work") -> str:
    """Microsoft sign-in URL when the app registration is configured; otherwise Graph Explorer, to copy a token
    into MS_GRAPH_TOKEN by hand (developer fallback)."""
    from common import ms_auth
    if ms_auth.configured():
        return ms_auth.start_login(kind, callback_url(request))
    return os.environ.get("MS_GRAPH_CONNECT_URL") or GRAPH_EXPLORER_URL


def disconnect(request: Any) -> None:
    """Sign out of Microsoft and forget any pasted token for this process."""
    from common import ms_auth
    ms_auth.sign_out()
    os.environ.pop("MS_GRAPH_TOKEN", None)
