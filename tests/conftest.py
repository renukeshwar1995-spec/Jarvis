"""Shared test setup: tests never read the developer's .env values for these, and never touch the real database."""
import os
import tempfile

# Set before app.py runs load_dotenv() (which never overrides variables that already exist).
os.environ["DEMO_MODE"] = "false"            # tests mock their own HTTP calls; the demo-mode network guard stays off
os.environ["JARVIS_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="jarvis-test-"), "test.db")
for var in ("MS_GRAPH_TOKEN", "MCP_PROXY_URL", "MCP_TOKEN", "OIDC_USERINFO_URL", "AUTH_TOKEN", "ACCESS_TOKEN",
            "KB_EDITORS", "LOCAL_USER_GROUPS"):
    os.environ[var] = ""
os.environ["LOCAL_USER_EMAIL"] = "me@example.com"
# Sample-org settings the tests are written against (fictional Contoso).
os.environ["ORG_DOMAINS"] = "contoso.com"
os.environ["JIRA_BASE_URL"] = "https://jira.contoso.com"
os.environ["SERVICENOW_INSTANCE_URL"] = "https://contoso.service-now.com"
os.environ["SERVICENOW_MCP_URL"] = "https://snow-mcp.contoso.test/mcp"
os.environ["SERVICENOW_ALLOW_WRITES"] = ""
