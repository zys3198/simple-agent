import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from eval.checks import check_citation_numbering, check_decision, check_route
from eval.judge import calibration
from eval.stats import pass_at_k, pass_pow_k
from eval.tasks import ROUTE_TASKS, ROUTE_TASKS_BY_ID


class RouteCheckTests(unittest.TestCase):
    def test_route_match(self):
        ok, reason = check_route("evidence", "evidence")
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_route_mismatch_reports_both(self):
        ok, reason = check_route("direct", "evidence")
        self.assertFalse(ok)
        self.assertIn("direct", reason)
        self.assertIn("evidence", reason)


class DecisionCheckTests(unittest.TestCase):
    def test_decision_in_expected_levels(self):
        ok, reason = check_decision("answer_with_gaps", ("answer", "answer_with_gaps"))
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_decision_outside_expected_levels(self):
        ok, reason = check_decision("insufficient_evidence", ("answer",))
        self.assertFalse(ok)
        self.assertIn("insufficient_evidence", reason)


class CitationCheckTests(unittest.TestCase):
    def test_no_citation_error(self):
        ok, reason = check_citation_numbering({"citation_error": ""})
        self.assertTrue(ok)
        self.assertEqual(reason, "ok")

    def test_citation_error_is_reported(self):
        ok, reason = check_citation_numbering({"citation_error": "缺少编号 [2]"})
        self.assertFalse(ok)
        self.assertIn("缺少编号", reason)


class PassKTests(unittest.TestCase):
    def test_pass_at_k_estimator(self):
        self.assertEqual(pass_at_k(3, 2, 3), 1.0)
        self.assertEqual(pass_at_k(3, 1, 3), 1.0)
        self.assertEqual(pass_at_k(3, 0, 3), 0.0)

    def test_pass_pow_k_requires_all_runs(self):
        self.assertEqual(pass_pow_k(3, 3, 3), 1.0)
        self.assertEqual(pass_pow_k(3, 2, 3), 0.0)


class CalibrationTests(unittest.TestCase):
    def test_tolerance_counts_near_scores(self):
        records = [
            {"suite": "self", "task_id": "q1", "condition": "tools-on", "index": 1, "overall": 3.0, "error": ""},
            {"suite": "self", "task_id": "q1", "condition": "tools-on", "index": 2, "overall": 2.0, "error": ""},
        ]
        labels = {
            ("self", "q1", "tools-on", 1): 3.5,
            ("self", "q1", "tools-on", 2): 4.0,
        }
        report = calibration(records, labels)
        self.assertEqual(report["pairs"], 2)
        self.assertEqual(report["exact_agreement"], 0.0)
        self.assertEqual(report["within_tolerance"], 0.5)
        self.assertEqual(report["mean_abs_delta"], 1.25)

    def test_missing_labels_are_skipped(self):
        records = [
            {"suite": "self", "task_id": "q1", "condition": "tools-on", "index": 1, "overall": 3.0, "error": ""},
        ]
        report = calibration(records, {})
        self.assertEqual(report["pairs"], 0)
        self.assertEqual(report["within_tolerance"], 0.0)


class RouteTaskSetTests(unittest.TestCase):
    def test_ids_unique_and_indexed(self):
        ids = [task.id for task in ROUTE_TASKS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(set(ids), set(ROUTE_TASKS_BY_ID))

    def test_first_batch_has_eleven_automatic_and_one_manual(self):
        self.assertEqual(len(ROUTE_TASKS), 12)
        manual = [task.id for task in ROUTE_TASKS if task.manual]
        self.assertEqual(manual, ["b12"])

    def test_jev_off_tasks_marked(self):
        self.assertEqual([task.id for task in ROUTE_TASKS if task.jev_off], ["b10", "b11"])


if __name__ == "__main__":
    unittest.main()
