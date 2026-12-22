"""
Daily price history and VIX with more than one source.

Why this exists: Yahoo (via yfinance) throttles shared cloud IPs, and the cloud
desk run is the only live trader. When Yahoo answered "Too Many Requests", 6 of
8 tickers produced no engine decision and nothing traded. The Robinhood MCP is
already reachable from the cloud (agent.robinhood.com is allow-listed), already
authenticated, and has OHLCV bars, so it is the primary source and Yahoo is the
fallback.

Source order is MARKET_DATA_SOURCES (comma list, default "robinhood,yahoo").
Nothing here ever invents data: if every source fails, MarketDataUnavailable is
raised and the caller fails that ticker's run.

Difference to be aware of: Robinhood returns completed daily bars only, so the
newest bar is the previous session's. Yahoo includes today's partial bar.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, List, Optional

import pandas as pd

_CMA_LAB = Path(__file__).resolve().parents[2] / "cma_lab"
_CACHE: dict = {}
_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
YAHOO_RETRIES = 3
YAHOO_BACKOFF_S = 3.0


class MarketDataUnavailable(RuntimeError):
    """Every market-data source failed. Callers must fail the run rather than
    score anything."""


def _sources() -> List[str]:
    raw = os.getenv("MARKET_DATA_SOURCES", "robinhood,yahoo")
    return [s.strip().lower() for s in raw.split(",") if s.strip()]


def _robinhood_call(name: str, arguments: dict) -> dict:
    """Call a Robinhood MCP tool through cma_lab's lab.mcp_call_tool, which
    handles the token, the single-writer refresh and the 401 retry."""
    if str(_CMA_LAB) not in sys.path:
        sys.path.insert(0, str(_CMA_LAB))
    from lab import mcp_call_tool  # noqa: PLC0415 — lazy: engine-only runs have no cma_lab deps
    return json.loads(mcp_call_tool(name, arguments))


def parse_robinhood_bars(payload: dict, symbol: str) -> pd.DataFrame:
    """Turn a get_equity_historicals payload into an OHLCV frame (oldest first),
    dropping interpolated gap-fill bars."""
    results = (payload.get("data") or {}).get("results") or []
    bars = next((r.get("bars") or [] for r in results
                 if (r.get("symbol") or "").upper() == symbol.upper()), [])
    rows, idx = [], []
    for b in bars:
        if b.get("interpolated"):
            continue
        try:
            rows.append([float(b["open_price"]), float(b["high_price"]),
                         float(b["low_price"]), float(b["close_price"]),
                         float(b.get("volume") or 0)])
            idx.append(pd.Timestamp(b["begins_at"]).tz_localize(None))
        except (KeyError, TypeError, ValueError):
            continue
    return pd.DataFrame(rows, columns=_COLUMNS, index=pd.DatetimeIndex(idx)).sort_index()


def _history_robinhood(ticker: str, days: int) -> pd.DataFrame:
    payload = _robinhood_call("get_equity_historicals", {
        "symbols": [ticker.upper()], "interval": "day",
        "start_time": str(date.today() - timedelta(days=days))})
    return parse_robinhood_bars(payload, ticker)


def _history_yahoo(ticker: str, days: int) -> pd.DataFrame:
    import yfinance as yf  # noqa: PLC0415
    last: Optional[BaseException] = None
    for attempt in range(YAHOO_RETRIES):
        try:
            hist = yf.Ticker(ticker).history(period="3mo" if days <= 100 else "6mo")
            if not hist.empty:
                df = hist[_COLUMNS].copy()
                df.index = pd.DatetimeIndex(df.index).tz_localize(None)
                return df
            last = RuntimeError("empty response")
        except Exception as e:  # noqa: BLE001 — yfinance raises a variety of types
            last = e
        if attempt < YAHOO_RETRIES - 1:
            time.sleep(YAHOO_BACKOFF_S * (attempt + 1))
    raise RuntimeError(f"yahoo: {last}")


def _first_success(label: str, fetchers: dict) -> object:
    errors = []
    for name in _sources():
        fn: Optional[Callable] = fetchers.get(name)
        if fn is None:
            continue
        try:
            return fn()
        except BaseException as e:  # noqa: BLE001 — ExceptionGroup from anyio is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit)):
                raise
            errors.append(f"{name}: {str(e)[:160]}")
    raise MarketDataUnavailable(f"{label}: all sources failed ({'; '.join(errors) or 'none configured'})")


def get_daily_history(ticker: str, days: int = 100, min_bars: int = 15) -> pd.DataFrame:
    """OHLCV daily bars for `ticker`, oldest first. Cached for the process."""
    key = ("hist", ticker.upper(), days)
    if key in _CACHE:
        return _CACHE[key]
    df = _first_success(f"{ticker} price history", {
        "robinhood": lambda: _require(_history_robinhood(ticker, days), ticker, min_bars),
        "yahoo": lambda: _require(_history_yahoo(ticker, days), ticker, min_bars),
    })
    _CACHE[key] = df
    return df


def _require(df: pd.DataFrame, ticker: str, min_bars: int) -> pd.DataFrame:
    if len(df) < min_bars:
        raise RuntimeError(f"only {len(df)} bars for {ticker}, need {min_bars}")
    return df


def _vix_robinhood() -> float:
    payload = _robinhood_call("get_index_quotes", {"symbols": ["VIX"]})
    quotes = (payload.get("data") or {}).get("quotes") or []
    value = next((q.get("value") for q in quotes if (q.get("symbol") or "").upper() == "VIX"), None)
    if value in (None, ""):
        raise RuntimeError("no VIX value in index quote")
    return float(value)


def _vix_yahoo() -> float:
    import yfinance as yf  # noqa: PLC0415
    data = yf.Ticker("^VIX").history(period="5d")
    if data.empty:
        raise RuntimeError("empty VIX response")
    return float(data["Close"].iloc[-1])


def get_vix_value() -> float:
    """Latest VIX level. Robinhood quotes it at whole-number precision."""
    key = ("vix",)
    if key not in _CACHE:
        _CACHE[key] = _first_success("VIX", {"robinhood": _vix_robinhood, "yahoo": _vix_yahoo})
    return _CACHE[key]
