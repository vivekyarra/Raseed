/* One click: make the TMS fail in the middle of a real booking, then show what happened. */
(function () {
  const R = window.Raseed, go = document.getElementById("go"), log = document.getElementById("log"), verdict = document.getElementById("verdict");
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));

  async function step(n, kind, text, note) {
    const li = log.children[n];
    li.className = "on " + kind;
    li.children[1].textContent = text;
    li.children[2].textContent = note || "";
    await wait(650);
  }

  async function play() {
    const mode = document.querySelector('input[name="mode"]:checked').value;
    [...log.children].forEach((li) => { li.className = ""; li.children[2].textContent = ""; });
    verdict.classList.add("hidden");
    const parcel = await R.api("POST", "/api/play/start", { reason_code: "CUSTOMER_NOT_REACHABLE", language: "hinglish", customer_name: "Demo Customer" });
    if (!parcel) return;
    await step(0, "good", "New parcel " + parcel.awb);
    const say = (text) => R.api("POST", "/api" + parcel.chat_url + "/messages", { text });
    if (!await say("kal shaam ko aa jao") || !await R.api("POST", "/api/ops/break/arm", { mode })) return;
    const started = Date.now();
    if (!await say("haan")) return;
    const took = ((Date.now() - started) / 1000).toFixed(1) + " s";
    await step(1, "good", "Customer says “haan”. We send one booking.");
    await step(2, "lost", { drop_reply: "TMS books it. The reply is lost.", fail_503: "TMS fails. Nothing is booked.", stale_200: "TMS says OK. Nothing is booked." }[mode]);
    const c = await R.api("GET", "/api/ops/cases/" + parcel.case_id);
    if (!c) return;
    await step(3, "good", mode === "drop_reply" ? "We read the parcel. The booking is there." : "We read the parcel, then try again with the same key.");
    const ok = c.tms_bookings === 1 && c.outboxes[0].state === "verified";
    await step(4, ok ? "good" : "lost", ok ? "We tell the customer: booked." : "Not confirmed yet. We do not say “booked”.", took);
    document.getElementById("count").textContent = c.tms_bookings;
    document.getElementById("open").href = "/console/cases/" + parcel.case_id;
    verdict.classList.remove("hidden");
  }

  go.addEventListener("click", () => R.run(go, "Running…", play));
})();
