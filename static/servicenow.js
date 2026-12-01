/* JARVIS Dashboards screen (view id "servicenow"): personal dashboards of two separate kinds, never mixed:
 *   - ServiceNow incident dashboards, plus changes to the associate's OWN incidents;
 *   - Jira issue dashboards (spec.kind "jira"; Jira settings and editor live in jira-dash.js).
 * Every number on screen is fetched by the server with the viewer's own sign-in (their ServiceNow / Jira access).
 * Dashboards are saved specs, never saved data. Incident changes: form -> Preview (server checks ownership + ServiceNow
 * preflight) -> explicit Submit. Charts and tables are drawn by snow-charts.js (shared with exported snapshots).
 * Also runs on the full-screen page /dashboards/<id> (body data-sn-mode="full"): one dashboard, no Jarvis chrome. */
(() => {
  const A = () => window.JarvisApp;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (s) => A().esc(s);
  const api = (p, o) => A().api(p, o);
  const toast = (m, err, snd) => A().toast(m, err, snd);
  const clone = (o) => JSON.parse(JSON.stringify(o));
  const newId = () => Math.random().toString(36).slice(2, 12).padEnd(8, "0");
  const FULL = document.body.dataset.snMode === "full";
  const jarvisLink = (id) => `${location.origin}/#servicenow/${id}`;
  const fullLink = (id) => `${location.origin}/dashboards/${id}`;

  const S = { meta: null, list: [], current: null, draft: null, editing: false, teams: null, data: {}, loading: false,
    undo: [], lastApply: null, timer: null, builderKind: "snow" };
  const DATA_TTL = 120 * 1000;
  const C = window.SnowCharts.create({ meta: () => S.meta, incidentButton: true });
  const CJ = window.SnowCharts.create({ meta: () => S.meta?.jira, kind: "jira" });
  const JD = () => window.JarvisJiraDash;
  const isJira = (sp) => sp?.kind === "jira";
  const describeQuery = window.SnowCharts.describeQuery;
  const paint = (body, w, d) => (isJira(spec()) ? CJ : C).paint(body, w, d);
  const src = (sp) => (isJira(sp) ? "Jira" : "ServiceNow");
  const noun = (sp) => (isJira(sp) ? "issues" : "incidents");
  const TEMPLATES = [
    "Open incidents assigned to me, by priority, with a list",
    "My team's open incidents: total, P1-P3 count, by assignee, by age, and a table",
    "Incidents I raised in the last 30 days, by state",
    "Weekly trend of my team's incidents over the last 90 days, by category",
  ];
  const TYPE_LABEL = { kpi: "Number", bar: "Bar chart", pie: "Donut chart", line: "Trend line", table: "Table" };

  async function meta() { if (!S.meta) S.meta = await api("/api/snow/status"); return S.meta; }
  async function teams() { if (!S.teams) { try { S.teams = (await api("/api/snow/teams")).teams || []; } catch { S.teams = []; } } return S.teams; }

  /* ---------- screen ---------- */
  async function show(id) {
    const body = $("#snBody");
    try { await meta(); } catch (e) { body.innerHTML = `<div class="panel hud"><p class="muted">Dashboards are unavailable right now: ${esc(e.message)}</p></div>`; return; }
    if (FULL) return openDashboard(id);          // full-screen page: just this one dashboard
    await loadList();
    if (id) return openDashboard(id);
    if (S.draft && S.editing) return renderDashboard();
    if (S.current) return renderDashboard();
    if (S.list.length) return openDashboard(S.list[0].dashboard_id, { quiet: true });
    renderBuilder();
  }

  async function loadList() {
    if (FULL) return;
    try { S.list = (await api("/api/snow/dashboards")).dashboards || []; }
    catch (e) { S.list = []; toast("Couldn't load your dashboards: " + e.message, true); }
    renderTabs();
  }

  function renderTabs() {
    if (!$("#snTabs")) return;
    const cur = S.current?.dashboard_id;
    const unsavedFor = (kind) => (S.editing && !cur && (isJira(S.draft) ? "jira" : "snow") === kind
      ? `<button class="sn-tab on" type="button">${esc(S.draft?.name || "New dashboard")} <i>unsaved</i></button>` : "");
    const tab = (d) => `<button class="sn-tab ${d.dashboard_id === cur ? "on" : ""}" type="button" data-id="${esc(d.dashboard_id)}" title="${esc(d.description || d.name)}">${esc(d.name)}</button>`;
    // two separate groups: incident dashboards and Jira dashboards are never mixed
    const group = (kind, label) => {
      const tabs = S.list.filter((d) => (d.kind || "snow") === kind).map(tab).join("") + unsavedFor(kind);
      return tabs ? `<div class="sn-tabgroup" data-kind="${kind}"><span class="sn-tabgroup-l">${label}</span>${tabs}</div>` : "";
    };
    $("#snTabs").innerHTML = group("snow", "Incidents (ServiceNow)") + group("jira", "Jira")
      || `<span class="muted">No dashboards yet. Build your first one below.</span>`;
    $$("#snTabs [data-id]").forEach((b) => b.onclick = () => {
      if (S.editing && !confirm("Discard your unsaved changes?")) return;
      A().go("servicenow/" + b.dataset.id);
    });
  }

  async function openDashboard(id, opts = {}) {
    if (S.editing && S.current?.dashboard_id !== id) { S.editing = false; S.draft = null; }
    if (S.current?.dashboard_id === id) { renderTabs(); return renderDashboard(); }
    $("#snBody").innerHTML = `<div class="sn-grid"><div class="skeleton"></div><div class="skeleton"></div><div class="skeleton"></div></div>`;
    try {
      const d = await api(`/api/snow/dashboards/${encodeURIComponent(id)}`);
      S.current = { dashboard_id: d.dashboard_id, spec: d.spec, owner: d.owner };
    } catch (e) {
      if (FULL) return fullMessage(e.status === 404 ? "This dashboard doesn't exist any more." : `Couldn't open this dashboard: ${e.message}`);
      if (!opts.quiet) toast(e.message, true);
      S.current = null; renderTabs(); return S.list.length && opts.quiet ? null : renderBuilder();
    }
    renderTabs(); renderDashboard();
  }

  // full-screen page only: nothing to show here, point back to Jarvis
  function fullMessage(msg) {
    clearInterval(S.timer); document.title = "Dashboard | Jarvis";
    $("#snBody").innerHTML = `<div class="panel hud"><p>${esc(msg)}</p><p class="sn-row"><a class="btn sm" href="/#servicenow">Open my dashboards in Jarvis</a></p></div>`;
  }

  /* ---------- builder (new dashboard): pick the kind first; the two kinds are separate dashboards ---------- */
  function renderBuilder(prefill = "") {
    if (FULL) { location.href = "/#servicenow"; return; }
    clearInterval(S.timer);
    S.current = null; S.draft = null; S.editing = false; S.undo = []; S.lastApply = null; renderTabs();
    const jira = S.builderKind === "jira";
    const templates = jira ? JD().TEMPLATES : TEMPLATES;
    $("#snBody").innerHTML = `<div class="panel hud sn-builder">
      <div class="panel-h"><span class="ttl">Build a dashboard</span><span class="sub">Describe it in your own words. You can change everything afterwards.</span></div>
      <div class="seg sn-kind" role="tablist" aria-label="Dashboard type">
        <button type="button" data-kind="snow" class="${jira ? "" : "on"}" role="tab" aria-selected="${!jira}">ServiceNow incidents</button>
        <button type="button" data-kind="jira" class="${jira ? "on" : ""}" role="tab" aria-selected="${jira}">Jira issues</button></div>
      <div class="form"><textarea id="snPrompt" placeholder="${jira ? "e.g. Open SAPPR bugs by priority, the current sprint by status, and a list of my issues" : "e.g. My team's open P1-P3 incidents by assignee, how old they are, and a weekly trend"}">${esc(prefill)}</textarea></div>
      <div class="sn-templates">${templates.map((t) => `<button class="chip" type="button">${esc(t)}</button>`).join("")}</div>
      <div class="row sn-row"><button class="btn spark" id="snBuild" type="button"><svg><use href="#i-spark"/></svg>Build with Jarvis</button>
        <button class="btn ghost" id="snBlank" type="button"><svg><use href="#i-plus"/></svg>Start from scratch</button></div>
      <p class="muted sn-note"><svg><use href="#i-lock"/></svg>Dashboards are private to you. Each chart is read live from ${jira ? "Jira" : "ServiceNow"} with your own access, and nothing in ${jira ? "Jira" : "ServiceNow"} changes.</p>
    </div>`;
    $$(".sn-kind button").forEach((b) => b.onclick = () => { S.builderKind = b.dataset.kind; renderBuilder($("#snPrompt").value); });
    $$(".sn-templates .chip").forEach((c) => c.onclick = () => { $("#snPrompt").value = c.textContent; $("#snPrompt").focus(); });
    $("#snBuild").onclick = () => aiBuild($("#snPrompt").value, null, $("#snBuild"));
    $("#snBlank").onclick = () => {
      S.current = null; S.editing = true;
      S.draft = jira ? JD().blankSpec(newId)
        : { name: "My incidents", description: "", widgets: [{ id: newId(), title: "Open incidents assigned to me", type: "kpi", width: 1, query: { scope: "assigned_to_me", active: true } }] };
      renderTabs(); renderDashboard();
    };
    $("#snPrompt").focus();
  }

  async function aiBuild(prompt, current, btn) {
    prompt = (prompt || "").trim(); if (!prompt) { toast("Describe the dashboard first.", true); return; }
    const label = btn.innerHTML; btn.disabled = true; btn.innerHTML = "Designing...";
    const kind = current ? (isJira(current) ? "jira" : "snow") : S.builderKind;
    try {
      const r = await api("/api/snow/dashboards/draft", { method: "POST", body: { prompt, spec: current, kind } });
      if (r.teams?.length && !S.teams) S.teams = r.teams;
      const changes = r.changes || [];
      if (current && changes.length) { S.undo.push(clone(current)); if (S.undo.length > 10) S.undo.shift(); }
      S.draft = r.spec; S.editing = true; if (!current) { S.current = null; S.undo = []; }
      S.lastApply = current ? { changes, note: r.note || "" } : null;
      renderTabs(); renderDashboard();
      if (!current) toast("Here's a first version. Adjust anything, then Save.", false, "success");
      else if (changes.length) toast(`${changes.length} change${changes.length > 1 ? "s" : ""} applied. Check them, then Save.`, false, "success");
      else toast("Nothing was changed. See the note under the box.", true);
    } catch (e) { if (JD().isGrant(e)) JD().grantToast(e); else toast(e.message, true); btn.disabled = false; btn.innerHTML = label; }
  }

  function applyBox() {
    const a = S.lastApply; if (!a) return "";
    const list = a.changes.length ? `<ul>${a.changes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : "";
    return `<div class="sn-applied ${a.changes.length ? "" : "none"}" role="status">
      <div><b>${a.changes.length ? "Applied. Not saved yet:" : "Nothing was changed."}</b>${list}${a.note ? `<p>${esc(a.note)}</p>` : ""}</div>
      <div class="sn-applied-act">${S.undo.length ? `<button class="btn ghost sm" id="snUndo" type="button">Undo</button>` : ""}
        <button class="icon-btn sm" id="snApplyX" type="button" title="Dismiss"><svg><use href="#i-x"/></svg></button></div></div>`;
  }

  /* ---------- dashboard view / edit ---------- */
  const spec = () => (S.editing ? S.draft : S.current?.spec);


  function renderDashboard() {
    const sp = spec(); if (!sp) return renderBuilder();
    clearInterval(S.timer);
    if (!S.editing && sp.refresh_minutes) {
      S.timer = setInterval(() => {
        if (S.editing || spec() !== sp || !$("#view-servicenow")?.classList.contains("active") || document.hidden) return;
        sp.widgets.forEach((w) => loadWidget(w, true));
      }, sp.refresh_minutes * 60000);
    }
    const refreshSel = `<label class="sn-refsel">Auto-refresh <select id="snRefreshSel">${(S.meta?.refresh_options || [0, 5, 10, 15, 30, 60]).map((m) => `<option value="${m}" ${m === (sp.refresh_minutes || 0) ? "selected" : ""}>${m ? `every ${m} min` : "off"}</option>`).join("")}</select></label>`;
    const subLine = [sp.description, sp.refresh_minutes ? `Auto-refreshes every ${sp.refresh_minutes} min` : ""].filter(Boolean).join(" | ");
    const own = S.editing || S.current?.owner;
    const shared = S.current && !S.current.owner;
    const id = S.current?.dashboard_id;
    if (FULL) document.title = `${sp.name} | Jarvis`;
    const place = FULL ? `<a class="btn ghost sm" href="/#servicenow/${esc(id)}" title="Open this dashboard inside Jarvis"><svg><use href="#i-command"/></svg>Open in Jarvis</a>`
      : `<a class="btn ghost sm" href="/dashboards/${esc(id)}" target="_blank" rel="noopener" title="Open just this dashboard, full screen, in a new tab"><svg><use href="#i-ext"/></svg>Full screen</a>`;
    const exportBtn = isJira(sp) ? "" : `<button class="btn ghost sm" id="snExport" type="button" title="Save an offline HTML copy of this dashboard and its incidents"><svg><use href="#i-report"/></svg>Export snapshot</button>`;
    const tools = S.editing
      ? `<button class="btn ghost sm" id="snAddW" type="button"><svg><use href="#i-plus"/></svg>Add widget</button>
         <button class="btn sm" id="snSave" type="button">Save</button>
         <button class="btn danger sm" id="snCancel" type="button">${S.current ? "Cancel" : "Discard"}</button>`
      : `<button class="btn ghost sm" id="snRefresh" type="button" title="Fetch fresh numbers from ${src(sp)}"><svg><use href="#i-refresh"/></svg>Refresh</button>
         ${own ? `<button class="btn ghost sm" id="snEdit" type="button"><svg><use href="#i-edit"/></svg>Customise</button>
         <button class="btn ghost sm" id="snShare" type="button"><svg><use href="#i-ext"/></svg>Copy link</button>` : ""}
         ${place}${exportBtn}
         ${own ? `<button class="icon-btn danger-ic" id="snDelete" type="button" title="Delete this dashboard"><svg><use href="#i-trash"/></svg></button>`
         : `<button class="btn ghost sm" id="snCopy" type="button"><svg><use href="#i-plus"/></svg>Save a copy</button>`}`;
    $("#snBody").innerHTML = `<div class="panel hud sn-dash">
      <div class="panel-h sn-dash-h">
        <div class="sn-title">${S.editing ? `<input id="snName" maxlength="80" value="${esc(sp.name)}" aria-label="Dashboard name"/><div class="sn-inline sn-desc-row"><input id="snDesc" maxlength="300" placeholder="Description (optional)" value="${esc(sp.description || "")}" aria-label="Description"/>${refreshSel}</div>`
          : `<span class="ttl">${esc(sp.name)}</span><span class="sn-kindtag ${isJira(sp) ? "jira" : ""}">${isJira(sp) ? "Jira" : "ServiceNow"}</span>${subLine ? `<span class="sub">${esc(subLine)}</span>` : ""}`}</div>
        <div class="sn-actions">${tools}</div>
      </div>
      ${shared ? `<div class="sn-banner"><svg><use href="#i-eye"/></svg>Shared with you. You see only the ${noun(sp)} your own ${src(sp)} access allows. Save a copy to customise it.</div>` : ""}
      ${S.editing ? `<div class="sn-ai"><input id="snAsk" placeholder="Ask Jarvis to change anything, e.g. ${isJira(sp) ? "&quot;only bugs&quot;, &quot;add a P1 count&quot;, &quot;only the current sprint&quot;" : "&quot;show 50 rows per page&quot;, &quot;add a P1 count&quot;, &quot;only the last 14 days&quot;"}"/><button class="btn ghost sm" id="snAskBtn" type="button"><svg><use href="#i-spark"/></svg>Apply</button></div>${applyBox()}` : ""}
      <div class="sn-grid">${sp.widgets.map((w, i) => widgetShell(w, i, sp.widgets.length)).join("")}</div>
    </div>`;
    bindDashboard(sp);
    sp.widgets.forEach((w) => loadWidget(w));
  }

  function widgetShell(w, i, n) {
    const edit = S.editing ? `<span class="sn-wtools">
        <button class="icon-btn sm" data-mv="-1" ${i === 0 ? "disabled" : ""} title="Move earlier">&#9664;</button>
        <button class="icon-btn sm" data-mv="1" ${i === n - 1 ? "disabled" : ""} title="Move later">&#9654;</button>
        <button class="icon-btn sm" data-ed="1" title="Edit widget"><svg><use href="#i-edit"/></svg></button>
        <button class="icon-btn sm danger-ic" data-rm="1" title="Remove widget"><svg><use href="#i-x"/></svg></button></span>` : "";
    return `<div class="sn-w ${w.width === 2 ? "w2" : ""}" data-wid="${esc(w.id || "w" + i)}" data-i="${i}">
      <div class="sn-wh"><div><div class="sn-wt">${esc(w.title)}</div><div class="sn-ws">${esc(isJira(spec()) ? JD().describe(w.query || {}) : describeQuery(w.query || {}))}</div></div>${edit}</div>
      <div class="sn-wb"><div class="skeleton sm"></div></div></div>`;
  }

  function bindDashboard(sp) {
    const on = (id, fn) => { const el = $("#" + id); if (el) el.onclick = fn; };
    on("snRefresh", () => { S.data = {}; sp.widgets.forEach((w) => loadWidget(w, true)); });
    on("snEdit", () => { S.draft = clone(S.current.spec); S.editing = true; S.undo = []; S.lastApply = null; renderDashboard(); });
    on("snUndo", () => { if (!S.undo.length) return; S.draft = S.undo.pop(); S.lastApply = null; renderDashboard(); toast("Undone."); });
    on("snApplyX", () => { S.lastApply = null; $(".sn-applied")?.remove(); });
    on("snShare", async () => {
      const url = FULL ? fullLink(S.current.dashboard_id) : jarvisLink(S.current.dashboard_id);
      try { await navigator.clipboard.writeText(url); toast(`Link copied. Anyone who opens it sees only the ${noun(sp)} their own ${src(sp)} access allows.`); }
      catch { prompt("Copy this link:", url); }
    });
    on("snExport", () => exportSnapshot());
    on("snDelete", async () => {
      if (!confirm(`Delete the dashboard "${sp.name}"? This can't be undone.`)) return;
      try { await api(`/api/snow/dashboards/${encodeURIComponent(S.current.dashboard_id)}`, { method: "DELETE" });
        A().SFX.remove(); toast("Dashboard deleted."); S.current = null;
        if (FULL) { location.href = "/#servicenow"; return; }
        await loadList();
        if (S.list.length) A().go("servicenow/" + S.list[0].dashboard_id); else { history.replaceState({ view: "servicenow" }, "", "#servicenow"); renderBuilder(); } }
      catch (e) { toast(e.message, true); }
    });
    on("snCopy", async () => {
      const copy = clone(S.current.spec); copy.name = ("Copy of " + copy.name).slice(0, 80);
      await save(copy, null);
    });
    on("snAddW", () => widgetEditor(null));
    on("snSave", () => { syncTitle(); save(S.draft, S.current?.dashboard_id || null); });
    on("snCancel", () => {
      S.editing = false; S.draft = null; S.undo = []; S.lastApply = null;
      if (S.current) renderDashboard(); else if (S.list.length) A().go("servicenow/" + S.list[0].dashboard_id); else renderBuilder();
      renderTabs();
    });
    on("snAskBtn", () => { syncTitle(); aiBuild($("#snAsk").value, S.draft, $("#snAskBtn")); });
    const ask = $("#snAsk"); if (ask) ask.onkeydown = (e) => { if (e.key === "Enter") $("#snAskBtn").click(); };
    $$(".sn-w").forEach((el) => {
      const i = +el.dataset.i;
      el.querySelector("[data-mv='-1']")?.addEventListener("click", () => move(i, -1));
      el.querySelector("[data-mv='1']")?.addEventListener("click", () => move(i, 1));
      el.querySelector("[data-ed]")?.addEventListener("click", () => widgetEditor(i));
      el.querySelector("[data-rm]")?.addEventListener("click", () => {
        if (S.draft.widgets.length === 1) { toast("A dashboard needs at least one widget.", true); return; }
        syncTitle(); S.draft.widgets.splice(i, 1); renderDashboard();
      });
    });
  }

  function syncTitle() {
    if (!S.editing) return; const n = $("#snName"), d = $("#snDesc"), r = $("#snRefreshSel");
    if (n) S.draft.name = n.value.trim() || (isJira(S.draft) ? "My Jira issues" : "My incidents"); if (d) S.draft.description = d.value.trim(); if (r) S.draft.refresh_minutes = +r.value;
  }
  function move(i, dir) { syncTitle(); const w = S.draft.widgets; const j = i + dir; if (j < 0 || j >= w.length) return; [w[i], w[j]] = [w[j], w[i]]; renderDashboard(); }

  async function save(sp, id) {
    const btn = $("#snSave") || $("#snCopy"); if (btn) btn.disabled = true;
    try {
      const r = await api("/api/snow/dashboards", { method: "POST", body: { dashboard_id: id, spec: sp } });
      S.current = { dashboard_id: r.dashboard_id, spec: r.spec, owner: true }; S.draft = null; S.editing = false; S.undo = []; S.lastApply = null;
      toast("Dashboard saved.", false, "success"); await loadList();
      if (FULL) { if (location.pathname !== "/dashboards/" + r.dashboard_id) history.replaceState(null, "", "/dashboards/" + r.dashboard_id); }
      else if (location.hash.slice(1) !== "servicenow/" + r.dashboard_id) history.replaceState({ view: "servicenow/" + r.dashboard_id }, "", "#servicenow/" + r.dashboard_id);
      renderTabs(); renderDashboard();
    } catch (e) { toast(e.message, true); if (btn) btn.disabled = false; }
  }

  /* ---------- offline snapshot export (a frozen copy: warn first, the server audits it) ---------- */
  function exportSnapshot() {
    const id = S.current.dashboard_id; const name = spec().name;
    A().modal("Export a snapshot", `<div class="form sn-export">
      <p>Jarvis will save <b>${esc(name)}</b> as one HTML file that opens in any browser, even offline.</p>
      <ul class="sn-export-list">
        <li>It's a <b>snapshot</b> of the incidents right now. It doesn't update.</li>
        <li>It contains incident numbers, summaries, priority, state, team and assignee names, as <b>your</b> ServiceNow access sees them. Anyone with the file can read all of it, even without ServiceNow access.</li>
        <li>In the file you can page, sort, filter, change charts and rearrange widgets, then download an updated copy. Asking Jarvis for changes and live refresh only work here.</li>
        <li>The export is recorded in your Audit Trail.</li>
      </ul>
      <div class="sn-banner warn"><svg><use href="#i-alert"/></svg><span>Only share it with people who are allowed to see these incidents. Don't post it anywhere public.</span></div>
      <div class="row sn-row"><button class="btn" id="snExpGo" type="button"><svg><use href="#i-report"/></svg>Export</button><button class="btn ghost" id="snExpCancel" type="button">Cancel</button></div>
      <p class="muted" id="snExpMsg" role="status"></p></div>`);
    $("#snExpCancel").onclick = () => A().closeModal();
    $("#snExpGo").onclick = async () => {
      const go = $("#snExpGo"); go.disabled = true; go.textContent = "Preparing...";
      $("#snExpMsg").textContent = "Reading the incidents from ServiceNow with your access. This can take up to a minute.";
      try {
        const r = await fetch(`/api/snow/dashboards/${encodeURIComponent(id)}/export`, { credentials: "include" });
        if (!r.ok) { let m = `HTTP ${r.status}`; try { m = (await r.json()).message || m; } catch { /* not JSON */ } throw new Error(m); }
        const blob = await r.blob();
        const fn = ((r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || "dashboard-snapshot.html";
        const url = URL.createObjectURL(blob); const a = document.createElement("a");
        a.href = url; a.download = fn; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
        A().closeModal(); toast(`Snapshot saved as ${fn}. Share it only with people allowed to see these incidents.`, false, "success");
      } catch (e) {
        if (!go.isConnected) return;
        go.disabled = false; go.innerHTML = `<svg><use href="#i-report"/></svg>Try again`; $("#snExpMsg").textContent = e.message;
      }
    };
  }

  /* ---------- widget data + charts ---------- */
  const dataKey = (w) => JSON.stringify({ k: isJira(spec()) ? "jira" : "snow", t: w.type, g: w.group_by || null, q: w.query || {}, s: w.sort || null, n: w.top || null });


  async function loadWidget(w, fresh = false) {
    const el = $(`.sn-w[data-wid="${CSS.escape(w.id || "")}"]`) || $$(".sn-w")[spec().widgets.indexOf(w)];
    if (!el) return;
    const body = el.querySelector(".sn-wb"); const key = dataKey(w);
    const hit = S.data[key];
    if (hit && !fresh && Date.now() - hit.at < DATA_TTL) { paint(body, w, hit.d); return; }
    if (!body.querySelector(".sn-table")) body.innerHTML = `<div class="skeleton sm"></div>`;   // tables keep their page while refreshing
    const jira = isJira(spec());
    try {
      const d = await api(jira ? "/api/jira/widget" : "/api/snow/widget", { method: "POST", body: { widget: w, fresh } });
      S.data[key] = { at: Date.now(), d };
      if (el.isConnected) paint(body, w, d);
    } catch (e) {
      if (!el.isConnected) return;
      if (jira && JD().isGrant(e)) { JD().grantPrompt(body, e, () => loadWidget(w, true)); return; }   // Jira not allowed yet
      body.innerHTML = `<div class="sn-err"><span>${esc(e.message)}</span><button class="btn ghost sm" type="button">Retry</button></div>`;
      body.querySelector("button").onclick = () => loadWidget(w, true);
    }
  }

  // table rows: pencil -> the incident form for that number (ownership is checked server-side)
  document.addEventListener("click", (e) => { const b = e.target.closest("#view-servicenow [data-inc]"); if (b) openIncidentForm({ op: "notes", number: b.dataset.inc }); });

  /* ---------- widget editor ---------- */
  async function widgetEditor(i) {
    syncTitle();
    const m = await meta();
    if (isJira(S.draft)) return JD().editor(i, { draft: S.draft, meta: m.jira, newId, clone, done: renderDashboard });
    const w = i === null ? { id: newId(), title: "", type: "bar", group_by: "priority", width: 1, query: { scope: "assigned_to_me", active: true } } : clone(S.draft.widgets[i]);
    const q = w.query || {};
    const opt = (pairs, sel) => pairs.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(sel ?? "") ? "selected" : ""}>${esc(l)}</option>`).join("");
    A().modal(i === null ? "Add widget" : "Edit widget", `<div class="form sn-wform">
      <div><label>Title</label><input id="wTitle" maxlength="80" value="${esc(w.title)}" placeholder="e.g. Open P1-P3 by assignee"/></div>
      <div class="sn-2"><div><label>Show as</label><select id="wType">${opt(m.types.map((t) => [t, TYPE_LABEL[t] || t]), w.type)}</select></div>
        <div id="wGroupBox"><label>Group by</label><select id="wGroup"></select></div></div>
      <div class="sn-2"><div><label>Whose incidents</label><select id="wScope">${opt(Object.entries(m.scopes), q.scope)}</select></div>
        <div id="wScopeExtra"></div></div>
      <div class="sn-2"><div><label>Open or closed</label><select id="wActive">${opt([["", "Both"], ["true", "Open only"], ["false", "Closed / resolved only"]], q.active === undefined ? "" : String(q.active))}</select></div>
        <div><label>Opened in the last (days)</label><input id="wDays" type="number" min="0" max="365" value="${esc(q.opened_within_days || "")}" placeholder="any time"/></div></div>
      <div><label>Priorities</label><div class="sn-checks" id="wPrio">${[1, 2, 3, 4, 5].map((p) => `<label><input type="checkbox" value="${p}" ${(q.priorities || []).includes(p) ? "checked" : ""}/>P${p}</label>`).join("")}</div></div>
      <div><label>States</label><div class="sn-checks" id="wStates">${m.states.map((s) => `<label><input type="checkbox" value="${esc(s)}" ${(q.states || []).includes(s) ? "checked" : ""}/>${esc(s)}</label>`).join("")}</div></div>
      <div class="sn-2"><div><label>Category</label><input id="wCat" maxlength="60" value="${esc(q.category || "")}" placeholder="e.g. application"/></div>
        <div><label>Description contains</label><input id="wText" maxlength="120" value="${esc(q.text || "")}"/></div></div>
      <div class="sn-2"><div><label>Width</label><select id="wWidth">${opt([["1", "Normal"], ["2", "Full row"]], w.width || 1)}</select></div>
        <div><label>Max incidents to read</label><select id="wMax">${opt([["100", "100 (fastest)"], ["300", "300"], ["500", "500 (slowest)"]], q.max_rows || 300)}</select></div></div>
      <div id="wOpts"></div>
      <div class="row sn-row"><button class="btn" id="wSave" type="button">${i === null ? "Add" : "Update"}</button><button class="btn ghost" id="wCancel" type="button">Cancel</button></div>
    </div>`);
    const groupOpts = () => {
      const t = $("#wType").value; const timeOnly = t === "line"; const none = t === "kpi" || t === "table";
      $("#wGroupBox").classList.toggle("hidden", none);
      const pairs = Object.entries(m.group_by).filter(([k]) => (timeOnly ? m.time_groups.includes(k) : t === "pie" ? !m.time_groups.includes(k) : true));
      const cur = pairs.some(([k]) => k === w.group_by) ? w.group_by : pairs[0]?.[0];
      $("#wGroup").innerHTML = opt(pairs, cur);
      const cols = w.columns?.length ? w.columns : m.default_columns;
      $("#wOpts").innerHTML = t === "table" ? `<div class="sn-2"><div><label>Rows per page</label><select id="wPage">${opt([...new Set([10, 25, 50, 100, w.page_size || 25])].sort((a, b) => a - b).map((n) => [n, n]), w.page_size || 25)}</select></div>
          <div><label>Sort</label><select id="wSort">${opt(Object.entries(m.sorts), w.sort || "priority")}</select></div></div>
        <div><label>Columns</label><div class="sn-checks" id="wCols">${Object.entries(m.table_columns).map(([k, l]) => `<label><input type="checkbox" value="${k}" ${cols.includes(k) ? "checked" : ""} ${k === "number" ? "disabled" : ""}/>${esc(l)}</label>`).join("")}</div></div>`
        : t === "bar" || t === "pie" ? `<div class="sn-2"><div><label>Groups shown (the rest become "Other")</label><select id="wTop">${opt([...new Set([5, 8, 12, 20, 30, w.top || 12])].sort((a, b) => a - b).map((n) => [n, n]), w.top || 12)}</select></div><div></div></div>` : "";
    };
    const scopeExtra = async () => {
      const s = $("#wScope").value; const box = $("#wScopeExtra");
      if (s === "group") {
        box.innerHTML = `<label>Team(s), comma separated</label><input id="wGroups" list="snTeams" value="${esc((q.groups || []).join(", "))}" placeholder="exact assignment group name"/><datalist id="snTeams"></datalist>`;
        const t = await teams(); const dl = $("#snTeams"); if (dl) dl.innerHTML = t.map((g) => `<option value="${esc(g)}">`).join("");
        if (!$("#wGroups").value && t[0]) $("#wGroups").value = t[0];
      } else if (s === "person") box.innerHTML = `<label>Person's user ID</label><input id="wPerson" maxlength="60" value="${esc(q.person || "")}" placeholder="e.g. a0b12cd"/>`;
      else box.innerHTML = "";
    };
    $("#wType").onchange = groupOpts; $("#wScope").onchange = scopeExtra; groupOpts(); scopeExtra();
    $("#wCancel").onclick = () => A().closeModal();
    $("#wSave").onclick = () => {
      const scope = $("#wScope").value; const active = $("#wActive").value;
      const nq = { scope, max_rows: +$("#wMax").value };
      if (scope === "group") nq.groups = ($("#wGroups")?.value || "").split(",").map((x) => x.trim()).filter(Boolean);
      if (scope === "person") nq.person = ($("#wPerson")?.value || "").trim();
      if ((scope === "group" && !nq.groups.length) || (scope === "person" && !nq.person)) { toast(scope === "group" ? "Enter at least one team." : "Enter the person's user ID.", true); return; }
      if (active) nq.active = active === "true";
      const days = parseInt($("#wDays").value, 10); if (days > 0) nq.opened_within_days = days;
      const pr = $$("#wPrio input:checked").map((c) => +c.value); if (pr.length) nq.priorities = pr;
      const st = $$("#wStates input:checked").map((c) => c.value); if (st.length) nq.states = st;
      ["category", "text"].forEach((k, n) => { const v = $(n ? "#wText" : "#wCat").value.trim(); if (v) nq[k] = v; });
      const type = $("#wType").value;
      const nw = { ...w, type, group_by: type === "kpi" || type === "table" ? null : $("#wGroup").value, width: +$("#wWidth").value, query: nq };
      delete nw.page_size; delete nw.sort; delete nw.columns; delete nw.top;
      if (type === "table") { nw.page_size = +$("#wPage").value; nw.sort = $("#wSort").value; nw.columns = ["number", ...$$("#wCols input:checked").map((c) => c.value).filter((c) => c !== "number")]; }
      if (type === "bar" || type === "pie") nw.top = +$("#wTop").value;
      nw.title = $("#wTitle").value.trim() || (type === "kpi" ? "Incidents" : `By ${m.group_by[nw.group_by] || "incident"}`);
      if (i === null) { if (S.draft.widgets.length >= m.max_widgets) { toast(`Up to ${m.max_widgets} widgets per dashboard.`, true); return; } S.draft.widgets.push(nw); }
      else S.draft.widgets[i] = nw;
      A().closeModal(); renderDashboard();
    };
  }

  /* ---------- incident form: preview first, then explicit Submit ---------- */
  const OPS = { notes: "Add a note", assign: "Reassign", resolve: "Resolve", update: "Update", create: "New incident" };
  const IMPACT = [["", "Leave as is"], ["1", "1 - High"], ["2", "2 - Medium"], ["3", "3 - Low"]];
  const FORM = {
    create: [{ k: "short_description", l: "Short description", req: 1, max: 160 }, { k: "description", l: "Description", ta: 1 },
      { k: "assignment_group", l: "Team (assignment group)", req: 1, teams: 1 }, { k: "category", l: "Category", sel: "categories", req: 1 },
      { k: "subcategory", l: "Subcategory", sel: "subcategories" },
      { k: "u_ci_class_name", l: "Configuration item class", req: 1, def: "cmdb_ci_business_app", hint: "ServiceNow's internal class name, e.g. cmdb_ci_business_app" },
      { k: "impact", l: "Impact", opts: IMPACT }, { k: "urgency", l: "Urgency", opts: IMPACT }],
    notes: [{ k: "comments", l: "Comment (visible to the caller)", ta: 1 }, { k: "work_notes", l: "Work note (internal only)", ta: 1 }],
    update: [{ k: "short_description", l: "Short description", max: 160 }, { k: "description", l: "Description", ta: 1 },
      { k: "impact", l: "Impact", opts: IMPACT }, { k: "urgency", l: "Urgency", opts: IMPACT }],
    assign: [{ k: "assignee", l: "Assign to (user ID)", hint: "e.g. a0b12cd. Leave empty to only change the team." },
      { k: "assignment_group", l: "Team (assignment group)", teams: 1 }, { k: "work_notes", l: "Work note (why)", ta: 1 }],
    resolve: [{ k: "close_code", l: "Close code", sel: "close_codes", req: 1 }, { k: "u_resolution_type", l: "Resolution type", req: 1, hint: "e.g. Mitigated" },
      { k: "category", l: "Category", sel: "categories" }, { k: "subcategory", l: "Subcategory", sel: "subcategories", req: 1 },
      { k: "status_note", l: "Resolution notes (visible to the caller)", ta: 1, req: 1 }, { k: "close_notes", l: "Close notes (internal)", ta: 1 }],
  };
  const F = { op: "notes", number: "", prefill: {}, rel: null, choices: null, preview: null, key: "" };

  function openIncidentForm(o = {}) {
    if (!A()) return false;
    F.op = OPS[o.op] ? o.op : "notes"; F.number = (o.number || "").toUpperCase(); F.prefill = o.fields || {};
    F.rel = null; F.choices = null; F.preview = null; F.key = (crypto.randomUUID?.() || String(Date.now()));
    meta().then(renderForm).catch((e) => toast("ServiceNow is unavailable right now: " + e.message, true));
    return true;
  }

  function renderForm() {
    const writes = S.meta?.writes_enabled;
    A().modal("ServiceNow incident", `<div class="form sn-iform">
      <div class="seg sn-ops">${Object.entries(OPS).map(([k, l]) => `<button type="button" data-op="${k}" class="${k === F.op ? "on" : ""}">${l}</button>`).join("")}</div>
      ${writes ? "" : `<div class="sn-banner warn"><svg><use href="#i-alert"/></svg><span><b>Preview only for now.</b> Changing incidents from Jarvis is waiting for ServiceNow access approval. You can check a change here, then make it in ServiceNow.</span></div>`}
      <div id="snfNum" class="${F.op === "create" ? "hidden" : ""}"><label>Incident number</label>
        <div class="sn-inline"><input id="snfNumber" maxlength="15" placeholder="INC55869394" value="${esc(F.number)}"/><button class="btn ghost sm" id="snfCheck" type="button">Find</button></div>
        <div id="snfInc" class="sn-inc"></div></div>
      <div id="snfFields"></div>
      <div id="snfResult"></div>
      <div class="row sn-row"><button class="btn ghost" id="snfPreview" type="button"><svg><use href="#i-eye"/></svg>Preview</button>
        ${writes ? `<button class="btn spark" id="snfSubmit" type="button" disabled><svg><use href="#i-send"/></svg>Submit to ServiceNow</button>` : ""}</div>
      <p class="muted sn-note"><svg><use href="#i-shield"/></svg>${F.op === "create" ? "You'll be the caller on the new incident." : "Only incidents assigned to you or raised by you can be changed."} Every change is logged in your Audit Trail.</p>
    </div>`);
    $$(".sn-ops [data-op]").forEach((b) => b.onclick = () => { keep(); F.op = b.dataset.op; F.preview = null; renderForm(); });
    $("#snfCheck").onclick = () => findIncident();
    $("#snfNumber").onkeydown = (e) => { if (e.key === "Enter") findIncident(); };
    $("#snfPreview").onclick = doPreview;
    const sub = $("#snfSubmit"); if (sub) sub.onclick = doCommit;
    renderFields();
    if (F.op !== "create" && F.number && !F.rel) findIncident(); else if (F.rel) showRel();
    loadChoices();
  }

  function keep() { // carry typed values across op switches
    $$("#snfFields [data-k]").forEach((el) => { if (el.value) F.prefill[el.dataset.k] = el.value; });
    const n = $("#snfNumber"); if (n) F.number = n.value.trim().toUpperCase();
  }

  function renderFields() {
    const fields = FORM[F.op];
    $("#snfFields").innerHTML = fields.map((f) => {
      const v = F.prefill[f.k] ?? f.def ?? "";
      const lab = `<label>${esc(f.l)}${f.req ? " *" : ""}</label>`;
      if (f.ta) return `<div>${lab}<textarea data-k="${f.k}" maxlength="4000">${esc(v)}</textarea></div>`;
      if (f.opts) return `<div>${lab}<select data-k="${f.k}">${f.opts.map(([o, l]) => `<option value="${o}" ${String(o) === String(v) ? "selected" : ""}>${esc(l)}</option>`).join("")}</select></div>`;
      if (f.sel) return `<div>${lab}<select data-k="${f.k}" data-sel="${f.sel}"><option value="${esc(v)}">${esc(v || "Loading choices...")}</option></select></div>`;
      return `<div>${lab}<input data-k="${f.k}" maxlength="${f.max || 200}" value="${esc(v)}" ${f.teams ? 'list="snfTeams"' : ""} placeholder="${esc(f.hint || "")}"/></div>`;
    }).join("") + `<datalist id="snfTeams"></datalist>`;
    if (fields.some((f) => f.teams)) teams().then((t) => { const dl = $("#snfTeams"); if (dl) dl.innerHTML = t.map((g) => `<option value="${esc(g)}">`).join(""); });
    $$("#snfFields [data-k]").forEach((el) => el.addEventListener("input", resetPreview));
    const cat = $('#snfFields [data-k="category"]'); if (cat) cat.addEventListener("change", () => loadChoices(cat.value));
    fillChoices();
  }

  function resetPreview() { if (!F.preview) return; F.preview = null; $("#snfResult").innerHTML = `<p class="muted">Changed: preview again before submitting.</p>`; const s = $("#snfSubmit"); if (s) s.disabled = true; }

  async function loadChoices(category) {
    if (!FORM[F.op].some((f) => f.sel)) return;
    const num = F.op === "create" ? "" : F.rel?.incident?.number || "";
    if (F.op !== "create" && !num) return;     // existing incident: choices depend on it, wait for Find
    try { F.choices = await api(`/api/snow/choices?number=${encodeURIComponent(num)}&category=${encodeURIComponent(category || "")}`); }
    catch (e) { F.choices = { categories: [], subcategories: [], close_codes: [] }; toast("Couldn't load ServiceNow choices: " + e.message, true); }
    fillChoices(category);
  }

  function fillChoices(category) {
    if (!F.choices) return;
    $$("#snfFields [data-sel]").forEach((sel) => {
      const list = F.choices[sel.dataset.sel] || []; const k = sel.dataset.k;
      const cur = sel.value || F.prefill[k] || (k === "category" ? category || F.rel?.incident?.category || "" : "");
      const keepCur = cur && !list.includes(cur) && k !== "subcategory" ? [cur] : [];
      sel.innerHTML = `<option value="">${list.length ? "Choose..." : "No choices returned"}</option>` + [...keepCur, ...list].map((x) => `<option ${x === cur ? "selected" : ""}>${esc(x)}</option>`).join("");
    });
  }

  async function findIncident() {
    const n = $("#snfNumber").value.trim().toUpperCase(); F.number = n; const box = $("#snfInc");
    if (!n) { box.innerHTML = ""; return; }
    box.innerHTML = `<span class="muted">Looking up ${esc(n)}...</span>`; F.rel = null; resetPreview();
    try { F.rel = await api(`/api/snow/incidents/${encodeURIComponent(n)}`); showRel(); loadChoices(); }
    catch (e) { box.innerHTML = `<span class="sn-bad">${esc(e.message)}</span>`; }
  }

  function showRel() {
    const r = F.rel; const i = r.incident;
    const tag = r.assigned_to_me ? `<span class="sn-tag ok">Assigned to you</span>` : r.raised_by_me ? `<span class="sn-tag ok">Raised by you</span>` : `<span class="sn-tag bad">Not yours: can't be changed from Jarvis</span>`;
    $("#snfInc").innerHTML = `<div class="sn-inc-card"><a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.number)}</a> ${tag}
      <div>${esc(i.short_description)}</div><div class="muted">${esc(i.state)} | ${esc(i.priority)} | ${esc(i.group || "no team")} | ${esc(i.assigned_to || "unassigned")}</div></div>`;
    $("#snfPreview").disabled = !r.own;
  }

  function collect() {
    const out = {}; $$("#snfFields [data-k]").forEach((el) => { const v = el.value.trim(); if (v) out[el.dataset.k] = v; }); return out;
  }

  async function doPreview() {
    const btn = $("#snfPreview"); const res = $("#snfResult");
    if (F.op !== "create" && !F.rel?.own) { await findIncident(); if (!F.rel?.own) return; }
    btn.disabled = true; res.innerHTML = `<span class="muted">Checking with ServiceNow... nothing is changed.</span>`;
    try {
      F.preview = await api("/api/snow/incidents/preview", { method: "POST", body: { op: F.op, number: F.rel?.incident?.number || null, fields: collect() } });
      showPreview();
    } catch (e) { F.preview = null; res.innerHTML = `<div class="sn-banner bad"><svg><use href="#i-alert"/></svg><span>${esc(e.message)}</span></div>`; }
    btn.disabled = false;
  }

  function showPreview() {
    const p = F.preview, c = p.check || {}; const v = c.verdict || "proceed";
    const label = { proceed: ["ok", "Ready: ServiceNow's checks passed."], blocked: ["bad", "ServiceNow would refuse this as it is."], blocked_pending_ack: ["warn", "ServiceNow needs you to confirm something first."] }[v] || ["warn", v];
    const notes = [];
    if (c.error) notes.push(c.error);
    Object.values(c).forEach((x) => { if (x && typeof x === "object" && !Array.isArray(x) && x.message && x.status !== "ok") notes.push(x.message); });
    if (c.predicted_transition?.reason && c.predicted_transition.will_transition === false && F.op !== "create") notes.push(c.predicted_transition.reason);
    if (c.duplicate_risk && c.duplicate_risk !== "none") notes.push(c.duplicate_recommendation || "Possible duplicate incidents exist.");
    const acks = (c.needs_ack || []).map((a) => `<label class="sn-ack"><input type="checkbox" data-ack="${esc(a)}"/>${esc(a.replace("acknowledge_", "I understand: ").replace(/_/g, " "))}</label>`);
    if (F.op === "create" && c.duplicate_risk && c.duplicate_risk !== "none") acks.push(`<label class="sn-ack"><input type="checkbox" data-dup="1"/>Create it anyway (not a duplicate)</label>`);
    const changes = Object.entries(p.fields || {}).map(([k, val]) => `<li><b>${esc(k.replace(/^u_/, "").replace(/_/g, " "))}:</b> ${esc(val)}</li>`).join("");
    $("#snfResult").innerHTML = `<div class="sn-banner ${label[0]}"><svg><use href="#i-${label[0] === "ok" ? "shield" : "alert"}"/></svg><span>${esc(label[1])}</span></div>
      <div class="sn-preview"><div class="muted">${esc(OPS[p.op])}${p.number ? " | " + esc(p.number) : ""}</div><ul>${changes}</ul>
      ${notes.length ? `<ul class="sn-notes">${notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}${acks.join("")}</div>
      ${p.writes_enabled ? "" : `<p class="muted">Submitting from Jarvis isn't switched on yet.${p.incident ? ` <a href="${esc(p.incident.url)}" target="_blank" rel="noopener">Open ${esc(p.number)} in ServiceNow</a>` : ""}</p>`}`;
    const sub = $("#snfSubmit"); if (!sub) return;
    const ready = () => { sub.disabled = v === "blocked" || $$("#snfResult [data-ack]").some((x) => !x.checked) || $$("#snfResult [data-dup]").some((x) => !x.checked); };
    $$("#snfResult input[type=checkbox]").forEach((x) => x.onchange = ready); ready();
  }

  async function doCommit() {
    const p = F.preview; if (!p) return; const sub = $("#snfSubmit");
    const acks = Object.fromEntries($$("#snfResult [data-ack]").map((x) => [x.dataset.ack, x.checked]));
    const override = $$("#snfResult [data-dup]").some((x) => x.checked);
    sub.disabled = true; sub.innerHTML = "Submitting...";
    try {
      const r = await api("/api/snow/incidents/commit", { method: "POST", body: { op: p.op, number: p.number, fields: p.fields, acks, idempotency_key: F.key, override_duplicates: override } });
      S.data = {};      // dashboards show fresh numbers next time
      $("#snfResult").innerHTML = `<div class="sn-banner ok"><svg><use href="#i-shield"/></svg><span>Done: ${esc(r.number || "")} ${p.op === "create" ? "created" : "updated"} in ServiceNow. ${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">Open it</a>` : ""}</span></div>`;
      sub.remove(); $("#snfPreview").disabled = true;
      toast(`${r.number || "Incident"} ${p.op === "create" ? "created" : "updated"} in ServiceNow.`, false, "success");
    } catch (e) {
      sub.innerHTML = `<svg><use href="#i-send"/></svg>Submit to ServiceNow`; sub.disabled = false;
      $("#snfResult").insertAdjacentHTML("afterbegin", `<div class="sn-banner bad"><svg><use href="#i-alert"/></svg><span>${esc(e.message)} Nothing was changed.</span></div>`);
    }
  }

  /* ---------- header buttons ---------- */
  const bind = (sel, fn) => { const el = $(sel); if (el) el.onclick = fn; };
  bind("#snNewDashBtn", () => { if (S.editing && !confirm("Discard your unsaved changes?")) return; history.replaceState({ view: "servicenow" }, "", "#servicenow"); renderBuilder(); });
  bind("#snCreateBtn", () => openIncidentForm({ op: "create" }));
  bind("#snIncidentBtn", () => openIncidentForm({ op: "notes" }));
  bind("#snJiraTicketBtn", () => { if (!A().openJiraTicket?.()) toast("The Jira ticket form isn't available right now. Try again in a moment.", true); });

  window.JarvisSNOW = { show, openIncidentForm };
  if (FULL) {
    window.addEventListener("beforeunload", (e) => { if (S.editing) { e.preventDefault(); e.returnValue = ""; } });
    show(decodeURIComponent(location.pathname.split("/").filter(Boolean).pop() || ""));
  }
})();
