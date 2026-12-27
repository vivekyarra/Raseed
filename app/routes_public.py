"""Pages without a login: landing, sign-in, customer chat, browser call, try-it page, health."""
from __future__ import annotations

import hmac
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from . import __version__
from .brands import brand_config
from .config import get_settings
from .conversation import StartError, handle_inbound, start_conversation
from .db import get_setting
from .models import Case, Message, Outbox
from .receipt import build_receipt
from .reminders import ops_client
from .security import chat_token, get_logger, iso, utcnow, verify_chat_token
from .tms import TmsRateLimitWait
from .routes_eval import EvalMessageIn
from .web import LANGUAGE_NAMES, COOKIE_NAME, base_ctx, current_user, get_db, rate_ok, render_template, safe_next, set_cookie

log = get_logger()
router = APIRouter()


@router.get("/health")
def health(db: Session = Depends(get_db)) -> JSONResponse:
    s = get_settings()
    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    llm = "gemini" if s.gemini_api_key else "rules_only"
    return JSONResponse(
        {
            "ok": db_ok,
            "version": __version__,
            "time": iso(utcnow()),
            "db": "ok" if db_ok else "error",
            "db_backend": s.database_backend,
            "tms_base_url": s.tms_base_url,
            "tms_configured": bool(s.tms_api_key or get_setting(db, "tms_api_key_enc", "")),
            "eval_enabled": bool(s.eval_enabled),
            "llm_reader": llm,
            "break_switch": bool(s.enable_break_switch),
        }
    )


