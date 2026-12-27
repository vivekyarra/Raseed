/* Customer chat page: one conversation against the same orchestrator as the console. */
(function () {
  const cfg = window.RASEED_CHAT || {};
  const token = cfg.token;
  const lang = cfg.language || "en";
  const thread = document.getElementById("thread");
  const form = document.getElementById("chat-form");
  const input = document.getElementById("chat-text");
  const sendBtn = document.getElementById("chat-send");
  const quick = document.getElementById("quick");

  const QUICK = {
    en: ["Tomorrow morning works", "Yes, correct", "How do I confirm?", "STOP"],
    hinglish: ["kal dopahar", "haan sahi hai", "STOP"],
    hi: ["कल सुबह", "हाँ, सही है", "STOP"],
    ta: ["நாளை காலை", "ஆம், சரி", "STOP"],
  };

  let lastSig = "";
  let busy = false;
  let optedOut = false;

  function toast(text, kind) {
    const box = document.getElementById("toasts");
    if (!box) return;
    const el = document.createElement("div");
    el.className = "toast " + (kind || "err");
    el.textContent = text;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, 4200);
  }

  function fmtTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function bubble(m) {
    const el = document.createElement("div");
    el.className = "bubble " + (m.role === "customer" ? "customer" : (m.role === "operator" ? "operator" : "agent"));
    const text = document.createElement("div");
    text.textContent = m.text;
    el.appendChild(text);
    const t = document.createElement("span");
    t.className = "time";
    t.textContent = (m.role === "operator" ? "Delivery desk · " : (m.role === "customer" ? "You · " : "")) + fmtTime(m.at);
    el.appendChild(t);
    return el;
  }

  function setOptedOut(on) {
    optedOut = !!on;
    if (optedOut) {
      input.disabled = true;
      sendBtn.disabled = true;
      input.placeholder = "You opted out. No more messages will be sent.";
    }
  }

  async function load(scroll) {
    const res = await fetch("/api/chat/" + encodeURIComponent(token), { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    setOptedOut(data.opted_out || data.state === "opted_out");
    const sig = data.messages.map(function (m) { return m.id; }).join(",");
    if (sig === lastSig) return;
    lastSig = sig;
    thread.innerHTML = "";
    if (!data.messages.length) {
      const n = document.createElement("div");
      n.className = "chat-note";
      n.textContent = "No messages yet.";
      thread.appendChild(n);
    }
    data.messages.forEach(function (m) { thread.appendChild(bubble(m)); });
    if (scroll !== false) thread.scrollTop = thread.scrollHeight;
  }

  async function send(text) {
    const value = (text || "").trim();
    if (!value || busy || optedOut) return;
    busy = true;
    input.value = "";
    sendBtn.disabled = true;
    input.disabled = true;
    const typing = document.createElement("div");
    typing.className = "bubble agent";
    typing.textContent = "…";
    thread.appendChild(typing);
    thread.scrollTop = thread.scrollHeight;
    try {
      const res = await fetch("/api/chat/" + encodeURIComponent(token) + "/messages", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: value }),
      });
      const data = await res.json();
      if (!res.ok) toast(data.detail || "Message was not sent.");
    } catch (e) {
      toast("Could not reach the desk. Check your connection and try again.");
    } finally {
      busy = false;
      input.disabled = false;
      sendBtn.disabled = false;
      await load(true);
      if (!optedOut) { input.focus(); }
    }
  }

  function renderQuick() {
    quick.innerHTML = "";
    (QUICK[lang] || QUICK.en).forEach(function (q) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = q;
      b.addEventListener("click", function () { send(q); });
      quick.appendChild(b);
    });
  }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    send(input.value);
  });

  renderQuick();
  load(true).catch(function () {});
  setInterval(function () {
    if (!busy) load(false).catch(function () {});
  }, 4000);
})();
