"""Write-back when the TMS misbehaves. The rule: one decision, one booking, and never say 'booked' too early."""
import re

import pytest

from app.db import SessionLocal
from app.models import Case, Event, Outbox
from app.outbox import recover_open_outboxes
from conftest import HTTP

BOOKED = re.compile(r"\b(?:booked|scheduled)\b", re.I)


@pytest.mark.parametrize("mode", ["drop_after_apply", "fail_503", "stale_200"])
@pytest.mark.parametrize("turns,event", [
    (["tomorrow morning", "yes"], "REATTEMPT_SCHEDULED"),
    (["It is Flat 9, Rose Villa, near SBI ATM, pincode 560038", "yes"], "ADDRESS_UPDATED"),
    (["send upi link", "yes"], "PAYMENT_LINK_SENT"),
    (["cancel it", "yes"], "RTO_CONFIRMED"),
    (["STOP"], "CUSTOMER_OPTED_OUT"),
])
def test_one_decision_one_event(start, fault, mode, turns, event):
    c = start().say(*turns[:-1])
    fault(mode)
    c.say(turns[-1])
    assert len(c.events(event)) == 1, c.ship["timeline"]
    assert c.last


def test_two_lost_replies_in_a_row_still_book_once(start, fault):
    c = start().say("tomorrow morning")
    fault("drop_after_apply", 2)
    c.say("yes")
    assert len(c.events("REATTEMPT_SCHEDULED")) == 1


def test_tms_down_says_so_then_recovers_with_the_same_key(start, fault):
    c = start().say("tomorrow morning")
    fault("fail_503", 3)
    c.say("yes")
    assert not c.events("REATTEMPT_SCHEDULED")
    assert not BOOKED.search(" ".join(c.last)), c.last
    with SessionLocal() as db:
        row = db.query(Outbox).filter(Outbox.case_id == c.id).one()
        key = row.idempotency_key
        assert row.state == "unknown"
        recover_open_outboxes(db, case_id=c.id)
        db.refresh(row)
        assert (row.state, row.idempotency_key) == ("verified", key)
    assert len(c.events("REATTEMPT_SCHEDULED")) == 1


def test_sending_yes_twice_books_once(start):
    c = start().say("tomorrow morning", "yes", "yes")
    assert len(c.events("REATTEMPT_SCHEDULED")) == 1


def test_every_decision_has_its_own_key_and_names_the_shipment(start):
    c = start().say("tomorrow morning", "yes", "evening instead", "yes")
    with SessionLocal() as db:
        keys = [r.idempotency_key for r in db.query(Outbox).filter(Outbox.case_id == c.id)]
    assert len(set(keys)) == 2 and all(c.awb in k for k in keys)


def test_break_switch_drops_a_real_reply_and_one_booking_remains(start, web):
    from app.db import set_setting
    c = start().say("tomorrow morning")
    with SessionLocal() as db:
        db.get(Case, c.id).mode = "ops"  # the switch never touches grader chats
        set_setting(db, "break_mode", "drop_reply")
        set_setting(db, "break_armed", "1")
        db.commit()
    from app.security import chat_token
    c.last = [m["text"] for m in web.post(f"/api/chat/{chat_token(c.id)}/messages", json={"text": "yes"}).json()["messages"]]
    with SessionLocal() as db:
        assert any(e.type == "write_unknown" for e in db.query(Event).filter(Event.case_id == c.id)), "the reply was really dropped"
    assert len(c.events("REATTEMPT_SCHEDULED")) == 1 and BOOKED.search(" ".join(c.last))


def test_timeline_records_every_step(start):
    c = start().say("tomorrow morning", "yes")
    with SessionLocal() as db:
        kinds = [e.type for e in db.query(Event).filter(Event.case_id == c.id).order_by(Event.created_at)]
    for kind in ("case_started", "proposal", "customer_confirmed", "decision_saved", "write_verified"):
        assert kind in kinds


def test_stop_beats_a_write_that_never_landed(start, fault):
    c = start().say("tomorrow morning")
    fault("fail_503", 3)
    c.say("yes", "STOP")
    with SessionLocal() as db:
        recover_open_outboxes(db, case_id=c.id)
        assert db.get(Case, c.id).state == "opted_out"
    assert c.ship["opted_out"] and not c.events("REATTEMPT_SCHEDULED")


def test_grader_routes_are_off_without_the_flag(web, monkeypatch):
    from app import main
    monkeypatch.setattr(main.get_settings(), "eval_enabled", False)
    assert web.post("/api/eval/conversations", json={"awb": "x", "tms_api_key": "y"}).status_code == 404


def test_unknown_shipment_and_bad_key(web, tms_url):
    t = HTTP.post(f"{tms_url}/__admin/tenant", json={"name": "t", "items": []}).json()
    assert web.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": t["api_key"]}).status_code == 404
    assert web.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": "bad"}).status_code == 401


def test_the_wait_message_is_sent_once_and_the_desk_is_told(start, fault):
    from app.models import Message
    c = start().say("tomorrow morning")
    fault("fail_503", 50)
    c.say("yes")
    with SessionLocal() as db:
        for _ in range(9):
            recover_open_outboxes(db, case_id=c.id)
        waits = [m for m in db.query(Message).filter(Message.case_id == c.id) if "double-checking" in m.text]
        assert len(waits) == 1
        assert db.get(Case, c.id).needs_human and db.query(Outbox).filter(Outbox.case_id == c.id).one().attempts == 10


def test_two_yes_messages_at_the_same_moment_book_once(start):
    from concurrent.futures import ThreadPoolExecutor
    c = start().say("tomorrow morning")
    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(lambda _: c.web.post(f"/api/eval/conversations/{c.id}/messages", json={"text": "yes"}).status_code, range(4)))
    assert codes == [200] * 4 and len(c.events("REATTEMPT_SCHEDULED")) == 1
