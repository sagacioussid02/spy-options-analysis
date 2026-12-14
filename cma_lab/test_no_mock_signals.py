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
    def fake_yf(self, history=None, error=None):
        ticker = MagicMock()
        if error is not None:
            ticker.history.side_effect = error
        else:
            ticker.history.return_value = history
        yf = MagicMock()
        yf.Ticker.return_value = ticker
        return yf

    def test_failed_price_fetch_raises_instead_of_returning_mock_prices(self):
        with patch.object(data_fetcher, "yf", self.fake_yf(error=RuntimeError("429 Too Many Requests")), create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "JPM"):
                data_fetcher.get_historical_spy_data("JPM")

    def test_empty_price_history_raises(self):
        empty = MagicMock(empty=True)
        with patch.object(data_fetcher, "yf", self.fake_yf(history=empty), create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "no TQQQ price history"):
                data_fetcher.get_historical_spy_data("TQQQ")

    def test_missing_yfinance_raises(self):
        with patch.object(data_fetcher, "YFINANCE_AVAILABLE", False):
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_historical_spy_data("SOXL")
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_market_data()

    def test_no_news_means_no_headlines_not_made_up_ones(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(data_fetcher.get_news_headlines("JPM"), [])

    def test_mock_series_helpers_are_gone(self):
        for name in ("_get_mock_historical_spy_data", "_get_mock_market_data", "_get_mock_headlines"):
            self.assertFalse(hasattr(data_fetcher, name), name)

    def test_failed_vix_fetch_raises_instead_of_a_made_up_vix(self):
        with patch.object(data_fetcher, "yf", self.fake_yf(error=RuntimeError("timeout")), create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "VIX"):
                data_fetcher.get_vix()

    def test_empty_vix_history_raises(self):
        with patch.object(data_fetcher, "yf", self.fake_yf(history=MagicMock(empty=True)), create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "no VIX data"):
                data_fetcher.get_vix()

    def test_iv_percentile_without_an_option_chain_raises(self):
        yf = MagicMock()
        yf.Ticker.return_value.options = ()
        with patch.object(data_fetcher, "yf", yf, create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaisesRegex(data_fetcher.MarketDataUnavailable, "IV percentile"):
                data_fetcher.get_spy_iv_percentile()

    def test_iv_percentile_fetch_error_raises(self):
        yf = MagicMock()
        yf.Ticker.side_effect = RuntimeError("429")
        with patch.object(data_fetcher, "yf", yf, create=True), \
                patch.object(data_fetcher, "YFINANCE_AVAILABLE", True):
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_spy_iv_percentile()

    def test_missing_yfinance_raises_for_vix_and_iv(self):
        with patch.object(data_fetcher, "YFINANCE_AVAILABLE", False):
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_vix()
            with self.assertRaises(data_fetcher.MarketDataUnavailable):
                data_fetcher.get_spy_iv_percentile()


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
