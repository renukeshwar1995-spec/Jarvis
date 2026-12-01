"""JARVIS — Personal AI agent.

FastAPI service layer (blueprint §5.2 api/main.py). Envoy (port 8080)
(optional) authenticates the user before traffic reaches this app on 8081.
Each associate gets their own Jarvis: identity-aware context, private memory,
and human-in-the-loop actions on their Microsoft 365.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio

from common import app_config

app_config.load()   # data folder, optional .env overrides and the shipped jarvis_config.json defaults

from common import offline_guard  # noqa: E402

offline_guard.install()   # DEMO_MODE: refuse outbound calls to company services (see common/offline_guard.py)

from fastapi import Depends, FastAPI, HTTPException, Query, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from services import agent, cache, demo_data, email_triage, feature_access, jira_dashboards, jira_tickets, knowledge, knowledge_base, llm, m365, messaging, payroll_board, payroll_intake, routines, servicenow, snow_dashboards, snow_snapshot, voice  # noqa: E402
from services.identity import enrich_from_graph, resolve_profile  # noqa: E402
from services.memory import Memory  # noqa: E402
from common.auth import resolve_token  # noqa: E402
from common import ms_auth  # noqa: E402
from urllib.parse import quote  # noqa: E402
from common.mcp import MCPOAuthRequired  # noqa: E402
from concurrent.futures import Future, ThreadPoolExecutor  # noqa: E402

_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="jarvis-io")
# Company-question grounding (plan -> search -> read) waits on _pool jobs, so it runs in its own pool (no nested waits).
_kn_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="jarvis-kn")
# Saving a chat reply (several sequential DB calls, ~4 s) happens AFTER the stream has closed, so voice mode can start
# speaking as soon as the answer is on screen. Own pool: these jobs wait on _pool jobs, never the other way round.
_save_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jarvis-save")
_saving: dict[str, Future] = {}      # conversation id -> its last reply, while it is still being saved


def _wait_for_save(cid: str | None, timeout: float = 15.0) -> None:
    """A quick follow-up must see the previous reply in its history (and be stored after it): wait for that save."""
    fut = _saving.get(cid) if cid else None
    if fut is not None:
        try:
            fut.result(timeout=timeout)
        except Exception:                # timed out or failed (already logged): carry on with what is stored
            pass


def _done(value) -> Future:
    """An already-finished future (lets a skipped background step look like a finished one)."""
    f: Future = Future()
    f.set_result(value)
    return f

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jarvis")

BASE = Path(__file__).resolve().parent
app = FastAPI(title="JARVIS — Personal AI Assistant", version="1.0.0")
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


# ── helpers ───────────────────────────────────────────────────────────────

# Speed: the Microsoft 365 connection state + directory profile change rarely, but used to be fetched
# (3 sequential proxy calls, ~3-5 s) on EVERY request. Cached per associate; refreshed on page load (/api/me),
# connect/disconnect, and automatically after a few minutes.
_MS_TTL_OK = 300   # seconds: Microsoft 365 connected state + profile (a not-connected state is never cached)
_CTX_TTL = 60                       # seconds: chat context (meetings, unread, tasks, routines)


def _profile_and_ms(request: Request, fresh: bool = False):
    profile = resolve_profile(request)
    if fresh:
        cache.invalidate(profile.user_id, "ms")
        cache.invalidate_prefix(profile.user_id, "ctx:")

    def load():
        st = m365.status(request)
        me = mgr = None
        if st.get("connected"):
            f_me, f_mgr = _pool.submit(m365.me, request), _pool.submit(m365.manager, request)   # in parallel
            me, mgr = f_me.result(), f_mgr.result()
        return st, me, mgr

    st, me, mgr = cache.get_or_set(profile.user_id, "ms", _MS_TTL_OK, load,
                                   keep=lambda v: bool(v[0].get("connected")))   # never cache a not-connected state
    if st.get("connected"):
        enrich_from_graph(profile, me, mgr)
    return profile, st


def _gather_context(request: Request, profile, connected: bool, mem: Memory, tz: int = 0) -> dict:
    """Live context for the AI. The 4 sources are fetched in parallel and cached for a minute per associate."""
    def load():
        f_tasks, f_rout = _pool.submit(mem.tasks), _pool.submit(mem.routines)
        f_ev = _pool.submit(m365.events_today, request, tz) if connected else None
        f_mail = _pool.submit(m365.unread_emails, request, 15) if connected else None
        f_mine = _pool.submit(m365.my_upcoming_meetings, request) if connected else None   # cancel / modify targets
        f_sent = _pool.submit(m365.recent_sent_emails, request, 10) if connected else None  # recall targets
        data: dict = {"open_tasks": [t["title"] for t in f_tasks.result() if not t.get("done")][:15],
                      "routines": [r["name"] for r in f_rout.result()][:10]}
        if connected:
            try:
                data["today_meetings"] = f_ev.result()
                data["unread_emails"] = [{k: e[k] for k in ("id", "from", "subject", "received")} | {"preview": e["body"][:200]}
                                         for e in f_mail.result()]
                for key, fut in (("my_meetings", f_mine), ("recent_sent_emails", f_sent)):
                    try:     # optional extras: a failure here must never knock the whole context back to demo data
                        data[key] = fut.result()
                    except Exception as e:
                        log.info("context %s failed: %s", key, e)
                        data[key] = []
                return {"source": "microsoft365", "data": data}
            except Exception as e:
                log.info("context fetch failed: %s", e)
        data["today_meetings"] = demo_data.events()
        data["unread_emails"] = [{k: e[k] for k in ("id", "from", "subject")} | {"preview": e["body"][:200]}
                                 for e in demo_data.emails(profile.manager_email)]
        return {"source": "demo", "data": data}
    return cache.get_or_set(profile.user_id, f"ctx:{tz}:{int(connected)}", _CTX_TTL, load,
                            keep=lambda c: c["source"] == "microsoft365" or not connected)


def _knowledge(request: Request, profile, message: str, history: list[dict], connected: bool) -> dict | None:
    """Up-front grounding for OBVIOUS company questions (keyword match): plan -> search the associate's M365 -> read.
    Runs in parallel with the context fetch, so most of its time is hidden. Everything else returns None here and the
    chat model may still ask for a search itself (SEARCH_TOOL). A failure must never break the chat, and must never
    let the model answer company facts from memory."""
    if not knowledge.needs_upfront_search(message):
        return None
    the_plan = None
    try:
        the_plan = knowledge.plan(request, profile, message, history)
        if not the_plan.get("search"):
            return None
        if not connected:
            return knowledge.unavailable(profile, message, "disconnected", the_plan)
        return knowledge.ground(request, profile, message, the_plan)
    except Exception as e:
        log.warning("knowledge grounding failed: %s", str(e)[:200])
        return knowledge.unavailable(profile, message, "error", the_plan)


def _knowledge_from_model(request: Request, profile, message: str, raw: str, connected: bool) -> dict:
    """The chat model asked to search (<search>{...}</search>): run the same grounding with its queries."""
    plan_json = llm._parse_json(raw)
    the_plan = knowledge.normalize_plan(plan_json if isinstance(plan_json, dict) else {}, message,
                                        knowledge.associate_scope(profile))
    try:
        if not the_plan["search"]:
            the_plan = knowledge.plan(request, profile, message)      # unusable request: plan it properly
        if not connected:
            return knowledge.unavailable(profile, message, "disconnected", {"search": True})
        return knowledge.ground(request, profile, message, {**the_plan, "search": True})
    except Exception as e:
        log.warning("knowledge grounding (model-requested) failed: %s", str(e)[:200])
        return knowledge.unavailable(profile, message, "error", {"search": True})


SEARCH_RE = re.compile(r"<search>.*?(</search>|$)", re.S)
SEARCH_TOOL = """

SEARCH TOOL - the associate's own Outlook mail and the company SharePoint / Teams sites they can open
The search runs with THIS associate's access only, so it can find only what is in their mailbox or on sites they
can open. Use it when the answer depends on company-specific facts that are NOT in LIVE CONTEXT above AND are likely
to be there for this associate (see ASSOCIATE above: title, department, location, work segment):
- HR and company policy, leave, public holidays or office closures, benefits, payroll or pay dates, internal tools,
  IT help, announcements, events, deadlines, or something they were told by email or in a document;
