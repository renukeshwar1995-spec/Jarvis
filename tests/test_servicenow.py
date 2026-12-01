"""ServiceNow in Jarvis: reads run as the associate, dashboards are private specs, and incident changes are limited
to the associate's own incidents, previewed first, never written while Service Registry credentials are missing,
signed correctly once they exist, and audited."""
import base64
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import agent, servicenow as sn, snow_dashboards as sd  # noqa: E402


def rec(number, state=2, prio=3, group="US Payroll Tech SAP-OPS", user="am0001x", opened="2026-11-10T08:00:00Z",
        category="application"):
    """Shape observed live from servicenow_incident_lookup (Nov 2026)."""
    return {"number": number, "short_description": f"Job {number} abended", "state": state,
            "state_dv": sn.STATES.get(state), "priority": prio, "priority_dv": sn.PRIORITIES.get(prio),
            "category": category, "opened_at": opened, "sys_updated_on": opened,
            "assigned_to_user": {"name": f"Someone ({user})", "user_name": user},
            "sys_user_group": {"name": group}, "incident_url": f"https://contoso.service-now.com/x?{number}"}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    sn._cache.clear()
    sn._identity.clear()
    monkeypatch.setenv("SERVICENOW_ALLOW_WRITES", "")     # writes OFF unless a test turns them on
    jarvis._snow_teams_cache.clear()
    yield


ME = "am0001x"


class FakeSnow:
    """Stands in for call_tool and behaves like the live server (Nov 2026 probes):
    * a lookup by incident_number returns ONE object and IGNORES my_incidents / created_by_me;
    * my_incidents reports the token's user in filters_applied; created_by_me filters by caller (``raised``).
    Incidents are "assigned to me" when their assignee user_name is ME."""

    def __init__(self, raised=(), everyone=(), pages=None, mine=None):
        self.calls, self.raised = [], set(raised)
        self.all = {r["number"]: r for r in everyone}
        self.pages = pages

    def __call__(self, token, name, args, *, signed=False):
        self.calls.append({"token": token, "name": name, "args": dict(args), "signed": signed})
        if name == "servicenow_incident_lookup":
            if self.pages is not None:
                idx = int(args.get("after") or 0)
                return {"success": True, "data": self.pages[idx], "has_next_page": idx + 1 < len(self.pages),
                        "end_cursor": str(idx + 1)}
            if args.get("incident_number"):                       # flags ignored, single object
                return {"success": True, "data": self.all.get(args["incident_number"]), "total_count": 1}
            rows, applied = list(self.all.values()), {}
            if args.get("my_incidents"):
                rows, applied = [r for r in rows if r["assigned_to_user"]["user_name"] == ME], {"assigned_to_user": ME}
            if args.get("created_by_me"):
                rows, applied = [r for r in rows if r["number"] in self.raised], {"caller": ME}
            return {"success": True, "data": rows[: args.get("first", 100)], "has_next_page": False,
                    "filters_applied": applied}
        if name.endswith("preflight"):
            return {"success": True, "verdict": "proceed", "available_choices": {"categories": ["application"],
                    "close_codes": ["Solved"], "subcategories": {"for_category": "application",
                                                                 "values": ["application-data"]}}}
        return {"success": True, "data": {"number": args.get("incident_number") or "INC90000001",
                                          "incident_url": "https://contoso.service-now.com/new"}}


# ── transport + signing ─────────────────────────────────────────────────────────────────────────────────────────────

def test_sse_reply_with_pings_picks_matching_id():
    text = 'event: message\ndata: {"jsonrpc":"2.0","method":"ping"}\n\ndata: {"jsonrpc":"2.0","id":7,"result":{"ok":1}}\n'
    assert sn._parse_rpc(text, 7)["result"] == {"ok": 1}


def test_normalise_uses_labels_and_names():
    n = sn.normalise(rec("INC55000001", state=15, prio=4))
    assert (n["state"], n["priority"], n["priority_code"]) == ("Assigned", "4 - Low", 4)
    assert (n["assigned_to"], n["assigned_to_user"], n["group"]) == ("Someone", "am0001x", "US Payroll Tech SAP-OPS")
    no_labels = sn.normalise({"number": "INC2", "state": 6, "priority": 2})
    assert (no_labels["state"], no_labels["priority"]) == ("Resolved", "2 - High")


