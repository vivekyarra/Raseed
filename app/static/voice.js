/* Browser voice call page.
   Speaks the agent's replies in the customer's language and listens with the
   browser's speech recognition when available. Text input is always a fallback.
   The conversation is the same orchestrator the chat page and evaluator use. */
(function () {
  const cfg = window.RASEED_VOICE || {};
  const token = cfg.token;
  const lang = cfg.language || "en";
  const LANG_TAG = { en: "en-IN", hinglish: "hi-IN", hi: "hi-IN", ta: "ta-IN" };
  const SPEECH_TAG = LANG_TAG[lang] || "en-IN";

  const orb = document.getElementById("orb");
  const statusEl = document.getElementById("voice-status");
  const startBtn = document.getElementById("start-call");
  const endBtn = document.getElementById("end-call");
  const transcript = document.getElementById("voice-transcript");
  const form = document.getElementById("voice-form");
  const textInput = document.getElementById("voice-text");

  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  const synth = window.speechSynthesis || null;

  let active = false;
  let busy = false;
  let recog = null;
  let spokenIds = null;
  let lastIds = "";
  let optedOut = false;

  if (!Recognition) {
    document.getElementById("voice-support").textContent =
      "This browser has no speech recognition, so use the text box below (or open this page in Chrome/Edge for voice). Speech synthesis and the same agent still work.";
  }
  if (!synth) {
    document.getElementById("voice-support").textContent += " Speech output is not available in this browser.";
  }

  function setStatus(text) { statusEl.textContent = text; }
  function setOrb(cls) { orb.className = "voice-orb" + (cls ? " " + cls : ""); }

  function pickVoice() {
    if (!synth) return null;
    const voices = synth.getVoices() || [];
    const want = SPEECH_TAG.toLowerCase();
    const base = want.split("-")[0];
    return voices.find(function (v) { return (v.lang || "").toLowerCase() === want; }) ||
      voices.find(function (v) { return (v.lang || "").toLowerCase().indexOf(base) === 0; }) || null;
  }

  function speak(text, done) {
    if (!synth || !text) { if (done) done(); return; }
    try {
      synth.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = SPEECH_TAG;
      u.rate = 0.96;
      const v = pickVoice();
      if (v) u.voice = v;
      setOrb("speaking");
      u.onend = function () { setOrb(active ? "listening" : ""); if (done) done(); };
      u.onerror = function () { setOrb(active ? "listening" : ""); if (done) done(); };
      synth.speak(u);
    } catch (e) { if (done) done(); }
  }

  function addBubble(m) {
    const el = document.createElement("div");
    el.className = "bubble " + (m.role === "customer" ? "customer" : (m.role === "operator" ? "operator" : "agent"));
    const t = document.createElement("div");
    t.textContent = m.text;
    el.appendChild(t);
    transcript.appendChild(el);
    transcript.scrollTop = transcript.scrollHeight;
  }

  async function fetchHistory() {
    const res = await fetch("/api/chat/" + encodeURIComponent(token), { cache: "no-store" });
    if (!res.ok) throw new Error("chat unavailable");
    return res.json();
  }

  function renderAll(data) {
    transcript.innerHTML = "";
    data.messages.forEach(addBubble);
    optedOut = !!(data.opted_out || data.state === "opted_out");
    if (optedOut) {
      setStatus("You opted out. No more messages will be sent.");
      startBtn.disabled = true;
      textInput.disabled = true;
      form.querySelector("button").disabled = true;
    }
  }

  async function send(text) {
    const value = (text || "").trim();
    if (!value || busy || optedOut) return;
    busy = true;
    setStatus("Sending…");
    try {
      const res = await fetch("/api/chat/" + encodeURIComponent(token) + "/messages", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: value }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Message was not sent");
      const full = await fetchHistory();
      renderAll(full);
      const fresh = (data.messages || []).map(function (m) { return m.text; }).join(" ");
      if (fresh && active) {
        setStatus("Agent is speaking…");
        speak(fresh, function () { if (active && !optedOut) startListening(); });
      } else if (optedOut) {
        if (!synth || !fresh) setStatus("You opted out. No more messages will be sent.");
      }
      return full;
    } catch (e) {
      setStatus(e.message || "Something went wrong.");
    } finally {
      busy = false;
    }
  }

  function startListening() {
    if (!active || !Recognition || optedOut || busy) return;
    if (recog) { try { recog.abort(); } catch (e) {} }
    recog = new Recognition();
    recog.lang = SPEECH_TAG;
    recog.interimResults = false;
    recog.maxAlternatives = 1;
    recog.continuous = false;
    setOrb("listening");
    setStatus("Listening… speak after the tone.");
    recog.onresult = function (ev) {
      const said = ev.results && ev.results[0] && ev.results[0][0] ? ev.results[0][0].transcript : "";
      if (said) send(said);
    };
    recog.onerror = function (ev) {
      if (ev.error === "no-speech") { setStatus("I did not hear anything. Tap the orb to speak, or type below."); }
      else if (ev.error === "not-allowed" || ev.error === "service-not-allowed") {
        setStatus("Microphone permission was blocked. Type below instead.");
        active = false; setOrb(""); endBtn.disabled = true; startBtn.disabled = false;
      } else { setStatus("Could not listen (" + ev.error + "). Tap the orb to try again, or type below."); }
      setOrb(active ? "" : "");
    };
    recog.onend = function () { if (active && !busy) setOrb(""); };
    try { recog.start(); } catch (e) { setStatus("Tap the orb to speak, or type below."); }
  }

  async function startCall() {
    let data;
    try { data = await fetchHistory(); } catch (e) { setStatus("Could not load the conversation."); return; }
    renderAll(data);
    if (optedOut) return;
    active = true;
    startBtn.disabled = true;
    endBtn.disabled = false;
    spokenIds = data.messages.filter(function (m) { return m.role === "agent" || m.role === "operator"; }).map(function (m) { return m.id; });
    const agentMsgs = data.messages.filter(function (m) { return m.role === "agent" || m.role === "operator"; });
    const opening = agentMsgs.length ? agentMsgs[agentMsgs.length - 1].text : "Hello, this is the delivery desk.";
    setStatus("Agent is speaking…");
    speak(opening, function () { if (active && !optedOut) startListening(); });
  }

  function endCall() {
    active = false;
    if (recog) { try { recog.abort(); } catch (e) {} }
    if (synth) { try { synth.cancel(); } catch (e) {} }
    setOrb("");
    endBtn.disabled = true;
    startBtn.disabled = optedOut;
    setStatus("Call ended. You can start it again or type below.");
  }

  orb.addEventListener("click", function () {
    if (!active) { startCall(); return; }
    if (synth && synth.speaking) return;
    startListening();
  });
  startBtn.addEventListener("click", startCall);
  endBtn.addEventListener("click", endCall);
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    const value = textInput.value;
    textInput.value = "";
    send(value);
  });

  // Keep the transcript in sync with reminders or operator replies while the page is open.
  async function poll() {
    if (busy || active) return;
    try {
      const data = await fetchHistory();
      const sig = data.messages.map(function (m) { return m.id; }).join(",");
      if (sig !== lastIds) { lastIds = sig; transcript.innerHTML = ""; data.messages.forEach(addBubble); }
    } catch (e) {}
  }
  fetchHistory().then(function (data) {
    renderAll(data);
    lastIds = data.messages.map(function (m) { return m.id; }).join(",");
    if (!data.messages.length) setStatus("Press “Start call” and the desk will speak first.");
  }).catch(function () {});
  setInterval(poll, 5000);
})();
