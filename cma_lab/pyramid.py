"""
Pyramiding: add to live winners, $50 per step of profit, with a committee veto.

The owner's rule (2026-12-22): when a position is more than 2% in profit, add
$50 for each 2% of profit (at +4% that is $100 in total). The rule decides
WHEN; the committee decides WHETHER: every add goes to a Bull / Bear / PM review
(`committee.py --add-review`) and the PM can veto it. The risk gate and the real
buying-power check still apply to whatever the PM approves.

Design choices
- Levels are fixed rungs anchored on the FIRST entry fill (entry x 1.02, x 1.04,
  ...), not recomputed from the blended cost, so each rung fires once and an add
  cannot move its own next trigger.
- Leveraged 3x ETFs (TQQQ, SOXL, SPXL) use a 6% step: 2% is an ordinary day.
- At most one add per position per run; a gap through several rungs is climbed
  one rung per run.
- A veto is final for that rung. The committee is asked again at the next rung.
- Sized in dollars, bought as a fractional market order (Robinhood only allows
  fractional shares as market orders), bounded by real buying power.
- After an add, the stop on the whole group is raised to the blended average
  cost (never lowered), because an add increases the dollars at risk.
- Anything uncertain (no quote, review failed, no buying power, no PM decision)
  means no add. Every decision, including vetoes, is logged and later graded.

Run (its own step: a review takes minutes, longer than sweep's shell timeout):
    .venv/bin/python cma_lab/pyramid.py            # review and place adds
    .venv/bin/python cma_lab/pyramid.py --dry-run  # show what would be reviewed
    .venv/bin/python cma_lab/pyramid.py --status   # rung table for open positions
"""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import events
import integrity
from execution import ACCOUNT, J, LIVE_EXECUTION, execute_autonomous
from lab import account_standing
from store import store

STEP_PCT = 2.0
LEVERAGED_STEP_PCT = 6.0
LEVERAGED = {"TQQQ", "SOXL", "SPXL", "UPRO", "UDOW", "TECL", "FNGU", "LABU", "TNA"}
ADD_NOTIONAL = 50.0
BP_HEADROOM = 0.98          # leave room for the market order to fill slightly above quote
MIN_ADD_NOTIONAL = 5.0
REVIEW_TIMEOUT_S = 1200
GRADE_AFTER_DAYS = 5
_COLLECTION = "pyramid"
_COUNTED = ("submitted", "partially_filled", "executed", "open", "closing",
            "reconciliation_required", "closed")


# ----------------------------------------------------------------- rung math
def step_pct(symbol: str) -> float:
    return LEVERAGED_STEP_PCT if symbol.upper() in LEVERAGED else STEP_PCT


def level_reached(entry_price: float, quote: float, step: float) -> int:
    """Highest rung strictly exceeded. Profit must be MORE than the step: exactly
    +2.00% is level 0, +2.01% is level 1, +4.00% is level 1, +4.01% is level 2."""
    if entry_price <= 0 or quote <= 0:
        return 0
    # Rounded so float noise (102/100 - 1 = 2.0000000000000018) cannot turn an
    # exact +2.00% into "more than 2%".
    profit_pct = round((quote / entry_price - 1.0) * 100.0, 6)
    if profit_pct <= step:
        return 0
    return math.ceil(profit_pct / step) - 1


def add_notional_for(level: int) -> float:
    """$50 per rung climbed (the owner's rule), so +4% in total is $100 across two rungs."""
    return ADD_NOTIONAL


# ------------------------------------------------------------------- state
def _state() -> dict:
    return store().load(_COLLECTION, None) or {"decisions": {}}


def _save(state: dict) -> None:
    store().save(_COLLECTION, state)


def _key(parent_id: str, level: int) -> str:
    return f"{parent_id}:{level}"


