"""Email triage workflow (blueprint §5.5).

Scans unread mail, groups emails that share a subject (replies, forwards, repeated notifications) into one card,
classifies each card URGENT / ACTION / FYI, and writes a collective summary plus one suggested action per card.
Every outbound step (draft reply, mark read) requires the associate's explicit click (§5.6 read-only by default).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re

from services import llm
from services.links import extract_links, link_summary

log = logging.getLogger("jarvis.triage")

# Small batches, run in parallel: each reply stays far below its token budget, a slow or failed batch only costs
# its own cards, and the whole triage is faster than one big call. ~300 visible tokens per card is ample for
# priority + summary + action + task; grouped cards get a little more for their longer collective summary
# (llm.budget() adds reasoning headroom on top).
# Cards are spread evenly over up to MAX_PARALLEL requests (at least MIN_BATCH_SIZE cards each), so a set always runs
# in one parallel round and one slow request can't hold the rest hostage.
# Tuned on a live inbox (Oct 2026, gpt-6-sol):
#   100 single emails: 10 per request x 10 in flight averaged 7.6s, vs 8.7s for 8x13, 9.5s for 12x9, 10.2s for 15x7.
#   55 emails grouped into 26 cards: 5 cards per request (6 requests) 7.5s median, 4 -> 7.5s, 3 -> 8.2s,
#   10 (3 requests) 9.0s - and up to 34s on the server when one of those 3 big requests straggled.
# The cap also stops a bigger email limit from flooding the proxy (429s).
MAX_EMAILS = int(os.environ.get("JARVIS_TRIAGE_MAX_EMAILS", "100"))   # emails per triage set (env: local testing)
MIN_BATCH_SIZE = 5               # cards per AI request, at least
MAX_PARALLEL = 10
TOKENS_PER_CARD = 300
TOKENS_PER_EXTRA_EMAIL = 60      # longer collective summary for grouped cards
SHOWN_PER_THREAD = 8             # newest emails of a group whose text the AI reads; older ones are counted
MAX_LINKS = 8

_SYSTEM = (
    "You are Jarvis, an associate's executive assistant. Triage the associate's unread emails. "
    "Emails that share a subject are grouped into one conversation; judge each conversation as a whole. "
    "Priority rules: URGENT = from their manager/leadership, escalations, 'action required', same-day deadlines. "
    "ACTION = reviews, approvals, PRs, deadlines this week, direct asks. FYI = newsletters, broadcasts, invites with no ask."
)

# Reply/forward markers (English plus common Outlook locales) and external-sender tags (e.g. "EXT:"), repeated:
# "RE: FW: [EXTERNAL] x", "EXT: RE: x"
_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|wg|sv|antw|tr|ext)\s*(?:\[\d+\])?\s*:\s*|\[(?:external|ext)\]\s*)+", re.I)
_RANK = {"URGENT": 0, "ACTION": 1, "FYI": 2}


def thread_key(subject: str | None) -> str:
    """Grouping key: the subject without RE:/FW:/[EXTERNAL] prefixes, case and spacing insensitive."""
    return " ".join(_PREFIX.sub("", subject or "").split()).lower() or "(no subject)"


def group_threads(messages: list[dict]) -> list[list[dict]]:
    """Emails sharing a subject, newest group first; each group keeps the inbox order (newest email first)."""
    groups: dict[str, list[dict]] = {}
    for m in messages:
        groups.setdefault(thread_key(m.get("subject")), []).append(m)
    return list(groups.values())


def _heuristic(subject: str, is_leadership: bool) -> dict:
    s = (subject or "").lower()
    if is_leadership or any(k in s for k in ["urgent", "escalation", "action required"]):
        return {"priority": "URGENT", "action": "Draft immediate response & flag calendar"}
    if any(k in s for k in ["review", "approval", "approve", "pr ", "deadline"]):
        return {"priority": "ACTION", "action": "Draft acknowledgement and add to task list"}
    return {"priority": "FYI", "action": "Mark as read or archive"}


def _thread_heuristic(thread: list[dict], mgr: str) -> dict:
    """The most pressing verdict across the group (any email from the manager makes it urgent)."""
    verdicts = [_heuristic(m["subject"], bool(mgr) and mgr in m.get("from", "").lower()) for m in thread]
    return min(verdicts, key=lambda v: _RANK[v["priority"]])


def add_links(messages: list[dict]) -> None:
    """Extract action links from each email's HTML body (drops the HTML). Safe to call twice."""
    for m in messages:
        if "links" not in m:
            m["links"] = extract_links(m.pop("html", None))


def _thread_links(thread: list[dict]) -> list[dict]:
    seen, out = set(), []
    for m in thread:                                   # newest email's links first
        for link in m.get("links") or []:
            if link.get("url") not in seen:
                seen.add(link.get("url"))
                out.append(link)
    return out[:MAX_LINKS]


def _senders(thread: list[dict]) -> list[str]:
    names = []
    for m in thread:
        name = m.get("from_name") or m.get("from") or ""
        if name and name not in names:
            names.append(name)
    return names


