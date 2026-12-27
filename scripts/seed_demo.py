"""Seed (or top up) ops + pilot demo cases for a Raseed database.

    python -m scripts.seed_demo
    python -m scripts.seed_demo --api-key "$TMS_API_KEY" --ops 14 --pilot 12
    python -m scripts.seed_demo --db sqlite:///./raseed.db

Idempotent: AWBs that already have an ops or pilot case are skipped. Uses the
configured ops TMS client (TMS_API_KEY env var, or the key saved in the console).
On the hosted sandbox the client's rate budget (27 req/min) may make this take
a couple of minutes; the seed waits and retries rate-limited cases.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(description="Seed Raseed ops/pilot demo cases")
    parser.add_argument("--db", default="", help="SQLAlchemy URL (default: DATABASE_URL or sqlite:///./raseed.db)")
    parser.add_argument("--api-key", default="", help="TMS API key (default: TMS_API_KEY env / saved console key)")
    parser.add_argument("--tms-url", default="", help="TMS base URL (default: TMS_BASE_URL)")
    parser.add_argument("--ops", type=int, default=14, help="ops cases to create (default 14)")
    parser.add_argument("--pilot", type=int, default=12, help="pilot cases to create (default 12)")
    parser.add_argument("--force", action="store_true", help="top up even if this seed version already ran")
    args = parser.parse_args(argv)

    if args.db:
        os.environ["DATABASE_URL"] = args.db
    if args.api_key:
        os.environ["TMS_API_KEY"] = args.api_key
    if args.tms_url:
        os.environ["TMS_BASE_URL"] = args.tms_url

    from app.db import SessionLocal, init_db
    from app.seed import seed_demo

    init_db()
    with SessionLocal() as db:
        try:
            summary = seed_demo(db, ops_count=args.ops, pilot_count=args.pilot, force=args.force)
        except RuntimeError as exc:
            print(f"Seed failed: {exc}")
            return 2

    if summary.get("skipped"):
        print(summary.get("note") or "Seed already ran; nothing to do.")
        return 0
    print(f"Seed finished for tenant {summary['tenant_id']} at {summary['finished_at']}")
    for mode in ("ops", "pilot"):
        part = summary[mode]
        print(f"  {mode:<5} created {part['created']} · skipped {part['skipped']} · failed {part['failed']}")
        for c in part["cases"]:
            extra = " [holdout]" if c.get("holdout") else ""
            print(f"    - {c['awb']}  {c['pattern']:<17} {c['language']:<8} -> {c['state']}{extra}")
    if summary.get("note"):
        print(f"  {summary['note']}")
    for err in summary.get("errors") or []:
        print(f"  ! {err['mode']} {err['awb']} ({err['pattern']}): {err['error']}")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