def test_signed_call_refused_while_writes_are_off(monkeypatch):
    posted = []
    monkeypatch.setattr(sn.httpx, "Client", lambda **kw: posted.append(kw) or pytest.fail("must not call out"))
    with pytest.raises(sn.SnowError) as e:
        sn.call_tool("tok", "servicenow_incident_resolve", {}, signed=True)
    assert e.value.code == "writes_disabled" and not posted


def test_sr_headers_missing_reply_becomes_writes_disabled(monkeypatch):
    class Resp:
        status_code, headers = 200, {}
        text = 'data: {"jsonrpc":"2.0","id":1,"result":{"structuredContent":{"success":false,"error_code":"SR_HEADERS_MISSING"}}}'

    class Client:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json, headers): return Resp()

    monkeypatch.setattr(sn.time, "time", lambda: 0.000001)       # request id 0 -> patch parse to accept id 1
    monkeypatch.setattr(sn, "_parse_rpc", lambda text, req_id: {"result": {"structuredContent": {
        "success": False, "error_code": "SR_HEADERS_MISSING"}}})
    monkeypatch.setattr(sn.httpx, "Client", Client)
    with pytest.raises(sn.SnowError) as e:
        sn.call_tool("tok", "servicenow_incident_create", {})
    assert e.value.status == 503


# ── ownership + write safety ────────────────────────────────────────────────────────────────────────────────────────

def test_other_peoples_incident_cannot_be_previewed(monkeypatch):
    # regression: the number lookup returns the incident even with my_incidents=true; that must not mean "mine"
    fake = FakeSnow(everyone=[rec("INC55000100", user="someoneelse")])
    monkeypatch.setattr(sn, "call_tool", fake)
    with pytest.raises(sn.SnowError) as e:
        sn.preview("tok", "notes", "INC55000100", {"comments": "hi"})
    assert e.value.status == 403 and e.value.code == "not_owner"
    assert not any(c["name"] != "servicenow_incident_lookup" for c in fake.calls)


def test_raised_check_searches_by_caller_without_a_number(monkeypatch):
    fake = FakeSnow(raised=["INC55000100"], everyone=[rec("INC55000100", user="someoneelse")])
    monkeypatch.setattr(sn, "call_tool", fake)
    assert sn.ownership("tok", "INC55000100")["raised_by_me"] is True
    search = [c["args"] for c in fake.calls if c["args"].get("created_by_me")][0]
    assert "incident_number" not in search
    assert (search["opened_date_from"], search["opened_date_to"]) == ("2026-11-09", "2026-11-11")


def test_unknown_identity_denies(monkeypatch):
    fake = FakeSnow(everyone=[rec("INC55000100")])
    real = fake.__call__
    monkeypatch.setattr(sn, "call_tool", lambda *a, **k: {**real(*a, **k), "filters_applied": {}})
    sn._identity.clear()
    with pytest.raises(sn.SnowError) as e:
        sn.ownership("tok-unknown", "INC55000100")
    assert e.value.code == "identity"


@pytest.mark.parametrize("user,raised", [(ME, []), ("someoneelse", ["INC55000100"])])
def test_assigned_or_raised_counts_as_own(monkeypatch, user, raised):
    fake = FakeSnow(raised=raised, everyone=[rec("INC55000100", user=user)])
    monkeypatch.setattr(sn, "call_tool", fake)
    out = sn.preview("tok", "notes", "inc55000100", {"work_notes": "looking"})
    assert out["number"] == "INC55000100" and out["writes_enabled"] is False
    assert out["relation"] == {"assigned_to_me": user == ME, "raised_by_me": bool(raised)}
    assert all(not c["signed"] for c in fake.calls)            # previews never sign while writes are off


def test_resolve_already_resolved_is_refused(monkeypatch):
    monkeypatch.setattr(sn, "call_tool", FakeSnow(mine=["INC55000005"], everyone=[rec("INC55000005", state=6)]))
    with pytest.raises(sn.SnowError) as e:
        sn.preview("tok", "resolve", "INC55000005", {"status_note": "x", "close_code": "Solved",
                                               "u_resolution_type": "Mitigated", "subcategory": "application-data"})
    assert e.value.code == "already_resolved"


