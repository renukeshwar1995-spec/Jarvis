/* Jira dashboards on the Dashboards screen: widget editor, widget subtitles, builder examples and the "allow Jarvis to
 * use Jira" prompt. servicenow.js owns the screen (tabs, save, AI edits, layout); this file only knows Jira's settings.
 * Data comes from POST /api/jira/widget, searched with the viewer's own Jira access (read-only). */
(() => {
  const A = () => window.JarvisApp;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (s) => A().esc(s);

  const TEMPLATES = [
    "Open issues assigned to me, by status and priority, with a list",
    "Issues I reported in the last 30 days, by status",
    "My project's current sprint: total, by status, by assignee, and a table",
    "Open bugs in my project by priority, how old they are, and a weekly trend",
  ];
  const WHO = { assigned_to_me: "assigned to me", reported_by_me: "reported by me", unassigned: "unassigned" };

  /** Short subtitle for a widget (mirrors jira_dashboards.describe). */
  function describe(q = {}) {
    if (q.jql) return "JQL: " + q.jql.slice(0, 120);
    const bits = [(q.projects || []).join(", ")];
    bits.push(q.who === "person" ? `assigned to ${q.person || ""}` : WHO[q.who] || "");
    if (q.status) bits.push(q.status === "open" ? "not done" : "done");
    ["types", "priorities", "labels"].forEach((k) => { if (q[k]?.length) bits.push(q[k].join("/")); });
    if (q.sprint) bits.push("current sprint");
    if (q.created_within_days) bits.push(`created in the last ${q.created_within_days} days`);
    if (q.text) bits.push(`"${q.text}"`);
    return bits.filter(Boolean).join(" | ");
  }

  const firstWidget = (newId) => ({ id: newId(), title: "Open issues assigned to me", type: "kpi", width: 1, query: { who: "assigned_to_me", status: "open" } });
  const blankSpec = (newId) => ({ kind: "jira", name: "My Jira issues", description: "", widgets: [firstWidget(newId)] });

  /* Jira not allowed yet (HTTP 428, error "oauth_grant_required"): open grant_url in a NEW window, explain, offer Retry.
   * Several widgets usually hit this at the same moment, so only one window opens. */
  let lastGrant = 0;
  const isGrant = (e) => e?.status === 428 || e?.data?.error === "oauth_grant_required";
  function grantPrompt(body, e, retry) {
    const url = /^https:\/\//i.test(e?.data?.grant_url || "") ? e.data.grant_url : "";
    if (url && Date.now() - lastGrant > 15000) { lastGrant = Date.now(); window.open(url, "_blank"); }
    body.innerHTML = `<div class="sn-err sn-grant"><span>Jarvis needs your permission to read Jira for you. Click <b>Allow</b> in the window that opened, then press Retry.</span>
      <span class="sn-grant-act">${url ? `<a class="btn ghost sm" href="${esc(url)}" target="_blank" rel="noopener">Open the Jira permission page</a>` : ""}<button class="btn sm" type="button">Retry</button></span></div>`;
    body.querySelector("button").onclick = retry;
  }
  function grantToast(e) {
    const url = /^https:\/\//i.test(e?.data?.grant_url || "") ? e.data.grant_url : "";
    if (url) window.open(url, "_blank");
    A().toast("Allow Jarvis to use Jira in the window that opened, then try again.", true);
  }

  /* Widget editor. ctx: { draft, meta (Jira labels from /api/snow/status), newId, clone, done(widgets changed) } */
  function editor(i, ctx) {
    const m = ctx.meta; const S = ctx.draft;
    const w = i === null ? { id: ctx.newId(), title: "", type: "bar", group_by: "status", width: 1, query: { who: "assigned_to_me", status: "open" } } : ctx.clone(S.widgets[i]);
    const q = w.query || {};
    const opt = (pairs, sel) => pairs.map(([v, l]) => `<option value="${esc(v)}" ${String(v) === String(sel ?? "") ? "selected" : ""}>${esc(l)}</option>`).join("");
    const checks = (id, all, chosen) => `<div class="sn-checks" id="${id}">${[...new Set([...all, ...(chosen || [])])].map((v) => `<label><input type="checkbox" value="${esc(v)}" ${(chosen || []).includes(v) ? "checked" : ""}/>${esc(v)}</label>`).join("")}</div>`;
    const TYPE_LABEL = { kpi: "Number", bar: "Bar chart", pie: "Donut chart", line: "Trend line", table: "Table" };
    A().modal(i === null ? "Add Jira widget" : "Edit Jira widget", `<div class="form sn-wform">
      <div><label>Title</label><input id="jwTitle" maxlength="80" value="${esc(w.title)}" placeholder="e.g. Open bugs by priority"/></div>
      <div class="sn-2"><div><label>Show as</label><select id="jwType">${opt(Object.entries(TYPE_LABEL), w.type)}</select></div>
        <div id="jwGroupBox"><label>Group by</label><select id="jwGroup"></select></div></div>
      <div class="sn-2"><div><label>Project key(s), comma separated</label><input id="jwProjects" maxlength="120" value="${esc((q.projects || []).join(", "))}" placeholder="e.g. SAPPR"/></div>
        <div><label>Whose issues</label><select id="jwWho">${opt(Object.entries(m.who), q.who || "anyone")}</select></div></div>
      <div class="sn-2"><div id="jwPersonBox"><label>Person's Jira user ID</label><input id="jwPerson" maxlength="60" value="${esc(q.person || "")}" placeholder="e.g. a0b12cd"/></div>
        <div><label>Done or not</label><select id="jwStatus">${opt([["", "Both"], ["open", "Not done"], ["done", "Done"]], q.status || "")}</select></div></div>
      <div><label>Issue types</label>${checks("jwTypes", m.types, q.types)}</div>
      <div><label>Priorities</label>${checks("jwPrio", m.priorities, q.priorities)}</div>
      <div class="sn-2"><div><label>Labels, comma separated</label><input id="jwLabels" maxlength="200" value="${esc((q.labels || []).join(", "))}"/></div>
        <div><label>Created in the last (days)</label><input id="jwDays" type="number" min="0" max="365" value="${esc(q.created_within_days || "")}" placeholder="any time"/></div></div>
      <div class="sn-2"><div><label>Text contains</label><input id="jwText" maxlength="120" value="${esc(q.text || "")}"/></div>
        <div><label class="sn-inline-check"><input type="checkbox" id="jwSprint" ${q.sprint === "current" ? "checked" : ""}/> Only issues in an open sprint</label></div></div>
      <details class="sn-adv" ${q.jql ? "open" : ""}><summary>Advanced: write the JQL yourself</summary>
        <textarea id="jwJql" maxlength="1000" placeholder='e.g. project = SAPPR AND fixVersion = "FY27 Q4"'>${esc(q.jql || "")}</textarea>
        <p class="muted">When filled in, this replaces every filter above.</p></details>
      <div class="sn-2"><div><label>Width</label><select id="jwWidth">${opt([["1", "Normal"], ["2", "Full row"]], w.width || 1)}</select></div>
        <div><label>Max issues to read</label><select id="jwMax">${opt([["100", "100 (fastest)"], ["300", "300"], ["500", "500 (slowest)"]], q.max_rows || 300)}</select></div></div>
      <div id="jwOpts"></div>
      <div class="row sn-row"><button class="btn" id="jwSave" type="button">${i === null ? "Add" : "Update"}</button><button class="btn ghost" id="jwCancel" type="button">Cancel</button></div>
    </div>`);
    const typeOpts = () => {
      const t = $("#jwType").value; const none = t === "kpi" || t === "table";
      $("#jwGroupBox").classList.toggle("hidden", none);
      const pairs = Object.entries(m.group_by).filter(([k]) => (t === "line" ? m.time_groups.includes(k) : t === "pie" ? !m.time_groups.includes(k) : true));
      $("#jwGroup").innerHTML = opt(pairs, pairs.some(([k]) => k === w.group_by) ? w.group_by : pairs[0]?.[0]);
      const cols = w.columns?.length ? w.columns : m.default_columns;
      $("#jwOpts").innerHTML = t === "table" ? `<div class="sn-2"><div><label>Rows per page</label><select id="jwPage">${opt([...new Set([10, 25, 50, 100, w.page_size || 25])].sort((a, b) => a - b).map((n) => [n, n]), w.page_size || 25)}</select></div>
          <div><label>Sort</label><select id="jwSort">${opt(Object.entries(m.sorts), w.sort || "updated")}</select></div></div>
        <div><label>Columns</label><div class="sn-checks" id="jwCols">${Object.entries(m.table_columns).map(([k, l]) => `<label><input type="checkbox" value="${k}" ${cols.includes(k) ? "checked" : ""} ${k === "key" ? "disabled" : ""}/>${esc(l)}</label>`).join("")}</div></div>`
        : t === "bar" || t === "pie" ? `<div class="sn-2"><div><label>Groups shown (the rest become "Other")</label><select id="jwTop">${opt([...new Set([5, 8, 12, 20, 30, w.top || 12])].sort((a, b) => a - b).map((n) => [n, n]), w.top || 12)}</select></div><div></div></div>` : "";
    };
    const whoOpts = () => $("#jwPersonBox").classList.toggle("hidden", $("#jwWho").value !== "person");
    $("#jwType").onchange = typeOpts; $("#jwWho").onchange = whoOpts; typeOpts(); whoOpts();
    $("#jwCancel").onclick = () => A().closeModal();
    $("#jwSave").onclick = () => {
      const list = (v) => v.split(",").map((x) => x.trim()).filter(Boolean);
      const nq = { who: $("#jwWho").value, max_rows: +$("#jwMax").value };
      const projects = list($("#jwProjects").value.toUpperCase()); if (projects.length) nq.projects = projects;
      if (nq.who === "person") { nq.person = $("#jwPerson").value.trim(); if (!nq.person) { A().toast("Enter the person's Jira user ID.", true); return; } }
      if ($("#jwStatus").value) nq.status = $("#jwStatus").value;
      const types = $$("#jwTypes input:checked").map((c) => c.value); if (types.length) nq.types = types;
      const prio = $$("#jwPrio input:checked").map((c) => c.value); if (prio.length) nq.priorities = prio;
      const labels = list($("#jwLabels").value); if (labels.length) nq.labels = labels;
      const days = parseInt($("#jwDays").value, 10); if (days > 0) nq.created_within_days = days;
      if ($("#jwText").value.trim()) nq.text = $("#jwText").value.trim();
      if ($("#jwSprint").checked) nq.sprint = "current";
      if ($("#jwJql").value.trim()) nq.jql = $("#jwJql").value.trim();
      if (!nq.jql && !projects.length && nq.who === "anyone") { A().toast("Pick a project key or whose issues, so the widget doesn't search all of Jira.", true); return; }
      const type = $("#jwType").value;
      const nw = { ...w, type, group_by: type === "kpi" || type === "table" ? null : $("#jwGroup").value, width: +$("#jwWidth").value, query: nq };
      delete nw.page_size; delete nw.sort; delete nw.columns; delete nw.top;
      if (type === "table") { nw.page_size = +$("#jwPage").value; nw.sort = $("#jwSort").value; nw.columns = ["key", ...$$("#jwCols input:checked").map((c) => c.value).filter((c) => c !== "key")]; }
      if (type === "bar" || type === "pie") nw.top = +$("#jwTop").value;
      nw.title = $("#jwTitle").value.trim() || (type === "kpi" ? "Jira issues" : `By ${(m.group_by[nw.group_by] || "issue").toLowerCase()}`);
      if (i === null) { if (S.widgets.length >= m.max_widgets) { A().toast(`Up to ${m.max_widgets} widgets per dashboard.`, true); return; } S.widgets.push(nw); }
      else S.widgets[i] = nw;
      A().closeModal(); ctx.done();
    };
  }

  window.JarvisJiraDash = { TEMPLATES, describe, blankSpec, editor, isGrant, grantPrompt, grantToast };
})();
