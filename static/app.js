/* JARVIS client: no external dependencies */
(() => {
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const state = { profile: null, ms: { connected: false }, features: [], segment: localStorage.getItem("jarvis.seg") || "home_office",
    tts: localStorage.getItem("jarvis.tts") === "1", briefing: null, skills: [], busy: false };

  /* ---------- API ---------- */
  async function api(path, opts = {}) {
    const r = await fetch(path, { credentials: "include", headers: { "Content-Type": "application/json" }, ...opts,
      body: opts.body && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body });
    let data = null; try { data = await r.json(); } catch { /* empty */ }
    // Microsoft 365 dropped mid-session (any feature): show the reconnect banner right away, not at the next refresh
    if (r.status === 409 && data && data.needs_microsoft && state.ms.connected) {
      state.ms = { ...state.ms, connected: false, reauth_required: true }; state.msKnown = true; renderIdentity();
    }
    if (!r.ok) { const e = new Error((data && (data.message || data.detail)) || `HTTP ${r.status}`); e.status = r.status; e.data = data; throw e; }
    return data;
  }
  async function sse(path, body, onTok, onDone, onMeta) {
    const r = await fetch(path, { method: "POST", credentials: "include", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok || !r.body) throw new Error(`HTTP ${r.status}`);
    const rd = r.body.getReader(), dec = new TextDecoder(); let buf = "";
    for (;;) {
      const { value, done } = await rd.read(); if (done) break;
      buf += dec.decode(value, { stream: true });
      let i; while ((i = buf.indexOf("\n\n")) >= 0) {
        const line = buf.slice(0, i).trim(); buf = buf.slice(i + 2);
        if (!line.startsWith("data:")) continue;
        try { const d = JSON.parse(line.slice(5)); if (d.done) onDone && onDone(d); else if (d.t) onTok(d.t); else if (d.conversation_id || d.status) onMeta && onMeta(d); } catch { /* skip */ }
      }
    }
  }

  /* ---------- Markdown (small, safe) ---------- */
  function md(src) {
    let s = esc(src || "");
    const blocks = [];
    s = s.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, l, c) => { blocks.push(`<pre><code>${c}</code></pre>`); return `\u0000${blocks.length - 1}\u0000`; });
    const lines = s.split("\n"); const out = []; let i = 0;
    const inline = (t) => t.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>").replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    while (i < lines.length) {
      const l = lines[i];
      if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
        const row = (x) => x.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim()));
        const h = row(l); i += 2; const rows = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(row(lines[i++]));
        out.push(`<table><thead><tr>${h.map((c) => `<th>${c}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`);
        continue;
      }
      if (/^\s*[-*]\s+/.test(l)) { const it = []; while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) it.push(`<li>${inline(lines[i++].replace(/^\s*[-*]\s+/, ""))}</li>`); out.push(`<ul>${it.join("")}</ul>`); continue; }
      if (/^\s*\d+[.)]\s+/.test(l)) { const it = []; while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) it.push(`<li>${inline(lines[i++].replace(/^\s*\d+[.)]\s+/, ""))}</li>`); out.push(`<ol>${it.join("")}</ol>`); continue; }
      const h = l.match(/^(#{1,3})\s+(.*)$/); if (h) { out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`); i++; continue; }
      if (l.trim() === "") { i++; continue; }
      out.push(`<p>${inline(l)}</p>`); i++;
    }
    return out.join("").replace(/\u0000(\d+)\u0000/g, (_, n) => blocks[+n]);
  }

  /* ---------- UI helpers ---------- */
  // sounds are optional: if sfx.js didn't load, everything still works silently
  const SFX = window.SFX || { enabled: false, busy: (p) => p, unlock: () => Promise.resolve(false), setEnabled() {}, thinking() {},
    ...Object.fromEntries(["boot", "online", "nav", "click", "open", "close", "send", "reply", "success", "remove", "error", "notify", "alert", "micOn", "micOff"].map((k) => [k, () => {}])) };
  // sound: "notify" (default), "success", "error", or false for silent
  function toast(msg, err = false, sound) { const t = document.createElement("div"); t.className = "toast" + (err ? " err" : ""); t.textContent = msg; $("#toasts").appendChild(t); setTimeout(() => t.remove(), 4800);
    const s = sound === undefined ? (err ? "error" : "notify") : sound; if (s) SFX[s](); }
  function modal(title, html) { const wasOpen = !$("#modal").classList.contains("hidden"); $("#modalTitle").textContent = title; $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); if (!wasOpen) SFX.open(); }
  function closeModal() { if (!$("#modal").classList.contains("hidden")) SFX.close(); $("#modal").classList.add("hidden"); state.openResult = null; }
  $("#modalClose").onclick = closeModal; $("#modal").onclick = (e) => { if (e.target.id === "modal") closeModal(); };
  const TZ = () => -new Date().getTimezoneOffset();
  const fmtTime = (iso) => { if (!iso) return ""; const d = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : iso + "Z"); return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }); };
  const toDate = (iso) => new Date(iso && (iso.endsWith("Z") || iso.includes("+")) ? iso : (iso || "") + "Z");
  const initials = (n) => (n || "").replace(/,/g, " ").split(/\s+/).filter(Boolean).slice(0, 2).map((x) => x[0]).join("").toUpperCase() || "AI";

  /* ---------- Background particles ---------- */
  (function bg() {
    const c = $("#bg"), x = c.getContext("2d"); let W, H, P;
    const init = () => { W = c.width = innerWidth * devicePixelRatio; H = c.height = innerHeight * devicePixelRatio;
      P = Array.from({ length: Math.min(110, Math.floor(innerWidth / 14)) }, () => ({ x: Math.random() * W, y: Math.random() * H, vx: (Math.random() - .5) * .25, vy: (Math.random() - .5) * .25 })); };
    init(); addEventListener("resize", init);
    (function f() {
      x.clearRect(0, 0, W, H); const D = 140 * devicePixelRatio;
      for (const p of P) { p.x += p.vx; p.y += p.vy; if (p.x < 0 || p.x > W) p.vx *= -1; if (p.y < 0 || p.y > H) p.vy *= -1;
        x.fillStyle = "rgba(63,216,255,.55)"; x.beginPath(); x.arc(p.x, p.y, 1.3 * devicePixelRatio, 0, 7); x.fill(); }
      for (let i = 0; i < P.length; i++) for (let j = i + 1; j < P.length; j++) {
        const dx = P[i].x - P[j].x, dy = P[i].y - P[j].y, d = Math.hypot(dx, dy);
        if (d < D) { x.strokeStyle = `rgba(63,216,255,${.12 * (1 - d / D)})`; x.lineWidth = devicePixelRatio; x.beginPath(); x.moveTo(P[i].x, P[i].y); x.lineTo(P[j].x, P[j].y); x.stroke(); }
      }
      requestAnimationFrame(f);
    })();
  })();

  /* ---------- Boot ---------- */
  async function boot() {
    const lines = ["Initializing neural core...", "Establishing secure session...", "Resolving associate identity...",
      "Linking LLM provider...", "Probing Microsoft 365 connector...", "Loading private memory vault...", "Calibrating HUD... all systems nominal."];
    const log = $("#bootLog"), bar = $("#bootBar");
    const meP = api("/api/me").catch((e) => ({ error: e }));
    // browsers only allow sound after a click/keypress; if blocked, the "online" chime plays on the first interaction instead
    const audible = await SFX.unlock(); if (audible) { SFX.boot(); state.sfxGreeted = true; }
    for (let i = 0; i < lines.length; i++) {
      const d = document.createElement("div"); d.textContent = "> " + lines[i]; log.appendChild(d); log.scrollTop = 1e6;
      bar.style.width = ((i + 1) / lines.length * 100) + "%"; if (i) SFX.click(); await new Promise((r) => setTimeout(r, 230));
    }
    const me = await meP;
    if (!me.error) { state.profile = me.profile; state.ms = me.microsoft; state.msKnown = true; state.features = me.features || []; }
    applyFeatures();
    $("#boot").classList.add("fade"); $("#app").classList.remove("hidden"); if (audible) SFX.online();
    setTimeout(() => $("#boot").remove(), 900);
    renderIdentity(); checkEditorAccess(); loadBriefing(); loadHistory(); loadSkills(); fetchRoutines();
    const deep = location.hash.slice(1); if (deep && (deep.split("/")[0] === "dashboards" || document.getElementById("view-" + deep.split("/")[0]))) go(deep);
    if (new URLSearchParams(location.search).get("connected")) { toast("Microsoft 365 connected. Jarvis now sees your real inbox and calendar."); history.replaceState({}, "", "/"); }
    const msError = new URLSearchParams(location.search).get("ms_error");
    if (msError) { toast("Microsoft sign-in didn't finish: " + msError, true); history.replaceState({}, "", "/"); }
  }

  /* ---------- Identity / header ---------- */
  // Restricted features (payroll intake, payroll week board, overnight payroll run): anything marked
  // data-feature="<id>" stays hidden (CSS) unless /api/me lists the id. The server re-checks every feature call.
  const allowed = (id) => (state.features || []).includes(id);
  function applyFeatures() {
    $$("[data-feature]").forEach((n) => n.classList.toggle("feature-on", allowed(n.dataset.feature)));
  }
  function viewAllowed(view) {
    const node = document.getElementById("view-" + view);
    return !!node && (!node.dataset.feature || allowed(node.dataset.feature));
  }
  async function checkEditorAccess() {
    const wrap = $("#avatarWrap"), plain = $("#avatarPlain");
    try {
      const access = await api("/api/kb/editor-access");
      if (access.editor) { wrap.hidden = false; plain.hidden = true; }
    } catch { /* Denied or temporarily unavailable: no editor link. */ }
  }
  function closeAvatarMenu() {
    $("#avatarMenu").hidden = true;
    $("#avatar").setAttribute("aria-expanded", "false");
  }
  $("#avatar").addEventListener("click", () => {
    const menu = $("#avatarMenu");
    menu.hidden = !menu.hidden;
    $("#avatar").setAttribute("aria-expanded", String(!menu.hidden));
  });
  document.addEventListener("click", (event) => {
    if (!$("#avatarWrap").contains(event.target)) closeAvatarMenu();
  });
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeAvatarMenu(); });

  function renderIdentity() {
    const p = state.profile || { first_name: "there", display_name: "Associate", job_title: "", department: "" };
    const h = new Date().getHours();
    $("#greet").textContent = `${h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening"}, ${p.first_name}`;
    const parts = [p.job_title, p.department, p.work_location].filter((x) => x && x !== "Associate" && x !== "Global");
    if (p.manager_name) parts.push("Reports to " + p.manager_name);
    $("#who").textContent = parts.join("  |  ") || p.email || "Associate";
    $("#avatar").textContent = initials(p.display_name);
    $("#avatarPlain").textContent = initials(p.display_name);
    $("#heroName").textContent = p.first_name ? `, ${p.first_name}` : "";
    const on = !!state.ms.connected; const reauth = !on && !!state.ms.reauth_required;
    $("#msDot").className = "dot " + (on ? "on" : "demo");
    $("#msText").textContent = on ? "Microsoft 365 linked" : reauth ? "Microsoft 365 session expired" : "Microsoft 365: demo data";
    $("#msBtn").textContent = on ? "Disconnect" : reauth ? "Reconnect" : "Connect";
    renderMsBanner();
    const chip = $("#srcChip"); chip.querySelector(".dot").className = "dot " + (on ? "on" : "demo"); chip.querySelector("span:last-child").textContent = on ? "LIVE M365" : "DEMO MODE";
    $$("#segment button").forEach((b) => b.classList.toggle("on", b.dataset.seg === state.segment));
    $("#ttsBtn").classList.toggle("on", state.tts);
    renderSuggestions();
  }
  // Banner at the top whenever Microsoft 365 isn't connected (same look as the "routine is due" banner). Hidden with
  // the x until Jarvis is reloaded, and shown again if the account connects and later drops.
  function renderMsBanner() {
    const on = !!state.ms.connected, reauth = !on && !!state.ms.reauth_required;
    let b = $("#msBanner");
    if (on) state.msBannerHidden = false;
    if (on || !state.msKnown || state.msBannerHidden) { if (b) b.remove(); return; }
    if (!b) {
      b = document.createElement("div"); b.id = "msBanner"; b.className = "due-banner ms-banner"; b.setAttribute("role", "status");
      $("main").insertBefore(b, $("main").children[1]);          // above the routine reminder
    }
    const verb = reauth ? "Reconnect" : "Connect";
    b.innerHTML = `<svg><use href="#i-alert"/></svg><div><b>${reauth ? "Your Microsoft 365 session expired" : "Microsoft 365 isn't connected"}</b>`
      + `<span>Jarvis is showing sample data. ${verb} to use your real inbox, calendar and Teams, and to run routines.</span></div>`
      + `<button class="btn spark sm" id="msBannerBtn"><svg><use href="#i-refresh"/></svg>${verb}</button>`
      + `<button class="icon-btn sm" id="msBannerHide" title="Hide until you reload Jarvis" aria-label="Hide this reminder"><svg><use href="#i-x"/></svg></button>`;
    $("#msBannerBtn").onclick = connectMicrosoft;
    $("#msBannerHide").onclick = () => { state.msBannerHidden = true; b.remove(); };
  }
  async function startMicrosoftSignIn(kind) {
    try {
      const { auth_url } = await api("/api/microsoft/connect?kind=" + encodeURIComponent(kind));
      if (auth_url) { location.href = auth_url; return; }           // Microsoft sign-in, then back to Jarvis
      toast("Couldn't start the Microsoft sign-in. Please try again.", true);
    } catch (err) { toast(err.message, true); }
  }
  // Personal Microsoft accounts can't grant Teams chat / SharePoint permissions, so ask which kind before signing in.
  function connectMicrosoft() {
    modal("Connect Microsoft 365", `<p class="muted" style="margin:0 0 14px">Which Microsoft account do you want Jarvis to use?</p>
      <div style="display:grid;gap:10px">
        <button class="btn spark" id="msWork"><b>Work or school account</b>&nbsp;- Outlook, calendar, Teams and SharePoint</button>
        <button class="btn" id="msPersonal"><b>Personal account</b>&nbsp;- Outlook.com, Hotmail or Live: mail, calendar and OneDrive</button>
      </div>
      <p class="muted" style="margin:14px 0 0;font-size:12px">You'll sign in on Microsoft's own page. Jarvis never sees your password, and your mail and calendar stay between this PC and Microsoft.</p>`);
    $("#msWork").onclick = () => startMicrosoftSignIn("work");
    $("#msPersonal").onclick = () => startMicrosoftSignIn("personal");
  }
  $("#msBtn").onclick = async (e) => {
    if (!state.ms.connected) return connectMicrosoft(e);
    try { await api("/api/microsoft/disconnect", { method: "POST" }); state.ms.connected = false; renderIdentity(); toast("Microsoft account disconnected."); }
    catch (err) { toast(err.message, true); }
  };
  setInterval(() => { const d = new Date(); $("#clock").textContent = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    $("#date").textContent = d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" }).toUpperCase(); }, 1000);

  $$("#segment button").forEach((b) => b.onclick = () => { state.segment = b.dataset.seg; localStorage.setItem("jarvis.seg", state.segment); renderIdentity(); });

  /* ---------- Navigation ---------- */
  function go(view, opts = {}) {
    // "servicenow/<dashboard id>" deep-links one dashboard: the part after "/" goes to the Dashboards screen.
    // "dashboards" is an alias of the same screen (it was called ServiceNow before Jira dashboards were added).
    let [base, sub] = String(view).split("/"); if (base === "dashboards") base = "servicenow"; view = base;
    if (!viewAllowed(view)) view = "command";
    const full = sub && view === "servicenow" ? `${view}/${sub}` : view;
    // real browser history, so "go back" (voice) and the Back/Forward buttons move between screens
    const url = view === "command" ? location.pathname : "#" + full;
    if ((location.hash.slice(1) || "command") !== full && !opts.fromHistory) history.pushState({ view: full }, "", url);
    if (!$("#view-" + view)?.classList.contains("active")) SFX.nav();
    $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
    $$(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + view));
    if (view === "tasks") loadTasks(); if (view === "autonomy") loadRoutines(); if (view === "audit") loadAudit();
    if (view === "servicenow") window.JarvisSNOW?.show(sub || null);
    if (view === "payroll") window.JarvisPayroll?.show();
    if (view === "payrollweek") window.JarvisBoard?.show();
    if (view === "triage" && !$("#tU").children.length) runTriage();
    // generic hook for optional screens that register themselves (they add their own nav item and view)
    window.dispatchEvent(new CustomEvent("jarvis:view", { detail: { view, sub: sub || null } }));
  }
  $$("#nav a").forEach((a) => a.onclick = () => go(a.dataset.view));
  window.addEventListener("popstate", () => {
    const v = location.hash.slice(1) || "command";
    if (!$("#modal").classList.contains("hidden")) closeModal();
    if (document.getElementById("view-" + v.split("/")[0])) go(v, { fromHistory: true });
  });

  /* ---------- Briefing / telemetry ---------- */
  const REFRESH_MS = 5 * 60 * 1000;     // auto-refresh cadence
  const STALE_MS = 10 * 60 * 1000;      // label turns amber after this
  const telem = { lastOk: 0, inflight: null, failed: false };

  function setGauge(id, val, max, label) { const g = $("#" + id); g.querySelector(".g-num").textContent = label ?? val;
    g.querySelector(".val").style.strokeDashoffset = 264 - 264 * Math.min(1, max ? val / max : 0); }

  function ago(ms) { const s = Math.round(ms / 1000); if (s < 45) return "just now"; const m = Math.round(s / 60);
    return m < 60 ? `${m} min ago` : `${Math.floor(m / 60)}h ${m % 60}m ago`; }
  function renderUpdated() {
    const el = $("#telemUpd"); if (!el) return;
    if (telem.inflight) { el.textContent = "Updating..."; el.className = "upd"; return; }
    if (!telem.lastOk) { el.textContent = telem.failed ? "Update failed" : "--"; el.className = "upd" + (telem.failed ? " err" : ""); return; }
    const age = Date.now() - telem.lastOk;
    el.textContent = (telem.failed ? "Retry failed | " : "Updated ") + ago(age);
    el.className = "upd" + (telem.failed ? " err" : age > STALE_MS ? " stale" : "");
    el.title = "Last updated " + new Date(telem.lastOk).toLocaleTimeString();
  }

  function renderNextUp() {
    const b = state.briefing; if (!b) return;
    const now = Date.now();
    const n = (b.events || []).filter((e) => !e.all_day && toDate(e.end) > now).sort((a, c) => toDate(a.start) - toDate(c.start))[0];
    const box = $("#nextUp");
    if (!n) { box.className = "next-up muted"; box.textContent = "Nothing else on your calendar today. Enjoy the focus time."; box.dataset.id = ""; return; }
    const mins = Math.ceil((toDate(n.start) - now) / 60000); const live = mins <= 0;
    const count = live ? "IN PROGRESS" : mins < 60 ? `T-${mins}m` : `T-${Math.floor(mins / 60)}h ${mins % 60}m`;
    if (box.dataset.id === n.id && box.querySelector(".nu-c")) {   // only tick the counter, no re-render flicker
      const c = box.querySelector(".nu-c"); c.textContent = count; c.classList.toggle("live", live); return;
    }
    box.dataset.id = n.id; box.className = "next-up";
    box.innerHTML = `<div class="nu-t">${esc(n.subject)}</div><div class="nu-c ${live ? "live" : ""}">${count}</div><div class="nu-m">${fmtTime(n.start)}-${fmtTime(n.end)} | ${esc(n.location || (n.online ? "Teams" : ""))}</div>${n.join_url ? `<a class="btn sm" style="margin-top:10px" href="${esc(n.join_url)}" target="_blank">Join</a>` : ""}`;
  }

  function renderTimelines() {
    const b = state.briefing; if (!b) return; const now = Date.now();
    const tl = (cls) => (e) => { const past = toDate(e.end) < now; const t = e.all_day ? "ALL DAY" : fmtTime(e.start); return cls === "mini"
      ? `<div class="mt ${past ? "past" : ""}"><b>${t}</b><span>${esc(e.subject)}</span></div>`
      : `<div class="tl ${past ? "past" : ""}"><div class="tl-time">${e.all_day ? "ALL DAY" : fmtTime(e.start) + "-" + fmtTime(e.end)}</div><div class="tl-t">${esc(e.subject)}</div><div class="tl-m">${esc(e.location || "")}${e.organizer ? " | " + esc(e.organizer) : ""}</div></div>`; };
    $("#miniTimeline").innerHTML = b.events.map(tl("mini")).join("") || '<div class="muted">No meetings today.</div>';
    $("#timeline").innerHTML = b.events.map(tl("full")).join("") || '<div class="muted">No meetings today.</div>';
  }

  function loadBriefing(opts = {}) {
    if (telem.inflight) return telem.inflight;          // coalesce overlapping triggers
    $("#telemRefresh")?.classList.add("spin");
    telem.inflight = (async () => {
    renderUpdated();
    try {
      const b = await api("/api/briefing?tz=" + TZ()); state.briefing = b;
      if (b.microsoft && (!state.msKnown || b.microsoft.connected !== !!state.ms.connected || b.microsoft.reauth_required !== !!state.ms.reauth_required)) {
        state.ms = { ...state.ms, ...b.microsoft }; state.msKnown = true; renderIdentity();
      }
      const s = b.stats; const demo = b.source === "demo";
      setGauge("g-unread", s.unread, 30); setGauge("g-meet", s.meetings, 8); setGauge("g-task", s.open_tasks, 15);
      setGauge("g-focus", s.focus_minutes, 480, (s.focus_minutes / 60).toFixed(1) + "h");
      $("#telemSrc").innerHTML = demo ? '<span class="badge-demo">DEMO</span>' : "live";
      $("#navUnread").textContent = s.unread; $("#navUnread").classList.toggle("hidden", !s.unread);
      $("#navTasks").textContent = s.open_tasks; $("#navTasks").classList.toggle("hidden", !s.open_tasks);
      $("#nextUp").dataset.id = ""; renderNextUp(); renderTimelines();
      $("#calCount").innerHTML = `${b.events.length} events ${demo ? '<span class="badge-demo">DEMO</span>' : ""}`;
      $("#mailCount").innerHTML = `${s.unread} unread ${demo ? '<span class="badge-demo">DEMO</span>' : ""}`;
      $("#mailList").innerHTML = b.emails.map((m) => `<div class="li ${m.importance === "high" ? "high" : ""}"><div class="li-t">${esc(m.subject)}</div><div class="li-m">${esc(m.from_name || m.from)} | ${fmtTime(m.received)}</div></div>`).join("") || '<div class="muted">Inbox zero. Impressive.</div>';
      $("#chatList").innerHTML = (b.chats || []).map((c) => `<div class="chatc"><div class="li-t">${esc(c.topic)}</div><div class="li-m">${esc((c.preview || "").replace(/<[^>]+>/g, ""))}</div></div>`).join("") || '<div class="muted">No recent chats.</div>';
      telem.lastOk = Date.now(); telem.failed = false;
    } catch (e) {
      telem.failed = true;
      if (!opts.silent) toast("Couldn't load briefing: " + e.message, true);
    } finally {
      telem.inflight = null; $("#telemRefresh")?.classList.remove("spin"); renderUpdated();
    }
    })();
    return telem.inflight;
  }

  /* Auto-refresh: every 5 min while visible, immediately on tab return if stale, manual button */
  function autoRefresh() { if (document.visibilityState === "visible" && Date.now() - telem.lastOk >= REFRESH_MS - 1000) loadBriefing({ silent: true }); }
  setInterval(autoRefresh, 30 * 1000);   // cheap check; only fetches when 5 min have elapsed AND tab is visible
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible") return;
    if (Date.now() - telem.lastOk >= 60 * 1000) loadBriefing({ silent: true });   // back on tab: refresh if >1 min old
    renderNextUp(); renderUpdated();
  });
  $("#telemRefresh").onclick = () => loadBriefing();
  /* Client-side tick: countdown + 'updated x ago' label every 30s, timelines re-dim past events each minute */
  setInterval(() => { renderNextUp(); renderUpdated(); }, 30 * 1000);
  setInterval(renderTimelines, 60 * 1000);
  async function runBriefing({ silent = false } = {}) {
    const btn = $("#briefBtn"); btn.disabled = true; $("#briefText").innerHTML = '<div class="skeleton"></div>';
    let text = null;
    try { const r = await SFX.busy(api("/api/briefing/narrative?tz=" + TZ(), { method: "POST" }), { done: "reply" }); text = r.narrative; $("#briefText").innerHTML = md(text); if (!silent) speak(text); }
    catch (e) { $("#briefText").innerHTML = `<p class="muted">${esc(e.message)}</p>`; }
    btn.disabled = false; return text;
  }
  $("#briefBtn").onclick = () => runBriefing();

  /* ---------- Chat ---------- */
  const SUGS = {
    home_office: ["What needs my attention today?", "Triage my inbox and draft replies to anything urgent", "Find 30 minutes tomorrow for a 1:1 with my manager", "Summarize my meetings and prep me for the next one"],
    store: ["Build my shift huddle for this morning", "What's the spill cleanup protocol?", "Draft an incident ticket: broken freezer door in aisle 12", "Translate 'Can I help you find something?' to Spanish"],
    supply_chain: ["Plan my dock assignments for the next shift", "A trailer arrived 2 hours early, where should it go?", "Help me file an ASN shortage claim", "Summarize today's exceptions for my ops manager"],
  };
  function renderSuggestions() { $("#sugs").innerHTML = SUGS[state.segment].map((s) => `<button class="sug">${esc(s)}</button>`).join("");
    $$("#sugs .sug").forEach((b) => b.onclick = () => send(b.textContent)); }
  function addMsg(role, html) {
    $("#hero")?.classList.add("hidden");
    const el = document.createElement("div"); el.className = `msg ${role}`;
    el.innerHTML = `<div class="av">${role === "user" ? esc(initials(state.profile?.display_name)) : ""}</div><div class="bubble md">${html}</div>`;
    $("#chat").appendChild(el); $("#chat").scrollTop = 1e9; return el.querySelector(".bubble");
  }
  /* ---------- Conversations: one open at a time, others in History ---------- */
  // The open conversation id is kept per browser tab, so a refresh reopens it; a new tab starts fresh.
  const CONVO_KEY = "jarvis.convo";
  state.convo = sessionStorage.getItem(CONVO_KEY) || null;
  function setConvo(id) { state.convo = id || null; if (id) sessionStorage.setItem(CONVO_KEY, id); else sessionStorage.removeItem(CONVO_KEY); renderConvoBar(); }
  function clearChatView() { $$("#chat .msg").forEach((m) => m.remove()); $("#hero").classList.remove("hidden"); }
  function renderConvoBar() {
    $("#clearBtn").disabled = !state.convo;
    $("#clearBtn").title = state.convo ? "Delete this conversation" : "Nothing to delete yet";
    $("#convoTitle").textContent = state.convoTitle && state.convo ? state.convoTitle : "";
  }
  async function loadHistory() {
    if (!state.convo) { renderConvoBar(); return; }
    try { await openConversation(state.convo, { quiet: true }); }
    catch { setConvo(null); }   // deleted elsewhere / memory unavailable: start fresh
  }
  async function openConversation(id, { quiet = false } = {}) {
    const { conversation, messages } = await api(`/api/conversations/${encodeURIComponent(id)}`);
    clearChatView();
    messages.forEach((m) => addMsg(m.role === "user" ? "user" : "bot", md(m.content)));
    state.convoTitle = conversation.title; setConvo(id);
    if (!quiet) { SFX.nav(); go("command"); }
  }
  function newChat() {
    if (state.busy) return toast("Jarvis is still answering. One moment.", true);
    if (!state.convo && !$("#chat .msg")) { $("#input").focus(); return; }   // already on a fresh chat
    clearChatView(); state.convoTitle = ""; setConvo(null); SFX.open(); $("#input").focus();
  }
  async function deleteCurrent() {
    if (!state.convo) return;
    if (!confirm("Delete this conversation? Your other conversations stay in History.")) return;
    try { await api(`/api/conversations/${encodeURIComponent(state.convo)}`, { method: "DELETE" });
      clearChatView(); state.convoTitle = ""; setConvo(null); SFX.remove(); toast("Conversation deleted.", false, false); }
    catch (e) { toast("Couldn't delete: " + e.message, true); }
  }
  const fmtWhenShort = (iso) => { const d = toDate(iso), now = new Date(), y = new Date(now); y.setDate(now.getDate() - 1);
    const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (d.toDateString() === now.toDateString()) return "Today, " + t;
    if (d.toDateString() === y.toDateString()) return "Yesterday, " + t;
    return d.toLocaleDateString([], { day: "numeric", month: "short", year: d.getFullYear() === now.getFullYear() ? undefined : "numeric" }) + ", " + t; };
  async function showHistory() {
    modal("Previous conversations", `<input class="hist-search" id="histQ" placeholder="Search conversations..."/><div class="hist-list" id="histList"><div class="skeleton"></div><div class="skeleton"></div></div>`);
    let all = [];
    try { all = (await api("/api/conversations")).conversations; }
    catch (e) { $("#histList").innerHTML = `<p class="muted">History is unavailable right now: ${esc(e.message)}</p>`; return; }
    const render = () => {
      const q = $("#histQ").value.trim().toLowerCase();
      const list = all.filter((c) => !q || c.title.toLowerCase().includes(q));
      $("#histList").innerHTML = list.map((c) => `<div class="hist-item ${c.id === state.convo ? "current" : ""}" data-id="${esc(c.id)}" tabindex="0" role="button">
          <div class="hi-main"><div class="hi-t">${esc(c.title)}${c.id === state.convo ? ' <span class="hi-now">OPEN</span>' : ""}</div>
          <div class="hi-m">${esc(fmtWhenShort(c.updated_at))} | ${c.message_count} message${c.message_count === 1 ? "" : "s"}</div></div>
          <button class="icon-btn sm danger-ic" data-del="1" title="Delete this conversation"><svg><use href="#i-trash"/></svg></button></div>`).join("")
        || `<p class="muted" style="padding:8px 2px">${all.length ? "No conversations match your search." : "No previous conversations yet. Start chatting and they'll appear here."}</p>`;
      $$("#histList .hist-item").forEach((el) => {
        const open = async () => { try { closeModal(); await openConversation(el.dataset.id); } catch (e) { toast("Couldn't open: " + e.message, true); } };
        el.onclick = (e) => { if (!e.target.closest("[data-del]")) open(); };
        el.onkeydown = (e) => { if (e.key === "Enter") open(); };
        el.querySelector("[data-del]").onclick = async () => {
          if (!confirm("Delete this conversation?")) return;
          try { await api(`/api/conversations/${encodeURIComponent(el.dataset.id)}`, { method: "DELETE" });
            all = all.filter((c) => c.id !== el.dataset.id); SFX.remove();
            if (el.dataset.id === state.convo) { clearChatView(); state.convoTitle = ""; setConvo(null); }
            render(); }
          catch (e) { toast("Couldn't delete: " + e.message, true); }
        };
      });
    };
    $("#histQ").oninput = render; render(); $("#histQ").focus();
  }
  $("#newChatBtn").onclick = newChat;
  $("#historyBtn").onclick = showHistory;
  function actionCard(bubble, action) {
    const p = action.params || {}; const card = document.createElement("div"); card.className = "action-card";
    const labels = { draft_email: "Outlook draft", draft_reply: "Reply draft", create_event: "Calendar event", cancel_event: "Cancel meeting", update_event: "Update meeting", recall_email: "Recall email", add_task: "Task", create_routine: "Routine (Level 2)", send_teams_message: "Teams message", send_email: "Send email", snow_dashboard: "Incident dashboard", jira_dashboard: "Jira dashboard", snow_incident: "ServiceNow incident", payroll_intake: "Payroll ticket" };
    const SN_OPS = { create: "Raise a new incident", update: "Update an incident", notes: "Add a note", assign: "Reassign an incident", resolve: "Resolve an incident" };
    const sends = action.type === "send_teams_message" || action.type === "send_email";
    // a resolved person from the company directory: "Priya Sharma - Senior Engineer, Seattle <priya.sharma@contoso.com>"
    const who = (list) => (list || []).map((x) => typeof x === "string" ? x : `${x.name}${x.title || x.office ? " - " + [x.title, x.office].filter(Boolean).join(", ") : ""} <${x.email}>`).join("\n    ");
    const tzName = Intl.DateTimeFormat().resolvedOptions().timeZone || "local";
    const fmtWhen = (iso) => toDate(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
    const cur = action.current || {};   // real state of the targeted meeting/email, verified server-side
    const curWhen = cur.start ? `${fmtWhen(cur.start)} - ${fmtTime(cur.end)}  (${tzName})` : "";
    const changes = () => { const c = [];
      if (p.subject) c.push(`Title -> ${p.subject}`);
      if (p.start || p.end) c.push(`When -> ${fmtWhen(p.start || cur.start)}${p.end ? " - " + fmtTime(p.end) : " (same duration)"}`);
      if ((p.add_attendees || []).length) c.push(`Add -> ${p.add_attendees.join(", ")}`);
      if ((p.remove_attendees || []).length) c.push(`Remove -> ${p.remove_attendees.join(", ")}`);
      if (p.body) c.push(`Notes -> ${p.body}`);
      return c.join("\n") || "(no changes)"; };
    const detail = action.type === "create_event" ? `${p.subject}\n${fmtWhen(p.start)} - ${fmtTime(p.end)}  (${tzName})\nAttendees: ${(p.attendees || []).join(", ") || "none"}\n\n${p.body || ""}`
      : action.type === "cancel_event" ? `${cur.subject}\n${curWhen}${cur.recurring ? `\nRecurring: cancels ${p.scope === "series" ? "the WHOLE series" : "this occurrence only"}` : ""}\nAttendees notified: ${(cur.attendees || []).join(", ") || "none"}${p.comment ? `\n\nMessage: ${p.comment}` : ""}`
      : action.type === "update_event" ? `${cur.subject}\nNow: ${curWhen}\n\n${changes()}\n\nAttendees get the updated invite.`
      : action.type === "recall_email" ? `${cur.subject}\nSent: ${cur.sent ? fmtWhen(cur.sent) : "-"}  To: ${(cur.to || []).join(", ")}\n\nOpens it in Outlook so you can click "Recall message", and saves this reply-all draft as a backup:\n${p.note || "Please disregard my previous email."}`
      : action.type === "draft_email" ? `To: ${(p.to || []).join(", ")}\nSubject: ${p.subject}\n\n${p.body}`
      : action.type === "send_teams_message" ? `To: ${who(p.to)}\nVia: Microsoft Teams chat, as you\n\n${p.message}`
      : action.type === "send_email" ? `To: ${who(p.to)}${(p.cc || []).length ? `\nCc: ${who(p.cc)}` : ""}\nSubject: ${p.subject}\nFrom: you (a copy goes to your Sent Items)\n\n${p.body}`
      : action.type === "draft_reply" ? p.body : action.type === "add_task" ? `${p.title}  [${p.priority || "normal"}]${p.due ? "  due " + p.due : ""}`
      : action.type === "snow_dashboard" ? `${p.request || action.title || ""}\n\nBuilds a private dashboard in Jarvis from your own ServiceNow access. Nothing in ServiceNow changes, and you can customise it afterwards.`
      : action.type === "jira_dashboard" ? `${p.request || action.title || ""}\n\nBuilds a private Jira dashboard in Jarvis from your own Jira access. Nothing in Jira changes, and you can customise it afterwards.`
      : action.type === "snow_incident" ? `${SN_OPS[p.op] || "Incident change"}${p.number ? "  " + p.number : ""}\n${Object.entries(p.fields || {}).map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`).join("\n")}\n\nOpens the ServiceNow form pre-filled so you can check it. ServiceNow only changes when you press Submit there.`
      : action.type === "payroll_intake" ? `${p.problem || action.title || ""}\n\nOpens Payroll Help: it asks for the details the payroll team needs, shows similar past incidents and drafts the ticket. Nothing is raised until you choose to.`
      : `${p.name}\n${p.description || ""}\nSchedule: ${p.schedule || "-"}`;
    card.innerHTML = `<div class="ah"><svg><use href="#i-shield"/></svg>Approval required | ${esc(labels[action.type] || action.type)}</div><div class="at">${esc(action.title || "")}</div><pre>${esc(detail)}</pre><div class="row"><button class="btn spark sm" data-a="ok">${sends ? "Send" : action.type === "snow_incident" ? "Open the form" : action.type === "payroll_intake" ? "Open Payroll Help" : action.type === "snow_dashboard" || action.type === "jira_dashboard" ? "Build dashboard" : "Approve &amp; execute"}</button><button class="btn danger sm" data-a="no">${sends ? "Don't send" : "Dismiss"}</button></div>`;
    bubble.appendChild(card);
    card.querySelector('[data-a="no"]').onclick = () => { card.classList.add("resolved"); card.querySelector(".row").innerHTML = `<span class="muted">${sends ? "Not sent." : "Dismissed. Nothing was changed."}</span>`; };
    card.approve = () => new Promise((resolve) => { card.onDone = resolve; card.querySelector('[data-a="ok"]').click(); });
    card.dismiss = () => card.querySelector('[data-a="no"]').click();
    card.querySelector('[data-a="ok"]').onclick = async (e) => {
      if (action.type === "payroll_intake") {    // opens the restricted Payroll Help screen with the problem filled in
        const ok = allowed("payroll_intake") && !!window.JarvisPayroll;
        if (ok) { go("payroll"); window.JarvisPayroll.start(p.problem || action.title || ""); }
        card.classList.add("resolved"); card.querySelector(".row").innerHTML = `<span style="color:var(--green)">${ok ? "Opened Payroll Help." : "Payroll Help isn't available for your account."}</span>`;
        card.onDone?.({ ok, message: ok ? "Payroll Help opened." : "Not available." }); return;
      }
      if (action.type === "snow_incident") {     // never written from chat: the form does preview + explicit Submit
        const opened = window.JarvisSNOW?.openIncidentForm({ op: p.op, number: p.number, fields: p.fields || {} });
        card.classList.add("resolved"); card.querySelector(".row").innerHTML = `<span style="color:var(--green)">${opened ? "Opened the ServiceNow form. Check it and press Submit when ready." : "The ServiceNow screen isn't available."}</span>`;
        card.onDone?.({ ok: !!opened, message: opened ? "Form opened." : "Not available." }); return;
      }
      e.target.disabled = true;
      if (action.type === "snow_dashboard" || action.type === "jira_dashboard") card.querySelector(".row").insertAdjacentHTML("beforeend", `<span class="muted sn-building">Building it from your ${action.type === "jira_dashboard" ? "Jira" : "ServiceNow"} data... this can take up to a minute.</span>`);
      try { const r = await api("/api/actions/execute", { method: "POST", body: action });
        card.classList.add("resolved"); card.querySelector(".row").innerHTML = `<span style="color:var(--green)">${esc(r.message)}</span>${r.result?.link ? ` <a class="btn ghost sm" target="_blank" href="${esc(r.result.link)}">Open</a>` : ""}${r.result?.draft_link ? ` <a class="btn ghost sm" target="_blank" href="${esc(r.result.draft_link)}">Backup draft</a>` : ""}${r.result?.dashboard_id ? ` <a class="btn ghost sm" href="${esc(r.result.view_link)}" data-dash="${esc(r.result.dashboard_id)}">Open dashboard</a>` : ""}`;
        const dl = card.querySelector("[data-dash]"); if (dl) dl.onclick = (ev) => { ev.preventDefault(); go("servicenow/" + dl.dataset.dash); };
        toast(r.message, false, "success"); if (["add_task", "create_routine", "create_event", "cancel_event", "update_event"].includes(action.type)) loadBriefing();
        card.onDone?.({ ok: true, message: r.message });
      } catch (err) { e.target.disabled = false; card.querySelector(".sn-building")?.remove();
        card.onDone?.({ ok: false, message: err.data?.message || err.message });
        if (err.data?.error === "oauth_grant_required" && err.data.grant_url) {   // Jira not allowed yet: grant in a new window, then retry
          window.open(err.data.grant_url, "_blank"); toast("Allow Jarvis to use Jira in the window that opened, then click Build dashboard again.", true);
        } else if (err.data?.needs_microsoft) { toast(err.data.message, true); if (!window.JarvisVoice?.active) $("#msBtn").click(); } else toast(err.message, true); }
    };
    return card;
  }
  // opts.voice: short spoken-style answer, no auto-TTS here (conversation mode speaks it). Resolves {text, card}.
  async function send(text, opts = {}) {
    text = (text || $("#input").value).trim(); if (!text || state.busy) return null;
    state.busy = true; $("#input").value = ""; autoGrow();
    addMsg("user", md(text)); const bubble = addMsg("bot", '<span class="typing"><span></span><span></span><span></span></span>');
    $$("#reactor, #orbReactor").forEach((r) => r.classList.add("thinking")); let acc = ""; let first = true; let out = { text: "", card: null };
    if (!opts.voice) SFX.send(); SFX.thinking(true);
    try {
      await sse("/api/chat", { message: text, segment: state.segment, tz: TZ(), voice: !!opts.voice, conversation_id: state.convo }, (t) => {
        if (first) { bubble.innerHTML = ""; first = false; SFX.thinking(false); if (!opts.voice) SFX.reply(); } acc += t;
        bubble.innerHTML = md(acc.replace(/<action>[\s\S]*$/, "")); $("#chat").scrollTop = 1e9;
      }, (d) => { bubble.innerHTML = md(d.text + (d.footer || "")); out.text = d.text; out.say = d.say || ""; out.links = d.links || []; if (d.action) { out.card = actionCard(bubble, d.action); if (!opts.voice) SFX.alert(); } if (!opts.voice) speak(d.text); },
      (meta) => {
        if (meta.status) { if (first) bubble.innerHTML = `<span class="typing"><span></span><span></span><span></span></span> <span class="muted">${esc(meta.status)}</span>`; return; }
        if (meta.conversation_id !== state.convo) { if (!state.convo) state.convoTitle = text.replace(/\s+/g, " ").slice(0, 60); setConvo(meta.conversation_id); } });
      if (first) SFX.thinking(false);
    } catch (e) { if (first) SFX.thinking(false); SFX.error(); out.text = "Connection to my core was interrupted."; bubble.innerHTML = `<p class="muted">${esc(out.text + " " + e.message)}</p>`; }
    if (!window.JarvisVoice?.active) $$("#reactor, #orbReactor").forEach((r) => r.classList.remove("thinking")); state.busy = false; $("#chat").scrollTop = 1e9;
    return out;
  }
  const autoGrow = () => { const t = $("#input"); t.style.height = "auto"; t.style.height = Math.min(160, t.scrollHeight) + "px"; };
  $("#input").addEventListener("input", autoGrow);
  $("#input").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); send(); } });
  $("#composer").onsubmit = (e) => { e.preventDefault(); send(); };
  $("#clearBtn").onclick = deleteCurrent;

  /* ---------- Voice ---------- */
  function speak(text) {
    if (!state.tts || !("speechSynthesis" in window)) return;
    const clean = window.JarvisSpeechText.normalize(text).replace(/[#*`|>_-]+/g, " ").replace(/\s+/g, " ").slice(0, 600);
    const P = window.JarvisVoicePicker;
    const v = window.JarvisVoice?.pickVoice?.() || P?.selected()
      || speechSynthesis.getVoices().find((x) => /en-GB/.test(x.lang) && /male|daniel|george|ryan/i.test(x.name))
      || speechSynthesis.getVoices().find((x) => /en-GB/.test(x.lang));
    if (P?.speak) { P.speak(clean, v || null, { rate: 1.03, pitch: 0.95 }); return; }
    const u = new SpeechSynthesisUtterance(clean);
    if (v) u.voice = v; u.rate = 1.03; u.pitch = .95; speechSynthesis.cancel(); speechSynthesis.speak(u);
  }
  $("#ttsBtn").onclick = () => { state.tts = !state.tts; localStorage.setItem("jarvis.tts", state.tts ? "1" : "0"); $("#ttsBtn").classList.toggle("on", state.tts);
    toast(state.tts ? "Voice replies on." : "Voice replies off."); if (!state.tts) speechSynthesis?.cancel(); };
  /* ---------- Sound effects toggle ---------- */
  function renderSfx() {
    const b = $("#sfxBtn"); if (!b) return;
    b.classList.toggle("on", SFX.enabled); b.title = SFX.enabled ? "Sound effects on (click to mute)" : "Sound effects off (click to turn on)";
    b.querySelector("use").setAttribute("href", SFX.enabled ? "#i-sfx" : "#i-sfx-off");
  }
  $("#sfxBtn").onclick = () => { SFX.setEnabled(!SFX.enabled); renderSfx(); toast(SFX.enabled ? "Sound effects on." : "Sound effects muted.", false, false); };
  renderSfx();
  // browsers block audio until the first click/keypress: unlock then, and play the "online" chime if boot was silent
  const firstGesture = () => {
    SFX.unlock().then((ok) => { if (ok && !state.sfxGreeted) { state.sfxGreeted = true; SFX.online(); } });
    ["pointerdown", "keydown"].forEach((ev) => window.removeEventListener(ev, firstGesture, true));
  };
  ["pointerdown", "keydown"].forEach((ev) => window.addEventListener(ev, firstGesture, true));
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition; let rec = null;
  $("#micBtn").onclick = () => {
    if (window.JarvisVoice?.active) { window.JarvisVoice.stop(); return; }
    if (!SR) return toast("Voice input isn't supported in this browser. Try Chrome or Edge.", true);
    if (rec) { rec.stop(); return; }
    const JV = window.JarvisVoice;
    if (JV?.recognitionBlocked) return toast(JV.recognitionErrorMessage(JV.recognitionBlocked), true);
    rec = new SR(); rec.lang = "en-US"; rec.interimResults = true;
    $("#micBtn").classList.add("rec"); $$("#reactor, #orbReactor").forEach((r) => r.classList.add("listening")); SFX.micOn();
    rec.onresult = (e) => { $("#input").value = [...e.results].map((r) => r[0].transcript).join(""); autoGrow(); };
    rec.onend = () => { $("#micBtn").classList.remove("rec"); $$("#reactor, #orbReactor").forEach((r) => r.classList.remove("listening")); rec = null; SFX.micOff(); if ($("#input").value.trim()) setTimeout(() => send(), 180); };
    rec.onerror = (e) => {
      const msg = JV?.recognitionErrorMessage?.(e.error);
      if (msg && e.error === "network") JV.recognitionBlocked = e.error;
      toast(msg || "I didn't catch that. Try again.", true);
    };
    rec.start();
  };
  // arc reactor = conversation mode (falls back to one-shot dictation if voice.js isn't available)
  $("#reactor").onclick = () => { if (window.JarvisVoice) window.JarvisVoice.toggle(); else $("#micBtn").click(); };
  $("#reactor").title = "Talk to Jarvis (Alt+J)";

  /* ---------- Triage ---------- */
  const LINK_ICON = { approve: "check", reject: "x", review: "ext" };
  function linkRow(links) {
    if (!links || !links.length) return "";
    return `<div class="elinks">${links.map((l) => {
      const cls = `elink ${l.action || "plain"} k-${l.kind}`;
      const tip = l.mailto ? `Opens a pre-filled reply email to ${l.system}. Review it, then press Send.` : `Opens ${l.system} in a new tab, signed in as you`;
      const sys = l.kind === "web" ? "" : `<span class="sys">${esc(l.system)}</span>`;
      return `<a class="${cls}" href="${esc(l.url)}" target="_blank" rel="noopener noreferrer" title="${esc(tip)}" data-link="1">`
        + `<svg><use href="#i-${l.mailto ? "mail" : LINK_ICON[l.action] || "ext"}"/></svg><span class="lbl">${esc(l.label)}</span>${sys}</a>`;
    }).join("")}</div>`;
  }
  function tcard(c, i) {
    const n = c.count || 1;
    const people = (c.senders && c.senders.length ? c.senders : [c.from_name || c.from]);
    const who = people.slice(0, 3).join(", ") + (people.length > 3 ? ` +${people.length - 3}` : "");
    const badge = n > 1 ? ` <span class="tcount" title="${n} unread emails with this subject, summarised together">${n} emails</span>` : "";
    return `<div class="tcard" style="animation-delay:${Math.min(i, 12) * 60}ms" data-id="${esc(c.id)}"><h4>${esc(c.subject)}${badge}</h4><div class="from">${esc(who)} | ${n > 1 ? "latest " : ""}${fmtTime(c.received)}</div>
      <div class="sum">${esc(c.summary)}</div><div class="act" title="Jarvis's suggested next step (not a button)"><svg><use href="#i-bolt"/></svg><span><b>Suggested:</b> ${esc(c.suggested_action)}</span></div>
      ${linkRow(c.links)}
      <div class="row"><button class="btn sm" data-do="draft">Draft reply</button><button class="btn ghost sm" data-do="read" title="${(c.count || 1) > 1 ? `Marks all ${c.count} emails in this group as read in Outlook` : "Marks this email as read in Outlook"}"><svg><use href="#i-check"/></svg>Mark as read</button>${c.task ? `<button class="btn ghost sm" data-do="task">+ Task</button>` : ""}${c.link ? `<a class="btn ghost sm" target="_blank" href="${esc(c.link)}"><svg><use href="#i-ext"/></svg></a>` : ""}</div></div>`;
  }
  // One triage run = the first set (up to r.limit newest unread) plus any "next" sets appended below it.
  const TRIAGE_COLS = [["urgent", "tU", "cU"], ["actionable", "tA", "cA"], ["fyi", "tF", "cF"]];
  let triageRun = null;            // { triaged, noAi, total, source, cursor, limit }
  let triageBusy = false;
  function triageHeader() {
    const next = $("#triageNextBtn"), t = triageRun;
    if (!t) { next.classList.add("hidden"); $("#triageAllReadBtn").classList.add("hidden"); return; }
    const total = Math.max(t.total, t.triaged);
    const aiNote = t.noAi > 0 ? ` <span class="badge-demo" title="The AI service didn't return summaries for these cards, so they show the start of the latest email instead. Run triage again in a minute.">${t.noAi} WITHOUT AI SUMMARY</span>` : "";
    const grouped = t.cards && t.cards < t.triaged ? ` in ${t.cards} cards` : "";
    $("#triageMeta").innerHTML = `${t.triaged} out of ${total} unread emails triaged${grouped} ${t.source === "demo" ? '<span class="badge-demo">DEMO</span>' : ""}${aiNote}`;
    $("#triageAllReadBtn").classList.toggle("hidden", triageBusy || !(state.triage || []).length);
    // Only when the server says older unread mail remains (i.e. more than one set) and nothing is running.
    const show = !!t.cursor && !triageBusy;
    next.classList.toggle("hidden", !show);
    if (show) { const left = total - t.triaged; next.querySelector("span").textContent = left > 0 ? `Triage next ${Math.min(left, t.limit)}` : "Triage next set"; }
  }
  function renderTriage(r, append) {
    const fresh = {};
    if (!append) state.triage = [];
    TRIAGE_COLS.forEach(([k, el, cnt]) => {
      const col = $("#" + el);
      if (!append) col.innerHTML = "";
      $$(".skeleton, .muted", col).forEach((x) => x.remove());
      r[k].forEach((c) => { fresh[c.id] = c; state.triage.push({ ...c, category: k }); });
      col.insertAdjacentHTML("beforeend", r[k].map(tcard).join(""));
      if (!col.querySelector(".tcard")) col.innerHTML = '<div class="muted" style="padding:10px">Clear.</div>';
      $("#" + cnt).textContent = (append ? (+$("#" + cnt).textContent || 0) : 0) + r[k].length;
    });
    $$("#triageCols .tcard").forEach((el) => {                // wire only the cards this set added
      const c = fresh[el.dataset.id];
      if (c && !el.dataset.wired) { el.dataset.wired = "1"; wireCard(el, c); }
    });
  }
  async function triageSet(append) {
    if (triageBusy || (append && !(triageRun && triageRun.cursor))) return null;
    const btn = $("#triageBtn");
    triageBusy = true; btn.disabled = true; $("#triageNextBtn").classList.add("hidden"); $("#triageAllReadBtn").classList.add("hidden");
    TRIAGE_COLS.forEach(([, id]) => {
      const col = $("#" + id);
      if (append) col.insertAdjacentHTML("beforeend", '<div class="skeleton"></div>');
      else col.innerHTML = '<div class="skeleton"></div><div class="skeleton"></div>';
    });
    if (append) $("#triageMeta").insertAdjacentHTML("beforeend", " | triaging the next set...");
    try {
      const r = await SFX.busy(api("/api/triage", append ? { method: "POST", body: triageRun.cursor } : { method: "POST" }));
      const cards = r.cards ?? r.total_scanned;
      const noAi = cards - (r.ai_summarized ?? cards);
      triageRun = append
        ? { ...triageRun, triaged: triageRun.triaged + r.total_scanned, cards: triageRun.cards + cards, noAi: triageRun.noAi + noAi,
            total: r.unread_total ?? triageRun.total, cursor: r.cursor || null }
        : { triaged: r.total_scanned, cards, noAi, total: r.unread_total ?? r.total_scanned, source: r.source,
            cursor: r.cursor || null, limit: r.limit || 100 };
      renderTriage(r, append);
      return r;
    } catch (e) {
      TRIAGE_COLS.forEach(([, id]) => $$(".skeleton", $("#" + id)).forEach((x) => x.remove()));
      if (!append) { triageRun = null; $("#triageMeta").textContent = ""; }
      toast("Triage failed: " + e.message, true);
      return null;
    } finally {
      triageBusy = false; btn.disabled = false; triageHeader();
    }
  }
  function runTriage() { return triageSet(false); }
  function triageNext() { return triageSet(true); }
  function bumpCount(el, delta) {
    const col = el.closest(".tcol"); const b = col && col.querySelector(".tcol-h b");
    if (b) b.textContent = Math.max(0, (+b.textContent || 0) + delta);
  }
  const cardIds = (c) => (c.message_ids && c.message_ids.length ? c.message_ids : [c.id]);
  function setReads(c, isRead, label) {
    return api("/api/emails/read", { method: "POST", body: { ids: cardIds(c), is_read: isRead, label: label || c.subject } });
  }
  function showRead(el, c, demo) {
    // the card stays visible (greyed) with an Undo that marks every email of the card unread again
    el.classList.add("is-read"); bumpCount(el, -1);
    state.triage = (state.triage || []).filter((x) => x.id !== c.id);
    const n = cardIds(c).length;
    const row = el.querySelector(".row");
    row.innerHTML = `<span class="read-ok"><svg><use href="#i-check"/></svg>${esc(demo ? "Marked read (demo)" : n > 1 ? `${n} emails marked as read in Outlook` : "Marked as read in Outlook")}</span><button class="btn ghost sm" data-do="undo">Undo</button>`;
    row.querySelector('[data-do="undo"]').onclick = async (ev) => {
      ev.currentTarget.disabled = true;
      try {
        await setReads(c, false);
        toast("Marked unread again."); runTriageCardRestore(el, c);
      } catch (err) { ev.currentTarget.disabled = false; toast(err.data?.message || err.message, true); }
    };
  }
  async function markRead(el, c, btn) {
    btn.disabled = true; btn.innerHTML = "Marking...";
    try {
      const r = await setReads(c, true);
      if (r.failed && r.failed.length) toast(r.message, true);
      showRead(el, c, r.demo); SFX.success(); triageHeader();
      loadBriefing({ silent: true });
      return true;
    } catch (e) {
      btn.disabled = false; btn.innerHTML = '<svg><use href="#i-check"/></svg>Mark as read';
      toast(e.data?.message || e.message, true);
      return false;
    }
  }
  function markAllRead() {
    const cards = (state.triage || []).slice();
    const ids = cards.flatMap(cardIds);
    if (!ids.length) return;
    const left = triageRun ? Math.max(triageRun.total, triageRun.triaged) - triageRun.triaged : 0;
    modal("Mark all as read", `<div class="form"><p>Mark all <b>${ids.length}</b> email${ids.length > 1 ? "s" : ""} shown in Inbox Triage (${cards.length} card${cards.length > 1 ? "s" : ""}) as read in Outlook?</p>`
      + (left > 0 ? `<p class="muted">The ${left} unread email${left > 1 ? "s" : ""} not triaged yet will stay unread.</p>` : "")
      + `<p class="muted">Each card keeps an Undo button afterwards.</p>`
      + `<div class="row" style="display:flex;gap:10px"><button class="btn ghost" id="mrCancel">Cancel</button><button class="btn spark" id="mrGo">Mark ${ids.length} as read</button></div></div>`);
    $("#mrCancel").onclick = closeModal;
    $("#mrGo").onclick = async (e) => {
      const go = e.currentTarget; go.disabled = true; go.textContent = "Marking...";
      try {
        const r = await SFX.busy(api("/api/emails/read", { method: "POST", body: { ids, is_read: true, label: "all triaged emails" } }));
        closeModal();
        const failed = new Set(r.failed || []);
        cards.filter((c) => !cardIds(c).some((i) => failed.has(i))).forEach((c) => {
          const el = triageCard(c.id); if (el) showRead(el, c, r.demo);
        });
        toast(r.message, failed.size > 0, failed.size ? undefined : "success");
        loadBriefing({ silent: true });
      } catch (err) { closeModal(); toast(err.data?.message || err.message, true); }
      finally { triageHeader(); }
    };
  }
  function runTriageCardRestore(el, c) {
    const fresh = document.createElement("div"); fresh.innerHTML = tcard(c, 0);
    const card = fresh.firstElementChild; el.replaceWith(card); bumpCount(card, +1);
    card.dataset.wired = "1"; wireCard(card, c);
    // back in the unread list, so voice and "Mark all as read" see it again
    const col = card.closest(".tcol");
    const category = col && col.classList.contains("urgent") ? "urgent" : col && col.classList.contains("action") ? "actionable" : "fyi";
    state.triage = (state.triage || []).filter((x) => x.id !== c.id).concat({ ...c, category });
    triageHeader(); loadBriefing({ silent: true });
  }
  function wireCard(el, c) {
    $$("[data-link]", el).forEach((a) => a.addEventListener("click", () => {
      api("/api/audit/link", { method: "POST", body: { subject: c.subject, system: a.querySelector(".sys")?.textContent || "web",
        label: a.querySelector(".lbl").textContent } }).catch(() => {});
    }));
    el.querySelector('[data-do="draft"]').onclick = () => draftModal(c);
    el.querySelector('[data-do="read"]').onclick = (e) => markRead(el, c, e.currentTarget);
    const t = el.querySelector('[data-do="task"]');
    if (t) t.onclick = async () => { await api("/api/tasks", { method: "POST", body: { title: c.task, source: "triage", priority: "high" } }); toast("Task added: " + c.task, false, "success"); t.remove(); loadBriefing(); };
  }
  $("#triageBtn").onclick = runTriage;
  $("#triageNextBtn").onclick = triageNext;
  $("#triageAllReadBtn").onclick = markAllRead;
  async function draftModal(c, intent = "") {
    modal("Draft reply", `<div class="form"><div><label>Re: ${esc(c.subject)}</label><input id="dIntent" placeholder="Optional: what do you want to say? e.g. 'yes, will deliver Thursday'"/></div>
      <div><label>Draft</label><textarea id="dBody" style="min-height:200px"></textarea></div>
      <div class="row" style="display:flex;gap:10px"><button class="btn ghost" id="dGen"><svg><use href="#i-spark"/></svg>Regenerate</button><button class="btn spark" id="dSave">Approve: save to Outlook Drafts</button></div></div>`);
    const gen = async () => { $("#dBody").value = "Jarvis is writing..."; try { const r = await api("/api/triage/draft", { method: "POST", body: { email: c, intent: $("#dIntent").value } }); $("#dBody").value = r.body; } catch (e) { $("#dBody").value = ""; toast(e.message, true); } };
    $("#dGen").onclick = gen; if (intent) $("#dIntent").value = intent; gen();
    $("#dSave").onclick = async () => { try { const r = await api("/api/actions/execute", { method: "POST", body: { type: "draft_reply", title: "Reply: " + c.subject, params: { message_id: c.id, body: $("#dBody").value } } }); toast(r.message, false, "success"); closeModal(); }
      catch (e) { if (e.data?.needs_microsoft) { toast(e.data.message, true); } else toast(e.message, true); } };
  }

  /* ---------- Skills ---------- */
  let skillFilter = "all";
  async function loadSkills() { try { state.skills = (await api("/api/skills")).skills; renderSkills(); } catch { /* ignore */ } }
  const SEGN = { home_office: "Home Office", store: "Store & Club", supply_chain: "Supply Chain", any: "All teams" };
  function renderSkills() {
    $("#skillsGrid").innerHTML = state.skills.filter((s) => skillFilter === "all" || s.segment === skillFilter || s.segment === "any").map((s) =>
      `<div class="panel hud skill" data-id="${s.id}"><span class="tag">${SEGN[s.segment]}</span><div class="ic"><svg><use href="#i-${s.icon}"/></svg></div><h3>${esc(s.name)}</h3><p>${esc(s.desc)}</p></div>`).join("");
    $$("#skillsGrid .skill").forEach((el) => el.onclick = () => openSkill(state.skills.find((s) => s.id === el.dataset.id)));
  }
  $$("#skillSeg button").forEach((b) => b.onclick = () => { skillFilter = b.dataset.s; $$("#skillSeg button").forEach((x) => x.classList.toggle("on", x === b)); renderSkills(); });
  /* ---------- Create Jira Ticket skill ----------
     Real ticket via the Productivity Apps Proxy. The fields come live from Jira for the chosen project + type, and the
     ticket is created ONLY when the associate clicks "Create in Jira". */
  const JIRA_PRIORITY_HINTS = ["Highest", "High", "Medium", "Low", "Lowest"];
  function openJiraSkill(s) {
    state.openSkillId = s.id;
    modal(s.name, `<p class="muted" style="margin-bottom:14px">${esc(s.desc)}</p><div class="form">
      <div class="jira-row"><div><label for="jProject">Project key</label><input id="jProject" maxlength="20" placeholder="SAPPR"/></div>
        <div><label for="jType">Ticket type</label><select id="jType"></select></div></div>
      <div><label for="jWhat">What happened? (plain words)</label><textarea id="jWhat" maxlength="12000" placeholder="Since this morning's release, PYE376 isn't updating IT210 for associates whose hire date was moved earlier. Payroll for about 40 new hires in Seattle is affected..."></textarea></div>
      <div><button class="btn ghost" id="jDraft"><svg><use href="#i-bolt"/></svg>Draft with AI</button></div>
      <div><label for="jSummary">Summary *</label><input id="jSummary" maxlength="255"/></div>
      <div><label for="jDesc">Description *</label><textarea id="jDesc" maxlength="30000" style="min-height:180px"></textarea></div>
      <div id="jExtra" class="form"></div>
      <p class="muted" id="jNote" style="font-size:12px"></p>
      <div style="display:flex;gap:10px;flex-wrap:wrap"><button class="btn" id="jCreate"><svg><use href="#i-ticket"/></svg>Create in Jira</button><button class="btn ghost hidden" id="jAnother">Create another</button><button class="btn ghost" id="jClose">Close</button></div>
      <div id="jMsg" class="jira-msg" role="status" hidden></div></div>`);
    $("#jProject").value = s.project || "";
    $("#jType").innerHTML = (s.issue_types || []).map((t) => `<option>${esc(t)}</option>`).join("");
    $("#jType").value = s.default_type || (s.issue_types || [])[0] || "";
    let fields = [], created = false, loadSeq = 0;
    const project = () => $("#jProject").value.trim().toUpperCase();
    const values = () => Object.fromEntries([...$$("#jExtra [data-fid]")].map((el) => [el.dataset.fid, el.value.trim()]));
    const say = (html, kind) => { const m = $("#jMsg"); m.hidden = false; m.className = "jira-msg " + (kind || ""); m.innerHTML = html; };
    const quiet = () => { $("#jMsg").hidden = true; };
    const fail = (e, retry) => {
      const grant = e.data && e.data.error === "oauth_grant_required" && String(e.data.grant_url || "");
      if (e.status === 428 && /^https:\/\//.test(grant || "")) {
        window.open(grant, "_blank");                    // one-time Jira authorization, always in a NEW window
        say(`Please complete Jira authorization in the new window, then ${esc(retry)} again. If no window opened, `
          + `<a href="${esc(grant)}" target="_blank" rel="noopener">open Jira authorization</a>.`, "warn");
        return;
      }
      say(esc((e.data && e.data.message) || e.message), "err");
    };
    const lock = (on) => $$("#modalBody input, #modalBody textarea, #modalBody select, #jDraft").forEach((el) => el.disabled = on);

    async function loadFields() {
      const seq = ++loadSeq, keep = values();
      $("#jExtra").innerHTML = '<div class="skeleton"></div>'; $("#jCreate").disabled = true; $("#jNote").textContent = "";
      try {
        const r = await api(`/api/jira/fields?project=${encodeURIComponent(project())}&issue_type=${encodeURIComponent($("#jType").value)}`);
        if (seq !== loadSeq || !$("#jExtra")) return;      // a newer choice is loading, or the form was closed
        fields = r.fields || [];
        $("#jExtra").innerHTML = fields.map((f, i) => `<div><label for="jf${i}">${esc(f.name)} *</label>${f.values.length
          ? `<select id="jf${i}" data-fid="${esc(f.id)}"><option value="">Choose...</option>${f.values.map((v) => `<option>${esc(v)}</option>`).join("")}</select>`
          : `<input id="jf${i}" data-fid="${esc(f.id)}" maxlength="1000"${f.id === "priority" ? ' list="jPrio" placeholder="e.g. High"' : ""}/>`}</div>`).join("")
          + (fields.some((f) => f.id === "priority" && !f.values.length) ? `<datalist id="jPrio">${JIRA_PRIORITY_HINTS.map((v) => `<option value="${v}">`).join("")}</datalist>` : "");
        fields.forEach((f, i) => { const v = keep[f.id]; if (v && (!f.values.length || f.values.includes(v))) $("#jf" + i).value = v; });
        $("#jNote").textContent = (fields.length ? `A ${r.issue_type} in ${r.project} also needs ${fields.map((f) => f.name).join(", ")}. `
          : `Jira needs only a Summary and Description for a ${r.issue_type} in ${r.project}. `) + "The ticket is created in Jira, as you, when you click Create in Jira.";
        if (!created) $("#jCreate").disabled = false;
        quiet();
      } catch (e) { if (seq === loadSeq && $("#jExtra")) { $("#jExtra").innerHTML = ""; fields = []; fail(e, "pick the ticket type"); } }
    }
    $("#jType").onchange = loadFields;
    $("#jProject").onchange = () => { $("#jProject").value = project(); loadFields(); };

    $("#jDraft").onclick = async (e) => {
      const what = $("#jWhat").value.trim();
      if (!what) { say("Describe what happened first.", "err"); $("#jWhat").focus(); return; }
      const btn = e.currentTarget; btn.disabled = true; btn.lastChild.textContent = "Drafting..."; SFX.thinking(true);
      try {
        const d = await api("/api/jira/draft", { method: "POST", body: { project: project(), issue_type: $("#jType").value, what } });
        $("#jSummary").value = d.summary || ""; $("#jDesc").value = d.description || "";
        fields.forEach((f, i) => { const v = d.fields && d.fields[f.id]; if (v) $("#jf" + i).value = v; });
        SFX.thinking(false); SFX.reply();
        say("Draft ready. Check every field, then click <b>Create in Jira</b>.", "ok");
      } catch (err) { SFX.thinking(false); fail(err, "click Draft with AI"); }
      btn.disabled = created; btn.lastChild.textContent = "Draft with AI";
    };

    $("#jCreate").onclick = async (e) => {
      if (created) return;
      const summary = $("#jSummary").value.trim(), description = $("#jDesc").value.trim(), extra = values();
      const missing = [["Summary", summary], ["Description", description], ...fields.map((f) => [f.name, extra[f.id]])].filter(([, v]) => !v).map(([n]) => n);
      if (missing.length) { say("Fill in the mandatory fields: " + esc(missing.join(", ")) + ".", "err"); return; }
      const btn = e.currentTarget; btn.disabled = true; btn.lastChild.textContent = "Creating...";
      try {
        const r = await api("/api/jira/create", { method: "POST", body: { project: project(), issue_type: $("#jType").value, summary, description, fields: extra } });
        created = true; lock(true); btn.classList.add("hidden"); $("#jAnother").classList.remove("hidden"); SFX.success();
        if (r.key) {
          say(`Created <a href="${esc(r.url)}" target="_blank" rel="noopener"><b>${esc(r.key)}</b></a> in Jira. `
            + `<button class="btn ghost sm" id="jCopy">Copy link</button>`, "ok");
          $("#jCopy").onclick = () => { navigator.clipboard.writeText(r.url); toast("Link copied."); };
          toast(`Jira ticket ${r.key} created.`);
        } else {
          say(`Jira created the ticket but didn't return its number. ${esc(r.message || "")} Check the ${esc(project())} project in Jira.`, "ok");
        }
      } catch (err) { fail(err, "click Create in Jira"); btn.disabled = false; }
      btn.lastChild.textContent = "Create in Jira";
    };
    $("#jAnother").onclick = () => {
      created = false; lock(false); $("#jAnother").classList.add("hidden"); $("#jCreate").classList.remove("hidden"); $("#jCreate").disabled = false;
      ["#jWhat", "#jSummary", "#jDesc"].forEach((id) => $(id).value = ""); $$("#jExtra [data-fid]").forEach((el) => el.value = ""); quiet(); $("#jWhat").focus();
    };
    $("#jClose").onclick = closeModal;
    loadFields(); $("#jWhat").focus();
  }
  function openSkill(s) {
    if (s.kind === "jira") return openJiraSkill(s);
    state.openSkillId = s.id;
    modal(s.name, `<p class="muted" style="margin-bottom:14px">${esc(s.desc)}</p><div class="form">${s.inputs.map((i) => `<div><label>${esc(i.label)}</label>${i.type === "textarea"
      ? `<textarea data-k="${i.key}" placeholder="${esc(i.placeholder || "")}"></textarea>` : `<input data-k="${i.key}" placeholder="${esc(i.placeholder || "")}"/>`}</div>`).join("")}
      <div style="display:flex;gap:10px"><button class="btn" id="skRun"><svg><use href="#i-bolt"/></svg>Run skill</button><button class="btn ghost hidden" id="skCopy">Copy</button><button class="btn ghost hidden" id="skChat">Continue in chat</button></div></div><div class="out md hidden" id="skOut"></div>`);
    let acc = "";
    // Returns { ok, text, message } so voice mode can await the run and speak a summary of the result.
    const run = async () => {
      if ($("#skRun").disabled) return { ok: false, message: "That skill is already running." };
      const inputs = {}; $$("#modalBody [data-k]").forEach((el) => inputs[el.dataset.k] = el.value);
      $("#skRun").disabled = true; $("#skOut").classList.remove("hidden"); $("#skOut").innerHTML = '<div class="skeleton"></div>'; acc = "";
      let firstTok = true, result; SFX.thinking(true);
      try { await sse(`/api/skills/${s.id}/run`, { inputs, tz: TZ() }, (t) => { if (firstTok) { firstTok = false; SFX.thinking(false); SFX.reply(); } acc += t; $("#skOut").innerHTML = md(acc); $("#skOut").scrollTop = 1e9; });
        if (firstTok) SFX.thinking(false); else SFX.success();
        result = acc.trim() ? { ok: true, text: acc } : { ok: false, message: "the skill returned nothing" }; }
      catch (e) { if (firstTok) SFX.thinking(false); SFX.error(); $("#skOut").innerHTML = `<p class="muted">${esc(e.message)}</p>`; result = { ok: false, message: e.message }; }
      $("#skRun").disabled = false; $("#skCopy").classList.remove("hidden"); $("#skChat").classList.remove("hidden");
      return result;
    };
    state.runOpenSkill = run;
    $("#skRun").onclick = run;
    $("#skCopy").onclick = () => { navigator.clipboard.writeText(acc); toast("Copied to clipboard."); };
    $("#skChat").onclick = () => { closeModal(); go("command"); send(`Here is the output of my "${s.name}" skill. Help me act on it:\n\n${acc.slice(0, 5000)}`); };
  }

  /* ---------- Tasks ---------- */
  async function loadTasks() {
    try { const { tasks } = await api("/api/tasks"); state.tasks = tasks;
      const row = (t) => `<div class="task ${t.done ? "done" : ""}" data-id="${t.task_id}"><div class="cb"></div><div class="tt">${esc(t.title)}</div><span class="prio ${t.priority || "normal"}">${(t.priority || "normal").toUpperCase()}</span><span class="meta">${esc(t.source || "")}</span><svg class="x"><use href="#i-x"/></svg></div>`;
      $("#tasksOpen").innerHTML = tasks.filter((t) => !t.done).map(row).join("") || '<div class="muted">All clear. Nothing open.</div>';
      $("#tasksDone").innerHTML = tasks.filter((t) => t.done).map(row).join("") || '<div class="muted">Nothing completed yet.</div>';
      $$(".task").forEach((el) => { const id = el.dataset.id;
        el.querySelector(".cb").onclick = async () => { await api(`/api/tasks/${id}`, { method: "PATCH", body: { done: !el.classList.contains("done") } }); loadTasks(); loadBriefing(); };
        el.querySelector(".x").onclick = async () => { await api(`/api/tasks/${id}`, { method: "DELETE" }); loadTasks(); loadBriefing(); }; });
    } catch (e) { toast("Task board unavailable: " + e.message, true); }
  }
  $("#taskForm").onsubmit = async (e) => { e.preventDefault(); const t = $("#taskTitle").value.trim(); if (!t) return;
    await api("/api/tasks", { method: "POST", body: { title: t, priority: $("#taskPrio").value } }); $("#taskTitle").value = ""; loadTasks(); loadBriefing(); };

  /* ---------- Routines (run on demand; no background scheduler) ---------- */
  state.routines = [];
  async function fetchRoutines() {
    try { state.routines = (await api("/api/routines?tz=" + TZ())).routines || []; } catch { /* keep last */ }
    renderDueBanner();
    return state.routines;
  }
  function renderDueBanner() {
    const due = state.routines.filter((r) => r.due);
    // chime once per newly-due routine (not on every 60s poll)
    state.dueChimed = state.dueChimed || new Set();
    const fresh = due.filter((r) => !state.dueChimed.has(r.routine_id + "|" + r.slot));
    fresh.forEach((r) => state.dueChimed.add(r.routine_id + "|" + r.slot));
    if (fresh.length) SFX.alert();
    let b = $("#dueBanner");
    if (!due.length) { if (b) b.remove(); return; }
    if (!b) { b = document.createElement("div"); b.id = "dueBanner"; b.className = "due-banner"; const ms = $("#msBanner"); $("main").insertBefore(b, ms ? ms.nextSibling : $("main").children[1]); }
    b.innerHTML = `<svg><use href="#i-clock"/></svg><div><b>${due.length === 1 ? esc(due[0].name) + " is due" : due.length + " routines are due"}</b>`
      + `<span>${due.length === 1 ? "Scheduled " + esc(due[0].slot) + ". " : ""}Jarvis doesn't run routines in the background, so run it now.</span></div>`
      + `<button class="btn spark sm" id="dueRun"><svg><use href="#i-bolt"/></svg>${due.length === 1 ? "Run now" : "Open routines"}</button>`
      + `<button class="icon-btn sm" id="dueHide" title="${due.length === 1 ? "Dismiss without running. It reminds you again at its next scheduled time." : "Dismiss all without running. Each reminds you again at its next scheduled time."}" aria-label="Dismiss this reminder"><svg><use href="#i-x"/></svg></button>`;
    $("#dueRun").onclick = () => { if (due.length === 1) { go("autonomy"); runRoutine(due[0]); } else go("autonomy"); };
    $("#dueHide").onclick = () => dismissDue(due);
  }
  // Close the reminder WITHOUT running: saved on the server, so it stays closed after a reload and on other devices,
  // until the routine's next scheduled slot.
  async function dismissDue(due) {
    due.forEach((r) => { r.due = false; });
    renderDueBanner();                                             // gone at once; the server catches up
    const results = await Promise.allSettled(due.map((r) =>
      api(`/api/routines/${encodeURIComponent(r.routine_id)}/dismiss`, { method: "POST" })));
    const failed = results.filter((x) => x.status === "rejected").length;
    if (failed) toast("Couldn't dismiss the reminder. Please try again.", true);
    else toast(due.length === 1 ? `Reminder dismissed${due[0].next ? ". Next reminder: " + due[0].next : ""}.` : "Reminders dismissed until their next scheduled time.");
    if ($("#view-autonomy")?.classList.contains("active")) loadRoutines(); else fetchRoutines();
  }
  const fmtWhenLocal = (iso) => { if (!iso) return ""; const d = new Date(String(iso).match(/Z|[+-]\d\d:?\d\d$/) ? iso : iso + "Z"); return d.toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }); };

  async function loadRoutines() {
    const list = await fetchRoutines();
    $("#routines").innerHTML = list.map((r) => {
      const sched = r.schedule ? (r.schedulable ? `Reminder: ${esc(r.schedule)}${r.next ? " | next " + esc(r.next) : ""}` : `"${esc(r.schedule)}" (couldn't read this schedule; use e.g. "Wednesdays 10:45")`) : "No reminder set";
      const last = r.last_run_at ? `Last run ${esc(fmtWhenLocal(r.last_run_at))}` : "Never run";
      return `<div class="routine ${r.due ? "is-due" : ""}" data-id="${r.routine_id}">
        <div class="switch ${r.enabled ? "on" : ""}" title="${r.enabled ? "Reminder on" : "Reminder off"}"></div>
        <div class="r-main"><div class="rn">${esc(r.name)}${r.due ? ' <span class="due-chip">DUE</span>' : ""}</div>
          <div class="rd">${esc(r.description || "")}</div>
          <div class="rm"><span><svg><use href="#i-clock"/></svg>${sched}</span><span>${last}</span><span class="manual">Runs when you click Run now</span></div></div>
        <div class="r-actions">
          ${r.last_result ? '<button class="btn ghost sm" data-do="last">Last result</button>' : ""}
          <button class="btn sm" data-do="run"><svg><use href="#i-bolt"/></svg>Run now</button>
          <button class="btn ghost sm" data-do="edit" title="Edit name, instructions and reminder"><svg><use href="#i-edit"/></svg>Edit</button>
          <button class="icon-btn sm danger-ic" data-do="del" title="Remove routine"><svg><use href="#i-trash"/></svg></button>
        </div></div>`;
    }).join("") || '<div class="muted">No routines yet. Create one for something you do every week, e.g. "List all PH4 change requests implemented in the last week".</div>';
    $$(".routine").forEach((el) => {
      const r = list.find((x) => x.routine_id === el.dataset.id);
      el.querySelector(".switch").onclick = async () => { await api("/api/routines", { method: "POST", body: { ...r, enabled: !r.enabled } }); loadRoutines(); };
      el.querySelector('[data-do="run"]').onclick = () => runRoutine(r);
      el.querySelector('[data-do="edit"]').onclick = () => routineForm(r);
      el.querySelector('[data-do="del"]').onclick = () => removeRoutine(r);
      const lb = el.querySelector('[data-do="last"]'); if (lb) lb.onclick = () => showRoutineResult(r, r.last_result, "Last result | " + fmtWhenLocal(r.last_run_at));
    });
  }

  function fileCard(f) {
    if (!f) return "";
    if (!f.ok) return `<div class="file-card err"><svg><use href="#i-alert"/></svg><div><b>Excel file not saved</b><span>${esc(f.error || "OneDrive upload failed.")}</span></div></div>`;
    const kb = f.size ? ` | ${Math.max(1, Math.round(f.size / 1024))} KB` : "";
    return `<div class="file-card"><div class="xl">XLSX</div><div class="fc-main"><b>${esc(f.name)}</b>
      <span>Saved to ${esc(f.folder || "OneDrive/Jarvis")} | ${f.rows ?? 0} row(s)${kb}</span></div>
      ${f.web_url ? `<a class="btn sm" href="${esc(f.web_url)}" target="_blank" rel="noopener"><svg><use href="#i-ext"/></svg>Open in Excel</a>` : ""}
      ${f.download_url ? `<a class="btn ghost sm" href="${esc(f.download_url)}" rel="noopener">Download</a>` : ""}</div>`;
  }

  function showRoutineResult(r, text, sub, file) {
    state.openResult = { routine: r, text };
    modal(r.name, `<p class="muted" style="margin-bottom:12px">${esc(sub || "")}</p><div id="rFile">${fileCard(file)}</div><div class="out md" id="rOut">${md(text)}</div>
      <div style="display:flex;gap:10px;margin-top:14px;flex-wrap:wrap"><button class="btn ghost sm" id="rCopy">Copy</button>
      <button class="btn sm" id="rXl"><svg><use href="#i-report"/></svg>${file && file.ok ? "Save another copy to OneDrive" : "Save to OneDrive as Excel"}</button>
      <button class="btn ghost sm" id="rDraft"><svg><use href="#i-mail"/></svg>Save to Outlook Drafts</button>
      <button class="btn ghost sm" id="rAgain"><svg><use href="#i-refresh"/></svg>Run again</button></div>`);
    $("#rXl").onclick = () => saveOpenResultExcel($("#rXl"));
    $("#rCopy").onclick = () => { navigator.clipboard.writeText(text); toast("Copied."); };
    $("#rAgain").onclick = () => runRoutine(r);
    $("#rDraft").onclick = async (e) => {
      e.currentTarget.disabled = true;
      try { const res = await api(`/api/routines/${r.routine_id}/draft`, { method: "POST", body: { result: text } }); toast(res.message); }
      catch (err) { e.currentTarget.disabled = false; toast(err.data?.message || err.message, true); }
    };
  }

  async function saveOpenResultExcel(b) {
    const o = state.openResult; if (!o) return { ok: false, message: "No routine result is open." };
    const old = b ? b.innerHTML : null; if (b) { b.disabled = true; b.innerHTML = "Saving to OneDrive..."; }
    let out;
    try { const res = await SFX.busy(api(`/api/routines/${o.routine.routine_id}/excel`, { method: "POST", body: { result: o.text, tz: TZ() } }), { done: false });
      if ($("#rFile")) $("#rFile").innerHTML = fileCard(res.file); toast("Excel file saved to OneDrive/Jarvis.", false, "success");
      out = { ok: true, file: res.file }; }
    catch (err) { toast(err.data?.message || err.message, true); if (err.data?.needs_microsoft) $("#msBtn").classList.add("pulse"); out = { ok: false, message: err.data?.message || err.message }; }
    if (b && b.isConnected) { b.disabled = false; b.innerHTML = old; }
    return out;
  }

  // Resolves {ok, result, file, message} so conversation mode can speak the outcome.
  async function runRoutine(r, opts = {}) {
    modal(r.name, `<div class="run-wait"><div class="reactor thinking" style="width:90px;height:90px;margin:0 auto 18px"><div class="r r1"></div><div class="r r2"></div><div class="r r3"></div><div class="core" style="inset:28px"></div></div>
      <p>Searching your mailbox and working through the results...</p><p class="muted">Usually takes 10-30 seconds.</p></div>`);
    try {
      const res = await SFX.busy(api(`/api/routines/${r.routine_id}/run`, { method: "POST", body: { tz: TZ() } }), { done: false });
      showRoutineResult(r, res.result, `Searched ${res.searched} email(s) for ${res.plan.keywords.map((k) => `"${k}"`).join(", ")} over the last ${res.plan.days} day(s)`, res.file);
      if (res.file && res.file.ok) toast("Excel file saved to OneDrive/Jarvis.", false, "success"); else if (!res.file) SFX.success();
      else if (res.file && !res.file.ok) toast(res.file.error, true);
      loadRoutines();
      let file = res.file;
      if (opts.excel && !file) { const x = await saveOpenResultExcel($("#rXl")); file = x.file || { ok: false, error: x.message }; }
      return { ok: true, result: res.result, file };
    } catch (e) {
      closeModal();
      toast(e.data?.message || e.message, true);
      if (e.data?.needs_microsoft) $("#msBtn").classList.add("pulse");
      return { ok: false, message: e.data?.message || e.message };
    }
  }

  async function removeRoutine(r) {
    if (!confirm(`Remove the routine "${r.name}"? This can't be undone.`)) return;
    try { await api(`/api/routines/${r.routine_id}`, { method: "DELETE" }); SFX.remove(); toast("Routine removed.", false, false); loadRoutines(); loadBriefing({ silent: true }); }
    catch (e) { toast(e.data?.detail || e.message, true); }
  }

  // One form for New and Edit. Editing keeps the routine's reminder on/off, level, created date and last run.
  function routineForm(r) {
    const editing = !!r;
    modal(editing ? "Edit routine" : "New routine", `<div class="form"><div><label>Name</label><input id="rN" maxlength="120" placeholder="Weekly Change tracker"/></div>
      <div><label>What should Jarvis do?</label><textarea id="rD" maxlength="8000" placeholder="List all change requests for primary CI PH4 implemented in the last week: CHG number, summary, planned start and end dates. Save as Excel."></textarea></div>
      <p class="muted" style="font-size:12px;margin-top:-6px">Tip: add <b>"save as Excel"</b> and Jarvis will also save the table to <b>OneDrive/Jarvis</b> as an .xlsx file.</p>
      <div><label>Reminder (optional)</label><input id="rS" maxlength="120" placeholder="Wednesdays 10:45  |  weekdays 9am  |  daily 17:00"/></div>
      <p class="muted" style="font-size:12px">Jarvis reminds you when a routine is due and runs it when you click <b>Run now</b>. Nothing runs in the background.</p>
      ${editing && r.last_result ? '<p class="muted" style="font-size:12px">Changes apply from the next run. The last result stays as it was until then.</p>' : ""}
      <div style="display:flex;gap:10px">${editing ? '<button class="btn ghost" id="rCancel">Cancel</button>' : ""}<button class="btn" id="rSave">${editing ? "Save changes" : "Save routine"}</button></div></div>`);
    if (editing) {
      $("#rN").value = r.name || ""; $("#rD").value = r.description || ""; $("#rS").value = r.schedule || "";
      $("#rCancel").onclick = closeModal;
    }
    $("#rN").focus();
    $("#rSave").onclick = async (e) => {
      const name = $("#rN").value.trim();
      if (!name) { $("#rN").focus(); toast("Give the routine a name.", true); return; }
      const body = { name, description: $("#rD").value, schedule: $("#rS").value, level: editing ? (r.level || 2) : 2 };
      if (editing) Object.assign(body, { routine_id: r.routine_id, enabled: r.enabled });
      const btn = e.currentTarget; btn.disabled = true;
      try {
        await api("/api/routines", { method: "POST", body });
        closeModal(); toast(editing ? "Routine updated." : "Routine saved.", false, editing ? "success" : undefined);
        loadRoutines(); loadBriefing({ silent: true });
      } catch (err) {
        btn.disabled = false;
        toast(err.data?.message || (typeof err.data?.detail === "string" ? err.data.detail : "") || err.message, true);
        if (err.status === 404) { closeModal(); loadRoutines(); }       // removed in another tab
      }
    };
  }
  $("#newRoutineBtn").onclick = () => routineForm(null);
  setInterval(() => { if (document.visibilityState === "visible") fetchRoutines(); }, 60 * 1000);

  /* ---------- Audit ---------- */
  async function loadAudit() {
    try { const { audit } = await api("/api/audit");
      $("#auditList").innerHTML = `<div class="arow" style="color:var(--mut)"><span>TIMESTAMP</span><span>INTENT</span><span>TARGET</span><span>STATUS</span></div>` +
        (audit.map((a) => `<div class="arow"><span>${new Date(a.created_at + (String(a.created_at).includes("+") || String(a.created_at).endsWith("Z") ? "" : "Z")).toLocaleString()}</span><span>${esc(a.intent)}</span><span>${esc(a.target)}</span><span class="${a.approved ? "ok" : "pend"}">${a.approved ? "APPROVED" : "PROPOSED"}</span></div>`).join("")
        || '<div class="muted" style="padding:12px">No activity yet.</div>');
    } catch (e) { toast("Audit unavailable: " + e.message, true); }
  }
  $("#auditRefresh").onclick = loadAudit;

  /* ---------- Bridge for conversation mode (static/voice.js) ---------- */
  const currentView = () => ($(".view.active")?.id || "view-command").replace("view-", "");
  const triageCard = (id) => $$("#triageCols .tcard").find((el) => el.dataset.id === id);
  /** The skill form currently open in the popup, with live field values - or null. */
  function skillForm() {
    if ($("#modal").classList.contains("hidden") || !$("#skRun") || !state.openSkillId) return null;
    const s = (state.skills || []).find((x) => x.id === state.openSkillId); if (!s) return null;
    return { id: s.id, name: s.name, running: $("#skRun").disabled, fields: s.inputs.map((i) => {
      const el = $(`#modalBody [data-k="${CSS.escape(i.key)}"]`);
      return { key: i.key, label: i.label, multiline: i.type === "textarea", value: el ? el.value : "" };
    }) };
  }
  window.JarvisApp = {
    state, toast, SFX, closeModal, renderSfx, api, esc, md, modal, actionCard,
    firstName: () => state.profile?.first_name || "",
    view: currentView,
    go: (v) => go(v),
    back: () => history.back(),
    forward: () => history.forward(),
    scroll: (dir) => { const m = $("main"); const top = $("#modal").classList.contains("hidden") ? m : $("#modalBody");
      if (dir === "top") top.scrollTo({ top: 0, behavior: "smooth" }); else if (dir === "bottom") top.scrollTo({ top: 1e7, behavior: "smooth" });
      else top.scrollBy({ top: (dir === "up" ? -1 : 1) * top.clientHeight * 0.7, behavior: "smooth" }); },
    modalOpen: () => !$("#modal").classList.contains("hidden"),
    screen: () => ({
      view: currentView(),
      modal: $("#modal").classList.contains("hidden") ? null : $("#modalTitle").textContent,
      has_result: !!state.openResult,
      triage: (state.triage || []).map((c) => ({ id: c.id, subject: c.subject, from: c.from_name || c.from, category: c.category, emails: c.count || 1 })),
      routines: (state.routines || []).map((r) => ({ id: r.routine_id, name: r.name })),
      tasks: (state.tasks || []).filter((t) => !t.done).map((t) => ({ id: t.task_id, title: t.title })),
      skills: (state.skills || []).filter((s) => s.kind !== "jira").map((s) => ({ id: s.id, name: s.name, fields: s.inputs.map((i) => ({ key: i.key, label: i.label })) })),
      skill_form: skillForm(),
    }),
    preload: () => Promise.allSettled([fetchRoutines(), loadTasks()]),
    chat: (message) => { go("command"); return send(message, { voice: true }); },
    triage: async () => { go("triage"); return runTriage(); },
    briefing: async () => { go("briefing"); return runBriefing({ silent: true }); },
    refresh: () => loadBriefing(),
    markRead: async (id) => {
      const c = (state.triage || []).find((x) => x.id === id); const el = triageCard(id);
      if (!c || !el) return false; go("triage"); el.scrollIntoView({ behavior: "smooth", block: "center" });
      return markRead(el, c, el.querySelector('[data-do="read"]'));
    },
    draftReply: (id, intent) => { const c = (state.triage || []).find((x) => x.id === id); if (!c) return false; draftModal(c, intent); return true; },
    saveDraft: () => { const b = $("#dSave"); if (!b) return false; b.click(); return true; },
    runRoutine: (id, excel) => { const r = (state.routines || []).find((x) => x.routine_id === id); if (!r) return { ok: false, message: "Routine not found." }; go("autonomy"); return runRoutine(r, { excel }); },
    saveExcel: () => saveOpenResultExcel($("#rXl")),
    addTask: async (title, priority) => { await api("/api/tasks", { method: "POST", body: { title, priority, source: "voice" } }); SFX.success(); loadTasks(); loadBriefing({ silent: true }); return true; },
    completeTask: async (id) => { await api(`/api/tasks/${id}`, { method: "PATCH", body: { done: true } }); SFX.success(); loadTasks(); loadBriefing({ silent: true }); return true; },
    openSkill: (id) => { const s = (state.skills || []).find((x) => x.id === id); if (!s) return false; go("skills"); openSkill(s); return s.name; },
    /** The Create Jira Ticket form, opened over the current screen (Dashboards has a button for it). */
    openJiraTicket: () => { const s = (state.skills || []).find((x) => x.kind === "jira"); if (!s) return false; openJiraSkill(s); return true; },
    // --- voice-driven skill forms ---
    skillForm: () => skillForm(),
    /** Type text into a skill's fields (opening the skill first if needed). append=true adds to what's there. */
    fillSkill: (id, inputs, append = false) => {
      const s = (state.skills || []).find((x) => x.id === id); if (!s) return null;
      if (skillForm()?.id !== id) { go("skills"); openSkill(s); }
      for (const [k, v] of Object.entries(inputs || {})) {
        const el = $(`#modalBody [data-k="${CSS.escape(k)}"]`); if (!el) continue;
        const sep = el.tagName === "TEXTAREA" ? "\n" : " ";
        el.value = append && el.value.trim() ? `${el.value.replace(/\s+$/, "")}${sep}${v}` : String(v);
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.scrollTop = el.scrollHeight;
        el.classList.remove("vfill"); void el.offsetWidth; el.classList.add("vfill");   // brief "just typed" flash
      }
      return skillForm();
    },
    /** Replace one field's whole value (used by voice "scratch that" / "clear"). */
    setSkillField: (key, value) => { const el = $(`#modalBody [data-k="${CSS.escape(key)}"]`); if (!el) return false; el.value = value; el.dispatchEvent(new Event("input", { bubbles: true })); return true; },
    /** Highlight the field voice dictation is going into (null clears the highlight). */
    focusSkillField: (key) => {
      $$("#modalBody [data-k]").forEach((el) => el.classList.toggle("dictating", el.dataset.k === key));
      const el = key && $(`#modalBody [data-k="${CSS.escape(key)}"]`); if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    },
    runSkill: () => (skillForm() && state.runOpenSkill ? state.runOpenSkill() : Promise.resolve({ ok: false, message: "No skill is open." })),
    skillToChat: () => { const b = $("#skChat"); if (!b || b.classList.contains("hidden")) return false; b.click(); return true; },
  };

  boot();
})();
