"""Extract actionable links from email HTML for the triage cards.

Approval systems (ServiceNow, Workday, Concur, ...) are not exposed through the
AI Launchpad integrations proxy, so Jarvis cannot approve on the associate's behalf.
Instead it surfaces the approve / review links already in the email as one-click
buttons that open the request in the source system under the associate's own SSO.
"""
from __future__ import annotations

import base64
import re
import string
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

MAX_LINKS = 6
MAX_HTML = 300_000  # don't parse giant newsletters beyond this

SYSTEMS = [  # (kind, label, host substrings)
    ("servicenow", "ServiceNow", ("service-now.com", "servicenow")),
    ("workday", "Workday", ("myworkday.com", "workday.com")),
    ("concur", "Concur", ("concursolutions.com", "concur.com")),
    ("teams", "Teams", ("teams.microsoft.com", "teams.live.com")),
    ("sharepoint", "SharePoint", ("sharepoint.com",)),
    ("github", "GitHub", ("github",)),
    ("jira", "Jira", ("jira",)),
    ("confluence", "Confluence", ("confluence",)),
]

_NOISE = re.compile(r"unsubscribe|opt[\s-]?out|privacy|preferences|terms of use|manage (?:your )?subscription|"
                    r"view (?:it )?in (?:your )?browser|update your profile|\bfacebook\b|\btwitter\b|\blinkedin\b|"
                    r"\binstagram\b|\byoutube\b|"
                    # Teams meeting-invite footer boilerplate
                    r"system reference|meeting options|need help\??$|find a local number|reset (?:dial-in )?pin|"
                    r"learn more about teams|join on (?:the )?web|join with a video conferencing device|"
                    r"video conferencing device|dial[\s-]?in|^\+?[\d\s().,#-]{7,}$|"
                    # Outlook / Office mobile-app promos and mail-client chrome
                    r"outlook for (?:ios|android|mac|windows)|get outlook|download (?:the )?(?:outlook|teams) app|"
                    r"report (?:a )?(?:phishing|suspicious)|\bsent from my\b", re.I)
_NOISE_URL = re.compile(r"aka\.ms/|go\.microsoft\.com/fwlink|teams\.microsoft\.com/meetingOptions|"
                        r"dialin\.teams\.microsoft\.com|/meetingOptions/|apps\.apple\.com|play\.google\.com|"
                        r"aka\.ms/JoinTeamsMeeting|\bunsubscribe\b|/privacy\b", re.I)
_APPROVE = re.compile(r"\bapprove\b", re.I)   # the verb only: "View the approval" is a review link, not an approve button
_REJECT = re.compile(r"\b(reject|deny|denied|decline)", re.I)
_REVIEW = re.compile(r"\b(review|approval|view (?:the )?(?:request|approval|ticket|record|details|task|item)|take action|"
                     r"respond|open (?:the )?(?:request|ticket|task|record)|complete|sign|submit|acknowledge|join)", re.I)
_ORDER = {"approve": 0, "reject": 1, "review": 2, None: 3}


class _Anchors(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []
        elif tag == "img" and self._href is not None:
            alt = dict(attrs).get("alt")
            if alt:
                self._text.append(alt)

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def _proofpoint_v3(url: str) -> str | None:
    """Decode a Proofpoint URL Defense v3 link.

    Format: https://urldefense.com/v3/__<url with * placeholders>__;<base64url of replaced chars>!!<sig>$
    Each '*' stands for the next replaced character; '**X' stands for a run of N characters, where N is
    the index of X in A-Z a-z 0-9 - _ plus 2. (Mirrors Proofpoint's published decoder.)
    """
    m = re.search(r"/v3/__(?P<url>.+?)__;(?P<enc>[^!]*)!", url)
    if not m:
        return None
    body, enc = m.group("url"), m.group("enc")
    try:
        chars = list(base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4)).decode("utf-8")) if enc else []
    except Exception:
        return None
    pos = 0

    def repl(tok: re.Match) -> str:
        nonlocal pos
        n = 1 if tok.group(0) == "*" else _PP_RUN.get(tok.group(0)[-1], 1)
        out = "".join(chars[pos:pos + n])
        pos += n
        return out

    decoded = re.sub(r"\*(\*.)?", repl, body)
    return decoded if pos <= len(chars) else None


