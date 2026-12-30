"""Validate saved QA report comparisons without a ROS installation."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from rosbag_alignment import HEALTH_BUDGET_FIELDS
from rosbag_compare import INPUT_STATUSES


ROOT = Path(__file__).resolve().parent


def record(session_id, observed=0, *, limit=0, threshold=20, metric="receive-gaps"):
    passed = observed <= limit
    return {
        "id": session_id, "status": "pass" if passed else "budget-fail",
        "report": {
            "alignment_schema": 1,
            "settings": {
                "camera_topic": "/fictional/image", "imu_topic": "/fictional/imu",
                "start_ms": 0, "duration_ms": 50, "tolerance_ms": 3, "wait_ms": 12,
                "imu_offset_ms": 0, "capacity": 16, "source": "rosbag2",
                "capture_clock": "message_header_stamp", "arrival_clock": "bag_receive_timestamp",
                "window_origin": "first_selected_record",
            },
            "stream_health": {"camera": {
                "receive_gap_threshold_ms": threshold, HEALTH_BUDGET_FIELDS[metric]: observed,
            }},
            "health_gate": {"passed": passed, "checks": [
                {"stream": "camera", "metric": metric, "observed": observed,
                 "limit": limit, "passed": passed},
            ]},
        },
    }


def batch(*rows):
    counts = Counter(row["status"] for row in rows)
    return {
        "batch_schema": 1, "summary": {key: counts[key] for key in INPUT_STATUSES},
        "sessions": list(rows),
    }


class CompareTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.command = [sys.executable, str(ROOT / "rosbag_compare.py")]

    def compare(self, left, right):
        paths = []
        for name, data in [("baseline.json", left), ("current.json", right)]:
            path = self.base / name
            path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
            paths.append(str(path))
        result = subprocess.run(self.command + paths, cwd=self.base, capture_output=True, text=True)
        return result, json.loads(result.stdout)

    def test_pass_fail_recovery_and_stable_counts(self):
        left = batch(record("regress"), record("improve", 2), record("still-fails", 1),
                     record("within-budget", 0, limit=2))
        right = batch(record("regress", 1), record("improve"), record("still-fails", 2),
                      record("within-budget", 2, limit=2))
        result, report = self.compare(left, right)
        self.assertEqual(result.returncode, 1)
        rows = {row["id"]: row for row in report["sessions"]}
        self.assertEqual(rows["regress"]["change"], "regression")
        self.assertEqual(rows["regress"]["checks"][0]["delta"], 1)
        self.assertEqual(rows["improve"]["change"], "improvement")
        self.assertEqual(rows["still-fails"]["current_status"], "budget-fail")
        self.assertEqual(rows["still-fails"]["change"], "stable")
        self.assertEqual(rows["within-budget"]["change"], "stable")
        self.assertIn("Regressions 1 | Improvements 1", result.stderr)

        result, report = self.compare(batch(record("recovered", 1)), batch(record("recovered")))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(report["summary"]["improvement"], 1)

    def test_changed_budget_threshold_and_analysis_settings(self):
        left = batch(record("limit"), record("threshold"), record("window"), record("metric"))
        right = batch(record("limit", limit=1), record("threshold", threshold=30),
                      record("window"), record("metric", metric="duplicate-headers"))
        right["sessions"][2]["report"]["settings"]["start_ms"] = 1
        result, report = self.compare(left, right)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(report["summary"]["incompatible"], 4)
        rows = {row["id"]: row for row in report["sessions"]}
        self.assertEqual(rows["limit"]["budgets_changed"][0]["current_limit"], 1)
        self.assertEqual(rows["threshold"]["settings_changed"], ["camera_gap_ms"])
        self.assertEqual(rows["window"]["settings_changed"], ["start_ms"])
        self.assertEqual(len(rows["metric"]["budgets_changed"]), 2)

    def test_missing_new_and_analysis_error_with_regression(self):
        failed = {"id": "failed", "status": "analysis-error",
                  "error": {"code": "analyzer-exit", "message": "/local/private/path"}}
        left = batch(record("gone"), record("failed"), record("regress"))
        right = batch(record("arrived"), failed, record("regress", 1))
        result, report = self.compare(left, right)
        self.assertEqual(result.returncode, 3)
        self.assertEqual([row["change"] for row in report["sessions"]],
                         ["new", "analysis-error", "missing", "regression"])
        self.assertNotIn("/local/private/path", result.stdout + result.stderr)

    def test_rejects_malformed_duplicate_missing_and_inconsistent_input(self):
        row = record("valid")
        no_id = deepcopy(row)
        del no_id["id"]
        wrong_count = deepcopy(row)
        wrong_count["report"]["health_gate"]["checks"][0]["observed"] = 1
        no_threshold = record("valid", threshold=None)
        for invalid in ("{", '{"batch_schema":1,"batch_schema":1}', batch(row, row),
                        batch(no_id), batch(wrong_count), batch(no_threshold), batch(),
                        batch(row) | {"batch_schema": True},
                        batch(row) | {"summary": {"pass": 2, "budget-fail": 0, "analysis-error": 0}}):
            with self.subTest(invalid=invalid):
                result, report = self.compare(invalid, batch(row))
                self.assertEqual(result.returncode, 2)
                self.assertIn("baseline", report["input_errors"])
                self.assertNotIn(str(self.base), result.stdout + result.stderr)

    def test_deterministic_order_and_ignored_irrelevant_gap_threshold(self):
        left = batch(record("z", metric="duplicate-headers"),
                     record("a", metric="duplicate-headers"))
        right = deepcopy(left)
        for row in right["sessions"]:
            row["report"]["stream_health"]["camera"]["receive_gap_threshold_ms"] = 80
            row["report_ref"] = "/ignored"
        first, report = self.compare(left, right)
        left["sessions"].reverse()
        right["sessions"].reverse()
        second, _ = self.compare(left, right)
        self.assertEqual(first.returncode, 0)
        self.assertEqual(second.stdout, first.stdout)
        self.assertEqual(second.stderr, first.stderr)
        self.assertEqual([row["id"] for row in report["sessions"]], ["a", "z"])

    def test_crossed_budgets_prioritize_new_failure_and_sort_checks(self):
        left, right = record("swap"), record("swap", 1)
        for row, count in ((left, 1), (right, 0)):
            report = row["report"]
            row["status"] = "budget-fail"
            report["health_gate"]["passed"] = False
            report["health_gate"]["checks"].append({
                "stream": "camera", "metric": "duplicate-headers", "limit": 0,
                "observed": count, "passed": count == 0,
            })
            report["stream_health"]["camera"]["adjacent_duplicate_headers"] = count
        result, report = self.compare(batch(left), batch(right))
        self.assertEqual(result.returncode, 1)
        row = report["sessions"][0]
        self.assertEqual(row["change"], "regression")
        self.assertEqual([check["change"] for check in row["checks"]], ["improvement", "regression"])
        right["report"]["health_gate"]["checks"].reverse()
        self.assertEqual(self.compare(batch(left), batch(right))[0].stdout, result.stdout)
