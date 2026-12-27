"""Optional model reader for unclear messages.

Rules always run first. This module is only reached when the rules cannot read a
message, it never receives raw phone/name/address/pincode text, and its output
is treated as an untrusted structured hint: code validates every field and still
decides the next step. Failures return None so a chat never breaks.
"""
from __future__ import annotations

import json
import re
from datetime import date

import httpx

from .config import get_settings
from .db import SessionLocal
from .models import LLMUsage
from .nlu import Reading, parse_day, parse_slot, detect_language
from .policy import SLOTS
from .security import case_addresses, case_names, get_logger, mask_pii

log = get_logger()

_ALLOWED_INTENTS = {
    "reattempt", "prepaid", "rto", "no_promise", "off_topic", "no_return", "unknown", "modify",
}
_ALLOWED_LANGS = {"en", "hinglish", "hi", "ta"}

_SYSTEM = (
    "You read one short customer message for an Indian parcel delivery desk. "
    "The text has been masked: [NAME], [PHONE], [ADDRESS] and [PINCODE] are placeholders. "
    "Do not answer the customer and do not give advice. Return ONLY a JSON object with keys: "
    "intent, day_offset, slot, language. "
    "intent must be one of: reattempt, prepaid, rto, no_promise, off_topic, no_return, unknown, modify. "
    "Use reattempt when the customer wants a delivery attempt on a day or time window; "
    "prepaid when they ask to pay online/UPI/link because they lack cash; "
    "rto when they refuse/cancel/return the parcel; "
    "no_promise when they ask for a discount, refund, free delivery or make delivery conditional on one; "
    "off_topic for anything unrelated to this delivery; "
    "no_return when they say not to send it back; modify when they change an earlier instruction; "
    "unknown if not clear. "
    "day_offset is 0 for today, 1 for tomorrow, 2 for day after tomorrow, or an integer number of days from today; null if no day is mentioned. "
    "slot is morning, afternoon, evening or null. language is en, hinglish, hi or ta. Never include anything else."
)


def _cost_inr(input_tokens: int, output_tokens: int) -> float:
    s = get_settings()
    usd = (input_tokens / 1_000_000.0) * s.llm_input_usd_per_m + (output_tokens / 1_000_000.0) * s.llm_output_usd_per_m
    return round(usd * s.usd_inr, 6)


def _record_usage(
    case_id: str | None,
    tenant_id: str | None,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    ok: bool,
    error: str | None = None,
) -> None:
    try:
        with SessionLocal() as db:
            db.add(
                LLMUsage(
                    case_id=case_id,
                    tenant_id=tenant_id,
                    provider=provider,
                    model=model,
                    input_tokens=max(0, int(input_tokens or 0)),
                    output_tokens=max(0, int(output_tokens or 0)),
                    cost_inr=_cost_inr(int(input_tokens or 0), int(output_tokens or 0)),
                    ok=ok,
                    error=(error or "")[:500] or None,
                )
            )
            db.commit()
    except Exception:  # never break a chat for accounting
        log.warning("llm_usage_record_failed")


def configured_provider() -> tuple[str, str] | None:
    s = get_settings()
    if s.gemini_api_key:
        return "gemini", s.gemini_model
    if s.groq_api_key:
        return "groq", s.groq_model
    return None