_PP_RUN = {c: i + 2 for i, c in enumerate(string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_")}


def unwrap(url: str) -> str:
    """Undo Outlook SafeLinks / Proofpoint URL Defense wrappers."""
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if host.endswith("safelinks.protection.outlook.com"):
            inner = parse_qs(p.query).get("url")
            if inner:
                return inner[0]  # parse_qs already percent-decodes once; decoding again breaks nested ?uri= links
        if host == "urldefense.com" and "/v3/__" in p.path + ("?" + p.query if p.query else ""):
            return _proofpoint_v3(url) or url  # if decoding fails, keep the wrapped link (it still redirects correctly)
        if host == "urldefense.proofpoint.com":
            inner = parse_qs(p.query).get("u")
            if inner:
                return unquote(inner[0].replace("-", "%").replace("_", "/"))
    except Exception:
        pass
    return url


def _system(host: str) -> tuple[str, str]:
    host = host.lower()
    for kind, label, needles in SYSTEMS:
        if any(n in host for n in needles):
            return kind, label
    return "web", host.removeprefix("www.")


def _action(*texts: str) -> str | None:
    t = " ".join(x for x in texts if x)
    if _APPROVE.search(t) and _REJECT.search(t):
        return "review"  # "Approve/Reject the Request" opens the record where you choose, it isn't a one-click approve
    if _APPROVE.search(t):
        return "approve"
    if _REJECT.search(t):
        return "reject"
    if _REVIEW.search(t):
        return "review"
    return None


def extract_links(html: str | None) -> list[dict]:
    """Return up to MAX_LINKS {url, label, kind, system, action, mailto} dicts, most actionable first."""
    if not html:
        return []
    parser = _Anchors()
    try:
        parser.feed(html[:MAX_HTML])
    except Exception:
        return []
    seen, out = set(), []
    for raw, text in parser.links:
        if not raw:
            continue
        # HTMLParser already decoded entities (&amp; -> &) in attribute values. Do NOT unescape again:
        # a second pass turns "&notify=" into "¬ify=", "&para=" into "¶=", "&reg" into "®" and breaks the URL.
        url = unwrap(raw.strip())
        scheme = urlparse(url).scheme.lower()
        if scheme not in ("http", "https", "mailto"):
            continue  # drops javascript:, cid:, tel:, #anchors, data:
        if _NOISE.search(text) or _NOISE_URL.search(url) or _NOISE.search(url):
            continue
        if "teams.microsoft.com" in url.lower() and "meetup-join" not in url.lower() and _action(text) is None:
            continue  # Teams links that aren't the actual Join link are invite chrome
        key = url.split("#")[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        if scheme == "mailto":
            p = urlparse(url)
            to = unquote(p.path)
            subject = parse_qs(p.query).get("subject", [""])[0]
            kind, system = _system(to.split("@")[-1])
            action = _action(text, subject)
            if action is None:
                continue  # plain "email me" links are noise; keep only approve/reject-by-reply links
            label = text or f"{action.title()} by email"
            out.append({"url": url, "label": label[:70], "kind": kind, "system": system, "action": action, "mailto": True})
            continue
        host = urlparse(url).hostname or ""
        kind, system = _system(host)
        action = _action(text)
        label = text if text and not text.lower().startswith(("http://", "https://", "www.")) else ""
        if not label:
            path = urlparse(url).path.strip("/")
            label = system + (f" / {path[:30]}" if path else "")
        out.append({"url": url, "label": label[:70], "kind": kind, "system": system, "action": action, "mailto": False})
    out.sort(key=lambda l: (_ORDER[l["action"]], l["kind"] == "web"))
    return out[:MAX_LINKS]


def link_summary(links: list[dict]) -> list[str]:
    """Short text form for the LLM prompt, e.g. 'Approve (ServiceNow)'."""
    return [f"{(l['action'] or 'link').title()}: {l['label']} ({l['system']})" for l in links]
