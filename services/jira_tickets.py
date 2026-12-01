"""Create Jira Ticket skill: plain-words description -> AI draft -> associate checks the mandatory fields -> real ticket.

Every Jira call goes through the configured MCP gateway (``common.mcp``); Jarvis never talks to
Jira directly. Tool names, arguments and response fields below come from live discovery (mcp_list_tools + probes):

* ``get_project_mandatory_fields(project_key, issue_type)`` -> ``{"success", "fields": {field_id: {"field_name",
  "meta": {"type"}, "possible_values": [{"value"}]}}}``. Summary, Description and Issue Type are always mandatory.
* ``create_jira_<type>(project_key, fields=<JSON string>, consent)``. Without consent the tool only answers
  ``{"success": false, "action": "consent_required"}`` and writes nothing, so ``consent="Yes"`` is sent only from the
  associate's explicit "Create in Jira" click.
* Ticket links are ``{JIRA_BASE_URL}/browse/<KEY>`` (JIRA_BASE_URL in .env).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

from common.mcp import MCPError, MCPNotAvailableError, MCPOAuthRequired, mcp_call

log = logging.getLogger("jarvis.jira")

JIRA_BASE_URL = (os.environ.get("JIRA_BASE_URL") or "").strip().rstrip("/")
JIRA_BROWSE = f"{JIRA_BASE_URL}/browse/" if JIRA_BASE_URL else ""
DEFAULT_PROJECT = "SAPPR"
ISSUE_TYPES: dict[str, str] = {                    # dropdown label -> create tool (Spike doesn't exist in SAPPR)
    "Task": "create_jira_task",
    "Story": "create_jira_story",
    "Bug": "create_jira_bug",
    "Support Ticket": "create_jira_support_ticket",
    "Support Incident": "create_jira_support_incident",
    "Epic": "create_jira_epic",
}
DEFAULT_TYPE = "Task"
BASE_FIELDS = {"issuetype", "summary", "description", "project"}   # handled by their own inputs
PROJECT_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,19}$")
MAX_SUMMARY, MAX_DESCRIPTION, MAX_VALUE = 255, 30000, 1000
_FIELDS_TTL = 3600                                 # project configuration rarely changes; avoids a call per form open
_fields_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}

CARD = {
    "id": "jira_ticket", "kind": "jira", "segment": "any", "icon": "ticket", "name": "Create Jira Ticket",
    "desc": "Describe what happened in plain words → Jarvis drafts the ticket, you check the mandatory fields, "
            "and it's created in Jira for real.",
    "inputs": [],
    "project": DEFAULT_PROJECT, "issue_types": list(ISSUE_TYPES), "default_type": DEFAULT_TYPE,
}


class JiraError(Exception):
    """A Jira problem with a message that is safe and useful to show the associate."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def normalise_project(project: str | None) -> str:
    key = (project or DEFAULT_PROJECT).strip().upper()
    if not PROJECT_RE.match(key):
        raise JiraError(422, "That doesn't look like a Jira project key. It's the letters before the number in a "
                             "ticket, e.g. SAPPR in SAPPR-27213.")
    return key


def check_type(issue_type: str | None) -> str:
    if issue_type not in ISSUE_TYPES:
        raise JiraError(422, f"Choose a ticket type: {', '.join(ISSUE_TYPES)}.")
    return issue_type


async def _call(request: Any, tool: str, args: dict) -> Any:
    """mcp_call with friendly errors. MCPOAuthRequired is re-raised untouched: the route returns its grant_url."""
    try:
        return await mcp_call("jira", tool, args, request)
    except MCPOAuthRequired:
        raise
    except MCPNotAvailableError as exc:
        log.error("Jira MCP not available: %s", exc)
        raise JiraError(503, "Jira isn't available for this app yet.") from exc
    except MCPError as exc:
        log.warning("Jira %s failed (status %s): %s", tool, exc.status_code, exc)
        if exc.status_code == 401:
            raise JiraError(401, "Your sign-in expired. Reload Jarvis and try again.") from exc
        if exc.status_code == 403:
            raise JiraError(403, "Jira refused access for your account. Check you can create tickets in this "
                                 "project.") from exc
        raise JiraError(502, "Jira didn't respond properly. Please try again in a minute.") from exc


async def mandatory_fields(request: Any, project: str, issue_type: str) -> list[dict]:
    """The extra mandatory fields (beyond Summary/Description) for this project and ticket type."""
    cache_key = (project, issue_type)
    hit = _fields_cache.get(cache_key)
    if hit and time.monotonic() - hit[0] < _FIELDS_TTL:
        return hit[1]
    res = await _call(request, "get_project_mandatory_fields", {"project_key": project, "issue_type": issue_type})
    if not isinstance(res, dict) or not res.get("success"):
        raise JiraError(422, f"Jira couldn't load the fields for a {issue_type} in {project}. Check the project key "
                             f"and that this ticket type exists in that project.")
    fields = []
    for field_id, meta in (res.get("fields") or {}).items():
        if field_id in BASE_FIELDS or not isinstance(meta, dict):
            continue
        values = []
        for option in meta.get("possible_values") or []:
            value = option.get("value") or option.get("parsed_value") if isinstance(option, dict) else option
            if value not in (None, "") and str(value) not in values:
                values.append(str(value))
        fields.append({"id": str(field_id), "name": str(meta.get("field_name") or field_id),
                       "type": str((meta.get("meta") or {}).get("type") or "string"), "values": values})
    _fields_cache[cache_key] = (time.monotonic(), fields)
    return fields


