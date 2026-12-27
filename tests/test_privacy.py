"""Nothing that identifies a customer may reach the model or the logs, and the model can never act."""
import json
import logging

import pytest

from app import llm
from app.config import get_settings

PRIVATE = ["9167021521", "9876543210", "Kavya", "Sharma", "108, Civil Lines", "Civil Lines", "400013", "560038", "Rose Villa"]


@pytest.fixture
def model(monkeypatch):
    """Pretend Gemini is configured. Records what we would send and answers with `model.reply`."""
    class Fake:
        sent: list[str] = []
        reply: dict | None = {"intent": "reattempt", "day_offset": 1, "slot": "evening", "language": "en"}

    fake = Fake()
    fake.sent = []

    def call(text, _model):
        fake.sent.append(text)
        return (json.dumps(fake.reply), 100, 20, None) if fake.reply is not None else (None, 0, 0, "gemini 503")

    monkeypatch.setattr(get_settings(), "gemini_api_key", "test")
    monkeypatch.setattr(llm, "_call_gemini", call)
    return fake


UNCLEAR = "grandma gurgles purple whenever postie knocks, sunset suits everybody"


def test_unclear_text_goes_to_the_model_and_still_needs_a_yes(start, model, day):
    c = start().say(UNCLEAR)
    assert len(model.sent) == 1 and len(c.ship["timeline"]) == 1
    c.say("yes")
    assert c.ship["next_attempt"] == {"date": day(1), "slot": "evening"}


def test_clear_messages_never_use_the_model(start, model):
    start().say("Come tomorrow evening", "yes")
    assert model.sent == []


def test_model_cannot_replace_a_day_the_customer_gave(start, model, day):
    c = start().say("day after tomorrow")
    model.reply = {"intent": "reattempt", "day_offset": 1, "slot": "evening"}
    c.say(UNCLEAR, "yes")
    assert model.sent and c.ship["next_attempt"] == {"date": day(2), "slot": "evening"}


def test_private_details_are_masked(start, model):
    start(customer_name="Kavya Sharma", customer_phone="9167021521").say(f"{UNCLEAR} regards Kavya Sharma 9876543210 of 108, Civil Lines")
    start().say("It is Flat 9, Rose Villa, near SBI ATM, pincode 560038")
    for text in model.sent:
        assert not [p for p in PRIVATE if p.lower() in text.lower()], text


def test_model_down_or_talking_nonsense_does_not_break_the_chat(start, model):
    for reply in (None, {}, {"intent": "give_refund"}, {"intent": "yes"}, {"intent": "reattempt", "day_offset": "soon", "slot": 9}):
        model.reply = reply
        c = start().say(UNCLEAR)
        assert c.last and len(c.ship["timeline"]) == 1


def test_model_cannot_confirm_a_booking(start, model):
    c = start().say("tomorrow morning")
    model.reply = {"intent": "yes"}
    c.say(UNCLEAR)
    assert not c.events("REATTEMPT_SCHEDULED")


def test_logs_carry_no_private_details(start, caplog):
    logger = logging.getLogger("raseed")
    logger.propagate = True
    try:
        with caplog.at_level(logging.INFO):
            start("ADDRESS_ISSUE", customer_name="Kavya Sharma", customer_phone="9167021521").say("It is Flat 9, Rose Villa, near SBI ATM, pincode 560038, call 9876543210", "yes", "tomorrow morning", "yes")
    finally:
        logger.propagate = False
    logs = "\n".join(r.getMessage() for r in caplog.records if r.name == "raseed")
    assert logs and not [p for p in PRIVATE if p.lower() in logs.lower()], logs


def test_a_busy_model_is_retried_once(monkeypatch):
    import httpx
    answers = [httpx.Response(503), httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "{}"}]}}], "usageMetadata": {"promptTokenCount": 9, "candidatesTokenCount": 2, "thoughtsTokenCount": 3}})]
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: answers.pop(0))
    assert llm._call_gemini("hi", "m") == ("{}", 9, 5, None)
    answers = [httpx.Response(403), httpx.Response(200)]
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: answers.pop(0))
    assert llm._call_gemini("hi", "m")[3] == "gemini 403" and len(answers) == 1


def test_parcel_numbers_stay_readable_but_a_glued_pincode_does_not():
    from app.security import mask_pii
    assert mask_pii("Parcel DLV3ACC101986 to pin560038, call 9876543210") == "Parcel DLV3ACC101986 to pin[PINCODE], call [PHONE]"
