/* Shared console helpers: CSRF-aware JSON fetch, toasts, small DOM helpers. */
(function () {
  const meta = document.querySelector('meta[name="csrf-token"]');
  const CSRF = meta ? meta.getAttribute("content") || "" : "";

  function toast(text, kind) {
    const box = document.getElementById("toasts");
    if (!box) { return; }
    const el = document.createElement("div");
    el.className = "toast " + (kind === "ok" ? "ok" : kind === "info" ? "" : "err");
    el.textContent = text;
    box.appendChild(el);
    setTimeout(function () { el.remove(); }, 5200);
  }

  async function api(method, url, body) {
    const opts = { method: method, headers: { "Accept": "application/json" }, credentials: "same-origin" };
    if (method !== "GET" && method !== "HEAD") {
      opts.headers["X-CSRF-Token"] = CSRF;
    }
    if (body !== undefined && body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    let res;
    try {
      res = await fetch(url, opts);
    } catch (e) {
      return { ok: false, status: 0, data: { detail: "Could not reach the server. Check your connection and try again." } };
    }
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (!res.ok) {
      const detail = data && data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : ("Request failed (" + res.status + ")");
      return { ok: false, status: res.status, data: data, detail: detail };
    }
    return { ok: true, status: res.status, data: data };
  }

  function qs(sel, root) { return (root || document).querySelector(sel); }
  function qsa(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function setBusy(btn, busy, busyText) {
    if (!btn) { return; }
    if (busy) {
      btn.dataset.label = btn.innerHTML;
      btn.disabled = true;
      btn.textContent = busyText || "Working…";
    } else {
      btn.disabled = false;
      if (btn.dataset.label) { btn.innerHTML = btn.dataset.label; }
    }
  }

  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { toast("Copied", "ok"); }).catch(function () { toast("Could not copy"); });
    }
    toast("Clipboard is not available");
    return Promise.resolve();
  }

  function fmtIst(iso) {
    if (!iso) { return "—"; }
    const d = new Date(iso);
    if (isNaN(d.getTime())) { return String(iso); }
    try {
      return d.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true });
    } catch (e) { return d.toLocaleString(); }
  }

  window.Raseed = { api: api, toast: toast, qs: qs, qsa: qsa, setBusy: setBusy, copyText: copyText, fmtIst: fmtIst, csrf: CSRF };
})();
