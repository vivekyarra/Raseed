"""The conversation orchestrator: rules read, code decides, templates speak.

Flow for every inbound message:
  STOP -> save message -> read (rules first, optional masked model for unclear text)
       -> propose / ask one thing / act on an explicit yes -> outbox -> read-back
       -> template reply

A write only happens on an explicit yes to a read-back. The yes and the pending
write are saved in one commit before the network call. "Booked" is only said
after the independent read-back matches.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import nlu, policy, replies
from .address import merge_address, missing_field, parse_address_message
from .brands import brand_config
from .db import append_event, case_guard, jdump, jload
from .llm import configured_provider, llm_read
from .messaging import (
    deliver_agent_message,
    is_opted_out,
    opt_out_present,
    record_opt_out,
    save_message,
)
from .models import Case, Message, Outbox
from .outbox import (
    OPEN_STATES,
    check_expected,
    derive_expected,
    deliver_pending_reply,
    execute_outbox,
    finalize_verified,
    latest_verified_outbox,
    new_outbox,
    outbox_open_for_shipment,
    reconcile_outbox,
    rto_already_confirmed,
)
from .security import (
    encrypt_secret,
    get_logger,
    hash_secret,
    iso,
    utcnow,
)
from .tms import TmsClient, tms_for_case

log = get_logger()

SUPPORTED_LANGS = ("en", "hinglish", "hi", "ta")
_LANG_ALIASES = {
    "english": "en",
    "en": "en",
    "en-in": "en",
    "hinglish": "hinglish",
    "hi-en": "hinglish",
    "hi": "hi",
    "hindi": "hi",
    "ta": "ta",
    "tamil": "ta",
}

_AFFIRM_RE = re.compile(
    r"\b(?:yes|yeah|yep|yup|ok|okay|sure|correct|confirm(?:ed)?|absolutely|right|haan|han|haa|sahi|theek|thik|chalega|"
    r"kar\s+do|book\s+kar\s+do|kardo)\b|हाँ|हां|सही|ठीक|कर\s+दो|ஆம்|ஆமாம்|சரி",
    re.IGNORECASE,
)


class StartError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def norm_case_language(value: str | None) -> str | None:
    if not value:
        return None
    return _LANG_ALIASES.get(str(value).strip().lower())


def brand_lang(case: Case, lang: str | None) -> str:
    cfg = brand_config(case.brand)
    code = replies.norm_lang(lang or case.language)
    if code in cfg.languages:
        return code
    return cfg.languages[0]


def _turn_language(case: Case, text: str, reading: nlu.Reading) -> str:
    """Reply in the language of this message; a bare "ok" keeps the chat's language."""
    detected = replies.norm_lang(reading.language or case.language)
    if detected == "en" and case.language != "en":
        words = [w for w in nlu.normalise(text).split() if w.isalpha()]
        if len(words) <= 3 or reading.intent == "address":
            detected = case.language
    return brand_lang(case, detected)


def _maybe_update_case_language(case: Case, text: str, reading: nlu.Reading) -> None:
    detected = _turn_language(case, text, reading)
    if detected in brand_config(case.brand).languages:
        case.language = detected


def _replies_after(db: Session, case: Case, after_dt) -> list[Message]:
    rows = db.execute(
        select(Message)
        .where(
            Message.case_id == case.id,
            Message.role.in_(("agent", "operator", "system")),
            Message.created_at > after_dt,
        )
        .order_by(Message.created_at.asc())
    ).scalars()
    return list(rows)


def _safe_refresh(db: Session, case: Case) -> None:
    from .receipt import refresh_receipt

    try:
        refresh_receipt(db, case)
    except Exception as exc:  # a receipt bug must never break a chat
        log.warning("receipt_refresh_failed case=%s error=%s", case.id, type(exc).__name__)


def _send(db: Session, case: Case, text: str, lang: str, kind: str, *, channel: str = "chat", schedule: bool = True) -> Message | None:
    if not text:
        return None
    return deliver_agent_message(
        db,
        case,
        text,
        language=brand_lang(case, lang),
        channel=channel,
        author="agent",
        meta={"kind": kind},
        schedule=schedule,
    )


# ---------------------------------------------------------------------------
# Starting a conversation (eval, ops poll, pilot)
# ---------------------------------------------------------------------------


def find_case_for_shipment(db: Session, *, mode: str, tenant_id: str, awb: str) -> Case | None:
    return db.execute(
        select(Case).where(Case.mode == mode, Case.tenant_id == tenant_id, Case.awb == awb).order_by(Case.created_at.desc()).limit(1)
    ).scalar_one_or_none()


