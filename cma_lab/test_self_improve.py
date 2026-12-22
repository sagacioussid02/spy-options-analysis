import json
import os
import random
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "backtest"))
sys.path.insert(0, str(REPO / "scripts"))
sys.path.insert(0, str(REPO / "spy_decision_engine"))

import self_improve  # noqa: E402
import strategy_lab as lab  # noqa: E402
import tunable_eval  # noqa: E402
import tunables  # noqa: E402
from strategies import Bar  # noqa: E402

TUN = (REPO / "spy_decision_engine" / "tunables.json").read_text()
TODAY = date(2026, 12, 22)

GOOD = '''NAME = "breakout_x"
from strategies import Signal


def strategy(ctx):
    bars = ctx.bars
    if len(bars) < 21:
        return None
    price = bars[-1].close
    if price > max(b.high for b in bars[-21:-1]):
        return Signal(side="buy", target=price * 1.05, stop=price * 0.97, time_stop_days=5,
                      conviction=0.5, rationale="breakout")
    return None
'''


def walk(n=300, seed=3, drift=0.0008):
    rnd = random.Random(seed)
    px, bars = 100.0, []
    for i in range(n):
        px *= 1 + rnd.gauss(drift, 0.012)
        bars.append(Bar(date(2025, 1, 1) + timedelta(days=i), px, px * 1.008, px * 0.992, px, 1e6))
    return bars


class TunablesLoaderTests(unittest.TestCase):
    def write(self, **values):
        doc = json.loads(TUN)
        for k, v in values.items():
            doc["params"][k]["value"] = v
        p = Path(tempfile.mkdtemp()) / "t.json"
        p.write_text(json.dumps(doc))
        return p

    def test_shipped_file_equals_defaults(self):
        self.assertEqual(tunables.load(), tunables.DEFAULTS)

    def test_valid_value_is_used(self):
        self.assertEqual(tunables.load(self.write(rsi_bullish_min=47))["rsi_bullish_min"], 47)

    def test_out_of_bounds_value_falls_back(self):
        self.assertEqual(tunables.load(self.write(rsi_bullish_min=5))["rsi_bullish_min"], 50)

    def test_missing_or_corrupt_file_gives_defaults(self):
        self.assertEqual(tunables.load(Path("/nonexistent/t.json")), tunables.DEFAULTS)
        p = Path(tempfile.mkdtemp()) / "t.json"
        p.write_text("{oops")
        self.assertEqual(tunables.load(p), tunables.DEFAULTS)

    def test_unsatisfiable_pairs_revert(self):
        v = tunables.load(self.write(ema_fast_period=13, ema_slow_period=15))
        self.assertEqual((v["ema_fast_period"], v["ema_slow_period"]), (9, 21))


class ParamChangeTests(unittest.TestCase):
    def test_valid_change_builds_and_passes_guard(self):
        text, problems = self_improve.build_param_change("rsi_bullish_min", 47, TODAY, TUN)
        self.assertEqual(problems, [])
        self.assertEqual(json.loads(text)["params"]["rsi_bullish_min"]["last_changed"], "2026-12-22")

    def test_bad_changes_are_rejected_before_any_backtest(self):
        for name, val in (("rsi_bullish_min", 30), ("rsi_bullish_min", 56), ("nope", 1),
                          ("rsi_bullish_min", "abc"), ("ema_fast_period", 8.5)):
            _, problems = self_improve.build_param_change(name, val, TODAY, TUN)
            self.assertTrue(problems, (name, val))

    def test_dry_run_by_default_never_opens_a_pr(self):
        opener = mock.Mock()
        bars = lambda: {"AAA": walk()}  # noqa: E731
        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(self_improve, "evaluate_param", return_value={"accept": True, "reason": "ok"}):
            os.environ.pop("SPY_SELF_IMPROVE", None)
            res = self_improve.propose_param("rsi_bullish_min", 47, "why", today=TODAY, bars_fn=bars,
                                             tunables_text=TUN, pr_opener=opener)
        self.assertTrue(res["ok"] and res["dry_run"])
        opener.assert_not_called()

    def test_live_opens_pr_with_only_the_tunables_file(self):
        opener = mock.Mock(return_value="https://github.com/x/y/pull/1")
        with mock.patch.dict(os.environ, {"SPY_SELF_IMPROVE": "1"}), \
             mock.patch.object(self_improve, "evaluate_param", return_value={"accept": True, "reason": "ok"}):
            res = self_improve.propose_param("rsi_bullish_min", 47, "why", today=TODAY,
                                             bars_fn=lambda: {}, tunables_text=TUN, pr_opener=opener)
        self.assertEqual(res["pr"], "https://github.com/x/y/pull/1")
        branch, files = opener.call_args.args[0], opener.call_args.args[1]
        self.assertTrue(branch.startswith("agent/"))
        self.assertEqual(list(files), [self_improve.TUNABLES_REL])

    def test_rejected_evaluation_opens_nothing(self):
        opener = mock.Mock()
        with mock.patch.dict(os.environ, {"SPY_SELF_IMPROVE": "1"}), \
             mock.patch.object(self_improve, "evaluate_param", return_value={"accept": False, "reason": "worse"}):
            res = self_improve.propose_param("rsi_bullish_min", 47, "why", today=TODAY,
                                             bars_fn=lambda: {}, tunables_text=TUN, pr_opener=opener)
        self.assertFalse(res["ok"])
        opener.assert_not_called()

    def test_data_failure_means_no_change(self):
        def boom():
            raise RuntimeError("no data")
        res = self_improve.propose_param("rsi_bullish_min", 47, "why", today=TODAY, bars_fn=boom,
                                         tunables_text=TUN, pr_opener=mock.Mock())
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "evaluation")


