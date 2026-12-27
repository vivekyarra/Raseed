"""Dellivery TMS client.

Invariants:
* Every request is counted against a DB-backed, per-key fixed-window budget.
* Reads retry 429/5xx/network errors with backoff.
* Writes are sent once. 5xx/network/lost replies are returned as ambiguous so the
  outbox can read the shipment first and reuse the exact same Idempotency-Key.
* A 2xx is never trusted: the outbox always reads the shipment back.
"""
from __future__ import annotations

import hashlib
import random
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import text

from .config import get_settings
from .db import SessionLocal, get_setting, set_setting
from .models import TmsCall
from .security import get_logger, log_event, mask_for_log, tenant_id_for_key

log = get_logger()

_SSL_LOCK = threading.Lock()
_SSL_CONTEXT: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    """Load the CA bundle once. Creating a default SSL context costs ~0.7s on Windows
    and httpx would otherwise rebuild it for every request (several per message)."""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        with _SSL_LOCK:
            if _SSL_CONTEXT is None:
                try:
                    import certifi

                    _SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
                except Exception:  # pragma: no cover - fall back to the system store
                    _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


@dataclass
class TmsResult:
    ok: bool
    status: int | None
    data: Any = None
    error_code: str | None = None
    error_message: str | None = None
    network: bool = False
    attempts: int = 1
    injected: bool = False
    retry_after: float | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ambiguous(self) -> bool:
        """True when the server may or may not have applied a write."""
        return self.network or (self.status is not None and self.status >= 500)

    def error_text(self) -> str:
        parts = [p for p in (self.error_code, self.error_message) if p]
        return ": ".join(parts) if parts else ("network error" if self.network else "TMS error")


class TmsRateLimitWait(Exception):
    def __init__(self, wait_seconds: float):
        super().__init__(f"rate limit wait {wait_seconds:.1f}s")
        self.wait_seconds = wait_seconds


