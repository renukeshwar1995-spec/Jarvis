"""Create Jira Ticket skill: mandatory fields come from Jira, tickets are created only through the create endpoint
with consent, every mandatory field is checked, the new key is found reliably, and Jira problems reach the user."""
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from common.mcp import MCPError, MCPOAuthRequired  # noqa: E402
from services import agent, jira_tickets  # noqa: E402

GRANT = "https://auth.contoso.com/oauth/jira/grant-consent"

# Shapes observed live from get_project_mandatory_fields for SAPPR (Bug) during discovery.
BUG_FIELDS = {"success": True, "fields": {
    "issuetype": {"field_name": "Issue Type", "meta": {"type": "issuetype"}, "possible_values": [{"value": "Bug"}]},
    "summary": {"field_name": "Summary", "meta": {"type": "system"}, "possible_values": []},
    "customfield_10216": {"field_name": "Severity", "meta": {"type": "option"},
                          "possible_values": [{"id": "1", "value": "1 - Critical"}, {"id": "2", "value": "2 - Major Problem"}]},
    "description": {"field_name": "Description", "meta": {"type": "system"}, "possible_values": []},
    "customfield_10212": {"field_name": "Found in", "meta": {"type": "option"},
                          "possible_values": [{"value": "Production"}, {"value": "Test/QA"}]},
}}
TASK_FIELDS = {"success": True, "fields": {
    "issuetype": {"field_name": "Issue Type", "possible_values": [{"value": "Task"}]},
    "summary": {"field_name": "Summary"}, "description": {"field_name": "Description"}}}


@pytest.fixture
def client(monkeypatch):
    calls, audits = [], []
    jira = {"create_reply": {"success": True, "message": "Created", "issue_key": "SAPPR-30001"}, "raise": None}

    async def fake_mcp_call(server, tool, args, request):
        calls.append((server, tool, args))
        if jira["raise"]:
            raise jira["raise"]
        if tool == "get_project_mandatory_fields":
            return BUG_FIELDS if args.get("issue_type") == "Bug" else TASK_FIELDS
        if tool.startswith("create_jira_"):
            return jira["create_reply"]
        raise AssertionError(f"unexpected tool {tool}")

    class FakeMemory:
        def __init__(self, request, user_id):
            self.user_id = user_id

        def audit(self, intent, target="", approved=False, detail=None):
            audits.append((intent, target, approved, detail))

    jira_tickets._fields_cache.clear()
    monkeypatch.setattr(jira_tickets, "mcp_call", fake_mcp_call)
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: types.SimpleNamespace(user_id="u1"))
    c = TestClient(jarvis.app)
    c.calls, c.audits, c.jira = calls, audits, jira
    return c


def _creates(client):
    return [c for c in client.calls if c[1].startswith("create_jira_")]


def _bug(**over):
    body = {"project": "sappr", "issue_type": "Bug", "summary": "PYE376 not updating IT210",
            "description": "*Current Behavior:* ...", "fields": {"customfield_10216": "2 - Major Problem",
                                                                 "customfield_10212": "Production"}}
    body.update(over)
    return body


def test_fields_lists_only_the_extra_mandatory_fields_with_jiras_options(client):
    r = client.get("/api/jira/fields", params={"project": "SAPPR", "issue_type": "Bug"}).json()
    assert r["ok"] and r["project"] == "SAPPR" and "Support Incident" in r["issue_types"]
    assert r["fields"] == [
        {"id": "customfield_10216", "name": "Severity", "type": "option", "values": ["1 - Critical", "2 - Major Problem"]},
        {"id": "customfield_10212", "name": "Found in", "type": "option", "values": ["Production", "Test/QA"]}]
    client.get("/api/jira/fields", params={"project": "SAPPR", "issue_type": "Bug"})
    assert len(client.calls) == 1                                    # cached: one Jira call per project + type


def test_create_sends_consent_and_mandatory_fields_and_audits(client):
    r = client.post("/api/jira/create", json=_bug())
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "key": "SAPPR-30001", "url": "https://jira.contoso.com/browse/SAPPR-30001",
                        "message": "Created"}
    (server, tool, args), = _creates(client)
    assert (server, tool, args["project_key"], args["consent"]) == ("jira", "create_jira_bug", "SAPPR", "Yes")
    assert json.loads(args["fields"]) == {"summary": "PYE376 not updating IT210", "description": "*Current Behavior:* ...",
                                          "customfield_10216": "2 - Major Problem", "customfield_10212": "Production"}
    intent, target, approved, detail = client.audits[0]
    assert (intent, target, approved, detail["issue_type"]) == ("jira_ticket_created", "SAPPR-30001", True, "Bug")


@pytest.mark.parametrize("issue_type,tool", list(jira_tickets.ISSUE_TYPES.items()))
def test_each_ticket_type_uses_its_own_create_tool(client, issue_type, tool):
    body = _bug(issue_type=issue_type) if issue_type == "Bug" else _bug(issue_type=issue_type, fields={})
    assert client.post("/api/jira/create", json=body).status_code == 200
    assert _creates(client)[0][1] == tool


