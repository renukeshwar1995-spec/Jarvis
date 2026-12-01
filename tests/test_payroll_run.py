"""Overnight payroll run companion: Central time, run state (progress, projection, RAG, corrections), learned step
times, insert-only storage, every route behind the feature, Teams updates only after opt-in, export, removability."""
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openpyxl import load_workbook  # noqa: E402

import app as jarvis  # noqa: E402
from services import knowledge_base as kb  # noqa: E402
from services import messaging  # noqa: E402
from services import payroll_run as pr  # noqa: E402
from services.excel_export import build_workbook  # noqa: E402
from services.identity import AssociateProfile  # noqa: E402

UTC = timezone.utc
STEPS = [{"id": "a", "label": "Step A", "help": "", "minutes": 30}, {"id": "b", "label": "Step B", "help": "", "minutes": 60},
         {"id": "c", "label": "Step C", "help": "", "minutes": 30}]
T0 = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)               # Sat 28 Nov 21:00 CST
RUN = {"run_id": "r" * 16, "template_id": "us_weekly", "template_name": "US weekly payroll", "steps": STEPS,
       "ppe": "2026-11-27", "payroll_area": "US weekly", "deadline_utc": "2026-11-29T12:00:00Z",   # Sun 06:00 CST
       "started_by": "a@contoso.com", "started_by_name": "A", "started_at": "2026-11-29T03:00:00Z"}
_n = [0]


def ev(event, at, step="", note="", by="a@contoso.com", corrects="", data=None, recorded=None):
    _n[0] += 1
    return {"event_id": f"{_n[0]:016x}", "run_id": RUN["run_id"], "step_id": step, "event": event, "at_utc": pr.iso(at),
            "recorded_at": pr.iso(recorded or at), "recorded_by": by, "recorded_by_name": by.split("@")[0],
            "source": "manual", "note": note, "corrects_event_id": corrects, "data": json.dumps(data) if data else ""}


# ── Central time ──────────────────────────────────────────────────────────────────────────────────────────────
def test_central_time_and_daylight_saving():
    assert pr.central_offset(datetime(2026, 1, 15, 12, tzinfo=UTC)) == timedelta(hours=-6)
    assert pr.central_offset(datetime(2026, 7, 15, 12, tzinfo=UTC)) == timedelta(hours=-5)
    assert pr.central_offset(datetime(2026, 3, 8, 7, 59, tzinfo=UTC)) == timedelta(hours=-6)    # 01:59 CST
    assert pr.central_offset(datetime(2026, 3, 8, 8, 0, tzinfo=UTC)) == timedelta(hours=-5)     # 03:00 CDT
    assert pr.central_offset(datetime(2026, 11, 1, 6, 59, tzinfo=UTC)) == timedelta(hours=-5)
    assert pr.central_offset(datetime(2026, 11, 1, 7, 0, tzinfo=UTC)) == timedelta(hours=-6)
    local = datetime(2026, 11, 29, 6, 0)
    assert pr.from_central(local) == datetime(2026, 11, 29, 12, 0, tzinfo=UTC) and pr.to_central(pr.from_central(local)) == local
    assert pr.from_central(datetime(2026, 7, 5, 6, 0)) == datetime(2026, 7, 5, 11, 0, tzinfo=UTC)
    assert pr.central_label(datetime(2026, 11, 29, 12, 0, tzinfo=UTC)) == "Sun 29 Nov 06:00 CST"


def test_deadline_is_the_next_sunday_six_am_central():
    assert pr.deadline_after(T0) == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    sunday_7am = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)
    assert pr.deadline_after(sunday_7am) == datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    assert pr.deadline_after(datetime(2026, 7, 4, 3, 0, tzinfo=UTC)) == datetime(2026, 7, 5, 11, 0, tzinfo=UTC)


