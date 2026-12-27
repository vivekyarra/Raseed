"""Message storage, opt-out enforcement and follow-up scheduling."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .brands import brand_config
from .config import get_settings
from .db import append_event, jdump, jload
from .models import Case, Event, Message, OptOut
from .policy import ist_now, next_quiet_end
from .security import hash_secret, mask_for_case, utcnow

TERMINAL_STATES = {"closed", "opted_out", "holdout"}


def optout_scope_value(case: Case) -> tuple[str, str]:
    """Phone in normal ops/pilot use; shipment in grader (eval) mode.

    Sandbox test customers all share one phone number, so phone scope there
    would let one test conversation stop every other test conversation.
    """
    if case.mode == "eval" or case.source in {"play", "sandbox"}:
        return "shipment", case.awb
    if case.phone_hash:
        return "phone", case.phone_hash
    if case.customer_phone:
        return "phone", hash_secret(case.customer_phone)
    return "shipment", case.awb


def opt_out_present(db: Session, case: Case) -> bool:
    if case.opt_out_flag or case.state == "opted_out":
        return True
    scope, value = optout_scope_value(case)
    row = db.execute(select(OptOut).where(OptOut.scope == scope, OptOut.value == value)).first()
    if row:
        return True
    # A shipment-level opt-out always covers that shipment, even in phone-scoped mode.
    row = db.execute(select(OptOut).where(OptOut.scope == "shipment", OptOut.value == case.awb)).first()
    return bool(row)


def is_opted_out(db: Session, case: Case) -> bool:
    if opt_out_present(db, case):
        return True
    snap = jload(case.tms_snapshot_json, {})
    if snap.get("opted_out"):
        return True
    return False


def record_opt_out(db: Session, case: Case, *, source: str = "customer_stop") -> None:
    scope, value = optout_scope_value(case)
    existing = db.execute(select(OptOut).where(OptOut.scope == scope, OptOut.value == value)).first()
    if not existing:
        try:
            with db.begin_nested():
                db.add(OptOut(scope=scope, value=value, case_id=case.id))
        except IntegrityError:
            pass
    was_opted_out = bool(case.opt_out_flag and case.state == "opted_out")
    case.opt_out_flag = True
    case.state = "opted_out"
    case.closed_reason = "opted_out"
    case.proposal_json = ""
    case.draft_json = ""
    case.reminder_due_at = None
    case.handoff_due_at = None
    case.needs_human = False
    case.human_hold = False
    case.human_owner = None
    case.escalation_reason = None
    if case.resolved_at is None:
        case.resolved_at = utcnow()
    if not was_opted_out:
        append_event(
            db,
            case.id,
            "opted_out",
            "Customer opted out; all future messages are blocked",
            awb=case.awb,
            tenant_id=case.tenant_id,
            actor=source,
            scope=scope,
        )


def save_message(
    db: Session,
    case: Case,
    role: str,
    text: str,
    *,
    language: str | None = None,
    channel: str = "chat",
    author: str | None = None,
    meta: dict[str, Any] | None = None,
    created_at: datetime | None = None,
) -> Message:
    now = created_at or utcnow()
    msg = Message(
        case_id=case.id,
        role=role,
        text=text,
        masked_text=mask_for_case(text, case),
        language=(language or case.language or "en"),
        channel=channel,
        author=author,
        meta_json=jdump(meta or {}),
        created_at=now,
    )
    db.add(msg)
    if role == "customer":
        if case.first_inbound_at is None:
            case.first_inbound_at = now
        case.last_inbound_at = now
        if case.first_response_at is None and case.last_outbound_at is not None:
            case.first_response_at = now
    elif role in {"agent", "operator"}:
        case.last_outbound_at = now
    return msg


def _followup_base(case: Case, now: datetime) -> datetime:
    """Outside quiet hours in ops/pilot, follow-ups wait until the next 9am IST."""
    if case.mode in {"ops", "pilot"}:
        cfg = brand_config(case.brand)
        now_ist = ist_now()
        if not (cfg.quiet_start_ist <= now_ist.hour < cfg.quiet_end_ist):
            quiet_end = next_quiet_end(now_ist, cfg.quiet_start_ist)
            # Convert IST wall time back to naive UTC.
            from datetime import timezone
            return quiet_end.astimezone(timezone.utc).replace(tzinfo=None)
    return now


def schedule_followups(db: Session, case: Case, now: datetime | None = None) -> None:
    if case.state in TERMINAL_STATES or case.holdout or case.human_hold:
        case.reminder_due_at = None
        case.handoff_due_at = None
        return
    s = get_settings()
    now = now or utcnow()
    base = _followup_base(case, now)
    # One reminder per case, ever ("We don't spam"). After it, silence goes straight to the desk.
    case.reminder_due_at = None if case.reminder_sent else base + timedelta(minutes=s.reminder_after_minutes)
    case.handoff_due_at = base + timedelta(minutes=s.handoff_after_minutes)


def optout_notice_sent(db: Session, case: Case) -> bool:
    return bool(
        db.execute(
            select(Event.id).where(Event.case_id == case.id, Event.type == "optout_notice_sent").limit(1)
        ).first()
    )


def deliver_agent_message(
    db: Session,
    case: Case,
    text: str,
    *,
    language: str | None = None,
    channel: str = "chat",
    author: str = "agent",
    meta: dict[str, Any] | None = None,
    schedule: bool = True,
    optout_notice: bool = False,
    now: datetime | None = None,
) -> Message | None:
    """Save and 'send' a message after all opt-out / takeover guards.

    Customer channels are simulated as stored messages in this build (plus
    optional SMS via Twilio in production). Guards here are the single choke
    point: nothing goes out after STOP, and the agent stays silent during human
    takeover.
    """
    if not text:
        return None
    if optout_notice:
        if optout_notice_sent(db, case):
            return None
    else:
        if is_opted_out(db, case):
            append_event(
                db, case.id, "message_suppressed_optout",
                "Blocked outbound message after opt-out", awb=case.awb, tenant_id=case.tenant_id,
            )
            return None
        if case.human_hold and author in {"agent", "system"}:
            append_event(
                db, case.id, "message_suppressed_takeover",
                "Agent reply withheld while a human holds the chat", awb=case.awb, tenant_id=case.tenant_id,
            )
            return None
    msg = save_message(db, case, author if author in {"operator"} else "agent", text, language=language, channel=channel, author=author, meta=meta, created_at=now)
    meta2 = dict(meta or {})
    if schedule and author == "agent":
        schedule_followups(db, case, now)
    if optout_notice:
        append_event(
            db, case.id, "optout_notice_sent", "Sent the single opt-out confirmation",
            awb=case.awb, tenant_id=case.tenant_id, actor=author,
        )
    if meta2.get("kind"):
        append_event(
            db, case.id, f"message_{meta2['kind']}", "Agent message sent",
            awb=case.awb, tenant_id=case.tenant_id, actor=author, message_id=msg.id,
        )
    return msg


def append_outbound_meta(kind: str, **extra: Any) -> dict[str, Any]:
    d = {"kind": kind}
    d.update(extra)
    return d


def time_left(now: datetime, due: datetime | None) -> float | None:
    if due is None:
        return None
    return (due - now).total_seconds()
