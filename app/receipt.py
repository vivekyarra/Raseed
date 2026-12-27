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

STEP_KEYS = ["wrote", "understood", "confirm", "write", "readback"]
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


def _timeline_tail(ship: dict[str, Any], base_len: int = 0, limit: int = 8) -> list[dict[str, Any]]:
    timeline = ship.get("timeline") or []
    tail = timeline[base_len:] if base_len and len(timeline) >= base_len else timeline[-limit:]
    return tail[-limit:]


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
    draft = jload(case.draft_json, {})
    snap = jload(case.tms_snapshot_json, {})
    last_known = snap.get("last_known") or {}
    timeline_base = int(snap.get("timeline_base_len") or 0)
    expected_today = ist_today()
    findings = list(
        db.execute(
            select(AuditFinding).where(AuditFinding.case_id == case.id, AuditFinding.status == "open").order_by(AuditFinding.created_at.desc())
        ).scalars()
    )

    # --- Step 1: customer's words -----------------------------------------
    wrote_items = [
        {
            "at": iso(m.created_at),
            "language": m.language,
            "text": mask_phones_only(m.text),
            "channel": m.channel,
        }
        for m in inbound
    ]
    if inbound:
        wrote_status, wrote_summary = "ok", f"{len(inbound)} customer message{'s' if len(inbound) != 1 else ''} received"
        if inbound:
            wrote_summary += f"; latest: “{mask_phones_only(inbound[-1].text)[:140]}”"
    else:
        wrote_status, wrote_summary = "pending", "No customer reply yet"

    # --- Step 2: what we understood ---------------------------------------
    understood_items: list[dict[str, Any]] = []
    if latest:
        und = jload(latest.understood_json, {})
        if latest.action == "reattempt":
            understood_items = [
                {"label": "Intent", "value": "Schedule a re-attempt"},
                {"label": "Requested day", "value": f"{und.get('date') or jload(latest.payload_json, {}).get('date')} ({und.get('day_word') or ''})".strip()},
                {"label": "Time window", "value": str(und.get("slot") or jload(latest.payload_json, {}).get("slot"))},
                {"label": "Language", "value": str(und.get("language") or case.language)},
                {"label": "Read by", "value": str(und.get("source") or "rule")},
            ]
            understood_summary = f"Re-attempt on {und.get('date') or jload(latest.payload_json, {}).get('date')} in the {und.get('slot') or jload(latest.payload_json, {}).get('slot')}"
        elif latest.action == "address":
            p = jload(latest.payload_json, {})
            understood_items = [
                {"label": "Intent", "value": "Update delivery address"},
                {"label": "House / street", "value": str(p.get("line1") or "")},
                {"label": "Landmark", "value": str(p.get("landmark") or "")},
                {"label": "City", "value": str(p.get("city") or "")},
                {"label": "Pincode", "value": str(p.get("pincode") or "")},
                {"label": "Language", "value": str(und.get("language") or case.language)},
            ]
            understood_summary = f"Update address to {p.get('line1')} (landmark {p.get('landmark') or '—'}), pincode {p.get('pincode')}"
        elif latest.action == "prepaid":
            understood_items = [
                {"label": "Intent", "value": "Switch COD to prepaid and send payment link"},
                {"label": "Language", "value": str(und.get("language") or case.language)},
            ]
            understood_summary = "Switch to prepaid and send a payment link"
        elif latest.action == "rto":
            understood_items = [
                {"label": "Intent", "value": "Return the parcel to the brand (RTO)"},
                {"label": "Language", "value": str(und.get("language") or case.language)},
            ]
            understood_summary = "Return the parcel to the brand"
        elif latest.action == "opt_out":
            understood_items = [
                {"label": "Intent", "value": "STOP — opt out of all messages"},
                {"label": "Language", "value": str(und.get("language") or case.language)},
            ]
            understood_summary = "Customer asked us to stop messaging"
        understood_status = "ok"
    elif proposal:
        action = proposal.get("action")
        understood_summary = f"Proposed {action}: waiting for the customer's YES"
        understood_items = [{"label": "Intent", "value": str(action)}, {"label": "Awaiting", "value": "Customer confirmation"}]
        if action == "reattempt":
            understood_items += [
                {"label": "Date", "value": str(proposal.get("date"))},
                {"label": "Slot", "value": str(proposal.get("slot"))},
            ]
        elif action == "address":
            understood_items += [
                {"label": "House / street", "value": str(proposal.get("line1") or "")},
                {"label": "Landmark", "value": str(proposal.get("landmark") or "")},
                {"label": "Pincode", "value": str(proposal.get("pincode") or "")},
            ]
        understood_status = "pending"
    elif draft:
        understood_summary = "Collecting details (house, landmark, pincode or time slot)"
        understood_items = [{"label": k, "value": str(v)} for k, v in draft.items() if v]
        understood_status = "pending"
    else:
        understood_summary = "Nothing understood yet"
        understood_status = "pending"

    # --- Step 3: read-back and yes ----------------------------------------
    confirm_items: list[dict[str, Any]] = []
    if latest:
        confirm_items = [
            {"label": "What we read back", "value": latest.readback_text or "—"},
            {"label": "Customer's YES", "value": latest.customer_yes_text or "—"},
            {"label": "Read by", "value": str(jload(latest.understood_json, {}).get("source") or "rule")},
        ]
        if latest.readback_text and latest.customer_yes_text:
            confirm_status, confirm_summary = "ok", "Read back in full, then the customer said yes"
        else:
            confirm_status, confirm_summary = "broken", "The receipt is missing the read-back or the customer's yes"
    elif proposal and proposal.get("readback"):
        confirm_items = [
            {"label": "What we read back", "value": str(proposal.get("readback"))},
            {"label": "Customer's YES", "value": "Waiting"},
        ]
        confirm_status, confirm_summary = "pending", "Read back; waiting for the customer's YES"
    elif proposal:
        confirm_status, confirm_summary = "pending", "Waiting for customer confirmation"
    else:
        confirm_status, confirm_summary = "pending", "Nothing read back yet"

    # --- Step 4: the write ------------------------------------------------
    write_items: list[dict[str, Any]] = []
    if latest:
        write_items = [
            {"label": "Action", "value": latest.summary},
            {"label": "Decision", "value": f"#{latest.decision_no}"},
            {"label": "Idempotency key", "value": latest.idempotency_key},
            {"label": "State", "value": latest.state},
            {"label": "Attempts", "value": str(latest.attempts)},
            {"label": "Last HTTP status", "value": str(latest.last_http_status) if latest.last_http_status else "—"},
            {"label": "Sent at", "value": iso(latest.sent_at) or "Not sent yet"},
            {"label": "Verified at", "value": iso(latest.verified_at) or "—"},
        ]
        if latest.last_error:
            write_items.append({"label": "Last error", "value": latest.last_error})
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
    readback_items: list[dict[str, Any]] = []
    live_ship: dict[str, Any] = {}
    if latest and latest.state == "verified" and jload(latest.snapshot_after_json, {}):
        live_ship = jload(latest.snapshot_after_json, {})
        source_label = "independent read-back right after the write"
    elif last_known:
        live_ship = last_known
        source_label = "last TMS read"
    else:
        source_label = "no TMS read yet"

    readback_status = "pending"
    readback_summary = "No change has been confirmed with the TMS yet"
    if live_ship:
        view = _shipment_view(live_ship)
        readback_items = [
            {"label": "Shipment status", "value": str(view.get("status") or "—")},
            {"label": "Next attempt", "value": (f"{view['next_attempt'].get('date')} {view['next_attempt'].get('slot')}" if isinstance(view.get("next_attempt"), dict) else "—")},
            {"label": "Payment", "value": f"{view.get('payment_mode') or '—'}" + (f" · link: {view.get('payment_link')}" if view.get("payment_link") else "")},
            {"label": "Address", "value": (", ".join(str(x) for x in [view["address"].get("line1"), view["address"].get("landmark"), view["address"].get("city"), view["address"].get("pincode")] if x) if isinstance(view.get("address"), dict) else "—")},
            {"label": "Opted out", "value": str(bool(view.get("opted_out")))},
            {"label": "Source", "value": source_label},
        ]
        tail = _timeline_tail(live_ship, timeline_base)
        timeline_lines = [f"{ev.get('event')}: {ev.get('detail')}" for ev in tail]
        if latest and latest.state == "verified":
            expected = jload(latest.expected_json, {}) or derive_expected(latest.action, jload(latest.payload_json, {}))
            matched, why = check_expected(live_ship, latest.action, expected)
            if latest.action == "opt_out" and latest.state == "verified":
                matched=True
            if matched:
                readback_status, readback_summary = "ok", f"TMS read-back matches: {why}"
            else:
                readback_status, readback_summary = "broken", f"TMS no longer matches what we verified: {why}"
                readback_items.append({"label": "Mismatch", "value": why})
        elif latest and latest.state == "failed":
            readback_status, readback_summary = "ok", "TMS shows no change from the rejected write"
        elif latest and latest.state in {"unknown", "sent", "pending"}:
            readback_status, readback_summary = "pending", "Not independently confirmed yet"
        elif case.state == "opted_out" and view.get("opted_out"):
            readback_status, readback_summary = "ok", "TMS confirms the opt-out"
        else:
            readback_summary = "Initial TMS read (no write yet)"
        if timeline_lines:
            readback_items.append({"label": "Timeline (after our first read)", "value": " | ".join(timeline_lines[-5:])})
    elif case.state == "opted_out":
        readback_items = [{"label": "Shipment status", "value": "Local opt-out recorded; TMS opt-out not confirmed"}]
        readback_summary = "Local opt-out recorded; TMS opt-out not confirmed"

    steps = [
        {
            "key": "wrote", "n": 1, "title": STEP_TITLES["wrote"], "status": wrote_status, "summary": wrote_summary,
            "items": wrote_items, "kind": "messages",
        },
        {
            "key": "understood", "n": 2, "title": STEP_TITLES["understood"], "status": understood_status, "summary": understood_summary,
            "items": understood_items, "kind": "fields",
        },
        {
            "key": "confirm", "n": 3, "title": STEP_TITLES["confirm"], "status": confirm_status, "summary": confirm_summary,
            "items": confirm_items, "kind": "fields",
        },
        {
            "key": "write", "n": 4, "title": STEP_TITLES["write"], "status": write_status, "summary": write_summary,
            "items": write_items, "kind": "fields",
        },
        {
            "key": "readback", "n": 5, "title": STEP_TITLES["readback"], "status": readback_status, "summary": readback_summary,
            "items": readback_items, "kind": "fields",
        },
    ]

    lines = _step_lines(inbound, latest, proposal, live_ship)
    for step in steps:
        step["lines"] = lines[step["key"]]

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


def get_receipt(db: Session, case: Case) -> dict[str, Any]:
    row = db.execute(select(Receipt).where(Receipt.case_id == case.id)).scalar_one_or_none()
    if row is not None:
        data = jload(row.data_json, {})
        if data and data.get("awb") == case.awb:
            return data
    return refresh_receipt(db, case)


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
