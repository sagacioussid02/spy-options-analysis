"""No trade signal may come from fake or mismatched data.

Covers the Dec 14 incident: yfinance failures fell back to a hard-coded,
steadily rising price series (ending at $692.0), which the engine scored as
BULLISH 74.2 for JPM/TQQQ/SOXL/SPXL alike; and a single shared
final_decision.json let one ticker's decision be read as another's. Also
covers a run killed mid-flight (Mac slept) being reported as interrupted."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import run_health
import trade_intent

ENGINE_DIR = Path(__file__).resolve().parent.parent / "spy_decision_engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))
from utils import data_fetcher  # noqa: E402


class DecisionLoaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "final_decision.json"
        self.now = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)

    def write(self, **fields):
        decision = {"decision": "BUY MICRO", "final_score": 74.2}
        decision.update(fields)
        self.path.write_text(json.dumps(decision))

    def load(self, ticker="JPM"):
        return trade_intent.load_decision(self.path, expected_ticker=ticker, now=self.now)

    def test_fresh_decision_for_the_same_ticker_loads(self):
        self.write(ticker="JPM", generated_at=(self.now - timedelta(minutes=5)).isoformat())
        self.assertEqual(self.load()["final_score"], 74.2)

    def test_decision_for_another_ticker_is_refused(self):
        self.write(ticker="AAPL", generated_at=self.now.isoformat())
        with self.assertRaisesRegex(trade_intent.StaleDecision, "for AAPL, not JPM"):
            self.load()

    def test_unstamped_decision_is_refused(self):
        self.write(generated_at=self.now.isoformat())
        with self.assertRaisesRegex(trade_intent.StaleDecision, "unknown ticker"):
            self.load()

    def test_stale_decision_is_refused(self):
        self.write(ticker="JPM", generated_at=(self.now - timedelta(hours=7)).isoformat())
        with self.assertRaisesRegex(trade_intent.StaleDecision, "hours old"):
            self.load()

    def test_missing_generated_at_is_refused(self):
        self.write(ticker="JPM")
        with self.assertRaisesRegex(trade_intent.StaleDecision, "generated_at"):
            self.load()

    def test_checks_can_be_disabled_explicitly(self):
        self.write()
        decision = trade_intent.load_decision(self.path, expected_ticker=None, max_age=None)
        self.assertEqual(decision["decision"], "BUY MICRO")

    def test_agent_tools_get_an_explanation_instead_of_another_tickers_data(self):
        self.write(ticker="AAPL", generated_at=datetime.now(timezone.utc).isoformat())
        data, problem = trade_intent.describe_decision_for_agents(self.path, ticker="JPM")
        self.assertIsNone(data)
        self.assertIn("no usable engine report for JPM", problem)

    def test_agent_tools_report_a_missing_file(self):
        data, problem = trade_intent.describe_decision_for_agents(self.path)
        self.assertIsNone(data)
        self.assertEqual(problem, "(no engine report found)")


class NoMockMarketDataTests(unittest.TestCase):
    """Every data source failing must raise, never return invented data. Price
    history and VIX now come from utils.market_history (Robinhood, then Yahoo)."""

    def setUp(self):
        from utils import market_history
        self.mh = market_history
        market_history._CACHE.clear()
        self.addCleanup(market_history._CACHE.clear)

    def all_sources_fail(self, error="429 Too Many Requests"):
        return (patch.object(self.mh, "_robinhood_call", side_effect=RuntimeError(error)),
                patch.object(self.mh, "_history_yahoo", side_effect=RuntimeError(error)),
                patch.object(self.mh, "_vix_yahoo", side_effect=RuntimeError(error)))

    def test_failed_price_fetch_raises_instead_of_returning_mock_prices(self):
        a, b, c = self.all_sources_fail()
        with a, b, c:
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "JPM"):
                data_fetcher.get_historical_spy_data("JPM")

    def test_empty_price_history_raises(self):
        import pandas as pd
        empty = pd.DataFrame(columns=self.mh._COLUMNS)
        with patch.object(self.mh, "_robinhood_call", return_value={"data": {"results": []}}), \
                patch.object(self.mh, "_history_yahoo", return_value=empty):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "TQQQ"):
                data_fetcher.get_historical_spy_data("TQQQ")

    def test_missing_yfinance_raises(self):
        with patch.object(data_fetcher, "YFINANCE_AVAILABLE", False):
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_market_data()

    def test_exception_type_is_shared_between_modules(self):
        self.assertIs(data_fetcher.MarketDataUnavailable, self.mh.MarketDataUnavailable)

    def test_no_news_means_no_headlines_not_made_up_ones(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(data_fetcher.get_news_headlines("JPM"), [])

    def test_mock_series_helpers_are_gone(self):
        for name in ("_get_mock_historical_spy_data", "_get_mock_market_data", "_get_mock_headlines"):
            self.assertFalse(hasattr(data_fetcher, name), name)

    def test_failed_vix_fetch_raises_instead_of_a_made_up_vix(self):
        a, b, c = self.all_sources_fail("timeout")
        with a, b, c:
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "VIX"):
                data_fetcher.get_vix()

    def test_empty_vix_response_raises(self):
        with patch.object(self.mh, "_robinhood_call", return_value={"data": {"quotes": []}}), \
                patch.object(self.mh, "_vix_yahoo", side_effect=RuntimeError("empty VIX response")):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "VIX"):
                data_fetcher.get_vix()

    def test_price_analysis_no_longer_falls_back_to_hardcoded_spy_prices(self):
        from engines.price_analysis import PriceAnalysisEngine
        a, b, c = self.all_sources_fail()
        with a, b, c:
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                PriceAnalysisEngine()._get_daily_data("AAPL")


class InterruptedRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.state_path = root / "run_health.json"
        self.status_path = root / "run_status.txt"
        self.started = datetime(2026, 12, 14, 14, 47, tzinfo=timezone.utc)
        run_health.start_run(state_path=self.state_path, status_path=self.status_path, now=self.started)

    def check(self, hours_later):
        with patch.object(run_health, "send_ntfy_text",
                          return_value={"status": "sent", "detail": "posted"}) as notify:
            result = run_health.check_stale(
                max_age=timedelta(days=7),
                state_path=self.state_path,
                status_path=self.status_path,
                now=self.started + timedelta(hours=hours_later),
            )
        return result, notify

    def test_run_stuck_in_running_is_reported_interrupted_once(self):
        result, notify = self.check(hours_later=8)
        self.assertEqual(result["status"], "interrupted")
        self.assertTrue(self.status_path.read_text().startswith("interrupted |"))
        notify.assert_called_once()
        self.assertIn("interrupted", notify.call_args.args[0])

        result, notify = self.check(hours_later=9)
        self.assertNotEqual(result["status"], "interrupted")
        self.assertNotIn("interrupted", " ".join(str(c.args[0]) for c in notify.call_args_list))

    def test_run_still_within_its_deadline_is_left_alone(self):
        result, notify = self.check(hours_later=1)
        self.assertNotEqual(result["status"], "interrupted")


if __name__ == "__main__":
    unittest.main()
