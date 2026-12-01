"""Microsoft 365 connector for Jarvis — wraps Microsoft Graph (common.msgraph).

All calls go through ``common.msgraph``.
When the associate hasn't connected their Microsoft account yet, callers get
``connected=False`` and Jarvis falls back to clearly-labelled demo data so the
experience is still explorable.
"""
from __future__ import annotations

import hashlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from common.msgraph import MSGraphError, check_connection, get_connect_url, graph_request, disconnect

log = logging.getLogger("jarvis.m365")

_JSON = {"Content-Type": "application/json"}


def status(request) -> dict:
    try:
        return check_connection(request)
    except MSGraphError as e:
        log.info("connect_status failed: %s", e)
        return {"connected": False, "error": str(e)}
    except Exception as e:  # network/token issues
        log.info("connect_status error: %s", e)
        return {"connected": False, "error": "Microsoft 365 proxy unreachable"}


def connect_url(request, return_url: str, kind: str = "work") -> str:
    return get_connect_url(request, return_url=return_url, kind=kind)


def disconnect_account(request) -> None:
    disconnect(request)


def _get(request, path: str, params: dict | None = None, headers: dict | None = None) -> dict:
    resp = graph_request(request, "GET", path, params=params, headers=headers, ensure_connected=False)
    return resp.json() if resp.content else {}


def _post(request, path: str, body: dict) -> dict:
    resp = graph_request(request, "POST", path, content=json.dumps(body).encode(), headers=_JSON,
                         ensure_connected=False)
    return resp.json() if resp.content else {}


def _patch(request, path: str, body: dict) -> dict:
    resp = graph_request(request, "PATCH", path, content=json.dumps(body).encode(), headers=_JSON,
                         ensure_connected=False)
    return resp.json() if resp.content else {}


def short_ref(prefix: str, graph_id: str | None) -> str:
    """Short, stable handle for a Graph id (raw ids are ~150 chars and would blow the LLM context budget).

    Deterministic, so it needs no server-side state: at execution time we re-list the items and match the ref.
    """
    return f"{prefix}-{hashlib.sha1((graph_id or '').encode()).hexdigest()[:10]}"


def _emails(recipients: list[dict] | None) -> list[str]:
    return [((r.get("emailAddress") or {}).get("address") or "") for r in (recipients or []) if r]


# ── Profile ──────────────────────────────────────────────────────────────

def me(request) -> dict | None:
    try:
        return _get(request, "me", {"$select": "displayName,jobTitle,department,officeLocation,mail,city,state,country"})
    except Exception as e:
        log.info("me failed: %s", e)
        return None


def manager(request) -> dict | None:
    try:
        return _get(request, "me/manager", {"$select": "displayName,mail,userPrincipalName"})
    except Exception:
        return None


# ── Mail ─────────────────────────────────────────────────────────────────

def unread_emails(request, limit: int = 25, with_body: bool = False) -> list[dict]:
    """Unread inbox mail. with_body=True also fetches the HTML body (triage uses it to extract action links)."""
    return unread_page(request, limit, with_body=with_body)["messages"]


def unread_page(request, limit: int = 25, before: str | None = None, skip_ids: list[str] | tuple = (),
                with_body: bool = False) -> dict:
    """One page of unread inbox mail, newest first: {"messages": [...], "has_more": bool}.

    Paging uses a cursor, not an offset: ``before`` is the receivedDateTime of the oldest email already shown and
    ``skip_ids`` the emails shown that were received at exactly that second. Marking emails read between pages
    therefore never makes the next page skip unread mail (an offset/$skip would).
    """
    skip = set(skip_ids or ())
    select = "id,subject,from,receivedDateTime,bodyPreview,importance,webLink" + (",body" if with_body else "")
    # Graph wants $orderby properties to lead the $filter when both are used, so receivedDateTime goes first.
    flt = f"receivedDateTime le {before} and isRead eq false" if before else "isRead eq false"
    data = _get(request, "me/mailFolders/inbox/messages", {
        "$filter": flt,
        "$top": str(limit + len(skip)),              # room for the boundary emails we drop below
        "$select": select,
        "$orderby": "receivedDateTime desc",
    }, headers={"Prefer": 'outlook.body-content-type="html"'} if with_body else None)
    out = []
    for m in data.get("value", []):
        if m.get("id") in skip:
            continue
        sender = (m.get("from") or {}).get("emailAddress", {})
        item = {
            "id": m.get("id"),
            "subject": m.get("subject") or "(no subject)",
            "from": f'{sender.get("name", "")} <{sender.get("address", "")}>',
            "from_name": sender.get("name", ""),
            "received": m.get("receivedDateTime"),
            "body": m.get("bodyPreview", ""),
            "importance": m.get("importance", "normal"),
            "link": m.get("webLink"),
        }
        if with_body:
            item["html"] = (m.get("body") or {}).get("content") or ""
        out.append(item)
    return {"messages": out[:limit], "has_more": len(out) > limit or bool(data.get("@odata.nextLink"))}


