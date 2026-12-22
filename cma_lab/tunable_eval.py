"""
Does a proposed parameter change hold up? Evaluate the momentum gate with the
current tunables vs a candidate on the same basket history.

The history is split in two: an earlier segment and a held-out recent segment.
A candidate is accepted only if, pooled across the basket,
  - the held-out segment has at least MIN_TRADES trades for BOTH parameter sets
    (otherwise the answer is "inconclusive", which is a rejection),
  - candidate expectancy on the held-out segment is not worse than the current one,
  - and it is not materially worse on the earlier segment either (guards against
    a value that only fits the most recent weeks).
The agent never sees which numbers will be used for the verdict beyond this rule.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "backtest"))
sys.path.insert(0, str(HERE.parent / "spy_decision_engine"))

from engine import run_backtest  # noqa: E402
from strategies import Bar, Signal, StrategyContext, _atr, _vwap_20  # noqa: E402
from utils.indicators import calculate_ema, calculate_rsi  # noqa: E402

MIN_TRADES = 15
HELD_OUT_FRACTION = 0.4
EARLIER_TOLERANCE = 0.002      # candidate may be at most 0.2%/trade worse on the earlier segment
MIN_BARS = 120


def make_gate(params: dict) -> Callable[[StrategyContext], Optional[Signal]]:
    fast, slow = int(params["ema_fast_period"]), int(params["ema_slow_period"])
    lo, hi = params["rsi_bullish_min"], params["rsi_bullish_max"]

    def momentum_gate(ctx: StrategyContext) -> Optional[Signal]:
        bars = ctx.bars
        closes = [b.close for b in bars]
        if len(bars) < max(30, slow + 5):
            return None
        ef, es = calculate_ema(closes, fast), calculate_ema(closes, slow)
        rsi, vwap, atr = calculate_rsi(closes, 14), _vwap_20(bars), _atr(bars)
        if not (ef and es and vwap and atr):
            return None
        price = closes[-1]
        if ef[-1] > es[-1] and price > vwap and lo <= rsi <= hi:
            return Signal(side="buy", target=price + 1.5 * atr, stop=price - 1.0 * atr,
                          time_stop_days=10, conviction=0.5, rationale="momentum gate")
        return None
    return momentum_gate


def _segment(params: dict, bars_by_ticker: dict[str, list[Bar]], held_out: bool) -> dict:
    gate = make_gate(params)
    pnl_pct, n = 0.0, 0
    for ticker, bars in bars_by_ticker.items():
        split = int(len(bars) * (1 - HELD_OUT_FRACTION))
        res = run_backtest(gate, bars, ticker=ticker, min_lookback=40,
                           evaluation_start_index=split if held_out else 0)
        trades = [t for t in res.trades
                  if (t.entry_date >= bars[split].date) == held_out]
        for t in trades:
            pnl_pct += t.pnl_pct
            n += 1
    return {"n": n, "expectancy": (pnl_pct / n) if n else 0.0}


def evaluate(current: dict, candidate: dict, bars_by_ticker: dict[str, list[Bar]]) -> dict:
    usable = {t: b for t, b in bars_by_ticker.items() if len(b) >= MIN_BARS}
    if not usable:
        return {"accept": False, "reason": "no basket history with enough bars"}
    cur_h, cand_h = _segment(current, usable, True), _segment(candidate, usable, True)
    cur_e, cand_e = _segment(current, usable, False), _segment(candidate, usable, False)
    out = {"current": {"held_out": cur_h, "earlier": cur_e},
           "candidate": {"held_out": cand_h, "earlier": cand_e}}
    if cur_h["n"] < MIN_TRADES or cand_h["n"] < MIN_TRADES:
        return {**out, "accept": False,
                "reason": f"inconclusive: held-out trades current={cur_h['n']} candidate={cand_h['n']} "
                          f"(need {MIN_TRADES} each)"}
    if cand_h["expectancy"] < cur_h["expectancy"]:
        return {**out, "accept": False, "reason": "candidate is worse on the held-out segment"}
    if cand_e["expectancy"] < cur_e["expectancy"] - EARLIER_TOLERANCE:
        return {**out, "accept": False, "reason": "candidate is materially worse on the earlier segment"}
    return {**out, "accept": True, "reason": "not worse on held-out data, not materially worse earlier"}
