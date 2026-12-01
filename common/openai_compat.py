"""Minimal OpenAI-compatible chat client (replaces the internal LLM proxy for personal/local use).

Config (from .env / environment):
    LLM_API_KEY      - bearer token for the provider (may be blank for local servers like Ollama)
    LLM_BASE_URL     - e.g. https://api.openai.com/v1  or  http://localhost:11434/v1
    LLM_CHAT_FAMILY  - model name sent as "model" (e.g. gpt-4o-mini)

Same surface services/llm.py used: set_auth(), chat(), achat(), astream_chat(), and LLMProxyError.
"""
from __future__ import annotations

import json
import os
from typing import Any, AsyncIterator

import httpx

_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


class LLMProxyError(Exception):
    """Non-2xx response from the LLM endpoint (status_code 0 = not configured / unreachable)."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"[{status_code}] {detail}")


def _detail(resp_text: str) -> str:
    try:
        data = json.loads(resp_text)
        err = data.get("error", data)
        return err.get("message") if isinstance(err, dict) and err.get("message") else str(err)
    except Exception:
        return resp_text[:500]


class OpenAICompatClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None) -> None:
        self._base_url = (base_url or os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
        self._api_key = api_key if api_key is not None else os.environ.get("LLM_API_KEY", "")

    def set_auth(self, _request_or_token: Any = None) -> "OpenAICompatClient":
        """Kept for compatibility: auth comes from LLM_API_KEY, not the incoming request."""
        return self

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self._api_key:
            h["Authorization"] = f"Bearer {self._api_key}"
        return h

    @staticmethod
    def _body(family: str, messages: list[dict], system: str | None, temperature: float | None,
              max_tokens: int | None, top_p: float | None, stream: bool = False) -> dict[str, Any]:
        msgs = ([{"role": "system", "content": system}] if system else []) + list(messages)
        body: dict[str, Any] = {"model": family, "messages": msgs}
        if temperature is not None: body["temperature"] = temperature
        if max_tokens is not None: body["max_tokens"] = max_tokens
        if top_p is not None: body["top_p"] = top_p
        if stream: body["stream"] = True
        return body

    def _url(self) -> str:
        return f"{self._base_url}/chat/completions"

    @staticmethod
    def _content(data: dict) -> str:
        try:
            return data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError):
            return ""

    def chat(self, family: str, messages: list[dict], *, system: str | None = None,
             temperature: float | None = None, max_tokens: int | None = None, top_p: float | None = None) -> str:
        try:
            resp = httpx.post(self._url(), json=self._body(family, messages, system, temperature, max_tokens, top_p),
                              headers=self._headers(), timeout=_TIMEOUT)
        except httpx.HTTPError as e:
            raise LLMProxyError(0, f"LLM endpoint unreachable: {e}") from e
        if not resp.is_success:
            raise LLMProxyError(resp.status_code, _detail(resp.text))
        return self._content(resp.json())

    async def achat(self, family: str, messages: list[dict], *, system: str | None = None,
                    temperature: float | None = None, max_tokens: int | None = None,
                    top_p: float | None = None) -> str:
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
                resp = await c.post(self._url(), headers=self._headers(),
                                    json=self._body(family, messages, system, temperature, max_tokens, top_p))
        except httpx.HTTPError as e:
            raise LLMProxyError(0, f"LLM endpoint unreachable: {e}") from e
        if not resp.is_success:
            raise LLMProxyError(resp.status_code, _detail(resp.text))
        return self._content(resp.json())

    async def astream_chat(self, family: str, messages: list[dict], *, system: str | None = None,
                           temperature: float | None = None, max_tokens: int | None = None,
                           top_p: float | None = None) -> AsyncIterator[str]:
        body = self._body(family, messages, system, temperature, max_tokens, top_p, stream=True)
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
                async with c.stream("POST", self._url(), json=body, headers=self._headers()) as resp:
                    if not resp.is_success:
                        raise LLMProxyError(resp.status_code, _detail((await resp.aread()).decode(errors="replace")))
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == "[DONE]":
                            break
                        try:
                            delta = json.loads(payload)["choices"][0]["delta"].get("content") or ""
                        except (KeyError, IndexError, TypeError, json.JSONDecodeError):
                            continue
                        if delta:
                            yield delta
        except httpx.HTTPError as e:
            raise LLMProxyError(0, f"LLM endpoint unreachable: {e}") from e
