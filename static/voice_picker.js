/* Jarvis voice (text-to-speech) picker, shared by normal chat replies and conversation mode.
 * Associates pick their own accent/voice instead of the fixed Ryan (UK) default.
 * Saved in THIS BROWSER only (localStorage) - like the sound-effects and voice-replies toggles -
 * because browser voices are a property of the device/browser, not the user account: the same
 * choice wouldn't even exist on a different machine or browser.
 */
(() => {
  const KEY = "jarvis.voice";          // stores the voice's voiceURI, or "" for Auto (recommended)
  const $ = (s) => document.querySelector(s);

  // Best-effort gender/style hint for the common Microsoft "Online (Natural)" voices, purely to help
  // associates scan the list - inferred from publicly documented voice names, not a Web Speech API field.
  const HINT = {
    Ryan: "male", Thomas: "male", Sonia: "female", Libby: "female", Maisie: "female",
    Andrew: "male", Brian: "male", Guy: "male", Christopher: "male", Eric: "male", Roger: "male", Steffan: "male",
    Ava: "female", Emma: "female", Jenny: "female", Aria: "female", Michelle: "female", Ana: "female",
    Natasha: "female", William: "male", Clara: "female", Liam: "male",
    // classic Windows SAPI voices (no network needed - these are what show up before, or instead of, the Online ones)
    David: "male", Mark: "male", Zira: "female", Hazel: "female", James: "male", Catherine: "female",
    Richard: "male", George: "male", Susan: "female", Heera: "female", Linda: "female", Sean: "male",
  };
  const LOCALE_LABEL = { "en-GB": "English (UK)", "en-US": "English (US)", "en-AU": "English (Australia)",
    "en-CA": "English (Canada)", "en-IN": "English (India)", "en-IE": "English (Ireland)", "en-ZA": "English (South Africa)",
    "en-NZ": "English (New Zealand)", "en-PH": "English (Philippines)", "en-SG": "English (Singapore)",
    "en-HK": "English (Hong Kong)", "en-KE": "English (Kenya)", "en-NG": "English (Nigeria)", "en-TZ": "English (Tanzania)" };

  function englishVoices() {
    return speechSynthesis.getVoices().filter((v) => /^en(-|$)/i.test(v.lang));
  }

  function label(v) {
    // Strips both styles Microsoft uses: "... Online (Natural) - English (UK)" and the older
    // local "... Desktop - English (United States)" (David/Mark/Zira).
    const name = v.name.replace(/^Microsoft\s+/, "").replace(/\s+(Online\s*\(Natural\)|Desktop|Mobile)\s*-.*/i, "").trim();
    const g = HINT[name];
    return name + (g ? ` (${g})` : "") + (/multilingual/i.test(v.name) ? " \u2014 multilingual" : "");
  }

  function populate(select) {
    if (!select) return;
    const voices = englishVoices();
    // Browsers often deliver voices in two waves: local/offline ones (e.g. David, Mark, Zira) are usually
    // ready immediately, and a much larger online catalogue (the 300+ "Online (Natural)" voices) can arrive
    // a moment later via a SEPARATE voiceschanged event. Re-render whenever the count changes so the list
    // doesn't get stuck showing only the first, smaller batch - this was the actual bug behind "only 3-4
    // voices show up": the old code populated once and never looked again.
    if (String(voices.length) === select.dataset.voiceCount) return;
    select.dataset.voiceCount = String(voices.length);
    renderNote(voices.length);
    if (!voices.length) return;   // nothing yet - a later retry or voiceschanged event will populate
    const groups = new Map();
    for (const v of voices) {
      const g = LOCALE_LABEL[v.lang] || v.lang;
      (groups.get(g) || groups.set(g, []).get(g)).push(v);
    }
    const order = Object.values(LOCALE_LABEL);
    const sortedGroups = [...groups.entries()].sort((a, b) => {
      const ia = order.indexOf(a[0]), ib = order.indexOf(b[0]);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a[0].localeCompare(b[0]);
    });
    const saved = localStorage.getItem(KEY) || "";
    select.innerHTML = `<option value="">Auto (recommended)</option>` + sortedGroups.map(([g, vs]) =>
      `<optgroup label="${g}">${vs.sort((a, b) => label(a).localeCompare(label(b)))
        .map((v) => `<option value="${v.voiceURI.replace(/"/g, "&quot;")}"${broken.has(v.voiceURI) ? " disabled" : ""}>`
          + `${label(v)}${broken.has(v.voiceURI) ? " \u2014 unavailable here" : ""}</option>`).join("")}</optgroup>`
    ).join("");
    select.value = voices.some((v) => v.voiceURI === saved && isUsable(v)) ? saved : "";
  }

  function renderNote(count) {
    const note = $("#voiceNote");
    if (!note) return;
    note.textContent = count ? `${count} voice${count === 1 ? "" : "s"} available.` : "Loading voices...";
  }

  /* ---------------- reliable speech out (shared by preview, chat replies and conversation mode) ----------------
   * Why voices "didn't work": the list mixes LOCAL voices (installed on the PC, e.g. David / Mark / Zira) with
   * ONLINE voices (Edge "Online (Natural)", Chrome "Google ...") that are synthesised on a remote server. On a
   * network that can't reach that server the online voices fail silently - either an `error` event or no
   * audio at all - which is exactly the "only 3-4 voices work" symptom. On top of that, Chrome drops a speak()
   * issued in the same tick as cancel(), and garbage-collects utterances it holds no reference to (so `end`
   * never fires and sentence-by-sentence playback stalls).
   * So: hold a reference, give cancel() a moment, watch for a voice that never starts, and when a voice
   * fails, remember it for this page, mark it in the picker, and finish the sentence with a working voice.
   */
  const broken = new Set();            // voiceURIs that failed to play in this page session
  const live = new Set();              // keeps utterances reachable until they finish (Chrome GC bug)
  const START_TIMEOUT_MS = 5000;       // online voices usually start well under 1-2 s; silence past this = failed
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  const isUsable = (v) => !!v && !broken.has(v.voiceURI);

  /** A voice that should play without network: local, English, not known-broken, UK male preferred. */
  function fallbackVoice() {
    const ok = englishVoices().filter((v) => isUsable(v) && v.localService);
    return ok.find((v) => /en-GB/i.test(v.lang) && /george|ryan|daniel|thomas|james|male/i.test(v.name))
      || ok.find((v) => /en-GB/i.test(v.lang)) || ok.find((v) => /david|mark|guy|male/i.test(v.name)) || ok[0] || null;
  }

  /** Speak one utterance. Resolves "ok" | "interrupted" | "failed". */
  async function speakOnce(text, voice, rate, pitch, aborted) {
    if (speechSynthesis.speaking || speechSynthesis.pending) { speechSynthesis.cancel(); await sleep(60); }
    if (aborted?.()) return "interrupted";
    speechSynthesis.resume();          // Chrome can get stuck "paused" after a cancel; harmless otherwise
    return new Promise((resolve) => {
      const u = new SpeechSynthesisUtterance(text);
      if (voice) { u.voice = voice; u.lang = voice.lang; }
      u.rate = rate; u.pitch = pitch;
      let started = false, done = false;
      const finish = (status) => { if (done) return; done = true; clearTimeout(timer); live.delete(u); resolve(status); };
      const timer = setTimeout(() => { if (!started) { speechSynthesis.cancel(); finish("failed"); } }, START_TIMEOUT_MS);
      u.onstart = () => { started = true; };
      u.onend = () => finish("ok");
      u.onerror = (e) => finish(e.error === "interrupted" || e.error === "canceled" ? "interrupted" : "failed");
      live.add(u);
      speechSynthesis.speak(u);
    });
  }

  function markBroken(voice) {
    broken.add(voice.voiceURI);
    const opt = [...($("#voicePicker")?.options || [])].find((o) => o.value === voice.voiceURI);
    if (opt) { opt.disabled = true; if (!/unavailable/.test(opt.textContent)) opt.textContent += " \u2014 unavailable here"; }
    if ($("#voicePicker")?.value === voice.voiceURI) $("#voicePicker").value = "";
    console.warn(`[Jarvis] voice failed to play: ${voice.name} (${voice.localService ? "local" : "online"})`);
  }

  /**
   * Speak `text` with `voice`; if that voice can't play here, retry once with a local fallback voice.
   * Resolves { status, voice } where `voice` is the voice that actually spoke (reuse it for follow-up sentences).
   */
  async function speak(text, voice, { rate = 1.03, pitch = 0.95, aborted } = {}) {
    if (!("speechSynthesis" in window) || !text) return { status: "ok", voice };
    if (voice && !isUsable(voice)) voice = fallbackVoice();
    const status = await speakOnce(text, voice, rate, pitch, aborted);
    if (status !== "failed" || aborted?.()) return { status, voice };
    const fb = fallbackVoice();
    if (voice) markBroken(voice);
    if (!fb || fb === voice) return { status, voice };
    window.toast?.(`${voice ? label(voice) : "That voice"} can't play in this browser, so Jarvis is using ${label(fb)} instead.`, false, false);
    return { status: await speakOnce(text, fb, rate, pitch, aborted), voice: fb };
  }

  /** The associate's chosen voice, or null to fall back to the app's default pick logic. */
  function selected() {
    const uri = localStorage.getItem(KEY);
    if (!uri) return null;
    return englishVoices().find((v) => v.voiceURI === uri && isUsable(v)) || null;
  }

  function wire() {
    const select = $("#voicePicker"), preview = $("#voicePreviewBtn");
    if (!select) return;
    const tryPopulate = () => populate(select);
    tryPopulate();
    // addEventListener (not onvoiceschanged=) so this survives regardless of script load order -
    // voice.js also touches the onvoiceschanged property for its own, unrelated purposes.
    speechSynthesis.addEventListener?.("voiceschanged", tryPopulate);
    // Belt-and-braces: some browsers fire voiceschanged before the online catalogue is actually ready,
    // or don't fire it a second time at all. Keep checking for a while; populate() is a no-op once the
    // count stops changing, so this costs nothing once the list has settled.
    [300, 800, 1500, 3000, 6000].forEach((ms) => setTimeout(tryPopulate, ms));

    select.onchange = () => {
      localStorage.setItem(KEY, select.value);
      window.toast?.(select.value ? "Jarvis will speak with this voice." : "Jarvis will use the recommended voice.", false, false);
      doPreview();
    };
    preview?.addEventListener("click", doPreview);

    function doPreview() {
      if (!("speechSynthesis" in window)) return;
      // Auto: preview the same voice conversation mode would pick, so the preview is honest.
      const v = select.value ? englishVoices().find((x) => x.voiceURI === select.value) : window.JarvisVoice?.pickVoice?.();
      speak("Hello, I'm Jarvis. This is how I'll sound.", v || null);
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire); else wire();
  window.JarvisVoicePicker = { selected, speak, isUsable };
})();
