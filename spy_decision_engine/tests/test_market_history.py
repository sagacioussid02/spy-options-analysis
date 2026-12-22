"""Multi-source market data: Robinhood first, Yahoo as fallback, never invented."""
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import market_history as mh  # noqa: E402


def bars(n=20, interpolated_at=None):
    out = []
    for i in range(n):
        out.append({"begins_at": f"2026-11-{i + 1:02d}T00:00:00Z", "open_price": "10.0",
                    "high_price": "11.0", "low_price": "9.0", "close_price": str(10 + i),
                    "volume": 1000 + i, "session": "reg",
                    **({"interpolated": True} if i == interpolated_at else {})})
    return {"data": {"results": [{"symbol": "AAPL", "bars": out}]}}


def frame(n=20):
    return pd.DataFrame({c: [1.0] * n for c in mh._COLUMNS})


class MarketHistoryTests(unittest.TestCase):
    def setUp(self):
        mh._CACHE.clear()
        self.addCleanup(mh._CACHE.clear)
        env = patch.dict(os.environ, {"MARKET_DATA_SOURCES": "robinhood,yahoo"})
        env.start()
        self.addCleanup(env.stop)

    def test_parse_drops_interpolated_and_orders_oldest_first(self):
        df = mh.parse_robinhood_bars(bars(5, interpolated_at=2), "AAPL")
        self.assertEqual(len(df), 4)
        self.assertEqual(list(df.columns), mh._COLUMNS)
        self.assertTrue(df.index.is_monotonic_increasing)
        self.assertEqual(df["Close"].iloc[0], 10.0)

    def test_parse_wrong_symbol_is_empty(self):
        self.assertTrue(mh.parse_robinhood_bars(bars(5), "MSFT").empty)

    def test_robinhood_is_used_first_and_yahoo_untouched(self):
        with patch.object(mh, "_robinhood_call", return_value=bars(20)), \
                patch.object(mh, "_history_yahoo") as yahoo:
            self.assertEqual(len(mh.get_daily_history("AAPL")), 20)
        yahoo.assert_not_called()

    def test_falls_back_to_yahoo_when_robinhood_fails(self):
        with patch.object(mh, "_robinhood_call", side_effect=RuntimeError("401")), \
                patch.object(mh, "_history_yahoo", return_value=frame(30)):
            self.assertEqual(len(mh.get_daily_history("AAPL")), 30)

    def test_too_few_bars_counts_as_failure(self):
        with patch.object(mh, "_robinhood_call", return_value=bars(5)), \
                patch.object(mh, "_history_yahoo", return_value=frame(30)):
            self.assertEqual(len(mh.get_daily_history("AAPL")), 30)

    def test_all_sources_failing_raises_never_invents(self):
        with patch.object(mh, "_robinhood_call", side_effect=RuntimeError("down")), \
                patch.object(mh, "_history_yahoo", side_effect=RuntimeError("429")):
            with self.assertRaises(mh.MarketDataUnavailable) as ctx:
                mh.get_daily_history("AAPL")
        self.assertIn("robinhood", str(ctx.exception))
        self.assertIn("yahoo", str(ctx.exception))

    def test_source_order_is_configurable(self):
        with patch.dict(os.environ, {"MARKET_DATA_SOURCES": "yahoo"}), \
                patch.object(mh, "_robinhood_call") as rh, \
                patch.object(mh, "_history_yahoo", return_value=frame(20)):
            mh.get_daily_history("AAPL")
        rh.assert_not_called()

    def test_result_is_cached_per_process(self):
        with patch.object(mh, "_robinhood_call", return_value=bars(20)) as rh:
            mh.get_daily_history("AAPL")
            mh.get_daily_history("AAPL")
        self.assertEqual(rh.call_count, 1)

    def test_vix_falls_back_to_yahoo(self):
        with patch.object(mh, "_robinhood_call", side_effect=RuntimeError("down")), \
                patch.object(mh, "_vix_yahoo", return_value=18.5):
            self.assertEqual(mh.get_vix_value(), 18.5)

    def test_vix_from_robinhood(self):
        q = {"data": {"quotes": [{"symbol": "VIX", "value": "17"}]}}
        with patch.object(mh, "_robinhood_call", return_value=q):
            self.assertEqual(mh.get_vix_value(), 17.0)


if __name__ == "__main__":
    unittest.main()