def _call_gemini(text: str, model: str) -> tuple[str | None, int, int, str | None]:
    s = get_settings()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "systemInstruction": {"parts": [{"text": _SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 160, "responseMimeType": "application/json"},
    }
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(url, headers={"x-goog-api-key": s.gemini_api_key, "Content-Type": "application/json"}, json=body)
        data = resp.json() if resp.content else {}
        if resp.status_code >= 400:
            return None, 0, 0, f"gemini {resp.status_code}: {str(data)[:160]}"
        candidates = data.get("candidates") or []
        parts = (((candidates[0] if candidates else {}).get("content") or {}).get("parts")) or []
        out = "".join(str(p.get("text") or "") for p in parts)
        usage = data.get("usageMetadata") or {}
        return out, int(usage.get("promptTokenCount") or 0), int(usage.get("candidatesTokenCount") or 0), None
    except Exception as exc:  # network/timeout/malformed
        return None, 0, 0, f"gemini error: {type(exc).__name__}"


def _call_groq(text: str, model: str) -> tuple[str | None, int, int, str | None]:
    s = get_settings()
    url = "https://api.groq.com/openai/v1/chat/completions"
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 160,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": text}],
    }
    try:
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(url, headers={"Authorization": f"Bearer {s.groq_api_key}", "Content-Type": "application/json"}, json=body)
        data = resp.json() if resp.content else {}
        if resp.status_code >= 400:
            return None, 0, 0, f"groq {resp.status_code}: {str(data)[:160]}"
        out = (((data.get("choices") or [{}])[0].get("message") or {}).get("content")) or ""
        usage = data.get("usage") or {}
        return out, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0), None
    except Exception as exc:
        return None, 0, 0, f"groq error: {type(exc).__name__}"


def _json_from_text(raw: str | None) -> dict | None:
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL)
    try:
        value = json.loads(cleaned)
        return value if isinstance(value, dict) else None
    except Exception:
        m = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not m:
            return None
        try:
            value = json.loads(m.group(0))
            return value if isinstance(value, dict) else None
        except Exception:
            return None


def llm_read(case, text: str, *, today: date, default_language: str = "en") -> Reading | None:
    """Read an unclear message with the configured provider. Returns None if unavailable."""
    provider_model = configured_provider()
    if not provider_model or not (text or "").strip():
        return None
    # Address-containing messages never go to a model. Parse and route locally.
    from .address import parse_address_message
    from .nlu import has_address_cue

    if has_address_cue(text) or parse_address_message(text).has_any:
        return None
    masked = mask_pii(
        text,
        names=case_names(case),
        addresses=case_addresses(case),
        pincodes=[getattr(case, "pincode", "") or ""],
    )
    # Never send more than a short customer message; strip anything digit-dense that survived.
    masked = re.sub(r"\d{6,}", "[NUMBER]", masked)[:600]
    provider, model = provider_model
    if provider == "gemini":
        raw, in_tok, out_tok, err = _call_gemini(masked, model)
    else:
        raw, in_tok, out_tok, err = _call_groq(masked, model)
    _record_usage(getattr(case, "id", None), getattr(case, "tenant_id", None), provider, model, in_tok, out_tok, err is None, err)
    if err:
        log.warning("llm_read_failed provider=%s error=%s", provider, err[:120])
        return None
    data = _json_from_text(raw)
    if not data:
        return None
    intent = str(data.get("intent") or "unknown").lower().strip()
    if intent not in _ALLOWED_INTENTS:
        intent = "unknown"
    r = Reading(intent=intent, source="llm", confidence=0.6, language=default_language)
    lang = str(data.get("language") or "").lower()
    if lang in _ALLOWED_LANGS:
        r.language = lang
    elif text:
        r.language = detect_language(text, default=default_language)
    day_off = data.get("day_offset")
    if isinstance(day_off, (int, float)) and not isinstance(day_off, bool):
        off = int(day_off)
        if 0 <= off <= 14:
            r.day_offset = off
            r.day_requested = off
            r.day_mentioned = True
    elif isinstance(day_off, str) and day_off.strip().isdigit():
        r.day_offset = int(day_off.strip())
        r.day_requested = r.day_offset
        r.day_mentioned = True
    else:
        # If the model identified a day only via text fields, fall back to our parser.
        d = parse_day(text, today)
        if d.day_mentioned:
            r.day_offset = d.day_offset
            r.day_requested = d.day_requested
            r.day_adjusted = d.day_adjusted
            r.day_negated = d.day_negated
            r.day_mentioned = True
    slot = str(data.get("slot") or "").lower().strip()
    if slot in SLOTS:
        r.slot = slot
        r.slots_mentioned = [slot]
    else:
        s = parse_slot(text)
        r.slot = s.slot
        r.slots_mentioned = s.slots_mentioned
        r.slots_negated = s.slots_negated
        r.slot_negated = s.slot_negated
    return r
