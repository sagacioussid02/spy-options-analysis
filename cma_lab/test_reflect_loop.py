import unittest
from unittest.mock import patch

import reflect


class ReflectionLoopTests(unittest.TestCase):
    def test_pending_work_counts_ungraded_trades_debates_and_predictions(self):
        closed = [
            {"status": "closed", "thesis_grade": None},
            {"status": "closed", "thesis_grade": "right_win"},
        ]
        class FakePredictions:
            def matured(self):
                return [{"category": "stock"}, {"category": "price"}]

        with patch.object(reflect.J, "_load", return_value=closed), \
                patch.object(reflect, "load_debates", return_value=[{"grade": None}, {"grade": "bear_right"}]), \
                patch.object(reflect, "_debate_resolution", side_effect=[{"kind": "shadow"}, None]), \
                patch("predictions.PredictionStore", return_value=FakePredictions()):
            counts = reflect.pending_learning_work()
        self.assertEqual(counts, {
            "ungraded_trades": 1,
            "ungraded_debates": 1,
            "matured_non_price_predictions": 1,
        })

    def test_no_outcomes_means_skip_learning_session(self):
        with patch("reflect.pending_learning_work", return_value={
            "ungraded_trades": 0,
            "ungraded_debates": 0,
            "matured_non_price_predictions": 0,
        }), patch("reflect.deploy_reflect") as deploy:
            with patch("sys.argv", ["reflect.py", "--if-needed"]):
                reflect.main()
        deploy.assert_not_called()

    def test_batch_trade_grades_use_single_journal_write(self):
        entries = [
            {"id": "je_a", "status": "closed", "thesis_grade": None, "reflection": "exit note"},
            {"id": "je_b", "status": "closed", "thesis_grade": None, "reflection": ""},
        ]
        with patch.object(reflect.J, "_load", return_value=entries), \
                patch.object(reflect.J, "_save") as save:
            result = reflect.h_grade_trades_batch({"grades": [
                {"entry_id": "je_a", "thesis_grade": "right_loss", "rationale": "Thesis held; sizing too large."},
                {"entry_id": "je_b", "thesis_grade": "wrong_win", "rationale": "Outcome was lucky."},
            ]})
        self.assertIn("je_a", result)
        save.assert_called_once()
        self.assertEqual(entries[0]["thesis_grade"], "right_loss")
        self.assertIn("exit note", entries[0]["reflection"])

    def test_evidence_digest_is_sample_qualified_and_idempotent(self):
        summary = {
            "closed_trades": 12, "closed_live": 2, "closed_sim": 10,
            "total_pnl": 8.5,
            "by_strategy": {"pullback_buy": {"n": 4, "n_live": 1, "n_sim": 3,
                                               "wins": 3, "win_rate": .75, "pnl": 9.0}},
            "by_conviction": {},
        }
        with patch.object(reflect.J, "summarize", return_value=summary), \
                patch("shadow.ShadowStore.summarize", return_value={
                    "resolved": 5, "would_have_profited": 2, "hit_rate": .4}), \
                patch.object(reflect.lessons_store, "read_lessons", return_value="(no lessons recorded yet)"), \
                patch.object(reflect.lessons_store, "set_lessons") as save:
            text = reflect.refresh_evidence_lessons()
            saved_text = save.call_args.args[0]
        self.assertIn("n=4", text)
        self.assertIn("not proof of edge", text)
        self.assertIn("hit_rate=40%", text)
        self.assertEqual(saved_text, text)


if __name__ == "__main__":
    unittest.main()