@router.get("/", response_class=HTMLResponse)
def landing(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    # Show the most recent verified re-attempt receipt as the front-page example.
    example_case = db.execute(
        select(Case)
        .join(Outbox, Outbox.case_id == Case.id)
        .where(Case.mode.in_(("ops", "pilot")), Outbox.action == "reattempt", Outbox.state == "verified")
        .order_by(Outbox.verified_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if example_case is None:
        example_case = db.execute(
            select(Case).where(Case.mode.in_(("ops", "pilot"))).order_by(Case.created_at.desc()).limit(1)
        ).scalar_one_or_none()
    example = build_receipt(db, example_case) if example_case is not None else None
    return render_template(
        "landing.html",
        base_ctx(request, example=example, example_case=example_case, steps=(example or {}).get("steps", [])),
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/console") -> HTMLResponse:
    if current_user(request) is not None:
        return RedirectResponse(safe_next(next), status_code=303)
    return render_template("login.html", base_ctx(request, next=safe_next(next), error=None))


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
    next: str = Form(default="/console"),
) -> Response:
    s = get_settings()
    role: str | None = None
    if hmac.compare_digest(username.strip(), s.ops_username) and hmac.compare_digest(password, s.ops_password):
        role = "ops"
    elif hmac.compare_digest(username.strip(), s.demo_username) and hmac.compare_digest(password, s.demo_password):
        role = "demo"
    if role is None:
        return render_template(
            "login.html",
            base_ctx(request, next=safe_next(next), error="Wrong username or password."),
            status_code=401,
        )
    resp = RedirectResponse(safe_next(next), status_code=303)
    set_cookie(resp, username.strip(), role)
    return resp


@router.post("/login/demo")
def login_demo(request: Request) -> Response:
    s = get_settings()
    resp = RedirectResponse("/console", status_code=303)
    set_cookie(resp, s.demo_username, "demo")
    return resp


@router.post("/logout")
def logout() -> Response:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


def _case_from_token(token: str, db: Session) -> Case | None:
    if not token or "." not in token:
        return None
    case_id, sig = token.rsplit(".", 1)
    if not verify_chat_token(case_id, sig):
        return None
    return db.get(Case, case_id)


def _chat_payload(db: Session, case: Case, *, after: datetime | None = None) -> dict[str, Any]:
    rows = list(
        db.execute(
            select(Message)
            .where(Message.case_id == case.id, Message.role.in_(("customer", "agent", "operator")))
            .order_by(Message.created_at.asc(), Message.id.asc())
        ).scalars()
    )
    if after is not None:
        rows = [m for m in rows if m.created_at and m.created_at > after]
    return {
        "case_id": case.id,
        "brand": case.brand or "Dellivery",
        "brand_signature": brand_config(case.brand).signature or f"Team {case.brand or 'Dellivery'}",
        "language": case.language,
        "language_name": LANGUAGE_NAMES.get(case.language, case.language),
        "state": case.state,
        "opted_out": bool(case.is_opted_out if hasattr(case, "is_opted_out") else case.opt_out_flag or case.state == "opted_out"),
        "messages": [
            {"id": m.id, "role": m.role, "text": m.text, "language": m.language, "at": iso(m.created_at) or ""}
            for m in rows
        ],
    }


@router.get("/chat/{token}", response_class=HTMLResponse)
def chat_page(token: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    case = _case_from_token(token, db)
    if case is None:
        return render_template("chat_missing.html", base_ctx(request), status_code=404)
    return render_template(
        "chat.html",
        base_ctx(
            request,
            token=token,
            case=case,
            brand=brand_config(case.brand),
            language_name=LANGUAGE_NAMES.get(case.language, case.language),
        ),
    )


@router.get("/api/chat/{token}")
def chat_history(token: str, after: str | None = None, db: Session = Depends(get_db)) -> JSONResponse:
    case = _case_from_token(token, db)
    if case is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    after_dt = None
    if after:
        from .security import parse_iso

        after_dt = parse_iso(after)
    return JSONResponse(_chat_payload(db, case, after=after_dt))


@router.post("/api/chat/{token}/messages")
def chat_send(token: str, payload: EvalMessageIn, db: Session = Depends(get_db)) -> JSONResponse:
    case = _case_from_token(token, db)
    if case is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a message first.")
    if len(text) > 2000:
        raise HTTPException(status_code=422, detail="That message is too long.")
    if not rate_ok(db, f"chat:{case.id}", 40, 600):
        raise HTTPException(status_code=429, detail="Too many messages in a short time. Please wait a minute.")
    try:
        msgs = handle_inbound(db, case, text, channel="chat")
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The delivery system is busy for a moment. Please try again.")
    except Exception as exc:
        db.rollback()
        log.warning("chat_send_failed case=%s error=%s", case.id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Something went wrong; please try again.")
    return JSONResponse(
        {
            "messages": [
                {"id": m.id, "role": m.role, "text": m.text, "language": m.language, "at": iso(m.created_at) or ""}
                for m in msgs
            ]
        }
    )


@router.get("/voice/{token}", response_class=HTMLResponse)
def voice_page(token: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    case = _case_from_token(token, db)
    if case is None:
        return render_template("chat_missing.html", base_ctx(request), status_code=404)
    s = get_settings()
    return render_template(
        "voice.html",
        base_ctx(
            request,
            token=token,
            case=case,
            brand=brand_config(case.brand),
            language_name=LANGUAGE_NAMES.get(case.language, case.language),
            twilio_configured=bool(s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number),
        ),
    )


class SandboxIn(BaseModel):
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str = "en"
    customer_name: str = "Test Customer"


def _create_sandbox_case(
    db: Session,
    *,
    reason_code: str,
    language: str,
    customer_name: str,
    mode: str = "ops",
    source: str = "play",
) -> tuple[Case | None, str | None]:
    s = get_settings()
    if not s.enable_sandbox_tools:
        return None, "Sandbox tools are disabled on this deployment."
    client = ops_client(db)
    if client is None:
        return None, "No TMS API key is configured, so a sandbox parcel cannot be created right now."
    reason = reason_code if reason_code in REASONS else "CUSTOMER_NOT_REACHABLE"
    lang = language if language in LANGUAGE_NAMES else "en"
    name = (customer_name or "Test Customer").strip()[:60] or "Test Customer"
    res = client.create_sandbox_ndr(reason, lang, name)
    if not res.ok or not isinstance(res.data, dict) or not res.data.get("awb"):
        log.warning("sandbox_create_failed status=%s error=%s", res.status, res.error_text()[:120])
        return None, f"The TMS did not create a sandbox parcel ({res.error_text()[:120]})."
    ndr = res.data
    awb = str(ndr["awb"])
    try:
        case = start_conversation(
            db,
            awb=awb,
            mode=mode,
            client=client,
            tenant_id=client.tenant_id,
            source=source,
            ndr=ndr if ndr.get("reason_code") else None,
            brand=str(ndr.get("brand") or "") or None,
            preferred_language=lang,
            customer_name=name,
            customer_phone=str((ndr.get("customer") or {}).get("phone") or "") or None,
        )
    except StartError as exc:
        return None, exc.message
    return case, None


@router.get("/play", response_class=HTMLResponse)
def play_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    s = get_settings()
    tms_ready = bool(ops_client(db)) and s.enable_sandbox_tools
    return render_template(
        "play.html",
        base_ctx(request, reasons=REASONS, languages=LANGUAGE_OPTIONS, tms_ready=tms_ready, error=None, case=None, token=None),
    )


@router.post("/api/play/start")
def play_start(request: Request, payload: SandboxIn, db: Session = Depends(get_db)) -> JSONResponse:
    ip = request.client.host if request.client else "unknown"
    if not rate_ok(db, f"play:{ip}", 8, 600):
        raise HTTPException(status_code=429, detail="Too many test parcels from this address. Please wait a few minutes.")
    case, err = _create_sandbox_case(
        db,
        reason_code=payload.reason_code,
        language=payload.language,
        customer_name=payload.customer_name or "Test Customer",
    )
    if err or case is None:
        raise HTTPException(status_code=503, detail=err or "Could not create a test parcel.")
    token = chat_token(case.id)
    return JSONResponse(
        {
            "ok": True,
            "case_id": case.id,
            "awb": case.awb,
            "chat_url": f"/chat/{token}",
            "voice_url": f"/voice/{token}",
        }
    )
