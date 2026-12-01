"""Voice goodbyes. The patterns are read straight out of static/voice.js (they're written to be valid in both JS and
Python), so these tests check the code that actually ships - not a copy of it."""
import os
import re
from pathlib import Path

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402

from services import voice  # noqa: E402

SRC = (Path(__file__).resolve().parent.parent / "static" / "voice.js").read_text(encoding="utf-8")


def _js_regex(name: str) -> re.Pattern:
    match = re.search(rf"const {name} = /(.+)/;\n", SRC)
    assert match, f"{name} must stay a one-line regex literal in voice.js"
    return re.compile(match.group(1))


BYE, THANKS = _js_regex("BYE_RE"), _js_regex("THANKS_RE")
STOP, STOP_LEAD = _js_regex("STOP_RE"), _js_regex("STOP_LEAD_RE")


def _norm(raw: str) -> str:
    """Same clean-up as handle() in voice.js."""
    t = re.sub(r"^(hey |ok |okay )?jarvis[,.!]?\s*", "", raw.lower())
    t = re.sub(r"[.!?,]+$", "", t)
    return re.sub(r"\s+", " ", t).strip()


@pytest.mark.parametrize("said", [
    "That's all", "that is all", "That's all for now.", "Thanks, that's all", "thank you Jarvis, that's all",
    "OK, that's it", "No, that's it", "that's everything", "That's all I needed", "that'll be all", "That will be all",
    "Nothing else", "nothing more for now", "No more questions", "I'm done", "we're done", "I am done", "I'm good",
    "No, I'm good, thanks", "I'm all set", "all good", "all done", "Done for today", "I don't need anything else",
    "Goodbye", "good bye", "Bye", "bye bye", "OK bye", "Thanks, bye", "thank you so much, bye", "See you",
    "see you later", "See ya", "Talk to you later", "talk later", "Catch you later", "Later", "Good night",
    "Take care", "Over and out", "Signing off", "Go to sleep", "stop listening", "End the conversation",
    "end this chat", "exit voice mode", "turn off voice", "Dismissed", "You can go", "Hey Jarvis, that's all",
    "That\u2019s all",                                               # curly apostrophe from some recognisers
    "alright, cool, that's it then", "perfect thanks that's all for today",
])
def test_goodbyes_end_the_conversation(said):
    assert BYE.fullmatch(_norm(said)), said


@pytest.mark.parametrize("said", [
    "that's all the emails?", "is that all", "that's it for the agenda, now draft the email",
    "see you at the 3pm meeting", "bye the way, what's on my calendar", "goodbye email to the team",
    "end the meeting at 4", "close", "no", "stop the routine", "I'm done with the report, mark the task complete",
    "thanks", "thank you", "thanks for the summary", "later today remind me", "all good with the dock plan?",
])
def test_lookalikes_do_not_end_the_conversation(said):
    assert not BYE.fullmatch(_norm(said)), said


@pytest.mark.parametrize("said,thanks", [
    ("Thanks", True), ("thank you", True), ("Thank you so much", True), ("great, thanks Jarvis", True),
    ("Cheers", True), ("thanks for the summary", False), ("thanks, that's all", False), ("thanks bye", False),
])
def test_bare_thanks_is_acknowledged_not_a_goodbye(said, thanks):
    assert bool(THANKS.fullmatch(_norm(said))) is thanks, said
    if thanks:
        assert not BYE.fullmatch(_norm(said))


def test_dictation_checks_done_before_goodbye():
    """While dictating, 'that's it' / 'I'm done' finish the field; they must not end the whole conversation."""
    body = SRC[SRC.index("function dictation("):]
    assert body.index("D_DONE.test(t)") < body.index("BYE_RE.test(t)")


def test_router_can_end_the_conversation_in_any_language():
    assert "end_conversation" in voice.CATALOG and not voice.CATALOG["end_conversation"][0]   # no confirmation
    prompt = voice.SYSTEM.format(catalog=voice._catalog_text())
    assert "end_conversation" in prompt and "NOT a goodbye" in prompt
    out = voice.validate({"intent": "end_conversation", "args": {"x": 1}, "say": "Hasta luego, Alex."}, {}, "adi\u00f3s")
    assert out == {"intent": "end_conversation", "args": {}, "say": "Hasta luego, Alex.", "confirm": False}
    assert "end_conversation: (c) => sleep(c.say)" in SRC                                          # browser handles it


# ── barge-in: interrupting Jarvis while he is speaking ──

@pytest.mark.parametrize("said", [
    "stop", "Stop.", "stop talking", "Jarvis stop", "ok stop", "no, stop", "wait", "wait a second", "hold on",
    "hang on", "pause", "quiet", "be quiet", "shush", "shut up", "enough", "that's enough", "never mind",
    "stop please", "Jarvis",
])
def test_stop_words_cut_jarvis_off(said):
    t = _norm(said) or "jarvis"            # "Jarvis" alone is stripped by the wake-word clean-up; raw text is matched
    assert STOP.fullmatch(t) and STOP_LEAD.match(t) or said == "Jarvis", said


@pytest.mark.parametrize("said,rest", [
    ("stop, open triage", "open triage"), ("wait, what's on my calendar tomorrow", "what's on my calendar tomorrow"),
    ("hold on, draft a reply to Raj instead", "draft a reply to Raj instead"), ("ok stop. show my tasks", "show my tasks"),
])
def test_stop_then_new_instruction_runs_the_instruction(said, rest):
    t = said.lower()
    assert not STOP.fullmatch(t)                                   # not "just stop" ...
    assert STOP_LEAD.sub("", t, count=1).strip() == rest.lower()   # ... the new instruction is what gets handled


@pytest.mark.parametrize("said", ["stopwatch", "waiting list for the dock", "pauses in the transcript", "the quiet zone report"])
def test_words_that_merely_start_like_stop_words_do_not_cut_off(said):
    assert not STOP.fullmatch(said) and not STOP_LEAD.match(said), said


def _fn(name: str) -> str:
    start = SRC.index(name)
    return SRC[start:SRC.index("\n  }\n", start)]


def test_jarvis_listens_while_speaking_and_reports_interruptions():
    say = _fn("function say(text")
    assert "bargeIn(token, t)" in say and "interrupted: true" in say and "interrupted: false" in say
    # the old bug: reply() always re-started listening after an interrupted reply -> two recognisers at once
    assert "if (thenListen && !r.interrupted) listen();" in SRC
    assert "if (!greeted.interrupted) listen();" in SRC                       # opening "Yes?" can be talked over too
    assert "if (!r.interrupted) stop();" in SRC                                # "bye" ... "wait, one more thing" keeps going
    assert "if (!V.active || V.rec) return;" in _fn("function listen()")      # one recogniser at a time
    assert "endBarge()" in _fn("function listen()") and "endBarge()" in _fn("function stopListening()")


def test_barge_in_guards():
    barge = SRC[SRC.index("function bargeIn("):SRC.index("V.barge = b;")]
    assert "isEcho(t, spoken)" in barge                                       # Jarvis hearing himself is ignored
    assert "words(t).length >= 3" in barge                                    # background chatter: 3+ words needed
    assert "YES.test(t) || NO.test(t)" in barge and "V.pending" in barge      # "yes"/"cancel" over "Shall I go ahead?"
    assert "listen()" in barge[barge.index("rec.onend"):]                      # never leaves the associate hanging
    # progress lines can't be talked over: the work carries on underneath, a 2nd request would run alongside it
    assert 'say(`Running ${form.name}.`, { barge: false })' in SRC
    assert 'say("Working on it. This usually takes about half a minute.", { barge: false })' in SRC
