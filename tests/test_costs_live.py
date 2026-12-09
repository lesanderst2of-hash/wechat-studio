"""Real-cost ledger machinery: cap reservations, actual settlement, and the
strict isolation that keeps an unknown real bill from ever settling as a
mock-style zero. Paid calls stay disabled; these tests exercise Store only."""

import tempfile
import unittest
from pathlib import Path

from wechat_studio.safety import WorkflowError
from wechat_studio.store import Store

DAY = "2026-10-26"


def cfg(per_article=.1, daily=.3, max_attempts=3):
    return {"budget": {"per_article_usd": per_article, "daily_usd": daily,
                       "max_attempts": max_attempts}}


class RealCostLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "costs.sqlite3")
        self.addCleanup(self.store.close)

    def row(self, reservation):
        return next(r for r in self.store.costs()["calls"] if r["id"] == reservation)

    def test_real_reserve_counts_toward_article_cap_at_cap_amount(self):
        self.store.reserve("a", DAY, "writer", .06, cfg(), simulation=False)
        with self.assertRaisesRegex(WorkflowError, "article_budget_exhausted"):
            self.store.reserve("a", DAY, "reviewer", .05, cfg(), simulation=False)
        # A different article on the same day still fits under the daily cap,
        # proving the first reservation counted once, at its cap (.06).
        self.store.reserve("b", DAY, "writer", .05, cfg(), simulation=False)

    def test_real_reserve_counts_toward_daily_cap_at_cap_amount(self):
        wide = cfg(per_article=.5, daily=.3)
        self.store.reserve("a", DAY, "writer", .2, wide, simulation=False)
        with self.assertRaisesRegex(WorkflowError, "daily_budget_exhausted"):
            self.store.reserve("b", DAY, "writer", .11, wide, simulation=False)

    def test_settle_real_records_actual_and_breakdown(self):
        mock = self.store.reserve("a", DAY, "compose_mock", .01, cfg())
        self.store.settle_mock(mock)
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        self.store.settle_real(real, .032)
        row = self.row(real)
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["actual_micros"], 32000)
        self.assertEqual(row["simulation"], 0)
        costs = self.store.costs()
        self.assertFalse(costs["simulation"])
        self.assertAlmostEqual(costs["real"]["settled_usd"], .032)
        self.assertAlmostEqual(costs["actual_paid_usd"], .032)
        self.assertAlmostEqual(costs["real"]["outstanding_reserved_usd"], 0)
        self.assertEqual(costs["real"]["unknown_count"], 0)
        # Mock side untouched: its reserved total is still reported separately.
        self.assertAlmostEqual(costs["simulated_reserved_usd"], .01)

    def test_settled_real_row_counts_at_actual_not_cap(self):
        real = self.store.reserve("a", DAY, "writer", .09, cfg(), simulation=False)
        self.store.settle_real(real, .01)
        # .01 actual + .09 new cap == per-article .1 exactly: allowed.
        self.store.reserve("a", DAY, "reviewer", .09, cfg(), simulation=False)

    def test_settle_real_none_is_unknown_never_zero(self):
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        with self.assertRaisesRegex(WorkflowError, "actual_cost_unknown"):
            self.store.settle_real(real, None)
        row = self.row(real)
        self.assertEqual(row["state"], "reserved")
        self.assertIsNone(row["actual_micros"])
        costs = self.store.costs()
        self.assertAlmostEqual(costs["real"]["settled_usd"], 0)
        self.assertAlmostEqual(costs["real"]["outstanding_reserved_usd"], .05)

    def test_settle_real_known_zero_completes(self):
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        self.store.settle_real(real, 0)
        row = self.row(real)
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["actual_micros"], 0)
        costs = self.store.costs()
        self.assertEqual(costs["real"]["unknown_count"], 0)
        self.assertAlmostEqual(costs["real"]["outstanding_reserved_usd"], 0)

    def test_settle_real_rejects_simulation_row(self):
        mock = self.store.reserve("a", DAY, "compose_mock", .01, cfg())
        with self.assertRaisesRegex(WorkflowError, "cost_settlement_not_allowed"):
            self.store.settle_real(mock, .01)
        self.assertEqual(self.row(mock)["state"], "reserved")

    def test_settle_real_rejects_completed_and_missing_rows(self):
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        self.store.settle_real(real, .02)
        with self.assertRaisesRegex(WorkflowError, "cost_settlement_not_allowed"):
            self.store.settle_real(real, .02)
        with self.assertRaisesRegex(WorkflowError, "cost_settlement_not_allowed"):
            self.store.settle_real(9999, .02)

    def test_settle_real_rejects_invalid_amount(self):
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        with self.assertRaisesRegex(WorkflowError, "invalid_cost"):
            self.store.settle_real(real, -.01)
        self.assertEqual(self.row(real)["state"], "reserved")

    def test_settle_mock_never_touches_real_row(self):
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        self.store.settle_mock(real)
        row = self.row(real)
        self.assertEqual(row["state"], "reserved")
        self.assertIsNone(row["actual_micros"])

    def test_mark_cost_unknown_blocks_budget_at_full_cap(self):
        real = self.store.reserve("a", DAY, "writer", .06, cfg(), simulation=False)
        self.store.mark_cost_unknown(real)
        row = self.row(real)
        self.assertEqual(row["state"], "unknown")
        self.assertIsNone(row["actual_micros"])
        with self.assertRaisesRegex(WorkflowError, "article_budget_exhausted"):
            self.store.reserve("a", DAY, "reviewer", .05, cfg(), simulation=False)
        costs = self.store.costs()
        self.assertFalse(costs["simulation"])
        self.assertEqual(costs["real"]["unknown_count"], 1)
        self.assertAlmostEqual(costs["real"]["outstanding_reserved_usd"], .06)
        self.assertAlmostEqual(costs["real"]["settled_usd"], 0)
        self.assertAlmostEqual(costs["actual_paid_usd"], 0)

    def test_mark_cost_unknown_rejects_simulation_and_settled_rows(self):
        mock = self.store.reserve("a", DAY, "compose_mock", .01, cfg())
        with self.assertRaisesRegex(WorkflowError, "cost_settlement_not_allowed"):
            self.store.mark_cost_unknown(mock)
        real = self.store.reserve("a", DAY, "writer", .05, cfg(), simulation=False)
        self.store.settle_real(real, .02)
        with self.assertRaisesRegex(WorkflowError, "cost_settlement_not_allowed"):
            self.store.mark_cost_unknown(real)

    def test_mock_only_costs_shape_unchanged(self):
        one = self.store.reserve("a", DAY, "compose_mock", .01, cfg())
        two = self.store.reserve("a", DAY, "review_rules", .005, cfg())
        self.store.settle_mock(one)
        costs = self.store.costs()
        self.assertEqual(set(costs), {"simulation", "actual_paid_usd",
                                      "simulated_reserved_usd", "real", "calls"})
        self.assertTrue(costs["simulation"])
        self.assertEqual(costs["actual_paid_usd"], 0)
        self.assertAlmostEqual(costs["simulated_reserved_usd"], .015)
        self.assertEqual(costs["real"], {"settled_usd": 0.0,
                                         "outstanding_reserved_usd": 0.0,
                                         "unknown_count": 0})
        self.assertEqual([r["state"] for r in costs["calls"]], ["complete", "reserved"])
        self.assertTrue(all(r["simulation"] == 1 for r in costs["calls"]))
        self.assertEqual(two, costs["calls"][1]["id"])

    def test_empty_costs(self):
        costs = self.store.costs()
        self.assertTrue(costs["simulation"])
        self.assertEqual(costs["actual_paid_usd"], 0)
        self.assertEqual(costs["calls"], [])
        self.assertEqual(costs["real"]["unknown_count"], 0)


if __name__ == "__main__":
    unittest.main()
