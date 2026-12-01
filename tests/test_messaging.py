"""Send a Teams message / email to a colleague: directory lookup, approval card, spoken confirmation, and sending.
Microsoft 365 is faked: nothing here can reach a real person."""
import json
import os
import types

os.environ.setdefault("LLM_CHAT_FAMILY", "openai-latest")
os.environ.setdefault("ENVIRONMENT", "prod")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app as jarvis  # noqa: E402
from common.msgraph import MSGraphError  # noqa: E402
from services import cache, messaging  # noqa: E402

ME = {"id": "me-1", "displayName": "Alex Morgan", "mail": "Alex.Morgan@contoso.com",
      "userPrincipalName": "am0001x@corp.contoso.com", "jobTitle": "SOFTWARE ENGINEER III"}
PEOPLE = [
    {"id": "u-priya", "displayName": "Priya Sharma", "mail": "priya.sharma@contoso.com", "jobTitle": "Senior Engineer",
     "officeLocation": "Seattle"},
    {"id": "u-ravi1", "displayName": "Ravi Kumar", "mail": "ravi.kumar@contoso.com", "jobTitle": "Product Manager",
     "officeLocation": "Bangalore"},
    {"id": "u-ravi2", "displayName": "Ravi Kumar Reddy", "mail": "ravi.reddy@contoso.com", "jobTitle": "Data Analyst",
     "officeLocation": "Chennai"},
    {"id": "u-ravi3", "displayName": "Ravi Shankar", "mail": "ravi.shankar@contoso.com", "jobTitle": "Engineer",
     "officeLocation": "Chennai"},
    ME,
]


