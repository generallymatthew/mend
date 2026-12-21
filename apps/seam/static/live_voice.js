// Live voice for the manager app: tap the stage mic to talk with Thimble out
// loud, tap again to end. Talks to /ws/live (see live_voice.py): the mic
// streams continuously as 16 kHz PCM, Gemini Live decides when a turn ends
// and when it's being talked over, and Thimble's voice comes back as 24 kHz
// PCM scheduled straight onto an AudioContext.
//
// What's said lands in the same thread as typed messages, and the case
// panels update from the server's "convo" / "update" messages exactly as
// they do after a typed reply. Typing picks up where talking left off.
//
// Loaded after index.html's main script and uses its globals (apiPath,
// activeConvo, pendingTurns, pendingHistory, tabConvos, appendBubble,
// renderBubbleText, applyConvoResult, showPanelsForType, loadConversations,
// setStageState, noteActivity, addHowItWorks, INTRO_TEXT). index.html calls
// liveVoice.enable() only when the server reports live voice is on; until
// then the stage mic stays the hold-to-record memo mic it always was.
const liveVoice = (() => {
  const IN_RATE = 16000;
  const OUT_RATE = 24000;
  const stageMic = document.getElementById("stage-mic-btn");
  const stageLabel = document.querySelector(".stage-mic-label");
  const messagesEl = document.getElementById("messages");

  let ws = null;
  let ctx = null;
  let micStream = null, micSource = null, micNode = null;
  let outGain = null, outAnalyser = null, levelData = null;
  let playHead = 0;
  let sources = [];
  let active = false, connecting = false;
  let startedAt = 0, maxSeconds = 25 * 60;
  let inBubble = null, inText = "";
  let outBubble = null, outText = "";
  // turn number -> {user, reply} bubbles, and redactions that arrived first.
  const turnBubbles = new Map();
  const pendingRedactions = new Map();

  function isActive() { return active || connecting; }
  function playing() { return !!ctx && ctx.currentTime < playHead; }

  // Averages each block of input samples down to 16 kHz (mics usually run at
  // 44.1 or 48 kHz), then converts to Int16.
  function downsample(input, fromRate) {
    const ratio = fromRate / IN_RATE;
    const outLen = Math.floor(input.length / ratio);
    const out = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const s0 = Math.floor(i * ratio), s1 = Math.min(input.length, Math.floor((i + 1) * ratio));
      let sum = 0;
      for (let j = s0; j < s1; j++) sum += input[j];
      const s = Math.max(-1, Math.min(1, sum / Math.max(1, s1 - s0)));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
    }
    return out;
  }

  function playPcm(arrayBuffer) {
    const pcm = new Int16Array(arrayBuffer);
    if (!pcm.length || !ctx) return;
    const buf = ctx.createBuffer(1, pcm.length, OUT_RATE);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) ch[i] = pcm[i] / 0x8000;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(outGain);
    const at = Math.max(ctx.currentTime + 0.05, playHead);
    src.start(at);
    playHead = at + buf.duration;
    sources.push(src);
    src.onended = () => { sources = sources.filter((s) => s !== src); };
  }

  function stopPlayback() {
    sources.forEach((s) => { try { s.stop(); } catch (e) {} });
    sources = [];
    playHead = 0;
  }

  // Thimble's opening line lives in #intro until the first message; copy it
  // into the thread so it stays above what's said, as sendMessage does.
  function openThread() {
    const introEl = document.getElementById("intro");
    const introBubble = document.getElementById("intro-msg-bubble");
    if (introEl.offsetParent !== null && !messagesEl.children.length &&
        introBubble && !introBubble.classList.contains("pending")) {
      addHowItWorks(appendBubble(messagesEl, "assistant", INTRO_TEXT));
    }
    introEl.style.display = "none";
    messagesEl.style.display = "flex";
  }

  function setBubble(bubble, text) {
    renderBubbleText(bubble, text);
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function applyRedaction(turn) {
    const r = pendingRedactions.get(turn), b = turnBubbles.get(turn);
    if (!r || !b) return;
    pendingRedactions.delete(turn);
    if (r.user && b.user) setBubble(b.user, r.user);
    if (r.reply && b.reply) setBubble(b.reply, r.reply);
  }

  function onTurn(m) {
    if (m.user || m.reply) turnBubbles.set(m.turn, { user: m.user ? inBubble : null, reply: m.reply ? outBubble : null });
    if (inBubble) inBubble.classList.remove("live-partial");
    if (m.interrupted && outBubble && outText.trim()) setBubble(outBubble, outText.trim() + " [cut off]");
    inBubble = null; inText = "";
    outBubble = null; outText = "";
    // Not in a case yet: keep the browser's own record of the general-mode
    // exchange current, so typing after talking classifies with all of it.
    if (!activeConvo) {
      if (!pendingTurns) pendingTurns = [];
      if (!pendingHistory) pendingHistory = [];
      if (m.user) { pendingTurns.push(m.user); pendingHistory.push({ role: "user", content: m.user }); }
      if (m.reply) pendingHistory.push({ role: "assistant", content: m.reply });
    }
    applyRedaction(m.turn);
  }

  function onConvo(m) {
    activeConvo = { id: m.id, type: m.kind };
    tabConvos.set(m.id, m.kind);
    pendingTurns = null;
    pendingHistory = null;
    showPanelsForType(m.kind);
    document.getElementById("thread-title").textContent = (m.case && m.case.title) || "New conversation";
    document.getElementById("thread-header").style.display = "flex";
    if (m.case) applyConvoResult(m.kind, m);
    loadConversations();
  }

  function onUpdate(m) {
    if (m.case && activeConvo && activeConvo.id === m.case.id) applyConvoResult(m.kind, m);
    if (m.user_redacted || m.reply_redacted) {
      pendingRedactions.set(m.turn, { user: m.user_redacted, reply: m.reply_redacted });
      applyRedaction(m.turn);
    }
  }

  function onMessage(ev) {
    if (typeof ev.data !== "string") { playPcm(ev.data); return; }
    let m;
    try { m = JSON.parse(ev.data); } catch (e) { return; }
    if (typeof noteActivity === "function") noteActivity();
    if (m.type === "ready") {
      startedAt = Date.now();
      maxSeconds = m.max_seconds || maxSeconds;
      playMicBeep(880, 90); // same "go ahead" beep as the memo mic
    } else if (m.type === "transcript_in") {
      if (!inBubble) { inBubble = appendBubble(messagesEl, "user", ""); inBubble.classList.add("live-partial"); }
      inText += m.text;
      setBubble(inBubble, inText.trim());
    } else if (m.type === "transcript_out") {
      if (inBubble) inBubble.classList.remove("live-partial");
      if (!outBubble) outBubble = appendBubble(messagesEl, "assistant", "");
      outText += m.text;
      setBubble(outBubble, outText.trim());
    } else if (m.type === "interrupted") {
      stopPlayback(); // talked over: stop speaking at once
    } else if (m.type === "turn") {
      onTurn(m);
    } else if (m.type === "convo") {
      onConvo(m);
    } else if (m.type === "update") {
      onUpdate(m);
    } else if (m.type === "error") {
      if (m.limit) { location.href = apiPath("/gate") + "?limit=1"; return; }
      flashLabel(m.message || "Voice connection problem.");
    }
  }

  function flashLabel(text) {
    if (!stageLabel) return;
    stageLabel.textContent = text;
    stageLabel.classList.remove("live");
    stageLabel.hidden = false;
    setTimeout(() => { if (!active) stageLabel.hidden = true; }, 5000);
  }

  function renderUi() {
    // newConversation() and friends call stop() even when live voice is off,
    // where the stage mic is still the memo mic and must keep its own label.
    if (!document.body.classList.contains("live-available")) return;
    const on = active || connecting;
    document.body.classList.toggle("live-on", on);
    stageMic.classList.toggle("live-on", on);
    stageMic.title = on ? "Tap to end" : "Tap to talk with Thimble";
    stageMic.setAttribute("aria-label", stageMic.title);
    stageMic.setAttribute("aria-pressed", on ? "true" : "false");
  }

  async function start() {
    if (isActive()) return;
    if (typeof doorsOpen === "function" && !doorsOpen()) return;
    connecting = true;
    renderUi();
    try {
      ctx = new (window.AudioContext || window.webkitAudioContext)();
      await ctx.resume();
      outGain = ctx.createGain();
      outAnalyser = ctx.createAnalyser();
      outAnalyser.fftSize = 1024;
      levelData = new Uint8Array(outAnalyser.fftSize);
      outGain.connect(outAnalyser);
      outAnalyser.connect(ctx.destination);

      micStream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      micSource = ctx.createMediaStreamSource(micStream);
      micNode = ctx.createScriptProcessor(4096, 1, 1);
      micNode.onaudioprocess = (e) => {
        if (!ws || ws.readyState !== WebSocket.OPEN || !startedAt) return;
        ws.send(downsample(e.inputBuffer.getChannelData(0), ctx.sampleRate).buffer);
      };
      micSource.connect(micNode);
      micNode.connect(ctx.destination); // outputs silence; needed for onaudioprocess to fire

      openThread();
      const proto = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${location.host}${apiPath("/ws/live")}`);
      ws.binaryType = "arraybuffer";
      ws.onopen = () => ws.send(JSON.stringify({
        type: "start",
        convo_id: activeConvo ? activeConvo.id : null,
        convo_type: activeConvo ? activeConvo.type : null,
        history: activeConvo ? [] : (pendingHistory || []),
      }));
      ws.onmessage = onMessage;
      ws.onclose = (ev) => {
        if (ev.reason) flashLabel(ev.reason);
        stop(false);
      };
      active = true;
    } catch (e) {
      flashLabel(e && e.name === "NotAllowedError"
        ? "Mic access was blocked. Allow it in your browser to talk with Thimble."
        : "Couldn't start the mic. Try again, or type instead.");
      stop(false);
    } finally {
      connecting = false;
      renderUi();
    }
  }

  function stop(sendEnd = true) {
    if (ws) {
      try { if (sendEnd && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "end" })); } catch (e) {}
      try { ws.close(); } catch (e) {}
      ws = null;
    }
    if (micNode) { micNode.onaudioprocess = null; try { micNode.disconnect(); } catch (e) {} micNode = null; }
    if (micSource) { try { micSource.disconnect(); } catch (e) {} micSource = null; }
    if (micStream) { micStream.getTracks().forEach((t) => t.stop()); micStream = null; }
    stopPlayback();
    if (ctx) { try { ctx.close(); } catch (e) {} ctx = null; }
    if (inBubble) inBubble.classList.remove("live-partial");
    inBubble = null; inText = ""; outBubble = null; outText = "";
    window.liveVoiceLevel = null;
    startedAt = 0;
    const wasActive = active;
    active = false;
    renderUi();
    if (wasActive) {
      setStageState("listening");
      if (stageLabel && stageLabel.classList.contains("live")) stageLabel.hidden = true;
    }
  }

  function toggle() { if (isActive()) stop(); else start(); }

  // While live: the avatar talks while Thimble's audio is actually playing
  // (mouth driven by its real loudness via window.liveVoiceLevel), listens
  // otherwise; the label under the mic counts down the time left.
  function tick() {
    requestAnimationFrame(tick);
    if (!active) return;
    if (playing() && outAnalyser) {
      outAnalyser.getByteTimeDomainData(levelData);
      let sum = 0;
      for (let i = 0; i < levelData.length; i++) { const v = (levelData[i] - 128) / 128; sum += v * v; }
      window.liveVoiceLevel = Math.min(1, Math.sqrt(sum / levelData.length) * 4);
      if (stageState !== "talking") setStageState("talking");
    } else {
      window.liveVoiceLevel = null;
      if (stageState !== "listening") setStageState("listening");
    }
    if (stageLabel && startedAt) {
      const left = Math.max(0, maxSeconds - (Date.now() - startedAt) / 1000);
      const mins = Math.floor(left / 60), secs = String(Math.floor(left % 60)).padStart(2, "0");
      stageLabel.textContent = `Live · ${mins}:${secs} left · tap to end`;
      stageLabel.classList.add("live");
      stageLabel.hidden = false;
    }
  }

  function enable() {
    document.body.classList.add("live-available");
    stageMic.addEventListener("click", (e) => { e.preventDefault(); toggle(); });
    document.getElementById("live-bar-stop").addEventListener("click", () => {
      stop();
      document.getElementById("composer").focus();
    });
    renderUi();
    tick();
  }

  window.addEventListener("pagehide", () => stop());

  return { enable, start, stop, toggle, isActive };
})();