def _key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def acquire_rate_slot(api_key: str, limit_rpm: int | None = None, max_wait: float = 62.0) -> None:
    """Consume one request slot in the DB. Survives restarts and multiple instances.

    Waits for the next minute rather than failing: a slow booking beats a lost one.
    """
    settings = get_settings()
    limit = max(1, int(limit_rpm or settings.tms_rate_limit_rpm))
    key = _key_hash(api_key)
    waited = 0.0
    while True:
        now = time.time()
        ws = int(now // 60) * 60
        with SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    INSERT INTO rate_limits (key, window_start, count) VALUES (:key, :ws, 1)
                    ON CONFLICT (key) DO UPDATE SET
                      count = CASE WHEN rate_limits.window_start = :ws THEN rate_limits.count + 1 ELSE 1 END,
                      window_start = CASE WHEN rate_limits.window_start = :ws THEN rate_limits.window_start ELSE :ws END
                    RETURNING count, window_start
                    """
                ),
                {"key": key, "ws": ws},
            ).one()
            db.commit()
        if int(row.count) <= limit:
            return
        wait = max(0.05, ws + 60 - now + 0.05)
        if waited + wait > max_wait:
            raise TmsRateLimitWait(wait)
        time.sleep(wait)
        waited += wait


def _log_tms_call(
    tenant_id: str,
    api_key: str,
    method: str,
    path: str,
    status: int | None,
    duration_ms: int,
    attempt: int,
    error: str | None,
) -> None:
    safe_path = path
    if "/pincodes/" in safe_path:
        safe_path = safe_path.split("/pincodes/")[0] + "/pincodes/[PINCODE]"
    try:
        with SessionLocal() as db:
            db.add(
                TmsCall(
                    tenant_id=tenant_id,
                    key_hash=_key_hash(api_key)[:12],
                    method=method,
                    path=safe_path[:240],
                    status=status,
                    duration_ms=duration_ms,
                    attempt=attempt,
                    error=(error or "")[:500] or None,
                )
            )
            db.commit()
    except Exception:  # logging must never break a rescue
        log.warning("tms_call_log_failed")


def _parse_error(response: httpx.Response) -> tuple[str | None, str | None]:
    try:
        body = response.json()
    except Exception:
        return None, response.text[:300] or None
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("code")) if err.get("code") else None, str(err.get("message")) if err.get("message") else None
        if isinstance(err, str):
            return err, body.get("message")
        return body.get("code"), body.get("message")
    return None, None


def _retry_after_seconds(response: httpx.Response | None) -> float | None:
    if response is None:
        return None
    raw = response.headers.get("Retry-After") or response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


class TmsClient:
    def __init__(self, api_key: str, base_url: str | None = None, *, rate_limit_rpm: int | None = None):
        settings = get_settings()
        self.api_key = (api_key or "").strip()
        self.base_url = (base_url or settings.tms_base_url).rstrip("/")
        self.tenant_id = tenant_id_for_key(self.api_key)
        self.settings = settings
        self.rate_limit_rpm = rate_limit_rpm

    # -- fault switch ("Break it yourself") ---------------------------------
    def _consume_fault(self) -> tuple[str, str]:
        if not self.settings.enable_break_switch:
            return "none", ""
        with SessionLocal() as db:
            mode = get_setting(db, "break_mode", "none")
            armed = get_setting(db, "break_armed", "0") == "1"
            if armed and mode in {"drop_reply", "fail_503", "stale_200"}:
                set_setting(db, "break_armed", "0")
                db.commit()
                return mode, "break switch"
        return "none", ""

    # -- low-level ----------------------------------------------------------
    def _send(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        idem_key: str | None = None,
        attempt: int = 1,
    ) -> TmsResult:
        started = time.perf_counter()
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.api_key}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        try:
            with httpx.Client(
                timeout=self.settings.tms_timeout_seconds,
                follow_redirects=True,
                verify=_ssl_context(),
            ) as client:
                response = client.request(method, self.base_url + path, json=body, headers=headers)
            elapsed = int((time.perf_counter() - started) * 1000)
            data: Any = None
            if response.content:
                try:
                    data = response.json()
                except Exception:
                    data = {"raw": response.text[:500]}
            if response.status_code < 400:
                _log_tms_call(self.tenant_id, self.api_key, method, path, response.status_code, elapsed, attempt, None)
                return TmsResult(ok=True, status=response.status_code, data=data, attempts=attempt)
            code, message = _parse_error(response)
            err = f"{response.status_code} {code or ''} {message or ''}".strip()
            _log_tms_call(self.tenant_id, self.api_key, method, path, response.status_code, elapsed, attempt, err)
            return TmsResult(
                ok=False,
                status=response.status_code,
                data=data,
                error_code=code,
                error_message=message,
                retry_after=_retry_after_seconds(response),
                headers=dict(response.headers),
                attempts=attempt,
            )
        except httpx.HTTPError as exc:
            elapsed = int((time.perf_counter() - started) * 1000)
            err = f"{type(exc).__name__}: {exc}"
            _log_tms_call(self.tenant_id, self.api_key, method, path, None, elapsed, attempt, err)
            return TmsResult(
                ok=False,
                status=None,
                network=True,
                error_code="NETWORK_ERROR",
                error_message=type(exc).__name__,
                attempts=attempt,
            )

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        idem_key: str | None = None,
        retry: bool = True,
        max_attempts: int | None = None,
        fault_eligible: bool = False,
    ) -> TmsResult:
        """Rate-limited request. Reads retry; writes pass retry=False (single send)."""
        if not self.api_key:
            return TmsResult(ok=False, status=None, error_code="NO_TMS_KEY", error_message="TMS key is not configured")
        attempts_allowed = max_attempts or (self.settings.tms_max_retries if retry else 1)
        last: TmsResult | None = None
        attempt = 0
        while attempt < attempts_allowed:
            attempt += 1
            # Fault switch applies to the next eligible write only.
            if fault_eligible and attempt == 1:
                mode, note = self._consume_fault()
                if mode == "fail_503":
                    return TmsResult(
                        ok=False,
                        status=503,
                        error_code="INJECTED_503",
                        error_message="Break-it switch: reply failed before reaching TMS",
                        injected=True,
                        attempts=attempt,
                    )
                if mode == "stale_200":
                    return TmsResult(
                        ok=True,
                        status=200,
                        data={"awb": path.split("/")[3] if path.count("/") >= 4 else "", "status": "STALE", "injected": True},
                        injected=True,
                        attempts=attempt,
                    )
                if mode == "drop_reply":
                    try:
                        acquire_rate_slot(self.api_key, self.rate_limit_rpm)
                    except TmsRateLimitWait as exc:
                        return TmsResult(ok=False, status=429, error_code="RATE_LIMITED", error_message=str(exc), attempts=attempt)
                    # Send the write to the real TMS, then lose the reply on the way back.
                    real = self._send(method, path, body, idem_key=idem_key, attempt=attempt)
                    log_event("injected_drop_reply", path=path, real_status=real.status)
                    return TmsResult(
                        ok=False,
                        status=None,
                        network=True,
                        error_code="INJECTED_DROPPED_REPLY",
                        error_message="Break-it switch: TMS reply was dropped mid-write",
                        injected=True,
                        attempts=attempt,
                    )
            try:
                acquire_rate_slot(self.api_key, self.rate_limit_rpm)
            except TmsRateLimitWait as exc:
                return TmsResult(
                    ok=False,
                    status=429,
                    error_code="RATE_LIMITED",
                    error_message=f"Local rate budget exhausted; next slot in {exc.wait_seconds:.1f}s",
                    retry_after=exc.wait_seconds,
                    attempts=attempt,
                )
            result = self._send(method, path, body, idem_key=idem_key, attempt=attempt)
            result.attempts = attempt
            last = result
            if result.ok:
                return result
            if not retry:
                return result
            if result.status == 429:
                wait = result.retry_after if result.retry_after is not None and result.retry_after <= 62 else min(20.0, 2.0**attempt)
                time.sleep(max(0.2, wait) + random.uniform(0, 0.15))
                continue
            if result.status is not None and result.status >= 500:
                time.sleep(min(8.0, 0.25 * (2 ** (attempt - 1))) + random.uniform(0, 0.15))
                continue
            if result.network:
                time.sleep(min(8.0, 0.25 * (2 ** (attempt - 1))) + random.uniform(0, 0.15))
                continue
            # 4xx (other than 429): definitive, never retry.
            return result
        return last or TmsResult(ok=False, status=None, error_code="NO_ATTEMPT")

    # -- convenience endpoints ---------------------------------------------
    def get_shipment(self, awb: str) -> TmsResult:
        return self.request("GET", f"/v1/shipments/{awb}")

    def get_ndr_by_awb(self, awb: str) -> TmsResult:
        return self.request("GET", "/v1/ndr?" + urlencode({"awb": awb}))

    def get_ndr_page(self, status: str = "open", page: int = 1, per_page: int = 50) -> TmsResult:
        return self.request("GET", "/v1/ndr?" + urlencode({"status": status, "page": page, "per_page": per_page}))

    def get_pincode(self, pincode: str) -> TmsResult:
        return self.request("GET", f"/v1/pincodes/{pincode}")

    def pincode_serviceable(self, pincode: str) -> tuple[bool | None, str | None]:
        """Returns (serviceable, error). None means the TMS could not be asked."""
        result = self.get_pincode(pincode)
        if not result.ok or not isinstance(result.data, dict):
            return None, result.error_text()
        return bool(result.data.get("serviceable")), None

    def create_sandbox_ndr(self, reason_code: str, language: str = "en", customer_name: str = "Test Customer") -> TmsResult:
        return self.request(
            "POST",
            "/v1/sandbox/ndr",
            {"reason_code": reason_code, "language": language, "customer_name": customer_name},
            retry=False,
        )

    def write_once(self, method: str, path: str, body: Any, idempotency_key: str, *, fault_eligible: bool = True) -> TmsResult:
        """One application attempt. 429 is waited out and retried because it was not accepted."""
        if not self.api_key:
            return TmsResult(ok=False, status=None, error_code="NO_TMS_KEY", error_message="TMS key is not configured")
        attempts = 0
        while attempts < 3:
            attempts += 1
            result = self.request(
                method,
                path,
                body,
                idem_key=idempotency_key,
                retry=False,
                fault_eligible=fault_eligible and attempts == 1,
            )
            result.attempts = attempts
            if result.status != 429:
                return result
            wait = result.retry_after if result.retry_after and result.retry_after <= 62 else 2.0
            time.sleep(max(0.2, wait) + random.uniform(0, 0.15))
        return result


def tms_for_case(case: Any) -> TmsClient:
    from .security import decrypt_secret

    return TmsClient(decrypt_secret(case.tms_key_enc or ""))


def register_route_helpers() -> None:  # pragma: no cover - tiny convenience for docs
    log.debug("tms helpers %s", mask_for_log({"ok": True}))
