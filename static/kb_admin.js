/* Jarvis knowledge-base admin page. Every value an editor typed is rendered with textContent (never innerHTML). */
(() => {
  const $ = (id) => document.getElementById(id);
  const state = { data: null, editing: null, features: null };
  const FIELDS = { kind: "f-kind", question: "f-question", answer: "f-answer", keywords: "f-keywords", countries: "f-countries",
    locations: "f-locations", business_units: "f-bus", source_url: "f-url", source_label: "f-label", owner: "f-owner", valid_until: "f-valid" };

  function say(text, kind = "ok") {
    const m = $("msg");
    m.textContent = text || "";
    m.className = text ? kind : "";
    if (text && kind === "ok") setTimeout(() => { if (m.textContent === text) say(""); }, 4000);
  }

  async function api(method, url, body) {
    const r = await fetch(url, { method, credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
    let data = {};
    try { data = await r.json(); } catch { /* empty body */ }
    if (!r.ok) { const err = new Error(data.detail || `Request failed (${r.status})`); err.status = r.status; throw err; }
    return data;
  }

  function el(tag, props = {}, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
    }
    kids.flat().forEach((c) => c != null && n.append(c));
    return n;
  }

  const today = () => new Date().toISOString().slice(0, 10);
  function status(e) {
    if (e.valid_until && String(e.valid_until).slice(0, 10) < today()) return ["Expired", "expired"];
    return e.enabled ? ["Live", "live"] : ["Draft", "draft"];
  }
  const scope = (e) => [e.countries, e.locations, e.business_units].filter(Boolean).join(" · ") || "Everyone";
  const day = (v) => (v ? String(v).slice(0, 10) : "");

  function render() {
    const d = state.data;
    $("who").textContent = `Signed in as ${d.me}`;
    $("liveNote").textContent = `Saved changes are live on this server immediately and everywhere within ${d.refresh_minutes} minutes.`;
    const q = $("filter").value.trim().toLowerCase();
    const list = d.entries.filter((e) => !q || [e.question, e.answer, e.keywords].join(" ").toLowerCase().includes(q));
    const drafts = d.entries.filter((e) => !e.enabled).length;
    $("count").textContent = `${d.entries.length} total · ${d.entries.length - drafts} live · ${drafts} draft`;
    $("enableDraftsBtn").disabled = drafts === 0;
    const rows = $("rows");
    rows.replaceChildren(...list.map((e) => {
      const [label, cls] = status(e);
      return el("tr", {},
        el("td", {}, el("span", { class: `badge ${cls}`, text: label })),
        el("td", { text: e.kind === "directory" ? "Directory" : "FAQ" }),
        el("td", { class: "q" }, el("div", { text: e.question }), el("div", { class: "a", text: e.answer })),
        el("td", { text: scope(e) }),
        el("td", { text: day(e.valid_until) || "None" }),
        el("td", { text: `${day(e.updated_at)} ${e.updated_by ? "by " + e.updated_by : ""}` }),
        el("td", {}, el("div", { class: "row" },
          el("button", { class: "small", text: "Edit", onclick: () => openForm(e) }),
          el("button", { class: "small", text: e.enabled ? "Make draft" : "Make live", onclick: () => toggle([e.entry_id], !e.enabled) }),
          el("button", { class: "small danger", text: "Delete", onclick: () => remove(e) }))));
    }));
    if (!list.length) rows.replaceChildren(el("tr", {}, el("td", { colspan: "7", class: "note",
      text: d.entries.length ? "No entries match the filter." : "No entries yet. Click Load starter entries or New entry." })));

    const chips = $("editors");
    chips.replaceChildren(
      ...d.bootstrap_editors.map((m) => el("span", {}, el("span", { text: `${m} (built-in)` }))),
      ...d.editors.map((m) => el("span", {}, el("span", { text: m }),
        el("button", { class: "small danger", text: "Remove", onclick: () => removeEditor(m) }))));
  }

  async function load() {
    try {
      const [kbData, features] = await Promise.all([api("GET", "/api/kb"), api("GET", "/api/kb/features").catch((e) => ({ error: e }))]);
      state.data = kbData;
      state.features = features;
      ["listPanel", "editorsPanel", "testPanel", "featuresPanel"].forEach((id) => $(id).classList.remove("hidden"));
      $("denied").classList.add("hidden");
      render();
      renderFeatures();
    } catch (e) {
      if (e.status === 403) { $("denied").classList.remove("hidden"); return; }
      say(e.message, "err");
    }
  }

  /* ---------- Feature access ---------- */
  function renderFeatures() {
    const f = state.features, box = $("features");
    if (!f || f.error) {
      box.replaceChildren(el("p", { class: "note", text: `Feature access can't be loaded right now: ${f && f.error ? f.error.message : "unknown error"}` }));
      return;
    }
    $("featuresNote").textContent = `Changes are live on this server immediately and everywhere within ${f.refresh_minutes} minutes. `
      + `Default group: ${f.default_groups.join(", ")} (remove it on a feature to stop using it there).`;
    box.replaceChildren(...f.features.map((ft) => {
      const chip = (item, kind) => el("span", {},
        el("span", { text: item.value }),
        item.default ? el("span", { class: "tag", text: "default" }) : null,
        item.mine ? el("span", { class: "mine", text: kind === "group" ? "you're in this group" : "you" }) : null,
        el("button", { class: "small danger", text: "Remove", onclick: () => removeAccess(ft, kind, item.value) }));
      const input = el("input", { placeholder: "AD group name or name@example.com", maxlength: "200", style: "flex:1" });
      const add = () => addAccess(ft, input);
      input.addEventListener("keydown", (e) => { if (e.key === "Enter") add(); });
      return el("div", { class: "feature" },
        el("h3", { text: ft.label }),
        el("div", { class: "note", text: ft.description }),
        el("div", { class: "sub", text: "AD groups" }),
        el("div", { class: "chips" }, ft.groups.length ? ft.groups.map((g) => chip(g, "group")) : el("span", { class: "none", text: "No groups" })),
        el("div", { class: "sub", text: "People" }),
        el("div", { class: "chips" }, ft.emails.length ? ft.emails.map((m) => chip(m, "email")) : el("span", { class: "none", text: "No individual people" })),
        el("div", { class: "row", style: "margin-top:8px" }, input, el("button", { text: "Add", onclick: add })));
    }));
  }

  async function addAccess(ft, input) {
    const value = input.value.trim();
    if (!value) return;
    try {
      const r = await api("POST", `/api/kb/features/${encodeURIComponent(ft.id)}/access`, { value });
      say(`${ft.label}: added ${r.kind === "email" ? "" : "group "}${r.value}.`);
      await load();
    } catch (e) { say(e.message, "err"); }
  }

  async function removeAccess(ft, kind, value) {
    const lastOne = ft.groups.length + ft.emails.length === 1;
    const warn = lastOne ? "\n\nThis is the last one: only editors will see the feature." : "";
    if (!confirm(`Remove ${kind === "group" ? "group " : ""}${value} from ${ft.label}?${warn}`)) return;
    try {
      const q = new URLSearchParams({ kind, value });
      await api("DELETE", `/api/kb/features/${encodeURIComponent(ft.id)}/access?${q}`);
      say(`${ft.label}: removed ${value}.`);
      await load();
    } catch (e) { say(e.message, "err"); }
  }

  function openForm(entry) {
    state.editing = entry || null;
    $("formTitle").textContent = entry ? "Edit entry" : "New entry";
    for (const [k, id] of Object.entries(FIELDS)) $(id).value = entry ? (k === "valid_until" ? day(entry[k]) : entry[k] || "") : "";
    if (!entry) { $("f-kind").value = "faq"; $("f-owner").value = state.data.me; }
    $("f-enabled").checked = entry ? !!entry.enabled : true;
    $("formPanel").classList.remove("hidden");
    $("formPanel").scrollIntoView({ behavior: "smooth" });
    $("f-question").focus();
  }

  function closeForm() { state.editing = null; $("formPanel").classList.add("hidden"); }

  async function save(ev) {
    ev.preventDefault();
    const body = { enabled: $("f-enabled").checked };
    for (const [k, id] of Object.entries(FIELDS)) body[k] = $(id).value.trim();
    if (state.editing) body.entry_id = state.editing.entry_id;
    try {
      await api("POST", "/api/kb/entries", body);
      closeForm();
      say("Saved.");
      await load();
    } catch (e) { say(e.message, "err"); }
  }

  async function toggle(ids, enabled) {
    try { await api("POST", "/api/kb/entries/enabled", { entry_ids: ids, enabled }); say(enabled ? "Live." : "Moved to drafts."); await load(); }
    catch (e) { say(e.message, "err"); }
  }

  async function remove(e) {
    if (!confirm(`Delete this entry?\n\n${e.question}`)) return;
    try { await api("DELETE", `/api/kb/entries/${encodeURIComponent(e.entry_id)}`); say("Deleted."); await load(); }
    catch (err) { say(err.message, "err"); }
  }

  async function starter() {
    try {
      const r = await api("POST", "/api/kb/starter");
      say(r.added ? `Added ${r.added} starter entries as drafts. Review them, then make them live.` : "All starter entries are already here.");
      await load();
    } catch (e) { say(e.message, "err"); }
  }

  async function enableDrafts() {
    const ids = state.data.entries.filter((e) => !e.enabled).map((e) => e.entry_id);
    if (!ids.length || !confirm(`Make all ${ids.length} drafts live? Jarvis will start using them.`)) return;
    await toggle(ids, true);
  }

  async function addEditor() {
    const email = $("editorEmail").value.trim();
    if (!email) return;
    try { await api("POST", "/api/kb/editors", { email }); $("editorEmail").value = ""; say(`Added ${email}.`); await load(); }
    catch (e) { say(e.message, "err"); }
  }

  async function removeEditor(email) {
    if (!confirm(`Remove ${email} as an editor?`)) return;
    try { await api("DELETE", `/api/kb/editors/${encodeURIComponent(email)}`); say(`Removed ${email}.`); await load(); }
    catch (e) { say(e.message, "err"); }
  }

  async function testQuestion() {
    const q = $("testQ").value.trim();
    const out = $("testOut");
    if (!q) return;
    try {
      const r = await api("GET", `/api/kb/test?q=${encodeURIComponent(q)}`);
      if (r.answered) {
        const names = r.entry_ids.map((id) => (state.data.entries.find((e) => e.entry_id === id) || {}).question || id);
        out.replaceChildren(el("b", { text: "Answered from the knowledge base: " }), document.createTextNode(names.join("  |  ")));
      } else {
        out.replaceChildren(el("b", { text: "Not answered from the knowledge base. " }), document.createTextNode(r.why));
      }
    } catch (e) { say(e.message, "err"); }
  }

  $("form").addEventListener("submit", save);
  $("cancelBtn").addEventListener("click", closeForm);
  $("newBtn").addEventListener("click", () => openForm(null));
  $("starterBtn").addEventListener("click", starter);
  $("enableDraftsBtn").addEventListener("click", enableDrafts);
  $("addEditorBtn").addEventListener("click", addEditor);
  $("filter").addEventListener("input", () => state.data && render());
  $("testBtn").addEventListener("click", testQuestion);
  $("testQ").addEventListener("keydown", (e) => { if (e.key === "Enter") testQuestion(); });
  load();
})();
