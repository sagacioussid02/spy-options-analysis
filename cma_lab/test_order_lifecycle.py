import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import execution
import reflect
import sweep
from journal import TradeJournal


def proposal(journal: TradeJournal, **overrides):
    values = {
        "thesis": "Momentum continuation.",
        "conviction": 0.8,
        "regime": "uptrend",
        "strategy": "trend_follow",
        "side": "buy",
        "symbol": "AAPL",
        "quantity": 1,
        "entry_style": "limit",
        "limit_price": 200,
        "kill_criteria": "Close below VWAP.",
        "exit_plan": {"target": 210, "stop": 190, "time_stop": "2027-01-01"},
        "mode": "live",
    }
    values.update(overrides)
    return journal.propose(**values)


class OrderLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.journal = TradeJournal(Path(self.temp_dir.name) / "journal.json")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_every_proposal_has_expiry_tif_and_tactic(self):
        entry = proposal(self.journal)
        stored = self.journal.get(entry.id)
        self.assertEqual(stored["time_in_force"], "gfd")
        self.assertEqual(stored["order_tactic"], "marketable")
        self.assertIsNotNone(stored["expires_at"])
        datetime.fromisoformat(stored["expires_at"])

    def test_low_conviction_limit_is_explicitly_a_dip_buy(self):
        entry = proposal(self.journal, conviction=0.4)
        self.assertEqual(self.journal.get(entry.id)["order_tactic"], "dip_buy")

    def test_marketable_limit_requotes_at_through_the_ask(self):
        entry = proposal(self.journal, limit_price=198.0).to_dict()
        with patch.object(execution, "J", self.journal), \
                patch.object(execution, "_live_quote", return_value={
                    "ask": 200.25, "bid": 200.10, "last": 200.20,
                }):
            execution._prepare_order_price(entry)
        self.assertEqual(entry["limit_price"], 200.26)
        self.assertEqual(self.journal.get(entry["id"])["limit_price"], 200.26)

    def test_marketable_requote_turns_below_market_miss_into_sim_fill(self):
        entry = proposal(self.journal, limit_price=198.0).to_dict()
        with patch.object(execution, "J", self.journal), \
                patch.object(execution, "_live_quote", return_value={"ask": 200.25}), \
                patch.object(execution, "_live_price", return_value=200.20):
            execution._prepare_order_price(entry)
            fill = execution._sim_fill_price(entry, 200.20)

        self.assertIsNone(execution.integrity.sim_limit_fill(198.0, 200.20))
        self.assertEqual(fill, 200.20)

    def test_expired_unfilled_live_order_is_cancelled_and_journaled(self):
        entry = proposal(
            self.journal,
            expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        )
        self.journal._update(
            entry.id,
            status="submitted",
            broker_order_id="order-1",
            broker_order_state="queued",
        )
        with patch.object(sweep, "J", self.journal), \
                patch.object(sweep, "ACCOUNT", "account-1"), \
                patch.object(sweep, "_fetch_order", return_value={
                    "id": "order-1", "state": "queued", "cumulative_quantity": "0",
                }), \
                patch.object(sweep, "mcp_call_tool", return_value='{"cancelled": true}') as call:
            changed = sweep.expire_unfilled_orders()

        self.assertEqual(len(changed), 1)
        stored = self.journal.get(entry.id)
        self.assertEqual(stored["status"], "unfilled")
        self.assertEqual(stored["broker_order_state"], "cancelled")
        self.assertIn("expired", stored["human_notes"].lower())
        self.assertEqual(call.call_args.args[0], "cancel_equity_order")

    def test_unlocated_live_order_is_not_falsely_marked_unfilled(self):
        entry = proposal(
            self.journal,
            expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        )
        self.journal._update(
            entry.id,
            status="reconciliation_required",
            broker_order_ref_id="ref-1",
        )
        with patch.object(sweep, "J", self.journal), \
                patch.object(sweep, "ACCOUNT", "account-1"), \
                patch.object(sweep, "mcp_call_tool", return_value='{"data":{"orders":[]}}'):
            changed = sweep.expire_unfilled_orders()

        self.assertEqual(changed, [])
        self.assertEqual(
            self.journal.get(entry.id)["status"],
            "reconciliation_required",
        )

    def test_partial_fill_at_expiry_is_preserved_as_position(self):
        entry = proposal(
            self.journal,
            expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        )
        self.journal._update(
            entry.id,
            status="partially_filled",
            broker_order_id="order-1",
            broker_order_state="partially_filled",
        )
        order = {
            "id": "order-1",
            "state": "partially_filled",
            "cumulative_quantity": "0.5",
            "average_price": "199.50",
        }
        with patch.object(sweep, "J", self.journal), \
                patch.object(sweep, "ACCOUNT", "account-1"), \
                patch.object(sweep, "_fetch_order", return_value=order), \
                patch.object(sweep, "mcp_call_tool", return_value='{"cancelled": true}'):
            sweep.expire_unfilled_orders()

        stored = self.journal.get(entry.id)
        self.assertEqual(stored["status"], "executed")
        self.assertEqual(stored["filled_qty"], 0.5)
        self.assertEqual(stored["fill_price"], 199.5)

    def test_fill_rate_counts_all_proposals_and_pending_orders(self):
        filled = proposal(self.journal, symbol="AAPL")
        pending = proposal(self.journal, symbol="JPM")
        missed = proposal(self.journal, symbol="XOM")
        self.journal.mark_executed(filled.id, fill_price=200, filled_qty=1)
        self.journal._update(pending.id, status="submitted")
        self.journal._update(missed.id, status="unfilled")

        rate = self.journal.fill_rate()

        self.assertEqual(rate["proposals"], 3)
        self.assertEqual(rate["filled"], 1)
        self.assertEqual(rate["pending"], 1)
        self.assertEqual(rate["fill_rate"], 0.3333)
        self.assertEqual(rate["terminal_fill_rate"], 0.5)

    def test_reflection_digest_surfaces_weekly_fill_rate(self):
        summary = {
            "closed_trades": 0,
            "closed_live": 0,
            "closed_sim": 0,
            "total_pnl": 0,
            "by_strategy": {},
            "by_conviction": {},
            "fill_rate_7d": {
                "proposals": 4,
                "filled": 2,
                "pending": 1,
                "fill_rate": 0.5,
            },
        }
        with patch.object(reflect, "J") as journal, \
                patch("shadow.ShadowStore.summarize", return_value={"resolved": 0}), \
                patch("integrity.audit", return_value=[]), \
                patch.object(reflect.lessons_store, "read_lessons", return_value="# Desk lessons"), \
                patch.object(reflect.lessons_store, "set_lessons"):
            journal._load.return_value = []
            journal.summarize.return_value = summary
            text = reflect.refresh_evidence_lessons()

        self.assertIn("proposals=4", text)
        self.assertIn("filled=2", text)
        self.assertIn("fill_rate=50%", text)


if __name__ == "__main__":
    unittest.main()