class EvaluatorTests(unittest.TestCase):
    def test_make_gate_uses_parameters(self):
        loose = tunable_eval.make_gate({**tunables.DEFAULTS, "rsi_bullish_min": 40, "rsi_bullish_max": 90})
        strict = tunable_eval.make_gate({**tunables.DEFAULTS, "rsi_bullish_min": 60, "rsi_bullish_max": 70})
        from strategies import StrategyContext
        bars = walk(150, seed=5, drift=0.003)
        hits_loose = sum(1 for i in range(40, 150) if loose(StrategyContext(bars=bars[:i + 1])))
        hits_strict = sum(1 for i in range(40, 150) if strict(StrategyContext(bars=bars[:i + 1])))
        self.assertGreaterEqual(hits_loose, hits_strict)

    def test_identical_params_are_accepted_when_enough_trades(self):
        data = {f"T{i}": walk(300, seed=i, drift=0.002) for i in range(6)}
        out = tunable_eval.evaluate(dict(tunables.DEFAULTS), dict(tunables.DEFAULTS), data)
        if out["current"]["held_out"]["n"] >= tunable_eval.MIN_TRADES:
            self.assertTrue(out["accept"], out)
        else:
            self.assertFalse(out["accept"])

    def test_too_few_trades_is_inconclusive_rejection(self):
        out = tunable_eval.evaluate(dict(tunables.DEFAULTS), dict(tunables.DEFAULTS), {"A": walk(130)})
        self.assertFalse(out["accept"])
        self.assertIn("inconclusive", out["reason"])

    def test_no_history_rejects(self):
        self.assertFalse(tunable_eval.evaluate(dict(tunables.DEFAULTS), dict(tunables.DEFAULTS), {})["accept"])


class StrategySubmissionTests(unittest.TestCase):
    def test_good_strategy_passes_guard_and_smoke_test(self):
        res = self_improve.submit_strategy("breakout_x", GOOD, "idea", today=TODAY)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["dry_run"])

    def test_malicious_strategy_is_stopped_at_the_guard(self):
        evil = GOOD.replace("bars = ctx.bars", "import os\n    bars = ctx.bars")
        res = self_improve.submit_strategy("breakout_x", evil, "idea", today=TODAY)
        self.assertEqual(res["stage"], "guard")

    def test_broken_strategy_is_stopped_by_the_smoke_test(self):
        broken = GOOD.replace("price * 0.97", "price * 1.2")   # stop above price
        res = self_improve.submit_strategy("breakout_x", broken, "idea", today=TODAY)
        self.assertEqual(res["stage"], "smoke")

    def test_live_submission_writes_only_the_strategy_file(self):
        opener = mock.Mock(return_value="https://example/pr/2")
        with mock.patch.dict(os.environ, {"SPY_SELF_IMPROVE": "1"}):
            res = self_improve.submit_strategy("breakout_x", GOOD, "idea", today=TODAY, pr_opener=opener)
        self.assertEqual(res["pr"], "https://example/pr/2")
        self.assertEqual(list(opener.call_args.args[1]), ["cma_lab/agent_strategies/breakout_x.py"])


class FakeStore:
    def __init__(self):
        self.d = {}

    def load(self, name, default=None):
        return json.loads(json.dumps(self.d[name])) if name in self.d else default

    def save(self, name, obj):
        self.d[name] = json.loads(json.dumps(obj))


def always_buy(ctx):
    p = ctx.bars[-1].close
    from strategies import Signal
    return Signal("buy", p * 1.02, p * 0.98, 5, 0.5, "always")


