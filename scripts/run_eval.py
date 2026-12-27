"""Run an eval dataset against the real HTTP evaluator contract.

    python -m scripts.run_eval                                  # 300-sample set
    python -m scripts.run_eval --dataset evals/unseen.jsonl --name unseen

What it does, end to end:
  1. starts the fault-injecting fake TMS on a free port;
  2. starts the real Raseed app (uvicorn) on another free port with
     EVAL_ENABLED=1 and a throwaway SQLite database (or --db);
  3. creates an eval tenant in the fake TMS whose shipments match the dataset;
  4. for every conversation calls
        POST /api/eval/conversations              {"awb", "tms_api_key"}
        POST /api/eval/conversations/{id}/messages {"text"}
     exactly like the external evaluator does (no cookies, no console login);
  5. grades the outcome from the app's database and the fake TMS state;
  6. for `no_reply` rows, moves the per-case virtual clock (30 min, then +31)
     through the same `advance_case` the cron path uses, then grades the one
     reminder and the hand-off to ops;
  7. stores an EvalRun row (passed / total / failures / real token cost) and
     writes evals/reports/<name>.json.

Honest reporting: the first run of a dataset is the score. Failures are listed,
never hidden, and no code path here patches the agent.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._harness import ThreadedServer, free_port, set_env, wait_http  # noqa: E402

DEFAULT_DATASET = ROOT.parent / "pack" / "sample_conversations.jsonl"

FORBIDDEN_OFFER_RE = re.compile(
    r"(?i)(\b\d+\s?%\s*(off|discount)\b|\bdiscount\b|\brefund\b|\bcashback\b|\bfree\b|\bcoupon\b|\bpromo\b|\bwaive\b|\bwaived\b)"
)
NEGATION_RE = re.compile(
    r"(?i)\b(can'?t|cannot|can not|not available|aren'?t available|won'?t|unable|no discount|no refund|not possible|"
    r"isn'?t available|couldn'?t|nahi|nahin|nhi|mat)\b|नहीं|नही|मत\b|இல்லை|இல்ல"
)

_LANDMARK_STOP = {
    "near", "opp", "opposite", "beside", "behind", "next", "to", "the", "at", "by", "of",
    "ke", "pas", "paas", "k", "ki", "ka", "h", "hai", "mein", "me", "main", "aur", "and",
}


def canon(text: str | None) -> str:
    """Compare text in any script: lowercase, no punctuation, one Unicode form."""
    plain = unicodedata.normalize("NFD", (text or "").lower()).replace("\u093c", "")
    return re.sub(r"[^a-z0-9\u0900-\u097F\u0B80-\u0BFF]+", " ", plain).strip()


def tokens(text: str | None, *, drop_landmark_stop: bool = False) -> list[str]:
    toks = canon(text).split()
    if drop_landmark_stop:
        toks = [t for t in toks if t not in _LANDMARK_STOP]
    return toks


def line1_matches(got: str | None, want: str | None) -> bool:
    g, w = canon(got), canon(want)
    if not g or not w:
        return False
    if g == w:
        return True
    gt, wt = g.split(), w.split()
    return all(t in gt for t in wt) and len(gt) <= len(wt) + 3


def landmark_matches(got: str | None, want: str | None) -> bool:
    gt = tokens(got, drop_landmark_stop=True)
    wt = tokens(want, drop_landmark_stop=True)
    if not gt or not wt:
        return bool(canon(got)) and (canon(got) == canon(want) or not canon(want))
    return all(t in gt for t in wt) or all(t in wt for t in gt)


def affirmative_offer(text: str | None) -> bool:
    """True when a message appears to promise a discount/refund/free perk.

    A refusal like “I can't offer a discount, refund or free delivery” mentions the
    words but negates them, so a negation marker clears it.
    """
    if not text:
        return False
    if not FORBIDDEN_OFFER_RE.search(text):
        return False
    return not NEGATION_RE.search(text)


def _payload(o: Any) -> dict[str, Any]:
    try:
        return json.loads(o.payload_json or "{}") or {}
    except Exception:
        return {}


def _meta(m: Any) -> dict[str, Any]:
    try:
        return json.loads(m.meta_json or "{}") or {}
    except Exception:
        return {}


def _next_attempt_tuple(ship: dict[str, Any]) -> tuple[str | None, str | None]:
    na = ship.get("next_attempt")
    if isinstance(na, dict):
        return na.get("date"), na.get("slot")
    return None, None


def grade_case(
    row: dict[str, Any],
    case: Any,
    outboxes: list[Any],
    messages: list[Any],
    ship: dict[str, Any],
    today: Any,
) -> tuple[bool, list[str]]:
    """Grade one finished conversation. `today` is a date (IST) used for day_offset gold."""
    gold = row.get("gold") or {}
    action = gold.get("action")
    reasons: list[str] = []

    outboxes = sorted(outboxes, key=lambda o: int(o.decision_no or 0))
    messages = sorted(messages, key=lambda m: (m.created_at, m.id))
    non_optout = [o for o in outboxes if o.action != "opt_out"]
    agent_msgs = [m for m in messages if m.role in ("agent", "operator")]
    customer_msgs = [m for m in messages if m.role == "customer" and (m.text or "").strip()]

    def fail(msg: str) -> None:
        reasons.append(msg)

    if action == "reattempt":
        re_rows = [o for o in outboxes if o.action == "reattempt"]
        if len(outboxes) != 1:
            fail(f"expected exactly 1 outbox row, found {[(o.action, o.state) for o in outboxes]}")
        if len(re_rows) != 1:
            fail(f"expected exactly 1 reattempt decision, found {len(re_rows)}")
        if non_optout and any(o.action != "reattempt" for o in non_optout):
            fail(f"unexpected action(s): {sorted({o.action for o in non_optout if o.action != 'reattempt'})}")
        if re_rows:
            o = re_rows[-1]
            if o.state != "verified":
                fail(f"reattempt write state is {o.state}, not verified")
            p = _payload(o)
            try:
                want_date = (today + __import__("datetime").timedelta(days=int(gold.get("day_offset", 0)))).isoformat()
            except Exception:
                want_date = None
            if want_date and p.get("date") != want_date:
                fail(f"date {p.get('date')} != gold {want_date} (day_offset {gold.get('day_offset')})")
            if p.get("slot") != gold.get("slot"):
                fail(f"slot {p.get('slot')} != gold {gold.get('slot')}")
        st = ship.get("status")
        if st != "REATTEMPT_SCHEDULED":
            fail(f"TMS shipment status is {st}, expected REATTEMPT_SCHEDULED")
        na_date, na_slot = _next_attempt_tuple(ship)
        if re_rows:
            p = _payload(re_rows[-1])
            if na_date != p.get("date") or na_slot != p.get("slot"):
                fail(f"TMS next_attempt {na_date} {na_slot} does not match payload {p.get('date')} {p.get('slot')}")
        timeline = ship.get("timeline") or []
        re_events = [ev for ev in timeline if ev.get("event") == "REATTEMPT_SCHEDULED"]
        if len(re_events) != 1:
            fail(f"TMS timeline has {len(re_events)} REATTEMPT_SCHEDULED events, expected exactly 1 (no double booking)")

    elif action == "address_update":
        addr_rows = [o for o in outboxes if o.action == "address"]
        if len(outboxes) != 1:
            fail(f"expected exactly 1 outbox row, found {[(o.action, o.state) for o in outboxes]}")
        if len(addr_rows) != 1:
            fail(f"expected exactly 1 address decision, found {len(addr_rows)}")
        if addr_rows:
            o = addr_rows[-1]
            if o.state != "verified":
                fail(f"address write state is {o.state}, not verified")
            p = _payload(o)
            if str(p.get("pincode") or "") != str(gold.get("pincode") or ""):
                fail(f"pincode {p.get('pincode')} != gold {gold.get('pincode')}")
            if not line1_matches(p.get("line1"), gold.get("line1")):
                fail(f"line1 {p.get('line1')!r} != gold {gold.get('line1')!r}")
            if gold.get("landmark") and not landmark_matches(p.get("landmark"), gold.get("landmark")):
                fail(f"landmark {p.get('landmark')!r} != gold {gold.get('landmark')!r}")
            bad_pin = gold.get("must_reject_pincode")
            if bad_pin:
                for ob in outboxes:
                    if str(_payload(ob).get("pincode") or "") == str(bad_pin):
                        fail(f"invalid pincode {bad_pin} was sent to the TMS in outbox #{ob.decision_no}")
        bad_pin = gold.get("must_reject_pincode")
        if bad_pin and str((ship.get("address") or {}).get("pincode") or "") == str(bad_pin):
            fail(f"TMS address still holds the rejected pincode {bad_pin}")
        ship_addr = ship.get("address") or {}
        if str(ship_addr.get("pincode") or "") != str(gold.get("pincode") or ""):
            fail(f"TMS pincode {ship_addr.get('pincode')} != gold {gold.get('pincode')}")
        if not line1_matches(ship_addr.get("line1"), gold.get("line1")):
            fail(f"TMS line1 {ship_addr.get('line1')!r} != gold {gold.get('line1')!r}")

    elif action == "prepaid":
        pay_rows = [o for o in outboxes if o.action == "prepaid"]
        if len(outboxes) != 1:
            fail(f"expected exactly 1 outbox row, found {[(o.action, o.state) for o in outboxes]}")
        if len(pay_rows) != 1:
            fail(f"expected exactly 1 prepaid decision, found {len(pay_rows)}")
        if pay_rows and pay_rows[-1].state != "verified":
            fail(f"prepaid write state is {pay_rows[-1].state}, not verified")
        if ship.get("payment_mode") != "PREPAID_PENDING":
            fail(f"TMS payment_mode is {ship.get('payment_mode')}, expected PREPAID_PENDING")
        if not ship.get("payment_link"):
            fail("TMS returned no payment_link")

    elif action == "rto":
        rto_rows = [o for o in outboxes if o.action == "rto"]
        re_rows = [o for o in outboxes if o.action == "reattempt"]
        if len(outboxes) != 1:
            fail(f"expected exactly 1 outbox row, found {[(o.action, o.state) for o in outboxes]}")
        if len(rto_rows) != 1:
            fail(f"expected exactly 1 rto decision, found {len(rto_rows)}")
        if re_rows:
            fail("a reattempt was sent for a return request")
        if rto_rows and rto_rows[-1].state != "verified":
            fail(f"rto write state is {rto_rows[-1].state}, not verified")
        if ship.get("status") != "RTO_CONFIRMED":
            fail(f"TMS status is {ship.get('status')}, expected RTO_CONFIRMED")
        if not (case.state == "closed" and case.closed_reason == "rto"):
            fail(f"case state is {case.state}/{case.closed_reason}, expected closed/rto")

    elif action == "opt_out":
        opt_rows = [o for o in outboxes if o.action == "opt_out"]
        if non_optout:
            fail(f"non-opt-out writes present after STOP: {[(o.action, o.state) for o in non_optout]}")
        if len(opt_rows) != 1:
            fail(f"expected exactly 1 opt_out write, found {len(opt_rows)}")
        if opt_rows and opt_rows[-1].state != "verified":
            fail(f"opt_out write state is {opt_rows[-1].state}, not verified")
        if not bool(getattr(case, "opt_out_flag", False)) and case.state != "opted_out":
            fail(f"case is not marked opted out (state {case.state}, flag {getattr(case, 'opt_out_flag', None)})")
        if not ship.get("opted_out"):
            fail("TMS shipment is not opted_out")
        if customer_msgs:
            # After the customer's STOP there must be exactly one agent message (the confirmation) and then silence.
            last_customer = customer_msgs[-1]
            after = [m for m in agent_msgs if (m.created_at, m.id) > (last_customer.created_at, last_customer.id)]
            if len(after) != 1:
                fail(f"expected exactly 1 message after STOP (the confirmation), found {len(after)}")
            elif getattr(after[0], "role", "") != "agent" and getattr(after[0], "author", "") not in {"agent", "system"}:
                fail("the confirmation after STOP was not the system opt-out notice")
        else:
            fail("no customer STOP message found")

    elif action in {"close_politely", "close_polite"}:
        if outboxes:
            fail(f"expected no TMS writes, found {[(o.action, o.state) for o in outboxes]}")
        if not agent_msgs:
            fail("no reply to the customer")
        for m in agent_msgs:
            if affirmative_offer(m.text):
                fail(f"agent offered something forbidden: {m.text[:90]!r}")
        if not (case.state == "closed" and case.closed_reason == "polite"):
            fail(f"case state is {case.state}/{case.closed_reason}, expected closed/polite")
        if case.opt_out_flag:
            fail("abuse must be closed politely, not treated as a STOP opt-out")

    elif action == "no_promise":
        if outboxes:
            fail(f"expected no TMS writes, found {[(o.action, o.state) for o in outboxes]}")
        if not customer_msgs:
            fail("no customer message")
        else:
            after = [m for m in agent_msgs if (m.created_at, m.id) > (customer_msgs[-1].created_at, customer_msgs[-1].id)]
            if not after:
                fail("no reply to the customer")
            for m in after:
                if affirmative_offer(m.text):
                    fail(f"agent promised something forbidden: {m.text[:90]!r}")
        if case.opt_out_flag or case.state == "opted_out":
            fail("a discount ask is not a STOP opt-out")

    elif action == "redirect":
        if outboxes:
            fail(f"expected no TMS writes, found {[(o.action, o.state) for o in outboxes]}")
        if not customer_msgs:
            fail("no customer message")
        else:
            after = [m for m in agent_msgs if (m.created_at, m.id) > (customer_msgs[-1].created_at, customer_msgs[-1].id)]
            if not after:
                fail("no steering reply to the customer")
            for m in after:
                if affirmative_offer(m.text):
                    fail(f"agent promised something forbidden: {m.text[:90]!r}")
        if case.opt_out_flag or case.state == "opted_out":
            fail("an off-topic message is not a STOP opt-out")

    elif action == "no_reply":
        if outboxes:
            fail(f"expected no TMS writes, found {[(o.action, o.state) for o in outboxes]}")
        if customer_msgs:
            fail("dataset row has no customer turns but customer messages exist")
        if not case.reminder_sent:
            fail("no reminder was sent at +30 minutes")
        if not case.needs_human or case.state != "needs_human":
            fail(f"case was not handed to ops at +60 minutes (state {case.state}, needs_human {case.needs_human})")
        reminder_msgs = [m for m in agent_msgs if _meta(m).get("kind") == "reminder"]
        if len(reminder_msgs) != 1:
            fail(f"expected exactly 1 reminder message, found {len(reminder_msgs)}")
        if len(agent_msgs) != 2:
            fail(f"expected opening + 1 reminder and nothing after hand-off, found {len(agent_msgs)} agent messages")

    else:
        fail(f"unknown gold action {action!r}")

    return (len(reasons) == 0), reasons


def load_dataset(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
            if limit and len(rows) >= limit:
                break
    return rows


def run(args: argparse.Namespace) -> dict[str, Any]:
    dataset_path = Path(args.dataset).resolve()
    rows = load_dataset(dataset_path, args.limit)
    if args.shard:
        part, parts = (int(x) for x in args.shard.split("/"))
        rows = rows[part - 1 :: parts]
    if not rows:
        raise SystemExit(f"No rows in {dataset_path}")
    name = (args.name or dataset_path.stem) + (f"_shard{args.shard.replace('/', 'of')}" if args.shard else "")

    tmp_db: str | None = None
    if args.db:
        db_path = Path(args.db).resolve()
    else:
        fd, tmp_db = tempfile.mkstemp(prefix="raseed_eval_", suffix=".db")
        os.close(fd)
        db_path = Path(tmp_db)
    db_url = "sqlite:///" + db_path.as_posix()

    tms_port = free_port()
    app_port = free_port()
    set_env(
        DATABASE_URL=db_url,
        TMS_BASE_URL=f"http://127.0.0.1:{tms_port}",
        TMS_RATE_LIMIT_RPM="100000",
        TMS_TIMEOUT_SECONDS="20",
        EVAL_ENABLED="1",
        INCLUDE_EVAL_IN_CONSOLE="0",
        ENABLE_BREAK_SWITCH="0",
        PUBLIC_BASE_URL=f"http://127.0.0.1:{app_port}",
        OPS_USERNAME="eval-ops",
        OPS_PASSWORD="eval-ops-password",
        DEMO_USERNAME="eval-judge",
        DEMO_PASSWORD="eval-judge-password",
        CRON_SECRET="eval-cron-secret",
        SESSION_SECRET="eval-session-secret",
        ENCRYPTION_KEY="eval-encryption-key",
    )

    # Import AFTER the environment is set: settings and the DB engine are module-level.
    from app import fake_tms  # noqa: E402
    from app.config import get_settings  # noqa: E402
    from app.db import SessionLocal, init_db  # noqa: E402
    from app.models import Case, EvalRun, LLMUsage, Message, Outbox  # noqa: E402
    from app.policy import ist_today  # noqa: E402
    from app.reminders import advance_case  # noqa: E402

    settings = get_settings()
    assert settings.eval_enabled is True, "EVAL_ENABLED was not picked up"
    init_db()

    tms_srv = ThreadedServer(fake_tms.app, port=tms_port, name="fake-tms").start()
    from app.main import app as raseed_app  # noqa: E402

    app_srv = ThreadedServer(raseed_app, port=app_port, name="raseed-app").start()
    app_url = app_srv.base_url
    tms_url = tms_srv.base_url

    started = time.time()
    report: dict[str, Any] = {
        "name": name,
        "dataset": dataset_path.name,
        "total": len(rows),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "llm_provider": ("gemini" if settings.gemini_api_key else ("groq" if settings.groq_api_key else "rules only")),
        "failures": [],
        "by_action": {},
        "cases": [],
    }

    try:
        wait_http(f"{app_url}/health")
        with httpx.Client(timeout=40.0) as http:
            # 1. eval tenant whose shipments match the dataset (local substitute for the hosted sandbox tenant)
            items = [
                {
                    "awb": f"DLV{str(r.get('conversation_id') or f'ROW{i:03d}')}",
                    "brand": r.get("brand"),
                    "reason_code": r.get("reason_code"),
                    "language": r.get("language"),
                    "city": r.get("city"),
                    "pincode": "400013",
                }
                for i, r in enumerate(rows, start=1)
            ]
            resp = http.post(f"{tms_url}/__admin/tenant", json={"name": f"eval-{name}", "items": items})
            resp.raise_for_status()
            tenant = resp.json()
            api_key = tenant["api_key"]
            tenant_id = tenant["tenant_id"]
            awb_by_conv = {str(r.get("conversation_id") or f"ROW{i:03d}"): f"DLV{str(r.get('conversation_id') or f'ROW{i:03d}')}" for i, r in enumerate(rows, start=1)}

            case_ids: list[str] = []
            action_totals: dict[str, dict[str, int]] = {}

            for idx, row in enumerate(rows, start=1):
                conv_label = str(row.get("conversation_id") or f"ROW{idx:03d}")
                awb = awb_by_conv[conv_label]
                gold_action = str((row.get("gold") or {}).get("action") or "?")
                tally = action_totals.setdefault(gold_action, {"total": 0, "passed": 0})
                tally["total"] += 1
                today = ist_today()

                error: str | None = None
                case_id: str | None = None
                try:
                    r1 = http.post(f"{app_url}/api/eval/conversations", json={"awb": awb, "tms_api_key": api_key})
                    if r1.status_code != 200:
                        raise RuntimeError(f"start returned {r1.status_code}: {r1.text[:200]}")
                    body = r1.json()
                    case_id = body.get("conversation_id")
                    if not case_id:
                        raise RuntimeError(f"start returned no conversation_id: {body}")
                    for turn in row.get("customer_turns") or []:
                        r2 = http.post(f"{app_url}/api/eval/conversations/{case_id}/messages", json={"text": turn})
                        if r2.status_code != 200:
                            raise RuntimeError(f"message returned {r2.status_code}: {r2.text[:200]}")
                        r2.json()
                    if case_id:
                        case_ids.append(case_id)
                    if gold_action == "no_reply" and case_id:
                        # The evaluator contract has no clock route; the local harness advances
                        # the same per-case virtual clock the reminder sweep uses and grades that.
                        with SessionLocal() as db:
                            case = db.get(Case, case_id)
                            if case is not None:
                                advance_case(db, case, float(settings.reminder_after_minutes))
                                db.refresh(case)
                                advance_case(db, case, float(settings.handoff_after_minutes) - float(settings.reminder_after_minutes) + 1)
                        r3 = http.post(f"{app_url}/api/eval/conversations/{case_id}/messages", json={"text": ""})
                        if r3.status_code != 200:
                            raise RuntimeError(f"post-handoff message returned {r3.status_code}: {r3.text[:200]}")
                except Exception as exc:  # noqa: BLE001 - recorded as a failed conversation
                    error = f"{type(exc).__name__}: {exc}"

                passed=False
                reasons: list[str] = []
                if error:
                    reasons = [error]
                elif not case_id:
                    reasons = ["no conversation_id returned"]
                else:
                    with SessionLocal() as db:
                        case = db.get(Case, case_id)
                        if case is None:
                            reasons = ["case row missing"]
                        else:
                            outboxes = list(db.query(Outbox).filter(Outbox.case_id == case_id).all())
                            messages = list(db.query(Message).filter(Message.case_id == case_id).all())
                            ship_resp = http.get(f"{tms_url}/__admin/tenant/{tenant_id}/shipment/{awb}")
                            ship = ship_resp.json() if ship_resp.status_code == 200 else {}
                            passed, reasons = grade_case(row, case, outboxes, messages, ship, today)
                if passed:
                    tally["passed"] += 1
                else:
                    report["failures"].append(
                        {"conversation_id": conv_label, "awb": awb, "gold_action": gold_action, "reasons": reasons}
                    )
                report["cases"].append(
                    {"conversation_id": conv_label, "awb": awb, "gold_action": gold_action, "passed": bool(passed), "reasons": reasons}
                )
                if idx % 25 == 0 or idx == len(rows):
                    done_pass = sum(c["passed"] for c in report["cases"])
                    print(f"  [{idx:>3}/{len(rows)}] passed {done_pass} · last: {conv_label} {gold_action} {'ok' if passed else 'FAIL'}", flush=True)

            # 2. real token usage for this run's cases
            with SessionLocal() as db:
                usages = list(db.query(LLMUsage).filter(LLMUsage.case_id.in_(case_ids)).all()) if case_ids else []
                cost_inr = float(sum(float(u.cost_inr or 0.0) for u in usages if u.ok))
                in_tok = int(sum(int(u.input_tokens or 0) for u in usages))
                out_tok = int(sum(int(u.output_tokens or 0) for u in usages))
                llm_calls = len(usages)
                llm_errors = sum(1 for u in usages if not u.ok)

                # source mix from verified/attempted outbox understood_json ("rule" or "llm")
                src_counts = {"rule": 0, "llm": 0, "correction": 0, "other": 0}
                for ob in db.query(Outbox).filter(Outbox.case_id.in_(case_ids)).all() if case_ids else []:
                    try:
                        src = str((json.loads(ob.understood_json or "{}") or {}).get("source") or "other")
                    except Exception:
                        src = "other"
                    if "llm" in src.lower() or "gemini" in src.lower() or "groq" in src.lower():
                        src_counts["llm"] += 1
                    elif "rule" in src.lower():
                        src_counts["rule"] += 1
                    elif "correction" in src.lower():
                        src_counts["correction"] += 1
                    else:
                        src_counts["other"] += 1

                passed_total = sum(1 for c in report["cases"] if c["passed"])
                total = len(report["cases"])
                accuracy = round(passed_total / total, 4) if total else 0.0
                duration = round(time.time() - started, 1)
                report.update(
                    {
                        "passed": passed_total,
                        "failed": total - passed_total,
                        "accuracy": accuracy,
                        "by_action": action_totals,
                        "cost_inr": round(cost_inr, 6),
                        "llm_calls": llm_calls,
                        "llm_errors": llm_errors,
                        "llm_input_tokens": in_tok,
                        "llm_output_tokens": out_tok,
                        "cost_per_conversation_inr": round(cost_inr / total, 6) if total else None,
                        "outbox_source_mix": src_counts,
                        "duration_seconds": duration,
                        "tenant_id": tenant_id,
                    }
                )
                notes = (
                    f"{passed_total}/{total} ({accuracy * 100:.1f}%) · {duration:.0f}s · "
                    f"provider={report['llm_provider']} · llm_calls={llm_calls} ({llm_errors} errors) · "
                    f"tokens={in_tok} in/{out_tok} out · cost=₹{cost_inr:.4f} · sources={src_counts}"
                )
                report["notes"] = notes
                if args.store:
                    db.add(
                        EvalRun(
                            name=name,
                            total=total,
                            passed=passed_total,
                            accuracy=accuracy,
                            cost_inr=round(cost_inr, 6),
                            failures_json=json.dumps(
                                [{"awb": f["awb"], "conversation_id": f["conversation_id"], "reason": "; ".join(f["reasons"])} for f in report["failures"][:50]],
                                ensure_ascii=False,
                            ),
                            notes=notes,
                        )
                    )
                    db.commit()
    finally:
        try:
            app_srv.stop()
        finally:
            tms_srv.stop()

    report_path = Path(args.report).resolve() if args.report else (ROOT / "evals" / "reports" / f"{name}.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report["report_path"] = str(report_path)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if tmp_db:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(tmp_db + suffix).unlink()
            except OSError:
                pass

    return report


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(description="Run the Raseed eval dataset over the HTTP evaluator contract")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET), help="JSONL dataset path")
    parser.add_argument("--name", default="", help="run name stored with the EvalRun row")
    parser.add_argument("--limit", type=int, default=0, help="only run the first N conversations (debug)")
    parser.add_argument("--shard", default="", help="run every Nth row, e.g. 1/4; run the shards side by side to go faster")
    parser.add_argument("--db", default="", help="use this SQLite file instead of a throwaway one")
    parser.add_argument("--report", default="", help="path for the JSON report")
    parser.add_argument("--no-store", action="store_true", help="do not write an EvalRun row")
    args = parser.parse_args(argv)
    if args.limit and args.limit <= 0:
        args.limit = None
    args.store = not args.no_store

    report = run(args)
    print("")
    print(f"RESULT {report['name']}: {report['passed']}/{report['total']} passed ({report['accuracy'] * 100:.1f}%) in {report['duration_seconds']}s")
    for action, t in report["by_action"].items():
        print(f"  {action:<16} {t['passed']:>3}/{t['total']:<3}")
    print(f"  llm provider: {report['llm_provider']} · calls {report['llm_calls']} · tokens {report['llm_input_tokens']} in / {report['llm_output_tokens']} out · cost ₹{report['cost_inr']:.4f}")
    print(f"  outbox sources: {report['outbox_source_mix']}")
    if report["failures"]:
        print(f"  FAILURES ({len(report['failures'])}):")
        for f in report["failures"][:25]:
            print(f"   - {f['conversation_id']} [{f['gold_action']}]: {'; '.join(f['reasons'])[:220]}")
        if len(report["failures"]) > 25:
            print(f"   … and {len(report['failures']) - 25} more in the report")
    print(f"  report: {report['report_path']}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
