"""Send a Teams chat message or an email to a colleague, as the associate, only after they approve it.

Flow (chat and voice are the same path):
  1. The chat model proposes ``send_teams_message`` / ``send_email`` with recipients exactly as the associate named
     them ("Priya", "Ravi Kumar", "ravi.kumar@contoso.com"). The model never has to know anyone's email address.
  2. ``prepare()`` looks each one up in the company directory (Microsoft 365). Exactly one match -> the approval card
     shows the real person (name, job title, office, email). Several matches -> no card; Jarvis lists the options and
     asks which one. No match -> no card; Jarvis says so. Nothing is ever sent at this step.
  3. The associate clicks Send (or says "yes" after hearing who it goes to AND what it says). ``send_*`` re-checks
     every recipient in the directory by id before sending, so the client can't redirect a message.

Only company directory users can be messaged or emailed directly. Anyone else (external addresses) -> draft_email.
Needs the MS Graph scopes User.ReadBasic.All (directory lookup), Chat.ReadWrite (Teams) and Mail.Send (email).
"""
from __future__ import annotations

import html
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, quote, urlsplit

from common.msgraph import MSGraphError
from services import cache, m365

log = logging.getLogger("jarvis.messaging")

SEND_TYPES = ("send_teams_message", "send_email")
TYPES = SEND_TYPES + ("draft_email",)            # draft_email: names are resolved too (emails are kept as given)

EMAIL_RE = re.compile(r"^[^@\s<>\"']+@[^@\s<>\"']+\.[a-z]{2,}$", re.I)
_FIELDS = "id,displayName,mail,userPrincipalName,jobTitle,officeLocation"
MAX_OPTIONS = 5
SEARCH_TOP = 25                                  # candidates fetched from the directory before ranking
CHAT_PAGES = 3                                   # Graph returns ~10 chats per page whatever $top says
MAX_TEAMS_CHARS = 4000
MAX_EMAIL_CHARS = 20000
MAX_RECIPIENTS = 10
SPOKEN_EMAIL_MAX = 500                           # longer email bodies are on screen, not read out in full
_KNOWN_TTL = 300


# ── people ─────────────────────────────────────────────────────────────────────────────────────────────

def _tidy(title: str) -> str:
    """Directory job titles are often ALL CAPS ('SOFTWARE ENGINEER III'): show and speak them normally, keeping roman
    numerals and short acronyms ('Software Engineer III', 'SR Manager, HR')."""
    title = (title or "").strip()
    if not title.isupper():
        return title
    return " ".join(w if re.fullmatch(r"[IVX]+|[A-Z]{2,3}[,.]?", w) else w.capitalize() for w in title.split())


def _person(u: dict) -> dict:
    # Teams chat members carry the person in userId; their own "id" is the chat-membership id, not the user
    return {"id": u.get("userId") or u.get("id") or "", "name": (u.get("displayName") or "").strip(),
            "email": (u.get("mail") or u.get("email") or u.get("userPrincipalName") or "").strip(),
            "title": _tidy(u.get("jobTitle") or ""), "office": (u.get("officeLocation") or "").strip()}


def _me_id(request, user_key: str) -> str:
    return cache.get_or_set(user_key, "graph_me_id", 3600,
                            lambda: (m365._get(request, "me", {"$select": "id"}) or {}).get("id", ""), keep=bool)


