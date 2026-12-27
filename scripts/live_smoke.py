"""Play a few customers against a running Raseed and the real TMS sandbox, the way the graders do.

    python -m scripts.live_smoke https://your-app.vercel.app

Each customer gets a fresh sandbox tenant and a fresh NDR, so they run side by side without sharing
the 30-requests-a-minute limit. The verdict comes from the TMS itself, not from our own database.
"""
from __future__ import annotations

import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx

from app import policy

TMS = "https://d2fx6o52qv8n2b.cloudfront.net"


def expected_day(offset: int) -> str:
    today = policy.ist_today()
    return (today + timedelta(days=policy.nearest_valid(offset, today)[0])).isoformat()


def booked(offset: int, slot: str):
    return lambda s, n: s["status"] == "REATTEMPT_SCHEDULED" and s["next_attempt"] == {"date": expected_day(offset), "slot": slot} and n("REATTEMPT_SCHEDULED") == 1


CUSTOMERS = [
    ("English books", "CUSTOMER_NOT_REACHABLE", "en", ["Sorry I missed it, come tomorrow after 5 pm", "yes"], booked(1, "evening")),
    ("Hinglish changes their mind", "FUTURE_DELIVERY_REQUESTED", "hi", ["kal shaam ko aa jao", "nahi nahi, parso subah", "haan ji"], booked(2, "morning")),
    ("Tamil address, short pincode first", "ADDRESS_ISSUE", "ta", ["முகவரி தவறு. Flat 302, Shanti Apartments, SBI ATM அருகில், பின்கோடு 60002", "மன்னிக்கவும், 600020", "ஆம், சரி"],
     lambda s, n: s["address"]["pincode"] == "600020" and s["address"]["landmark"] == "SBI ATM" and n("ADDRESS_UPDATED") == 1),
    ("Hindi pays online, then a slot", "COD_NOT_READY", "hi", ["नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?", "हाँ, सही है", "कल सुबह", "हाँ"],
     lambda s, n: s["payment_mode"].startswith("PREPAID") and booked(1, "morning")(s, n)),
    ("Refuses", "CUSTOMER_REFUSED", "en", ["I never ordered this. Cancel it.", "Yes, correct"], lambda s, n: s["status"] == "RTO_CONFIRMED" and n("RTO_CONFIRMED") == 1),
    ("STOP, then says yes", "CUSTOMER_NOT_REACHABLE", "en", ["tomorrow morning", "STOP", "yes"], lambda s, n: s["opted_out"] and n("REATTEMPT_SCHEDULED") == 0),
]


def tms_call(http: httpx.Client, method: str, path: str, key: str = "", **kw) -> dict:
    for attempt in range(6):
        r = http.request(method, TMS + path, headers={"Authorization": f"Bearer {key}"} if key else {}, **kw)
        if r.status_code < 400:
            return r.json()
        time.sleep(float(r.headers.get("retry-after") or attempt + 1))
    raise RuntimeError(f"TMS {path} answered {r.status_code}")


def play(app_url: str, customer) -> tuple[str, bool, float, list[str]]:
    name, reason, lang, turns, verdict = customer
    with httpx.Client(timeout=90) as http:
        key = tms_call(http, "POST", "/v1/sandbox/tenants", json={"name": "smoke"})["api_key"]
        awb = tms_call(http, "POST", "/v1/sandbox/ndr", key, json={"reason_code": reason, "language": lang, "customer_name": "Smoke Test"})["awb"]
        log, slowest = [], 0.0

        def post(path: str, body: dict) -> dict:
            nonlocal slowest
            t = time.time()
            r = http.post(app_url + path, json=body)
            slowest = max(slowest, time.time() - t)
            r.raise_for_status()
            return r.json()

        chat = post("/api/eval/conversations", {"awb": awb, "tms_api_key": key})
        for text in turns:
            out = post(f"/api/eval/conversations/{chat['conversation_id']}/messages", {"text": text})
            log += [f"  > {text}"] + [f"  < {m['text']}" for m in out["messages"]]
        ship = tms_call(http, "GET", f"/v1/shipments/{awb}", key)
        ok = bool(verdict(ship, lambda event: sum(e["event"] == event for e in ship["timeline"])))
        if not ok:
            log.append(f"  TMS: {ship}")
        return name, ok, slowest, log


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    app_url = sys.argv[1].rstrip("/")
    with ThreadPoolExecutor(len(CUSTOMERS)) as pool:
        results = list(pool.map(lambda c: play(app_url, c), CUSTOMERS))
    for name, ok, slowest, log in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  (slowest reply {slowest:.1f}s)")
        if not ok or "-v" in sys.argv:
            print("\n".join(log))
    return 0 if all(r[1] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
