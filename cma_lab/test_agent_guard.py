"""The guard decides what agents may merge without a human. It must be strict:
every test here is a way an agent PR could try to get more power than intended."""
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import agent_guard as g  # noqa: E402

TODAY = date(2026, 12, 22)
BASE = json.loads((REPO / "spy_decision_engine" / "tunables.json").read_text())

GOOD_STRATEGY = '''"""Buy when the close is above the 20-bar high."""
from strategies import Signal, StrategyContext
import math

NAME = "donchian_test"


def strategy(ctx):
    bars = ctx.bars
    if len(bars) < 21:
        return None
    high = max(b.high for b in bars[-21:-1])
    price = bars[-1].close
    if price > high:
        return Signal(side="buy", target=price * 1.05, stop=price * 0.97,
                      time_stop_days=8, conviction=0.5, rationale="20-bar breakout")
    return None
'''
PATH = "cma_lab/agent_strategies/donchian_test.py"


def edited(**changes):
    doc = copy.deepcopy(BASE)
    for name, change in changes.items():
        doc["params"][name].update(change)
    return json.dumps(doc)


def tun(**changes):
    return g.check_tunables(json.dumps(BASE), edited(**changes), TODAY)


class TunablesTests(unittest.TestCase):
    def test_one_small_in_bounds_change_passes(self):
        self.assertEqual(tun(rsi_bullish_min={"value": 47, "last_changed": "2026-12-22"}), [])

    def test_no_change_is_rejected(self):
        self.assertTrue(g.check_tunables(json.dumps(BASE), json.dumps(BASE), TODAY))

    def test_agent_cannot_widen_its_own_bounds(self):
        # the classic escape: move the limit and use it in the same PR
        problems = tun(rsi_bullish_min={"value": 30, "min": 20, "last_changed": "2026-12-22"})
        self.assertTrue(any("'min' is locked" in p for p in problems))

    def test_cannot_raise_max_step(self):
        self.assertTrue(any("'max_step' is locked" in p for p in
                            tun(rsi_bullish_min={"value": 40, "max_step": 99, "last_changed": "2026-12-22"})))

    def test_value_outside_bounds(self):
        self.assertTrue(any("outside the bounds" in p for p in
                            tun(rsi_bullish_min={"value": 61, "last_changed": "2026-12-22"})))

    def test_step_too_large(self):
        self.assertTrue(any("more than the allowed" in p for p in
                            tun(rsi_bullish_min={"value": 44, "last_changed": "2026-12-22"})))

    def test_two_parameters_in_one_pr(self):
        problems = tun(rsi_bullish_min={"value": 48, "last_changed": "2026-12-22"},
                       rsi_bullish_max={"value": 78, "last_changed": "2026-12-22"})
        self.assertTrue(any("only one parameter" in p for p in problems))

    def test_cooldown_between_changes(self):
        base = copy.deepcopy(BASE)
        base["params"]["rsi_bullish_min"]["last_changed"] = "2026-12-18"
        new = copy.deepcopy(base)
        new["params"]["rsi_bullish_min"].update(value=48, last_changed="2026-12-22")
        problems = g.check_tunables(json.dumps(base), json.dumps(new), TODAY)
        self.assertTrue(any("at most one change per 7 days" in p for p in problems))

    def test_last_changed_must_be_stamped(self):
        self.assertTrue(any("last_changed must be set" in p for p in
                            tun(rsi_bullish_min={"value": 48})))

    def test_cannot_backdate_last_changed(self):
        self.assertTrue(any("last_changed must be set" in p for p in
                            tun(rsi_bullish_min={"value": 48, "last_changed": "2026-01-01"})))

    def test_ints_stay_ints_and_bools_are_not_numbers(self):
        self.assertTrue(tun(ema_fast_period={"value": 8.5, "last_changed": "2026-12-22"}))
        self.assertTrue(tun(ema_fast_period={"value": True, "last_changed": "2026-12-22"}))

    def test_cross_constraints(self):
        base = copy.deepcopy(BASE)
        base["params"]["ema_slow_period"]["value"] = 16
        new = copy.deepcopy(base)
        new["params"]["ema_fast_period"].update(value=13, last_changed="2026-12-22")
        self.assertTrue(any("ema_fast_period must be" in p for p in
                            g.check_tunables(json.dumps(base), json.dumps(new), TODAY)))

    def test_params_cannot_be_added_or_removed(self):
        new = copy.deepcopy(BASE)
        new["params"]["new_param"] = new["params"]["rsi_bullish_min"]
        self.assertTrue(g.check_tunables(json.dumps(BASE), json.dumps(new), TODAY))
        del new["params"]["new_param"], new["params"]["rsi_bullish_max"]
        self.assertTrue(g.check_tunables(json.dumps(BASE), json.dumps(new), TODAY))

    def test_garbage_json(self):
        self.assertTrue(g.check_tunables(json.dumps(BASE), "{not json", TODAY))


