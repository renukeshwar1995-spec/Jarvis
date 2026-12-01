/* Overnight payroll run companion (restricted feature "payroll_run"). Self-contained and removable: this file adds its
   own sidebar item and screen, and listens to the generic "jarvis:view" event from app.js. Every value from the server
   is escaped (esc) before it goes into HTML. Live status refreshes every 30 s while a run is open on screen. */
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const app = () => window.JarvisApp;
  const esc = (s) => app().esc(s);
  const S = { screen: "list", runs: null, templates: null, weekdays: [], run: null, alerts: null, busy: false,
              form: null, timeFor: null, problemFor: null, teams: null, editTpl: null, error: "" };
  let timer = null;

  /* ---------- register the sidebar item and the screen ---------- */
  function mount() {
    const nav = $("#nav"), after = $('#nav a[data-view="payrollweek"]') || $('#nav a[data-view="payroll"]');
    if (nav && !$('#nav a[data-view="payrollrun"]')) {
      const a = document.createElement("a");
      a.dataset.view = "payrollrun"; a.dataset.feature = "payroll_run";
      a.innerHTML = '<svg><use href="#i-clock"/></svg><span>Payroll Run</span>';
      a.onclick = () => app().go("payrollrun");
      after ? after.after(a) : nav.appendChild(a);
    }
    const before = $("#view-servicenow");
    if (before && !$("#view-payrollrun")) {
      const sec = document.createElement("section");
      sec.className = "view"; sec.id = "view-payrollrun"; sec.dataset.feature = "payroll_run";
      sec.innerHTML = `<div class="panel hud"><div class="panel-h"><div><span class="ttl">Payroll Run</span> <span class="sub">Overnight post-payroll checklist: who did each step and when, live progress against the deadline, Teams updates and an audit export</span></div></div><div id="prBody"></div></div>`;
      before.before(sec);
    }
    const feats = app()?.state?.features;              // /api/me may already have loaded
    if (Array.isArray(feats)) $$('[data-feature="payroll_run"]').forEach((n) => n.classList.toggle("feature-on", feats.includes("payroll_run")));
  }
  mount();
  window.addEventListener("jarvis:view", (e) => { if (e.detail.view === "payrollrun") show(); else stopTimer(); });

  /* ---------- data ---------- */
  const api = (url, opts) => app().api(url, opts);
  async function loadList() {
    S.error = "";
    try {
      const [r, t] = await Promise.all([api("/api/payroll/runs"), S.templates ? null : api("/api/payroll/runs/templates")]);
      S.runs = r.runs; if (t) { S.templates = t.templates; S.weekdays = t.weekdays; }
    } catch (e) { S.error = e.message; }
    render();
  }
  async function openRun(id, quiet = false) {
    try { S.run = await api(`/api/payroll/runs/${encodeURIComponent(id)}`); S.screen = "run"; if (!quiet) { S.alerts = null; S.teams = null; loadAlerts(); } }
    catch (e) { if (!quiet) app().toast(e.message, true); }
    if (!quiet || !busyForm()) render();
    startTimer();
  }
  async function loadAlerts() {
    const id = S.run?.run?.run_id; if (!id) return;
    try { S.alerts = await api(`/api/payroll/runs/${id}/alerts`); } catch (e) { S.alerts = { error: e.message }; }
    if (S.screen === "run") renderAlerts();
  }
  function show() { if (S.screen === "run" && S.run) { openRun(S.run.run.run_id, true); } else { S.screen = S.screen === "templates" ? "templates" : "list"; render(); loadList(); } }
  const busyForm = () => !!(S.form || S.timeFor || S.problemFor || S.teams || document.activeElement?.closest?.("#prBody input, #prBody textarea, #prBody select"));
  function startTimer() { stopTimer(); timer = setInterval(() => {
    if (!$("#view-payrollrun")?.classList.contains("active")) return stopTimer();
    if (S.screen === "run" && S.run?.state.status === "open" && !busyForm()) openRun(S.run.run.run_id, true);
  }, 30000); }
  function stopTimer() { if (timer) clearInterval(timer); timer = null; }

  /* ---------- helpers ---------- */
  const local = (iso) => iso ? new Date(iso).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" }) : "";
  const mins = (m) => m == null ? "-" : m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`;
  const chip = (cls, t) => `<span class="pr-chip ${cls}">${esc(t)}</span>`;
  const STATE = { pending: ["mut", "Not started"], running: ["amber", "Running"], done: ["green", "Done"], problem: ["red", "Problem"] };
  const lastFriday = () => { const d = new Date(); d.setDate(d.getDate() - ((d.getDay() + 2) % 7)); return d.toISOString().slice(0, 10); };

  /* ---------- render ---------- */
  function render() {
    const body = $("#prBody"); if (!body) return;
    body.innerHTML = S.screen === "run" && S.run ? runHtml() : S.screen === "templates" ? templatesHtml() : listHtml();
    bind();
    if (S.screen === "run") renderAlerts();
  }

  function listHtml() {
    if (S.error) return `<div class="pb-empty"><p>${esc(S.error)}</p><button class="btn" data-act="reload"><svg><use href="#i-refresh"/></svg>Try again</button></div>`;
    if (!S.runs) return '<div class="pb-empty"><p class="muted pi-loading">Loading runs...</p></div>';
    const open = S.runs.filter((r) => r.status === "open"), past = S.runs.filter((r) => r.status !== "open");
    const card = (r) => `<button class="pr-card ${r.rag}" data-run="${esc(r.run_id)}"><span class="pb-dot"></span><span class="pr-card-t">
        <b>${esc(r.template_name)} | PPE ${esc(r.ppe)}</b><span>${esc(r.headline)}</span>
        <span class="muted">${r.done}/${r.total} steps | deadline ${esc(r.deadline_ct)} | started by ${esc(r.started_by)} ${esc(local(r.started_at))}</span></span></button>`;
    return `<div class="pr-top"><button class="btn spark" data-act="start"><svg><use href="#i-plus"/></svg>Start a run</button>
        <button class="btn ghost" data-act="templates"><svg><use href="#i-list"/></svg>Templates</button>
        <span class="muted">Records who did each step and when, instead of screenshots. Jarvis doesn't start SAP jobs.</span></div>
      ${S.form === "start" ? startHtml() : ""}
      <div class="pr-sec">Open runs</div>${open.length ? open.map(card).join("") : '<p class="muted">No run in progress.</p>'}
      <div class="pr-sec">Recent runs</div>${past.length ? past.map(card).join("") : '<p class="muted">None yet.</p>'}`;
  }

  function startHtml() {
    const opts = (S.templates || []).map((t) => `<option value="${esc(t.template_id)}">${esc(t.name)} (${t.steps.length} steps, deadline ${esc(S.weekdays[t.deadline_weekday])} ${esc(t.deadline_time)} Central)</option>`).join("");
    return `<div class="pb-rule"><div class="pb-teams-h">Start a run</div><div class="pi-fields">
        <div class="pi-field wide"><label for="prTpl">Template</label><select id="prTpl">${opts}</select></div>
        <div class="pi-field"><label for="prPpe">Pay period end</label><input id="prPpe" type="date" value="${lastFriday()}"></div>
        <div class="pi-field"><label for="prArea">Payroll area <span class="muted">(optional)</span></label><input id="prArea" maxlength="60" placeholder="e.g. US weekly"></div></div>
      <p class="muted pb-small">The deadline is the template's next deadline (e.g. Sunday 06:00 Central) after now.</p>
      <div class="pi-row"><button class="btn spark sm" data-act="start-go">Start</button><button class="btn ghost sm" data-act="cancel-form">Cancel</button></div></div>`;
  }

  function runHtml() {
    const { run, state: st, teams } = S.run;
    const left = st.minutes_to_deadline;
    const leftTxt = left == null ? "" : left < 0 ? `${mins(-left)} past the deadline` : `${mins(left)} left`;
    const steps = st.steps.map((s, i) => stepHtml(s, i, st)).join("");
    const open = st.status === "open";
    return `<div class="pr-top"><button class="btn ghost sm" data-act="back">&lsaquo; All runs</button>
        <b class="pr-title">${esc(run.template_name)} | PPE ${esc(run.ppe)}${run.payroll_area && run.payroll_area !== run.template_name ? ` | ${esc(run.payroll_area)}` : ""}</b>
        <span class="muted">started by ${esc(run.started_by_name || run.started_by)} ${esc(local(run.started_at))}</span></div>
      <div class="pr-banner ${st.rag}"><span class="pb-dot"></span><div><b>${esc(st.headline)}</b>
        <span>${st.done}/${st.total} steps done | deadline ${esc(st.deadline_ct)}${leftTxt ? ` (${esc(leftTxt)})` : ""}${open && st.projected_finish_ct ? ` | projected finish ${esc(st.projected_finish_ct)}` : ""}</span></div></div>
      <div class="pr-actions">
        ${open ? `<button class="btn ghost sm" data-act="teams"><svg><use href="#i-send"/></svg>Teams updates: ${teams.on ? `on, to ${esc(teams.recipients.map((p) => p.name).join(", "))}` : "off"}</button>` : ""}
        <button class="btn ghost sm" data-act="excel"><svg><use href="#i-report"/></svg>Audit export (Excel)</button>
        ${open ? `<button class="btn ghost sm" data-act="note"><svg><use href="#i-edit"/></svg>Add a note</button>
        <button class="btn ghost sm" data-act="end"><svg><use href="#i-check"/></svg>Close the run</button>` : ""}
        <button class="btn ghost sm" data-act="refresh"><svg><use href="#i-refresh"/></svg>Refresh</button></div>
      ${S.teams ? teamsHtml(teams) : ""}${S.form === "note" ? noteHtml() : ""}${S.form === "end" ? endHtml(st) : ""}
      <div class="pr-steps">${steps}</div>
      <div class="pr-sec">Job and file-transfer failure alerts in ServiceNow</div><div id="prAlerts"></div>
      <div class="pr-sec">Log <span class="muted">(entries are never edited or deleted; a correction is a new entry)</span></div>${logHtml()}`;
  }

  function stepHtml(s, i, st) {
    const [cls, label] = STATE[s.state];
    const open = st.status === "open";
    const times = [s.started_ct ? `started ${s.started_ct}` : "", s.done_ct ? `done ${s.done_ct}` : "",
                   s.actual_minutes != null ? `took ${mins(s.actual_minutes)}` : "",
                   s.elapsed_minutes != null ? `running ${mins(s.elapsed_minutes)}` : ""].filter(Boolean).join(" | ");
    const btns = !open ? "" : `<div class="pr-btns">
        ${s.state === "pending" || s.state === "problem" ? `<button class="btn ghost sm" data-ev="started" data-step="${esc(s.id)}">Started</button>` : ""}
        ${s.state !== "done" ? `<button class="btn spark sm" data-ev="done" data-step="${esc(s.id)}">Done</button>` : ""}
        ${s.state !== "done" ? `<button class="btn danger sm" data-ev="problem" data-step="${esc(s.id)}">Problem</button>` : ""}
        <button class="pr-link" data-time="${esc(s.id)}" title="Record a time other than now">${S.timeFor === s.id ? "use now" : "other time"}</button></div>`;
    const timeRow = S.timeFor === s.id ? `<div class="pr-inline"><label>It happened at <input type="datetime-local" id="prAt-${esc(s.id)}"></label><span class="muted">your local time; recorded alongside the time you enter it</span></div>` : "";
    const probRow = S.problemFor === s.id ? `<div class="pr-inline"><input id="prProb" maxlength="500" placeholder="What's wrong? e.g. DME job abended, tech team engaged (INC...)"><button class="btn danger sm" data-act="problem-go">Record problem</button><button class="btn ghost sm" data-act="cancel-form">Cancel</button></div>` : "";
    return `<div class="pr-step ${s.state}${st.current_step === s.id ? " current" : ""}"><span class="pr-num">${i + 1}</span>
      <div class="pr-step-m"><b>${esc(s.label)}</b>${s.help ? `<span class="muted">${esc(s.help)}</span>` : ""}
        <span class="pr-meta">${chip(cls, label)}${s.overrun ? chip("amber", "longer than expected") : ""} expected ${esc(mins(s.expected_minutes))} <span class="muted">(${esc(s.expected_source)})</span>${times ? ` | ${esc(times)}` : ""}${s.by ? ` | ${esc(s.by)}` : ""}</span>
        ${s.problem_note ? `<span class="pr-prob">${esc(s.problem_note)}</span>` : ""}${timeRow}${probRow}</div>${btns}</div>`;
  }

  function logHtml() {
    const { events, voided, state } = S.run;
    const label = Object.fromEntries(state.steps.map((s) => [s.id, s.label]));
    const NAMES = { started: "Started", done: "Done", problem: "Problem", note: "Note", correction: "Correction", run_completed: "Run completed", run_cancelled: "Run cancelled", teams_on: "Teams updates on", teams_off: "Teams updates off", teams_sent: "Teams update sent" };
    if (!events.length) return '<p class="muted">Nothing recorded yet.</p>';
    return `<div class="pr-log">${events.map((e) => {
      const v = voided.includes(e.event_id), claimed = e.at_utc !== e.recorded_at;
      let extra = ""; try { const d = e.data ? JSON.parse(e.data) : null; if (d?.recipients) extra = "to " + d.recipients.map((p) => p.name).join(", "); if (d?.sent) extra = `${d.sent.length} sent${d.failed?.length ? `, ${d.failed.length} failed` : ""}`; } catch { /* old row */ }
      const canFix = !v && !["correction", "teams_sent"].includes(e.event);
      return `<div class="pr-ev${v ? " void" : ""}"><span class="pr-ev-t" title="recorded ${esc(local(e.recorded_at))}">${esc(local(e.at_utc))}${claimed ? '<span class="muted"> (entered later)</span>' : ""}</span>
        <span><b>${esc(NAMES[e.event] || e.event)}</b>${e.step_id ? ` ${esc(label[e.step_id] || e.step_id)}` : ""}${e.note ? `: ${esc(e.note)}` : ""}${extra ? ` <span class="muted">${esc(extra)}</span>` : ""}${e.corrects_event_id ? ` <span class="muted">(voids entry ${esc(e.corrects_event_id.slice(0, 6))})</span>` : ""}${v ? ' <span class="muted">(corrected)</span>' : ""}</span>
        <span class="muted">${esc(e.recorded_by_name || e.recorded_by)}</span>${canFix ? `<button class="pr-link" data-fix="${esc(e.event_id)}">Correct</button>` : "<span></span>"}</div>`;
    }).join("")}</div>`;
  }

  function teamsHtml(teams) {
    const t = S.teams;
    return `<div class="pb-teams"><div class="pb-teams-h">Teams updates for your entries in this run</div>
      <p class="muted pb-small">When you record Done or Problem, Jarvis sends a short Teams message, from you, to up to 3 people. You see the message once here; after that it's sent for each of your entries in this run until you switch it off. Others on duty switch it on for themselves.</p>
      ${teams.on ? `<p>On, to <b>${esc(teams.recipients.map((p) => p.name).join(", "))}</b>.</p><div class="pi-row"><button class="btn danger sm" data-act="teams-off">Switch off</button><button class="btn ghost sm" data-act="cancel-teams">Close</button></div>`
      : `<label class="pi-label" for="prTo">Send to (up to 3 people, separated by commas)</label><input id="prTo" class="pb-in" maxlength="300" placeholder="e.g. Joetta Ames, Sherie Desadier" value="${esc(t.to || "")}">
      <div class="pi-row"><button class="btn sm" data-act="teams-preview"><svg><use href="#i-eye"/></svg>Preview</button><button class="btn ghost sm" data-act="cancel-teams">Cancel</button></div>
      ${t.preview ? `<div class="pr-preview"><div><b>To:</b> ${t.preview.recipients.map((p) => esc(`${p.name}${p.title ? " - " + p.title : ""} <${p.email}>`)).join("; ")}</div><pre>${esc(t.preview.sample)}</pre>
        <div class="pi-row"><button class="btn spark sm" data-act="teams-on">Switch on for my entries</button></div></div>` : ""}`}</div>`;
  }

  const noteHtml = () => `<div class="pr-inline box"><input id="prNote" maxlength="500" placeholder="e.g. Waiting on SAP tech for the Pre-DME rerun"><button class="btn sm" data-act="note-go">Add note</button><button class="btn ghost sm" data-act="cancel-form">Cancel</button></div>`;
  const endHtml = (st) => `<div class="pb-rule"><div class="pb-teams-h">Close the run</div>
      <div class="pi-row"><label><input type="radio" name="prOut" value="completed" checked> Completed</label><label><input type="radio" name="prOut" value="cancelled"> Cancelled</label></div>
      <input id="prEndNote" class="pb-in" maxlength="500" placeholder="${st.done < st.total ? "Required: not every step is marked done" : "Optional note"}" style="width:100%;margin-top:8px">
      <div class="pi-row"><button class="btn spark sm" data-act="end-go">Close the run</button><button class="btn ghost sm" data-act="cancel-form">Cancel</button><span class="muted">You can reopen it by correcting this entry.</span></div></div>`;

  function renderAlerts() {
    const box = $("#prAlerts"); if (!box) return;
    const a = S.alerts;
    box.innerHTML = !a ? '<p class="muted pi-loading">Reading ServiceNow with your access...</p>'
      : a.error ? `<p class="muted">${esc(a.error)}</p>`
      : !a.available ? '<p class="muted">Not available (needs the Payroll Week feature\'s ticket reader).</p>'
      : !a.alerts.length ? `<p class="muted">No job or file-transfer failure alerts in ${esc(a.team)} since the run started.</p>`
      : `<p class="muted pb-small">From ${esc(a.team)}, opened since the run started. They aren't linked to a step automatically.</p>` + a.alerts.map((t) => `<div class="pr-alert ${t.open ? "open" : ""}"><a href="${esc(t.url)}" target="_blank" rel="noopener">${esc(t.number)}</a> ${chip(t.open ? "red" : "mut", t.state)} ${esc(t.title)} <span class="muted">${esc(local(t.opened_at))}</span></div>`).join("");
  }

  function templatesHtml() {
    if (!S.templates) return '<p class="muted pi-loading">Loading templates...</p>';
    const t = S.editTpl;
    const list = S.templates.map((x) => `<div class="pr-rrow"><div><b>${esc(x.name)}</b> <span class="muted">${x.steps.length} steps | deadline ${esc(S.weekdays[x.deadline_weekday])} ${esc(x.deadline_time)} Central | ${x.default ? "built-in, not edited yet" : `edited by ${esc(x.updated_by)} ${esc(local(x.updated_at))}`}</span></div>
        <button class="btn ghost sm" data-edit="${esc(x.template_id)}"><svg><use href="#i-edit"/></svg>Edit</button></div>`).join("");
    const editor = !t ? "" : `<div class="pb-rule"><div class="pb-teams-h">Edit ${esc(t.name)}</div><div class="pi-fields">
        <div class="pi-field wide"><label for="prTN">Name</label><input id="prTN" maxlength="60" value="${esc(t.name)}"></div>
        <div class="pi-field"><label for="prTD">Deadline day (Central)</label><select id="prTD">${S.weekdays.map((d, i) => `<option value="${i}" ${i === t.deadline_weekday ? "selected" : ""}>${esc(d)}</option>`).join("")}</select></div>
        <div class="pi-field"><label for="prTT">Deadline time (Central)</label><input id="prTT" type="time" value="${esc(t.deadline_time)}"></div></div>
      <table class="pb-t pr-tpl"><thead><tr><th>#</th><th>Step</th><th>Help text</th><th>Expected minutes</th><th></th></tr></thead><tbody>
      ${t.steps.map((s, i) => `<tr data-i="${i}"><td>${i + 1}</td><td><input class="pb-in" data-k="label" maxlength="80" value="${esc(s.label)}"></td><td><input class="pb-in" data-k="help" maxlength="200" value="${esc(s.help || "")}"></td>
        <td><input class="pb-in" data-k="minutes" type="number" min="0" max="600" value="${s.minutes}"></td>
        <td class="pr-row-btns"><button class="pr-link" data-mv="-1" ${i === 0 ? "disabled" : ""}>up</button><button class="pr-link" data-mv="1" ${i === t.steps.length - 1 ? "disabled" : ""}>down</button><button class="pr-link" data-rm="1">remove</button></td></tr>`).join("")}</tbody></table>
      <div class="pi-row"><button class="btn ghost sm" data-act="tpl-add"><svg><use href="#i-plus"/></svg>Add step</button><button class="btn spark sm" data-act="tpl-save">Save template</button><button class="btn ghost sm" data-act="tpl-cancel">Cancel</button>
        <span class="muted">Runs already started keep the steps they started with.</span></div></div>`;
    return `<div class="pr-top"><button class="btn ghost sm" data-act="back">&lsaquo; All runs</button><b class="pr-title">Templates</b>
        <span class="muted">Steps from PAYROLL-34052. The expected minutes are estimates until two runs are completed; then Jarvis uses the real median.</span></div>${list}${editor}`;
  }

  /* ---------- actions ---------- */
  async function post(url, body, okMsg) {
    S.busy = true;
    try { const r = await api(url, { method: "POST", body }); if (okMsg) app().toast(okMsg, false, "success"); return r; }
    catch (e) { app().toast(e.message, true); if (e.data?.run_id) openRun(e.data.run_id); if (e.data?.needs_microsoft) $("#msBtn")?.click(); return null; }
    finally { S.busy = false; }
  }
  function applyRun(r, msg) { if (!r) return; S.run = r; S.form = null; S.timeFor = null; S.problemFor = null; render();
    if (r.teams_result?.message) app().toast(r.teams_result.message, !!r.teams_result.failed); else if (msg) app().toast(msg, false, "success"); }

  async function record(step, ev, note = "") {
    const atIn = $(`#prAt-${CSS.escape(step)}`);
    const at = atIn && atIn.value ? new Date(atIn.value).toISOString() : "";
    const label = S.run.state.steps.find((s) => s.id === step)?.label || step;
    applyRun(await post(`/api/payroll/runs/${S.run.run.run_id}/events`, { step_id: step, event: ev, at, note }), `${label}: ${ev} recorded.`);
  }

  async function excel() {
    try {
      const r = await fetch(`/api/payroll/runs/${S.run.run.run_id}/export`, { credentials: "include" });
      if (!r.ok) { let m = `HTTP ${r.status}`; try { m = (await r.json()).message || m; } catch { /* not JSON */ } throw new Error(m); }
      const blob = await r.blob(), fn = ((r.headers.get("Content-Disposition") || "").match(/filename="([^"]+)"/) || [])[1] || "payroll-run.xlsx";
      const url = URL.createObjectURL(blob), a = document.createElement("a");
      a.href = url; a.download = fn; document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 60000);
      app().toast(`Saved ${fn}.`, false, "success");
    } catch (e) { app().toast(e.message, true); }
  }

  function readTpl() {
    const t = S.editTpl; if (!t) return;
    t.name = $("#prTN")?.value ?? t.name; t.deadline_weekday = +($("#prTD")?.value ?? t.deadline_weekday); t.deadline_time = $("#prTT")?.value || t.deadline_time;
    $$(".pr-tpl tbody tr").forEach((tr) => { const s = t.steps[+tr.dataset.i]; $$("[data-k]", tr).forEach((inp) => { s[inp.dataset.k] = inp.dataset.k === "minutes" ? +inp.value : inp.value; }); });
  }

  function bind() {
    const id = () => S.run?.run.run_id;
    const acts = {
      reload: loadList, start: () => { S.form = "start"; render(); }, "cancel-form": () => { S.form = null; S.problemFor = null; render(); },
      templates: async () => { S.screen = "templates"; S.editTpl = null; if (!S.templates) await loadList(); render(); },
      back: () => { S.screen = "list"; S.run = null; S.editTpl = null; stopTimer(); render(); loadList(); },
      "start-go": async () => { const r = await post("/api/payroll/runs", { template_id: $("#prTpl").value, ppe: $("#prPpe").value, payroll_area: $("#prArea").value }, "Run started.");
        if (r) { S.form = null; S.run = r; S.screen = "run"; S.alerts = null; render(); loadAlerts(); startTimer(); } },
      refresh: () => openRun(id()), excel,
      note: () => { S.form = "note"; render(); $("#prNote")?.focus(); },
      "note-go": async () => applyRun(await post(`/api/payroll/runs/${id()}/events`, { event: "note", note: $("#prNote").value }), "Note added."),
      end: () => { S.form = "end"; render(); },
      "end-go": async () => applyRun(await post(`/api/payroll/runs/${id()}/end`, { outcome: $('input[name="prOut"]:checked').value, note: $("#prEndNote").value }), "Run closed."),
      "problem-go": () => record(S.problemFor, "problem", $("#prProb").value),
      teams: () => { S.teams = S.teams ? null : { to: "", preview: null }; render(); $("#prTo")?.focus(); },
      "cancel-teams": () => { S.teams = null; render(); },
      "teams-preview": async () => { S.teams.to = $("#prTo").value; const to = S.teams.to.split(",").map((x) => x.trim()).filter(Boolean);
        const r = await post(`/api/payroll/runs/${id()}/teams/preview`, { to }); if (r) { S.teams.preview = r; render(); } },
      "teams-on": async () => { const r = await post(`/api/payroll/runs/${id()}/teams`, { on: true, recipients: S.teams.preview.recipients }, "Teams updates switched on for your entries in this run.");
        if (r) { S.teams = null; applyRun(r); } },
      "teams-off": async () => { const r = await post(`/api/payroll/runs/${id()}/teams`, { on: false }, "Teams updates switched off."); if (r) { S.teams = null; applyRun(r); } },
      "tpl-add": () => { readTpl(); S.editTpl.steps.push({ label: "", help: "", minutes: 30 }); render(); },
      "tpl-cancel": () => { S.editTpl = null; render(); },
      "tpl-save": async () => { readTpl(); const t = S.editTpl;
        try { const r = await api(`/api/payroll/runs/templates/${encodeURIComponent(t.template_id)}`, { method: "PUT", body: { name: t.name, steps: t.steps, deadline_weekday: t.deadline_weekday, deadline_time: t.deadline_time } });
          S.templates = S.templates.map((x) => x.template_id === t.template_id ? r.template : x); S.editTpl = null; app().toast("Template saved.", false, "success"); render(); }
        catch (e) { app().toast(e.message, true); } },
    };
    $$("#prBody [data-act]").forEach((b) => b.onclick = () => acts[b.dataset.act]?.());
    $$("#prBody [data-run]").forEach((b) => b.onclick = () => openRun(b.dataset.run));
    $$("#prBody [data-ev]").forEach((b) => b.onclick = () => {
      if (b.dataset.ev === "problem") { S.problemFor = b.dataset.step; render(); $("#prProb")?.focus(); return; }
      record(b.dataset.step, b.dataset.ev);
    });
    $$("#prBody [data-time]").forEach((b) => b.onclick = () => { S.timeFor = S.timeFor === b.dataset.time ? null : b.dataset.time; render(); });
    $$("#prBody [data-fix]").forEach((b) => b.onclick = async () => {
      const reason = prompt("Why is this entry wrong? The entry stays in the log, marked as corrected.");
      if (reason == null) return;
      applyRun(await post(`/api/payroll/runs/${id()}/corrections`, { event_id: b.dataset.fix, reason }), "Correction recorded.");
    });
    $$("#prBody [data-edit]").forEach((b) => b.onclick = () => { const t = S.templates.find((x) => x.template_id === b.dataset.edit); S.editTpl = JSON.parse(JSON.stringify(t)); render(); });
    $$("#prBody .pr-tpl [data-mv]").forEach((b) => b.onclick = () => { readTpl(); const i = +b.closest("tr").dataset.i, j = i + +b.dataset.mv; const s = S.editTpl.steps; [s[i], s[j]] = [s[j], s[i]]; render(); });
    $$("#prBody .pr-tpl [data-rm]").forEach((b) => b.onclick = () => { readTpl(); S.editTpl.steps.splice(+b.closest("tr").dataset.i, 1); render(); });
  }

  window.JarvisRun = { show, state: S };
})();
