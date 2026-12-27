"""Create a sandbox tenant on the Dellivery TMS and print its credentials.

    python -m scripts.create_tenant --name raseed-demo
    python -m scripts.create_tenant --name raseed-demo --out ../tenant.json

The API key is a secret: never commit it or paste it in a chat. The script
writes the JSON file with owner-only permissions where the OS supports it.
The tenant starts with the 2000 sandbox NDR events.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

DEFAULT_TMS_URL = "https://d2fx6o52qv8n2b.cloudfront.net"


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(description="Create a Dellivery sandbox tenant")
    parser.add_argument("--name", default="raseed-demo", help="tenant name")
    parser.add_argument("--tms-url", default=os.environ.get("TMS_BASE_URL", DEFAULT_TMS_URL))
    parser.add_argument("--out", default="", help="optional path to write {tenant_id, api_key, ndr_events}")
    args = parser.parse_args(argv)

    url = args.tms_url.rstrip("/") + "/v1/sandbox/tenants"
    try:
        r = httpx.post(url, json={"name": args.name}, timeout=30.0)
    except httpx.HTTPError as exc:
        print(f"Could not reach {url}: {exc}")
        return 1
    if r.status_code not in (200, 201):
        print(f"Tenant creation failed: HTTP {r.status_code} {r.text[:300]}")
        return 1
    data = r.json()
    tenant = {
        "tenant_id": data.get("tenant_id", ""),
        "api_key": data.get("api_key", ""),
        "ndr_events": data.get("ndr_events", 0),
    }
    print(f"tenant_id  {tenant['tenant_id']}")
    print(f"ndr_events {tenant['ndr_events']}")
    if args.out:
        out = Path(args.out).expanduser().resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(tenant, indent=2), encoding="utf-8")
        try:
            os.chmod(out, 0o600)
        except OSError:
            pass
        print(f"Credentials written to {out} (keep this file out of git).")
    else:
        # Only print the key when the caller explicitly asked for stdout output.
        print(f"api_key    {tenant['api_key']}")
        print("Store it as TMS_API_KEY in your environment / host settings. Do not commit it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
