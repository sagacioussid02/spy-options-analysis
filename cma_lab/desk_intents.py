"""Plain-language desk tools: "should I buy X?", "buy N of X", "sell N of X",
"how is X doing?".

Each one wraps the existing pieces (trade_analyst reviews, risk config,
broker reads) and returns a short answer a voice or chat assistant can read
out. None of them places an order. Buy and sell return a review_id; the order
is only sent when the caller then uses the confirm tool for its channel
(``execute_confirmed_trade`` over MCP, ``place_desk_order`` over Sutra),
which repeats every risk, buying-power and sellable-share check.

Broker calls here are reads only (get_equity_quotes, get_equity_positions,
get_portfolio), so they also pass the Sutra adapter's broker guard.
"""
from __future__ import annotations

import json
import math
from typing import Any

# Robinhood accepts fractional market orders; four decimals keeps a $1 order
# on a $1,000 share meaningful without sending noise digits.
QTY_DECIMALS = 4


def _symbol(ticker: str) -> str:
    return str(ticker or "").strip().upper()


def _floor_qty(value: float) -> float:
    factor = 10 ** QTY_DECIMALS
    return math.floor(value * factor) / factor


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def get_quote(symbol: str) -> dict[str, Any]:
    """Last price, prior close and day change for one symbol."""
    from lab import mcp_call_tool

    payload = json.loads(mcp_call_tool("get_equity_quotes", {"symbols": [symbol]}))
    for item in (payload.get("data") or {}).get("results", []) or []:
        if str(item.get("symbol", "")).upper() != symbol:
            continue
        quote = item.get("quote") or {}
        last = _num(quote.get("last_trade_price")) or _num(quote.get("last_non_reg_trade_price"))
        prev = _num(quote.get("adjusted_previous_close")) or _num(quote.get("previous_close"))
        out: dict[str, Any] = {"price": last, "previous_close": prev,
                               "bid": _num(quote.get("bid_price")), "ask": _num(quote.get("ask_price"))}
        if last is not None and prev:
            out["day_change"] = round(last - prev, 4)
            out["day_change_pct"] = round((last - prev) / prev * 100, 2)
        return out
    raise LookupError(f"no quote returned for {symbol}")


def get_position(symbol: str) -> dict[str, Any] | None:
    """Broker-held shares of one symbol, or None when none are held."""
    from execution import ACCOUNT
    from lab import mcp_call_tool

    if not ACCOUNT:
        raise RuntimeError("ROBINHOOD_ACCOUNT_NUMBER is not configured for this process.")
    payload = json.loads(mcp_call_tool("get_equity_positions", {"account_number": ACCOUNT}))
    for pos in (payload.get("data") or {}).get("positions", []) or []:
        if str(pos.get("symbol", "")).upper() == symbol:
            qty = _num(pos.get("quantity")) or 0.0
            if qty <= 0:
                return None
            return {"quantity": qty,
                    "sellable": _num(pos.get("shares_available_for_sells")) or 0.0,
                    "average_cost": _num(pos.get("average_buy_price"))}
    return None


def _buying_power() -> float | None:
    from execution import ACCOUNT
    from lab import account_standing

    if not ACCOUNT:
        return None
    return _num(account_standing(ACCOUNT).get("buying_power"))


def _next_step(review: dict[str, Any], confirm_tool: str) -> str:
    label = (review.get("judgment") or {}).get("label")
    status = review.get("status")
    rid = review.get("review_id")
    if status == "running":
        return (f"Analysis is still running. Check again with get_trade_analysis_details(review_id={rid!r}) "
                f"before deciding. Nothing has been ordered.")
    if status != "complete":
        return "Analysis failed, so there is nothing to confirm. Nothing has been ordered."
    extra = ", acknowledge_doubts=true" if label == "doubt" else ""
    return (f"Nothing has been ordered. If the user says yes, call {confirm_tool}"
            f"(review_id={rid!r}, confirm=true{extra}).")


