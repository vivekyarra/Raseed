"""One-command local demo: fake TMS + seeded Raseed app.

    python -m scripts.run_demo
    python -m scripts.run_demo --port 8000 --no-seed --fresh

What starts:
  * the fault-injecting fake TMS (seeded with the 2000 sandbox NDR events) on :9100
  * a fresh tenant in that fake TMS whose API key the app uses
  * the real Raseed app (uvicorn) on :8000, SQLite at ./raseed.db
  * the demo seed (ops + pilot cases, every state), unless --no-seed / data exists

Open http://127.0.0.1:8000/ for the landing page, /login for the console:
  desk / raseed-demo        full ops console
  judge / raseed-readonly   read-only demo console (or the button on /login)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
try:  # Windows consoles can default to cp1252; keep the banner printable.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover
    pass

import httpx  # noqa: E402

from scripts._harness import ThreadedServer  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Raseed locally against the fake Dellivery TMS")
    parser.add_argument("--port", type=int, default=8000, help="Raseed app port (default 8000)")
    parser.add_argument("--tms-port", type=int, default=9100, help="fake TMS port (default 9100)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--no-seed", action="store_true", help="do not seed ops/pilot demo cases")
    parser.add_argument("--fresh", action="store_true", help="delete ./raseed.db before starting")
    parser.add_argument("--ops-count", type=int, default=14)
    parser.add_argument("--pilot-count", type=int, default=12)
    args = parser.parse_args(argv)

    db_file = ROOT / "raseed.db"
    if args.fresh:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(db_file) + suffix)
            if p.exists():
                p.unlink()

    # Environment must be set before importing app modules (settings and the DB engine are module-level).
    os.environ.setdefault("DATABASE_URL", "sqlite:///./raseed.db")
    os.environ["TMS_BASE_URL"] = f"http://127.0.0.1:{args.tms_port}"  # NOSONAR
    os.environ["TMS_RATE_LIMIT_RPM"] = "9999"
    os.environ["EVAL_ENABLED"] = os.environ.get("EVAL_ENABLED", "1")
    os.environ["PUBLIC_BASE_URL"] = f"http://{args.host}:{args.port}"  # NOSONAR
    os.environ.setdefault("ENABLE_BREAK_SWITCH", "1")
    os.environ.setdefault("ENABLE_SANDBOX_TOOLS", "1")

    from app import fake_tms

    tms = ThreadedServer(fake_tms.app, port=args.tms_port, name="fake-tms").start()
    try:
        # A dedicated tenant for this run (fresh API key); seeded with the 2000 sandbox NDRs.
        with httpx.Client(timeout=30.0) as http:
            r = http.post(
                f"{tms.base_url}/v1/sandbox/tenants",
                json={"name": "raseed-local-demo"},
                headers={"Idempotency-Key": "local-demo-tenant"},
            )
            r.raise_for_status()
            tenant = r.json()
        os.environ["TMS_API_KEY"] = tenant["api_key"]

        from app.main import app as raseed_app
        from app.seed import seed_if_empty

        seed_result = None
        if not args.no_seed:
            try:
                seed_result = seed_if_empty(ops_count=args.ops_count, pilot_count=args.pilot_count)
            except Exception as exc:  # noqa: BLE001 - the app should still start without seed data
                print(f"[seed] failed: {type(exc).__name__}: {exc}")

        print("")
        print("  Raseed local demo is starting")
        print(f"  App          http://{args.host}:{args.port}/")
        print(f"  Console      http://{args.host}:{args.port}/login   (desk / raseed-demo)")
        print("  Demo login   read-only: judge / raseed-readonly (or the button on /login)")
        print(f"  Break switch http://{args.host}:{args.port}/console/break")
        print(f"  Fake TMS     {tms.base_url}/__docs   (tenant {tenant.get('tenant_id')})")
        if seed_result is not None:
            if seed_result.get("skipped"):
                print(f"  Seed         skipped (database already has {seed_result.get('existing_cases')} ops/pilot cases)")
            else:
                print(
                    f"  Seed         ops {seed_result['ops']['created']} created / {seed_result['ops']['failed']} failed · "
                    f"pilot {seed_result['pilot']['created']} created / {seed_result['pilot']['failed']} failed"
                )
                for err in (seed_result.get("errors") or [])[:5]:
                    print(f"               ! {err['mode']} {err['awb']}: {err['error']}")
        print("  Press Ctrl+C to stop.\n")

        import uvicorn

        uvicorn.run(raseed_app, host=args.host, port=args.port, log_level="warning")
    except KeyboardInterrupt:
        pass
    finally:
        tms.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
