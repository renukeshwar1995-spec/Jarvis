"""Payroll week board: alert parsing (real title shapes), grouping, readiness, flags, noise rules, past fixes, sharing,
per-user caching, the feature guard on every route, and the Teams/Excel reuse."""
import asyncio
import io
import os
from datetime import date, datetime, timezone

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import app as jarvis  # noqa: E402
from services import knowledge_base as kb  # noqa: E402
from services import messaging, servicenow  # noqa: E402
from services import payroll_board as pb  # noqa: E402
from services.excel_export import build_workbook  # noqa: E402
from services.identity import AssociateProfile  # noqa: E402

NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
PPE = date(2026, 11, 27)


def row(number, title, state="Assigned", opened="2026-11-20T10:00:00Z", updated=None, contact="Alert", prio=4,
        notes="", assigned="A Person"):
    return {"number": number, "short_description": title, "state": state, "priority": f"{prio} - x", "priority_code": prio,
            "contact_type": contact, "opened_at": opened, "updated_at": updated or opened, "assigned_to": assigned,
            "url": f"https://sn/{number}", "close_notes": notes, "resolved_at": None, "closed_at": None}


# ── reading titles ────────────────────────────────────────────────────────────────────────────────────────────
def test_parse_title_real_shapes():
    p = pb.parse_title("PPE 11/27 | SAP Error Logs | PYI366 | WINs Unique:2 | DUPLICATE DATA")
    assert p == {"month": 11, "day": 27, "source_text": "SAP Error Logs", "interface": "PYI366", "wins": 2,
                 "message": "DUPLICATE DATA"}
    p = pb.parse_title("USPAYMODHYPE: PPE 10/16 | SAP Error Logs | PYI344 | WINs Unique:1 |  Update Error for IT0195")
    assert p["interface"] == "PYI344" and p["message"] == "Update Error for IT0195"
    p = pb.parse_title('PPE 11/27 | TART Recon Report - GTA - GTA Regular | PYI338 | WINs Unique:40 | """RESCIND RECORD')
    assert p["source_text"].startswith("TART") and p["wins"] == 40 and p["message"] == "RESCIND RECORD"
    assert pb.parse_title("Direct deposit issue") is None


def test_normalise_groups_variants_but_keeps_report_names():
    n = pb.normalise_message
    assert n("Workday Compare Issue - Wage Type 185") == n("Workday Compare Issue - Wage Type 6")
    assert n("Garnishment Document 0003 ends at xx/xx/xxxx,") == n("Garnishment Document 0001 ends at 01/02/2026")
    assert n("Missing source records detected in TART report gta_regular_sap_20261113_1114") != \
        n("Missing source records detected in TART report gta_retro_sap_20261113_1114")
    assert n("(3lutv) abended with CTMERRJOBCC") == n("(4fkx2) abended with CTMERRJOBCC") == "abended with ctmerrjobcc"
    assert pb.display_message("(3lutv) abended with CTMERRJOBCC") == "abended with CTMERRJOBCC"
    assert pb.search_phrase("Garnishment Document 0003 ends at xx/xx/xxxx,") == "Garnishment Document"
    assert pb.search_phrase("Record is missing in sap file") == "Record is missing in sap file"


def test_sources_and_pay_periods():
    read = lambda r: pb.read_ticket(r, NOW)
    t = read(row("INC1", "PVUS12BU (4fkx2) abended with CTMERRJOBCC"))
    assert (t["source"], t["interface"], t["message"], t["ppe"]) == ("jobs", "PVUS12BU", "abended with CTMERRJOBCC", None)
    t = read(row("INC2", "Missing source records detected in TART report gta_retro_sap_20261113_1114 for pay period PPE-20261113."))
    assert t["source"] == "tart" and t["ppe"] == "2026-11-13"
    t = read(row("INC3", "PPE 11/13 | Process integrations | manually", contact="Self-service"))
    assert t["source"] == "people" and t["ppe"] == "2026-11-13" and t["interface"] == ""
    t = read(row("INC4", "FTE ERROR ::Caught IOException"))
    assert t["source"] == "jobs"
    t = read(row("INC5", "PPE 12/31 | SAP Error Logs | PYE1 | WINs Unique:1 | x", opened="2027-01-02T00:00:00Z"))
    assert t["ppe"] == "2026-12-31"                                     # year chosen from the opened date