_DESCRIPTION_SHAPE = {
    "Bug": "*Current Behavior:*, *Expected Behavior:*, *Steps to Reproduce:* (numbered), *Impact:*",
    "Support Incident": "*What happened:*, *When / where:*, *Impact:*, *Actions taken so far:*",
    "Support Ticket": "*Request:*, *Details:*, *Needed by / impact:*",
    "Epic": "*Goal:*, *Scope:*, *Out of scope:*, *Success criteria:*",
}
_DRAFT_SYSTEM = ("You write clear, factual Jira tickets for technology teams. Use ONLY facts in the report; "
                 "never invent names, dates, systems, numbers or ticket keys. Write TBD where something needed is "
                 "unknown.")


async def draft(request: Any, llm: Any, project: str, issue_type: str, what: str, fields: list[dict]) -> dict:
    """AI draft of summary, description and the extra mandatory fields. Values are checked against Jira's options."""
    field_lines = "\n".join(
        f'- "{f["id"]}" ({f["name"]}): ' + (f"exactly one of {json.dumps(f['values'])}" if f["values"]
                                            else "short text")
        for f in fields) or "- none"
    shape = _DESCRIPTION_SHAPE.get(issue_type, "*Background:*, *Action Required:* (numbered), *Acceptance Criteria:*")
    prompt = (f"Turn this plain-words report into a Jira {issue_type} for project {project}.\n"
              f'Return JSON: {{"summary": "...", "description": "...", "fields": {{field id: value}}}}\n'
              f"- summary: one specific line, max 120 characters, no ticket key.\n"
              f"- description: Jira wiki markup with these bold headings, each followed by its content: {shape}\n"
              f"- fields: a value for each field below; use \"\" when the report doesn't make it clear.\n"
              f"{field_lines}\n\nREPORT:\n{what[:12000]}")
    out = await llm.complete_json(request, prompt, _DRAFT_SYSTEM, max_tokens=1800)
    if not isinstance(out, dict):
        raise JiraError(502, "I couldn't draft that ticket. Please try again, or fill in the fields yourself.")
    proposed = out.get("fields") if isinstance(out.get("fields"), dict) else {}
    values = {}
    for f in fields:
        value = str(proposed.get(f["id"]) or "").strip()[:MAX_VALUE]
        values[f["id"]] = value if (not f["values"] or value in f["values"]) else ""
    return {"summary": str(out.get("summary") or "").strip()[:MAX_SUMMARY],
            "description": str(out.get("description") or "").strip()[:MAX_DESCRIPTION],
            "fields": values}


def validate(summary: str, description: str, values: dict, fields: list[dict]) -> dict:
    """Every mandatory field filled and, where Jira lists options, one of them. Returns the extra fields to send."""
    missing = [name for name, v in (("Summary", summary), ("Description", description)) if not v.strip()]
    send, invalid = {}, []
    for f in fields:
        value = str(values.get(f["id"]) or "").strip()
        if not value:
            missing.append(f["name"])
        elif f["values"] and value not in f["values"]:
            invalid.append(f["name"])
        else:
            send[f["id"]] = value[:MAX_VALUE]
    if missing:
        raise JiraError(422, "Fill in the mandatory fields: " + ", ".join(missing) + ".")
    if invalid:
        raise JiraError(422, "Choose one of Jira's allowed values for: " + ", ".join(invalid) + ".")
    return send


def _jira_message(res: Any) -> str:
    if not isinstance(res, dict):
        return "Jira didn't create the ticket."
    parts = [str(res.get("message") or res.get("error") or "Jira didn't create the ticket.")]
    for key in ("missing_fields", "invalid_fields", "errors", "validation_errors", "details"):
        if res.get(key):
            parts.append(json.dumps(res[key], default=str)[:600])
    return " ".join(parts)[:1200]


_KEY_FIELDS = ("key", "issue_key", "issueKey", "IssueKey", "jira_issue_key", "issue_id")
_LINK_FIELDS = ("src", "url", "link", "issue_url", "browse_url")


def find_key(res: Any, project: str, sent_text: str = "") -> str | None:
    """The created ticket's key. Explicit key/link fields first; then any PROJECT-123 in the reply that isn't just an
    echo of a ticket mentioned in the summary/description the associate wrote."""
    pattern = re.compile(rf"\b{re.escape(project)}-\d+\b")
    stack = [res]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for field in _KEY_FIELDS + _LINK_FIELDS:
                match = pattern.search(str(node.get(field) or ""))
                if match:
                    return match.group(0)
            stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
        elif isinstance(node, list):
            stack.extend(node)
    mentioned = set(pattern.findall(sent_text))
    for match in pattern.findall(json.dumps(res, default=str)):
        if match not in mentioned:
            return match
    return None


async def create(request: Any, project: str, issue_type: str, summary: str, description: str,
                 extra: dict) -> dict:
    """Create the ticket (the associate clicked Create in Jira, which is the explicit consent the tool requires)."""
    payload = {"summary": summary.strip(), "description": description.strip(), **extra}
    res = await _call(request, ISSUE_TYPES[issue_type],
                      {"project_key": project, "fields": json.dumps(payload), "consent": "Yes"})
    if not isinstance(res, dict) or res.get("success") is False or res.get("action") == "consent_required":
        log.warning("Jira %s not created in %s: %s", issue_type, project, str(res)[:500])
        raise JiraError(422, _jira_message(res))
    key = find_key(res, project, summary + "\n" + description)
    if not key:
        log.warning("Jira %s created in %s but no key found in reply: %s", issue_type, project, str(res)[:500])
    return {"key": key, "url": JIRA_BROWSE + key if key and JIRA_BROWSE else None,
            "message": str(res.get("message") or "")[:500]}