# ── templates ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_default_template_follows_payroll_34052():
    labels = [s["label"] for s in pr.DEFAULT_TEMPLATES["us_weekly"]["steps"]]
    assert labels[2] == "Central person (ZPY_CENTRALPERSON_US)" and labels[3] == "Pre-bank file (Pre-DME)"
    assert labels[-1] == "Files confirmed at JPMorgan" and len(labels) == 8


def test_template_validation():
    t = pr.clean_template("us_weekly", {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "06:00",
                                        "steps": [{"label": "Reports part 1", "minutes": "45"}, {"label": "Reports part 1", "minutes": 5}]})
    assert [s["id"] for s in t["steps"]] == ["reports_part_1", "reports_part_1_2"] and t["steps"][0]["minutes"] == 45
    for bad in ({"name": "US", "deadline_weekday": 6, "deadline_time": "06:00", "steps": STEPS},
                {"name": "US weekly", "deadline_weekday": 9, "deadline_time": "06:00", "steps": STEPS},
                {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "6am", "steps": STEPS},
                {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "06:00", "steps": []},
                {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "06:00", "steps": [{"label": "x", "minutes": 5}]},
                {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "06:00", "steps": [{"label": "Step", "minutes": 999}]},
                {"name": "US weekly", "deadline_weekday": 6, "deadline_time": "06:00", "steps": [{"label": "WIN 212345678", "minutes": 5}]}):
        with pytest.raises(pr.RunError):
            pr.clean_template("us_weekly", bad)


# ── run state ─────────────────────────────────────────────────────────────────────────────────────────────────
def test_progress_projection_and_green():
    events = [ev("done", T0 + timedelta(minutes=20), "a"), ev("started", T0 + timedelta(minutes=25), "b")]
    st = pr.run_state(RUN, events, T0 + timedelta(minutes=45))
    a, b, c = st["steps"]
    assert (a["state"], a["actual_minutes"], b["state"], b["elapsed_minutes"], c["state"]) == ("done", None, "running", 20, "pending")
    assert st["done"] == 1 and st["current_step"] == "b" and st["rag"] == "green" and st["status"] == "open"
    assert st["projected_finish"] == pr.iso(T0 + timedelta(minutes=45 + 40 + 30))
    assert st["minutes_to_deadline"] == 9 * 60 - 45 and st["headline"].startswith("On track: projected finish")


def test_overrun_is_amber_and_late_projection_or_problem_is_red():
    events = [ev("started", T0, "a")]
    assert pr.run_state(RUN, events, T0 + timedelta(minutes=40))["rag"] == "amber"            # 40 > 30 expected
    late = pr.run_state(RUN, [ev("started", T0, "a")], T0 + timedelta(hours=8, minutes=10))
    assert late["rag"] == "red" and "after the deadline" in late["headline"]
    prob = pr.run_state(RUN, [ev("problem", T0, "a", "DME abended")], T0 + timedelta(minutes=5))
    assert prob["rag"] == "red" and prob["headline"] == "Problem at Step A." and prob["steps"][0]["problem_note"] == "DME abended"


def test_durations_use_started_or_the_previous_done():
    events = [ev("started", T0, "a"), ev("done", T0 + timedelta(minutes=25), "a"),
              ev("done", T0 + timedelta(minutes=95), "b")]
    st = pr.run_state(RUN, events, T0 + timedelta(minutes=100))
    assert [s["actual_minutes"] for s in st["steps"]] == [25, 70, None]


