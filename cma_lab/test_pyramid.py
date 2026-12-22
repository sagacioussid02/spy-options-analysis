"""Pyramiding: $50 per rung of profit, committee can veto, everything fails closed."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import execution
import pyramid
from journal import TradeJournal


class FakeStore:
    def __init__(self):
        self.data = {}

    def load(self, name, default=None):
        return self.data.get(name, default)

    def save(self, name, obj):
        self.data[name] = obj


def live_parent(journal, symbol="AAPL", fill=100.0, qty=0.5, **extra):
    e = journal.propose(
        thesis="Momentum continuation.", conviction=0.6, regime="uptrend", strategy="pullback_buy",
        side="buy", symbol=symbol, quantity=qty, entry_style="market",
        kill_criteria="Close below 21-day EMA.",
        exit_plan={"target": 130, "stop": 90, "time_stop": "2027-01-15"}, mode="live")
    journal.mark_executed(e.id, fill_price=fill, filled_qty=qty)
    if extra:
        journal._update(e.id, **extra)
    return journal.get(e.id)


class RungMathTests(unittest.TestCase):
    def test_more_than_the_step_is_required(self):
        self.assertEqual(pyramid.level_reached(100, 102.0, 2.0), 0)   # exactly +2% is not "more than"
        self.assertEqual(pyramid.level_reached(100, 102.01, 2.0), 1)
        self.assertEqual(pyramid.level_reached(100, 104.0, 2.0), 1)
        self.assertEqual(pyramid.level_reached(100, 104.01, 2.0), 2)
        self.assertEqual(pyramid.level_reached(100, 106.5, 2.0), 3)

    def test_losses_and_bad_prices_are_level_zero(self):
        self.assertEqual(pyramid.level_reached(100, 95, 2.0), 0)
        self.assertEqual(pyramid.level_reached(0, 105, 2.0), 0)
        self.assertEqual(pyramid.level_reached(100, 0, 2.0), 0)

    def test_leveraged_etfs_use_the_wider_step(self):
        self.assertEqual(pyramid.step_pct("AAPL"), 2.0)
        for sym in ("TQQQ", "soxl", "SPXL"):
            self.assertEqual(pyramid.step_pct(sym), 6.0)
        self.assertEqual(pyramid.level_reached(100, 105, pyramid.step_pct("TQQQ")), 0)
        self.assertEqual(pyramid.level_reached(100, 107, pyramid.step_pct("TQQQ")), 1)


class RunTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = TradeJournal(Path(tmp.name) / "journal.json")
        self.store = FakeStore()
        for p in (patch.object(pyramid, "J", self.journal), patch.object(execution, "J", self.journal),
                  patch.object(pyramid, "store", lambda: self.store),
                  patch.object(pyramid, "LIVE_EXECUTION", True),
                  patch.object(pyramid.events, "log_event")):
            p.start()
            self.addCleanup(p.stop)
        self.placed = []

        def fake_execute(entry, *, allow_resize=True, notional_cap=None):
            self.placed.append((entry, notional_cap))
            self.journal.mark_executed(entry["id"], fill_price=entry["snapshot_price"],
                                       filled_qty=entry["quantity"])
            return f"FILLED {entry['quantity']:g} {entry['symbol']}"

        p = patch.object(pyramid, "execute_autonomous", fake_execute)
        p.start()
        self.addCleanup(p.stop)

    def run_pyramid(self, quote, review=None, bp=51.0, **kw):
        review = review or {"decision": "approve", "reason": "thesis intact", "debate_id": "add_1"}
        self.review = MagicMock(return_value=review)
        return pyramid.run(quote_fn=lambda s: quote, review_fn=self.review,
                           buying_power_fn=lambda: bp, **kw)


class ApproveTests(RunTestCase):
    def test_approved_add_is_sized_in_dollars_linked_and_placed(self):
        parent = live_parent(self.journal, fill=100.0)
        actions = self.run_pyramid(quote=103.0, bp=100.0)
        self.assertEqual(actions, [{"symbol": "AAPL", "level": 1, "result": "added"}])
        entry, cap = self.placed[0]
        self.assertAlmostEqual(entry["quantity"], 0.485436, places=5)   # $50 / $103, fractional
        self.assertEqual(entry["entry_style"], "market")
        self.assertEqual(entry["parent_id"], parent["id"])
        self.assertEqual(entry["add_level"], 1)
        self.assertAlmostEqual(cap, 50.01)
        self.assertEqual(self.review.call_args.args[1], 1)

    def test_decision_is_recorded_and_not_asked_twice(self):
        live_parent(self.journal, fill=100.0)
        self.run_pyramid(quote=103.0)
        self.assertEqual(len(self.store.data["pyramid"]["decisions"]), 1)
        self.placed.clear()
        self.assertEqual(self.run_pyramid(quote=103.5), [])        # rung 1 already used
        self.assertEqual(self.placed, [])

    def test_one_rung_per_run_even_after_a_gap_through_several(self):
        live_parent(self.journal, fill=100.0)
        self.run_pyramid(quote=107.0)                              # rungs 1, 2 and 3 reached
        self.assertEqual(len(self.placed), 1)
        self.assertEqual(self.placed[0][0]["add_level"], 1)
        self.placed.clear()
        self.run_pyramid(quote=107.0)                              # next run climbs rung 2
        self.assertEqual(self.placed[0][0]["add_level"], 2)

    def test_budget_never_exceeds_buying_power(self):
        live_parent(self.journal, fill=100.0)
        self.run_pyramid(quote=103.0, bp=20.0)
        self.assertAlmostEqual(self.placed[0][1], 20.0 * pyramid.BP_HEADROOM + 0.01)

    def test_too_little_buying_power_skips_without_asking_the_committee(self):
        live_parent(self.journal, fill=100.0)
        actions = self.run_pyramid(quote=103.0, bp=3.0)
        self.assertEqual(actions[0]["result"], "no_buying_power")
        self.review.assert_not_called()
        self.assertEqual(self.placed, [])

    def test_not_placed_leaves_no_dangling_proposal(self):
        live_parent(self.journal, fill=100.0)
        with patch.object(pyramid, "execute_autonomous", return_value="BLOCKED by risk gate"):
            actions = self.run_pyramid(quote=103.0)
        self.assertEqual(actions[0]["result"], "approved_not_placed")
        self.assertEqual([e for e in self.journal.pending_proposals()], [])


class VetoAndFailureTests(RunTestCase):
    def test_veto_places_nothing_and_is_final_for_the_rung(self):
        live_parent(self.journal, fill=100.0)
        actions = self.run_pyramid(quote=103.0, review={"decision": "veto", "reason": "exhausted"})
        self.assertEqual(actions[0]["result"], "veto")
        self.assertEqual(self.placed, [])
        rec = next(iter(self.store.data["pyramid"]["decisions"].values()))
        self.assertEqual((rec["decision"], rec["reason"]), ("veto", "exhausted"))
        self.review.reset_mock()
        self.assertEqual(self.run_pyramid(quote=103.5), [])        # not asked again at rung 1
        self.review.assert_not_called()

    def test_committee_is_asked_again_at_the_next_rung_after_a_veto(self):
        live_parent(self.journal, fill=100.0)
        self.run_pyramid(quote=103.0, review={"decision": "veto", "reason": "no"})
        self.run_pyramid(quote=105.0)                              # rung 2 now
        self.assertEqual(self.placed[0][0]["add_level"], 2)

    def test_review_failure_means_no_add_and_asks_again_next_run(self):
        live_parent(self.journal, fill=100.0)
        actions = self.run_pyramid(quote=103.0, review={"decision": "error", "reason": "timeout"})
        self.assertEqual(actions[0]["result"], "no_decision")
        self.assertEqual(self.placed, [])
        self.assertEqual(self.store.data.get("pyramid", {"decisions": {}})["decisions"], {})

    def test_unexpected_review_verdict_is_not_an_approval(self):
        live_parent(self.journal, fill=100.0)
        self.run_pyramid(quote=103.0, review={"decision": "maybe"})
        self.assertEqual(self.placed, [])

    def test_below_the_first_rung_nothing_happens(self):
        live_parent(self.journal, fill=100.0)
        self.assertEqual(self.run_pyramid(quote=101.9), [])
        self.review.assert_not_called()

    def test_no_quote_and_implausible_quote_are_skipped(self):
        live_parent(self.journal, fill=100.0)
        self.assertEqual(self.run_pyramid(quote=None), [])
        self.assertEqual(self.run_pyramid(quote=250.0), [])
        self.review.assert_not_called()

    def test_not_armed_places_nothing(self):
        live_parent(self.journal, fill=100.0)
        with patch.object(pyramid, "LIVE_EXECUTION", False):
            self.assertEqual(self.run_pyramid(quote=103.0), [])
        self.review.assert_not_called()

    def test_dry_run_asks_and_places_nothing(self):
        live_parent(self.journal, fill=100.0)
        actions = self.run_pyramid(quote=103.0, dry_run=True)
        self.assertEqual(actions[0]["result"], "dry_run")
        self.review.assert_not_called()
        self.assertEqual(self.placed, [])

    def test_leveraged_etf_needs_the_wider_move(self):
        live_parent(self.journal, symbol="TQQQ", fill=100.0)
        self.assertEqual(self.run_pyramid(quote=105.0), [])
        self.assertEqual(self.run_pyramid(quote=107.0)[0]["result"], "added")


class EligibilityTests(RunTestCase):
    def test_sim_flagged_and_add_entries_are_never_parents(self):
        live_parent(self.journal, symbol="AAPL", excluded=True)
        sim = self.journal.propose(
            thesis="t", conviction=0.5, regime="r", strategy="s", side="buy", symbol="JPM",
            quantity=1, entry_style="market", kill_criteria="k",
            exit_plan={"target": 2, "stop": 1, "time_stop": "2027-01-01"}, mode="sim")
        self.journal.open_sim(sim.id, fill_price=100.0, filled_qty=1)
        live_parent(self.journal, symbol="MSFT", add_level=1, parent_id="x")
        self.assertEqual(pyramid.eligible_parents(), [])


class StopTests(RunTestCase):
    def test_group_stop_rises_to_blended_cost_and_never_falls(self):
        parent = live_parent(self.journal, fill=100.0, qty=0.5)       # $50
        add = live_parent(self.journal, fill=104.0, qty=0.5, parent_id=parent["id"], add_level=1)
        # eligible_parents excludes the add (it has add_level), so only the parent is a group head
        changed = pyramid.raise_stops(lambda s: 106.0)
        self.assertEqual(sorted(changed), sorted([parent["id"], add["id"]]))
        self.assertEqual(self.journal.get(parent["id"])["exit_plan"]["stop"], 102.0)
        self.assertEqual(pyramid.raise_stops(lambda s: 106.0), [])    # idempotent

    def test_stop_is_not_raised_when_price_is_below_blended_cost(self):
        parent = live_parent(self.journal, fill=100.0, qty=0.5)
        live_parent(self.journal, fill=104.0, qty=0.5, parent_id=parent["id"], add_level=1)
        self.assertEqual(pyramid.raise_stops(lambda s: 101.0), [])
        self.assertEqual(self.journal.get(parent["id"])["exit_plan"]["stop"], 90)


class GradingTests(RunTestCase):
    def decide(self, decision, price, days_ago):
        parent = live_parent(self.journal, fill=100.0)
        pyramid.record_decision(parent, 1, decision, reason="r", price=price, notional=50)
        rec = self.store.data["pyramid"]["decisions"][f"{parent['id']}:1"]
        rec["decided_at"] = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        return rec

    def test_veto_that_avoided_a_loss_and_one_that_missed_a_gain(self):
        saved = self.decide("veto", 100.0, 6)
        self.assertEqual(pyramid.grade_decisions(lambda s: 95.0), 1)
        self.assertEqual(saved["graded"]["verdict"], "veto_saved_money")
        pyramid.record_decision(live_parent(self.journal, symbol="JPM"), 1, "veto",
                                reason="r", price=100.0, notional=50)
        rec = [r for r in self.store.data["pyramid"]["decisions"].values() if r["symbol"] == "JPM"][0]
        rec["decided_at"] = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
        pyramid.grade_decisions(lambda s: 110.0)
        self.assertEqual(rec["graded"]["verdict"], "veto_missed_gain")

    def test_recent_decisions_are_not_graded_yet(self):
        rec = self.decide("approve", 100.0, 1)
        self.assertEqual(pyramid.grade_decisions(lambda s: 120.0), 0)
        self.assertNotIn("graded", rec)


if __name__ == "__main__":
    unittest.main()
