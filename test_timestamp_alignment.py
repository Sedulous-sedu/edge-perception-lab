"""Check alignment with known timestamp errors and through the public CLI."""

import json
import subprocess
import sys
import unittest

from timestamp_alignment import Event, align


class AlignmentTests(unittest.TestCase):
    def run_alignment(self, events, **overrides):
        options = dict(imu_offset_ns=0, tolerance_ns=3, wait_ns=12, capacity=16)
        return align(events, **(options | overrides))

    def test_corrects_known_offset_and_reports_residual_jitter(self):
        events = [
            Event("camera", 100, 100),
            Event("imu", 109, 102),
            Event("camera", 140, 140),
            Event("imu", 146, 142),
        ]
        self.assertEqual(self.run_alignment(events)["matched_pairs"], 0)
        report = self.run_alignment(events, imu_offset_ns=8)
        self.assertEqual(report["matched_pairs"], 2)
        self.assertEqual(report["signed_skew_ns"], {"min": -2, "max": 1})
        self.assertEqual(report["absolute_skew_ns"], {"p50": 1, "p95": 2, "max": 2})

    def test_inclusive_deadline_reordering_and_tie_break(self):
        report = self.run_alignment([
            Event("camera", 100, 100),
            Event("imu", 103, 110),
            Event("imu", 97, 112),
            Event("imu", 100, 113),
        ])
        self.assertEqual(report["matched_pairs"], 1)
        self.assertEqual(report["unmatched_imu"], 2)
        self.assertEqual(report["signed_skew_ns"], {"min": -3, "max": -3})

    def test_missing_and_late_samples(self):
        report = self.run_alignment([
            Event("camera", 100, 100),
            Event("imu", 100, 113),
            Event("camera", 140, 140),
        ])
        self.assertEqual(report["unmatched_camera"], 2)
        self.assertEqual(report["unmatched_imu"], 1)
        self.assertIsNone(report["absolute_skew_ns"])

    def test_no_reuse_and_oldest_camera_first(self):
        report = self.run_alignment([
            Event("camera", 100, 100),
            Event("camera", 101, 101),
            Event("imu", 101, 102),
        ])
        self.assertEqual(report["matched_pairs"], 1)
        self.assertEqual(report["unmatched_camera"], 1)
        self.assertEqual(report["signed_skew_ns"], {"min": 1, "max": 1})

    def test_bounded_queues_evict_in_arrival_order(self):
        report = self.run_alignment([
            Event("camera", 100, 100),
            Event("imu", 104, 101),
            Event("camera", 102, 102),
            Event("imu", 101, 103),
        ], capacity=1)
        self.assertEqual(report["camera_capacity_evictions"], 1)
        self.assertEqual(report["imu_capacity_evictions"], 1)
        self.assertEqual(report["unmatched_camera"], 1)
        self.assertEqual(report["unmatched_imu"], 1)
        self.assertEqual(report["signed_skew_ns"], {"min": -1, "max": -1})

    def test_rejects_arrival_time_reversal(self):
        with self.assertRaisesRegex(ValueError, "arrival order"):
            self.run_alignment([Event("camera", 1, 2), Event("imu", 1, 1)])

    def test_cli(self):
        command = [sys.executable, "timestamp_alignment.py"]
        report = json.loads(subprocess.check_output(command + ["--cycles", "2"]))
        self.assertEqual(report["alignment_schema"], 1)
        self.assertEqual(report["matched_pairs"], 8)
        self.assertEqual(report["unmatched_camera"], 4)
        self.assertEqual(report["unmatched_imu"], 38)
        self.assertEqual(report["absolute_skew_ns"]["p95"], 1_000_000)
        invalid = subprocess.run(command + ["--capacity", "0"], capture_output=True)
        self.assertEqual(invalid.returncode, 2)


if __name__ == "__main__":
    unittest.main()
