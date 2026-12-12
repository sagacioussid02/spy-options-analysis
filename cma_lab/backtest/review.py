"""Bounded JSON backtest runner for the asynchronous trade analyst."""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

CMA_DIR = Path(__file__).resolve().parent.parent
if str(CMA_DIR) not in sys.path:
    sys.path.insert(0, str(CMA_DIR))
BACKTEST_DIR = Path(__file__).resolve().parent
if str(BACKTEST_DIR) not in sys.path:
    sys.path.insert(0, str(BACKTEST_DIR))

from cli import SECTOR_ETF  # noqa: E402
from engine import (  # noqa: E402
    CostModel,
    fetch_earnings,
    fetch_history,
    run_walk_forward,
    walk_forward_row,
)
from strategies import (  # noqa: E402
    DISABLED_STRATEGIES,
    DISABLED_STRATEGY_REASONS,
    NEEDS_EARNINGS,
    NEEDS_REFERENCE,
    STRATEGIES,
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ticker", required=True)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--train-window", type=int, default=252)
    parser.add_argument("--test-window", type=int, default=63)
    parser.add_argument("--min-train-trades", type=int, default=5)
    parser.add_argument("--min-oos-trades", type=int, default=20)
    parser.add_argument("--commission-round-trip", type=float, default=0.0)
    parser.add_argument("--slippage-bps-per-side", type=float, default=5.0)
    args = parser.parse_args()

    ticker = args.ticker.upper()
    bars = fetch_history(ticker, args.start, args.end)
    reference = {}
    sector_ticker = SECTOR_ETF.get(ticker)
    if NEEDS_REFERENCE:
        reference["spy"] = fetch_history("SPY", args.start, args.end)
        if sector_ticker:
            reference["sector"] = (reference["spy"] if sector_ticker == "SPY"
                                   else fetch_history(sector_ticker, args.start, args.end))

    earnings = fetch_earnings(ticker) if NEEDS_EARNINGS else []
    costs = CostModel(
        commission_round_trip=args.commission_round_trip,
        slippage_bps_per_side=args.slippage_bps_per_side,
    )
    rows = []
    for name, strategy in STRATEGIES.items():
        if name in NEEDS_REFERENCE and "sector" not in reference:
            continue
        run = run_walk_forward(
            strategy,
            bars,
            ticker=ticker,
            reference=reference,
            earnings=earnings,
            train_window=args.train_window,
            test_window=args.test_window,
            min_train_trades=args.min_train_trades,
            costs=costs,
        )
        row = walk_forward_row(
            run, min_oos_trades=args.min_oos_trades, costs=costs
        )
        for field in ("profit_factor",):
            value = row.get(field)
            if isinstance(value, float) and not math.isfinite(value):
                row[field] = None
        rows.append(row)

    report = {
        "period_start": args.start,
        "period_end": args.end,
        "daily_bars": len(bars),
        "strategies": rows,
        "disabled_strategies": {
            name: DISABLED_STRATEGY_REASONS[name]
            for name in sorted(DISABLED_STRATEGIES)
        },
        "evaluation": {
            "method": "walk_forward",
            "train_window_bars": args.train_window,
            "test_window_bars": args.test_window,
            "min_train_trades": args.min_train_trades,
            "min_oos_trades": args.min_oos_trades,
        },
        "cost_model": {
            "commission_round_trip": costs.commission_round_trip,
            "slippage_bps_per_side": costs.slippage_bps_per_side,
        },
        "data_source": "yfinance adjusted daily bars with configured costs applied",
    }
    Path(args.output).write_text(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
