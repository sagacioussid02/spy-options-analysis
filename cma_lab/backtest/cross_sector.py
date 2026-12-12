"""
Cross-sector backtest sweep — runs the full strategy library across a
diversified basket (one ticker per GICS sector already in cli.py's
SECTOR_ETF map) and writes per-ticker-per-strategy summaries to a single
JSON file. This is the dataset the bandit/weighting learning layer (see
the "Design sketch only" section of the strategy-library plan) needs
before it has anything real to learn from — a single ticker's backtest
can't distinguish "this strategy works" from "this strategy works on
AAPL specifically."

Run:
    .venv/bin/python cma_lab/backtest/cross_sector.py --start 2023-09-01 --end 2025-09-01
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

_CMA_LAB_DIR = Path(__file__).resolve().parent.parent
if str(_CMA_LAB_DIR) not in sys.path:
    sys.path.insert(0, str(_CMA_LAB_DIR))

from backtest.engine import fetch_earnings, fetch_history, run_backtest, summarize  # noqa: E402
from backtest.strategies import (  # noqa: E402
    DISABLED_STRATEGIES,
    DISABLED_STRATEGY_REASONS,
    NEEDS_EARNINGS,
    NEEDS_REFERENCE,
    STRATEGIES,
)

# One representative ticker per sector already in cli.py's SECTOR_ETF map —
# deliberately not every ticker in that map, just enough to cover distinct
# sector behavior (tech, financials, energy, healthcare, discretionary,
# staples, industrials) without an excessive number of yfinance calls.
DEFAULT_BASKET = {
    "AAPL": "XLK",   # Technology
    "JPM": "XLF",    # Financials
    "XOM": "XLE",    # Energy
    "UNH": "XLV",    # Healthcare
    "AMZN": "XLY",   # Consumer Discretionary
    "PG": "XLP",     # Consumer Staples
    "CAT": "XLI",    # Industrials
}


def strategy_rollup(results: dict) -> dict:
    rollup = {}
    for ticker_results in results.values():
        for name, summary in ticker_results.items():
            row = rollup.setdefault(name, {"n": 0, "total_pnl": 0.0, "wins": 0})
            n = int(summary.get("n", 0))
            row["n"] += n
            row["total_pnl"] += float(summary.get("total_pnl", 0.0))
            row["wins"] += round(float(summary.get("win_rate", 0.0)) * n)
    output = {}
    for name, row in rollup.items():
        n = row["n"]
        output[name] = {
            "n": n,
            "win_rate": round(row["wins"] / n, 4) if n else 0.0,
            "total_pnl": round(row["total_pnl"], 2),
            "expectancy_per_trade": round(row["total_pnl"] / n, 4) if n else None,
        }
    return output


def baseline_comparison(results: dict, baseline_path: Path) -> dict | None:
    if not baseline_path.exists():
        return None
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    baseline_results = baseline.get("results")
    if not isinstance(baseline_results, dict):
        return None
    baseline_rollup = strategy_rollup(baseline_results)
    current_rollup = strategy_rollup(results)
    baseline_pnl = sum(float(row["total_pnl"]) for row in baseline_rollup.values())
    baseline_n = sum(int(row["n"]) for row in baseline_rollup.values())
    active_pnl = sum(float(row["total_pnl"]) for row in current_rollup.values())
    active_n = sum(int(row["n"]) for row in current_rollup.values())
    return {
        "path": str(baseline_path),
        "baseline_strategy_count": len(baseline_rollup),
        "baseline_n": baseline_n,
        "baseline_total_pnl": round(baseline_pnl, 2),
        "baseline_expectancy_per_trade": round(baseline_pnl / baseline_n, 4) if baseline_n else None,
        "active_strategy_count": len(current_rollup),
        "active_n": active_n,
        "active_total_pnl": round(active_pnl, 2),
        "active_expectancy_per_trade": round(active_pnl / active_n, 4) if active_n else None,
        "total_pnl_improvement": round(active_pnl - baseline_pnl, 2),
    }


def run_ticker(ticker: str, sector_ticker: str, start: str, end: str,
               spy_bars, earnings_needed: bool) -> dict:
    print(f"\n{ticker} ({sector_ticker}) {start}..{end}")
    bars = fetch_history(ticker, start, end)
    print(f"  {len(bars)} daily bars")

    reference = {"spy": spy_bars}
    if sector_ticker == "SPY":
        reference["sector"] = spy_bars
    else:
        reference["sector"] = fetch_history(sector_ticker, start, end)

    earnings = fetch_earnings(ticker) if earnings_needed else []
    if earnings_needed:
        print(f"  {len(earnings)} reported earnings events")

    per_strategy = {}
    for name, fn in STRATEGIES.items():
        if name in NEEDS_REFERENCE and "sector" not in reference:
            continue
        result = run_backtest(fn, bars, ticker=ticker, reference=reference, earnings=earnings)
        summary = summarize(result)
        per_strategy[name] = summary
        n = summary.get("n", 0)
        if n:
            print(f"  {name:<30} n={n:<4} win_rate={summary['win_rate']:<6} "
                  f"expectancy={summary['expectancy_per_trade']:<8} total_pnl={summary['total_pnl']}")
        else:
            print(f"  {name:<30} n=0 (no trades)")
    return per_strategy


def main() -> None:
    ap = argparse.ArgumentParser(description="Backtest the full strategy library across a "
                                              "diversified cross-sector ticker basket.")
    ap.add_argument("--start", required=True, help="YYYY-MM-DD")
    ap.add_argument("--end", required=True, help="YYYY-MM-DD")
    ap.add_argument("--tickers", nargs="*", help="Override the default basket, e.g. --tickers AAPL JPM XOM. "
                                                  "Sector ETF is looked up from cli.py's SECTOR_ETF map.")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "results" / "cross_sector.json"),
                    help="Where to write the consolidated JSON.")
    ap.add_argument(
        "--baseline",
        default=str(Path(__file__).resolve().parent / "results" / "cross_sector.json"),
        help="Optional prior result file used only for aggregate comparison.",
    )
    args = ap.parse_args()

    if args.tickers:
        from backtest.cli import SECTOR_ETF
        basket = {t.upper(): SECTOR_ETF.get(t.upper(), "SPY") for t in args.tickers}
    else:
        basket = DEFAULT_BASKET

    earnings_needed = bool(NEEDS_EARNINGS & set(STRATEGIES))
    reference_needed = bool(NEEDS_REFERENCE & set(STRATEGIES))

    spy_bars = None
    if reference_needed:
        print("Fetching SPY reference series (shared across all tickers) ...")
        spy_bars = fetch_history("SPY", args.start, args.end)
        print(f"  {len(spy_bars)} daily bars")

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "start": args.start,
        "end": args.end,
        "basket": basket,
        "active_strategies": list(STRATEGIES),
        "disabled_strategies": {
            name: DISABLED_STRATEGY_REASONS[name]
            for name in sorted(DISABLED_STRATEGIES)
        },
        "results": {},
    }
    for ticker, sector_ticker in basket.items():
        out["results"][ticker] = run_ticker(ticker, sector_ticker, args.start, args.end,
                                            spy_bars, earnings_needed)

    out["strategy_rollup"] = strategy_rollup(out["results"])
    comparison = baseline_comparison(out["results"], Path(args.baseline))
    if comparison is not None:
        out["baseline_comparison"] = comparison

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=2))
    print(f"\nWrote {out_path}")

    # Roll up per-strategy stats across the whole basket — this is what the
    # bandit layer's priors will be seeded from.
    print("\n=== Cross-sector rollup (sum across basket) ===")
    for name, row in sorted(
        out["strategy_rollup"].items(), key=lambda item: -item[1]["total_pnl"]
    ):
        print(
            f"  {name:<30} n={row['n']:<5} win_rate={row['win_rate']:.3f}  "
            f"total_pnl={row['total_pnl']:.2f}"
        )
    if comparison is not None:
        print(
            f"\nBaseline comparison: aggregate P&L "
            f"{comparison['baseline_total_pnl']:.2f} -> {comparison['active_total_pnl']:.2f} "
            f"(delta {comparison['total_pnl_improvement']:+.2f})"
        )


if __name__ == "__main__":
    main()
