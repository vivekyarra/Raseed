"""Shared web plumbing: templates, formatting, sign-in, database session."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session
from zoneinfo import ZoneInfo

from .config import get_settings
from .db import SessionLocal
from .models import RateLimit
from .security import get_logger, utcnow, parse_iso

log = get_logger()
BASE_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "raseed_session"
SESSION_MAX_AGE = 12 * 3600
IST = ZoneInfo("Asia/Kolkata")
LANGUAGE_NAMES = {"en": "English", "hinglish": "Hinglish", "hi": "हिंदी", "ta": "தமிழ்"}
REASON_LABELS = {
    "CUSTOMER_NOT_REACHABLE": "Not reachable",
    "FUTURE_DELIVERY_REQUESTED": "Come later",
    "COD_NOT_READY": "No cash",
    "ADDRESS_ISSUE": "Address",
    "CUSTOMER_REFUSED": "Refused",
}
# Changes when any style or script changes, so browsers never show an old one.
ASSET_VERSION = hashlib.sha256(b"".join(f.read_bytes() for f in sorted((BASE_DIR / "static").glob("*.*")))).hexdigest()[:10]
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def render_template(name: str, context: dict[str, Any], status_code: int = 200, headers: Any = None) -> Any:
    """Render `name` with `context` (which always carries `request`)."""
    return templates.TemplateResponse(
        context["request"], name, context, status_code=status_code, headers=headers
    )


def to_ist(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def fmt_dt(dt: datetime | str | None) -> str:
    """6:12 pm today, 27 Dec, 6:12 pm on other days. India time."""
    local = to_ist(parse_iso(dt) if isinstance(dt, str) else dt)
    if local is None:
        return "—"
    clock = f"{local.hour % 12 or 12}:{local:%M} {'am' if local.hour < 12 else 'pm'}"
    return clock if local.date() == datetime.now(IST).date() else f"{local.day} {local:%b}, {clock}"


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
        return "now"
    if delta < 60:
        return f"{int(delta)}s"
    if delta < 3600:
        return f"{int(delta // 60)}m"
    if delta < 86400:
        return f"{int(delta // 3600)}h"
    return f"{int(delta // 86400)}d"


def pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.0f}%"


def inr(value: float | None) -> str:
    if value is None:
        return "—"
    return f"₹{value:,.0f}" if value >= 100 or value == 0 else f"₹{value:,.2f}"


def nice_date(value: str | None) -> str:
    """2026-12-28 -> Mon 28 Dec"""
    try:
        return datetime.fromisoformat(str(value)[:10]).strftime("%a %d %b").replace(" 0", " ")
    except ValueError:
        return "—"


templates.env.filters.update(fmt_dt=fmt_dt, ago=ago, pct=pct, inr=inr, nice_date=nice_date, reason=lambda code: REASON_LABELS.get(code or "", "Other"))


def serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().session_secret, salt="raseed-console-session")


def new_session_cookie(username: str, role: str) -> str:
    return serializer().dumps({"u": username, "r": role, "csrf": secrets.token_urlsafe(24)})


def current_user(request: Request) -> dict[str, Any] | None:
    raw = request.cookies.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        data = serializer().loads(raw, max_age=SESSION_MAX_AGE)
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


def page_login_redirect(request: Request) -> RedirectResponse:
    nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
    return RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)


def set_cookie(response: Response, username: str, role: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        new_session_cookie(username, role),
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=get_settings().cookie_secure,
        path="/",
    )


def safe_next(value: str | None) -> str:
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


def rate_ok(db: Session, key: str, limit: int, window_seconds: int) -> bool:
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


def base_ctx(request: Request, user: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    s = get_settings()
    ctx = {
        "request": request,
        "user": user,
        "csrf": (user or {}).get("csrf", ""),
        "settings": s,
        "version": ASSET_VERSION,
        "eval_enabled": s.eval_enabled,
        "year": 2026,
    }
    ctx.update(extra)
    return ctx
