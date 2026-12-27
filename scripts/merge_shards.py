"""Join the reports of a sharded eval run: python -m scripts.merge_shards <run name>"""
import json
import sys
from pathlib import Path

REPORTS = Path(__file__).resolve().parent.parent / "evals" / "reports"
KEYS = ("total", "passed", "failed", "llm_calls", "llm_errors", "llm_input_tokens", "llm_output_tokens", "cost_inr")


def merge(name: str, folder: Path = REPORTS) -> dict:
    parts = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob(f"{name}_shard*of*.json"))]
    if not parts:
        raise SystemExit(f"No shard reports for {name}")
    out = {"name": name, "dataset": parts[0]["dataset"], "started_at": parts[0]["started_at"], "llm_provider": parts[0]["llm_provider"]}
    out.update({k: round(sum(p.get(k) or 0 for p in parts), 6) for k in KEYS})
    out["accuracy"] = round(out["passed"] / out["total"], 4)
    out["by_action"] = {}
    for p in parts:
        for action, t in p["by_action"].items():
            row = out["by_action"].setdefault(action, {"total": 0, "passed": 0})
            row["total"] += t["total"]
            row["passed"] += t["passed"]
    out["failures"] = [f for p in parts for f in p["failures"]]
    (REPORTS / f"{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


if __name__ == "__main__":
    r = merge(sys.argv[1], Path(sys.argv[2]) if len(sys.argv) > 2 else REPORTS)
    print(f"{r['name']}: {r['passed']}/{r['total']} ({r['accuracy']:.0%})")
