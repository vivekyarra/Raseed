"""The desk: pages for the people who run it."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import metrics, policy
from .auditor import list_findings
from .brands import BRANDS, brand_config
from .config import get_settings
from .conversation import messages_for_case
from .db import get_setting, jload
from .models import Case, Event, Message, Outbox
from .receipt import refresh_receipt
from .reminders import cron_state, ops_client
from .security import chat_token, get_logger, iso, mask_for_case, mask_name, mask_phone, mask_pincode, utcnow
from .web import BASE_DIR, LANGUAGE_NAMES, base_ctx, current_user, get_db, page_login_redirect, render_template

log = get_logger()
router = APIRouter()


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


@router.get("/console", response_class=HTMLResponse)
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
        return page_login_redirect(request)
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


@router.get("/console/cases/{case_id}", response_class=HTMLResponse)
def console_case(case_id: str, request: Request, reveal: int = 0, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    case = db.get(Case, case_id)
    if case is None or (case.mode == "eval" and not get_settings().include_eval_in_console):
        return render_template("not_found.html", _console_ctx(request, user, db, "desk"), status_code=404)
    detail = _case_detail(db, case, user, reveal=bool(reveal))
    return render_template(
        "console_case.html",
        _console_ctx(request, user, db, "desk", case=case, detail=detail, brand_cfg=brand_config(case.brand)),
    )


@router.get("/console/cases/{case_id}/receipt", response_class=HTMLResponse)
def console_receipt(case_id: str, request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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


@router.get("/console/audits", response_class=HTMLResponse)
def console_audits(request: Request, status: str = "open", db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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


@router.get("/console/brands", response_class=HTMLResponse)
def console_brands(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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


@router.get("/console/metrics", response_class=HTMLResponse)
def console_metrics(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
    m_ops = metrics.compute_metrics(db, mode="ops")
    m_pilot = metrics.compute_pilot(db)
    brands = metrics.brand_breakdown(db)
    return render_template(
        "console_metrics.html",
        _console_ctx(request, user, db, "metrics", m=m_ops, pilot=m_pilot, brands=brands),
    )


@router.get("/console/break", response_class=HTMLResponse)
def console_break(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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


@router.get("/console/evals", response_class=HTMLResponse)
def console_evals(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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


@router.get("/console/settings", response_class=HTMLResponse)
def console_settings(request: Request, db: Session = Depends(get_db)) -> Response:
    user = current_user(request)
    if user is None:
        return page_login_redirect(request)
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
