"""Gateway tests: auth (Entra tokens + dev keys), routing, limits, OpenAI/Azure passthrough and the Claude adapter.

Run:  python -m pytest gateway/tests -q
"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from gateway import auth, config, providers, usage
from gateway.providers import ChatRequest, Result

CLIENT_ID = "11111111-2222-3333-4444-555555555555"
TID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GATEWAY_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GATEWAY_DEV_KEYS", "dev-key")
    monkeypatch.setenv("GATEWAY_DB_PATH", str(tmp_path / "usage.db"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("ALLOWED_TENANTS", raising=False)
    monkeypatch.setenv("DAILY_TOKEN_LIMIT", "1000")
    monkeypatch.setenv("REQUESTS_PER_MINUTE", "100")
    config.settings.cache_clear()
    usage.reset_for_tests()
    monkeypatch.setattr(auth, "_jwks", lambda: SimpleNamespace(
        get_signing_key_from_jwt=lambda _t: SimpleNamespace(key=KEY.public_key())))
    yield
    config.settings.cache_clear()
    usage.reset_for_tests()


@pytest.fixture
def client():
    from gateway.main import app
    return TestClient(app)


def make_token(**over) -> str:
    claims = {"aud": CLIENT_ID, "iss": f"https://login.microsoftonline.com/{TID}/v2.0", "tid": TID, "oid": "user-1",
              "scp": "access_as_user", "exp": int(time.time()) + 600, "name": "Test User",
              "preferred_username": "test@example.com"}
    claims.update(over)
    return jwt.encode(claims, KEY, algorithm="RS256")


def fake_provider(monkeypatch, text="Hello there", tokens=(10, 5)):
    calls = []

    async def complete(route, req):
        calls.append((route, req))
        return Result(text=text, input_tokens=tokens[0], output_tokens=tokens[1])

    async def stream_gen(route, req):
        calls.append((route, req))
        for word in text.split(" "):
            yield word + " "
        yield Result(text=text, input_tokens=tokens[0], output_tokens=tokens[1])

    monkeypatch.setattr(providers, "complete", complete)
    monkeypatch.setattr(providers, "stream", stream_gen)
    return calls


CHAT = {"model": "jarvis-default", "messages": [{"role": "user", "content": "hi"}], "max_tokens": 100}


# ── auth ─────────────────────────────────────────────────────────────────────

def test_requires_token(client):
    assert client.post("/v1/chat/completions", json=CHAT).status_code == 401


def test_valid_entra_token_accepted(client, monkeypatch):
    fake_provider(monkeypatch)
    r = client.post("/v1/chat/completions", json=CHAT, headers={"Authorization": f"Bearer {make_token()}"})
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "Hello there"


@pytest.mark.parametrize("over,status", [
    ({"aud": "someone-else"}, 401),
    ({"exp": int(time.time()) - 10}, 401),
    ({"iss": "https://evil.example.com/v2.0"}, 401),
    ({"scp": "User.Read"}, 403),
])
def test_bad_tokens_rejected(client, monkeypatch, over, status):
    fake_provider(monkeypatch)
    r = client.post("/v1/chat/completions", json=CHAT, headers={"Authorization": f"Bearer {make_token(**over)}"})
    assert r.status_code == status


def test_api_uri_audience_accepted(client, monkeypatch):
    fake_provider(monkeypatch)
    r = client.post("/v1/chat/completions", json=CHAT,
                    headers={"Authorization": f"Bearer {make_token(aud=f'api://{CLIENT_ID}')}"})
    assert r.status_code == 200


def test_tenant_allowlist(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_TENANTS", "other-tenant")
    config.settings.cache_clear()
    fake_provider(monkeypatch)
    r = client.post("/v1/chat/completions", json=CHAT, headers={"Authorization": f"Bearer {make_token()}"})
    assert r.status_code == 403


def test_dev_key(client, monkeypatch):
    fake_provider(monkeypatch)
    assert client.post("/v1/chat/completions", json=CHAT, headers={"Authorization": "Bearer dev-key"}).status_code == 200


# ── routing and limits ───────────────────────────────────────────────────────

def test_models_lists_only_configured_providers(client):
    ids = {m["id"] for m in client.get("/v1/models", headers={"Authorization": "Bearer dev-key"}).json()["data"]}
    assert ids == {"jarvis-default", "jarvis-openai"}          # no Azure keys set


def test_unknown_model_404(client, monkeypatch):
    fake_provider(monkeypatch)
    r = client.post("/v1/chat/completions", json={**CHAT, "model": "gpt-99"}, headers={"Authorization": "Bearer dev-key"})
    assert r.status_code == 404


def test_missing_model_uses_default_and_caps_max_tokens(client, monkeypatch):
    monkeypatch.setenv("MAX_OUTPUT_TOKENS", "500")
    config.settings.cache_clear()
    calls = fake_provider(monkeypatch)
    body = {"messages": CHAT["messages"], "max_tokens": 99999}
    assert client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer dev-key"}).status_code == 200
    route, req = calls[0]
    assert route.alias == "jarvis-default" and req.max_tokens == 500


def test_daily_limit(client, monkeypatch):
    fake_provider(monkeypatch, tokens=(600, 500))
    h = {"Authorization": "Bearer dev-key"}
    assert client.post("/v1/chat/completions", json=CHAT, headers=h).status_code == 200
    assert client.get("/v1/usage/me", headers=h).json()["tokens_today"] == 1100
    r = client.post("/v1/chat/completions", json=CHAT, headers=h)
    assert r.status_code == 429 and "limit" in r.json()["error"]["message"]


def test_rate_limit(client, monkeypatch):
    monkeypatch.setenv("REQUESTS_PER_MINUTE", "2")
    config.settings.cache_clear()
    fake_provider(monkeypatch, tokens=(1, 1))
    h = {"Authorization": "Bearer dev-key"}
    codes = [client.post("/v1/chat/completions", json=CHAT, headers=h).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_streaming_format_and_usage(client, monkeypatch):
    fake_provider(monkeypatch, text="one two", tokens=(3, 4))
    h = {"Authorization": "Bearer dev-key"}
    with client.stream("POST", "/v1/chat/completions", json={**CHAT, "stream": True}, headers=h) as r:
        assert r.status_code == 200
        lines = [l for l in r.iter_lines() if l.startswith("data:")]
    assert lines[-1] == "data: [DONE]"
    deltas = [json.loads(l[5:])["choices"][0]["delta"].get("content", "") for l in lines[:-1]]
    assert "".join(deltas) == "one two "
    assert client.get("/v1/usage/me", headers=h).json()["tokens_today"] == 7


def test_provider_error_becomes_http_error(client, monkeypatch):
    async def boom(route, req):
        raise providers.ProviderError(429, "provider overloaded")
        yield  # pragma: no cover

    monkeypatch.setattr(providers, "stream", boom)
    r = client.post("/v1/chat/completions", json={**CHAT, "stream": True}, headers={"Authorization": "Bearer dev-key"})
    assert r.status_code == 429 and r.json()["error"]["message"] == "provider overloaded"


# ── adapters ─────────────────────────────────────────────────────────────────

def _route(alias):
    return config.settings().routes[alias]


async def test_openai_adapter_request_shape():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                                         "usage": {"prompt_tokens": 2, "completion_tokens": 1}})

    req = ChatRequest(messages=[{"role": "user", "content": "hi"}], max_tokens=50, temperature=0.2)
    res = await providers.openai_complete(_route("jarvis-openai"), req,
                                          client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert res.text == "ok" and res.input_tokens == 2
    assert seen["url"].endswith("/chat/completions") and seen["auth"] == "Bearer test"
    assert seen["body"]["model"] == "gpt-4o-mini" and seen["body"]["max_completion_tokens"] == 50


async def test_azure_adapter_url(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://res.openai.azure.com/")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az")
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("api-key")
        return httpx.Response(200, json={"choices": [{"message": {"content": "az ok"}}]})

    res = await providers.openai_complete(_route("jarvis-azure"), ChatRequest(messages=[{"role": "user", "content": "x"}],
                                                                              max_tokens=5),
                                          client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert res.text == "az ok" and seen["key"] == "az"
    assert seen["url"].startswith("https://res.openai.azure.com/openai/deployments/gpt-4o-mini/chat/completions")
    assert "api-version=" in seen["url"]


def test_anthropic_params_translation():
    req = ChatRequest(messages=[{"role": "system", "content": "Be brief."},
                                {"role": "user", "content": [{"type": "text", "text": "Hi"}]},
                                {"role": "assistant", "content": "Hello"},
                                {"role": "user", "content": "Bye"}],
                      max_tokens=300, temperature=0.4, top_p=0.9)
    p = providers._anthropic_params(_route("jarvis-default"), req)
    assert p["model"] == "claude-opus-5-5" and p["system"] == "Be brief." and p["max_tokens"] == 300
    assert [m["role"] for m in p["messages"]] == ["user", "assistant", "user"]
    assert p["messages"][0]["content"] == "Hi"
    assert "temperature" not in p and "top_p" not in p and "thinking" not in p
    assert p["output_config"] == {"effort": "medium"} and p["fallbacks"] == "default"


async def test_anthropic_complete_maps_response(monkeypatch):
    message = SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text="Answer")],
        stop_reason="max_tokens", usage=SimpleNamespace(input_tokens=12, output_tokens=34))

    async def create(**params):
        return message

    monkeypatch.setattr(providers, "_anthropic_client",
                        lambda: SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create))))
    res = await providers.anthropic_complete(_route("jarvis-default"),
                                             ChatRequest(messages=[{"role": "user", "content": "q"}], max_tokens=10))
    assert (res.text, res.finish_reason, res.input_tokens, res.output_tokens) == ("Answer", "length", 12, 34)
