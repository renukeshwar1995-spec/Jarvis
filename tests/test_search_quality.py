"""Search quality: only cited sources are listed, weak one-word matches are dropped, work questions get practical
guidance (HR / policy stays strict), and the chat model is told when its own mailbox / sites can't help."""
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from services import knowledge  # noqa: E402

HOME_OFFICE = types.SimpleNamespace(user_id="u1", country="IN", city="Chennai", state="TN", work_location="Chennai, TN",
                                    job_title="Software Engineer III", department="Global Tech")
TRAILER_Q = "A trailer arrived 2 hours early, where should it go?"
TRAILER_PLAN = {"search": True, "planned": True, "about": "",
                "queries": ["early arriving trailer staging location distribution center dock planning",
                            "trailer arrives before appointment where to park at the DC", "early arriving"],
                "site_keywords": ["Supply Chain", "Distribution Center"]}

MEDIBUDDY = ({"id": "m1", "kind": "email", "name": "EXT: Report has been uploaded for you appointment with MediBuddy",
              "url": "https://outlook.office365.com/owa/?ItemID=m1", "modified": "2026-02-20", "where": "Outlook",
              "sender": "customercare@mbcare.in", "sender_address": "customercare@mbcare.in"},
             "Dear customer, your diagnostic report for the appointment at our centre is uploaded. Please arrive early "
             "for your next appointment. Location: Anna Nagar centre. Report available for 30 days.")
DC_SOP = ({"id": "f1", "kind": "file", "name": "DC 6094 Yard and Dock SOP.pdf",
           "url": "https://contoso.sharepoint.com/sites/DC6094/Shared%20Documents/yard-sop.pdf", "modified": "2026-05-02",
           "where": "SharePoint: DC 6094 Operations", "sender": "", "sender_address": ""},
          "Early trailers: a trailer arriving before its appointment checks in at the guard shack and is staged in the "
          "yard (rows Y1-Y4). The yard lead assigns a dock door only when the dock plan has an open door.")


def _ground(question, plan, reads):
    return knowledge.ground(None, HOME_OFFICE, question, plan)


@pytest.fixture
def reads(monkeypatch):
    """Fake the two search pipelines: whatever the test puts in box["mail"] / box["sp"] is what was 'found'."""
    box = {"mail": [], "sp": []}
    monkeypatch.setattr(knowledge, "_mail_pipeline", lambda *a: (box["mail"], []))
    monkeypatch.setattr(knowledge, "_sharepoint_pipeline", lambda *a: box["sp"])
    return box


# ── A: only cited sources are listed ───────────────────────────────────────────────────────────────────

def test_cited_sources_reads_every_citation_style():
    sources = [{"n": i} for i in (1, 2, 3, 4)]
    assert knowledge.cited_sources(sources, "Do X [S1] and Y [S3, S4].") == [{"n": 1}, {"n": 3}, {"n": 4}]
    assert knowledge.cited_sources(sources, "Both agree [S2][S3].") == [{"n": 2}, {"n": 3}]
    assert knowledge.cited_sources(sources, "General guidance, no sources.") == []


class FakeMemory:
    def __init__(self, *a):
        pass

    def history(self, *a):
        return []

    def add_message(self, *a):
        pass

    def touch_conversation(self, *a):
        pass

    def audit(self, *a, **k):
        pass


@pytest.fixture
def chat(monkeypatch):
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (HOME_OFFICE, {"connected": True}))
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "live"})
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")
    monkeypatch.setattr(jarvis.knowledge_base, "warm", lambda request: None)
    found = {"block": "\nCOMPANY INTERNAL SOURCES ...", "links": [], "sources": [
        {"n": 1, "kind": "email", "name": "EXT: Report uploaded", "url": "https://o/m1", "modified": "2026-02-20",
         "where": "Outlook", "sender": "customercare@mbcare.in"}]}
    monkeypatch.setattr(jarvis, "_knowledge_from_model", lambda *a: found)
    seen = []

    def answer(text):
        async def fake_stream(request, history, system):
            seen.append(system)
            if len(seen) == 1:
                yield '<search>{"queries": ["early trailer"]}</search>'
            else:
                yield text
        monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    return TestClient(jarvis.app), answer, seen


def _done(resp):
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")][-1]


def test_uncited_search_hit_is_never_listed(chat):
    client, answer, _ = chat
    answer("Stage it in the yard and ask the dock lead for a door.")
    done = _done(client.post("/api/chat", json={"message": TRAILER_Q}))
    assert done["footer"] == "" and done["links"] == [] and done["sources"] == []


def test_cited_source_is_still_listed(chat):
    client, answer, _ = chat
    answer("Stage it in the yard [S1].")
    done = _done(client.post("/api/chat", json={"message": TRAILER_Q}))
    assert "**Sources**" in done["footer"] and [s["n"] for s in done["sources"]] == [1]


# ── B: a source must really be about the question ──────────────────────────────────────────────────────

