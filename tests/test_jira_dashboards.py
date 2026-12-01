"""Jira dashboards (second kind under "Dashboards"): read-only JQL searches as the VIEWER, validated specs kept apart
from ServiceNow incident dashboards, exact totals with bounded paging, and the mandatory Jira OAuth grant (428) path.
Fake Jira replies use the shapes observed live from jql_based_search / jql_search_basic_fields (Nov 2026)."""
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from common.mcp import MCPOAuthRequired  # noqa: E402
from services import agent  # noqa: E402
from services import jira_dashboards as jd  # noqa: E402
from services import snow_dashboards as sd  # noqa: E402
from tests.test_servicenow import FakeDB  # noqa: E402

GRANT = "https://auth.contoso.com/oauth/jira/grant-consent"
READ_ONLY = {"jql_based_search", "jql_search_basic_fields"}
SPRINT = ("com.atlassian.greenhopper.service.sprint.Sprint@1a2b[id=9,rapidViewId=4,state=ACTIVE,"
          "name=FY27:Q4 Sprint 2: 11/11-11/24,startDate=2026-11-11T00:00:00.000-06:00,endDate=2026-11-24T00:00:00.000-06:00]")


def issue(n, status="In Progress", prio="P2", kind="Bug", assignee="am0001x", created="2026-11-09T07:44:42.000-0800",
          labels=("payroll",)):
    return {"IssueKey": f"SAPPR-{n}", "url": f"https://jira.contoso.com/browse/SAPPR-{n}", "Summary": f"Issue {n}",
            "Status": status, "Assignee": assignee, "Reporter": "m0g0xv1", "Priority": prio, "Issue Type": kind,
            "Created": created, "Updated": created, "Sprint": [SPRINT], "Labels": list(labels), "Components": []}


class FakeJira:
    """Pages of 25 like the real server; records every call."""

    def __init__(self, total=3, raise_exc=None, reply=None):
        self.total, self.raise_exc, self.reply, self.calls = total, raise_exc, reply, []

    async def __call__(self, server, tool, args, request):
        self.calls.append((server, tool, dict(args)))
        if self.raise_exc:
            raise self.raise_exc
        if self.reply is not None:
            return self.reply
        start = args.get("offset", 0)
        issues = [issue(30000 + i) for i in range(start, min(start + 25, self.total))]
        return {"success": True, "total": self.total, "returned": len(issues), "maxResults": 25, "issues": issues}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    jd._cache.clear()
    jd._inflight.clear()
    jd._projects_cache.clear()
    fake = FakeJira()
    monkeypatch.setattr(jd, "mcp_call", fake)
    return fake


@pytest.fixture
def db(monkeypatch):
    FakeDB.rows = []
    monkeypatch.setattr(sd, "PersistenceDBClient", FakeDB)
    monkeypatch.setattr(sd, "_ready", True)
    return FakeDB


@pytest.fixture
def client(monkeypatch, db):
    audits = []

    class FakeMemory:
        def __init__(self, request, user_id):
            self.user_id = user_id

        def audit(self, intent, target="", approved=False, detail=None):
            audits.append((intent, target, approved, detail))

    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: types.SimpleNamespace(user_id="alice"))
    c = TestClient(jarvis.app)
    c.audits = audits
    return c


def jira(monkeypatch, **kw) -> FakeJira:
    fake = FakeJira(**kw)
    monkeypatch.setattr(jd, "mcp_call", fake)
    return fake


AUTH = {"Authorization": "Bearer viewer-token"}
JSPEC = {"kind": "jira", "name": "SAPPR", "widgets": [{"type": "kpi", "query": {"projects": ["SAPPR"], "status": "open"}}]}


# -- query validation and JQL ------------------------------------------------------------------------------------------

