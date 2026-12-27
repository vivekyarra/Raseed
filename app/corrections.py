"""Correct this booking.

When a receipt shows a broken step (or the booking simply needs to change), an
operator can re-send the right decision from the receipt page. A correction is
a normal outbox decision with a NEW decision number and therefore a new
idempotency key, written once and verified by an independent read-back exactly
like an agent decision. It never edits or deletes old receipt rows: the new
decision sits next to the old one.

Local policy still applies: no writes after STOP, no re-attempt after
RTO_CONFIRMED, only one open write per shipment, and brand action rules.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import policy, replies
from .brands import brand_config
from .conversation import brand_lang
from .db import append_event, jload
from .models import Case, Outbox
from .outbox import (
    check_expected,
    derive_expected,
    execute_outbox,
    outbox_open_for_shipment,
    reconcile_outbox,
    rto_already_confirmed,
)
from .receipt import refresh_receipt
from .security import get_logger
from .tms import TmsClient, tms_for_case

log = get_logger()


class CorrectionError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _payload_for(action: str, data: dict[str, Any], case: Case) -> dict[str, Any]:
    if action == "reattempt":
        date_s = str(data.get("date") or "").strip()
        slot = str(data.get("slot") or "").strip().lower()
        if not date_s or slot not in {"morning", "afternoon", "evening"}:
            raise CorrectionError(422, "Pick a date (YYYY-MM-DD) and a slot: morning, afternoon or evening.")
        today = policy.ist_today()
        ok, why = policy.valid_date_and_slot(date_s, slot, today=today)
        if not ok:
            # Offer the nearest valid day instead of silently moving the booking.
            nearest = policy.nearest_valid_for_date(date_s, today)
            hint = ""
            if nearest is not None:
                hint = f" Nearest valid day: {policy.add_days(today, nearest).isoformat()}."
            label = {"SUNDAY": "No deliveries on Sunday", "BAD_DATE": "Date must be within today and the next valid 3 days", "BAD_SLOT": "Unknown slot"}.get(why or "", why or "Invalid date")
            raise CorrectionError(422, f"{label}.{hint}")
        return {"date": date_s, "slot": slot, "note": str(data.get("note") or "Corrected from the receipt by ops")[:200]}
    if action == "address":
        line1 = str(data.get("line1") or "").strip()
        landmark = str(data.get("landmark") or "").strip()
        pincode = str(data.get("pincode") or "").strip()
        city = str(data.get("city") or "").strip()
        if not line1 or not landmark:
            raise CorrectionError(422, "House/street (line1) and landmark are both required.")
        if not policy.is_pincode_shape(pincode):
            raise CorrectionError(422, "Pincode must be exactly 6 digits.")
        return {"line1": line1[:200], "landmark": landmark[:160], "city": (city or policy.city_for_pincode(pincode, case.city))[:80], "pincode": pincode}
    if action == "prepaid":
        return {"mode": "prepaid"}
    if action == "rto":
        return {"reason": str(data.get("reason") or "Customer refused the parcel")[:200]}
    raise CorrectionError(422, "Unknown action. Use reattempt, address, prepaid or rto.")


def correct_booking(
    db: Session,
    case: Case,
    *,
    action: str,
    data: dict[str, Any] | None = None,
    actor: str = "ops",
    client: TmsClient | None = None,
) -> dict[str, Any]:
    """Re-send a corrected decision. Returns {ok, outbox_id, state, reply, receipt, noop}."""
    data = data or {}
    action = (action or "").strip().lower()
    if action == "address_update":
        action = "address"
    if action not in {"reattempt", "address", "prepaid", "rto"}:
        raise CorrectionError(422, "Unknown action. Use reattempt, address, prepaid or rto.")

    cfg = brand_config(case.brand)
    key = "address_update" if action == "address" else action
    if key not in cfg.allowed_actions:
        raise CorrectionError(422, f"{cfg.name} does not allow '{action}' (brand policy).")

    if case.opt_out_flag or case.state == "opted_out":
        raise CorrectionError(409, "This customer opted out (STOP). No messages or writes are allowed.")
    if case.mode == "eval":
        raise CorrectionError(403, "Eval conversations cannot be edited from the console.")

    client = client or tms_for_case(case)

    # Refresh the TMS view first so we know the shipment's current state.
    live = client.get_shipment(case.awb)
    if not live.ok or not isinstance(live.data, dict):
        raise CorrectionError(503, f"Could not read the shipment from the TMS ({live.error_text()[:120]}). Nothing was sent.")
    ship: dict[str, Any] = live.data
    if ship.get("opted_out"):
        from .messaging import record_opt_out

        record_opt_out(db, case, source="tms_opt_out")
        db.commit()
        raise CorrectionError(409, "The TMS says this customer opted out. No writes are allowed.")

    if action == "reattempt" and rto_already_confirmed(db, case):
        raise CorrectionError(409, "RTO is already confirmed for this shipment. Raseed never re-attempts after an RTO.")

    payload = _payload_for(action, data, case)

    # One open write per shipment: finish an earlier ambiguous one first.
    open_row = outbox_open_for_shipment(db, case.tenant_id, case.awb)
    if open_row is not None:
        other_case = db.get(Case, open_row.case_id) or case
        reconcile_outbox(db, other_case, open_row, client)
        if outbox_open_for_shipment(db, case.tenant_id, case.awb) is not None:
            raise CorrectionError(409, "Another write for this shipment is still unfinished. Recover it first, then correct.")

    # Idempotent button: if the latest decision already says exactly this and the TMS agrees, do nothing.
    latest = db.execute(
        select(Outbox).where(Outbox.case_id == case.id).order_by(Outbox.decision_no.desc()).limit(1)
    ).scalar_one_or_none()
    if latest is not None and latest.state == "verified" and latest.action == action:
        lp = jload(latest.payload_json, {}) or {}
        same = all(lp.get(k) == v for k, v in payload.items() if k != "note")
        if same:
            matched, _why = check_expected(ship, action, jload(latest.expected_json, {}) or derive_expected(action, payload))
            if matched:
                receipt = refresh_receipt(db, case)
                db.commit()
                return {
                    "ok": True,
                    "noop": True,
                    "outbox_id": latest.id,
                    "state": latest.state,
                    "reply": {},
                    "message": "The TMS already matches this decision; nothing new was sent.",
                    "receipt": receipt,
                }

    lang = brand_lang(case, case.language)
    if action == "reattempt":
        readback = replies.readback_reattempt(lang, d=policy.as_date(payload["date"]), slot=payload["slot"])
    elif action == "address":
        readback = replies.readback_address(lang, line1=payload["line1"], landmark=payload["landmark"], city=payload["city"], pincode=payload["pincode"])
    elif action == "prepaid":
        readback = replies.readback_prepaid(lang, cod_amount=int(case.cod_amount or 0))
    else:
        readback = replies.readback_rto(lang)

    from .outbox import new_outbox

    understood: dict[str, Any] = {
        "action": action,
        "language": lang,
        "reply_language": lang,
        "source": "correction",
        "readback": readback,
        "corrected_by": actor,
    }
    if action == "reattempt":
        understood.update({"date": payload["date"], "slot": payload["slot"], "day_word": "corrected by ops"})
    elif action == "address":
        understood.update({k: payload[k] for k in ("line1", "landmark", "city", "pincode")})

    outbox = new_outbox(
        db,
        case,
        action,
        payload,
        understood=understood,
        readback_text=f"[Operator correction on existing customer confirmation] {readback}",
        customer_yes_text="Correction by delivery desk (no new customer message)",
        source="correction",
        note=f"Correct this booking by {actor}" + (f": {data.get('note')}" if data.get("note") else ""),
    )
    # A correction on a closed/needs_human case reopens it for the write, but leaves takeover state alone.
    if case.state == "closed" and case.closed_reason in {"booked", "rto"}:
        case.state = "open"
        case.closed_reason = None
        case.resolved_at = None
    append_event(
        db,
        case.id,
        "correction_requested",
        f"Operator correction: re-send {action} from the receipt",
        awb=case.awb,
        tenant_id=case.tenant_id,
        actor=actor,
        outbox_id=outbox.id,
        action=action,
    )
    db.commit()  # decision is durable before the network call

    execute_outbox(db, outbox, client, case=case)
    db.refresh(outbox)
    db.refresh(case)
    receipt = refresh_receipt(db, case)
    db.commit()
    ok = outbox.state == "verified"
    message = {
        "verified": "Corrected booking verified by TMS read-back.",
        "failed": f"The TMS rejected the corrected booking: {outbox.last_error or 'error'}",
        "pending": "Corrected booking saved; the TMS write is unfinished and will be recovered.",
        "unknown": "Corrected booking result is unknown; recovery will read the TMS before retrying the same key.",
        "sent": "Corrected booking sent; waiting for read-back recovery.",
    }.get(outbox.state, outbox.state)
    log.info(
        "correction_done case=%s action=%s outbox=%s state=%s",
        case.id,
        action,
        outbox.id,
        outbox.state,
    )
    return {
        "ok": ok,
        "noop": False,
        "outbox_id": outbox.id,
        "state": outbox.state,
        "error": outbox.last_error,
        "reply": {},
        "message": message,
        "receipt": receipt,
    }