class FakeGraph:
    def __init__(self, chats_with=()):
        self.calls, self.posts = [], []
        self.chats_with = list(chats_with)
        self.page2_chats_with = []                        # 1:1 contacts that only appear on the 2nd page

    def get(self, request, path, params=None, headers=None):
        self.calls.append(path)
        if path == "me":
            return dict(ME)
        if path == "me/chats":
            # real chat members: "id" is the chat-MEMBERSHIP id; the person is in "userId"
            member = lambda p: {"id": f"MCMjMembership-{p['id']}", "userId": p["id"], "displayName": p["displayName"],  # noqa: E731
                                "email": p["mail"]}
            if params.get("$skiptoken") == "page2":         # the next link's query, passed back as params
                return {"value": [{"id": "c2", "chatType": "oneOnOne", "members": [member(ME)] +
                                   [member(p) for p in PEOPLE if p["id"] in self.page2_chats_with]}]}
            assert params["$filter"] == "chatType eq 'oneOnOne'"
            return {"value": [{"id": "c1", "chatType": "oneOnOne", "members": [member(ME)] +
                               [member(p) for p in PEOPLE if p["id"] in self.chats_with]},
                              {"id": "g1", "chatType": "group", "members": [member(p) for p in PEOPLE]}],   # never "known"
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/me/chats?$skiptoken=page2"}
        if path == "users" and "$filter" in params:          # exact address: mail OR sign-in name
            addr = params["$filter"].split("mail eq '")[1].split("'")[0].lower()
            return {"value": [p for p in PEOPLE if addr in (p["mail"].lower(), p.get("userPrincipalName", "").lower())]}
        if path == "users":
            assert headers == {"ConsistencyLevel": "eventual"}
            q = params["$search"].split('"displayName:')[1].split('"')[0].lower()
            return {"value": [p for p in PEOPLE if all(any(w.startswith(t) for w in (p["displayName"] + " " + p["mail"]).lower().replace(".", " ").split()) for t in q.split())]}
        if path.startswith("users/"):
            key = path.split("/", 1)[1].lower()
            assert "@" not in key, "addresses must be looked up with $filter (mail differs from the sign-in name)"
            hit = next((p for p in PEOPLE if key == p["id"].lower()), None)
            if not hit:
                raise MSGraphError(404, "Request_ResourceNotFound")
            return dict(hit)
        raise AssertionError(f"unexpected GET {path}")

    def post(self, request, path, body):
        self.posts.append((path, body))
        if path == "chats":
            return {"id": "19:chat-id", "webUrl": "https://teams.microsoft.com/l/chat/19:chat-id"}
        if path.startswith("chats/"):
            return {"id": "msg-1"}
        if path == "me/sendMail":
            return {}
        raise AssertionError(f"unexpected POST {path}")


@pytest.fixture
def graph(monkeypatch):
    g = FakeGraph()
    monkeypatch.setattr(messaging.m365, "_get", g.get)
    monkeypatch.setattr(messaging.m365, "_post", g.post)
    cache.invalidate("u1")
    return g


def teams(to, message="The deck is ready for review."):
    return {"type": "send_teams_message", "title": "Message", "params": {"to": to, "message": message}}


# ── finding the person ──────────────────────────────────────────────────────────────────────────────────

def test_exact_email_is_looked_up_directly(graph):
    r = messaging.resolve(None, "priya.sharma@contoso.com", "u1")
    assert r["status"] == "ok" and r["person"]["name"] == "Priya Sharma"


def test_email_and_sign_in_name_both_find_the_person(graph):
    for addr in ("Alex.Morgan@contoso.com", "am0001x@corp.contoso.com"):
        p = messaging.directory_user(None, addr)
        assert p["id"] == "me-1" and p["title"] == "Software Engineer III"           # ALL CAPS title tidied


@pytest.mark.parametrize("raw, tidy", [("SOFTWARE ENGINEER III", "Software Engineer III"),
                                       ("SR MANAGER, HR", "SR Manager, HR"), ("Senior Engineer", "Senior Engineer"),
                                       ("", "")])
def test_job_titles_are_tidied(raw, tidy):
    assert messaging._tidy(raw) == tidy


def test_group_chat_members_are_not_known_contacts(graph):
    assert [p["id"] for p in messaging.known_contacts(None, "u1")] == ["me-1"]


def test_known_contacts_follow_the_next_page(graph):
    graph.page2_chats_with = ["u-ravi2"]                  # Graph pages ~10 chats at a time
    assert [p["id"] for p in messaging.known_contacts(None, "u1")] == ["me-1", "u-ravi2"]
    assert messaging.resolve(None, "Ravi", "u1", "me-1")["person"]["id"] == "u-ravi2"


def test_you_can_email_yourself_by_name_but_not_teams_yourself(graph):
    r = messaging.resolve(None, "Alex Morgan", "u1", "me-1", exclude_me=False)
    assert r["status"] == "ok" and r["person"]["id"] == "me-1"
    action, note = messaging.prepare(None, {"type": "send_email", "params": {"to": ["Alex Morgan"],
                                                                          "subject": "Test", "body": "Hello"}}, "u1", True)
    assert note is None and action["params"]["to"][0]["email"] == "Alex.Morgan@contoso.com"
    assert messaging.resolve(None, "Alex Morgan", "u1", "me-1")["status"] == "none"     # Teams default


def test_ranking_puts_the_likeliest_person_first():
    people = [messaging._person(u) for u in [
        {"id": "store", "displayName": "Ravi Teja - rt.s0123", "mail": "rt.s0123@stores.us.contoso.com"},
        {"id": "prefix", "displayName": "Ravinder Phalora", "mail": "ravinder.phalora@contoso.com"},
        {"id": "whole", "displayName": "Chandan Ravi", "mail": "chandan.ravi@contoso.com"},
        {"id": "known", "displayName": "Ravikumar M", "mail": "ravikumar.m@contoso.com"}]]
    assert [p["id"] for p in messaging.rank("Ravi", people, {"known"})] == ["known", "whole", "store", "prefix"]


def test_unknown_or_external_email_is_not_found(graph):
    assert messaging.resolve(None, "someone@gmail.com", "u1") == {"status": "none"}


def test_unique_name_in_the_directory(graph):
    r = messaging.resolve(None, "Priya", "u1")
    assert r["status"] == "ok" and r["person"]["email"] == "priya.sharma@contoso.com"
    assert r["person"]["title"] == "Senior Engineer" and r["person"]["office"] == "Seattle"


def test_exact_full_name_wins_over_longer_names(graph):
    r = messaging.resolve(None, "Ravi Kumar", "u1")       # "Ravi Kumar Reddy" also matches the words
    assert r["status"] == "ok" and r["person"]["id"] == "u-ravi1"


def test_several_matches_are_ambiguous_and_listed(graph):
    r = messaging.resolve(None, "Ravi", "u1")
    assert r["status"] == "ambiguous" and {p["id"] for p in r["options"]} == {"u-ravi1", "u-ravi2", "u-ravi3"}


def test_someone_you_already_chat_with_is_picked_for_a_first_name(graph):
    graph.chats_with = ["u-ravi3"]
    r = messaging.resolve(None, "Ravi", "u1")
    assert r["status"] == "ok" and r["person"]["id"] == "u-ravi3" and "users" not in graph.calls
    assert r["person"]["title"] == "Engineer"            # the verified directory record, not the chat-member copy
    messaging.send_teams(None, {"to": [r["person"]], "message": "hi"})            # ...so sending to it works
    assert graph.posts[0][1]["members"][1]["user@odata.bind"].endswith("users('u-ravi3')")


def test_a_chat_contact_missing_from_the_directory_is_never_used_unverified(graph, monkeypatch):
    graph.chats_with = ["u-ravi3"]
    real = messaging.directory_user
    monkeypatch.setattr(messaging, "directory_user", lambda request, key: None if key == "u-ravi3" else real(request, key))
    r = messaging.resolve(None, "Ravi", "u1")
    assert r["status"] == "ambiguous"                    # falls through to the directory search instead


def test_nobody_found(graph):
    assert messaging.resolve(None, "Zebedee", "u1") == {"status": "none"}


def test_more_than_five_matches_are_capped(graph, monkeypatch):
    many = [{"id": f"u{i}", "displayName": f"Anil Test{i}", "mail": f"anil{i}@contoso.com"} for i in range(8)]
    monkeypatch.setattr(messaging, "search_directory", lambda request, q, top=10: [messaging._person(u) for u in many])
    r = messaging.resolve(None, "Anil", "u1")
    assert r["status"] == "ambiguous" and len(r["options"]) == 5 and r["more"] is True


# ── proposal -> card (or a question) ────────────────────────────────────────────────────────────────────

def test_teams_card_shows_the_real_person_and_voice_reads_who_and_what(graph):
    action, note = messaging.prepare(None, teams("Priya"), "u1", True)
    assert note is None
    person = action["params"]["to"][0]
    assert (person["id"], person["email"]) == ("u-priya", "priya.sharma@contoso.com")
    assert "Priya Sharma (Senior Engineer, Seattle)" in action["say"]
    assert "The deck is ready for review." in action["say"] and action["say"].endswith("Shall I send it?")
    assert graph.posts == []                                              # nothing sent while preparing


def test_ambiguous_name_gives_no_card_but_a_question_with_the_options(graph):
    action, note = messaging.prepare(None, teams("Ravi"), "u1", True)
    assert action is None
    assert "ravi.kumar@contoso.com" in note["text"] and "ravi.shankar@contoso.com" in note["text"]   # shown (and kept in history)
    assert "@" not in note["say"] and note["say"].endswith("Which one did you mean?")                # spoken: no addresses


def test_not_found_and_external_explain_what_to_do(graph):
    _, note = messaging.prepare(None, teams("Zebedee"), "u1", True)
    assert "full name or email" in note["text"]
    _, note = messaging.prepare(None, {"type": "send_email", "params": {"to": ["bob@gmail.com"], "subject": "Hi",
                                                                        "body": "Hello"}}, "u1", True)
    assert "only message or email colleagues in the directory" in note["text"] and "draft" in note["text"]


@pytest.mark.parametrize("action, expected", [
    (teams(["Priya", "Ravi Kumar"]), "one person at a time"),
    (teams("Priya", message="  "), "What would you like the message to say?"),
    (teams("Priya", message="x" * 4001), "too long for a Teams message"),
    (teams(""), "Who should I send it to?"),
    (teams("Alex Morgan"), "full name or email"),            # yourself never matches (excluded from search)
])
def test_problems_are_asked_about_never_sent(graph, action, expected):
    out, note = messaging.prepare(None, action, "u1", True)
    assert out is None and expected in note["text"] and graph.posts == []


def test_needs_microsoft_365_connected(graph):
    out, note = messaging.prepare(None, teams("Priya"), "u1", False)
    assert out is None and "Connect your Microsoft account" in note["text"] and graph.calls == []


def test_email_card_resolves_to_and_cc_and_reads_short_bodies(graph):
    action, note = messaging.prepare(None, {"type": "send_email", "title": "Email", "params": {
        "to": ["Priya"], "cc": ["ravi.reddy@contoso.com"], "subject": "Deck", "body": "Hi Priya, the deck is ready."}},
        "u1", True)
    assert note is None
    assert [p["id"] for p in action["params"]["to"]] == ["u-priya"] and [p["id"] for p in action["params"]["cc"]] == ["u-ravi2"]
    assert 'subject "Deck"' in action["say"] and "the deck is ready" in action["say"] and "copying Ravi Kumar Reddy" in action["say"]


def test_long_email_body_is_not_read_out(graph):
    action, _ = messaging.prepare(None, {"type": "send_email", "params": {"to": "Priya", "subject": "Plan",
                                                                         "body": "word " * 300}}, "u1", True)
    assert "about 300 words; the full text is on your screen" in action["say"]


def test_draft_email_with_addresses_is_untouched_and_names_become_addresses(graph):
    plain = {"type": "draft_email", "params": {"to": ["bob@gmail.com"], "subject": "s", "body": "b"}}
    assert messaging.prepare(None, plain, "u1", True) == (plain, None) and graph.calls == []
    named, _ = messaging.prepare(None, {"type": "draft_email", "params": {"to": ["Priya", "bob@gmail.com"],
                                                                          "subject": "s", "body": "b"}}, "u1", True)
    assert named["params"]["to"] == ["priya.sharma@contoso.com", "bob@gmail.com"] and "say" not in named


def test_other_actions_pass_through(graph):
    a = {"type": "add_task", "params": {"title": "x"}}
    assert messaging.prepare(None, a, "u1", True) == (a, None) and graph.calls == []


# ── sending ─────────────────────────────────────────────────────────────────────────────────────────────

def test_send_teams_creates_or_reuses_the_1to1_chat_and_posts_safe_html(graph):
    res = messaging.send_teams(None, {"to": [{"id": "u-priya", "email": "spoofed@evil.com"}],
                                      "message": "Ready <b>now</b>\nThanks"})
    (p1, chat), (p2, msg) = graph.posts
    assert p1 == "chats" and chat["chatType"] == "oneOnOne"
    assert [m["user@odata.bind"] for m in chat["members"]] == [
        "https://graph.microsoft.com/v1.0/users('me-1')", "https://graph.microsoft.com/v1.0/users('u-priya')"]
    assert p2 == "chats/19%3Achat-id/messages"
    assert msg["body"] == {"contentType": "html", "content": "Ready &lt;b&gt;now&lt;/b&gt;<br>Thanks"}
    assert res["to"] == ["priya.sharma@contoso.com"] and res["link"].startswith("https://teams.microsoft.com/")  # real address, re-checked


@pytest.mark.parametrize("params, error", [
    ({"to": [{"id": "u-nobody"}], "message": "hi"}, "couldn't confirm one of the recipients"),
    ({"to": [{"id": "me-1"}], "message": "hi"}, "That's you"),
    ({"to": [{"id": "u-priya"}, {"id": "u-ravi1"}], "message": "hi"}, "exactly one person"),
    ({"to": [{"id": "u-priya"}], "message": ""}, "empty or too long"),
])
def test_send_teams_refuses_and_sends_nothing(graph, params, error):
    with pytest.raises(ValueError, match=error):
        messaging.send_teams(None, params)
    assert graph.posts == []


def test_send_email_uses_directory_addresses_and_saves_to_sent_items(graph):
    res = messaging.send_email(None, {"to": [{"id": "u-priya"}], "cc": [{"id": "u-ravi1"}], "subject": "Deck",
                                      "body": "Hi Priya"})
    (path, body), = graph.posts
    assert path == "me/sendMail" and body["saveToSentItems"] is True
    assert body["message"]["toRecipients"] == [{"emailAddress": {"address": "priya.sharma@contoso.com", "name": "Priya Sharma"}}]
    assert body["message"]["ccRecipients"][0]["emailAddress"]["address"] == "ravi.kumar@contoso.com"
    assert body["message"]["body"] == {"contentType": "Text", "content": "Hi Priya"}
    assert res == {"to": ["priya.sharma@contoso.com"], "cc": ["ravi.kumar@contoso.com"]}


def test_send_email_to_someone_outside_the_directory_sends_nothing(graph):
    with pytest.raises(ValueError):
        messaging.send_email(None, {"to": [{"email": "bob@gmail.com"}], "subject": "x", "body": "y"})
    assert graph.posts == []


# ── through the app: chat proposal and approval ─────────────────────────────────────────────────────────

class FakeMemory:
    audits: list = []

    def __init__(self, *a):
        pass

    def history(self, *a):
        return []

    def add_message(self, *a):
        pass

    def touch_conversation(self, *a):
        pass

    def audit(self, intent, target="", approved=False, detail=None):
        FakeMemory.audits.append((intent, target, detail))


@pytest.fixture
def client(monkeypatch, graph):
    profile = types.SimpleNamespace(user_id="u1", country="IN", city="Chennai", state="TN")
    state = {"connected": True}
    monkeypatch.setattr(jarvis, "_profile_and_ms", lambda request, fresh=False: (profile, {"connected": state["connected"]}))
    monkeypatch.setattr(jarvis, "Memory", FakeMemory)
    monkeypatch.setattr(jarvis, "_gather_context", lambda *a, **k: {"source": "microsoft365", "data": {}})
    monkeypatch.setattr(jarvis, "_knowledge", lambda *a: None)
    monkeypatch.setattr(jarvis.agent, "system_prompt", lambda *a, **k: "SYSTEM")
    FakeMemory.audits = []
    c = TestClient(jarvis.app)
    c.state = state
    return c


def _chat(client, monkeypatch, reply):
    async def fake_stream(request, history, system):
        yield reply
    monkeypatch.setattr(jarvis.llm, "stream", fake_stream)
    resp = client.post("/api/chat", json={"message": "message priya", "voice": True})
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")][-1]


def test_chat_turns_a_name_into_a_verified_card_with_a_spoken_confirmation(client, monkeypatch, graph):
    done = _chat(client, monkeypatch, 'Ready for your approval.<action>{"type": "send_teams_message", "title": "Message Priya", '
                                      '"params": {"to": "Priya", "message": "The deck is ready."}}</action>')
    assert done["action"]["params"]["to"][0]["email"] == "priya.sharma@contoso.com" and "say" not in done["action"]
    assert done["say"].startswith("Here's the Teams message to Priya Sharma") and graph.posts == []


def test_chat_asks_which_person_when_several_match(client, monkeypatch):
    done = _chat(client, monkeypatch, 'Sure.<action>{"type": "send_teams_message", "title": "Message Ravi", '
                                      '"params": {"to": "Ravi", "message": "Call me?"}}</action>')
    assert done["action"] is None and "Which one did you mean?" in done["text"] and "ravi.reddy@contoso.com" in done["text"]
    assert done["say"].startswith("I found several people called Ravi")


def test_lookup_failure_never_breaks_the_chat(client, monkeypatch):
    monkeypatch.setattr(messaging, "prepare", lambda *a: (_ for _ in ()).throw(RuntimeError("proxy down")))
    done = _chat(client, monkeypatch, 'Ok.<action>{"type": "send_teams_message", "params": {"to": "Priya", "message": "hi"}}</action>')
    assert done["action"] is None and "couldn't look that person up" in done["text"]


def test_approving_sends_and_audits_who_it_went_to(client, graph):
    r = client.post("/api/actions/execute", json={"type": "send_teams_message", "title": "Message Priya",
                                                  "params": {"to": [{"id": "u-priya"}], "message": "The deck is ready."}})
    assert r.status_code == 200 and r.json()["message"] == "Sent to Priya Sharma in Teams."
    assert r.json()["result"]["link"].startswith("https://teams.microsoft.com/") and "person" not in r.json()["result"]
    assert ("action_executed", "send_teams_message",
            {"title": "Message Priya", "to": ["priya.sharma@contoso.com"]}) in FakeMemory.audits
    r = client.post("/api/actions/execute", json={"type": "send_email", "title": "Email", "params": {
        "to": [{"id": "u-priya"}], "subject": "Deck", "body": "Hi"}})
    assert r.json()["message"] == "Email sent to priya.sharma@contoso.com. A copy is in your Sent Items."


def test_refused_send_is_a_clear_400_and_nothing_goes_out(client, graph):
    r = client.post("/api/actions/execute", json={"type": "send_teams_message", "params": {"to": [{"id": "u-nobody"}],
                                                                                          "message": "hi"}})
    assert r.status_code == 400 and "nothing was sent" in r.json()["message"] and graph.posts == []


def test_graph_failure_says_nothing_was_sent(client, graph, monkeypatch):
    monkeypatch.setattr(messaging.m365, "_post", lambda *a: (_ for _ in ()).throw(MSGraphError(502, "upstream")))
    r = client.post("/api/actions/execute", json={"type": "send_email", "params": {"to": [{"id": "u-priya"}],
                                                                                  "subject": "x", "body": "y"}})
    assert r.status_code == 502 and "nothing was sent" in r.json()["message"]


def test_sending_needs_microsoft_365(client, graph):
    client.state["connected"] = False
    r = client.post("/api/actions/execute", json={"type": "send_teams_message", "params": {"to": [{"id": "u-priya"}],
                                                                                          "message": "hi"}})
    assert r.status_code == 409 and r.json()["needs_microsoft"] is True and graph.posts == []


def test_voice_routes_message_requests_to_chat():
    from services import voice
    cmd = voice.validate({"intent": "chat", "args": {"message": "send a Teams message to Priya saying hi"}}, {}, "x")
    assert cmd["intent"] == "chat" and cmd["confirm"] is False and "Priya" in cmd["args"]["message"]