# ── one pay period ────────────────────────────────────────────────────────────────────────────────────────────
def _rows():
    return [
        row("INC11", "PPE 11/27 | Workday | PYI352 | WINs Unique:2 | Workday Compare Issue - Wage Type 185",
            opened="2026-11-19T10:00:00Z"),                                                   # 100 h old: stuck
        row("INC12", "PPE 11/27 | Workday | PYI352 | WINs Unique:4 | Workday Compare Issue - Wage Type 6",
            opened="2026-11-23T10:00:00Z"),                                                   # 5 h old
        row("INC13", "PPE 11/27 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA", state="Closed",
            notes="Reprocessed the file after removing duplicates."),
        row("INC14", "PPE 11/27 | TART Recon Report - GTA - GTA Accrual Balance | PYI338 | WINs Unique:3 | Missing SOURCE gta_balance",
            opened="2026-11-22T10:00:00Z"),
        row("INC15", "HRX0150D abended with U0008 on WMP9. (GGEKF.00001/J0014141)", state="Closed",
            opened="2026-11-21T10:00:00Z"),
        row("INC16", "Associates not paid holiday premium", contact="Self-service", prio=2,
            opened="2026-11-23T12:00:00Z"),
        row("INC17", "PPE 11/13 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA", opened="2026-11-05T10:00:00Z"),
        row("INC18", "Old people ticket", contact="Self-service", opened="2026-10-01T10:00:00Z"),       # outside window
    ]


RULE = {"rule_id": "a" * 16, "pattern": "missing source gta_balance", "source": "tart",
        "reason": "Saturday timing", "link": "SAPPR-27790"}


def test_board_groups_flags_and_readiness():
    b = pb.build_board(_rows(), None, NOW, 72, [RULE])
    assert b["ppe"] == "2026-11-27" and b["pay_periods"] == ["2026-11-27", "2026-11-13"]
    numbers = {t["number"] for g in b["groups"] for t in g["tickets"]}
    assert numbers == {"INC11", "INC12", "INC13", "INC14", "INC15", "INC16"}         # INC17 other PPE, INC18 too old
    wd = next(g for g in b["groups"] if g["source"] == "workday")
    assert wd["count"] == 2 and wd["variants"] == 2 and wd["message"] == "Workday Compare Issue - Wage Type #"
    assert wd["duplicates"] == 1 and wd["stuck"] == 1 and wd["wins"] == 6 and wd["oldest_open_h"] == 101.0
    sap = next(g for g in b["groups"] if g["source"] == "sap")
    assert sap["fixed_now"] == [{"number": "INC13", "note": "Reprocessed the file after removing duplicates."}]
    noisy = [g for g in b["groups"] if g["noise"]]
    assert len(noisy) == 1 and noisy[0]["noise_reason"] == "Saturday timing" and b["groups"][-1]["noise"]
    ready = {r["source"]: r for r in b["readiness"]}
    assert ready["workday"]["status"] == "red" and "1 older than 72 h" in ready["workday"]["sentence"]
    assert ready["tart"]["status"] == "green" and "1 known false alarm not counted" in ready["tart"]["sentence"]
    assert ready["sap"]["status"] == "green" and ready["jobs"]["status"] == "green"
    assert ready["people"]["status"] == "red" and "1 priority 1-2" in ready["people"]["sentence"]
    assert "other" not in ready and b["status"] == "red"
    assert b["totals"] == {"tickets": 6, "open": 4, "stuck": 1, "duplicates": 1, "noise": 1, "groups": 5, "wins": 10}


