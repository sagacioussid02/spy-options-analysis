"""Plain-language desk tools: sizing, refusals, and that none places an order."""
import json
import unittest
from unittest.mock import patch

import desk_intents
from risk_gate import RiskConfig

CFG = RiskConfig(symbol_whitelist=("MSFT", "AAPL"))
QUOTE = json.dumps({"data": {"results": [{"symbol": "MSFT", "quote": {
    "last_trade_price": "400.00", "adjusted_previous_close": "410.00",
    "bid_price": "399.9", "ask_price": "400.1"}}]}})
POSITIONS = json.dumps({"data": {"positions": [{"symbol": "MSFT", "quantity": "0.5",
                                                 "shares_available_for_sells": "0.5",
                                                 "average_buy_price": "380.00"}]}})


def fake_broker(name, args):
    if name == "get_equity_quotes":
        return QUOTE
    if name == "get_equity_positions":
        return POSITIONS
    raise AssertionError(f"unexpected broker call {name}")


def complete_review(symbol, side, qty, *a, **k):
    return {"review_id": "rev_x", "status": "complete", "request": {"ticker": symbol, "side": side, "quantity": qty},
            "judgment": {"label": "doubt", "summary": "s", "doubts": ["d"], "trend": "BEARISH"}}


class DeskIntentTests(unittest.TestCase):
    def setUp(self):
        for p in (patch("lab.mcp_call_tool", side_effect=fake_broker),
                  patch("risk_gate.load_risk_config", return_value=CFG),
                  patch("desk_intents._buying_power", return_value=50.0),
                  patch("execution.ACCOUNT", "acct")):
            p.start()
            self.addCleanup(p.stop)

    def test_default_buy_size_fits_buying_power(self):
        with patch("trade_analyst.start_trade_review", side_effect=complete_review) as review:
            out = desk_intents.should_i_buy("msft")
        self.assertEqual(review.call_args.args[:3], ("MSFT", "buy", 0.125))
        self.assertEqual(out["estimated_cost"], 50.0)
        self.assertFalse(out["order_submitted"])
        self.assertIn("acknowledge_doubts=true", out["next_step"])

    def test_dollar_sizing(self):
        with patch("trade_analyst.start_trade_review", side_effect=complete_review) as review:
            desk_intents.should_i_buy("MSFT", dollars=20)
        self.assertEqual(review.call_args.args[2], 0.05)

    def test_buy_over_buying_power_is_refused_before_analysis(self):
        with patch("trade_analyst.start_trade_review") as review:
            out = desk_intents.should_i_buy("MSFT", quantity=1)
        review.assert_not_called()
        self.assertIn("buying power", out["error"])

    def test_buy_off_list_is_refused(self):
        out = desk_intents.should_i_buy("TSLA")
        self.assertIn("not on the desk's trade list", out["error"])

    def test_sell_defaults_to_all_sellable_and_reports_gain(self):
        with patch("trade_analyst.start_trade_review", side_effect=complete_review) as review:
            out = desk_intents.prepare_sell("MSFT")
        self.assertEqual(review.call_args.args[:3], ("MSFT", "sell", 0.5))
        self.assertEqual(out["gain_loss_on_sale"], 10.0)
        self.assertFalse(out["order_submitted"])

    def test_sell_more_than_held_is_refused(self):
        out = desk_intents.prepare_sell("MSFT", quantity=2)
        self.assertIn("at most 0.5", out["error"])

    def test_how_is_stock_doing(self):
        with patch("trade_analyst._all_reviews", return_value={}), \
                patch("journal.TradeJournal.open_positions", return_value=[]):
            out = desk_intents.how_is_stock_doing("MSFT")
        self.assertEqual(out["day_change_pct"], -2.44)
        self.assertEqual(out["position"]["unrealized_gain"], 10.0)


class SutraIntentToolTests(unittest.TestCase):
    def test_intent_tools_listed_and_execute_never_listed(self):
        import sutra_api

        for trading in (False, True):
            names = {t.name for t in sutra_api._tools(sutra_api.Runs(), trading=trading)}
            self.assertTrue({"should_i_buy", "prepare_sell", "how_is_stock_doing"} <= names)
            self.assertFalse(sutra_api.NEVER_LISTED & names)

    def test_sutra_says_ordering_is_off_when_trading_disabled(self):
        import sutra_api

        answer = {"review_id": "rev_x", "next_step": "call place_desk_order"}
        out = sutra_api._sutra_next_step(answer, None)
        self.assertIn("turned off", out["next_step"])


if __name__ == "__main__":
    unittest.main()
