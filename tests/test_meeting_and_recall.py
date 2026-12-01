"""Cancel / modify meetings the associate organised, and assisted recall of sent mail (no network: Graph is faked)."""
import json
import os

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402

from services import agent, m365  # noqa: E402


class FakeResp:
    def __init__(self, payload=None):
        self._payload = payload or {}
        self.content = json.dumps(self._payload).encode() if payload is not None else b""

    def json(self):
        return self._payload


@pytest.fixture
def graph(monkeypatch):
    """Record every proxy call; answer GETs from a canned table keyed by path prefix."""
    calls, answers = [], {}

    def fake(request, method, path, params=None, content=None, headers=None, ensure_connected=True):
        calls.append({"method": method, "path": path, "params": params,
                      "body": json.loads(content) if content else None})
        for prefix, payload in answers.items():
            if path.startswith(prefix) and method in ("GET", "POST", "PATCH"):
                return FakeResp(payload)
        return FakeResp({})

    monkeypatch.setattr(m365, "graph_request", fake)
    return calls, answers


MEETING = {"id": "EVT-ID-1", "subject": "Weekly sync", "start": "2026-10-21T15:00:00.0000000",
           "end": "2026-10-21T15:30:00.0000000", "attendees": ["a@contoso.com"], "recurring": True,
           "series_master_id": "SERIES-1", "link": "https://outlook/evt"}


def test_short_ref_is_stable_and_short():
    assert m365.short_ref("evt", "x" * 150) == m365.short_ref("evt", "x" * 150)
    assert len(m365.short_ref("evt", "x" * 150)) == 14
    assert m365.short_ref("evt", "a") != m365.short_ref("evt", "b")


def test_my_upcoming_meetings_keeps_only_organised_live_meetings(graph):
    calls, answers = graph
    answers["me/calendarView"] = {"value": [
        {"id": "1", "subject": "Mine", "isOrganizer": True, "start": {"dateTime": "2026-10-21T15:00:00"},
         "end": {"dateTime": "2026-10-21T16:00:00"}, "type": "singleInstance"},
        {"id": "2", "subject": "Someone else's", "isOrganizer": False},
        {"id": "3", "subject": "Already cancelled", "isOrganizer": True, "isCancelled": True},
        {"id": "4", "subject": "OOO", "isOrganizer": True, "isAllDay": True},
    ]}
    answers["me/events/1"] = {"attendees": [{"emailAddress": {"address": "b@contoso.com"}}]}
    out = m365.my_upcoming_meetings(None)
    assert [m["subject"] for m in out] == ["Mine"]
    assert out[0]["ref"] == m365.short_ref("evt", "1") and out[0]["attendees"] == ["b@contoso.com"]
    calendar = next(c for c in calls if c["path"] == "me/calendarView")
    assert "attendees" not in calendar["params"]["$select"]                     # the light read: no invitee lists
    assert [c["path"] for c in calls if c["path"].startswith("me/events/")] == ["me/events/1"]   # only mine


def test_invitees_are_read_once_per_series_and_separately_for_edited_occurrences(graph):
    calls, answers = graph
    occ = lambda i, kind="occurrence": {"id": f"OCC-{i}", "subject": "Stand-up", "isOrganizer": True, "type": kind,  # noqa: E731
                                       "seriesMasterId": "SERIES-1", "start": {"dateTime": f"2026-10-2{i}T09:00:00"},
                                       "end": {"dateTime": f"2026-10-2{i}T09:15:00"}}
    answers["me/calendarView"] = {"value": [occ(1), occ(2), occ(3, "exception"), occ(4)]}
    answers["me/events/SERIES-1"] = {"attendees": [{"emailAddress": {"address": "team@contoso.com"}}]}
    answers["me/events/OCC-3"] = {"attendees": [{"emailAddress": {"address": "team@contoso.com"}},
                                                {"emailAddress": {"address": "guest@contoso.com"}}]}
    out = m365.my_upcoming_meetings(None)
    assert [m["attendees"] for m in out] == [["team@contoso.com"], ["team@contoso.com"],
                                             ["team@contoso.com", "guest@contoso.com"], ["team@contoso.com"]]
    assert sorted(c["path"] for c in calls if c["path"].startswith("me/events/")) == ["me/events/OCC-3", "me/events/SERIES-1"]
    assert all(m["recurring"] for m in out)


def test_nobody_elses_meeting_costs_an_invitee_read(graph):
    calls, answers = graph
    answers["me/calendarView"] = {"value": [{"id": f"x{i}", "isOrganizer": False} for i in range(50)]}
    assert m365.my_upcoming_meetings(None) == []
    assert not [c for c in calls if c["path"].startswith("me/events/")]


def test_an_unreadable_invitee_list_is_an_error_never_an_empty_list(monkeypatch):
    def fake_get(request, path, params=None, headers=None):
        if path == "me/calendarView":
            return {"value": [{"id": "1", "subject": "Mine", "isOrganizer": True, "type": "singleInstance"}]}
        raise m365.MSGraphError(503, "busy")
    monkeypatch.setattr(m365, "_get", fake_get)
    with pytest.raises(m365.MSGraphError):               # the chat then shows no cancel targets, as before on failure
        m365.my_upcoming_meetings(None)


