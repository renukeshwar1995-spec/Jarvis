"""Full-screen dashboard page and offline dashboard snapshots.

The full-screen page is a data-free shell (every number comes from the /api/snow endpoints with the viewer's own
sign-in). A snapshot is a frozen, self-contained HTML file: read with the exporter's access, minimal fields, inert
offline (strict CSP, no network), hostile incident text kept as data, size-capped, and every export audited.
"""
import base64
import hashlib
import json
import re

import pytest

from services import servicenow as sn, snow_dashboards as sd, snow_snapshot as snap
from tests.test_servicenow import SPEC, _fresh, client, db, jarvis, rec  # noqa: F401  (fixtures + helpers)

# ── full-screen dashboard page ───────────────────────────────────────────────────────────────────────────────────────


def test_full_screen_page_is_the_dashboard_shell_with_icons_and_no_data(client):  # noqa: F811
    r = client.get("/dashboards/" + "ab12" * 8)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    page = r.text
    assert 'data-sn-mode="full"' in page and 'id="snBody"' in page and 'id="modal"' in page
    assert 'symbol id="i-edit"' in page and "<!--ICON_SPRITE-->" not in page          # sprite copied from index.html
    assert page.index("snow-shell.js") < page.index("snow-charts.js") < page.index("/static/servicenow.js")
    assert "INC" not in page                                                         # data only ever comes from the API


@pytest.mark.parametrize("bad", ["nope", "AB12" * 8, "ab1" * 10, "ab12" * 8 + "0"])
def test_full_screen_page_rejects_malformed_ids(client, bad):  # noqa: F811
    r = client.get("/dashboards/" + bad, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/#servicenow"


def test_main_page_loads_the_shared_renderer_first():
    page = (jarvis.BASE / "static" / "index.html").read_text(encoding="utf-8")
    assert page.index("/static/snow-charts.js") < page.index("/static/servicenow.js")


# ── offline snapshot ─────────────────────────────────────────────────────────────────────────────────────────────────

EVIL = "</script><script>alert(1)</script> <!-- & \u2028 \u2029 {{SCRIPT}}"


def _rows():
    a = sn.normalise(rec("INC55000001", prio=1))
    a["short_description"] = EVIL
    b = sn.normalise(rec("INC55000002", prio=3, state=6))
    b["url"] = "javascript:alert(1)"
    return [a, b]


def _spec():
    mine = {"scope": "assigned_to_me"}
    return sd.clean_spec({"name": "Team <b>&", "widgets": [
        {"type": "kpi", "query": mine}, {"type": "bar", "group_by": "priority", "query": mine},
        {"type": "table", "query": {**mine, "active": True}}]})


def _data_block(page):
    tag = '<script id="snapshot-data" type="application/json">'
    start = page.index(tag) + len(tag)
    return page[start:page.index("</script>", start)]


def test_snapshot_reads_each_query_once_and_keeps_only_shown_fields(monkeypatch):
    seen = []
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: seen.append(token) or (_rows(), True))
    data = snap.collect("exporter-token", _spec())
    assert seen == ["exporter-token", "exporter-token"]             # kpi + bar share one query, the table has its own
    widgets = data["spec"]["widgets"]
    assert widgets[0]["dataset"] == widgets[1]["dataset"] != widgets[2]["dataset"]
    assert set(data["datasets"]) == {w["dataset"] for w in widgets}
    assert all(ds["truncated"] and ds["numbers"] == ["INC55000001", "INC55000002"] for ds in data["datasets"].values())
    one = data["incidents"]["INC55000001"]
    assert set(one) == set(snap.ROW_FIELDS) and "assigned_to_user" not in one   # no user ids or unused fields
    assert one["url"].startswith("https://contoso.service-now.com/")
    assert data["incidents"]["INC55000002"]["url"] == ""                    # unsafe link dropped


