"""Offline snapshot of a ServiceNow dashboard: one self-contained .html file that opens in any browser.

The file holds the dashboard spec plus the incidents its widgets matched, read with the EXPORTER's own ServiceNow
access at export time. It renders and edits locally (paging, sorting, filters, chart types, layout) with the same
renderer as the live screen (static/snow-charts.js) and can save an edited copy of itself. It never calls back:
its Content-Security-Policy allows only its own inline script (by hash) and blocks every network request.

Data minimisation: only the fields the widgets show are kept (no descriptions, work notes, callers or sys_ids).
Incident data inside is internal; the file and the Jarvis export dialog both say so.
"""
from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from services import servicenow as snow
from services.snow_dashboards import clean_widget

STATIC = Path(__file__).resolve().parent.parent / "static"
VERSION = 1
MAX_INCIDENTS = 3000            # distinct incidents in one file (12 widgets x 500 rows is the theoretical worst case)
ROW_FIELDS = ("number", "short_description", "priority", "priority_code", "state", "assigned_to", "group",
              "category", "opened_at", "updated_at", "url")
_SAFE_URL = re.compile(r"^https://[a-z0-9.-]+\.service-now\.com/[^\s\"'<>]*$", re.I)
_PLACEHOLDER = re.compile(r"\{\{(TITLE|SCRIPT_HASH|CSS|DATA|SCRIPT)\}\}")


class SnapshotTooBig(snow.SnowError):
    """More incidents than one offline file should carry."""

    def __init__(self) -> None:
        super().__init__(f"This dashboard matches more than {MAX_INCIDENTS} incidents, too many for one offline file. "
                         "Narrow its filters (or lower \"Max incidents to read\") and try again.", 413,
                         "snapshot_too_big")


def _dataset_key(query: dict) -> str:
    return "d" + hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()[:12]


def _slim(row: dict) -> dict:
    out = {k: row.get(k) for k in ROW_FIELDS}
    if not _SAFE_URL.match(out.get("url") or ""):
        out["url"] = ""
    return out


def collect(token: str, spec: dict) -> dict:
    """Read every distinct widget query once (as the exporter) -> datasets + de-duplicated incidents."""
    widgets = [clean_widget(w) for w in spec["widgets"]]          # same cleaning as the live widget endpoint
    queries: dict[str, dict] = {}
    for w in widgets:
        w["dataset"] = _dataset_key(w["query"])
        queries.setdefault(w["dataset"], w["query"])
    with ThreadPoolExecutor(max_workers=min(4, len(queries)), thread_name_prefix="jarvis-snap") as pool:
        results = dict(zip(queries, pool.map(lambda q: snow.run_query(token, q), queries.values())))
    incidents: dict[str, dict] = {}
    datasets = {}
    for key, (rows, truncated) in results.items():
        for r in rows:
            incidents.setdefault(r["number"], _slim(r))
        datasets[key] = {"query": queries[key], "numbers": [r["number"] for r in rows], "truncated": truncated}
        if len(incidents) > MAX_INCIDENTS:
            raise SnapshotTooBig()
    return {"spec": {**spec, "widgets": widgets}, "datasets": datasets, "incidents": incidents}


def _json_for_html(data: dict) -> str:
    """JSON that is safe inside <script type="application/json">: no '<' (so no '</script>'), '>', '&' or JS
    line separators survive literally."""
    text = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
    for raw, safe in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(raw, safe)
    return text


def render(payload: dict) -> str:
    """Fill the snapshot template. Single-pass substitution, so text inside the data can never be re-expanded."""
    script = (STATIC / "snow-charts.js").read_text(encoding="utf-8") + "\n" + \
        (STATIC / "snow_snapshot.js").read_text(encoding="utf-8")
    css = (STATIC / "snow_snapshot.css").read_text(encoding="utf-8")
    if "</script" in script.lower() or "</style" in css.lower():
        raise ValueError("snapshot assets must not contain closing script/style tags")
    parts = {
        "TITLE": html.escape(payload["spec"].get("name") or "Dashboard"),
        "SCRIPT_HASH": base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode(),
        "CSS": css,
        "DATA": _json_for_html(payload),
        "SCRIPT": script,
    }
    template = (STATIC / "snow_snapshot.html").read_text(encoding="utf-8")
    return _PLACEHOLDER.sub(lambda m: parts[m.group(1)], template)


def filename(spec: dict, when: datetime) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (spec.get("name") or "dashboard").lower()).strip("-")[:50] or "dashboard"
    return f"{slug}-snapshot-{when:%Y-%m-%d-%H%M}.html"


def build(token: str, dashboard: dict, exporter: dict, meta: dict) -> tuple[str, str, dict]:
    """-> (html, filename, stats) for a saved dashboard ({dashboard_id, spec}) read with the exporter's token."""
    now = datetime.now(timezone.utc)
    data = collect(token, dashboard["spec"])
    payload = {"version": VERSION, "exported_at": now.isoformat(timespec="seconds"),
               "exported_by": exporter, "dashboard_id": dashboard["dashboard_id"], "meta": meta, **data}
    page = render(payload)
    stats = {"widgets": len(data["spec"]["widgets"]), "datasets": len(data["datasets"]),
             "incidents": len(data["incidents"]), "bytes": len(page.encode("utf-8"))}
    return page, filename(dashboard["spec"], now), stats