def _preview(text: str, limit: int = 180) -> str:
    """Fallback summary when the AI gave none: cut at a word boundary and say so with an ellipsis."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def _payload(key: str, thread: list[dict]) -> dict:
    shown = thread[:SHOWN_PER_THREAD]
    item = {"key": key, "subject": thread[0]["subject"], "email_count": len(thread),
            "emails": [{"from": m["from"], "received": m.get("received"),
                        "preview": (m.get("body") or "")[:600 if i == 0 else 300]} for i, m in enumerate(shown)],
            "links": link_summary(_thread_links(thread))}
    if len(thread) > len(shown):
        item["older_emails_not_shown"] = len(thread) - len(shown)
    return item


def batch_size(cards: int) -> int:
    """Cards per AI request: spread over MAX_PARALLEL requests, never fewer than MIN_BATCH_SIZE per request."""
    return max(MIN_BATCH_SIZE, -(-cards // MAX_PARALLEL))


def _batches(keyed: list[tuple[str, list[dict]]]) -> list[list[tuple[str, list[dict]]]]:
    """Even batches of cards; a batch also closes early once it carries 2x its card count in emails' text, so big
    groups don't pile into one slow request."""
    size = batch_size(len(keyed))
    max_emails = 2 * size
    out, cur, weight = [], [], 0
    for key, thread in keyed:
        w = min(len(thread), SHOWN_PER_THREAD)
        if cur and (len(cur) >= size or weight + w > max_emails):
            out.append(cur)
            cur, weight = [], 0
        cur.append((key, thread))
        weight += w
    return out + ([cur] if cur else [])


async def _triage_batch(request, profile, mgr: str, batch: list[tuple[str, list[dict]]]) -> dict[str, dict]:
    """AI triage for one batch of cards. Keys are short ("t1", "t2"...): echoing Graph's ~150-char ids back would
    cost the model ~50 output tokens per email for nothing."""
    payload = [_payload(key, thread) for key, thread in batch]
    prompt = (
        f"Associate: {profile.display_name}, {profile.job_title}, {profile.department}. "
        f"Manager email: {mgr or 'unknown'}.\n"
        "Conversations JSON (each groups the unread emails sharing a subject; emails are newest first):\n"
        f"{json.dumps(payload)}\n\n"
        'Return a JSON array with one item per conversation: [{"key": str, "priority": "URGENT|ACTION|FYI", '
        '"summary": "if email_count is 1: max 2 sentences. If more: max 4 sentences summarising the conversation as '
        'a whole - what it is about, what changed across the emails, and where it stands now", '
        '"action": "ONE short suggested next step for the whole conversation; if an Approve/Review link exists, '
        'say which button to click (e.g. Click Approve in ServiceNow)", '
        '"task": "imperative task title if a deliverable exists else empty"}]'
    )
    tokens = sum(TOKENS_PER_CARD + TOKENS_PER_EXTRA_EMAIL * (min(len(t), SHOWN_PER_THREAD) - 1) for _, t in batch)
    try:
        result = await llm.complete_json(request, prompt, _SYSTEM, max_tokens=tokens)
    except Exception as e:
        log.warning("LLM triage batch of %d cards failed, using heuristics for it: %s", len(batch), e)
        return {}
    if not isinstance(result, list):
        log.warning("LLM triage batch of %d cards returned no usable JSON, using heuristics for it", len(batch))
        return {}
    return {str(r.get("key")): r for r in result if isinstance(r, dict) and r.get("summary")}


async def run_triage(request, profile, messages: list[dict]) -> dict:
    mgr = (profile.manager_email or "").lower()
    add_links(messages)
    keyed = [(f"t{i + 1}", thread) for i, thread in enumerate(group_threads(messages))]
    gate = asyncio.Semaphore(MAX_PARALLEL)

    async def limited(batch):
        async with gate:
            return await _triage_batch(request, profile, mgr, batch)

    ai: dict[str, dict] = {}
    for part in await asyncio.gather(*(limited(b) for b in _batches(keyed))):
        ai.update(part)
    if keyed and len(ai) < len(keyed):
        log.warning("triage: AI summarised %d of %d cards; the rest use heuristics", len(ai), len(keyed))

    buckets = {"urgent": [], "actionable": [], "fyi": []}
    for key, thread in keyed:
        latest = thread[0]
        r = ai.get(key) or {}
        h = _thread_heuristic(thread, mgr)
        prio = str(r.get("priority") or h["priority"]).upper()
        card = {
            # id = the newest email, so Draft reply / open in Outlook / voice commands act on the latest message
            "id": latest["id"], "message_ids": [m["id"] for m in thread], "count": len(thread),
            "subject": latest["subject"], "from": latest["from"], "from_name": latest.get("from_name", ""),
            "senders": _senders(thread), "received": latest.get("received"), "link": latest.get("link"),
            "summary": r.get("summary") or _preview(latest.get("body")),
            "suggested_action": r.get("action") or h["action"],
            "task": r.get("task") or "",
            "links": _thread_links(thread),
            "ai_summary": bool(r),
            "requires_approval": True,
        }
        buckets[{"URGENT": "urgent", "ACTION": "actionable"}.get(prio, "fyi")].append(card)
    return {"total_scanned": len(messages), "cards": len(keyed), "ai_summarized": len(ai), **buckets}


async def draft_reply_text(request, profile, email: dict, intent: str = "") -> str:
    prompt = (
        f"Write a concise, professional reply from {profile.first_name} ({profile.job_title}) to this email.\n"
        f"From: {email.get('from')}\nSubject: {email.get('subject')}\nContent: {email.get('summary') or email.get('body')}\n"
        f"Associate's intent: {intent or 'acknowledge and commit to a clear next step with a timeline'}\n"
        "Plain text only, no subject line, 3-6 sentences, sign off with the associate's first name."
    )
    return await llm.complete(request, [{"role": "user", "content": prompt}],
                              "You draft emails for associates. Warm, crisp, accountable.", temperature=0.5)
