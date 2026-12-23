"""A close that already happened at the broker must be adopted, not resent."""
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("SPY_SIM_ONLY", "1")
import sweep  # noqa: E402

ENTRY = {"id": "je_x", "symbol": "TQQQ", "filled_qty": 0.03, "quantity": 0.03,
         "created_at": "2026-12-15T15:00:00+00:00", "status": "executed", "mode": "live"}


def order(state="filled", side="sell", qty="0.030000", created="2026-12-21T14:52:14Z", oid="o1", px="53.625"):
    return {"id": oid, "ref_id": "broker-own", "symbol": "TQQQ", "side": side, "state": state,
            "quantity": qty, "cumulative_quantity": qty, "average_price": px, "created_at": created}


def listing(*orders):
    return json.dumps({"data": {"orders": list(orders)}})


class FakeJ:
    def __init__(self):
        self.updates = []

    def _update(self, entry_id, **kw):
        self.updates.append(kw)


class ExistingCloseOrderTests(unittest.TestCase):
    def setUp(self):
        self.J = FakeJ()
        for p in (mock.patch.object(sweep, "J", self.J), mock.patch.object(sweep, "ACCOUNT", "ACC"),
                  mock.patch.object(sweep, "_quote", return_value=50.0)):
            p.start()
            self.addCleanup(p.stop)

    def find(self, payload, entry=None):
        with mock.patch.object(sweep, "mcp_call_tool", return_value=payload):
            return sweep._existing_close_order(entry or dict(ENTRY))

    def test_finds_a_filled_sell_with_matching_quantity(self):
        self.assertEqual(self.find(listing(order()))["id"], "o1")

    def test_ignores_buys_wrong_quantity_and_older_orders(self):
        self.assertIsNone(self.find(listing(order(side="buy"))))
        self.assertIsNone(self.find(listing(order(qty="0.5"))))
        self.assertIsNone(self.find(listing(order(created="2026-12-01T00:00:00Z"))))

    def test_rejected_sells_do_not_count(self):
        self.assertIsNone(self.find(listing(order(state="cancelled"))))

    def test_stored_order_id_is_checked_first(self):
        entry = dict(ENTRY, closing_order_id="o9")
        with mock.patch.object(sweep, "_fetch_order", return_value=order(oid="o9")) as fetch:
            self.assertEqual(sweep._existing_close_order(entry)["id"], "o9")
        fetch.assert_called_once_with("o9")

    def test_filled_existing_close_returns_the_real_fill_without_placing(self):
        placed = []

        def tool(name, args):
            if name == "place_equity_order":
                placed.append(args)
            return listing(order())
        with mock.patch.object(sweep, "mcp_call_tool", side_effect=tool):
            px = sweep._close_live_position(dict(ENTRY))
        self.assertEqual(px, 53.625)
        self.assertEqual(placed, [])
        self.assertEqual(self.J.updates[0]["closing_order_id"], "o1")

    def test_pending_existing_close_marks_closing_and_returns_none(self):
        with mock.patch.object(sweep, "mcp_call_tool", return_value=listing(order(state="queued"))):
            self.assertIsNone(sweep._close_live_position(dict(ENTRY)))
        self.assertIn({"status": "closing"}, self.J.updates)

    def test_duplicate_reference_409_adopts_the_existing_order(self):
        calls = {"n": 0}

        def tool(name, args):
            if name == "get_equity_orders":
                calls["n"] += 1
                return listing() if calls["n"] == 1 else listing(order())   # appears only after the 409
            return '{"detail":"Reference ID must be unique."} API error 409'
        with mock.patch.object(sweep, "mcp_call_tool", side_effect=tool), \
             mock.patch.object(sweep, "evaluate_close", return_value=mock.Mock(allowed=True)), \
             mock.patch.object(sweep, "load_risk_config", return_value={}):
            px = sweep._close_live_position(dict(ENTRY))
        self.assertEqual(px, 53.625)

    def test_no_existing_order_still_places_a_close(self):
        placed = []

        def tool(name, args):
            if name == "place_equity_order":
                placed.append(args)
                return json.dumps({"data": order(state="filled", oid="new", px="51")})
            return listing()
        with mock.patch.object(sweep, "mcp_call_tool", side_effect=tool), \
             mock.patch.object(sweep, "evaluate_close", return_value=mock.Mock(allowed=True)), \
             mock.patch.object(sweep, "load_risk_config", return_value={}):
            sweep._close_live_position(dict(ENTRY))
        self.assertEqual(len(placed), 1)


if __name__ == "__main__":
    unittest.main()
