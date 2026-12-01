"""Same-subject emails grouped into one triage card with a collective summary, and bulk mark-as-read."""
import asyncio
import json
import os
import re
import threading
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import email_triage  # noqa: E402
from services.email_triage import group_threads, thread_key  # noqa: E402

PROFILE = types.SimpleNamespace(user_id="u1", display_name="Test", job_title="Eng", department="Tech",
                                manager_email="boss@contoso.com", first_name="Test")


def _mail(i, subject, sender="Sam", links=()):
    return {"id": f"id{i}", "subject": subject, "from": f"{sender} <{sender.lower()}@contoso.com>", "from_name": sender,
            "received": f"2026-10-20T08:{60 - i:02d}:00Z", "body": f"body {i}", "links": list(links)}


# ── grouping key ────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("subject", ["Q3 plan", "RE: Q3 plan", "Re: FW: q3   PLAN", "FWD: Re: Q3 plan",
                                     "[EXTERNAL] RE: Q3 plan", "RE[2]: Q3 plan", "AW: Q3 plan", "  Q3 Plan  ",
                                     "EXT: Q3 plan", "EXT: RE: Q3 plan", "RE: EXT: Q3 plan", "[EXT] Q3 plan"])
def test_reply_and_forward_prefixes_share_a_key(subject):
    assert thread_key(subject) == "q3 plan"


@pytest.mark.parametrize("subject", ["Reorg plan", "Fwd-thinking ideas", "Retail: Q3 plan", "Extra: Q3 plan"])
def test_words_that_merely_start_like_a_prefix_are_kept(subject):
    assert thread_key(subject) == " ".join(subject.lower().split())


def test_empty_subjects_group_together():
    assert thread_key(None) == thread_key("") == thread_key("RE: ") == "(no subject)"


def test_groups_keep_inbox_order_newest_first():
    mails = [_mail(1, "B"), _mail(2, "A"), _mail(3, "RE: B"), _mail(4, "C"), _mail(5, "re: a")]
    assert [[m["id"] for m in g] for g in group_threads(mails)] == [["id1", "id3"], ["id2", "id5"], ["id4"]]


# ── collective summary ─────────────────────────────────────────────────────────────────────────────────────────

class FakeLLM:
    def __init__(self, fail=False):
        self.prompts, self.budgets, self.fail = [], [], fail
        self.lock = threading.Lock()

    async def complete_json(self, request, prompt, system, max_tokens=2500):
        with self.lock:
            self.prompts.append(prompt)
            self.budgets.append(max_tokens)
        if self.fail:
            return None
        return [{"key": k, "priority": "ACTION", "summary": f"Whole thread {k}.", "action": "Reply once", "task": ""}
                for k in re.findall(r'"key": "(t\d+)"', prompt)]


def _run(monkeypatch, mails, fail=False):
    fake = FakeLLM(fail)
    monkeypatch.setattr(email_triage.llm, "complete_json", fake.complete_json)
    out = asyncio.run(email_triage.run_triage(None, PROFILE, mails))
    return out, out["urgent"] + out["actionable"] + out["fyi"], fake


def _conversations(prompt):
    return json.loads(prompt.split("newest first):\n", 1)[1].split("\n\nReturn", 1)[0])


def test_same_subject_emails_become_one_card(monkeypatch):
    link_a = {"label": "Approve", "url": "https://x/approve", "action": "approve", "system": "ServiceNow"}
    link_b = {"label": "View", "url": "https://x/view", "action": "view", "system": "ServiceNow"}
    mails = [_mail(1, "RE: Budget", "Ana", [link_a]), _mail(2, "Other"), _mail(3, "RE: Budget", "Raj", [link_a, link_b]),
             _mail(4, "Budget", "Ana")]
    out, cards, fake = _run(monkeypatch, mails)
    assert out["total_scanned"] == 4 and out["cards"] == 2 and out["ai_summarized"] == 2
    budget = next(c for c in cards if c["count"] == 3)
    assert budget["id"] == "id1"                                  # newest email: Draft reply / open / voice use it
    assert budget["message_ids"] == ["id1", "id3", "id4"]         # Mark as read covers the whole group
    assert budget["senders"] == ["Ana", "Raj"]
    assert [link["url"] for link in budget["links"]] == ["https://x/approve", "https://x/view"]   # merged, no dupes
    assert budget["summary"].startswith("Whole thread") and budget["suggested_action"] == "Reply once"
    convo = next(c for c in _conversations(fake.prompts[0]) if c["email_count"] == 3)
    assert [e["preview"] for e in convo["emails"]] == ["body 1", "body 3", "body 4"]
    assert "max 4 sentences" in fake.prompts[0]


def test_grouped_cards_get_a_bigger_answer_budget(monkeypatch):
    mails = [_mail(1, "A"), _mail(2, "RE: A"), _mail(3, "RE: A"), _mail(4, "B")]
    _, _, fake = _run(monkeypatch, mails)
    per_card = email_triage.TOKENS_PER_CARD
    assert fake.budgets == [per_card + 2 * email_triage.TOKENS_PER_EXTRA_EMAIL + per_card]


