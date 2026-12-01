"""Voice command router for conversation mode.

The browser handles simple phrases instantly ("open triage", "go back", "close"...). Anything else comes
here with a compact snapshot of what is on screen. One LLM call maps the utterance to ONE command from a
fixed catalog. Every id the model returns is checked against the snapshot, so it can only point at
things the associate can actually see. Anything that changes data is flagged confirm=True; the
browser asks "shall I go ahead?" and waits for a spoken yes.
"""
from __future__ import annotations

import logging
from typing import Any

from services import agent, llm

log = logging.getLogger("jarvis.voice")

VIEWS = {"command", "briefing", "triage", "skills", "tasks", "autonomy", "audit"}

# intent -> (needs confirmation, description for the model)
CATALOG: dict[str, tuple[bool, str]] = {
    "navigate":      (False, '{"view": one of command|briefing|triage|skills|tasks|autonomy|audit}  open a screen'),
    "triage_inbox":  (False, "{}  scan and sort the inbox into Urgent / Action / FYI"),
    "read_briefing": (False, "{}  generate and read out today's daily briefing"),
    "refresh":       (False, "{}  refresh mail/calendar telemetry"),
    "mark_read":     (True,  '{"email_id": id from TRIAGE}  mark one triaged email as read in Outlook'),
    "draft_reply":   (False, '{"email_id": id from TRIAGE, "intent": optional what to say}  open a reply draft for review'),
    "run_routine":   (True,  '{"routine_id": id from ROUTINES, "excel": true if they ask for Excel/OneDrive}  run a saved routine now'),
    "save_excel":    (True,  "{}  save the routine result currently on screen to OneDrive as Excel"),
    "add_task":      (True,  '{"title": str, "priority": "high"|"normal"|"low"}  add a task to the task board'),
    "complete_task": (True,  '{"task_id": id from TASKS}  mark a task done'),
    "open_skill":    (False, '{"skill_id": id from SKILLS}  open a skill form so the associate can dictate into it field by field'),
    "fill_skill":    (False, '{"skill_id": id from SKILLS, "inputs": {field key: dictated text}, "append": true to add to text '
                             "already in the field}  type dictated content into a skill form WITHOUT running it"),
    "run_skill":     (False, '{"skill_id": id from SKILLS, "inputs": {field key: dictated text} or {} if the open form is '
                             "already filled in}  type the content into the skill form and run the skill"),
    "chat":          (False, '{"message": the question/request}  anything else: questions about mail, calendar, '
                             "people, scheduling / cancelling / rescheduling a meeting, recalling a sent email, "
                             "drafting a new email, sending a Teams message or an email to someone, general help"),
    "clarify":       (False, "{}  request is ambiguous (e.g. several matching emails); `say` must ask a short question"),
    "end_conversation": (False, "{}  they are finished talking and want voice mode to end, in ANY language or wording "
                                "('that's all', 'I'm done', 'we're good', 'adiós', 'c'est tout', 'bas itna hi', 'chalo bye')"),
}

