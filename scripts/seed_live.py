"""Fill a deployed desk with sandbox parcels, by chatting through the app like customers do.

    python -m scripts.seed_live https://your-app.vercel.app

Polls the real NDR feed for ops and pilot cases, then plays a mix of customers. Holdout cases are
left alone, and so are a few others, so the desk also shows chats that are still waiting.
"""
from __future__ import annotations

import re
import sys
import time

import httpx

SCRIPTS = {
    "CUSTOMER_NOT_REACHABLE": [["kal shaam ko aa jao", "haan"], ["Come tomorrow after 5 pm", "Actually day after tomorrow morning", "yes"], ["நாளை காலை வாருங்கள்", "ஆம், சரி"], []],
    "ADDRESS_ISSUE": [["Address galat hai. Flat 12, Rose Villa, City Mall ke paas, pincode 560038", "haan sahi hai", "kal subah", "haan"], ["The pincode is 56003. Flat 7, Lake View Road, near SBI ATM", "Sorry, 560038", "yes"]],
    "FUTURE_DELIVERY_REQUESTED": [["परसों शाम को भेज दीजिए", "हाँ, सही है"], ["Tomorrow afternoon please", "yes"]],
    "CUSTOMER_REFUSED": [["I never ordered this. Cancel it.", "Yes, correct"], ["Give me 20% discount and I will take it"], ["You people are useless, stop wasting my time"]],
    "COD_NOT_READY": [["Cash nahi tha. Online pay kar sakta hoon?", "haan", "kal dopahar", "haan"], ["STOP"], ["I will have cash tomorrow evening, come then", "yes"]],
}


def main() -> int:
    base = sys.argv[1].rstrip("/")
    with httpx.Client(base_url=base, timeout=150, follow_redirects=True) as http:
        http.post("/login/demo")
        page = http.get("/console").text
        token = re.search(r'csrf[^>]*content="([^"]+)"|data-csrf="([^"]+)"|csrf["\']?\s*[:=]\s*["\']([^"\']+)', page)
        http.headers["x-csrf-token"] = next(g for g in token.groups() if g)
        for mode in ("ops", "pilot"):
            for _ in range(2):
                r = http.post("/api/ops/cron/tick", json={"poll": True, "recover": False, "followups": False, "mode": mode, "max_new": 8})
                print(mode, r.status_code, (r.json().get("summary") or {}).get("poll"), flush=True)
        used: dict[str, int] = {}
        for mode in ("ops", "pilot"):
            for case in http.get("/api/ops/cases", params={"mode": mode}).json()["cases"]:
                detail = http.get(f"/api/ops/cases/{case['id']}").json()
                detail = detail.get("case") or detail.get("detail") or detail
                if detail.get("holdout") or any(m["role"] == "customer" for m in detail["messages"]):
                    continue
                options = SCRIPTS.get(detail["reason_code"], [[]])
                n = used.get(detail["reason_code"], 0)
                used[detail["reason_code"]] = n + 1
                for text in options[n % len(options)]:
                    r = http.post("/api" + detail["chat_url"] + "/messages", json={"text": text})
                    if r.status_code != 200:
                        print("  ", detail["awb"], r.status_code, r.text[:100])
                        time.sleep(5)
                print(mode, detail["awb"], detail["reason_code"], len(options[n % len(options)]), "messages", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
