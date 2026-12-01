"""/api/chat delivers official links on screen (chat + voice) but never inside the spoken answer text."""
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402

KN = {"block": "\nCOMPANY INTERNAL SOURCES ...", "sources": [
    {"n": 1, "kind": "file", "name": "Leave Policy_India.pdf", "url": "https://contoso.sharepoint.com/sites/x/Leave Policy.pdf",
     "modified": "2026-10-12", "where": "SharePoint: x"}],
    "links": [{"topic": "holiday", "label": "IDC holiday calendar", "url": "https://intranet.contoso.com/idc.html",
               "note": "exact holiday dates by location"}]}


class FakeMemory:
    saved: list = []

    def __init__(self, *a):
        pass

    def history(self, *a):
        return []

    def add_message(self, role, content, cid):
        FakeMemory.saved.append((role, content))

    def touch_conversation(self, *a):
        pass

    def audit(self, *a, **k):
        pass


@pytest.fixture
def client(monkeypatch):
    profile = types.SimpleNamespace(user_id="u1", country="IN", city="Chennai", state="TN")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": True}))
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "live"})
    monkeypatch.setattr(jarvis, "_knowledge", lambda *a: KN)
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")

    async def fake_stream(request, history, system):
        for tok in ("You get ", "16 public holidays [S1]."):
            yield tok
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    FakeMemory.saved = []
    return TestClient(jarvis.app)


def _events(resp):
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]


@pytest.mark.parametrize("voice", [False, True])
def test_links_are_shown_but_never_part_of_the_spoken_text(client, voice):
    events = _events(client.post("/api/chat", json={"message": "how many public holidays do I get", "voice": voice}))
    done = events[-1]
    streamed = "".join(e.get("t", "") for e in events)
    assert done["text"] == "You get 16 public holidays [S1]." and "https://" not in done["text"]   # what gets spoken
    assert "https://" not in streamed                                                             # no URL tokens
    assert "**Sources**" in done["footer"] and "**Where to check**" in done["footer"]           # shown in chat
    assert [link["url"] for link in done["links"]] == [                                          # shown in voice window
        "https://contoso.sharepoint.com/sites/x/Leave%20Policy.pdf", "https://intranet.contoso.com/idc.html"]
    assert done["links"][0]["label"].startswith("[S1] ") and done["links"][0]["note"] == "SharePoint: x · updated 12 Oct 2026"
    jarvis._wait_for_save(events[0]["conversation_id"])                                       # saved after the stream closes
    assistant = [c for role, c in FakeMemory.saved if role == "assistant"][0]
    assert assistant.startswith("You get 16") and "**Sources**" in assistant                  # history keeps links


# ── the model can ask for a search itself (any language, no keyword needed) ──

def test_company_question_shows_searching_status_before_any_answer(client):
    events = _events(client.post("/api/chat", json={"message": "how many public holidays do I get"}))
    assert "conversation_id" in events[0] and events[1].get("status")              # progress first ...
    assert sum(1 for e in events if e.get("status")) == 1                         # ... shown once
    assert all("t" not in e for e in events[:2])                                   # ... before any answer text

@pytest.fixture
def model_client(monkeypatch):
    """No up-front grounding (not a keyword question): the model decides."""
    profile = types.SimpleNamespace(user_id="u1", country="MX", city="Ciudad de México", state="CDMX")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": True}))
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "live"})
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")
    FakeMemory.saved = []
    calls = {"systems": [], "grounded": []}
    monkeypatch.setattr(jarvis.knowledge, "plan", lambda *a, **k: pytest.fail("planner must not run for non-keyword messages"))

    def fake_ground(request, profile, message, the_plan):
        calls["grounded"].append(the_plan)
        return KN
    monkeypatch.setattr(jarvis.knowledge, "ground", fake_ground)
    return TestClient(jarvis.app), calls, monkeypatch


def test_model_requested_search_runs_grounding_then_answers(model_client):
    client, calls, monkeypatch = model_client

    async def fake_stream(request, history, system):
        calls["systems"].append(system)
        if len(calls["systems"]) == 1:
            for tok in ("<sea", 'rch>{"queries": ["días festivos 2026 Ciudad de México"]', ", \"site_keywords\": [\"RH\"]}</search>"):
                yield tok
        else:
            for tok in ("Hay 10 días ", "festivos [S1]."):
                yield tok
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    events = _events(client.post("/api/chat", json={"message": "¿Cuántos días festivos tengo?"}))
    assert any(e.get("status") for e in events)                                       # UI shows "Searching..."
    streamed = "".join(e.get("t", "") for e in events)
    assert "<search" not in streamed and streamed == "Hay 10 días festivos [S1]."      # the request is never shown
    assert calls["grounded"][0]["queries"] == ["días festivos 2026 Ciudad de México"]
    assert "SEARCH TOOL" in calls["systems"][0] and "SEARCH TOOL" not in calls["systems"][1]   # can't loop
    assert "COMPANY INTERNAL SOURCES" in calls["systems"][1]
    done = events[-1]
    assert done["text"] == "Hay 10 días festivos [S1]." and "**Sources**" in done["footer"]


def test_normal_messages_stream_straight_through_with_no_extra_call(model_client):
    client, calls, monkeypatch = model_client

    async def fake_stream(request, history, system):
        calls["systems"].append(system)
        for tok in ("<", "b>Sure</b>, here's ", "a haiku."):
            yield tok
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    events = _events(client.post("/api/chat", json={"message": "write me a haiku about rain"}))
    assert len(calls["systems"]) == 1 and calls["grounded"] == []
    assert "".join(e.get("t", "") for e in events) == "<b>Sure</b>, here's a haiku."
    assert events[-1]["footer"] == "" and not any(e.get("status") for e in events)
