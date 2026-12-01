"""Provider adapters. Each turns an OpenAI-style chat request into a call to one provider and back.

Every adapter exposes the same two coroutines:
    complete(route, req) -> Result
    stream(route, req)   -> async iterator of str (text deltas), then a final Result
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import AsyncIterator

import anthropic
import httpx

from gateway.config import ModelRoute

log = logging.getLogger("gateway.providers")
_TIMEOUT = httpx.Timeout(300.0, connect=10.0)


@dataclass
class ChatRequest:
    messages: list[dict]
    max_tokens: int
    temperature: float | None = None
    top_p: float | None = None


@dataclass
class Result:
    text: str = ""
    finish_reason: str = "stop"      # stop | length | content_filter
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"[{status_code}] {detail}")


def _text_of(content) -> str:
    """OpenAI message content is a string or a list of parts; Jarvis only sends text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


# ── OpenAI and Azure OpenAI (same wire format) ───────────────────────────────

def _openai_target(route: ModelRoute) -> tuple[str, dict, dict]:
    if route.provider == "azure_openai":
        endpoint = os.environ["AZURE_OPENAI_ENDPOINT"].rstrip("/")
        version = os.environ.get("AZURE_OPENAI_API_VERSION") or "2024-10-21"
        url = f"{endpoint}/openai/deployments/{route.model}/chat/completions"
        return url, {"api-key": os.environ["AZURE_OPENAI_API_KEY"]}, {"api-version": version}
    base = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    return f"{base}/chat/completions", {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}, {}


def _openai_body(route: ModelRoute, req: ChatRequest, stream: bool) -> dict:
    body: dict = {"model": route.model, "messages": [{"role": m.get("role", "user"), "content": _text_of(m.get("content"))}
                                                     for m in req.messages],
                  "max_completion_tokens": req.max_tokens}
    if req.temperature is not None and "temperature" not in route.drop_params:
        body["temperature"] = req.temperature
    if req.top_p is not None and "top_p" not in route.drop_params:
        body["top_p"] = req.top_p
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body


def _openai_error(resp_text: str, status: int) -> ProviderError:
    try:
        err = json.loads(resp_text).get("error", {})
        detail = err.get("message") if isinstance(err, dict) else str(err)
    except Exception:
        detail = resp_text[:300]
    return ProviderError(status, detail or "Provider error")


async def openai_complete(route: ModelRoute, req: ChatRequest, client: httpx.AsyncClient | None = None) -> Result:
    url, headers, params = _openai_target(route)
    async with (client or httpx.AsyncClient(timeout=_TIMEOUT)) as c:
        resp = await c.post(url, headers=headers, params=params, json=_openai_body(route, req, stream=False))
    if not resp.is_success:
        raise _openai_error(resp.text, resp.status_code)
    data = resp.json()
    choice = (data.get("choices") or [{}])[0]
    usage = data.get("usage") or {}
    return Result(text=(choice.get("message") or {}).get("content") or "",
                  finish_reason=choice.get("finish_reason") or "stop",
                  input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0))


async def openai_stream(route: ModelRoute, req: ChatRequest,
                        client: httpx.AsyncClient | None = None) -> AsyncIterator[str | Result]:
    url, headers, params = _openai_target(route)
    result = Result()
    async with (client or httpx.AsyncClient(timeout=_TIMEOUT)) as c:
        async with c.stream("POST", url, headers=headers, params=params,
                            json=_openai_body(route, req, stream=True)) as resp:
            if not resp.is_success:
                raise _openai_error((await resp.aread()).decode(errors="replace"), resp.status_code)
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    result.input_tokens = chunk["usage"].get("prompt_tokens", 0)
                    result.output_tokens = chunk["usage"].get("completion_tokens", 0)
                for choice in chunk.get("choices") or []:
                    delta = (choice.get("delta") or {}).get("content")
                    if delta:
                        result.text += delta
                        yield delta
                    if choice.get("finish_reason"):
                        result.finish_reason = choice["finish_reason"]
    yield result


# ── Anthropic (Claude) via the official SDK ──────────────────────────────────

_anthropic: anthropic.AsyncAnthropic | None = None
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_STOP_MAP = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length", "refusal": "content_filter"}


def _anthropic_client() -> anthropic.AsyncAnthropic:
    global _anthropic
    if _anthropic is None:
        _anthropic = anthropic.AsyncAnthropic(api_key=os.environ["ANTHROPIC_API_KEY"], max_retries=2)
    return _anthropic


def _anthropic_params(route: ModelRoute, req: ChatRequest) -> dict:
    """OpenAI-style messages -> Messages API params. System messages become the top-level system prompt.
    Sampling params (temperature/top_p) are not sent: current Claude models reject them."""
    system = "\n\n".join(_text_of(m.get("content")) for m in req.messages if m.get("role") == "system")
    messages = [{"role": m["role"], "content": _text_of(m.get("content"))}
                for m in req.messages if m.get("role") in ("user", "assistant") and _text_of(m.get("content"))]
    if not messages or messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": "(continue)"})
    params: dict = {"model": route.model, "max_tokens": req.max_tokens, "messages": messages,
                    # Server-side refusal fallback: if the model declines, the API reruns the request on a suitable
                    # fallback model inside the same call.
                    "betas": [_FALLBACK_BETA], "fallbacks": "default"}
    if system:
        params["system"] = system
    if route.effort:
        params["output_config"] = {"effort": route.effort}
    return params


def _anthropic_error(e: anthropic.APIError) -> ProviderError:
    if isinstance(e, anthropic.APIStatusError):
        return ProviderError(e.status_code, getattr(e, "message", str(e)))
    if isinstance(e, anthropic.APIConnectionError):
        return ProviderError(502, "Couldn't reach Anthropic.")
    return ProviderError(502, str(e))


def _result_from_message(message) -> Result:
    text = "".join(b.text for b in message.content if getattr(b, "type", "") == "text")
    return Result(text=text, finish_reason=_STOP_MAP.get(message.stop_reason or "", "stop"),
                  input_tokens=message.usage.input_tokens, output_tokens=message.usage.output_tokens)


async def anthropic_complete(route: ModelRoute, req: ChatRequest) -> Result:
    try:
        message = await _anthropic_client().beta.messages.create(**_anthropic_params(route, req))
    except anthropic.APIError as e:
        raise _anthropic_error(e) from e
    return _result_from_message(message)


async def anthropic_stream(route: ModelRoute, req: ChatRequest) -> AsyncIterator[str | Result]:
    try:
        async with _anthropic_client().beta.messages.stream(**_anthropic_params(route, req)) as stream:
            async for text in stream.text_stream:
                if text:
                    yield text
            message = await stream.get_final_message()
    except anthropic.APIError as e:
        raise _anthropic_error(e) from e
    yield _result_from_message(message)


# ── dispatch ─────────────────────────────────────────────────────────────────

async def complete(route: ModelRoute, req: ChatRequest) -> Result:
    if route.provider == "anthropic":
        return await anthropic_complete(route, req)
    return await openai_complete(route, req)


def stream(route: ModelRoute, req: ChatRequest) -> AsyncIterator[str | Result]:
    if route.provider == "anthropic":
        return anthropic_stream(route, req)
    return openai_stream(route, req)
