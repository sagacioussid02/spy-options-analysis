"""
Chunk 4 — the deterministic risk gate.

This is the guardrail that does NOT depend on the model's judgment. It's plain
Python that inspects an order BEFORE it ever reaches your approval prompt. If the
order violates a hard limit, it's auto-denied and you're never even asked — so a
runaway agent can't pester you into approving something dangerous, and an order
that slips past the prompt (fat-finger 'y') still can't break a limit.

Design principle from the migration plan: "Risk gate validates limits and account
constraints before execution." Keep this as code, never as an LLM agent — limits
must be unbypassable.

This system trades shares only. Every option order tool (any tool whose name
mentions "option") is denied outright, so enabling options on the Robinhood
account can never let an agent trade them.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from lab import TICKER_BASKET, lab_env
from store import store

# The single active ticker (see lab.py) — same env/`.env` lookup lab.py's
# own TICKER constant uses, so risk_gate and every agent agree on it.
TICKER = lab_env("TICKER", "SPY")

# Tool-name classification (equity only).
PLACE_TOOLS = {"place_equity_order"}
CANCEL_TOOLS = {"cancel_equity_order"}
SIMULATE_TOOLS = {"review_equity_order"}  # no state change


@dataclass
class RiskConfig:
    """Hard limits. Tune per your risk tolerance; these are conservative."""
    kill_switch: bool = False              # True => block ALL order activity
    symbol_whitelist: tuple = tuple(TICKER_BASKET)  # only these underlyings may be traded
    allowed_sides: tuple = ("buy",)        # long-only (Robinhood agentic = long only anyway)
    max_quantity: float = 5                # max shares per order
    max_notional_per_order: float = 1500.0 # $ cap per order; a usable price is required (fail closed without one)
    allow_simulations: bool = True         # review_* (dry-run) calls allowed


# Option order tools Robinhood exposes or may expose. Always denied; is_option_tool
# also catches any future tool whose name mentions options.
OPTION_ORDER_TOOLS = {"place_option_order", "review_option_order", "cancel_option_order"}


def is_option_tool(tool_name: str) -> bool:
    return tool_name in OPTION_ORDER_TOOLS or "option" in (tool_name or "").lower()


@dataclass
class RiskDecision:
    allowed: bool
    reasons: list = field(default_factory=list)

    def __str__(self) -> str:
        verdict = "ALLOW" if self.allowed else "DENY"
        return f"[risk-gate {verdict}] " + "; ".join(self.reasons)


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def evaluate(tool_name: str, tool_input: dict, cfg: RiskConfig) -> RiskDecision:
    """
    Decide whether an order tool call is permitted by the hard limits.

    Returns RiskDecision(allowed, reasons). `reasons` always explains why — both
    for denials (so you/the agent know what to fix) and approvals (audit trail).
    """
    tool_input = tool_input or {}

    # 0. Options are not traded by this system, ever.
    if is_option_tool(tool_name):
        return RiskDecision(False, ["options trading is not supported: this system trades shares only"])

    # 1. Kill switch: blocks every state-changing order tool, unconditionally.
    if cfg.kill_switch and (tool_name in PLACE_TOOLS or tool_name in CANCEL_TOOLS):
        return RiskDecision(False, ["KILL SWITCH active — all order activity blocked"])

    # 2. Cancels reduce risk — always permit (unless kill switch already blocked).
    if tool_name in CANCEL_TOOLS:
        return RiskDecision(True, ["cancel is risk-reducing — permitted"])

    # 3. Simulations / reviews never move money.
    if tool_name in SIMULATE_TOOLS:
        if cfg.allow_simulations:
            return RiskDecision(True, ["dry-run review — no state change"])
        return RiskDecision(False, ["simulations disabled in config"])

    # 4. Anything that isn't a place-order tool is out of scope (reads, watchlists).
    if tool_name not in PLACE_TOOLS:
        return RiskDecision(True, [f"{tool_name} is not an order tool — out of scope"])

    # 5. It's a real order. Run the hard checks.
    reasons: list = []
    symbol = str(tool_input.get("symbol") or "").upper()
    side = str(tool_input.get("side") or "").lower()
    qty = _num(tool_input.get("quantity") or tool_input.get("shares"))
    price = _num(tool_input.get("price") or tool_input.get("limit_price"))

    whitelist = {s.upper() for s in cfg.symbol_whitelist}
    if not symbol:
        reasons.append("no symbol present in order")
    elif symbol not in whitelist:
        reasons.append(f"symbol {symbol!r} not in whitelist {sorted(whitelist)}")

    if side and side not in cfg.allowed_sides:
        reasons.append(f"side {side!r} not allowed (allowed: {list(cfg.allowed_sides)})")

    if qty is None:
        reasons.append("quantity missing/unparseable")
    elif qty > cfg.max_quantity:
        reasons.append(f"quantity {qty:g} exceeds max {cfg.max_quantity:g}")
    elif qty <= 0:
        reasons.append(f"quantity {qty:g} must be positive")

    # Notional check. A place order with a
    # quantity but NO usable price used to skip this check entirely — and a
    # market order carries no limit price, so the cap was bypassable through
    # any market order (issue #4). Call sites now attach a reference price
    # (the limit price, else a live quote); if none could be obtained, fail
    # closed: an order whose notional cannot be verified does not pass.
    if qty is not None and qty > 0:
        if price is None or price <= 0:
            reasons.append(
                "no usable price — per-order notional cap cannot be verified; "
                "denied (fail closed)"
            )
        else:
            notional = price * qty
            if notional > cfg.max_notional_per_order:
                reasons.append(
                    f"notional ${notional:,.0f} exceeds cap ${cfg.max_notional_per_order:,.0f}"
                )

    if reasons:
        return RiskDecision(False, reasons)
    return RiskDecision(True, [f"{tool_name} passes all hard limits"])


def evaluate_close(symbol: str, quantity: float, cfg: RiskConfig) -> RiskDecision:
    """Gate for sweep.py's deterministic real sell order that closes an
    already-open live position at its stop/target/time_stop. Deliberately
    NOT the same path evaluate() uses for opening orders: allowed_sides is
    hard-locked to buy-only (see RiskConfig) so no LLM-callable tool can
    ever place a sell — this exists only for the host-side, non-LLM close
    path, and only checks the things that matter for closing a position you
    already hold: the kill switch, and that you're not trying to sell more
    than the hard per-order ceiling allows."""
    if cfg.kill_switch:
        return RiskDecision(False, ["KILL SWITCH active — all order activity blocked"])
    symbol = (symbol or "").upper()
    # No whitelist check: this only closes a position the journal already holds,
    # and a ticker dropped from the basket must still be sellable.
    if not symbol:
        return RiskDecision(False, ["missing symbol"])
    qty = _num(quantity)
    if qty is None or qty <= 0:
        return RiskDecision(False, [f"quantity {quantity!r} must be a positive number"])
    if qty > HARD_MAX_QUANTITY:
        return RiskDecision(False, [f"quantity {qty:g} exceeds hard ceiling {HARD_MAX_QUANTITY:g}"])
    return RiskDecision(True, ["closing sell passes kill-switch + quantity checks"])


# ===================== runtime overrides (copilot-tweakable) =================
# The copilot can adjust these within HARD caps. Stored in the "risk_overrides"
# collection (risk_overrides.json locally) so the change persists and the
# guarded trading agent picks it up on its next run.

APPETITE_PRESETS = {
    "conservative": {"max_quantity": 1, "max_notional_per_order": 700.0},
    "moderate":     {"max_quantity": 3, "max_notional_per_order": 1500.0},
    "aggressive":   {"max_quantity": 5, "max_notional_per_order": 3000.0},
}
# Absolute ceilings the copilot can NEVER exceed, no matter what it's told.
HARD_MAX_QUANTITY = 10
HARD_MAX_NOTIONAL = 5000.0


def load_overrides() -> dict:
    return store().load("risk_overrides", {}) or {}


def save_overrides(overrides: dict) -> None:
    store().save("risk_overrides", overrides)


def load_risk_config() -> RiskConfig:
    """Build the effective RiskConfig: conservative defaults, with copilot
    overrides applied and clamped to the hard ceilings. The shares-only,
    long-only posture is POLICY-LOCKED — never overridable from chat."""
    cfg = RiskConfig()
    ov = load_overrides()

    appetite = ov.get("risk_appetite")
    if appetite in APPETITE_PRESETS:
        cfg.max_quantity = APPETITE_PRESETS[appetite]["max_quantity"]
        cfg.max_notional_per_order = APPETITE_PRESETS[appetite]["max_notional_per_order"]

    if ov.get("max_quantity") is not None:
        cfg.max_quantity = max(1, min(float(ov["max_quantity"]), HARD_MAX_QUANTITY))
    if ov.get("max_notional_per_order") is not None:
        cfg.max_notional_per_order = min(float(ov["max_notional_per_order"]), HARD_MAX_NOTIONAL)
    if "kill_switch" in ov:
        cfg.kill_switch = bool(ov["kill_switch"])

    return cfg


# --------------------------- self-test / demo --------------------------------
if __name__ == "__main__":
    cfg = RiskConfig()  # SPY-only, long-only, max 5, $1500 cap
    cases = [
        ("place_equity_order", {"symbol": "SPY", "side": "buy", "quantity": 3, "price": 400}),
        ("place_equity_order", {"symbol": "TSLA", "side": "buy", "quantity": 1}),       # bad symbol
        ("place_equity_order", {"symbol": "SPY", "side": "sell", "quantity": 1}),        # bad side
        ("place_equity_order", {"symbol": "SPY", "side": "buy", "quantity": 50}),        # too many
        ("place_option_order", {"underlying": "SPY", "side": "buy", "contracts": 2, "price": 3.0}),  # blocked: shares only
        ("review_equity_order", {"symbol": "SPY", "side": "buy", "quantity": 100}),      # dry-run ok
        ("get_portfolio", {"account_number": "123"}),                                     # read, out of scope
    ]
    print("RiskConfig:", cfg, "\n")
    for name, inp in cases:
        d = evaluate(name, inp, cfg)
        print(f"{name:22} {inp}")
        print(f"    -> {d}\n")

    print("--- kill switch ON ---")
    kcfg = RiskConfig(kill_switch=True)
    print(evaluate("place_equity_order", {"symbol": "SPY", "side": "buy", "quantity": 1}, kcfg))
    print(evaluate("cancel_equity_order", {"account_number": "1", "order_id": "x"}, kcfg))