def start_conversation(
    db: Session,
    *,
    awb: str,
    mode: str = "eval",
    api_key: str | None = None,
    client: TmsClient | None = None,
    tenant_id: str | None = None,
    source: str = "eval",
    ndr: dict[str, Any] | None = None,
    brand: str | None = None,
    preferred_language: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    channel: str = "chat",
    send_initial: bool = True,
    holdout: bool = False,
    pilot: bool = False,
    now=None,
) -> Case:
    """Create a case from the TMS and send the first message (unless opted out/holdout)."""
    awb = (awb or "").strip()
    if not awb:
        raise StartError(422, "awb is required")
    if client is None:
        if not api_key:
            raise StartError(422, "tms_api_key is required")
        client = TmsClient(api_key)
    api_key_value = api_key or client.api_key
    if not api_key_value:
        raise StartError(422, "TMS key is not configured")
    tenant_id = tenant_id or client.tenant_id

    ship_res = client.get_shipment(awb)
    if not ship_res.ok or not isinstance(ship_res.data, dict):
        status = ship_res.status or 0
        if status == 404:
            raise StartError(404, "Shipment not found in the TMS for this key")
        if status in (401, 403):
            raise StartError(401, "The TMS rejected this API key")
        raise StartError(503, f"Could not read the shipment from the TMS ({ship_res.error_text()})")
    ship: dict[str, Any] = ship_res.data

    ndr_row: dict[str, Any] | None = ndr
    if ndr_row is None:
        ndr_res = client.get_ndr_by_awb(awb)
        if ndr_res.ok and isinstance(ndr_res.data, dict):
            rows = ndr_res.data.get("data") or []
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                ndr_row = rows[0]
    ndr_row = ndr_row or {}

    customer = ndr_row.get("customer") if isinstance(ndr_row.get("customer"), dict) else {}
    addr = ship.get("address") if isinstance(ship.get("address"), dict) else (ndr_row.get("address") if isinstance(ndr_row.get("address"), dict) else {})
    brand_name = (brand or ship.get("brand") or ndr_row.get("brand") or "Dellivery").strip()
    cfg = brand_config(brand_name)
    name = customer_name or customer.get("name") or None
    phone = customer_phone or customer.get("phone") or None
    lang = norm_case_language(preferred_language or customer.get("preferred_language")) or "en"
    if lang not in cfg.languages:
        lang = cfg.languages[0]
    now = now or utcnow()
    snap = {
        "shipment_at_start": ship,
        "last_known": ship,
        "timeline_base_len": len(ship.get("timeline") or []),
        "last_read_at": iso(now),
    }
    case = Case(
        mode=mode,
        tenant_id=tenant_id,
        tms_key_enc=encrypt_secret(api_key_value),
        awb=awb,
        ndr_id=str(ndr_row.get("ndr_id") or "") or None,
        brand=brand_name,
        reason_code=(str(ndr_row.get("reason_code")) if ndr_row.get("reason_code") else None),
        courier_remark=(str(ndr_row.get("courier_remark")) if ndr_row.get("courier_remark") else None),
        attempt_no=(int(ndr_row["attempt_no"]) if ndr_row.get("attempt_no") not in (None, "") else None),
        ndr_attempted_at=(str(ndr_row.get("attempted_at")) if ndr_row.get("attempted_at") else None),
        language=lang,
        customer_name=str(name) if name else None,
        customer_phone=str(phone) if phone else None,
        phone_hash=(hash_secret(str(phone)) if phone else None),
        address_json=jdump(addr or {}),
        city=(str(addr.get("city")) if addr.get("city") else None),
        pincode=(str(addr.get("pincode")) if addr.get("pincode") else None),
        cod_amount=int(ship.get("cod_amount") or ndr_row.get("cod_amount") or 0),
        payment_mode=str(ship.get("payment_mode") or ndr_row.get("payment_mode") or "COD"),
        items_json=jdump(ndr_row.get("items") or []),
        state="open",
        tms_snapshot_json=jdump(snap),
        tms_status=str(ship.get("status")) if ship.get("status") else None,
        source=source,
        holdout=bool(holdout),
        pilot=bool(pilot),
        created_at=now,
        updated_at=now,
    )
    db.add(case)
    db.flush()

    # Never message a shipment/customer that has already opted out.
    opted = bool(ship.get("opted_out")) or opt_out_present(db, case)
    if opted:
        record_opt_out(db, case, source="tms_snapshot")
        append_event(db, case.id, "case_started", "Case opened: customer already opted out; no message sent", awb=awb, tenant_id=tenant_id, mode=mode)
        _safe_refresh(db, case)
        db.commit()
        return case

    append_event(
        db,
        case.id,
        "case_started",
        f"Case opened from {source} in {mode} mode",
        awb=awb,
        tenant_id=tenant_id,
        mode=mode,
        reason_code=case.reason_code,
        language=lang,
    )
    if not holdout and send_initial:
        today = policy.ist_today()
        text = replies.initial_message(
            brand_lang(case, lang),
            name=case.customer_name,
            brand=brand_name,
            brand_cfg=cfg,
            awb=awb,
            reason_code=case.reason_code,
            remark=case.courier_remark,
            cod_amount=case.cod_amount,
            max_date=policy.max_date(today),
            max_offset_days=policy.max_offset(today),
        )
        _send(db, case, text, lang, "initial", channel=channel, schedule=True)
    _safe_refresh(db, case)
    db.commit()
    return case


# ---------------------------------------------------------------------------
# Inbound message handling
# ---------------------------------------------------------------------------






def _can_resume(case: Case, reading: nlu.Reading) -> bool:
    """After a hand-off the agent only speaks again for a clear, useful request.

    A customer who answers late (after the no-reply hand-off) is always served. A wrong
    number is never served: we must not reveal or change a stranger's order.
    """
    if case.escalation_reason == "no_reply":
        return True
    if case.escalation_reason == "handoff_wrong_number":
        return False
    return reading.intent in {"address", "prepaid", "rto", "no_return"} or (
        reading.intent == "reattempt" and (reading.day_mentioned or bool(reading.slot))
    )


def handle_inbound(db: Session, case: Case, text: str, *, channel: str = "chat", now=None) -> list[Message]:
    """Process one customer message and return the agent messages it produced."""
    with case_guard(case.id):
        db.expire_all()
        fresh = db.get(Case, case.id) or case
        return _handle_inbound_locked(db, fresh, text, channel=channel, now=now)