- a process of their OWN team, site or segment (a DC associate asking about their DC's dock or yard rules, a store
  lead asking about their store's procedure), or when they explicitly ask for the company's documented SOP, policy or
  guide.
Do NOT search for:
- general know-how or best practice you can answer well yourself (operations, writing, analysis, planning, maths,
  code);
- how another segment or site works when it isn't theirs (e.g. a Home Office associate asking what a DC does with an
  early trailer): their mail and sites almost certainly don't hold that site's rules. Answer with practical general
  guidance, say the exact rule depends on that site, and name who decides (e.g. the DC's dock or yard lead).
When you do search, don't answer from memory first. Reply with ONLY this, nothing before or after it:
<search>{"queries": ["1-3 short keyword queries, with city/office and year when relevant. At least one MUST be in English
(company documents and HR emails are mostly English); add one in the user's language if it isn't English"],
"site_keywords": ["1-3 English words likely in the SharePoint site's name"]}</search>
Jarvis will search their Outlook mail and the company SharePoint sites they can access, then ask you again with
what it found. For everything else, answer normally."""


async def _stream_or_search(request: Request, history: list[dict], system: str):
    """Stream the model's answer as ("text", chunk) - unless it opens with <search>, then yield ("search", payload).
    Only the first few characters are held back to tell the two apart."""
    stream = llm.stream(request, history, system)
    buf, mode = "", None                      # mode: None = undecided, "text", "search"
    try:
        async for tok in stream:
            if mode == "text":
                yield "text", tok
                continue
            buf += tok
            head = buf.lstrip()
            if mode is None:
                if head.startswith("<search>"):
                    mode = "search"
                elif len(head) >= len("<search>") or not "<search>".startswith(head):
                    mode = "text"
                    yield "text", buf
                    continue
            if mode == "search" and "</search>" in buf:
                break
    finally:
        await stream.aclose()
    if mode == "search":
        yield "search", SEARCH_RE.search(buf).group(0)[len("<search>"):].replace("</search>", "")
    elif mode is None and buf:
        yield "text", buf


def _ctx_changed(user_id: str) -> None:
    """Call after anything that changes tasks/routines/mail state so the next chat sees it immediately."""
    cache.invalidate_prefix(user_id, "ctx:")


# Read-only endpoints that must NOT drop the context cache (everything else that writes does).
_NO_INVALIDATE = ("/api/chat", "/api/voice/intent", "/api/briefing/narrative", "/api/triage")


@app.middleware("http")
async def _invalidate_context_on_write(request: Request, call_next):
    response = await call_next(request)
    if (request.method in ("POST", "PATCH", "PUT", "DELETE") and request.url.path.startswith("/api/")
            and request.url.path not in _NO_INVALIDATE):
        try:
            _ctx_changed(resolve_profile(request).user_id)   # task/routine/email/action changed: next chat is fresh
        except Exception:
            pass
    return response


def _public_url(request: Request) -> str:
    return os.getenv("APP_PUBLIC_URL") or str(request.base_url).rstrip("/")


# ── pages / health ────────────────────────────────────────────────────────

@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


_ICON_SPRITE = re.compile(r'<svg width="0" height="0" style="position:absolute">.*?</svg>', re.S)


@app.get("/dashboards/{dashboard_id}")
def dashboard_page(dashboard_id: str):
    """Full-screen ServiceNow dashboard: one live dashboard without the rest of Jarvis (bookmarks, team screens).

    The page itself holds no data: its widgets call the same /api/snow/* endpoints, with the viewer's own sign-in.
    The icon sprite is copied from index.html so the two pages never drift apart.
    """
    if not re.fullmatch(r"[a-f0-9]{32}", dashboard_id):
        return RedirectResponse("/#servicenow", status_code=302)
    page = (BASE / "static" / "snow-full.html").read_text(encoding="utf-8")
    sprite = _ICON_SPRITE.search((BASE / "static" / "index.html").read_text(encoding="utf-8"))
    return HTMLResponse(page.replace("<!--ICON_SPRITE-->", sprite.group(0) if sprite else ""),
                        headers={"Cache-Control": "no-cache"})


@app.get("/health")
def health():
    return {"status": "ok", "service": "jarvis"}


# ── identity & connections ────────────────────────────────────────────────

@app.get("/api/me")
def api_me(request: Request):
    # page load: start loading the knowledge base now (background, never waits), so the FIRST chat question after a
    # restart / on a fresh pod is checked against it - otherwise that question finds an empty snapshot and goes to search
    knowledge_base.warm(request)
    profile, st = _profile_and_ms(request, fresh=True)   # page load always re-checks Microsoft 365
    return {"profile": profile.to_dict(), "microsoft": {"connected": bool(st.get("connected")),
            "upn": st.get("upn"), "reauth_required": bool(st.get("reauth_required"))},
            "features": _my_features(request)}


def _my_features(request: Request) -> list[str]:
    """Restricted features this associate may see (editors on /admin/knowledge decide). Never fails the caller."""
    try:
        return feature_access.allowed_features(request)
    except Exception as e:
        log.warning("feature access check failed: %s", str(e)[:200])
        return []


def require_feature(feature_id: str):
    """FastAPI dependency for every route of a restricted feature. Hiding it in the browser is not enough."""
    feature_access.check_feature(feature_id)

    def dependency(request: Request) -> None:
        if feature_id not in _my_features(request):
            log.info("feature denied: %s", feature_id)
            raise HTTPException(403, "This feature isn't available for your account.")
    return dependency


@app.get("/api/features")
def api_features(request: Request):
    return {"features": _my_features(request)}


# ── payroll ticket intake (restricted feature "payroll_intake") ───────────────────────────────────────────────────────
# Classify -> missing details -> similar incidents (the associate's own ServiceNow access) -> draft. Nothing is written
# to ServiceNow here: the draft is copied, or opened in the existing incident form when ServiceNow writes are enabled.
_INTAKE = [Depends(require_feature("payroll_intake"))]


class IntakeClassifyReq(BaseModel):
    text: str = Field("", max_length=6000)


class IntakeSimilarReq(BaseModel):
    type: str
    text: str = Field("", max_length=6000)
    search_terms: list[str] = Field(default_factory=list, max_length=5)


class IntakeDraftReq(BaseModel):
    type: str
    text: str = Field("", max_length=6000)
    fields: dict = Field(default_factory=dict)
    summary: str = Field("", max_length=300)
    checked: list[str] = Field(default_factory=list, max_length=10)


class IntakeLinkReq(BaseModel):
    type: str
    number: str = Field("", max_length=20)


def _intake_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, payroll_intake.IntakeError):
        return JSONResponse({"ok": False, "code": exc.code, "message": exc.message, **exc.extra}, status_code=400)
    return _snow_error(exc)


def _payroll_audit(request: Request, intent: str, target: str, detail: dict) -> None:
    """Counts and rule text only: never problem text, WINs, field values or ticket contents."""
    try:
        Memory(request, resolve_profile(request).user_id).audit(intent, target[:100], approved=True, detail=detail)
    except Exception as e:
        log.info("payroll audit failed: %s", e)


@app.get("/api/payroll/intake/types", dependencies=_INTAKE)
def api_intake_types():
    return {"ok": True, "types": payroll_intake.public_types(), "team": payroll_intake.DEFAULT_TEAM,
            "writes_enabled": servicenow.writes_enabled()}


@app.post("/api/payroll/intake/classify", dependencies=_INTAKE)
async def api_intake_classify(body: IntakeClassifyReq, request: Request):
    try:
        return {"ok": True, **await payroll_intake.classify(request, body.text, llm.complete_json)}
    except Exception as exc:
        return _intake_error(exc)


@app.post("/api/payroll/intake/similar", dependencies=_INTAKE)
def api_intake_similar(body: IntakeSimilarReq, request: Request):
    try:
        return {"ok": True, **payroll_intake.similar(_snow_token(request), payroll_intake.check_type(body.type),
                                                     body.text, body.search_terms)}
    except Exception as exc:
        return _intake_error(exc)


@app.post("/api/payroll/intake/draft", dependencies=_INTAKE)
def api_intake_draft(body: IntakeDraftReq, request: Request):
    try:
        out = payroll_intake.draft(body.type, body.text, body.fields, body.summary, body.checked)
    except Exception as exc:
        return _intake_error(exc)
    _payroll_audit(request, "payroll_intake_drafted", body.type,
                  {"type": body.type, "filled": out["filled"], "required": out["required"],
                   "similar_checked": len(body.checked)})
    return {"ok": True, **out}


@app.post("/api/payroll/intake/linked", dependencies=_INTAKE)
def api_intake_linked(body: IntakeLinkReq, request: Request):
    """The associate chose an existing incident instead of raising a new one (counted, nothing else)."""
    number = body.number.strip().upper()
    if not re.fullmatch(r"INC\d{6,9}", number) or body.type not in payroll_intake.TYPES:
        return JSONResponse({"ok": False, "message": "Not an incident number."}, status_code=400)
    _payroll_audit(request, "payroll_intake_linked", number, {"type": body.type})
    return {"ok": True}


# ── payroll week board (restricted feature "payroll_board") ─────────────────────────────────────────────────────────────
# One pay period's tickets read with the associate's OWN ServiceNow access (nothing written there), grouped by error,
# with readiness, past fixes, flags and shared "known false alarm" rules. Export and Teams reuse the existing flows.
_BOARD = [Depends(require_feature("payroll_board"))]


class BoardFixReq(BaseModel):
    source: str = Field("", max_length=20)
    message: str = Field("", max_length=300)
    groups: list[str] = Field(default_factory=list, max_length=payroll_board.MAX_GROUPS)


class NoiseRuleReq(BaseModel):
    pattern: str = Field("", max_length=200)
    source: str = Field("", max_length=20)
    reason: str = Field("", max_length=300)
    link: str = Field("", max_length=400)


class BoardTeamsReq(BaseModel):
    to: str = Field("", max_length=120)
    message: str = Field("", max_length=messaging.MAX_TEAMS_CHARS)


def _board_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, payroll_board.BoardError):
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    if isinstance(exc, knowledge_base.KBUnavailable):
        return JSONResponse({"ok": False, "message": "The false alarm rules can't be saved right now. Please try again "
                             "in a minute."}, status_code=503)
    return _snow_error(exc)


def _board_load(request: Request, ppe: str, groups: list[str], threshold: int, fresh: bool = False):
    teams = payroll_board.clean_groups(groups)
    rules = payroll_board.list_rules(request)
    board = payroll_board.load(_snow_token(request), teams, payroll_board.clean_ppe(ppe),
                               payroll_board.clean_threshold(threshold), rules or [], fresh=fresh)
    return board, teams, rules


@app.get("/api/payroll/board", dependencies=_BOARD)
def api_board(request: Request, ppe: str = "", groups: list[str] = Query(default=[]),
              threshold: int = payroll_board.DEFAULT_THRESHOLD, fresh: bool = False):
    try:
        board, teams, rules = _board_load(request, ppe, groups, threshold, fresh)
    except Exception as exc:
        return _board_error(exc)
    return {"ok": True, **board, "summary": payroll_board.summary_text(board, teams), "rules": rules or [],
            "rules_ok": rules is not None, "thresholds": list(payroll_board.THRESHOLDS),
            "sources": payroll_board.SOURCES, "idle_h": payroll_board.IDLE_H,
            "default_groups": list(payroll_board.DEFAULT_GROUPS)}


@app.post("/api/payroll/board/fixes", dependencies=_BOARD)
async def api_board_fixes(body: BoardFixReq, request: Request):
    """How this error was fixed before: resolved incidents with the same error (last 180 days), summarised by AI with
    WINs removed. Cached a day PER USER, because ServiceNow access is per person."""
    try:
        teams = payroll_board.clean_groups(body.groups)
        token = _snow_token(request)
        key = payroll_board.fix_cache_key(token, teams, f"{body.source}|{payroll_board.normalise_message(body.message)}")
        hit = payroll_board.cached_fixes(key)
        if hit:
            return {"ok": True, **hit, "cached": True}
        found = await run_in_threadpool(payroll_board.past_examples, token, teams, body.source, body.message)
        summary = await payroll_board.summarise_fixes(request, body.message, found["examples"], llm.complete_json)
        out = {**found, "summary": summary}
        payroll_board.remember_fixes(key, out)
        return {"ok": True, **out, "cached": False}
    except Exception as exc:
        return _board_error(exc)


@app.get("/api/payroll/board/rules", dependencies=_BOARD)
def api_board_rules(request: Request):
    rules = payroll_board.list_rules(request, fresh=True)
    return {"ok": True, "rules": rules or [], "rules_ok": rules is not None}


@app.post("/api/payroll/board/rules", dependencies=_BOARD)
def api_board_rule_add(body: NoiseRuleReq, request: Request):
    email = (knowledge_base.verified_identity(request) or {}).get("email") or resolve_profile(request).email or ""
    try:
        row = payroll_board.add_rule(request, email, body.pattern, body.source, body.reason, body.link)
    except Exception as exc:
        return _board_error(exc)
    _payroll_audit(request, "payroll_noise_rule_added", row["rule_id"],
                   {"pattern": row["pattern"], "source": row["source"], "reason": row["reason"], "link": row["link"]})
    return {"ok": True, "rule": row}


@app.delete("/api/payroll/board/rules/{rule_id}", dependencies=_BOARD)
def api_board_rule_remove(rule_id: str, request: Request):
    try:
        removed = payroll_board.remove_rule(request, rule_id)
    except Exception as exc:
        return _board_error(exc)
    if not removed:
        return JSONResponse({"ok": False, "message": "That rule was already removed."}, status_code=404)
    _payroll_audit(request, "payroll_noise_rule_removed", rule_id,
                   {"pattern": removed.get("pattern"), "source": removed.get("source"), "reason": removed.get("reason")})
    return {"ok": True}


@app.get("/api/payroll/board/export", dependencies=_BOARD)
def api_board_export(request: Request, ppe: str = "", groups: list[str] = Query(default=[]),
                     threshold: int = payroll_board.DEFAULT_THRESHOLD):
    """Excel download built in memory (nothing on disk) from what the caller can see in ServiceNow."""
    from services import excel_export
    try:
        board, teams, _ = _board_load(request, ppe, groups, threshold)
    except Exception as exc:
        return _board_error(exc)
    data, rows = excel_export.build_workbook(
        f"Payroll week PPE {board['ppe']}", payroll_board.export_markdown(board),
        {"Pay period end": board["ppe"], "Teams": ", ".join(teams), "Read at (UTC)": board["as_of"],
         "Readiness threshold": f"{board['threshold']} hours", "Read with": "your own ServiceNow access",
         "Note": "Readiness is based on ServiceNow tickets only."})
    _payroll_audit(request, "payroll_board_exported", board["ppe"], {"rows": rows, "teams": len(teams)})
    return Response(content=data, media_type=excel_export.XLSX, headers={
        "Content-Disposition": f'attachment; filename="payroll-week-PPE-{board["ppe"]}.xlsx"'})


@app.post("/api/payroll/board/teams", dependencies=_BOARD)
def api_board_teams(body: BoardTeamsReq, request: Request):
    """Resolve the recipient for the summary. Returns the standard Teams approval card: nothing is sent until the
    associate presses Send on it (POST /api/actions/execute re-checks the recipient in the directory)."""
    profile, st = _profile_and_ms(request)
    action = {"type": "send_teams_message", "title": "Payroll week summary",
              "params": {"to": [body.to.strip()], "message": body.message.strip()}}
    try:
        prepared, note = messaging.prepare(request, action, profile.user_id, bool(st.get("connected")))
    except Exception as exc:
        log.info("board teams prepare failed: %s", exc)
        return JSONResponse({"ok": False, "message": "I couldn't look that person up just now."}, status_code=502)
    if note:
        return JSONResponse({"ok": False, "message": re.sub(r"\*\*|`", "", note["text"]),
                             "needs_microsoft": not st.get("connected")}, status_code=400)
    return {"ok": True, "action": prepared}


@app.get("/api/microsoft/connect")
def api_ms_connect(request: Request, kind: str = Query("work", pattern="^(work|personal)$")):
    try:
        return {"auth_url": m365.connect_url(request, _public_url(request) + "/?connected=1", kind=kind),
                "sign_in": ms_auth.configured()}
    except Exception as e:
        raise HTTPException(502, f"Couldn't start Microsoft sign-in: {e}")


@app.api_route("/auth/callback", methods=["GET", "POST"])
async def auth_callback(request: Request):
    """Microsoft sends the user back here after sign-in (registered redirect URI: http://localhost/auth/callback).
    Normally a form POST (the sign-in code stays out of the address bar and history); GET is accepted too."""
    from urllib.parse import parse_qsl
    params = dict(request.query_params)
    if request.method == "POST":
        params.update(parse_qsl((await request.body()).decode("utf-8", "replace")))
    try:
        await run_in_threadpool(ms_auth.finish_login, params)
    except Exception as e:
        log.warning("Microsoft sign-in failed: %s", e)
        return RedirectResponse("/?ms_error=" + quote(str(e)[:300]), status_code=303)
    cache.invalidate(resolve_profile(request).user_id)
    return RedirectResponse("/?connected=1", status_code=303)


@app.get("/api/account")
def api_account():
    """Sign-in state for the desktop app: Microsoft account, and whether Jarvis AI (the gateway) is reachable."""
    return {"sign_in_available": ms_auth.configured(), "account": ms_auth.account(),
            "ai": llm.ai_status()}


@app.post("/api/microsoft/disconnect")
def api_ms_disconnect(request: Request):
    m365.disconnect_account(request)
    cache.invalidate(resolve_profile(request).user_id)
    return {"ok": True}


# ── briefing dashboard ────────────────────────────────────────────────────

def _busy_minutes(events: list[dict], day_start: datetime, day_end: datetime) -> int:
    """Minutes actually blocked today: timed, busy/tentative/oof meetings, clipped to the day, overlaps merged."""
    spans = []
    for e in events:
        if e.get("all_day") or e.get("show_as") in ("free", "workingElsewhere"):
            continue
        try:
            s = datetime.fromisoformat(e["start"][:19]).replace(tzinfo=timezone.utc)
            en = datetime.fromisoformat(e["end"][:19]).replace(tzinfo=timezone.utc)
        except Exception:
            continue
        s, en = max(s, day_start), min(en, day_end)
        if en > s:
            spans.append((s, en))
    spans.sort()
    total, cur_s, cur_e = 0, None, None
    for s, en in spans:
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, en
        else:
            cur_e = max(cur_e, en)
    if cur_e is not None:
        total += (cur_e - cur_s).total_seconds()
    return int(total // 60)


@app.get("/api/briefing")
def api_briefing(request: Request, tz: int = 0):
    """tz = browser UTC offset in minutes (e.g. IST = 330) so 'today' means the associate's local day."""
    tz = max(-840, min(840, tz))
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    connected = bool(st.get("connected"))
    source = "microsoft365" if connected else "demo"
    day_start, day_end = m365.local_day_window(tz)
    events, emails, chats, unread = [], [], [], 0
    if connected:
        try:
            events = m365.events_today(request, tz)
            emails = m365.unread_emails(request, 25)
            unread = m365.inbox_unread_count(request)
        except Exception as e:
            log.info("briefing graph error: %s", e)
            source = "demo"
        try:
            chats = m365.recent_chats(request, 6)
        except Exception:
            chats = []
    if source == "demo":
        events, emails, chats = demo_data.events(), demo_data.emails(profile.manager_email), demo_data.chats()
        emails = [{k: v for k, v in e.items() if k != "html"} for e in emails]
        unread = len(emails)
        day_start, day_end = m365.local_day_window(0)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    timed = [e for e in events if not e.get("all_day")]
    upcoming = [e for e in timed if (e.get("end") or "") >= now]
    meeting_minutes = _busy_minutes(events, day_start, day_end)
    tasks = mem.tasks()
    return {
        "source": source, "profile": profile.to_dict(),
        "microsoft": {"connected": connected and source != "demo", "reauth_required": bool(st.get("reauth_required"))},
        "stats": {"unread": unread, "meetings": len(timed), "meeting_minutes": meeting_minutes,
                  "open_tasks": len([t for t in tasks if not t.get("done")]),
                  "focus_minutes": max(0, 8 * 60 - meeting_minutes)},
        "events": events, "next_event": upcoming[0] if upcoming else None,
        "emails": emails[:8], "chats": chats, "tasks": tasks[:20], "routines": mem.routines(),
    }


def _tz(v) -> int:
    try:
        return max(-840, min(840, int(v)))
    except (TypeError, ValueError):
        return 0


@app.post("/api/briefing/narrative")
async def api_briefing_narrative(request: Request, tz: int = 0):
    tz = _tz(tz)
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    ctx = _gather_context(request, profile, bool(st.get("connected")), mem, tz)
    try:
        text = await llm.complete(request, [{"role": "user", "content":
            "Give me my morning briefing in under 120 words: a one-line greeting, the 3 things that matter most today, "
            "and one smart suggestion to save me time. Markdown bullets."}],
            agent.system_prompt(profile, "home_office", ctx, tz), temperature=0.5, max_tokens=400)
    except Exception as e:
        text = llm.friendly_error(e)
    return {"narrative": text, "source": ctx["source"]}


# ── email triage ──────────────────────────────────────────────────────────

class TriageReq(BaseModel):
    """Empty for the first set. For the next set, the cursor returned by the previous call."""
    before: str | None = None
    skip_ids: list[str] = []


def _graph_time(value: str) -> str:
    """Validate the cursor timestamp and normalise it to Graph's format (it goes into an OData $filter)."""
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        raise HTTPException(400, "Invalid triage cursor.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@app.post("/api/triage")
async def api_triage(request: Request, body: TriageReq | None = None):
    body = body or TriageReq()
    before = _graph_time(body.before) if body.before else None
    if len(body.skip_ids) > 200 or any(len(i) > 512 for i in body.skip_ids):
        raise HTTPException(400, "Invalid triage cursor.")
    limit = email_triage.MAX_EMAILS

    def fetch():
        # Graph calls are blocking: run them in a worker thread so the event loop keeps serving other associates.
        profile, st = _profile_and_ms(request)
        connected = bool(st.get("connected"))
        msgs, has_more, total = [], False, None
        if connected:
            f_total = _pool.submit(m365.inbox_unread_count, request)          # true unread count, in parallel
            try:
                page = m365.unread_page(request, limit, before=before, skip_ids=body.skip_ids, with_body=True)
                msgs, has_more = page["messages"], page["has_more"]
                email_triage.add_links(msgs)          # HTML parsing is CPU work: keep it off the event loop too
            except Exception as e:
                log.info("triage graph error: %s", e)
                connected = False
            try:
                total = f_total.result()
            except Exception as e:
                log.info("triage unread count error: %s", e)
        if not connected:
            msgs, has_more, total = demo_data.emails(profile.manager_email), False, None
        return profile, connected, msgs, has_more, total

    profile, connected, msgs, has_more, total = await run_in_threadpool(fetch)
    cursor = None
    if has_more and msgs:
        oldest = msgs[-1].get("received")
        boundary = [m["id"] for m in msgs if m.get("received") == oldest]
        if oldest == before:                          # a whole page in one second: keep the earlier ones skipped too
            boundary += list(body.skip_ids)
        cursor = {"before": oldest, "skip_ids": boundary}
    result = await email_triage.run_triage(request, profile, msgs)
    # The audit row (~2-3 s Postgres write) is saved after the response instead of before it. It is still always written;
    # Memory.audit already swallows DB errors, and _audit_in_background logs anything unexpected.
    _pool.submit(_audit_in_background, request, profile.user_id, "email_triage", f"{len(msgs)} emails",
                 {"source": "m365" if connected else "demo", "next_set": bool(before)})
    return {**result, "source": "microsoft365" if connected else "demo", "limit": limit,
            "unread_total": total if total is not None else len(msgs), "has_more": bool(cursor), "cursor": cursor}


def _audit_in_background(request: Request, user_id: str, intent: str, target: str, detail: dict) -> None:
    try:
        Memory(request, user_id).audit(intent, target, approved=True, detail=detail)
    except Exception as e:                            # never let a failed audit write vanish silently
        log.warning("background audit write failed (%s): %s", intent, e)


class DraftReq(BaseModel):
    email: dict
    intent: str = ""


@app.post("/api/triage/draft")
async def api_triage_draft(body: DraftReq, request: Request):
    profile = resolve_profile(request)
    try:
        text = await email_triage.draft_reply_text(request, profile, body.email, body.intent)
    except Exception as e:
        raise HTTPException(502, llm.friendly_error(e))
    return {"body": text}


class MarkReadReq(BaseModel):
    subject: str = ""
    is_read: bool = True


@app.post("/api/emails/{message_id}/read")
def api_mark_read(message_id: str, body: MarkReadReq, request: Request):
    """Mark an email read (or unread, for undo) in the associate's Outlook. Explicit click only, always audited."""
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    state = "read" if body.is_read else "unread"
    if message_id.startswith("demo-"):
        return {"ok": True, "demo": True, "message": f"Demo email marked {state} (nothing changed in Outlook)."}
    if not st.get("connected"):
        return JSONResponse({"ok": False, "needs_microsoft": True,
                             "message": "Reconnect Microsoft 365 so I can update Outlook."}, status_code=409)
    try:
        m365.mark_read(request, message_id, body.is_read)
    except Exception as e:
        log.warning("mark_read failed: %s", e)
        mem.audit("email_mark_" + state + "_failed", body.subject[:300], approved=True, detail={"error": str(e)[:300]})
        return JSONResponse({"ok": False, "message": "Outlook didn't accept the change. Please try again."}, status_code=502)
    mem.audit("email_marked_" + state, body.subject[:300], approved=True)
    return {"ok": True, "message": f"Marked as {state} in Outlook."}


class MarkManyReadReq(BaseModel):
    ids: list[str]
    is_read: bool = True
    label: str = ""          # what the associate acted on, for the audit log (a subject, or "all triaged emails")


_MARK_PARALLEL = 8           # Graph's $batch is blocked by the MS Graph proxy, so updates go out 8 at a time


@app.post("/api/emails/read")
def api_mark_many_read(body: MarkManyReadReq, request: Request):
    """Mark several emails read (or unread, for undo) in one click: a grouped triage card or "Mark all as read".
    Explicit click only, one audit row per click. Reports exactly which emails Outlook refused."""
    ids = list(dict.fromkeys(body.ids))
    if not ids or len(ids) > 1000 or any(not i or len(i) > 512 for i in ids):
        raise HTTPException(400, "Invalid email list.")
    profile, st = _profile_and_ms(request)
    state = "read" if body.is_read else "unread"
    if all(i.startswith("demo-") for i in ids):
        return {"ok": True, "demo": True, "done": len(ids), "failed": [],
                "message": f"{len(ids)} demo emails marked {state} (nothing changed in Outlook)."}
    if not st.get("connected"):
        return JSONResponse({"ok": False, "needs_microsoft": True,
                             "message": "Reconnect Microsoft 365 so I can update Outlook."}, status_code=409)

    def mark(message_id: str) -> str | None:
        try:
            m365.mark_read(request, message_id, body.is_read)
            return None
        except Exception as e:
            log.warning("bulk mark_%s failed for one email: %s", state, e)
            return message_id

    with ThreadPoolExecutor(max_workers=_MARK_PARALLEL, thread_name_prefix="jarvis-mark") as ex:
        failed = [i for i in ex.map(mark, ids) if i]
    done = len(ids) - len(failed)
    Memory(request, profile.user_id).audit(
        f"email_marked_{state}_bulk", (body.label or f"{len(ids)} emails")[:300], approved=True,
        detail={"requested": len(ids), "done": done, "failed": len(failed)})
    if failed and not done:
        return JSONResponse({"ok": False, "done": 0, "failed": failed,
                             "message": "Outlook didn't accept the change. Please try again."}, status_code=502)
    noun = "email" if done == 1 else "emails"
    msg = f"Marked {done} {noun} as {state} in Outlook." + (f" {len(failed)} couldn't be updated." if failed else "")
    return {"ok": not failed, "done": done, "failed": failed, "message": msg}


# ── chat (streaming) ──────────────────────────────────────────────────────

class ChatReq(BaseModel):
    message: str
    segment: str = "home_office"
    tz: int = 0   # browser UTC offset in minutes (IST = 330)
    voice: bool = False  # conversation mode: short spoken-style answers
    conversation_id: str | None = None  # None = start a new conversation


VOICE_STYLE = ("\n\nVOICE MODE: the associate is talking to you and your reply will be READ ALOUD. Answer in at most "
               "3 short conversational sentences. No markdown, tables, bullet points, links or emoji. Say times "
               "naturally ('half past two'). If a list is needed, mention the top 3 and offer more. If you propose "
               "an <action>, briefly say what you've prepared and end with 'Shall I go ahead?'.")


_CID_RE = re.compile(r"^(legacy|[a-f0-9]{32})$")


def _cid(value: str | None) -> str | None:
    """Accept only ids this app generates (uuid4 hex) or the legacy bucket."""
    if value and _CID_RE.match(value):
        return value
    if value:
        raise HTTPException(400, "Invalid conversation id")
    return None


@app.get("/api/conversations")
def api_conversations(request: Request):
    profile = resolve_profile(request)
    return {"conversations": Memory(request, profile.user_id).conversations()}


@app.get("/api/conversations/{conversation_id}")
def api_conversation(conversation_id: str, request: Request):
    profile = resolve_profile(request)
    cid = _cid(conversation_id)
    mem = Memory(request, profile.user_id)
    msgs = mem.history(cid, 200)
    if not msgs:
        raise HTTPException(404, "Conversation not found")
    meta = next((c for c in mem.conversations() if c["id"] == cid), {"id": cid, "title": "Conversation"})
    return {"conversation": meta, "messages": msgs}


@app.delete("/api/conversations/{conversation_id}")
def api_conversation_delete(conversation_id: str, request: Request):
    """Delete only this conversation; every other conversation is untouched."""
    profile = resolve_profile(request)
    cid = _cid(conversation_id)
    mem = Memory(request, profile.user_id)
    _wait_for_save(cid)              # a reply still being saved would otherwise reappear after the delete
    n = mem.delete_conversation(cid)
    mem.audit("conversation_deleted", cid, approved=True, detail={"messages": n})
    return {"ok": True, "deleted_messages": n}


@app.post("/api/chat")
async def api_chat(body: ChatReq, request: Request):
    tz = _tz(body.tz)
    cid = _cid(body.conversation_id)
    new_convo = cid is None
    cid = cid or uuid.uuid4().hex   # no id = new conversation

    def prepare():
        """Everything before the AI call, with the independent steps running in parallel (off the event loop)."""
        profile, st = _profile_and_ms(request)
        mem = Memory(request, profile.user_id)
        if not new_convo:
            _wait_for_save(cid)          # usually nothing pending; only a very fast follow-up waits here
        f_hist = _pool.submit(lambda: [] if new_convo else mem.history(cid, 20))   # new chat: nothing to load
        f_feat = _pool.submit(_my_features, request)       # restricted features decide which actions Jarvis offers
        # obvious company questions: plan -> search their mail + SharePoint -> read, in parallel with the context fetch.
        # Anything else goes straight to the model, which can ask for a search itself (SEARCH_TOOL) - no extra delay.
        connected = bool(st.get("connected"))
        # curated knowledge base first: in-memory, microseconds. A hit skips the up-front Microsoft 365 search; the
        # model keeps SEARCH_TOOL, so if the entry doesn't actually answer, it can still ask for a live search.
        knowledge_base.warm(request)                         # background reload every few minutes; never waits
        kb = knowledge_base.lookup(body.message, profile)
        f_kn = _done(None) if kb else _kn_pool.submit(
            lambda: _knowledge(request, profile, body.message, f_hist.result(), connected))
        ctx = _gather_context(request, profile, connected, mem, tz)
        # save the user's message in the background; the reply doesn't wait for it
        f_save = _pool.submit(lambda: (mem.add_message("user", body.message, cid), mem.touch_conversation(cid, body.message, 1)))
        return profile, connected, mem, ctx, f_hist.result(), f_save, f_kn, kb, f_feat.result()

    voice_style = VOICE_STYLE if body.voice else ""
    searching = {"status": "Searching your mail and company SharePoint..."}

    async def gen():
        # first event goes out at once; the context fetch + any up-front search run while the UI shows progress
        yield f"data: {json.dumps({'conversation_id': cid})}\n\n"
        # obvious company question: an up-front search is running - say so straight away (only then does f_kn work).
        # Not when a knowledge-base entry will answer it: nothing is being searched then.
        policy_q = knowledge.needs_upfront_search(body.message)
        early_status = policy_q and not knowledge_base.lookup(body.message)
        if early_status:
            yield f"data: {json.dumps(searching)}\n\n"
        profile, connected, mem, ctx, past, f_save, f_kn, kb, features = await run_in_threadpool(prepare)
        if policy_q and not early_status and kb is None:    # the entry didn't apply to this associate: searching after all
            yield f"data: {json.dumps(searching)}\n\n"
        history = past + [{"role": "user", "content": body.message[:8000]}]
        base_system = agent.system_prompt(profile, body.segment, ctx, tz, features=features)
        kb_block = kb["block"] if kb else ""
        found, full = await run_in_threadpool(f_kn.result), ""
        try:
            if found is None:
                # the model answers directly, or asks Jarvis to search first with a <search>{...}</search> reply
                request_json = None
                async for kind, chunk in _stream_or_search(request, history,
                                                           base_system + SEARCH_TOOL + kb_block + voice_style):
                    if kind == "search":
                        request_json = chunk
                        break
                    full += chunk
                    yield f"data: {json.dumps({'t': chunk})}\n\n"
                if request_json is not None:
                    yield f"data: {json.dumps(searching)}\n\n"
                    found = await run_in_threadpool(_knowledge_from_model, request, profile, body.message, request_json, connected)
            if found is not None:
                system = base_system + found["block"] + voice_style
                async for tok in llm.stream(request, history, system):
                    full += tok
                    yield f"data: {json.dumps({'t': tok})}\n\n"
        except Exception as e:
            log.warning("chat stream error: %s", e)
            msg = llm.friendly_error(e)
            full += msg
            yield f"data: {json.dumps({'t': msg})}\n\n"
        # source links are built by the server (never model-written) and sent separately from the answer: they're shown
        # on screen in chat AND voice, but never spoken (no URLs read aloud). A live search result wins over a KB entry.
        # Only sources the answer actually cites are listed: a search hit the answer didn't use is never shown.
        grounded = found or kb
        text, action = agent.split_action(SEARCH_RE.sub("", full).strip())
        action = agent.localize_action(action, tz)
        action = agent.enrich_action(action, ctx.get("data", {}))   # verify the ref + attach real current state
        if action and action.get("type") == "payroll_intake" and "payroll_intake" not in features:
            action = None                                  # restricted feature: never offered to anyone else
        # Teams message / email: find the named people in the company directory. One clear match each -> approval card
        # (with a spoken confirmation of who it goes to AND what it says). Otherwise no card: Jarvis asks which person.
        say = None
        if action and action.get("type") in messaging.TYPES:
            try:
                action, note = await run_in_threadpool(messaging.prepare, request, action, profile.user_id, connected)
            except Exception as e:
                log.warning("recipient lookup failed: %s", e)
                action, note = None, {"text": "I couldn't look that person up in the company directory just now. "
                                              "Please try again in a moment."}
                note["say"] = note["text"]
            if note:
                text, say = (text + "\n\n" + note["text"]).strip(), note["say"]
            elif action:
                say = action.pop("say", None)
        cited = knowledge.cited_sources(grounded["sources"], text) if grounded else []
        footer = knowledge.sources_footer(cited, grounded.get("links", ())) if grounded else ""
        links = knowledge.link_list(cited, grounded.get("links", ())) if grounded else []
        shown = footer if text.strip() else ""
        yield f"data: {json.dumps({'done': True, 'text': text, 'footer': shown, 'links': links if shown else [], 'action': action, 'source': ctx['source'], 'sources': cited, 'say': say})}\n\n"

        def persist():   # after the reply is on screen: user message first, then Jarvis's (with its links, for history)
            try:
                f_save.result()
                mem.add_message("assistant", text + shown, cid)
                mem.touch_conversation(cid, body.message, 1)
                if action:
                    mem.audit("action_proposed", action.get("type", ""), approved=False, detail=action)
            except Exception as e:
                log.warning("saving chat reply failed: %s", e)
        # don't hold the stream open for the saves: the client (voice mode especially) treats "stream closed" as "reply
        # finished", and these DB calls took ~4 s. The next message in this conversation waits for them (_wait_for_save).
        fut = _save_pool.submit(persist)
        _saving[cid] = fut
        fut.add_done_callback(lambda f, c=cid: _saving.pop(c, None) if _saving.get(c) is f else None)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── voice conversation mode ───────────────────────────────────────────────

class VoiceReq(BaseModel):
    utterance: str
    screen: dict = {}


@app.post("/api/voice/intent")
async def api_voice_intent(body: VoiceReq, request: Request):
    """Map a spoken request to one app command. Audio never reaches the server: only the transcript."""
    profile = resolve_profile(request)
    text = body.utterance.strip()[:1000]
    if not text:
        return {"intent": "clarify", "args": {}, "say": "Sorry, I didn't catch that.", "confirm": False}
    return await voice.route(request, text, body.screen or {}, profile.first_name)


# ── human-in-the-loop action execution ────────────────────────────────────

class ActionReq(BaseModel):
    type: str
    params: dict = {}
    title: str = ""


@app.post("/api/actions/execute")
def api_execute(body: ActionReq, request: Request):
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    p, t = body.params or {}, body.type
    needs_ms = t in ("draft_email", "draft_reply", "create_event", "cancel_event", "update_event", "recall_email",
                     *messaging.SEND_TYPES)
    if needs_ms and not st.get("connected"):
        return JSONResponse({"ok": False, "needs_microsoft": True,
                             "message": "Connect your Microsoft account so I can do this in Outlook."}, status_code=409)
    try:
        if t == "draft_email":
            res = m365.create_draft_email(request, p.get("to") or [], p.get("subject", ""), p.get("body", ""))
            msg = "Draft saved to your Outlook Drafts folder. Review and hit send when ready."
        elif t == "draft_reply":
            if str(p.get("message_id", "")).startswith("demo-"):
                return {"ok": True, "message": "Demo email: draft not saved. Connect Microsoft 365 to use your real inbox.", "result": {}}
            res = m365.create_draft_reply(request, p["message_id"], p.get("body", ""))
            msg = "Reply draft saved in Outlook. Review and send when ready."
        elif t == "create_event":
            res = m365.create_event(request, p.get("subject", "Meeting"), p["start"], p["end"],
                                    p.get("attendees") or [], p.get("body", ""))
            msg = "Meeting created on your calendar with a Teams link."
        elif t in ("cancel_event", "update_event"):
            meeting = m365.find_my_meeting(request, str(p.get("ref", "")))
            if not meeting:
                return JSONResponse({"ok": False, "message": "I couldn't find that meeting among the upcoming meetings "
                                     "you organised. It may have already been cancelled or moved."}, status_code=404)
            if t == "cancel_event":
                res = m365.cancel_event(request, meeting, p.get("comment", ""), whole_series=p.get("scope") == "series")
                msg = (f"Cancelled the whole series \"{meeting['subject']}\". " if res["whole_series"]
                       else f"Cancelled \"{meeting['subject']}\". ") + "Attendees have been notified."
            else:
                try:
                    res = m365.update_event(request, meeting, subject=p.get("subject"), start=p.get("start"),
                                            end=p.get("end"), add_attendees=p.get("add_attendees"),
                                            remove_attendees=p.get("remove_attendees"), body=p.get("body"))
                except ValueError as ve:
                    return JSONResponse({"ok": False, "message": str(ve)}, status_code=400)
                msg = f"Updated \"{meeting['subject']}\". Attendees will get the updated invite."
        elif t == "recall_email":
            sent = m365.find_sent_email(request, str(p.get("ref", "")))
            if not sent:
                return JSONResponse({"ok": False, "message": "I couldn't find that email in your recent Sent Items."},
                                    status_code=404)
            res = m365.recall_assist(request, sent["id"], p.get("note", ""))
            msg = ("Click Open, then choose \"Recall message\" in Outlook to pull it back. I also saved a "
                   "\"please disregard\" reply-all draft in your Drafts, in case the recall doesn't reach everyone.")
        elif t in messaging.SEND_TYPES:
            try:
                if t == "send_teams_message":
                    res = messaging.send_teams(request, p)
                    msg = f"Sent to {res['person']['name']} in Teams."
                else:
                    res = messaging.send_email(request, p)
                    msg = f"Email sent to {', '.join(res['to'])}. A copy is in your Sent Items."
            except ValueError as ve:
                return JSONResponse({"ok": False, "message": str(ve)}, status_code=400)
        elif t == "add_task":
            res = mem.add_task(p.get("title", "Untitled"), source="jarvis", priority=p.get("priority", "normal"),
                               due=p.get("due"))
            msg = "Task added to your board."
        elif t == "create_routine":
            res = mem.upsert_routine({"name": p.get("name", "Routine"), "description": p.get("description", ""),
                                      "schedule": p.get("schedule", ""), "level": 2})
            msg = "Routine saved. I'll prepare it for your review on schedule (Level 2: Proactive)."
        elif t == "snow_dashboard":
            # builds a PRIVATE dashboard spec in Jarvis; reads ServiceNow as the associate, changes nothing there
            token = _snow_token(request)
            spec = snow_dashboards.draft_spec_sync(request, llm, str(p.get("request") or body.title or "")[:2000],
                                                   _snow_teams(profile.user_id, token))
            saved = snow_dashboards.Dashboards(request, profile.user_id).save(spec)
            summary = snow_dashboards.quick_summary(token, saved["spec"])
            res = {"dashboard_id": saved["dashboard_id"], "name": spec["name"],
                   "view_link": f"/#servicenow/{saved['dashboard_id']}"}
            msg = (f"Dashboard \"{spec['name']}\" is ready with {len(spec['widgets'])} widgets. {summary} "
                   "Open it to customise it.").replace("  ", " ")
        elif t == "jira_dashboard":
            # builds a PRIVATE Jira dashboard spec; searches Jira as the associate (read-only), changes nothing there
            token = _snow_token(request)
            ask = str(p.get("request") or body.title or "")[:2000]
            projects = anyio.from_thread.run(jira_dashboards.known_projects, request, token)
            spec = anyio.from_thread.run(jira_dashboards.draft_spec, request, llm, ask, projects)["spec"]
            saved = snow_dashboards.Dashboards(request, profile.user_id).save(spec)
            summary = anyio.from_thread.run(jira_dashboards.quick_summary, request, token, saved["spec"])
            res = {"dashboard_id": saved["dashboard_id"], "name": spec["name"],
                   "view_link": f"/#servicenow/{saved['dashboard_id']}"}
            msg = (f"Jira dashboard \"{spec['name']}\" is ready with {len(spec['widgets'])} widgets. {summary} "
                   "Open it to customise it.").replace("  ", " ")
        else:
            raise HTTPException(400, f"Unsupported action: {t}")
    except HTTPException:
        raise
    except MCPOAuthRequired as e:
        mem.audit("action_failed", t, approved=True, detail={"error": "jira_oauth_grant_required"})
        return _jira_error(e)
    except (servicenow.SnowError, snow_dashboards.DashboardError) as e:
        mem.audit("action_failed", t, approved=True, detail={"error": e.message[:300]})
        return _snow_error(e)
    except Exception as e:
        log.warning("action failed: %s", e)
        mem.audit("action_failed", t, approved=True, detail={"error": str(e)[:300]})
        if t in messaging.SEND_TYPES:
            return JSONResponse({"ok": False, "message": "I couldn't send it, so nothing was sent. Please try again."},
                                status_code=502)
        return JSONResponse({"ok": False, "message": "I couldn't complete that. Please try again."}, status_code=502)
    sent_to = {k: res.get(k) for k in ("to", "cc") if res.get(k)} if t in messaging.SEND_TYPES else {}
    mem.audit("action_executed", t, approved=True, detail={"title": body.title, **sent_to,
                                                           **({"ref": p.get("ref")} if p.get("ref") else {})})
    if t in messaging.SEND_TYPES:
        res = {k: v for k, v in res.items() if k != "person"}
    return {"ok": True, "message": msg, "result": res}


# ── skills ────────────────────────────────────────────────────────────────

@app.get("/api/skills")
def api_skills():
    # The Jira card has its own form and endpoints; it is not in agent.SKILLS, so the prompt-only skill runner and
    # voice mode can never create a Jira ticket.
    return {"skills": agent.public_skills() + [jira_tickets.CARD]}


class SkillReq(BaseModel):
    inputs: dict = {}
    tz: int = 0


@app.post("/api/skills/{skill_id}/run")
async def api_skill_run(skill_id: str, body: SkillReq, request: Request):
    if skill_id not in agent.SKILLS:
        raise HTTPException(404, "Unknown skill")
    profile = resolve_profile(request)
    mem = Memory(request, profile.user_id)
    s = agent.SKILLS[skill_id]
    prompt = agent.render_skill_prompt(skill_id, body.inputs)

    async def gen():
        try:
            async for tok in llm.stream(request, [{"role": "user", "content": prompt}],
                                        agent.system_prompt(profile, s["segment"], {"source": "skill", "data": {}}, _tz(body.tz))):
                yield f"data: {json.dumps({'t': tok})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'t': llm.friendly_error(e)})}\n\n"
        mem.audit("skill_run", skill_id, approved=True)
        yield f"data: {json.dumps({'done': True})}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ── Create Jira Ticket skill (real tickets via the Productivity Apps Proxy) ─────────────────────────────────

def _jira_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, MCPOAuthRequired):
        # The browser must open grant_url in a NEW window; after the associate clicks Allow they retry.
        return JSONResponse({"ok": False, "error": "oauth_grant_required", "grant_url": exc.grant_url,
                             "server_key": exc.server_key,
                             "message": "Allow Jarvis to use Jira in the window that opened, then try again."},
                            status_code=428)
    return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)


@app.get("/api/jira/fields")
async def api_jira_fields(request: Request, project: str = "", issue_type: str = jira_tickets.DEFAULT_TYPE):
    try:
        key, kind = jira_tickets.normalise_project(project), jira_tickets.check_type(issue_type)
        return {"ok": True, "project": key, "issue_type": kind, "issue_types": list(jira_tickets.ISSUE_TYPES),
                "fields": await jira_tickets.mandatory_fields(request, key, kind)}
    except (jira_tickets.JiraError, MCPOAuthRequired) as exc:
        return _jira_error(exc)


class JiraDraftReq(BaseModel):
    project: str = Field("", max_length=40)
    issue_type: str = Field(jira_tickets.DEFAULT_TYPE, max_length=40)
    what: str = Field(..., max_length=12000)


@app.post("/api/jira/draft")
async def api_jira_draft(body: JiraDraftReq, request: Request):
    resolve_profile(request)
    if not body.what.strip():
        return JSONResponse({"ok": False, "message": "Describe what happened first."}, status_code=422)
    try:
        key, kind = jira_tickets.normalise_project(body.project), jira_tickets.check_type(body.issue_type)
        fields = await jira_tickets.mandatory_fields(request, key, kind)
        return {"ok": True, **await jira_tickets.draft(request, llm, key, kind, body.what, fields)}
    except (jira_tickets.JiraError, MCPOAuthRequired) as exc:
        return _jira_error(exc)


class JiraCreateReq(BaseModel):
    project: str = Field("", max_length=40)
    issue_type: str = Field(..., max_length=40)
    summary: str = Field(..., max_length=jira_tickets.MAX_SUMMARY)
    description: str = Field(..., max_length=jira_tickets.MAX_DESCRIPTION)
    fields: dict[str, str] = {}


@app.post("/api/jira/create")
async def api_jira_create(body: JiraCreateReq, request: Request):
    profile = resolve_profile(request)
    try:
        key, kind = jira_tickets.normalise_project(body.project), jira_tickets.check_type(body.issue_type)
        # Only the project's mandatory fields are sent, and every one must be filled with an allowed value.
        extra = jira_tickets.validate(body.summary, body.description, body.fields,
                                      await jira_tickets.mandatory_fields(request, key, kind))
        created = await jira_tickets.create(request, key, kind, body.summary, body.description, extra)
    except (jira_tickets.JiraError, MCPOAuthRequired) as exc:
        return _jira_error(exc)
    mem = Memory(request, profile.user_id)
    await run_in_threadpool(mem.audit, "jira_ticket_created", created["key"] or body.summary.strip()[:120], True,
                            {"project": key, "issue_type": kind, "summary": body.summary.strip()[:200],
                             "url": created["url"]})
    return {"ok": True, **created}


# ── ServiceNow: personal dashboards + the associate's own incidents ─────────────────────────────
# Every ServiceNow call uses the configured ServiceNow token (services/servicenow.py), so ServiceNow
# applies their access. Dashboards are saved specs (no incident data); incident changes need a preview + an explicit
# submit, are limited to incidents assigned to or raised by the associate, and are audited.

def _snow_error(exc: Exception) -> JSONResponse:
    if isinstance(exc, servicenow.SnowError):
        return JSONResponse({"ok": False, "code": exc.code, "message": exc.message, **exc.extra}, status_code=exc.status)
    if isinstance(exc, snow_dashboards.DashboardError):
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    log.warning("ServiceNow feature failed: %s", exc)
    return JSONResponse({"ok": False, "message": "That didn't work just now. Please try again."}, status_code=502)


def _snow_token(request: Request) -> str:
    """The caller's own token when there is one; otherwise "" and servicenow uses SERVICENOW_TOKEN from .env."""
    try:
        return resolve_token(request)
    except RuntimeError:
        return ""


_snow_teams_cache: dict[str, tuple[float, list[str]]] = {}


def _snow_teams(user_id: str, token: str) -> list[str]:
    """The associate's assignment groups (from their recent incidents), cached 15 min per associate."""
    import time as _time
    hit = _snow_teams_cache.get(user_id)
    if hit and hit[0] > _time.time():
        return hit[1]
    groups = servicenow.my_groups(token)
    _snow_teams_cache[user_id] = (_time.time() + 900, groups)
    return groups


@app.get("/api/snow/status")
def api_snow_status(request: Request):
    profile = resolve_profile(request)
    return {"ok": True, "user_id": profile.user_id, "writes_enabled": servicenow.writes_enabled(), **_snow_meta(),
            "refresh_options": list(snow_dashboards.REFRESH_OPTIONS), "jira": _jira_meta()}


def _jira_meta() -> dict:
    """Labels and choices for Jira dashboard widgets."""
    j = jira_dashboards
    return {"group_by": j.GROUP_BY, "time_groups": sorted(j.TIME_GROUPS), "table_columns": j.TABLE_COLUMNS,
            "default_columns": j.DEFAULT_COLUMNS, "sorts": j.SORTS, "who": j.WHO, "status": j.STATUS,
            "types": j.COMMON_TYPES, "priorities": j.COMMON_PRIORITIES, "max_widgets": snow_dashboards.MAX_WIDGETS}


@app.get("/api/snow/teams")
def api_snow_teams(request: Request):
    profile = resolve_profile(request)
    try:
        return {"ok": True, "teams": _snow_teams(profile.user_id, _snow_token(request))}
    except Exception as exc:
        return _snow_error(exc)


@app.get("/api/snow/dashboards")
def api_snow_dashboards(request: Request):
    profile = resolve_profile(request)
    try:
        return {"ok": True, "dashboards": snow_dashboards.Dashboards(request, profile.user_id).list()}
    except Exception as exc:
        return _snow_error(exc)


@app.get("/api/snow/dashboards/{dashboard_id}")
def api_snow_dashboard(dashboard_id: str, request: Request):
    profile = resolve_profile(request)
    try:
        found = snow_dashboards.Dashboards(request, profile.user_id).get(dashboard_id)
    except Exception as exc:
        return _snow_error(exc)
    if not found:
        return JSONResponse({"ok": False, "message": "That dashboard doesn't exist or was deleted."}, status_code=404)
    found.pop("owner_id", None)            # don't reveal who owns a shared dashboard beyond "you / not you"
    return {"ok": True, **found}


def _snow_meta() -> dict:
    """Label tables the dashboard renderer needs (also embedded in offline snapshots)."""
    return {"scopes": servicenow.SCOPES, "group_by": servicenow.GROUP_BY, "states": servicenow.STATE_ORDER,
            "time_groups": sorted(servicenow.TIME_GROUPS), "types": list(snow_dashboards.TYPES),
            "max_widgets": snow_dashboards.MAX_WIDGETS, "table_columns": servicenow.TABLE_COLUMNS,
            "default_columns": servicenow.DEFAULT_COLUMNS, "sorts": servicenow.SORTS}


@app.get("/api/snow/dashboards/{dashboard_id}/export")
def api_snow_dashboard_export(dashboard_id: str, request: Request):
    """Offline snapshot (.html download) of a dashboard the caller can open, read with the CALLER's own access.

    Anyone who can open the dashboard link may export what they themselves can see; nothing is shared that the
    caller couldn't already read on screen. Every export is audited.
    """
    profile = resolve_profile(request)
    try:
        found = snow_dashboards.Dashboards(request, profile.user_id).get(dashboard_id)
        if not found:
            return JSONResponse({"ok": False, "message": "That dashboard doesn't exist or was deleted."}, status_code=404)
        if found["spec"].get("kind") == "jira":
            return JSONResponse({"ok": False, "message": "Snapshots are available for incident dashboards only, for now."},
                                status_code=400)
        exporter = {"name": (getattr(profile, "display_name", "") or "").split(" - ")[0].strip() or profile.user_id,
                    "user_id": profile.user_id}
        page, name, stats = snow_snapshot.build(_snow_token(request), found, exporter, _snow_meta())
    except Exception as exc:
        Memory(request, profile.user_id).audit("snow_dashboard_exported", dashboard_id, False,
                                               {"error": getattr(exc, "code", type(exc).__name__)})
        return _snow_error(exc)
    Memory(request, profile.user_id).audit("snow_dashboard_exported", found["spec"]["name"], True,
                                           {"dashboard_id": dashboard_id, **stats})
    return Response(page, media_type="text/html; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff"})


class SnowDashboardReq(BaseModel):
    dashboard_id: str | None = Field(None, max_length=40)
    spec: dict


@app.post("/api/snow/dashboards")
def api_snow_dashboard_save(body: SnowDashboardReq, request: Request):
    profile = resolve_profile(request)
    try:
        dash = snow_dashboards.Dashboards(request, profile.user_id)
        saved = dash.save(body.spec, body.dashboard_id or None)
    except Exception as exc:
        return _snow_error(exc)
    Memory(request, profile.user_id).audit("snow_dashboard_saved", saved["spec"]["name"], True,
                                           {"dashboard_id": saved["dashboard_id"],
                                            "widgets": len(saved["spec"]["widgets"])})
    return {"ok": True, **saved}


@app.delete("/api/snow/dashboards/{dashboard_id}")
def api_snow_dashboard_delete(dashboard_id: str, request: Request):
    profile = resolve_profile(request)
    try:
        removed = snow_dashboards.Dashboards(request, profile.user_id).delete(dashboard_id)
    except Exception as exc:
        return _snow_error(exc)
    if not removed:
        return JSONResponse({"ok": False, "message": "Only the person who created a dashboard can delete it."},
                            status_code=404)
    Memory(request, profile.user_id).audit("snow_dashboard_deleted", dashboard_id, True)
    return {"ok": True}


class SnowDraftReq(BaseModel):
    prompt: str = Field(..., max_length=2000)
    spec: dict | None = None
    kind: str = Field("snow", pattern="^(snow|jira)$")


@app.post("/api/snow/dashboards/draft")
async def api_snow_dashboard_draft(body: SnowDraftReq, request: Request):
    """AI builder: plain-English request (or an edit to the current spec) -> validated, UNSAVED spec."""
    profile = resolve_profile(request)
    if not body.prompt.strip():
        return JSONResponse({"ok": False, "message": "Describe the dashboard you want first."}, status_code=422)
    if body.kind == "jira" or (body.spec or {}).get("kind") == "jira":
        return await _jira_dashboard_draft(body, request)
    try:
        groups = await run_in_threadpool(_snow_teams, profile.user_id, _snow_token(request))
        current = snow_dashboards.clean_spec(body.spec) if body.spec and body.spec.get("widgets") else None
        result = await snow_dashboards.draft_spec(request, llm, body.prompt, groups, current)
    except Exception as exc:
        if not isinstance(exc, (servicenow.SnowError, snow_dashboards.DashboardError)):
            return JSONResponse({"ok": False, "message": llm.friendly_error(exc)}, status_code=502)
        return _snow_error(exc)
    return {"ok": True, **result, "teams": groups}


class SnowWidgetReq(BaseModel):
    widget: dict
    fresh: bool = False


@app.post("/api/snow/widget")
def api_snow_widget(body: SnowWidgetReq, request: Request):
    """One widget's live data, fetched as the VIEWER (never the dashboard's owner)."""
    try:
        return {"ok": True, **snow_dashboards.widget_data(_snow_token(request), body.widget, body.fresh)}
    except Exception as exc:
        return _snow_error(exc)


# -- Jira dashboards (the second kind under Dashboards; read-only JQL searches as the viewer) --------------------------

def _jira_dash_error(exc: Exception) -> JSONResponse:
    """428 + grant_url when the viewer hasn't allowed Jarvis to use Jira yet (the browser opens it in a new window)."""
    if isinstance(exc, MCPOAuthRequired):
        return _jira_error(exc)
    if isinstance(exc, snow_dashboards.DashboardError):
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    if isinstance(exc, servicenow.SnowError):           # missing sign-in token
        return _snow_error(exc)
    log.warning("Jira dashboard failed: %s", exc)
    return JSONResponse({"ok": False, "message": "Jira didn't answer just now. Please try again in a minute."},
                        status_code=502)


@app.post("/api/jira/widget")
async def api_jira_widget(body: SnowWidgetReq, request: Request):
    """One Jira widget's live data, searched with the VIEWER's own Jira access."""
    try:
        return {"ok": True, **await jira_dashboards.widget_data(request, _snow_token(request), body.widget, body.fresh)}
    except Exception as exc:
        return _jira_dash_error(exc)


async def _jira_dashboard_draft(body: SnowDraftReq, request: Request):
    try:
        token = _snow_token(request)
        projects = await jira_dashboards.known_projects(request, token)
        current = jira_dashboards.clean_spec(body.spec) if body.spec and body.spec.get("widgets") else None
        result = await jira_dashboards.draft_spec(request, llm, body.prompt, projects, current)
    except Exception as exc:
        if not isinstance(exc, (servicenow.SnowError, snow_dashboards.DashboardError, MCPOAuthRequired)):
            return JSONResponse({"ok": False, "message": llm.friendly_error(exc)}, status_code=502)
        return _jira_dash_error(exc)
    return {"ok": True, **result, "projects": projects}


@app.get("/api/snow/incidents/{number}")
def api_snow_incident(number: str, request: Request):
    try:
        rel = servicenow.ownership(_snow_token(request), number)
    except Exception as exc:
        return _snow_error(exc)
    if not rel["incident"]:
        return JSONResponse({"ok": False, "message": "I couldn't find that incident, or you don't have access to it."},
                            status_code=404)
    return {"ok": True, **rel, "writes_enabled": servicenow.writes_enabled()}


@app.get("/api/snow/choices")
def api_snow_choices(request: Request, number: str = "", category: str = ""):
    try:
        return {"ok": True, **servicenow.choices(_snow_token(request), number or None, category or None)}
    except Exception as exc:
        return _snow_error(exc)


class SnowChangeReq(BaseModel):
    op: str = Field(..., max_length=20)
    number: str | None = Field(None, max_length=20)
    fields: dict = {}
    acks: dict = {}
    idempotency_key: str | None = Field(None, max_length=80)
    override_duplicates: bool = False


@app.post("/api/snow/incidents/preview")
def api_snow_preview(body: SnowChangeReq, request: Request):
    """Checks the change (ownership, state, ServiceNow preflight) without writing anything."""
    try:
        return {"ok": True, **servicenow.preview(_snow_token(request), body.op, body.number, body.fields)}
    except Exception as exc:
        return _snow_error(exc)


@app.post("/api/snow/incidents/commit")
def api_snow_commit(body: SnowChangeReq, request: Request):
    """Writes the change as the associate, after they reviewed the preview and clicked Submit."""
    profile = resolve_profile(request)
    mem = Memory(request, profile.user_id)
    detail = {"op": body.op, "number": body.number, "fields": sorted((body.fields or {}).keys()),
              "acks": sorted(k for k, v in (body.acks or {}).items() if v is True)}
    try:
        done = servicenow.commit(_snow_token(request), body.op, body.number, body.fields, body.acks,
                                 body.idempotency_key, body.override_duplicates)
    except Exception as exc:
        mem.audit("snow_incident_failed", body.number or body.op, True,
                  {**detail, "error": getattr(exc, "code", type(exc).__name__)})
        return _snow_error(exc)
    mem.audit(f"snow_incident_{body.op}", done["number"] or body.op, True, {**detail, "url": done["url"]})
    return {"ok": True, **done}


# ── tasks / routines / audit ──────────────────────────────────────────────

class TaskReq(BaseModel):
    title: str
    priority: str = "normal"
    due: str | None = None
    source: str = "manual"


@app.get("/api/tasks")
def api_tasks(request: Request):
    p = resolve_profile(request)
    return {"tasks": Memory(request, p.user_id).tasks()}


@app.post("/api/tasks")
def api_task_add(body: TaskReq, request: Request):
    p = resolve_profile(request)
    return Memory(request, p.user_id).add_task(body.title, body.source, body.priority, body.due)


class TaskPatch(BaseModel):
    done: bool


@app.patch("/api/tasks/{task_id}")
def api_task_patch(task_id: str, body: TaskPatch, request: Request):
    p = resolve_profile(request)
    Memory(request, p.user_id).set_task_done(task_id, body.done)
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
def api_task_delete(task_id: str, request: Request):
    p = resolve_profile(request)
    Memory(request, p.user_id).delete_task(task_id)
    return {"ok": True}


class RoutineReq(BaseModel):
    routine_id: str | None = Field(None, max_length=64)
    name: str = Field(..., max_length=120)
    description: str = Field("", max_length=8000)
    schedule: str = Field("", max_length=120)
    level: int = Field(2, ge=1, le=3)
    enabled: bool = True
    created_at: str | None = None      # ignored: kept so older clients that echo the routine back still validate


_ROUTINE_FIELDS = ("name", "description", "schedule", "enabled", "level")


@app.post("/api/routines")
def api_routine_upsert(body: RoutineReq, request: Request):
    """Create a routine, or update one of the associate's own routines (Edit, reminder toggle)."""
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Give the routine a name.")
    p = resolve_profile(request)
    mem = Memory(request, p.user_id)
    data = {**body.model_dump(exclude={"created_at"}), "name": name,
            "description": body.description.strip(), "schedule": body.schedule.strip()}
    old = None
    if body.routine_id:
        # Only the associate's own routine: the table is keyed by routine_id alone, so without this check an
        # unknown id would overwrite (and take over) whichever routine has it.
        old = mem.get_routine(body.routine_id)
        if not old:
            raise HTTPException(404, "Routine not found")
        data.update(created_at=old.get("created_at"), last_run_at=old.get("last_run_at"),
                    last_result=old.get("last_result"), dismissed_at=old.get("dismissed_at"))
    saved = mem.upsert_routine(data)
    if old:
        changed = [f for f in _ROUTINE_FIELDS if old.get(f) != saved.get(f)]
        if changed:
            _pool.submit(_audit_in_background, request, p.user_id, "routine_updated", name, {"changed": changed})
    return saved


@app.get("/api/routines")
def api_routines(request: Request, tz: int = 0):
    """Associate's routines with 'due' status computed in their local time (for the reminder)."""
    p = resolve_profile(request)
    tz = _tz(tz)
    out = []
    for r in Memory(request, p.user_id).routines():
        out.append({**r, **routines.due_status(r, tz)})
    out.sort(key=lambda r: str(r.get("created_at")))
    return {"routines": out}


@app.post("/api/routines/{routine_id}/dismiss")
def api_routine_dismiss(routine_id: str, request: Request):
    """Close a routine's 'due' reminder without running it. It reminds again at the next scheduled slot."""
    p = resolve_profile(request)
    mem = Memory(request, p.user_id)
    r = mem.get_routine(routine_id)          # only the associate's own routine
    if not r:
        raise HTTPException(404, "Routine not found")
    mem.dismiss_routine_reminder(r)
    _pool.submit(_audit_in_background, request, p.user_id, "routine_reminder_dismissed", r.get("name", ""), {})
    return {"ok": True}


@app.delete("/api/routines/{routine_id}")
def api_routine_delete(routine_id: str, request: Request):
    p = resolve_profile(request)
    mem = Memory(request, p.user_id)
    r = mem.get_routine(routine_id)
    if not r:
        raise HTTPException(404, "Routine not found")
    mem.delete_routine(routine_id)
    mem.audit("routine_deleted", r.get("name", ""), approved=True)
    return {"ok": True}


class RunReq(BaseModel):
    tz: int = 0


@app.post("/api/routines/{routine_id}/run")
async def api_routine_run(routine_id: str, body: RunReq, request: Request):
    """Run a routine now, on the associate's click, with their own identity and mailbox."""
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    r = mem.get_routine(routine_id)
    if not r:
        raise HTTPException(404, "Routine not found")
    try:
        res = await routines.run_routine(request, profile, r, _tz(body.tz), bool(st.get("connected")))
    except Exception as e:
        log.warning("routine run failed: %s", e)
        mem.audit("routine_run_failed", r.get("name", ""), approved=True, detail={"error": str(e)[:300]})
        return JSONResponse({"ok": False, "message": llm.friendly_error(e)}, status_code=502)
    if not res.get("ok"):
        return JSONResponse(res, status_code=409)
    mem.record_routine_run(r, res["result"])
    mem.audit("routine_run", r.get("name", ""), approved=True,
              detail={"searched": res["searched"], "keywords": res["plan"]["keywords"]})
    if res.get("file"):
        f = res["file"]
        mem.audit("onedrive_upload" if f.get("ok") else "onedrive_upload_failed",
                  f"{f.get('folder', 'OneDrive/Jarvis')}/{f.get('name', '')}" if f.get("ok") else r.get("name", ""),
                  approved=True, detail={k: f.get(k) for k in ("rows", "size", "error")})
    return res


class ExcelReq(BaseModel):
    result: str
    tz: int = 0


@app.post("/api/routines/{routine_id}/excel")
def api_routine_excel(routine_id: str, body: ExcelReq, request: Request):
    """Save an already-shown routine result to OneDrive/Jarvis as .xlsx (associate's click only)."""
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    r = mem.get_routine(routine_id)
    if not r:
        raise HTTPException(404, "Routine not found")
    if not st.get("connected"):
        return JSONResponse({"ok": False, "needs_microsoft": True,
                             "message": "Reconnect Microsoft 365 to save to OneDrive."}, status_code=409)
    f = routines.export_excel(request, r, body.result, _tz(body.tz))
    mem.audit("onedrive_upload" if f.get("ok") else "onedrive_upload_failed",
              f"{f.get('folder', 'OneDrive/Jarvis')}/{f.get('name', '')}" if f.get("ok") else r.get("name", ""),
              approved=True, detail={k: f.get(k) for k in ("rows", "size", "error")})
    if not f.get("ok"):
        return JSONResponse({"ok": False, "message": f["error"]}, status_code=502)
    return {"ok": True, "file": f}


class RoutineDraftReq(BaseModel):
    result: str


@app.post("/api/routines/{routine_id}/draft")
def api_routine_draft(routine_id: str, body: RoutineDraftReq, request: Request):
    """Save a routine result as an Outlook draft addressed to the associate (never sent)."""
    profile, st = _profile_and_ms(request)
    mem = Memory(request, profile.user_id)
    r = mem.get_routine(routine_id)
    if not r:
        raise HTTPException(404, "Routine not found")
    if not st.get("connected"):
        return JSONResponse({"ok": False, "needs_microsoft": True,
                             "message": "Reconnect Microsoft 365 to save drafts."}, status_code=409)
    stamp = datetime.now(timezone.utc).strftime("%d %b %Y")
    res = m365.create_draft_email(request, [profile.email], f"{r.get('name')} - {stamp}", body.result)
    mem.audit("routine_draft_saved", r.get("name", ""), approved=True)
    return {"ok": True, "message": "Saved to your Outlook Drafts.", "result": res}


class LinkAudit(BaseModel):
    subject: str = ""
    system: str = ""
    label: str = ""


@app.post("/api/audit/link")
def api_audit_link(body: LinkAudit, request: Request):
    """Record that the associate opened an email action link (the approval itself happens in the source system)."""
    p = resolve_profile(request)
    Memory(request, p.user_id).audit("link_opened", f"{body.system}: {body.label}"[:300], approved=True,
                                     detail={"email": body.subject[:200]})
    return {"ok": True}


@app.get("/api/audit")
def api_audit(request: Request):
    p = resolve_profile(request)
    return {"audit": Memory(request, p.user_id).audit_log(60)}


# ── knowledge base admin (editors only; see services/knowledge_base.py) ────

class KBEntryReq(BaseModel):
    entry_id: str | None = None
    kind: str = "faq"
    question: str = ""
    answer: str = ""
    keywords: str = ""
    countries: str = ""
    locations: str = ""
    business_units: str = ""
    source_url: str = ""
    source_label: str = ""
    owner: str = ""
    valid_until: str = ""
    enabled: bool = True


class KBEnableReq(BaseModel):
    entry_ids: list[str]
    enabled: bool


class KBEditorReq(BaseModel):
    email: str


def _kb(fn, *args):
    try:
        return fn(*args)
    except knowledge_base.NotEditor:
        raise HTTPException(403, "Only Jarvis knowledge-base editors can do this.")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except knowledge_base.KBUnavailable:
        raise HTTPException(503, "The knowledge base can't be reached right now. Please try again in a moment.")


def _kb_audit(request: Request, intent: str, target: str, detail: dict | None = None) -> None:
    Memory(request, resolve_profile(request).user_id).audit(intent, target[:300], approved=True, detail=detail or {})


@app.get("/admin/knowledge")
def kb_admin_page():
    return FileResponse(BASE / "static" / "kb_admin.html")     # the page is harmless; every data call checks editors


@app.get("/api/kb/editor-access")
def api_kb_editor_access(request: Request):
    # Use the same verified, database-backed editor check as every admin operation.
    _kb(knowledge_base._require_editor, request)
    return {"editor": True}


@app.get("/api/kb")
def api_kb(request: Request):
    return _kb(knowledge_base.admin_view, request)


@app.get("/api/kb/test")
def api_kb_test(request: Request, q: str = ""):
    return _kb(knowledge_base.test_match, request, q)


@app.post("/api/kb/entries")
def api_kb_save(body: KBEntryReq, request: Request):
    row = _kb(knowledge_base.save_entry, request, body.model_dump())
    _kb_audit(request, "kb_entry_saved", row["question"], {"entry_id": row["entry_id"], "enabled": row["enabled"]})
    return row


@app.post("/api/kb/entries/enabled")
def api_kb_enable(body: KBEnableReq, request: Request):
    n = _kb(knowledge_base.set_enabled, request, body.entry_ids, body.enabled)
    _kb_audit(request, "kb_entries_enabled" if body.enabled else "kb_entries_disabled", f"{n} entries",
              {"entry_ids": body.entry_ids[:50]})
    return {"updated": n}


@app.delete("/api/kb/entries/{entry_id}")
def api_kb_delete(entry_id: str, request: Request):
    n = _kb(knowledge_base.delete_entry, request, entry_id)
    _kb_audit(request, "kb_entry_deleted", entry_id)
    return {"deleted": n}


@app.post("/api/kb/starter")
def api_kb_starter(request: Request):
    n = _kb(knowledge_base.load_starter, request)
    _kb_audit(request, "kb_starter_loaded", f"{n} draft entries")
    return {"added": n}


@app.post("/api/kb/editors")
def api_kb_add_editor(body: KBEditorReq, request: Request):
    email = _kb(knowledge_base.add_editor, request, body.email)
    _kb_audit(request, "kb_editor_added", email)
    return {"email": email}


@app.delete("/api/kb/editors/{email}")
def api_kb_remove_editor(email: str, request: Request):
    n = _kb(knowledge_base.remove_editor, request, email)
    _kb_audit(request, "kb_editor_removed", email)
    return {"removed": n}


class FeatureAccessReq(BaseModel):
    value: str


@app.get("/api/kb/features")
def api_kb_features(request: Request):
    return _kb(feature_access.admin_view, request)


@app.post("/api/kb/features/{feature_id}/access")
def api_kb_feature_add(feature_id: str, body: FeatureAccessReq, request: Request):
    row = _kb(feature_access.add_access, request, feature_id, body.value)
    _kb_audit(request, "feature_access_added", f"{feature_id}: {row['kind']} {row['value']}", row)
    return row


@app.delete("/api/kb/features/{feature_id}/access")
def api_kb_feature_remove(feature_id: str, kind: str, value: str, request: Request):
    n = _kb(feature_access.remove_access, request, feature_id, kind, value)
    _kb_audit(request, "feature_access_removed", f"{feature_id}: {kind} {value}",
              {"feature_id": feature_id, "kind": kind, "value": value[:200], "removed": n})
    return {"removed": n}


from services import payroll_run_api  # noqa: E402  # payroll_run (removable): overnight payroll run companion
app.include_router(payroll_run_api.make_router(__name__))  # payroll_run (removable)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8081, h11_max_incomplete_event_size=65536)