def test_corrections_void_entries_and_can_reopen_a_run():
    wrong = ev("done", T0 + timedelta(minutes=10), "a")
    fix = ev("correction", T0 + timedelta(minutes=12), "a", "tapped the wrong step", corrects=wrong["event_id"])
    st = pr.run_state(RUN, [wrong, fix], T0 + timedelta(minutes=15))
    assert st["steps"][0]["state"] == "pending" and pr.voided_ids([wrong, fix]) == {wrong["event_id"]}
    done = [ev("done", T0 + timedelta(minutes=m), s) for m, s in ((20, "a"), (80, "b"), (110, "c"))]
    end = ev("run_completed", T0 + timedelta(minutes=115))
    closed = pr.run_state(RUN, done + [end], T0 + timedelta(hours=3))
    assert closed["status"] == "completed" and closed["rag"] == "green" and closed["projected_finish"] == pr.iso(T0 + timedelta(minutes=110))
    reopen = ev("correction", T0 + timedelta(hours=3), note="closed too early", corrects=end["event_id"])
    assert pr.run_state(RUN, done + [end, reopen], T0 + timedelta(hours=3))["status"] == "open"
    assert pr.run_state(RUN, [ev("run_cancelled", T0, note="test")], T0)["status"] == "cancelled"


def test_claimed_time_is_kept_next_to_the_recorded_time():
    e = ev("done", T0 + timedelta(minutes=30), "a", recorded=T0 + timedelta(hours=2))
    assert pr.run_state(RUN, [e], T0 + timedelta(hours=2))["steps"][0]["done_at"] == pr.iso(T0 + timedelta(minutes=30))


def test_expected_minutes_learn_from_completed_runs():
    def hist(a_min, b_min):
        return (STEPS, [ev("started", T0, "a"), ev("done", T0 + timedelta(minutes=a_min), "a"),
                        ev("done", T0 + timedelta(minutes=a_min + b_min), "b")])
    one = pr.learned_minutes(STEPS, [hist(10, 50)])
    assert one["a"] == {"minutes": 30, "source": "template estimate"}                 # one run isn't enough
    three = pr.learned_minutes(STEPS, [hist(10, 50), hist(20, 70), hist(60, 90)])
    assert three["a"] == {"minutes": 20, "source": "median of 3 runs"} and three["b"]["minutes"] == 70
    assert three["c"]["source"] == "template estimate"


def test_teams_state_is_per_person_and_latest_wins():
    on = ev("teams_on", T0, data={"recipients": [{"id": "u1", "name": "Joetta", "email": "j@contoso.com"}]})
    assert pr.teams_state([on], "A@contoso.com")["on"] is True
    assert pr.teams_state([on], "b@contoso.com")["on"] is False
    assert pr.teams_state([on, ev("teams_off", T0 + timedelta(minutes=1))], "a@contoso.com")["on"] is False
    st = pr.run_state(RUN, [ev("done", T0, "a")], T0)
    text = pr.teams_message(RUN, STEPS[0], "done", "A Person", st)
    assert "Step A - DONE" in text and "Progress 1/3" in text and "Deadline Sun 29 Nov 06:00 CST" in text


def test_export_has_steps_and_the_full_log_with_corrections():
    wrong = ev("done", T0, "a")
    events = [wrong, ev("correction", T0 + timedelta(minutes=1), "a", "wrong step", corrects=wrong["event_id"]),
              ev("done", T0 + timedelta(minutes=5), "a")]
    st = pr.run_state(RUN, events, T0 + timedelta(minutes=6))
    data, _ = build_workbook("Payroll run", pr.export_markdown(RUN, st, events), {"Run": RUN["run_id"]})
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames == ["Steps", "Event log", "About"]
    log_rows = [[c.value for c in r] for r in wb["Event log"].iter_rows(min_row=2)]
    assert len(log_rows) == 3 and any(r[9] == "yes" for r in log_rows) and any("(done)" in str(r[8]) for r in log_rows)
    steps = [[c.value for c in r] for r in wb["Steps"].iter_rows(min_row=2)]
    assert steps[0][1] == "Step A" and steps[0][5] == "Sat 28 Nov 21:05 CST"