def test_resolve_requires_mandatory_fields():
    with pytest.raises(sn.SnowError) as e:
        sn.clean_fields("resolve", {"status_note": "done"})
    assert set(e.value.extra["missing"]) == {"close_code", "u_resolution_type", "subcategory"}


def test_commit_refused_while_writes_off(monkeypatch):
    fake = FakeSnow(mine=["INC55000001"], everyone=[rec("INC55000001")])
    monkeypatch.setattr(sn, "call_tool", fake)
    with pytest.raises(sn.SnowError) as e:
        sn.commit("tok", "notes", "INC55000001", {"comments": "hi"})
    assert e.value.code == "writes_disabled" and fake.calls == []


def test_commit_rechecks_ownership_and_filters_fields_and_acks(monkeypatch):
    monkeypatch.setenv("SERVICENOW_ALLOW_WRITES", "true")
    fake = FakeSnow(mine=["INC55000001"], everyone=[rec("INC55000001")])
    monkeypatch.setattr(sn, "call_tool", fake)
    out = sn.commit("tok", "update", "INC55000001", {"short_description": "New title", "state": 7, "caller_id": "x"},
                    acks={"acknowledge_assignee_conflict": True, "acknowledge_everything": True, "confirm": True})
    write = fake.calls[-1]
    assert write["name"] == "servicenow_incident_update" and write["signed"] is True
    assert write["args"]["fields"] == {"short_description": "New title"}          # no state / caller smuggling
    assert write["args"]["confirm"] is True and write["args"]["acknowledge_assignee_conflict"] is True
    assert "acknowledge_everything" not in write["args"]
    assert [c["args"].get("incident_number") for c in fake.calls[:1]] == ["INC55000001"]
    assert any(c["args"].get("my_incidents") and "incident_number" not in c["args"] for c in fake.calls)
    assert out["number"] == "INC55000001"


def test_commit_to_someone_elses_incident_never_writes(monkeypatch):
    monkeypatch.setenv("SERVICENOW_ALLOW_WRITES", "true")
    fake = FakeSnow(everyone=[rec("INC55000009", user="other")])
    monkeypatch.setattr(sn, "call_tool", fake)
    with pytest.raises(sn.SnowError):
        sn.commit("tok", "resolve", "INC55000009", {"status_note": "x", "close_code": "Solved",
                                             "u_resolution_type": "Mitigated", "subcategory": "application-data"})
    assert all(c["name"] == "servicenow_incident_lookup" for c in fake.calls)


def test_create_passes_idempotency_and_duplicate_override_only_when_asked(monkeypatch):
    monkeypatch.setenv("SERVICENOW_ALLOW_WRITES", "true")
    fake = FakeSnow()
    monkeypatch.setattr(sn, "call_tool", fake)
    sn.commit("tok", "create", None, {"short_description": "SAP job down", "caller_id": "boss"}, idempotency_key="k1")
    args = fake.calls[-1]["args"]
    assert args["idempotency_key"] == "k1" and "override_duplicate_check" not in args and "caller_id" not in args


def test_preflight_ack_needs_are_listed():
    check = {"success": True, "verdict": "blocked_pending_ack", "sys_id": "x",
             "assignee_conflict_check": {"status": "needs_ack", "message": "Pass acknowledge_assignee_conflict=true"}}
    out = sn._summarise_check(check)
    assert out["needs_ack"] == ["acknowledge_assignee_conflict"] and "sys_id" not in out


# ── dashboard queries ───────────────────────────────────────────────────────────────────────────────────────────────

def test_fetch_pages_and_truncates():
    pages = [[rec(f"INC{p}{i:02d}") for i in range(100)] for p in range(4)]
    fake = FakeSnow(pages=pages)
    sn.call_tool, original = fake, sn.call_tool
    try:
        rows, cut = sn.fetch("tok", {"my_incidents": True}, max_rows=250)
    finally:
        sn.call_tool = original
    assert len(rows) == 250 and cut is True
    assert [c["args"]["first"] for c in fake.calls] == [100, 100, 50]


def test_clean_query_rules():
    assert sn.clean_query({"scope": "everything"})["scope"] == "assigned_to_me"
    with pytest.raises(sn.SnowError):
        sn.clean_query({"scope": "group"})
    q = sn.clean_query({"scope": "group", "groups": ["A", " ", "B"], "priorities": [1, "3", 9], "max_rows": 9999,
                        "states": ["Assigned", "Bogus"], "opened_within_days": 9000, "evil": "x"})
    assert q == {"scope": "group", "groups": ["A", "B"], "priorities": [1, 3], "states": ["Assigned"],
                 "opened_within_days": 365, "max_rows": sn.HARD_MAX}


