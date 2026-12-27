"""The receipt: five steps that make every rescue provable, and show which broke."""
from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import append_event, jdump, jload
from .messaging import is_opted_out
from .models import AuditFinding, Case, Message, Outbox, Receipt
from .policy import SLOT_WINDOWS, format_date_en, ist_today, max_date as policy_max_date
from .security import (
    PHONE_LOOSE_RE,
    PHONE_RE,
    iso,
    mask_name,
    mask_phone,
    utcnow,
)

STEP_TITLES = {
    "wrote": "Customer said",
    "understood": "We understood",
    "confirm": "Customer agreed",
    "write": "We changed",
    "readback": "TMS now says",
}


def mask_phones_only(text: str | None) -> str:
    out = PHONE_RE.sub(lambda m: mask_phone(m.group(0)), str(text or ""))
    # Don't double-mask lines that already contain bullets.
    if "•" not in out:
        out = PHONE_LOOSE_RE.sub(lambda m: mask_phone(m.group(0)), out)
    return out


def _outbox_dict(o: Outbox) -> dict[str, Any]:
    payload = jload(o.payload_json, {})
    understood = jload(o.understood_json, {})
    expected = jload(o.expected_json, {})
    snap_after = jload(o.snapshot_after_json, {})
    return {
        "id": o.id,
        "action": o.action,
        "decision_no": o.decision_no,
        "idempotency_key": o.idempotency_key,
        "payload": payload,
        "understood": understood,
        "expected": expected,
        "readback_text": o.readback_text,
        "customer_yes_text": o.customer_yes_text,
        "summary": o.summary,
        "source": o.source,
        "note": o.note,
        "state": o.state,
        "attempts": o.attempts,
        "last_error": o.last_error,
        "last_http_status": o.last_http_status,
        "created_at": iso(o.created_at),
        "sent_at": iso(o.sent_at),
        "verified_at": iso(o.verified_at),
        "snapshot_after": snap_after,
    }


def _shipment_view(ship: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": ship.get("status"),
        "payment_mode": ship.get("payment_mode"),
        "payment_link": ship.get("payment_link"),
        "opted_out": ship.get("opted_out"),
        "next_attempt": ship.get("next_attempt"),
        "address": ship.get("address"),
        "brand": ship.get("brand"),
        "cod_amount": ship.get("cod_amount"),
        "timeline": ship.get("timeline") or [],
    }


def _plain(action: str, p: dict[str, Any]) -> str:
    """A decision in a few plain words."""
    if action == "reattempt":
        return f"Deliver {format_date_en(date.fromisoformat(p['date']))}, {SLOT_WINDOWS[p['slot']]}" if p.get("date") and p.get("slot") else "Deliver again"
    if action == "address":
        return "New address: " + ", ".join(str(p[k]) for k in ("line1", "landmark", "city", "pincode") if p.get(k))
    return {"prepaid": "Pay online", "rto": "Return to the brand", "opt_out": "Stop all messages"}.get(action, action)


