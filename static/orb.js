/* Floating arc reactor ("orb"): always-reachable entry point to conversation mode.
 * - Appears whenever the big reactor on the Command screen isn't visible (old chat, other screens, scrolled away)
 * - Click / Enter / Space: talk to Jarvis (same as the big reactor or Alt+J)
 * - Drag anywhere; snaps to the nearest left/right edge; position remembered per browser
 * - Mirrors listening / thinking / speaking states
 */
(() => {
  const KEY = "jarvis.orb.pos";
  const HINT_KEY = "jarvis.orb.hinted";
  const SIZE = 64, MARGIN = 16, DRAG_PX = 6;

  const orb = document.createElement("button");
  orb.id = "orb"; orb.type = "button"; orb.className = "orb hidden";
  orb.setAttribute("aria-label", "Talk to Jarvis (Alt+J). Drag to move.");
  orb.title = "Talk to Jarvis (Alt+J) | drag to move";
  orb.innerHTML = `<div class="reactor" id="orbReactor"><div class="r r1"></div><div class="r r2"></div><div class="r r3"></div><div class="core"></div></div>`;
  const hint = document.createElement("div");
  hint.className = "orb-hint hidden";
  hint.innerHTML = `<b>Talk to Jarvis</b><span>Tap me, or press Alt+J. Drag me anywhere.</span>`;
  document.body.append(orb, hint);

  /* ---------- position ---------- */
  // stored as {side: "left"|"right", y: 0..1}, so it survives window resizes
  const load = () => { try { const p = JSON.parse(localStorage.getItem(KEY)); if (p && (p.side === "left" || p.side === "right") && p.y >= 0 && p.y <= 1) return p; } catch { /* ignore */ } return { side: "right", y: 0.72 }; };
  let pos = load();
  const maxY = () => Math.max(MARGIN, window.innerHeight - SIZE - MARGIN);
  const maxX = () => Math.max(MARGIN, window.innerWidth - SIZE - MARGIN);
  function place(x, y, animate) {
    orb.classList.toggle("snapping", !!animate);
    orb.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
    orb.dataset.side = x + SIZE / 2 < window.innerWidth / 2 ? "left" : "right";
    placeHint(x, y);
  }
  function applyStored(animate) {
    const x = pos.side === "left" ? MARGIN : maxX();
    const y = Math.min(maxY(), Math.max(MARGIN, pos.y * window.innerHeight));
    place(x, y, animate);
  }
  window.addEventListener("resize", () => applyStored(false));

  /* ---------- drag vs click ---------- */
  let drag = null, suppressClick = false;
  orb.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    suppressClick = false;
    const m = /translate\(([-\d.]+)px, ([-\d.]+)px\)/.exec(orb.style.transform) || [0, 0, 0];
    drag = { id: e.pointerId, sx: e.clientX, sy: e.clientY, ox: +m[1], oy: +m[2], moved: false };
    orb.setPointerCapture(e.pointerId);
  });
  orb.addEventListener("pointermove", (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const dx = e.clientX - drag.sx, dy = e.clientY - drag.sy;
    if (!drag.moved && Math.hypot(dx, dy) < DRAG_PX) return;
    if (!drag.moved) { drag.moved = true; orb.classList.add("dragging"); hideHint(true); }
    place(Math.min(maxX(), Math.max(MARGIN, drag.ox + dx)), Math.min(maxY(), Math.max(MARGIN, drag.oy + dy)), false);
  });
  const end = (e) => {
    if (!drag || e.pointerId !== drag.id) return;
    const wasDrag = drag.moved; drag = null;
    orb.classList.remove("dragging");
    if (wasDrag) {
      const r = orb.getBoundingClientRect();
      pos = { side: r.left + SIZE / 2 < window.innerWidth / 2 ? "left" : "right", y: Math.min(1, Math.max(0, r.top / window.innerHeight)) };
      localStorage.setItem(KEY, JSON.stringify(pos));
      applyStored(true);                                  // snap to nearest edge
      suppressClick = true;                               // the click event that follows this pointerup isn't a tap
    }
  };
  orb.addEventListener("pointerup", end);
  orb.addEventListener("pointercancel", end);
  orb.addEventListener("click", (e) => {
    if (suppressClick) { suppressClick = false; e.preventDefault(); return; }   // a drag isn't a click
    hideHint(true);
    if (window.JarvisVoice) window.JarvisVoice.toggle();
  });
  // keyboard: Enter/Space handled by <button>; arrow keys move it
  orb.addEventListener("keydown", (e) => {
    if (!["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(e.key)) return;
    e.preventDefault();
    if (e.key === "ArrowLeft") pos.side = "left"; if (e.key === "ArrowRight") pos.side = "right";
    if (e.key === "ArrowUp") pos.y = Math.max(0, pos.y - 0.05); if (e.key === "ArrowDown") pos.y = Math.min(1, pos.y + 0.05);
    localStorage.setItem(KEY, JSON.stringify(pos)); applyStored(true);
  });

  /* ---------- one-time hint ---------- */
  function placeHint(x, y) {
    const left = x + SIZE / 2 < window.innerWidth / 2;
    hint.dataset.side = left ? "left" : "right";
    hint.style.top = `${Math.round(y + SIZE / 2)}px`;
    hint.style.left = left ? `${Math.round(x + SIZE + 12)}px` : "auto";
    hint.style.right = left ? "auto" : `${Math.round(window.innerWidth - x + 12)}px`;
  }
  function showHint() { if (localStorage.getItem(HINT_KEY)) return; hint.classList.remove("hidden"); setTimeout(() => hideHint(true), 7000); }
  function hideHint(remember) { hint.classList.add("hidden"); if (remember) localStorage.setItem(HINT_KEY, "1"); }

  /* ---------- show only when the big reactor isn't visible ---------- */
  let bigVisible = true;
  function update() {
    const show = !bigVisible;
    const wasHidden = orb.classList.contains("hidden");
    orb.classList.toggle("hidden", !show);
    if (show && wasHidden) { applyStored(false); orb.classList.add("pop"); setTimeout(() => orb.classList.remove("pop"), 500); showHint(); }
    if (!show) hint.classList.add("hidden");
  }
  const big = document.getElementById("reactor");
  if (big && "IntersectionObserver" in window) {
    new IntersectionObserver((entries) => { bigVisible = entries[entries.length - 1].isIntersecting; update(); }, { threshold: 0.35 }).observe(big);
  } else { bigVisible = false; }
  // the app is hidden behind the boot screen at first: don't show the orb until it's revealed
  const app = document.getElementById("app");
  const ready = () => !app || !app.classList.contains("hidden");
  if (!ready()) { orb.style.visibility = "hidden"; new MutationObserver((_, o) => { if (ready()) { orb.style.visibility = ""; o.disconnect(); update(); } }).observe(app, { attributes: true, attributeFilter: ["class"] }); }
  applyStored(false);
  update();

  window.JarvisOrb = { el: orb, reactor: orb.querySelector(".reactor"), update, _pos: () => pos };
})();