# ── routes ────────────────────────────────────────────────────────────────────────────────────────────────────
class FakeDB:
    """Runs and events may only be INSERTED: any update or delete on them fails the test."""

    def __init__(self):
        self.tables = {pr.T_TEMPLATES: [], pr.T_RUNS: [], pr.T_EVENTS: []}

    def ensure_table(self, *a, **k):
        return {}

    def query_rows(self, table, filters=None, limit=1000, **k):
        rows = [dict(r) for r in self.tables[table]]
        for f in filters or []:
            assert f["op"] == "eq"
            rows = [r for r in rows if r.get(f["column"]) == f["value"]]
        return rows[:limit]

    def insert_rows(self, table, rows):
        keys = {pr.T_RUNS: "run_id", pr.T_EVENTS: "event_id", pr.T_TEMPLATES: "template_id"}[table]
        assert not {r[keys] for r in rows} & {r[keys] for r in self.tables[table]}
        self.tables[table] += [dict(r) for r in rows]
        return len(rows)

    def upsert_rows(self, table, rows, conflict):
        assert table == pr.T_TEMPLATES, "runs and events are insert-only"
        for r in rows:
            self.tables[table] = [x for x in self.tables[table] if x["template_id"] != r["template_id"]] + [dict(r)]
        return len(rows)

    def update_rows(self, *a, **k):
        raise AssertionError("never update")

    def delete_rows(self, *a, **k):
        raise AssertionError("never delete")


class FakeMemory:
    audits = []

    def __init__(self, *a, **k):
        pass

    def audit(self, intent, target, approved=True, detail=None):
        FakeMemory.audits.append((intent, target, detail))


@pytest.fixture
def client(monkeypatch):
    allowed = {"features": ["payroll_run"]}
    db = FakeDB()
    profile = AssociateProfile(user_id="u1", email="a@contoso.com", display_name="A Person")
    monkeypatch.setattr(jarvis, "_my_features", lambda request: allowed["features"])
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "resolve_profile", lambda request: profile)
    monkeypatch.setattr(kb, "_client", lambda request: db)
    monkeypatch.setattr(kb, "verified_identity", lambda request: {"email": "a@contoso.com", "groups": []})
    monkeypatch.setattr(pr, "_ready", set())
    monkeypatch.setattr(pr, "_hist_cache", {})
    FakeMemory.audits = []
    return TestClient(jarvis.app), allowed, db


def _start(c, **kw):
    body = {"template_id": "us_weekly", "ppe": datetime.now(UTC).date().isoformat(), **kw}
    return c.post("/api/payroll/runs", json=body)


def test_every_run_route_needs_the_feature(client):
    c, allowed, _ = client
    allowed["features"] = ["payroll_board"]
    rid = "a" * 16
    for method, path, kw in (("get", "/api/payroll/runs", {}), ("get", "/api/payroll/runs/templates", {}),
                             ("put", "/api/payroll/runs/templates/us_weekly", {"json": {}}),
                             ("post", "/api/payroll/runs", {"json": {}}), ("get", f"/api/payroll/runs/{rid}", {}),
                             ("post", f"/api/payroll/runs/{rid}/events", {"json": {}}),
                             ("post", f"/api/payroll/runs/{rid}/corrections", {"json": {}}),
                             ("post", f"/api/payroll/runs/{rid}/end", {"json": {}}),
                             ("post", f"/api/payroll/runs/{rid}/teams/preview", {"json": {}}),
                             ("post", f"/api/payroll/runs/{rid}/teams", {"json": {}}),
                             ("get", f"/api/payroll/runs/{rid}/alerts", {}), ("get", f"/api/payroll/runs/{rid}/export", {})):
        assert getattr(c, method)(path, **kw).status_code == 403, path


