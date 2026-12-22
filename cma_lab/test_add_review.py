"""committee.py --add-review: the PM's approve/veto is captured, never traded."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import committee
from journal import TradeJournal


class AddReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = TradeJournal(Path(tmp.name) / "journal.json")
        e = self.journal.propose(
            thesis="Momentum continuation.", conviction=0.6, regime="uptrend", strategy="pullback_buy",
            side="buy", symbol="AAPL", quantity=0.5, entry_style="market", kill_criteria="Below 21d EMA.",
            exit_plan={"target": 130, "stop": 90, "time_stop": "2027-01-15"}, mode="live")
        self.journal.mark_executed(e.id, fill_price=100.0, filled_qty=0.5)
        self.parent_id = e.id
        self.pm_calls = []
        for p in (patch.object(committee, "J", self.journal),
                  patch.object(committee, "get_or_create_environment", return_value="env"),
                  patch.object(committee, "get_or_create_vault", return_value="vault"),
                  patch.object(committee, "ensure_robinhood_credential"),
                  patch.object(committee, "_warn_if_vault_token_stale"),
                  patch.object(committee, "deploy_bull", return_value="b"),
                  patch.object(committee, "deploy_bear", return_value="r"),
                  patch.object(committee, "deploy_pm", return_value="p"),
                  patch.object(committee, "h_engine", return_value="{}"),
                  patch.object(committee, "_read_beliefs", return_value="beliefs"),
                  patch.object(committee, "Playbook", return_value=MagicMock(context_view=lambda: "pb"))):
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, pm_action):
        def fake_session(agent_id, env_id, vault_id, *, title, kickoff_text, handlers, capture,
                         require_one_of=None, **kw):
            if title.endswith("-pm"):
                self.pm_calls.append(kickoff_text)
                pm_action(handlers)
                return "s", {}
            return "s", {"submit_case": {"stance": title}}

        with patch.object(committee, "_run_session", fake_session):
            return committee.run_add_review(self.parent_id, 1, 49.98, 103.0)

    def test_approve_is_captured_with_the_pm_reason(self):
        result = self.run_with(lambda h: h["propose_trade"]({"thesis": "Thesis intact, volume confirms."}))
        self.assertEqual(result["decision"], "approve")
        self.assertIn("volume confirms", result["reason"])
        self.assertTrue(result["debate_id"].startswith("add_"))

    def test_veto_is_captured_with_the_reason(self):
        result = self.run_with(lambda h: h["pass_with_reason"]({"reason": "RSI exhausted"}))
        self.assertEqual((result["decision"], result["reason"]), ("veto", "RSI exhausted"))

    def test_no_decision_is_an_error_not_an_approval(self):
        result = self.run_with(lambda h: None)
        self.assertEqual(result["decision"], "error")

    def test_review_never_writes_a_journal_entry_or_trades(self):
        before = len(self.journal._load())
        with patch.object(committee, "execute_autonomous") as live, patch.object(committee, "execute_sim") as sim:
            self.run_with(lambda h: h["propose_trade"]({"thesis": "ok", "symbol": "AAPL", "quantity": 99}))
        live.assert_not_called()
        sim.assert_not_called()
        self.assertEqual(len(self.journal._load()), before)

    def test_pm_is_told_the_rule_and_the_position(self):
        self.run_with(lambda h: h["pass_with_reason"]({"reason": "x"}))
        text = self.pm_calls[0]
        for expected in ("ADD REVIEW", "rung 1", "$100.00", "$103.00", "+3.0%", "Below 21d EMA", "VETO"):
            self.assertIn(expected, text)

    def test_unknown_position_is_an_error(self):
        self.assertEqual(committee.run_add_review("je_missing", 1, 50, 100)["decision"], "error")


if __name__ == "__main__":
    unittest.main()
