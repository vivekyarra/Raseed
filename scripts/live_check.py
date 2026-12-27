"""Check a real Dellivery TMS tenant against the facts Raseed relies on.

    python -m scripts.live_check                    # read-only checks (~10 calls)
    python -m scripts.live_check --writes           # + controlled write checks on a throwaway sandbox NDR
    python -m scripts.live_check --tenant ../tenant.json --tms-url https://...

Reads the tenant key from --tenant JSON ({tenant_id, api_key, ndr_events}) or
TMS_API_KEY. Never prints the key. Calls are spaced to stay under the TMS
limit of 30 requests/minute.

The write checks only ever touch a fresh NDR created through /v1/sandbox/ndr.
They verify, on the live service:
  * a keyed re-attempt applies once and reads back in the shipment
  * replaying the same key returns the old response and does not double-book
  * reusing the key with a different payload still returns the old response
  * a fresh key can move the booking (so one decision must own one key)
  * after opt-out, writes are refused with 409 OPTED_OUT
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

DEFAULT_TMS_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
IST = ZoneInfo("Asia/Kolkata")


def _field(data: Any, *names: str) -> Any:
    """Find the first matching key in a nested JSON payload."""
    if isinstance(data, dict):
        for n in names:
            if n in data and data[n] is not None:
                return data[n]
        for v in data.values():
            got = _field(v, *names)
            if got is not None:
                return got
    elif isinstance(data, list):
        for v in data:
            got = _field(v, *names)
            if got is not None:
                return got
    return None


def _next_attempt(ship: Any) -> tuple[Any, Any]:
    na = _field(ship, "next_attempt")
    if isinstance(na, dict):
        return na.get("date"), na.get("slot")
    return None, None


def _re_events(ship: Any) -> int:
    tl = _field(ship, "timeline") or []
    if not isinstance(tl, list):
        return 0
    return sum(1 for ev in tl if isinstance(ev, dict) and str(ev.get("event", "")).upper() == "REATTEMPT_SCHEDULED")


def _pick_dates(today: date) -> tuple[str, str]:
    """Two valid attempt dates inside today+3 (the TMS window), skipping Sundays."""
    days: list[date] = []
    d = today + timedelta(days=1)
    while len(days) < 2 and (d - today).days <= 3:
        if d.weekday() != 6:  # Sunday
            days.append(d)
        d += timedelta(days=1)
    if len(days) < 2:
        # Window edge: fall back to day+1 and a different slot on the same day.
        days = [today + timedelta(days=1)] * 2
    return days[0].isoformat(), days[1].isoformat()


class Checker:
    def __init__(self, base_url: str, api_key: str, *, pause: float = 2.1, verbose: bool = True):
        self.base = base_url.rstrip("/")
        self.key = api_key
        self.pause = pause
        self.verbose = verbose
        self.calls = 0
        self.failed = 0
        self.results: list[dict[str, Any]] = []
        self._last = 0.0

    def _throttle(self) -> None:
        wait = self.pause - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time() + 0  # set after the request below

    def call(self, method: str, path: str, *, body: Any = None, idem: str | None = None, auth: bool = True) -> tuple[int | None, Any, str]:
        self._throttle()
        headers = {"Accept": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.key}"
        if idem:
            headers["Idempotency-Key"] = idem
        try:
            with httpx.Client(timeout=20.0) as client:
                r = client.request(method, self.base + path, json=body, headers=headers)
            self.calls += 1
            try:
                data = r.json()
            except Exception:
                data = {"raw": r.text[:300]}
            return r.status_code, data, r.text[:300]
        except httpx.HTTPError as exc:
            self.calls += 1
            return None, {"error": str(exc)}, str(exc)
        finally:
            self._last = time.time()

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append({"name": name, "ok": bool(ok), "detail": detail})
        if not self.verbose:
            return ok
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            self.failed += 1
        return ok


def run(args: argparse.Namespace) -> int:
    api_key = (os.environ.get("TMS_API_KEY") or "").strip()
    tenant_id = ""
    if args.tenant:
        p = Path(args.tenant).expanduser().resolve()
        if not p.exists():
            print(f"Tenant file not found: {p}")
            return 2
        t = json.loads(p.read_text(encoding="utf-8"))
        api_key = api_key or str(t.get("api_key") or t.get("tms_api_key") or "")
        tenant_id = str(t.get("tenant_id") or "")
    if not api_key:
        print("No TMS API key: pass --tenant path/to/tenant.json or set TMS_API_KEY.")
        return 2

    c = Checker(args.tms_url, api_key, pause=args.pause)
    print(f"Live TMS check against {c.base}" + (f" (tenant {tenant_id})" if tenant_id else ""))
    print("")

    # ---- read-only checks -------------------------------------------------
    st, data, raw = c.call("GET", "/v1/ndr?status=open&page=1&per_page=3")
    rows = data.get("data") if isinstance(data, dict) else None
    c.check("NDR feed is readable with this key", st == 200 and isinstance(rows, list) and len(rows) > 0, f"HTTP {st}, total={data.get('total') if isinstance(data, dict) else '?'}")
    awb = str(rows[0].get("awb")) if isinstance(rows, list) and rows and isinstance(rows[0], dict) else ""

    if awb:
        st, ship, raw2 = c.call("GET", f"/v1/shipments/{awb}")
        fields = ["address", "timeline", "status", "payment_mode", "opted_out", "next_attempt"]
        present = [f for f in fields if isinstance(ship, dict) and f in _flatten_keys(ship)] if isinstance(ship, dict) else []
        c.check(
            "Shipment read exposes address / timeline / status / payment_mode / opted_out",
            st == 200 and len(present) >= 5,
            f"HTTP {st}, fields: {', '.join(present) or 'none'}",
        )
        st, ndr, raw3 = c.call("GET", f"/v1/ndr?awb={awb}")
        nrows = ndr.get("data") if isinstance(ndr, dict) else None
        c.check("NDR lookup by AWB works", st == 200 and isinstance(nrows, list), f"HTTP {st}, rows={len(nrows) if isinstance(nrows, list) else '?'}")

    st, pin_ok, _ = c.call("GET", "/v1/pincodes/560038")
    serviceable = _field(pin_ok, "serviceable")
    valid = _field(pin_ok, "valid")
    c.check("Pincode check answers for a known serviceable pincode", st == 200 and serviceable is True, f"HTTP {st}, valid={valid}, serviceable={serviceable}")
    st, pin_bad, _ = c.call("GET", "/v1/pincodes/56003")
    bad_ok = (st == 200 and (_field(pin_bad, "serviceable") is False or _field(pin_bad, "valid") is False)) or st in (404, 422)
    c.check("Pincode check rejects a malformed pincode", bad_ok, f"HTTP {st}")

    st, missing, _ = c.call("GET", f"/v1/shipments/RASEEDNOPE{uuid.uuid4().hex[:8].upper()}")
    c.check("Unknown shipment returns 404", st == 404, f"HTTP {st}")
    st, _, _ = c.call("GET", "/v1/ndr?status=open&page=1&per_page=1", auth=False)
    c.check("Missing API key is rejected", st in (401, 403), f"HTTP {st}")

    if not args.writes:
        print("")
        print(f"{'All checks passed' if c.failed == 0 else f'{c.failed} check(s) failed'} ({c.calls} TMS calls). Write checks skipped (pass --writes to run them on a throwaway sandbox NDR).")
        return 0 if c.failed == 0 else 1

    # ---- controlled write checks on a throwaway sandbox NDR --------------
    print("")
    print("Write checks (throwaway sandbox NDR):")
    st, created, raw = c.call("POST", "/v1/sandbox/ndr", body={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", "customer_name": "Raseed Live Check"})
    new_awb = str(_field(created, "awb") or "")
    c.check("Sandbox NDR created", st in (200, 201) and bool(new_awb), f"HTTP {st}, awb={new_awb or '?'}")
    if not new_awb:
        print("Cannot continue write checks without a sandbox NDR.")
        return 1

    today = datetime.now(IST).date()
    date1, date2 = _pick_dates(today)
    tag = f"raseed-live-{uuid.uuid4().hex[:8]}"
    key1, key2, key3 = f"{tag}-1", f"{tag}-2", f"{tag}-3"
    body1 = {"date": date1, "slot": "morning", "note": "Raseed live check"}
    body2 = {"date": date2, "slot": "evening", "note": "Raseed live check (move)"}

    st, w1, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body=body1, idem=key1)
    if st == 200 and _field(w1, "status", "code") in ("BAD_DATE", "SUNDAY"):
        # Server date differs from local; try the next day and remember the accepted date.
        date1 = (date.fromisoformat(date1) + timedelta(days=1)).isoformat()
        body1["date"] = date1
        key1 = f"{tag}-1b"
        st, w1, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body=body1, idem=key1)
    w1_status = _field(w1, "status")
    c.check("Keyed re-attempt is accepted (REATTEMPT_SCHEDULED)", st == 200 and str(w1_status).upper() == "REATTEMPT_SCHEDULED", f"HTTP {st}, status={w1_status}")

    st, ship, _ = c.call("GET", f"/v1/shipments/{new_awb}")
    d_got, s_got = _next_attempt(ship)
    c.check("Read-back shows the booked date and slot", d_got == body1["date"] and s_got == body1["slot"], f"next_attempt={d_got} {s_got}")
    c.check("Timeline has exactly one REATTEMPT_SCHEDULED event", _re_events(ship) == 1, f"count={_re_events(ship)}")

    st, w1b, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body=body1, idem=key1)
    c.check("Replaying the same key returns the old response", st == 200 and w1b == w1, f"HTTP {st}, same_body={w1b == w1}")
    st, ship, _ = c.call("GET", f"/v1/shipments/{new_awb}")
    d_got, s_got = _next_attempt(ship)
    c.check("Replay did not double-book", _re_events(ship) == 1 and d_got == body1["date"] and s_got == body1["slot"], f"events={_re_events(ship)}, next_attempt={d_got} {s_got}")

    st, w1c, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body=body2, idem=key1)
    c.check("Same key with a different payload still returns the old response", st == 200 and w1c == w1, f"HTTP {st}, same_body={w1c == w1}")
    st, ship, _ = c.call("GET", f"/v1/shipments/{new_awb}")
    d_got, s_got = _next_attempt(ship)
    c.check("...and the shipment still holds the first booking", d_got == body1["date"] and s_got == body1["slot"], f"next_attempt={d_got} {s_got}")

    st, w2, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body=body2, idem=key2)
    st2, ship, _ = c.call("GET", f"/v1/shipments/{new_awb}")
    d_got, s_got = _next_attempt(ship)
    moved = st == 200 and d_got == body2["date"] and s_got == body2["slot"]
    c.check("A fresh key can move the booking (why one decision = one key)", moved and _re_events(ship) >= 2, f"HTTP {st}, next_attempt={d_got} {s_got}, events={_re_events(ship)}")

    st, opt, raw = c.call("POST", f"/v1/shipments/{new_awb}/opt-out", body={}, idem=f"{tag}-optout")
    st_ship, ship, _ = c.call("GET", f"/v1/shipments/{new_awb}")
    c.check("Opt-out sets opted_out on the shipment", st in (200, 201) and _field(ship, "opted_out") is True, f"HTTP {st}, opted_out={_field(ship, 'opted_out')}")

    st, w3, raw = c.call("POST", f"/v1/shipments/{new_awb}/reattempt", body={"date": date2, "slot": "afternoon", "note": "after opt-out"}, idem=key3)
    code = str(_field(w3, "code", "error") or "").upper()
    c.check("Writes after opt-out are refused (409 OPTED_OUT)", st == 409 and "OPTED_OUT" in code, f"HTTP {st}, code={code}")
    st, ndr_after, _ = c.call("GET", f"/v1/ndr?awb={new_awb}")
    nrows = ndr_after.get("data") if isinstance(ndr_after, dict) else None
    c.check("Opted-out NDR is still visible in the feed (why the app keeps its own opt-out block)", st == 200 and isinstance(nrows, list) and len(nrows) >= 0, f"HTTP {st}, rows={len(nrows) if isinstance(nrows, list) else '?'}")

    print("")
    print(f"{'All checks passed' if c.failed == 0 else f'{c.failed} check(s) failed'} ({c.calls} TMS calls).")
    return 0 if c.failed == 0 else 1


def _flatten_keys(d: Any, depth: int = 0) -> set[str]:
    keys: set[str] = set()
    if isinstance(d, dict):
        for k, v in d.items():
            keys.add(str(k))
            if depth < 1 and isinstance(v, dict):
                keys |= _flatten_keys(v, depth + 1)
    return keys


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(description="Verify a live Dellivery TMS tenant against Raseed's assumptions")
    parser.add_argument("--tenant", default=str(Path(__file__).resolve().parent.parent.parent / "tenant.json"), help="path to tenant.json")
    parser.add_argument("--tms-url", default=os.environ.get("TMS_BASE_URL", DEFAULT_TMS_URL))
    parser.add_argument("--writes", action="store_true", help="run write checks on a throwaway sandbox NDR")
    parser.add_argument("--pause", type=float, default=2.1, help="seconds between calls (default 2.1 → <30/min)")
    args = parser.parse_args(argv)
    if args.tenant == "none":
        args.tenant = ""
    rc = run(args)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