def test_amber_when_open_but_young_and_stuck_when_idle():
    young = [row("INC1", "PPE 11/27 | SAP Error Logs | P1 | WINs Unique:1 | X", opened="2026-11-23T10:00:00Z")]
    b = pb.build_board(young, PPE, NOW, 72)
    assert next(r for r in b["readiness"] if r["source"] == "sap")["status"] == "amber"
    idle = [row("INC1", "PPE 11/27 | SAP Error Logs | P1 | WINs Unique:1 | X", opened="2026-11-20T15:00:00Z",
                updated="2026-11-21T10:00:00Z")]                  # 72 h old (not over), idle 53 h > 48 h
    b = pb.build_board(idle, PPE, NOW, 72)
    assert b["groups"][0]["stuck"] == 1


def test_summary_text_and_excel_export_have_no_notes_or_wins():
    b = pb.build_board(_rows(), None, NOW, 72, [RULE])
    text = pb.summary_text(b, ["US Payroll Tech SAP-OPS"])
    assert text.startswith("Payroll week PPE 11/27 (US Payroll Tech SAP-OPS)")
    assert "[RED] Workday compare" in text and "INC11, INC12" in text and "Reprocessed" not in text
    assert len(text) <= messaging.MAX_TEAMS_CHARS
    data, n = build_workbook("Payroll week", pb.export_markdown(b), {"PPE": b["ppe"]})
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Readiness", "Errors", "Tickets", "About"] and n == 5 + 5 + 6   # 5 sources (no "other")
    tickets = [[c.value for c in r] for r in wb["Tickets"].iter_rows(min_row=2)]
    assert {r[0] for r in tickets} == {"INC11", "INC12", "INC13", "INC14", "INC15", "INC16"}


# ── input checks ──────────────────────────────────────────────────────────────────────────────────────────────
def test_input_checks():
    assert pb.clean_groups([]) == list(pb.DEFAULT_GROUPS)
    assert pb.clean_groups([" US Payroll Tech SAP-OPS ", "us payroll tech sap-ops", "HR Tech"]) == \
        ["US Payroll Tech SAP-OPS", "HR Tech"]
    with pytest.raises(pb.BoardError):
        pb.clean_groups(["<script>"])
    with pytest.raises(pb.BoardError):
        pb.clean_groups([f"Team {i}" for i in range(6)])
    assert pb.clean_threshold("48") == 48 and pb.clean_threshold("7") == pb.DEFAULT_THRESHOLD
    assert pb.clean_ppe("2026-11-27") == PPE and pb.clean_ppe("") is None
    with pytest.raises(pb.BoardError):
        pb.clean_ppe("27/11/2026")


def test_rule_validation():
    ok = pb.clean_rule("  Missing SOURCE  gta_balance ", "tart", "Saturday timing", "sappr-27790")
    assert ok == {"pattern": "Missing SOURCE gta_balance", "source": "tart", "reason": "Saturday timing",
                  "link": "SAPPR-27790"}
    for bad in (("ab", "", "reason ok", ""), ("pattern ok", "nope", "reason ok", ""),
                ("pattern ok", "", "ok", ""), ("pattern ok", "", "reason ok", "javascript:alert(1)"),
                ("WIN 212345678 missing", "", "reason ok", ""), ("pattern ok", "", "SSN 123-45-6789", "")):
        with pytest.raises(pb.BoardError):
            pb.clean_rule(*bad)


# ── ServiceNow reads ──────────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def snow(monkeypatch):
    calls = []

    def fake_fetch(token, args, max_rows=300, keep=()):
        calls.append((token, args, keep))
        return [dict(r) for r in _rows()], False
    monkeypatch.setattr(servicenow, "fetch", fake_fetch)
    monkeypatch.setattr(pb, "_cache", {})
    monkeypatch.setattr(pb, "_fix_cache", {})
    return calls


