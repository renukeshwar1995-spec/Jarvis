"""Jarvis Gateway - the single place Jarvis reaches LLMs through.

Speaks the OpenAI chat-completions format (POST /v1/chat/completions, GET /v1/models), so the desktop app's existing
OpenAI-compatible client works unchanged: it only points LLM_BASE_URL here and sends the user's Microsoft token as
the bearer key. Provider keys, model choice, limits and usage logging all live here.

Run locally:  uvicorn gateway.main:app --port 8090   (from the repository root)
"""
from __future__ import annotations

import json
import logging
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from gateway import providers, usage
from gateway.auth import Caller, current_caller
from gateway.config import settings
from gateway.providers import ChatRequest, ProviderError, Result

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("gateway")

app = FastAPI(title="Jarvis Gateway", version="1.0.0", docs_url=None, redoc_url=None)


class ChatBody(BaseModel):
    model: str | None = None
    messages: list[dict] = Field(min_length=1)
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    temperature: float | None = None
    top_p: float | None = None
    stream: bool = False


def _error(status: int, message: str, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind}}, status_code=status)


@app.exception_handler(HTTPException)
async def _http_error(_request: Request, exc: HTTPException):
    resp = _error(exc.status_code, str(exc.detail), "rate_limit_error" if exc.status_code == 429 else "auth_error"
                  if exc.status_code in (401, 403) else "invalid_request_error")
    for k, v in (exc.headers or {}).items():
        resp.headers[k] = v
    return resp


@app.get("/health")
def health():
    s = settings()
    return {"ok": True, "models": sorted(s.available_routes()), "auth": "entra" if s.client_id else "dev-keys-only"}


@app.get("/v1/models")
def list_models(_caller: Caller = Depends(current_caller)):
    s = settings()
    return {"object": "list", "data": [{"id": a, "object": "model", "owned_by": "jarvis", "description": r.description}
                                       for a, r in s.available_routes().items()]}


@app.get("/v1/usage/me")
def my_usage(caller: Caller = Depends(current_caller)):
    s = settings()
    used = usage.tokens_today(caller.user_id)
    return {"tokens_today": used, "daily_limit": s.daily_token_limit,
            "remaining": max(0, s.daily_token_limit - used) if s.daily_token_limit else None}


def _chunk(cid: str, alias: str, delta: dict, finish: str | None = None) -> str:
    data = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": alias,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(data)}\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(body: ChatBody, caller: Caller = Depends(current_caller)):
    s = settings()
    alias = body.model or s.default_alias
    route = s.available_routes().get(alias)
    if route is None:
        return _error(404, f"Model '{alias}' is not available. Available: {', '.join(sorted(s.available_routes()))}",
                      "not_found_error")
    usage.check_limits(caller.user_id)
    req = ChatRequest(messages=body.messages, temperature=body.temperature, top_p=body.top_p,
                      max_tokens=min(body.max_completion_tokens or body.max_tokens or 4000, s.max_output_tokens))
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]

    if not body.stream:
        try:
            result = await providers.complete(route, req)
        except ProviderError as e:
            log.warning("provider error alias=%s user=%s: %s", alias, caller.user_id, e)
            return _error(e.status_code if 400 <= e.status_code < 600 else 502, e.detail, "provider_error")
        usage.record(caller.user_id, alias, result.input_tokens, result.output_tokens)
        return {"id": cid, "object": "chat.completion", "created": int(time.time()), "model": alias,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": result.text},
                             "finish_reason": result.finish_reason}],
                "usage": {"prompt_tokens": result.input_tokens, "completion_tokens": result.output_tokens,
                          "total_tokens": result.input_tokens + result.output_tokens}}

    gen = providers.stream(route, req)
    # Pull the first item before answering, so a provider error becomes a proper HTTP error instead of a broken
    # stream.
    try:
        first = await anext(gen)
    except StopAsyncIteration:
        first = Result()
    except ProviderError as e:
        log.warning("provider error alias=%s user=%s: %s", alias, caller.user_id, e)
        return _error(e.status_code if 400 <= e.status_code < 600 else 502, e.detail, "provider_error")

    async def events():
        yield _chunk(cid, alias, {"role": "assistant"})
        item, final = first, None
        try:
            while True:
                if isinstance(item, Result):
                    final = item
                    break
                yield _chunk(cid, alias, {"content": item})
                item = await anext(gen)
        except StopAsyncIteration:
            pass
        except ProviderError as e:
            log.warning("provider error mid-stream alias=%s: %s", alias, e)
            yield f"data: {json.dumps({'error': {'message': e.detail, 'type': 'provider_error'}})}\n\n"
        final = final or Result()
        usage.record(caller.user_id, alias, final.input_tokens, final.output_tokens)
        yield _chunk(cid, alias, {}, final.finish_reason)
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