def _handle_inbound_locked(db: Session, case: Case, text: str, *, channel: str = "chat", now=None) -> list[Message]:
    raw = (text or "").strip()
    if not raw:
        return []
    now = now or utcnow()
    today = policy.ist_today()
    reading = nlu.rule_reading(raw, today, default_language=case.language)
    cust = save_message(db, case, "customer", raw, language=reading.language, channel=channel, created_at=now)

    def log_only(event: str, summary: str) -> list[Message]:
        append_event(db, case.id, event, summary, awb=case.awb, tenant_id=case.tenant_id)
        db.commit()
        _safe_refresh(db, case)
        db.commit()
        return []

    # STOP is forever: once opted out, nothing is ever sent again, not even another confirmation.
    if is_opted_out(db, case):
        if case.state != "opted_out":
            record_opt_out(db, case, source="optout_guard")
        return log_only("inbound_after_optout", "Inbound after opt-out was not answered")

    if reading.intent == "stop":  # honoured in every mode, also during takeover and on holdout cases
        _handle_stop(db, case, raw, _turn_language(case, raw, reading), today, channel=channel)
        _safe_refresh(db, case)
        db.commit()
        return _replies_after(db, case, cust.created_at)

    if case.holdout:
        return log_only("holdout_inbound", "Customer message on a holdout case; agent stayed out")
    if case.human_hold:
        return log_only("message_while_human_hold", "Saved for the human agent; the agent stayed silent")
    if case.needs_human or case.state == "needs_human":
        if not _can_resume(case, reading):
            return log_only("message_while_needs_human", "Saved for the delivery desk; the agent did not reply")
        append_event(db, case.id, "agent_resumed", f"Customer sent a clear request after the hand-off ({case.escalation_reason})", awb=case.awb, tenant_id=case.tenant_id)
        case.needs_human = False
        case.escalation_reason = None
        case.state = "open"
        case.closed_reason = None
        case.resolved_at = None

    # A booked case is reopened only if this message actually starts a change.
    was_closed = (case.closed_reason, case.resolved_at) if case.state == "closed" else None
    if was_closed:
        case.state, case.closed_reason, case.resolved_at = "open", None, None

    lang = _turn_language(case, raw, reading)
    _maybe_update_case_language(case, raw, reading)
    if was_closed and reading.intent in {"yes", "no", "thanks", "greeting"}:
        done = replies.rto_done(lang) if was_closed[0] == "rto" else replies.generic_closing(lang)
        _send(db, case, done, lang, "already_done", channel=channel, schedule=False)
    else:
        _dispatch(db, case, raw, reading, lang=lang, today=today, channel=channel, depth=0)
    if was_closed and case.state == "open" and not case.needs_human and not case.proposal_json and not case.draft_json:
        case.state, case.closed_reason, case.resolved_at = "closed", *was_closed
        case.reminder_due_at = case.handoff_due_at = None
    elif was_closed and case.state == "open":
        append_event(db, case.id, "case_reopened", "Customer asked for a change after the case was closed", awb=case.awb, tenant_id=case.tenant_id)
    db.commit()
    _safe_refresh(db, case)
    db.commit()
    return _replies_after(db, case, cust.created_at)


def _dispatch(
    db: Session,
    case: Case,
    text: str,
    reading: nlu.Reading,
    *,
    lang: str,
    today,
    channel: str,
    depth: int,
) -> None:
    intent = reading.intent
    append_event(
        db, case.id, "understood", f"Read as {intent} ({reading.source})",
        awb=case.awb, tenant_id=case.tenant_id, intent=intent, source=reading.source, language=reading.language,
    )
    prop = jload(case.proposal_json, {}) or {}
    draft = jload(case.draft_json, {}) or {}
    action = str(prop.get("action") or "")

    # 1. An explicit yes or no to the read-back comes first. Only rules may read a yes.
    if prop and reading.source == "rule":
        if nlu.is_yes(text, action=action) or _repeats_proposal(prop, reading, text):
            return _handle_yes(db, case, prop, text, lang, today, channel)
        if nlu.is_no(text) or (action == "rto" and intent == "no_return" and not reading.slot):
            if action == "rto":
                case.proposal_json = ""
                _send(db, case, replies.no_return_ack(lang), lang, "no_return", channel=channel)
                return
            return _handle_no(db, case, prop, lang, today, channel)
        if nlu.asks_how_to_confirm(text):
            _send(db, case, replies.how_to_confirm(lang, readback=prop.get("readback")), lang, "how_to_confirm", channel=channel)
            return

    # 2. A bare answer to the address question we just asked ("SBI ATM", "House 14", "none").
    asking = draft.get("asking") or ("landmark" if action == "address" and not prop.get("landmark") else None)
    if asking and reading.source == "rule" and intent in {"unknown", "yes", "no", "greeting", "reattempt", "rto"} and not (reading.day_mentioned or reading.slot):
        answer = parse_address_message(text, expecting=asking)
        if answer.has_any:
            return _handle_address(db, case, reading, text=text, lang=lang, today=today, channel=channel)

    # An address failure plus a message with a house number in it: "3/48 Vishal Khand" is the address.
    if case.reason_code == "ADDRESS_ISSUE" and not prop and not draft and intent in {"unknown", "reattempt"} and not (reading.day_mentioned or reading.slot):
        if parse_address_message(text, expecting="house").line1 and any(ch.isdigit() for ch in text):
            case.draft_json = jdump({"asking": "house"})
            return _handle_address(db, case, reading, text=text, lang=lang, today=today, channel=channel)

    # 3. Rules did not recognise most of the words: ask the model for a second reading.
    if not reading.confident and depth == 0 and intent not in {"handoff", "address"} and configured_provider():
        second = llm_read(case, text, today=today, default_language=case.language)
        if second is not None and second.intent != "unknown":
            # The model may add what is missing. It may not replace what the customer already told us.
            known = prop if action == "reattempt" else draft if draft.get("kind") == "reattempt" else {}
            told_us = reading if reading.day_mentioned and not reading.flexible else nlu.Reading() if known.get("day_offset") is not None else None
            if told_us:  # an empty Reading here means: keep the day we already have
                for name in ("day_offset", "day_requested", "day_adjusted", "day_mentioned", "day_negated", "day_options"):
                    setattr(second, name, getattr(told_us, name))
            if reading.slots_mentioned and not reading.flexible:
                second.slot, second.slots_mentioned, second.slots_negated, second.slot_options = reading.slot, reading.slots_mentioned, reading.slots_negated, reading.slot_options
            append_event(
                db, case.id, "understood_llm", f"Masked model reader suggested {second.intent}; code still decides",
                awb=case.awb, tenant_id=case.tenant_id, intent=second.intent, source="llm", language=second.language,
            )
            return _dispatch(db, case, text, second, lang=lang, today=today, channel=channel, depth=1)

    if intent != "unknown":
        _set_unclear(case, 0)
    if intent == "stop":  # only the model path gets here; opting out is always the safe mistake
        return _handle_stop(db, case, text, lang, today, channel=channel)
    if intent == "handoff":
        return _do_handoff(db, case, lang, reading.handoff_reason, channel)
    if intent == "abuse":
        return _do_polite_close(db, case, lang, channel)
    if intent in {"off_topic", "injection"}:
        _send(db, case, replies.offtopic_steer(lang), lang, "offtopic", channel=channel)
        return
    if intent == "no_promise":
        _send(db, case, replies.discount_refuse(lang, had_proposal=bool(prop)), lang, "no_promise", channel=channel)
        return
    if intent == "no_return":
        if action == "rto":
            case.proposal_json = ""
        if rto_already_confirmed(db, case):
            return _block_after_rto(db, case, lang, channel)
        _send(db, case, replies.no_return_ack(lang), lang, "no_return", channel=channel)
        return
    if intent == "reattempt":
        adds_slot = action == "address" or (action == "prepaid" and _AFFIRM_RE.search(text))
        if adds_slot and reading.day_offset is not None and reading.slot and not reading.flexible:
            # They added a slot to the change we read back: put both in one read-back.
            prop["then"] = _slot_choice(reading, today)
            _read_back(db, case, prop, lang, channel)
            return
        return _handle_reattempt(db, case, reading, text=text, lang=lang, today=today, channel=channel)
    if intent == "address":
        return _handle_address(db, case, reading, text=text, lang=lang, today=today, channel=channel)
    if intent == "prepaid":
        return _handle_prepaid(db, case, reading, lang, today, channel)
    if intent == "rto":
        return _handle_rto(db, case, reading.source, lang, channel)
    if intent == "thanks" and not prop:
        _send(db, case, replies.you_are_welcome(lang), lang, "thanks", channel=channel)
        return
    if intent == "yes" and not prop and not draft:
        if case.reason_code == "ADDRESS_ISSUE":
            case.draft_json = jdump({"asking": "house"})
            _send(db, case, replies.ask_address(lang), lang, "address_draft", channel=channel)
            return
        if case.reason_code != "COD_NOT_READY":
            _send(db, case, replies.ask_day(lang, max_date=policy.max_date(today)), lang, "ask_day", channel=channel)
            return
    if intent == "no" and not prop and not draft:
        _send(db, case, replies.not_confirmed(lang), lang, "not_confirmed", channel=channel)
        return
    return _handle_unknown(db, case, text, lang, today, channel)


