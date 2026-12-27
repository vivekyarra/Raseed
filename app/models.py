"""Database schema. Portable between SQLite (local/tests) and PostgreSQL (Neon)."""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from .security import utcnow


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex
    return f"{prefix}{raw}" if prefix else raw


class Base(DeclarativeBase):
    pass


class Case(Base):
    """One NDR rescue conversation. `mode` separates evaluator, ops and pilot tenants."""

    __tablename__ = "cases"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("c_"))
    mode: Mapped[str] = mapped_column(String(16), default="ops", index=True)  # eval | ops | pilot
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    tms_key_enc: Mapped[str] = mapped_column(Text, default="")

    awb: Mapped[str] = mapped_column(String(48), index=True)
    ndr_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    brand: Mapped[str | None] = mapped_column(String(80), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    courier_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ndr_attempted_at: Mapped[str | None] = mapped_column(String(40), nullable=True)

    language: Mapped[str] = mapped_column(String(16), default="en")
    customer_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    phone_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    address_json: Mapped[str] = mapped_column(Text, default="{}")
    city: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(12), nullable=True)
    cod_amount: Mapped[int] = mapped_column(Integer, default=0)
    payment_mode: Mapped[str] = mapped_column(String(28), default="COD")
    items_json: Mapped[str] = mapped_column(Text, default="[]")

    state: Mapped[str] = mapped_column(String(24), default="open", index=True)
    # open | needs_human | closed | opted_out | holdout
    closed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    human_hold: Mapped[bool] = mapped_column(Boolean, default=False)
    human_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    escalation_reason: Mapped[str | None] = mapped_column(String(160), nullable=True)

    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    reminder_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    handoff_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    first_inbound_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    proposal_json: Mapped[str] = mapped_column(Text, default="")
    draft_json: Mapped[str] = mapped_column(Text, default="")
    tms_snapshot_json: Mapped[str] = mapped_column(Text, default="")
    tms_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    opt_out_flag: Mapped[bool] = mapped_column(Boolean, default=False)

    holdout: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    pilot: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    source: Mapped[str] = mapped_column(String(24), default="ops")

    outbox: Mapped[list["Outbox"]] = relationship(back_populates="case", order_by="Outbox.created_at")
    messages: Mapped[list["Message"]] = relationship(back_populates="case", order_by="Message.created_at")

    __table_args__ = (
        Index("ix_cases_tenant_awb", "tenant_id", "awb"),
        Index("ix_cases_mode_state", "mode", "state"),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("m_"))
    case_id: Mapped[str] = mapped_column(String(48), ForeignKey("cases.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # customer | agent | operator | system | note
    text: Mapped[str] = mapped_column(Text)
    masked_text: Mapped[str] = mapped_column(Text, default="")
    language: Mapped[str] = mapped_column(String(16), default="en")
    channel: Mapped[str] = mapped_column(String(16), default="chat")
    author: Mapped[str | None] = mapped_column(String(64), nullable=True)
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    case: Mapped[Case] = relationship(back_populates="messages")


class Outbox(Base):
    """Durable decision + write. One row per customer decision; never reused for a new decision."""

    __tablename__ = "outbox"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("o_"))
    case_id: Mapped[str] = mapped_column(String(48), ForeignKey("cases.id", ondelete="CASCADE"), index=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    tms_key_enc: Mapped[str] = mapped_column(Text, default="")
    awb: Mapped[str] = mapped_column(String(48), index=True)

    action: Mapped[str] = mapped_column(String(24))  # reattempt | address | prepaid | rto | opt_out
    decision_no: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    expected_json: Mapped[str] = mapped_column(Text, default="{}")
    understood_json: Mapped[str] = mapped_column(Text, default="{}")
    readback_text: Mapped[str] = mapped_column(Text, default="")
    customer_yes_text: Mapped[str] = mapped_column(Text, default="")
    customer_word_text: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(16), default="agent")  # agent | ops | auditor | correction
    note: Mapped[str] = mapped_column(Text, default="")

    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # pending | sent | unknown | verified | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_json: Mapped[str] = mapped_column(Text, default="")
    snapshot_after_json: Mapped[str] = mapped_column(Text, default="")
    pending_reply_json: Mapped[str] = mapped_column(Text, default="")  # sent if recovered asynchronously
    lease_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    case: Mapped[Case] = relationship(back_populates="outbox")

    __table_args__ = (
        Index(
            "uq_outbox_one_open",
            "tenant_id",
            "awb",
            unique=True,
            sqlite_where=text("state IN ('pending','sent','unknown')"),
            postgresql_where=text("state IN ('pending','sent','unknown')"),
        ),
        Index("ix_outbox_case_created", "case_id", "created_at"),
    )


class Receipt(Base):
    __tablename__ = "receipts"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("r_"))
    case_id: Mapped[str] = mapped_column(String(48), ForeignKey("cases.id", ondelete="CASCADE"), unique=True, index=True)
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Event(Base):
    """Append-only case timeline shown to the desk and used by the receipt."""

    __tablename__ = "events"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("e_"))
    case_id: Mapped[str] = mapped_column(String(48), ForeignKey("cases.id", ondelete="CASCADE"), index=True)
    awb: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    type: Mapped[str] = mapped_column(String(48))
    summary: Mapped[str] = mapped_column(Text, default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    actor: Mapped[str] = mapped_column(String(48), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class TmsCall(Base):
    __tablename__ = "tms_calls"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("t_"))
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    key_hash: Mapped[str] = mapped_column(String(64), default="")
    method: Mapped[str] = mapped_column(String(8))
    path: Mapped[str] = mapped_column(String(240))
    status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class RateLimit(Base):
    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    window_start: Mapped[int] = mapped_column(Integer, default=0)
    count: Mapped[int] = mapped_column(Integer, default=0)


class OptOut(Base):
    __tablename__ = "opt_outs"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("x_"))
    scope: Mapped[str] = mapped_column(String(16))  # phone | shipment
    value: Mapped[str] = mapped_column(String(160))
    case_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (UniqueConstraint("scope", "value", name="uq_optout_scope_value"),)


class LLMUsage(Base):
    __tablename__ = "llm_usage"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("l_"))
    case_id: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    tenant_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(24))
    model: Mapped[str] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AuditFinding(Base):
    __tablename__ = "audit_findings"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("a_"))
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    case_id: Mapped[str | None] = mapped_column(String(48), nullable=True, index=True)
    awb: Mapped[str] = mapped_column(String(48), index=True)
    type: Mapped[str] = mapped_column(String(48))
    severity: Mapped[str] = mapped_column(String(12), default="high")
    summary: Mapped[str] = mapped_column(Text, default="")
    detail_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(12), default="open", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class EvalRun(Base):
    __tablename__ = "eval_runs"

    id: Mapped[str] = mapped_column(String(48), primary_key=True, default=lambda: new_id("v_"))
    name: Mapped[str] = mapped_column(String(80))
    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    accuracy: Mapped[float] = mapped_column(Float, default=0.0)
    cost_inr: Mapped[float] = mapped_column(Float, default=0.0)
    failures_json: Mapped[str] = mapped_column(Text, default="[]")
    notes: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