def test_run_query_unions_groups_postfilters_and_never_shares_between_users(monkeypatch):
    data = {"A": [rec("INC55000001", prio=1, group="A"), rec("INC2", prio=4, group="A")],
            "B": [rec("INC55000001", prio=1, group="A"), rec("INC3", prio=2, group="B")]}
    seen_tokens = []

    def fake_fetch(token, args, max_rows):
        seen_tokens.append(token)
        return [sn.normalise(r) for r in data[args["assignment_group"]]], False

    monkeypatch.setattr(sn, "fetch", fake_fetch)
    q = sn.clean_query({"scope": "group", "groups": ["A", "B"], "priorities": [1, 2]})
    rows, _ = sn.run_query("alice", q)
    assert sorted(r["number"] for r in rows) == ["INC3", "INC55000001"]          # deduped, P4 filtered out
    sn.run_query("alice", q)                                              # cached for alice
    sn.run_query("bob", q)                                                # bob gets his own fetch
    assert seen_tokens == ["alice", "alice", "bob", "bob"]
    sn.run_query("alice", q, fresh=True)
    assert seen_tokens[-1] == "alice" and len(seen_tokens) == 6


def test_lookup_args_single_values_go_server_side():
    args = sn._lookup_args(sn.clean_query({"scope": "raised_by_me", "active": True, "priorities": [2],
                                           "states": ["New"], "text": "abend"}))
    assert args == {"created_by_me": True, "active": True, "state": "New", "priority": 2,
                    "description_contains": "abend"}


ALL_STATES = {1: "I-new", 2: "I-wip", 3: "I-hold", 6: "I-resolved", 7: "I-closed", 8: "I-canceled"}


def _servicenow_like_fetch(calls):
    """ServiceNow semantics (probed live Nov 2026): active=True includes Resolved; active=False is Closed + Canceled."""
    def fetch(token, args, max_rows):
        calls.append(dict(args))
        rows = [sn.normalise(rec(n, state=s)) for s, n in ALL_STATES.items()]
        if args.get("active") is True:
            rows = [r for r in rows if r["state"] not in ("Closed", "Canceled")]
        if args.get("active") is False:
            rows = [r for r in rows if r["state"] in ("Closed", "Canceled")]
        if args.get("state"):
            rows = [r for r in rows if r["state"] == args["state"]]
        return rows, False
    return fetch


def test_open_means_new_assigned_wip_pending_on_hold_and_resolved_counts_as_closed(monkeypatch):
    calls = []
    monkeypatch.setattr(sn, "fetch", _servicenow_like_fetch(calls))
    open_rows, _ = sn.run_query("t", sn.clean_query({"scope": "assigned_to_me", "active": True}))
    assert {r["state"] for r in open_rows} == {"New", "Work in Progress", "On Hold"}          # Resolved left out
    assert calls == [{"my_incidents": True, "active": True}]
    calls.clear()
    closed, _ = sn.run_query("t", sn.clean_query({"scope": "assigned_to_me", "active": False}))
    assert {r["state"] for r in closed} == {"Resolved", "Closed", "Canceled"}                # Resolved included
    assert calls == [{"my_incidents": True, "active": False}, {"my_incidents": True, "state": "Resolved"}]
    calls.clear()
    both, _ = sn.run_query("t", sn.clean_query({"scope": "assigned_to_me"}))
    assert len(both) == len(ALL_STATES) and calls == [{"my_incidents": True}]
    calls.clear()
    one, _ = sn.run_query("t", sn.clean_query({"scope": "assigned_to_me", "active": False, "states": ["Closed"]}))
    assert [r["state"] for r in one] == ["Closed"] and calls == [{"my_incidents": True, "state": "Closed"}]