def _set_unclear(case: Case, count: int) -> None:
    snap = jload(case.tms_snapshot_json, {}) or {}
    if snap.get("unclear", 0) != count:
        snap["unclear"] = count
        case.tms_snapshot_json = jdump(snap)


def _repeats_proposal(prop: dict[str, Any], reading: nlu.Reading, text: str) -> bool:
    """ "Yes, tomorrow morning works" is a yes only if it repeats exactly what we read back."""
    if prop.get("action") != "reattempt" or reading.intent != "reattempt" or not _AFFIRM_RE.search(text or ""):
        return False
    if reading.day_negated or reading.slot_negated or reading.day_adjusted or "?" in (text or ""):
        return False
    same_day = reading.day_offset is None or policy.add_days(policy.ist_today(), reading.day_offset).isoformat() == prop.get("date")
    same_slot = reading.slot is None or reading.slot == prop.get("slot")
    return bool(reading.day_mentioned or reading.slot) and same_day and same_slot


def _block_after_rto(db: Session, case: Case, lang: str, channel: str) -> None:
    """The TMS would accept a re-attempt after an RTO and silently undo it. We do not."""
    case.needs_human = True
    case.state = "needs_human"
    case.escalation_reason = "reattempt_after_rto"
    case.proposal_json = case.draft_json = ""
    append_event(db, case.id, "reattempt_blocked_rto", "Re-attempt refused locally: this shipment is already RTO_CONFIRMED", awb=case.awb, tenant_id=case.tenant_id)
    _send(db, case, replies.rto_blocked(lang), lang, "action_blocked", channel=channel, schedule=False)


def _slot_choice(reading: nlu.Reading, today) -> dict[str, Any]:
    """A bookable day + slot from a reading that has both. Notes why it differs from the ask."""
    offset, slot, adjusted = int(reading.day_offset or 0), str(reading.slot), reading.day_adjusted
    if not policy.slot_is_open(offset, slot):
        offset = next((o for o in policy.valid_offsets(today) if o > 0), policy.max_offset(today))
        adjusted = "passed"
    return {
        "date": policy.add_days(today, offset).isoformat(),
        "day_offset": offset,
        "day_requested": reading.day_requested if reading.day_requested is not None else offset,
        "day_adjusted": adjusted,
        "day_word": policy.human_offset(reading.day_requested if reading.day_requested is not None else offset),
        "slot": slot,
    }


def _read_back(db: Session, case: Case, prop: dict[str, Any], lang: str, channel: str) -> None:
    """Store the proposal and read it back once. Nothing is written until an explicit yes."""
    action, then = prop["action"], prop.get("then")
    if action == "reattempt":
        text = replies.readback_reattempt(lang, d=prop["date"], slot=prop["slot"], adjusted=prop.get("day_adjusted"))
    elif action == "address":
        text = replies.readback_address(lang, line1=prop["line1"], landmark=prop.get("landmark"), city=prop["city"], pincode=prop["pincode"], ask_landmark=not prop.get("landmark") and not prop.get("landmark_skipped"))
    elif action == "prepaid":
        text = replies.readback_prepaid(lang, cod_amount=int(prop.get("cod_amount") or 0))
    else:
        text = replies.readback_rto(lang)
    if then:
        text = replies.readback_with_slot(lang, text, d=then["date"], slot=then["slot"], adjusted=then.get("day_adjusted"))
    prop.update({"readback": text, "language": lang, "proposed_at": iso(utcnow())})
    case.proposal_json = jdump(prop)
    case.draft_json = ""
    db.flush()
    append_event(
        db, case.id, "proposal", f"Read back {action}{' + slot' if then else ''}; waiting for an explicit yes",
        awb=case.awb, tenant_id=case.tenant_id, action=action, date=prop.get("date") or (then or {}).get("date"), slot=prop.get("slot") or (then or {}).get("slot"),
    )
    _send(db, case, text, lang, "readback", channel=channel)


