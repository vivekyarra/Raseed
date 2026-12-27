"""Every page opens, judges can work the desk, and STOP or a takeover always wins."""
import re

import pytest

from app.config import Settings
from app.db import SessionLocal
from app.models import Case
from app.reminders import advance_case

PAGES = ["/", "/login", "/play", "/health", "/console", "/console?mode=pilot", "/console?mode=eval", "/console?bucket=booked&q=DLV", "/console/audits", "/console/pilot", "/console/brands", "/console/metrics", "/console/break", "/console/evals", "/console/settings"]


@pytest.fixture
def judge(web):
    web.post("/login/demo")
    web.headers["x-csrf-token"] = re.search(r'csrf-token" content="([^"]+)', web.get("/console").text).group(1)
    yield web
    web.headers.pop("x-csrf-token", None)
    web.cookies.clear()


@pytest.fixture
def ops_case(start):
    """A normal desk conversation (the grader ones are read-only in the console)."""
    c = start().say("tomorrow morning")
    with SessionLocal() as db:
        db.get(Case, c.id).mode = "ops"
        db.commit()
    return c


@pytest.mark.parametrize("path", PAGES)
def test_every_page_opens(judge, path):
    r = judge.get(path)
    assert r.status_code == 200, r.text[:300]


def test_case_and_receipt_pages_open_without_showing_the_phone(judge, start):
    c = start(customer_phone="9167021521").say("tomorrow morning", "yes")
    for path in (f"/console/cases/{c.id}", f"/console/cases/{c.id}/receipt"):
        page = judge.get(path)
        assert page.status_code == 200 and "9167021521" not in page.text


def test_console_needs_a_login(web):
    web.cookies.clear()
    assert web.get("/console", follow_redirects=False).status_code == 303
    assert web.get("/api/ops/cases").status_code == 401


def test_takeover_silences_the_agent_until_hand_back(judge, ops_case):
    from app.security import chat_token
    url, chat = f"/api/ops/cases/{ops_case.id}", f"/api/chat/{chat_token(ops_case.id)}/messages"
    assert judge.post(url + "/takeover").status_code == 200
    assert judge.post(chat, json={"text": "yes"}).json()["messages"] == []
    assert not ops_case.events("REATTEMPT_SCHEDULED")
    assert judge.post(url + "/messages", json={"text": "Hi, Fatima from the desk here"}).status_code == 200
    assert judge.post(url + "/handback").status_code == 200
    assert judge.post(chat, json={"text": "yes"}).json()["messages"]
    assert len(ops_case.events("REATTEMPT_SCHEDULED")) == 1


def test_correcting_a_booking_from_the_receipt(judge, ops_case, day):
    from app.security import chat_token
    judge.post(f"/api/chat/{chat_token(ops_case.id)}/messages", json={"text": "yes"})
    r = judge.post(f"/api/ops/cases/{ops_case.id}/correct", json={"action": "reattempt", "date": day(2), "slot": "evening"})
    assert r.json()["state"] == "verified" and ops_case.ship["next_attempt"] == {"date": day(2), "slot": "evening"}


def test_nobody_can_message_after_stop(judge, ops_case):
    from app.security import chat_token
    judge.post(f"/api/chat/{chat_token(ops_case.id)}/messages", json={"text": "STOP"})
    url = f"/api/ops/cases/{ops_case.id}"
    assert judge.post(url + "/takeover").status_code == 409
    assert judge.post(url + "/messages", json={"text": "one more thing"}).status_code == 409


def test_stop_covers_every_parcel_of_that_phone(judge, start):
    from app.messaging import is_opted_out
    from app.security import chat_token
    a, b = (start(customer_phone="9811122233").say("tomorrow morning") for _ in range(2))
    with SessionLocal() as db:
        for c in (a, b):
            db.get(Case, c.id).mode = "ops"
        db.commit()
    judge.post(f"/api/chat/{chat_token(a.id)}/messages", json={"text": "STOP"})
    with SessionLocal() as db:
        assert is_opted_out(db, db.get(Case, b.id))


def test_one_reminder_then_the_desk(start):
    c = start()
    with SessionLocal() as db:
        case = db.get(Case, c.id)
        assert len(advance_case(db, case, 31)) == 1
        assert advance_case(db, case, 31) == [] and case.needs_human
        assert advance_case(db, case, 600) == []
    assert c.say("tomorrow morning").last, "a late answer is still served"