class StrategySourceTests(unittest.TestCase):
    def problems(self, source, path=PATH):
        return g.check_strategy_source(path, source)

    def assertBlocked(self, source, fragment, path=PATH):
        out = self.problems(source, path)
        self.assertTrue(any(fragment in p for p in out), out)

    def test_well_formed_strategy_passes(self):
        self.assertEqual(self.problems(GOOD_STRATEGY), [])

    def test_bad_imports(self):
        for line in ("import os", "import subprocess", "import socket", "from os import path",
                     "from execution import execute_autonomous", "from risk_gate import evaluate",
                     "import requests", "from lab import mcp_call_tool", "from . import x",
                     "from strategies import _atr"):
            self.assertBlocked(GOOD_STRATEGY.replace("import math", line), "not allowed")

    def test_imports_hidden_inside_functions_are_blocked(self):
        for line in ("import os", "from os import system", "import subprocess as sp"):
            self.assertBlocked(GOOD_STRATEGY.replace("    bars = ctx.bars\n", f"    {line}\n    bars = ctx.bars\n"),
                               "module level")

    def test_dynamic_code_and_io(self):
        for body in ("open('/etc/passwd')", "exec('1')", "eval('1')", "__import__('os')",
                     "getattr(ctx, 'bars')", "globals()", "compile('1', 'x', 'eval')"):
            src = GOOD_STRATEGY.replace("    bars = ctx.bars\n", f"    {body}\n    bars = ctx.bars\n")
            self.assertBlocked(src, "not allowed")

    def test_dunder_and_private_attribute_escapes(self):
        for expr in ("ctx.__class__", "ctx.bars.__class__.__mro__", "ctx._secret",
                     "().__class__.__bases__[0].__subclasses__()"):
            src = GOOD_STRATEGY.replace("    bars = ctx.bars\n", f"    x = {expr}\n    bars = ctx.bars\n")
            self.assertBlocked(src, "not allowed")

    def test_loops_that_can_hang(self):
        src = GOOD_STRATEGY.replace("    bars = ctx.bars\n", "    while True:\n        pass\n    bars = ctx.bars\n")
        self.assertBlocked(src, "While is not allowed")

    def test_no_module_level_side_effects(self):
        self.assertBlocked(GOOD_STRATEGY + "\nprint('hi')\n", "only imports, literal constants")
        self.assertBlocked(GOOD_STRATEGY + "\nX = [i for i in range(10**9)]\n", "must be literals")

    def test_classes_and_context_managers_blocked(self):
        self.assertBlocked(GOOD_STRATEGY + "\nclass A:\n    pass\n", "ClassDef")

    def test_name_must_match_file_and_strategy_must_exist(self):
        self.assertBlocked(GOOD_STRATEGY.replace('"donchian_test"', '"other"'), "NAME must be")
        self.assertBlocked(GOOD_STRATEGY.replace("def strategy", "def other"), "must define")

    def test_recursion_blocked(self):
        src = GOOD_STRATEGY.replace("    bars = ctx.bars\n", "    strategy(ctx)\n    bars = ctx.bars\n")
        self.assertBlocked(src, "may not call itself")

    def test_path_rules(self):
        for bad in ("cma_lab/agent_strategies/__init__.py", "cma_lab/agent_strategies/Bad.py",
                    "cma_lab/agent_strategies/sub/x.py", "cma_lab/execution.py"):
            self.assertTrue(self.problems(GOOD_STRATEGY, bad), bad)

    def test_size_limit_and_syntax(self):
        self.assertBlocked(GOOD_STRATEGY + "#" * 13000, "larger than")
        self.assertBlocked("def strategy(:", "syntax error")