def _norm(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def _name_matches(query: str, person: dict) -> bool:
    """Every word they said starts a word of the person's name or email ("ravi k" -> "Ravi Kumar")."""
    words = _norm(person.get("name", "")) + _norm((person.get("email") or "").split("@")[0])
    q = _norm(query)
    return bool(q) and all(any(w.startswith(t) for w in words) for t in q)


def _exact(query: str, person: dict) -> bool:
    return _norm(query) == _norm(person.get("name", "")) or query.strip().lower() == person.get("email", "").lower()


def directory_user(request, key: str) -> dict | None:
    """One company directory user by id or email address; None if there's no such user.

    Email addresses are matched on mail OR sign-in name: in many directories they differ (Firstname.Lastname@example.com
    vs ab1234c@corp.contoso.com), and users/{key} only accepts the id or the sign-in name."""
    key = key.strip()
    if EMAIL_RE.match(key):
        k = key.replace("'", "''")
        data = m365._get(request, "users", {"$filter": f"mail eq '{k}' or userPrincipalName eq '{k}'",
                                            "$select": _FIELDS, "$top": "2"})
        found = [p for p in (_person(u) for u in data.get("value", [])) if p["id"]]
        return found[0] if len(found) == 1 else None
    try:
        u = m365._get(request, f"users/{quote(key, safe='')}", {"$select": _FIELDS})
    except MSGraphError as e:
        if e.status_code in (400, 404):
            return None
        raise
    p = _person(u)
    return p if p["id"] else None


def search_directory(request, query: str, top: int = SEARCH_TOP) -> list[dict]:
    q = re.sub(r"[\"\\:()]", " ", query).strip()
    if not q:
        return []
    data = m365._get(request, "users", {"$search": f'"displayName:{q}" OR "mail:{q}"', "$top": str(top),
                                        "$select": _FIELDS}, headers={"ConsistencyLevel": "eventual"})
    return [p for p in (_person(u) for u in data.get("value", [])) if p["id"] and p["email"]]


def _pages(request, path: str, params: dict, max_pages: int):
    """Yield items across @odata.nextLink pages (next links are full Graph URLs; the proxy wants path + params)."""
    for _ in range(max_pages):
        data = m365._get(request, path, params)
        yield from data.get("value", [])
        nxt = data.get("@odata.nextLink")
        if not nxt:
            return
        parts = urlsplit(nxt)
        path = parts.path.split("/v1.0/", 1)[-1]
        params = dict(parse_qsl(parts.query))


def known_contacts(request, user_key: str) -> list[dict]:
    """People the associate has a 1:1 Teams chat with, most recent first (preferred when a first name alone is
    ambiguous). Group chats are left out on purpose: big ones would make almost everyone a "known" contact."""
    def load():
        seen, out = set(), []
        try:
            chats = _pages(request, "me/chats", {"$top": "50", "$filter": "chatType eq 'oneOnOne'",
                                                 "$expand": "members,lastMessagePreview",
                                                 "$orderby": "lastMessagePreview/createdDateTime desc"}, CHAT_PAGES)
            for c in chats:
                if c.get("chatType", "oneOnOne") != "oneOnOne":
                    continue
                for m in c.get("members") or []:
                    p = _person(m)
                    if p["id"] and p["id"] not in seen:
                        seen.add(p["id"])
                        out.append(p)
        except Exception as e:                    # whatever was read so far still helps; never block a message
            log.info("known contacts failed: %s", e)
        return out
    return cache.get_or_set(user_key, "known_contacts", _KNOWN_TTL, load)


def _whole_words(query: str, person: dict) -> bool:
    words = set(_norm(person.get("name", "")))
    return all(t in words for t in _norm(query))


def rank(query: str, people: list[dict], known_ids: set[str]) -> list[dict]:
    """Most likely first: people you chat with 1:1, whole-word name matches ("Ravi" before "Ravinder"), personal
    accounts on the main company domain (first of ORG_DOMAINS) before shared store / secondary accounts, then the
    directory's own order."""
    primary = "@" + (os.environ.get("ORG_DOMAINS") or "").split(",")[0].strip().lower().lstrip("@")
    def key(ip):
        i, p = ip
        email = p.get("email", "").lower()
        return (p["id"] not in known_ids, not _whole_words(query, p), primary == "@" or not email.endswith(primary),
                "@stores." in email, i)
    return [p for _, p in sorted(enumerate(people), key=key)]


def resolve(request, query: str, user_key: str, me_id: str = "", exclude_me: bool = True,
            known: list[dict] | None = None) -> dict:
    """-> {"status": "ok", "person"} | {"status": "ambiguous", "options", "more"} | {"status": "none"}
    exclude_me: Teams can't chat with yourself; an email to yourself is fine."""
    query = (query or "").strip()
    if not query:
        return {"status": "none"}
    if EMAIL_RE.match(query):
        p = directory_user(request, query)
        return {"status": "ok", "person": p} if p else {"status": "none"}
    if known is None:
        known = known_contacts(request, user_key)
    known = [p for p in known if p["id"] != me_id and _name_matches(query, p)]
    exact_known = [p for p in known if _exact(query, p)]
    pick = exact_known if len(exact_known) == 1 else known if len(known) == 1 else []
    if pick:
        p = directory_user(request, pick[0]["id"])     # always the verified directory record, never the chat copy
        if p:
            return {"status": "ok", "person": p}
    found = [p for p in search_directory(request, query) if not (exclude_me and p["id"] == me_id)]
    exact = [p for p in found if _exact(query, p)]
    if len(exact) == 1:
        return {"status": "ok", "person": exact[0]}
    if len(found) == 1:
        return {"status": "ok", "person": found[0]}
    if not found:
        return {"status": "none"}
    ranked = rank(query, found, {p["id"] for p in known})
    return {"status": "ambiguous", "options": ranked[:MAX_OPTIONS], "more": len(found) > MAX_OPTIONS}


def describe(p: dict) -> str:
    extra = ", ".join(x for x in (p.get("title"), p.get("office")) if x)
    return f"{p['name']}" + (f" ({extra})" if extra else "")


# ── proposal -> approval card ─────────────────────────────────────────────────────────────────────────────

def _as_list(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    out = []
    for x in v or []:
        if isinstance(x, dict):                   # an already-resolved recipient (e.g. re-proposed)
            x = x.get("email") or x.get("name") or ""
        if isinstance(x, str) and x.strip():
            out.append(x.strip())
    return out


def _note(md: str, say: str | None = None) -> dict:
    return {"text": md, "say": say or re.sub(r"\*\*|`", "", md)}


def _clarify(query: str, res: dict) -> dict:
    if res["status"] == "none":
        if EMAIL_RE.match(query):
            return _note(f"I couldn't find **{query}** in the company directory. I can only message or email "
                         "colleagues in the directory directly; for anyone else, ask me for an Outlook draft instead.")
        return _note(f"I couldn't find anyone called **{query}** in the company directory. Could you give me their "
                     "full name or email address?")
    lines = "\n".join(f"- **{p['name']}**" + (f" - {', '.join(x for x in (p['title'], p['office']) if x)}" if p['title'] or p['office'] else "")
                      + f" ({p['email']})" for p in res["options"])
    more = "\n\nThere are more matches too; the full name or email address will narrow it down." if res.get("more") else ""
    spoken = "; ".join(describe(p) for p in res["options"][:3])
    return _note(f"I found several people matching **{query}**. Which one did you mean?\n\n{lines}{more}",
                 f"I found several people called {query}: {spoken}{' and others' if res.get('more') or len(res['options']) > 3 else ''}. "
                 "Which one did you mean?")


def _spoken_confirmation(t: str, p: dict) -> str:
    names = lambda people: " and ".join(describe(x) for x in people)  # noqa: E731
    if t == "send_teams_message":
        return f"Here's the Teams message to {names(p['to'])}: \"{p['message']}\". Shall I send it?"
    cc = f", copying {names(p['cc'])}" if p.get("cc") else ""
    body = p["body"]
    said = (f"It says: \"{body}\"." if len(body) <= SPOKEN_EMAIL_MAX
            else f"It's about {len(body.split())} words; the full text is on your screen.")
    return f"Here's the email to {names(p['to'])}{cc}, subject \"{p['subject']}\". {said} Shall I send it?"


def prepare(request, action: dict, user_key: str, connected: bool) -> tuple[dict | None, dict | None]:
    """Resolve the recipients of a message proposal. -> (action for the approval card, None) or (None, note)."""
    t = action.get("type")
    if t not in TYPES:
        return action, None
    p = dict(action.get("params") or {})
    to, cc = _as_list(p.get("to")), _as_list(p.get("cc"))
    if t == "draft_email":
        cc = []                                   # drafts have no cc (add people in Outlook before sending)
        if all(EMAIL_RE.match(x) for x in to):
            return action, None                   # unchanged: plain addresses (external ones allowed in drafts)
    if not connected:
        return None, _note("Connect your Microsoft account (Connect or Reconnect in the sidebar) so I can find "
                           f"{' and '.join(to) or 'them'} in the company directory and send it.")
    if not to:
        return None, _note("Who should I send it to?")
    if t == "send_teams_message":
        if len(to) > 1 or cc:
            return None, _note("I send Teams messages to one person at a time. Shall I send it to each of them "
                               "separately, or email them all together?")
        text = str(p.get("message") or "").strip()
        if not text:
            return None, _note("What would you like the message to say?")
        if len(text) > MAX_TEAMS_CHARS:
            return None, _note("That's too long for a Teams message. Shall I send it as an email instead?")
    elif t == "send_email":
        if not str(p.get("body") or "").strip():
            return None, _note("What would you like the email to say?")
        if len(str(p.get("body"))) > MAX_EMAIL_CHARS:
            return None, _note("That email is too long for me to send. Ask me for an Outlook draft instead.")
    if len(to) + len(cc) > MAX_RECIPIENTS:
        return None, _note(f"I can send to at most {MAX_RECIPIENTS} people at once. For bigger groups, ask me for "
                           "an Outlook draft and add a distribution list there.")
    # your own id and your 1:1 chat contacts are independent lookups (~1-2 s each): fetch them side by side
    names_only = any(not EMAIL_RE.match(q) for q in to + cc)
    with ThreadPoolExecutor(2) as pool:
        f_me = pool.submit(_me_id, request, user_key)
        f_known = pool.submit(known_contacts, request, user_key) if names_only else None
        me_id, known = f_me.result(), (f_known.result() if f_known else [])
    resolved: dict[str, list[dict]] = {"to": [], "cc": []}
    for field, names in (("to", to), ("cc", cc)):
        for q in names:
            if t == "draft_email" and EMAIL_RE.match(q):
                resolved[field].append({"name": q, "email": q, "id": "", "title": "", "office": ""})
                continue
            res = resolve(request, q, user_key, me_id, exclude_me=t == "send_teams_message", known=known)
            if res["status"] != "ok":
                return None, _clarify(q, res)
            if t == "send_teams_message" and res["person"]["id"] == me_id:
                return None, _note("That's you. Who should the Teams message go to?")
            resolved[field].append(res["person"])
    if t == "draft_email":                        # the draft keeps its simple shape: a list of addresses
        p["to"] = [x["email"] for x in resolved["to"]]
        return {**action, "params": p}, None
    p["to"], p["cc"] = resolved["to"], resolved["cc"]
    if t == "send_teams_message":
        p["message"] = str(p.get("message")).strip()
        p.pop("cc", None)
    else:
        p["subject"] = str(p.get("subject") or "").strip()[:250] or "(no subject)"
        p["body"] = str(p.get("body")).strip()
    return {**action, "params": p, "say": _spoken_confirmation(t, p)}, None


# ── sending (only from /api/actions/execute, after the associate approved the card) ─────────────────────────

def _verified(request, people) -> list[dict]:
    """Re-check every recipient in the directory by id: the card's data comes back from the browser."""
    out = []
    for x in people or []:
        key = (x.get("id") or x.get("email") or "") if isinstance(x, dict) else str(x)
        p = directory_user(request, key) if key else None
        if not p:
            raise ValueError("I couldn't confirm one of the recipients in the company directory, so nothing was sent.")
        out.append(p)
    return out


def _member(user_id: str) -> dict:
    return {"@odata.type": "#microsoft.graph.aadUserConversationMember", "roles": ["owner"],
            "user@odata.bind": f"https://graph.microsoft.com/v1.0/users('{user_id}')"}


def send_teams(request, params: dict) -> dict:
    text = str(params.get("message") or "").strip()
    if not text or len(text) > MAX_TEAMS_CHARS:
        raise ValueError("The message is empty or too long, so nothing was sent.")
    to = _verified(request, params.get("to"))
    if len(to) != 1:
        raise ValueError("A Teams message goes to exactly one person, so nothing was sent.")
    me_id = (m365._get(request, "me", {"$select": "id"}) or {}).get("id", "")
    if to[0]["id"] == me_id:
        raise ValueError("That's you, so nothing was sent.")
    # Graph returns the existing 1:1 chat if there already is one, so this never creates duplicates
    chat = m365._post(request, "chats", {"chatType": "oneOnOne", "members": [_member(me_id), _member(to[0]["id"])]})
    content = html.escape(text).replace("\n", "<br>")
    msg = m365._post(request, f"chats/{quote(chat['id'], safe='')}/messages",
                     {"body": {"contentType": "html", "content": content}})
    return {"to": [to[0]["email"]], "link": chat.get("webUrl"), "message_id": msg.get("id"), "person": to[0]}


def send_email(request, params: dict) -> dict:
    body = str(params.get("body") or "").strip()
    if not body or len(body) > MAX_EMAIL_CHARS:
        raise ValueError("The email is empty or too long, so nothing was sent.")
    to, cc = _verified(request, params.get("to")), _verified(request, params.get("cc"))
    if not to or len(to) + len(cc) > MAX_RECIPIENTS:
        raise ValueError("The recipients aren't valid, so nothing was sent.")
    addr = lambda people: [{"emailAddress": {"address": p["email"], "name": p["name"]}} for p in people]  # noqa: E731
    m365._post(request, "me/sendMail", {"message": {
        "subject": str(params.get("subject") or "").strip()[:250] or "(no subject)",
        "body": {"contentType": "Text", "content": body},
        "toRecipients": addr(to), **({"ccRecipients": addr(cc)} if cc else {})}, "saveToSentItems": True})
    return {"to": [p["email"] for p in to], "cc": [p["email"] for p in cc]}
