/* Floating arc reactor: an always-on-top mini window (Document Picture-in-Picture, Chrome / Edge 116+) that floats over
 * every other app - Outlook, Teams, Excel... - so Jarvis stays one click away while you work elsewhere.
 *   - Opened with the "Pop out reactor" button in the top bar (always visible, every screen). Browsers only allow this
 *     window to open from a click or key press, so there's no automatic pop-out (tested on Chrome and Edge 155: their
 *     automatic picture-in-picture never fired for Jarvis).
 *   - Closes by itself when you come back to Jarvis from another tab or app, or with the same button / its own X.
 *   - Click the mini reactor: talk to Jarvis (same as the big reactor / Alt+J). Alt+J and Esc work there too.
 *   - Mirrors listening / thinking / speaking and shows a short caption of what was heard / said.
 * State comes from the "jarvis:voice" events voice.js dispatches; nothing here reaches into voice.js internals.
 */
(() => {
  const supported = "documentPictureInPicture" in window && window.isSecureContext;
  const PHASE_TEXT = { idle: "TAP TO TALK", listening: "LISTENING", confirm: "SAY YES OR NO", thinking: "THINKING", speaking: "SPEAKING" };
  // The smallest window Edge/Chrome allow is 260px wide (measured on Edge 155); browsers always add a title bar and draw
  // the page on a solid background - a transparent page shows as white - so the window is a small dark tile instead.
  const SIZE = { width: 260, height: 140 };
  const PIP_BG = "#041222";                         // = .pip-body's --pip-bg, the reactor's halo colour
  let pip = null, opening = false, away = false;
  const last = { phase: "idle", you: "", jarvis: "" };
  const toast = (msg, err) => window.JarvisApp?.toast?.(msg, err);

  /* ---------- open / close ---------- */
  async function open() {
    if (pip) return true;
    if (!supported) { toast("The floating reactor needs Chrome or Edge (version 116 or newer).", true); return false; }
    if (opening) return false;
    opening = true;
    try {
      // keep the browser's "back to tab" button: one click back to Jarvis even when its tab is buried behind others
      const w = await window.documentPictureInPicture.requestWindow(SIZE);
      build(w); pip = w; away = false; render(); syncButtons();
      return true;
    } catch (e) {
      console.warn("pop-out failed", e); toast("Couldn't pop the reactor out. Please try again.", true);
      return false;
    } finally { opening = false; }
  }
  function close() { if (pip) pip.close(); }          // the pagehide handler below tidies up
  const toggle = () => (pip ? close() : open());

  function build(w) {
    const d = w.document;
    d.title = "Jarvis";
    // dark at once: the copied stylesheets load a moment later, and until then the window would flash white
    d.documentElement.style.background = PIP_BG;
    const theme = d.createElement("meta"); theme.name = "theme-color"; theme.content = PIP_BG; d.head.append(theme);
    // same look as the main page: copy its stylesheets (absolute URLs - the mini window has no base URL of its own)
    document.querySelectorAll('link[rel="stylesheet"]').forEach((l) => {
      const c = d.createElement("link"); c.rel = "stylesheet"; c.href = l.href; d.head.append(c);
    });
    d.body.className = "pip-body";
    d.body.dataset.phase = "idle";
    d.body.style.background = PIP_BG;                 // until app.css arrives; then .pip-body's glow takes over
    d.body.innerHTML = `<button class="pip-reactor" id="pipBtn" type="button" title="Talk to Jarvis (Alt+J)" aria-label="Talk to Jarvis">
        <div class="reactor" id="pipReactor"><div class="r r1"></div><div class="r r2"></div><div class="r r3"></div><div class="core"></div></div></button>
      <div class="pip-info"><div class="pip-phase" id="pipPhase" aria-live="polite"></div><div class="pip-cap" id="pipCap"></div></div>`;
    d.querySelector('link[href*="app.css"]')?.addEventListener("load", () => { d.body.style.background = ""; });
    d.getElementById("pipBtn").addEventListener("click", () => {
      if (window.JarvisVoice) window.JarvisVoice.toggle(); else toast("Voice isn't available in this browser.", true);
    });
    // Alt+J / Esc pressed while the mini window has focus behave exactly as in the main page
    d.addEventListener("keydown", (e) => {
      if (!((e.altKey && /^j$/i.test(e.key)) || e.key === "Escape")) return;
      e.preventDefault();
      document.dispatchEvent(new KeyboardEvent("keydown", { key: e.key, altKey: e.altKey, bubbles: true, cancelable: true }));
    });
    w.addEventListener("pagehide", () => { pip = null; away = false; syncButtons(); });
    // the mini window usually takes focus when it opens, so leaving for another app blurs IT, not the Jarvis page
    w.addEventListener("blur", () => { setTimeout(() => { if (pip && !document.hasFocus()) away = true; }, 150); });
  }

  /* ---------- close when you come back to Jarvis ----------
   * "Away" = this tab was hidden (another tab, minimised), or focus went to something that is neither the Jarvis page
   * nor the mini window (another app) - checked from both windows, since either can hold focus at that moment.
   * Clicking between Jarvis and the mini reactor is not leaving, so it never closes it - only a real return does. */
  const onJarvis = () => document.visibilityState === "visible" && document.hasFocus();
  function comeBack() { if (pip && away && onJarvis()) close(); }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") { if (pip) away = true; return; }
    setTimeout(comeBack, 0);                            // focus settles just after the tab becomes visible
  });
  window.addEventListener("blur", () => {
    if (!pip || opening) return;
    setTimeout(() => { if (pip && !pip.document.hasFocus()) away = true; }, 150);   // focus went to another app, not the mini window
  });
  window.addEventListener("focus", comeBack);

  /* ---------- mirror conversation state ---------- */
  function render() {
    if (!pip) return;
    const d = pip.document, r = d.getElementById("pipReactor");
    if (!r) return;
    const p = last.phase;
    r.classList.toggle("listening", p === "listening" || p === "confirm");
    r.classList.toggle("thinking", p === "thinking");
    r.classList.toggle("speaking", p === "speaking");
    d.body.dataset.phase = p;
    d.getElementById("pipPhase").textContent = PHASE_TEXT[p] || PHASE_TEXT.idle;
    d.getElementById("pipCap").textContent = p === "idle" ? "" : p === "speaking" ? last.jarvis : last.you || last.jarvis;
  }
  window.addEventListener("jarvis:voice", (e) => {
    const s = e.detail || {};
    last.phase = s.active ? (s.phase === "idle" ? "listening" : s.phase) : "idle";
    last.you = s.you || ""; last.jarvis = s.jarvis || "";
    render();
  });

  /* ---------- the always-visible "Pop out reactor" button in the top bar ---------- */
  function syncButtons() {
    const on = !!pip;
    document.querySelectorAll(".pip-toggle").forEach((b) => {
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", String(on));
      b.title = on ? "Close the floating reactor" : "Pop the reactor out: it floats on top of every app until you come back to Jarvis";
      const l = b.querySelector(".lbl");
      if (l) l.textContent = on ? "Close pop-out" : "Pop out reactor";
    });
  }
  document.querySelectorAll(".pip-toggle").forEach((b) => {
    if (!supported) return;                              // e.g. Firefox / Safari: no floating window, keep it hidden
    b.classList.remove("hidden");
    b.addEventListener("click", toggle);
  });
  syncButtons();

  window.JarvisPip = { supported, open, close, toggle, isOpen: () => !!pip };
})();