def test_start_record_correct_close_and_export(client):
    c, _, db = client
    r = _start(c).json()
    assert r["ok"] and r["state"]["total"] == 8 and r["state"]["status"] == "open" and r["state"]["deadline_ct"].startswith("Sun")
    rid = r["run"]["run_id"]
    assert FakeMemory.audits[-1][0] == "payroll_run_started"
    assert _start(c).status_code == 409                                             # one open run per template + PPE

    base = f"/api/payroll/runs/{rid}"
    r = c.post(base + "/events", json={"step_id": "live_payroll", "event": "done"}).json()
    assert r["state"]["steps"][0]["state"] == "done" and r["state"]["current_step"] == "reports_1"
    assert "teams_result" in r and r["teams_result"] is None                        # updates not switched on
    assert c.post(base + "/events", json={"step_id": "reports_1", "event": "problem"}).status_code == 400   # needs a note
    assert c.post(base + "/events", json={"step_id": "nope", "event": "done"}).status_code == 400
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert c.post(base + "/events", json={"step_id": "reports_1", "event": "done", "at": future}).status_code == 400
    assert c.post(base + "/events", json={"event": "note", "note": "WIN 212345678 stuck"}).status_code == 400
    earlier = (datetime.now(UTC) - timedelta(minutes=30)).replace(microsecond=0)
    r = c.post(base + "/events", json={"step_id": "reports_1", "event": "done", "at": earlier.isoformat()}).json()
    entry = next(e for e in r["events"] if e["step_id"] == "reports_1")
    assert entry["at_utc"] == pr.iso(earlier) and entry["recorded_at"] != entry["at_utc"]

    r = c.post(base + "/corrections", json={"event_id": entry["event_id"], "reason": "wrong step"}).json()
    assert r["state"]["steps"][1]["state"] == "pending" and entry["event_id"] in r["voided"]
    assert c.post(base + "/corrections", json={"event_id": entry["event_id"], "reason": "again"}).status_code == 400

    assert c.post(base + "/end", json={"outcome": "completed"}).status_code == 400  # not all done: note required
    r = c.post(base + "/end", json={"outcome": "completed", "note": "rest confirmed in PCC"}).json()
    assert r["state"]["status"] == "completed"
    assert c.post(base + "/events", json={"step_id": "dme", "event": "done"}).status_code == 409
    assert [x["run_id"] for x in c.get("/api/payroll/runs").json()["runs"]] == [rid]

    x = c.get(base + "/export")
    assert x.status_code == 200 and load_workbook(io.BytesIO(x.content)).sheetnames == ["Steps", "Event log", "About"]
    assert len(db.tables[pr.T_RUNS]) == 1 and len(db.tables[pr.T_EVENTS]) == 4      # nothing updated, all inserted


def test_templates_list_and_save(client):
    c, _, db = client
    t = c.get("/api/payroll/runs/templates").json()
    assert [x["template_id"] for x in t["templates"]] == ["us_weekly", "us_biweekly"] and t["templates"][0]["default"]
    body = {"name": "US weekly payroll", "deadline_weekday": 6, "deadline_time": "05:30",
            "steps": [{"id": "live_payroll", "label": "Live payroll complete", "minutes": 10}, {"label": "Bank files", "minutes": 40}]}
    saved = c.put("/api/payroll/runs/templates/us_weekly", json=body).json()["template"]
    assert saved["deadline_time"] == "05:30" and [s["id"] for s in saved["steps"]] == ["live_payroll", "bank_files"]
    assert saved["updated_by"] == "a@contoso.com" and FakeMemory.audits[-1][0] == "payroll_run_template_saved"
    assert c.put("/api/payroll/runs/templates/made_up", json=body).status_code == 404
    assert _start(c).json()["state"]["total"] == 2                                  # new runs use the saved steps


