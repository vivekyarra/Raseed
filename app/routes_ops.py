"""Desk actions as JSON, plus the scheduled job and the TMS webhook."""
from __future__ import annotations

import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .auditor import resolve_finding, run_audit
from .config import get_settings
from .corrections import CorrectionError, correct_booking
from .db import SessionLocal, append_event, get_setting, jdump, set_setting
from .messaging import deliver_agent_message, is_opted_out, schedule_followups
from .models import Case
from .outbox import recover_open_outboxes
from .receipt import refresh_from_tms, refresh_receipt
from .reminders import cron_state, ingest_ndr_page, ingest_webhook, ops_client, run_cron_tick
from .security import get_logger, iso, log_event, utcnow
from .tms import TmsRateLimitWait
from .routes_console import _case_detail, query_cases
from .web import get_db, require_ops_api, require_user_api

log = get_logger()
router = APIRouter()


@router.get("/api/ops/cases")
def ops_cases(
    mode: str = "ops",
    bucket: str = "all",
    reason: str = "",
    brand: str = "",
    q: str = "",
    limit: int = 200,
    user: dict[str, Any] = Depends(require_user_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    rows = query_cases(db, mode=mode, bucket=bucket, reason=reason, brand=brand, q=q, limit=limit)
    for r in rows:
        r["updated_at"] = iso(r["updated_at"])
        r["created_at"] = iso(r["created_at"])
    return JSONResponse({"cases": rows, "counts": _bucket_counts(db, mode if mode in {"ops", "pilot", "all"} else "ops")})


@router.get("/api/ops/cases/{case_id}")
def ops_case_detail(
    case_id: str,
    reveal: int = 0,
    user: dict[str, Any] = Depends(require_user_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    return JSONResponse(_case_detail(db, case, user, reveal=bool(reveal)))


def _safe_receipt(db: Session, case: Case) -> None:
    try:
        refresh_receipt(db, case)
    except Exception as exc:  # receipt trouble must never break a console action
        log.warning("receipt_refresh_failed case=%s error=%s", case.id, type(exc).__name__)


@router.post("/api/ops/cases/{case_id}/takeover")
def ops_takeover(case_id: str, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    if case.state == "opted_out" or case.opt_out_flag:
        raise HTTPException(status_code=409, detail="Customer opted out; there is nothing to take over.")
    case.human_hold = True
    case.human_owner = user["username"]
    case.reminder_due_at = None
    case.handoff_due_at = None
    append_event(
        db,
        case.id,
        "takeover",
        f"{user['username']} took over the chat; the agent is silent while a human holds it",
        awb=case.awb,
        tenant_id=case.tenant_id,
        actor=user["username"],
    )
    db.commit()
    _safe_receipt(db, case)
    db.commit()
    return JSONResponse({"ok": True, "detail": _case_detail(db, case, user)})


@router.post("/api/ops/cases/{case_id}/handback")
def ops_handback(case_id: str, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    case.human_hold = False
    case.human_owner = None
    if case.state == "needs_human":
        case.state = "open"
        case.needs_human = False
        case.escalation_reason = None
    if case.state == "open" and not case.opt_out_flag and not case.holdout:
        schedule_followups(db, case)
    append_event(
        db,
        case.id,
        "handback",
        f"{user['username']} handed the chat back to the agent",
        awb=case.awb,
        tenant_id=case.tenant_id,
        actor=user["username"],
    )
    db.commit()
    _safe_receipt(db, case)
    db.commit()
    return JSONResponse({"ok": True, "detail": _case_detail(db, case, user)})


class OperatorMessageIn(BaseModel):
    text: str = Field(default="", max_length=2000)


@router.post("/api/ops/cases/{case_id}/messages")
def ops_send_message(
    case_id: str,
    payload: OperatorMessageIn,
    user: dict[str, Any] = Depends(require_ops_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a reply first.")
    if is_opted_out(db, case):
        raise HTTPException(status_code=409, detail="Customer opted out (STOP). No messages are allowed, ever.")
    if not (case.human_hold or case.needs_human or case.state == "needs_human"):
        raise HTTPException(status_code=409, detail="Take over the chat first so the agent and the human do not both reply.")
    if not case.human_hold:
        case.human_hold = True
        case.human_owner = user["username"]
    if case.state == "needs_human":
        case.state = "open"
        case.needs_human = False
        case.escalation_reason = None
    msg = deliver_agent_message(
        db,
        case,
        text,
        language=case.language,
        channel="chat",
        author="operator",
        meta={"kind": "operator_reply", "by": user["username"]},
        schedule=False,
    )
    if msg is None:
        raise HTTPException(status_code=409, detail="Message was not sent because the customer opted out.")
    append_event(
        db,
        case.id,
        "operator_reply",
        f"{user['username']} replied to the customer",
        awb=case.awb,
        tenant_id=case.tenant_id,
        actor=user["username"],
        message_id=msg.id,
    )
    db.commit()
    _safe_receipt(db, case)
    db.commit()
    return JSONResponse({"ok": True, "detail": _case_detail(db, case, user)})


@router.post("/api/ops/cases/{case_id}/refresh")
def ops_refresh(case_id: str, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    receipt, error = refresh_from_tms(db, case, actor=user["username"])
    db.commit()
    return JSONResponse({"ok": error is None, "error": error, "detail": _case_detail(db, case, user)})


class CorrectionIn(BaseModel):
    action: str = ""
    date: str = ""
    slot: str = ""
    line1: str = ""
    landmark: str = ""
    city: str = ""
    pincode: str = ""
    reason: str = ""
    note: str = ""


@router.post("/api/ops/cases/{case_id}/correct")
def ops_correct(
    case_id: str,
    payload: CorrectionIn,
    user: dict[str, Any] = Depends(require_ops_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    if case.holdout:
        raise HTTPException(status_code=409, detail="Holdout cases are not touched by the agent; there is no booking to correct here.")
    try:
        result = correct_booking(db, case, action=payload.action, data=payload.model_dump(), actor=user["username"])
    except CorrectionError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TmsRateLimitWait:
        db.rollback()
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; nothing was sent. Try again in a minute.")
    except Exception as exc:
        db.rollback()
        log.warning("correction_failed case=%s error=%s", case.id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="The correction could not be completed. Nothing was retried automatically; check the receipt.")
    db.refresh(case)
    return JSONResponse(
        {
            "ok": bool(result.get("ok")),
            "noop": bool(result.get("noop")),
            "state": result.get("state"),
            "outbox_id": result.get("outbox_id"),
            "message": result.get("message"),
            "detail": _case_detail(db, case, user),
        },
        status_code=200,
    )


class AuditRunIn(BaseModel):
    limit: int = Field(default=40, ge=1, le=120)


@router.post("/api/ops/audits/run")
def ops_audit_run(payload: AuditRunIn | None = None, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    client = ops_client(db)
    if client is None:
        raise HTTPException(status_code=503, detail="No TMS API key is configured, so the auditor cannot read any shipment.")
    try:
        result = run_audit(db, client, limit=(payload.limit if payload else 40))
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; try the audit again in a minute.")
    set_setting(db, "audit_last_run", jdump({**result, "by": user["username"]}))
    db.commit()
    log_event(
        "audit_run",
        checked=result["checked"],
        new=result["new"],
        resolved=result["resolved"],
        open=result["open"],
        tenant_id=client.tenant_id,
        actor=user["username"],
    )
    return JSONResponse(result)


@router.post("/api/ops/audits/{finding_id}/resolve")
def ops_audit_resolve(finding_id: str, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    if not resolve_finding(db, finding_id):
        raise HTTPException(status_code=404, detail="Finding not found")
    return JSONResponse({"ok": True})


class BreakIn(BaseModel):
    mode: str = "drop_reply"


@router.post("/api/ops/break/arm")
def ops_break_arm(payload: BreakIn, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    if not get_settings().enable_break_switch:
        raise HTTPException(status_code=400, detail="The break switch is disabled on this deployment.")
    mode = (payload.mode or "").strip()
    if mode not in {"drop_reply", "fail_503", "stale_200"}:
        raise HTTPException(status_code=422, detail="Mode must be drop_reply, fail_503 or stale_200.")
    set_setting(db, "break_mode", mode)
    set_setting(db, "break_armed", "1")
    set_setting(db, "break_armed_by", f"{user['username']}@{iso(utcnow())}")
    db.commit()
    return JSONResponse({"ok": True, "armed": True, "mode": mode, "message": f"Armed: the next eligible TMS write will get '{mode}'. It disarms itself after one use."})


@router.post("/api/ops/break/disarm")
def ops_break_disarm(user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    set_setting(db, "break_armed", "0")
    set_setting(db, "break_mode", "none")
    db.commit()
    return JSONResponse({"ok": True, "armed": False})


@router.get("/api/ops/break/state")
def ops_break_state(user: dict[str, Any] = Depends(require_user_api), db: Session = Depends(get_db)) -> JSONResponse:
    arm = get_setting(db, "break_armed", "0") == "1"
    if arm and not get_settings().enable_break_switch:
        arm = False
    return JSONResponse({"armed": arm, "mode": get_setting(db, "break_mode", "none") if arm else "none"})


class CronTickIn(BaseModel):
    poll: bool = False
    recover: bool = True
    followups: bool = True
    mode: str = "ops"
    max_new: int | None = Field(default=None, ge=1, le=60)


@router.post("/api/ops/cron/tick")
def ops_cron_tick(payload: CronTickIn | None = None, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    p = payload or CronTickIn()
    summary = run_cron_tick(db, poll=p.poll, recover=p.recover, followups=p.followups, mode=(p.mode if p.mode in {"ops", "pilot"} else "ops"), max_new=p.max_new, include_backlog=True)
    return JSONResponse({"ok": True, "summary": summary, "cron": cron_state(db)})


@router.post("/api/ops/poll")
def ops_poll(user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    client = ops_client(db)
    if client is None:
        raise HTTPException(status_code=503, detail="No TMS API key is configured, so there is nothing to poll.")
    try:
        result = ingest_ndr_page(db, client, mode="ops", source="manual")
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; try polling again in a minute.")
    return JSONResponse({"ok": True, "poll": result})


class RecoverIn(BaseModel):
    case_id: str = ""


@router.post("/api/ops/recover")
def ops_recover(payload: RecoverIn | None = None, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    case_id = (payload.case_id if payload else "") or None
    if case_id:
        case = db.get(Case, case_id)
        if case is None or case.mode == "eval":
            raise HTTPException(status_code=404, detail="Case not found")
        results = recover_open_outboxes(db, case_id=case_id)
    else:
        results = recover_open_outboxes(db)
    return JSONResponse({"ok": True, "recovered": results})


def _secret_ok(request: Request, header: str = "x-cron-secret") -> bool:
    expected = get_settings().cron_secret or ""
    given = request.headers.get(header) or ""
    if not given:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
    return bool(expected) and bool(given) and hmac.compare_digest(given, expected)


@router.post("/api/cron/tick")
async def cron_tick(request: Request) -> JSONResponse:
    if not _secret_ok(request):
        raise HTTPException(status_code=401, detail="Invalid cron secret")
    body: dict[str, Any] = {}
    try:
        raw = await request.body()
        if raw:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                body = parsed
    except Exception:
        body = {}
    mode = str(body.get("mode") or request.query_params.get("mode") or "ops")
    mode = mode if mode in {"ops", "pilot"} else "ops"
    with SessionLocal() as db:
        summary = run_cron_tick(
            db,
            poll=bool(body.get("poll", True)),
            recover=bool(body.get("recover", True)),
            followups=bool(body.get("followups", True)),
            mode=mode,
            max_new=int(body["max_new"]) if str(body.get("max_new", "")).isdigit() else None,
        )
        return JSONResponse({"ok": True, "summary": summary})


@router.post("/api/webhook/tms")
async def webhook_tms(request: Request) -> JSONResponse:
    # The TMS only lets us register a URL, so the secret can also come as ?secret=...
    given = request.query_params.get("secret") or ""
    if not (_secret_ok(request, "x-webhook-secret") or (given and hmac.compare_digest(given, get_settings().cron_secret))):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Body must be JSON")
    with SessionLocal() as db:
        try:
            result = ingest_webhook(db, payload, mode="ops", source="webhook")
        except TmsRateLimitWait:
            raise HTTPException(status_code=503, detail="TMS busy; retry the webhook shortly")
        return JSONResponse(result)
