"""Microsoft sign-in (MSAL) and Jarvis Gateway mode for the desktop app.

MSAL itself is replaced by a fake: these tests check what Jarvis does with it - scopes per account type, the
callback route, which token goes where, and that the LLM client talks to the gateway with the gateway token.
"""
from __future__ import annotations

import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from common import ms_auth, msgraph, openai_compat

MSA = ms_auth.MSA_TENANT


class FakeMsal:
    def __init__(self):
        self.accounts: list[dict] = []
        self.initiated: list[dict] = []
        self.redeemed_scopes = None
        self.tokens = {"graph": "graph-token", "gateway": "gateway-token"}
        self.claims = {"tid": "work-tenant", "oid": "oid-1", "name": "Jane Doe", "preferred_username": "jane@contoso.com"}

    def initiate_auth_code_flow(self, scopes, redirect_uri=None, state=None, **kw):
        self.initiated.append({"scopes": scopes, "redirect_uri": redirect_uri, **kw})
        return {"state": state, "auth_uri": f"https://login.microsoftonline.com/common/oauth2/v2.0/authorize?state={state}"}

    def acquire_token_by_auth_code_flow(self, flow, params, scopes=None):
        self.redeemed_scopes = scopes
        self.accounts = [{"home_account_id": f"{self.claims['oid']}.{self.claims['tid']}",
                          "username": self.claims["preferred_username"], "realm": self.claims["tid"],
                          "local_account_id": self.claims["oid"]}]
        return {"access_token": "graph-token", "id_token_claims": self.claims}

    def get_accounts(self):
        return list(self.accounts)

    def acquire_token_silent(self, scopes, account=None):
        if not self.accounts:
            return None
        key = "gateway" if any(s.startswith("api://") for s in scopes) else "graph"
        tok = self.tokens.get(key)
        return {"access_token": tok} if tok else {"error": "invalid_grant"}

    def remove_account(self, acc):
        self.accounts.remove(acc)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setenv("JARVIS_CLIENT_ID", "client-123")
    monkeypatch.setenv("JARVIS_DATA_DIR", str(tmp_path))
    ms_auth.reset_for_tests()
    f = FakeMsal()
    monkeypatch.setattr(ms_auth, "_client", lambda: f)
    yield f
    ms_auth.reset_for_tests()


def _callback(state: str) -> dict:
    return {"state": state, "code": "abc"}


def test_work_login_requests_work_scopes_and_gateway_scope(fake):
    url = ms_auth.start_login("work", "http://localhost:8081/auth/callback")
    req = fake.initiated[0]
    assert "Chat.ReadWrite" in req["scopes"] and "api://client-123/access_as_user" in req["scopes"]
    assert req["redirect_uri"] == "http://localhost:8081/auth/callback" and req["domain_hint"] == "organizations"
    state = url.split("state=")[1]
    acc = ms_auth.finish_login(_callback(state))
    assert acc["username"] == "jane@contoso.com" and acc["kind"] == "work"
    assert "api://client-123/access_as_user" not in fake.redeemed_scopes      # the Graph token is redeemed first
    assert ms_auth.graph_token() == "graph-token" and ms_auth.gateway_token() == "gateway-token"


def test_personal_login_skips_work_only_scopes(fake):
    fake.claims = {**fake.claims, "tid": MSA, "preferred_username": "me@outlook.com"}
    url = ms_auth.start_login("personal", "http://localhost:8081/auth/callback")
    assert not {"Chat.ReadWrite", "Sites.Read.All"} & set(fake.initiated[0]["scopes"])
    ms_auth.finish_login(_callback(url.split("state=")[1]))
    assert ms_auth.account()["kind"] == "personal"
    assert "Chat.ReadWrite" not in ms_auth.graph_scopes()


def test_unknown_state_rejected(fake):
    with pytest.raises(RuntimeError, match="expired"):
        ms_auth.finish_login({"state": "nope", "code": "x"})


