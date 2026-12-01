"""Regression tests for the Oct 2026 triage outage.

The proxy re-pointed the floating ``openai-latest`` alias to a reasoning model. With max_tokens=2500 it spent every token
on hidden reasoning and returned an EMPTY reply with HTTP 200. Triage parsed nothing and silently showed raw email text
cut off at 180 chars. No network here: the proxy client is faked.
"""
import asyncio
import logging
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402

from services import email_triage, llm  # noqa: E402

PROFILE = types.SimpleNamespace(display_name="Test User", job_title="Engineer", department="Tech",
                                manager_email="boss@contoso.com")


class ReasoningModel:
    """Fake proxy client: burns `reasoning` tokens first and returns '' if nothing is left for the answer."""

    def __init__(self, reasoning: int, answer):
        self.reasoning, self.answer, self.calls = reasoning, answer, []

    def _reply(self, kwargs) -> str:
        self.calls.append(kwargs["max_tokens"])
        if kwargs["max_tokens"] <= self.reasoning:
            return ""
        return self.answer(kwargs) if callable(self.answer) else self.answer

    async def achat(self, family, **kwargs):
        return self._reply(kwargs)

    def chat(self, family, **kwargs):
        return self._reply(kwargs)

    async def astream_chat(self, family, **kwargs):
        for word in self._reply(kwargs).split(" "):
            if word:
                yield word


def use(monkeypatch, fake):
    monkeypatch.setattr(llm, "client", lambda request: fake)
    return fake


def test_every_call_gets_reasoning_headroom(monkeypatch):
    fake = use(monkeypatch, ReasoningModel(reasoning=2500, answer="hello"))
    assert asyncio.run(llm.complete(None, [], "sys", max_tokens=400)) == "hello"
    assert fake.calls == [400 + llm.REASONING_HEADROOM]


def test_empty_reply_is_retried_with_a_bigger_budget_and_logged(monkeypatch, caplog):
    fake = use(monkeypatch, ReasoningModel(reasoning=llm.budget(300) + 10, answer='{"ok": true}'))
    with caplog.at_level(logging.WARNING, logger="jarvis.llm"):
        assert llm.complete_json_sync(None, "p", "s", max_tokens=300) == {"ok": True}
    assert fake.calls == [llm.budget(300), llm.budget(300) * 2]
    assert "empty reply" in caplog.text


def test_stream_retries_when_nothing_was_streamed(monkeypatch):
    use(monkeypatch, ReasoningModel(reasoning=llm.budget(1500) + 1, answer="hi there"))

    async def collect():
        return [t async for t in llm.stream(None, [], "sys")]

    assert asyncio.run(collect()) == ["hi", "there"]


def test_truncated_json_is_logged_not_silent(monkeypatch, caplog):
    use(monkeypatch, ReasoningModel(reasoning=0, answer='[{"key": "e1", "summary": "cut o'))
    with caplog.at_level(logging.WARNING, logger="jarvis.llm"):
        assert asyncio.run(llm.complete_json(None, "p", "s")) is None
    assert "not valid JSON" in caplog.text


def _emails(n):
    return [{"id": "AAMk" + "x" * 140 + str(i), "from": f"Sender {i} <s{i}@contoso.com>", "from_name": f"Sender {i}",
             "subject": f"Subject {i}", "body": f"Body of email {i} " + "word " * 80, "links": []} for i in range(n)]


def _answer_every_key(kwargs):
    import json
    import re
    keys = re.findall(r'"key": "(t\d+)"', kwargs["messages"][0]["content"])
    return json.dumps([{"key": k, "priority": "ACTION", "summary": f"AI summary {k}.", "action": "Reply",
                        "task": ""} for k in keys])


def test_triage_survives_a_reasoning_model(monkeypatch):
    """The exact outage: 25 unread emails, a model that reasons for 2500 tokens. Every card must get an AI summary."""
    fake = use(monkeypatch, ReasoningModel(reasoning=2500, answer=_answer_every_key))
    out = asyncio.run(email_triage.run_triage(None, PROFILE, _emails(25)))
    cards = out["urgent"] + out["actionable"] + out["fyi"]
    assert out["total_scanned"] == 25 and out["ai_summarized"] == 25
    assert all(c["summary"].startswith("AI summary") and c["ai_summary"] for c in cards)
    assert len(fake.calls) == -(-25 // email_triage.batch_size(25))   # one request per batch
    assert {c["id"] for c in cards} == {m["id"] for m in _emails(25)}   # short keys map back to Graph ids


def test_one_failed_batch_only_degrades_its_own_cards(monkeypatch, caplog):
    def flaky(kwargs):
        return "" if '"key": "t1"' in kwargs["messages"][0]["content"] else _answer_every_key(kwargs)

    use(monkeypatch, ReasoningModel(reasoning=0, answer=flaky))
    with caplog.at_level(logging.WARNING):
        out = asyncio.run(email_triage.run_triage(None, PROFILE, _emails(10)))
    cards = out["urgent"] + out["actionable"] + out["fyi"]
    fallback = [c for c in cards if not c["ai_summary"]]
    failed = email_triage.batch_size(10)                      # only the batch holding t1 failed
    assert out["ai_summarized"] == 10 - failed and len(fallback) == failed
    assert all(c["summary"].endswith("\u2026") and len(c["summary"]) <= 181 for c in fallback)
    assert f"AI summarised {10 - failed} of 10 cards" in caplog.text


def test_parallel_requests_are_capped(monkeypatch):
    """Raising the email limit must not flood the proxy: never more than MAX_PARALLEL batches in flight."""
    in_flight = peak = 0

    async def slow_batch(request, profile, mgr, batch):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {key: {"summary": "s", "priority": "FYI"} for key, _ in batch}

    monkeypatch.setattr(email_triage, "_triage_batch", slow_batch)
    monkeypatch.setattr(email_triage, "batch_size", lambda cards: 1)      # far more batches than slots
    emails = email_triage.MAX_PARALLEL * 3
    out = asyncio.run(email_triage.run_triage(None, PROFILE, _emails(emails)))
    assert out["ai_summarized"] == emails
    assert peak == email_triage.MAX_PARALLEL


@pytest.mark.parametrize("text,expected", [("short one", "short one"), ("", "")])
def test_preview_keeps_short_text(text, expected):
    assert email_triage._preview(text) == expected