def test_jql_is_built_from_settings_with_values_quoted():
    q = jd.clean_query({"projects": ["sappr"], "who": "assigned_to_me", "status": "open", "types": ["Bug", "Story"],
                        "priorities": ["P1"], "sprint": "current", "created_within_days": 30,
                        "text": 'payroll "abend" \\ x'})
    assert jd.build_jql(q) == ('project in ("SAPPR") AND assignee = currentUser() AND statusCategory != Done AND '
                               'issuetype in ("Bug", "Story") AND priority in ("P1") AND sprint in openSprints() AND '
                               'created >= -30d AND text ~ "payroll \\"abend\\" \\\\ x" ORDER BY updated DESC')


def test_query_needs_a_project_or_owner_and_rejects_bad_values():
    with pytest.raises(jd.JiraDashError, match="Pick a Jira project"):
        jd.clean_query({"who": "anyone"})                         # would search all of Jira
    with pytest.raises(jd.JiraDashError, match="user ID"):
        jd.clean_query({"who": "person", "person": 'x" OR 1=1'})
    q = jd.clean_query({"projects": ["SAPPR", 'X") OR (1=1', "ab cd"], "types": ['Bug") OR ("1'], "max_rows": 99999})
    assert q["projects"] == ["SAPPR"] and "types" not in q and q["max_rows"] == jd.HARD_MAX
    assert jd.clean_query({"jql": "  project = SAPPR   AND fixVersion = X "})["jql"] == "project = SAPPR AND fixVersion = X"


def test_explicit_jql_replaces_the_other_settings():
    q = jd.clean_query({"jql": "project = SAPPR AND fixVersion = 'FY27'", "projects": ["OTHER"], "status": "open"})
    assert jd.build_jql(q) == "project = SAPPR AND fixVersion = 'FY27'"


# -- fetching -----------------------------------------------------------------------------------------------------------

def test_only_read_only_tools_are_called_with_consent(client, _fresh, monkeypatch):
    fake = jira(monkeypatch, total=40)
    for w in ({"type": "kpi", "query": {"projects": ["SAPPR"]}},
              {"type": "bar", "group_by": "status", "query": {"projects": ["SAPPR"]}},
              {"type": "table", "query": {"who": "assigned_to_me"}}):
        assert client.post("/api/jira/widget", json={"widget": w}, headers=AUTH).status_code == 200
    assert fake.calls and {c[0] for c in fake.calls} == {"jira"}
    assert {c[1] for c in fake.calls} <= READ_ONLY
    assert all(c[2]["consent"] == "yes" for c in fake.calls)


def test_pages_are_bounded_and_totals_stay_exact(client, monkeypatch):
    fake = jira(monkeypatch, total=60)
    r = client.post("/api/jira/widget", json={"widget": {"type": "table", "query": {"projects": ["SAPPR"], "max_rows": 30}}},
                    headers=AUTH).json()
    assert len(r["rows"]) == 30 and r["total"] == 60 and r["truncated"] is True
    assert sorted(c[2]["offset"] for c in fake.calls) == [0, 25]          # never reads past max_rows
    fake.calls.clear()
    k = client.post("/api/jira/widget", json={"widget": {"type": "kpi", "query": {"projects": ["SAPPR"], "status": "done"}}},
                    headers=AUTH).json()
    assert k["count"] == 60 and len(fake.calls) == 1 and fake.calls[0][1] == "jql_search_basic_fields"


def test_cache_is_per_viewer(monkeypatch):
    fake = jira(monkeypatch, total=3)
    q = jd.clean_query({"projects": ["SAPPR"]})
    import asyncio
    asyncio.run(jd.run_query(None, "alice-token", q))
    asyncio.run(jd.run_query(None, "alice-token", q))
    assert len(fake.calls) == 1
    asyncio.run(jd.run_query(None, "bob-token", q))                      # never served from Alice's results
    assert len(fake.calls) == 2


def test_issue_fields_are_normalised():
    n = jd.normalise(issue(29512))
    assert n["key"] == "SAPPR-29512" and n["project"] == "SAPPR" and n["priority_rank"] == 2
    assert n["sprint"] == "FY27:Q4 Sprint 2: 11/11-11/24"
    assert n["created"] == "2026-11-09T15:44:42Z" and n["labels"] == ["payroll"]
    bad = jd.normalise({**issue(1), "url": "javascript:alert(1)"})
    assert bad["url"] == ""                                               # only links on JIRA_BASE_URL are kept


