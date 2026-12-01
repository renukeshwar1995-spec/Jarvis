"""HTTP routes for the overnight payroll run companion (feature ``payroll_run``). Self-contained: app.py only does

    from services import payroll_run_api                                   # payroll_run (removable)
    app.include_router(payroll_run_api.make_router(__name__))              # payroll_run (removable)

``host`` is the app module's name; its helpers (require_feature, resolve_profile, _profile_and_ms, _snow_token,
_payroll_audit, _snow_error) are looked up on every call, so this module never imports app.py.
Every route requires the ``payroll_run`` feature. Runs and events are insert-only (see services/payroll_run.py).
Teams updates are sent AS the person recording a step, only after that person has previewed and switched them on for
that run (an add-only "teams_on" event); recipients are re-checked in the directory on every send.
"""
from __future__ import annotations

import json
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from services import knowledge_base as kb
from services import messaging
from services import payroll_run as pr

log = logging.getLogger("jarvis.payroll_run")


class TemplateReq(BaseModel):
    name: str = Field("", max_length=100)
    steps: list[dict] = Field(default_factory=list, max_length=30)
    deadline_weekday: int = 6
    deadline_time: str = Field("06:00", max_length=5)


class StartReq(BaseModel):
    template_id: str = Field("", max_length=40)
    ppe: str = Field("", max_length=10)
    payroll_area: str = Field("", max_length=60)
    deadline: str = Field("", max_length=40)          # optional ISO UTC; default: template rule after now


class EventReq(BaseModel):
    step_id: str = Field("", max_length=40)
    event: str = Field("", max_length=20)
    at: str = Field("", max_length=40)                # optional "it happened at" (ISO UTC)
    note: str = Field("", max_length=600)


class CorrectionReq(BaseModel):
    event_id: str = Field("", max_length=16)
    reason: str = Field("", max_length=400)


class EndReq(BaseModel):
    outcome: str = Field("completed", max_length=12)
    note: str = Field("", max_length=600)


class TeamsPreviewReq(BaseModel):
    to: list[str] = Field(default_factory=list, max_length=pr.MAX_TEAMS_RECIPIENTS)


class TeamsReq(BaseModel):
    on: bool = True
    recipients: list[dict] = Field(default_factory=list, max_length=pr.MAX_TEAMS_RECIPIENTS)