def record_decision(parent: dict, level: int, decision: str, *, reason: str,
                    price: float, notional: float, **extra) -> dict:
    state = _state()
    rec = {"parent_id": parent["id"], "symbol": parent["symbol"], "level": level,
           "decision": decision, "reason": reason, "price_at_decision": price,
           "notional": round(notional, 2),
           "decided_at": datetime.now(timezone.utc).isoformat(), **extra}
    state["decisions"][_key(parent["id"], level)] = rec
    _save(state)
    events.log_event("pyramid_decision", **{k: v for k, v in rec.items() if k != "reason"})
    return rec


# -------------------------------------------------------------- eligibility
def eligible_parents() -> list[dict]:
    """Original live entries that are filled and open. Adds are never parents, and
    entries flagged by the integrity audit (bad fills) are left alone."""
    return [e for e in J.open_positions()
            if e.get("mode") == "live" and e.get("status") == "executed"
            and e.get("side") == "buy" and not e.get("add_level")
            and not e.get("excluded") and e.get("fill_price")]


def adds_for(parent_id: str) -> list[dict]:
    return [e for e in J._load()
            if e.get("parent_id") == parent_id and e.get("status") in _COUNTED]


def next_level(parent: dict, quote: float, decisions: dict, adds: list[dict]) -> Optional[int]:
    reached = level_reached(float(parent["fill_price"]), quote, step_pct(parent["symbol"]))
    used = {int(a["add_level"]) for a in adds if a.get("add_level")}
    used |= {d["level"] for d in decisions.values() if d.get("parent_id") == parent["id"]}
    for level in range(1, reached + 1):
        if level not in used:
            return level
    return None


# ------------------------------------------------------------------ helpers
def _quote(symbol: str) -> Optional[float]:
    from sweep import _quote as sweep_quote
    return sweep_quote(symbol)


def _quote_is_plausible(parent: dict, quote: float) -> bool:
    lo, hi = integrity.EXIT_RATIO_BOUNDS
    return lo <= quote / float(parent["fill_price"]) <= hi


def _buying_power() -> float:
    return float(account_standing(ACCOUNT)["buying_power"])


def review_add(parent: dict, level: int, quote: float, notional: float) -> dict:
    """Ask the committee. Runs `committee.py --add-review` for the position's own
    ticker and reads its single result line. Any failure is an error, not an
    approval."""
    cmd = [sys.executable, str(Path(__file__).with_name("committee.py")), "--add-review",
           parent["id"], str(level), f"{notional:.2f}", f"{quote:.4f}"]
    env = {**os.environ, "TICKER": parent["symbol"]}
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                              timeout=REVIEW_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"decision": "error", "reason": f"committee review timed out after {REVIEW_TIMEOUT_S}s"}
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith("ADD_REVIEW_RESULT "):
            try:
                return json.loads(line[len("ADD_REVIEW_RESULT "):])
            except json.JSONDecodeError:
                break
    tail = ((proc.stderr or "") + (proc.stdout or ""))[-300:].strip()
    return {"decision": "error", "reason": f"no review result (exit {proc.returncode}): {tail}"}


def place_add(parent: dict, level: int, quote: float, notional: float, review: dict) -> dict:
    """Journal the add as its own live entry linked to the parent, then place it
    through the same autonomous path as any committee trade, with the add's own
    notional cap."""
    qty = math.floor(notional / quote * 1e6) / 1e6
    if qty <= 0:
        return {"placed": False, "message": "size rounds to zero shares"}
    gained = (quote / float(parent["fill_price"]) - 1.0) * 100.0
    entry = J.propose(
        thesis=(f"Pyramid add, rung {level} (+{gained:.1f}% vs first entry {parent['fill_price']}). "
                f"Committee approved: {str(review.get('reason', ''))[:240]}"),
        conviction=float(parent.get("conviction", 0.5)), regime=str(parent.get("regime", "unspecified")),
        strategy="pyramid_add", side="buy", symbol=parent["symbol"], quantity=qty,
        entry_style="market", kill_criteria=parent["kill_criteria"],
        exit_plan=dict(parent["exit_plan"]), order_tactic="market",
        horizon_sessions=int(parent.get("horizon_sessions", 5)), snapshot_price=quote,
        mode="live", origin="pyramid", debate_id=review.get("debate_id"))
    J._update(entry.id, parent_id=parent["id"], add_level=level)
    fresh = J.get(entry.id)
    message = execute_autonomous(fresh, allow_resize=False, notional_cap=notional + 0.01)
    after = J.get(entry.id)
    if after["status"] == "proposed":     # not placed: don't leave a dangling proposal
        J.reject(entry.id, note=f"[pyramid] not placed: {message[:200]}")
        return {"placed": False, "message": message, "journal_id": entry.id}
    J._update(entry.id, human_notes=((after.get("human_notes") or "") + f" [exec] {message}").strip()[:600])
    return {"placed": True, "message": message, "journal_id": entry.id}