def test_breakdowns():
    from datetime import datetime, timezone
    rows = [jd.normalise(issue(1, prio="P3", labels=("a", "b"))), jd.normalise(issue(2, prio="P1", labels=())),
            jd.normalise(issue(3, prio="P3", status="Done", created="2026-05-01T00:00:00.000+0000"))]
    assert jd.summarise(rows, "priority") == [{"label": "P1", "value": 1}, {"label": "P3", "value": 2}]
    assert {b["label"]: b["value"] for b in jd.summarise(rows, "label")} == {"payroll": 1, "a": 1, "b": 1, "(none)": 1}
    age = jd.summarise(rows, "age", now=datetime(2026, 11, 23, tzinfo=timezone.utc))
    assert age[1] == {"label": "1-4 weeks", "value": 2} and age[-1]["label"] == "> 6 months"
    assert jd.table_rows(rows, "priority")[0]["key"] == "SAPPR-2"


# -- errors and Jira permission ----------------------------------------------------------------------------------------

def test_oauth_grant_required_returns_428_with_grant_url(client, monkeypatch):
    jira(monkeypatch, raise_exc=MCPOAuthRequired(GRANT, "jira"))
    r = client.post("/api/jira/widget", json={"widget": JSPEC["widgets"][0]}, headers=AUTH)
    assert r.status_code == 428
    assert r.json()["error"] == "oauth_grant_required" and r.json()["grant_url"] == GRANT


def test_bad_search_is_a_plain_400(client, monkeypatch):
    jira(monkeypatch, reply={"success": False, "message": "Field 'fixVersionz' does not exist"})
    r = client.post("/api/jira/widget", json={"widget": {"type": "kpi", "query": {"jql": "fixVersionz = 1"}}}, headers=AUTH)
    assert r.status_code == 400 and "fixVersionz" in r.json()["message"]
    r = client.post("/api/jira/widget", json={"widget": {"type": "kpi", "query": {}}}, headers=AUTH)
    assert r.status_code == 400 and "Pick a Jira project" in r.json()["message"]


def test_jira_outage_is_a_friendly_502(client, monkeypatch):
    jira(monkeypatch, raise_exc=RuntimeError("socket closed"))
    r = client.post("/api/jira/widget", json={"widget": JSPEC["widgets"][0]}, headers=AUTH)
    assert r.status_code == 502 and "try again" in r.json()["message"].lower()


# -- storage: separate kinds, same private storage ---------------------------------------------------------------------

def test_jira_and_incident_dashboards_stay_separate(db):
    alice = sd.Dashboards(None, "alice")
    j = alice.save(JSPEC)
    s = alice.save({"name": "Incidents", "widgets": [{"type": "kpi", "query": {"scope": "assigned_to_me"}}]})
    kinds = {d["name"]: d["kind"] for d in alice.list()}
    assert kinds == {"SAPPR": "jira", "Incidents": "snow"}
    assert alice.get(j["dashboard_id"])["spec"]["widgets"][0]["query"]["projects"] == ["SAPPR"]
    assert "kind" not in alice.get(s["dashboard_id"])["spec"]
    with pytest.raises(sd.DashboardError):                                # Jira rules apply to Jira specs
        sd.clean_spec({"kind": "jira", "widgets": [{"type": "kpi", "query": {"scope": "assigned_to_me"}}]})


def test_snapshot_export_is_refused_for_jira_dashboards(client):
    did = client.post("/api/snow/dashboards", json={"spec": JSPEC}).json()["dashboard_id"]
    r = client.get(f"/api/snow/dashboards/{did}/export", headers=AUTH)
    assert r.status_code == 400 and "incident dashboards only" in r.json()["message"]


def test_status_lists_jira_choices(client):
    j = client.get("/api/snow/status", headers=AUTH).json()["jira"]
    assert "sprint" in j["group_by"] and j["default_columns"][0] == "key" and "assigned_to_me" in j["who"]


