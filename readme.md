# Jarvis

A personal AI assistant web app (FastAPI + vanilla JS): chat and voice, a daily briefing, inbox triage, a task board,
routines, a knowledge base, and optional Microsoft 365, Jira and ServiceNow integrations.

It runs entirely on your own machine. Data is stored in a local SQLite file, AI calls go to any OpenAI-compatible API
you configure, and every integration is optional. Without one, that feature shows clearly-labelled demo data.

## Quick start

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt        # Windows  (macOS/Linux: venv/bin/pip ...)
copy .env.example .env                              # then fill in LLM_API_KEY
venv\Scripts\python.exe run_local.py                # http://127.0.0.1:8081
```

`run_local.py` restarts the server whenever you save a `.py` file (`JARVIS_RELOAD=0` turns that off; `JARVIS_PORT`
changes the port).

## Configuration (`.env`)

| Setting | What it does |
|---|---|
| `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_CHAT_FAMILY` | Any OpenAI-compatible chat API: OpenAI, Azure OpenAI, OpenRouter, or a local server such as Ollama (`http://localhost:11434/v1`) or LM Studio. `LLM_CHAT_FAMILY` is the model name. |
| `DEMO_MODE` | `true` (default): outbound HTTP is limited to the LLM host, localhost, the integrations you configure below, and `ALLOWED_HOSTS`. Everything else is refused. |
| `LOCAL_USER_*` | Who you are (email, name, title, location, country, groups). Jarvis runs as this single local user. |
| `KB_EDITORS` | Knowledge-base editors (defaults to `LOCAL_USER_EMAIL`). Editors see every feature and the admin page. |
| `ORG_DOMAINS` | Your organisation's email domains (e.g. `contoso.com`). Company-knowledge search trusts links only in mail from these senders. |
| `JARVIS_DB_PATH` | SQLite file (default `./data/jarvis.db`, git-ignored). |

### Optional integrations

| Integration | Settings | Notes |
|---|---|---|
| Microsoft 365 (mail, calendar, Teams, OneDrive, SharePoint search) | `MS_GRAPH_TOKEN` | A delegated Microsoft Graph access token, for example copied from [Graph Explorer](https://developer.microsoft.com/graph/graph-explorer) or issued by your own Entra ID app registration. Tokens expire after about an hour. |
| Jira | `JIRA_BASE_URL`, `MCP_PROXY_URL`, `MCP_TOKEN` | Jira tools are called through an MCP gateway (`POST {MCP_PROXY_URL}/api/v1/mcp/proxy/jira/call`). |
| ServiceNow | `SERVICENOW_INSTANCE_URL`, `SERVICENOW_MCP_URL`, `SERVICENOW_TOKEN`, `SERVICENOW_ALLOW_WRITES` | An MCP server exposing the `servicenow_incident_*` tools. A free ServiceNow developer instance works. Writes stay off unless `SERVICENOW_ALLOW_WRITES=true`. |
| Real sign-in | `OIDC_USERINFO_URL` | Put Jarvis behind your own identity provider. The caller's bearer token is checked against that OIDC userinfo endpoint, and its `memberOf`/`groups` drive feature access. |

## Project structure

```
app.py               FastAPI routes
run_local.py         local launcher with auto-reload
common/
  openai_compat.py   OpenAI-compatible LLM client
  db.py              SQLite persistence
  msgraph.py         Microsoft Graph client
  mcp.py             MCP gateway client (Jira)
  auth.py            optional bearer-token resolution
  offline_guard.py   DEMO_MODE outbound-request allowlist
  tls.py             CA settings (system store by default)
services/            features: agent, briefing, triage, knowledge, Jira, ServiceNow, payroll tools, voice...
static/              the web UI
tests/               pytest suite (venv\Scripts\python.exe -m pytest)
```
