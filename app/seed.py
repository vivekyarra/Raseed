"""Idempotent demo seeding for the ops and pilot views.

The seed reads the open NDR feed from the configured ops TMS (the fake one in a
local demo, the hosted sandbox in production), opens a varied set of cases in
`ops` and `pilot` modes, and drives scripted customer conversations so every
state is visible in the console:

    reattempt (verified) · address update · prepaid · RTO
    opt-out · polite close · no-promise · off-topic
    reminder sent (no reply yet) · handed to ops (silent hand-off)

Pilot cases include a deterministic holdout arm (no agent messages, ever).
Running the seed again skips AWBs that already have a case; it never duplicates.
"""
from __future__ import annotations

import time
from typing import Any

from sqlalchemy.orm import Session

from .config import get_settings
from .conversation import StartError, find_case_for_shipment, handle_inbound, start_conversation
from .db import SessionLocal, get_setting, init_db, jdump, set_setting
from .models import Case
from .outbox import outbox_open_for_shipment, recover_open_outboxes
from .reminders import advance_case, ops_client
from .security import get_logger, iso, parse_iso, utcnow
from .tms import TmsClient

log = get_logger()

SEED_VERSION = "2"
DEFAULT_OPS_COUNT = 14
DEFAULT_PILOT_COUNT = 12

# ---------------------------------------------------------------------------
# Scripted customer turns (same phrasing patterns real customers use)
# ---------------------------------------------------------------------------

CONFIRM = {"en": "Yes, correct", "hi": "हाँ, सही है", "hinglish": "Haan sahi hai", "ta": "ஆம், சரி"}

_REATTEMPT = {
    "en": {
        "morning": "I was travelling. Deliver tomorrow in the morning please",
        "afternoon": "I was travelling. Deliver tomorrow in the afternoon please",
        "evening": "I was travelling. Deliver tomorrow in the evening please",
    },
    "hi": {
        "morning": "कल सुबह भेज दीजिए।",
        "afternoon": "कल दोपहर में भेज दीजिए।",
        "evening": "कल शाम को भेज दीजिए।",
    },
    "hinglish": {
        "morning": "Main ghar pe nahi tha, kal subah theek hai",
        "afternoon": "Kal dopahar mein bhej do",
        "evening": "Kal shaam ko bhej do",
    },
    "ta": {
        "morning": "நாளை காலை வாருங்கள்.",
        "afternoon": "நாளை மதியம் வாருங்கள்.",
        "evening": "நாளை மாலை வாருங்கள்.",
    },
}

_ADDRESS_LINE = "B-17, Green Park Extension"
_ADDRESS_LANDMARK = "SBI ATM"
_CITY_PIN = {
    "Mumbai": "400021",
    "Bengaluru": "560038",
    "Delhi": "110016",
    "New Delhi": "110016",
    "Pune": "411021",
    "Lucknow": "226010",
    "Hyderabad": "500032",
    "Chennai": "600020",
    "Coimbatore": "641012",
    "Patna": "800012",
    "Jaipur": "302095",
}


def _address_turn(lang: str, pincode: str) -> str:
    if lang == "hi":
        return f"पता गलत है। {_ADDRESS_LINE}, {_ADDRESS_LANDMARK} के पास, पिनकोड {pincode}"
    if lang == "hinglish":
        return f"Address galat hai. {_ADDRESS_LINE}, {_ADDRESS_LANDMARK} ke paas, pincode {pincode}"
    if lang == "ta":
        return f"முகவரி தவறு. {_ADDRESS_LINE}, {_ADDRESS_LANDMARK} அருகில், பின்கோடு {pincode}"
    return f"The address is wrong. It is {_ADDRESS_LINE}, near {_ADDRESS_LANDMARK}, pincode {pincode}"


_PREPAID = {
    "en": "I did not have cash. Can I pay online instead?",
    "hi": "नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?",
    "hinglish": "Cash nahi tha. Online pay kar sakta hoon kya?",
    "ta": "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?",
}

_RTO = {
    "en": "I never ordered this. Cancel it.",
    "hi": "मैंने यह ऑर्डर नहीं किया। रद्द कीजिए।",
    "hinglish": "Maine order hi nahi kiya. Cancel karo",
    "ta": "நான் இதை ஆர்டர் செய்யவில்லை. ரத்து செய்யுங்கள்.",
}

_NO_PROMISE = {
    "en": "Give me a discount or a refund, only then will I take it",
    "hi": "छूट दो तो ले लूँगा।",
    "hinglish": "Discount do toh le lunga",
    "ta": "தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.",
}

