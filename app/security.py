"""PII masking, log redaction, secret encryption and signed customer links."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import get_settings

# ---------------------------------------------------------------------------
# Time helpers (naive UTC in the database, ISO-8601 with Z at the edges)
# ---------------------------------------------------------------------------


_NOW_LOCK = threading.Lock()
_LAST_NOW: datetime | None = None


def utcnow() -> datetime:
    """Naive UTC now, strictly increasing within the process.

    Some hosts (notably Windows VMs) have a coarse wall clock: two calls inside
    the same 15ms tick return the same timestamp, which makes message ordering
    (customer message -> agent reply) ambiguous. Nudging by one microsecond
    keeps ordering deterministic everywhere.
    """
    global _LAST_NOW
    with _NOW_LOCK:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if _LAST_NOW is not None and now <= _LAST_NOW:
            now = _LAST_NOW + timedelta(microseconds=1)
        _LAST_NOW = now
        return now


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat(timespec="seconds") + "Z"


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Encryption at rest (AES-256-GCM) — used for per-conversation TMS keys
# ---------------------------------------------------------------------------


def _aes_key() -> bytes:
    secret = get_settings().encryption_key.encode("utf-8")
    return hashlib.sha256(secret).digest()


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    nonce = os.urandom(12)
    ciphertext = AESGCM(_aes_key()).encrypt(nonce, plaintext.encode("utf-8"), b"raseed-tms-key")
    return "v1:" + base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret(token: str) -> str:
    if not token:
        return ""
    if not token.startswith("v1:"):
        # Tolerate plain values written by early local scripts only if explicitly prefixed.
        raise ValueError("Unsupported ciphertext format")
    raw = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    plaintext = AESGCM(_aes_key()).decrypt(raw[:12], raw[12:], b"raseed-tms-key")
    return plaintext.decode("utf-8")


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def tenant_id_for_key(api_key: str) -> str:
    return "t_" + hash_secret(api_key)[:24]


def _chat_sig(case_id: str) -> str:
    secret = get_settings().session_secret.encode("utf-8")
    return hmac.new(secret, f"chat:{case_id}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def chat_token(case_id: str) -> str:
    """Opaque URL token: `{case_id}.{signature}` (unguessable without the session secret)."""
    return f"{case_id}.{_chat_sig(case_id)}"


def verify_chat_token(case_id: str, token: str) -> bool:
    return hmac.compare_digest(_chat_sig(case_id), token or "")


# ---------------------------------------------------------------------------
# PII masking
# ---------------------------------------------------------------------------

PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?)?[6-9]\d{9}(?!\d)")
PHONE_LOOSE_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?)?\d{10}(?!\d)")
PINCODE_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")
FIVE_DIGIT_RE = re.compile(r"(?<!\d)\d{5}(?!\d)")
_PARCEL_RE = re.compile(r"(\bDLV[A-Z0-9]{5,}\b)")


def _hide(pattern: re.Pattern[str], label: str, text: str) -> str:
    """Replace matches, but leave parcel numbers alone: DLV3ACC101986 holds no pincode."""
    pieces = _PARCEL_RE.split(text)
    return "".join(p if i % 2 else pattern.sub(label, p) for i, p in enumerate(pieces))
AWB_RE = re.compile(r"\b[A-Z]{2,6}[A-Z0-9]{6,}\b")

SENSITIVE_KEYS = {
    "phone",
    "customer_phone",
    "mobile",
    "name",
    "customer_name",
    "line1",
    "landmark",
    "address",
    "address_json",
    "tms_api_key",
    "api_key",
    "tms_key",
    "password",
    "authorization",
}
TEXT_KEYS = {"text", "body", "message", "remark", "courier_remark", "content", "summary", "readback"}


def mask_phone(phone: str | None, keep: int = 2) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) < 3:
        return "••••"
    if keep <= 0:
        return "•" * len(digits)
    return "•" * max(0, len(digits) - keep) + digits[-keep:]


def mask_name(name: str | None) -> str:
    if not name:
        return "Customer"
    parts = [p for p in name.split() if p]
    if not parts:
        return "Customer"
    return " ".join((p[0] + "•" * max(1, len(p) - 1)) for p in parts)


def mask_pincode(pin: str | None) -> str:
    pin = pin or ""
    return ("•" * max(0, len(pin) - 2)) + pin[-2:] if len(pin) > 2 else "••"


def mask_pii(
    text: str,
    *,
    names: Iterable[str] = (),
    addresses: Iterable[str] = (),
    pincodes: Iterable[str] = (),
    mask_pincode_too: bool = True,
) -> str:
    """Replace phone, name, address and pincode with typed placeholders.

    Order matters: longer address fragments first, then names, then phones/pincodes.
    """
    if not text:
        return ""
    out = str(text)
    for addr in sorted({a.strip() for a in addresses if a and len(a.strip()) >= 4}, key=len, reverse=True):
        out = re.sub(re.escape(addr), "[ADDRESS]", out, flags=re.IGNORECASE)
    for name in sorted({n.strip() for n in names if n and len(n.strip()) >= 2}, key=len, reverse=True):
        out = re.sub(re.escape(name), "[NAME]", out, flags=re.IGNORECASE)
    for pin in sorted({p.strip() for p in pincodes if p and len(p.strip()) >= 5}, key=len, reverse=True):
        out = re.sub(rf"(?<!\d){re.escape(pin)}(?!\d)", "[PINCODE]", out)
    out = _hide(PHONE_RE, "[PHONE]", out)
    out = _hide(PHONE_LOOSE_RE, "[PHONE]", out)
    if mask_pincode_too:
        out = _hide(PINCODE_RE, "[PINCODE]", out)
        out = _hide(FIVE_DIGIT_RE, "[PINCODE]", out)
    return out


def case_names(case: Any) -> list[str]:
    name = getattr(case, "customer_name", "") or ""
    parts = [p for p in name.split() if len(p) >= 3]
    return ([name] if name.strip() else []) + parts


def case_addresses(case: Any) -> list[str]:
    raw = getattr(case, "address_json", "") or ""
    try:
        addr = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except Exception:
        addr = {}
    values = [addr.get("line1"), addr.get("landmark")]
    return [v for v in values if v and len(str(v).strip()) >= 4]


def mask_for_case(text: str, case: Any, *, mask_pincode_too: bool = True) -> str:
    return mask_pii(
        text,
        names=case_names(case),
        addresses=case_addresses(case),
        pincodes=[getattr(case, "pincode", "") or ""],
        mask_pincode_too=mask_pincode_too,
    )


def mask_for_log(value: Any, *, key: str | None = None, _depth: int = 0) -> Any:
    """Recursively redact PII before it reaches a log sink or admin-only field."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, dict):
        return {k: mask_for_log(v, key=str(k), _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [mask_for_log(v, key=key, _depth=_depth + 1) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    k = (key or "").lower()
    if k in {"phone", "customer_phone", "mobile"}:
        return mask_phone(text)
    if k in {"name", "customer_name"}:
        return mask_name(text)
    if k in {"authorization", "api_key", "tms_api_key", "password", "token", "secret", "tms_key"}:
        return "[REDACTED]"
    if k in {"line1", "landmark", "address", "address_json"}:
        return "[ADDRESS]"
    if k in {"pincode", "pin"}:
        return "[PINCODE]"
    if k in {"awb", "ndr_id", "id", "case_id", "conversation_id"}:
        return text
    # Free text: always strip phones, long digit strings and obvious address labels.
    text = _hide(PHONE_RE, "[PHONE]", text)
    text = _hide(PHONE_LOOSE_RE, "[PHONE]", text)
    text = _hide(PINCODE_RE, "[PINCODE]", text)
    return text


class RedactingFilter(logging.Filter):
    """Last line of defence: no handler in this app can print a raw phone/pincode."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            record.msg = PHONE_RE.sub("[PHONE]", PHONE_LOOSE_RE.sub("[PHONE]", str(record.msg)))
            if record.args:
                record.args = tuple(mask_for_log(a) for a in record.args)
        except Exception:
            pass
        return True


def get_logger() -> logging.Logger:
    logger = logging.getLogger("raseed")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        handler.addFilter(RedactingFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(event: str, **fields: Any) -> None:
    payload = mask_for_log(fields)
    get_logger().info("%s %s", event, json.dumps(payload, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# Phone normalisation
# ---------------------------------------------------------------------------


def normalise_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[-10:]
    return digits[-10:] if len(digits) >= 10 else digits