def test_chunks_cover_the_window_with_shared_edges():
    assert pb.chunks(date(2026, 11, 8), date(2026, 11, 17), 4) == [
        (date(2026, 11, 8), date(2026, 11, 12)), (date(2026, 11, 12), date(2026, 11, 16)),
        (date(2026, 11, 16), date(2026, 11, 17))]
    assert pb.chunks(date(2026, 11, 8), date(2026, 11, 8)) == [(date(2026, 11, 8), date(2026, 11, 8))]


def test_window_reads_as_the_user_in_parallel_chunks_and_caches_per_user(snow):
    b = pb.load("tok-a", ["US Payroll Tech SAP-OPS"], None, 72, [], now=NOW)
    assert b["ppe"] == "2026-11-27" and b["groups_read"] == ["US Payroll Tech SAP-OPS"]
    assert b["totals"]["tickets"] == 6                        # same rows from every chunk: de-duplicated
    assert all(c[0] == "tok-a" and c[2] == ("close_notes",) and c[1]["assignment_group"] == "US Payroll Tech SAP-OPS"
               for c in snow)
    ranges = sorted((c[1]["opened_date_from"], c[1]["opened_date_to"]) for c in snow)
    assert ranges == [("2026-11-08", "2026-11-12"), ("2026-11-12", "2026-11-16"), ("2026-11-16", "2026-11-20"),
                      ("2026-11-20", "2026-11-24")]
    pb.load("tok-a", ["US Payroll Tech SAP-OPS"], None, 72, [], now=NOW)
    assert len(snow) == 4                                     # same user + window: cached
    pb.load("tok-b", ["US Payroll Tech SAP-OPS"], None, 72, [], now=NOW)
    assert len(snow) == 8                                     # another user never gets the first user's copy
    pb.load("tok-a", ["US Payroll Tech SAP-OPS"], None, 72, [], fresh=True, now=NOW)
    assert len(snow) == 12
    pb.load("tok-a", ["US Payroll Tech SAP-OPS"], date(2026, 11, 13), 72, [], now=NOW)
    ranges = sorted((c[1]["opened_date_from"], c[1]["opened_date_to"]) for c in snow[12:])
    assert ranges[0][0] == "2026-10-30" and ranges[-1][1] == "2026-11-16" and len(ranges) == 5


def test_a_failed_chunk_fails_the_whole_read(monkeypatch):
    def flaky(token, args, max_rows=300, keep=()):
        if args["opened_date_from"] == "2026-11-12":
            raise servicenow.SnowError("ServiceNow didn't answer.", 502)
        return [], False
    monkeypatch.setattr(servicenow, "fetch", flaky)
    monkeypatch.setattr(pb, "_cache", {})
    with pytest.raises(servicenow.SnowError):
        pb.load("tok", ["US Payroll Tech SAP-OPS"], None, 72, [], now=NOW)


def test_past_fixes_match_the_same_error_and_hide_wins(monkeypatch):
    def fake_fetch(token, args, max_rows=300, keep=()):
        assert args["description_contains"] == "DUPLICATE DATA" and args["opened_date_from"] == "2026-05-27"
        return [row("INC1", "PPE 10/30 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA", state="Closed",
                    notes="Removed WIN 212345678 from the file and reprocessed."),
                row("INC2", "PPE 10/30 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA RECEIVED", state="Closed",
                    notes="other error"),
                row("INC3", "PPE 10/30 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA", notes=""),
                row("INC4", "PPE 10/30 | SAP Error Logs | PYI366 | WINs Unique:1 | DUPLICATE DATA", state="Resolved",
                    notes="Bank acct 0012345678901 updated, file resent.")], False
    monkeypatch.setattr(servicenow, "fetch", fake_fetch)
    out = pb.past_examples("tok", ["US Payroll Tech SAP-OPS"], "sap", "DUPLICATE DATA", now=NOW)
    assert [e["number"] for e in out["examples"]] == ["INC1", "INC4"] or {e["number"] for e in out["examples"]} == {"INC1", "INC4"}
    notes = " ".join(e["note"] for e in out["examples"])
    assert "212345678" not in notes and "[WIN-1]" in notes and "0012345678901" not in notes
    with pytest.raises(pb.BoardError):
        pb.past_examples("tok", ["x"], "people", "anything", now=NOW)


