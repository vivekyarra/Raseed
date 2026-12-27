/* The desk: take over, reply, correct a booking, and keep the page live. */
(function () {
  const R = window.Raseed, panes = document.querySelector(".panes"), id = panes.dataset.case;
  const url = "/api/ops/cases/" + id, dialog = document.getElementById("fix"), $ = (s) => document.querySelector(s);
  const reload = () => location.reload();

  function toEnd() { const t = $("#thread"); if (t) t.scrollTop = t.scrollHeight; }
  toEnd();

  document.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-do]");
    if (!btn) return;
    const what = btn.dataset.do;
    if (what === "takeover" && await R.run(btn, "Taking over…", () => R.api("POST", url + "/takeover"))) reload();
    if (what === "handback" && await R.run(btn, "Handing back…", () => R.api("POST", url + "/handback"))) reload();
    if (what === "refresh" && await R.run(btn, "Checking…", () => R.api("POST", url + "/refresh"))) reload();
    if (what === "recover" && await R.run(btn, "Checking…", () => R.api("POST", "/api/ops/recover", { case_id: id }))) reload();
    if (what === "poll") {
      const out = await R.run(btn, "Checking…", () => R.api("POST", "/api/ops/poll"));
      if (out) { R.toast(out.poll.created + " new parcels"); setTimeout(reload, 700); }
    }
    if (what === "fix") dialog.showModal();
    if (what === "close") dialog.close();
    if (what === "show") {
      panes.dataset.show = btn.dataset.pane;
      document.querySelectorAll('[data-do="show"]').forEach((b) => b.classList.toggle("on", b.dataset.pane === btn.dataset.pane));
    }
  });

  document.addEventListener("submit", async (ev) => {
    if (ev.target.id === "reply") {
      ev.preventDefault();
      const text = ev.target.text.value.trim();
      if (text && await R.run(ev.target.querySelector("button"), "Sending…", () => R.api("POST", url + "/messages", { text }))) reload();
    }
    if (ev.target.id === "fix-form") {
      ev.preventDefault();
      const f = ev.target, body = Object.fromEntries(new FormData(f));
      const out = await R.run(f.querySelector(".primary"), "Sending…", () => R.api("POST", url + "/correct", body));
      if (out) { dialog.close(); R.toast(out.message, out.ok ? "ok" : "err"); setTimeout(reload, 1200); }
    }
  });

  const action = document.getElementById("fix-action");
  if (action) {
    const show = () => dialog.querySelectorAll("[data-for]").forEach((el) => {
      const on = el.dataset.for === action.value;
      el.classList.toggle("hidden", !on);
      el.querySelectorAll("input, select").forEach((i) => { i.disabled = !on; });
    });
    action.addEventListener("change", show);
    show();
  }

  /* Live: fetch this page again and swap only the parts that changed. */
  setInterval(async () => {
    const typing = $("#reply") && $("#reply").text.value;
    if (document.hidden || typing || (dialog && dialog.open)) return;
    try {
      const res = await fetch(location.href);
      if (!res.ok || res.redirected) return;
      const next = new DOMParser().parseFromString(await res.text(), "text/html");
      document.querySelectorAll("[data-live]").forEach((el) => {
        const fresh = next.getElementById(el.id);
        if (fresh && fresh.innerHTML !== el.innerHTML) { el.innerHTML = fresh.innerHTML; if (el.id === "thread") toEnd(); }
      });
    } catch (e) { /* offline for a moment */ }
  }, 5000);
})();
