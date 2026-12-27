"""The two grader endpoints. No login; switched on with EVAL_ENABLED."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .conversation import StartError, handle_inbound, start_conversation
from .models import Case, Message
from .security import get_logger
from .tms import TmsRateLimitWait
from .web import get_db

log = get_logger()
router = APIRouter()


class EvalStartIn(BaseModel):
    awb: str = Field(default="", max_length=120)
    tms_api_key: str = Field(default="", max_length=240)


class EvalMessageIn(BaseModel):
    text: str = Field(default="", max_length=4000)


def _eval_enabled_or_404() -> None:
    if not get_settings().eval_enabled:
        raise HTTPException(status_code=404, detail="Not Found")


def _agent_messages(db: Session, case_id: str) -> list[Message]:
    return list(
        db.execute(
            select(Message)
            .where(Message.case_id == case_id, Message.role.in_(("agent", "operator", "system")))
            .order_by(Message.created_at.asc(), Message.id.asc())
        ).scalars()
    )


def _where(exc: BaseException) -> str:
    """File and line of an error. Never the message, which could quote a customer."""
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    return f"{Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}" if tb else "?"


@router.post("/api/eval/conversations")
def eval_start(payload: EvalStartIn, db: Session = Depends(get_db)) -> JSONResponse:
    _eval_enabled_or_404()
    awb = (payload.awb or "").strip()
    key = (payload.tms_api_key or "").strip()
    if not awb or not key:
        raise HTTPException(status_code=422, detail="awb and tms_api_key are required")
    if len(awb) > 80 or len(key) > 200:
        raise HTTPException(status_code=422, detail="awb or tms_api_key is too long")
    try:
        case = start_conversation(db, awb=awb, mode="eval", api_key=key, source="eval")
    except StartError as exc:
        if exc.status_code >= 500:
            log.warning("eval_start_upstream_failed awb=%s status=%s", awb, exc.status_code)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; retry shortly.")
    except Exception as exc:
        log.warning("eval_start_failed error=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not start the conversation.")
    msgs = _agent_messages(db, case.id)
    return JSONResponse({"conversation_id": case.id, "messages": [{"text": m.text} for m in msgs]})


@router.post("/api/eval/conversations/{conversation_id}/messages")
def eval_message(conversation_id: str, payload: EvalMessageIn, db: Session = Depends(get_db)) -> JSONResponse:
    _eval_enabled_or_404()
    cid = (conversation_id or "").strip()
    if not re.fullmatch(r"c_[A-Za-z0-9]{6,44}", cid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    case = db.get(Case, cid)
    if case is None or case.mode != "eval":
        # Ops/pilot conversations are never reachable through the evaluator routes.
        raise HTTPException(status_code=404, detail="Conversation not found")
    text = payload.text if isinstance(payload.text, str) else ""
    if len(text) > 4000:
        raise HTTPException(status_code=422, detail="Message is too long")
    try:
        replies_out = handle_inbound(db, case, text, channel="chat")
    except TmsRateLimitWait:
        raise HTTPException(status_code=503, detail="The TMS rate budget is busy; retry shortly.")
    except Exception as exc:
        db.rollback()
        log.warning("eval_message_failed case=%s error=%s at=%s", cid, type(exc).__name__, _where(exc))
        raise HTTPException(status_code=500, detail="Could not process the message.")
    return JSONResponse({"messages": [{"text": m.text} for m in replies_out]})
