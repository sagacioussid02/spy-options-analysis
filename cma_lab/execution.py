"""
Execution — the ONE code path that touches orders (sim or live).

Extracted from advisor.py so committee.py (and any future proposer) shares
exactly this path: propose -> journal -> risk_gate -> execute. The LLM never
holds the trigger; everything below is deterministic host-side Python.
"""
from __future__ import annotations

import json
import math
import re
import uuid

import events
import integrity
import order_state
import sleeve
from journal import JournalValidationError, TradeJournal
from lab import TICKER, account_standing, lab_env, mcp_call_tool
from risk_gate import APPETITE_PRESETS, evaluate, load_risk_config

# --- LIVE EXECUTION SAFETY -------------------------------------------------
# Live is OFF unless explicitly armed via env (SPY_LIVE=1) — never a code
# constant you might commit. Even when armed: a hard per-order ceiling for the
# ramp, a pre-trade review, and a typed confirmation before any real order.
SIM_ONLY = (lab_env("SPY_SIM_ONLY", "") or "").lower() in ("1", "true", "yes")
LIVE_EXECUTION = (not SIM_ONLY and
                  (lab_env("SPY_LIVE", "") or "").lower() in ("1", "true", "yes"))
LIVE_MAX_SHARES = 1                       # ramp cap: live orders may not exceed this
ACCOUNT = lab_env("ROBINHOOD_ACCOUNT_NUMBER")  # the agentic_allowed account

# Hard ceiling for a committee proposal executed WITHOUT a human present (see
# execute_autonomous below). Same SPY_LIVE switch arms this as arms the
# interactive typed-confirm path — this is not a separate, easier-to-flip
# gate, it's a size cap layered on top of the same one.
AUTONOMOUS_MAX_NOTIONAL = 30.0
# Oversized live buys are shrunk to this (fractional, market) instead of queuing.
AUTONOMOUS_TARGET_NOTIONAL = 25.0
# Trial-status playbook hypotheses may trade live, but only at this tiny size,
# so an unproven idea earns real-fill evidence without real money at stake.
# TRIAL_LIVE_MIN_TRIALS = closed trials required first (0 = live from the start).
TRIAL_MAX_NOTIONAL = 10.0
TRIAL_LIVE_MIN_TRIALS = 0

J = TradeJournal()

# origin_reason (from the proposer) -> origin (stored on the journal entry).
# "exploration" is the tag the desk tracks to learn whether off-book instinct
# has edge (see exploration.py + journal.summarize()'s by_origin cohort).
_EXPLORATION_REASONS = {"against_engine", "hunch", "untested_playbook"}


def _derive_origin(inp: dict) -> str:
    reason = inp.get("origin_reason")
    if reason in _EXPLORATION_REASONS:
        return "exploration"
    if reason == "engine_aligned":
        return "committee"
    # advisor.py never sends origin_reason — preserves its existing default.
    return str(inp.get("origin", "advisor")).lower()