def raise_stops(quote_fn: Callable[[str], Optional[float]] = _quote) -> list[str]:
    """After adds fill, move the stop on the whole group up to the blended average
    cost (never down), but only while the price is above that cost, so a stop is
    never set above the market."""
    changed = []
    for parent in eligible_parents():
        group = [parent] + [a for a in adds_for(parent["id"]) if a.get("status") == "executed"
                            and a.get("fill_price")]
        if len(group) < 2:
            continue
        qty = sum(float(e.get("filled_qty") or e["quantity"]) for e in group)
        cost = sum(float(e["fill_price"]) * float(e.get("filled_qty") or e["quantity"]) for e in group)
        avg = round(cost / qty, 2) if qty else 0.0
        px = quote_fn(parent["symbol"])
        if not avg or not px or px <= avg:
            continue
        for e in group:
            plan = dict(e.get("exit_plan") or {})
            if float(plan.get("stop") or 0) < avg:
                plan["stop"] = avg
                J._update(e["id"], exit_plan=plan)
                changed.append(e["id"])
                print(f"  [pyramid] stop on {e['id']} {e['symbol']} raised to breakeven ${avg}")
    return changed


def grade_decisions(quote_fn: Callable[[str], Optional[float]] = _quote,
                    now: Optional[datetime] = None) -> int:
    """Score each decision GRADE_AFTER_DAYS later against what the price did, so
    the committee's vetoes can be compared with the plain rule."""
    now = now or datetime.now(timezone.utc)
    state, graded = _state(), 0
    for rec in state["decisions"].values():
        if rec.get("graded") or rec["decision"] not in ("approve", "veto"):
            continue
        if now - datetime.fromisoformat(rec["decided_at"]) < timedelta(days=GRADE_AFTER_DAYS):
            continue
        px = quote_fn(rec["symbol"])
        if not px:
            continue
        ret = px / float(rec["price_at_decision"]) - 1.0
        if rec["decision"] == "veto":
            verdict = "veto_saved_money" if ret < 0 else "veto_missed_gain"
        else:
            verdict = "add_paid_off" if ret > 0 else "add_lost_money"
        rec["graded"] = {"at": now.isoformat(), "return_pct": round(ret * 100, 2), "verdict": verdict}
        events.log_event("pyramid_graded", parent_id=rec["parent_id"], level=rec["level"],
                         decision=rec["decision"], return_pct=rec["graded"]["return_pct"], verdict=verdict)
        graded += 1
    if graded:
        _save(state)
    return graded


