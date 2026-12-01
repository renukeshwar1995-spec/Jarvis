"""Voice router: dictating into and running Skills-library skills (services.voice.validate - no LLM call)."""
import os

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

from services import agent, voice  # noqa: E402

SCREEN = {"skills": [{"id": k, "name": v["name"]} for k, v in agent.SKILLS.items()]}


def _form(skill_id, **values):
    return {"id": skill_id, "name": agent.SKILLS[skill_id]["name"],
            "fields": [{"key": i["key"], "value": values.get(i["key"], "")} for i in agent.SKILLS[skill_id]["inputs"]]}


def test_run_skill_keeps_dictated_text_verbatim_and_drops_unknown_fields():
    text = "The freezer in aisle 5 has been leaking water since 9am, floor is slippery"
    cmd = {"intent": "run_skill", "args": {"skill_id": "incident_ticket", "inputs": {"what": text, "bogus": "x"}},
           "say": "Running the incident ticket."}
    out = voice.validate(cmd, SCREEN, text)
    assert out["intent"] == "run_skill"
    assert out["args"] == {"skill_id": "incident_ticket", "inputs": {"what": text}}
    assert out["confirm"] is False            # skills only generate text; nothing is changed


def test_run_skill_splits_across_multiple_fields():
    cmd = {"intent": "run_skill", "args": {"skill_id": "weekly_status",
                                          "inputs": {"audience": "Director", "bullets": "Shipped X. Y is blocked."}}}
    out = voice.validate(cmd, SCREEN, "weekly status for my director ...")
    assert out["args"]["inputs"] == {"audience": "Director", "bullets": "Shipped X. Y is blocked."}


def test_unknown_or_offscreen_skill_is_rejected():
    for sid in ("does_not_exist", ""):
        out = voice.validate({"intent": "run_skill", "args": {"skill_id": sid, "inputs": {"what": "x"}}}, SCREEN, "x")
        assert out["intent"] == "clarify"
    # a real skill id that the client didn't list on screen is also refused
    out = voice.validate({"intent": "run_skill", "args": {"skill_id": "incident_ticket", "inputs": {"what": "x"}}},
                         {"skills": []}, "x")
    assert out["intent"] == "clarify"


def test_run_skill_with_nothing_to_run_opens_the_form_for_dictation():
    out = voice.validate({"intent": "run_skill", "args": {"skill_id": "meeting_followup", "inputs": {}}}, SCREEN, "run it")
    assert out == {"intent": "open_skill", "args": {"skill_id": "meeting_followup"}, "say": "", "confirm": False}


def test_run_it_on_an_already_filled_open_form_runs_it():
    screen = {**SCREEN, "skill_form": _form("meeting_followup", notes="Agreed to ship Friday. Raj owns QA.")}
    out = voice.validate({"intent": "run_skill", "args": {"skill_id": "meeting_followup", "inputs": {}}}, screen, "run it")
    assert out["intent"] == "run_skill" and out["args"] == {"skill_id": "meeting_followup", "inputs": {}}


def test_fill_skill_append_flag_and_empty_fill_falls_back_to_open():
    out = voice.validate({"intent": "fill_skill", "args": {"skill_id": "meeting_followup",
                                                           "inputs": {"notes": "Also: budget review moved."}, "append": True}},
                         SCREEN, "add that the budget review moved")
    assert out["intent"] == "fill_skill" and out["args"]["append"] is True
    out = voice.validate({"intent": "fill_skill", "args": {"skill_id": "meeting_followup", "inputs": {"notes": "   "}}},
                         SCREEN, "fill the notes")
    assert out["intent"] == "open_skill"


def test_dictated_input_is_capped_and_non_strings_ignored():
    huge = "word " * 5000
    out = voice.validate({"intent": "run_skill", "args": {"skill_id": "meeting_followup",
                                                          "inputs": {"notes": huge}}}, SCREEN, "x")
    assert len(out["args"]["inputs"]["notes"]) == voice.MAX_SKILL_INPUT
    out = voice.validate({"intent": "run_skill", "args": {"skill_id": "meeting_followup",
                                                          "inputs": {"notes": {"nested": "x"}}}}, SCREEN, "x")
    assert out["intent"] == "open_skill"


def test_system_prompt_formats_and_lists_skill_commands():
    # guards against stray literal braces in SYSTEM: str.format() would raise and silently degrade routing to chat
    prompt = voice.SYSTEM.format(catalog=voice._catalog_text())
    for intent in ("open_skill", "fill_skill", "run_skill"):
        assert f"- {intent}:" in prompt


def test_screen_text_lists_skill_fields_and_open_form():
    screen = {"skills": [{"id": "weekly_status", "name": "Weekly Status Report",
                          "fields": [{"key": "bullets", "label": "What happened"}, {"key": "audience", "label": "Audience"}]}],
              "skill_form": _form("weekly_status", audience="Director")}
    txt = voice._screen_text(screen)
    assert "FIELDS: bullets (What happened), audience (Audience)" in txt
    assert "OPEN SKILL FORM: id=weekly_status" in txt and "audience = 'Director'" in txt