def test_teams_updates_only_after_opt_in_and_sent_as_the_user(client, monkeypatch):
    c, _, db = client
    person = {"id": "u-joetta", "name": "Joetta Ames", "email": "joetta.ames@contoso.com", "title": "", "office": ""}
    sent = []
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (
        AssociateProfile(user_id="u1", email="a@contoso.com", display_name="A Person"), {"connected": True}))
    monkeypatch.setattr(messaging, "prepare", lambda request, action, user, connected: (
        {**action, "params": {"to": [person], "message": "preview"}}, None))
    monkeypatch.setattr(messaging, "_verified", lambda request, people: [person])
    monkeypatch.setattr(messaging, "send_teams", lambda request, p: sent.append(p) or {"to": [person["email"]]})
    rid = _start(c).json()["run"]["run_id"]
    base = f"/api/payroll/runs/{rid}"
    c.post(base + "/events", json={"step_id": "live_payroll", "event": "done"})
    assert sent == []                                                              # not switched on yet
    prev = c.post(base + "/teams/preview", json={"to": ["Joetta Ames"]}).json()
    assert prev["recipients"] == [person] and "DONE" in prev["sample"]
    r = c.post(base + "/teams", json={"on": True, "recipients": prev["recipients"]}).json()
    assert r["teams"] == {"on": True, "recipients": [{"id": "u-joetta", "name": "Joetta Ames", "email": "joetta.ames@contoso.com"}]}
    r = c.post(base + "/events", json={"step_id": "reports_1", "event": "done"}).json()
    assert len(sent) == 1 and "US reports part 1 - DONE" in sent[0]["message"] and sent[0]["to"] == [r["teams"]["recipients"][0]]
    assert r["teams_result"]["sent"] == 1 and any(e["event"] == "teams_sent" for e in r["events"])
    c.post(base + "/events", json={"step_id": "central_person", "event": "started"})
    assert len(sent) == 1                                                          # only Done / Problem send
    c.post(base + "/teams", json={"on": False})
    c.post(base + "/events", json={"step_id": "central_person", "event": "done"})
    assert len(sent) == 1


def test_alerts_use_the_board_reader_with_the_users_token(client, monkeypatch):
    c, _, _ = client
    from services import payroll_board
    seen = {}

    def fake_window(token, groups, since, until, fresh=False):
        seen.update(token=token, groups=groups)
        now = datetime.now(UTC).isoformat()
        return [{"number": "INC1", "short_description": "PVUS12BU (4fkx2) abended with CTMERRJOBCC", "state": "Assigned",
                 "contact_type": "Alert", "opened_at": now, "updated_at": now, "url": "u", "priority_code": 4},
                {"number": "INC2", "short_description": "PPE 11/27 | SAP Error Logs | P | WINs Unique:1 | X", "state": "Assigned",
                 "contact_type": "Alert", "opened_at": now, "updated_at": now, "url": "u", "priority_code": 4}], False
    monkeypatch.setattr(jarvis, "_snow_token", lambda request: "user-token")
    monkeypatch.setattr(payroll_board, "fetch_window", fake_window)
    rid = _start(c).json()["run"]["run_id"]
    r = c.get(f"/api/payroll/runs/{rid}/alerts").json()
    assert seen["token"] == "user-token" and [a["number"] for a in r["alerts"]] == ["INC1"]


def test_feature_c_is_removable():
    root = Path(jarvis.__file__).parent
    api_src = (root / "services" / "payroll_run_api.py").read_text(encoding="utf-8")
    svc_src = (root / "services" / "payroll_run.py").read_text(encoding="utf-8")
    assert "import app" not in api_src and "from app" not in api_src and "import app" not in svc_src
    marked = [ln for ln in (root / "app.py").read_text(encoding="utf-8").splitlines() if "payroll_run (removable)" in ln]
    assert len(marked) == 2
    html = [ln for ln in (root / "static" / "index.html").read_text(encoding="utf-8").splitlines() if "payroll_run (removable)" in ln]
    assert len(html) == 2
    other = [p for p in ("app.js", "payroll-board.js", "payroll-intake.js", "app.css")
             if "payrollrun" in (root / "static" / p).read_text(encoding="utf-8") or "payroll-run" in (root / "static" / p).read_text(encoding="utf-8")]
    assert other == []                                                             # nothing else refers to C
