"""Follow-ups, NDR intake, webhook handling and the scheduled tick.

There is no always-on worker on free hosting, so every piece of this module is
idempotent and can be run from any request or a scheduled GitHub Action:
* the next customer request or cron recovers unfinished outbox rows;
* reminders and the silent hand-off are computed from due times stored per case;
* intake polls the TMS feed (or accepts a webhook) and opens a case per new NDR.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from . import replies
from .brands import brand_config
from .config import get_settings
from .conversation import brand_lang, find_case_for_shipment, start_conversation, StartError
from .db import append_event, get_setting, jdump, jload, set_setting
from .messaging import deliver_agent_message, is_opted_out
from .models import Case, Message
from .outbox import outbox_open_for_shipment, recover_open_outboxes
from .policy import ist_now, within_quiet_hours
from .security import decrypt_secret, get_logger, iso, parse_iso, utcnow
from .tms import TmsClient, TmsRateLimitWait

log = get_logger()

TERMINAL_STATES = {"closed", "opted_out", "holdout"}


def ops_client(db: Session) -> TmsClient | None:
    """The TMS client for ops/pilot tenants: env key first, then the encrypted console setting."""
    s = get_settings()
    key = (s.tms_api_key or "").strip()
    if not key:
        enc = get_setting(db, "tms_api_key_enc", "")
        if enc:
            try:
                key = decrypt_secret(enc).strip()
            except Exception:
                key = ""
    return TmsClient(key) if key else None


# ---------------------------------------------------------------------------
# Reminder + silent hand-off
# ---------------------------------------------------------------------------


def _followup_allowed_now(case: Case, sim_now: datetime) -> bool:
    if case.mode not in {"ops", "pilot"}:
        return True
    cfg = brand_config(case.brand)
    return within_quiet_hours(ist_now(), cfg.quiet_start_ist, cfg.quiet_end_ist)


def process_case_followups(db: Session, case: Case, sim_now: datetime, *, respect_quiet: bool = False) -> list[Message]:
    """Apply due reminder/hand-off for one case at simulated time `sim_now`."""
    created: list[Message] = []
    if case.state in TERMINAL_STATES or case.holdout or case.needs_human or case.human_hold:
        return created
    if is_opted_out(db, case):
        return created
    if respect_quiet and not _followup_allowed_now(case, sim_now):
        return created
    # Never nudge while a write is unfinished; recovery owns that state.
    if outbox_open_for_shipment(db, case.tenant_id, case.awb) is not None:
        return created

    if not case.reminder_sent and case.reminder_due_at and case.reminder_due_at <= sim_now:
        prop = jload(case.proposal_json, {}) or {}
        lang = brand_lang(case, (prop.get("language") if isinstance(prop, dict) else None) or case.language)
        text = replies.reminder_message(lang, brand=case.brand or "", proposal_readback=(prop.get("readback") if isinstance(prop, dict) else None))
        msg = deliver_agent_message(
            db,
            case,
            text,
            language=lang,
            channel="chat",
            author="agent",
            meta={"kind": "reminder"},
            schedule=False,
        )
        if msg is not None:
            created.append(msg)
            case.reminder_sent = True
            case.reminder_due_at = None
            append_event(
                db,
                case.id,
                "reminder_sent",
                "Sent the one reminder",
                awb=case.awb,
                tenant_id=case.tenant_id,
            )

    if case.handoff_due_at and case.handoff_due_at <= sim_now and case.reminder_sent and not case.needs_human:
        case.human_hold = False
        case.needs_human = True
        case.state = "needs_human"
        case.escalation_reason = "no_reply"
        case.reminder_due_at = None
        case.handoff_due_at = None
        append_event(
            db,
            case.id,
            "handoff",
            "No reply after the single reminder; handed to the delivery desk without another message",
            awb=case.awb,
            tenant_id=case.tenant_id,
            reason="no_reply",
        )
    return created


def advance_case(db: Session, case: Case, minutes: float, *, respect_quiet: bool = False) -> list[Message]:
    """Simulate time passing for one conversation (used by the eval /advance route and tests)."""
    if minutes is None or minutes < 0:
        return []
    from .security import parse_iso

    # The virtual clock only moves forward for this case, so repeated calls add up.
    snap = jload(case.tms_snapshot_json, {}) or {}
    previous = parse_iso(snap.get("sim_clock"))
    base = max(utcnow(), previous) if previous else utcnow()
    sim_now = base + timedelta(minutes=float(minutes))
    snap["sim_clock"] = iso(sim_now)
    case.tms_snapshot_json = jdump(snap)
    rows = process_case_followups(db, case, sim_now, respect_quiet=respect_quiet)
    db.commit()
    return rows


def run_followups(db: Session, *, now: datetime | None = None, limit: int = 200) -> list[dict[str, Any]]:
    now = now or utcnow()
    q = (
        select(Case)
        .where(
            Case.state == "open",
            Case.needs_human.is_(False),
            Case.human_hold.is_(False),
            Case.holdout.is_(False),
            Case.opt_out_flag.is_(False),
            or_(Case.reminder_due_at.isnot(None), Case.handoff_due_at.isnot(None)),
            or_(
                (Case.reminder_due_at.isnot(None)) & (Case.reminder_due_at <= now),
                (Case.handoff_due_at.isnot(None)) & (Case.handoff_due_at <= now),
            ),
        )
        .order_by(Case.updated_at.asc())
        .limit(limit)
    )
    results: list[dict[str, Any]] = []
    for case in db.execute(q).scalars():
        try:
            created = process_case_followups(db, case, now, respect_quiet=True)
            db.commit()
            if created or case.needs_human:
                results.append({"case_id": case.id, "awb": case.awb, "messages": [m.text for m in created], "state": case.state})
        except Exception as exc:
            db.rollback()
            log.warning("followup_failed case=%s error=%s", case.id, type(exc).__name__)
            results.append({"case_id": case.id, "error": type(exc).__name__})
    return results


# ---------------------------------------------------------------------------
# Pilot holdout assignment
# ---------------------------------------------------------------------------


def is_holdout_awb(awb: str, rate: float) -> bool:
    """Deterministic draw so re-polling the same NDR never flips the assignment."""
    digest = hashlib.sha256(f"raseed-holdout:{awb}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0x100000000 < rate


def assign_holdout(awb: str, *, mode: str, rate: float | None = None) -> bool:
    if mode != "pilot":
        return False
    rate = get_settings().pilot_holdout_rate if rate is None else rate
    return is_holdout_awb(awb, rate)


# ---------------------------------------------------------------------------
# NDR intake (poll + webhook)
# ---------------------------------------------------------------------------


def _ndr_rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in ("data", "ndr_events", "events", "items", "ndrs"):
            val = payload.get(key)
            if isinstance(val, list):
                return [r for r in val if isinstance(r, dict)]
        if payload.get("awb"):
            return [payload]
    return []


def _open_case_from_ndr(
    db: Session,
    client: TmsClient,
    ndr: dict[str, Any],
    *,
    mode: str,
    tenant_id: str,
    source: str,
) -> Case | None:
    awb = str(ndr.get("awb") or "").strip()
    if not awb:
        return None
    existing = find_case_for_shipment(db, mode=mode, tenant_id=tenant_id, awb=awb)
    if existing is not None:
        return None
    holdout = assign_holdout(awb, mode=mode)
    try:
        return start_conversation(
            db,
            awb=awb,
            mode=mode,
            client=client,
            tenant_id=tenant_id,
            source=source,
            ndr=ndr,
            holdout=holdout,
            pilot=(mode == "pilot"),
        )
    except StartError as exc:
        log.warning("intake_start_failed awb=%s error=%s", awb, exc.message[:120])
        return None
    except TmsRateLimitWait:
        raise
    except Exception as exc:
        db.rollback()
        log.warning("intake_start_failed awb=%s error=%s", awb, type(exc).__name__)
        return None


def ingest_ndr_page(
    db: Session,
    client: TmsClient | None,
    *,
    mode: str = "ops",
    source: str = "poll",
    per_page: int = 50,
    max_new: int | None = None,
    max_pages: int = 4,
    since: datetime | None = None,
) -> dict[str, Any]:
    """Poll open NDRs and start a conversation for each new shipment.

    New NDRs land on the last page, so we read page 1 only for the total, then walk
    backwards from the end. That is a handful of requests, not 40, out of 30 a minute.
    """
    if client is None:
        return {"ok": False, "error": "no_tms_key", "created": 0}
    max_new = get_settings().poll_max_new if max_new is None else max_new
    first = client.get_ndr_page("open", page=1, per_page=per_page)
    if not first.ok or not isinstance(first.data, dict):
        return {"ok": False, "error": first.error_text()[:160], "created": 0}
    total = int(first.data.get("total") or 0)
    last_page = max(1, min(-(-total // per_page), 2000))
    created = seen = skipped = pages = 0
    errors: list[str] = []
    for step in range(max_pages):
        page = last_page - step
        if page < 1 or created >= max_new:
            break
        res = first if page == 1 else client.get_ndr_page("open", page=page, per_page=per_page)
        pages += 1
        if not res.ok or not isinstance(res.data, dict):
            errors.append(res.error_text()[:160])
            break
        for ndr in reversed(_ndr_rows(res.data.get("data"))):
            if created >= max_new:
                break
            seen += 1
            failed_at = parse_iso(str(ndr.get("attempted_at") or ""))
            if since and failed_at and failed_at < since:
                skipped += 1
                continue
            if find_case_for_shipment(db, mode=mode, tenant_id=client.tenant_id, awb=str(ndr.get("awb") or "")) is not None:
                skipped += 1
            elif _open_case_from_ndr(db, client, ndr, mode=mode, tenant_id=client.tenant_id, source=source) is not None:
                created += 1
    db.commit()
    return {"ok": not errors, "open_in_tms": total, "pages": pages, "seen": seen, "created": created, "skipped": skipped, "errors": errors}


def ingest_webhook(db: Session, payload: Any, *, mode: str = "ops", source: str = "webhook") -> dict[str, Any]:
    """Handle a TMS webhook push. Accepts one event or a list, and never trusts it blindly."""
    client = ops_client(db)
    if client is None:
        return {"ok": False, "error": "no_tms_key", "created": 0}
    rows = _ndr_rows(payload)
    created = 0
    seen = 0
    for ev in rows:
        awb = str(ev.get("awb") or "").strip()
        if not awb:
            continue
        seen += 1
        ndr = ev if ev.get("reason_code") else None
        if ndr is None:
            res = client.get_ndr_by_awb(awb)
            if res.ok and isinstance(res.data, dict):
                found = _ndr_rows(res.data.get("data"))
                ndr = found[0] if found else None
        if ndr is None:
            ndr = {"awb": awb}
        try:
            case = _open_case_from_ndr(db, client, ndr, mode=mode, tenant_id=client.tenant_id, source=source)
            if case is not None:
                created += 1
        except Exception as exc:
            db.rollback()
            log.warning("webhook_ingest_failed error=%s", type(exc).__name__)
    db.commit()
    return {"ok": True, "seen": seen, "created": created}


# ---------------------------------------------------------------------------
# Scheduled tick
# ---------------------------------------------------------------------------


def run_recovery(db: Session, *, limit: int = 25) -> list[dict[str, Any]]:
    return recover_open_outboxes(db, limit=limit)


def run_cron_tick(
    db: Session,
    *,
    poll: bool = True,
    recover: bool = True,
    followups: bool = True,
    mode: str = "ops",
    max_new: int | None = None,
    include_backlog: bool = False,
) -> dict[str, Any]:
    """One idempotent tick for the scheduled GitHub Action (or a manual console button)."""
    started = utcnow()
    summary: dict[str, Any] = {"started_at": iso(started), "mode": mode}
    if recover:
        try:
            res = run_recovery(db)
            summary["recovered"] = res
        except Exception as exc:
            db.rollback()
            log.warning("cron_recover_failed error=%s", type(exc).__name__)
            summary["recovered_error"] = type(exc).__name__
    if followups:
        try:
            summary["followups"] = run_followups(db)
        except Exception as exc:
            db.rollback()
            summary["followups_error"] = type(exc).__name__
    if poll:
        try:
            client = ops_client(db)
            summary["poll"] = ingest_ndr_page(db, client, mode=mode, source="cron", max_new=max_new, since=None if include_backlog else parse_iso(get_settings().poll_since))
        except TmsRateLimitWait:
            summary["poll"] = {"ok": False, "error": "rate_limited", "created": 0}
        except Exception as exc:
            db.rollback()
            summary["poll"] = {"ok": False, "error": type(exc).__name__, "created": 0}
    last_audit = parse_iso(get_setting(db, "audit_last_auto", ""))
    if recover and (last_audit is None or started - last_audit > timedelta(hours=24)):
        try:
            client = ops_client(db)
            if client:
                from .auditor import run_audit

                summary["audit"] = run_audit(db, client, limit=10)
                set_setting(db, "audit_last_auto", iso(started))
        except Exception as exc:
            db.rollback()
            summary["audit"] = {"error": type(exc).__name__}
    finished = utcnow()
    summary["finished_at"] = iso(finished)
    try:
        set_setting(db, "cron_last_run", iso(finished))
        set_setting(db, "cron_last_summary", jdump({k: v for k, v in summary.items() if k != "recovered"}))
        db.commit()
    except Exception:
        db.rollback()
    return summary


def cron_state(db: Session) -> dict[str, Any]:
    return {
        "last_run": get_setting(db, "cron_last_run", ""),
        "last_summary": jload(get_setting(db, "cron_last_summary", "{}"), {}),
    }