def _answer(review: dict[str, Any], *, side: str, symbol: str, quantity: float,
            price: float | None, confirm_tool: str, extra: dict[str, Any]) -> dict[str, Any]:
    judgment = review.get("judgment") or {}
    label = judgment.get("label")
    verdict = {"confident": "yes", "doubt": "not convinced"}.get(label, "no verdict yet")
    out: dict[str, Any] = {
        "ticker": symbol,
        "side": side,
        "quantity": quantity,
        "price": price,
        ("estimated_cost" if side == "buy" else "estimated_proceeds"):
            round(price * quantity, 2) if price else None,
        "verdict": verdict,
        "summary": judgment.get("summary") or review.get("message") or review.get("error"),
        "doubts": judgment.get("doubts", []),
        "trend": judgment.get("trend"),
        "engine_signal": judgment.get("engine_signal"),
        "review_id": review.get("review_id"),
        "analysis_status": review.get("status"),
        "order_submitted": False,
        "next_step": _next_step(review, confirm_tool),
    }
    out.update(extra)
    return out


def should_i_buy(ticker: str, quantity: float | None = None, dollars: float | None = None,
                 *, wait_seconds: int = 120,
                 confirm_tool: str = "execute_confirmed_trade") -> dict[str, Any]:
    """Analyse a buy and give a verdict. Sizing: quantity, else dollars, else
    the largest order the risk limits and buying power allow (at most 1 share)."""
    from risk_gate import load_risk_config
    from trade_analyst import start_trade_review

    symbol = _symbol(ticker)
    cfg = load_risk_config()
    allowed = {s.upper() for s in cfg.symbol_whitelist}
    if symbol not in allowed:
        return {"error": f"{symbol} is not on the desk's trade list.",
                "allowed_symbols": sorted(allowed), "order_submitted": False}
    if quantity is not None and dollars is not None:
        return {"error": "Give quantity or dollars, not both.", "order_submitted": False}
    try:
        quote = get_quote(symbol)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Could not get a quote for {symbol}: {exc}", "order_submitted": False}
    price = quote.get("price")
    if not price:
        return {"error": f"No usable price for {symbol}.", "order_submitted": False}
    try:
        buying_power = _buying_power()
    except Exception:  # noqa: BLE001
        buying_power = None

    if quantity is not None:
        qty, sizing = _num(quantity), "requested shares"
    elif dollars is not None:
        amount = _num(dollars)
        qty, sizing = (_floor_qty(amount / price) if amount else None), f"${amount:g} requested"
    else:
        budget = min(x for x in (cfg.max_notional_per_order, buying_power) if x is not None)
        qty = _floor_qty(min(1.0, cfg.max_quantity, budget / price))
        sizing = "largest order the limits and buying power allow (max 1 share)"
    if not qty or qty <= 0:
        return {"error": f"That is less than the smallest order for {symbol} at ${price:,.2f}.",
                "buying_power": buying_power, "order_submitted": False}
    cost = price * qty
    if buying_power is not None and cost > buying_power:
        return {"error": f"{qty:g} {symbol} costs about ${cost:,.2f}; buying power is ${buying_power:,.2f}.",
                "price": price, "buying_power": buying_power, "order_submitted": False}

    review = start_trade_review(symbol, "buy", qty, "market", None, wait_seconds)
    if review.get("error") and not review.get("review_id"):
        return {**review, "order_submitted": False}
    return _answer(review, side="buy", symbol=symbol, quantity=qty, price=price,
                   confirm_tool=confirm_tool,
                   extra={"sizing": sizing, "buying_power": buying_power,
                          "day_change_pct": quote.get("day_change_pct")})