def test_summaries():
    rows = [sn.normalise(r) for r in (rec("I1", prio=4), rec("I2", prio=1), rec("I3", prio=4, state=6),
                                      rec("I4", state=15, opened="2026-11-03T00:00:00Z"))]
    assert [b["label"] for b in sn.summarise(rows, "priority")] == ["1 - Critical", "3 - Moderate", "4 - Low"]
    assert [b["label"] for b in sn.summarise(rows, "state")] == ["Assigned", "Work in Progress", "Resolved"]
    weeks = sn.summarise(rows, "opened_week")
    assert weeks == [{"label": "2026-11-02", "value": 1}, {"label": "2026-11-09", "value": 3}]
    assert sum(b["value"] for b in sn.summarise(rows, "age")) == 3        # resolved one excluded


# ── dashboard specs + storage ───────────────────────────────────────────────────────────────────────────────────────

def test_clean_spec_fixes_types_and_ids():
    spec = sd.clean_spec({"name": "", "widgets": [
        {"type": "line", "group_by": "state", "query": {"scope": "assigned_to_me"}},
        {"type": "pie", "group_by": "opened_week", "query": {}},
        {"type": "table", "group_by": "priority", "id": "dup123", "query": {}},
        {"type": "kpi", "id": "dup123", "query": {}},
        {"type": "nonsense", "query": {}}]})
    w = spec["widgets"]
    assert spec["name"] == "My incidents"
    assert w[0]["group_by"] == "opened_week" and w[1]["group_by"] == "state"
    assert w[2]["group_by"] is None and w[2]["width"] == 2
    assert len({x["id"] for x in w}) == 5 and w[4]["type"] == "bar"
    with pytest.raises(sd.DashboardError):
        sd.clean_spec({"widgets": []})


def test_table_and_chart_settings_are_validated():
    spec = sd.clean_spec({"refresh_minutes": 7, "widgets": [
        {"type": "table", "query": {}},
        {"type": "table", "page_size": 999, "sort": "newest", "columns": ["summary", "bogus", "summary", "opened"],
         "width": 1, "query": {}},
        {"type": "bar", "top": 1, "page_size": 50, "query": {}},
        {"type": "pie", "top": "x", "query": {}}]})
    t1, t2, bar, pie = spec["widgets"]
    assert spec["refresh_minutes"] == 0
    assert (t1["page_size"], t1["sort"], t1["columns"], t1["width"]) == (25, "priority", sn.DEFAULT_COLUMNS, 2)
    assert (t2["page_size"], t2["sort"], t2["columns"], t2["width"]) == (100, "newest", ["number", "summary", "opened"], 1)
    assert bar["top"] == 3 and "page_size" not in bar and pie["top"] == 12
    assert sd.clean_spec({"refresh_minutes": 15, "widgets": [{"type": "kpi", "query": {}}]})["refresh_minutes"] == 15


def test_table_widget_returns_every_row_for_paging(monkeypatch):
    rows = [sn.normalise(rec(f"INC55{n:06d}", prio=4, opened=f"2026-11-{1 + n % 28:02d}T08:00:00Z")) for n in range(148)]
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: (rows, False))
    out = sd.widget_data("tok", {"type": "table", "sort": "newest", "query": {"scope": "assigned_to_me"}})
    assert out["count"] == 148 and len(out["rows"]) == 148           # no 50-row cap any more
    opened = [r["opened_at"] for r in out["rows"]]
    assert opened == sorted(opened, reverse=True)
    assert set(out["rows"][0]) >= {"number", "url", "priority_code", "group", "updated_at"}


def test_describe_changes_lists_what_really_changed():
    old = sd.clean_spec({"name": "Team", "widgets": [
        {"id": "aaaaaa", "title": "Open Incidents", "type": "table", "query": {"scope": "assigned_to_me"}},
        {"id": "bbbbbb", "title": "Count", "type": "kpi", "query": {"scope": "assigned_to_me"}}]})
    new = json.loads(json.dumps(old))
    new["widgets"][0]["page_size"] = 50
    new["widgets"][0]["query"]["priorities"] = [1, 2]
    new["widgets"] = new["widgets"][::-1] + [{"title": "By state", "type": "pie", "query": {"scope": "raised_by_me"}}]
    new["refresh_minutes"] = 10
    changes = sd.describe_changes(old, sd.clean_spec(new))
    assert '"Open Incidents": rows per page 50' in changes
    assert any(c.startswith('"Open Incidents": now shows') and "P1,P2" in c for c in changes)
    assert 'Added "By state" (pie)' in changes and "Changed the widget order" in changes
    assert "Auto-refresh every 10 minutes" in changes
    assert sd.describe_changes(old, old) == []