# -- AI builder and chat ------------------------------------------------------------------------------------------------

def test_jira_draft_uses_known_projects_and_returns_a_jira_spec(client, monkeypatch):
    seen = {}

    async def fake_json(request, prompt, system, max_tokens=0):
        seen["prompt"], seen["system"] = prompt, system
        return {"spec": {"name": "Sprint", "widgets": [{"type": "bar", "group_by": "status",
                                                         "query": {"projects": ["SAPPR"], "sprint": "current"}}]}}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    r = client.post("/api/snow/dashboards/draft", json={"prompt": "my sprint by status", "kind": "jira"}, headers=AUTH)
    assert r.status_code == 200 and r.json()["spec"]["kind"] == "jira" and r.json()["projects"] == ["SAPPR"]
    assert "KNOWN PROJECTS (from their recent issues): SAPPR" in seen["prompt"] and '"jql"' in seen["system"]


def test_chat_jira_dashboard_action_builds_and_saves(client, monkeypatch):
    async def fake_json(request, prompt, system, max_tokens=0):
        return {"spec": {"name": "My Jira", "widgets": [{"title": "Open", "type": "kpi",
                                                          "query": {"who": "assigned_to_me", "status": "open"}}]}}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    r = client.post("/api/actions/execute", json={"type": "jira_dashboard", "title": "Jira",
                                                  "params": {"request": "my open Jira issues"}}, headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["result"]["view_link"].startswith("/#servicenow/")
    assert "Open: 3 right now." in body["message"]
    assert client.get("/api/snow/dashboards").json()["dashboards"][0]["kind"] == "jira"


def test_chat_jira_dashboard_action_asks_for_jira_permission(client, monkeypatch):
    jira(monkeypatch, raise_exc=MCPOAuthRequired(GRANT, "jira"))

    async def fake_json(request, prompt, system, max_tokens=0):
        return {"spec": {"name": "X", "widgets": [{"type": "kpi", "query": {"who": "assigned_to_me"}}]}}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    r = client.post("/api/actions/execute", json={"type": "jira_dashboard", "title": "Jira",
                                                  "params": {"request": "x"}}, headers=AUTH)
    assert r.status_code == 428 and r.json()["grant_url"] == GRANT


def test_agent_offers_separate_jira_dashboards():
    prompt = agent.system_prompt(types.SimpleNamespace(first_name="R", display_name="R", job_title="E",
                                                       department="D", work_location="L", manager_name=None,
                                                       manager_email=None, country="IN"),
                                 "home_office", {"source": "live", "data": {}})
    assert '"jira_dashboard"' in prompt and "Dashboards screen" in prompt and "ServiceNow screen" not in prompt


# -- screen ---------------------------------------------------------------------------------------------------------------

def test_dashboards_menu_and_buttons():
    html = open("static/index.html", encoding="utf-8").read()
    assert "<span>Dashboards</span>" in html and "<span>ServiceNow</span>" not in html
    mine, ticket = html.index('id="snIncidentBtn"'), html.index('id="snJiraTicketBtn"')
    assert mine < ticket < html.index('id="snCreateBtn"')                 # New Jira ticket sits next to My incident
    assert html.index("jira-dash.js") < html.index("servicenow.js")
    assert "jira-dash.js" in open("static/snow-full.html", encoding="utf-8").read()


def test_every_jira_ui_handles_the_oauth_grant():
    js = open("static/jira-dash.js", encoding="utf-8").read()
    assert 'window.open(url, "_blank")' in js and "e?.status === 428" in js and "oauth_grant_required" in js
    sn = open("static/servicenow.js", encoding="utf-8").read()
    assert "JD().grantPrompt(" in sn and "JD().grantToast(" in sn and '"/api/jira/widget"' in sn
    chat = open("static/app.js", encoding="utf-8").read()
    assert 'err.data?.error === "oauth_grant_required"' in chat and 'window.open(err.data.grant_url, "_blank")' in chat
