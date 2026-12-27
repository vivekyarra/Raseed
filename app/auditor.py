"""The auditor: compares our own records with the TMS, shipment by shipment.

It answers the question an ops head actually asks after a bad reschedule:
"is the TMS the way we think it is?" It never writes to the TMS. It only reads
shipments and timelines (paced by the shared TMS client) and records findings:

* duplicate    - the TMS timeline has more re-attempts than we have verified
                 decisions for (e.g. a vendor retried and the courier got the
                 same shipment twice)
* drift        - our latest verified decision no longer matches the shipment
                 (next attempt, address, payment mode, opt-out or status moved)
* unreceipted  - we claim a verified write but kept no read-back snapshot
* rto_reattempt- a re-attempt exists on the TMS after RTO_CONFIRMED
* opt_out_leak - a message or write happened after the customer's STOP

Findings are persisted per (tenant, AWB, type) so re-running is idempotent;
findings that no longer hold are resolved automatically.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import append_event, jdump, jload
from .models import AuditFinding, Case, Event, Message, OptOut, Outbox, Receipt
from .outbox import check_expected, derive_expected
from .security import get_logger, iso, utcnow
from .tms import TmsClient

log = get_logger()

_REATTEMPT_DETAIL = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s+(morning|afternoon|evening)\b", re.IGNORECASE)


def _parse_reattempt_detail(detail: Any) -> tuple[str | None, str | None]:
    m = _REATTEMPT_DETAIL.match(str(detail or ""))
    if not m:
        return None, None
    return m.group(1), m.group(2).lower()


def _timeline(ship: dict[str, Any]) -> list[dict[str, Any]]:
    tl = ship.get("timeline")
    return [e for e in tl if isinstance(e, dict)] if isinstance(tl, list) else []


def _timeline_base_len(cases: list[Case]) -> int:
    base = 0
    for c in cases:
        snap = jload(c.tms_snapshot_json, {}) or {}
        try:
            base = max(base, int(snap.get("timeline_base_len") or 0))
        except (TypeError, ValueError):
            continue
    return base


def check_shipment_alignment(
    db: Session,
    *,
    tenant_id: str,
    awb: str,
    cases: list[Case],
    outboxes: list[Outbox],
    ship: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return findings for one shipment given our rows and the TMS's current view."""
    findings: list[dict[str, Any]] = []
    tl = _timeline(ship)
    base_len = _timeline_base_len(cases)
    tail = tl[base_len:] if base_len and len(tl) >= base_len else tl
    verified = [o for o in outboxes if o.state == "verified"]
    by_action: dict[str, list[Outbox]] = defaultdict(list)
    for o in verified:
        by_action[o.action].append(o)
    for rows in by_action.values():
        rows.sort(key=lambda o: (o.verified_at or o.created_at, o.decision_no))

    # ---- unreceipted: a verified write with no independent read-back snapshot ----
    for o in verified:
        if not (o.snapshot_after_json or "").strip():
            findings.append(
                {
                    "type": "unreceipted",
                    "severity": "medium",
                    "summary": f"Verified {o.action} decision #{o.decision_no} has no read-back snapshot on file",
                    "detail": {"outbox_id": o.id, "action": o.action, "decision_no": o.decision_no},
                }
            )
    for c in cases:
        verified_case = [o for o in verified if o.case_id == c.id]
        if not verified_case:
            continue
        rec = db.execute(select(Receipt).where(Receipt.case_id == c.id)).scalar_one_or_none()
        if rec is None:
            findings.append(
                {
                    "type": "unreceipted",
                    "severity": "medium",
                    "summary": "Verified write exists but no receipt was generated for this case",
                    "detail": {"case_id": c.id, "outbox_id": verified_case[-1].id},
                }
            )

    # ---- duplicate: more re-attempts on the TMS timeline than verified decisions ----
    tms_reattempts: list[tuple[str | None, str | None, int]] = []
    for idx, ev in enumerate(tail):
        if str(ev.get("event") or "").upper() == "REATTEMPT_SCHEDULED":
            d, s = _parse_reattempt_detail(ev.get("detail"))
            tms_reattempts.append((d, s, idx))
    our_reattempts = by_action.get("reattempt", [])
    if len(tms_reattempts) > len(our_reattempts):
        extra = len(tms_reattempts) - len(our_reattempts)
        findings.append(
            {
                "type": "duplicate",
                "severity": "high",
                "summary": (
                    f"TMS timeline has {len(tms_reattempts)} re-attempt(s) but Raseed has "
                    f"{len(our_reattempts)} verified decision(s) - {extra} booking(s) not accounted for"
                ),
                "detail": {
                    "tms_reattempts": [{"date": d, "slot": s} for d, s, _ in tms_reattempts],
                    "verified_reattempts": [
                        {"date": jload(o.payload_json, {}).get("date"), "slot": jload(o.payload_json, {}).get("slot"), "outbox_id": o.id}
                        for o in our_reattempts
                    ],
                },
            }
        )
    elif len(our_reattempts) > len(tms_reattempts) and not any(
        str(ev.get("event") or "").upper() == "REATTEMPT_SCHEDULED" for ev in tl
    ) and our_reattempts:
        findings.append(
            {
                "type": "drift",
                "severity": "high",
                "summary": (
                    f"Raseed has {len(our_reattempts)} verified re-attempt(s) but the TMS timeline shows none"
                ),
                "detail": {
                    "verified_reattempts": [
                        {"date": jload(o.payload_json, {}).get("date"), "slot": jload(o.payload_json, {}).get("slot"), "outbox_id": o.id}
                        for o in our_reattempts
                    ],
                    "tms_timeline_events": [str(e.get("event")) for e in tl],
                },
            }
        )

    # ---- drift: every latest verified decision must still match the shipment ----
    latest: dict[str, Outbox] = {a: rows[-1] for a, rows in by_action.items() if rows}
    status = str(ship.get("status") or "").upper()
    skipped_actions: set[str] = set()

    # An RTO or STOP legitimately supersedes earlier delivery plans; do not call that drift.
    if "rto" in latest or status == "RTO_CONFIRMED":
        skipped_actions.update({"reattempt", "address", "prepaid"})
    if "opt_out" in latest or ship.get("opted_out"):
        skipped_actions.update({"reattempt"})

    for action, o in latest.items():
        if action in skipped_actions:
            continue
        payload = jload(o.payload_json, {}) or {}
        expected = jload(o.expected_json, {}) or derive_expected(action, payload)
        ok, why = check_expected(ship, action, expected)
        if ok:
            continue
        # A later verified action of another type is allowed to change the shipment.
        later = [x for x in verified if (x.verified_at or x.created_at) > (o.verified_at or o.created_at)]
        if action == "reattempt" and any(x.action == "reattempt" and (x.verified_at or x.created_at) > (o.verified_at or o.created_at) for x in later):
            continue
        # For address/prepaid the shipment is later re-attempted: status changes, address/payment must still hold.
        findings.append(
            {
                "type": "drift",
                "severity": "high",
                "summary": (
                    f"Our latest verified {action} decision (decision #{o.decision_no}) no longer matches the TMS: {why}"
                ),
                "detail": {
                    "action": action,
                    "outbox_id": o.id,
                    "decision_no": o.decision_no,
                    "expected": expected,
                    "tms_now": {
                        "status": ship.get("status"),
                        "next_attempt": ship.get("next_attempt"),
                        "address": ship.get("address"),
                        "payment_mode": ship.get("payment_mode"),
                        "opted_out": ship.get("opted_out"),
                    },
                },
            }
        )

    # ---- rto_reattempt: a booking after RTO_CONFIRMED ----
    rto_idx = next(
        (i for i, e in enumerate(tl) if str(e.get("event") or "").upper() == "RTO_CONFIRMED"),
        None,
    )
    reafter = [e for e in tl[rto_idx + 1 :] if str(e.get("event") or "").upper() == "REATTEMPT_SCHEDULED"] if rto_idx is not None else []
    if reafter or (status == "RTO_CONFIRMED" and ship.get("next_attempt")):
        findings.append(
            {
                "type": "rto_reattempt",
                "severity": "high",
                "summary": "TMS shows a re-attempt after RTO_CONFIRMED (TMS accepts it; Raseed blocks this locally)",
                "detail": {
                    "after_rto_events": [e for e in tl[rto_idx + 1 :]] if rto_idx is not None else [],
                    "next_attempt": ship.get("next_attempt"),
                },
            }
        )

    # ---- opt_out_leak: nothing may go out or be written after a STOP ----
    for c in cases:
        if not c.opt_out_flag and c.state != "opted_out":
            continue
        row = db.execute(select(OptOut).where(OptOut.case_id == c.id)).scalars().first()
        stop_at = row.created_at if row is not None else None
        if stop_at is None:
            ev = db.execute(
                select(Event).where(Event.case_id == c.id, Event.type == "opt_out").order_by(Event.created_at.asc()).limit(1)
            ).scalar_one_or_none()
            stop_at = ev.created_at if ev is not None else c.updated_at
        leaks: list[dict[str, Any]] = []
        for m in db.execute(
            select(Message).where(Message.case_id == c.id, Message.role.in_(("agent", "operator", "system")))
        ).scalars():
            if m.created_at and m.created_at > stop_at and (jload(m.meta_json, {}) or {}).get("kind") != "optout_notice":
                leaks.append({"type": "message", "message_id": m.id, "kind": (jload(m.meta_json, {}) or {}).get("kind"), "at": iso(m.created_at)})
        for o in outboxes:
            if o.action == "opt_out":
                continue
            if o.state in {"pending", "sent", "unknown"}:
                leaks.append({"type": "open_write", "outbox_id": o.id, "action": o.action, "state": o.state})
            elif o.verified_at and o.verified_at > stop_at:
                leaks.append({"type": "write_after_stop", "outbox_id": o.id, "action": o.action, "at": iso(o.verified_at)})
        if leaks:
            findings.append(
                {
                    "type": "opt_out_leak",
                    "severity": "high",
                    "summary": f"{len(leaks)} action(s) happened after the customer opted out",
                    "detail": {"case_id": c.id, "leaks": leaks},
                }
            )

    return findings


