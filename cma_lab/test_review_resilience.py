"""A trade review can't get stuck at "running" and block later analyses."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import trade_analyst
from store import _json_safe


class JsonSafeTests(unittest.TestCase):
    def test_infinity_and_nan_become_null(self):
        doc = {"profit_factor": float("inf"), "x": [float("nan"), 1.5, -float("inf")],
               "nested": {"ok": 2}}
        text = json.dumps(_json_safe(doc), allow_nan=False)
        self.assertEqual(json.loads(text),
                         {"profit_factor": None, "x": [None, 1.5, None], "nested": {"ok": 2}})


class ReviewResilienceTests(unittest.TestCase):
    def setUp(self):
        self.reviews = {}
        patches = [
            patch("trade_analyst._all_reviews", side_effect=lambda: dict(self.reviews)),
            patch("trade_analyst._get_review", side_effect=lambda rid: dict(self.reviews[rid]) if rid in self.reviews else None),
            patch("trade_analyst._save_review", side_effect=lambda r: self.reviews.__setitem__(r["review_id"], dict(r))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_worker_exception_marks_review_as_error(self):
        self.reviews["rev_a"] = {"review_id": "rev_a", "status": "running",
                                 "request": {"ticker": "MSFT"}}
        with patch("trade_analyst._perform_review_inner", side_effect=ValueError("boom")):
            result = trade_analyst._perform_review("rev_a")
        self.assertEqual(result["status"], "analysis_error")
        self.assertEqual(self.reviews["rev_a"]["status"], "analysis_error")

    def test_orphaned_running_review_does_not_block_new_one(self):
        old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.reviews["rev_old"] = {"review_id": "rev_old", "status": "running", "created_at": old,
                                   "request": {"ticker": "MSFT"}}
        from risk_gate import RiskConfig

        class Done:
            def result(self, timeout=None):
                return None

        with patch("risk_gate.load_risk_config", return_value=RiskConfig(symbol_whitelist=("AAPL",))), \
                patch("execution._live_price", return_value=100.0), \
                patch("trade_analyst._executor.submit", return_value=Done()):
            result = trade_analyst.start_trade_review("AAPL", "buy", 0.01)
        self.assertNotIn("error", result)
        self.assertNotEqual(result["review_id"], "rev_old")
        self.assertEqual(self.reviews["rev_old"]["status"], "analysis_error")

    def test_recent_running_review_still_blocks(self):
        now = datetime.now(timezone.utc).isoformat()
        self.reviews["rev_new"] = {"review_id": "rev_new", "status": "running", "created_at": now,
                                   "request": {"ticker": "MSFT"}}
        from risk_gate import RiskConfig
        with patch("risk_gate.load_risk_config", return_value=RiskConfig(symbol_whitelist=("AAPL",))), \
                patch("execution._live_price", return_value=100.0):
            result = trade_analyst.start_trade_review("AAPL", "buy", 0.01)
        self.assertEqual(result.get("review_id"), "rev_new")
        self.assertIn("already running", result["error"])


if __name__ == "__main__":
    unittest.main()
