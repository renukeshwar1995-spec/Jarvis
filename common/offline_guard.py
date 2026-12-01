"""DEMO_MODE network guard: keeps a personal/local run from contacting company services.

When DEMO_MODE=true (default when LOCAL_DEV=true), every outbound HTTP request made through httpx or urllib is
checked against an allowlist:
    * the host in LLM_BASE_URL (your OpenAI-compatible provider)
    * localhost / 127.0.0.1 / ::1
    * Microsoft sign-in + Graph (when JARVIS_CLIENT_ID or MS_GRAPH_TOKEN is set) and the Jarvis Gateway
    * integrations you have configured yourself: MCP_PROXY_URL,
      SERVICENOW_MCP_URL and OIDC_USERINFO_URL
    * any hosts listed in ALLOWED_HOSTS (comma-separated, optional)
Anything else is refused before a connection is opened. Integration code already treats a failed call as
"not connected" and falls back to the sample data in services/demo_data.py, so the app keeps working with demo content.
"""
from __future__ import annotations

import logging
import os
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import httpx

log = logging.getLogger("jarvis.offline_guard")
_installed = False


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def demo_mode() -> bool:
    if os.environ.get("DEMO_MODE") is not None:
        return _truthy(os.environ.get("DEMO_MODE"))
    return _truthy(os.environ.get("LOCAL_DEV"))


def _allowed_hosts() -> set[str]:
    hosts = {"localhost", "127.0.0.1", "::1"}
    urls = [os.environ.get("LLM_BASE_URL") or "https://api.openai.com/v1",
            os.environ.get("MCP_PROXY_URL"), os.environ.get("SERVICENOW_MCP_URL"), os.environ.get("OIDC_USERINFO_URL")]
    if (os.environ.get("MS_GRAPH_TOKEN") or "").strip() or (os.environ.get("JARVIS_CLIENT_ID") or "").strip():
        urls.append(os.environ.get("MS_GRAPH_BASE_URL") or "https://graph.microsoft.com/v1.0")
    if (os.environ.get("JARVIS_CLIENT_ID") or "").strip():          # Microsoft sign-in (Connect Microsoft 365)
        urls += ["https://login.microsoftonline.com", "https://login.live.com"]
    urls.append(os.environ.get("JARVIS_GATEWAY_URL"))               # Jarvis Gateway (the app's LLM endpoint)
    for url in urls:
        host = urlsplit(url or "").hostname
        if host:
            hosts.add(host.lower())
    hosts |= {h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()}
    return hosts


class BlockedHostError(httpx.ConnectError):
    """Raised instead of contacting a non-allowlisted host in DEMO_MODE (subclass of httpx.ConnectError, so the
    existing 'service unreachable' handling kicks in)."""


def _check(host: str | None, url: str) -> None:
    if (host or "").lower() not in _allowed_hosts():
        log.info("DEMO_MODE: blocked outbound request to %s", host)
        raise BlockedHostError(f"DEMO_MODE blocks outbound requests to {host} ({url.split('?')[0]})")


def install() -> None:
    """Patch httpx + urllib once. No-op unless DEMO_MODE is on."""
    global _installed
    if _installed or not demo_mode():
        return
    _installed = True

    orig_send, orig_asend = httpx.Client.send, httpx.AsyncClient.send

    def send(self, request, *a, **kw):
        _check(request.url.host, str(request.url))
        return orig_send(self, request, *a, **kw)

    async def asend(self, request, *a, **kw):
        _check(request.url.host, str(request.url))
        return await orig_asend(self, request, *a, **kw)

    httpx.Client.send, httpx.AsyncClient.send = send, asend

    orig_urlopen = urllib.request.urlopen

    def urlopen(url, *a, **kw):
        full = url.full_url if isinstance(url, urllib.request.Request) else str(url)
        try:
            _check(urlsplit(full).hostname, full)
        except BlockedHostError as e:
            raise urllib.error.URLError(str(e)) from e
        return orig_urlopen(url, *a, **kw)

    urllib.request.urlopen = urlopen
    print(f"[demo-mode] outbound HTTP limited to: {', '.join(sorted(_allowed_hosts()))}", flush=True)