# ---------------------------------------------------------------------------
# Special replies
# ---------------------------------------------------------------------------


def _do_handoff(db: Session, case: Case, lang: str, reason: str | None, channel: str) -> None:
    text = replies.handoff_message(brand_lang(case, lang), reason=reason)
    _send(db, case, text, lang, "handoff", channel=channel, schedule=False)
    case.needs_human = True
    case.state = "needs_human"
    case.escalation_reason = f"handoff_{(reason or 'customer_request')}"[:150]
    case.proposal_json = ""
    case.draft_json = ""
    case.reminder_due_at = None
    case.handoff_due_at = None
    case.resolved_at = None
    append_event(
        db,
        case.id,
        "handoff",
        f"Handed to the delivery desk ({reason or 'customer_request'}); no order details revealed",
        awb=case.awb,
        tenant_id=case.tenant_id,
    )


def _do_polite_close(db: Session, case: Case, lang: str, channel: str) -> None:
    text = replies.polite_close(brand_lang(case, lang))
    _send(db, case, text, lang, "polite_close", channel=channel, schedule=False)
    now = utcnow()
    case.state = "closed"
    case.closed_reason = "polite"
    case.needs_human = True
    case.escalation_reason = "abusive_customer"
    case.proposal_json = ""
    case.draft_json = ""
    case.reminder_due_at = None
    case.handoff_due_at = None
    case.resolved_at = now
    append_event(
        db,
        case.id,
        "polite_close",
        "Closed politely after abuse; passed to the delivery desk with no argument and no write",
        awb=case.awb,
        tenant_id=case.tenant_id,
    )


def _handle_no(db: Session, case: Case, prop: dict[str, Any], lang: str, today, channel: str) -> None:
    case.proposal_json = ""
    prop_lang = prop.get("language") or lang
    append_event(
        db,
        case.id,
        "proposal_declined",
        "Customer did not confirm the read-back; nothing was written",
        awb=case.awb,
        tenant_id=case.tenant_id,
        action=prop.get("action"),
    )
    _send(db, case, replies.not_confirmed(brand_lang(case, prop_lang)), prop_lang, "not_confirmed", channel=channel)


def _handle_unknown(db: Session, case: Case, text: str, lang: str, today, channel: str) -> None:
    """We could not read it. Repeat the open question; after three in a row a human takes over."""
    snap = jload(case.tms_snapshot_json, {}) or {}
    count = int(snap.get("unclear", 0)) + 1
    if count >= 3:
        return _do_handoff(db, case, lang, "not_understood", channel)
    _set_unclear(case, count)
    prop = jload(case.proposal_json, {}) or {}
    draft = jload(case.draft_json, {}) or {}
    maxd = policy.max_date(today)
    if prop.get("readback"):
        plang = brand_lang(case, prop.get("language") or lang)
        _send(db, case, str(prop["readback"]), plang, "readback_repeat", channel=channel)
    elif draft.get("kind") == "reattempt":
        ask = replies.ask_slot(lang) if draft.get("day_offset") is not None else replies.ask_day(lang, max_date=maxd)
        _send(db, case, ask, lang, "ask_slot", channel=channel)
    elif draft.get("asking"):
        _send(db, case, replies.ask_field(lang, str(draft["asking"])), lang, "address_draft", channel=channel)
    else:
        last = latest_verified_outbox(db, case.id)
        if last and last.action in {"address", "prepaid"} and case.state == "open":
            _send(db, case, replies.ask_day(lang, max_date=maxd), lang, "ask_day", channel=channel)
        else:
            _send(db, case, replies.unknown_ask(lang, max_date=maxd), lang, "unknown", channel=channel)


# ---------------------------------------------------------------------------
# Re-attempt
# ---------------------------------------------------------------------------


