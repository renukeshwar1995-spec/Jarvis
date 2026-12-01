"""Excel export + OneDrive upload for routine results.

The workbook is built entirely in memory (BytesIO) and streamed straight to the
associate's OneDrive via the MS Graph proxy. Nothing touches the pod's filesystem
(so exports are available from any device).
Files go only into  OneDrive/Jarvis/  using the associate's own token (Files.ReadWrite).
"""
from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from common.msgraph import graph_request

FOLDER = "Jarvis"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024 - 1024   # Graph simple PUT supports up to 4 MB
CHUNK = 320 * 1024 * 10                          # upload-session chunks must be multiples of 320 KiB
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_EXCEL_WORDS = re.compile(r"\b(excel|xlsx|spreadsheet|workbook|one ?drive)\b", re.I)


def wants_excel(text: str | None) -> bool:
    return bool(_EXCEL_WORDS.search(text or ""))


# ── markdown -> rows ─────────────────────────────────────────────────────

_MD_INLINE = [(re.compile(r"\*\*(.+?)\*\*"), r"\1"), (re.compile(r"(?<!\*)\*(?!\*)(.+?)\*"), r"\1"),
              (re.compile(r"`([^`]+)`"), r"\1"), (re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)"), r"\1 (\2)")]


def _clean(cell: str) -> str:
    s = cell.strip().replace("<br>", "\n").replace("<br/>", "\n")
    for rx, rep in _MD_INLINE:
        s = rx.sub(rep, s)
    return s.strip()


def parse_tables(markdown: str) -> list[dict]:
    """Every pipe table in the markdown -> [{'title': heading-or-None, 'header': [...], 'rows': [[...]]}]."""
    lines = (markdown or "").splitlines()
    tables, i, last_heading = [], 0, None
    is_row = lambda s: s.strip().startswith("|") and s.strip().endswith("|") and s.count("|") >= 2
    is_sep = lambda s: bool(re.match(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$", s))
    split = lambda s: [_clean(c) for c in s.strip().strip("|").split("|")]
    while i < len(lines):
        ln = lines[i]
        h = re.match(r"^\s*(?:#{1,6}\s+|\*\*)(.+?)(?:\*\*)?\s*$", ln)
        if h and not is_row(ln):
            last_heading = _clean(h.group(1))
        if is_row(ln) and i + 1 < len(lines) and is_sep(lines[i + 1]):
            header = split(ln)
            rows, i = [], i + 2
            while i < len(lines) and is_row(lines[i]):
                r = split(lines[i])
                rows.append((r + [""] * len(header))[:len(header)])
                i += 1
            tables.append({"title": last_heading, "header": header, "rows": rows})
            continue
        i += 1
    return tables


# ── workbook ─────────────────────────────────────────────────────────────

_HDR_FILL = PatternFill("solid", fgColor="0B3A66")
_HDR_FONT = Font(bold=True, color="FFFFFF")
_THIN = Side(style="thin", color="C9D6E3")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_DATE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$")


def _coerce(v: str):
    """Numbers and ISO dates become real Excel values so they sort and filter properly."""
    t = v.strip()
    if re.fullmatch(r"-?\d{1,15}", t) and not (len(t) > 1 and t.startswith("0")):
        return int(t)
    if re.fullmatch(r"-?\d{1,12}\.\d+", t):
        return float(t)
    if _DATE_RX.match(t):
        try:
            return datetime.fromisoformat(t.replace(" ", "T"))
        except ValueError:
            pass
    return v


def _safe_sheet_name(name: str, used: set) -> str:
    base = re.sub(r"\s+", " ", re.sub(r"[\[\]:*?/\\]", " ", name or "Sheet")).strip()[:28].strip() or "Sheet"
    n, k = base, 2
    while n.lower() in used:
        n, k = f"{base[:25]} ({k})", k + 1
    used.add(n.lower())
    return n


def build_workbook(title: str, markdown: str, meta: dict) -> tuple[bytes, int]:
    """Return (xlsx bytes, table row count). Falls back to a 'Result' sheet holding the text if there's no table."""
    tables = parse_tables(markdown)
    wb = Workbook()
    wb.remove(wb.active)
    used: set = set()
    total = 0
    for idx, t in enumerate(tables, 1):
        ws = wb.create_sheet(_safe_sheet_name(t["title"] or (title if len(tables) == 1 else f"Table {idx}"), used))
        ws.append(t["header"])
        for r in t["rows"]:
            ws.append([_coerce(c) for c in r])
        total += len(t["rows"])
        for c in ws[1]:
            c.fill, c.font, c.border = _HDR_FILL, _HDR_FONT, _BORDER
            c.alignment = Alignment(vertical="center", wrap_text=True)
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.border = _BORDER
                c.alignment = Alignment(vertical="top", wrap_text=True)
                if isinstance(c.value, datetime):
                    c.number_format = "yyyy-mm-dd hh:mm" if (c.value.hour or c.value.minute) else "yyyy-mm-dd"
        for ci, col in enumerate(ws.columns, 1):
            width = max(len(str(c.value or "")) for c in col)
            ws.column_dimensions[get_column_letter(ci)].width = max(10, min(60, width + 2))
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
    if not tables:  # no table in the output: keep the text so nothing is lost
        ws = wb.create_sheet("Result")
        ws.column_dimensions["A"].width = 120
        for line in (markdown or "").splitlines():
            ws.append([_clean(line)])
            ws.cell(ws.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    info = wb.create_sheet("About")
    for k, v in [("Report", title), ("Generated by", "Jarvis (Personal AI Assistant)"), *meta.items()]:
        info.append([k, v])
        info.cell(info.max_row, 1).font = Font(bold=True)
    info.column_dimensions["A"].width, info.column_dimensions["B"].width = 22, 90
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue(), total


# ── OneDrive upload ──────────────────────────────────────────────────────

def file_name(routine_name: str, tz_min: int) -> str:
    local = datetime.now(timezone.utc) + timedelta(minutes=tz_min)
    safe = re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|#%]+', " ", routine_name or "Jarvis report")).strip()[:80] or "Jarvis report"
    return f"{safe} - {local.strftime('%Y-%m-%d %H%M')}.xlsx"


# ID-addressed drive operations are used rather than nested path addressing
# ("me/drive/root:/Jarvis/x.xlsx:/content" -> 403 "not allowlisted for scope enforcement").
# So: find-or-create the Jarvis folder by ID, then upload as  items/{folder-id}:/{name}:/content.

class OneDriveError(Exception):
    """Upload failed; .user_message is safe to show the associate."""

    def __init__(self, user_message: str, detail: str = ""):
        super().__init__(detail or user_message)
        self.user_message = user_message


def _graph(request, method, path, **kw):
    return graph_request(request, method, path, ensure_connected=False, **kw)


def _jarvis_folder_id(request) -> str:
    kids = _graph(request, "GET", "me/drive/root/children",
                  params={"$select": "id,name,folder", "$top": "999"}).json().get("value", [])
    for k in kids:
        if k.get("folder") is not None and (k.get("name") or "").lower() == FOLDER.lower():
            return k["id"]
    made = _graph(request, "POST", "me/drive/root/children", headers={"Content-Type": "application/json"},
                  content=json.dumps({"name": FOLDER, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"}).encode())
    return made.json()["id"]


def _friendly(e: Exception) -> OneDriveError:
    msg = str(e)
    if "not allowlisted" in msg:
        return OneDriveError("The AI Launchpad Microsoft 365 proxy doesn't allow this OneDrive operation.", msg)
    if msg.startswith("[401]") or "session expired" in msg or "not connected" in msg:
        return OneDriveError("Your Microsoft 365 session expired. Click Reconnect in the sidebar.", msg)
    if msg.startswith("[403]"):
        return OneDriveError("OneDrive refused access. Reconnect Microsoft 365 and approve OneDrive access.", msg)
    if "quotaLimitReached" in msg or "insufficientStorage" in msg:
        return OneDriveError("Your OneDrive is full.", msg)
    return OneDriveError("OneDrive didn't accept the file. Please try again.", msg)


def upload_to_onedrive(request, name: str, data: bytes) -> dict:
    """Upload to OneDrive/Jarvis/<name> (folder auto-created). Uses an upload session above 4 MB."""
    try:
        folder_id = _jarvis_folder_id(request)
        target = f"me/drive/items/{folder_id}:/{quote(name)}:"
        if len(data) <= SIMPLE_UPLOAD_LIMIT:
            item = _graph(request, "PUT", f"{target}/content", content=data,
                          params={"@microsoft.graph.conflictBehavior": "rename"},
                          headers={"Content-Type": XLSX}).json()
        else:
            sess = _graph(request, "POST", f"{target}/createUploadSession", headers={"Content-Type": "application/json"},
                          content=json.dumps({"item": {"@microsoft.graph.conflictBehavior": "rename"}}).encode()).json()
            import httpx  # pre-authenticated, short-lived upload URL: must NOT carry our Authorization header
            item, total = {}, len(data)
            for start in range(0, total, CHUNK):
                chunk = data[start:start + CHUNK]
                r = httpx.put(sess["uploadUrl"], content=chunk, timeout=120, headers={
                    "Content-Length": str(len(chunk)), "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{total}"})
                r.raise_for_status()
                if r.status_code in (200, 201):
                    item = r.json()
    except OneDriveError:
        raise
    except Exception as e:
        raise _friendly(e) from e
    return {"name": item.get("name", name), "web_url": item.get("webUrl"),
            "download_url": item.get("@microsoft.graph.downloadUrl"), "size": item.get("size", len(data)),
            "folder": f"OneDrive/{FOLDER}"}
