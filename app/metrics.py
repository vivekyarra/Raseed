"""Honest rescue numbers.

Agreed, booked and delivered are kept apart on purpose:

* agreed   - the customer said yes to a read-back (a decision exists)
* booked   - a re-attempt write exists AND the TMS read-back matched it
* rescued  - same as booked. Only a verified re-attempt is a rescue.
             An address fix or a prepaid switch that never got a slot booked
             is reported as "fixed, not booked" and is NOT counted as rescued.
* delivered- not measurable in the sandbox (it never reports delivery), so we
             show that explicitly instead of inventing a number.

Costs come from logged real token usage at the configured list price, plus a
per-contact ops cost assumption for the human queue. Every number on the
console is computed here so it can be reproduced from the database.
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import AuditFinding, Case, LLMUsage, Message, Outbox

DELIVERED_NOTE = "not measurable in sandbox: the TMS never reports delivery"


def _median(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return round(float(statistics.median(vals)), 1)


def _case_facts(
    case: Case,
    outboxes: list[Outbox],
    outbound_count: int,
    inbound_count: int,
) -> dict[str, Any]:
    confirmed = [
        o
        for o in outboxes
        if o.action != "opt_out" and (o.customer_yes_text or o.source in {"agent", "ops", "correction"})
    ]
    booked = any(o.action == "reattempt" and o.state == "verified" for o in outboxes)
    address_fixed = any(o.action == "address" and o.state == "verified" for o in outboxes)
    prepaid_fixed = any(o.action == "prepaid" and o.state == "verified" for o in outboxes)
    rto_confirmed = any(o.action == "rto" and o.state == "verified" for o in outboxes)
    failed = any(o.action != "opt_out" and o.state == "failed" for o in outboxes)
    has_open_write = any(o.state in {"pending", "sent", "unknown"} for o in outboxes)
    opted_out = bool(case.opt_out_flag or case.state == "opted_out")
    needs_human = bool(case.needs_human or case.state == "needs_human")
    closed_polite = bool(case.state == "closed" and case.closed_reason == "polite")
    waiting = bool(case.state == "open" and not booked and not rto_confirmed and not opted_out and not needs_human)

    first_inbound_min = None
    if case.first_inbound_at is not None:
        delta = (case.first_inbound_at - case.created_at).total_seconds() / 60.0
        if delta >= 0:
            first_inbound_min = delta
    resolution_min = None
    if case.resolved_at is not None:
        delta = (case.resolved_at - case.created_at).total_seconds() / 60.0
        if delta >= 0:
            resolution_min = delta

    return {
        "id": case.id,
        "awb": case.awb,
        "brand": case.brand,
        "reason_code": case.reason_code,
        "language": case.language,
        "state": case.state,
        "closed_reason": case.closed_reason,
        "holdout": bool(case.holdout),
        "pilot": bool(case.pilot),
        "contacted": outbound_count > 0,
        "replied": inbound_count > 0,
        "agreed": bool(confirmed),
        "booked": booked,
        "rescued": booked,  # only a verified re-attempt is a rescue
        "address_fixed": address_fixed,
        "prepaid_fixed": prepaid_fixed,
        "fixed_not_booked": (address_fixed or prepaid_fixed) and not booked,
        "rto_confirmed": rto_confirmed,
        "failed_write": failed,
        "open_write": has_open_write,
        "opted_out": opted_out,
        "needs_human": needs_human,
        "closed_polite": closed_polite,
        "waiting": waiting,
        "first_inbound_min": first_inbound_min,
        "resolution_min": resolution_min,
        "created_at": case.created_at,
        "outbound_count": outbound_count,
        "inbound_count": inbound_count,
    }


def _load_scope(db: Session, *, modes: tuple[str, ...], tenant_id: str | None) -> list[Case]:
    q = select(Case).where(Case.mode.in_(modes)).order_by(Case.created_at.asc())
    if tenant_id:
        q = q.where(Case.tenant_id == tenant_id)
    return list(db.execute(q).scalars())


def _facts_for_cases(db: Session, cases: list[Case], *, include_holdout: bool = True) -> list[dict[str, Any]]:
    if not cases:
        return []
    ids = [c.id for c in cases]
    outboxes: dict[str, list[Outbox]] = defaultdict(list)
    for o in db.execute(select(Outbox).where(Outbox.case_id.in_(ids)).order_by(Outbox.created_at.asc())).scalars():
        outboxes[o.case_id].append(o)
    outbound: dict[str, int] = defaultdict(int)
    inbound: dict[str, int] = defaultdict(int)
    for case_id, role in db.execute(
        select(Message.case_id, Message.role).where(Message.case_id.in_(ids))
    ).all():
        if role in {"agent", "operator"}:
            outbound[case_id] += 1
        elif role == "customer":
            inbound[case_id] += 1
    facts = [_case_facts(c, outboxes.get(c.id, []), outbound.get(c.id, 0), inbound.get(c.id, 0)) for c in cases]
    if not include_holdout:
        facts = [f for f in facts if not f["holdout"]]
    return facts


def _summarise(facts: list[dict[str, Any]], *, costs: dict[str, Any] | None = None) -> dict[str, Any]:
    n = len(facts)
    counts = {
        "opened": n,
        "contacted": sum(1 for f in facts if f["contacted"]),
        "replied": sum(1 for f in facts if f["replied"]),
        "agreed": sum(1 for f in facts if f["agreed"]),
        "booked": sum(1 for f in facts if f["booked"]),
        "rescued": sum(1 for f in facts if f["rescued"]),
        "address_fixed": sum(1 for f in facts if f["address_fixed"]),
        "prepaid_fixed": sum(1 for f in facts if f["prepaid_fixed"]),
        "fixed_not_booked": sum(1 for f in facts if f["fixed_not_booked"]),
        "rto_confirmed": sum(1 for f in facts if f["rto_confirmed"]),
        "opted_out": sum(1 for f in facts if f["opted_out"]),
        "needs_human": sum(1 for f in facts if f["needs_human"]),
        "closed_polite": sum(1 for f in facts if f["closed_polite"]),
        "waiting": sum(1 for f in facts if f["waiting"]),
        "failed_write": sum(1 for f in facts if f["failed_write"]),
        "open_write": sum(1 for f in facts if f["open_write"]),
        "holdout": sum(1 for f in facts if f["holdout"]),
    }
    contacted = counts["contacted"]
    rates = {
        "reply_rate": round(counts["replied"] / contacted, 4) if contacted else None,
        "rescue_rate_contacted": round(counts["rescued"] / contacted, 4) if contacted else None,
        "rescue_rate_opened": round(counts["rescued"] / n, 4) if n else None,
    }
    median_response_min = _median([f["first_inbound_min"] for f in facts if f["first_inbound_min"] is not None])
    median_resolution_min = _median([f["resolution_min"] for f in facts if f["resolution_min"] is not None])
    rescued = counts["rescued"]
    cost_block: dict[str, Any] = {}
    if costs is not None:
        llm_cost = round(float(costs.get("llm_cost_inr") or 0.0), 4)
        ops_cost = round(float(costs.get("ops_cost_inr") or 0.0), 4)
        total_cost = round(llm_cost + ops_cost, 4)
        cost_block = {
            "llm_cost_inr": llm_cost,
            "ops_cost_inr": ops_cost,
            "total_cost_inr": total_cost,
            "llm_cost_per_rescue_inr": round(llm_cost / rescued, 2) if rescued else None,
            "cost_per_rescue_inr": round(total_cost / rescued, 2) if rescued else None,
            "cost_limit_inr": 10.0,
            "within_cost_limit": (total_cost / rescued) <= 10.0 if rescued else None,
            "llm_input_tokens": int(costs.get("input_tokens") or 0),
            "llm_output_tokens": int(costs.get("output_tokens") or 0),
            "llm_calls": int(costs.get("llm_calls") or 0),
            "llm_errors": int(costs.get("llm_errors") or 0),
            "llm_provider": costs.get("provider") or "rules only",
        }
    by_reason: dict[str, dict[str, int]] = {}
    for f in facts:
        key = f["reason_code"] or "UNKNOWN"
        row = by_reason.setdefault(key, {"opened": 0, "contacted": 0, "booked": 0, "rto": 0, "opted_out": 0, "needs_human": 0})
        row["opened"] += 1
        row["contacted"] += 1 if f["contacted"] else 0
        row["booked"] += 1 if f["booked"] else 0
        row["rto"] += 1 if f["rto_confirmed"] else 0
        row["opted_out"] += 1 if f["opted_out"] else 0
        row["needs_human"] += 1 if f["needs_human"] else 0
    return {
        "counts": counts,
        "rates": rates,
        "median_response_min": median_response_min,
        "median_resolution_min": median_resolution_min,
        "delivered": None,
        "delivered_note": DELIVERED_NOTE,
        "cost": cost_block,
        "by_reason": by_reason,
    }


def _cost_summary(db: Session, facts: list[dict[str, Any]], *, ops_cost_per_contact: float) -> dict[str, Any]:
    s = get_settings()
    ids = [f["id"] for f in facts]
    llm_cost = 0.0
    in_tok = 0
    out_tok = 0
    calls = 0
    errors = 0
    if ids:
        rows = list(db.execute(select(LLMUsage).where(LLMUsage.case_id.in_(ids))).scalars())
        for r in rows:
            calls += 1
            in_tok += int(r.input_tokens or 0)
            out_tok += int(r.output_tokens or 0)
            if r.ok:
                llm_cost += float(r.cost_inr or 0.0)
            else:
                errors += 1
    contacted = sum(1 for f in facts if f["contacted"])
    provider = "rules only"
    if s.gemini_api_key:
        provider = f"Gemini {s.gemini_model}"
    elif s.groq_api_key:
        provider = f"Groq {s.groq_model}"
    return {
        "llm_cost_inr": llm_cost,
        "ops_cost_inr": contacted * float(ops_cost_per_contact),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "llm_calls": calls,
        "llm_errors": errors,
        "provider": provider,
    }


def compute_metrics(
    db: Session,
    *,
    mode: str = "ops",
    tenant_id: str | None = None,
    include_holdout: bool = False,
) -> dict[str, Any]:
    """Metrics for one console mode. Eval conversations are never included."""
    s = get_settings()
    modes = ("ops", "pilot") if mode == "all" else (mode,)
    cases = _load_scope(db, modes=modes, tenant_id=tenant_id)
    facts = _facts_for_cases(db, cases, include_holdout=include_holdout)
    costs = _cost_summary(db, facts, ops_cost_per_contact=s.ops_cost_per_contact_inr)
    out = _summarise(facts, costs=costs)
    out["mode"] = mode
    out["excludes"] = "eval conversations" + ("" if include_holdout else " and holdout cases")
    return out


def compute_pilot(db: Session, *, tenant_id: str | None = None) -> dict[str, Any]:
    """Week-1 pilot view: treatment vs holdout, baseline/target RTO, rupees saved after costs."""
    s = get_settings()
    cases = _load_scope(db, modes=("pilot",), tenant_id=tenant_id)
    all_facts = _facts_for_cases(db, cases, include_holdout=True)
    treatment = [f for f in all_facts if not f["holdout"]]
    holdout = [f for f in all_facts if f["holdout"]]

    costs = _cost_summary(db, treatment, ops_cost_per_contact=s.ops_cost_per_contact_inr)
    treatment_summary = _summarise(treatment, costs=costs)
    holdout_summary = _summarise(holdout)

    rescued = treatment_summary["counts"]["rescued"]
    rto = treatment_summary["counts"]["rto_confirmed"]
    decided = rescued + rto
    effective_rto = (rto / decided) if decided else None
    baseline = float(s.pilot_baseline_rto_rate)
    target = float(s.pilot_target_rto_rate)

    holdout_rto_obs = holdout_summary["counts"]["rto_confirmed"]
    holdout_observed_rate = None  # sandbox cannot observe natural RTO for untouched shipments

    # Rupees: each verified re-attempt is one RTO avoided at the configured cost.
    avoided = rescued * float(s.rto_cost_inr)
    total_cost = float(costs["llm_cost_inr"]) + float(costs["ops_cost_inr"])
    net_saved = avoided - total_cost
    holdout_expected_rto = len(holdout) * baseline

    # Target check: observed RTO rate among decided treatment shipments vs the 24% target.
    target_met = None
    if decided:
        target_met = effective_rto <= target

    # Per-day series (created date, UTC) so a week-1 pilot can be read at a glance.
    days: dict[str, dict[str, Any]] = {}
    for f in all_facts:
        if f["holdout"]:
            continue
        key = f["created_at"].strftime("%Y-%m-%d") if isinstance(f["created_at"], datetime) else str(f["created_at"])[:10]
        d = days.setdefault(key, {"date": key, "opened": 0, "contacted": 0, "rescued": 0, "rto": 0, "opted_out": 0})
        d["opened"] += 1
        d["contacted"] += 1 if f["contacted"] else 0
        d["rescued"] += 1 if f["rescued"] else 0
        d["rto"] += 1 if f["rto_confirmed"] else 0
        d["opted_out"] += 1 if f["opted_out"] else 0
    daily = [days[k] for k in sorted(days)]

    return {
        "mode": "pilot",
        "treatment": treatment_summary,
        "holdout": holdout_summary,
        "holdout_note": (
            "Holdout shipments get no agent message by design. The sandbox never runs a real "
            "courier journey, so the holdout RTO rate is taken from the pilot baseline, not measured here."
        ),
        "baseline_rto_rate": baseline,
        "target_rto_rate": target,
        "target_gap_pts": round((baseline - target) * 100, 2),
        "effective_rto_rate": round(effective_rto, 4) if effective_rto is not None else None,
        "effective_rto_rate_note": "RTO confirmed / (verified re-attempts + RTO confirmed) among treatment cases",
        "holdout_observed_rto_rate": holdout_observed_rate,
        "holdout_rto_confirmed": holdout_rto_obs,
        "holdout_expected_rto_at_baseline": round(holdout_expected_rto, 1),
        "target_met": target_met,
        "rto_cost_inr": float(s.rto_cost_inr),
        "avoided_rto_cost_inr": round(avoided, 2),
        "total_cost_inr": round(total_cost, 2),
        "net_saved_inr": round(net_saved, 2),
        "cost_per_rescue_inr": treatment_summary["cost"].get("cost_per_rescue_inr"),
        "daily": daily,
    }


def compute_eval_summary(db: Session) -> dict[str, Any]:
    """Read-only summary of the stored eval runs (shown in the console Eval tab)."""
    cases = list(db.execute(select(Case).where(Case.mode == "eval")).scalars())
    facts = _facts_for_cases(db, cases, include_holdout=True)
    costs = _cost_summary(db, facts, ops_cost_per_contact=0.0)
    out = _summarise(facts, costs=costs)
    out["mode"] = "eval"
    return out


def open_findings_count(db: Session, tenant_id: str) -> int:
    n = db.execute(
        select(func.count(AuditFinding.id)).where(AuditFinding.tenant_id == tenant_id, AuditFinding.status == "open")
    ).scalar_one()
    return int(n or 0)


def brand_breakdown(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(
        select(Case.brand, Case.mode, func.count(Case.id)).where(Case.mode.in_(("ops", "pilot"))).group_by(Case.brand, Case.mode)
    ).all()
    out: dict[str, dict[str, Any]] = {}
    for brand, mode, count in rows:
        key = brand or "Unknown"
        row = out.setdefault(key, {"brand": key, "ops": 0, "pilot": 0})
        row[mode] = int(count or 0)
    return sorted(out.values(), key=lambda r: -(r["ops"] + r["pilot"]))
