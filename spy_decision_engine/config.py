"""
Global configuration for the SPY decision engine.
"""
import os

# Directory paths
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REPORTS_DIR = os.environ.get("SPY_REPORTS_DIR", os.path.join(BASE_DIR, "reports"))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
RAW_DATA_DIR = os.path.join(DATA_DIR, "raw")

# The ticker this run analyzes. One at a time — set via env (cma_lab passes
# this through when it launches the engine; a manual run exports it or edits
# the default here).
TICKER = os.environ.get("TICKER", "SPY")

# Tickers treated as an INDEX: engines that reason about index composition
# (holdings weighting, top-contributor alignment) only run for these.
INDEX_TICKERS = {"SPY"}

# Top SPY contributors to track
TOP_STOCKS = ["NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "TSLA", "BRK-B"]

# Technical indicators settings. The momentum-gate values come from tunables.json
# (bounded, changeable only through the guarded self-improvement pull requests);
# the names EMA_9_PERIOD / EMA_21_PERIOD are kept for the engines that import them.
import tunables as _tunables

_T = _tunables.load()
EMA_9_PERIOD = _T["ema_fast_period"]
EMA_21_PERIOD = _T["ema_slow_period"]
RSI_PERIOD = 14

# Momentum thresholds
RSI_BULLISH_MIN = _T["rsi_bullish_min"]
RSI_BULLISH_MAX = _T["rsi_bullish_max"]

# Volatility thresholds
VIX_HIGH_THRESHOLD = 20.0

# News sentiment keywords
POSITIVE_KEYWORDS = [
    "beat", "beats", "surge", "jump", "gain", "profit", "strong",
    "bullish", "upside", "positive", "success", "growth", "soar",
    "rally", "upgrade", "outperform", "record", "new high",
    "momentum", "breakout", "rally", "recovery", "buy",
    "innovation", "launches", "new product", "announcement",
    "earnings beat", "revenue growth", "margin expansion"
]

NEGATIVE_KEYWORDS = [
    "miss", "decline", "drop", "loss", "weak", "bearish",
    "downside", "negative", "fail", "crash", "plunge", "concern",
    "selloff", "downgrade", "underperform", "warning", "risk",
    "recession", "slowdown", "weakness", "sell", "headwind",
    "earnings miss", "disappointing", "challenges", "pressure"
]
