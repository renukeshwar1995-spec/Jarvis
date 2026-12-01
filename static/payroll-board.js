/* Payroll Week (restricted feature "payroll_board"): one pay period's tickets grouped by error, with readiness,
   past fixes, flags and shared "known false alarm" rules. Every value from ServiceNow or the rules table is escaped
   (esc) before it goes into HTML. The team list and threshold are browser preferences only (localStorage). */
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const app = () => window.JarvisApp;
  const esc = (s) => app().esc(s);
  const PREF = "jarvis.payrollweek";
  const pref = (() => { try { return JSON.parse(localStorage.getItem(PREF) || "{}"); } catch { return {}; } })();
  const S = { groups: Array.isArray(pref.groups) && pref.groups.length ? pref.groups : null, threshold: pref.threshold || null,
              ppe: "", data: null, loading: false, error: "", filter: "all", source: "", q: "", open: new Set(),
              fixes: {}, ruleFor: null, teamsOpen: false };
  const save = () => { try { localStorage.setItem(PREF, JSON.stringify({ groups: S.groups, threshold: S.threshold })); } catch { /* private mode */ } };

  function params(extra = {}) {
    const u = new URLSearchParams();
    if (S.ppe) u.set("ppe", S.ppe);
    for (const g of S.groups || []) u.append("groups", g);
    if (S.threshold) u.set("threshold", S.threshold);
    for (const [k, v] of Object.entries(extra)) u.set(k, v);
    return u.toString();
  }

  async function load(fresh = false) {
    S.loading = true; S.error = ""; render();
    try {
      const r = await app().api("/api/payroll/board?" + params(fresh ? { fresh: "true" } : {}));
      S.data = r; S.ppe = r.ppe; if (!S.groups) S.groups = r.groups_read; if (!S.threshold) S.threshold = r.threshold;
    } catch (e) { S.error = e.message; }
    S.loading = false; render();
  }
  function show() { if (!S.data && !S.loading) load(); else render(); }

  /* ---------- helpers ---------- */
  const hrs = (h) => h == null ? "-" : h < 48 ? `${Math.round(h)} h` : `${Math.round(h / 24)} d`;
  const short = (iso) => { const [y, m, d] = iso.split("-"); return `${m}/${d}`; };
  const longDate = (iso) => new Date(iso + "T12:00:00Z").toLocaleDateString([], { weekday: "short", day: "numeric", month: "short", year: "numeric" });
  const when = (iso) => iso ? new Date(iso).toLocaleString([], { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "-";
  const chip = (cls, text, title = "") => `<span class="pb-chip ${cls}" ${title ? `title="${esc(title)}"` : ""}>${esc(text)}</span>`;
  const linkOrText = (link) => !link ? "" : /^https:\/\//.test(link) ? `<a href="${esc(link)}" target="_blank" rel="noopener">${esc(link.length > 40 ? link.slice(0, 40) + "..." : link)}</a>` : esc(link);

  function visibleGroups() {
    const q = S.q.trim().toLowerCase();
    return S.data.groups.filter((g) => !g.noise
      && (!S.source || g.source === S.source)
      && (S.filter === "all" || (S.filter === "open" && g.open) || (S.filter === "stuck" && g.stuck) || (S.filter === "dup" && g.duplicates))
      && (!q || g.message.toLowerCase().includes(q) || g.interfaces.join(" ").toLowerCase().includes(q) || g.tickets.some((t) => t.number.toLowerCase().includes(q))));
  }

  /* ---------- render ---------- */
  function render() {
    const body = $("#pbBody"); if (!body) return;
    if (!S.data) {
      body.innerHTML = S.error ? `<div class="pb-empty"><p>${esc(S.error)}</p><button class="btn" id="pbRetry"><svg><use href="#i-refresh"/></svg>Try again</button></div>`
        : '<div class="pb-empty"><p class="muted pi-loading">Reading this pay period\'s tickets from ServiceNow with your access...</p></div>';
      const r = $("#pbRetry"); if (r) r.onclick = () => load();
      return;
    }
    const d = S.data;
    body.innerHTML = headHtml(d) + (S.teamsOpen ? teamsHtml(d) : "") + stripHtml(d) + filtersHtml(d) + groupsHtml(d) + noiseHtml(d);
    bind();
  }

  function headHtml(d) {
    const i = d.pay_periods.indexOf(d.ppe);
    const opts = d.pay_periods.map((p) => `<option value="${p}" ${p === d.ppe ? "selected" : ""}>PPE ${short(p)} (${longDate(p)})</option>`).join("");
    const thr = d.thresholds.map((t) => `<option value="${t}" ${t === d.threshold ? "selected" : ""}>${t} h</option>`).join("");
    const trunc = d.truncated ? '<div class="sn-banner warn"><svg><use href="#i-alert"/></svg><span>There were more tickets than Jarvis reads at once (500 per team), so some may be missing. Pick fewer teams.</span></div>' : "";
    const rules = d.rules_ok ? "" : '<div class="sn-banner warn"><svg><use href="#i-alert"/></svg><span>The known false alarm rules couldn\'t be read just now, so nothing is collapsed.</span></div>';
    return `<div class="pb-head">
        <div class="pb-ppe"><button class="btn ghost sm" id="pbPrev" ${i >= d.pay_periods.length - 1 ? "disabled" : ""} title="Earlier pay period">&lsaquo;</button>
          <select id="pbPpe" aria-label="Pay period end">${opts}</select>
          <button class="btn ghost sm" id="pbNext" ${i <= 0 ? "disabled" : ""} title="Later pay period">&rsaquo;</button>
          <input type="date" id="pbPpeOther" title="Another pay period end date" aria-label="Another pay period end date"></div>
        <div class="pb-set"><span class="muted">Teams:</span> <b>${esc(d.groups_read.join(", "))}</b> <button class="btn ghost sm" id="pbTeams" type="button"><svg><use href="#i-edit"/></svg>Change</button></div>
        <label class="pb-set"><span class="muted">Red after</span> <select id="pbThr">${thr}</select></label>
        <div class="pb-actions"><button class="btn ghost sm" id="pbRefresh" ${S.loading ? "disabled" : ""}><svg><use href="#i-refresh"/></svg>${S.loading ? "Reading..." : "Refresh"}</button>
          <button class="btn ghost sm" id="pbExcel"><svg><use href="#i-report"/></svg>Excel</button>
          <button class="btn ghost sm" id="pbSend"><svg><use href="#i-send"/></svg>Send summary to Teams</button></div>
      </div>
      <p class="pb-asof">Read ${esc(when(d.as_of))} with your own ServiceNow access. Alerts tagged PPE ${short(d.ppe)}, plus untagged alerts and people's tickets opened ${esc(longDate(d.window.from))} to ${esc(longDate(d.window.to))}. <b>Readiness is based on tickets only</b>: data validation and simulation results aren't in ServiceNow.</p>
      ${trunc}${rules}`;
  }

  function teamsHtml(d) {
    return `<div class="pb-teams"><div class="pb-teams-h">Send the summary as a Teams message, from you</div>
      <label class="pi-label" for="pbTo">To (one person)</label><input id="pbTo" class="pb-in" maxlength="120" placeholder="Name or email, e.g. Priya Sharma">
      <label class="pi-label" for="pbMsg">Message</label><textarea id="pbMsg" class="pb-in" rows="9" maxlength="4000">${esc(d.summary)}</textarea>
      <div class="pi-row"><button class="btn spark sm" id="pbPrepare"><svg><use href="#i-send"/></svg>Preview</button><button class="btn ghost sm" id="pbTeamsClose">Cancel</button>
        <span class="muted">You'll see the message and recipient first. Nothing is sent until you press Send.</span></div>
      <div id="pbCard"></div></div>`;
  }

  function stripHtml(d) {
    const t = d.totals;
    const cards = d.readiness.map((r) => `<button class="pb-ready ${r.status}${S.source === r.source ? " on" : ""}" data-src="${r.source}" title="Show only ${esc(r.label)}">
        <span class="pb-dot"></span><span class="pb-ready-t"><b>${esc(r.label)}</b><span>${esc(r.sentence.replace(r.label + ": ", ""))}</span></span></button>`).join("");
    return `<div class="pb-strip ${d.status}">${cards}</div>
      <div class="pb-totals"><b>${t.tickets}</b> tickets <span>|</span> <b>${t.open}</b> open <span>|</span> <b>${t.stuck}</b> stuck <span>|</span> <b>${t.duplicates}</b> duplicates <span>|</span> <b>${t.noise}</b> known false alarms <span>|</span> <b>${t.groups}</b> distinct errors</div>`;
  }

  function filtersHtml(d) {
    const f = [["all", "All errors"], ["open", "With open tickets"], ["stuck", `Stuck (open > ${d.threshold} h or no update for ${d.idle_h} h)`], ["dup", "Duplicates"]];
    return `<div class="pb-filters">${f.map(([k, l]) => `<button class="pb-f${S.filter === k ? " on" : ""}" data-f="${k}">${esc(l)}</button>`).join("")}
      ${S.source ? `<button class="pb-f on" data-clearsrc="1">${esc(d.sources[S.source])} <svg><use href="#i-x"/></svg></button>` : ""}
      <input id="pbQ" class="pb-in pb-q" placeholder="Search error, interface or INC" value="${esc(S.q)}"></div>`;
  }

  function groupHtml(g) {
    const open = S.open.has(g.id);
    const flags = [g.open ? chip(g.oldest_open_h > S.data.threshold ? "red" : "amber", `${g.open} open`) : chip("green", "all closed"),
                   g.stuck ? chip("red", `${g.stuck} stuck`) : "", g.duplicates ? chip("amber", `${g.duplicates} duplicate${g.duplicates > 1 ? "s" : ""}`, "Same error, interface and pay period on more than one ticket") : "",
                   g.top_priority && g.top_priority <= 2 ? chip("red", `P${g.top_priority}`) : "", g.noise ? chip("mut", "known false alarm") : ""].join("");
    const meta = [`${g.count} ticket${g.count > 1 ? "s" : ""}`, g.open ? `oldest open ${hrs(g.oldest_open_h)}` : "", g.wins ? `${g.wins} WINs` : "",
                  g.interfaces.length ? g.interfaces.slice(0, 4).join(", ") + (g.interfaces.length > 4 ? ` +${g.interfaces.length - 4}` : "") : ""].filter(Boolean).join(" | ");
    return `<div class="pb-g${open ? " open" : ""}" data-g="${g.id}">
      <button class="pb-g-h" aria-expanded="${open}"><span class="pb-src ${g.source}">${esc(g.source_label)}</span>
        <span class="pb-g-m"><b>${esc(g.message)}</b>${g.variants > 1 ? ` <span class="muted">(${g.variants} variants)</span>` : ""}<span class="pb-meta">${esc(meta)}</span></span>
        <span class="pb-flags">${flags}</span></button>
      ${open ? groupBody(g) : ""}</div>`;
  }

  function groupBody(g) {
    const fx = S.fixes[g.id];
    const fixHtml = g.source === "people" ? "" : !fx ? `<button class="btn ghost sm" data-fix="${g.id}"><svg><use href="#i-history"/></svg>How was it fixed before?</button>`
      : fx === "loading" ? '<p class="muted pi-loading">Reading resolved tickets with this error from the last 6 months...</p>'
      : fx.error ? `<p class="muted">${esc(fx.error)}</p>`
      : `<div class="pb-fixres">${fx.summary ? `<p><b>Usual fix:</b> ${esc(fx.summary)}</p>` : fx.count ? "" : `<p class="muted">No resolved tickets with this error and a resolution note in the last ${fx.days} days.</p>`}
          ${fx.examples.length ? `<details><summary>${fx.count} resolved ticket${fx.count > 1 ? "s" : ""} with this error${fx.cached ? " (from earlier today)" : ""}</summary>${fx.examples.map((e) => `<div class="pb-ex"><a href="${esc(e.url)}" target="_blank" rel="noopener">${esc(e.number)}</a> <span class="muted">${esc(when(e.resolved_at))}</span><div>${esc(e.note)}</div></div>`).join("")}</details>` : ""}
          <p class="muted pb-small">Summarised by AI from resolution notes, with WINs removed. Check the tickets before acting.</p></div>`;
    const now = g.fixed_now.length ? `<div class="pb-now"><b>Fixed this pay period:</b>${g.fixed_now.map((f) => `<div><span class="muted">${esc(f.number)}:</span> ${esc(f.note)}</div>`).join("")}</div>` : "";
    const rows = g.tickets.map((t) => `<tr class="${t.open ? "" : "done"}"><td><a href="${esc(t.url)}" target="_blank" rel="noopener">${esc(t.number)}</a></td><td>${esc(t.state)}</td>
        <td>${esc(t.interface || "")}</td><td title="${esc(t.short_description)}">${esc(t.message)}</td><td>${t.open ? esc(hrs(t.age_h)) : "-"}</td><td>${t.open ? esc(hrs(t.idle_h)) : "-"}</td>
        <td>${esc(t.assigned_to || "-")}</td><td>${[t.stuck ? chip("red", "stuck") : "", t.duplicate ? chip("amber", "duplicate") : "", t.noise ? chip("mut", "false alarm", t.noise.reason) : ""].join("")}</td></tr>`).join("");
    const ruleBtn = g.source === "people" || g.noise ? "" : `<button class="btn ghost sm" data-rule="${g.id}"><svg><use href="#i-eye"/></svg>Mark as known false alarm</button>`;
    return `<div class="pb-g-b">${now}<div class="pb-fix">${fixHtml}</div>
      <div class="pb-tablewrap"><table class="pb-t"><thead><tr><th>Ticket</th><th>State</th><th>Interface</th><th>Error</th><th>Age</th><th>No update for</th><th>Assigned to</th><th>Flags</th></tr></thead><tbody>${rows}</tbody></table></div>
      <div class="pi-row">${ruleBtn}</div>${S.ruleFor === g.id ? ruleForm(g) : ""}</div>`;
  }

  function ruleForm(g) {
    const srcOpts = Object.entries(S.data.sources).filter(([k]) => k !== "people").map(([k, l]) => `<option value="${k}" ${k === g.source ? "selected" : ""}>${esc(l)}</option>`).join("");
    return `<div class="pb-rule"><div class="pb-teams-h">New known false alarm rule (shared with everyone who has Payroll Week)</div>
      <div class="pi-fields"><div class="pi-field wide"><label for="pbRP">Ticket title contains</label><input id="pbRP" maxlength="120" value="${esc(g.message.replace(/#/g, "").replace(/\s+/g, " ").trim().slice(0, 120))}"></div>
        <div class="pi-field"><label for="pbRS">Only for</label><select id="pbRS"><option value="">Any source</option>${srcOpts}</select></div>
        <div class="pi-field"><label for="pbRL">Jira key or link <span class="muted">(optional)</span></label><input id="pbRL" maxlength="300" placeholder="e.g. SAPPR-27790"></div>
        <div class="pi-field wide"><label for="pbRR">Why it's a false alarm</label><input id="pbRR" maxlength="200" placeholder="e.g. GTA balance file lands after the check on Saturdays"></div></div>
      <div class="pi-row"><button class="btn spark sm" id="pbRSave">Save rule</button><button class="btn ghost sm" id="pbRCancel">Cancel</button>
        <span class="muted">Matching tickets are collapsed at the bottom, never hidden, and don't count towards readiness.</span></div></div>`;
  }

  function groupsHtml(d) {
    const list = visibleGroups();
    if (!d.groups.length) return '<p class="pb-empty muted">No tickets for this pay period in these teams.</p>';
    return `<div class="pb-groups">${list.length ? list.map(groupHtml).join("") : '<p class="muted">Nothing matches these filters.</p>'}</div>`;
  }

  function noiseHtml(d) {
    const noisy = d.groups.filter((g) => g.noise);
    const rules = d.rules.map((r) => `<div class="pb-rrow"><div><b>${esc(r.pattern)}</b>${r.source ? ` <span class="muted">(${esc(d.sources[r.source] || r.source)})</span>` : ""}<div class="muted">${esc(r.reason)} ${linkOrText(r.link)}</div>
        <div class="pb-small muted">Added by ${esc(r.added_by || "?")} ${esc(when(r.added_at))}</div></div><button class="btn danger sm" data-unrule="${esc(r.rule_id)}" title="Remove rule"><svg><use href="#i-trash"/></svg></button></div>`).join("");
    return `<details class="pb-noise"${S.noiseOpen ? " open" : ""}><summary>Known false alarms: ${d.totals.noise} ticket${d.totals.noise === 1 ? "" : "s"} this pay period, ${d.rules.length} rule${d.rules.length === 1 ? "" : "s"}</summary>
      ${noisy.length ? `<div class="pb-groups">${noisy.map(groupHtml).join("")}</div>` : '<p class="muted">No tickets matched a rule this pay period.</p>'}
      <div class="pb-teams-h" style="margin-top:12px">Rules</div>${rules || '<p class="muted">No rules yet. Open an error and choose "Mark as known false alarm".</p>'}</details>`;
  }

  /* ---------- actions ---------- */
  async function fixes(id) {
    const g = S.data.groups.find((x) => x.id === id); if (!g) return;
    S.fixes[id] = "loading"; render();
    const sample = g.tickets.find((t) => t.message) || {};
    try { S.fixes[id] = await app().api("/api/payroll/board/fixes", { method: "POST", body: { source: g.source, message: sample.message || g.message, groups: S.data.groups_read } }); }
    catch (e) { S.fixes[id] = { error: e.message }; }
    render();
  }

  async function saveRule() {
    const body = { pattern: $("#pbRP").value, source: $("#pbRS").value, reason: $("#pbRR").value, link: $("#pbRL").value };
    try { await app().api("/api/payroll/board/rules", { method: "POST", body }); S.ruleFor = null; app().toast("Rule saved. Matching tickets are now collapsed under Known false alarms.", false, "success"); load(); }
    catch (e) { app().toast(e.message, true); }
  }

  async function removeRule(id) {
    const r = S.data.rules.find((x) => x.rule_id === id);
    if (!confirm(`Remove the false alarm rule "${r ? r.pattern : id}"? Matching tickets will show as normal errors again.`)) return;
    try { await app().api(`/api/payroll/board/rules/${encodeURIComponent(id)}`, { method: "DELETE" }); app().toast("Rule removed.", false, "success"); S.noiseOpen = true; load(); }
    catch (e) { app().toast(e.message, true); }
  }

  async function excel() {
    const btn = $("#pbExcel"); btn.disabled = true; btn.lastChild.textContent = "Preparing...";
    try {
      const r = await fetch("/api/payroll/board/export?" + params(), { credentials: "include" });
      if (!r.ok) { let m = `HTTP ${r.status}`; try { m = (await r.json()).message || m; } catch { /* not JSON */ } throw new Error(m); }
      const blob = await r.blob();
      const fn = ((r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || "payroll-week.xlsx";
      const url = URL.createObjectURL(blob); const a = document.createElement("a");
      a.href = url; a.download = fn; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
      app().toast(`Saved ${fn}. Share it only with people allowed to see these tickets.`, false, "success");
    } catch (e) { app().toast(e.message, true); }
    btn.disabled = false; btn.lastChild.textContent = "Excel";
  }

  async function prepareTeams() {
    const to = $("#pbTo").value.trim(), message = $("#pbMsg").value.trim();
    if (!to) { app().toast("Who should get the summary?", true); $("#pbTo").focus(); return; }
    const btn = $("#pbPrepare"); btn.disabled = true;
    try {
      const r = await app().api("/api/payroll/board/teams", { method: "POST", body: { to, message } });
      const box = $("#pbCard"); box.innerHTML = ""; app().actionCard(box, r.action);
    } catch (e) { app().toast(e.message, true); if (e.data?.needs_microsoft) $("#msBtn")?.click(); }
    btn.disabled = false;
  }

  function changeTeams() {
    const cur = (S.groups || S.data.groups_read).join("\n");
    const v = prompt("Assignment groups to include, one per line (up to 5):", cur);
    if (v == null) return;
    const list = v.split(/[\n,;]+/).map((x) => x.trim()).filter(Boolean);
    S.groups = list.length ? list : S.data.default_groups; save(); S.fixes = {}; load();
  }

  function bind() {
    const on = (sel, ev, fn) => { const n = $(sel); if (n) n[ev] = fn; };
    on("#pbPpe", "onchange", (e) => { S.ppe = e.target.value; S.open.clear(); load(); });
    on("#pbPpeOther", "onchange", (e) => { if (e.target.value) { S.ppe = e.target.value; S.open.clear(); load(); } });
    const step = (dir) => { const p = S.data.pay_periods, i = p.indexOf(S.data.ppe) + dir; if (p[i]) { S.ppe = p[i]; S.open.clear(); load(); } };
    on("#pbPrev", "onclick", () => step(1)); on("#pbNext", "onclick", () => step(-1));
    on("#pbThr", "onchange", (e) => { S.threshold = +e.target.value; save(); load(); });
    on("#pbRefresh", "onclick", () => load(true));
    on("#pbExcel", "onclick", excel);
    on("#pbTeams", "onclick", changeTeams);
    on("#pbSend", "onclick", () => { S.teamsOpen = !S.teamsOpen; render(); $("#pbTo")?.focus(); });
    on("#pbTeamsClose", "onclick", () => { S.teamsOpen = false; render(); });
    on("#pbPrepare", "onclick", prepareTeams);
    $$("#pbBody [data-src]").forEach((b) => b.onclick = () => { S.source = S.source === b.dataset.src ? "" : b.dataset.src; render(); });
    $$("#pbBody [data-f]").forEach((b) => b.onclick = () => { S.filter = b.dataset.f; render(); });
    on("#pbBody [data-clearsrc]", "onclick", () => { S.source = ""; render(); });
    const q = $("#pbQ"); if (q) q.oninput = () => { S.q = q.value; const pos = q.selectionStart; render(); const n = $("#pbQ"); n.focus(); n.setSelectionRange(pos, pos); };
    $$("#pbBody .pb-g-h").forEach((b) => b.onclick = () => { const id = b.closest(".pb-g").dataset.g; S.open.has(id) ? S.open.delete(id) : S.open.add(id); render(); });
    $$("#pbBody [data-fix]").forEach((b) => b.onclick = () => fixes(b.dataset.fix));
    $$("#pbBody [data-rule]").forEach((b) => b.onclick = () => { S.ruleFor = b.dataset.rule; render(); $("#pbRR")?.focus(); });
    on("#pbRSave", "onclick", saveRule);
    on("#pbRCancel", "onclick", () => { S.ruleFor = null; render(); });
    $$("#pbBody [data-unrule]").forEach((b) => b.onclick = () => removeRule(b.dataset.unrule));
    const nz = $("#pbBody .pb-noise"); if (nz) nz.ontoggle = () => { S.noiseOpen = nz.open; };
  }

  window.JarvisBoard = { show, load, state: S };
})();