SYSTEM = """You are the voice command router for JARVIS, an associate's AI assistant web app.
Map what the associate just SAID (speech-to-text, may contain recognition errors) to exactly ONE command.

Commands (intent: args  meaning):
{catalog}

Rules:
- Use ONLY ids that appear in the SCREEN data. Never invent ids. Match emails/routines/tasks/skills by meaning
  ("the Control-M one", "the ACH routine", "my variance task"), tolerating mis-heard words.
- If more than one item plausibly matches, use "clarify" and ask which one, naming the options briefly.
- If the item they mean isn't in the SCREEN data (e.g. inbox not triaged yet), use "clarify" and say what to do
  (e.g. "Say 'triage my inbox' first so I can see your emails.").
- Questions, information requests, scheduling / cancelling / changing meetings, recalling a sent email, drafting
  NEW emails, and sending a Teams message or an email to someone go to "chat" with the full request. For messages,
  keep the person's name and what they want to say VERBATIM in `message` (e.g. "send a Teams message to Priya
  Sharma saying the deck is ready"). Jarvis will show it and ask before sending.
- end_conversation ONLY when the WHOLE utterance means they're done talking. A bare "thanks" / "gracias" /
  "dhanyavaad" is NOT a goodbye (use chat). If they say goodbye AND ask for something ("thanks, now open triage"),
  do the request instead. For end_conversation, `say` is a short, warm sign-off in the language they used.
- Skills: use a skill intent only when they name a skill (or its purpose, e.g. "the incident one") or are talking
  about the OPEN SKILL FORM.
  - Put the associate's dictated content into `inputs` VERBATIM, under the matching field key from that skill's
    FIELDS. Remove only the command words (e.g. "run the incident skill with"). Do not summarise, rephrase,
    translate or add anything; fixing obvious punctuation is fine. Split content across fields by meaning using
    the field labels (e.g. "weekly status for my director: shipped X, Y is blocked" -> audience="Director",
    bullets="Shipped X, Y is blocked"). Only use field keys listed for that skill.
  - "run it" / "run the skill" / "generate it" while a skill form is open -> run_skill for that skill with empty inputs.
  - They want a skill but give no content and its form is empty -> open_skill (JARVIS will then take dictation).
  - "add ... to the notes" / "also put ..." on an open form -> fill_skill with append=true.
- `say` is what JARVIS speaks back: one short, natural sentence in a calm, polite British-butler tone, addressing
  the associate by first name at most once. For commands that change data, phrase it as what you are about to do
  (e.g. "Marking the Control-M outage email as read."). No markdown.

Return JSON: {{"intent": "...", "args": {{...}}, "say": "..."}}"""


def _catalog_text() -> str:
    return "\n".join(f"- {k}: {v[1]}" for k, v in CATALOG.items())


def _skills_text(screen: dict[str, Any]) -> str:
    out = []
    for s in screen.get("skills", [])[:30]:
        fields = ", ".join(f"{f.get('key')} ({str(f.get('label', ''))[:60]})" for f in (s.get("fields") or [])[:6])
        out.append(f"  - id={s.get('id')} | name={str(s.get('name', ''))[:60]} | FIELDS: {fields or 'none'}")
    return "\n".join(out) or "  (none)"


def _skill_form_text(screen: dict[str, Any]) -> str:
    form = screen.get("skill_form")
    if not isinstance(form, dict) or not form.get("id"):
        return "none"
    vals = "\n".join(f"    {f.get('key')} = {str(f.get('value') or '(empty)')[:200]!r}" for f in (form.get("fields") or [])[:6])
    return f"id={form['id']} | name={str(form.get('name', ''))[:60]}\n{vals}"


def _screen_text(screen: dict[str, Any]) -> str:
    def rows(items, fields):
        return "\n".join("  - " + " | ".join(f"{f}={str(i.get(f, ''))[:90]}" for f in fields) for i in items) or "  (none)"
    return (
        f"CURRENT VIEW: {screen.get('view', 'command')}\n"
        f"OPEN POPUP: {screen.get('modal') or 'none'}\n"
        f"OPEN SKILL FORM: {_skill_form_text(screen)}\n"
        f"ROUTINE RESULT ON SCREEN: {'yes' if screen.get('has_result') else 'no'}\n"
        f"TRIAGE (emails):\n{rows(screen.get('triage', [])[:30], ['id', 'subject', 'from', 'category'])}\n"
        f"ROUTINES:\n{rows(screen.get('routines', [])[:20], ['id', 'name'])}\n"
        f"TASKS (open):\n{rows(screen.get('tasks', [])[:25], ['id', 'title'])}\n"
        f"SKILLS:\n{_skills_text(screen)}"
    )


MAX_SKILL_INPUT = 12000   # same cap render_skill_prompt applies per field