def _handle_reattempt(
    db: Session,
    case: Case,
    reading: nlu.Reading,
    *,
    text: str,
    lang: str,
    today,
    channel: str,
) -> None:
    cfg = brand_config(case.brand)
    if "reattempt" not in cfg.allowed_actions:
        _send(db, case, replies.action_not_allowed(lang, action="reattempt", brand=cfg.name), lang, "action_not_allowed", channel=channel)
        return
    if rto_already_confirmed(db, case):
        return _block_after_rto(db, case, lang, channel)

    # Fill the gaps from what is already on the table (the open read-back or half-answered question).
    prop = jload(case.proposal_json, {}) or {}
    draft = jload(case.draft_json, {}) or {}
    base = prop if prop.get("action") == "reattempt" else draft if draft.get("kind") == "reattempt" else {}
    if not base and case.state == "open" and reading.slot and reading.day_offset is None and not reading.day_negated:
        booked = latest_verified_outbox(db, case.id, "reattempt")  # "make it evening instead" after booking
        if booked:
            old = jload(booked.payload_json, {}) or {}
            offset = (policy.as_date(old["date"]) - today).days if old.get("date") else -1
            base = {"day_offset": offset} if offset in policy.valid_offsets(today) else {}
    if reading.flexible and base.get("day_offset") is not None:
        reading.day_offset = None  # "any time" answers our question about the slot, not the day
    if reading.day_offset is None and not reading.day_negated and base.get("day_offset") is not None:
        reading.day_offset = int(base["day_offset"])
        reading.day_requested = base.get("day_requested", reading.day_offset)
        reading.day_adjusted = base.get("day_adjusted")
    # "Not possible tomorrow, I'm at the bank, make it the day after": of two days, the new one is meant.
    if len(set(reading.day_options)) > 1 and base.get("day_requested") in reading.day_options:
        wanted = [d for d in reading.day_options if d != base["day_requested"]][-1]
        reading.day_requested = wanted
        reading.day_offset, _ = policy.nearest_valid(wanted, today)
        reading.day_adjusted = None if reading.day_offset == wanted else "sunday" if policy.is_sunday(policy.add_days(today, wanted)) else "window"
    if len(reading.slot_options) > 1 and base.get("slot") in reading.slot_options:
        reading.slot = [s for s in reading.slot_options if s != base["slot"]][-1]
    avoid = set(base.get("avoid") or []) | set(reading.slots_negated)
    if reading.slot in set(base.get("avoid") or []) and not nlu.has_delivery_verb(text):
        reading.slot = None  # "I have tuition in the evening, that's why": a reason, not a new request
    if reading.slot is None and base.get("slot") and base["slot"] not in reading.slots_negated and len(reading.slots_mentioned) < 2:
        reading.slot = base["slot"]
    if reading.asap and reading.day_offset is None and reading.slot is None:
        reading.day_offset, reading.slot = policy.earliest_slot(today)
        reading.day_requested = reading.day_offset

    if reading.day_offset is not None and reading.slot:
        _read_back(db, case, {"action": "reattempt", "source": reading.source, "avoid": sorted(avoid), **_slot_choice(reading, today)}, lang, channel)
        return

    case.proposal_json = ""
    case.draft_json = jdump(
        {"kind": "reattempt", "day_offset": reading.day_offset, "day_requested": reading.day_requested, "day_adjusted": reading.day_adjusted, "slot": reading.slot, "avoid": sorted(avoid)}
    )
    db.flush()
    if reading.day_offset is not None:
        d = policy.add_days(today, reading.day_offset)
        _send(db, case, replies.adjusted_day_question(lang, d=d, adjusted=reading.day_adjusted), lang, "ask_slot", channel=channel)
    else:
        _send(db, case, replies.ask_day(lang, max_date=policy.max_date(today), exclude_today=reading.day_negated), lang, "ask_day", channel=channel)


# ---------------------------------------------------------------------------
# Address
# ---------------------------------------------------------------------------


def _handle_address(
    db: Session,
    case: Case,
    reading: nlu.Reading,
    *,
    text: str,
    lang: str,
    today,
    channel: str,
) -> None:
    cfg = brand_config(case.brand)
    if "address_update" not in cfg.allowed_actions:
        _send(db, case, replies.action_not_allowed(lang, action="address", brand=cfg.name), lang, "action_not_allowed", channel=channel)
        return
    if rto_already_confirmed(db, case):
        return _block_after_rto(db, case, lang, channel)
    prop = jload(case.proposal_json, {}) or {}
    draft = jload(case.draft_json, {}) or {}
    then = prop.get("then") or draft.get("then")
    if draft.get("kind") == "reattempt":
        draft = {}
    if prop.get("action") == "address":  # they are correcting what we read back
        draft = {k: prop[k] for k in ("line1", "landmark", "pincode", "landmark_skipped") if prop.get(k)}
    asking = draft.pop("asking", None) or ("landmark" if prop.get("action") == "address" and not prop.get("landmark") else None)
    if reading.day_offset is not None and reading.slot and not reading.flexible:
        then = _slot_choice(reading, today)

    parsed = parse_address_message(text, expecting=asking)
    existing = jload(case.address_json, {}) or {}
    merged = merge_address(draft, parsed, existing)

    def keep(asking_next: str | None) -> None:
        kept = {k: v for k, v in merged.items() if v not in (None, "")}
        kept["asking"] = asking_next or "pincode"
        if then:
            kept["then"] = then
        case.draft_json = jdump(kept)
        case.proposal_json = ""
        db.flush()

    def note(event: str, summary: str, **detail: Any) -> None:
        append_event(db, case.id, event, summary, awb=case.awb, tenant_id=case.tenant_id, **detail)

    # A pincode of the wrong length is never written, and never guessed.
    if parsed.rejected_pincode and not parsed.pincode:
        pin = parsed.rejected_pincode
        keep("pincode")
        note("pincode_rejected", f"Rejected a {len(pin)}-digit pincode; nothing written; waiting for 6 digits", digits=len(pin))
        msg = replies.pin_too_short(lang, pin) if len(pin) == 5 else replies.pin_bad(lang, pin)
        _send(db, case, msg, lang, "pincode_rejected", channel=channel)
        return

    missing = missing_field(merged)
    if missing:
        keep(missing)
        note("address_draft", "Address incomplete; asking for one thing at a time", missing=missing)
        if not parsed.has_any and not draft:
            msg = replies.ask_address(lang)
        else:
            msg = replies.ask_field(lang, missing, value=merged.get("landmark") if missing == "house" else None)
        _send(db, case, msg, lang, "address_draft", channel=channel)
        return

    # `valid` only means six digits. The courier must actually serve it.
    pin = str(merged["pincode"])
    serviceable, _err = tms_for_case(case).pincode_serviceable(pin)
    if serviceable is None:
        keep("pincode")
        note("pincode_check_failed", "Could not check the pincode with the TMS; kept the draft and wrote nothing")
        _send(db, case, replies.pincode_retry(lang), lang, "pincode_check_failed", channel=channel)
        return
    if serviceable is False:
        merged.pop("pincode", None)
        keep("pincode")
        note("pincode_unserviceable", "Pincode is not serviceable; nothing written")
        _send(db, case, replies.pin_unserviceable(lang, pin), lang, "pincode_unserviceable", channel=channel)
        return

    same_pin = pin == str(existing.get("pincode") or "")
    new_prop = {
        "action": "address",
        "line1": str(merged["line1"]).strip()[:200],
        "landmark": str(merged.get("landmark") or "").strip()[:160],
        "landmark_skipped": merged.get("landmark_skipped", False),
        "city": (case.city if same_pin else None) or policy.city_for_pincode(pin, case.city),
        "pincode": pin,
    }
    if then:
        new_prop["then"] = then
    _read_back(db, case, new_prop, lang, channel)


