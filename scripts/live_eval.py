"""Score a dataset against a deployed Raseed on the real TMS sandbox (this is where Gemini is on).

    python -m scripts.live_eval https://your-app.vercel.app blind4

Five conversations share one sandbox key, so each key stays inside its 30 requests a minute.
The TMS decides: a pass means the shipment ended in the right state, and only that state.
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from scripts.live_smoke import expected_day, tms_call
from scripts.run_eval import canon

EVALS = Path(__file__).resolve().parent.parent / "evals"


def verdict(gold: dict, ship: dict, replies: list[list[str]]) -> str:
    """Empty string when right, otherwise what is wrong."""
    events = [e["event"] for e in ship["timeline"][1:]]
    wanted = {"reattempt": ["REATTEMPT_SCHEDULED"], "address_update": ["ADDRESS_UPDATED"], "prepaid": ["PAYMENT_LINK_SENT"], "rto": ["RTO_CONFIRMED"], "opt_out": ["CUSTOMER_OPTED_OUT"]}.get(gold["action"], [])
    if events != wanted:
        return f"TMS events {events}, wanted {wanted}"
    if gold["action"] == "reattempt" and ship["next_attempt"] != {"date": expected_day(gold["day_offset"]), "slot": gold["slot"]}:
        return f"booked {ship['next_attempt']}, wanted +{gold['day_offset']} {gold['slot']}"
    if gold["action"] == "address_update":
        for field in ("line1", "landmark", "pincode"):
            if gold.get(field) and canon(ship["address"].get(field)) != canon(gold[field]):
                return f"{field} is {ship['address'].get(field)!r}, wanted {gold[field]!r}"
    return "" if replies[-1] else "the agent did not answer"


def run_group(app_url: str, rows: list[dict]) -> list[dict]:
    out = []
    with httpx.Client(timeout=120) as http:
        key = tms_call(http, "POST", "/v1/sandbox/tenants", json={"name": "live-eval"})["api_key"]
        for row in rows:
            lang = {"hinglish": "hi"}.get(row["language"], row["language"])
            try:
                awb = tms_call(http, "POST", "/v1/sandbox/ndr", key, json={"reason_code": row["reason_code"], "language": lang, "customer_name": "Eval Customer"})["awb"]
                chat = http.post(f"{app_url}/api/eval/conversations", json={"awb": awb, "tms_api_key": key}).raise_for_status().json()
                replies = [[m["text"] for m in chat["messages"]]]
                for text in row["customer_turns"]:
                    r = http.post(f"{app_url}/api/eval/conversations/{chat['conversation_id']}/messages", json={"text": text}).raise_for_status()
                    replies.append([m["text"] for m in r.json()["messages"]])
                problem = verdict(row["gold"], tms_call(http, "GET", f"/v1/shipments/{awb}", key), replies)
            except (httpx.HTTPError, RuntimeError) as exc:
                problem = f"{type(exc).__name__}: {exc}"
            out.append({"conversation_id": row["conversation_id"], "gold_action": row["gold"]["action"], "problem": problem})
    return out


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sets = {p.stem: p for p in EVALS.glob("*.jsonl")}
    if len(sys.argv) < 3 or sys.argv[2] not in sets:
        print(f"Usage: python -m scripts.live_eval <app url> <{'|'.join(sets)}> [--save]")
        return 2
    app_url, dataset = sys.argv[1].rstrip("/"), sets[sys.argv[2]]
    rows = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines() if line.strip()]
    reader = httpx.get(f"{app_url}/health", timeout=60).json()["llm_reader"]
    groups = [rows[i : i + 5] for i in range(0, len(rows), 5)]
    with ThreadPoolExecutor(6) as pool:
        results = [r for group in pool.map(lambda g: run_group(app_url, g), groups) for r in group]
    failures = [r for r in results if r["problem"]]
    passed = len(results) - len(failures)
    report = {"name": f"{dataset.stem}_live", "dataset": dataset.name, "llm_provider": f"rules + {reader}", "total": len(results), "passed": passed, "accuracy": round(passed / len(results), 4), "failures": failures}
    if "--save" in sys.argv:
        (EVALS / "reports" / f"{dataset.stem}_live.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{passed}/{len(results)} ({report['accuracy']:.0%}) read by {report['llm_provider']}")
    turns = {r["conversation_id"]: r["customer_turns"] for r in rows}
    for f in failures:
        print(f"- {f['conversation_id']} [{f['gold_action']}] {turns[f['conversation_id']]}: {f['problem']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
