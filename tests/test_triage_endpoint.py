"""/api/triage: sets of up to MAX_EMAILS unread, a cursor for the next set, the unread total, and results returned
without waiting for the audit-log write (which still happens)."""
import os
import threading
import time
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import email_triage, m365  # noqa: E402

AUDIT_DELAY = 1.5                                       # a slow Postgres write


def _slow_audit_memory():
    """A fresh fake Memory per test: audit writes from an earlier test finish late (that's the point) and must not
    land in this test's store."""
    store = types.SimpleNamespace(rows=[], written=threading.Event())

    class SlowAuditMemory:
        def __init__(self, request, user_id):
            self.user_id = user_id

        def audit(self, intent, target="", approved=False, detail=None):
            time.sleep(AUDIT_DELAY)
            store.rows.append((self.user_id, intent, target, approved, detail))
            store.written.set()

    return SlowAuditMemory, store


def _mail(i, received):
    return {"id": f"id{i}", "from": f"S{i} <s{i}@contoso.com>", "subject": f"Subject {i}", "body": "b",
            "received": received, "html": "<p>hi</p>"}


@pytest.fixture
def client(monkeypatch):
    profile = types.SimpleNamespace(user_id="u1", display_name="Test", job_title="Eng", department="Tech",
                                    manager_email="boss@contoso.com")
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": True}))
    memory_class, store = _slow_audit_memory()
    monkeypatch.setattr(jarvis, "Memory", memory_class)
    calls = []
    page = {"messages": [_mail(i, f"2026-10-20T08:0{i}:00Z") for i in (3, 2, 1)], "has_more": False}

    def fake_page(request, limit, before=None, skip_ids=(), with_body=False):
        calls.append({"limit": limit, "before": before, "skip_ids": list(skip_ids)})
        return {"messages": [dict(m) for m in page["messages"]], "has_more": page["has_more"]}

    monkeypatch.setattr(jarvis.m365, "unread_page", fake_page)
    monkeypatch.setattr(jarvis.m365, "inbox_unread_count", lambda request: 240)

    async def fake_json(request, prompt, system, max_tokens=2500):
        import re
        return [{"key": k, "priority": "FYI", "summary": f"AI {k}", "action": "Read", "task": ""}
                for k in re.findall(r'"key": "(t\d+)"', prompt)]

    monkeypatch.setattr(jarvis.email_triage.llm, "complete_json", fake_json)
    c = TestClient(jarvis.app)
    c.calls, c.page, c.audit = calls, page, store
    return c


def test_results_do_not_wait_for_the_audit_write(client):
    started = time.perf_counter()
    r = client.post("/api/triage")
    elapsed = time.perf_counter() - started
    assert r.status_code == 200 and r.json()["ai_summarized"] == 3
    assert elapsed < AUDIT_DELAY, f"response waited {elapsed:.2f}s for the audit write"


def test_audit_row_is_still_written(client):
    client.post("/api/triage")
    assert client.audit.written.wait(AUDIT_DELAY + 3), "audit row never written"
    assert client.audit.rows == [("u1", "email_triage", "3 emails", True, {"source": "m365", "next_set": False})]


def test_first_set_asks_for_100_and_reports_the_unread_total(client):
    out = client.post("/api/triage", headers={"Content-Type": "application/json"}).json()   # what the UI sends
    assert client.calls == [{"limit": email_triage.MAX_EMAILS, "before": None, "skip_ids": []}]
    assert email_triage.MAX_EMAILS == 100
    assert out["total_scanned"] == 3 and out["unread_total"] == 240 and out["limit"] == 100


def test_no_next_set_when_everything_fit(client):
    out = client.post("/api/triage").json()
    assert out["has_more"] is False and out["cursor"] is None


def test_cursor_points_just_past_the_oldest_email_shown(client):
    client.page["messages"].append(_mail(0, "2026-10-20T08:01:00Z"))       # two emails share the oldest second
    client.page["has_more"] = True
    out = client.post("/api/triage").json()
    assert out["has_more"] is True
    assert out["cursor"] == {"before": "2026-10-20T08:01:00Z", "skip_ids": ["id1", "id0"]}


def test_next_set_sends_the_cursor_to_outlook(client):
    r = client.post("/api/triage", json={"before": "2026-10-20T08:01:00+00:00", "skip_ids": ["id1"]})
    assert r.status_code == 200
    assert client.calls[-1] == {"limit": 100, "before": "2026-10-20T08:01:00Z", "skip_ids": ["id1"]}
    assert client.audit.written.wait(AUDIT_DELAY + 3)
    assert client.audit.rows == [("u1", "email_triage", "3 emails", True, {"source": "m365", "next_set": True})]


@pytest.mark.parametrize("before", ["yesterday", "2026-10-20T08:01:00Z) or (isRead eq true", ""])
def test_a_bad_cursor_is_rejected_not_passed_to_graph(client, before):
    r = client.post("/api/triage", json={"before": before, "skip_ids": []})
    assert (r.status_code == 400) if before else (r.status_code == 200)
    if before:
        assert client.calls == []


def test_a_full_inbox_runs_in_one_parallel_round():
    singles = [(f"t{i}", [{"id": str(i)}]) for i in range(email_triage.MAX_EMAILS)]
    batches = email_triage._batches(singles)
    assert len(batches) <= email_triage.MAX_PARALLEL and sum(map(len, batches)) == email_triage.MAX_EMAILS


# ── m365.unread_page (Graph faked) ───────────────────────────────────────────────────────────────────────────────

def _graph(monkeypatch, value, next_link=False):
    seen = {}

    def fake_get(request, path, params=None, headers=None):
        seen.update(params)
        return {"value": value, **({"@odata.nextLink": "https://graph/next"} if next_link else {})}

    monkeypatch.setattr(m365, "_get", fake_get)
    return seen


def _raw(i, received="2026-10-20T08:00:00Z"):
    return {"id": f"id{i}", "subject": f"S{i}", "receivedDateTime": received,
            "from": {"emailAddress": {"name": "N", "address": "a@contoso.com"}}}


def test_first_page_filter_and_more_flag_from_next_link(monkeypatch):
    seen = _graph(monkeypatch, [_raw(1), _raw(2)], next_link=True)
    page = m365.unread_page(None, 2)
    assert seen["$filter"] == "isRead eq false" and seen["$top"] == "2"
    assert [m["id"] for m in page["messages"]] == ["id1", "id2"] and page["has_more"] is True


def test_next_page_filters_older_mail_and_drops_boundary_emails(monkeypatch):
    seen = _graph(monkeypatch, [_raw(9), _raw(3), _raw(4)])
    page = m365.unread_page(None, 2, before="2026-10-20T08:00:00Z", skip_ids=["id9"])
    assert seen["$filter"] == "receivedDateTime le 2026-10-20T08:00:00Z and isRead eq false"
    assert seen["$top"] == "3"                                             # limit + boundary emails to drop
    assert [m["id"] for m in page["messages"]] == ["id3", "id4"] and page["has_more"] is False


def test_more_flag_when_page_overflows_after_dropping(monkeypatch):
    _graph(monkeypatch, [_raw(3), _raw(4), _raw(5)])
    page = m365.unread_page(None, 2, before="2026-10-20T08:00:00Z", skip_ids=["id9"])
    assert len(page["messages"]) == 2 and page["has_more"] is True