def mark_read(request, message_id: str, is_read: bool = True) -> None:
    """Set the read flag on a message in the associate's mailbox (Mail.ReadWrite)."""
    graph_request(request, "PATCH", f"me/messages/{quote(message_id, safe='')}",
                  content=json.dumps({"isRead": is_read}).encode(), headers=_JSON, ensure_connected=False)


def inbox_unread_count(request) -> int:
    """True unread count from Exchange's folder counter (not capped by the $top page size)."""
    data = _get(request, "me/mailFolders/inbox", {"$select": "unreadItemCount"})
    return int(data.get("unreadItemCount") or 0)


def create_draft_reply(request, message_id: str, comment: str) -> dict:
    """Creates a reply DRAFT in the associate's mailbox (never sends)."""
    draft = _post(request, f"me/messages/{message_id}/createReply", {"comment": comment})
    return {"draft_id": draft.get("id"), "link": draft.get("webLink")}


def create_draft_email(request, to: list[str], subject: str, body: str) -> dict:
    draft = _post(request, "me/messages", {
        "subject": subject,
        "body": {"contentType": "Text", "content": body},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
    })
    return {"draft_id": draft.get("id"), "link": draft.get("webLink")}


def recent_sent_emails(request, limit: int = 15) -> list[dict]:
    """Most recent mail the associate sent (Sent Items), newest first. Each item carries a short ``ref``."""
    data = _get(request, "me/mailFolders/sentitems/messages", {
        "$top": str(limit),
        "$select": "id,subject,toRecipients,ccRecipients,sentDateTime,webLink",
        "$orderby": "sentDateTime desc",
    })
    out = []
    for m in data.get("value", []):
        out.append({
            "ref": short_ref("mail", m.get("id")),
            "id": m.get("id"),
            "subject": m.get("subject") or "(no subject)",
            "to": _emails(m.get("toRecipients")),
            "cc": _emails(m.get("ccRecipients")),
            "sent": m.get("sentDateTime"),
            "link": m.get("webLink"),
        })
    return out


def find_sent_email(request, ref: str) -> dict | None:
    """Resolve a ``mail-xxxx`` ref against the associate's recent Sent Items (stateless lookup)."""
    return next((m for m in recent_sent_emails(request, 50) if m["ref"] == ref), None)


def recall_assist(request, message_id: str, note: str) -> dict:
    """Assisted recall of a sent email.

    Microsoft Graph has no recall operation available through Microsoft Graph (``/recall`` is not
    allowlisted), so Jarvis can't pull the message out of recipients' mailboxes on its own. Instead it:
      1. returns the sent message's Outlook link, where the associate clicks "Recall message" (one click), and
      2. saves a reply-all DRAFT asking recipients to disregard it - a backup for when recall fails
         (already read, external recipients, mobile clients...). Never sent automatically.
    """
    original = _get(request, f"me/messages/{quote(message_id, safe='')}", {"$select": "id,subject,webLink"})
    draft = _post(request, f"me/messages/{quote(message_id, safe='')}/createReplyAll",
                  {"comment": note or "Please disregard my previous email. A corrected version will follow if needed."})
    return {"link": original.get("webLink"), "subject": original.get("subject"),
            "draft_id": draft.get("id"), "draft_link": draft.get("webLink")}


# ── Calendar ─────────────────────────────────────────────────────────────

def events_between(request, start: datetime, end: datetime) -> list[dict]:
    data = _get(request, "me/calendarView", {
        "startDateTime": start.isoformat(),
        "endDateTime": end.isoformat(),
        "$select": "id,subject,start,end,location,organizer,isOnlineMeeting,onlineMeeting,webLink,isAllDay,showAs,isCancelled",
        "$orderby": "start/dateTime",
        "$top": "100",
    }, headers={"Prefer": 'outlook.timezone="UTC"'})
    out = []
    for e in data.get("value", []):
        if e.get("isCancelled"):
            continue  # cancelled meetings stay on the calendar until declined; never count them
        out.append({
            "id": e.get("id"),
            "subject": e.get("subject") or "(busy)",
            "start": (e.get("start") or {}).get("dateTime"),
            "end": (e.get("end") or {}).get("dateTime"),
            "location": (e.get("location") or {}).get("displayName", ""),
            "organizer": ((e.get("organizer") or {}).get("emailAddress") or {}).get("name", ""),
            "online": bool(e.get("isOnlineMeeting")),
            "join_url": (e.get("onlineMeeting") or {}).get("joinUrl"),
            "link": e.get("webLink"),
            "all_day": bool(e.get("isAllDay")),
            "show_as": e.get("showAs") or "busy",
        })
    out.sort(key=lambda x: x["start"] or "")
    return out