def _step_lines(inbound: list[Message], latest: Outbox | None, proposal: dict[str, Any], ship: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    """What the receipt shows for each step. Short on purpose: the full record is in the database."""
    def line(text: str, kind: str = "plain") -> dict[str, str]:
        return {"text": mask_phones_only(text), "kind": kind}

    out: dict[str, list[dict[str, str]]] = {"wrote": [line(m.text, "quote") for m in inbound[-3:]] or [line("No reply yet")]}
    if latest:
        said = jload(latest.understood_json, {}) or {}
        reader = {"llm": "Read by Gemini", "correction": "Corrected by the desk"}.get(str(said.get("source")), "Read by our rules")
        out["understood"] = [line(_plain(latest.action, jload(latest.payload_json, {}) or {})), line(reader, "key")]
        out["confirm"] = [line(latest.customer_yes_text or "—", "quote")] if latest.source != "correction" else [line("Changed by the desk")]
        tries = f"{latest.attempts} {'try' if latest.attempts == 1 else 'tries'}"
        state = {"verified": "1 change sent", "failed": "The TMS refused it", "unknown": "Sent. No clear answer yet"}.get(latest.state, "Saved, not finished")
        out["write"] = [line(f"{state} · {tries}"), line("Key " + latest.idempotency_key.split(":", 2)[-1], "key")]
        if latest.state == "failed" and latest.last_error:
            out["write"].append(line(latest.last_error))
    else:
        out["understood"] = [line(_plain(proposal["action"], proposal))] if proposal.get("action") else [line("Nothing yet")]
        out["confirm"] = [line("Waiting for a yes")]
        out["write"] = [line("Nothing sent")]
    status = {"NDR": "Delivery failed", "REATTEMPT_SCHEDULED": "Delivery booked", "RTO_CONFIRMED": "Going back to the brand"}.get(str(ship.get("status")), str(ship.get("status") or "Not checked"))
    now = [line("Customer opted out" if ship.get("opted_out") else status)]
    nxt = ship.get("next_attempt")
    if isinstance(nxt, dict) and ship.get("status") == "REATTEMPT_SCHEDULED":
        now = [line(f"Booked for {format_date_en(date.fromisoformat(nxt['date']))}, {SLOT_WINDOWS.get(nxt['slot'], nxt['slot'])}")]
    if latest and latest.state == "verified" and latest.action in {"address", "prepaid"} and ship.get("status") == "NDR":
        now = [line("Changed. No delivery day yet")]
    if latest and latest.action == "address" and isinstance(ship.get("address"), dict):
        now.append(line(", ".join(str(ship["address"][k]) for k in ("line1", "landmark", "city", "pincode") if ship["address"].get(k))))
    if str(ship.get("payment_mode") or "").startswith("PREPAID"):
        now.append(line("Payment link sent"))
    out["readback"] = now
    return out


def build_receipt(db: Session, case: Case) -> dict[str, Any]:
    from .outbox import check_expected, derive_expected, rto_already_confirmed

    messages = list(
        db.execute(
            select(Message).where(Message.case_id == case.id).order_by(Message.created_at.asc(), Message.id.asc())
        ).scalars()
    )
    outboxes = list(
        db.execute(select(Outbox).where(Outbox.case_id == case.id).order_by(Outbox.decision_no.asc())).scalars()
    )
    latest = outboxes[-1] if outboxes else None
    inbound = [m for m in messages if m.role == "customer" and (m.text or "").strip()]
    proposal = jload(case.proposal_json, {})
    snap = jload(case.tms_snapshot_json, {})
    last_known = snap.get("last_known") or {}
    expected_today = ist_today()
    findings = list(
        db.execute(
            select(AuditFinding).where(AuditFinding.case_id == case.id, AuditFinding.status == "open").order_by(AuditFinding.created_at.desc())
        ).scalars()
    )

    # --- Steps 1 and 2: what the customer said, what we understood ---------
    wrote_status = "ok" if inbound else "pending"
    understood_status = "ok" if latest else "pending"

    # --- Step 3: read-back and yes ----------------------------------------
    if latest:
        if latest.readback_text and latest.customer_yes_text:
            confirm_status, confirm_summary = "ok", "Read back in full, then the customer said yes"
        else:
            confirm_status, confirm_summary = "broken", "The receipt is missing the read-back or the customer's yes"
    elif proposal and proposal.get("readback"):
        confirm_status, confirm_summary = "pending", "Read back; waiting for the customer's YES"
    elif proposal:
        confirm_status, confirm_summary = "pending", "Waiting for customer confirmation"
    else:
        confirm_status, confirm_summary = "pending", "Nothing read back yet"

    # --- Step 4: the write ------------------------------------------------
    if latest:
        if latest.state == "verified":
            write_status, write_summary = "ok", f"One {latest.action.replace('_', ' ')} write sent and verified"
        elif latest.state == "failed":
            write_status, write_summary = "broken", f"The TMS rejected this {latest.action.replace('_', ' ')} write ({latest.last_error or 'error'})"
        elif latest.state in {"pending", "sent"}:
            write_status, write_summary = "pending", "Decision saved; write not finished yet"
        else:
            write_status, write_summary = "broken", "Write result is unknown (reply lost); not confirmed yet"
    else:
        write_status, write_summary = "pending", "No write sent to TMS yet"

    # --- Step 5: independent read-back ------------------------------------
    live_ship: dict[str, Any] = {}
    if latest and latest.state == "verified" and jload(latest.snapshot_after_json, {}):
        live_ship = jload(latest.snapshot_after_json, {})
    elif last_known:
        live_ship = last_known

    readback_status = "pending"
    readback_summary = "No change has been confirmed with the TMS yet"
    if live_ship:
        view = _shipment_view(live_ship)
        if latest and latest.state == "verified":
            expected = jload(latest.expected_json, {}) or derive_expected(latest.action, jload(latest.payload_json, {}))
            matched, why = check_expected(live_ship, latest.action, expected)
            if matched or latest.action == "opt_out":
                readback_status, readback_summary = "ok", f"TMS read-back matches: {why}"
            else:
                readback_status, readback_summary = "broken", f"TMS no longer matches what we verified: {why}"
        elif latest and latest.state == "failed":
            readback_status, readback_summary = "ok", "TMS shows no change from the rejected write"
        elif latest and latest.state in {"unknown", "sent", "pending"}:
            readback_status, readback_summary = "pending", "Not independently confirmed yet"
        elif case.state == "opted_out" and view.get("opted_out"):
            readback_status, readback_summary = "ok", "TMS confirms the opt-out"
        else:
            readback_summary = "Initial TMS read (no write yet)"
    elif case.state == "opted_out":
        readback_summary = "Local opt-out recorded; TMS opt-out not confirmed"

    lines = _step_lines(inbound, latest, proposal, live_ship)
    statuses = {
        "wrote": wrote_status,
        "understood": understood_status,
        "confirm": confirm_status,
        "write": write_status,
        "readback": readback_status,
    }
    steps = [
        {"key": key, "n": n, "title": title, "status": statuses[key], "lines": lines[key]}
        for n, (key, title) in enumerate(STEP_TITLES.items(), 1)
    ]

    # --- What broke and how to fix it --------------------------------------
    broken_step: str | None = None
    broken_reason: str | None = None
    hint: str | None = None
    if latest and latest.state == "verified" and readback_status == "broken":
        broken_step, broken_reason = "readback", readback_summary
        hint = "The TMS changed after we booked. Send the correct booking again."
    elif latest and latest.state == "failed":
        broken_step, broken_reason = "write", write_summary
        code = (latest.last_error or "").split(":", 1)[0].upper()
        if code == "OPTED_OUT":
            hint = "The customer said STOP. Nothing more can be sent."
        else:
            hint = "The TMS refused this change. Correct it and send again."
    elif latest and latest.state in {"unknown", "sent", "pending"}:
        broken_step, broken_reason = "write", write_summary
        hint = "No clear answer from the TMS yet. We check it again before sending anything."
    elif latest and confirm_status == "broken":
        broken_step, broken_reason = "confirm", confirm_summary
        hint = "Part of this receipt is missing. Read the chat before you act."
    elif latest and latest.state == "verified" and confirm_status == "ok" and readback_status == "ok":
        broken_step = None

    rto_blocked = rto_already_confirmed(db, case) and not (latest and latest.action == "rto" and latest.state != "verified")
    opted = is_opted_out(db, case)
    can_correct = bool(latest) and not opted and not (rto_blocked and not (latest and latest.action == "rto"))
    # After an RTO is confirmed, never offer a re-attempt: policy blocks it.
    allowed_correction_actions = [] if opted else (["address", "rto"] if rto_blocked and latest and latest.action == "rto" else ["reattempt", "address", "prepaid", "rto"])
    if rto_blocked:
        allowed_correction_actions = [a for a in allowed_correction_actions if a != "reattempt"]

    addr = jload(case.address_json, {})
    phone = case.customer_phone or ""
    data = {
        "case_id": case.id,
        "awb": case.awb,
        "brand": case.brand,
        "mode": case.mode,
        "state": case.state,
        "closed_reason": case.closed_reason,
        "needs_human": case.needs_human,
        "language": case.language,
        "generated_at": iso(utcnow()),
        "header": {
            "reason_code": case.reason_code,
            "courier_remark": case.courier_remark,
            "customer_name_masked": mask_name(case.customer_name or ""),
            "customer_phone_masked": mask_phone(phone) if phone else "",
            "pincode": case.pincode,
            "payment_mode": case.payment_mode,
            "cod_amount": case.cod_amount,
            "address": addr,
            "tms_status": case.tms_status,
        },
        "steps": steps,
        "needs_slot": bool(latest and latest.state == "verified" and latest.action in {"address", "prepaid"}),
        "broken_step": broken_step,
        "broken_reason": broken_reason,
        "hint": hint,
        "can_correct": can_correct,
        "correct_actions": allowed_correction_actions,
        "rto_blocked": rto_blocked,
        "outbox_count": len(outboxes),
        "writes": [_outbox_dict(o) for o in outboxes],
        "latest_outbox": _outbox_dict(latest) if latest else None,
        "messages": [
            {
                "role": m.role,
                "text": mask_phones_only(m.text),
                "at": iso(m.created_at),
                "language": m.language,
                "author": m.author,
            }
            for m in messages
        ],
        "audit_findings": [
            {"type": f.type, "severity": f.severity, "summary": f.summary, "id": f.id} for f in findings
        ],
        "max_date": policy_max_date(expected_today).isoformat(),
    }
    return data


def refresh_receipt(db: Session, case: Case) -> dict[str, Any]:
    data = build_receipt(db, case)
    row = db.execute(select(Receipt).where(Receipt.case_id == case.id)).scalar_one_or_none()
    if row is None:
        row = Receipt(case_id=case.id, data_json=jdump(data))
        db.add(row)
    else:
        row.data_json = jdump(data)
    return data


def refresh_from_tms(db: Session, case: Case, client=None, *, actor: str = "ops") -> tuple[dict[str, Any] | None, str | None]:
    """Read the shipment live from the TMS and refresh the fifth step."""
    from .tms import tms_for_case

    client = client or tms_for_case(case)
    res = client.get_shipment(case.awb)
    if not res.ok or not isinstance(res.data, dict):
        return None, res.error_text()
    snap = jload(case.tms_snapshot_json, {})
    snap["last_known"] = res.data
    snap["last_read_at"] = utcnow().isoformat() + "Z"
    case.tms_snapshot_json = jdump(snap)
    if res.data.get("status"):
        case.tms_status = str(res.data["status"])
    if res.data.get("payment_mode"):
        case.payment_mode = str(res.data["payment_mode"])
    if res.data.get("opted_out"):
        case.opt_out_flag = True
    append_event(
        db, case.id, "tms_read_refresh", "Read shipment live from TMS",
        awb=case.awb, tenant_id=case.tenant_id, actor=actor, status=res.data.get("status"),
    )
    data = refresh_receipt(db, case)
    return data, None