def test_only_mandatory_fields_are_sent(client):
    client.post("/api/jira/create", json=_bug(issue_type="Task", fields={"assignee": "someone", "labels": "x"}))
    assert json.loads(_creates(client)[0][2]["fields"]) == {"summary": "PYE376 not updating IT210",
                                                            "description": "*Current Behavior:* ..."}


def test_key_mentioned_in_the_description_is_not_mistaken_for_the_new_ticket(client):
    client.jira["create_reply"] = {"success": True, "message": "Issue created",
                                   "data": {"description": "Follow-up to SAPPR-27213"}, "note": "see SAPPR-30002"}
    r = client.post("/api/jira/create", json=_bug(description="Follow-up to SAPPR-27213")).json()
    assert r["key"] == "SAPPR-30002"
    assert jira_tickets.find_key({"src": "https://jira.contoso.com/browse/SAPPR-5"}, "SAPPR") == "SAPPR-5"


def test_created_without_a_key_still_reports_success(client):
    client.jira["create_reply"] = {"success": True, "message": "Task created"}
    r = client.post("/api/jira/create", json=_bug(issue_type="Task", fields={})).json()
    assert r == {"ok": True, "key": None, "url": None, "message": "Task created"}


@pytest.mark.parametrize("over,expected", [
    ({"fields": {"customfield_10216": "2 - Major Problem"}}, "Found in"),
    ({"summary": "   "}, "Summary"),
    ({"description": ""}, "Description"),
    ({"fields": {"customfield_10216": "Sev 0", "customfield_10212": "Production"}}, "allowed values for: Severity"),
    ({"issue_type": "Spike"}, "Choose a ticket type"),
    ({"project": "SAP Payroll"}, "project key"),
])
def test_invalid_input_is_refused_before_anything_is_created(client, over, expected):
    r = client.post("/api/jira/create", json=_bug(**over))
    assert r.status_code == 422 and expected in r.json()["message"]
    assert not _creates(client) and not client.audits


def test_jira_validation_failure_reaches_the_user_and_is_not_audited(client):
    client.jira["create_reply"] = {"success": False, "message": "Field 'priority' is invalid",
                                   "missing_fields": {"priority": ["P1", "P2"]}}
    r = client.post("/api/jira/create", json=_bug())
    assert r.status_code == 422 and "priority" in r.json()["message"] and "P1" in r.json()["message"]
    assert not client.audits


def test_oauth_grant_required_returns_the_grant_url(client):
    client.jira["raise"] = MCPOAuthRequired(GRANT, "jira")
    for r in (client.post("/api/jira/create", json=_bug()),
              client.get("/api/jira/fields", params={"issue_type": "Task"}),
              client.post("/api/jira/draft", json={"issue_type": "Task", "what": "printer broke"})):
        assert r.status_code == 428
        assert r.json()["error"] == "oauth_grant_required" and r.json()["grant_url"] == GRANT
    assert not client.audits


@pytest.mark.parametrize("status,code", [(401, 401), (403, 403), (500, 502), (0, 502)])
def test_proxy_errors_become_friendly_messages(client, status, code):
    client.jira["raise"] = MCPError("boom", status_code=status)
    r = client.post("/api/jira/create", json=_bug())
    assert r.status_code == code and "boom" not in r.json()["message"]


def test_draft_keeps_only_jiras_allowed_values(client, monkeypatch):
    async def fake_json(request, prompt, system, max_tokens=2500):
        assert "Severity" in prompt and "1 - Critical" in prompt and "my report" in prompt
        return {"summary": "S" * 400, "description": "*Current Behavior:* x",
                "fields": {"customfield_10216": "Sev 0", "customfield_10212": "Production", "assignee": "bob"}}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    r = client.post("/api/jira/draft", json={"project": "SAPPR", "issue_type": "Bug", "what": "my report"}).json()
    assert r["ok"] and len(r["summary"]) == 255 and r["description"] == "*Current Behavior:* x"
    assert r["fields"] == {"customfield_10216": "", "customfield_10212": "Production"}
    assert not _creates(client)                                      # drafting never creates anything


def test_draft_needs_a_description(client):
    r = client.post("/api/jira/draft", json={"issue_type": "Task", "what": "  "})
    assert r.status_code == 422 and not client.calls


def test_jira_card_is_listed_but_not_runnable_by_prompt_skills_or_voice(client):
    skills = client.get("/api/skills").json()["skills"]
    card = next(s for s in skills if s["id"] == "jira_ticket")
    assert card["kind"] == "jira" and card["project"] == "SAPPR" and card["default_type"] == "Task"
    assert "jira_ticket" not in agent.SKILLS                         # voice.py only accepts agent.SKILLS ids
    assert client.post("/api/skills/jira_ticket/run", json={"inputs": {}}).status_code == 404
