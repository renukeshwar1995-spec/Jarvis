/* JARVIS conversation mode.
 * Click the arc reactor (or Alt+J): Jarvis listens, acts, answers aloud, then listens again.
 *   - Instant local commands: navigation, back/forward, close, scroll, stop... (no AI call)
 *   - Everything else: /api/voice/intent maps the transcript to ONE app command (ids checked against the screen)
 *   - Anything that changes data asks "Shall I go ahead?" and waits for a spoken yes
 *   - Keeps running when you switch to another tab or app (the mic stays open in the background)
 *   - Sleeps after 30 s of silence or a goodbye in any wording ("that's all", "I'm done", "bye", "adiós"...). Audio never leaves the browser except via the
 *     browser's own speech recognition; only the transcript reaches the Jarvis server.
 */
(() => {
  const A = () => window.JarvisApp;
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const SILENCE_MS = 30000;
  const $ = (s) => document.querySelector(s);

  const V = { active: false, phase: "idle", pending: null, lastSaid: "", rec: null, barge: null, silenceStart: 0, speakingToken: 0, srBlocked: "", watch: null,
    dict: null };   // dict: { skillId, key, history: [{ key, prev }] } while taking dictation into a skill form

  /* Speech recognition is done by the BROWSER's cloud service, not by Jarvis: Chrome uses Google's servers,
   * Edge uses Microsoft's online speech service. When that service is unreachable from the current network
   * the recognizer fails instantly with error "network" - retrying doesn't help, and the chosen speaking voice
   * is irrelevant (it only affects speech OUT). Explain that once, plainly, and point to what does work. */
  const IS_EDGE = /\bEdg\//.test(navigator.userAgent);
  function recognitionErrorMessage(code) {
    if (code === "network") {
      return IS_EDGE
        ? "Edge can't reach Microsoft's speech service on this network, so voice input won't work here. Use Google Chrome for voice, or type your request."
        : "This browser can't reach its speech service on this network, so voice input won't work here. Try Google Chrome, or type your request.";
    }
    if (code === "not-allowed" || code === "service-not-allowed") return "Microphone access is blocked. Allow it in the address bar, then try again.";
    if (code === "audio-capture") return "No microphone found.";
    return "";
  }

  /* ---------------- HUD ---------------- */
  function hud() {
    let el = $("#voiceHud");
    if (el) return el;
    el = document.createElement("div");
    el.id = "voiceHud"; el.className = "voice-hud hidden";
    el.innerHTML = `<div class="vh-top"><div class="vh-wave"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>
        <span class="vh-phase" id="vhPhase">LISTENING</span><button class="vh-x" id="vhX" title="End conversation (Esc)">&times;</button></div>
      <div class="vh-you" id="vhYou"></div><div class="vh-jarvis" id="vhJarvis"></div><div class="vh-links" id="vhLinks"></div>
      <div class="vh-hint" id="vhHint">Say "go back", "open triage", "run the incident ticket skill..." | "that's all" or "bye" to end</div>`;
    document.body.appendChild(el);
    el.querySelector("#vhX").onclick = () => stop("Conversation ended.");
    return el;
  }
  const PHASE_LABEL = { listening: "LISTENING", thinking: "THINKING", speaking: "SPEAKING · SAY \"STOP\" OR JUST TALK TO INTERRUPT", confirm: "AWAITING YOUR CONFIRMATION" };
  // broadcast state so other views (the pop-out reactor in pip.js) can mirror it without reaching into V
  const emit = (type) => window.dispatchEvent(new CustomEvent("jarvis:voice", { detail: { type, phase: V.phase, active: V.active,
    you: $("#vhYou")?.textContent || "", jarvis: $("#vhJarvis")?.textContent || "" } }));
  function setPhase(p) {
    V.phase = p;
    const h = hud();
    document.querySelectorAll("#reactor, #orbReactor").forEach((r) => {
      r.classList.toggle("listening", p === "listening" || p === "confirm");
      r.classList.toggle("thinking", p === "thinking");
      r.classList.toggle("speaking", p === "speaking");
    });
    h.dataset.phase = p;
    $("#vhPhase").textContent = PHASE_LABEL[p] || "";
    emit("phase");
  }
  const showYou = (t) => { hud(); $("#vhYou").textContent = t ? `"${t}"` : ""; emit("caption"); };
  const showJarvis = (t) => { hud(); $("#vhJarvis").textContent = t || ""; emit("caption"); };
  // official links for the last answer: shown (clickable) under the caption, never spoken. Built with DOM APIs, not HTML.
  const showLinks = (links) => {
    hud(); const box = $("#vhLinks"); box.replaceChildren();
    (links || []).filter((l) => /^https:\/\//.test(l.url || "")).slice(0, 6).forEach((l) => {
      const a = document.createElement("a");
      a.href = l.url; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = l.label;
      if (l.note) a.title = l.note;
      box.appendChild(a);
    });
  };
  const DEFAULT_HINT = `Say "go back", "open triage", "run the incident ticket skill..." | "that's all" or "bye" to end`;
  const setHint = (t) => { const h = $("#vhHint"); if (h) h.textContent = t || DEFAULT_HINT; };

  /* ---------------- speech out ---------------- */
  function pickVoice() {
    const chosen = window.JarvisVoicePicker?.selected();
    if (chosen) return chosen;
    const usable = window.JarvisVoicePicker?.isUsable || (() => true);
    const vs = speechSynthesis.getVoices().filter(usable);
    return vs.find((v) => /Ryan.*Natural/i.test(v.name)) || vs.find((v) => /en-GB/i.test(v.lang) && /Natural/i.test(v.name))
      || vs.find((v) => /Google UK English Male/i.test(v.name)) || vs.find((v) => /en-GB/i.test(v.lang) && /male|george|ryan|daniel|thomas/i.test(v.name))
      || vs.find((v) => /en-GB/i.test(v.lang)) || vs.find((v) => /^en/i.test(v.lang));
  }
  if ("speechSynthesis" in window) speechSynthesis.onvoiceschanged = () => {};
  function clean(text) {
    let s = window.JarvisSpeechText.normalize(text);
    if (/^\s*\|.*\|\s*$/m.test(s)) s = s.replace(/(^\s*\|.*\|\s*$\n?)+/gm, " I've put the details on screen. ");
    return s.replace(/```[\s\S]*?```/g, " ").replace(/<action>[\s\S]*?<\/action>/g, "").replace(/https?:\/\/\S+/g, "the link")
      .replace(/[#*_`>|~]+/g, " ").replace(/\[([^\]]+)\]\([^)]+\)/g, "$1").replace(/[\u{1F300}-\u{1FAFF}\u2600-\u27BF]/gu, "")
      .replace(/\s+/g, " ").trim().slice(0, 900);
  }
  // speaks sentence by sentence (avoids Chrome cutting long utterances). While speaking, the mic stays open
  // (bargeIn) so the associate can say "stop" or give a new instruction. Resolves {interrupted} when done.
  // barge:false for progress lines ("Running the skill...") where the work carries on underneath anyway.
  function say(text, { barge = true } = {}) {
    const t = clean(text);
    V.lastSaid = t || V.lastSaid;
    showJarvis(t);
    if (!t || !("speechSynthesis" in window)) return Promise.resolve({ interrupted: false });
    speechSynthesis.cancel();
    const token = ++V.speakingToken;
    setPhase("speaking");
    if (V.active && barge) bargeIn(token, t);
    const parts = t.match(/[^.!?]+[.!?]+|\S[^.!?]*$/g) || [t];
    let voice = pickVoice();
    const P = window.JarvisVoicePicker;
    return (async () => {
      for (const part of parts) {
        if (token !== V.speakingToken) return { interrupted: true };
        if (P?.speak) {
          // shared helper: falls back to a working voice if the chosen one can't play, and reports which voice
          // actually spoke so the remaining sentences don't retry (and wait on) the broken one
          ({ voice } = await P.speak(part.trim(), voice, { rate: 1.04, pitch: 0.95, aborted: () => token !== V.speakingToken }));
        } else {
          await new Promise((resolve) => {
            const u = new SpeechSynthesisUtterance(part.trim());
            if (voice) u.voice = voice; u.rate = 1.04; u.pitch = 0.95;
            u.onend = resolve; u.onerror = resolve;
            speechSynthesis.speak(u);
          });
        }
      }
      if (token !== V.speakingToken) return { interrupted: true };
      // finished normally. If they had already started talking over the last words, the barge-in recogniser
      // keeps going and takes their turn (no second recogniser); otherwise close it and listen normally.
      if (V.barge && V.barge.token === token) {
        V.barge.speaking = false;
        if (V.barge.heard) return { interrupted: true };
      }
      endBarge();
      return { interrupted: false };
    })();
  }
  function hush() { V.speakingToken++; if ("speechSynthesis" in window) speechSynthesis.cancel(); }

  /* ---------------- barge-in: listening WHILE Jarvis speaks ----------------
   * "stop" / "wait" / "hold on"... cut him off at once (on the interim transcript, before the sentence ends);
   * any other instruction spoken over him (3+ words) stops the speech and is handled as a new request.
   * Laptop speakers leak into the mic, so anything that mostly repeats what Jarvis is saying is treated as echo.
   * Keep STOP_RE / STOP_LEAD_RE on ONE line each: tests/test_voice_phrases.py reads them from this file. */
  const STOP_RE = /^(?:(?:ok(?:ay)?|hey|jarvis|no|please)[\s,]+)*(?:stop(?: talking| it| there| now| please)?|wait(?: a (?:sec|second|minute|moment))?|hold on|hang on|pause|quiet|be quiet|shush|silence|shut up|enough|that['’]?s enough|cancel|never ?mind|jarvis)(?:[\s,]+(?:please|jarvis|now))*$/;
  const STOP_LEAD_RE = /^(?:(?:ok(?:ay)?|hey|jarvis|no)[\s,]+)*(?:stop|wait|hold on|hang on|pause|quiet|be quiet|shush|silence|shut up|enough|that['’]?s enough|cancel|never ?mind)\b[\s,.!]*/;
  const words = (s) => String(s || "").toLowerCase().replace(/[^\p{L}\p{N}'’ ]+/gu, " ").split(/\s+/).filter((w) => w.length > 1);
  function isEcho(heard, spoken) {
    const said = new Set(words(spoken)), w = words(heard);
    if (!w.length) return true;
    return w.filter((x) => said.has(x)).length / w.length >= 0.7;
  }
  function endBarge() { const b = V.barge; V.barge = null; if (b) { b.rec.onend = null; try { b.rec.abort(); } catch { /* ignore */ } } }
  function bargeIn(token, spoken) {
    endBarge();
    if (!SR || V.srBlocked) return;
    const rec = new SR();
    rec.lang = navigator.language && navigator.language.startsWith("en") ? navigator.language : "en-US";
    rec.interimResults = true; rec.continuous = true; rec.maxAlternatives = 1;
    const b = { rec, token, speaking: true, heard: false, cut: false, handled: false };
    const cut = (txt) => { if (!b.cut) { b.cut = true; if (token === V.speakingToken) hush(); A().SFX?.click?.(); } showYou(txt); };
    rec.onresult = (e) => {
      if (V.barge !== b || !V.active) return;
      const last = e.results[e.results.length - 1], txt = last[0].transcript.trim();
      const t = txt.toLowerCase().replace(/[.!?]+$/g, "").replace(/\s+/g, " ").trim();
      if (!t) return;
      const answer = !!V.pending && (YES.test(t) || NO.test(t));     // "yes" / "cancel" to "Shall I go ahead?"
      if (!answer && isEcho(t, spoken)) return;                       // Jarvis hearing himself
      b.heard = true;
      if (b.speaking && (answer || STOP_RE.test(t) || STOP_LEAD_RE.test(t) || words(t).length >= 3)) cut(txt);   // stop talking NOW
      if (!last.isFinal) return;                                      // ... and wait for the rest of the sentence
      if (b.speaking && !b.cut) return;                               // a word or two of noise while he talks: ignore
      b.handled = true; V.barge = null; rec.onend = null; try { rec.abort(); } catch { /* ignore */ }
      cut(txt); V.silenceStart = 0;
      if (answer) return handle(txt);                                 // the pending-confirmation logic takes it
      const rest = STOP_RE.test(t) ? "" : txt.replace(STOP_LEAD_RE, "").trim() || txt;
      if (!rest) { showJarvis(""); return listen(); }             // just "stop": quietly take their next turn
      handle(rest);                                               // "stop, open triage" -> open triage
    };
    rec.onerror = () => {};                                        // barge-in is best-effort; normal listening reports errors
    rec.onend = () => {                                            // ended without a usable final result
      if (V.barge === b) V.barge = null;
      // we cut him off, or he finished while they were mid-sentence: never leave the associate hanging
      if (!b.handled && V.active && (b.cut || !b.speaking)) listen();
    };
    V.barge = b;
    try { rec.start(); } catch { V.barge = null; }
  }

  /* ---------------- speech in ---------------- */
  function listen() {
    if (!V.active || V.rec) return;                 // one recogniser at a time (an interrupt may already be listening)
    endBarge();
    // no visibility check: the conversation carries on while Jarvis is in a background tab / behind another app
    setPhase(V.pending ? "confirm" : "listening");
    if (!V.silenceStart) V.silenceStart = Date.now();
    const rec = new SR();
    rec.lang = navigator.language && navigator.language.startsWith("en") ? navigator.language : "en-US";
    rec.interimResults = true; rec.continuous = false; rec.maxAlternatives = 1;
    let finalText = "", heard = false;
    rec.onresult = (e) => {
      heard = true; V.silenceStart = Date.now();   // they're talking: not silence, even mid-sentence
      const txt = [...e.results].map((r) => r[0].transcript).join("");
      showYou(txt);
      if (e.results[e.results.length - 1].isFinal) finalText = txt;
    };
    rec.onerror = (e) => {
      const msg = recognitionErrorMessage(e.error);
      if (!msg) return;                             // no-speech / aborted: onend just listens again
      if (e.error === "network") V.srBlocked = e.error;   // remembered until the page is reloaded
      stop(); A().toast(msg, true);
    };
    rec.onend = () => {
      V.rec = null;
      if (!V.active) return;
      const text = (finalText || (heard ? $("#vhYou").textContent.replace(/^"|"$/g, "") : "")).trim();
      if (text) { V.silenceStart = 0; handle(text); return; }
      if (Date.now() - V.silenceStart > SILENCE_MS) return sleep();
      listen();                                     // Chrome ends after a few seconds of silence: keep going
    };
    V.rec = rec;
    try { rec.start(); } catch { V.rec = null; setTimeout(listen, 300); }   // clear V.rec or the retry is a no-op
  }
  /* 30 s silence backstop. Normally the recogniser's onend notices the silence, but in a background tab the
   * browser can stall a recogniser (or refuse to restart it) without ever firing onend - so also check on a
   * timer. Only counts while Jarvis is waiting for you, never while he's thinking or speaking. */
  function watchSilence() {
    clearInterval(V.watch);
    V.watch = setInterval(() => {
      if (!V.active) { clearInterval(V.watch); V.watch = null; return; }
      const waiting = V.phase === "listening" || V.phase === "confirm";
      if (waiting && V.silenceStart && Date.now() - V.silenceStart > SILENCE_MS) { V.silenceStart = 0; stopListening(); sleep(); }
    }, 1000);
  }
  function stopListening() { endBarge(); if (V.rec) { const r = V.rec; V.rec = null; r.onend = null; try { r.abort(); } catch { /* ignore */ } } }

  /* ---------------- conversation control ---------------- */
  async function start() {
    if (V.active) return;
    if (!SR) { A().toast("Conversation mode needs Chrome or Edge.", true); return; }
    // already known to fail on this page: say so straight away instead of greeting and then failing
    if (V.srBlocked) { A().toast(recognitionErrorMessage(V.srBlocked), true); return; }
    V.active = true; V.pending = null; V.silenceStart = 0;
    emit("start");
    watchSilence();
    hud().classList.remove("hidden"); showYou(""); showJarvis("");
    document.body.classList.add("voice-on");
    A().SFX.unlock(); A().SFX.micOn();
    A().preload();                                  // routines + tasks ready for matching
    const n = A().firstName();
    const greeted = await say(`${n ? "Yes, " + n + "?" : "Yes?"}`);
    if (!greeted.interrupted) listen();
  }
  function stop(msg) {
    if (!V.active) return;
    V.active = false; V.pending = null;
    clearInterval(V.watch); V.watch = null;
    endDictation();
    stopListening(); hush();
    setPhase("idle"); document.querySelectorAll("#reactor, #orbReactor").forEach((r) => r.classList.remove("listening", "thinking", "speaking"));
    hud().classList.add("hidden"); document.body.classList.remove("voice-on");
    emit("stop");
    A().SFX.micOff();
    if (msg) A().toast(msg, false, false);
  }
  // a goodbye can be talked over ("bye" ... "wait, one more thing"): then the conversation simply carries on
  async function sleep(text) { V.pending = null; const r = await say(text || "I'll be here if you need me."); if (!r.interrupted) stop(); }
  async function reply(text, { thenListen = true } = {}) { const r = await say(text); if (thenListen && !r.interrupted) listen(); }

  /* ---------------- instant local commands ---------------- */
  const VIEW_WORDS = [
    [/\b(command|chat|home|main|conversation)\b/, "command"], [/\b(daily )?briefing\b/, "briefing"],
    [/\b(triage|inbox|e-?mails?|mail)\b/, "triage"], [/\bskills?( library)?\b/, "skills"],
    [/\b(tasks?|task board|to-?dos?)\b/, "tasks"], [/\b(autonomy|routines?)\b/, "autonomy"], [/\b(audit|history|activity|log)\b/, "audit"],
  ];
  const VIEW_NAME = { command: "the command deck", briefing: "your daily briefing", triage: "inbox triage", skills: "the skill library", tasks: "your task board", autonomy: "your routines", audit: "the audit trail" };
  const YES = /^(yes|yeah|yep|yup|sure|ok(ay)?|go ahead|do it|confirm(ed)?|please do|please|proceed|affirmative|absolutely|correct|that's right|approve[d]?|send it|go for it)\b/;
  const NO = /^(no|nope|cancel|don'?t|do not|stop|never ?mind|wait|hold on|negative|not now|leave it|dismiss)\b/;
  /* Ending the conversation: the WHOLE utterance must mean "I'm finished", optionally wrapped in fillers ("ok", "no",
   * "thanks", "Jarvis") and tails ("for now", "bye"). "that's all the emails?" or "see you at the 3pm" don't match.
   * Anything not covered here (other languages, unusual wording) goes to the router, which has end_conversation too.
   * Keep both on ONE line each: tests/test_voice_phrases.py reads them from this file and checks real phrases. */
  const BYE_RE = /^(?:(?:ok(?:ay)?|alright|all right|right|great|perfect|cool|awesome|nice|good|fine|no|nope|nah|well|so|oh|thanks?|thank you(?: (?:so|very) much)?|thanks a lot|many thanks|cheers|jarvis)[\s,]+)*(?:that(?:['’]?s| is| was) (?:all|it|everything|enough)(?: (?:i|we) (?:need|needed|wanted))?|that(?:['’]?ll| will) be all|nothing (?:else|more)(?: for now)?|no more(?: questions)?|(?:i|we)(?:['’]?m|['’]?re| am| are) (?:done|good|all set|finished|all good)|all (?:done|set|good)|done for (?:now|today|the day)|i don['’]?t need anything else|nothing for now|good ?bye|bye(?: bye)?|see (?:you|ya)(?: later| soon| tomorrow)?|talk (?:to you )?(?:later|soon|tomorrow)|catch you later|later|good ?night|take care|over and out|sign(?:ing)? off|go to sleep|stop listening|end (?:the |this )?(?:conversation|chat|session)|(?:end|exit|close|stop|turn off) voice(?: mode)?|dismissed|you can go)(?:[\s,]+(?:for (?:now|today|the day)|jarvis|thanks?|thank you|bye(?: bye)?|buddy|mate|then))*$/;
  /* A bare "thank you" is NOT a goodbye - people say it and carry on. Jarvis says "you're welcome" and keeps listening
   * (it still sleeps after 30 s of silence). "thanks, that's all" / "thanks, bye" match BYE_RE above. */
  const THANKS_RE = /^(?:(?:ok(?:ay)?|alright|great|perfect|cool|awesome|nice|good|oh|jarvis)[\s,]+)*(?:thanks?|thank you(?: (?:so|very) much)?|thanks a lot|many thanks|cheers)(?:[\s,]+(?:jarvis|buddy|mate))*$/;

  function local(t) {
    const app = A();
    if (BYE_RE.test(t)) return () => sleep();
    if (THANKS_RE.test(t)) return () => reply("You're welcome.");
    if (/^(stop|be quiet|quiet|shush|silence)$/.test(t)) return () => sleep();
    if (/^(repeat( that)?|say that again|what did you say|come again|pardon)\b/.test(t)) return () => reply(V.lastSaid || "I haven't said anything yet.");
    if (/^(go |navigate )?back\b|^previous( screen| page)?$|^go to (the )?previous/.test(t)) return () => { app.back(); return reply("Going back."); };
    if (/^(go )?forward\b|^next screen$/.test(t)) return () => { app.forward(); return reply("Going forward."); };
    if (/^(close|close (this|it|that|the (popup|window|dialog))|dismiss( this| it)?|discard( it| this)?|exit)$/.test(t)) return () => { if (app.modalOpen()) { app.closeModal(); return reply("Closed."); } return reply("Nothing's open."); };
    const sc = t.match(/^scroll (up|down|to the top|to the bottom|top|bottom)$|^(page (up|down))$/);
    if (sc) { const d = /up/.test(t) ? "up" : /top/.test(t) ? "top" : /bottom/.test(t) ? "bottom" : "down"; return () => { app.scroll(d); listen(); }; }
    if (/^(mute|turn off) (the )?(sounds?|sound effects)$/.test(t)) return () => { app.SFX.setEnabled(false); app.renderSfx(); return reply("Sound effects muted."); };
    if (/^(unmute|turn on) (the )?(sounds?|sound effects)$/.test(t)) return () => { app.SFX.setEnabled(true); app.renderSfx(); return reply("Sound effects on."); };
    if (/^(refresh|reload|update)( (the )?(data|telemetry|dashboard|everything))?$/.test(t)) return async () => { setPhase("thinking"); await app.refresh(); return reply("Refreshed."); };
    if (/^(save it|save (the )?draft|save to (my )?drafts)$/.test(t)) return () => { const ok = app.saveDraft(); return reply(ok ? "Saved to your Outlook drafts. Nothing has been sent." : "There's no draft open."); };
    const form = app.skillForm?.();
    if (form && D_RUN.test(t)) return () => runOpenSkill();
    if (form && /^(dictate|start dictating|take dictation|fill it in)$/.test(t)) return () => dictateInto(form, (firstEmpty(form) || form.fields[0]).key);
    if (form && /^(continue in chat|send (it|this|that) to chat|work on (it|this) in chat)$/.test(t)) return () => { if (!app.skillToChat()) return reply("Run the skill first, then I can take it to chat."); return reply("Taking it to chat."); };
    if (/\b(delete|remove)\b.*\broutine\b/.test(t)) return () => reply("For safety, removing a routine needs a click. Use the bin icon on the routine card.");
    const nav = t.match(/^(open|show( me)?|go to|take me to|switch to|navigate to|bring up|display)( the| my)? (.+)$/);
    if (nav) { const hit = VIEW_WORDS.find(([rx]) => rx.test(nav[4])); if (hit && !/\b(email|mail) (from|about)\b/.test(nav[4]) && nav[4].split(" ").length <= 4) return () => { app.go(hit[1]); return reply(`Opening ${VIEW_NAME[hit[1]]}.`); }; }
    if (/^(triage|sort|scan) (my |the )?(inbox|e-?mails?|mail)$/.test(t)) return () => doTriage();
    return null;
  }

  /* ---------------- skill forms: dictation + run ----------------
   * Chrome's recogniser ends a turn at the first pause, so long content (meeting notes, a CSV read aloud) arrives
   * in several utterances. While dictating, each utterance is APPENDED to the highlighted field locally - no AI
   * call, nothing lost between pauses. Whole-utterance control phrases steer it; anything else is content.
   */
  const D_RUN = /^(run( it| this| that| the skill| skill| it now)?|generate( it)?|submit( it)?|go ahead and run( it)?|(ok(ay)? |done |that'?s it )?run it)$/;
  const D_NEXT = /^(next|next field|next one|move on)$/;
  const D_PREV = /^(previous|previous field|back a field|last field)$/;
  const D_UNDO = /^(scratch that|undo( that)?|delete that|remove that|take that out)$/;
  const D_CLEAR = /^(clear( it| that| this| the field| this field| everything)?|start over)$/;
  const D_READ = /^(read (it|that|this|the field) back|read back|what have i (got|said)|what('s| is) in (it|there|the field))$/;
  const D_DONE = /^(stop dictating|done|i'?m done|finished|that'?s it|end dictation)$/;
  const D_JUMP = /^(?:go to|switch to|move to|fill in|fill)(?: the)? (.+?)(?: field| box)?$/;
  const D_CLOSE = /^(close|close (this|it|the (popup|window|dialog|form))|cancel|exit|discard( it| this)?)$/;

  const fieldOf = (form, key) => form.fields.find((f) => f.key === key);
  const firstEmpty = (form, after) => {
    const i = after ? form.fields.findIndex((f) => f.key === after) : -1;
    return form.fields.slice(i + 1).find((f) => !f.value.trim()) || null;
  };
  const fieldName = (f) => f.label.replace(/\s*\(.*?\)\s*/g, " ").trim();
  const askFor = (f) => { const n = fieldName(f); return /\?$/.test(n) ? n : `${n}?`; };

  /** Spoken recap of a skill result: first real sentence(s), skipping markdown headings/tables, plus table size. */
  function skillSummary(text) {
    const lines = String(text || "").split("\n").map((l) => l.trim()).filter(Boolean);
    const prose = lines.find((l) => !/^(#{1,6}\s|\||[-*_]{3,}$|\*\*[^*]+\*\*:?$|\d+[.)]\s*\*{0,2}[A-Z][\w &/-]{0,40}\*{0,2}:?$)/.test(l)) || "";
    const sentences = clean(prose).match(/[^.!?]+[.!?]+/g) || [clean(prose)];
    const lead = sentences.slice(0, 2).map((x) => x.trim()).join(" ").slice(0, 320);
    const tableRows = lines.filter((l) => /^\|.*\|$/.test(l) && !/^\|?\s*:?-+/.test(l)).length;
    const rows = Math.max(0, tableRows - lines.filter((l) => /^\|?\s*:?-{3,}/.test(l)).length);
    return `${lead ? lead + " " : ""}${rows ? `There's a table with ${rows} ${rows === 1 ? "row" : "rows"} on screen.` : "The full result is on screen."}`;
  }

  function endDictation() { if (V.dict) { V.dict = null; A()?.focusSkillField?.(null); } setHint(); }

  /** Point dictation at a field and tell the associate what to say. */
  function dictateInto(form, key, lead = "") {
    const f = fieldOf(form, key) || form.fields[0];
    V.dict = { skillId: form.id, key: f.key, history: V.dict?.skillId === form.id ? V.dict.history : [] };
    A().focusSkillField(f.key);
    setHint(`Dictating into "${fieldName(f)}": say "next", "scratch that", "read it back" or "run it"`);
    const howTo = V.dictHelpGiven ? "" : ` Go ahead and dictate. Say "next" for the next field, or "run it" when you're done.`;
    V.dictHelpGiven = true;
    return reply(`${lead ? lead + " " : ""}${askFor(f)}${howTo}`);
  }

  async function runOpenSkill() {
    const form = A().skillForm();
    if (!form) { endDictation(); return reply("There's no skill open."); }
    if (form.running) return reply("It's already running.");
    if (!form.fields.some((f) => f.value.trim())) return dictateInto(form, form.fields[0].key, "The form is empty.");
    endDictation();
    setPhase("thinking"); showJarvis(`Running ${form.name}...`);
    await say(`Running ${form.name}.`, { barge: false }); setPhase("thinking");
    const r = await A().runSkill();
    if (!V.active) return;
    if (!r.ok) return reply(`That didn't work: ${r.message}.`);
    return reply(`${form.name} is done. ${skillSummary(r.text)} Say "continue in chat" to work on it, or "close" when you're finished.`);
  }

  /** Handle one utterance while dictating. Returns a runner, or null to let normal handling take it. */
  function dictation(t, raw) {
    const app = A(), form = app.skillForm();
    if (!form || form.id !== V.dict.skillId) { endDictation(); return null; }   // form closed/changed under us
    const cur = fieldOf(form, V.dict.key) || form.fields[0];
    if (D_RUN.test(t)) return () => runOpenSkill();
    // "done" / "that's it" while dictating = finished THIS FIELD, not the conversation: checked before goodbyes
    if (D_DONE.test(t)) return () => { endDictation(); return reply(`Got it. Say "run it" when you're ready, or tell me what to change.`); };
    if (BYE_RE.test(t)) { endDictation(); return null; }                         // end conversation: normal path
    if (D_CLOSE.test(t)) return () => { endDictation(); app.closeModal(); return reply("Closed."); };
    if (D_NEXT.test(t) || D_PREV.test(t)) {
      const i = form.fields.findIndex((f) => f.key === cur.key) + (D_NEXT.test(t) ? 1 : -1);
      if (i >= form.fields.length) return () => reply(`That's the last field. Say "run it" when you're ready.`);
      if (i < 0) return () => reply("That's the first field.");
      return () => dictateInto(form, form.fields[i].key);
    }
    if (D_UNDO.test(t)) return () => {
      const last = V.dict.history.pop();
      if (!last) return reply("There's nothing to take out.");
      app.setSkillField(last.key, last.prev); app.SFX.click(); return reply("Removed.");
    };
    if (D_CLEAR.test(t)) return () => { V.dict.history.push({ key: cur.key, prev: cur.value }); app.setSkillField(cur.key, ""); return reply(`Cleared ${fieldName(cur)}.`); };
    if (D_READ.test(t)) return () => reply(cur.value.trim() ? `${fieldName(cur)} says: ${cur.value}` : `${fieldName(cur)} is empty.`);
    const jump = t.match(D_JUMP);
    if (jump && jump[1].split(" ").length <= 4) {   // short phrases only, so dictated sentences aren't mistaken for jumps
      const want = jump[1];
      const hit = form.fields.find((f) => fieldName(f).toLowerCase().includes(want) || want.includes(f.key.toLowerCase())
        || want.split(" ").some((w) => w.length > 3 && fieldName(f).toLowerCase().includes(w)));
      if (hit) return () => dictateInto(form, hit.key);
    }
    // everything else is content: type it into the highlighted field, exactly as heard
    const text = raw.replace(/^\s*(hey |ok |okay )?jarvis[,.!]?\s*/i, "").trim();
    if (!text) return () => listen();
    return () => {
      V.dict.history.push({ key: cur.key, prev: cur.value });
      app.fillSkill(form.id, { [cur.key]: text }, true);
      app.SFX.click(); showJarvis(`Added to ${fieldName(cur)}.`);
      listen();                                         // stay quiet between chunks so dictation flows
    };
  }

  /* ---------------- command execution ---------------- */
  async function doTriage() {
    setPhase("thinking"); showJarvis("Scanning your inbox...");
    const r = await A().triage();
    if (!r) return reply("I couldn't scan your inbox just now.");
    const u = r.urgent.length, a = r.actionable.length, f = r.fyi.length;
    let s = `Done. ${u} urgent, ${a} need action, and ${f} for your information.`;
    if (u) s += ` The most urgent is "${r.urgent[0].subject}".`;
    else if (a) s += ` Top of the action list: "${r.actionable[0].subject}".`;
    return reply(s);
  }
  function summarise(mdText, file) {
    const lines = String(mdText || "").split("\n");
    const rows = lines.filter((l) => /^\s*\|.*\|\s*$/.test(l) && !/^\s*\|?\s*:?-+/.test(l)).length;
    const tables = lines.filter((l, i) => /^\s*\|?\s*:?-+:?\s*\|/.test(l) && i > 0).length;
    const items = Math.max(0, rows - tables);
    const lead = lines.find((l) => l.trim() && !/^\s*\|/.test(l) && !/^sources:/i.test(l.trim())) || "";
    let s = clean(lead).replace(/\.$/, "") + ". ";
    if (items) s += `I found ${items} ${items === 1 ? "item" : "items"}; the table is on screen. `;
    if (file?.ok) s += "I've also saved it to OneDrive as an Excel file. ";
    else if (file && !file.ok) s += `The Excel file wasn't saved: ${file.error || "OneDrive refused it"}. `;
    return s.trim();
  }
  const EXEC = {
    navigate: async (c) => { A().go(c.args.view); return reply(c.say || `Opening ${VIEW_NAME[c.args.view]}.`); },
    triage_inbox: () => doTriage(),
    read_briefing: async () => { setPhase("thinking"); showJarvis("Preparing your briefing..."); const t = await A().briefing(); return reply(t || "I couldn't prepare your briefing just now."); },
    refresh: async () => { setPhase("thinking"); await A().refresh(); return reply("Refreshed."); },
    mark_read: async (c) => { setPhase("thinking"); const ok = await A().markRead(c.args.email_id); return reply(ok ? "Done. Marked as read in Outlook." : "I couldn't mark that one as read."); },
    draft_reply: async (c) => { A().go("triage"); A().draftReply(c.args.email_id, c.args.intent || ""); return reply(`${c.say ? c.say + " " : ""}I'm writing a draft now. Say "save it" to put it in your Outlook drafts, or "close" to discard it.`); },
    run_routine: async (c) => {
      setPhase("thinking"); showJarvis("Working on it. This usually takes about half a minute.");
      await say("Working on it. This usually takes about half a minute.", { barge: false }); setPhase("thinking");
      const r = await A().runRoutine(c.args.routine_id, c.args.excel);
      return reply(r.ok ? summarise(r.result, r.file) : `That didn't work: ${r.message}`);
    },
    save_excel: async () => { setPhase("thinking"); const r = await A().saveExcel(); return reply(r.ok ? `Saved to OneDrive as ${r.file.name.replace(/\.xlsx$/, "")}.` : `I couldn't save it: ${r.message}`); },
    add_task: async (c) => { await A().addTask(c.args.title, c.args.priority); return reply(`Added to your task board: ${c.args.title}.`); },
    complete_task: async (c) => { await A().completeTask(c.args.task_id); return reply("Marked as done."); },
    open_skill: async (c) => {
      const n = A().openSkill(c.args.skill_id); const form = n && A().skillForm();
      if (!form) return reply("I couldn't open that skill.");
      return dictateInto(form, (firstEmpty(form) || form.fields[0]).key, `${n} is open.`);
    },
    fill_skill: async (c) => {
      const form = A().fillSkill(c.args.skill_id, c.args.inputs, c.args.append);
      if (!form) return reply("I couldn't open that skill.");
      const keys = Object.keys(c.args.inputs || {}), lastKey = keys[keys.length - 1] || form.fields[0].key;
      const next = firstEmpty(form, lastKey) || firstEmpty(form);
      if (next) return dictateInto(form, next.key, "Added.");
      V.dict = { skillId: form.id, key: lastKey, history: [] }; A().focusSkillField(lastKey);   // keep appending there
      setHint(`Dictating into "${fieldName(fieldOf(form, lastKey))}": say "scratch that", "read it back" or "run it"`);
      return reply(`${form.name} is filled in. Keep talking to add more, or say "run it" when you're ready.`);
    },
    run_skill: async (c) => {
      if (Object.keys(c.args.inputs || {}).length && !A().fillSkill(c.args.skill_id, c.args.inputs, false)) return reply("I couldn't open that skill.");
      if (!Object.keys(c.args.inputs || {}).length && A().skillForm()?.id !== c.args.skill_id) A().openSkill(c.args.skill_id);
      return runOpenSkill();
    },
    chat: async (c) => {
      setPhase("thinking"); showJarvis(""); showLinks([]);
      const out = await A().chat(c.args.message);
      if (!out) return reply("I'm still working on your last request.");
      showLinks(out.links);
      if (out.card) {
        V.pending = { label: "the proposed action", run: async () => { setPhase("thinking"); const r = await out.card.approve(); return reply(r.ok ? r.message : `That didn't work: ${r.message}`); }, cancel: () => out.card.dismiss() };
        // messages: the server's confirmation names the person AND reads the text, so "yes" never sends something unheard
        if (out.say) return reply(out.say);
        const t = /\?\s*$/.test(clean(out.text)) ? out.text : out.text + " Shall I go ahead?";
        return reply(t);
      }
      return reply(out.say || out.text || "Done.");
    },
    clarify: (c) => reply(c.say || "Sorry, could you say that another way?"),
    end_conversation: (c) => sleep(c.say),
  };

  async function dispatch(cmd) {
    const fn = EXEC[cmd.intent] || EXEC.clarify;
    if (cmd.confirm) {
      V.pending = { run: () => fn(cmd), cancel: () => {} };
      const ask = (cmd.say || "I'm about to make a change.").replace(/\.\s*$/, "");
      return reply(/\?$/.test(ask) ? ask : `${ask}. Shall I go ahead?`);
    }
    return fn(cmd);
  }

  async function handle(raw) {
    const t = raw.toLowerCase().replace(/^(hey |ok |okay )?jarvis[,.!]?\s*/, "").replace(/[.!?,]+$/g, "").replace(/\s+/g, " ").trim();
    if (!t) return listen();
    showYou(raw); stopListening();
    try {
      if (V.pending) {
        const p = V.pending; V.pending = null;
        if (BYE_RE.test(t)) { p.cancel(); return await sleep("Cancelled. Nothing was changed. I'll be here if you need me."); }
        if (YES.test(t)) { A().SFX.click(); return await p.run(); }
        if (NO.test(t)) { p.cancel(); return await reply("Cancelled. Nothing was changed."); }
        p.cancel();                                   // anything else = a new request; drop the pending one
      }
      if (V.dict) { const dfn = dictation(t, raw); if (dfn) return await dfn(); }
      const fn = local(t);
      if (fn) return await fn();
      setPhase("thinking");
      const cmd = await fetch("/api/voice/intent", { method: "POST", credentials: "include", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ utterance: raw, screen: A().screen() }) }).then((r) => (r.ok ? r.json() : null)).catch(() => null);
      if (!V.active) return;
      if (!cmd) return await reply("I couldn't reach my reasoning core. Please try again.");
      return await dispatch(cmd);
    } catch (e) {
      console.warn("voice command failed", e);
      if (V.active) return reply("Something went wrong with that one. Please try again.");
    }
  }

  /* ---------------- wiring ---------------- */
  document.addEventListener("keydown", (e) => {
    if (e.altKey && (e.key === "j" || e.key === "J")) { e.preventDefault(); V.active ? stop("Conversation ended.") : start(); }
    else if (e.key === "Escape" && V.active) {
      e.preventDefault();
      if (V.phase === "speaking") { hush(); listen(); }   // interrupt Jarvis and take your turn
      else stop("Conversation ended.");
    }
  });
  // switching tabs/apps no longer ends the conversation; it ends on a goodbye, Esc/Alt+J/X, or 30 s of silence

  window.JarvisVoice = {
    get active() { return V.active; },
    toggle() { if (!V.active) return start(); if (V.phase === "speaking") { hush(); return listen(); } return stop("Conversation ended."); },
    start, stop, pickVoice, recognitionErrorMessage,
    get recognitionBlocked() { return V.srBlocked; },
    set recognitionBlocked(code) { V.srBlocked = code || ""; },
    // exposed for tests
    _local: local, _clean: clean, _summarise: summarise, _YES: YES, _NO: NO, _handle: handle, _state: V, _dictation: dictation, _skillSummary: skillSummary,
  };
})();
