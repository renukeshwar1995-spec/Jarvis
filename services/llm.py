"""LLM access for Jarvis — every call goes to an OpenAI-compatible endpoint (LLM_BASE_URL / LLM_API_KEY).

Token budgets: ``LLM_CHAT_FAMILY`` is a floating alias (``openai-latest``). The proxy can re-point it to a newer model
at any time, with no deploy on our side. Reasoning models spend part of ``max_tokens`` on hidden thinking before they
write a visible word. With a tight budget the reply comes back EMPTY with HTTP 200 (``finish_reason=length``). That
silently broke inbox triage in Oct 2026 when the alias moved to a reasoning model.

So callers pass the size of the *visible* answer they want, and this module:
  * adds ``REASONING_HEADROOM`` on top (``max_tokens`` is only a ceiling: billing is per token actually used);
  * retries once with double the budget when a reply is empty, and logs a warning either way, so a model change shows up
    in the logs instead of as a quietly degraded feature.
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import AsyncIterator

from common.openai_compat import SIGN_IN_NEEDED, LLMProxyError, OpenAICompatClient, gateway_mode

LLM_CHAT_FAMILY = os.environ.get("LLM_CHAT_FAMILY") or "gpt-4o-mini"
REASONING_HEADROOM = int(os.environ.get("LLM_REASONING_HEADROOM", "4000"))

log = logging.getLogger("jarvis.llm")
_JSON_ONLY = "\nRespond with ONLY valid JSON. No markdown fences."


def client(request) -> OpenAICompatClient:
    return OpenAICompatClient().set_auth(request)


def budget(output_tokens: int) -> int:
    """max_tokens to send for an answer of about ``output_tokens`` visible tokens (adds reasoning headroom)."""
    return output_tokens + REASONING_HEADROOM


def _warn_empty(where: str, sent: int, retry: int | None) -> None:
    then = f"retrying with max_tokens={retry}" if retry else "giving up"
    log.warning("LLM %s returned an empty reply (%s, max_tokens=%d); the model probably spent the whole budget on "
                "reasoning - %s", LLM_CHAT_FAMILY, where, sent, then)


async def complete(request, messages: list[dict], system: str, temperature: float = 0.3, max_tokens: int = 1200) -> str:
    sent = budget(max_tokens)
    text = await client(request).achat(LLM_CHAT_FAMILY, messages=messages, system=system,
                                       temperature=temperature, max_tokens=sent)
    if not (text or "").strip():
        _warn_empty("complete", sent, sent * 2)
        text = await client(request).achat(LLM_CHAT_FAMILY, messages=messages, system=system,
                                           temperature=temperature, max_tokens=sent * 2)
        if not (text or "").strip():
            _warn_empty("complete retry", sent * 2, None)
    return text or ""


async def stream(request, messages: list[dict], system: str) -> AsyncIterator[str]:
    sent = budget(1500)
    for attempt, max_tokens in enumerate((sent, sent * 2)):
        got_any = False
        async for tok in client(request).astream_chat(LLM_CHAT_FAMILY, messages=messages, system=system,
                                                      temperature=0.4, max_tokens=max_tokens):
            got_any = got_any or bool(tok)
            yield tok
        if got_any:
            return
        _warn_empty("stream", max_tokens, sent * 2 if attempt == 0 else None)


def _parse_json(raw: str | None) -> dict | list | None:
    m = re.search(r"(\{.*\}|\[.*\])", raw or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def _parsed_or_warn(raw: str | None, where: str) -> dict | list | None:
    out = _parse_json(raw)
    if out is None and (raw or "").strip():          # empty replies were already logged by the caller
        log.warning("LLM %s reply was not valid JSON (%s, %d chars; likely cut off by max_tokens)",
                    LLM_CHAT_FAMILY, where, len(raw or ""))
    return out


async def complete_json(request, prompt: str, system: str, max_tokens: int = 2500) -> dict | list | None:
    raw = await complete(request, [{"role": "user", "content": prompt}], system + _JSON_ONLY,
                         temperature=0.1, max_tokens=max_tokens)
    return _parsed_or_warn(raw, "complete_json")


def complete_json_sync(request, prompt: str, system: str, max_tokens: int = 400) -> dict | list | None:
    """Blocking variant for code that already runs in a worker thread (never call from an async route)."""
    sent = budget(max_tokens)
    ask = dict(messages=[{"role": "user", "content": prompt}], system=system + _JSON_ONLY, temperature=0)
    raw = client(request).chat(LLM_CHAT_FAMILY, max_tokens=sent, **ask)
    if not (raw or "").strip():
        _warn_empty("complete_json_sync", sent, sent * 2)
        raw = client(request).chat(LLM_CHAT_FAMILY, max_tokens=sent * 2, **ask)
        if not (raw or "").strip():
            _warn_empty("complete_json_sync retry", sent * 2, None)
    return _parsed_or_warn(raw, "complete_json_sync")


def ai_status() -> dict:
    """How Jarvis reaches its AI: through the Jarvis Gateway (signed-in users) or a provider key of its own."""
    if gateway_mode():
        from common import ms_auth
        ready = bool(ms_auth.configured() and ms_auth.account())
        return {"mode": "gateway", "ready": ready, "detail": "" if ready else SIGN_IN_NEEDED}
    ready = bool((os.environ.get("LLM_API_KEY") or "").strip() or os.environ.get("LLM_BASE_URL"))
    return {"mode": "direct", "ready": ready, "detail": "" if ready else "Set LLM_API_KEY in .env."}


def friendly_error(e: Exception) -> str:
    if isinstance(e, LLMProxyError):
        if gateway_mode():
            if e.status_code == 0:
                return "I can't reach the Jarvis AI service. Check your internet connection and try again."
            if e.status_code == 401:
                return SIGN_IN_NEEDED + " Use the Microsoft button at the top right."
            if e.status_code in (403, 429):
                return e.detail                 # the gateway's own message: plan / daily limit / organisation
        if e.status_code == 0:
            return "I can't reach the AI service. Check LLM_BASE_URL in .env."
        if e.status_code in (401, 403):
            return "The AI service rejected the API key. Check LLM_API_KEY in .env."
        if e.status_code >= 500:
            return "The AI service is temporarily busy. Give me a moment and try again."
    if isinstance(e, ValueError):
        return "I couldn't find a sign-in token. Please refresh to sign in again."
    return "Something went wrong reaching my reasoning core. Please try again."