def test_only_one_reminder_even_if_they_go_quiet_twice(start):
    c = start()
    with SessionLocal() as db:
        advance_case(db, db.get(Case, c.id), 31)
    c.say("tomorrow morning")
    with SessionLocal() as db:
        assert advance_case(db, db.get(Case, c.id), 45) == []


def test_example_secrets_are_refused_in_production():
    with pytest.raises(RuntimeError):
        Settings(env="production", ops_password="raseed-demo").check_production()


def test_cron_and_webhook_need_the_secret(web):
    assert web.post("/api/cron/tick").status_code == 401
    assert web.post("/api/webhook/tms?secret=wrong", json={}).status_code == 401
    assert web.post("/api/webhook/tms?secret=test-cron", json={"awb": "X"}).status_code == 200


def test_polling_reads_the_newest_page_first_and_never_opens_a_case_twice(tms_url):
    import httpx

    from app.reminders import ingest_ndr_page
    from app.tms import TmsClient
    key = httpx.post(f"{tms_url}/v1/sandbox/tenants", json={"name": "poll"}).json()["api_key"]
    client = TmsClient(key)
    newest = client.create_sandbox_ndr("COD_NOT_READY", "ta", "Newest").data["awb"]
    with SessionLocal() as db:
        first = ingest_ndr_page(db, client, max_new=3)
        assert first["created"] == 3 and first["pages"] <= 2, first
        assert db.query(Case).filter(Case.awb == newest).count() == 1
        again = ingest_ndr_page(db, client, max_new=3)
        assert again["created"] == 3 and db.query(Case).filter(Case.awb == newest).count() == 1


def test_the_schedule_opens_new_failures_and_leaves_the_backlog(tms_url):
    import httpx

    from app.reminders import ingest_ndr_page
    from app.security import parse_iso
    from app.tms import TmsClient
    client = TmsClient(httpx.post(f"{tms_url}/v1/sandbox/tenants", json={"name": "since"}).json()["api_key"])
    live = client.create_sandbox_ndr("COD_NOT_READY", "en", "After go-live").data
    with SessionLocal() as db:
        out = ingest_ndr_page(db, client, since=parse_iso(live["attempted_at"]))
        assert out["created"] == 1 and db.query(Case).filter(Case.awb == live["awb"]).count() == 1


def test_the_audit_finds_nothing_wrong_after_a_clean_booking(start):
    from app.auditor import run_audit
    from app.tms import TmsClient
    c = start().say("tomorrow morning", "yes")
    with SessionLocal() as db:
        out = run_audit(db, TmsClient(c.tenant["api_key"]), limit=5)
    assert (out["checked"], out["open"]) == (1, 0)


def test_the_break_demo_gets_what_it_shows(judge, ops_case):
    from app.security import chat_token
    judge.post(f"/api/chat/{chat_token(ops_case.id)}/messages", json={"text": "yes"})
    detail = judge.get(f"/api/ops/cases/{ops_case.id}").json()
    assert detail["tms_bookings"] == 1 and detail["outboxes"][0]["state"] == "verified" and detail["chat_url"]
    page = judge.get(f"/console/cases/{ops_case.id}").text
    for needed in ('id="fix-form"', 'data-do="fix"', "PROVED", "tomorrow morning"):
        assert needed in page
    assert any(c["id"] == ops_case.id for c in judge.get("/api/ops/cases").json()["cases"])


def test_a_status_tag_never_shares_a_name_with_a_layout_block():
    import re
    from pathlib import Path

    css = Path("app/static/style.css").read_text(encoding="utf8")
    tags = set(re.findall(r"\.tag\.([a-z]+)", css))
    blocks = set(re.findall(r"^\.([a-z]+)[^\n{]*\{[^}]*(?:display|height)", css, re.M))
    assert "mine" in tags and "desk" in blocks
    assert not tags & blocks


def test_buttons_set_their_own_text_colour_and_styles_carry_a_fresh_version(web):
    from pathlib import Path

    from app.web import ASSET_VERSION

    css = Path("app/static/style.css").read_text(encoding="utf8")
    assert "color: var(--ink)" in re.search(r"^\.btn \{[^}]*\}", css, re.M).group(0).replace("border-color", "")
    assert f"/static/style.css?v={ASSET_VERSION}" in web.get("/").text
