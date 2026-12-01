"""Voice mode speaks when the /api/chat stream CLOSES, so the stream must close as soon as the answer is sent -
saving the conversation (several sequential DB calls, ~4 s live) happens afterwards, in the background."""
import json
import os
import threading
import time
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402

SLOW_SAVE = 1.5        # seconds each assistant save takes in these tests


class SlowMemory:
    log: list = []
    fail = False

    def __init__(self, *a):
        pass

    def history(self, cid, n):
        SlowMemory.log.append(("history", cid))
        return [{"role": r, "content": c} for kind, r, c in SlowMemory.saved_rows()]

    @staticmethod
    def saved_rows():
        return [e for e in SlowMemory.log if e[0] == "saved"]

    def add_message(self, role, content, cid):
        if role == "assistant":
            time.sleep(SLOW_SAVE)
            if SlowMemory.fail:
                raise RuntimeError("db down")
        SlowMemory.log.append(("saved", role, content))

    def touch_conversation(self, *a):
        pass

    def audit(self, *a, **k):
        pass


@pytest.fixture
def client(monkeypatch):
    profile = types.SimpleNamespace(user_id="u1", country="IN", city="Chennai", state="TN")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": True}))
    monkeypatch.setattr(jarvis, "Memory", SlowMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "live"})
    monkeypatch.setattr(jarvis, "_knowledge", lambda *a: None)
    monkeypatch.setattr(jarvis.knowledge_base, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")

    async def fake_stream(request, history, system):
        yield "Paris."
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    SlowMemory.log, SlowMemory.fail = [], False
    return TestClient(jarvis.app)


def _ask(client, message, cid=None):
    t0 = time.perf_counter()
    resp = client.post("/api/chat", json={"message": message, "voice": True, "conversation_id": cid})
    events = [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]
    return events, time.perf_counter() - t0


def test_stream_closes_without_waiting_for_the_save(client):
    events, took = _ask(client, "capital of France?")
    assert events[-1]["done"] and events[-1]["text"] == "Paris."
    assert took < SLOW_SAVE, f"stream stayed open {took:.2f}s for the save"     # voice can speak straight away
    jarvis._wait_for_save(events[0]["conversation_id"])
    assert [(r, c) for _, r, c in SlowMemory.saved_rows()] == [("user", "capital of France?"), ("assistant", "Paris.")]


def test_a_quick_follow_up_still_sees_the_previous_reply(client):
    events, _ = _ask(client, "capital of France?")
    cid = events[0]["conversation_id"]
    _ask(client, "and of Spain?", cid)                     # sent while the first reply is still being saved
    jarvis._wait_for_save(cid)
    first_history = SlowMemory.log.index(("history", cid))
    assert ("saved", "assistant", "Paris.") in SlowMemory.log[:first_history]   # history loaded only after it was stored
    order = [(r, c) for _, r, c in SlowMemory.saved_rows()]
    assert order == [("user", "capital of France?"), ("assistant", "Paris."), ("user", "and of Spain?"), ("assistant", "Paris.")]


def test_a_failed_save_is_logged_and_never_breaks_the_reply(client, caplog):
    SlowMemory.fail = True
    events, _ = _ask(client, "capital of France?")
    assert events[-1]["text"] == "Paris."
    jarvis._wait_for_save(events[0]["conversation_id"])
    assert "saving chat reply failed: db down" in caplog.text
    assert events[0]["conversation_id"] not in jarvis._saving                  # no stale entry left behind


def test_deleting_right_after_a_reply_waits_for_its_save(client, monkeypatch):
    events, _ = _ask(client, "capital of France?")
    cid = events[0]["conversation_id"]
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: types.SimpleNamespace(user_id="u1"))
    monkeypatch.setattr(SlowMemory, "delete_conversation",
                        lambda self, c: SlowMemory.log.append(("deleted", c)) or 2, raising=False)
    assert client.delete(f"/api/conversations/{cid}").json() == {"ok": True, "deleted_messages": 2}
    assert SlowMemory.log.index(("saved", "assistant", "Paris.")) < SlowMemory.log.index(("deleted", cid))   # no orphan rows


def test_wait_for_save_gives_up_after_the_timeout():
    never = threading.Event()
    fut = jarvis._save_pool.submit(never.wait, 5)
    jarvis._saving["stuck"] = fut
    t0 = time.perf_counter()
    jarvis._wait_for_save("stuck", timeout=0.2)                                  # a stuck save can't freeze the chat
    assert time.perf_counter() - t0 < 1
    never.set()
    jarvis._saving.pop("stuck", None)