def test_ai_edit_that_cannot_be_done_changes_nothing_and_says_so():
    current = sd.clean_spec({"name": "Team", "widgets": [{"id": "aaaaaa", "type": "table", "query": {}}]})
    out = sd._result({"spec": {}, "not_possible": "Jarvis can't email dashboards."}, current)
    assert out == {"spec": current, "changes": [], "note": "Jarvis can't email dashboards."}
    same = sd._result({"spec": current, "not_possible": ""}, current)       # silently "done" is not allowed
    assert same["changes"] == [] and same["note"].startswith("Nothing needed changing")
    bare = sd._result({"name": "New", "widgets": [{"type": "kpi", "query": {}}]}, None)   # old bare-spec shape
    assert bare["spec"]["name"] == "New" and bare["changes"] == []
    with pytest.raises(sd.DashboardError):
        sd._result({"spec": {}, "not_possible": "no"}, None)


def test_draft_endpoint_returns_changes_and_note(client, monkeypatch):
    monkeypatch.setattr(jarvis, "_snow_teams", lambda user_id, token: ["US Payroll Tech SAP-OPS"])
    current = {"name": "Team", "widgets": [{"id": "aaaaaa", "title": "Open Incidents", "type": "table", "query": {}}]}

    async def fake(request, prompt, system, max_tokens=0):
        assert "CURRENT DASHBOARD" in prompt and "Previous/Next" in system
        spec = json.loads(json.dumps(current))
        spec["widgets"][0]["page_size"] = 50
        return {"spec": spec, "not_possible": ""}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake)
    r = client.post("/api/snow/dashboards/draft", json={"prompt": "show the next set of incidents", "spec": current},
                    headers={"Authorization": "Bearer t"}).json()
    assert r["ok"] and r["spec"]["widgets"][0]["page_size"] == 50
    assert r["changes"] == ['"Open Incidents": rows per page 50'] and r["note"] == ""


class FakeDB:
    rows: list = []

    def _set_auth_token(self, request):
        return self

    def ensure_table(self, *a, **k):
        return {}

    @staticmethod
    def _match(row, filters):
        return all(row.get(f["column"]) == f["value"] for f in filters)

    def query_rows(self, table, filters, limit=100):
        return [dict(r) for r in FakeDB.rows if self._match(r, filters)][:limit]

    def insert_rows(self, table, rows):
        FakeDB.rows.extend(dict(r) for r in rows)
        return len(rows)

    def update_rows(self, table, rows, keys):
        n = 0
        for new in rows:
            for r in FakeDB.rows:
                if all(r.get(k) == new[k] for k in keys):
                    r.update(new)
                    n += 1
        return n

    def delete_rows(self, table, filters):
        before = len(FakeDB.rows)
        FakeDB.rows = [r for r in FakeDB.rows if not self._match(r, filters)]
        return before - len(FakeDB.rows)


@pytest.fixture
def db(monkeypatch):
    FakeDB.rows = []
    monkeypatch.setattr(sd, "PersistenceDBClient", FakeDB)
    monkeypatch.setattr(sd, "_ready", True)
    return FakeDB


SPEC = {"name": "Team", "widgets": [{"type": "kpi", "query": {"scope": "assigned_to_me", "active": True}}]}


def test_dashboards_are_private_to_their_owner(db):
    alice, bob = sd.Dashboards(None, "alice"), sd.Dashboards(None, "bob")
    saved = alice.save(SPEC)
    assert [d["name"] for d in alice.list()] == ["Team"] and bob.list() == []
    shared = bob.get(saved["dashboard_id"])                                # a shared link opens read-only
    assert shared["owner"] is False and shared["spec"]["name"] == "Team"
    with pytest.raises(sd.DashboardError) as e:
        bob.save({**SPEC, "name": "Hijack"}, saved["dashboard_id"])
    assert e.value.status == 403
    assert bob.delete(saved["dashboard_id"]) == 0 and alice.get(saved["dashboard_id"])["spec"]["name"] == "Team"
    alice.save({**SPEC, "name": "Renamed"}, saved["dashboard_id"])
    assert alice.list()[0]["name"] == "Renamed"
    assert alice.delete(saved["dashboard_id"]) == 1 and alice.list() == []


def test_bad_dashboard_id_is_not_queried(db):
    assert sd.Dashboards(None, "alice").get("x' OR 1=1 --") is None