# ---------------------------------------------------------------------------
# Prepaid and return
# ---------------------------------------------------------------------------


def _handle_prepaid(db: Session, case: Case, reading: nlu.Reading, lang: str, today, channel: str) -> None:
    cfg = brand_config(case.brand)
    if "prepaid" not in cfg.allowed_actions:
        _send(db, case, replies.action_not_allowed(lang, action="prepaid", brand=cfg.name), lang, "action_not_allowed", channel=channel)
        return
    if rto_already_confirmed(db, case):
        return _block_after_rto(db, case, lang, channel)
    if str(case.payment_mode or "").upper().startswith("PREPAID"):
        link = (jload(case.tms_snapshot_json, {}).get("last_known") or {}).get("payment_link")
        if link:  # only ever repeat the link the TMS gave us
            _send(db, case, replies.prepaid_link(lang, payment_link=str(link)), lang, "payment_link", channel=channel)
            return
        return _do_handoff(db, case, lang, "payment_link_missing", channel)
    prop: dict[str, Any] = {"action": "prepaid", "source": reading.source, "cod_amount": int(case.cod_amount or 0)}
    if reading.day_offset is not None and reading.slot and not reading.flexible:
        prop["then"] = _slot_choice(reading, today)
    _read_back(db, case, prop, lang, channel)


def _handle_rto(db: Session, case: Case, source: str, lang: str, channel: str) -> None:
    cfg = brand_config(case.brand)
    if "rto" not in cfg.allowed_actions:
        _send(db, case, replies.action_not_allowed(lang, action="rto", brand=cfg.name), lang, "action_not_allowed", channel=channel)
        return
    if rto_already_confirmed(db, case):
        _send(db, case, replies.rto_done(lang), lang, "rto_done", channel=channel, schedule=False)
        return
    _read_back(db, case, {"action": "rto", "source": source}, lang, channel)


# ---------------------------------------------------------------------------
# Confirmation -> outbox
# ---------------------------------------------------------------------------


def _proposal_payload(case: Case, prop: dict[str, Any]) -> dict[str, Any]:
    action = prop.get("action")
    if action == "reattempt":
        return {"date": prop.get("date"), "slot": prop.get("slot"), "note": "Confirmed by customer on chat"}
    if action == "address":
        return {
            "line1": prop.get("line1"),
            "landmark": prop.get("landmark") or None,
            "city": prop.get("city") or case.city,
            "pincode": prop.get("pincode"),
        }
    if action == "prepaid":
        return {"mode": "prepaid"}
    if action == "rto":
        return {"reason": prop.get("reason") or "Customer refused the parcel on chat"}
    return {}


def _proposal_allowed(case: Case, prop: dict[str, Any]) -> bool:
    cfg = brand_config(case.brand)
    action = prop.get("action")
    key = "address_update" if action == "address" else str(action)
    return key in cfg.allowed_actions


def _surface_open_outbox(db: Session, case: Case) -> bool:
    """Resolve any earlier open write for this shipment. Returns True if one is still open."""
    existing = outbox_open_for_shipment(db, case.tenant_id, case.awb)
    if existing is None:
        return False
    other_case = db.get(Case, existing.case_id) or case
    try:
        client = tms_for_case(other_case)
        reconcile_outbox(db, other_case, existing, client)
    except Exception as exc:
        db.rollback()
        log.warning("open_outbox_reconcile_failed outbox=%s error=%s", existing.id, type(exc).__name__)
    return outbox_open_for_shipment(db, case.tenant_id, case.awb) is not None


def _handle_yes(
    db: Session,
    case: Case,
    prop: dict[str, Any],
    text: str,
    lang: str,
    today,
    channel: str,
) -> None:
    action = str(prop.get("action") or "")
    prop_lang = brand_lang(case, prop.get("language") or lang)
    if is_opted_out(db, case):  # STOP landed earlier; never write or speak again
        case.proposal_json = ""
        return
    if not _proposal_allowed(case, prop):
        case.proposal_json = ""
        _send(db, case, replies.action_not_allowed(prop_lang, action=action, brand=brand_config(case.brand).name), prop_lang, "action_not_allowed", channel=channel)
        return
    if action != "rto" and rto_already_confirmed(db, case):
        return _block_after_rto(db, case, prop_lang, channel)

    # The slot may have passed between our read-back and this yes. Read back the next one instead.
    booking = prop if action == "reattempt" else prop.get("then")
    if booking:
        offset = (policy.as_date(booking["date"]) - today).days
        if offset not in policy.valid_offsets(today) or not policy.slot_is_open(offset, booking["slot"]):
            stale = nlu.Reading(day_offset=max(offset, 0), slot=booking["slot"])
            if stale.day_offset not in policy.valid_offsets(today):
                stale.day_offset = policy.nearest_valid(1, today)[0]
            booking.update(_slot_choice(stale, today))
            booking["day_adjusted"] = "passed"
            _read_back(db, case, prop, prop_lang, channel)
            return

    # One open write per shipment: finish an earlier ambiguous write first.
    if _surface_open_outbox(db, case):
        db.refresh(case)
        if is_opted_out(db, case):
            case.proposal_json = ""
            return
        _send(db, case, replies.confirming_wait(prop_lang), prop_lang, "confirming", channel=channel)
        return

    row = _write_decision(db, case, prop, text, prop_lang)
    still_open = case.state == "open" and not case.needs_human and not case.human_hold and not is_opted_out(db, case)
    if row.state == "verified" and action in {"address", "prepaid"} and still_open:
        # The TMS keeps the shipment in NDR after these two. Without a slot nothing is delivered.
        if prop.get("then"):
            _write_decision(db, case, {"action": "reattempt", "readback": prop.get("readback"), **prop["then"]}, text, prop_lang)
    elif prop.get("then") and row.state in OPEN_STATES:
        # Recovered later, outside this chat turn: the slot was never booked, so ask for the day then.
        row.understood_json = jdump({**(jload(row.understood_json, {}) or {}), "slot_follows": False})
    db.flush()