def _terms_for(question, plan):
    want = knowledge._terms(question) | {w for q in plan["queries"] for w in knowledge._terms(q)}
    topic = knowledge._topic_terms(want, knowledge.location_terms(knowledge.associate_scope(HOME_OFFICE)))
    terms = (topic - knowledge._WEAK) or topic
    return terms, terms & knowledge._terms(question)


def test_one_shared_word_from_an_outside_email_is_not_relevance():
    terms, asked = _terms_for(TRAILER_Q, TRAILER_PLAN)
    d, text = MEDIBUDDY
    assert not knowledge._relevant_enough(d, [text], terms, asked)


def test_a_real_dc_document_is_relevant_even_with_other_word_forms():
    terms, asked = _terms_for(TRAILER_Q, TRAILER_PLAN)
    d, text = DC_SOP
    assert knowledge._relevant_enough(d, [text], terms, asked)        # "arriving" matches "arrived"


def test_single_topic_word_questions_still_work():
    d = {"kind": "file", "name": "Gratuity policy India.pdf"}
    assert knowledge._relevant_enough(d, ["Gratuity is paid after five years."], {"gratuity"}, {"gratuity"})


def test_external_email_needs_a_word_from_the_question_itself():
    d = {"kind": "email", "name": "Dock planning webinar", "sender_address": "events@vendor.example"}
    text = ["Join our dock planning and staging webinar for distribution teams."]
    terms = {"trailer", "dock", "planning", "staging", "distribution"}
    assert not knowledge._relevant_enough(d, text, terms, {"trailer"})
    assert knowledge._relevant_enough({**d, "sender_address": "ops@contoso.com"}, text, terms, {"trailer"})


def test_trailer_question_drops_the_medical_email_and_gives_practical_guidance(reads):
    reads["mail"] = [MEDIBUDDY]
    out = _ground(TRAILER_Q, TRAILER_PLAN, reads)
    assert out["sources"] == [] and "MediBuddy" not in out["block"]
    assert "WORK QUESTION - NO COMPANY-SPECIFIC SOURCE FOUND" in out["block"]
    assert "practical guidance" in out["block"] and "do NOT invent company-specific" in out["block"]
    assert "Do NOT answer specifics" not in out["block"]                    # not the strict HR wording


def test_trailer_question_with_a_real_sop_cites_it_and_may_add_general_practice(reads):
    reads["mail"], reads["sp"] = [MEDIBUDDY], [DC_SOP]
    out = _ground(TRAILER_Q, TRAILER_PLAN, reads)
    assert [s["name"] for s in out["sources"]] == ["DC 6094 Yard and Dock SOP.pdf"]
    assert "HOW TO ANSWER (practical work question)" in out["block"] and "general good" in out["block"]
    assert "Use ONLY facts stated in the sources" not in out["block"]


# ── C: HR / policy stays strict ───────────────────────────────────────────────────────────────────────

def test_policy_questions_stay_strict(reads):
    plan = {"search": True, "queries": ["notice period policy India"], "site_keywords": ["HR"], "about": "", "planned": True}
    out = _ground("what's my notice period?", plan, reads)
    assert "COMPANY INTERNAL QUESTION - NOTHING FOUND" in out["block"] and "Do NOT answer specifics" in out["block"]


def test_non_english_policy_question_is_recognised_through_its_english_query(reads):
    plan = {"search": True, "queries": ["public holidays 2026 Mexico City", "días festivos 2026"], "site_keywords": [],
            "about": "", "planned": True}
    assert knowledge.is_policy_topic("¿Cuántos días festivos tengo?", plan)
    assert "NOTHING FOUND" in _ground("¿Cuántos días festivos tengo?", plan, reads)["block"]
    assert not knowledge.is_policy_topic(TRAILER_Q, TRAILER_PLAN)


def test_unavailable_is_strict_for_policy_and_practical_for_work():
    work = knowledge.unavailable(HOME_OFFICE, TRAILER_Q, "disconnected", {"search": True})["block"]
    assert "SITE-SPECIFIC SOURCES NOT CHECKED" in work and "practical guidance" in work
    policy = knowledge.unavailable(HOME_OFFICE, "how many leave days do I get?", "disconnected", {"search": True})["block"]
    assert "SOURCES UNAVAILABLE RIGHT NOW" in policy and "Do NOT state entitlements" in policy


# ── D: the model knows the search only sees this associate's own mail and sites ───────────────────────

def test_search_tool_explains_whose_access_it_uses():
    tool = jarvis.SEARCH_TOOL
    assert "THIS associate's access only" in tool and "work segment" in tool
    assert "Home Office associate asking what a DC does with an\n  early trailer" in tool    # the case that went wrong
    assert "their DC's dock or yard rules" in tool                                           # DC associates still search
    for still_searched in ("leave", "public holidays", "payroll", "announcements", "documented SOP"):
        assert still_searched in tool
