"""Run Raseed on your computer with a fake TMS and a few chats already in progress.

    python -m scripts.run_demo            # http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from scripts._harness import ThreadedServer, free_port, set_env, wait_http  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--empty", action="store_true", help="start without sample chats")
    args = parser.parse_args()
    url = f"http://127.0.0.1:{args.port}"
    tms_port = free_port()
    database = Path(tempfile.mkdtemp(prefix="raseed_demo_")) / "demo.db"
    set_env(DATABASE_URL="sqlite:///" + database.as_posix(), TMS_BASE_URL=f"http://127.0.0.1:{tms_port}", TMS_RATE_LIMIT_RPM="9999", EVAL_ENABLED="1", PUBLIC_BASE_URL=url)  # NOSONAR

    from app import fake_tms

    tms = ThreadedServer(fake_tms.app, port=tms_port, name="fake-tms").start()
    os.environ["TMS_API_KEY"] = httpx.post(f"{tms.base_url}/v1/sandbox/tenants", json={"name": "demo"}).json()["api_key"]

    import uvicorn

    from app.main import app
    from scripts.seed_live import seed

    def fill() -> None:
        wait_http(url + "/health")
        seed(url)
        print(f"Ready: {url}", flush=True)

    if not args.empty:
        threading.Thread(target=fill, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