def test_snapshot_file_is_inert_offline_and_escapes_incident_text(monkeypatch):
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: (_rows(), False))
    page, name, stats = snap.build("t", {"dashboard_id": "ab12" * 8, "spec": _spec()},
                                   {"name": "Alice", "user_id": "alice"}, jarvis._snow_meta())
    assert re.fullmatch(r"team-b-snapshot-\d{4}-\d{2}-\d{2}-\d{4}\.html", name)
    assert stats["incidents"] == 2 and stats["datasets"] == 2 and stats["bytes"] == len(page.encode())
    # one executable script, allowed by its hash; nothing may load from the network
    csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', page).group(1)
    assert "default-src 'none'" in csp and "connect-src" not in csp
    script = page[page.rindex("<script>") + len("<script>"):page.rindex("</script>")]
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{digest}'" in csp
    assert page.count("<script") - script.count("<script") == 2 and 'src="' not in page and "<link" not in page
    # hostile incident text stays data: it can't close the data block and survives the round trip intact
    raw = _data_block(page)
    assert "<" not in raw and "\u2028" not in raw and "{{SCRIPT}}" in raw
    payload = json.loads(raw)
    assert payload["incidents"]["INC55000001"]["short_description"] == EVIL
    assert payload["exported_by"] == {"name": "Alice", "user_id": "alice"} and payload["version"] == snap.VERSION
    assert payload["meta"]["group_by"]["priority"] == "Priority" and payload["dashboard_id"] == "ab12" * 8
    assert "<title>Team &lt;b&gt;&amp; (snapshot)</title>" in page


def test_snapshot_assets_are_safe_to_inline():
    for f in ("snow-charts.js", "snow_snapshot.js"):
        text = (snap.STATIC / f).read_text(encoding="utf-8").lower()
        assert "</script" not in text and "<!--" not in text, f
    assert "</style" not in (snap.STATIC / "snow_snapshot.css").read_text(encoding="utf-8").lower()


def test_snapshot_refuses_more_incidents_than_one_file_should_hold(monkeypatch):
    monkeypatch.setattr(snap, "MAX_INCIDENTS", 1)
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: (_rows(), False))
    with pytest.raises(snap.SnapshotTooBig) as e:
        snap.collect("t", _spec())
    assert e.value.status == 413 and e.value.code == "snapshot_too_big"


def test_export_uses_the_viewers_own_access_and_is_audited(client, monkeypatch):  # noqa: F811
    tokens = []
    monkeypatch.setattr(sn, "run_query", lambda token, q, fresh=False: tokens.append(token) or (_rows(), False))
    shared = sd.Dashboards(None, "bob").save(_spec())                 # someone else's dashboard, opened by link
    r = client.get(f"/api/snow/dashboards/{shared['dashboard_id']}/export",
                   headers={"Authorization": "Bearer alice-token"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert re.fullmatch(r'attachment; filename="team-b-snapshot-[\d-]+\.html"', r.headers["content-disposition"])
    assert r.headers["cache-control"] == "no-store" and set(tokens) == {"alice-token"}
    assert json.loads(_data_block(r.text))["exported_by"]["user_id"] == "alice"
    intent, target, approved, detail = client.audits[-1]
    assert (intent, target, approved) == ("snow_dashboard_exported", "Team <b>&", True) and detail["incidents"] == 2


def test_export_missing_dashboard_and_failures_are_reported_and_audited(client, monkeypatch):  # noqa: F811
    assert client.get("/api/snow/dashboards/" + "ab12" * 8 + "/export").status_code == 404
    did = client.post("/api/snow/dashboards", json={"spec": SPEC}).json()["dashboard_id"]

    def expired(token, q, fresh=False):
        raise sn.SnowError("Your ServiceNow sign-in expired.", 401, "auth")
    monkeypatch.setattr(sn, "run_query", expired)
    r = client.get(f"/api/snow/dashboards/{did}/export", headers={"Authorization": "Bearer t"})
    assert r.status_code == 401 and r.json()["message"] == "Your ServiceNow sign-in expired."
    assert client.audits[-1][:3] == ("snow_dashboard_exported", did, False)
