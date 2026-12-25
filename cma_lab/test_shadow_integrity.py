"""Shadow entries must not carry another ticker's price, implausible moves are
voided rather than graded, and the promotion baseline mirrors the live gate."""
import json
import random
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "backtest"))
sys.path.insert(0, str(HERE.parent / "spy_decision_engine"))

import committee  # noqa: E402
import strategy_lab as lab  # noqa: E402
from shadow import ShadowStore  # noqa: E402
from strategies import Bar, StrategyContext  # noqa: E402


class ShadowResolveTests(unittest.TestCase):
    def store(self):
        return ShadowStore(Path(tempfile.mkdtemp()) / "shadow.json")

    def record(self, st, price):
        return st.record_pass(debate_id="d", symbol="AAPL", side="buy", entry_price=price,
                              exit_plan={}, reason="r")

    def test_normal_resolution_is_graded(self):
        st = self.store()
        e = self.record(st, 340.0)
        out = st.resolve(e.id, exit_price=350.0)
        self.assertEqual(out["status"], "resolved")
        self.assertAlmostEqual(out["pnl"], 10.0)

    def test_phantom_entry_is_voided_not_graded(self):
        st = self.store()
        e = self.record(st, 692.0)            # SPY's price recorded for AAPL
        out = st.resolve(e.id, exit_price=343.449)
        self.assertEqual(out["status"], "voided")
        self.assertIsNone(out["pnl"])
        self.assertIn("implausible", out["void_reason"])
        self.assertEqual(st.summarize()["resolved"], 0)       # never reaches the regret stats

    def test_sudden_halving_is_voided_too(self):
        st = self.store()
        e = self.record(st, 100.0)
        self.assertEqual(st.resolve(e.id, exit_price=40.0)["status"], "voided")


class PassFallbackTests(unittest.TestCase):
    def run_pass(self, symbol, snapshot):
        st = ShadowStore(Path(tempfile.mkdtemp()) / "shadow.json")
        bull = {"suggested_trade": {"symbol": symbol, "side": "buy", "exit_plan": {}}}
        with mock.patch.object(committee, "_quote_for", return_value=None), \
             mock.patch.object(committee, "ShadowStore", lambda: st):
            msg = committee.make_h_pass("deb", bull, json.dumps(snapshot))({"reason": "no edge"})
        return msg, st._load()

    def test_spy_price_is_not_used_for_another_ticker(self):
        msg, entries = self.run_pass("AAPL", {"market_conditions": {"spy_price": 692.0}})
        self.assertEqual(entries, [])
        self.assertIn("no shadow recorded", msg)

    def test_spy_price_is_fine_for_spy(self):
        _, entries = self.run_pass("SPY", {"market_conditions": {"spy_price": 692.0}})
        self.assertEqual(entries[0]["entry_price"], 692.0)

    def test_tickers_own_entry_price_is_used(self):
        _, entries = self.run_pass("AAPL", {"entry_strategy": {"current_entry": 343.5},
                                            "market_conditions": {"spy_price": 692.0}})
        self.assertEqual(entries[0]["entry_price"], 343.5)


def walk(n, seed, drift):
    rnd = random.Random(seed)
    px, bars = 100.0, []
    for i in range(n):
        px *= 1 + rnd.gauss(drift, 0.012)
        bars.append(Bar(date(2025, 1, 1) + timedelta(days=i), px, px * 1.006, px * 0.994, px,
                        1e6 * (1 + rnd.random())))
    return bars


class BaselineParityTests(unittest.TestCase):
    """live_gate must agree with SPYMomentumEngine on whether a trade is allowed."""

    def engine_allows(self, bars):
        from context.market_context import MarketContext
        from engines.spy_momentum import SPYMomentumEngine
        closes, vols = [b.close for b in bars][-50:], [b.volume for b in bars][-50:]
        ctx = MarketContext()
        with mock.patch("engines.spy_momentum.get_historical_spy_data", return_value=(closes, vols, [])), \
             mock.patch.object(SPYMomentumEngine, "_write_report"):
            SPYMomentumEngine().run(ctx)
        return bool(ctx.spy_momentum["trade_allowed"])

    def test_agrees_with_the_live_gate_on_many_histories(self):
        agree = allowed = 0
        for seed in range(60):
            for drift in (-0.002, 0.0, 0.002, 0.004):
                bars = walk(120, seed, drift)
                live = self.engine_allows(bars)
                base = lab.live_gate(StrategyContext(bars=bars)) is not None
                self.assertEqual(live, base, (seed, drift))
                agree += 1
                allowed += live
        self.assertGreater(allowed, 5)       # the comparison saw both outcomes, not just "no"
        self.assertLess(allowed, agree)

    def test_baseline_uses_the_live_gate_not_trend_follow(self):
        self.assertIs(lab.live_gate.__module__, lab.__name__)


if __name__ == "__main__":
    unittest.main()