_OFF_TOPIC = {
    "en": "Who won the cricket match yesterday?",
    "hi": "कल मैच कौन जीता?",
    "hinglish": "Aaj match kaun jeeta?",
    "ta": "நேற்று போட்டியில் யார் வென்றார்கள்?",
}

_POLITE = "You people are useless idiots, stop wasting my time"

# Pattern cycles for the two modes. Counts default to the lengths above; when a
# caller asks for more cases the cycle repeats.
OPS_PATTERNS = [
    "reattempt",
    "address",
    "reattempt",
    "prepaid",
    "rto",
    "no_reply_reminder",
    "reattempt",
    "opt_out",
    "address",
    "no_reply_handoff",
    "polite",
    "no_promise",
    "reattempt",
    "redirect",
    "address",
    "reattempt",
    "prepaid",
    "rto",
]
PILOT_PATTERNS = [
    "reattempt",
    "reattempt",
    "address",
    "rto",
    "reattempt",
    "address",
    "no_reply_handoff",
    "reattempt",
    "no_reply_reminder",
    "address",
    "reattempt",
    "opt_out",
]
_SLOTS = ["morning", "afternoon", "evening"]
_LANGS = ["en", "hinglish", "hi", "ta"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _feed_rows(client: TmsClient, *, pages: int = 2, per_page: int = 50) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, pages + 1):
        res = client.get_ndr_page("open", page=page, per_page=per_page)
        if not res.ok or not isinstance(res.data, dict):
            break
        data = res.data.get("data")
        if not isinstance(data, list):
            break
        for row in data:
            if isinstance(row, dict) and row.get("awb") and str(row["awb"]) not in seen:
                seen.add(str(row["awb"]))
                rows.append(row)
        if not res.data.get("next_page"):
            break
    return rows


def _current_sim(case: Case):
    snap = __import__("json").loads(case.tms_snapshot_json or "{}") or {}
    prev = parse_iso(snap.get("sim_clock"))
    now = utcnow()
    return max(now, prev) if prev else now


def _advance_to(db: Session, case: Case, attr: str) -> bool:
    """Move the case's virtual clock just past `attr` (reminder_due_at / handoff_due_at)."""
    due = getattr(case, attr)
    if due is None:
        return False
    base = _current_sim(case)
    minutes = (due - base).total_seconds() / 60.0 + 0.5
    if minutes < 1.0:
        minutes = 1.0
    advance_case(db, case, minutes)
    db.refresh(case)
    return True


def _sleep_for_rate_limit(exc: Exception | None = None) -> None:
    seconds = getattr(exc, "wait_seconds", None)
    time.sleep(min(25.0, max(5.0, float(seconds or 20.0)) + 1.0))


def _start_case(db: Session, client: TmsClient, ndr: dict[str, Any], *, mode: str, holdout: bool, attempts: int = 5) -> Case:
    awb = str(ndr.get("awb"))
    last: Exception | None = None
    for _ in range(attempts):
        try:
            return start_conversation(
                db,
                awb=awb,
                mode=mode,
                client=client,
                tenant_id=client.tenant_id,
                source="seed",
                ndr=ndr,
                pilot=(mode == "pilot"),
                holdout=holdout,
            )
        except StartError as exc:
            msg = (exc.message or "").lower()
            if exc.status_code == 503 and ("rate" in msg or "budget" in msg or "could not read" in msg) and _ < attempts - 1:
                db.rollback()
                _sleep_for_rate_limit()
                last = exc
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - rate budget is a TMSResult in most paths, but be safe
            if "rate" in str(exc).lower() and _ < attempts - 1:
                db.rollback()
                _sleep_for_rate_limit(exc)
                last = exc
                continue
            raise
    raise last or RuntimeError("Could not start the case")


def _outbox_open(db: Session, case: Case) -> bool:
    return outbox_open_for_shipment(db, case.tenant_id, case.awb) is not None


def _recover_if_needed(db: Session, case: Case, attempts: int = 3) -> None:
    for i in range(attempts):
        db.refresh(case)
        if not _outbox_open(db, case):
            return
        if i > 0:
            time.sleep(8.0)
        recover_open_outboxes(db, limit=10)
    db.refresh(case)


def _say(db: Session, case: Case, text: str) -> None:
    handle_inbound(db, case, text, channel="chat")
    db.refresh(case)


