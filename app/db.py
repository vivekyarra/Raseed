"""Database engine, sessions and tiny helpers shared by every module."""
from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import get_settings
from .models import Base, Event, Setting

_settings = get_settings()
_GUARDS: dict[str, threading.RLock] = {}
_GUARDS_LOCK = threading.Lock()
_connect_args = {"check_same_thread": False, "timeout": 30} if _settings.database_backend == "sqlite" else {}
engine: Engine = create_engine(
    _settings.sqlalchemy_url,
    connect_args=_connect_args,
    pool_pre_ping=True,
    future=True,
)

if _settings.database_backend == "sqlite":

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):  # pragma: no cover - driver hook
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False, future=True)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def case_guard(case_id: str) -> Iterator[None]:
    """Only one request at a time may work on a conversation, across every server.

    Two "yes" messages arriving together must not become two bookings. On Postgres this is
    an advisory lock held by its own transaction (safe with Neon's pooled connections). On
    SQLite there is one process, so a thread lock is enough.
    """
    with _GUARDS_LOCK:
        lock = _GUARDS.setdefault(case_id, threading.RLock())
    with lock:
        if _settings.database_backend != "postgresql":
            yield
            return
        key = int.from_bytes(hashlib.sha256(case_id.encode()).digest()[:8], "big", signed=True)
        with engine.connect() as conn, conn.begin():
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
            yield


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def jdump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def jload(value: Any, default: Any = None) -> Any:
    if value is None or value == "":
        return {} if default is None else default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {} if default is None else default


# ---------------------------------------------------------------------------
# Settings key/value store
# ---------------------------------------------------------------------------


def get_setting(db: Session, key: str, default: str = "") -> str:
    row = db.get(Setting, key)
    return row.value if row else default


def set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def append_event(
    db: Session,
    case_id: str,
    type_: str,
    summary: str = "",
    *,
    awb: str | None = None,
    tenant_id: str | None = None,
    actor: str = "system",
    **detail: Any,
) -> Event:
    ev = Event(
        case_id=case_id,
        awb=awb,
        tenant_id=tenant_id,
        type=type_,
        summary=summary,
        detail_json=jdump(detail),
        actor=actor,
    )
    db.add(ev)
    return ev
