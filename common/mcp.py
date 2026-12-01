"""Runtime MCP client: calls Jira/Confluence tools through an MCP gateway that you configure.

Configuration (.env):
    MCP_PROXY_URL  - base URL of an MCP gateway exposing ``POST {MCP_PROXY_URL}/api/v1/mcp/proxy/{server}/call`` and
                     ``.../tools`` (leave blank to keep Jira features on demo data)
    MCP_TOKEN      - bearer token for that gateway (optional)

With MCP_PROXY_URL blank every call raises ``MCPNotAvailableError``, which the Jira features treat as "not connected".

Usage::

    from common.mcp import mcp_call, MCPError, MCPOAuthRequired
    result = await mcp_call("jira", "get_issue", {"issue_id": "PROJ-1"}, request)
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

from common.tls import ca_verify

log = logging.getLogger(__name__)


def _resolve_proxy_url(proxy_url_override: str | None = None) -> str:
    """MCP gateway URL from the override (tests) or MCP_PROXY_URL; raises MCPNotAvailableError when unset."""
    url = (proxy_url_override or os.environ.get("MCP_PROXY_URL") or "").strip()
    if not url:
        raise MCPNotAvailableError("unconfigured")
    return url.rstrip("/")

_CERT_PATH = ca_verify()

_TOOL_CALL_TIMEOUT = 60.0   # MCP tools can be slow
_LIST_TIMEOUT = 15.0         # tool discovery should be fast


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class MCPError(Exception):
    """Raised when the MCP proxy returns an error or a tool call fails.

    Attributes:
        status_code: HTTP status code from the proxy (0 if unknown).
    """

    def __init__(self, message: str, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code


class MCPNotAvailableError(Exception):
    """Raised when no MCP gateway is configured (MCP_PROXY_URL is blank)."""

    def __init__(self, source_env: str = "unconfigured") -> None:
        super().__init__("Jira and Confluence integration isn't configured. Set MCP_PROXY_URL (and MCP_TOKEN) in .env.")
        self.source_env = source_env


class MCPOAuthRequired(MCPError):
    """Raised when Jira or Confluence OAuth grant has not been completed.

    ⛔ MANDATORY — your route handler MUST NOT swallow this exception.
    Return ``grant_url`` and ``server_key`` to the frontend and open the
    URL in a new browser window::

        window.open(exc.grant_url, '_blank')

    After the user approves access on the grant page, they
    return to the app and retry the action — it will now succeed.

    Attributes:
        grant_url: OAuth grant URL — MUST be opened via window.open(_blank).
        server_key: ``"jira"`` or ``"confluence"``.
    """

    def __init__(self, grant_url: str, server_key: str) -> None:
        super().__init__(
            f"OAuth grant required for '{server_key}'. "
            "⛔ MANDATORY: return grant_url to the frontend and open it via "
            "window.open(exc.grant_url, '_blank') — never swallow this error.",
            status_code=428,
        )
        self.grant_url = grant_url
        self.server_key = server_key


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class MCPClient:
    """Async MCP client — calls tools through the configured MCP gateway.

    Typical usage via module-level convenience functions::

        from common.mcp import mcp_call
        result = await mcp_call("jira", "get_issue", {"issue_id": "PROJ-1"}, request)

    Direct class usage::

        client = MCPClient().set_auth(request)
        result = await client.call("jira", "get_issue", {"issue_id": "PROJ-1"})
    """

    def __init__(self, proxy_url: str | None = None) -> None:
        self._proxy_url = _resolve_proxy_url(proxy_url)
        self._token: str = ""
        self._headers: dict[str, str] = {"Content-Type": "application/json",
                                         "X-App-ID": os.environ.get("APP_ID", "jarvis-local")}

    # ── Auth ──────────────────────────────────────────────────────────────────

    def set_auth(self, request_or_token: Any = None) -> "MCPClient":
        """Use an explicit token string if given; otherwise MCP_TOKEN from the environment."""
        if isinstance(request_or_token, str) and request_or_token.strip():
            tok = request_or_token.strip()
            self._token = tok[7:].strip() if tok.lower().startswith("bearer ") else tok
        return self

    def set_scheduler_auth(self) -> "MCPClient":
        return self

    def _active_token(self) -> str:
        return self._token or (os.getenv("MCP_TOKEN") or "").strip()

    def _auth_headers(self) -> dict[str, str]:
        """Build request headers with a lazily-resolved Authorization token.

        Called once per HTTP request — never caches the result so that token
        rotation is picked up automatically.
        """
        tok = self._active_token()
        return {**self._headers, **({"Authorization": f"Bearer {tok}"} if tok else {})}

    async def call(self, server_key: str, tool_name: str, arguments: dict) -> dict:
        """Call an MCP tool and return the parsed result dict.

        Handles SSE parsing and JSON-RPC unwrapping internally — callers
        receive a plain Python dict.

        Args:
            server_key: Registered server key (``"jira"`` or ``"confluence"``).
            tool_name: Name of the tool to call (e.g. ``"get_issue"``).
            arguments: Tool arguments dict.

        Returns:
            Parsed result dict from the MCP server.

        Raises:
            MCPOAuthRequired: OAuth grant required — open ``exc.grant_url`` in a new browser window.
            MCPError: Proxy error (401 auth, 403 guardrail, 502 upstream, tool error).
        """
        url = f"{self._proxy_url}/api/v1/mcp/proxy/{server_key}/call"
        body = {"tool_name": tool_name, "arguments": arguments}

        async with httpx.AsyncClient(verify=_CERT_PATH, timeout=_TOOL_CALL_TIMEOUT) as client:
            async with client.stream("POST", url, json=body, headers=self._auth_headers()) as resp:
                if resp.status_code == 428:
                    raw = await resp.aread()
                    try:
                        data = json.loads(raw)
                        detail = data.get("detail", {})
                        if isinstance(detail, dict) and detail.get("error") == "oauth_grant_required":
                            raise MCPOAuthRequired(
                                grant_url=detail["grant_url"],
                                server_key=detail.get("server_key", server_key),
                            )
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    raise MCPError(
                        "OAuth precondition not met (428) — grant_url missing from proxy response.",
                        status_code=428,
                    )

                if resp.status_code == 401:
                    raise MCPError(
                        "Authentication failed (401). Token may be expired.",
                        status_code=401,
                    )

                if not resp.is_success:
                    raw = await resp.aread()
                    try:
                        detail = json.loads(raw).get("detail", raw.decode(errors="replace"))
                    except Exception:  # noqa: BLE001
                        detail = raw.decode(errors="replace")
                    raise MCPError(str(detail), status_code=resp.status_code)

                # Collect and parse SSE lines
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload_str = line[5:].strip()
                    if not payload_str:
                        continue
                    try:
                        data = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue

                    if "error" in data:
                        msg = data["error"].get("message", "MCP tool error")
                        raise MCPError(msg)

                    if "result" in data:
                        content = data["result"].get("content", [])
                        if not content:
                            return {}
                        text = content[0].get("text", "")
                        # Strip markdown code block wrapper (```json...```)
                        inner = text.strip()
                        if inner.startswith("```json"):
                            inner = inner[7:]
                        elif inner.startswith("```"):
                            inner = inner[3:]
                        if inner.endswith("```"):
                            inner = inner[:-3]
                        inner = inner.strip()
                        if not inner:
                            return {}
                        try:
                            return json.loads(inner)
                        except json.JSONDecodeError:
                            # Non-JSON text result — return as-is
                            return {"text": text}

        raise MCPError(f"No result received from MCP server '{server_key}'")

    async def list_tools(self, server_key: str) -> list[dict]:
        """Fetch the tool catalogue for a server.

        Intended for build-time / dev use only — use this to discover
        available tools and their input schemas.  Do NOT call this in
        production hot-path routes.

        Args:
            server_key: Registered server key (``"jira"`` or ``"confluence"``).

        Returns:
            List of tool dicts, each with ``name``, ``description``,
            ``inputSchema``, etc.
        """
        url = f"{self._proxy_url}/api/v1/mcp/proxy/{server_key}/tools"

        async with httpx.AsyncClient(verify=_CERT_PATH, timeout=_LIST_TIMEOUT) as client:
            resp = await client.get(url, headers=self._auth_headers())

        if not resp.is_success:
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:  # noqa: BLE001
                detail = resp.text
            raise MCPError(str(detail), status_code=resp.status_code)

        data = resp.json()
        return data.get("result", {}).get("tools", [])

    async def list_servers(self) -> list[dict]:
        """List all MCP servers available through the proxy.

        Returns:
            List of dicts with ``server_key`` and ``description``.
        """
        url = f"{self._proxy_url}/api/v1/mcp/proxy/servers"

        async with httpx.AsyncClient(verify=_CERT_PATH, timeout=_LIST_TIMEOUT) as client:
            resp = await client.get(url, headers=self._auth_headers())

        if not resp.is_success:
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:  # noqa: BLE001
                detail = resp.text
            raise MCPError(str(detail), status_code=resp.status_code)

        return resp.json().get("servers", [])


# ---------------------------------------------------------------------------
# Module-level convenience functions (the public API)
# ---------------------------------------------------------------------------


def _get_client(request: Any) -> MCPClient:
    """Create a per-request client with auth resolved from the request.

    A new MCPClient is created per request so each request gets its own
    ``_headers`` dict — prevents token bleed between concurrent users.
    """
    return MCPClient().set_auth(request)


async def mcp_call(
    server_key: str,
    tool_name: str,
    arguments: dict,
    request: Any,
) -> dict:
    """Call an MCP tool and return the parsed result.

    Args:
        server_key: ``"jira"`` or ``"confluence"``.
        tool_name: Name of the tool to call.
        arguments: Tool arguments dict.
        request: Inbound HTTP request (FastAPI/Starlette) for token resolution.

    Returns:
        Parsed result dict from the MCP server.

    Raises:
        MCPOAuthRequired: OAuth grant required.
            ⛔ MANDATORY: catch this in your route and return ``grant_url`` to
            the frontend.  The frontend MUST open it via::

                window.open(exc.grant_url, '_blank')

        MCPError: Any other proxy or tool error.
    """
    try:
        return await _get_client(request).call(server_key, tool_name, arguments)
    except MCPOAuthRequired as exc:
        # ⛔ MANDATORY — do NOT swallow this exception.
        # Your route handler MUST return grant_url to the frontend.
        # The frontend MUST call: window.open(exc.grant_url, '_blank')
        # After the user grants access they can retry the action.
        log.warning(
            "[MCP] OAuth grant required: server=%s grant_url=%s — "
            "route MUST return grant_url to frontend; "
            "frontend MUST call window.open(grant_url, '_blank')",
            exc.server_key, exc.grant_url,
        )
        raise


async def mcp_list_tools(server_key: str, request: Any) -> list[dict]:
    """List available tools for a server. Build-time / dev use only.

    Args:
        server_key: ``"jira"`` or ``"confluence"``.
        request: Inbound HTTP request for token resolution.

    Returns:
        List of tool dicts with name, description, inputSchema.
    """
    return await _get_client(request).list_tools(server_key)


async def mcp_list_servers(request: Any) -> list[dict]:
    """List all MCP servers available through the proxy.

    Args:
        request: Inbound HTTP request for token resolution.

    Returns:
        List of dicts with server_key and description.
    """
    return await _get_client(request).list_servers()