def local_day_window(tz_offset_min: int = 0) -> tuple[datetime, datetime]:
    """[start, end) of the associate's *local* calendar day, expressed in UTC."""
    off = timedelta(minutes=tz_offset_min)
    local_now = datetime.now(timezone.utc) + off
    start = local_now.replace(hour=0, minute=0, second=0, microsecond=0) - off
    return start, start + timedelta(days=1)


def events_today(request, tz_offset_min: int = 0) -> list[dict]:
    start, end = local_day_window(tz_offset_min)
    return events_between(request, start, end)


def create_event(request, subject: str, start: str, end: str, attendees: list[str] | None = None,
                 body: str = "", online: bool = True) -> dict:
    payload: dict[str, Any] = {
        "subject": subject,
        "body": {"contentType": "Text", "content": body},
        "start": {"dateTime": start, "timeZone": "UTC"},
        "end": {"dateTime": end, "timeZone": "UTC"},
        "attendees": [{"emailAddress": {"address": a}, "type": "required"} for a in (attendees or [])],
        "isOnlineMeeting": online,
    }
    if online:
        payload["onlineMeetingProvider"] = "teamsForBusiness"
    ev = _post(request, "me/events", payload)
    return {"event_id": ev.get("id"), "link": ev.get("webLink")}


# ── Meetings the associate organised: cancel / modify ────────────────────

MY_MEETINGS_DAYS = 30   # how far ahead Jarvis can see (and act on) meetings the associate organised


def my_upcoming_meetings(request, days: int = MY_MEETINGS_DAYS, limit: int = 40) -> list[dict]:
    """Upcoming meetings the associate ORGANISED (only the organiser can cancel or change a meeting).

    Recurring meetings come back as individual occurrences; ``series_ref`` points at the whole series.
    """
    now = datetime.now(timezone.utc)
    page_size, events = 200, []
    # LIGHT read first: no attendee lists. With them, a busy 30-day calendar was ~5 MB / ~30 s (142 meetings, 30,000
    # invitees in one measured case) on EVERY chat - only to keep the few meetings the associate organised.
    for page in range(5):   # busy calendars exceed one page; organised meetings may sit on any page
        batch = _get(request, "me/calendarView", {
            "startDateTime": now.isoformat(),
            "endDateTime": (now + timedelta(days=days)).isoformat(),
            "$select": "id,subject,start,end,isOrganizer,isCancelled,isAllDay,isOnlineMeeting,type,seriesMasterId,webLink",
            "$orderby": "start/dateTime",
            "$top": str(page_size),
            "$skip": str(page * page_size),
        }, headers={"Prefer": 'outlook.timezone="UTC"'}).get("value", [])
        events += batch
        if len(batch) < page_size:
            break
    mine = [e for e in events if e.get("isOrganizer") and not e.get("isCancelled") and not e.get("isAllDay")][:limit]
    attendees = _organised_attendees(request, mine)
    out = []
    for e in mine:
        out.append({
            "ref": short_ref("evt", e.get("id")),
            "id": e.get("id"),
            "subject": e.get("subject") or "(no subject)",
            "start": (e.get("start") or {}).get("dateTime"),
            "end": (e.get("end") or {}).get("dateTime"),
            "attendees": attendees[_attendee_key(e)],
            "online": bool(e.get("isOnlineMeeting")),
            "recurring": e.get("type") in ("occurrence", "exception"),
            "series_master_id": e.get("seriesMasterId"),
            "link": e.get("webLink"),
        })
    return out


def _attendee_key(e: dict) -> str:
    """Plain occurrences of a recurring meeting share the series' invitees: fetch them once, from the series.
    An edited occurrence ("exception") or a one-off meeting has its own list."""
    return e["seriesMasterId"] if e.get("type") == "occurrence" and e.get("seriesMasterId") else e.get("id")


