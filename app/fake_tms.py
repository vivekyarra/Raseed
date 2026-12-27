"""Fault-injecting fake Dellivery TMS for local development, evals and tests.

It mirrors the behaviours we verified on the hosted sandbox, including:
* idempotency replay returns the OLD response as 200, even for another payload/AWB
* no key means every write applies again
* a re-attempt is accepted after RTO_CONFIRMED
* opt-out leaves the NDR open in the feed but returns 409 OPTED_OUT on writes
* address accepts a missing landmark / any city, but rejects bad pincodes
* the last 3 days/IST Sunday rules are enforced
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

IST = ZoneInfo("Asia/Kolkata")
app = FastAPI(title="Raseed fake TMS", docs_url="/__docs")

_REMARKS = {
    "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
    "FUTURE_DELIVERY_REQUESTED": "Customer asked to come later",
    "COD_NOT_READY": "Customer did not have cash",
    "ADDRESS_ISSUE": "Address incomplete, house number missing",
    "CUSTOMER_REFUSED": "Refused at door",
}
_REASONS = list(_REMARKS)
_EXTRA_SERVICEABLE = {
    "560038", "226010", "411021", "400021", "110016", "600020",
    "500032", "641012", "800012", "400013",
}
_LOCK = threading.RLock()


def _seed_path() -> Path:
    env = os.environ.get("FAKE_TMS_SEED")
    if env:
        return Path(env)
    for candidate in (Path("../pack/ndr_events.jsonl"), Path("pack/ndr_events.jsonl"), Path("raseed/../pack/ndr_events.jsonl")):
        if candidate.exists():
            return candidate
    return Path("../pack/ndr_events.jsonl")


def _load_seed() -> list[dict[str, Any]]:
    path = _seed_path()
    rows: list[dict[str, Any]] = []
    if path.exists():
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    rows.append(json.loads(line))
    return rows


_SEED = _load_seed()
_SERVICEABLE = {r["address"]["pincode"] for r in _SEED if r.get("address", {}).get("pincode")} | _EXTRA_SERVICEABLE
_FAULT = {"mode": "none", "count": 0}
_TENANTS: dict[str, dict[str, Any]] = {}
_KEYS: dict[str, str] = {}
_COUNTER = {"tenant": 0, "awb": 0, "ndr": 0}
_RPM_LOG: dict[str, list[float]] = {}


def _now_iso() -> str:
    return datetime.now(IST).astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now().microsecond // 1000:03d}Z"


def _today_ist() -> date:
    return datetime.now(IST).date()


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _shipment_view(ship: dict[str, Any]) -> dict[str, Any]:
    view = {
        "awb": ship["awb"],
        "status": ship["status"],
        "next_attempt": ship.get("next_attempt"),
        "address": ship.get("address"),
        "payment_mode": ship.get("payment_mode"),
        "payment_link": ship.get("payment_link"),
        "opted_out": ship.get("opted_out", False),
    }
    if ship.get("_full"):
        view.update(
            {
                "brand": ship.get("brand"),
                "cod_amount": ship.get("cod_amount", 0),
                "timeline": ship.get("timeline", []),
            }
        )
    return view


def _ndr_status(ship: dict[str, Any]) -> str:
    if ship["status"] in {"REATTEMPT_SCHEDULED", "RTO_CONFIRMED"}:
        return "closed"
    return "open"


def _event_view(tenant: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    out = dict(event)
    out["status"] = _ndr_status(tenant["shipments"][event["awb"]])
    return out


def _auth(request: Request) -> tuple[str | None, dict[str, Any] | None]:
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    tenant_id = _KEYS.get(token)
    if not tenant_id:
        return None, None
    if os.environ.get("FAKE_TMS_RPM"):
        limit = int(os.environ["FAKE_TMS_RPM"])
        now = time.time()
        bucket = [t for t in _RPM_LOG.get(token, []) if t > now - 60]
        if len(bucket) >= limit:
            _RPM_LOG[token] = bucket
            return None, {"rate_limited": True}
        bucket.append(now)
        _RPM_LOG[token] = bucket
    return token, _TENANTS[tenant_id]


def _new_tenant(name: str, *, seed: bool = True) -> dict[str, Any]:
    with _LOCK:
        _COUNTER["tenant"] += 1
        tid = "fake" + secrets.token_hex(4)
        key = "tms_fake_" + secrets.token_hex(16)
        prefix = f"F{_COUNTER['tenant']:03d}"
        events: list[dict[str, Any]] = []
        shipments: dict[str, dict[str, Any]] = {}
        for idx, row in enumerate(_SEED if seed else [], start=1):
            ev = json.loads(json.dumps(row))
            # Keep pack AWBs unique per tenant prefix, like the hosted sandbox does.
            ev["ndr_id"] = f"NDR{prefix}{idx:05d}"
            ev["awb"] = f"DLV{prefix}{idx:06d}"
            events.append(ev)
            shipments[ev["awb"]] = {
                "awb": ev["awb"],
                "brand": ev.get("brand"),
                "status": "NDR",
                "payment_mode": ev.get("payment_mode", "COD"),
                "cod_amount": ev.get("cod_amount", 0),
                "address": dict(ev.get("address") or {}),
                "next_attempt": None,
                "opted_out": False,
                "payment_link": None,
                "timeline": [
                    {"at": ev.get("attempted_at"), "event": "DELIVERY_FAILED", "detail": ev.get("reason_code")}
                ],
            }
        tenant = {
            "tenant_id": tid,
            "name": name,
            "api_key": key,
            "events": events,
            "shipments": shipments,
            "idempotency": {},
        }
        _TENANTS[tid] = tenant
        _KEYS[key] = tid
        return tenant


def _apply_idem(tenant: dict[str, Any], request: Request, body: Any, apply_fn) -> JSONResponse:
    key = request.headers.get("idempotency-key") or request.headers.get("Idempotency-Key")
    if key and key in tenant["idempotency"]:
        old = tenant["idempotency"][key]
        return JSONResponse(old["body"], status_code=old["status"])
    fault_mode = _FAULT["mode"] if _FAULT["count"] > 0 else "none"
    if fault_mode != "none":
        _FAULT["count"] -= 1
        if _FAULT["count"] <= 0:
            _FAULT["mode"] = "none"
    if fault_mode == "fail_503":
        return JSONResponse({"error": {"code": "INJECTED_503", "message": "fake TMS failed before applying"}}, status_code=503)
    if fault_mode == "stale_200":
        # 200 with an old-looking body, write not applied. Caller must read back and retry same key.
        return JSONResponse({"awb": "", "status": "STALE", "next_attempt": None, "address": None, "payment_mode": None, "opted_out": False}, status_code=200)
    status, response = apply_fn()
    if fault_mode == "drop_after_apply" and status < 400:
        # Applied, but the caller loses the reply. The key is remembered, as on the real TMS.
        if key:
            tenant["idempotency"][key] = {"status": status, "body": response}
        return JSONResponse({"error": {"code": "INJECTED_DROP", "message": "reply lost after apply"}}, status_code=500)
    if key:
        tenant["idempotency"][key] = {"status": status, "body": response}
    return JSONResponse(response, status_code=status)


@app.get("/")
def root():
    return {
        "name": "Raseed fault-injecting fake TMS",
        "docs": "/__docs",
        "admin": ["POST /__admin/fault", "POST /__admin/reset", "GET /__admin/state"],
    }


@app.post("/v1/sandbox/tenants")
async def create_tenant(request: Request):
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    tenant = _new_tenant(str(body.get("name") or "fake-tenant"))
    return JSONResponse({"tenant_id": tenant["tenant_id"], "api_key": tenant["api_key"], "ndr_events": len(tenant["events"])}, status_code=201)


@app.get("/v1/ndr")
def list_ndr(request: Request, status: str | None = None, page: int = 1, per_page: int = 50, awb: str | None = None):
    token, tenant = _auth(request)
    if tenant and tenant.get("rate_limited"):
        return JSONResponse({"error": {"code": "RATE_LIMITED", "message": "Too many requests"}}, status_code=429, headers={"Retry-After": "60"})
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    per_page = max(1, min(50, per_page))
    page = max(1, page)
    with _LOCK:
        rows = tenant["events"]
        if awb:
            rows = [e for e in rows if e["awb"] == awb]
        else:
            if status in {"open", "closed"}:
                rows = [e for e in rows if _ndr_status(tenant["shipments"][e["awb"]]) == status]
        total = len(rows)
        start = (page - 1) * per_page
        chunk = [_event_view(tenant, e) for e in rows[start : start + per_page]]
        next_page = page + 1 if start + per_page < total else None
    return {"data": chunk, "page": page, "per_page": per_page, "total": total, "next_page": next_page}


@app.get("/v1/shipments/{awb}")
def get_shipment(awb: str, request: Request):
    token, tenant = _auth(request)
    if tenant and tenant.get("rate_limited"):
        return JSONResponse({"error": {"code": "RATE_LIMITED", "message": "Too many requests"}}, status_code=429, headers={"Retry-After": "60"})
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    with _LOCK:
        ship = tenant["shipments"].get(awb)
        if not ship:
            return _err(404, "NOT_FOUND", "Shipment not found")
        view = _shipment_view(ship)
        view["timeline"] = list(ship.get("timeline", []))
    return view


@app.get("/v1/pincodes/{pincode}")
def get_pincode(pincode: str, request: Request):
    token, tenant = _auth(request)
    if tenant and tenant.get("rate_limited"):
        return JSONResponse({"error": {"code": "RATE_LIMITED", "message": "Too many requests"}}, status_code=429, headers={"Retry-After": "60"})
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    valid = bool(re.fullmatch(r"[1-9]\d{5}", pincode))
    return {"pincode": pincode, "valid": valid, "serviceable": valid and pincode in _SERVICEABLE}


@app.post("/v1/sandbox/ndr")
async def create_ndr(request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    reason = str(body.get("reason_code") or "CUSTOMER_NOT_REACHABLE").upper()
    if reason not in _REASONS:
        reason = "CUSTOMER_NOT_REACHABLE"
    lang = str(body.get("language") or "en")
    name = str(body.get("customer_name") or "Test Customer")
    with _LOCK:
        _COUNTER["awb"] += 1
        _COUNTER["ndr"] += 1
        suffix = secrets.token_hex(3).upper()
        awb = f"DLVFAKE{_COUNTER['awb']:04d}{suffix}"
        ndr_id = f"NDRFAKE{_COUNTER['ndr']:04d}{suffix}"
        now = _now_iso()
        event = {
            "ndr_id": ndr_id,
            "awb": awb,
            "brand": "Wakefit",
            "reason_code": reason,
            "courier_remark": _REMARKS[reason],
            "attempt_no": 2,
            "attempted_at": now,
            "payment_mode": "COD",
            "cod_amount": 399,
            "customer": {"name": name, "phone": "9167021521", "preferred_language": lang},
            "address": {"line1": "108, Civil Lines", "city": "Mumbai", "pincode": "400013"},
            "items": [{"sku": "SKU8413", "name": "Kurta", "qty": 1}],
        }
        tenant["events"].append(event)  # the real TMS adds new NDRs at the end
        tenant["shipments"][awb] = {
            "awb": awb,
            "brand": "Wakefit",
            "status": "NDR",
            "payment_mode": "COD",
            "cod_amount": 399,
            "address": dict(event["address"]),
            "next_attempt": None,
            "opted_out": False,
            "payment_link": None,
            "timeline": [{"at": now, "event": "DELIVERY_FAILED", "detail": reason}],
        }
    return JSONResponse(_event_view(tenant, event), status_code=201)


def _write_guards(ship: dict[str, Any]) -> JSONResponse | None:
    if ship.get("opted_out"):
        return _err(409, "OPTED_OUT", "Customer opted out of messages")
    return None


@app.post("/v1/shipments/{awb}/reattempt")
async def reattempt(awb: str, request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    def apply():
        with _LOCK:
            ship = tenant["shipments"].get(awb)
            if not ship:
                return 404, {"error": {"code": "NOT_FOUND", "message": "Shipment not found"}}
            if ship.get("opted_out"):
                return 409, {"error": {"code": "OPTED_OUT", "message": "Customer opted out of messages"}}
            try:
                d = date.fromisoformat(str(body.get("date") or ""))
            except ValueError:
                return 422, {"error": {"code": "BAD_DATE", "message": "date must be YYYY-MM-DD"}}
            slot = body.get("slot")
            if slot not in {"morning", "afternoon", "evening"}:
                return 422, {"error": {"code": "BAD_SLOT", "message": "slot must be morning, afternoon or evening"}}
            today = _today_ist()
            if d < today or d > today + timedelta(days=3):
                return 422, {"error": {"code": "BAD_DATE", "message": f"date must be between {today} and {today + timedelta(days=3)}"}}
            if d.weekday() == 6:
                return 422, {"error": {"code": "SUNDAY", "message": "No deliveries on Sunday"}}
            ship["status"] = "REATTEMPT_SCHEDULED"
            ship["next_attempt"] = {"date": d.isoformat(), "slot": slot}
            ship["timeline"].append(
                {"at": _now_iso(), "event": "REATTEMPT_SCHEDULED", "detail": f"{d.isoformat()} {slot}: {body.get('note') or ''}".strip()}
            )
            return 200, _shipment_view(ship)

    return _apply_idem(tenant, request, body, apply)


@app.post("/v1/shipments/{awb}/address")
async def update_address(awb: str, request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    def apply():
        with _LOCK:
            ship = tenant["shipments"].get(awb)
            if not ship:
                return 404, {"error": {"code": "NOT_FOUND", "message": "Shipment not found"}}
            if ship.get("opted_out"):
                return 409, {"error": {"code": "OPTED_OUT", "message": "Customer opted out of messages"}}
            pin = str(body.get("pincode") or "")
            if not re.fullmatch(r"[1-9]\d{5}", pin):
                return 422, {"error": {"code": "BAD_PINCODE", "message": "pincode must be 6 digits"}}
            if pin not in _SERVICEABLE:
                return 422, {"error": {"code": "NOT_SERVICEABLE", "message": "We do not deliver to this pincode"}}
            if not str(body.get("line1") or "").strip():
                return 422, {"error": {"code": "BAD_ADDRESS", "message": "line1 is required"}}
            ship["address"] = {
                "line1": str(body.get("line1")).strip(),
                "landmark": (str(body.get("landmark")).strip() if body.get("landmark") else None),
                "city": str(body.get("city") or ship["address"].get("city") or "").strip(),
                "pincode": pin,
            }
            ship["timeline"].append(
                {"at": _now_iso(), "event": "ADDRESS_UPDATED", "detail": f"{ship['address']['line1']}, {pin}"}
            )
            return 200, _shipment_view(ship)

    return _apply_idem(tenant, request, body, apply)


@app.post("/v1/shipments/{awb}/payment-mode")
async def payment_mode(awb: str, request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    def apply():
        with _LOCK:
            ship = tenant["shipments"].get(awb)
            if not ship:
                return 404, {"error": {"code": "NOT_FOUND", "message": "Shipment not found"}}
            if ship.get("opted_out"):
                return 409, {"error": {"code": "OPTED_OUT", "message": "Customer opted out of messages"}}
            if body.get("mode") != "prepaid":
                return 422, {"error": {"code": "BAD_MODE", "message": "mode must be prepaid"}}
            ship["payment_mode"] = "PREPAID_PENDING"
            if not ship.get("payment_link"):
                ship["payment_link"] = f"https://pay.dellivery.example/{awb}"
                ship["timeline"].append({"at": _now_iso(), "event": "PAYMENT_LINK_SENT", "detail": ship["payment_link"]})
            return 200, _shipment_view(ship)

    return _apply_idem(tenant, request, body, apply)


@app.post("/v1/shipments/{awb}/rto")
async def rto(awb: str, request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    def apply():
        with _LOCK:
            ship = tenant["shipments"].get(awb)
            if not ship:
                return 404, {"error": {"code": "NOT_FOUND", "message": "Shipment not found"}}
            if ship.get("opted_out"):
                return 409, {"error": {"code": "OPTED_OUT", "message": "Customer opted out of messages"}}
            ship["status"] = "RTO_CONFIRMED"
            ship["timeline"].append({"at": _now_iso(), "event": "RTO_CONFIRMED", "detail": str(body.get("reason") or "")})
            return 200, _shipment_view(ship)

    return _apply_idem(tenant, request, body, apply)


@app.post("/v1/shipments/{awb}/opt-out")
async def opt_out(awb: str, request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass

    def apply():
        with _LOCK:
            ship = tenant["shipments"].get(awb)
            if not ship:
                return 404, {"error": {"code": "NOT_FOUND", "message": "Shipment not found"}}
            ship["opted_out"] = True
            if not any(ev.get("event") == "OPTED_OUT" for ev in ship["timeline"]):
                ship["timeline"].append({"at": _now_iso(), "event": "CUSTOMER_OPTED_OUT", "detail": "Customer opted out"})
            return 200, _shipment_view(ship)

    return _apply_idem(tenant, request, body, apply)


@app.post("/v1/webhooks")
async def register_webhook(request: Request):
    token, tenant = _auth(request)
    if not tenant:
        return _err(401, "UNAUTHORIZED", "Missing or invalid API key")
    return {"ok": True, "url": "registered-in-fake"}


# ---------------------------------------------------------------------------
# Admin controls (never exposed to the app; used by tests/scripts)
# ---------------------------------------------------------------------------


@app.post("/__admin/fault")
async def admin_fault(request: Request):
    body = await request.json()
    with _LOCK:
        _FAULT["mode"] = str(body.get("mode") or "none")
        _FAULT["count"] = int(body.get("count") or 0)
    return {"ok": True, "mode": _FAULT["mode"], "count": _FAULT["count"]}


@app.post("/__admin/reset")
def admin_reset():
    with _LOCK:
        _FAULT["mode"] = "none"
        _FAULT["count"] = 0
        _RPM_LOG.clear()
        for tenant in _TENANTS.values():
            tenant["idempotency"].clear()
            for ship in tenant["shipments"].values():
                ship["status"] = "NDR"
                ship["next_attempt"] = None
                ship["opted_out"] = False
                ship["payment_mode"] = "COD"
                ship["payment_link"] = None
                ship["timeline"] = ship["timeline"][:1]
    return {"ok": True}


@app.get("/__admin/state")
def admin_state():
    with _LOCK:
        return {
            "tenants": len(_TENANTS),
            "fault": dict(_FAULT),
            "shipments": {tid: t["shipments"] for tid, t in _TENANTS.items()},
        }


@app.post("/__admin/tenant")
async def admin_tenant(request: Request):
    """Create a tenant with exactly the shipments a test/eval dataset asks for.

    Body: {"name": "...", "items": [{"awb", "brand", "reason_code", "language", "city", "pincode"}]}
    Each item becomes an open NDR shipment at attempts=2, COD. This is how the local
    eval harness gives the app AWBs that line up with a dataset; the hosted sandbox
    tenant already contains real shipments with its own AWBs.
    """
    body = await request.json()
    name = str(body.get("name") or "admin-tenant")
    items = [it for it in (body.get("items") or []) if isinstance(it, dict) and it.get("awb")]
    tenant = _new_tenant(name, seed=False)
    with _LOCK:
        now = _now_iso()
        for idx, it in enumerate(items, start=1):
            awb = str(it["awb"])
            reason = str(it.get("reason_code") or "CUSTOMER_NOT_REACHABLE").upper()
            if reason not in _REASONS:
                reason = "CUSTOMER_NOT_REACHABLE"
            lang = str(it.get("language") or "en")
            city = str(it.get("city") or "Mumbai")
            pincode = str(it.get("pincode") or "400013")
            brand = str(it.get("brand") or "Wakefit")
            customer_name = str(it.get("customer_name") or "Test Customer")
            event = {
                "ndr_id": f"NDR{tenant['tenant_id'][-4:].upper()}{idx:05d}",
                "awb": awb,
                "brand": brand,
                "reason_code": reason,
                "courier_remark": _REMARKS[reason],
                "attempt_no": 2,
                "attempted_at": now,
                "payment_mode": "COD",
                "cod_amount": int(it.get("cod_amount") or 399),
                "customer": {"name": customer_name, "phone": "9167021521", "preferred_language": lang},
                "address": {"line1": str(it.get("line1") or "108, Civil Lines"), "city": city, "pincode": pincode},
                "items": [{"sku": "SKU8413", "name": "Item", "qty": 1}],
            }
            tenant["events"].append(event)
            tenant["shipments"][awb] = {
                "awb": awb,
                "brand": brand,
                "status": "NDR",
                "payment_mode": "COD",
                "cod_amount": int(it.get("cod_amount") or 399),
                "address": dict(event["address"]),
                "next_attempt": None,
                "opted_out": False,
                "payment_link": None,
                "_full": True,
                "timeline": [{"at": now, "event": "DELIVERY_FAILED", "detail": reason}],
            }
    return JSONResponse(
        {"tenant_id": tenant["tenant_id"], "api_key": tenant["api_key"], "count": len(items), "awbs": [str(it["awb"]) for it in items]},
        status_code=201,
    )


@app.get("/__admin/tenant/{tenant_id}/shipment/{awb}")
def admin_shipment(tenant_id: str, awb: str):
    with _LOCK:
        tenant = _TENANTS.get(tenant_id)
        if not tenant:
            return _err(404, "NOT_FOUND", "Tenant not found")
        ship = tenant["shipments"].get(awb)
        if not ship:
            return _err(404, "NOT_FOUND", "Shipment not found")
        return {"awb": awb, **{k: v for k, v in ship.items() if k != "awb"}}