def prepare_sell(ticker: str, quantity: float | None = None, *, wait_seconds: int = 120,
                 confirm_tool: str = "execute_confirmed_trade") -> dict[str, Any]:
    """Check held shares and analyse a sell-to-close. Default: all sellable shares."""
    from trade_analyst import start_trade_review

    symbol = _symbol(ticker)
    try:
        position = get_position(symbol)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"Could not read the {symbol} position: {exc}", "order_submitted": False}
    if not position or position["sellable"] <= 0:
        return {"error": f"You hold no sellable {symbol} shares. Shorting is disabled.",
                "order_submitted": False}
    qty = position["sellable"] if quantity is None else _num(quantity)
    if not qty or qty <= 0:
        return {"error": "quantity must be a positive number.", "order_submitted": False}
    if qty > position["sellable"]:
        return {"error": f"You can sell at most {position['sellable']:g} {symbol}.",
                "order_submitted": False}
    try:
        quote = get_quote(symbol)
    except Exception:  # noqa: BLE001
        quote = {}
    price = quote.get("price")

    review = start_trade_review(symbol, "sell", qty, "market", None, wait_seconds)
    if review.get("error") and not review.get("review_id"):
        return {**review, "order_submitted": False}
    extra: dict[str, Any] = {"shares_held": position["quantity"],
                             "average_cost": position["average_cost"]}
    if price and position["average_cost"]:
        extra["gain_loss_on_sale"] = round((price - position["average_cost"]) * qty, 2)
    return _answer(review, side="sell", symbol=symbol, quantity=qty, price=price,
                   confirm_tool=confirm_tool, extra=extra)


def how_is_stock_doing(ticker: str) -> dict[str, Any]:
    """Price and day change, your position and its gain or loss, and the
    desk's latest view of the ticker. Read-only; any symbol."""
    from journal import TradeJournal

    symbol = _symbol(ticker)
    if not symbol:
        return {"error": "ticker is required."}
    out: dict[str, Any] = {"ticker": symbol}
    try:
        out.update(get_quote(symbol))
    except Exception as exc:  # noqa: BLE001
        out["quote_error"] = str(exc)
    try:
        position = get_position(symbol)
    except Exception as exc:  # noqa: BLE001
        position, out["position_error"] = None, str(exc)
    if position:
        price, cost = out.get("price"), position["average_cost"]
        if price is not None:
            position["market_value"] = round(price * position["quantity"], 2)
        if price is not None and cost:
            position["unrealized_gain"] = round((price - cost) * position["quantity"], 2)
            position["unrealized_gain_pct"] = round((price - cost) / cost * 100, 2)
    out["position"] = position

    # The desk's latest view: a recent trade review, else the engine report if
    # it is for this ticker.
    try:
        from trade_analyst import _all_reviews

        reviews = [r for r in _all_reviews().values()
                   if (r.get("request") or {}).get("ticker") == symbol and r.get("status") == "complete"]
        if reviews:
            latest = max(reviews, key=lambda r: r.get("created_at", ""))
            j = latest.get("judgment") or {}
            out["latest_analysis"] = {"at": latest.get("created_at"), "side": latest["request"].get("side"),
                                      "verdict": j.get("label"), "trend": j.get("trend"),
                                      "summary": j.get("summary")}
    except Exception:  # noqa: BLE001
        pass
    try:
        from trade_intent import DEFAULT_DECISION_PATH, load_decision

        decision = load_decision(DEFAULT_DECISION_PATH, expected_ticker=symbol)
        out["engine_view"] = {k: decision.get(k) for k in ("decision", "final_score", "confidence",
                                                           "generated_at")}
    except Exception:  # noqa: BLE001
        out["engine_view"] = None
    open_entries = [e for e in TradeJournal().open_positions()
                    if str(e.get("symbol", "")).upper() == symbol]
    out["desk_open_trades"] = [{"id": e.get("id"), "mode": e.get("mode"),
                                "fill_price": e.get("fill_price"), "filled_qty": e.get("filled_qty"),
                                "exit_plan": e.get("exit_plan")}
                               for e in open_entries]
    return out