def make_router(host_name: str) -> APIRouter:
    host = sys.modules[host_name]
    deps = SimpleNamespace(resolve_profile=lambda r: host.resolve_profile(r),
                           profile_and_ms=lambda r: host._profile_and_ms(r),
                           snow_token=lambda r: host._snow_token(r),
                           audit=lambda *a: host._payroll_audit(*a),
                           snow_error=lambda e: host._snow_error(e))
    router = APIRouter(prefix="/api/payroll/runs", dependencies=[Depends(host.require_feature("payroll_run"))])

    def who(request) -> dict:
        profile = deps.resolve_profile(request)
        email = ((kb.verified_identity(request) or {}).get("email") or profile.email or "").lower()
        if not email:
            raise pr.RunError("Jarvis couldn't confirm who you are, so nothing was recorded.", 403)
        return {"email": email, "name": profile.display_name or email, "user_id": profile.user_id}

    def fail(exc: Exception) -> JSONResponse:
        if isinstance(exc, pr.RunError):
            return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
        if isinstance(exc, kb.KBUnavailable):
            return JSONResponse({"ok": False, "message": "The run log can't be reached right now, so nothing was "
                                 "recorded. Please try again in a minute."}, status_code=503)
        return deps.snow_error(exc)

    def detail(request, store: pr.Store, run: dict, me: dict) -> dict:
        events = store.events(run["run_id"])
        expected = pr.learned_minutes(run["steps"], store.history(run["template_id"], run["run_id"]))
        state = pr.run_state(run, events, pr._now(), expected)
        return {"ok": True, "run": {k: v for k, v in run.items() if k != "steps"}, "state": state,
                "events": sorted(events, key=lambda e: (e.get("at_utc") or "", e.get("recorded_at") or ""), reverse=True),
                "voided": sorted(pr.voided_ids(events)), "teams": pr.teams_state(events, me["email"]), "me": me["email"]}

    # ── templates ──────────────────────────────────────────────────────────────────────────────────────────────
    @router.get("/templates")
    def templates(request: Request):
        try:
            return {"ok": True, "templates": pr.Store(request).templates(), "weekdays": list(pr.WEEKDAYS)}
        except Exception as exc:
            return fail(exc)

    @router.put("/templates/{template_id}")
    def save_template(template_id: str, body: TemplateReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            store.template(template_id)                       # only existing templates (the two built-in ones)
            saved = store.save_template(pr.clean_template(template_id, body.model_dump()), me["email"])
            pr.forget_history(template_id)
        except Exception as exc:
            return fail(exc)
        deps.audit(request, "payroll_run_template_saved", template_id,
                   {"steps": len(saved["steps"]), "deadline": f"{pr.WEEKDAYS[saved['deadline_weekday']]} {saved['deadline_time']}"})
        return {"ok": True, "template": saved}

    # ── runs ───────────────────────────────────────────────────────────────────────────────────────────────────
    @router.get("")
    def list_runs(request: Request):
        try:
            store = pr.Store(request)
            runs = store.runs()[:30]
            with ThreadPoolExecutor(max_workers=8) as pool:          # each run's status comes from its own events
                all_events = list(pool.map(lambda r: store.events(r["run_id"]), runs))
            now = pr._now()
            return {"ok": True, "runs": [pr.summary(r, pr.run_state(r, ev, now)) for r, ev in zip(runs, all_events)]}
        except Exception as exc:
            return fail(exc)

    @router.post("")
    def start_run(body: StartReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            tpl = store.template(body.template_id)
            ppe = pr.parse_time(body.ppe + "T12:00:00Z") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", body.ppe) else None
            if not ppe or abs((ppe - pr._now()).days) > 60:
                raise pr.RunError("Pick the pay period end date (within 60 days of today).")
            area = pr.clean_text(body.payroll_area, 60, "Payroll area") or tpl["name"]
            now = pr._now()
            deadline = pr.parse_time(body.deadline) if body.deadline else \
                pr.deadline_after(now, tpl["deadline_weekday"], tpl["deadline_time"])
            if not deadline or not now - timedelta(hours=1) <= deadline <= now + timedelta(days=8):
                raise pr.RunError("The deadline must be within the next 8 days.")
            for r in store.runs():
                if r["template_id"] == tpl["template_id"] and r["ppe"] == body.ppe and \
                        pr.run_state(r, store.events(r["run_id"]), now)["status"] == "open":
                    return JSONResponse({"ok": False, "run_id": r["run_id"], "message": f"There's already an open "
                                         f"{tpl['name']} run for PPE {body.ppe}. Open it instead."}, status_code=409)
            run = {"run_id": pr.new_id(), "template_id": tpl["template_id"], "template_name": tpl["name"],
                   "steps": tpl["steps"], "ppe": body.ppe, "payroll_area": area, "deadline_utc": pr.iso(deadline),
                   "started_by": me["email"], "started_by_name": me["name"], "started_at": pr.iso(now)}
            store.insert_run({**run, "steps": json.dumps(run["steps"])})
        except Exception as exc:
            return fail(exc)
        deps.audit(request, "payroll_run_started", run["run_id"], {"template": tpl["template_id"], "ppe": body.ppe})
        return detail(request, store, run, me)

    @router.get("/{run_id}")
    def get_run(run_id: str, request: Request):
        try:
            store = pr.Store(request)
            return detail(request, store, store.run(run_id), who(request))
        except Exception as exc:
            return fail(exc)

    @router.post("/{run_id}/events")
    def add_event(run_id: str, body: EventReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            run = store.run(run_id)
            events = store.events(run_id)
            if pr.run_state(run, events, pr._now())["status"] != "open":
                raise pr.RunError("This run is closed. Correct the closing entry to reopen it.", 409)
            if body.event not in pr.STEP_EVENTS + pr.NOTE_EVENTS:
                raise pr.RunError("Unknown entry.")
            step = next((s for s in run["steps"] if s["id"] == body.step_id), None)
            if body.event in pr.STEP_EVENTS and not step:
                raise pr.RunError("Unknown step.")
            note = pr.clean_text(body.note, 500)
            if body.event == "problem" and len(note) < 3:
                raise pr.RunError("Say what the problem is.")
            if body.event == "note" and len(note) < 2:
                raise pr.RunError("Write the note first.")
            at = pr.check_claimed_time(body.at, run)
            row = store.add_event(pr.event_row(run_id, body.event, me, step_id=body.step_id if step else "", at=at,
                                               note=note))
            events.append(row)
            if body.event == "done":
                pr.forget_history(run["template_id"])
            out = detail(request, store, run, me)
            if body.event in ("done", "problem"):
                result, logged = send_updates(request, store, run, events, step, body.event, note, me, out["state"])
                out["teams_result"] = result
                if logged:                                   # show the "Teams update sent" entry straight away
                    out["events"].insert(0, logged)
            return out
        except Exception as exc:
            return fail(exc)

    def send_updates(request, store, run, events, step, event, note, me, state) -> tuple[dict | None, dict | None]:
        """Teams update for a Done / Problem, only if THIS person switched updates on for this run."""
        teams = pr.teams_state(events, me["email"])
        if not teams["on"]:
            return None, None
        _, st = deps.profile_and_ms(request)
        if not st.get("connected"):
            return {"sent": 0, "failed": len(teams["recipients"]), "message": "Teams update not sent: connect your "
                    "Microsoft account (Connect in the sidebar)."}, None
        text = pr.teams_message(run, step, event, me["name"], state, note)
        sent, failed = [], []
        for person in teams["recipients"]:
            try:
                messaging.send_teams(request, {"to": [person], "message": text})
                sent.append(person.get("email") or person.get("name"))
            except Exception as e:                       # one failed recipient never blocks the step record
                log.info("payroll run teams update failed: %s", str(e)[:200])
                failed.append(person.get("email") or person.get("name"))
        logged = store.add_event(pr.event_row(run["run_id"], "teams_sent", me, step_id=step["id"],
                                              data={"event": event, "sent": sent, "failed": failed}))
        msg = (f"Teams update sent to {', '.join(sent)}." if sent else "") + \
              (f" Couldn't send to {', '.join(failed)}." if failed else "")
        return {"sent": len(sent), "failed": len(failed), "message": msg.strip()}, logged

    @router.post("/{run_id}/corrections")
    def correct(run_id: str, body: CorrectionReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            run = store.run(run_id)
            events = store.events(run_id)
            target = next((e for e in events if e["event_id"] == body.event_id), None)
            if not target:
                raise pr.RunError("That entry isn't part of this run.", 404)
            if target["event"] in ("correction", "teams_sent"):
                raise pr.RunError("That entry can't be corrected.")
            if target["event_id"] in pr.voided_ids(events):
                raise pr.RunError("That entry was already corrected.")
            reason = pr.clean_text(body.reason, 300, "Reason")
            if len(reason) < 3:
                raise pr.RunError("Say why the entry is wrong.")
            store.add_event(pr.event_row(run_id, "correction", me, step_id=target.get("step_id") or "", note=reason,
                                         corrects=target["event_id"]))
            pr.forget_history(run["template_id"])
        except Exception as exc:
            return fail(exc)
        deps.audit(request, "payroll_run_corrected", run_id, {"event": target["event"]})
        return detail(request, store, run, me)

    @router.post("/{run_id}/end")
    def end_run(run_id: str, body: EndReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            run = store.run(run_id)
            state = pr.run_state(run, store.events(run_id), pr._now())
            if state["status"] != "open":
                raise pr.RunError("This run is already closed.", 409)
            if body.outcome not in ("completed", "cancelled"):
                raise pr.RunError("Unknown outcome.")
            note = pr.clean_text(body.note, 500)
            if (body.outcome == "cancelled" or state["done"] < state["total"]) and len(note) < 3:
                raise pr.RunError("Add a note: " + ("why is it cancelled?" if body.outcome == "cancelled"
                                                    else "not every step is marked done."))
            store.add_event(pr.event_row(run_id, f"run_{body.outcome}", me, note=note))
            pr.forget_history(run["template_id"])
        except Exception as exc:
            return fail(exc)
        deps.audit(request, f"payroll_run_{body.outcome}", run_id, {"done": state["done"], "total": state["total"]})
        return detail(request, store, run, me)

    # ── Teams updates ──────────────────────────────────────────────────────────────────────────────────────────
    @router.post("/{run_id}/teams/preview")
    def teams_preview(run_id: str, body: TeamsPreviewReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            run = store.run(run_id)
            names = [n.strip() for n in body.to if n.strip()]
            if not names:
                raise pr.RunError("Who should get the updates?")
            profile, st = deps.profile_and_ms(request)
            if not st.get("connected"):
                return JSONResponse({"ok": False, "needs_microsoft": True, "message": "Connect your Microsoft account "
                                     "first (Connect in the sidebar)."}, status_code=409)
            people = []
            for name in names:
                action, note = messaging.prepare(request, {"type": "send_teams_message", "params": {
                    "to": [name], "message": "preview"}}, profile.user_id, True)
                if note:
                    raise pr.RunError(re.sub(r"\*\*|`", "", note["text"]))
                people.append(action["params"]["to"][0])
            state = pr.run_state(run, store.events(run_id), pr._now())
            step = next((s for s in run["steps"] if s["id"] == state["current_step"]), run["steps"][0])
            return {"ok": True, "recipients": people,
                    "sample": pr.teams_message(run, step, "done", me["name"], state)}
        except Exception as exc:
            return fail(exc)

    @router.post("/{run_id}/teams")
    def teams_switch(run_id: str, body: TeamsReq, request: Request):
        try:
            me = who(request)
            store = pr.Store(request)
            run = store.run(run_id)
            if body.on:
                if not body.recipients:
                    raise pr.RunError("Preview the updates and pick who gets them first.")
                try:
                    people = messaging._verified(request, body.recipients)      # re-check ids in the directory
                except ValueError as ve:
                    raise pr.RunError(str(ve)) from None
                data = {"recipients": [{"id": p["id"], "name": p["name"], "email": p["email"]} for p in people]}
                store.add_event(pr.event_row(run_id, "teams_on", me, data=data))
            else:
                store.add_event(pr.event_row(run_id, "teams_off", me))
        except Exception as exc:
            return fail(exc)
        deps.audit(request, "payroll_run_teams_" + ("on" if body.on else "off"), run_id,
                   {"recipients": len(body.recipients) if body.on else 0})
        return detail(request, store, run, me)

    # ── ServiceNow job-failure alerts next to the run (read with the user's own access) ─────────────────────────
    @router.get("/{run_id}/alerts")
    def alerts(run_id: str, request: Request):
        try:
            run = pr.Store(request).run(run_id)
            from services import payroll_board                   # soft dependency: feature B's ticket reader
        except ImportError:
            return {"ok": True, "available": False, "alerts": []}
        except Exception as exc:
            return fail(exc)
        try:
            started = pr.parse_time(run["started_at"])
            rows, _ = payroll_board.fetch_window(deps.snow_token(request), list(payroll_board.DEFAULT_GROUPS),
                                                 (started - timedelta(days=1)).date(),
                                                 (pr._now() + timedelta(days=1)).date())
            now = pr._now()
            tickets = [payroll_board.read_ticket(r, now) for r in rows]
            found = [{"number": t["number"], "url": t["url"], "title": t["short_description"], "state": t["state"],
                      "opened_at": t["opened_at"], "open": t["open"]} for t in tickets
                     if t["source"] == "jobs" and (t["opened_at"] or "") >= (run["started_at"] or "")[:10]]
            found.sort(key=lambda t: (not t["open"], t["opened_at"] or ""), reverse=False)
            return {"ok": True, "available": True, "alerts": found[:30], "team": payroll_board.DEFAULT_GROUPS[0]}
        except Exception as exc:
            return fail(exc)

    # ── audit export ───────────────────────────────────────────────────────────────────────────────────────────
    @router.get("/{run_id}/export")
    def export(run_id: str, request: Request):
        from services import excel_export
        try:
            store = pr.Store(request)
            run = store.run(run_id)
            events = store.events(run_id)
            state = pr.run_state(run, events, pr._now())
        except Exception as exc:
            return fail(exc)
        data, rows = excel_export.build_workbook(
            f"Payroll run {run['template_name']} PPE {run['ppe']}", pr.export_markdown(run, state, events),
            {"Run ID": run["run_id"], "Template": run["template_name"], "Pay period end": run["ppe"],
             "Payroll area": run.get("payroll_area") or "", "Started by": f"{run['started_by_name']} ({run['started_by']})",
             "Started at (UTC)": run["started_at"], "Deadline": f"{state['deadline_ct']} ({state['deadline']})",
             "Status": f"{state['status']}: {state['headline']}",
             "Note": "Entries are never edited or deleted. Corrections are separate entries that point to the entry "
                     "they void."})
        deps.audit(request, "payroll_run_exported", run_id, {"rows": rows})
        return Response(content=data, media_type=excel_export.XLSX, headers={
            "Content-Disposition": f'attachment; filename="payroll-run-PPE-{run["ppe"]}-{run["run_id"][:6]}.xlsx"'})

    return router