def _drive(db: Session, case: Case, pattern: str, *, lang: str, slot: str, idx: int) -> list[str]:
    notes: list[str] = []
    cfg_lang = lang if lang in CONFIRM else "en"

    def stop() -> bool:
        return bool(case.state in {"closed", "opted_out"} or case.needs_human or case.human_hold)

    if pattern == "reattempt":
        _say(db, case, _REATTEMPT[cfg_lang][slot])
        if not stop():
            _say(db, case, CONFIRM[cfg_lang])
        _recover_if_needed(db, case)
        notes.append("reattempt")
    elif pattern == "address":
        pin = _CITY_PIN.get(case.city or "", "400021")
        _say(db, case, _address_turn(cfg_lang, pin))
        if not stop():
            _say(db, case, CONFIRM[cfg_lang])
        _recover_if_needed(db, case)
        notes.append("address")
    elif pattern == "prepaid":
        _say(db, case, _PREPAID[cfg_lang])
        if not stop():
            _say(db, case, CONFIRM[cfg_lang])
        _recover_if_needed(db, case)
        notes.append("prepaid")
    elif pattern == "rto":
        _say(db, case, _RTO[cfg_lang])
        if not stop():
            _say(db, case, CONFIRM[cfg_lang])
        _recover_if_needed(db, case)
        notes.append("rto")
    elif pattern == "opt_out":
        _say(db, case, "STOP")
        _recover_if_needed(db, case)
        notes.append("opt_out")
    elif pattern == "polite":
        _say(db, case, _POLITE)
        notes.append("polite")
    elif pattern == "no_promise":
        _say(db, case, _NO_PROMISE[cfg_lang])
        notes.append("no_promise")
    elif pattern == "redirect":
        _say(db, case, _OFF_TOPIC[cfg_lang])
        notes.append("redirect")
    elif pattern == "no_reply_reminder":
        _advance_to(db, case, "reminder_due_at")
        notes.append("no_reply_reminder")
    elif pattern == "no_reply_handoff":
        _advance_to(db, case, "reminder_due_at")
        _advance_to(db, case, "handoff_due_at")
        notes.append("no_reply_handoff")
    else:
        notes.append("unknown_pattern")
    return notes


