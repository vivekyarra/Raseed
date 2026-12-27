"""The desk: pages for the people who run it."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import metrics, policy
from .auditor import list_findings
from .brands import BRANDS
from .config import get_settings
from .db import get_setting, jload
from .models import Case, Event, Message, Outbox
from .receipt import mask_phones_only, refresh_receipt
from .reminders import cron_state, ops_client
from .security import chat_token, get_logger, iso, mask_phone
from .web import BASE_DIR, LANGUAGE_NAMES, REASON_LABELS, ago, base_ctx, current_user, get_db, page_login_redirect, render_template

log = get_logger()
router = APIRouter()
BUCKETS = [("all", "All"), ("needs_human", "Needs you"), ("open", "Chatting"), ("booked", "Booked"), ("rto", "Returned"), ("opted_out", "Stopped")]
EVAL_REPORTS = [
    ("sample_conversations", "300 sample chats", "We could see these while building"),
    ("blind_first_run", "New chats, round 1", "First run, rules only"),
    ("blind2_first_run", "New chats, round 2", "First run, rules only, after fixes"),
    ("blind3_first_run", "New chats, round 3", "First run, rules only, after fixes"),
    ("blind4_live", "New chats, live site", "First run, real TMS, with Gemini"),
]


def _console_ctx(request: Request, user: dict[str, Any], db: Session, active: str, **extra: Any) -> dict[str, Any]:
    client = ops_client(db)
    ctx = base_ctx(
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
    label = _state_label(case)
    return bucket == "all" or label == dict(BUCKETS).get(bucket) or (bucket == "needs_human" and label == "With you")


def _desk_page(request: Request, db: Session, user: dict[str, Any], *, case: Case | None, mode: str, bucket: str, reason: str, brand: str, q: str) -> Response:
    """The whole desk: queue on the left, chat in the middle, receipt on the right."""
    modes = [("ops", "Live"), ("pilot", "Pilot")] + ([("eval", "Grader")] if get_settings().include_eval_in_console else [])
    mode = mode if mode in dict(modes) else "ops"
    bucket = bucket if bucket in dict(BUCKETS) else "all"
    cases = query_cases(db, mode=mode, bucket=bucket, reason=reason, brand=brand, q=q)
    picked = case is not None
    if case is None and cases:
        case = db.get(Case, cases[0]["id"])  # on a wide screen the first parcel is already open
    return render_template(
        "console_desk.html",
        _console_ctx(
            request, user, db, "desk",
            cases=cases, counts=_bucket_counts(db, mode), buckets=BUCKETS, modes=modes, reasons=REASON_LABELS, brands=sorted(BRANDS),
            mode=mode, bucket=bucket, reason=reason, brand=brand, q=q, picked=picked,
            snap=metrics.compute_metrics(db, mode="ops" if mode == "eval" else mode),
            detail=_case_detail(db, case, user) if case else None,
        ),
    )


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


def short_name(name: str | None) -> str:
    """Priya Venkat -> Priya V. The desk needs a name to talk to, not the full one."""
    parts = (name or "").split()
    return " ".join([parts[0], *(p[0] + "." for p in parts[1:])]) if parts else "Customer"


def _state_label(case: Case) -> str:
    if case.opt_out_flag or case.state == "opted_out":
        return "Stopped"
    if case.human_hold:
        return "With you"
    if case.needs_human or case.state == "needs_human":
        return "Needs you"
    if case.holdout:
        return "Control"
    if case.state == "closed":
        return {"booked": "Booked", "rto": "Returned"}.get(case.closed_reason or "", "Closed")
    return "Chatting"


def _state_class(case: Case) -> str:
    return {"Booked": "ok", "Needs you": "bad", "With you": "mine", "Chatting": "wait"}.get(_state_label(case), "")


def _case_brief(case: Case, last_msg: Message | None, latest_outbox: Outbox | None) -> dict[str, Any]:
    preview = ""
    preview_role = ""
    if last_msg is not None:
        preview = mask_phones_only(last_msg.text)[:120]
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
        "customer_name_masked": short_name(case.customer_name),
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


def _case_detail(db: Session, case: Case, user: dict[str, Any]) -> dict[str, Any]:
    msgs = [
        {"role": m.role, "text": mask_phones_only(m.text), "created_at": iso(m.created_at)}
        for m in db.execute(select(Message).where(Message.case_id == case.id, Message.role.in_(("customer", "agent", "operator"))).order_by(Message.created_at)).scalars()
    ]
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
        "customer_name": short_name(case.customer_name),
        "customer_phone": mask_phone(case.customer_phone) if case.customer_phone else "",
        "customer_name_masked": short_name(case.customer_name),
        "city": case.city,
        "pincode": case.pincode or "",
        "payment_mode": case.payment_mode,
        "cod_amount": case.cod_amount,
        "tms_status": case.tms_status,
        "created_at": iso(case.created_at) or "",
        "updated_at": iso(case.updated_at) or "",
        "reminder_due_at": iso(case.reminder_due_at),
        "handoff_due_at": iso(case.handoff_due_at),
        "reminder_sent": bool(case.reminder_sent),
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
        "can_correct": bool(receipt.get("can_correct")) and bool(receipt.get("correct_actions")) and not case.holdout and case.mode != "eval",
        "open_write": any(o.state in {"pending", "sent", "unknown"} for o in outboxes),
        "tms_bookings": sum(e.get("event") == "REATTEMPT_SCHEDULED" for e in (jload(case.tms_snapshot_json, {}).get("last_known") or {}).get("timeline") or []),
        "days": [policy.add_days(policy.ist_today(), n).isoformat() for n in policy.valid_offsets()],
        "correct_actions": receipt.get("correct_actions", []),
        "today": policy.ist_today().isoformat(),
        "max_date": policy.max_date().isoformat(),
        "valid_offsets": policy.valid_offsets(),
        "slots": ["morning", "afternoon", "evening"],
    }


@router.get("/console", response_class=HTMLResponse)
def console_desk(request: Request, mode: str = "ops", bucket: str = "all", reason: str = "", brand: str = "", q: str = "", db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    return _desk_page(request, db, user, case=None, mode=mode, bucket=bucket, reason=reason, brand=brand, q=q)


@router.get("/console/cases/{case_id}", response_class=HTMLResponse)
def console_case(
    case_id: str, request: Request, mode: str = "", bucket: str = "all", reason: str = "", brand: str = "", q: str = "", db: Session = Depends(get_db)
) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    case = db.get(Case, case_id)
    if case is None or (case.mode == "eval" and not get_settings().include_eval_in_console):
        return render_template("message.html", base_ctx(request, user, heading="No such parcel", detail="It may have been removed.", href="/console", link="Open the desk"), status_code=404)
    return _desk_page(request, db, user, case=case, mode=mode or case.mode, bucket=bucket, reason=reason, brand=brand, q=q)


@router.get("/console/cases/{case_id}/receipt")
def console_receipt(case_id: str) -> Response:
    return RedirectResponse(f"/console/cases/{case_id}", status_code=303)


@router.get("/console/audits", response_class=HTMLResponse)
def console_audits(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    client = ops_client(db)
    tenant = client.tenant_id if client else None
    findings = list_findings(db, tenant_id=tenant, status="all")
    return render_template(
        "console_audits.html",
        _console_ctx(request, user, db, "audits", findings=findings, open_count=sum(f.status == "open" for f in findings), last_run=jload(get_setting(db, "audit_last_run", "{}"), {})),
    )


@router.get("/console/brands", response_class=HTMLResponse)
def console_brands(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    rows = [{"name": n, "tone": c.tone, "allowed_actions": c.allowed_actions, "languages": [LANGUAGE_NAMES[x] for x in c.languages]} for n, c in BRANDS.items()]
    return render_template("console_brands.html", _console_ctx(request, user, db, "brands", rows=rows))


@router.get("/console/metrics", response_class=HTMLResponse)
def console_metrics(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    return render_template("console_metrics.html", _console_ctx(request, user, db, "metrics", m=metrics.compute_metrics(db, mode="ops"), pilot=metrics.compute_pilot(db)))


@router.get("/console/pilot")
def console_pilot() -> Response:
    return RedirectResponse("/console/metrics", status_code=303)


@router.get("/console/break", response_class=HTMLResponse)
def console_break(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    return render_template("console_break.html", _console_ctx(request, user, db, "break", switch_enabled=get_settings().enable_break_switch))


def _eval_reports() -> list[dict[str, Any]]:
    """Scores committed with the code, so the live console shows the same numbers as the README."""
    out = []
    for name, label, note in EVAL_REPORTS:
        path = BASE_DIR.parent / "evals" / "reports" / f"{name}.json"
        if path.exists():
            r = json.loads(path.read_text(encoding="utf-8"))
            out.append({"label": label, "note": note, **{k: r.get(k) for k in ("passed", "total", "accuracy", "llm_provider", "cost_inr", "by_action")}, "failed": len(r.get("failures") or [])})
    return out


@router.get("/console/evals", response_class=HTMLResponse)
def console_evals(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    return render_template("console_evals.html", _console_ctx(request, user, db, "evals", reports=_eval_reports()))


@router.get("/console/settings", response_class=HTMLResponse)
def console_settings(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    s = get_settings()
    last = cron_state(db)["last_run"]
    checks = [
        ("Courier system", bool(ops_client(db)), "Dellivery TMS sandbox"),
        ("Database", True, "Postgres" if s.database_backend == "postgresql" else "SQLite"),
        ("AI reader", bool(s.gemini_api_key), "Gemini reads unclear messages. Private details are hidden first" if s.gemini_api_key else "Our rules read every message"),
        ("Grader endpoints", s.eval_enabled, "/api/eval"),
        ("Break switch", s.enable_break_switch, "Never touches grader chats"),
        ("Scheduled job", bool(last), f"Last run {ago(last)} ago" if last else "Not run yet"),
    ]
    return render_template("console_settings.html", _console_ctx(request, user, db, "settings", checks=checks))
