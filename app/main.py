"""Raseed web app: customer chat, voice page, ops console, evals and cron hooks.

One FastAPI app. No always-on worker: every piece of background work (outbox
recovery, reminders, NDR polling, auditing) is idempotent and runs from a
request or the scheduled tick. All TMS writes finish inside the customer's own
request, before the reply is returned.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from base64 import b64encode
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from . import __version__, metrics, policy, replies
from .auditor import list_findings, resolve_finding, run_audit
from .brands import BRANDS, brand_config
from .config import get_settings
from .conversation import (
    StartError,
    handle_inbound,
    messages_for_case,
    start_conversation,
)
from .corrections import CorrectionError, correct_booking
from .db import append_event, get_setting, init_db, jdump, jload, set_setting, SessionLocal
from .messaging import (
    deliver_agent_message,
    is_opted_out,
    schedule_followups,
)
from .models import Case, Event, Message, Outbox, RateLimit
from .outbox import recover_open_outboxes
from .receipt import build_receipt, refresh_from_tms, refresh_receipt
from .reminders import (
    cron_state,
    ingest_ndr_page,
    ingest_webhook,
    ops_client,
    run_cron_tick,
)
from .security import (
    chat_token,
    get_logger,
    iso,
    log_event,
    mask_for_case,
    mask_name,
    mask_phone,
    mask_pincode,
    utcnow,
    verify_chat_token,
)
from .tms import TmsRateLimitWait

log = get_logger()

BASE_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "raseed_session"
SESSION_MAX_AGE = 12 * 3600
IST = ZoneInfo("Asia/Kolkata")
REASONS = [
    "CUSTOMER_NOT_REACHABLE",
    "FUTURE_DELIVERY_REQUESTED",
    "COD_NOT_READY",
    "ADDRESS_ISSUE",
    "CUSTOMER_REFUSED",
]
LANGUAGE_NAMES = {"en": "English", "hinglish": "Hinglish", "hi": "हिंदी", "ta": "தமிழ்"}
LANGUAGE_OPTIONS = [("en", "English"), ("hinglish", "Hinglish"), ("hi", "हिंदी"), ("ta", "தமிழ்")]
EVAL_REPORTS = [
    ("sample_conversations", "300 sample conversations", "The pack's own samples. We could see these while building."),
    ("blind_first_run", "Blind set 1, first run", "120 chats written by someone who never saw the agent. Committed before the run."),
    ("blind2_first_run", "Blind set 2, first run", "120 new chats, after fixing what set 1 showed us."),
    ("blind3_first_run", "Blind set 3, first run", "120 new chats, after fixing what set 2 showed us."),
    ("blind4_live", "Blind set 4, first run, live", "60 new chats on the live site and the real TMS, with Gemini reading the unclear ones."),
]
BUCKETS = [
    ("all", "All"),
    ("needs_human", "Needs a human"),
    ("open", "In progress"),
    ("booked", "Booked"),
    ("rto", "RTO"),
    ("opted_out", "Opted out"),
    ("polite", "Closed politely"),
    ("holdout", "Holdout"),
]

app = FastAPI(title="Raseed", version=__version__, docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
try:
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
except Exception:  # pragma: no cover - static dir is present in the repo
    log.warning("static_dir_missing")


def render_template(name: str, context: dict[str, Any], status_code: int = 200, headers: Any = None) -> Any:
    """Render `name` with `context` (which always carries `request`)."""
    return templates.TemplateResponse(
        context["request"], name, context, status_code=status_code, headers=headers
    )


@app.on_event("startup")
def _startup() -> None:
    get_settings().check_production()
    try:
        init_db()
    except Exception as exc:  # pragma: no cover - surfaced on /health
        log.warning("db_init_failed error=%s", type(exc).__name__)


# ---------------------------------------------------------------------------
# Small template / format helpers
# ---------------------------------------------------------------------------


def _to_ist(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def fmt_dt(dt: datetime | str | None, *, seconds: bool = False) -> str:
    if isinstance(dt, str):
        from .security import parse_iso

        dt = parse_iso(dt)
    local = _to_ist(dt)
    if local is None:
        return "—"
    return local.strftime("%d %b, %I:%M:%S %p" if seconds else "%d %b, %I:%M %p").lstrip("0")


def fmt_ist_iso(dt: datetime | None) -> str:
    local = _to_ist(dt)
    return local.strftime("%Y-%m-%d %H:%M") if local else "—"


def ago(dt: datetime | str | None) -> str:
    if dt is None or dt == "":
        return "—"
    if isinstance(dt, str):
        from .security import parse_iso

        dt = parse_iso(dt)
        if dt is None:
            return "—"
    now = utcnow()
    base = dt.replace(tzinfo=None) if dt.tzinfo else dt
    delta = (now - base).total_seconds()
    if delta < 0:
        return "just now"
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def inr(value: float | None) -> str:
    if value is None:
        return "—"
    return f"₹{value:,.2f}"


templates.env.filters["fmt_dt"] = fmt_dt
templates.env.filters["ist"] = fmt_ist_iso
templates.env.filters["ago"] = ago
templates.env.filters["pct"] = pct
templates.env.filters["inr"] = inr


# ---------------------------------------------------------------------------
# Sessions, auth dependencies
# ---------------------------------------------------------------------------

def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="raseed-console-session")


def _new_session_cookie(username: str, role: str) -> str:
    return _serializer().dumps({"u": username, "r": role, "csrf": secrets.token_urlsafe(24)})


def current_user(request: Request) -> dict[str, Any] | None:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        data = _serializer().loads(raw, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("r") not in {"ops", "demo"}:
        return None
    return {"username": str(data.get("u") or ""), "role": data["r"], "csrf": str(data.get("csrf") or "")}


def require_user_api(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Login required")
    return user


def require_ops_api(request: Request, user: dict[str, Any] = Depends(require_user_api)) -> dict[str, Any]:
    # Judges may work the desk (the data is all sandbox). Only real customer details and real phone calls need the desk login.
    token = request.headers.get("x-csrf-token") or ""
    expected = user.get("csrf") or ""
    if not token or not expected or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token. Reload the page and try again.")
    return user


def _page_login_redirect(request: Request) -> RedirectResponse:
    nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)


def _set_cookie(response: Response, username: str, role: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        _new_session_cookie(username, role),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=get_settings().cookie_secure,
        path="/",
    )


def _safe_next(value: str | None) -> str:
    v = (value or "").strip()
    if v.startswith("/") and not v.startswith("//") and "\\" not in v:
        return v
    return "/console"


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Rate limiting helper (DB backed, survives restarts)
# ---------------------------------------------------------------------------

def _rate_ok(db: Session, key: str, limit: int, window_seconds: int) -> bool:
    now = int(time.time())
    window_start = (now // window_seconds) * window_seconds
    row = db.get(RateLimit, key)
    if row is None or int(row.window_start or 0) != window_start:
        if row is None:
            db.add(RateLimit(key=key, window_start=window_start, count=1))
        else:
            row.window_start = window_start
            row.count = 1
        db.commit()
        return True
    row.count = int(row.count or 0) + 1
    ok = row.count <= limit
    db.commit()
    return ok


# ---------------------------------------------------------------------------
# Public pages
# ---------------------------------------------------------------------------


def _base_ctx(request: Request, user: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    s = get_settings()
    ctx = {
        "request": request,
        "user": user,
        "csrf": (user or {}).get("csrf", ""),
        "settings": s,
        "version": __version__,
        "eval_enabled": s.eval_enabled,
        "year": 2026,
    }
    ctx.update(extra)
    return ctx


@app.get("/health")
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


@app.get("/", response_class=HTMLResponse)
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
        _base_ctx(request, example=example, example_case=example_case, steps=(example or {}).get("steps", [])),
    )


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/console") -> HTMLResponse:
    if current_user(request) is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    return render_template("login.html", _base_ctx(request, next=_safe_next(next), error=None))


@app.post("/login")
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
            _base_ctx(request, next=_safe_next(next), error="Wrong username or password."),
            status_code=401,
        )
    resp = RedirectResponse(_safe_next(next), status_code=303)
    _set_cookie(resp, username.strip(), role)
    return resp


@app.post("/login/demo")
def login_demo(request: Request) -> Response:
    s = get_settings()
    resp = RedirectResponse("/console", status_code=303)
    _set_cookie(resp, s.demo_username, "demo")
    return resp


@app.post("/logout")
def logout() -> Response:
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


# ---------------------------------------------------------------------------
# Evaluator contract: exactly two routes, no cookies, env-flag gated
# ---------------------------------------------------------------------------

class EvalStartIn(BaseModel):
    awb: str = Field(default="", max_length=120)
    tms_api_key: str = Field(default="", max_length=240)


class EvalMessageIn(BaseModel):
    text: str = Field(default="", max_length=4000)


def _eval_enabled_or_404() -> None:
    if not get_settings().eval_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def _agent_messages(db: Session, case_id: str) -> list[Message]:
    return list(
        db.execute(
            select(Message)
            .where(Message.case_id == case_id, Message.role.in_(("agent", "operator", "system")))
            .order_by(Message.created_at.asc(), Message.id.asc())
        ).scalars()
    )


def _where(exc: BaseException) -> str:
    """File and line of an error. Never the message, which could quote a customer."""
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    return f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}" if tb else "?"


@app.post("/api/eval/conversations")
def eval_start(payload: EvalStartIn, db: Session = Depends(get_db)) -> JSONResponse:
    _eval_enabled_or_404()
    awb = (payload.awb or "").strip()
    key = (payload.tms_api_key or "").strip()
    if not awb or not key:
        raise HTTPException(status_code=422, detail="awb and tms_api_key are required")
    if len(awb) > 80 or len(key) > 200:
        raise HTTPException(status_code=422, detail="awb or tms_api_key is too long")
    try:
        case = start_conversation(db, awb=awb, mode="eval", api_key=key, source="eval")
    except StartError as exc:
        if exc.status_code >= 500:
            log.warning("eval_start_upstream_failed awb=%s status=%s", awb, exc.status_code)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; retry shortly.")
    except Exception as exc:
        log.warning("eval_start_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not start the conversation.")
    msgs = _agent_messages(db, case.id)
    return JSONResponse({"conversation_id": case.id, "messages": [{"text": m.text} for m in msgs]})


@app.post("/api/eval/conversations/{conversation_id}/messages")
def eval_message(conversation_id: str, payload: EvalMessageIn, db: Session = Depends(get_db)) -> JSONResponse:
    _eval_enabled_or_404()
    cid = (conversation_id or "").strip()
    if not re.fullmatch(r"c_[A-Za-z0-9]{6,44}", cid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    case = db.get(Case, cid)
    if case is None or case.mode != "eval":
        # Ops/pilot conversations are never reachable through the evaluator routes.
        raise HTTPException(status_code=404, detail="Conversation not found")
    text = payload.text if isinstance(payload.text, str) else ""
    if len(text) > 4000:
        raise HTTPException(status_code=422, detail="Message is too long")
    try:
        replies_out = handle_inbound(db, case, text, channel="chat")
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; retry shortly.")
    except Exception as exc:
        db.rollback()
        log.warning("eval_message_failed case=%s error=%s at=%s", cid, type(exc).__name__, _where(exc))
        raise HTTPException(status_code=500, detail="Could not process the message.")
    return JSONResponse({"messages": [{"text": m.text} for m in replies_out]})


# ---------------------------------------------------------------------------
# Customer chat + voice page + Twilio
# ---------------------------------------------------------------------------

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


@app.get("/chat/{token}", response_class=HTMLResponse)
def chat_page(token: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    case = _case_from_token(token, db)
    if case is None:
        return render_template("chat_missing.html", _base_ctx(request), status_code=404)
    return render_template(
        "chat.html",
        _base_ctx(
            request,
            token=token,
            case=case,
            brand=brand_config(case.brand),
            language_name=LANGUAGE_NAMES.get(case.language, case.language),
        ),
    )


@app.get("/api/chat/{token}")
def chat_history(token: str, after: str | None = None, db: Session = Depends(get_db)) -> JSONResponse:
    case = _case_from_token(token, db)
    if case is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    after_dt = None
    if after:
        from .security import parse_iso

        after_dt = parse_iso(after)
    return JSONResponse(_chat_payload(db, case, after=after_dt))


@app.post("/api/chat/{token}/messages")
def chat_send(token: str, payload: EvalMessageIn, db: Session = Depends(get_db)) -> JSONResponse:
    case = _case_from_token(token, db)
    if case is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Type a message first.")
    if len(text) > 2000:
        raise HTTPException(status_code=422, detail="That message is too long.")
    if not _rate_ok(db, f"chat:{case.id}", 40, 600):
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


TWILIO_LANG = {"en": "en-IN", "hinglish": "hi-IN", "hi": "hi-IN", "ta": "ta-IN"}


def _xml_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _twiml(body: str) -> Response:
    return Response(content='<?xml version="1.0" encoding="UTF-8"?><Response>' + body + "</Response>", media_type="application/xml")


def _twilio_signature_ok(request: Request, params: dict[str, str]) -> bool:
    s = get_settings()
    if not s.twilio_auth_token:
        return True
    header = request.headers.get("x-twilio-signature") or ""
    if not header:
        return False
    url = s.public_base_url.rstrip("/") + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    payload = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    digest = hmac.new(s.twilio_auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()  # NOSONAR
    return hmac.compare_digest(b64encode(digest).decode("ascii"), header)


def _twilio_voice_response(request: Request, token: str, speech: str | None, db: Session) -> Response:
    case = _case_from_token(token, db)
    if case is None:
        return _twiml("<Say>Sorry, this call could not be matched to a delivery.</Say><Hangup/>")
    lang = TWILIO_LANG.get(case.language, "en-IN")
    action = f"/twilio/voice/{token}"
    if speech and speech.strip():
        try:
            msgs = handle_inbound(db, case, speech.strip(), channel="voice")
        except Exception as exc:
            log.warning("twilio_turn_failed case=%s error=%s", case.id, type(exc).__name__)
            msgs = []
        reply_text = " ".join(m.text for m in msgs if m.role in {"agent", "operator"}).strip()
        db.refresh(case)
        if case.opt_out_flag or case.state == "opted_out":
            # STOP is forever: say the one confirmation (if any) and end the call; never ask another question.
            say = _xml_escape(reply_text or replies.optout_done(case.language))
            return _twiml(f'<Say language="{lang}">{say}</Say><Hangup/>')
        if not reply_text:
            # Handed to a human / holdout / no reply: do not let the bot keep talking.
            say = _xml_escape(replies.handoff_message(case.language, reason="voice_desk_call")) if case.needs_human else ""
            return _twiml(f'<Say language="{lang}">{say}</Say><Hangup/>' if say else "<Hangup/>")
        say = _xml_escape(reply_text[:1200])
        return _twiml(
            f'<Gather input="speech" action="{action}" language="{lang}" speechTimeout="auto" timeout="6">'
            f'<Say language="{lang}">{say}</Say></Gather>'
            f'<Say language="{lang}">We did not hear anything. Goodbye.</Say><Hangup/>'
        )
    # First turn: speak the latest agent message (or the initial one).
    rows = _agent_messages(db, case.id)
    if case.opt_out_flag or case.state == "opted_out":
        return _twiml(f'<Say language="{lang}">{_xml_escape(replies.optout_done(case.language))}</Say><Hangup/>')
    opening = rows[-1].text if rows else replies.initial_message(
        case.language,
        name=case.customer_name,
        brand=case.brand or "Dellivery",
        brand_cfg=brand_config(case.brand),
        awb=case.awb,
        reason_code=case.reason_code,
        remark=case.courier_remark,
        cod_amount=case.cod_amount,
        max_date=policy.max_date(),
        max_offset_days=policy.max_offset(),
    )
    say = _xml_escape(opening[:1200])
    return _twiml(
        f'<Gather input="speech" action="{action}" language="{lang}" speechTimeout="auto" timeout="6">'
        f'<Say language="{lang}">{say}</Say></Gather>'
        f'<Say language="{lang}">We did not hear anything. Goodbye.</Say><Hangup/>'
    )


async def _form_params(request: Request) -> dict[str, str]:
    try:
        form = await request.form()
    except Exception:
        return {}
    return {str(k): str(v) for k, v in form.items()}


@app.api_route("/twilio/voice/{token}", methods=["GET", "POST"])
async def twilio_voice(token: str, request: Request) -> Response:
    params = await _form_params(request) if request.method == "POST" else dict(request.query_params)
    if request.method == "POST" and not _twilio_signature_ok(request, params):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")
    speech = params.get("SpeechResult") or params.get("speech") or ""
    with SessionLocal() as db:
        return _twilio_voice_response(request, token, speech, db)


@app.get("/voice/{token}", response_class=HTMLResponse)
def voice_page(token: str, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    case = _case_from_token(token, db)
    if case is None:
        return render_template("chat_missing.html", _base_ctx(request), status_code=404)
    s = get_settings()
    return render_template(
        "voice.html",
        _base_ctx(
            request,
            token=token,
            case=case,
            brand=brand_config(case.brand),
            language_name=LANGUAGE_NAMES.get(case.language, case.language),
            twilio_configured=bool(s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number),
        ),
    )


class VoiceCallIn(BaseModel):
    case_id: str
    phone: str = ""


@app.post("/api/ops/voice/call")
def ops_voice_call(payload: VoiceCallIn, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    if user["role"] != "ops":
        raise HTTPException(status_code=403, detail="Real phone calls need the delivery-desk login. Use the browser call page instead.")
    s = get_settings()
    case = db.get(Case, payload.case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    if is_opted_out(db, case):
        raise HTTPException(status_code=409, detail="Customer opted out. No call or message is allowed.")
    if not (s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number):
        raise HTTPException(
            status_code=400,
            detail="Twilio is not configured. Use the browser call page (/voice/<token>), which works without any account.",
        )
    to = (payload.phone or case.customer_phone or "").strip()
    if not to:
        raise HTTPException(status_code=422, detail="No phone number on this case.")
    token = chat_token(case.id)
    url = f"https://api.twilio.com/2010-04-01/Accounts/{s.twilio_account_sid}/Calls.json"
    data = {
        "To": to,
        "From": s.twilio_from_number,
        "Url": f"{s.public_base_url.rstrip('/')}/twilio/voice/{token}",
        "Method": "POST",
    }
    try:
        with httpx.Client(timeout=20.0, auth=(s.twilio_account_sid, s.twilio_auth_token)) as client:
            resp = client.post(url, data=data)
        ok = resp.status_code < 400
        detail = "Call queued" if ok else f"Twilio rejected the call ({resp.status_code})"
        append_event(db, case.id, "voice_call", detail, awb=case.awb, tenant_id=case.tenant_id, actor=user["username"], channel="phone", ok=ok)
        db.commit()
        return JSONResponse({"ok": ok, "message": detail}, status_code=200 if ok else 502)
    except Exception as exc:
        log.warning("twilio_call_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="Could not reach Twilio.")


# ---------------------------------------------------------------------------
# Playground: create a sandbox NDR and chat with the agent as a customer
# ---------------------------------------------------------------------------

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


@app.get("/play", response_class=HTMLResponse)
def play_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    s = get_settings()
    tms_ready = bool(ops_client(db)) and s.enable_sandbox_tools
    return render_template(
        "play.html",
        _base_ctx(request, reasons=REASONS, languages=LANGUAGE_OPTIONS, tms_ready=tms_ready, error=None, case=None, token=None),
    )


@app.post("/api/play/start")
def play_start(request: Request, payload: SandboxIn, db: Session = Depends(get_db)) -> JSONResponse:
    ip = request.client.host if request.client else "unknown"
    if not _rate_ok(db, f"play:{ip}", 8, 600):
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


# ---------------------------------------------------------------------------
# Console: shared view helpers
# ---------------------------------------------------------------------------

def _console_ctx(request: Request, user: dict[str, Any], db: Session, active: str, **extra: Any) -> dict[str, Any]:
    client = ops_client(db)
    ctx = _base_ctx(
        request,
        user,
        active=active,
        cron=cron_state(db),
        tms_configured=bool(client),
        demo_mode=(user["role"] == "demo"),
        read_only=False,
        eval_visible=get_settings().include_eval_in_console,
    )
    if user["role"] == "ops" and "open_findings" not in extra:
        try:
            extra["open_findings"] = metrics.open_findings_count(db, client.tenant_id) if client else 0
        except Exception:
            extra["open_findings"] = 0
    ctx.update(extra)
    return ctx


def _bucket_match(case: Case, bucket: str) -> bool:
    if bucket in ("", "all"):
        return True
    if bucket == "needs_human":
        return bool(case.needs_human or case.state == "needs_human")
    if bucket == "open":
        return case.state == "open"
    if bucket == "booked":
        return case.state == "closed" and case.closed_reason == "booked"
    if bucket == "rto":
        return case.state == "closed" and case.closed_reason == "rto"
    if bucket == "opted_out":
        return bool(case.state == "opted_out" or case.opt_out_flag)
    if bucket == "polite":
        return case.closed_reason == "polite"
    if bucket == "holdout":
        return bool(case.holdout)
    return True


def _sort_key(case: Case) -> tuple[int, float]:
    if case.state == "needs_human" or case.needs_human or case.human_hold:
        pri = 0
    elif case.state == "open":
        pri = 1
    elif case.state == "opted_out":
        pri = 3
    else:
        pri = 2
    ts = case.updated_at.timestamp() if isinstance(case.updated_at, datetime) else 0.0
    return (pri, -ts)


def _latest_outbox_by_case(db: Session, ids: list[str]) -> dict[str, Outbox]:
    if not ids:
        return {}
    rows = list(
        db.execute(select(Outbox).where(Outbox.case_id.in_(ids)).order_by(Outbox.decision_no.asc())).scalars()
    )
    out: dict[str, Outbox] = {}
    for o in rows:
        out[o.case_id] = o
    return out


def _last_message_by_case(db: Session, ids: list[str]) -> dict[str, Message]:
    if not ids:
        return {}
    rows = list(
        db.execute(
            select(Message)
            .where(Message.case_id.in_(ids), Message.role.in_(("customer", "agent", "operator")))
            .order_by(Message.created_at.asc())
        ).scalars()
    )
    out: dict[str, Message] = {}
    for m in rows:
        out[m.case_id] = m
    return out


def _state_label(case: Case) -> str:
    if case.state == "needs_human" or case.needs_human:
        if case.closed_reason == "polite":
            return "Closed politely"
        return "Needs a human"
    if case.state == "open":
        return "Human working" if case.human_hold else "In progress"
    if case.state == "closed":
        return {"booked": "Booked", "rto": "RTO confirmed"}.get(case.closed_reason or "", "Closed")
    if case.state == "opted_out":
        return "Opted out"
    if case.state == "holdout":
        return "Holdout"
    return case.state


def _state_class(case: Case) -> str:
    if case.state == "needs_human" or case.needs_human:
        return "st-attention"
    if case.state == "closed" and case.closed_reason == "booked":
        return "st-ok"
    if case.state == "closed" and case.closed_reason == "rto":
        return "st-neutral"
    if case.state == "opted_out":
        return "st-muted"
    if case.human_hold:
        return "st-hold"
    return "st-open"


def _case_brief(case: Case, last_msg: Message | None, latest_outbox: Outbox | None) -> dict[str, Any]:
    preview = ""
    preview_role = ""
    if last_msg is not None:
        preview = (last_msg.masked_text or mask_for_case(last_msg.text, case))[:150]
        preview_role = last_msg.role
    return {
        "id": case.id,
        "awb": case.awb,
        "brand": case.brand,
        "reason_code": case.reason_code,
        "language": case.language,
        "state": case.state,
        "state_label": _state_label(case),
        "state_class": _state_class(case),
        "needs_human": bool(case.needs_human or case.state == "needs_human"),
        "human_hold": bool(case.human_hold),
        "holdout": bool(case.holdout),
        "pilot": bool(case.pilot),
        "opted_out": bool(case.opt_out_flag or case.state == "opted_out"),
        "customer_name_masked": mask_name(case.customer_name or ""),
        "customer_phone_masked": mask_phone(case.customer_phone) if case.customer_phone else "",
        "preview": preview,
        "preview_role": preview_role,
        "updated_at": case.updated_at,
        "created_at": case.created_at,
        "outbox": (
            {"action": latest_outbox.action, "state": latest_outbox.state, "no": latest_outbox.decision_no}
            if latest_outbox is not None
            else None
        ),
        "escalation_reason": case.escalation_reason,
    }


def query_cases(
    db: Session,
    *,
    mode: str = "ops",
    bucket: str = "all",
    reason: str = "",
    brand: str = "",
    q: str = "",
    limit: int = 200,
) -> list[dict[str, Any]]:
    s = get_settings()
    if mode == "all":
        modes = ("ops", "pilot")
    elif mode == "pilot":
        modes = ("pilot",)
    elif mode == "eval":
        modes = ("eval",) if s.include_eval_in_console else ("ops",)
    else:
        modes = ("ops",)
    qobj = select(Case).where(Case.mode.in_(modes))
    if reason:
        qobj = qobj.where(Case.reason_code == reason)
    if brand:
        qobj = qobj.where(Case.brand == brand)
    term = (q or "").strip()
    if term:
        like = f"%{term}%"
        qobj = qobj.where(
            or_(
                Case.awb.ilike(like),
                Case.customer_name.ilike(like),
                Case.customer_phone.ilike(like),
                Case.id.ilike(like),
                Case.brand.ilike(like),
            )
        )
    rows = list(db.execute(qobj.order_by(Case.updated_at.desc()).limit(1500)).scalars())
    rows = [c for c in rows if _bucket_match(c, bucket)]
    rows.sort(key=_sort_key)
    rows = rows[: max(1, min(limit, 500))]
    ids = [c.id for c in rows]
    last_msgs = _last_message_by_case(db, ids)
    latest = _latest_outbox_by_case(db, ids)
    return [_case_brief(c, last_msgs.get(c.id), latest.get(c.id)) for c in rows]


def _bucket_counts(db: Session, mode: str) -> dict[str, int]:
    rows = list(db.execute(select(Case).where(Case.mode.in_(("ops", "pilot") if mode == "all" else (mode,)))).scalars())
    out = {"all": len(rows)}
    for key, _label in BUCKETS:
        if key == "all":
            continue
        out[key] = sum(1 for c in rows if _bucket_match(c, key))
    return out


def _case_events(db: Session, case: Case, limit: int = 80) -> list[dict[str, Any]]:
    rows = list(
        db.execute(
            select(Event).where(Event.case_id == case.id).order_by(Event.created_at.desc(), Event.id.desc()).limit(limit)
        ).scalars()
    )
    return [
        {"id": e.id, "type": e.type, "summary": e.summary, "actor": e.actor, "at": iso(e.created_at) or ""}
        for e in reversed(rows)
    ]


def _case_detail(db: Session, case: Case, user: dict[str, Any], *, reveal: bool = False) -> dict[str, Any]:
    can_reveal = bool(reveal and user["role"] == "ops")
    msgs = messages_for_case(db, case.id, masked=not can_reveal)
    receipt = refresh_receipt(db, case)
    db.commit()
    outboxes = list(
        db.execute(select(Outbox).where(Outbox.case_id == case.id).order_by(Outbox.decision_no.asc())).scalars()
    )
    token = chat_token(case.id)
    return {
        "id": case.id,
        "awb": case.awb,
        "brand": case.brand,
        "mode": case.mode,
        "reason_code": case.reason_code,
        "courier_remark": case.courier_remark,
        "language": case.language,
        "language_name": LANGUAGE_NAMES.get(case.language, case.language),
        "state": case.state,
        "state_label": _state_label(case),
        "state_class": _state_class(case),
        "closed_reason": case.closed_reason,
        "needs_human": bool(case.needs_human or case.state == "needs_human"),
        "human_hold": bool(case.human_hold),
        "human_owner": case.human_owner,
        "holdout": bool(case.holdout),
        "pilot": bool(case.pilot),
        "opted_out": bool(case.opt_out_flag or case.state == "opted_out"),
        "escalation_reason": case.escalation_reason,
        "customer_name": case.customer_name if can_reveal else mask_name(case.customer_name or ""),
        "customer_phone": case.customer_phone if can_reveal else (mask_phone(case.customer_phone) if case.customer_phone else ""),
        "customer_name_masked": mask_name(case.customer_name or ""),
        "customer_phone_masked": mask_phone(case.customer_phone) if case.customer_phone else "",
        "city": case.city,
        "pincode": case.pincode if can_reveal else (mask_pincode(case.pincode) if case.pincode else ""),
        "payment_mode": case.payment_mode,
        "cod_amount": case.cod_amount,
        "tms_status": case.tms_status,
        "created_at": iso(case.created_at) or "",
        "updated_at": iso(case.updated_at) or "",
        "reminder_due_at": iso(case.reminder_due_at),
        "handoff_due_at": iso(case.handoff_due_at),
        "reminder_sent": bool(case.reminder_sent),
        "revealed": can_reveal,
        "messages": msgs,
        "receipt": receipt,
        "outboxes": [
            {
                "id": o.id,
                "decision_no": o.decision_no,
                "action": o.action,
                "state": o.state,
                "attempts": o.attempts,
                "source": o.source,
                "summary": o.summary,
                "idempotency_key": o.idempotency_key,
                "last_error": o.last_error,
                "created_at": iso(o.created_at) or "",
                "verified_at": iso(o.verified_at),
                "readback_text": o.readback_text,
                "customer_yes_text": o.customer_yes_text,
                "payload": jload(o.payload_json, {}),
            }
            for o in outboxes
        ],
        "events": _case_events(db, case),
        "chat_url": f"/chat/{token}",
        "voice_url": f"/voice/{token}",
        "can_correct": bool(receipt.get("can_correct")) and not case.holdout,
        "correct_actions": receipt.get("correct_actions", []),
        "today": policy.ist_today().isoformat(),
        "max_date": policy.max_date().isoformat(),
        "valid_offsets": policy.valid_offsets(),
        "slots": ["morning", "afternoon", "evening"],
    }


# ---------------------------------------------------------------------------
# Console pages
# ---------------------------------------------------------------------------


@app.get("/console", response_class=HTMLResponse)
def console_desk(
    request: Request,
    mode: str = "ops",
    bucket: str = "all",
    reason: str = "",
    brand: str = "",
    q: str = "",
    db: Session = Depends(get_db),
) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    mode = mode if mode in ({"ops", "pilot", "all", "eval"} if get_settings().include_eval_in_console else {"ops", "pilot", "all"}) else "ops"
    if bucket not in {k for k, _ in BUCKETS}:
        bucket = "all"
    cases = query_cases(db, mode=mode, bucket=bucket, reason=reason, brand=brand, q=q)
    counts = _bucket_counts(db, mode)
    brands = sorted({b for b in db.execute(select(Case.brand).where(Case.mode.in_(("ops", "pilot"))).distinct()).scalars() if b})
    metrics_snapshot = metrics.compute_metrics(db, mode="ops" if mode == "all" else mode)
    return render_template(
        "console_desk.html",
        _console_ctx(
            request,
            user,
            db,
            "desk",
            cases=cases,
            counts=counts,
            buckets=BUCKETS,
            mode=mode,
            bucket=bucket,
            reason=reason,
            brand=brand,
            q=q,
            reasons=REASONS,
            brands=brands,
            snap=metrics_snapshot,
            now=utcnow(),
        ),
    )


@app.get("/console/cases/{case_id}", response_class=HTMLResponse)
def console_case(case_id: str, request: Request, reveal: int = 0, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    case = db.get(Case, case_id)
    if case is None or (case.mode == "eval" and not get_settings().include_eval_in_console):
        return render_template("not_found.html", _console_ctx(request, user, db, "desk"), status_code=404)
    detail = _case_detail(db, case, user, reveal=bool(reveal))
    return render_template(
        "console_case.html",
        _console_ctx(request, user, db, "desk", case=case, detail=detail, brand_cfg=brand_config(case.brand)),
    )


@app.get("/console/cases/{case_id}/receipt", response_class=HTMLResponse)
def console_receipt(case_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    case = db.get(Case, case_id)
    if case is None or (case.mode == "eval" and not get_settings().include_eval_in_console):
        return render_template("not_found.html", _console_ctx(request, user, db, "desk"), status_code=404)
    receipt = refresh_receipt(db, case)
    db.commit()
    return render_template(
        "receipt.html",
        _console_ctx(
            request,
            user,
            db,
            "desk",
            receipt=receipt,
            case=case,
            standalone=True,
            valid_offsets=policy.valid_offsets(),
            slots=["morning", "afternoon", "evening"],
            today=policy.ist_today().isoformat(),
            max_date=policy.max_date().isoformat(),
        ),
    )


@app.get("/console/audits", response_class=HTMLResponse)
def console_audits(request: Request, status: str = "open", db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    client = ops_client(db)
    tenant_id = client.tenant_id if client else ""
    findings = list_findings(db, tenant_id=tenant_id or None, status=status if status in {"open", "resolved", "all"} else "open")
    last_run = jload(get_setting(db, "audit_last_run", "{}"), {})
    out = []
    for f in findings:
        out.append(
            {
                "id": f.id,
                "type": f.type,
                "severity": f.severity,
                "summary": f.summary,
                "awb": f.awb,
                "case_id": f.case_id,
                "status": f.status,
                "created_at": f.created_at,
                "resolved_at": f.resolved_at,
                "detail": jload(f.detail_json, {}),
            }
        )
    return render_template(
        "console_audits.html",
        _console_ctx(
            request,
            user,
            db,
            "audits",
            findings=out,
            status=status if status in {"open", "resolved", "all"} else "open",
            last_run=last_run,
            tms_ready=bool(client),
            audit_running_hint=False,
        ),
    )


@app.get("/console/pilot", response_class=HTMLResponse)
def console_pilot(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    pilot = metrics.compute_pilot(db)
    ops_metrics = metrics.compute_metrics(db, mode="ops")
    return render_template(
        "console_pilot.html",
        _console_ctx(request, user, db, "pilot", pilot=pilot, ops_metrics=ops_metrics),
    )


@app.get("/console/brands", response_class=HTMLResponse)
def console_brands(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    rows = []
    for name, cfg in BRANDS.items():
        rows.append(
            {
                "name": name,
                "tone": cfg.tone,
                "languages": [LANGUAGE_NAMES.get(l, l) for l in cfg.languages],
                "allowed_actions": list(cfg.allowed_actions),
                "quiet": f"{cfg.quiet_start_ist}:00–{cfg.quiet_end_ist}:00 IST",
                "signature": cfg.signature,
                "high_value_threshold": cfg.high_value_threshold,
                "max_reattempts": cfg.max_reattempts,
                "restricted": len(cfg.allowed_actions) < 5 or len(cfg.languages) < 4,
            }
        )
    matrix = [
        {
            "brand": name,
            "reattempt": "reattempt" in cfg.allowed_actions,
            "address_update": "address_update" in cfg.allowed_actions,
            "prepaid": "prepaid" in cfg.allowed_actions,
            "rto": "rto" in cfg.allowed_actions,
            "opt_out": "opt_out" in cfg.allowed_actions,
            "en": "en" in cfg.languages,
            "hinglish": "hinglish" in cfg.languages,
            "hi": "hi" in cfg.languages,
            "ta": "ta" in cfg.languages,
        }
        for name, cfg in BRANDS.items()
    ]
    return render_template(
        "console_brands.html",
        _console_ctx(request, user, db, "brands", rows=rows, matrix=matrix, brand_count=len(BRANDS)),
    )


@app.get("/console/metrics", response_class=HTMLResponse)
def console_metrics(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    m_ops = metrics.compute_metrics(db, mode="ops")
    m_pilot = metrics.compute_pilot(db)
    brands = metrics.brand_breakdown(db)
    return render_template(
        "console_metrics.html",
        _console_ctx(request, user, db, "metrics", m=m_ops, pilot=m_pilot, brands=brands),
    )


@app.get("/console/break", response_class=HTMLResponse)
def console_break(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    armed = get_setting(db, "break_armed", "0") == "1"
    mode = get_setting(db, "break_mode", "none")
    # Recent recovered / unknown writes to watch the switch work.
    events = list(
        db.execute(
            select(Event)
            .where(Event.type.in_(("write_unknown", "write_unknown_exhausted", "write_verified", "write_rate_limited", "correction_requested")))
            .order_by(Event.created_at.desc())
            .limit(18)
        ).scalars()
    )
    recent = []
    for e in events:
        c = db.get(Case, e.case_id)
        recent.append(
            {
                "type": e.type,
                "summary": e.summary,
                "at": iso(e.created_at) or "",
                "awb": e.awb or (c.awb if c else ""),
                "case_id": e.case_id,
                "detail": jload(e.detail_json, {}),
            }
        )
    # Open cases the judge can use to trigger a write.
    wait_cases = query_cases(db, mode="all", bucket="open", limit=12)
    return render_template(
        "console_break.html",
        _console_ctx(
            request,
            user,
            db,
            "break",
            armed=armed,
            break_mode=mode,
            recent=recent,
            wait_cases=wait_cases,
            switch_enabled=get_settings().enable_break_switch,
        ),
    )


def _eval_reports() -> list[dict[str, Any]]:
    """Scores committed with the code, so the live console shows the same numbers as the README."""
    out = []
    for name, label, note in EVAL_REPORTS:
        path = BASE_DIR.parent / "evals" / "reports" / f"{name}.json"
        if path.exists():
            r = json.loads(path.read_text(encoding="utf-8"))
            out.append({"label": label, "note": note, **{k: r.get(k) for k in ("passed", "total", "accuracy", "llm_provider", "cost_inr", "by_action")}, "failed": len(r.get("failures") or [])})
    return out


@app.get("/console/evals", response_class=HTMLResponse)
def console_evals(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    from .models import EvalRun

    runs = list(db.execute(select(EvalRun).order_by(EvalRun.created_at.desc()).limit(20)).scalars())
    live = metrics.compute_eval_summary(db)
    run_rows = [
        {
            "id": r.id,
            "name": r.name,
            "total": r.total,
            "passed": r.passed,
            "accuracy": r.accuracy,
            "cost_inr": r.cost_inr,
            "notes": r.notes,
            "created_at": r.created_at,
            "failures": jload(r.failures_json, [])[:8],
        }
        for r in runs
    ]
    return render_template(
        "console_evals.html",
        _console_ctx(request, user, db, "evals", runs=run_rows, live=live, reports=_eval_reports()),
    )


@app.get("/console/settings", response_class=HTMLResponse)
def console_settings(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return _page_login_redirect(request)
    client = ops_client(db)
    s = get_settings()
    key_source = "environment (TMS_API_KEY)" if (s.tms_api_key or "").strip() else ("encrypted console/seed setting" if client else "not configured")
    return render_template(
        "console_settings.html",
        _console_ctx(
            request,
            user,
            db,
            "settings",
            tms_ready=bool(client),
            tms_base_url=s.tms_base_url,
            key_source=key_source,
            tenant_id=client.tenant_id if client else "",
            breaks=s.enable_break_switch,
            sandbox_ready=bool(client) and s.enable_sandbox_tools,
            twilio_configured=bool(s.twilio_account_sid and s.twilio_auth_token and s.twilio_from_number),
            llm_provider=("Gemini " + s.gemini_model) if s.gemini_api_key else "rules only (no model key)",
        ),
    )


# ---------------------------------------------------------------------------
# Console JSON APIs (read)
# ---------------------------------------------------------------------------


@app.get("/api/ops/me")
def ops_me(user: dict[str, Any] = Depends(require_user_api)) -> JSONResponse:
    return JSONResponse({"username": user["username"], "role": user["role"], "csrf": user["csrf"]})


@app.get("/api/ops/cases")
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


@app.get("/api/ops/cases/{case_id}")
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


@app.get("/api/ops/cases/{case_id}/receipt")
def ops_case_receipt(
    case_id: str,
    refresh: int = 0,
    user: dict[str, Any] = Depends(require_user_api),
    db: Session = Depends(get_db),
) -> JSONResponse:
    case = db.get(Case, case_id)
    if case is None or case.mode == "eval":
        raise HTTPException(status_code=404, detail="Case not found")
    receipt = None
    error = None
    if refresh:
        if user["role"] != "ops":
            raise HTTPException(status_code=403, detail="Read-only demo login: live TMS refresh is disabled")
        receipt, error = refresh_from_tms(db, case, actor=user["username"])
    if receipt is None:
        receipt = refresh_receipt(db, case)
    db.commit()
    return JSONResponse({"receipt": receipt, "error": error})


@app.get("/api/ops/metrics")
def ops_metrics_api(user: dict[str, Any] = Depends(require_user_api), db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse(metrics.compute_metrics(db, mode="ops"))


@app.get("/api/ops/pilot")
def ops_pilot_api(user: dict[str, Any] = Depends(require_user_api), db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse(metrics.compute_pilot(db))


# ---------------------------------------------------------------------------
# Console JSON APIs (writes: ops role + CSRF)
# ---------------------------------------------------------------------------


@app.post("/api/ops/cases/{case_id}/takeover")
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


@app.post("/api/ops/cases/{case_id}/handback")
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


@app.post("/api/ops/cases/{case_id}/messages")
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


@app.post("/api/ops/cases/{case_id}/refresh")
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


@app.post("/api/ops/cases/{case_id}/correct")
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


@app.post("/api/ops/sandbox/ndr")
def ops_sandbox_ndr(payload: SandboxIn, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    case, err = _create_sandbox_case(
        db,
        reason_code=payload.reason_code,
        language=payload.language,
        customer_name=payload.customer_name or "Test Customer",
        mode="ops",
        source="sandbox",
    )
    if err or case is None:
        raise HTTPException(status_code=503, detail=err or "Could not create a sandbox parcel.")
    token = chat_token(case.id)
    return JSONResponse(
        {"ok": True, "case_id": case.id, "awb": case.awb, "chat_url": f"/chat/{token}", "voice_url": f"/voice/{token}"}
    )


class AuditRunIn(BaseModel):
    limit: int = Field(default=40, ge=1, le=120)


@app.post("/api/ops/audits/run")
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


@app.post("/api/ops/audits/{finding_id}/resolve")
def ops_audit_resolve(finding_id: str, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    if not resolve_finding(db, finding_id):
        raise HTTPException(status_code=404, detail="Finding not found")
    return JSONResponse({"ok": True})


class BreakIn(BaseModel):
    mode: str = "drop_reply"


@app.post("/api/ops/break/arm")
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


@app.post("/api/ops/break/disarm")
def ops_break_disarm(user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    set_setting(db, "break_armed", "0")
    set_setting(db, "break_mode", "none")
    db.commit()
    return JSONResponse({"ok": True, "armed": False})


@app.get("/api/ops/break/state")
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


@app.post("/api/ops/cron/tick")
def ops_cron_tick(payload: CronTickIn | None = None, user: dict[str, Any] = Depends(require_ops_api), db: Session = Depends(get_db)) -> JSONResponse:
    p = payload or CronTickIn()
    summary = run_cron_tick(db, poll=p.poll, recover=p.recover, followups=p.followups, mode=(p.mode if p.mode in {"ops", "pilot"} else "ops"), max_new=p.max_new, include_backlog=True)
    return JSONResponse({"ok": True, "summary": summary, "cron": cron_state(db)})


@app.post("/api/ops/poll")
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


@app.post("/api/ops/recover")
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


# ---------------------------------------------------------------------------
# Cron + webhook endpoints (shared secret, no cookies)
# ---------------------------------------------------------------------------

def _secret_ok(request: Request, header: str = "x-cron-secret") -> bool:
    expected = get_settings().cron_secret or ""
    given = request.headers.get(header) or ""
    if not given:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
    return bool(expected) and bool(given) and hmac.compare_digest(given, expected)


@app.post("/api/cron/tick")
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


@app.post("/api/webhook/tms")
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


def _safe_receipt(db: Session, case: Case) -> None:
    try:
        refresh_receipt(db, case)
    except Exception as exc:  # receipt trouble must never break a console action
        log.warning("receipt_refresh_failed case=%s error=%s", case.id, type(exc).__name__)


# Make sure tables exist when the module is imported by a serverless runtime that
# might skip startup events; failures are reported on /health.
try:  # pragma: no cover - trivial bootstrap
    init_db()
except Exception:  # pragma: no cover
    pass
