import unittest

from backtest.strategies import (
    ALL_STRATEGIES,
    DISABLED_STRATEGIES,
    STRATEGIES,
    anchoring_momentum,
    trend_follow,
    turn_of_month,
)


class BacktestStrategyRegistryTests(unittest.TestCase):
    def test_losing_strategies_are_retained_for_research_but_not_active(self):
        self.assertIn("anchoring_momentum", ALL_STRATEGIES)
        self.assertIn("turn_of_month", ALL_STRATEGIES)
        self.assertNotIn("anchoring_momentum", STRATEGIES)
        self.assertNotIn("turn_of_month", STRATEGIES)

    def test_disabled_set_matches_removed_implementations(self):
        self.assertEqual(
            DISABLED_STRATEGIES,
            {"anchoring_momentum", "turn_of_month"},
        )
        self.assertIs(ALL_STRATEGIES["anchoring_momentum"], anchoring_momentum)
        self.assertIs(ALL_STRATEGIES["turn_of_month"], turn_of_month)
        self.assertIs(STRATEGIES["trend_follow"], trend_follow)

    def test_active_registry_is_not_a_copy_of_the_research_registry(self):
        self.assertEqual(
            set(STRATEGIES),
            set(ALL_STRATEGIES) - DISABLED_STRATEGIES,
        )


if __name__ == "__main__":
    unittest.main()