def test_my_upcoming_meetings_pages_through_busy_calendars(monkeypatch):
    pages = [[{"id": f"x{i}", "isOrganizer": False} for i in range(200)],
             [{"id": "mine", "subject": "Mine on page 2", "isOrganizer": True, "start": {"dateTime": "2026-10-21T15:00:00"},
               "end": {"dateTime": "2026-10-21T16:00:00"}}]]
    skips = []

    def fake_get(request, path, params=None, headers=None):
        if path.startswith("me/events/"):
            return {"attendees": []}
        skips.append(params["$skip"])
        return {"value": pages[int(params["$skip"]) // 200]}

    monkeypatch.setattr(m365, "_get", fake_get)
    assert [m["subject"] for m in m365.my_upcoming_meetings(None)] == ["Mine on page 2"]
    assert skips == ["0", "200"]


def test_cancel_single_occurrence_vs_whole_series(graph):
    calls, _ = graph
    assert m365.cancel_event(None, MEETING, "Sorry, conflict")["whole_series"] is False
    assert calls[-1]["path"] == "me/events/EVT-ID-1/cancel" and calls[-1]["body"] == {"comment": "Sorry, conflict"}
    assert m365.cancel_event(None, MEETING, whole_series=True)["whole_series"] is True
    assert calls[-1]["path"] == "me/events/SERIES-1/cancel"


def test_update_moving_start_keeps_duration(graph):
    calls, _ = graph
    res = m365.update_event(None, MEETING, start="2026-10-22T18:00:00")
    patch = calls[-1]
    assert patch["method"] == "PATCH" and patch["path"] == "me/events/EVT-ID-1"
    assert patch["body"]["start"]["dateTime"] == "2026-10-22T18:00:00"
    assert patch["body"]["end"]["dateTime"] == "2026-10-22T18:30:00"   # original 30-minute duration kept
    assert res["changed"] == ["end", "start"]


def test_update_merges_attendees_instead_of_replacing(graph):
    calls, answers = graph
    answers["me/events/EVT-ID-1"] = {"attendees": [
        {"emailAddress": {"address": "keep@contoso.com"}, "type": "required"},
        {"emailAddress": {"address": "Drop@contoso.com"}, "type": "optional"}]}
    m365.update_event(None, MEETING, add_attendees=["new@contoso.com", "keep@contoso.com"],
                      remove_attendees=["drop@contoso.com"])
    emails = [a["emailAddress"]["address"] for a in calls[-1]["body"]["attendees"]]
    assert emails == ["keep@contoso.com", "new@contoso.com"]


def test_update_rejects_nonsense(graph):
    with pytest.raises(ValueError):
        m365.update_event(None, MEETING)                                    # nothing to change
    with pytest.raises(ValueError):
        m365.update_event(None, MEETING, start="2026-10-22T18:00:00", end="2026-10-22T17:00:00")


def test_recall_assist_returns_outlook_link_and_backup_draft(graph):
    calls, answers = graph
    answers["me/messages/MSG-1/createReplyAll"] = {"id": "DRAFT-1", "webLink": "https://outlook/draft"}
    answers["me/messages/MSG-1"] = {"id": "MSG-1", "subject": "Q3 numbers", "webLink": "https://outlook/msg"}
    res = m365.recall_assist(None, "MSG-1", "Please disregard - wrong file attached.")
    assert res["link"] == "https://outlook/msg" and res["draft_link"] == "https://outlook/draft"
    post = [c for c in calls if c["method"] == "POST"][-1]
    assert post["path"].endswith("/createReplyAll") and "wrong file" in post["body"]["comment"]
    assert not any(c["path"].endswith(("/send", "/recall")) for c in calls)   # never sends anything on its own


def test_enrich_action_verifies_ref_and_attaches_current_state():
    ref = m365.short_ref("evt", "EVT-ID-1")
    data = {"my_meetings": [{**MEETING, "ref": ref}], "recent_sent_emails": []}
    ok = agent.enrich_action({"type": "cancel_event", "params": {"ref": ref}}, data)
    assert ok["current"]["subject"] == "Weekly sync" and ok["current"]["recurring"] is True
    assert agent.enrich_action({"type": "cancel_event", "params": {"ref": "evt-invented"}}, data) is None
    assert agent.enrich_action({"type": "recall_email", "params": {"ref": ref}}, data) is None   # wrong pool
    assert agent.enrich_action({"type": "add_task", "params": {}}, data) == {"type": "add_task", "params": {}}


def test_localize_update_event_converts_only_given_times():
    out = agent.localize_action({"type": "update_event", "params": {"ref": "evt-1", "start": "2026-10-22T09:00:00"}}, 330)
    assert out["params"]["start"] == "2026-10-22T03:30:00" and "end" not in out["params"]


def test_context_uses_short_refs_not_raw_ids():
    data = {"my_meetings": [{**MEETING, "ref": "evt-abc"}],
            "recent_sent_emails": [{"ref": "mail-abc", "id": "RAW-ID", "subject": "Hi", "to": ["x@contoso.com"],
                                    "cc": [], "sent": "2026-10-19T10:00:00Z", "link": "https://outlook/x"}]}
    out = agent.localize_context(data, 0)
    blob = json.dumps({k: out[k] for k in ("my_meetings", "recent_sent_emails")})
    assert "evt-abc" in blob and "mail-abc" in blob
    assert "EVT-ID-1" not in blob and "RAW-ID" not in blob and "https://" not in blob


def test_execute_rejects_unknown_meeting_ref(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module

    monkeypatch.setattr(app_module, "_profile_and_ms",
                        lambda request, fresh=False: (app_module.resolve_profile(request), {"connected": True}))
    monkeypatch.setattr(m365, "find_my_meeting", lambda request, ref: None)
    monkeypatch.setattr(app_module, "Memory", lambda *a, **k: type("M", (), {"audit": lambda *a, **k: None})())
    r = TestClient(app_module.app).post("/api/actions/execute",
                                        json={"type": "cancel_event", "params": {"ref": "evt-nope"}})
    assert r.status_code == 404 and "couldn't find that meeting" in r.json()["message"]
