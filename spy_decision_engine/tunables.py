"""
Tunable parameters of the momentum gate, read from tunables.json.

This file is the ONLY place the self-improvement loop may change a number in
the live engine, and only within the bounds written next to each value. The
bounds, the step limits and this loader are human-owned: agent pull requests may
change a value, never a bound (scripts/agent_guard.py enforces that in CI).

The loader fails safe: a missing, unreadable or out-of-bounds file falls back to
the hard-coded defaults below, which are the values the desk ran on before
parameters were tunable.
"""
from __future__ import annotations

import json
from pathlib import Path

PATH = Path(__file__).with_name("tunables.json")

DEFAULTS = {
    "rsi_bullish_min": 50,
    "rsi_bullish_max": 80,
    "ema_fast_period": 9,
    "ema_slow_period": 21,
}


def _valid(spec: dict, value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and spec["min"] <= value <= spec["max"])


def load(path: Path = PATH) -> dict:
    """name -> value, always complete and within bounds."""
    values = dict(DEFAULTS)
    try:
        params = json.loads(Path(path).read_text())["params"]
        for name in DEFAULTS:
            spec = params[name]
            if _valid(spec, spec["value"]):
                values[name] = int(spec["value"]) if spec.get("type") == "int" else float(spec["value"])
    except Exception:  # noqa: BLE001 — any problem means "use the defaults"
        return dict(DEFAULTS)
    # Cross-constraints: a bad pair would make the gate unsatisfiable or meaningless.
    if values["ema_fast_period"] >= values["ema_slow_period"] - 3:
        values["ema_fast_period"] = DEFAULTS["ema_fast_period"]
        values["ema_slow_period"] = DEFAULTS["ema_slow_period"]
    if values["rsi_bullish_min"] >= values["rsi_bullish_max"] - 10:
        values["rsi_bullish_min"] = DEFAULTS["rsi_bullish_min"]
        values["rsi_bullish_max"] = DEFAULTS["rsi_bullish_max"]
    return values
