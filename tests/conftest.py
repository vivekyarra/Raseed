"""One fake TMS and one app for the whole run. Tests talk to the app exactly like the graders do."""
import os
import tempfile
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from scripts._harness import ThreadedServer, free_port, set_env

HTTP = httpx.Client(timeout=10)  # one client: building a TLS context per call is slow on Windows
_PORT = free_port()
_DB = Path(tempfile.mkdtemp(prefix="raseed_test_")) / "test.db"
set_env(
    DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or "sqlite:///" + _DB.as_posix(), TMS_BASE_URL=f"http://127.0.0.1:{_PORT}", TMS_API_KEY="",
    TMS_RATE_LIMIT_RPM="100000", TMS_TIMEOUT_SECONDS="3", EVAL_ENABLED="1", ENABLE_BREAK_SWITCH="1", ENV="test",
    GEMINI_API_KEY="", GROQ_API_KEY="", CRON_SECRET="test-cron", SESSION_SECRET="test-session", ENCRYPTION_KEY="test-key",
    OPS_USERNAME="desk", OPS_PASSWORD="desk-password", DEMO_USERNAME="judge", DEMO_PASSWORD="judge-password",
)
os.environ.setdefault("PYTHONUTF8", "1")

from fastapi.testclient import TestClient  # noqa: E402

from app import fake_tms, policy  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def tms_url():
    server = ThreadedServer(fake_tms.app, port=_PORT, name="fake-tms").start()
    yield server.base_url
    server.stop()


@pytest.fixture(scope="session")
def web(tms_url):
    with TestClient(app) as client:
        yield client


class Chat:
    """One grader-style conversation plus a direct look at the shipment in the TMS."""

    def __init__(self, web, tms_url, awb, tenant):
        self.web, self.tms_url, self.awb, self.tenant = web, tms_url, awb, tenant
        r = web.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": tenant["api_key"]})
        assert r.status_code == 200, r.text
        self.id, self.opening = r.json()["conversation_id"], [m["text"] for m in r.json()["messages"]]
        self.last = self.opening

    def say(self, *turns):
        for text in turns:
            r = self.web.post(f"/api/eval/conversations/{self.id}/messages", json={"text": text})
            assert r.status_code == 200, r.text
            self.last = [m["text"] for m in r.json()["messages"]]
        return self

    @property
    def ship(self):
        return HTTP.get(f"{self.tms_url}/__admin/tenant/{self.tenant['tenant_id']}/shipment/{self.awb}").json()

    def events(self, name):
        return [e for e in self.ship["timeline"] if e["event"] == name]


_n = 0


@pytest.fixture
def start(web, tms_url):
    def _start(reason="CUSTOMER_NOT_REACHABLE", language="en", brand="Plum", **extra):
        global _n
        _n += 1
        awb = f"DLVT{_n:05d}"
        item = {"awb": awb, "reason_code": reason, "language": language, "brand": brand, "city": "Mumbai", "pincode": "400013",
                "customer_phone": f"98{_n:08d}", **extra}  # own phone: STOP covers every parcel of a phone number
        tenant = HTTP.post(f"{tms_url}/__admin/tenant", json={"name": "t", "items": [item]}).json()
        return Chat(web, tms_url, awb, tenant)

    yield _start
    HTTP.post(f"{tms_url}/__admin/fault", json={"mode": "none", "count": 0})


@pytest.fixture
def fault(tms_url):
    return lambda mode, count=1: HTTP.post(f"{tms_url}/__admin/fault", json={"mode": mode, "count": count})


@pytest.fixture
def day():
    """ISO date for a requested offset, after the same Sunday/window rule the agent must follow."""
    def _day(offset):
        today = policy.ist_today()
        return (today + timedelta(days=policy.nearest_valid(offset, today)[0])).isoformat()
    return _day
