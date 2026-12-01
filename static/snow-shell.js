/* Minimal app shell for the full-screen dashboard page (/dashboards/<id>). Gives servicenow.js the same helpers the
 * main Jarvis page provides (window.JarvisApp: api, toast, modal, ...) without loading chat, voice or the briefing.
 * Sign-in is the same as Jarvis: any session cookie travels with every request. */
(() => {
  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function api(path, opts = {}) {
    const r = await fetch(path, { credentials: "include", headers: { "Content-Type": "application/json" }, ...opts,
      body: opts.body && typeof opts.body !== "string" ? JSON.stringify(opts.body) : opts.body });
    let data = null; try { data = await r.json(); } catch { /* empty */ }
    if (!r.ok) { const e = new Error((data && (data.message || data.detail)) || `HTTP ${r.status}`); e.status = r.status; e.data = data; throw e; }
    return data;
  }
  function toast(msg, err = false) {
    const t = document.createElement("div"); t.className = "toast" + (err ? " err" : ""); t.textContent = msg;
    $("#toasts").appendChild(t); setTimeout(() => t.remove(), 4800);
  }
  function modal(title, html) { $("#modalTitle").textContent = title; $("#modalBody").innerHTML = html; $("#modal").classList.remove("hidden"); }
  function closeModal() { $("#modal").classList.add("hidden"); }
  $("#modalClose").onclick = closeModal;
  $("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("#modal").classList.contains("hidden")) closeModal(); });

  const quiet = () => {};
  const SFX = new Proxy({}, { get: () => quiet });        // no sounds on this page
  window.JarvisApp = { esc, api, toast, modal, closeModal, SFX, state: {}, go: (v) => { location.href = "/#" + v; } };
})();
