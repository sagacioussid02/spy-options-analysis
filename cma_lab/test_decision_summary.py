"""The engine's plain-text decision summary is actually written to disk."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "spy_decision_engine"
sys.path.insert(0, str(ENGINE))

from engines.final_decision import FinalDecisionEngine  # noqa: E402


class DecisionSummaryTest(unittest.TestCase):
    def test_summary_file_is_written(self):
        output = {
            "ticker": "AAPL",
            "decision": "HOLD",
            "final_score": 48.8,
            "confidence": "LOW",
            "timestamp": "2026-12-15T15:00:00Z",
            "component_scores": {"momentum": 0.42, "alignment": 0.5,
                                 "sentiment_overall": 0.55, "volatility_penalty": 0.05,
                                 "event_driven": 0.0},
            "market_conditions": {"spy_price": 332.67, "trend": "BEARISH", "rsi": 24.9, "vix": 24.6},
            "confidence_score": {"drivers": ["momentum weak"]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "final_decision_summary.txt")
            FinalDecisionEngine.__new__(FinalDecisionEngine)._write_summary(output, path)
            text = Path(path).read_text()
        self.assertIn("AAPL TRADING DECISION", text)
        self.assertIn("AAPL Price: $332.67", text)
        self.assertIn("Momentum: 0.42 (0-1) - Neutral", text)
        self.assertIn("Generated: 2026-12-15T15:00:00Z", text)
        self.assertNotIn("option", text.lower())
        self.assertNotIn("2026-01", text)
        self.assertNotIn("trade_cmd", text)


if __name__ == "__main__":
    unittest.main()