def _skill_inputs(skill_id: str, raw: Any) -> dict[str, str]:
    """Keep only real field keys of this skill (server-side definition, not client data), as trimmed strings."""
    allowed = {i["key"] for i in agent.SKILLS[skill_id]["inputs"]}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if k in allowed and isinstance(v, (str, int, float)) and str(v).strip():
            out[k] = str(v).strip()[:MAX_SKILL_INPUT]
    return out


def _open_form_has_content(screen: dict, skill_id: str) -> bool:
    form = screen.get("skill_form")
    return (isinstance(form, dict) and form.get("id") == skill_id
            and any(str(f.get("value") or "").strip() for f in (form.get("fields") or [])))


def validate(cmd: Any, screen: dict, utterance: str) -> dict:
    """Return a safe command. Unknown intents or ids that aren't on screen are downgraded."""
    if not isinstance(cmd, dict) or cmd.get("intent") not in CATALOG:
        return {"intent": "chat", "args": {"message": utterance}, "say": "", "confirm": False}
    intent, args = cmd["intent"], cmd.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    say = str(cmd.get("say") or "").strip()[:300]
    ids = {k: {str(i.get("id")) for i in screen.get(k, [])} for k in ("triage", "routines", "tasks", "skills")}
    need = {"mark_read": ("email_id", "triage"), "draft_reply": ("email_id", "triage"),
            "run_routine": ("routine_id", "routines"), "complete_task": ("task_id", "tasks"),
            "open_skill": ("skill_id", "skills"), "fill_skill": ("skill_id", "skills"), "run_skill": ("skill_id", "skills")}
    if intent in need:
        key, pool = need[intent]
        if str(args.get(key)) not in ids[pool] or (pool == "skills" and str(args.get(key)) not in agent.SKILLS):
            return {"intent": "clarify", "args": {}, "confirm": False,
                    "say": "I couldn't find that one on screen. Which one did you mean?"}
    if intent in ("fill_skill", "run_skill"):
        sid = str(args["skill_id"])
        inputs = _skill_inputs(sid, args.get("inputs"))
        append = bool(args.get("append"))
        # nothing to type and nothing already in the form -> open it and take dictation instead
        if not inputs and (intent == "fill_skill" or not _open_form_has_content(screen, sid)):
            return {"intent": "open_skill", "args": {"skill_id": sid}, "say": "", "confirm": False}
        args = {"skill_id": sid, "inputs": inputs}
        if intent == "fill_skill":
            args["append"] = append
    if intent == "navigate" and args.get("view") not in VIEWS:
        return {"intent": "clarify", "args": {}, "confirm": False, "say": "Which screen would you like?"}
    if intent == "add_task":
        title = str(args.get("title") or "").strip()
        if not title:
            return {"intent": "clarify", "args": {}, "confirm": False, "say": "What should the task say?"}
        args = {"title": title[:200], "priority": args.get("priority") if args.get("priority") in ("high", "normal", "low") else "normal"}
    if intent == "save_excel" and not screen.get("has_result"):
        return {"intent": "clarify", "args": {}, "confirm": False,
                "say": "There's no routine result open. Run a routine first, then ask me to save it."}
    if intent == "chat":
        args = {"message": str(args.get("message") or utterance)[:4000]}
    if intent == "run_routine":
        args = {"routine_id": str(args["routine_id"]), "excel": bool(args.get("excel"))}
    if intent == "open_skill":
        args = {"skill_id": str(args["skill_id"])}
    if intent == "end_conversation":
        args = {}
    return {"intent": intent, "args": args, "say": say, "confirm": CATALOG[intent][0]}


async def route(request, utterance: str, screen: dict, first_name: str) -> dict:
    prompt = (f"Associate's first name: {first_name or 'there'}\n\nSCREEN:\n{_screen_text(screen)}\n\n"
              f'THEY SAID: "{utterance}"')
    try:
        cmd = await llm.complete_json(request, prompt, SYSTEM.format(catalog=_catalog_text()))
    except Exception as e:  # fall back to chat so the associate still gets an answer
        log.warning("voice routing failed: %s", e)
        cmd = None
    return validate(cmd, screen, utterance)
