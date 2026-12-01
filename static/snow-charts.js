/* Shared dashboard renderer: KPI, bar, donut, trend and paged/sortable table widgets, for ServiceNow incidents and
 * (create({kind: "jira"})) Jira issues.
 * Used by the live Dashboards screen (servicenow.js, data from the server) and by exported snapshot files
 * (snow_snapshot.js, data inside the file), so both look and behave the same. Plain HTML/CSS/SVG: no dependencies and
 * no network. summarise() and sortRows() mirror services/servicenow.py (summarise, table_rows) for offline use. */
(() => {
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const PALETTE = ["#3fd8ff", "#ffc220", "#2fe39a", "#a78bfa", "#ff9f43", "#f472b6", "#7ee8d0", "#0a8fd6", "#facc15", "#94a3b8", "#22d3ee", "#ff4d6d", "#64748b"];
  const PRIO = { "1 - Critical": "#ff4d6d", "2 - High": "#ff9f43", "3 - Moderate": "#ffc220", "3 - Medium": "#ffc220", "4 - Low": "#3fd8ff", "5 - Very Low": "#7f9bb5" };
  const STATE_C = { New: "#a78bfa", Assigned: "#3fd8ff", "Work in Progress": "#ffc220", Pending: "#ff9f43", "On Hold": "#f472b6", Resolved: "#2fe39a", Closed: "#64748b", Canceled: "#94a3b8" };
  // "Open" everywhere in Jarvis (filters, age, ordering) = servicenow.OPEN_STATES; Resolved counts as closed.
  const OPEN = new Set(["New", "Assigned", "Work in Progress", "Pending", "On Hold"]);
  const AGE = [["< 1 day", 1], ["1-3 days", 3], ["3-7 days", 7], ["1-4 weeks", 30], ["> 30 days", 1e9]];
  const TIME_GROUPS = new Set(["opened_day", "opened_week", "opened_month"]);
  const DEFAULTS = {
    states: ["New", "Assigned", "Work in Progress", "Pending", "On Hold", "Resolved", "Closed", "Canceled"],
    group_by: { state: "State", priority: "Priority", assigned_to: "Assignee", group: "Team", category: "Category", opened_day: "Opened (day)", opened_week: "Opened (week)", opened_month: "Opened (month)", age: "Age of open incidents" },
    table_columns: { number: "Number", summary: "Summary", priority: "Priority", state: "State", assignee: "Assignee", group: "Team", category: "Category", opened: "Opened", updated: "Updated" },
    default_columns: ["number", "summary", "priority", "state", "assignee", "opened"],
    sorts: { priority: "Open first, highest priority", newest: "Newest first", oldest: "Oldest first", updated: "Recently updated", state: "By state", assignee: "By assignee" },
  };
  const PAGE_SIZES = [10, 25, 50, 100];
  const WRAP_COLS = new Set(["assignee", "group", "category", "reporter", "sprint", "labels"]);
  const JPRIO = { P1: "#ff4d6d", P2: "#ff9f43", P3: "#ffc220", P4: "#3fd8ff", P5: "#7f9bb5" };   // Jira priorities
  // only ServiceNow and Jira links become clickable (*.service-now.com, *.atlassian.net, jira.<company>)
  const safeUrl = (u) => (/^https:\/\/([a-z0-9.-]+\.service-now\.com|[a-z0-9-]+\.atlassian\.net|jira\.[a-z0-9.-]+)\/[^\s"'<>]*$/i.test(u || "") ? u : "");
  const time = (iso) => { const t = Date.parse(iso || ""); return Number.isNaN(t) ? 0 : t; };

  function describeQuery(q = {}) {
    const who = { assigned_to_me: "Assigned to me", raised_by_me: "Raised by me", my_reports: "My direct reports",
      group: (q.groups || []).join(", "), person: "Assigned to " + (q.person || "") }[q.scope] || "";
    const bits = [who];
    if (q.active === true) bits.push("open"); if (q.active === false) bits.push("closed/resolved");
    if (q.states?.length) bits.push(q.states.join("/"));
    if (q.priorities?.length) bits.push("P" + q.priorities.join(",P"));
    if (q.opened_within_days) bits.push(`last ${q.opened_within_days} days`);
    if (q.category) bits.push(q.category); if (q.application) bits.push(q.application);
    if (q.text) bits.push(`"${q.text}"`);
    return bits.filter(Boolean).join(" | ");
  }

  /** opts.meta(): label tables (server /api/snow/status or the snapshot's copy); opts.now(): "now" in ms (a snapshot
   *  passes its export time so "3h ago" and age buckets stay true); opts.incidentButton: per-row pencil (live only).
   *  opts.kind "jira": Jira issue rows (services/jira_dashboards.py) instead of ServiceNow incidents. */
  function create(opts = {}) {
    const J = opts.kind === "jira"; const noun = J ? "issues" : "incidents";
    const meta = () => ({ ...DEFAULTS, ...((opts.meta && opts.meta()) || {}) });
    const now = () => (opts.now ? opts.now() : Date.now());
    const pg = {};          // per-widget table view state: page, rows per page, header sort
    const DEFAULT_SORT = J ? "updated" : "priority";

    const ago = (iso) => {
      if (!iso) return ""; const h = Math.round((now() - time(iso)) / 36e5);
      return h < 1 ? "just now" : h < 48 ? `${h}h ago` : `${Math.round(h / 24)}d ago`;
    };
    const colorFor = (group, label, i) => (group === "priority" && (J ? JPRIO[String(label).slice(0, 2).toUpperCase()] : PRIO[label])) || (!J && group === "state" && STATE_C[label]) || PALETTE[i % PALETTE.length];
    const more = (d) => (d.truncated ? `<div class="sn-trunc" title="Only the first ${d.count} matching ${noun} were read${d.total ? ` (of ${d.total})` : ""}. Narrow the filters for exact numbers.">showing the first ${d.count} ${noun}${d.total ? ` of ${d.total}` : ""}</div>` : "");

    /* --- offline aggregation (mirrors services/servicenow.py) --- */
    const pad = (n) => String(n).padStart(2, "0");
    const ymd = (d) => `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`;
    function summarise(rows, g, top = 12) {
      if (!g || !meta().group_by[g]) return [];
      const counts = new Map(); const add = (k) => counts.set(k, (counts.get(k) || 0) + 1);
      if (g === "age") {
        rows.forEach((r) => { const t = time(r.opened_at); if (!OPEN.has(r.state) || !t) return; const days = (now() - t) / 864e5; add(AGE.find(([, lim]) => days < lim)[0]); });
        return AGE.map(([l]) => ({ label: l, value: counts.get(l) || 0 }));
      }
      if (TIME_GROUPS.has(g)) {
        rows.forEach((r) => {
          const t = time(r.opened_at); if (!t) return; const d = new Date(t);
          if (g === "opened_day") add(ymd(d));
          else if (g === "opened_week") { const m = new Date(t); m.setUTCDate(d.getUTCDate() - ((d.getUTCDay() + 6) % 7)); add(ymd(m)); }
          else add(ymd(d).slice(0, 7));
        });
        return [...counts.keys()].sort().slice(-60).map((k) => ({ label: k, value: counts.get(k) }));
      }
      const field = { assigned_to: "assigned_to", group: "group", category: "category", state: "state", priority: "priority" }[g];
      rows.forEach((r) => add(r[field] || "(none)"));
      if (g === "state") {
        const order = meta().states; const keys = [...counts.keys()];
        return [...order.filter((s) => counts.has(s)), ...keys.filter((k) => !order.includes(k)).sort()].map((k) => ({ label: k, value: counts.get(k) }));
      }
      if (g === "priority") return [...counts.keys()].sort().map((k) => ({ label: k, value: counts.get(k) }));
      const ranked = [...counts.entries()].sort((a, b) => b[1] - a[1]);       // stable: ties keep first-seen order
      const out = ranked.slice(0, top).map(([k, v]) => ({ label: k, value: v }));
      const rest = ranked.slice(top).reduce((s, [, v]) => s + v, 0);
      if (rest) out.push({ label: "Other", value: rest });
      return out;
    }
    function sortRows(rows, sort = "priority") {
      const states = meta().states; const p = (r) => r.priority_code || 9;
      const keys = {
        priority: (r) => [OPEN.has(r.state) ? 0 : 1, p(r), -time(r.opened_at)],
        newest: (r) => [-time(r.opened_at)], oldest: (r) => [time(r.opened_at)], updated: (r) => [-time(r.updated_at)],
        state: (r) => [states.includes(r.state) ? states.indexOf(r.state) : 99, p(r)],
        assignee: (r) => [(r.assigned_to || "~").toLowerCase(), p(r)],
      };
      const key = keys[sort] || keys.priority;
      const cmp = (a, b) => { for (let i = 0; i < a.length; i++) { if (a[i] < b[i]) return -1; if (a[i] > b[i]) return 1; } return 0; };
      return rows.map((r) => [key(r), r]).sort((a, b) => cmp(a[0], b[0])).map(([, r]) => r);
    }

    /* --- charts --- */
    function chart(w, d) {
      if (d.type === "kpi") return `<div class="sn-kpi">${d.count}${d.truncated ? "+" : ""}</div><div class="muted sn-kpi-l">${noun}</div>`;
      if (d.type === "table") return table(w, d);
      const b = d.buckets || [];
      if (!b.length || !b.some((x) => x.value)) return `<div class="muted sn-empty">No matching ${noun}.</div>`;
      if (d.type === "pie") return pie(b, d) + more(d);
      if (d.type === "line") return line(b) + more(d);
      return bars(b, d) + more(d);
    }
    function bars(b, d) {
      const max = Math.max(1, ...b.map((x) => x.value));
      return `<div class="sn-bars">${b.map((x, i) => `<div class="sn-bar"><span class="l" title="${esc(x.label)}">${esc(x.label)}</span><span class="t"><i style="width:${(x.value / max * 100).toFixed(1)}%;background:${colorFor(d.group_by, x.label, i)}"></i></span><b>${x.value}</b></div>`).join("")}</div>`;
    }
    function pie(b, d) {
      const total = b.reduce((s, x) => s + x.value, 0) || 1; let acc = 0;
      const stops = b.map((x, i) => { const s = acc / total * 360; acc += x.value; return `${colorFor(d.group_by, x.label, i)} ${s.toFixed(2)}deg ${(acc / total * 360).toFixed(2)}deg`; }).join(",");
      return `<div class="sn-pie"><div class="sn-donut" style="background:conic-gradient(${stops})"><span>${total}${d.truncated ? "+" : ""}</span></div>
        <ul class="sn-legend">${b.map((x, i) => `<li><i style="background:${colorFor(d.group_by, x.label, i)}"></i><span title="${esc(x.label)}">${esc(x.label)}</span><b>${x.value}</b></li>`).join("")}</ul></div>`;
    }
    function line(b) {
      // Labels are HTML, not SVG text: the SVG scales with the widget, so SVG text would grow (and pick up icon strokes).
      // The label rows are padded by P/W so they line up with the first and last points.
      const W = 320, H = 116, P = 22, max = Math.max(1, ...b.map((x) => x.value));
      const X = (i) => P + (b.length === 1 ? (W - 2 * P) / 2 : i * (W - 2 * P) / (b.length - 1));
      const Y = (v) => H - 8 - v / max * (H - 16);
      const pts = b.map((x, i) => `${X(i).toFixed(1)},${Y(x.value).toFixed(1)}`).join(" ");
      const pad = `padding:0 ${(P / W * 100).toFixed(2)}%`;
      return `<div class="sn-trend"><div class="sn-trend-l" style="${pad}">max ${max}</div>
        <svg class="sn-line" viewBox="0 0 ${W} ${H}" role="img" aria-label="Trend from ${esc(b[0].label)} to ${esc(b[b.length - 1].label)}, highest ${max}">
        <line x1="${P}" y1="${H - 8}" x2="${W - P}" y2="${H - 8}" class="ax"/>
        <polygon points="${X(0)},${H - 8} ${pts} ${X(b.length - 1)},${H - 8}" class="area"/>
        <polyline points="${pts}" class="ln"/>
        ${b.map((x, i) => `<circle cx="${X(i).toFixed(1)}" cy="${Y(x.value).toFixed(1)}" r="2.6"><title>${esc(x.label)}: ${x.value}</title></circle>`).join("")}</svg>
        <div class="sn-trend-l sn-trend-x" style="${pad}"><span>${esc(b[0].label)}</span>${b.length > 1 ? `<span>${esc(b[b.length - 1].label)}</span>` : ""}</div></div>`;
    }

    /* --- tables: all rows are present; Previous / Next, rows per page and header sorting happen here --- */
    const COL_VALUE = J ? {
      key: (r) => [r.project, +(r.key.split("-")[1] || 0)].join("-").padStart(30), summary: (r) => (r.summary || "").toLowerCase(),
      type: (r) => (r.type || "~").toLowerCase(), status: (r) => (r.status || "~").toLowerCase(), priority: (r) => r.priority_rank || 9,
      assignee: (r) => (r.assignee || "~").toLowerCase(), reporter: (r) => (r.reporter || "~").toLowerCase(),
      sprint: (r) => (r.sprint || "~").toLowerCase(), labels: (r) => (r.labels || []).join(",").toLowerCase() || "~",
      created: (r) => time(r.created), updated: (r) => time(r.updated),
    } : {
      number: (r) => r.number, summary: (r) => (r.short_description || "").toLowerCase(), priority: (r) => r.priority_code || 9,
      state: (r) => { const i = meta().states.indexOf(r.state); return i < 0 ? 99 : i; },
      assignee: (r) => (r.assigned_to || "~").toLowerCase(), group: (r) => (r.group || "~").toLowerCase(),
      category: (r) => (r.category || "~").toLowerCase(), opened: (r) => time(r.opened_at), updated: (r) => time(r.updated_at),
    };
    const COL_CELL = J ? {
      key: (r) => (safeUrl(r.url) ? `<a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.key)}</a>` : esc(r.key)),
      summary: (r) => esc(r.summary), type: (r) => esc(r.type || "-"), status: (r) => esc(r.status || "-"),
      priority: (r) => (r.priority ? `<span class="sn-dot" style="background:${JPRIO[r.priority.slice(0, 2).toUpperCase()] || "#7f9bb5"}"></span>${esc(r.priority)}` : "-"),
      assignee: (r) => esc(r.assignee || "-"), reporter: (r) => esc(r.reporter || "-"), sprint: (r) => esc(r.sprint || "-"),
      labels: (r) => esc((r.labels || []).join(", ") || "-"),
      created: (r) => `<span title="${esc(r.created || "")}">${esc(ago(r.created))}</span>`,
      updated: (r) => `<span title="${esc(r.updated || "")}">${esc(ago(r.updated))}</span>`,
    } : {
      number: (r) => (safeUrl(r.url) ? `<a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.number)}</a>` : esc(r.number)),
      summary: (r) => esc(r.short_description),
      priority: (r) => `<span class="sn-dot" style="background:${PRIO[r.priority] || "#7f9bb5"}"></span>${esc(r.priority)}`,
      state: (r) => esc(r.state), assignee: (r) => esc(r.assigned_to || "-"), group: (r) => esc(r.group || "-"), category: (r) => esc(r.category || "-"),
      opened: (r) => `<span title="${esc(r.opened_at || "")}">${esc(ago(r.opened_at))}</span>`,
      updated: (r) => `<span title="${esc(r.updated_at || "")}">${esc(ago(r.updated_at))}</span>`,
    };
    function tableState(w) {
      const size = w.page_size || 25; const sortBase = w.sort || DEFAULT_SORT;
      let st = pg[w.id];
      if (!st || st.base !== size || st.sortBase !== sortBase) st = pg[w.id] = { page: 0, size, base: size, col: null, dir: 1, sortBase };
      return st;
    }
    function table(w, d) {
      const all = d.rows || [];
      if (!all.length) return `<div class="muted sn-empty">No matching ${noun}.</div>`;
      const m = meta(); const st = tableState(w);
      const cols = (w.columns?.length ? w.columns : m.default_columns).filter((c) => COL_CELL[c]);
      let rows = all;
      if (st.col && COL_VALUE[st.col]) {
        const v = COL_VALUE[st.col];
        rows = [...all].sort((a, b) => { const x = v(a), y = v(b); return (x < y ? -1 : x > y ? 1 : 0) * st.dir; });
      }
      const pages = Math.max(1, Math.ceil(rows.length / st.size));
      st.page = Math.min(Math.max(0, st.page), pages - 1);
      const from = st.page * st.size; const slice = rows.slice(from, from + st.size);
      const arrow = (c) => (st.col === c ? (st.dir > 0 ? " &#9650;" : " &#9660;") : "");
      const sizes = [...new Set([...PAGE_SIZES, st.size])].sort((a, b) => a - b);
      const order = st.col ? `sorted by ${(m.table_columns[st.col] || st.col).toLowerCase()}` : (m.sorts[w.sort || DEFAULT_SORT] || "").toLowerCase();
      const btn = (p, txt, off, title) => `<button class="btn ghost sm" type="button" data-pg="${p}" ${off ? "disabled" : ""} title="${title}">${txt}</button>`;
      const pencil = (r) => (opts.incidentButton ? `<td><button class="icon-btn sm" type="button" data-inc="${esc(r.number)}" title="Add a note, reassign or resolve (your own incidents only)"><svg><use href="#i-edit"/></svg></button></td>` : "");
      return `<div class="sn-table"><table><thead><tr>${cols.map((c) => `<th data-sort="${c}" class="${c === "summary" ? "sum" : ""} ${st.col === c ? "on" : ""}" title="Sort by ${esc(m.table_columns[c] || c)}">${esc(m.table_columns[c] || c)}${arrow(c)}</th>`).join("")}${opts.incidentButton ? "<th></th>" : ""}</tr></thead><tbody>
        ${slice.map((r) => `<tr>${cols.map((c) => `<td class="${c === "summary" ? "sum" : WRAP_COLS.has(c) ? "wrap" : ""}">${COL_CELL[c](r)}</td>`).join("")}${pencil(r)}</tr>`).join("")}
        </tbody></table></div>
        <div class="sn-pager"><span class="muted">${from + 1}-${from + slice.length} of ${rows.length}${d.truncated ? "+" : ""}${order ? `, ${esc(order)}` : ""}</span>
          <span class="sn-pg"><label>Rows <select data-size aria-label="Rows per page">${sizes.map((n) => `<option ${n === st.size ? "selected" : ""}>${n}</option>`).join("")}</select></label>
            ${btn("first", "&laquo;", st.page === 0, "First page")}${btn("prev", "&lsaquo; Previous", st.page === 0, "Previous page")}
            <span class="sn-pgn">Page ${st.page + 1} of ${pages}</span>
            ${btn("next", "Next &rsaquo;", st.page >= pages - 1, "Next page")}${btn("last", "&raquo;", st.page >= pages - 1, "Last page")}</span></div>
        ${d.truncated ? `<div class="sn-trunc">${esc(opts.truncatedHint ? opts.truncatedHint(d) : J ? `Only the first ${d.count} of ${d.total || "the"} matching issues were loaded. Raise "Max issues to read" in this widget's settings, or narrow the filters.` : `Only the first ${d.count} matching incidents were loaded. Raise "Max incidents to read" in this widget's settings to see more.`)}</div>` : ""}`;
    }
    function bindTable(body, w, d) {
      const st = tableState(w);
      const redraw = () => { paint(body, w, d); const sc = body.querySelector(".sn-table"); if (sc) sc.scrollTop = 0; };
      body.querySelectorAll("[data-pg]").forEach((b) => b.onclick = () => {
        const pages = Math.max(1, Math.ceil((d.rows || []).length / st.size));
        st.page = { first: 0, prev: st.page - 1, next: st.page + 1, last: pages - 1 }[b.dataset.pg]; redraw();
      });
      const sel = body.querySelector("[data-size]"); if (sel) sel.onchange = () => { st.size = +sel.value; st.page = 0; redraw(); };
      body.querySelectorAll("th[data-sort]").forEach((th) => th.onclick = () => {
        const c = th.dataset.sort; if (st.col === c) st.dir *= -1; else { st.col = c; st.dir = ["opened", "updated", "created"].includes(c) ? -1 : 1; }
        st.page = 0; redraw();
      });
    }
    function paint(body, w, d) {
      body.innerHTML = chart(w, d);
      if (d.type === "table") bindTable(body, w, d);
    }

    return { paint, chart, summarise, sortRows, ago, pg, meta };
  }

  window.SnowCharts = { create, esc, safeUrl, describeQuery, OPEN, TIME_GROUPS, DEFAULTS };
})();