def h_propose(inp: dict) -> str:
    """Custom-tool handler for `propose_trade` — shared by advisor + committee."""
    mode = str(inp.get("mode", "live")).lower()
    origin = _derive_origin(inp)
    conviction = max(0.0, min(1.0, float(inp.get("conviction", 0))))
    quantity = float(inp.get("quantity", 0))
    notes = []

    if mode == "live" and SIM_ONLY:
        mode = "sim"
        notes.append("Downgraded to sim: SPY_SIM_ONLY is enabled for this run.")

    # Trial hypotheses trade live only at the tiny TRIAL_MAX_NOTIONAL size (enforced
    # in execute_autonomous); until TRIAL_LIVE_MIN_TRIALS closed trials they stay sim.
    hypothesis_id = inp.get("hypothesis_id")
    if hypothesis_id and mode == "live":
        from playbook import Playbook
        hyp = Playbook().get(hypothesis_id)
        if hyp and hyp.get("status") == "trial":
            n = (hyp.get("trials") or {}).get("n", 0)
            if n < TRIAL_LIVE_MIN_TRIALS:
                mode = "sim"
                notes.append(f"Downgraded to sim: trial hypothesis has {n} closed "
                             f"trials, needs {TRIAL_LIVE_MIN_TRIALS} for live.")
            else:
                notes.append(f"Trial hypothesis: live size capped at ${TRIAL_MAX_NOTIONAL:.0f}.")

    # Live exploration constraint: off-book gut calls don't get to skip the
    # human-approval lane freely — they need real conviction, and even then
    # are capped to the conservative preset regardless of current appetite.
    if mode == "live" and origin == "exploration":
        if conviction < 0.7:
            mode = "sim"
            notes.append(f"Downgraded to sim: live exploration trades require "
                         f"conviction >= 0.7 (was {conviction:.2f}).")
        else:
            cap = APPETITE_PRESETS["conservative"]["max_quantity"]
            if quantity > cap:
                notes.append(f"Resized {quantity:g} -> {cap:g}: live exploration "
                             f"trades are capped to the conservative preset "
                             f"regardless of current risk appetite.")
                quantity = cap

    note = " ".join(notes)

    try:
        e = J.propose(
            thesis=str(inp.get("thesis", "")).strip(),
            conviction=conviction,
            regime=str(inp.get("regime", "unspecified")),
            strategy=str(inp.get("strategy", "unspecified")),
            side=str(inp.get("side", "buy")).lower(),
            symbol=str(inp.get("symbol", TICKER)),
            quantity=quantity,
            entry_style=str(inp.get("entry_style", "market")).lower(),
            limit_price=(float(inp["limit_price"]) if inp.get("limit_price") not in (None, "") else None),
            time_in_force=str(inp.get("time_in_force", "gfd")).lower(),
            expires_at=inp.get("expires_at"),
            order_tactic=inp.get("order_tactic"),
            horizon_sessions=int(inp.get("horizon_sessions", 5)),
            kill_criteria=str(inp.get("kill_criteria", "")).strip(),
            exit_plan=inp.get("exit_plan") or {},
            mode=mode,
            origin=origin,
            debate_id=inp.get("debate_id"),
            hypothesis_id=inp.get("hypothesis_id"),
        )
    except JournalValidationError as ex:
        return f"Proposal rejected: {ex} Fix the missing field(s) and call propose_trade again."

    if note:
        J._update(e.id, human_notes=note)

    limit = f" @ ${e.limit_price:g}" if e.limit_price else ""
    print(f"\n  ┌─ 📋 PROPOSAL {e.id}")
    print(f"  │  {e.side} {e.quantity:g} {e.symbol} {e.entry_style}{limit}  "
          f"| conviction {e.conviction:.2f} | {e.strategy} / {e.regime}")
    print(f"  │  {e.thesis}")
    print(f"  │  order_tactic: {e.order_tactic} | {e.time_in_force} expires {e.expires_at}")
    print(f"  │  kill_criteria: {e.kill_criteria}")
    print(f"  │  exit_plan: {e.exit_plan}")
    if note:
        print(f"  │  NOTE: {note}")
    print(f"  └─ review it, then:  /approve {e.id}   |   /tweak {e.id} qty=1 limit=687   |   /reject {e.id}\n")
    result = (f"Proposal {e.id} recorded ({e.side} {e.quantity:g} {e.symbol}, "
              f"conviction {e.conviction:.2f}). Awaiting the human's review/approval.")
    return result + f" NOTE: {note}" if note else result


