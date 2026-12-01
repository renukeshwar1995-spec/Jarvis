/* Offline viewer/editor for an exported Jarvis ServiceNow dashboard snapshot (built by services/snow_snapshot.py).
 * Runs from file:// with no network: the page's Content-Security-Policy blocks every request. Edits change only this
 * view of the frozen data; "Download updated copy" writes them into a new copy of this file. Charts and tables are
 * drawn by snow-charts.js (inlined just before this script), the same renderer as the live screen in Jarvis.
 * Keep this file free of closing script tags and HTML comment openers: it is inlined into a script element. */
(() => {
  const PRISTINE = "<!doctype html>\n" + document.documentElement.outerHTML;     // captured before anything is drawn
  const DATA_TAG = '<script id="snapshot-data" type="application/json">';
  const SCRIPT_END = "<" + "/script>";
  const SNAP = JSON.parse(document.getElementById("snapshot-data").textContent);
  const { esc, describeQuery, OPEN, TIME_GROUPS } = window.SnowCharts;
  const exportedMs = Date.parse(SNAP.exported_at) || Date.now();
  const C = window.SnowCharts.create({
    meta: () => SNAP.meta, now: () => exportedMs,
    truncatedHint: (d) => `This snapshot only includes the first ${d.loaded} incidents this widget matched when it was exported.`,
  });
  const M = () => C.meta();
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const clone = (o) => JSON.parse(JSON.stringify(o));
  const newId = () => Math.random().toString(36).slice(2, 12).padEnd(8, "0");
  const TYPE_LABEL = { kpi: "Number", bar: "Bar chart", pie: "Donut chart", line: "Trend line", table: "Table" };
  const when = new Date(exportedMs).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  const who = (SNAP.exported_by && (SNAP.exported_by.name || SNAP.exported_by.user_id)) || "a Jarvis user";
  const S = { spec: clone(SNAP.spec), draft: null, editing: false, dirty: false };
  const spec = () => (S.editing ? S.draft : S.spec);

  /* ---------- small UI helpers ---------- */
  function toast(msg, err = false) {
    const t = document.createElement("div"); t.className = "toast" + (err ? " err" : ""); t.textContent = msg;
    $("#toasts").appendChild(t); setTimeout(() => t.remove(), 5000);
  }
  function modal(title, html) { $("#modalTitle").textContent = title; $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); }
  function closeModal() { $("#modal").classList.add("hidden"); $("#modalBody").innerHTML = ""; }
  $("#modalClose").onclick = closeModal;
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
  window.addEventListener("beforeunload", (e) => { if (S.dirty || S.editing) { e.preventDefault(); e.returnValue = ""; } });

  /* ---------- data: the widget's saved incidents, narrowed by its filters ---------- */
  const incidentsOf = (key) => ((SNAP.datasets[key] || {}).numbers || []).map((n) => SNAP.incidents[n]).filter(Boolean);
  // same meaning as the live query: open = New/Assigned/Work in Progress/Pending/On Hold, anything else is closed
  function dataFor(w) {
    const ds = SNAP.datasets[w.dataset]; const q = w.query || {};
    const rows = incidentsOf(w.dataset).filter((r) =>
      (q.active !== true || OPEN.has(r.state)) && (q.active !== false || !OPEN.has(r.state))
      && (!(q.priorities || []).length || q.priorities.includes(r.priority_code))
      && (!(q.states || []).length || q.states.includes(r.state)));
    const d = { id: w.id, type: w.type, count: rows.length, truncated: !!(ds && ds.truncated), loaded: ds ? ds.numbers.length : 0,
      group_by: w.group_by || null };
    if (w.type === "table") d.rows = C.sortRows(rows, w.sort || "priority");
    else if (w.type !== "kpi") d.buckets = C.summarise(rows, w.group_by, w.top || 12);
    return d;
  }

  /* ---------- page ---------- */
  function render() {
    const sp = spec(); const ed = S.editing;
    const tools = ed
      ? `<button class="btn ghost" id="sAdd" type="button">+ Add widget</button><button class="btn" id="sDone" type="button">Done</button><button class="btn danger" id="sCancel" type="button">Cancel</button>`
      : `<button class="btn ghost" id="sEdit" type="button">Customise</button>${S.dirty ? `<button class="btn" id="sSave" type="button">Download updated copy</button>` : ""}<button class="btn ghost" id="sPrint" type="button">Print / PDF</button>`;
    $("#app").innerHTML = `
      <div class="snap-top"><span class="snap-brand">J.A.R.V.I.S.</span><span class="snap-tag">OFFLINE SNAPSHOT</span><span class="sub">ServiceNow dashboard</span></div>
      <div class="snap-warn" role="note"><span aria-hidden="true">&#9888;</span><span><b>Snapshot from ${esc(when)}.</b> Exported from Jarvis by ${esc(who)}: these are the incidents <i>their</i> ServiceNow access showed at that moment, and the numbers don't update. <b>Internal company data:</b> anyone with this file can read it. Share it only with people allowed to see these incidents.</span></div>
      <div class="panel">
        <div class="panel-h">
          <div class="sn-title">${ed ? `<input id="sName" maxlength="80" value="${esc(sp.name)}" aria-label="Dashboard name"><input id="sDesc" maxlength="300" placeholder="Description (optional)" value="${esc(sp.description || "")}" aria-label="Description">`
            : `<span class="ttl">${esc(sp.name)}</span>${sp.description ? `<span class="sub">${esc(sp.description)}</span>` : ""}`}</div>
          <div class="sn-actions snap-actions">${tools}</div>
        </div>
        ${ed ? `<p class="snap-edit-note">You're editing this file only. Click Done, then Download updated copy to keep the changes. The incidents can't be refreshed here: open the dashboard in Jarvis for live numbers.</p>` : ""}
        ${!ed && S.dirty ? `<p class="snap-edit-note">You've changed this snapshot. Download an updated copy to keep the changes; closing this tab loses them.</p>` : ""}
        <div class="sn-grid">${sp.widgets.map((w, i) => shell(w, i, sp.widgets.length)).join("")}</div>
      </div>
      <div class="snap-foot">"${esc(S.spec.name)}": ${Object.keys(SNAP.incidents).length} incidents exported ${esc(SNAP.exported_at)} (UTC)${SNAP.edited_at ? `, layout last edited ${esc(SNAP.edited_at)}` : ""}.<br>This file works offline and never connects to anything.</div>`;
    bind(sp);
    sp.widgets.forEach((w, i) => C.paint($(`.sn-w[data-i="${i}"] .sn-wb`), w, dataFor(w)));
  }

  function shell(w, i, n) {
    const edit = S.editing ? `<span class="sn-wtools">
        <button class="icon-btn" data-mv="-1" ${i === 0 ? "disabled" : ""} title="Move earlier" type="button">&#9664;</button>
        <button class="icon-btn" data-mv="1" ${i === n - 1 ? "disabled" : ""} title="Move later" type="button">&#9654;</button>
        <button class="icon-btn" data-ed="1" title="Edit widget" type="button">&#9998;</button>
        <button class="icon-btn danger-ic" data-rm="1" title="Remove widget" type="button">&#10005;</button></span>` : "";
    return `<div class="sn-w ${w.width === 2 ? "w2" : ""}" data-i="${i}">
      <div class="sn-wh"><div><div class="sn-wt">${esc(w.title)}</div><div class="sn-ws">${esc(describeQuery(w.query || {}))}</div></div>${edit}</div>
      <div class="sn-wb"></div></div>`;
  }

  function bind() {
    const on = (id, fn) => { const el = $("#" + id); if (el) el.onclick = fn; };
    on("sEdit", () => { S.draft = clone(S.spec); S.editing = true; render(); });
    on("sCancel", () => { S.draft = null; S.editing = false; render(); });
    on("sDone", () => { syncTitle(); S.spec = S.draft; S.draft = null; S.editing = false; S.dirty = true; render(); toast("Done. Download an updated copy to keep these changes."); });
    on("sAdd", () => {
      if (S.draft.widgets.length >= (M().max_widgets || 12)) { toast(`A dashboard can have up to ${M().max_widgets || 12} widgets.`, true); return; }
      syncTitle(); widgetEditor(null);
    });
    on("sSave", saveCopy);
    on("sPrint", () => window.print());
    $$(".sn-w").forEach((el) => {
      const i = +el.dataset.i;
      el.querySelector("[data-mv='-1']")?.addEventListener("click", () => move(i, -1));
      el.querySelector("[data-mv='1']")?.addEventListener("click", () => move(i, 1));
      el.querySelector("[data-ed]")?.addEventListener("click", () => { syncTitle(); widgetEditor(i); });
      el.querySelector("[data-rm]")?.addEventListener("click", () => {
        if (S.draft.widgets.length === 1) { toast("A dashboard needs at least one widget.", true); return; }
        syncTitle(); S.draft.widgets.splice(i, 1); render();
      });
    });
  }
  function syncTitle() {
    if (!S.editing) return; const n = $("#sName"), d = $("#sDesc");
    if (n) S.draft.name = n.value.trim() || S.spec.name; if (d) S.draft.description = d.value.trim();
  }
  function move(i, dir) { syncTitle(); const w = S.draft.widgets; const j = i + dir; if (j < 0 || j >= w.length) return; [w[i], w[j]] = [w[j], w[i]]; render(); }

  /* ---------- widget editor ---------- */
  function widgetEditor(i) {
    const isNew = i === null; const m = M(); const keys = Object.keys(SNAP.datasets);
    const w = isNew ? { id: newId(), title: "", type: "bar", width: 1, group_by: "priority", dataset: keys[0], query: clone(SNAP.datasets[keys[0]].query) }
      : clone(S.draft.widgets[i]);
    const opt = (v, label, sel) => `<option value="${esc(v)}" ${sel ? "selected" : ""}>${esc(label)}</option>`;
    const cols = w.columns && w.columns.length ? w.columns : m.default_columns;
    modal(isNew ? "Add widget" : "Edit widget", `<div class="form">
      <div><label for="wTitle">Title</label><input id="wTitle" maxlength="80" value="${esc(w.title)}" placeholder="e.g. Open P1-P3 by assignee"></div>
      <div class="sn-2"><div><label for="wType">Show as</label><select id="wType">${Object.entries(TYPE_LABEL).map(([k, l]) => opt(k, l, k === w.type)).join("")}</select></div>
        <div><label for="wWidth">Width</label><select id="wWidth">${opt(1, "Normal", w.width !== 2)}${opt(2, "Full width", w.width === 2)}</select></div></div>
      <div class="sn-2" id="wChartRow"><div><label for="wGroup">Group by</label><select id="wGroup"></select></div>
        <div id="wTopBox"><label for="wTop">Show the top</label><select id="wTop">${[5, 8, 10, 12, 15, 20].map((n) => opt(n, n, n === (w.top || 12))).join("")}</select></div></div>
      <div><label for="wData">Incidents</label><select id="wData">${keys.map((k) => opt(k, `${describeQuery(SNAP.datasets[k].query) || "All exported incidents"} (${SNAP.datasets[k].numbers.length})`, k === w.dataset)).join("")}</select></div>
      <div id="wFilters" class="form"></div>
      <div id="wTableOpts" class="form">
        <div class="sn-2"><div><label for="wSize">Rows per page</label><select id="wSize">${[10, 25, 50, 100].map((n) => opt(n, n, n === (w.page_size || 25))).join("")}</select></div>
          <div><label for="wSort">Default order</label><select id="wSort">${Object.entries(m.sorts).map(([k, l]) => opt(k, l, k === (w.sort || "priority"))).join("")}</select></div></div>
        <div><label>Columns</label><div class="sn-checks">${Object.entries(m.table_columns).map(([k, l]) => `<label><input type="checkbox" data-col="${esc(k)}" ${cols.includes(k) ? "checked" : ""}>${esc(l)}</label>`).join("")}</div></div>
      </div>
      <div class="sn-row"><button class="btn" id="wSave" type="button">${isNew ? "Add widget" : "Apply"}</button><button class="btn ghost" id="wCancel" type="button">Cancel</button></div>
    </div>`);

    const groups = () => {
      const type = $("#wType").value; const cur = $("#wGroup").value || w.group_by;
      const list = Object.entries(m.group_by).filter(([k]) => type !== "line" || TIME_GROUPS.has(k));
      const pick = list.some(([k]) => k === cur) ? cur : list[0][0];
      $("#wGroup").innerHTML = list.map(([k, l]) => opt(k, l, k === pick)).join("");
    };
    const filters = () => {
      const key = $("#wData").value; const rows = incidentsOf(key);
      const q = key === w.dataset ? (w.query || {}) : SNAP.datasets[key].query;
      const prios = [...new Map(rows.map((r) => [r.priority_code, r.priority])).entries()].sort((a, b) => a[0] - b[0]);
      const seen = new Set(rows.map((r) => r.state));
      const states = [...m.states.filter((s) => seen.has(s)), ...[...seen].filter((s) => !m.states.includes(s)).sort()];
      $("#wFilters").innerHTML = `
        <div><label for="wActive">Open or closed</label><select id="wActive">${opt("", "Both", q.active !== true && q.active !== false)}${opt("open", "Open only", q.active === true)}${opt("closed", "Closed / resolved only", q.active === false)}</select></div>
        <div><label>Priority (none ticked = all)</label><div class="sn-checks">${prios.map(([c, l]) => `<label><input type="checkbox" data-prio="${c}" ${(q.priorities || []).includes(c) ? "checked" : ""}>${esc(l || "P" + c)}</label>`).join("") || `<span class="muted">No incidents</span>`}</div></div>
        <div><label>State (none ticked = all)</label><div class="sn-checks">${states.map((s) => `<label><input type="checkbox" data-state="${esc(s)}" ${(q.states || []).includes(s) ? "checked" : ""}>${esc(s)}</label>`).join("") || `<span class="muted">No incidents</span>`}</div></div>
        <p class="muted">Filters narrow the incidents saved in this snapshot. They can't add incidents that weren't exported.</p>`;
    };
    const layout = () => {
      const t = $("#wType").value;
      $("#wChartRow").classList.toggle("hidden", t === "kpi" || t === "table");
      $("#wTopBox").classList.toggle("hidden", t === "line");
      $("#wTableOpts").classList.toggle("hidden", t !== "table");
      groups();
    };
    $("#wType").onchange = layout; $("#wData").onchange = filters;
    layout(); filters();
    $("#wCancel").onclick = closeModal;
    $("#wSave").onclick = () => {
      const type = $("#wType").value; const key = $("#wData").value; const orig = SNAP.datasets[key].query;
      const q = clone(key === w.dataset ? (w.query || {}) : orig);
      const act = $("#wActive").value;
      const pr = $$("[data-prio]:checked").map((x) => +x.dataset.prio); const st = $$("[data-state]:checked").map((x) => x.dataset.state);
      const set = (k, v) => { if (v === undefined || (Array.isArray(v) && !v.length)) delete q[k]; else q[k] = v; };
      set("active", act === "open" ? true : act === "closed" ? false : orig.active);      // "Both" = what was exported
      set("priorities", pr.length ? pr : orig.priorities);
      set("states", st.length ? st : orig.states);
      const out = { ...w, type, width: +$("#wWidth").value, dataset: key, query: q,
        title: $("#wTitle").value.trim() || TYPE_LABEL[type], group_by: type === "kpi" || type === "table" ? null : $("#wGroup").value };
      if (type === "table") {
        const picked = $$("[data-col]:checked").map((x) => x.dataset.col);
        Object.assign(out, { page_size: +$("#wSize").value, sort: $("#wSort").value, columns: picked.length ? picked : m.default_columns });
      }
      if (type === "bar" || type === "pie") out.top = +$("#wTop").value;
      if (isNew) S.draft.widgets.push(out); else S.draft.widgets[i] = out;
      delete C.pg[out.id];
      closeModal(); render();
    };
    $("#wTitle").focus();
  }

  /* ---------- save an edited copy of this file ---------- */
  function saveCopy() {
    const start = PRISTINE.indexOf(DATA_TAG); const end = start < 0 ? -1 : PRISTINE.indexOf(SCRIPT_END, start);
    if (end < 0) { toast("This browser changed the page, so a copy can't be built. Try another browser.", true); return; }
    const next = { ...SNAP, spec: S.spec, edited_at: new Date().toISOString().slice(0, 19) + "Z" };
    const json = JSON.stringify(next).replace(/</g, "\\u003c").replace(/>/g, "\\u003e").replace(/&/g, "\\u0026")
      .replace(/\u2028/g, "\\u2028").replace(/\u2029/g, "\\u2029");
    const out = (PRISTINE.slice(0, start + DATA_TAG.length) + json + PRISTINE.slice(end))
      .replace(/<title>[\s\S]*?<\/title>/, () => `<title>${esc(S.spec.name)} (snapshot)</title>`);
    const slug = (S.spec.name || "dashboard").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 50) || "dashboard";
    const url = URL.createObjectURL(new Blob([out], { type: "text/html;charset=utf-8" }));
    const a = document.createElement("a"); a.href = url; a.download = `${slug}-snapshot-${SNAP.exported_at.slice(0, 10)}-edited.html`;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
    S.dirty = false; render();
    toast(`Saved a copy with your changes. The incidents are still the ones from ${when}.`);
  }

  window.JarvisSnapshot = { state: S, data: SNAP };       // for troubleshooting from the browser console
  render();
})();
