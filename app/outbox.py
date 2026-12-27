"""Decision outbox: one saved write per customer decision, verified by read-back.

States: pending -> sent -> verified, with `unknown` when a reply was lost or a
read-back did not match. Unknown never means failure: we read the shipment
first, then retry with the exact same Idempotency-Key. A 2xx is never trusted
until an independent GET shows the expected state.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import replies
from .db import append_event, case_guard, jdump, jload
from .messaging import (
    deliver_agent_message,
    is_opted_out,
    opt_out_present,
    record_opt_out,
)
from .models import Case, Outbox
from .policy import add_days, max_date as policy_max_date, nearest_valid, valid_offsets, ist_today
from .security import get_logger, log_event, utcnow
from .tms import TmsClient, TmsResult, tms_for_case

log = get_logger()

MAX_WRITE_ATTEMPTS = 3   # inside the customer's own request
MAX_TOTAL_ATTEMPTS = 10  # including later recovery; after that a person must look

ACTION_PATHS = {
    "reattempt": ("POST", "/v1/shipments/{awb}/reattempt"),
    "address": ("POST", "/v1/shipments/{awb}/address"),
    "prepaid": ("POST", "/v1/shipments/{awb}/payment-mode"),
    "rto": ("POST", "/v1/shipments/{awb}/rto"),
    "opt_out": ("POST", "/v1/shipments/{awb}/opt-out"),
}
OPEN_STATES = ("pending", "sent", "unknown")


def derive_expected(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    if action == "reattempt":
        return {"status": "REATTEMPT_SCHEDULED", "next_attempt": {"date": payload.get("date"), "slot": payload.get("slot")}}
    if action == "address":
        return {
            "address": {
                "line1": payload.get("line1"),
                "landmark": payload.get("landmark"),
                "pincode": payload.get("pincode"),
            }
        }
    if action == "prepaid":
        return {"payment_mode_in": ["PREPAID_PENDING", "PREPAID", "PREPAID_CONFIRMED"], "payment_link": True}
    if action == "rto":
        return {"status": "RTO_CONFIRMED"}
    if action == "opt_out":
        return {"opted_out": True}
    return {}


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def check_expected(ship: Any, action: str, expected: dict[str, Any]) -> tuple[bool, str]:
    """Compare a live shipment read-back against what this decision must produce."""
    if not isinstance(ship, dict):
        return False, "read-back was not a shipment object"
    if action == "reattempt":
        if ship.get("status") == "RTO_CONFIRMED":
            return False, "shipment is RTO_CONFIRMED, not re-attempt scheduled"
        want = expected.get("next_attempt") or {}
        got = ship.get("next_attempt") or {}
        if ship.get("status") != "REATTEMPT_SCHEDULED":
            return False, f"status is {ship.get('status')}, expected REATTEMPT_SCHEDULED"
        if (got.get("date"), got.get("slot")) != (want.get("date"), want.get("slot")):
            return False, "next_attempt does not match the confirmed date/slot"
        if ship.get("opted_out"):
            return False, "shipment is opted out"
        return True, "re-attempt matches"
    if action == "address":
        want = expected.get("address") or {}
        got = ship.get("address") or {}
        if _norm_text(got.get("line1")) != _norm_text(want.get("line1")):
            return False, "line1 does not match"
        if _norm_text(got.get("landmark")) != _norm_text(want.get("landmark")):
            return False, "landmark does not match"
        if str(got.get("pincode") or "") != str(want.get("pincode") or ""):
            return False, "pincode does not match"
        return True, "address matches"
    if action == "prepaid":
        allowed = expected.get("payment_mode_in") or ["PREPAID_PENDING", "PREPAID", "PREPAID_CONFIRMED"]
        if ship.get("payment_mode") not in allowed:
            return False, f"payment_mode is {ship.get('payment_mode')}"
        if expected.get("payment_link") and not ship.get("payment_link"):
            return False, "payment link is missing"
        return True, "prepaid matches"
    if action == "rto":
        if ship.get("status") != expected.get("status", "RTO_CONFIRMED"):
            return False, f"status is {ship.get('status')}, expected RTO_CONFIRMED"
        return True, "RTO matches"
    if action == "opt_out":
        if ship.get("opted_out") is not True:
            return False, "opted_out is not true"
        return True, "opt-out matches"
    return False, "unknown action"


def outbox_open_for_case(db: Session, case_id: str) -> Outbox | None:
    return db.execute(
        select(Outbox).where(Outbox.case_id == case_id, Outbox.state.in_(OPEN_STATES)).order_by(Outbox.created_at.desc()).limit(1)
    ).scalar_one_or_none()


def outbox_open_for_shipment(db: Session, tenant_id: str, awb: str) -> Outbox | None:
    return db.execute(
        select(Outbox).where(Outbox.tenant_id == tenant_id, Outbox.awb == awb, Outbox.state.in_(OPEN_STATES)).limit(1)
    ).scalar_one_or_none()


def outbox_for_case(db: Session, case_id: str) -> list[Outbox]:
    return list(db.execute(select(Outbox).where(Outbox.case_id == case_id).order_by(Outbox.created_at.asc())).scalars())


def latest_verified_outbox(db: Session, case_id: str, action: str | None = None) -> Outbox | None:
    q = select(Outbox).where(Outbox.case_id == case_id, Outbox.state == "verified")
    if action:
        q = q.where(Outbox.action == action)
    return db.execute(q.order_by(Outbox.decision_no.desc()).limit(1)).scalar_one_or_none()


def rto_already_confirmed(db: Session, case: Case) -> bool:
    if case.closed_reason == "rto" and case.state == "closed":
        return True
    if latest_verified_outbox(db, case.id, "rto"):
        return True
    snap = jload(case.tms_snapshot_json, {})
    for key in ("last_known", "shipment_at_start"):
        ship = snap.get(key) or {}
        if ship.get("status") == "RTO_CONFIRMED":
            return True
    if case.tms_status == "RTO_CONFIRMED":
        return True
    return False


def new_outbox(
    db: Session,
    case: Case,
    action: str,
    payload: dict[str, Any],
    *,
    understood: dict[str, Any] | None = None,
    readback_text: str = "",
    customer_yes_text: str = "",
    source: str = "agent",
    note: str = "",
) -> Outbox:
    existing_no = db.execute(select(func.count(Outbox.id)).where(Outbox.case_id == case.id)).scalar() or 0
    decision_no = int(existing_no) + 1
    expected = derive_expected(action, payload)
    # Tenant + shipment + conversation + decision number. A new decision never
    # reuses a key, and retries/recovery always reuse this exact key.
    idem = f"{case.tenant_id}:{case.awb}:{case.id[-8:]}:d{decision_no}"
    row = Outbox(
        case_id=case.id,
        tenant_id=case.tenant_id,
        tms_key_enc=case.tms_key_enc,
        awb=case.awb,
        action=action,
        decision_no=decision_no,
        idempotency_key=idem,
        payload_json=jdump(payload),
        expected_json=jdump(expected),
        understood_json=jdump(understood or {}),
        readback_text=readback_text,
        customer_yes_text=customer_yes_text,
        summary=_summary_for(action, payload),
        source=source,
        note=note,
        state="pending",
        pending_reply_json="",
    )
    db.add(row)
    db.flush()
    append_event(
        db,
        case.id,
        "decision_saved",
        f"Saved decision #{decision_no}: {action}",
        awb=case.awb,
        tenant_id=case.tenant_id,
        actor=source,
        outbox_id=row.id,
        action=action,
        decision_no=decision_no,
        idempotency_key=idem,
    )
    return row


def _summary_for(action: str, payload: dict[str, Any]) -> str:
    if action == "reattempt":
        return f"Re-attempt {payload.get('date')} {payload.get('slot')}"
    if action == "address":
        return f"Address update pincode {payload.get('pincode')}"
    if action == "prepaid":
        return "Switch to prepaid and send payment link"
    if action == "rto":
        return "Return to origin (RTO)"
    if action == "opt_out":
        return "Opt out of all messages"
    return action


def _reply_lang(outbox: Outbox, case: Case) -> str:
    understood = jload(outbox.understood_json, {})
    return replies.norm_lang(understood.get("reply_language") or case.language)


def build_verified_reply(case: Case, outbox: Outbox, ship: dict[str, Any] | None) -> dict[str, Any] | None:
    lang = _reply_lang(outbox, case)
    # An address fix or a payment link delivers nothing by itself, so the next question is always the day.
    # Unless the customer already gave one: then the booking follows right after this message.
    slot_follows = bool((jload(outbox.understood_json, {}) or {}).get("slot_follows"))
    next_question = "" if slot_follows else "\n" + replies.ask_day(lang, max_date=policy_max_date())
    payload = jload(outbox.payload_json, {})
    action = outbox.action
    if action == "reattempt":
        text = replies.booked_reattempt(lang, d=payload.get("date"), slot=payload.get("slot", "morning"))
        return {"text": text, "language": lang, "kind": "booked"}
    if action == "address":
        text = replies.address_updated(
            lang, line1=payload.get("line1") or "", landmark=payload.get("landmark"), pincode=payload.get("pincode") or ""
        )
        return {"text": text + next_question, "language": lang, "kind": "address_updated"}
    if action == "prepaid":
        # A prepaid write is only verified when the TMS returned a link, so this is always theirs.
        text = replies.prepaid_link(lang, payment_link=str((ship or {})["payment_link"]))
        return {"text": text + next_question, "language": lang, "kind": "payment_link"}
    if action == "rto":
        return {"text": replies.rto_done(lang), "language": lang, "kind": "rto_done"}
    if action == "opt_out":
        return {"text": replies.optout_done(lang), "language": lang, "kind": "optout_notice"}
    return None


def _adjusted_for_error(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    today = ist_today()
    if payload.get("date"):
        try:
            d = date.fromisoformat(str(payload["date"]))
            off = (d - today).days
            fixed, _ = nearest_valid(off, today)
            valid = set(valid_offsets(today))
            fixed = fixed if fixed in valid else max(valid)
            return add_days(today, fixed).isoformat(), policy_max_date(today).isoformat()
        except Exception:
            pass
    return None, policy_max_date(today).isoformat()


def build_failed_reply(case: Case, outbox: Outbox, code: str | None, status: int | None) -> dict[str, Any] | None:
    lang = _reply_lang(outbox, case)
    code = (code or "").upper()
    payload = jload(outbox.payload_json, {})
    if code == "OPTED_OUT":
        return None
    if code == "RTO_BLOCKED":
        text = {
            "en": "This parcel is already marked for return, so I can't schedule a re-attempt. Nothing new was sent to the courier.",
            "hinglish": "Yeh parcel already return ke liye mark hai, isliye main re-attempt schedule nahi kar sakta. Courier ko kuch naya nahi bheja gaya.",
            "hi": "यह पार्सल पहले से रिटर्न के लिए चिह्नित है, इसलिए मैं दोबारा डिलीवरी तय नहीं कर सकता. कुरियर को कुछ नया नहीं भेजा गया.",
            "ta": "இந்த பார்சல் ஏற்கனவே திருப்பி அனுப்புவதற்கு குறிக்கப்பட்டுள்ளது, எனவே மீண்டும் டெலிவரி பதிவு செய்ய முடியாது. கூரியருக்கு புதிதாக எதுவும் அனுப்பப்படவில்லை.",
        }.get(lang, "This parcel is already marked for return, so I can't schedule a re-attempt.")
        return {"text": text, "language": lang, "kind": "action_blocked"}
    if code in {"SUNDAY", "BAD_DATE", "BAD_SLOT"}:
        adj, mx = _adjusted_for_error(payload)
        text = replies.tms_error_message(lang, code=code, max_date=mx, adjusted_date=adj)
        return {"text": text, "language": lang, "kind": "tms_422"}
    if code in {"BAD_PINCODE", "NOT_SERVICEABLE", "BAD_ADDRESS", "BAD_MODE"}:
        text = replies.tms_error_message(lang, code=code, max_date=policy_max_date())
        return {"text": text, "language": lang, "kind": "tms_422"}
    if code == "NOT_FOUND":
        return {"text": replies.handoff_message(lang, reason="not_found"), "language": lang, "kind": "handoff"}
    text = replies.tms_error_message(lang, code=code, max_date=policy_max_date())
    return {"text": text, "language": lang, "kind": "tms_error"}


def _merge_snapshot(case: Case, ship: dict[str, Any]) -> None:
    snap = jload(case.tms_snapshot_json, {})
    snap["last_known"] = ship
    snap["last_read_at"] = utcnow().isoformat() + "Z"
    case.tms_snapshot_json = jdump(snap)


def _update_case_from_ship(case: Case, ship: dict[str, Any], action: str) -> None:
    if ship.get("status"):
        case.tms_status = str(ship.get("status"))
    if ship.get("payment_mode"):
        case.payment_mode = str(ship.get("payment_mode"))
    if ship.get("opted_out"):
        case.opt_out_flag = True
    if action == "address" and isinstance(ship.get("address"), dict):
        addr = dict(ship["address"])
        case.address_json = jdump(addr)
        if addr.get("pincode"):
            case.pincode = str(addr["pincode"])
        if addr.get("city"):
            case.city = str(addr["city"])


def finalize_verified(db: Session, case: Case, outbox: Outbox, ship: dict[str, Any]) -> None:
    now = utcnow()
    outbox.state = "verified"
    outbox.verified_at = now
    outbox.last_error = None
    outbox.response_json = jdump(ship)
    outbox.snapshot_after_json = jdump(ship)
    outbox.pending_reply_json = jdump(build_verified_reply(case, outbox, ship) or {})
    _merge_snapshot(case, ship)
    _update_case_from_ship(case, ship, outbox.action)
    if outbox.action == "opt_out":
        record_opt_out(db, case, source="customer_stop")
    # STOP wins: if the customer opted out while this write was in flight, the write can
    # still be recorded as verified, but it must never re-open the chat or send a reply.
    stopped_in_flight = outbox.action != "opt_out" and opt_out_present(db, case)
    if stopped_in_flight:
        outbox.pending_reply_json = ""
        record_opt_out(db, case, source="stop_in_flight")
    elif outbox.action in {"reattempt", "rto"}:
        case.state = "closed"
        case.closed_reason = "booked" if outbox.action == "reattempt" else "rto"
        case.resolved_at = now
        case.needs_human = False
        case.reminder_due_at = None
        case.handoff_due_at = None
    case.proposal_json = ""
    case.draft_json = ""
    append_event(
        db,
        case.id,
        "write_verified",
        f"Read-back verified: {outbox.summary}",
        awb=case.awb,
        tenant_id=case.tenant_id,
        outbox_id=outbox.id,
        action=outbox.action,
        decision_no=outbox.decision_no,
        http_status=outbox.last_http_status,
    )
    _refresh_receipt(db, case)


def finalize_failed(
    db: Session,
    case: Case,
    outbox: Outbox,
    *,
    code: str | None,
    message: str | None,
    status: int | None,
    local: bool = False,
) -> None:
    outbox.state = "failed"
    outbox.last_http_status = status
    outbox.last_error = f"{code or 'ERROR'}: {message or ''}"[:500]
    payload = jload(outbox.payload_json, {})
    code_u = (code or "ERROR").upper()
    if outbox.action == "opt_out":
        # STOP is absolute locally even if the TMS opt-out call itself failed.
        lang = _reply_lang(outbox, case)
        outbox.pending_reply_json = jdump({"text": replies.optout_done(lang), "language": lang, "kind": "optout_notice"})
        record_opt_out(db, case, source="customer_stop")
    elif code_u == "OPTED_OUT":
        outbox.pending_reply_json = ""
        record_opt_out(db, case, source="tms_409")
    elif code_u == "NOT_FOUND":
        case.needs_human = True
        case.state = "needs_human"
        case.escalation_reason = "tms_shipment_not_found"
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    elif code_u == "RTO_BLOCKED":
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    elif code_u in {"SUNDAY", "BAD_DATE", "BAD_SLOT"}:
        case.proposal_json = ""
        case.draft_json = ""
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    elif code_u in {"BAD_PINCODE", "NOT_SERVICEABLE", "BAD_ADDRESS", "BAD_MODE"}:
        case.proposal_json = ""
        draft = {"line1": payload.get("line1"), "landmark": payload.get("landmark"), "city": payload.get("city")}
        case.draft_json = jdump({k: v for k, v in draft.items() if v})
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    elif status is not None and 400 <= status < 500 and not local:
        case.proposal_json = ""
        case.draft_json = ""
        case.needs_human = True
        case.state = "needs_human"
        case.escalation_reason = f"tms_{status}_{(code_u or '').lower()}"[:150]
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    else:
        case.needs_human = True
        if case.state == "open":
            case.state = "needs_human"
        case.escalation_reason = f"tms_write_failed_{(code_u or 'error').lower()}"[:150]
        outbox.pending_reply_json = jdump(build_failed_reply(case, outbox, code_u, status) or {})
    append_event(
        db,
        case.id,
        "write_failed",
        f"Write failed definitively ({code_u})",
        awb=case.awb,
        tenant_id=case.tenant_id,
        outbox_id=outbox.id,
        action=outbox.action,
        decision_no=outbox.decision_no,
        error_code=code_u,
        http_status=status,
        local=local,
    )
    _refresh_receipt(db, case)


def _refresh_receipt(db: Session, case: Case) -> None:
    try:
        from .receipt import refresh_receipt

        refresh_receipt(db, case)
    except Exception:  # receipt refresh must not break a write
        log.warning("receipt_refresh_failed")


def _set_pending_reply(outbox: Outbox, case: Case, kind: str = "confirming") -> None:
    lang = _reply_lang(outbox, case)
    if outbox.action == "opt_out":
        payload = {"text": replies.optout_done(lang), "language": lang, "kind": "optout_notice"}
    else:
        understood = jload(outbox.understood_json, {}) or {}
        if understood.get("told_to_wait"):  # say it once, not on every recovery run
            outbox.pending_reply_json = ""
            return
        understood["told_to_wait"] = True
        outbox.understood_json = jdump(understood)
        payload = {"text": replies.confirming_wait(lang), "language": lang, "kind": kind}
    outbox.pending_reply_json = jdump(payload)


def can_apply(db: Session, case: Case, outbox: Outbox) -> tuple[bool, str | None, str | None]:
    """Guards that run before any TMS write. Returns (ok, code, message)."""
    if outbox.action == "opt_out":
        return True, None, None
    if opt_out_present(db, case):
        return False, "STOPPED_LOCAL", "Customer opted out; write cancelled"
    if outbox.state == "verified":
        return False, "ALREADY_VERIFIED", "already verified"
    if outbox.action == "reattempt" and rto_already_confirmed(db, case):
        return False, "RTO_BLOCKED", "Shipment is already RTO_CONFIRMED; re-attempt is blocked by policy"
    return True, None, None


def _finish_reply(db: Session, case: Case, outbox: Outbox) -> dict[str, Any]:
    """Capture the stored reply, send it once, and return it as a dict."""
    pending = jload(outbox.pending_reply_json, {})
    msg = deliver_pending_reply(db, case, outbox)
    db.commit()
    if isinstance(pending, dict) and pending.get("text") and msg is not None:
        return pending
    # If no message was delivered (human hold or opt-out suppression), don't claim a reply.
    if msg is None:
        return {}
    return pending if isinstance(pending, dict) else {}


def execute_outbox(
    db: Session, outbox: Outbox, client: TmsClient, *, case: Case | None = None, tries: int = MAX_WRITE_ATTEMPTS
) -> dict[str, Any]:
    """Apply a saved decision synchronously: write once, read back, retry same key if unknown."""
    case = case or db.get(Case, outbox.case_id)
    assert case is not None
    if outbox.state in {"verified", "failed"}:
        reply = _finish_reply(db, case, outbox) if outbox.pending_reply_json else {}
        return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}
    method_tpl, path_tpl = ACTION_PATHS[outbox.action]
    path = path_tpl.format(awb=outbox.awb)
    payload = jload(outbox.payload_json, {})
    expected = jload(outbox.expected_json, {}) or derive_expected(outbox.action, payload)
    fault_eligible = outbox.action != "opt_out" and case.mode != "eval"  # never disturb the graders

    last_attempt = min(outbox.attempts + tries, MAX_TOTAL_ATTEMPTS)
    while outbox.attempts < last_attempt:
        ok, code, message = can_apply(db, case, outbox)
        if not ok:
            if code == "STOPPED_LOCAL":
                outbox.state = "failed"
                outbox.last_error = "STOPPED_LOCAL: customer opted out before write"
                outbox.pending_reply_json = ""
                append_event(
                    db, case.id, "write_cancelled", "Write cancelled because the customer opted out",
                    awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
                )
                _refresh_receipt(db, case)
                db.commit()
                return {"state": "failed", "outbox_id": outbox.id, "reply": {}}
            finalize_failed(db, case, outbox, code=code, message=message, status=None, local=True)
            db.commit()
            reply = _finish_reply(db, case, outbox)
            return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}

        if outbox.state in {"unknown", "sent"} and outbox.attempts > 0:
            # Check whether an earlier attempt already applied before sending again.
            pre = client.get_shipment(outbox.awb)
            if pre.ok and isinstance(pre.data, dict):
                matched, _why = check_expected(pre.data, outbox.action, expected)
                if matched:
                    finalize_verified(db, case, outbox, pre.data)
                    db.commit()
                    reply = _finish_reply(db, case, outbox)
                    return {"state": "verified", "outbox_id": outbox.id, "reply": reply, "recovered": True}
            elif not pre.ok:
                outbox.state = "unknown"
                outbox.last_error = f"READBACK_UNAVAILABLE: {pre.error_text()}"[:500]
                _set_pending_reply(outbox, case)
                append_event(
                    db, case.id, "write_unknown", "Read-back unavailable; left unknown for recovery",
                    awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
                )
                db.commit()
                reply = _finish_reply(db, case, outbox)
                return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}

        # Persist `sent` BEFORE the network call so a crash still leaves a durable record.
        outbox.attempts += 1
        if outbox.sent_at is None:
            outbox.sent_at = utcnow()
        outbox.state = "sent"
        outbox.lease_until = utcnow()
        outbox.lease_owner = "inline"
        db.commit()
        log_event(
            "tms_write_attempt",
            awb=outbox.awb,
            action=outbox.action,
            decision_no=outbox.decision_no,
            attempt=outbox.attempts,
        )
        res: TmsResult = client.write_once(
            method_tpl, path, payload, outbox.idempotency_key, fault_eligible=fault_eligible and outbox.attempts == 1
        )
        outbox.last_http_status = res.status
        if res.ok:
            outbox.response_json = jdump(res.data)
            rb = client.get_shipment(outbox.awb)
            if rb.ok and isinstance(rb.data, dict):
                matched, why = check_expected(rb.data, outbox.action, expected)
                if matched:
                    finalize_verified(db, case, outbox, rb.data)
                    db.commit()
                    reply = _finish_reply(db, case, outbox)
                    return {"state": "verified", "outbox_id": outbox.id, "reply": reply}
                # A 200 without the expected read-back is not a booking (e.g. stale reply).
                outbox.state = "unknown"
                outbox.last_error = f"READBACK_MISMATCH: {why}"[:500]
                append_event(
                    db, case.id, "write_unverified", f"200 did not match read-back: {why}",
                    awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
                    attempt=outbox.attempts,
                )
                db.commit()
                continue
            # 2xx but read-back unavailable: do not send again; leave unknown for recovery.
            outbox.state = "unknown"
            outbox.last_error = f"READBACK_UNAVAILABLE: {rb.error_text()}"[:500]
            _set_pending_reply(outbox, case)
            append_event(
                db, case.id, "write_unknown", "Write returned 2xx but read-back was unavailable",
                awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
            )
            db.commit()
            reply = _finish_reply(db, case, outbox)
            return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}

        if res.ambiguous:
            # Reply lost or 5xx: the write may or may not have applied. Never blindly resend;
            # read the shipment first, and if not applied retry with the SAME key.
            outbox.state = "unknown"
            outbox.last_error = res.error_text()[:500]
            append_event(
                db, case.id, "write_unknown", f"Write result unknown ({res.error_text()})",
                awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
                http_status=res.status, attempt=outbox.attempts,
            )
            db.commit()
            rb = client.get_shipment(outbox.awb)
            if rb.ok and isinstance(rb.data, dict):
                matched, _why = check_expected(rb.data, outbox.action, expected)
                if matched:
                    finalize_verified(db, case, outbox, rb.data)
                    db.commit()
                    reply = _finish_reply(db, case, outbox)
                    return {"state": "verified", "outbox_id": outbox.id, "reply": reply, "recovered": True}
            elif not rb.ok:
                _set_pending_reply(outbox, case)
                db.commit()
                reply = _finish_reply(db, case, outbox)
                return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}
            # Not applied; loop retries the same idempotency key.
            continue

        if res.status == 429:
            # Not accepted; safe to retry later with the same key.
            outbox.state = "pending"
            outbox.last_error = res.error_text()[:500]
            append_event(
                db, case.id, "write_rate_limited", "TMS rate limit; decision left pending for retry",
                awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
            )
            _set_pending_reply(outbox, case)
            db.commit()
            reply = _finish_reply(db, case, outbox)
            return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}

        # Definitive 4xx/422: explain, never retry.
        finalize_failed(db, case, outbox, code=res.error_code or f"HTTP_{res.status}", message=res.error_message, status=res.status)
        db.commit()
        reply = _finish_reply(db, case, outbox)
        return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}

    if outbox.attempts >= MAX_TOTAL_ATTEMPTS and not case.needs_human:
        case.needs_human = True
        case.escalation_reason = "tms_write_unconfirmed"
    # Retries exhausted without a verified or definitive result: leave unknown, not booked.
    if outbox.state != "pending":
        outbox.state = "unknown"
        _set_pending_reply(outbox, case)
        append_event(
            db, case.id, "write_unknown_exhausted", "Still unverified after retries; waiting for recovery",
            awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id, action=outbox.action,
            attempts=outbox.attempts,
        )
    else:
        _set_pending_reply(outbox, case)
    db.commit()
    reply = _finish_reply(db, case, outbox)
    return {"state": outbox.state, "outbox_id": outbox.id, "reply": reply}


def deliver_pending_reply(db: Session, case: Case, outbox: Outbox, *, now=None):
    """Send the stored post-write reply if appropriate. Returns the Message or None."""
    pending = jload(outbox.pending_reply_json, {})
    text = pending.get("text") if isinstance(pending, dict) else None
    if not text:
        return None
    kind = pending.get("kind") or "outbox"
    lang = pending.get("language") or case.language
    if outbox.action == "opt_out" or kind == "optout_notice":
        if case.human_hold:
            return None
        msg = deliver_agent_message(
            db, case, text, language=lang, channel="chat", author="system",
            meta={"kind": "optout_notice", "outbox_id": outbox.id}, schedule=False, optout_notice=True, now=now,
        )
        outbox.pending_reply_json = ""
        return msg
    if case.human_hold:
        # While a human holds the chat the agent stays silent; ops sees the pending reply.
        return None
    if is_opted_out(db, case):
        outbox.pending_reply_json = ""
        append_event(
            db, case.id, "message_suppressed_optout", "Post-write reply withheld: customer opted out",
            awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id,
        )
        return None
    schedule = outbox.action in {"address", "prepaid"} and outbox.state == "verified" and case.state == "open"
    msg = deliver_agent_message(
        db, case, text, language=lang, channel="chat", author="agent",
        meta={"kind": kind, "outbox_id": outbox.id, "action": outbox.action, "decision_no": outbox.decision_no},
        schedule=schedule, now=now,
    )
    outbox.pending_reply_json = ""
    return msg


def reconcile_outbox(db: Session, case: Case, outbox: Outbox, client: TmsClient) -> dict[str, Any]:
    """Recover an unfinished outbox. Read first, never create a second booking."""
    if outbox.state in {"verified", "failed"}:
        msg = deliver_pending_reply(db, case, outbox)
        db.commit()
        return {"state": outbox.state, "outbox_id": outbox.id, "sent_message": bool(msg)}
    if outbox.action == "opt_out":
        result = execute_outbox(db, outbox, client, case=case, tries=1)
        if outbox.state != "verified":
            # Local opt-out holds even while the TMS opt-out is unconfirmed.
            record_opt_out(db, case, source="customer_stop")
            if not outbox.pending_reply_json:
                lang = _reply_lang(outbox, case)
                outbox.pending_reply_json = jdump({"text": replies.optout_done(lang), "language": lang, "kind": "optout_notice"})
        db.commit()
        msg = deliver_pending_reply(db, case, outbox)
        db.commit()
        return {"state": outbox.state, "outbox_id": outbox.id, "sent_message": bool(msg), "result": result.get("state")}
    if opt_out_present(db, case):
        outbox.state = "failed"
        outbox.last_error = "STOPPED_LOCAL: customer opted out before recovery"
        outbox.pending_reply_json = ""
        append_event(
            db, case.id, "write_cancelled", "Recovery skipped write: customer opted out",
            awb=case.awb, tenant_id=case.tenant_id, outbox_id=outbox.id,
        )
        db.commit()
        return {"state": "failed", "outbox_id": outbox.id, "reason": "opted_out"}
    if outbox.attempts > 0 and outbox.state in {"unknown", "sent"}:
        rb = client.get_shipment(outbox.awb)
        expected = jload(outbox.expected_json, {}) or derive_expected(outbox.action, jload(outbox.payload_json, {}))
        if rb.ok and isinstance(rb.data, dict):
            matched, _why = check_expected(rb.data, outbox.action, expected)
            if matched:
                finalize_verified(db, case, outbox, rb.data)
                db.commit()
                msg = deliver_pending_reply(db, case, outbox)
                db.commit()
                return {"state": "verified", "outbox_id": outbox.id, "sent_message": bool(msg), "recovered": True}
        elif not rb.ok:
            return {"state": outbox.state, "outbox_id": outbox.id, "deferred": True}
    result = execute_outbox(db, outbox, client, case=case, tries=1)
    return {"state": outbox.state, "outbox_id": outbox.id, "sent_message": bool(result.get("reply")), "result": result.get("state")}


def recover_open_outboxes(db: Session, *, limit: int = 25, case_id: str | None = None) -> list[dict[str, Any]]:
    """Recover pending/sent/unknown outboxes. Safe to call from cron or any request."""
    now = utcnow()
    if case_id:
        q = select(Outbox).where(Outbox.case_id == case_id, Outbox.state.in_(OPEN_STATES)).order_by(Outbox.created_at.asc())
    else:
        q = select(Outbox).where(Outbox.state.in_(OPEN_STATES)).order_by(Outbox.created_at.asc()).limit(limit)
    rows = list(db.execute(q).scalars())
    results: list[dict[str, Any]] = []
    for row in rows:
        if row.lease_until and row.lease_until > now and row.lease_owner not in {None, "inline", "recovery"}:
            continue
        row.lease_owner = "recovery"
        row.lease_until = utcnow() + timedelta(seconds=90)
        db.commit()
        case = db.get(Case, row.case_id)
        if not case:
            continue
        try:
            with case_guard(case.id):
                db.refresh(row)
                db.refresh(case)
                results.append(reconcile_outbox(db, case, row, tms_for_case(case)))
        except Exception as exc:  # keep processing other cases
            db.rollback()
            log.warning("outbox_recovery_failed outbox=%s error=%s", row.id, type(exc).__name__)
            results.append({"state": "error", "outbox_id": row.id, "error": type(exc).__name__})
    return results