# ------------------------------ execution (host-side) ------------------------
def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _extract_price(text: str):
    """Parse a current price out of an MCP tool result. Robinhood returns price
    fields as STRINGS (e.g. "751.150000"), so a naive isinstance(v, (int,
    float)) check silently matches nothing and falls through to a raw-text
    regex — which can grab a stale reference price (previous_close) instead of
    the live one. Prefer last_trade_price explicitly; only fall back to a
    generic *price* field search (for order review/place responses) after."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = None

    if data is not None:
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if "last_trade_price" in cur:
                    v = _num(cur["last_trade_price"])
                    if v is not None:
                        return v
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        stack = [data]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                for k, v in cur.items():
                    if "price" in k.lower():
                        n = _num(v)
                        if n is not None:
                            return n
                    stack.append(v)
            elif isinstance(cur, list):
                stack.extend(cur)

    m = re.search(r"\b(\d{1,6}\.\d{1,6})\b", text or "")
    return float(m.group(1)) if m else None


def _live_price(symbol: str):
    """Quote for `symbol` — takes it explicitly rather than defaulting to the
    global TICKER, since a basket run has multiple entries in flight with
    different symbols in the same process lifetime (a stale TICKER default
    here would price one ticker's order off another ticker's quote)."""
    try:
        return _extract_price(mcp_call_tool("get_equity_quotes", {"symbols": [symbol]}))
    except Exception:  # noqa: BLE001
        return None


def _extract_quote(text: str) -> dict[str, float]:
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {}
    stack = [payload]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            quote = {}
            for target, keys in (
                ("last", ("last_trade_price", "last_price", "mark_price")),
                ("bid", ("bid_price", "bid")),
                ("ask", ("ask_price", "ask")),
            ):
                for key in keys:
                    value = _num(current.get(key))
                    if value is not None and value > 0:
                        quote[target] = value
                        break
            if quote:
                return quote
            stack.extend(current.values())
        elif isinstance(current, list):
            stack.extend(current)
    return {}


def _live_quote(symbol: str) -> dict[str, float]:
    try:
        return _extract_quote(mcp_call_tool("get_equity_quotes", {"symbols": [symbol]}))
    except Exception:  # noqa: BLE001
        return {}


def _marketable_limit(entry: dict) -> float | None:
    if entry.get("entry_style") != "limit" or entry.get("order_tactic") != "marketable":
        return None
    quote = _live_quote(entry["symbol"])
    market_price = quote.get("ask") if entry["side"] == "buy" else quote.get("bid")
    market_price = market_price or quote.get("last") or _live_price(entry["symbol"])
    if market_price is None:
        return None
    return round(float(market_price) + (0.01 if entry["side"] == "buy" else -0.01), 2)


def _prepare_order_price(entry: dict) -> None:
    marketable = _marketable_limit(entry)
    if marketable is None:
        return
    old = entry.get("limit_price")
    entry["limit_price"] = marketable
    J._update(entry["id"], limit_price=marketable)
    print(f"  [limit] marketable re-quote {old} -> {marketable:.2f} "
          f"for {entry['side']} {entry['symbol']}")


def _qty_str(q) -> str:
    q = float(q)
    return str(int(q)) if q == int(q) else str(q)


def _order_args(entry: dict, include_ref: bool) -> dict:
    """Build Robinhood place/review args (strings, per the MCP schema)."""
    args = {
        "account_number": ACCOUNT,
        "symbol": entry["symbol"],
        "side": entry["side"],
        "type": entry["entry_style"],
        "quantity": _qty_str(entry["quantity"]),
        "time_in_force": entry.get("time_in_force") or "gfd",
        "market_hours": "regular_hours",
    }
    if entry["entry_style"] == "limit" and entry.get("limit_price"):
        args["limit_price"] = f"{float(entry['limit_price']):.2f}"
    if include_ref:
        # Stable idempotency key per journal entry — retries dedup upstream.
        args["ref_id"] = str(uuid.uuid5(uuid.NAMESPACE_OID, entry["id"]))
    return args


def _gate_and_afford(entry: dict) -> tuple[str | None, float]:
    """Shared by execute_approved and execute_sim: risk gate the EXACT order,
    then check it against real buying power. Returns (block_reason_or_None,
    price_used_for_the_check) — never lets a $5 account "fill" a $1,485 order,
    sim or live alike, since buying power is broker truth."""
    gate_order = {"symbol": entry["symbol"], "side": entry["side"],
                  "type": entry["entry_style"], "quantity": entry["quantity"]}
    # The gate's notional cap needs a price, and a market order carries none
    # (issue #4): price it off a live quote so the cap applies to market
    # orders too. Fail closed — no limit price AND no quote means the cap
    # cannot be verified, so the order does not execute.
    quote = _live_price(entry["symbol"])
    ref_price = entry.get("limit_price") or quote
    if not ref_price:
        return ("BLOCKED by risk gate — no limit price and no live quote "
                "available, so the per-order notional cap cannot be verified. "
                "Proposal stays pending.", 0.0)
    gate_order["price"] = ref_price
    decision = evaluate("place_equity_order", gate_order, load_risk_config())
    print(f"  [gate] {decision}")
    if not decision.allowed:
        return "BLOCKED by risk gate — not executed. Proposal stays pending.", 0.0

    if entry.get("limit_price") and quote:
        problem = integrity.price_problem(entry["limit_price"], quote)
        if problem:
            J._update(entry["id"], status="rejected",
                      human_notes=(entry.get("human_notes", "") + f" [integrity] {problem}").strip()[:600])
            events.log_event("mispriced_limit", id=entry["id"], symbol=entry["symbol"],
                             limit=entry["limit_price"], quote=quote)
            return f"BLOCKED by integrity check — {problem}.", 0.0
    px = entry.get("limit_price") or quote or entry.get("snapshot_price") or 0
    notional = float(px) * float(entry["quantity"])
    try:
        if not ACCOUNT:
            raise RuntimeError("ROBINHOOD_ACCOUNT_NUMBER is not configured")
        bp = account_standing(ACCOUNT)["buying_power"]
    except Exception as exc:  # noqa: BLE001
        return (f"BLOCKED — could not verify live buying power ({exc}); "
                "order was not executed.", px)
    if notional > bp + 0.01:
        afford = (bp / px) if px else 0
        return (f"BLOCKED — insufficient buying power: order ~${notional:.2f} vs "
                f"available ${bp:.2f}. You could afford ~{afford:.4f} share. "
                f"Reduce size (/tweak) or fund the account.", px)
    print(f"  [affordability] order ~${notional:.2f} vs buying power "
          f"${bp if bp is None else round(bp, 2)} — OK")
    return None, px


def _sim_fill_price(entry: dict, px: float):
    """Paper fill price, or None if the order would not have filled. A limit
    buy fills at the quote when marketable (not at its own limit, which could
    be anywhere), and a non-marketable limit does not fill at all."""
    quote = _live_price(entry["symbol"])
    if entry["entry_style"] == "limit" and entry.get("limit_price"):
        if quote is None:
            return float(entry["limit_price"])
        return integrity.sim_limit_fill(entry["limit_price"], quote)
    return quote or entry.get("limit_price") or entry.get("snapshot_price") or px or None


def execute_sim(entry: dict) -> str:
    """Autonomous SIM lane: risk gate -> simulated fill -> journaled OPEN.
    No human approval step — this is what lets the desk run without a human
    in the loop, bounded only by risk_gate + affordability (same as live)."""
    _prepare_order_price(entry)
    reason, px = _gate_and_afford(entry)
    if reason:
        return reason
    fill = _sim_fill_price(entry, px)
    if fill is None:
        J._update(entry["id"], status="rejected",
                  human_notes=(entry.get("human_notes", "") + " [sim] limit not marketable — would not have filled").strip()[:600])
        return "SIM: limit not marketable at the current quote — no fill, proposal closed."
    J.open_sim(entry["id"], fill_price=float(fill), filled_qty=float(entry["quantity"]))
    return (f"SIM fill: {entry['quantity']:g} {entry['symbol']} @ ${float(fill):.2f}. "
            f"Journaled as open (mode=sim).")


def execute_approved(entry: dict) -> str:
    """Deterministic: risk gate the EXACT approved order, then execute. No LLM."""
    _prepare_order_price(entry)
    reason, _px = _gate_and_afford(entry)
    if reason:
        return reason

    if LIVE_EXECUTION:
        if not ACCOUNT:
            return "No ROBINHOOD_ACCOUNT_NUMBER in .env — cannot place a live order."
        if float(entry["quantity"]) > LIVE_MAX_SHARES:
            return (f"Live ramp cap: live orders are limited to {LIVE_MAX_SHARES} "
                    f"share(s) for now. /tweak the size down to go live.")
        # 1) Pre-trade review — REAL call, but no order is placed.
        try:
            review = mcp_call_tool("review_equity_order", _order_args(entry, include_ref=False))
        except Exception as ex:  # noqa: BLE001
            return f"Pre-trade review failed: {ex}. Proposal stays approved."
        print(f"  [review] {review[:600]}")
        # 2) Typed confirmation — the real-money gate.
        est = (entry.get("limit_price") or _live_price(entry["symbol"]) or entry.get("snapshot_price") or 0) \
            * float(entry["quantity"])
        confirm = input(f"  ⚠ PLACE REAL ORDER — {entry['quantity']:g} {entry['symbol']} "
                        f"~${est:.0f}. Type LIVE to confirm: ").strip()
        if confirm != "LIVE":
            return "Aborted — not confirmed. Proposal stays approved (re-/approve to retry)."
        # 3) Place — idempotent via ref_id.
        try:
            raw = mcp_call_tool("place_equity_order", _order_args(entry, include_ref=True))
        except Exception as ex:  # noqa: BLE001
            return f"LIVE place failed: {ex}. Proposal stays approved (re-/approve to retry)."
        print(f"  [order] {raw[:400]}")
        outcome = _journal_live_buy(entry, raw)
        return f"LIVE order: {outcome}"
    else:
        fill = _sim_fill_price(entry, 0)
        if fill is None:
            return "SIMULATED: limit not marketable at the current quote — no fill."

    # Never journal a paper fill as a real one: sweep places a REAL sell
    # for any mode="live" position it finds open.
    J._update(entry["id"], mode="sim")
    J.open_sim(entry["id"], fill_price=float(fill), filled_qty=float(entry["quantity"]))
    return (f"SIMULATED fill: {entry['quantity']:g} {entry['symbol']} "
            f"@ ${float(fill):.2f}. Journaled as open.")


def _journal_live_buy(entry: dict, raw: str) -> str:
    """Record a placed live buy by what the broker reports, not by assuming a
    fill: a market order can be queued/unconfirmed (or rejected) at the moment
    place_equity_order returns. Only a "filled" order becomes status=executed;
    anything pending is journaled as submitted and settled by sweep's
    reconcile pass."""
    ref = str(uuid.uuid5(uuid.NAMESPACE_OID, entry["id"]))
    if str(raw).lstrip().startswith("API error"):
        # mcp_call_tool returns broker errors as text instead of raising; this
        # is a refusal, so nothing was bought and nothing needs reconciling.
        J._update(entry["id"], status="rejected",
                  human_notes=(entry.get("human_notes", "") + f" [broker] {str(raw)[:200]}").strip()[:600])
        return f"broker refused the order ({str(raw)[:160]}) — nothing was bought."
    order = order_state.match_record(raw, ref_id=ref) or order_state.match_record(raw)
    if order is None:
        J._update(entry["id"], status="reconciliation_required", broker_order_ref_id=ref)
        return ("order placed but the broker response was unparseable — marked "
                "reconciliation_required; sweep will look it up by ref_id.")
    kind = order_state.classify(order)
    ids = dict(broker_order_id=str(order["id"]), broker_order_state=str(order["state"]),
               broker_order_ref_id=ref)
    qty = order_state.filled_quantity(order)
    px = order_state.average_price(order) or entry.get("limit_price") or entry.get("snapshot_price")
    if kind == "filled":
        J.mark_executed(entry["id"], fill_price=float(px), filled_qty=qty or float(entry["quantity"]),
                        broker_order_id=ids["broker_order_id"], broker_order_state=ids["broker_order_state"])
        J._update(entry["id"], broker_order_ref_id=ref)
        return f"FILLED {qty or float(entry['quantity']):g} {entry['symbol']} @ ${float(px):.2f}."
    if kind == "rejected":
        J._update(entry["id"], status="rejected", **ids)
        return f"broker {order['state']} the order — nothing was bought."
    J._update(entry["id"], status=kind, **ids)
    return f"order {order['state']} at the broker — journaled as {kind}; sweep will reconcile the fill."


def execute_autonomous(entry: dict, *, allow_resize: bool = True) -> str:
    """Committee proposals under AUTONOMOUS_MAX_NOTIONAL execute for real with
    NO human confirmation — this is the one path in the whole codebase that
    places a live order without a typed "LIVE". Called only from
    committee.py's make_h_pm_propose, and only after it has independently
    confirmed the same notional cap (belt-and-suspenders: this function
    re-checks so it is never the only place enforcing it).

    Every other guardrail is identical to execute_approved: risk_gate +
    buying-power check via _gate_and_afford, the same LIVE_MAX_SHARES ramp
    cap, a real pre-trade review call, and the same idempotent ref_id so a
    retry can never double-fill."""
    if not LIVE_EXECUTION:
        return "Not armed (SPY_LIVE unset) — autonomous execution skipped; proposal stays pending."
    if not ACCOUNT:
        return "No ROBINHOOD_ACCOUNT_NUMBER configured — cannot place a live order."
    _prepare_order_price(entry)

    max_notional, target_notional = AUTONOMOUS_MAX_NOTIONAL, AUTONOMOUS_TARGET_NOTIONAL
    if entry.get("hypothesis_id"):
        from playbook import Playbook
        hyp = Playbook().get(entry["hypothesis_id"])
        if hyp and hyp.get("status") == "trial":
            max_notional = target_notional = TRIAL_MAX_NOTIONAL

    est_price = entry.get("limit_price") or _live_price(entry["symbol"]) or entry.get("snapshot_price") or 0
    notional = float(est_price) * float(entry["quantity"])
    if notional > max_notional and entry["side"] == "buy" and float(est_price) > 0:
        if not allow_resize:
            return (f"${notional:.2f} exceeds the ${max_notional:.0f} autonomous cap; "
                    "no order submitted because this request does not permit quantity resizing.")
        # Shrink to a fractional market order rather than punting to a human:
        # the committee proposes whole shares, which for a $50 sleeve are
        # nearly always over the cap. Robinhood only allows fractional shares
        # as market orders, so a limit entry becomes a market entry.
        qty = math.floor(target_notional / float(est_price) * 1e6) / 1e6
        if qty <= 0:
            return "Fractional resize rounds to zero shares — leaving queued."
        note = (f"Autonomous fractional resize: {entry['quantity']:g} -> {qty:g} sh "
                f"(~${qty * float(est_price):.2f}), {entry['entry_style']} -> market.")
        J._update(entry["id"], quantity=qty, entry_style="market",
                  human_notes=(entry.get("human_notes", "") + " " + note).strip())
        entry.update(quantity=qty, entry_style="market")
        print(f"  [autonomous] {note}")
        notional = float(est_price) * qty
    if notional > max_notional:
        return (f"${notional:.2f} exceeds the ${max_notional:.0f} autonomous cap — "
                f"leaving queued for human /approve via advisor.py.")
    if float(entry["quantity"]) > LIVE_MAX_SHARES:
        return (f"Live ramp cap: live orders are limited to {LIVE_MAX_SHARES} share(s) — "
                f"leaving queued for human /approve via advisor.py.")
    if float(entry["quantity"]) != int(float(entry["quantity"])) and entry["entry_style"] == "limit":
        # Robinhood rejects fractional LIMIT orders (400); fractional is market-only.
        J._update(entry["id"], entry_style="market")
        entry["entry_style"] = "market"
        print("  [autonomous] fractional quantity: limit -> market (broker allows fractional market only)")

    # Portfolio-wide exposure cap — a per-order cap alone doesn't stop a
    # basket of tickers from stacking past the sleeve in aggregate. Valued
    # at each open live position's own fill price x filled qty (no extra
    # live-quote calls — this is a cap check, not a mark-to-market).
    # Orders still in flight at the broker count too (at their entry price),
    # otherwise a queued order is invisible to the cap until it fills.
    in_flight = {e["id"]: e for e in J.open_positions() + J.orders_needing_reconciliation()
                 if e.get("mode") == "live"}
    open_notional = sum(
        (e.get("fill_price") or e.get("limit_price") or e.get("snapshot_price") or 0)
        * (e.get("filled_qty") or e.get("quantity") or 0)
        for e in in_flight.values())
    sleeve_cap = sleeve.sleeve_value()
    if open_notional + notional > sleeve_cap:
        events.log_event("cap_blocked", symbol=entry["symbol"], notional=round(notional, 2),
                         open_notional=round(open_notional, 2), sleeve_value=round(sleeve_cap, 2))
        return (f"Would exceed sleeve exposure cap (open ${open_notional:.2f} + this "
                f"${notional:.2f} > sleeve ${sleeve_cap:.2f}) — leaving queued for "
                f"human /approve via advisor.py.")

    reason, _px = _gate_and_afford(entry)
    if reason:
        return reason

    try:
        review = mcp_call_tool("review_equity_order", _order_args(entry, include_ref=False))
    except Exception as ex:  # noqa: BLE001
        return f"Pre-trade review failed: {ex}. Proposal stays pending (not executed)."
    print(f"  [autonomous review] {review[:600]}")

    try:
        raw = mcp_call_tool("place_equity_order", _order_args(entry, include_ref=True))
    except Exception as ex:  # noqa: BLE001
        return f"Autonomous LIVE place failed: {ex}. Proposal stays pending (not executed)."
    print(f"  [autonomous order] {raw[:400]}")

    outcome = _journal_live_buy(entry, raw)
    return (f"AUTONOMOUS LIVE {entry['quantity']:g} {entry['symbol']} (~${notional:.2f}, "
            f"under the ${max_notional:.0f} cap): {outcome} No human confirmation.")