# ── API ─────────────────────────────────────────────────────────────────────────────────────────────────────────────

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


def test_widget_runs_with_the_viewers_token(client, monkeypatch):
    seen = []
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: seen.append((token, fresh)) or (
        [sn.normalise(rec("INC55000001", prio=2))], False))
    r = client.post("/api/snow/widget", json={"widget": {"type": "bar", "group_by": "priority",
                                                         "query": {"scope": "assigned_to_me"}}, "fresh": True},
                    headers={"Authorization": "Bearer viewer-token"})
    assert r.status_code == 200 and r.json()["buckets"] == [{"label": "2 - High", "value": 1}]
    assert seen == [("viewer-token", True)]


def test_commit_endpoint_reports_writes_off_and_audits(client, monkeypatch):
    monkeypatch.setattr(sn, "call_tool", FakeSnow(mine=["INC55000001"], everyone=[rec("INC55000001")]))
    r = client.post("/api/snow/incidents/commit", json={"op": "notes", "number": "INC55000001", "fields": {"comments": "x"}},
                    headers={"Authorization": "Bearer t"})
    assert r.status_code == 503 and r.json()["code"] == "writes_disabled"
    assert client.audits[-1][0] == "snow_incident_failed"


def test_commit_endpoint_success_is_audited(client, monkeypatch):
    monkeypatch.setenv("SERVICENOW_ALLOW_WRITES", "true")
    monkeypatch.setattr(sn, "call_tool", FakeSnow(mine=["INC55000001"], everyone=[rec("INC55000001")]))
    r = client.post("/api/snow/incidents/commit", json={"op": "notes", "number": "INC55000001",
                                                        "fields": {"work_notes": "on it"}},
                    headers={"Authorization": "Bearer t"})
    assert r.status_code == 200 and r.json()["number"] == "INC55000001"
    intent, target, approved, detail = client.audits[-1]
    assert (intent, target, approved) == ("snow_incident_notes", "INC55000001", True) and detail["fields"] == ["work_notes"]


def test_dashboard_crud_endpoints(client):
    r = client.post("/api/snow/dashboards", json={"spec": SPEC})
    did = r.json()["dashboard_id"]
    assert client.get("/api/snow/dashboards").json()["dashboards"][0]["dashboard_id"] == did
    got = client.get(f"/api/snow/dashboards/{did}").json()
    assert got["owner"] is True and "owner_id" not in got
    assert client.delete(f"/api/snow/dashboards/{did}").status_code == 200
    assert client.get(f"/api/snow/dashboards/{did}").status_code == 404


def test_chat_dashboard_action_builds_and_saves(client, monkeypatch):
    monkeypatch.setattr(jarvis, "_snow_teams", lambda user_id, token: ["US Payroll Tech SAP-OPS"])
    monkeypatch.setattr(jarvis.llm, "complete_json_sync", lambda request, prompt, system, max_tokens=0: {
        "name": "Payroll team", "widgets": [
            {"title": "Open", "type": "kpi", "query": {"scope": "group", "groups": ["US Payroll Tech SAP-OPS"],
                                                       "active": True}}]})
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: ([sn.normalise(rec("INC55000001"))], False))
    r = client.post("/api/actions/execute", json={"type": "snow_dashboard", "title": "Team dashboard",
                                                  "params": {"request": "my team's open incidents"}},
                    headers={"Authorization": "Bearer t"})
    body = r.json()
    assert r.status_code == 200 and body["result"]["view_link"].startswith("/#servicenow/")
    assert "Open: 1 right now." in body["message"]
    assert client.get("/api/snow/dashboards").json()["dashboards"][0]["name"] == "Payroll team"


def test_agent_offers_servicenow_actions_but_never_writes():
    prompt = agent.system_prompt(types.SimpleNamespace(first_name="R", display_name="R", job_title="E",
                                                       department="D", work_location="L", manager_name=None,
                                                       manager_email=None, country="IN"),
                                 "home_office", {"source": "live", "data": {}})
    assert '"snow_dashboard"' in prompt and '"snow_incident"' in prompt and "never invent incident numbers" in prompt
    text, action = agent.split_action('Done.<action>{"type":"snow_incident","params":{"op":"notes"}}</action>')
    assert action["type"] == "snow_incident" and text == "Done."
