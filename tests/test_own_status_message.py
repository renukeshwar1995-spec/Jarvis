"""Fix 2 (safer version): a message ABOUT THE ASSOCIATE ("tell Ravi I'm on leave") skips the up-front mail + SharePoint
search; anything that needs company facts, or isn't a message to someone else, keeps it."""
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import knowledge  # noqa: E402

OWN_NEWS = [                                   # skip the search: the associate's own status, no facts asked for
    "Message Paturi Ravi that I'm on leave tomorrow",
    "Send a Teams message to Anil: I'm taking a day off tomorrow",
    "Email Priya I'm sick today and will be offline",
    "Tell my manager I'll WFH on Friday",
    "ping Ravi saying I'm on PTO next week",
    "Let Ravi know I'm on leave tomorrow",
    "Draft an email to my team that I'll be on vacation next week",
    "Can you email Priya that I'm on sick leave today",
    "please message Ravi I’m on leave",                       # curly apostrophe (voice / phone keyboards)
    "Jarvis, send an email to HR saying I have submitted my medical reimbursement claim",
]
KEEP_SEARCH = [                                # company facts needed, or not a message to someone else
    "Email my team the 2027 holiday list",                    # Jarvis must supply facts
    "Message Priya how many casual leaves we get",
    "Send Ravi the details of the WFH policy",
    "Tell Ravi when the office is closed for Diwali",
    "Email HR asking about the maternity leave policy",
    "Draft my leave plan for next year considering holidays",
    "Message Ravi: am I eligible for paternity leave?",
    "Email the team that our office is closed for the festival",   # company announcement, not own news
    "Send me the holiday list",                                # a question to Jarvis, not a message
    "Tell me my leave balance",
    "Let me know the holiday dates",
    "Let's plan my leave for December",
    "What is the leave policy?",
    "How many sick days do I get?",
    "I'm on leave tomorrow, what happens to my standup?",      # not a send request
    "Ravi ko message bhejo ki main kal leave par hoon",        # not recognised (non-English): searches as before
]


@pytest.mark.parametrize("text", OWN_NEWS)
def test_own_news_skips_the_upfront_search(text):
    assert knowledge.is_policy_question(text), "test needs a policy word to be meaningful"
    assert knowledge.is_own_status_message(text) and not knowledge.needs_upfront_search(text)


@pytest.mark.parametrize("text", KEEP_SEARCH)
def test_anything_else_keeps_the_upfront_search(text):
    assert knowledge.is_policy_question(text), "test needs a policy word to be meaningful"
    assert knowledge.needs_upfront_search(text)


def test_no_policy_word_means_no_upfront_search_either_way():
    assert not knowledge.needs_upfront_search("Message Ravi that I'll join the call in 5 minutes")
    assert not knowledge.needs_upfront_search("Summarise my unread emails")


# ── through /api/chat ──────────────────────────────────────────────────────────────────────────────────

class FakeMemory:
    def __init__(self, *a):
        pass

    def history(self, *a):
        return []

    def add_message(self, *a):
        pass

    def touch_conversation(self, *a):
        pass

    def audit(self, *a, **k):
        pass


@pytest.fixture
def client(monkeypatch):
    profile = types.SimpleNamespace(user_id="u1", country="IN", city="Chennai", state="TN")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": True}))
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "live", "data": {}})
    monkeypatch.setattr(jarvis.knowledge_base, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")
    searched = []
    monkeypatch.setattr(jarvis.knowledge, "plan", lambda *a, **k: searched.append("plan") or {"search": False})

    async def fake_stream(request, history, system):
        yield "Ready for your approval."
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    c = TestClient(jarvis.app)
    c.searched = searched
    return c


def _events(client, message):
    resp = client.post("/api/chat", json={"message": message})
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]


def test_chat_does_not_search_or_say_searching_for_own_news(client):
    events = _events(client, "Message Paturi Ravi that I'm on leave tomorrow")
    assert not any(e.get("status") for e in events) and client.searched == []


def test_chat_still_searches_when_facts_are_needed(client):
    events = _events(client, "Email my team the 2027 holiday list")
    assert any(e.get("status") for e in events) and client.searched == ["plan"]