def _open_rows(db: Session, tenant_id: str) -> dict[tuple[str, str], AuditFinding]:
    rows = db.execute(
        select(AuditFinding).where(AuditFinding.tenant_id == tenant_id, AuditFinding.status == "open")
    ).scalars()
    return {(r.awb, r.type): r for r in rows}


def run_audit(
    db: Session,
    client: TmsClient,
    *,
    tenant_id: str | None = None,
    limit: int = 40,
    awbs: list[str] | None = None,
) -> dict[str, Any]:
    """Audit up to `limit` shipments known to us for this tenant. Reads only."""
    tenant_id = tenant_id or client.tenant_id
    if awbs is None:
        rows = list(
            db.execute(
                select(Outbox.awb)
                .where(Outbox.tenant_id == tenant_id)
                .group_by(Outbox.awb)
                .order_by(func.max(Outbox.created_at).desc())
                .limit(limit)
            ).scalars()
        )
        # Also include opted-out cases that never produced an outbox (e.g. TMS-side opt-out).
        extra = list(
            db.execute(
                select(Case.awb)
                .where(Case.tenant_id == tenant_id, Case.mode != "eval", Case.opt_out_flag.is_(True))
                .distinct()
                .limit(limit)
            ).scalars()
        )
        seen: list[str] = []
        for a in rows + extra:
            if a and a not in seen:
                seen.append(a)
        awbs = seen[:limit]

    started = utcnow()
    checked = 0
    errors: list[str] = []
    observed: set[tuple[str, str]] = set()
    checked_set: set[str] = set()
    new_count = 0
    updated_count = 0
    existing = _open_rows(db, tenant_id)

    for awb in awbs:
        res = client.get_shipment(awb)
        if not res.ok or not isinstance(res.data, dict):
            errors.append(f"{awb}: {res.error_text()[:80]}")
            continue
        ship = res.data
        checked += 1
        checked_set.add(awb)
        cases = list(
            db.execute(select(Case).where(Case.tenant_id == tenant_id, Case.awb == awb).order_by(Case.created_at.asc())).scalars()
        )
        outboxes = list(
            db.execute(select(Outbox).where(Outbox.tenant_id == tenant_id, Outbox.awb == awb).order_by(Outbox.created_at.asc())).scalars()
        )
        findings = check_shipment_alignment(db, tenant_id=tenant_id, awb=awb, cases=cases, outboxes=outboxes, ship=ship)
        # Collapse several findings of the same type on one shipment into one row.
        merged: dict[str, dict[str, Any]] = {}
        for f in findings:
            t = f["type"]
            if t not in merged:
                merged[t] = {
                    "type": t,
                    "severity": f.get("severity", "high"),
                    "summary": f["summary"],
                    "items": [f.get("detail") or {}],
                }
            else:
                merged[t]["items"].append(f.get("detail") or {})
                if f.get("severity") == "high":
                    merged[t]["severity"] = "high"
                if len(merged[t]["items"]) > 1:
                    base = merged[t]["summary"].split(" (")[0]
                    merged[t]["summary"] = f"{base} ({len(merged[t]['items'])} findings)"
        case_id = cases[-1].id if cases else None
        for t, f in merged.items():
            key = (awb, t)
            observed.add(key)
            detail = jdump({"items": f["items"], "checked_at": iso(started)})
            row = existing.get(key)
            if row is None:
                db.add(
                    AuditFinding(
                        tenant_id=tenant_id,
                        case_id=case_id,
                        awb=awb,
                        type=t,
                        severity=f["severity"],
                        summary=f["summary"],
                        detail_json=detail,
                        status="open",
                        created_at=started,
                    )
                )
                new_count += 1
                if case_id:
                    append_event(
                        db,
                        case_id,
                        "audit_finding",
                        f"Auditor flagged {t}: {f['summary']}",
                        awb=awb,
                        tenant_id=tenant_id,
                        actor="auditor",
                        finding_type=t,
                        severity=f["severity"],
                    )
            else:
                if row.summary != f["summary"] or row.severity != f["severity"]:
                    updated_count += 1
                row.summary = f["summary"]
                row.severity = f["severity"]
                row.detail_json = detail
                row.case_id = case_id or row.case_id

    # Auto-resolve findings that no longer hold (only for shipments we actually checked).
    resolved = 0
    for key, row in existing.items():
        if key in observed or row.awb not in checked_set:
            continue
        row.status = "resolved"
        row.resolved_at = utcnow()
        resolved += 1

    db.commit()
    by_type: dict[str, int] = defaultdict(int)
    for row in db.execute(
        select(AuditFinding).where(AuditFinding.tenant_id == tenant_id, AuditFinding.status == "open")
    ).scalars():
        by_type[row.type] += 1
    result = {
        "ok": True,
        "tenant_id": tenant_id,
        "checked": checked,
        "new": new_count,
        "updated": updated_count,
        "resolved": resolved,
        "open": sum(by_type.values()),
        "by_type": dict(by_type),
        "errors": errors[:10],
        "ran_at": iso(started),
    }
    log.info(
        "audit_run checked=%s new=%s resolved=%s open=%s",
        result["checked"],
        result["new"],
        result["resolved"],
        result["open"],
    )
    return result


def list_findings(db: Session, *, tenant_id: str | None = None, status: str = "open", limit: int = 200) -> list[AuditFinding]:
    q = select(AuditFinding).order_by(AuditFinding.created_at.desc()).limit(limit)
    if tenant_id:
        q = q.where(AuditFinding.tenant_id == tenant_id)
    if status in {"open", "resolved"}:
        q = q.where(AuditFinding.status == status)
    return list(db.execute(q).scalars())


def resolve_finding(db: Session, finding_id: str) -> bool:
    row = db.get(AuditFinding, finding_id)
    if row is None:
        return False
    row.status = "resolved"
    row.resolved_at = utcnow()
    db.commit()
    return True