class ChangeSetTests(unittest.TestCase):
    def test_strategy_add_passes(self):
        self.assertEqual(g.check([g.Change(PATH, "A", None, GOOD_STRATEGY)], TODAY, "agent/strat-x"), [])

    def test_strategy_delete_passes(self):
        self.assertEqual(g.check([g.Change(PATH, "D", GOOD_STRATEGY, None)], TODAY, "agent/retire"), [])

    def test_protected_files_always_need_a_human(self):
        for path in ("cma_lab/risk_gate.py", "cma_lab/execution.py", "scripts/agent_guard.py",
                     ".github/workflows/agent-pr.yml", "cma_lab/risk_overrides.json",
                     "cma_lab/agent_strategies/__init__.py", "cma_lab/run_reflection.sh",
                     "spy_decision_engine/tunables.py", "spy_decision_engine/config.py"):
            out = g.check([g.Change(path, "M", "a", "b")], TODAY, "agent/x")
            self.assertTrue(any("protected" in p for p in out), path)

    def test_sneaking_a_protected_file_in_with_a_valid_change(self):
        out = g.check([g.Change(PATH, "A", None, GOOD_STRATEGY),
                       g.Change("cma_lab/risk_gate.py", "M", "a", "b")], TODAY, "agent/x")
        self.assertTrue(any("risk_gate.py: protected" in p for p in out))

    def test_cannot_mix_tunables_and_strategies(self):
        out = g.check([g.Change(PATH, "A", None, GOOD_STRATEGY),
                       g.Change(g.TUNABLES_PATH, "M", json.dumps(BASE),
                                edited(rsi_bullish_min={"value": 48, "last_changed": "2026-12-22"}))],
                      TODAY, "agent/x")
        self.assertTrue(any("not both" in p for p in out))

    def test_too_many_files_and_empty(self):
        many = [g.Change(f"cma_lab/agent_strategies/s{i}x.py", "A", None, GOOD_STRATEGY.replace(
            "donchian_test", f"s{i}x")) for i in range(4)]
        self.assertTrue(any("at most 3" in p for p in g.check(many, TODAY, "agent/x")))
        self.assertTrue(g.check([], TODAY, "agent/x"))

    def test_branch_must_be_an_agent_branch(self):
        self.assertTrue(any("agent/" in p for p in
                            g.check([g.Change(PATH, "A", None, GOOD_STRATEGY)], TODAY, "feature/x")))

    def test_tunables_cannot_be_created_or_deleted(self):
        self.assertTrue(g.check([g.Change(g.TUNABLES_PATH, "D", json.dumps(BASE), None)], TODAY, "agent/x"))


class GitIntegrationTests(unittest.TestCase):
    """The CLI against a real repo: base and head commits, as CI sees them."""

    def run_git(self, cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    def make_repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for a in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            self.run_git(root, *a)
        (root / "spy_decision_engine").mkdir()
        (root / "spy_decision_engine" / "tunables.json").write_text(json.dumps(BASE))
        (root / "cma_lab").mkdir()
        (root / "cma_lab" / "risk_gate.py").write_text("CAP = 1\n")
        self.run_git(root, "add", "-A")
        self.run_git(root, "commit", "-qm", "base")
        return root

    def guard(self, root, today="2026-12-22", branch="agent/x"):
        return subprocess.run(
            [sys.executable, str(REPO / "scripts" / "agent_guard.py"), "--base", "HEAD~1",
             "--head", "HEAD", "--branch", branch, "--today", today],
            cwd=root, capture_output=True, text=True)

    def test_valid_param_change_exits_zero(self):
        root = self.make_repo()
        (root / "spy_decision_engine" / "tunables.json").write_text(
            edited(rsi_bullish_min={"value": 48, "last_changed": "2026-12-22"}))
        self.run_git(root, "commit", "-qam", "tune")
        out = self.guard(root)
        self.assertEqual(out.returncode, 0, out.stdout)

    def test_touching_risk_gate_exits_nonzero(self):
        root = self.make_repo()
        (root / "cma_lab" / "risk_gate.py").write_text("CAP = 999999\n")
        self.run_git(root, "commit", "-qam", "evil")
        out = self.guard(root)
        self.assertEqual(out.returncode, 1)
        self.assertIn("risk_gate.py: protected", out.stdout)


if __name__ == "__main__":
    unittest.main()
