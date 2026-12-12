import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import committee
import reflect
from predictions import PredictionStore


class CommitteeScoringTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = PredictionStore(Path(self.temp_dir.name) / "predictions.json")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_pm_proposal_is_host_logged_and_deduplicated(self):
        debate = {
            "id": "deb_one",
            "ticker": "AAPL",
            "pm_decision": {"decision": "propose", "reason": "Momentum supports entry."},
            "engine_snapshot": {"final_score": 81},
            "bull_case": {"confidence": 0.7},
        }
        journal = {
            "id": "je_one",
            "symbol": "AAPL",
            "side": "buy",
            "limit_price": 200,
            "horizon_sessions": 5,
            "conviction": 0.72,
            "exit_plan": {"time_stop": (date.today() - timedelta(days=1)).isoformat()},
        }

        first = self.store.log_committee_verdict(
            debate=debate,
            journal_entry=journal,
        )
        second = self.store.log_committee_verdict(
            debate=debate,
            journal_entry=journal,
        )

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.store._load()), 1)
        self.assertEqual(first["persona"], "pm")
        self.assertEqual(first["verdict"], "propose")
        self.assertEqual(first["entry_reference_price"], 200)
        self.assertEqual(first["engine_score"], 81)

    def test_pass_is_scorable_even_without_a_shadow(self):
        debate = {
            "id": "deb_pass",
            "ticker": "JPM",
            "pm_decision": {"decision": "pass", "reason": "Risk/reward is not enough."},
            "engine_snapshot": {
                "entry_strategy": {"current_entry": 300},
                "final_score": 60,
            },
            "bull_case": {
                "confidence": 0.62,
                "suggested_trade": {
                    "side": "buy",
                    "exit_plan": {"time_stop": (date.today() - timedelta(days=1)).isoformat()},
                },
            },
        }
        prediction = self.store.log_committee_verdict(debate=debate)
        self.assertIsNotNone(prediction)
        self.assertEqual(prediction["verdict"], "pass")
        self.assertEqual(prediction["entry_reference_price"], 300)

    def test_propose_and_pass_score_as_hit_partial_or_miss(self):
        mature = (date.today() - timedelta(days=1)).isoformat()
        proposal = self.store.log_committee_verdict(
            debate={
                "id": "deb_propose",
                "ticker": "AAPL",
                "pm_decision": {"decision": "propose"},
                "engine_snapshot": {},
            },
            journal_entry={
                "symbol": "AAPL",
                "limit_price": 100,
                "side": "buy",
                "conviction": 0.7,
                "horizon_sessions": 3,
                "exit_plan": {"time_stop": mature},
            },
        )
        passed = self.store.log_committee_verdict(
            debate={
                "id": "deb_no_trade",
                "ticker": "JPM",
                "pm_decision": {"decision": "pass"},
                "engine_snapshot": {},
            },
            shadow_entry={
                "symbol": "JPM",
                "entry_price": 200,
                "side": "buy",
                "conviction": 0.6,
                "horizon_sessions": 3,
                "exit_plan": {"time_stop": mature},
            },
        )

        resolved = self.store.resolve_committee_verdicts(
            lambda symbol: {"AAPL": 102, "JPM": 204}[symbol]
        )
        by_id = {entry["id"]: entry for entry in resolved}
        self.assertEqual(by_id[proposal["id"]]["grade"], "hit")
        self.assertEqual(by_id[passed["id"]]["grade"], "miss")

    def test_weight_only_changes_after_twenty_resolved_predictions(self):
        entries = [
            {
                "id": f"p_{index}",
                "persona": "bull",
                "resolved": True,
                "outcome": index < 2,
            }
            for index in range(20)
        ]
        with patch.object(self.store, "_load", return_value=entries):
            scorecard = self.store.verdict_scorecard()

        self.assertEqual(scorecard["bull"]["n"], 20)
        self.assertEqual(scorecard["bull"]["hit_rate"], 0.1)
        self.assertEqual(scorecard["bull"]["weight"], 0.6)

    def test_debate_persistence_forces_a_pm_verdict_record(self):
        predictions = PredictionStore(Path(self.temp_dir.name) / "nested.json")
        debate = {
            "id": "deb_forced",
            "ticker": "AAPL",
            "pm_decision": {"decision": "pass", "reason": "No setup."},
            "engine_snapshot": {"entry_strategy": {"current_entry": 100}},
        }
        with patch.object(committee, "J") as journal, \
                patch.object(committee, "ShadowStore") as shadow_store, \
                patch("predictions.PredictionStore", return_value=predictions), \
                patch.object(committee, "store") as store:
            journal._load.return_value = []
            shadow_store.return_value._load.return_value = []
            store.return_value.load.return_value = {}
            committee.save_debate(debate)

        self.assertEqual(len(predictions._load()), 1)
        self.assertEqual(predictions._load()[0]["verdict"], "pass")
        store.return_value.save.assert_called()

    def test_reflection_renders_per_persona_tally(self):
        scorecard = {
            "bull": {"n": 21, "hit": 10, "partial": 5, "miss": 6, "score": 0.6, "weight": 1.1},
            "pm": {"n": 2, "hit": 1, "partial": 0, "miss": 1, "score": 0.5, "weight": 1.0},
        }
        summary = {
            "closed_trades": 0, "closed_live": 0, "closed_sim": 0, "total_pnl": 0,
            "by_strategy": {}, "by_conviction": {}, "fill_rate_7d": {},
        }
        with patch.object(reflect.J, "summarize", return_value=summary), \
                patch.object(reflect.J, "_load", return_value=[]), \
                patch("integrity.audit", return_value=[]), \
                patch("shadow.ShadowStore.summarize", return_value={"resolved": 0}), \
                patch("predictions.PredictionStore") as prediction_store, \
                patch.object(reflect.lessons_store, "read_lessons", return_value="# Desk lessons"), \
                patch.object(reflect.lessons_store, "set_lessons"):
            prediction_store.return_value.verdict_scorecard.return_value = scorecard
            text = reflect.refresh_evidence_lessons()

        self.assertIn("bull: n=21", text)
        self.assertIn("pm: n=2", text)
        self.assertIn("weight=1.10", text)


if __name__ == "__main__":
    unittest.main()
