/* Payroll Help (restricted feature "payroll_intake"): describe -> details + similar incidents -> draft ticket.
   Every value the associate or ServiceNow supplied is escaped (esc) before it is put in HTML. */
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const app = () => window.JarvisApp;
  const esc = (s) => app().esc(s);
  const S = { types: null, writes: false, step: "describe", text: "", type: null, summary: "", fields: {}, terms: [],
              similar: null, similarError: "", draft: null, errors: {}, linked: null, busy: false, ai: true };

  async function loadTypes() {
    if (S.types) return;
    const r = await app().api("/api/payroll/intake/types");
    S.types = r.types; S.writes = !!r.writes_enabled;
  }
  const typeOf = (id) => (S.types || []).find((t) => t.id === id);

  async function show() {
    try { await loadTypes(); } catch (e) { $("#piBody").innerHTML = `<p class="muted">${esc(e.message)}</p>`; return; }
    render();
  }

  function reset() {
    Object.assign(S, { step: "describe", text: "", type: null, summary: "", fields: {}, terms: [], similar: null,
                       similarError: "", draft: null, errors: {}, linked: null, busy: false, ai: true });
    render();
  }

  async function start(problem) {          // from a chat proposal: pre-fill and classify straight away
    try { await loadTypes(); } catch (e) { app().toast(e.message, true); return; }
    reset();
    S.text = String(problem || "").slice(0, 3000);
    render();
    if (S.text.trim().length >= 10) classify();
  }

  function render() {
    const body = $("#piBody"); if (!body) return;
    if (S.step === "describe") body.innerHTML = describeHtml();
    else if (S.step === "details") body.innerHTML = detailsHtml();
    else body.innerHTML = draftHtml();
    bind();
  }

  /* ---------- step 1: describe ---------- */
  function describeHtml() {
    return `<div class="pi-steps">${steps(1)}</div>
      <label class="pi-label" for="piText">What's the problem?</label>
      <textarea id="piText" class="pi-text" maxlength="3000" placeholder="e.g. Associate asked for their replacement as direct deposit, but a live check printed in the off-cycle run on 11/14.">${esc(S.text)}</textarea>
      <p class="pi-note"><svg><use href="#i-lock"/></svg>Don't include Social Security or bank account numbers. A WIN is fine: it's never sent to the AI.</p>
      <div class="pi-row"><button class="btn spark" id="piClassify" ${S.busy ? "disabled" : ""}><svg><use href="#i-spark"/></svg>${S.busy ? "Reading it..." : "Continue"}</button></div>`;
  }

  async function classify() {
    const text = ($("#piText")?.value ?? S.text).trim();
    S.text = text;
    if (text.length < 10) { app().toast("Describe the problem in a sentence or two first.", true); return; }
    S.busy = true; render();
    try {
      const r = await app().api("/api/payroll/intake/classify", { method: "POST", body: { text } });
      Object.assign(S, { type: r.type, summary: r.summary || "", fields: { ...(r.fields || {}) }, terms: r.search_terms || [],
                         ai: !!r.ai, step: "details", errors: {}, similar: null, similarError: "", linked: null });
      if (!S.fields.associates) S.fields.associates = "1";
      S.busy = false; render(); findSimilar();
    } catch (e) { S.busy = false; render(); app().toast(e.message, true); }
  }

  /* ---------- step 2: details + similar ---------- */
  function fieldHtml(f) {
    const v = S.fields[f.id] ?? "", err = S.errors[f.id];
    const id = `pi-f-${f.id}`, req = f.required ? '<b class="pi-req" title="Required">*</b>' : "";
    let input;
    if (f.kind === "choice") input = `<select id="${id}" data-f="${f.id}"><option value="">Choose...</option>${f.options.map((o) => `<option ${o === v ? "selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
    else if (f.kind === "longtext") input = `<textarea id="${id}" data-f="${f.id}" rows="2" maxlength="1000">${esc(v)}</textarea>`;
    else {
      const type = f.kind === "date" ? "date" : "text";
      const extra = f.kind === "win" ? 'inputmode="numeric" maxlength="9" pattern="[0-9]{9}"' : f.kind === "number" ? 'inputmode="numeric" maxlength="7"' : 'maxlength="200"';
      input = `<input id="${id}" data-f="${f.id}" type="${type}" ${extra} value="${esc(v)}" placeholder="${esc(f.hint || "")}">`;
    }
    const wide = f.kind === "longtext" ? " wide" : "";
    return `<div class="pi-field${wide}${err ? " bad" : ""}"><label for="${id}">${esc(f.label)}${req}</label>${input}${err ? `<span class="pi-err">${esc(err)}</span>` : ""}</div>`;
  }

  function detailsHtml() {
    const t = typeOf(S.type) || S.types[S.types.length - 1];
    const opts = S.types.map((x) => `<option value="${x.id}" ${x.id === t.id ? "selected" : ""}>${esc(x.label)}</option>`).join("");
    const linkedNote = S.linked ? `<div class="pi-linked"><svg><use href="#i-check"/></svg><div><b>Good call: add a comment on ${esc(S.linked)} instead of raising a new ticket.</b>
        <span>Open it in ServiceNow and add what's new. If it turns out to be different, draft the new ticket below.</span></div></div>` : "";
    return `<div class="pi-steps">${steps(2)}</div>
      <div class="pi-grid">
        <div class="pi-main">
          <div class="pi-problem"><span class="muted">Problem:</span> ${esc(S.text)} <button class="btn ghost sm" id="piEditText" type="button"><svg><use href="#i-edit"/></svg>Edit</button></div>
          ${S.ai ? "" : '<p class="pi-note warn"><svg><use href="#i-alert"/></svg>The AI couldn\'t read it just now, so Jarvis guessed the issue type from keywords. Check it below.</p>'}
          <div class="pi-fields">
            <div class="pi-field wide"><label for="piType">Issue type</label><select id="piType">${opts}</select><span class="pi-help">${esc(t.description)}</span></div>
            <div class="pi-field wide"><label for="piSummary">Short summary <span class="muted">(becomes the ticket title)</span></label><input id="piSummary" maxlength="70" value="${esc(S.summary)}"></div>
            ${t.fields.map(fieldHtml).join("")}
          </div>
          ${linkedNote}
          <div class="pi-row"><button class="btn spark" id="piDraft" ${S.busy ? "disabled" : ""}><svg><use href="#i-report"/></svg>${S.busy ? "Drafting..." : "Draft the ticket"}</button>
            <span class="muted">Goes to <b>${esc(t.team)}</b>. Nothing is sent to ServiceNow yet.</span></div>
        </div>
        <aside class="pi-side"><div class="pi-side-h">Similar past incidents</div>${similarHtml()}</aside>
      </div>`;
  }

  function similarHtml() {
    if (S.similarError) return `<p class="muted">${esc(S.similarError)}</p>`;
    if (!S.similar) return '<p class="muted pi-loading">Searching your team\'s incidents from the last 6 months...</p>';
    const list = S.similar.incidents || [];
    const intro = `<p class="muted pi-small">Checked ${S.similar.searched} incidents in ${esc(S.similar.team)} for: ${S.similar.terms.map(esc).join(", ")}.</p>`;
    if (!list.length) return intro + '<p class="muted">No close matches. Draft a new ticket.</p>';
    return intro + list.map((i) => `<div class="pi-sim">
        <div class="pi-sim-h"><a href="${esc(i.url)}" target="_blank" rel="noopener">${esc(i.number)}</a><span class="pi-state">${esc(i.state)}</span></div>
        <div class="pi-sim-t">${esc(i.short_description)}</div>
        ${i.resolution ? `<div class="pi-sim-r"><b>How it was resolved:</b> ${esc(i.resolution)}</div>` : '<div class="pi-sim-r muted">No resolution note yet.</div>'}
        <div class="pi-row"><button class="btn ghost sm" data-same="${esc(i.number)}" type="button">Same issue</button>
          <a class="btn ghost sm" href="${esc(i.url)}" target="_blank" rel="noopener"><svg><use href="#i-ext"/></svg>Open</a></div></div>`).join("");
  }

  async function findSimilar() {
    const want = `${S.type}|${S.text}`; S.similarFor = want; S.similar = null; S.similarError = "";
    const side = $(".pi-side"); if (side) side.innerHTML = `<div class="pi-side-h">Similar past incidents</div>${similarHtml()}`;
    try {
      const r = await app().api("/api/payroll/intake/similar", { method: "POST", body: { type: S.type, text: S.text, search_terms: S.terms } });
      if (S.similarFor !== want) return; S.similar = r;
    } catch (e) { if (S.similarFor !== want) return; S.similarError = e.message; }
    if (S.step === "details") { const s = $(".pi-side"); if (s) { s.innerHTML = `<div class="pi-side-h">Similar past incidents</div>${similarHtml()}`; bindSimilar(); } }
  }

  function collect() {
    $$("#piBody [data-f]").forEach((n) => { S.fields[n.dataset.f] = n.value.trim(); });
    const s = $("#piSummary"); if (s) S.summary = s.value.trim();
  }

  async function makeDraft() {
    collect(); S.busy = true; S.errors = {}; render();
    // marked "Same issue" but raising anyway: that ticket is related, not "checked and different"
    if (S.linked && !(S.fields.related || "").toUpperCase().includes(S.linked)) S.fields.related = [S.fields.related, S.linked].filter(Boolean).join(", ");
    const checked = (S.similar?.incidents || []).map((i) => i.number).filter((n) => n !== S.linked);
    try {
      const r = await app().api("/api/payroll/intake/draft", { method: "POST", body: { type: S.type, text: S.text, fields: S.fields, summary: S.summary, checked } });
      S.draft = r; S.step = "draft"; S.busy = false; render();
    } catch (e) {
      S.busy = false; S.errors = (e.data && e.data.errors) || {};
      for (const m of (e.data && e.data.missing) || []) S.errors[m] = S.errors[m] || "Required";
      render(); app().toast(e.message, true);
      $("#piBody .pi-field.bad input, #piBody .pi-field.bad select, #piBody .pi-field.bad textarea")?.focus();
    }
  }

  /* ---------- step 3: draft ---------- */
  function draftHtml() {
    const d = S.draft;
    const raise = d.writes_enabled
      ? '<button class="btn spark" id="piRaise"><svg><use href="#i-ticket"/></svg>Review and raise in Jarvis</button>'
      : "";
    const note = d.writes_enabled ? "Opens the ServiceNow form in Jarvis, pre-filled. Nothing is raised until you press Submit there."
      : "Raising tickets straight from Jarvis isn't switched on yet. Copy the text, then paste it into a new ServiceNow incident.";
    return `<div class="pi-steps">${steps(3)}</div>
      <div class="pi-draft">
        <div class="pi-label">Title</div><div class="pi-out" id="piOutShort">${esc(d.short_description)}</div>
        <div class="pi-label">Description</div><pre class="pi-out" id="piOutDesc">${esc(d.description)}</pre>
        <div class="pi-meta"><span>Team: <b>${esc(d.assignment_group)}</b></span><span>Impact: ${d.impact} | Urgency: ${d.urgency}</span></div>
      </div>
      <p class="pi-note">${esc(note)}</p>
      <div class="pi-row">${raise}
        <button class="btn${d.writes_enabled ? " ghost" : " spark"}" id="piCopy"><svg><use href="#i-report"/></svg>Copy ticket text</button>
        <a class="btn ghost" id="piOpenSn" href="${esc(d.servicenow_url)}" target="_blank" rel="noopener"><svg><use href="#i-ext"/></svg>Open a new ServiceNow incident</a>
        <button class="btn ghost" id="piBack"><svg><use href="#i-edit"/></svg>Back to details</button></div>`;
  }

  async function copyDraft() {
    const d = S.draft, text = `${d.short_description}\n\n${d.description}`;
    try { await navigator.clipboard.writeText(text); app().toast("Copied. Paste it into the new ServiceNow incident.", false, "success"); }
    catch { app().toast("Couldn't copy automatically: select the text and press Ctrl+C.", true); }
  }

  function steps(n) {
    return ["Describe", "Details", "Draft"].map((label, i) => `<span class="${i + 1 === n ? "on" : i + 1 < n ? "done" : ""}">${i + 1}. ${label}</span>`).join("");
  }

  /* ---------- events ---------- */
  function bindSimilar() {
    $$("#piBody [data-same]").forEach((b) => b.onclick = async () => {
      S.linked = b.dataset.same; collect(); render();
      try { await app().api("/api/payroll/intake/linked", { method: "POST", body: { type: S.type, number: S.linked } }); } catch { /* counting only */ }
    });
  }

  function bind() {
    const on = (sel, fn) => { const n = $(sel); if (n) n.onclick = fn; };
    on("#piClassify", classify);
    const ta = $("#piText"); if (ta) ta.onkeydown = (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) classify(); };
    on("#piEditText", () => { collect(); S.step = "describe"; render(); $("#piText")?.focus(); });
    on("#piDraft", makeDraft);
    const typeSel = $("#piType");
    if (typeSel) typeSel.onchange = () => { collect(); S.type = typeSel.value; S.errors = {}; S.terms = []; render(); findSimilar(); };
    $$("#piBody [data-f]").forEach((n) => n.addEventListener("input", () => { if (S.errors[n.dataset.f]) { delete S.errors[n.dataset.f]; n.closest(".pi-field")?.classList.remove("bad"); n.parentElement.querySelector(".pi-err")?.remove(); } }));
    bindSimilar();
    on("#piCopy", copyDraft);
    on("#piBack", () => { S.step = "details"; render(); });
    on("#piRaise", () => {
      const d = S.draft;
      const opened = window.JarvisSNOW?.openIncidentForm({ op: "create", fields: { short_description: d.short_description, description: d.description, assignment_group: d.assignment_group, impact: d.impact, urgency: d.urgency } });
      if (!opened) app().toast("The ServiceNow form isn't available. Copy the text instead.", true);
    });
  }
  const resetBtn = document.getElementById("piReset"); if (resetBtn) resetBtn.onclick = reset;

  window.JarvisPayroll = { show, start, reset, state: S };
})();
