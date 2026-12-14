"""This system trades shares only: option order tools are always denied and
the options analysis code is gone from the engine."""
import importlib.util
import sys
import unittest
from pathlib import Path

import risk_gate

ENGINE_DIR = Path(__file__).resolve().parent.parent / "spy_decision_engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))


class SharesOnlyRiskGateTests(unittest.TestCase):
    def test_every_option_order_tool_is_denied(self):
        cfg = risk_gate.RiskConfig()
        for tool in ("place_option_order", "review_option_order", "cancel_option_order"):
            decision = risk_gate.evaluate(tool, {"symbol": "SPY", "side": "buy", "quantity": 1, "price": 1}, cfg)
            self.assertFalse(decision.allowed, tool)
            self.assertIn("shares only", " ".join(decision.reasons))

    def test_a_future_option_tool_name_is_denied_too(self):
        decision = risk_gate.evaluate("place_multi_leg_option_order", {"symbol": "SPY"}, risk_gate.RiskConfig())
        self.assertFalse(decision.allowed)

    def test_option_tools_are_denied_even_with_the_kill_switch_off_and_no_overrides(self):
        cfg = risk_gate.load_risk_config()
        self.assertFalse(hasattr(cfg, "equity_only"))
        self.assertFalse(risk_gate.evaluate("place_option_order", {}, cfg).allowed)

    def test_share_orders_still_pass(self):
        cfg = risk_gate.RiskConfig(symbol_whitelist=("AAPL",))
        decision = risk_gate.evaluate(
            "place_equity_order", {"symbol": "AAPL", "side": "buy", "quantity": 1, "price": 200}, cfg)
        self.assertTrue(decision.allowed, decision.reasons)


class OptionsCodeRemovedTests(unittest.TestCase):
    def test_options_engine_and_fetchers_are_gone(self):
        from utils import data_fetcher
        for name in ("get_option_chain_data", "get_spy_iv_percentile", "_get_mock_option_chain_data"):
            self.assertFalse(hasattr(data_fetcher, name), name)
        self.assertIsNone(importlib.util.find_spec("engines.options_whatif"))

    def test_config_has_no_option_parameters(self):
        import config
        for name in ("DEFAULT_OPTION_STRIKE", "DEFAULT_OPTION_EXPIRY", "DEFAULT_OPTION_TYPE",
                     "IV_PERCENTILE_HIGH_THRESHOLD"):
            self.assertFalse(hasattr(config, name), name)


if __name__ == "__main__":
    unittest.main()