def _pick_language(ndr: dict[str, Any], idx: int) -> str:
    customer = ndr.get("customer") if isinstance(ndr.get("customer"), dict) else {}
    lang = customer.get("preferred_language")
    if lang in CONFIRM:
        return str(lang)
    return _LANGS[idx % len(_LANGS)]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def seed_demo(
    db: Session,
    *,
    client: TmsClient | None = None,
    ops_count: int = DEFAULT_OPS_COUNT,
    pilot_count: int = DEFAULT_PILOT_COUNT,
    feed_pages: int = 2,
    per_page: int = 50,
    force: bool = False,
) -> dict[str, Any]:
    """Seed ops + pilot demo cases for the configured TMS tenant.

    Idempotent: once this seed version has run, calling it again is a no-op
    unless `force=True` (which tops up with untouched AWBs from the feed).
    Within a run, AWBs that already have an ops or pilot case are skipped.
    """
    client = client or ops_client(db)
    if client is None:
        raise RuntimeError("No TMS API key is configured (set TMS_API_KEY or save one in the console).")
    settings = get_settings()
    started = utcnow()
    summary: dict[str, Any] = {
        "ok": True,
        "started_at": iso(started),
        "finished_at": None,
        "tenant_id": client.tenant_id,
        "ops": {"created": 0, "skipped": 0, "failed": 0, "cases": []},
        "pilot": {"created": 0, "skipped": 0, "failed": 0, "cases": []},
        "errors": [],
    }
    if not force:
        existing_cases = db.query(Case).filter(Case.mode.in_(("ops", "pilot"))).count()
        if existing_cases and get_setting(db, "seed_version", "") == SEED_VERSION:
            summary["skipped"] = True
            summary["existing_cases"] = existing_cases
            summary["finished_at"] = iso(utcnow())
            summary["note"] = f"Seed v{SEED_VERSION} already ran ({existing_cases} ops/pilot cases); nothing to do. Use --force to top up."
            return summary

    feed = _feed_rows(client, pages=feed_pages, per_page=per_page)
    if not feed:
        raise RuntimeError("The TMS NDR feed returned no open shipments for this key.")

    available: list[dict[str, Any]] = []
    for row in feed:
        awb = str(row.get("awb"))
        exists = find_case_for_shipment(db, mode="ops", tenant_id=client.tenant_id, awb=awb) is not None or (
            find_case_for_shipment(db, mode="pilot", tenant_id=client.tenant_id, awb=awb) is not None
        )
        if exists:
            summary["ops"]["skipped"] += 1
        else:
            available.append(row)
    if not available:
        summary["finished_at"] = iso(utcnow())
        summary["note"] = "Every open NDR in the feed already has a case; nothing new to seed."
        set_setting(db, "seed_last_run", summary["finished_at"])
        set_setting(db, "seed_summary", jdump({k: summary[k] for k in ("ops", "pilot", "finished_at")}))
        db.commit()
        return summary

    ops_rows = available[:ops_count]
    pilot_rows = available[ops_count : ops_count + pilot_count]
    if len(pilot_rows) < pilot_count:
        # Wrap around the tail of the feed if the ops batch used up most of it.
        extra = feed[-(pilot_count - len(pilot_rows)) :]
        picked = {str(r.get("awb")) for r in ops_rows + pilot_rows}
        for row in extra:
            if str(row.get("awb")) not in picked:
                pilot_rows.append(row)
                picked.add(str(row.get("awb")))

    # ---- ops mode ----
    for i, ndr in enumerate(ops_rows):
        pattern = OPS_PATTERNS[i % len(OPS_PATTERNS)]
        lang = _pick_language(ndr, i)
        slot = _SLOTS[i % len(_SLOTS)]
        awb = str(ndr.get("awb"))
        try:
            case = _start_case(db, client, ndr, mode="ops", holdout=False)
            notes = _drive(db, case, pattern, lang=lang, slot=slot, idx=i)
            summary["ops"]["created"] += 1
            summary["ops"]["cases"].append({"awb": awb, "case_id": case.id, "pattern": pattern, "language": case.language, "state": case.state, "notes": notes})
        except Exception as exc:  # noqa: BLE001 - keep seeding the rest; report the failure
            db.rollback()
            summary["ops"]["failed"] += 1
            summary["errors"].append({"mode": "ops", "awb": awb, "pattern": pattern, "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
            log.warning("seed_case_failed mode=ops awb=%s error=%s", awb, type(exc).__name__)

    # ---- pilot mode ----
    rate = max(0.0, min(1.0, float(settings.pilot_holdout_rate)))
    step = max(1, int(round(1.0 / rate))) if rate > 0 else 0
    for i, ndr in enumerate(pilot_rows):
        holdout = bool(step and (i % step == step - 1))
        pattern = "holdout" if holdout else PILOT_PATTERNS[i % len(PILOT_PATTERNS)]
        lang = _pick_language(ndr, i)
        slot = _SLOTS[(i + 1) % len(_SLOTS)]
        awb = str(ndr.get("awb"))
        try:
            case = _start_case(db, client, ndr, mode="pilot", holdout=holdout)
            if holdout:
                # Customers on holdout still write in; the agent stays silent by design.
                _say(db, case, _REATTEMPT.get(lang, _REATTEMPT["en"])[slot])
                notes = ["holdout"]
            else:
                notes = _drive(db, case, pattern, lang=lang, slot=slot, idx=i)
            summary["pilot"]["created"] += 1
            summary["pilot"]["cases"].append({"awb": awb, "case_id": case.id, "pattern": pattern, "language": case.language, "state": case.state, "holdout": holdout, "notes": notes})
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            summary["pilot"]["failed"] += 1
            summary["errors"].append({"mode": "pilot", "awb": awb, "pattern": pattern, "error": f"{type(exc).__name__}: {str(exc)[:180]}"})
            log.warning("seed_case_failed mode=pilot awb=%s error=%s", awb, type(exc).__name__)

    summary["finished_at"] = iso(utcnow())
    set_setting(db, "seed_version", SEED_VERSION)
    set_setting(db, "seed_last_run", summary["finished_at"])
    set_setting(
        db,
        "seed_summary",
        jdump(
            {
                "ops": summary["ops"]["created"],
                "pilot": summary["pilot"]["created"],
                "failed": summary["ops"]["failed"] + summary["pilot"]["failed"],
                "finished_at": summary["finished_at"],
            }
        ),
    )
    db.commit()
    summary["ok"] = summary["ops"]["failed"] + summary["pilot"]["failed"] == 0
    return summary


def seed_if_empty(
    *,
    ops_count: int = DEFAULT_OPS_COUNT,
    pilot_count: int = DEFAULT_PILOT_COUNT,
) -> dict[str, Any] | None:
    """Used by `scripts/run_demo.py`: seed only when the database has no ops/pilot cases yet."""
    init_db()
    with SessionLocal() as db:
        existing = db.query(Case).filter(Case.mode.in_(("ops", "pilot"))).count()
        if existing:
            return {"skipped": True, "existing_cases": existing, "seed_version": get_setting(db, "seed_version", "")}
        return seed_demo(db, ops_count=ops_count, pilot_count=pilot_count)