def test_fix_summary_strips_placeholders_and_survives_ai_failure():
    async def good(request, prompt, system, max_tokens):
        assert "212345678" not in prompt
        return {"summary": "Remove the duplicate for [WIN-1] and reprocess the file."}

    async def broken(*a, **k):
        raise RuntimeError("down")
    ex = [{"note": pb.clean_note("Removed WIN 212345678 and reprocessed")}]
    assert asyncio.run(pb.summarise_fixes(None, "DUPLICATE DATA", ex, good)) == \
        "Remove the duplicate for and reprocess the file."
    assert asyncio.run(pb.summarise_fixes(None, "DUPLICATE DATA", ex, broken)) == ""
    assert asyncio.run(pb.summarise_fixes(None, "DUPLICATE DATA", [], good)) == ""


# ── routes ────────────────────────────────────────────────────────────────────────────────────────────────────
class FakeDB:
    def __init__(self):
        self.rows = []

    def ensure_table(self, *a, **k):
        return {}

    def query_rows(self, table, filters=None, limit=1000, **k):
        return [dict(r) for r in self.rows][:limit]

    def upsert_rows(self, table, rows, conflict):
        for r in rows:
            self.rows = [x for x in self.rows if x["rule_id"] != r["rule_id"]] + [dict(r)]
        return len(rows)

    def delete_rows(self, table, filters):
        before = len(self.rows)
        self.rows = [x for x in self.rows if x["rule_id"] != filters[0]["value"]]
        return before - len(self.rows)


class FakeMemory:
    audits = []

    def __init__(self, *a, **k):
        pass

    def audit(self, intent, target, approved=True, detail=None):
        FakeMemory.audits.append((intent, target, detail))


@pytest.fixture
def client(monkeypatch, snow):
    allowed = {"features": ["payroll_board"]}
    db = FakeDB()
    monkeypatch.setattr(jarvis, "_my_features", lambda request: allowed["features"])
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    profile = AssociateProfile(user_id="u1", email="u@contoso.com", display_name="U")
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: profile)
    monkeypatch.setattr(jarvis, "_snow_token", lambda request: "user-token")
    monkeypatch.setattr(kb, "_client", lambda request: db)
    monkeypatch.setattr(kb, "verified_identity", lambda request: {"email": "u@contoso.com", "groups": []})
    monkeypatch.setattr(pb, "_noise_ready", True)
    monkeypatch.setattr(pb, "_rules_snap", {"rows": None, "at": float("-inf")})
    FakeMemory.audits = []
    return TestClient(jarvis.app), allowed, db


def test_every_board_route_needs_the_feature(client):
    c, allowed, _ = client
    allowed["features"] = ["payroll_intake"]
    for method, path, kw in (("get", "/api/payroll/board", {}), ("get", "/api/payroll/board/export", {}),
                             ("get", "/api/payroll/board/rules", {}),
                             ("post", "/api/payroll/board/fixes", {"json": {"source": "sap", "message": "DUPLICATE DATA"}}),
                             ("post", "/api/payroll/board/rules", {"json": {"pattern": "abc", "reason": "abc"}}),
                             ("delete", "/api/payroll/board/rules/" + "a" * 16, {}),
                             ("post", "/api/payroll/board/teams", {"json": {"to": "Priya", "message": "hi"}})):
        assert getattr(c, method)(path, **kw).status_code == 403, path