# ---------------------------------------------------------------------- run
def run(*, dry_run: bool = False,
        quote_fn: Callable[[str], Optional[float]] = _quote,
        review_fn: Callable[..., dict] = review_add,
        buying_power_fn: Callable[[], float] = _buying_power) -> list[dict]:
    if not LIVE_EXECUTION and not dry_run:
        print("  [pyramid] not armed (SPY_LIVE unset): nothing placed.")
        return []
    actions: list[dict] = []
    if not dry_run:
        raise_stops(quote_fn)
        grade_decisions(quote_fn)
    parents = eligible_parents()
    if not parents:
        print("  [pyramid] no eligible live positions.")
        return actions
    try:
        remaining = buying_power_fn()
    except Exception as ex:  # noqa: BLE001
        print(f"  [pyramid] cannot read buying power ({ex}); no adds this run.")
        return actions
    decisions = _state()["decisions"]
    for parent in parents:
        sym = parent["symbol"]
        quote = quote_fn(sym)
        if not quote:
            print(f"  [pyramid] {parent['id']} {sym}: no quote, skipping")
            continue
        if not _quote_is_plausible(parent, quote):
            print(f"  [pyramid] {parent['id']} {sym}: quote {quote} implausible vs fill "
                  f"{parent['fill_price']}, skipping")
            continue
        level = next_level(parent, quote, decisions, adds_for(parent["id"]))
        if level is None:
            continue
        notional = min(add_notional_for(level), remaining * BP_HEADROOM)
        gained = (quote / float(parent["fill_price"]) - 1.0) * 100
        if notional < MIN_ADD_NOTIONAL:
            print(f"  [pyramid] {sym} rung {level} (+{gained:.1f}%): only ${remaining:.2f} "
                  "buying power, skipping")
            actions.append({"symbol": sym, "level": level, "result": "no_buying_power"})
            continue
        if dry_run:
            print(f"  [pyramid] DRY RUN {sym} rung {level} (+{gained:.1f}%): would ask the "
                  f"committee about a ${notional:.2f} add")
            actions.append({"symbol": sym, "level": level, "result": "dry_run"})
            continue
        print(f"  [pyramid] {sym} rung {level} (+{gained:.1f}%): committee review of a ${notional:.2f} add")
        review = review_fn(parent, level, quote, notional)
        verdict = str(review.get("decision", "error"))
        if verdict == "veto":
            record_decision(parent, level, "veto", reason=str(review.get("reason", "")),
                            price=quote, notional=notional, debate_id=review.get("debate_id"))
            print(f"  [pyramid] {sym}: committee VETOED rung {level}: {review.get('reason', '')[:200]}")
            actions.append({"symbol": sym, "level": level, "result": "veto"})
            continue
        if verdict != "approve":
            print(f"  [pyramid] {sym}: no committee decision ({review.get('reason', '')[:200]}); "
                  "no add, will ask again next run.")
            actions.append({"symbol": sym, "level": level, "result": "no_decision"})
            continue
        placed = place_add(parent, level, quote, notional, review)
        record_decision(parent, level, "approve", reason=str(review.get("reason", "")),
                        price=quote, notional=notional, debate_id=review.get("debate_id"),
                        placed=placed["placed"], journal_id=placed.get("journal_id"),
                        message=placed["message"][:300])
        print(f"  [pyramid] {sym}: approved; {placed['message'][:200]}")
        actions.append({"symbol": sym, "level": level,
                        "result": "added" if placed["placed"] else "approved_not_placed"})
        if placed["placed"]:
            remaining -= notional
    return actions


def status() -> None:
    parents = eligible_parents()
    if not parents:
        print("no eligible live positions.")
    decisions = _state()["decisions"]
    for p in parents:
        quote = _quote(p["symbol"])
        step = step_pct(p["symbol"])
        reached = level_reached(float(p["fill_price"]), quote, step) if quote else None
        print(f"{p['id']} {p['symbol']}: first fill {p['fill_price']}, quote {quote}, step {step}%, "
              f"rung reached {reached}, adds {len(adds_for(p['id']))}, "
              f"decisions {[d['level'] for d in decisions.values() if d['parent_id'] == p['id']]}")


if __name__ == "__main__":
    print(f"===== pyramid @ {datetime.now(timezone.utc).isoformat()} =====")
    if "--status" in sys.argv[1:]:
        status()
    else:
        result = run(dry_run="--dry-run" in sys.argv[1:])
        print(json.dumps(result, indent=2))