def test_big_threads_send_only_the_newest_emails(monkeypatch):
    mails = [_mail(i, "RE: Status") for i in range(1, 13)]
    out, cards, fake = _run(monkeypatch, mails)
    convo = _conversations(fake.prompts[0])[0]
    assert len(convo["emails"]) == email_triage.SHOWN_PER_THREAD and convo["older_emails_not_shown"] == 4
    assert cards[0]["count"] == 12 and len(cards[0]["message_ids"]) == 12


def test_cards_spread_evenly_over_parallel_requests():
    def sizes(cards_by_emails):
        keyed = [(f"t{i}", [_mail(i * 100 + j, f"S{i}") for j in range(n)]) for i, n in enumerate(cards_by_emails)]
        return [len(b) for b in email_triage._batches(keyed)]

    assert sizes([1] * 26) == [5, 5, 5, 5, 5, 1]          # few cards: small requests, the live-tuned sweet spot
    assert sizes([1] * 100) == [10] * 10                   # 100 different subjects: 10 x 10, one parallel round
    assert sizes([1] * 7) == [5, 2]
    assert sizes([8, 8, 8, 1]) == [1, 1, 2]                 # big groups don't pile into one slow request


def test_without_ai_a_manager_reply_anywhere_makes_the_group_urgent(monkeypatch):
    mails = [_mail(1, "RE: Offsite", "Sam"), _mail(2, "Offsite", "Boss")]
    mails[1]["from"] = "Boss <boss@contoso.com>"
    out, cards, _ = _run(monkeypatch, mails, fail=True)
    assert [c["count"] for c in out["urgent"]] == [2]
    assert cards[0]["summary"] == "body 1" and cards[0]["ai_summary"] is False      # latest email's text


# ── bulk mark as read ──────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (PROFILE, {"connected": True}))
    audits, marked = [], []

    class Mem:
        def __init__(self, request, user_id):
            pass

        def audit(self, intent, target="", approved=False, detail=None):
            audits.append((intent, target, detail))

    def fake_mark(request, message_id, is_read=True):
        if message_id.startswith("bad"):
            raise RuntimeError("graph said no")
        marked.append((message_id, is_read))

    monkeypatch.setattr(jarvis, "Memory", Mem)
    monkeypatch.setattr(jarvis.m365, "mark_read", fake_mark)
    c = TestClient(jarvis.app)
    c.audits, c.marked = audits, marked
    return c


def test_marks_every_email_once_with_one_audit_row(client):
    r = client.post("/api/emails/read", json={"ids": ["a", "b", "a", "c"], "label": "all triaged emails"})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["done"] == 3
    assert sorted(client.marked) == [("a", True), ("b", True), ("c", True)]
    assert client.audits == [("email_marked_read_bulk", "all triaged emails", {"requested": 3, "done": 3, "failed": 0})]


def test_undo_marks_them_unread(client):
    client.post("/api/emails/read", json={"ids": ["a", "b"], "is_read": False, "label": "Budget"})
    assert sorted(client.marked) == [("a", False), ("b", False)]
    assert client.audits[0][0] == "email_marked_unread_bulk"


def test_partial_failure_names_the_emails_outlook_refused(client):
    out = client.post("/api/emails/read", json={"ids": ["a", "bad1", "b"]}).json()
    assert out["ok"] is False and out["done"] == 2 and out["failed"] == ["bad1"]
    assert "1 couldn't be updated" in out["message"]


def test_total_failure_is_an_error(client):
    r = client.post("/api/emails/read", json={"ids": ["bad1", "bad2"]})
    assert r.status_code == 502 and r.json()["failed"] == ["bad1", "bad2"]


def test_demo_emails_change_nothing(client):
    out = client.post("/api/emails/read", json={"ids": ["demo-1", "demo-2b"]}).json()
    assert out["demo"] is True and out["done"] == 2 and client.marked == [] and client.audits == []


@pytest.mark.parametrize("ids", [[], [""], ["x" * 513]])
def test_bad_lists_are_rejected(client, ids):
    assert client.post("/api/emails/read", json={"ids": ids}).status_code == 400


def test_needs_microsoft_when_disconnected(client, monkeypatch):
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (PROFILE, {"connected": False}))
    r = client.post("/api/emails/read", json={"ids": ["a"]})
    assert r.status_code == 409 and r.json()["needs_microsoft"] is True and client.marked == []


def test_demo_inbox_shows_a_grouped_card(monkeypatch):
    out, cards, _ = _run(monkeypatch, jarvis.demo_data.emails("boss@contoso.com"))
    assert out["total_scanned"] == 9 and out["cards"] == 8
    assert {"demo-2b", "demo-2"} == set(next(c for c in cards if c["count"] == 2)["message_ids"])
