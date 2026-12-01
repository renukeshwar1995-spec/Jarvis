"""Microsoft sign-in for the desktop app (MSAL, authorization code flow with PKCE, no client secret).

One sign-in gives Jarvis two things:
  * a Microsoft Graph token for the user's own mail, calendar, Teams and files, and
  * a token for the Jarvis Gateway (api://<client id>/access_as_user), which is how the gateway knows who is asking.

Tokens never leave this PC except to Microsoft and (the gateway token only) the Jarvis Gateway. They are cached
encrypted with Windows DPAPI in the data directory and refreshed silently, so users sign in once.

Settings (normally shipped in jarvis_config.json):
    JARVIS_CLIENT_ID      Application (client) ID of the Jarvis app registration (multi-tenant + personal accounts).
    JARVIS_GATEWAY_SCOPE  Optional; defaults to api://<client id>/access_as_user.
    JARVIS_AUTHORITY      Optional; defaults to https://login.microsoftonline.com/common.

Entra app registration needs the redirect URI  http://localhost/auth/callback  under "Mobile and desktop
applications" (any port on localhost is accepted for that platform).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from typing import Any

from common.app_config import data_dir

log = logging.getLogger("jarvis.ms_auth")

MSA_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"      # the tenant ID every personal Microsoft account has

# Graph permissions. Personal accounts can't grant Teams chat or SharePoint permissions, so they get a smaller set.
SCOPES_PERSONAL = ["User.Read", "Mail.ReadWrite", "Mail.Send", "Calendars.ReadWrite", "Files.Read.All"]
SCOPES_WORK = SCOPES_PERSONAL + ["User.ReadBasic.All", "Chat.ReadWrite", "Sites.Read.All"]

_lock = threading.RLock()
_app = None
_cache = None
_flows: dict[str, tuple[float, dict, str]] = {}     # state -> (created, MSAL flow, account kind)
_FLOW_TTL = 900


def client_id() -> str:
    return (os.environ.get("JARVIS_CLIENT_ID") or "").strip()


def configured() -> bool:
    return bool(client_id())


def gateway_scope() -> str:
    return (os.environ.get("JARVIS_GATEWAY_SCOPE") or f"api://{client_id()}/access_as_user").strip()


def _profile_path():
    return data_dir() / "ms_account.json"


def _profile() -> dict:
    try:
        return json.loads(_profile_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _build_cache():
    """Encrypted token cache (DPAPI on Windows). Falls back to a plain file where encryption isn't available."""
    from msal_extensions import FilePersistence, PersistedTokenCache, build_encrypted_persistence
    path = str(data_dir() / "msal_cache.bin")
    try:
        persistence = build_encrypted_persistence(path)
    except Exception as e:                       # e.g. Linux without a keyring (development only)
        log.warning("Token cache encryption unavailable (%s); using a plain file", e)
        persistence = FilePersistence(path)
    return PersistedTokenCache(persistence)


def _client():
    global _app, _cache
    with _lock:
        if _app is None:
            import msal
            _cache = _build_cache()
            _app = msal.PublicClientApplication(
                client_id(), token_cache=_cache,
                authority=os.environ.get("JARVIS_AUTHORITY") or "https://login.microsoftonline.com/common")
        return _app


def reset_for_tests() -> None:
    global _app, _cache
    with _lock:
        _app, _cache = None, None
        _flows.clear()


def graph_scopes() -> list[str]:
    return SCOPES_WORK if _profile().get("kind") == "work" else SCOPES_PERSONAL


# ── sign-in ──────────────────────────────────────────────────────────────────

def start_login(kind: str, redirect_uri: str) -> str:
    """Return the Microsoft sign-in URL. kind: 'work' (work/school account) or 'personal'."""
    if not configured():
        raise RuntimeError("Microsoft sign-in isn't configured (JARVIS_CLIENT_ID is missing).")
    kind = "personal" if kind == "personal" else "work"
    scopes = (SCOPES_WORK if kind == "work" else SCOPES_PERSONAL) + [gateway_scope()]
    flow = _client().initiate_auth_code_flow(scopes, redirect_uri=redirect_uri, state=secrets.token_urlsafe(24),
                                             prompt="select_account",
                                             # form_post keeps the sign-in code out of the address bar and history;
                                             # JARVIS_AUTH_RESPONSE_MODE=query falls back to a plain redirect.
                                             response_mode=os.environ.get("JARVIS_AUTH_RESPONSE_MODE") or "form_post",
                                             domain_hint="consumers" if kind == "personal" else "organizations")
    with _lock:
        now = time.time()
        for st in [s for s, (t, _, _) in _flows.items() if now - t > _FLOW_TTL]:
            _flows.pop(st, None)
        _flows[flow["state"]] = (now, flow, kind)
    return flow["auth_uri"]


def finish_login(params: dict[str, Any]) -> dict:
    """Handle Microsoft's redirect back to /auth/callback. Returns the signed-in account summary."""
    with _lock:
        entry = _flows.pop(params.get("state", ""), None)
    if entry is None:
        raise RuntimeError("This sign-in link has expired. Please try connecting again.")
    _, flow, kind = entry
    if params.get("error"):
        raise RuntimeError(params.get("error_description") or params["error"])
    graph = SCOPES_WORK if kind == "work" else SCOPES_PERSONAL
    result = _client().acquire_token_by_auth_code_flow(flow, params, scopes=graph)
    if "access_token" not in result:
        raise RuntimeError(result.get("error_description") or result.get("error") or "Sign-in failed.")
    claims = result.get("id_token_claims") or {}
    profile = {"kind": "personal" if claims.get("tid") == MSA_TENANT else kind,
               "name": claims.get("name", ""), "username": claims.get("preferred_username", ""),
               "tid": claims.get("tid", ""), "oid": claims.get("oid", ""),
               "home_account_id": _home_id(claims)}
    _profile_path().write_text(json.dumps(profile), encoding="utf-8")
    return account() or profile


def _home_id(claims: dict) -> str:
    return f"{claims.get('oid', '')}.{claims.get('tid', '')}"


def _account_obj():
    if not configured():
        return None
    accounts = _client().get_accounts()
    if not accounts:
        return None
    want = _profile().get("home_account_id")
    return next((a for a in accounts if a.get("home_account_id") == want), accounts[0])


def account() -> dict | None:
    """The signed-in account ({name, username, kind, tid, oid}) or None."""
    if not configured():
        return None
    acc = _account_obj()
    if acc is None:
        return None
    p = _profile()
    return {"name": p.get("name") or acc.get("username", ""), "username": acc.get("username") or p.get("username", ""),
            "kind": p.get("kind", "work"), "tid": acc.get("realm") or p.get("tid", ""),
            "oid": acc.get("local_account_id") or p.get("oid", "")}


def _silent(scopes: list[str]) -> str | None:
    acc = _account_obj()
    if acc is None:
        return None
    result = _client().acquire_token_silent(scopes, account=acc)
    if result and "access_token" in result:
        return result["access_token"]
    if result:
        log.info("silent token refresh failed: %s", result.get("error"))
    return None


def graph_token() -> str | None:
    """A fresh Graph token for the signed-in user, or None (not signed in / sign-in expired)."""
    return _silent(graph_scopes()) if configured() else None


def gateway_token() -> str | None:
    """A fresh token for the Jarvis Gateway, or None."""
    return _silent([gateway_scope()]) if configured() else None


def sign_out() -> None:
    if not configured():
        return
    app = _client()
    for acc in app.get_accounts():
        app.remove_account(acc)
    try:
        _profile_path().unlink()
    except OSError:
        pass