def _organised_attendees(request, meetings: list[dict]) -> dict[str, list[str]]:
    """Invitees of the meetings the associate organised only (one small call per meeting/series, in parallel).
    A failure raises, exactly like the single big call did: the approval card must never say "nobody is notified"
    when we simply couldn't read the list."""
    keys = list(dict.fromkeys(_attendee_key(e) for e in meetings))
    if not keys:
        return {}

    def fetch(key: str) -> list[str]:
        return _emails(_get(request, f"me/events/{quote(key, safe='')}", {"$select": "attendees"}).get("attendees"))

    with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
        return dict(zip(keys, pool.map(fetch, keys)))


def find_my_meeting(request, ref: str) -> dict | None:
    """Resolve an ``evt-xxxx`` ref against the associate's upcoming organised meetings (stateless lookup)."""
    return next((m for m in my_upcoming_meetings(request, limit=200) if m["ref"] == ref), None)


def cancel_event(request, meeting: dict, comment: str = "", whole_series: bool = False) -> dict:
    """Cancel a meeting the associate organised. Graph sends the cancellation notice (with ``comment``) to attendees."""
    target = meeting.get("series_master_id") if whole_series and meeting.get("series_master_id") else meeting["id"]
    graph_request(request, "POST", f"me/events/{quote(target, safe='')}/cancel",
                  content=json.dumps({"comment": comment or ""}).encode(), headers=_JSON, ensure_connected=False)
    return {"event_id": target, "whole_series": target != meeting["id"]}


def _parse_utc(s: str) -> datetime:
    """Graph (Prefer: UTC) returns '2026-10-20T15:00:00.0000000'; local_to_utc returns 'YYYY-MM-DDTHH:MM:SS'."""
    return datetime.fromisoformat(s.strip().replace(" ", "T", 1)[:19]).replace(tzinfo=timezone.utc)


def update_event(request, meeting: dict, subject: str | None = None, start: str | None = None,
                 end: str | None = None, add_attendees: list[str] | None = None,
                 remove_attendees: list[str] | None = None, body: str | None = None) -> dict:
    """Modify a meeting the associate organised (Graph emails the update to attendees).

    ``start``/``end`` are UTC 'YYYY-MM-DDTHH:MM:SS'. Moving only the start keeps the original duration.
    Attendees are merged (Graph's PATCH replaces the whole list, so we never drop people by accident).
    """
    patch: dict[str, Any] = {}
    if subject:
        patch["subject"] = subject
    if body:
        patch["body"] = {"contentType": "Text", "content": body}
    if start or end:
        old_start, old_end = _parse_utc(meeting["start"]), _parse_utc(meeting["end"])
        new_start = _parse_utc(start) if start else old_start
        new_end = _parse_utc(end) if end else new_start + (old_end - old_start)
        if new_end <= new_start:
            raise ValueError("The meeting must end after it starts.")
        patch["start"] = {"dateTime": new_start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
        patch["end"] = {"dateTime": new_end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}
    if add_attendees or remove_attendees:
        drop = {a.strip().lower() for a in (remove_attendees or []) if a}
        current = _get(request, f"me/events/{quote(meeting['id'], safe='')}", {"$select": "attendees"})
        keep = [a for a in current.get("attendees", [])
                if ((a.get("emailAddress") or {}).get("address") or "").lower() not in drop]
        have = {((a.get("emailAddress") or {}).get("address") or "").lower() for a in keep}
        keep += [{"emailAddress": {"address": a.strip()}, "type": "required"}
                 for a in (add_attendees or []) if a and a.strip().lower() not in have]
        patch["attendees"] = keep
    if not patch:
        raise ValueError("Nothing to change.")
    ev = _patch(request, f"me/events/{quote(meeting['id'], safe='')}", patch)
    return {"event_id": ev.get("id") or meeting["id"], "link": ev.get("webLink") or meeting.get("link"),
            "changed": sorted(patch)}


# ── Teams chat ───────────────────────────────────────────────────────────

def recent_chats(request, limit: int = 10) -> list[dict]:
    data = _get(request, "me/chats", {"$top": str(limit), "$expand": "lastMessagePreview",
                                       "$orderby": "lastMessagePreview/createdDateTime desc"})
    out = []
    for c in data.get("value", []):
        lm = c.get("lastMessagePreview") or {}
        frm = ((lm.get("from") or {}).get("user") or {}).get("displayName", "")
        out.append({
            "id": c.get("id"),
            "topic": c.get("topic") or frm or "Chat",
            "from": frm,
            "preview": ((lm.get("body") or {}).get("content") or "")[:200],
            "at": lm.get("createdDateTime"),
            "link": c.get("webUrl"),
        })
    return out