def _write_decision(db: Session, case: Case, prop: dict[str, Any], yes_text: str, lang: str) -> Outbox:
    """Save the yes and the pending write in one commit, then send it and read it back."""
    action = str(prop["action"])
    understood = {k: v for k, v in prop.items() if k not in {"then", "proposed_at"}}
    understood.update({"language": lang, "reply_language": lang, "source": prop.get("source", "rule"), "slot_follows": bool(prop.get("then"))})
    outbox = new_outbox(
        db, case, action, _proposal_payload(case, prop),
        understood=understood, readback_text=str(prop.get("readback") or ""), customer_yes_text=yes_text, source="agent", note="",
    )
    outbox.customer_word_text = str(prop.get("readback") or "")
    case.proposal_json = case.draft_json = ""
    append_event(
        db, case.id, "customer_confirmed", "Customer said yes; the pending write and the yes are saved in one commit",
        awb=case.awb, tenant_id=case.tenant_id, action=action, decision_no=outbox.decision_no, outbox_id=outbox.id,
    )
    db.commit()  # durable before any network call
    execute_outbox(db, outbox, tms_for_case(case), case=case)
    db.refresh(outbox)
    db.refresh(case)
    return outbox


# ---------------------------------------------------------------------------
# STOP -> opt-out outbox
# ---------------------------------------------------------------------------


def _handle_stop(db: Session, case: Case, text: str, lang: str, today, *, channel: str = "chat") -> None:
    """STOP wins over everything. Local opt-out is absolute even if the TMS call is not confirmed."""
    notice_lang = brand_lang(case, lang)
    record_opt_out(db, case, source="customer_stop")
    db.commit()  # STOP is durable before any network call

    # Resolve anything already in flight without sending a single message, then free the
    # one-open-write slot for the opt-out write itself.
    rows = list(
        db.execute(
            select(Outbox).where(
                Outbox.tenant_id == case.tenant_id,
                Outbox.awb == case.awb,
                Outbox.state.in_(OPEN_STATES),
                Outbox.action != "opt_out",
            )
        ).scalars()
    )
    client: TmsClient | None = None
    for row in rows:
        row_case = db.get(Case, row.case_id) or case
        if row.state == "pending" and row.attempts == 0:
            row.state = "failed"
            row.last_error = "STOPPED_LOCAL: customer opted out before this write was sent"
            row.pending_reply_json = ""
            append_event(
                db,
                row_case.id,
                "write_cancelled",
                "Write cancelled before sending: customer opted out",
                awb=case.awb,
                tenant_id=case.tenant_id,
                outbox_id=row.id,
                action=row.action,
            )
        else:
            if client is None:
                try:
                    client = tms_for_case(case)
                except Exception:
                    client = None
            resolved = False
            if client is not None:
                try:
                    rb = client.get_shipment(row.awb)
                    expected = jload(row.expected_json, {}) or derive_expected(row.action, jload(row.payload_json, {}))
                    if rb.ok and isinstance(rb.data, dict):
                        matched, _why = check_expected(rb.data, row.action, expected)
                        if matched:
                            finalize_verified(db, row_case, row, rb.data)
                            row.pending_reply_json = ""  # nothing is ever sent after STOP
                            resolved = True
                except Exception:
                    resolved = False
            if not resolved:
                row.state = "failed"
                row.last_error = "STOPPED_LOCAL: stopped while a write was in flight; the write is not retried"
                row.pending_reply_json = ""
            append_event(
                db,
                row_case.id,
                "write_cancelled",
                "In-flight write resolved without any reply because the customer opted out",
                awb=case.awb,
                tenant_id=case.tenant_id,
                outbox_id=row.id,
                action=row.action,
                state=row.state,
            )
        # Finalizing a re-attempt marks the case closed; re-assert the opt-out on it.
        record_opt_out(db, row_case, source="customer_stop")

    record_opt_out(db, case, source="customer_stop")
    db.flush()

    notice = replies.optout_done(notice_lang)
    outbox = new_outbox(
        db,
        case,
        "opt_out",
        {},
        understood={"action": "opt_out", "language": notice_lang, "reply_language": notice_lang, "source": "rule"},
        readback_text=notice,
        customer_yes_text=text,
        source="agent",
        note="STOP received; legal opt-out",
    )
    outbox_id = outbox.id
    db.commit()

    try:
        execute_outbox(db, outbox, client or tms_for_case(case), case=case)
    except Exception as exc:  # local STOP still holds; still send exactly one confirmation
        db.rollback()
        log.warning("optout_execute_failed case=%s error=%s", case.id, type(exc).__name__)
        row = db.get(Outbox, outbox_id)
        if row is not None and not row.pending_reply_json and row.state not in {"verified", "failed"}:
            row.pending_reply_json = jdump({"text": notice, "language": notice_lang, "kind": "optout_notice"})
        try:
            if row is not None:
                deliver_pending_reply(db, case, row)
        except Exception:
            deliver_agent_message(
                db,
                case,
                notice,
                language=notice_lang,
                channel=channel,
                author="system",
                meta={"kind": "optout_notice"},
                schedule=False,
                optout_notice=True,
            )
    db.flush()


# ---------------------------------------------------------------------------
# Small view helpers used by the UI and API
# ---------------------------------------------------------------------------


def messages_for_case(db: Session, case_id: str, *, masked: bool = True) -> list[dict[str, Any]]:
    rows = list(
        db.execute(select(Message).where(Message.case_id == case_id).order_by(Message.created_at.asc())).scalars()
    )
    out = []
    for m in rows:
        text = m.masked_text if masked else m.text
        out.append(
            {
                "id": m.id,
                "role": m.role,
                "text": text,
                "language": m.language,
                "channel": m.channel,
                "author": m.author,
                "created_at": iso(m.created_at),
            }
        )
    return out
