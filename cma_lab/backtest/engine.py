"""
Backtest replay engine — walks a strategy function forward through history
one bar at a time, exactly the way it would see live bars arrive, and
applies the same target/stop/time_stop exit discipline sweep.py already
uses for real positions (see _should_close there; ported here rather than
imported since sweep.py's version reads live journal entries + MCP quotes,
not a bar list).

Lookahead discipline: a signal computed from bars[:i+1] (i.e. known at the
close of bar i) fills at bars[i+1].open — never at bar i's own close/high/low.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

from strategies import Bar, EarningsEvent, Signal, StrategyContext


@dataclass
class Trade:
    entry_date: date
    exit_date: date
    entry_price: float
    exit_price: float
    pnl: float          # per share
    pnl_pct: float
    exit_reason: str    # "target" | "stop" | "time_stop"
    rationale: str


@dataclass
class BacktestResult:
    strategy: str
    ticker: str
    trades: list[Trade] = field(default_factory=list)


@dataclass(frozen=True)
class CostModel:
    commission_round_trip: float = 0.0
    slippage_bps_per_side: float = 5.0

    def net_prices(self, entry_price: float, exit_price: float) -> tuple[float, float]:
        slip = self.slippage_bps_per_side / 10_000
        return entry_price * (1 + slip), exit_price * (1 - slip)


DEFAULT_COST_MODEL = CostModel()


def fetch_history(ticker: str, start: str, end: str) -> list[Bar]:
    """Daily OHLCV via yfinance for an arbitrary historical range — the
    existing get_historical_spy_data() only fetches the last 3 months, not
    enough for a real backtest."""
    import yfinance as yf
    df = yf.download(ticker, start=start, end=end, interval="1d",
                     auto_adjust=True, progress=False)
    if df.empty:
        raise ValueError(f"No historical data returned for {ticker} {start}..{end}")
    if hasattr(df.columns, "nlevels") and df.columns.nlevels > 1:
        df.columns = df.columns.get_level_values(0)
    bars = []
    for idx, row in df.iterrows():
        bars.append(Bar(
            date=idx.date(),
            open=float(row["Open"]), high=float(row["High"]),
            low=float(row["Low"]), close=float(row["Close"]),
            volume=float(row["Volume"]),
        ))
    return bars


def fetch_earnings(ticker: str) -> list[EarningsEvent]:
    """Historical earnings dates + EPS estimate/actual/surprise via yfinance
    (needs the lxml parser yfinance uses under the hood for this table).
    Returns events sorted oldest-first; future/unreported dates (eps_actual
    is None) are kept out since post_earnings_drift needs a real surprise."""
    import yfinance as yf
    df = yf.Ticker(ticker).get_earnings_dates(limit=40)
    if df is None or df.empty:
        return []
    events = []
    for idx, row in df.iterrows():
        eps_actual = row.get("Reported EPS")
        if eps_actual is None or (isinstance(eps_actual, float) and eps_actual != eps_actual):
            continue  # NaN == not yet reported
        surprise = row.get("Surprise(%)")
        events.append(EarningsEvent(
            date=idx.date(),
            eps_estimate=float(row.get("EPS Estimate")) if row.get("EPS Estimate") == row.get("EPS Estimate") else None,
            eps_actual=float(eps_actual),
            surprise_pct=float(surprise) if surprise == surprise else None,
        ))
    events.sort(key=lambda e: e.date)
    return events


def _exit_reason(signal: Signal, bar: Bar, days_held: int) -> Optional[str]:
    """Same precedence sweep.py._should_close uses: target/stop before
    time_stop, and between target/stop on the same bar, stop wins (the
    conservative assumption sweep.py itself doesn't need, since it never
    sees both touched on one already-closed bar — here with OHLC we can,
    so we resolve the ambiguity conservatively)."""
    if bar.low <= signal.stop:
        return "stop"
    if bar.high >= signal.target:
        return "target"
    if days_held >= signal.time_stop_days:
        return "time_stop"
    return None


def run_backtest(strategy_fn: Callable[[StrategyContext], Optional[Signal]],
                 bars: list[Bar], *, ticker: str = "", min_lookback: int = 30,
                 reference: Optional[dict[str, list[Bar]]] = None,
                 earnings: Optional[list[EarningsEvent]] = None,
                 evaluation_start_index: int = 0,
                 costs: CostModel = DEFAULT_COST_MODEL) -> BacktestResult:
    reference = reference or {}
    earnings = earnings or []
    result = BacktestResult(strategy=strategy_fn.__name__, ticker=ticker)
    i = max(min_lookback, evaluation_start_index)
    n = len(bars)
    while i < n - 1:  # need a next bar to fill on
        today = bars[i].date
        window = bars[:i + 1]
        ref_window = {k: [b for b in series if b.date <= today] for k, series in reference.items()}
        earnings_window = [e for e in earnings if e.date <= today]
        ctx = StrategyContext(bars=window, reference=ref_window, earnings=earnings_window)
        signal = strategy_fn(ctx)
        if signal is None:
            i += 1
            continue

        entry_bar = bars[i + 1]
        entry_price = entry_bar.open
        entry_idx = i + 1
        j = entry_idx
        exit_price = None
        exit_reason = None
        exit_date = None
        while j < n:
            reason = _exit_reason(signal, bars[j], days_held=j - entry_idx)
            if reason:
                exit_reason = reason
                exit_date = bars[j].date
                exit_price = {"stop": signal.stop, "target": signal.target,
                              "time_stop": bars[j].close}[reason]
                break
            j += 1
        if exit_reason is None:
            # ran off the end of history still open — close at last known price
            exit_reason = "time_stop"
            exit_date = bars[-1].date
            exit_price = bars[-1].close
            j = n - 1

        net_entry, net_exit = costs.net_prices(entry_price, exit_price)
        pnl = net_exit - net_entry - costs.commission_round_trip
        result.trades.append(Trade(
            entry_date=entry_bar.date, exit_date=exit_date,
            entry_price=net_entry, exit_price=net_exit,
            pnl=round(pnl, 4), pnl_pct=round(pnl / entry_price, 4) if entry_price else 0.0,
            exit_reason=exit_reason, rationale=signal.rationale,
        ))
        i = j + 1  # flat again from the bar after exit — no pyramiding/overlap
    return result


def buy_hold_return(bars: list[Bar], start_index: int = 0) -> float | None:
    if len(bars) <= start_index:
        return None
    first = bars[start_index].close
    last = bars[-1].close
    return round((last - first) / first, 4) if first else None


def aligned_buy_hold_return(
    bars: list[Bar], *, start_date: date, end_date: date
) -> float | None:
    window = [bar for bar in bars if start_date <= bar.date <= end_date]
    return buy_hold_return(window) if window else None


def run_walk_forward(
    strategy_fn: Callable[[StrategyContext], Optional[Signal]],
    bars: list[Bar],
    *,
    ticker: str = "",
    min_lookback: int = 30,
    reference: Optional[dict[str, list[Bar]]] = None,
    earnings: Optional[list[EarningsEvent]] = None,
    train_window: int = 252,
    test_window: int = 63,
    min_train_trades: int = 5,
    costs: CostModel = DEFAULT_COST_MODEL,
) -> dict:
    """Rolling train/select/test replay with no evaluation-set leakage."""
    if train_window < min_lookback or test_window <= 0:
        raise ValueError("walk-forward windows must be positive and train_window >= min_lookback")
    combined = BacktestResult(strategy=strategy_fn.__name__, ticker=ticker)
    folds = []
    split = train_window
    while split < len(bars) - 1:
        end = min(split + test_window, len(bars))
        train_result = run_backtest(
            strategy_fn,
            bars[:split],
            ticker=ticker,
            min_lookback=min_lookback,
            reference=reference,
            earnings=earnings,
            costs=costs,
        )
        train_summary = summarize(train_result)
        selected = (
            int(train_summary.get("n", 0)) >= min_train_trades
            and float(train_summary.get("expectancy_per_trade") or 0) > 0
        )
        test_result = None
        if selected:
            test_result = run_backtest(
                strategy_fn,
                bars[:end],
                ticker=ticker,
                min_lookback=min_lookback,
                reference=reference,
                earnings=earnings,
                evaluation_start_index=split,
                costs=costs,
            )
            combined.trades.extend(test_result.trades)
        test_summary = summarize(test_result) if test_result else {
            "strategy": strategy_fn.__name__,
            "ticker": ticker,
            "n": 0,
        }
        folds.append({
            "train_start": bars[0].date.isoformat(),
            "train_end": bars[split - 1].date.isoformat(),
            "test_start": bars[split].date.isoformat(),
            "test_end": bars[end - 1].date.isoformat(),
            "selected": selected,
            "train": train_summary,
            "test": test_summary,
        })
        split = end

    out_of_sample = summarize(combined)
    benchmark_start = train_window if len(bars) > train_window else len(bars) - 1
    start_date = bars[benchmark_start].date
    end_date = bars[-1].date
    benchmarks = {"ticker": buy_hold_return(bars, benchmark_start)}
    for name, series in (reference or {}).items():
        benchmarks[name] = aligned_buy_hold_return(
            series, start_date=start_date, end_date=end_date
        )
    return {
        "result": combined,
        "summary": out_of_sample,
        "folds": folds,
        "benchmarks": benchmarks,
        "selection_rule": (
            f"selected only when training n>={min_train_trades} and "
            "training expectancy_per_trade>0"
        ),
    }


def walk_forward_row(
    run: dict,
    *,
    min_oos_trades: int = 20,
    costs: CostModel = DEFAULT_COST_MODEL,
) -> dict:
    row = dict(run["summary"])
    n = int(row.get("n", 0))
    row.update({
        "method": "walk_forward",
        "insufficient_data": n < min_oos_trades,
        "ranking_eligible": n >= min_oos_trades,
        "minimum_oos_trades": min_oos_trades,
        "selected_folds": sum(bool(fold["selected"]) for fold in run["folds"]),
        "total_folds": len(run["folds"]),
        "folds": run["folds"],
        "benchmarks": run["benchmarks"],
        "selection_rule": run["selection_rule"],
        "cost_model": {
            "commission_round_trip": costs.commission_round_trip,
            "slippage_bps_per_side": costs.slippage_bps_per_side,
        },
    })
    return row


def summarize(result: BacktestResult) -> dict:
    trades = result.trades
    n = len(trades)
    if n == 0:
        return {"strategy": result.strategy, "ticker": result.ticker, "n": 0}

    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)  # positive number
    total_pnl = sum(t.pnl for t in trades)
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = gross_loss / len(losses) if losses else 0.0
    expectancy = total_pnl / n

    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in trades:
        cum += t.pnl
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)

    return {
        "strategy": result.strategy,
        "ticker": result.ticker,
        "n": n,
        "win_rate": round(len(wins) / n, 3),
        "avg_win": round(avg_win, 3),
        "avg_loss": round(avg_loss, 3),
        "expectancy_per_trade": round(expectancy, 3),
        "total_pnl": round(total_pnl, 2),
        "total_return_pct": round(sum(t.pnl_pct for t in trades), 4),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "max_drawdown": round(max_dd, 2),
    }