def test_board_rules_and_export_routes(client):
    c, _, db = client
    r = c.get("/api/payroll/board", params={"ppe": "2026-11-27", "groups": ["US Payroll Tech SAP-OPS"], "threshold": 72}).json()
    assert r["ok"] and r["ppe"] == "2026-11-27" and r["rules_ok"] and r["summary"].startswith("Payroll week PPE 11/27")
    assert c.get("/api/payroll/board", params={"groups": ["<bad>"]}).status_code == 400

    add = c.post("/api/payroll/board/rules", json={"pattern": "missing source gta_balance", "source": "tart",
                                                   "reason": "Saturday timing", "link": "SAPPR-27790"}).json()
    assert add["ok"] and db.rows[0]["added_by"] == "u@contoso.com"
    assert FakeMemory.audits[-1][0] == "payroll_noise_rule_added"
    assert c.post("/api/payroll/board/rules", json={"pattern": "missing source gta_balance", "source": "tart",
                                                    "reason": "again"}).status_code == 400          # duplicate
    r = c.get("/api/payroll/board", params={"ppe": "2026-11-27"}).json()
    assert r["totals"]["noise"] == 1 and r["groups"][-1]["noise"]
    rid = add["rule"]["rule_id"]
    assert c.delete(f"/api/payroll/board/rules/{rid}").json() == {"ok": True}
    assert FakeMemory.audits[-1][:2] == ("payroll_noise_rule_removed", rid)
    assert c.delete(f"/api/payroll/board/rules/{rid}").status_code == 404

    x = c.get("/api/payroll/board/export", params={"ppe": "2026-11-27"})
    assert x.status_code == 200 and x.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert 'filename="payroll-week-PPE-2026-11-27.xlsx"' in x.headers["content-disposition"]
    assert load_workbook(io.BytesIO(x.content)).sheetnames[:3] == ["Readiness", "Errors", "Tickets"]
    assert FakeMemory.audits[-1][0] == "payroll_board_exported"


def test_fixes_route_caches_per_user(client, monkeypatch):
    c, _, _ = client
    calls = []

    async def fake_json(request, prompt, system, max_tokens):
        calls.append(prompt)
        return {"summary": "Reprocess the file."}
    monkeypatch.setattr(jarvis.llm, "complete_json", fake_json)
    body = {"source": "sap", "message": "DUPLICATE DATA", "groups": ["US Payroll Tech SAP-OPS"]}
    first = c.post("/api/payroll/board/fixes", json=body).json()
    assert first["ok"] and first["summary"] == "Reprocess the file." and first["cached"] is False
    assert first["examples"][0]["number"] == "INC13"
    again = c.post("/api/payroll/board/fixes", json=body).json()
    assert again["cached"] is True and len(calls) == 1
    monkeypatch.setattr(jarvis, "_snow_token", lambda request: "someone-else")
    assert c.post("/api/payroll/board/fixes", json=body).json()["cached"] is False


def test_teams_summary_goes_through_the_approval_card(client, monkeypatch):
    c, _, _ = client
    seen = {}

    def fake_prepare(request, action, user_key, connected):
        seen.update(action=action, connected=connected)
        return {**action, "params": {"to": [{"id": "u-priya", "name": "Priya"}], "message": action["params"]["message"]}}, None
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (
        AssociateProfile(user_id="u1", email="u@contoso.com", display_name="U"), {"connected": True}))
    monkeypatch.setattr(messaging, "prepare", fake_prepare)
    r = c.post("/api/payroll/board/teams", json={"to": "Priya", "message": "Payroll week PPE 11/27"}).json()
    assert r["ok"] and r["action"]["type"] == "send_teams_message" and seen["connected"] is True
    assert seen["action"]["params"] == {"to": ["Priya"], "message": "Payroll week PPE 11/27"}
    monkeypatch.setattr(messaging, "prepare", lambda *a: (None, {"text": "I couldn't find **Zed**.", "say": ""}))
    bad = c.post("/api/payroll/board/teams", json={"to": "Zed", "message": "x"})
    assert bad.status_code == 400 and bad.json()["message"] == "I couldn't find Zed."
