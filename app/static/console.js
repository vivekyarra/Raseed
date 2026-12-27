/* Shared by every desk page: fetch with the CSRF token, busy buttons, small notices. */
window.Raseed = (function () {
  const token = document.querySelector('meta[name="csrf-token"]').content;

  function toast(text, kind) {
    const el = document.createElement("div");
    el.className = "toast " + (kind || "ok");
    el.textContent = text;
    document.querySelector(".toasts").appendChild(el);
    setTimeout(() => el.remove(), 5000);
  }

  async function api(method, url, body) {
    try {
      const res = await fetch(url, {
        method,
        headers: { "Content-Type": "application/json", "X-CSRF-Token": token },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) return data;
      toast(typeof data.detail === "string" ? data.detail : "That did not work. Try again.", "err");
    } catch (e) {
      toast("No connection. Try again.", "err");
    }
    return null;
  }

  /* Run an action from a button. The button shows what is happening and cannot be pressed twice. */
  async function run(btn, busyText, work) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = busyText;
    const out = await work();
    btn.disabled = false;
    btn.textContent = label;
    return out;
  }

  return { api, toast, run };
})();
