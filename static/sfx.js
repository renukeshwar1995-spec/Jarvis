/* JARVIS sound effects: synthesised live with the Web Audio API.
 * No audio files, no network, no copyrighted samples. All sounds are original tones.
 * Public API: window.SFX.{boot, online, nav, click, open, send, reply, success, error, notify, alert,
 *                         micOn, micOff, thinking(on), enabled, setEnabled, unlock}
 */
(() => {
  const KEY = "jarvis.sfx";
  const MASTER = 0.22;                       // overall loudness: office-friendly
  let enabled = localStorage.getItem(KEY) !== "0";
  let ctx = null, master = null, comp = null, verb = null;
  let thinkRefs = 0, thinkNodes = null;

  function ensure() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    ctx = new AC();
    comp = ctx.createDynamicsCompressor();     // keeps layered sounds from clipping
    comp.threshold.value = -18; comp.ratio.value = 4;
    master = ctx.createGain(); master.gain.value = MASTER;
    master.connect(comp).connect(ctx.destination);
    // short synthetic "room" for a spacious HUD feel
    verb = ctx.createConvolver();
    const len = ctx.sampleRate * 1.2, buf = ctx.createBuffer(2, len, ctx.sampleRate);
    for (let ch = 0; ch < 2; ch++) { const d = buf.getChannelData(ch); for (let i = 0; i < len; i++) d[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / len, 3); }
    verb.buffer = buf;
    const wet = ctx.createGain(); wet.gain.value = 0.28; verb.connect(wet).connect(master);
    return ctx;
  }
  const ready = () => enabled && ensure() && ctx.state === "running" && document.visibilityState === "visible";

  // one shaped oscillator voice
  function tone({ f = 440, f2 = null, type = "sine", t = 0, dur = 0.2, vol = 0.5, attack = 0.005, wet = true, detune = 0 }) {
    const now = ctx.currentTime + t, o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type; o.detune.value = detune;
    o.frequency.setValueAtTime(f, now);
    if (f2) o.frequency.exponentialRampToValueAtTime(f2, now + dur);
    g.gain.setValueAtTime(0.0001, now);
    g.gain.exponentialRampToValueAtTime(vol, now + attack);
    g.gain.exponentialRampToValueAtTime(0.0001, now + dur);
    o.connect(g); g.connect(master); if (wet) g.connect(verb);
    o.start(now); o.stop(now + dur + 0.05);
  }
  // filtered noise burst (whooshes, air)
  function noise({ t = 0, dur = 0.3, vol = 0.3, from = 400, to = 4000, q = 1.2 }) {
    const now = ctx.currentTime + t, n = Math.floor(ctx.sampleRate * dur);
    const buf = ctx.createBuffer(1, n, ctx.sampleRate), d = buf.getChannelData(0);
    for (let i = 0; i < n; i++) d[i] = Math.random() * 2 - 1;
    const src = ctx.createBufferSource(), bp = ctx.createBiquadFilter(), g = ctx.createGain();
    src.buffer = buf; bp.type = "bandpass"; bp.Q.value = q;
    bp.frequency.setValueAtTime(from, now); bp.frequency.exponentialRampToValueAtTime(to, now + dur);
    g.gain.setValueAtTime(0.0001, now); g.gain.exponentialRampToValueAtTime(vol, now + dur * 0.35);
    g.gain.exponentialRampToValueAtTime(0.0001, now + dur);
    src.connect(bp).connect(g); g.connect(master); g.connect(verb);
    src.start(now); src.stop(now + dur + 0.05);
  }
  // play wrapper: respects toggle + hidden tab; the same sound can't stack within 250 ms (e.g. toast + explicit call)
  const last = {};
  function play(name, fn) {
    if (!ready()) return;
    const now = performance.now();
    if (now - (last[name] || 0) < 250) return;
    last[name] = now;
    try { fn(); } catch { /* audio is best-effort */ }
  }

  const SFX = {
    /* boot: arc-reactor spin-up (sweep + shimmer + power chord) */
    boot: () => play("boot", () => {
      tone({ f: 55, f2: 220, type: "sawtooth", dur: 1.6, vol: 0.18, attack: 0.4 });
      tone({ f: 110, f2: 440, type: "triangle", dur: 1.6, vol: 0.16, attack: 0.5, detune: 7 });
      noise({ dur: 1.5, vol: 0.12, from: 200, to: 6000, q: 0.8 });
      [0, 0.18, 0.36, 0.54, 0.72].forEach((t, i) => tone({ f: 1200 + i * 260, type: "sine", t: 0.4 + t, dur: 0.12, vol: 0.12 }));
    }),
    /* online: "systems nominal" chord when the HUD appears */
    online: () => play("online", () => {
      [[392, 0], [523.25, 0.08], [659.25, 0.16], [987.77, 0.26]].forEach(([f, t]) => tone({ f, type: "sine", t, dur: 1.1, vol: 0.28, attack: 0.01 }));
      tone({ f: 196, type: "triangle", dur: 1.4, vol: 0.18, attack: 0.02 });
    }),
    nav: () => play("nav", () => { tone({ f: 1800, f2: 2400, type: "sine", dur: 0.06, vol: 0.18, wet: false }); tone({ f: 900, type: "triangle", t: 0.03, dur: 0.08, vol: 0.12 }); }),
    click: () => play("click", () => tone({ f: 2200, type: "square", dur: 0.025, vol: 0.06, wet: false })),
    open: () => play("open", () => { noise({ dur: 0.22, vol: 0.12, from: 800, to: 3200, q: 2 }); tone({ f: 660, f2: 990, type: "sine", dur: 0.18, vol: 0.14 }); }),
    close: () => play("close", () => { noise({ dur: 0.18, vol: 0.08, from: 3000, to: 700, q: 2 }); tone({ f: 990, f2: 560, type: "sine", dur: 0.14, vol: 0.1 }); }),
    send: () => play("send", () => { noise({ dur: 0.28, vol: 0.18, from: 600, to: 5000, q: 1.6 }); tone({ f: 520, f2: 1560, type: "sine", dur: 0.22, vol: 0.2 }); }),
    reply: () => play("reply", () => { tone({ f: 1318.5, type: "sine", dur: 0.35, vol: 0.2 }); tone({ f: 1975.5, type: "sine", t: 0.09, dur: 0.45, vol: 0.16 }); }),
    success: () => play("success", () => [[659.25, 0], [830.6, 0.07], [987.77, 0.14], [1318.5, 0.22]].forEach(([f, t]) => tone({ f, type: "triangle", t, dur: 0.5, vol: 0.22 }))),
    remove: () => play("remove", () => { tone({ f: 700, f2: 140, type: "triangle", dur: 0.3, vol: 0.2 }); noise({ dur: 0.25, vol: 0.1, from: 2500, to: 300, q: 1 }); }),
    error: () => play("error", () => { tone({ f: 220, f2: 110, type: "sawtooth", dur: 0.35, vol: 0.16 }); tone({ f: 233, f2: 116, type: "square", t: 0.02, dur: 0.3, vol: 0.08 }); }),
    notify: () => play("notify", () => tone({ f: 1567.98, type: "sine", dur: 0.4, vol: 0.16 })),
    alert: () => play("alert", () => [0, 0.22].forEach((t) => { tone({ f: 880, type: "triangle", t, dur: 0.16, vol: 0.22 }); tone({ f: 1320, type: "sine", t: t + 0.06, dur: 0.2, vol: 0.16 }); })),
    micOn: () => play("micOn", () => tone({ f: 600, f2: 1200, type: "sine", dur: 0.12, vol: 0.2 })),
    micOff: () => play("micOff", () => tone({ f: 1200, f2: 600, type: "sine", dur: 0.12, vol: 0.18 })),

    /* thinking: quiet pulsing reactor hum while Jarvis works. Ref-counted so overlapping jobs share it. */
    thinking(on) {
      thinkRefs = Math.max(0, thinkRefs + (on ? 1 : -1));
      if (thinkRefs > 0 && !thinkNodes && ready()) {
        const now = ctx.currentTime, out = ctx.createGain();
        out.gain.setValueAtTime(0.0001, now); out.gain.exponentialRampToValueAtTime(0.11, now + 0.4);
        const a = ctx.createOscillator(), b = ctx.createOscillator(), lp = ctx.createBiquadFilter();
        a.type = "sawtooth"; a.frequency.value = 82.4; b.type = "sawtooth"; b.frequency.value = 82.4; b.detune.value = 12;
        lp.type = "lowpass"; lp.frequency.value = 420; lp.Q.value = 6;
        const lfo = ctx.createOscillator(), lfoG = ctx.createGain();   // slow "breathing" filter sweep
        lfo.frequency.value = 1.6; lfoG.gain.value = 260; lfo.connect(lfoG).connect(lp.frequency);
        a.connect(lp); b.connect(lp); lp.connect(out); out.connect(master);
        // soft data "ticks" for the computing feel
        const tick = setInterval(() => { if (ready()) tone({ f: 2400 + Math.random() * 1600, type: "sine", dur: 0.03, vol: 0.035, wet: false }); }, 240);
        [a, b, lfo].forEach((o) => o.start(now));
        thinkNodes = { out, oscs: [a, b, lfo], tick };
      } else if (thinkRefs === 0 && thinkNodes) {
        const { out, oscs, tick } = thinkNodes; thinkNodes = null; clearInterval(tick);
        const now = ctx.currentTime; out.gain.cancelScheduledValues(now);
        out.gain.setValueAtTime(Math.max(out.gain.value, 0.0001), now); out.gain.exponentialRampToValueAtTime(0.0001, now + 0.35);
        oscs.forEach((o) => o.stop(now + 0.4));
      }
    },
    /* wrap any async job: hum while it runs, success/error chime at the end */
    async busy(promise, { done = "success" } = {}) {
      SFX.thinking(true);
      try { const r = await promise; SFX.thinking(false); if (done) SFX[done](); return r; }
      catch (e) { SFX.thinking(false); SFX.error(); throw e; }
    },

    get enabled() { return enabled; },
    setEnabled(v) {
      enabled = !!v; localStorage.setItem(KEY, enabled ? "1" : "0");
      if (!enabled && thinkNodes) { thinkRefs = 1; SFX.thinking(false); }
      if (enabled) { SFX.unlock(); setTimeout(() => SFX.success(), 60); }
    },
    /* browsers block audio until the user interacts with the page. Chrome can leave resume() pending
       forever without a gesture, so never wait more than 200 ms. */
    unlock() {
      if (!enabled || !ensure()) return Promise.resolve(false);
      if (ctx.state === "running") return Promise.resolve(true);
      const tryResume = ctx.resume().then(() => ctx.state === "running").catch(() => false);
      return Promise.race([tryResume, new Promise((r) => setTimeout(() => r(ctx.state === "running"), 200))]);
    },
    get locked() { return !ctx || ctx.state !== "running"; },
  };

  // stop the hum if the tab is hidden mid-task
  document.addEventListener("visibilitychange", () => { if (document.visibilityState !== "visible" && thinkNodes) { const r = thinkRefs; thinkRefs = 1; SFX.thinking(false); thinkRefs = r; } });
  window.SFX = SFX;
})();
