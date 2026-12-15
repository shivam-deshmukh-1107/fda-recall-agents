"""Unit tests for the pure decision logic (no DB, no LLM).  Run: python -m unittest -v"""
import unittest
from datetime import date

from agents.cleaner import clean_record
from agents.reviewer import cohen_kappa, decide, wilson

RAW = {
    "recall_number": "D-0572-2024", "event_id": "94788", "classification": "class ii",
    "report_date": "20240710", "recall_initiation_date": "20240620",
    "reason_for_recall": "  CGMP   deviations\n", "recalling_firm": " Little Moon Essentials LLC ",
    "state": "FL", "country": "United States", "status": "Ongoing", "distribution_pattern": "N/A",
}


class CleanerTest(unittest.TestCase):
    """Cleaning rules in agents/cleaner.py: normalization and reject reasons."""

    def test_valid_record_is_normalized(self):
        row, why = clean_record(RAW)
        self.assertIsNone(why)
        self.assertEqual(row["classification"], "Class II")
        self.assertEqual(row["severity_rank"], 2)
        self.assertEqual(row["report_date"], date(2024, 7, 10))
        self.assertEqual(row["report_year"], 2024)
        self.assertEqual(row["reason_for_recall"], "CGMP deviations")
        self.assertEqual(row["recalling_firm"], "Little Moon Essentials LLC")
        self.assertIsNone(row["distribution_pattern"])

    def test_same_reason_different_case_shares_hash(self):
        a, _ = clean_record(RAW)
        b, _ = clean_record({**RAW, "reason_for_recall": "cgmp deviations"})
        self.assertEqual(a["reason_hash"], b["reason_hash"])

    def test_rejections(self):
        cases = {
            "invalid classification": {"classification": "Not Yet Classified"},
            "unparseable report_date": {"report_date": "2024-07-10"},
            "report_date outside 2020-2025": {"report_date": "20191231"},
            "missing reason_for_recall": {"reason_for_recall": "   "},
            "missing event_id": {"event_id": None},
        }
        for expected, change in cases.items():
            with self.subTest(expected):
                row, why = clean_record({**RAW, **change})
                self.assertIsNone(row)
                self.assertEqual(why, expected)

    def test_bad_initiation_date_is_nulled_not_rejected(self):
        row, why = clean_record({**RAW, "recall_initiation_date": "bogus"})
        self.assertIsNone(why)
        self.assertIsNone(row["recall_initiation_date"])


class ReviewerDecideTest(unittest.TestCase):
    """The reviewer's verdict rules: CONFIRMED / ADJUSTED / REJECTED."""

    ALT = [("STERILITY_MICROBIAL", 30.0), ("CGMP_PROCESS", 20.0)]
    OK = ("top_cause", "STERILITY_MICROBIAL", 31.0, ("STERILITY_MICROBIAL", 31.0))

    def test_confirmed(self):
        d = decide(*self.OK, self.ALT, 19, 20)
        self.assertEqual(d["verdict"], "CONFIRMED")
        self.assertIsNone(d["adjusted_value"])

    def test_not_reproducible_is_rejected(self):
        d = decide("top_cause", "STERILITY_MICROBIAL", 31.0, ("STERILITY_MICROBIAL", 28.0), self.ALT, 19, 20)
        self.assertEqual(d["verdict"], "REJECTED")

    def test_unreliable_labels_rejected(self):
        self.assertEqual(decide(*self.OK, self.ALT, 10, 20)["verdict"], "REJECTED")

    def test_leader_change_under_robustness_recount_is_adjusted(self):
        alt = [("CGMP_PROCESS", 35.0), ("STERILITY_MICROBIAL", 25.0)]
        d = decide(*self.OK, alt, 19, 20)
        self.assertEqual(d["verdict"], "ADJUSTED")
        self.assertEqual(d["adjusted_value"], 25.0)

    def test_large_shift_and_trend_sign_flip_are_adjusted(self):
        d = decide("top_cause", "STERILITY_MICROBIAL", 40.0, ("STERILITY_MICROBIAL", 40.0), self.ALT, 19, 20)
        self.assertEqual(d["verdict"], "ADJUSTED")
        d = decide("trend", "STERILITY_MICROBIAL", -2.0, ("STERILITY_MICROBIAL", -2.0),
                   [("STERILITY_MICROBIAL", 1.5)], 19, 20)
        self.assertEqual(d["verdict"], "ADJUSTED")

    def test_uncertain_agreement_adjusts_and_small_audit_is_ignored(self):
        # 14/20 = 70%, but its 95% interval reaches down to ~48%
        self.assertEqual(decide(*self.OK, self.ALT, 14, 20)["verdict"], "ADJUSTED")
        self.assertEqual(decide(*self.OK, self.ALT, 0, 5)["verdict"], "CONFIRMED")


class StatsTest(unittest.TestCase):
    """The statistics behind the label audit."""

    def test_wilson_interval(self):
        low, high = wilson(18, 20)
        self.assertAlmostEqual(low, 0.699, places=3)
        self.assertAlmostEqual(high, 0.972, places=3)
        self.assertEqual(wilson(0, 0), (0.0, 1.0))

    def test_cohen_kappa(self):
        self.assertEqual(cohen_kappa([("A", "A"), ("B", "B")]), 1.0)
        # observed 0.5, expected 0.5 -> no better than chance
        self.assertAlmostEqual(cohen_kappa([("A", "A"), ("A", "B"), ("B", "A"), ("B", "B")]), 0.0)
        self.assertIsNone(cohen_kappa([]))


if __name__ == "__main__":
    unittest.main()