def test_error_from_microsoft_surfaces(fake):
    url = ms_auth.start_login("work", "http://localhost:1/auth/callback")
    with pytest.raises(RuntimeError, match="User cancelled"):
        ms_auth.finish_login({"state": url.split("state=")[1], "error": "access_denied",
                              "error_description": "User cancelled"})


def test_graph_uses_signed_in_token_and_reports_reauth(fake):
    ms_auth.finish_login(_callback(ms_auth.start_login("work", "http://localhost:1/auth/callback").split("state=")[1]))
    assert msgraph._token() == "graph-token"
    fake.tokens["graph"] = None                       # refresh token expired / revoked
    assert msgraph.check_connection(None) == {"connected": False, "upn": None, "reauth_required": True}
    msgraph.disconnect(None)
    assert ms_auth.account() is None


def test_identity_uses_microsoft_account(fake):
    from services.identity import local_user
    ms_auth.finish_login(_callback(ms_auth.start_login("work", "http://localhost:1/auth/callback").split("state=")[1]))
    me = local_user()
    assert me["email"] == "jane@contoso.com" and me["name"] == "Jane Doe"


def test_callback_route_and_connect_route(fake):
    import app as app_module
    client = TestClient(app_module.app, base_url="http://localhost:8081")
    r = client.get("/api/microsoft/connect?kind=personal")
    assert r.status_code == 200 and r.json()["auth_url"].startswith("https://login.microsoftonline.com/")
    assert fake.initiated[-1]["redirect_uri"] == "http://localhost:8081/auth/callback"
    state = r.json()["auth_url"].split("state=")[1]
    assert fake.initiated[-1]["response_mode"] == "form_post"
    r = client.post("/auth/callback", data={"state": state, "code": "abc"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?connected=1"
    assert client.get("/api/account").json()["account"]["username"] == "jane@contoso.com"
    r = client.get("/auth/callback?state=bad&code=abc", follow_redirects=False)
    assert r.headers["location"].startswith("/?ms_error=")


# ── gateway mode ─────────────────────────────────────────────────────────────

@pytest.fixture
def gateway_env(monkeypatch, fake):
    monkeypatch.setenv("JARVIS_GATEWAY_URL", "https://gateway.example.com/")
    monkeypatch.setenv("LLM_API_KEY", "")
    return fake


def test_gateway_mode_sends_gateway_token_and_alias(gateway_env, monkeypatch):
    ms_auth.finish_login(_callback(ms_auth.start_login("work", "http://localhost:1/auth/callback").split("state=")[1]))
    seen = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, body=json, auth=headers.get("Authorization"))
        return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]}, request=httpx.Request("POST", url))

    monkeypatch.setattr(openai_compat.httpx, "post", fake_post)
    out = openai_compat.OpenAICompatClient().chat("gpt-4o-mini", [{"role": "user", "content": "x"}])
    assert out == "hi"
    assert seen["url"] == "https://gateway.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer gateway-token" and seen["body"]["model"] == "jarvis-default"


def test_gateway_mode_without_sign_in_asks_to_sign_in(gateway_env):
    from services import llm
    with pytest.raises(openai_compat.LLMProxyError) as e:
        openai_compat.OpenAICompatClient().chat("m", [{"role": "user", "content": "x"}])
    assert e.value.status_code == 401
    assert "Sign in with Microsoft" in llm.friendly_error(e.value)
    assert llm.ai_status() == {"mode": "gateway", "ready": False, "detail": openai_compat.SIGN_IN_NEEDED}


def test_own_api_key_bypasses_gateway(gateway_env, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "sk-own")
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    c = openai_compat.OpenAICompatClient()
    assert c._url() == "https://api.openai.com/v1/chat/completions"
    assert c._headers()["Authorization"] == "Bearer sk-own"


def test_demo_mode_allows_sign_in_and_gateway_hosts(gateway_env, monkeypatch):
    from common import offline_guard
    hosts = offline_guard._allowed_hosts()
    assert {"login.microsoftonline.com", "graph.microsoft.com", "gateway.example.com"} <= hosts
