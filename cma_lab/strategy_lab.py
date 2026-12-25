"""
Strategy lab: where agent-written strategies live, run in SHADOW, and earn a
voice. Nothing here can place an order.

Lifecycle of an agent strategy (cma_lab/agent_strategies/<name>.py):
  shadow    every run it is evaluated on the basket; each buy signal is recorded
            as a hypothetical trade with its target/stop/time-stop.
  graded    after enough days the hypothetical trade is resolved against real
            daily bars (stop/target hit first, else the time stop).
  promoted  only when it has >= MIN_GRADED graded trades, positive expectancy and
            a win rate beating the live momentum gate over the same days by
            PROMOTE_MARGIN. Promoted strategies are shown to the committee's PM
            as one more input (`committee_context`). They never bypass the
            committee and have no order path; the risk gate still applies.
  retired   promoted strategies whose recent graded trades turn negative drop
            back to shadow automatically.

State is a store collection ("strategy_lab"), keyed by strategy name.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "backtest"))
sys.path.insert(0, str(HERE.parent / "spy_decision_engine"))

from strategies import Bar, Signal, StrategyContext, _atr  # noqa: E402
from utils.indicators import calculate_ema, calculate_rsi, calculate_vwap  # noqa: E402

STRATEGY_DIR = HERE / "agent_strategies"
_COLLECTION = "strategy_lab"

MIN_GRADED = 20            # graded shadow trades before promotion is even considered
PROMOTE_MARGIN = 0.05      # win-rate edge over the baseline gate
DEMOTE_WINDOW = 10         # promoted strategies are re-checked on their last N trades
MAX_OPEN_PER_TICKER = 1
HISTORY_DAYS = 200


def live_gate(ctx: StrategyContext) -> Optional[Signal]:
    """The live momentum gate, computed exactly as spy_momentum.py does: the last 50
    daily closes, EMA fast/slow and RSI band from tunables, and VWAP over ALL 50
    bars (not a 20-day VWAP). Promotion compares agent strategies against this,
    so it must agree with the gate that actually decides trades. Entry/exit
    levels use the same 1.5x/1.0x ATR as the backtest library."""
    import config  # noqa: PLC0415  (spy_decision_engine/config.py, reads tunables)
    bars = ctx.bars[-50:]
    if len(bars) < 30:
        return None
    closes, volumes = [b.close for b in bars], [b.volume for b in bars]
    fast, slow = calculate_ema(closes, config.EMA_9_PERIOD), calculate_ema(closes, config.EMA_21_PERIOD)
    if not fast or not slow:
        return None
    rsi, vwap, atr = calculate_rsi(closes, config.RSI_PERIOD), calculate_vwap(closes, volumes), _atr(ctx.bars)
    price = closes[-1]
    if atr and fast[-1] > slow[-1] and price > vwap and config.RSI_BULLISH_MIN <= rsi <= config.RSI_BULLISH_MAX:
        return Signal(side="buy", target=price + 1.5 * atr, stop=price - 1.0 * atr, time_stop_days=10,
                      conviction=0.55, rationale=f"live gate: EMA cross, price>{vwap:.2f}, RSI={rsi:.1f}")
    return None


# ---------------------------------------------------------------- bars / load
def frame_to_bars(df) -> list[Bar]:
    return [Bar(date=idx.date(), open=float(r["Open"]), high=float(r["High"]),
                low=float(r["Low"]), close=float(r["Close"]), volume=float(r["Volume"]))
            for idx, r in df.iterrows()]


def load_strategy(path: Path) -> Callable[[StrategyContext], Optional[Signal]]:
    """Import one agent strategy file. The guard has already vetted its source in CI;
    this additionally refuses a file whose NAME doesn't match."""
    spec = importlib.util.spec_from_file_location(f"agent_strategy_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, "NAME", None) != path.stem or not callable(getattr(module, "strategy", None)):
        raise ValueError(f"{path.name}: needs NAME == file name and a strategy(ctx) function")
    fn = module.strategy
    fn.__name__ = path.stem
    return fn


def discover(directory: Path = STRATEGY_DIR) -> dict[str, Callable]:
    out = {}
    for p in sorted(directory.glob("*.py")):
        if p.name.startswith("_"):
            continue
        try:
            out[p.stem] = load_strategy(p)
        except Exception as exc:  # noqa: BLE001 — one broken strategy must not stop the others
            print(f"[strategy_lab] skipped {p.name}: {exc}")
    return out


# ---------------------------------------------------------------------- state
def _state(st) -> dict:
    return st.load(_COLLECTION, None) or {"strategies": {}}


def _entry(state: dict, name: str) -> dict:
    return state["strategies"].setdefault(
        name, {"status": "shadow", "open": [], "graded": [], "first_seen": date.today().isoformat()})


# ------------------------------------------------------------------- shadowing
CALL_TIMEOUT_S = 2


class _Timeout(BaseException):
    pass


def _run_signal(fn, bars: list[Bar]) -> Optional[Signal]:
    """Call a strategy with a hard time limit; a crash or a hang means 'no opinion'."""
    import signal as _signal  # noqa: PLC0415

    def _alarm(*_):
        raise _Timeout()

    use_alarm = hasattr(_signal, "SIGALRM")
    if use_alarm:
        previous = _signal.signal(_signal.SIGALRM, _alarm)
        _signal.alarm(CALL_TIMEOUT_S)
    try:
        return fn(StrategyContext(bars=list(bars), reference={}, earnings=[]))
    except (Exception, _Timeout):  # noqa: BLE001
        return None
    finally:
        if use_alarm:
            _signal.alarm(0)
            _signal.signal(_signal.SIGALRM, previous)


def _sane(signal: Signal, price: float) -> bool:
    return (signal is not None and signal.side == "buy" and signal.stop < price < signal.target
            and 1 <= int(signal.time_stop_days) <= 30 and price > 0
            and signal.target <= price * 1.5 and signal.stop >= price * 0.6)


def record_signals(state: dict, strategies: dict, bars_by_ticker: dict[str, list[Bar]],
                   today: date) -> list[dict]:
    """Evaluate every strategy and the baseline gate on today's bars; record hypothetical entries."""
    new = []
    for ticker, bars in bars_by_ticker.items():
        if len(bars) < 40:
            continue
        price = bars[-1].close
        for name, fn in {**strategies, "_baseline": live_gate}.items():
            entry = _entry(state, name)
            if sum(1 for o in entry["open"] if o["ticker"] == ticker) >= MAX_OPEN_PER_TICKER:
                continue
            signal = _run_signal(fn, bars)
            if not _sane(signal, price):
                continue
            rec = {"ticker": ticker, "date": today.isoformat(), "entry": price,
                   "target": float(signal.target), "stop": float(signal.stop),
                   "days": int(signal.time_stop_days), "rationale": str(signal.rationale)[:200]}
            entry["open"].append(rec)
            new.append({"strategy": name, **rec})
    return new


def resolve(rec: dict, bars: list[Bar]) -> Optional[dict]:
    """Walk bars after the entry date; stop checked before target (conservative)."""
    entry_date = date.fromisoformat(rec["date"])
    after = [b for b in bars if b.date > entry_date]
    for held, b in enumerate(after[: rec["days"]], start=1):
        if b.low <= rec["stop"]:
            return {**rec, "exit": rec["stop"], "reason": "stop", "held": held,
                    "ret": rec["stop"] / rec["entry"] - 1}
        if b.high >= rec["target"]:
            return {**rec, "exit": rec["target"], "reason": "target", "held": held,
                    "ret": rec["target"] / rec["entry"] - 1}
    if len(after) >= rec["days"]:
        px = after[rec["days"] - 1].close
        return {**rec, "exit": px, "reason": "time", "held": rec["days"], "ret": px / rec["entry"] - 1}
    return None


def grade_open(state: dict, bars_by_ticker: dict[str, list[Bar]]) -> int:
    n = 0
    for entry in state["strategies"].values():
        still = []
        for rec in entry["open"]:
            done = resolve(rec, bars_by_ticker.get(rec["ticker"], []))
            if done:
                entry["graded"].append(done)
                n += 1
            else:
                still.append(rec)
        entry["open"] = still
        entry["graded"] = entry["graded"][-400:]
    return n


# ------------------------------------------------------------------ promotion
def _stats(trades: Iterable[dict]) -> dict:
    t = list(trades)
    if not t:
        return {"n": 0, "win_rate": 0.0, "expectancy": 0.0}
    wins = sum(1 for x in t if x["ret"] > 0)
    return {"n": len(t), "win_rate": wins / len(t), "expectancy": sum(x["ret"] for x in t) / len(t)}


def evaluate_status(state: dict) -> list[dict]:
    """Apply promotion/demotion rules; returns the status changes made."""
    base = _stats(state["strategies"].get("_baseline", {}).get("graded", []))
    changes = []
    for name, entry in state["strategies"].items():
        if name == "_baseline":
            continue
        s = _stats(entry["graded"])
        entry["stats"] = s
        if entry["status"] == "shadow":
            if (s["n"] >= MIN_GRADED and s["expectancy"] > 0
                    and s["win_rate"] >= base["win_rate"] + PROMOTE_MARGIN):
                entry["status"] = "promoted"
                entry["promoted_at"] = datetime.now(timezone.utc).isoformat()
                changes.append({"strategy": name, "to": "promoted", "stats": s, "baseline": base})
        elif entry["status"] == "promoted":
            recent = _stats(entry["graded"][-DEMOTE_WINDOW:])
            if recent["n"] >= DEMOTE_WINDOW and recent["expectancy"] <= 0:
                entry["status"] = "shadow"
                changes.append({"strategy": name, "to": "shadow (demoted)", "stats": recent})
    return changes


# ------------------------------------------------------------ committee input
def committee_context(symbol: str, st=None, strategies: Optional[dict] = None,
                      bars: Optional[list[Bar]] = None) -> str:
    """Text for the PM: which promoted agent strategies are signalling on `symbol` now.
    Additive context only. Empty string when nothing is promoted."""
    try:
        from store import store  # noqa: PLC0415
        state = _state(st or store())
        promoted = {n: e for n, e in state["strategies"].items() if e.get("status") == "promoted"}
        if not promoted:
            return ""
        strategies = strategies if strategies is not None else discover()
        if bars is None:
            from utils.market_history import get_daily_history  # noqa: PLC0415
            bars = frame_to_bars(get_daily_history(symbol, days=HISTORY_DAYS))
        lines = []
        for name, entry in promoted.items():
            fn = strategies.get(name)
            if not fn or len(bars) < 40:
                continue
            sig = _run_signal(fn, bars)
            s = entry.get("stats", {})
            record = f"shadow record n={s.get('n', '?')}, win {s.get('win_rate', 0):.0%}, exp {s.get('expectancy', 0):+.2%}/trade"
            lines.append(f"- {name}: {'BUY signal (' + str(sig.rationale) + ')' if _sane(sig, bars[-1].close) else 'no signal'}; {record}")
        return ("Promoted agent strategies (proven in shadow only; advisory, not a trade trigger):\n"
                + "\n".join(lines)) if lines else ""
    except Exception as exc:  # noqa: BLE001 — advisory input must never break a committee run
        return f"(strategy lab unavailable: {exc})"


# ------------------------------------------------------------------------ run
def run_shadow(symbols: list[str], today: Optional[date] = None, st=None,
               bars_fn: Optional[Callable[[str], list[Bar]]] = None,
               strategies: Optional[dict] = None, dry_run: bool = False) -> dict:
    from store import store  # noqa: PLC0415
    st = st or store()
    today = today or date.today()
    if bars_fn is None:
        from utils.market_history import get_daily_history  # noqa: PLC0415
        bars_fn = lambda s: frame_to_bars(get_daily_history(s, days=HISTORY_DAYS))  # noqa: E731
    strategies = strategies if strategies is not None else discover()
    bars_by_ticker = {}
    for s in symbols:
        try:
            bars_by_ticker[s] = bars_fn(s)
        except Exception as exc:  # noqa: BLE001
            print(f"[strategy_lab] no data for {s}: {exc}")
    state = _state(st)
    graded = grade_open(state, bars_by_ticker)
    new = record_signals(state, strategies, bars_by_ticker, today)
    changes = evaluate_status(state)
    if not dry_run:
        st.save(_COLLECTION, state)
    return {"strategies": sorted(strategies), "graded": graded, "new_signals": new, "changes": changes}


def status(st=None) -> dict:
    from store import store  # noqa: PLC0415
    state = _state(st or store())
    out = {}
    for name, e in state["strategies"].items():
        out[name] = {"status": e["status"], "open": len(e["open"]), **_stats(e["graded"])}
    return out


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Shadow-run agent strategies")
    ap.add_argument("command", choices=["shadow", "status"])
    ap.add_argument("--symbols", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.command == "status":
        print(json.dumps(status(), indent=2))
        return 0
    symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    if not symbols:
        from store import store  # noqa: PLC0415
        symbols = [s for s in (store().load("basket", None) or []) if isinstance(s, str)]
    if not symbols:
        print("[strategy_lab] no symbols (pass --symbols or set a basket)")
        return 0
    print(json.dumps(run_shadow(symbols, dry_run=a.dry_run), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