class ShadowLabTests(unittest.TestCase):
    def test_signal_recorded_then_graded_against_later_bars(self):
        st = FakeStore()
        bars = walk(80, seed=1)
        day0 = bars[-1].date
        r1 = lab.run_shadow(["AAA"], today=day0, st=st, bars_fn=lambda s: bars,
                            strategies={"always": always_buy})
        self.assertTrue(any(n["strategy"] == "always" for n in r1["new_signals"]))
        future = bars + [Bar(day0 + timedelta(days=i), 100, 110, 99.9, 105, 1e6) for i in range(1, 8)]
        # force a target hit: after entry the high exceeds target
        entry = [n for n in r1["new_signals"] if n["strategy"] == "always"][0]["entry"]
        future = bars + [Bar(day0 + timedelta(days=i), entry, entry * 1.05, entry * 0.999, entry * 1.03, 1e6)
                         for i in range(1, 8)]
        r2 = lab.run_shadow(["AAA"], today=day0 + timedelta(days=8), st=st, bars_fn=lambda s: future,
                            strategies={"always": always_buy})
        self.assertGreaterEqual(r2["graded"], 1)
        graded = st.load("strategy_lab")["strategies"]["always"]["graded"]
        self.assertEqual(graded[0]["reason"], "target")

    def test_stop_is_checked_before_target_on_the_same_bar(self):
        rec = {"ticker": "A", "date": "2026-01-01", "entry": 100.0, "target": 102.0, "stop": 98.0, "days": 5}
        bars = [Bar(date(2026, 1, 2), 100, 103, 97, 100, 1)]
        self.assertEqual(lab.resolve(rec, bars)["reason"], "stop")

    def test_time_stop_and_unresolved(self):
        rec = {"ticker": "A", "date": "2026-01-01", "entry": 100.0, "target": 110.0, "stop": 90.0, "days": 3}
        bars = [Bar(date(2026, 1, 1) + timedelta(days=i), 100, 101, 99, 100.5, 1) for i in range(1, 3)]
        self.assertIsNone(lab.resolve(rec, bars))
        bars.append(Bar(date(2026, 1, 4), 100, 101, 99, 100.5, 1))
        self.assertEqual(lab.resolve(rec, bars)["reason"], "time")

    def test_insane_signals_are_ignored(self):
        from strategies import Signal
        bad = lambda ctx: Signal("buy", ctx.bars[-1].close * 3, ctx.bars[-1].close * 0.5, 5, 0.5, "x")  # noqa: E731
        state = {"strategies": {}}
        new = lab.record_signals(state, {"bad": bad}, {"A": walk(80)}, TODAY)
        self.assertFalse([n for n in new if n["strategy"] == "bad"])

    def test_hanging_strategy_is_cut_off(self):
        def hang(ctx):
            n = 0
            for _ in range(10 ** 12):
                n += 1
        with mock.patch.object(lab, "CALL_TIMEOUT_S", 1):
            self.assertIsNone(lab._run_signal(hang, walk(80)))

    def test_crashing_strategy_has_no_opinion(self):
        def crash(ctx):
            raise ValueError("boom")
        state = {"strategies": {}}
        lab.record_signals(state, {"crash": crash}, {"A": walk(80)}, TODAY)
        self.assertEqual(state["strategies"].get("crash", {"open": []})["open"], [])

    def _state(self, n, win_rate, name="s"):
        wins = int(n * win_rate)
        g = [{"ret": 0.03 if i < wins else -0.02} for i in range(n)]
        base = [{"ret": 0.03 if i < int(n * 0.5) else -0.02} for i in range(n)]
        return {"strategies": {name: {"status": "shadow", "open": [], "graded": g},
                               "_baseline": {"status": "shadow", "open": [], "graded": base}}}

    def test_promotion_needs_sample_edge_and_positive_expectancy(self):
        self.assertEqual(lab.evaluate_status(self._state(10, 0.9)), [])           # too few trades
        self.assertEqual(lab.evaluate_status(self._state(30, 0.5)), [])           # no edge over baseline
        st = self._state(30, 0.7)
        changes = lab.evaluate_status(st)
        self.assertEqual(changes[0]["to"], "promoted")
        self.assertEqual(st["strategies"]["s"]["status"], "promoted")

    def test_promoted_strategy_is_demoted_when_it_turns_negative(self):
        st = self._state(30, 0.7)
        lab.evaluate_status(st)
        st["strategies"]["s"]["graded"] += [{"ret": -0.02}] * lab.DEMOTE_WINDOW
        changes = lab.evaluate_status(st)
        self.assertIn("demoted", changes[0]["to"])

    def test_committee_context_only_lists_promoted_strategies(self):
        st = FakeStore()
        bars = walk(80, seed=1)
        self.assertEqual(lab.committee_context("AAA", st=st, strategies={"always": always_buy}, bars=bars), "")
        state = self._state(30, 0.7, name="always")
        lab.evaluate_status(state)
        st.save("strategy_lab", state)
        text = lab.committee_context("AAA", st=st, strategies={"always": always_buy}, bars=bars)
        self.assertIn("always", text)
        self.assertIn("advisory", text)

    def test_load_strategy_requires_matching_name(self):
        d = Path(tempfile.mkdtemp())
        (d / "ok_one.py").write_text(GOOD.replace("breakout_x", "ok_one"))
        (d / "bad_one.py").write_text(GOOD)            # NAME mismatch
        found = lab.discover(d)
        self.assertEqual(list(found), ["ok_one"])


if __name__ == "__main__":
    unittest.main()
