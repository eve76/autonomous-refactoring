"""Offline checks for the dynamic-focus signed score and selection rule."""

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from analysis import focus_score as fs  # noqa: E402
from analysis.penalty import compute_dynamic_penalty, dynamic_regression_penalty  # noqa: E402


def candidate(cid, static_after, dynamic, static_before=100.0):
    total = fs.total_after(static_after, dynamic)
    return {
        "candidate_id": cid, "total_after": total,
        "eligible": total < fs.total_before(static_before),
    }


class ScoringTests(unittest.TestCase):
    def test_case_score_signs(self):
        self.assertLess(fs.case_score(0.8), 0)
        self.assertEqual(fs.case_score(1.0), 0.0)
        self.assertGreater(fs.case_score(1.25), 0)
        self.assertAlmostEqual(fs.case_score(0.8), -25.0)
        self.assertAlmostEqual(fs.case_score(1.25), 20.0)

    def test_non_finite_and_nonpositive_ratios_are_rejected(self):
        for bad in (0.0, -1.0, math.inf, math.nan):
            with self.assertRaises(fs.FocusScoreError):
                fs.case_score(bad)

    def test_plan_table_examples(self):
        rows = [(110, -2, 9, True), (90, 0.5, 9.5, True),
                (90, 1, 10, False), (110, -0.5, 10.5, False)]
        for static_after, dynamic, expected_total, eligible in rows:
            c = candidate("C1", static_after, dynamic)
            self.assertAlmostEqual(c["total_after"], expected_total)
            self.assertEqual(c["eligible"], eligible, (static_after, dynamic))

    def test_zero_static_with_negative_dynamic_is_eligible(self):
        self.assertEqual(fs.total_before(0.0), 0.0)
        c = candidate("C1", 0.0, -0.1, static_before=0.0)
        self.assertAlmostEqual(c["total_after"], -0.1)
        self.assertTrue(c["eligible"])

    def test_equal_case_weight_and_metric_weights(self):
        ratios = {"ferretdb_ns_per_op": [0.5, 1.0], "ferretdb_bytes_per_op": [1.25, 1.25]}
        total, breakdown = fs.dynamic_score(
            "ferretdb", ratios, {"ferretdb_ns_per_op": 0.7, "ferretdb_bytes_per_op": 0.3})
        self.assertAlmostEqual(breakdown["ferretdb_ns_per_op"], -50.0)
        self.assertAlmostEqual(breakdown["ferretdb_bytes_per_op"], 20.0)
        self.assertAlmostEqual(total, 0.7 * -50.0 + 0.3 * 20.0)
        mongo, _ = fs.dynamic_score("mongodb-query", {"mongodb_real_time": [0.8]},
                                    {"mongodb_real_time": 1.0})
        self.assertAlmostEqual(mongo, -25.0)

    def test_comparison_ratios_fail_closed(self):
        with self.assertRaises(fs.FocusScoreError):
            fs.comparison_ratios("mongodb-query", None)
        with self.assertRaises(fs.FocusScoreError):
            fs.comparison_ratios("mongodb-query", {"comparisons": []})
        ok = fs.comparison_ratios("mongodb-query", {"comparisons": [
            {"status": "available", "ratio": 0.9}, {"status": "unavailable", "ratio": None}]})
        self.assertEqual(ok, {"mongodb_real_time": [0.9]})

    def test_selection_minimum_total_then_candidate_id(self):
        # A/B/C example: B has the lowest total and wins; ties go to the id.
        a, b, c = candidate("C1", 110, -2), candidate("C2", 100, -3), candidate("C3", 90, 1)
        self.assertEqual(fs.select_winner([a, b, c])["candidate_id"], "C2")
        tie1 = {"candidate_id": "C2", "total_after": 5.0, "eligible": True}
        tie2 = {"candidate_id": "C1", "total_after": 5.0, "eligible": True}
        self.assertEqual(fs.select_winner([tie1, tie2])["candidate_id"], "C1")
        tiny = {"candidate_id": "C3", "total_after": 5.0 - 1e-12, "eligible": True}
        self.assertEqual(fs.select_winner([tie1, tie2, tiny])["candidate_id"], "C3")
        self.assertIsNone(fs.select_winner([candidate("C1", 90, 1)]))

    def test_legacy_scoring_is_unchanged(self):
        self.assertEqual(dynamic_regression_penalty(0.8, 0.05), 0.0)
        penalty, _ = compute_dynamic_penalty(
            "mongodb-query", {"mongodb_real_time": [0.5]},
            tolerance=0.05, weights={"mongodb_real_time": 1.0})
        self.assertEqual(penalty, 0.0)


if __name__ == "__main__":
    unittest.main()
