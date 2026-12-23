"""Test DAVIS-format import using original fictional timestamp rows."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from timestamp_alignment import Event, davis_events


class DavisImportTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)

    def write(self, images, imu):
        (self.directory / "images.txt").write_text(images, encoding="utf-8")
        (self.directory / "imu.txt").write_text(imu, encoding="utf-8")

    def read(self, start_ns=0, duration_ns=10_000_000):
        return list(davis_events(self.directory, start_ns=start_ns, duration_ns=duration_ns))

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "timestamp_alignment.py", "--davis-dir", str(self.directory), *args],
            capture_output=True, text=True,
        )

    def test_exact_nanoseconds_and_shared_half_open_slice(self):
        self.write(
            "\ufeff# generated fixture\n\n1700000000.001000001 frame-a.png\n"
            "1700000000.002000001 frame-b.png\n",
            "1700000000.000000001 0 0 1 0 0 0\n"
            "1700000000.001000002 0 0 1 0 0 0 # comment\n",
        )
        self.assertEqual(self.read(start_ns=1_000_000, duration_ns=1_000_000), [
            Event("camera", 1_000_000, 1_000_000),
            Event("imu", 1_000_001, 1_000_001),
        ])

    def test_equal_timestamps_have_stable_stream_order(self):
        self.write("2.1 a.png\n2.1000000000 b.png\n",
                   "2.1 0 0 1 0 0 0\n")
        self.assertEqual([event.stream for event in self.read()], ["camera", "camera", "imu"])
        report = json.loads(self.cli("--wait-ms", "0", "--tolerance-ms", "0").stdout)
        self.assertEqual(report["matched_pairs"], 1)
        self.assertEqual(report["unmatched_camera"], 1)

    def test_invalid_rows_report_file_and_line(self):
        for row, message in [
            ("1.0000000001 a.png", "sub-nanosecond"),
            ("-1 a.png", "nonnegative decimal"),
            ("nan a.png", "nonnegative decimal"),
            ("1", "expected 2"),
        ]:
            with self.subTest(row=row):
                self.write(f"# comment\n{row}\n", "1 0 0 1 0 0 0\n")
                with self.assertRaisesRegex(ValueError, rf"images\.txt:2:.*{message}"):
                    self.read()

    def test_invalid_imu_and_decreasing_stamps(self):
        self.write("1 a.png\n", "1 nan 0 1 0 0 0\n")
        with self.assertRaisesRegex(ValueError, r"imu\.txt:1:.*finite IMU"):
            self.read()
        self.write("1 a.png\n0.9 b.png\n", "1 0 0 1 0 0 0\n")
        with self.assertRaisesRegex(ValueError, r"images\.txt:2:.*nondecreasing"):
            self.read()

    def test_cli_offset_tolerance_and_arrival_metadata(self):
        self.write("10.005000001 a.png\n", "10.008000001 0 0 1 0 0 0\n")
        default = self.cli("--tolerance-ms", "3")
        self.assertEqual(default.returncode, 0, default.stderr)
        report = json.loads(default.stdout)
        self.assertEqual(report["settings"]["imu_offset_ms"], 0)
        self.assertEqual(report["settings"]["arrival_model"], "simulated_from_capture_stamps")
        self.assertEqual(report["settings"]["simulated_jitter_ns"], 0)
        self.assertEqual(report["camera_match_rate"], 1.0)
        self.assertEqual(report["absolute_skew_ns"]["p95"], 3_000_000)
        self.assertEqual(json.loads(self.cli("--tolerance-ms", "2").stdout)["camera_match_rate"], 0)
        corrected = self.cli("--tolerance-ms", "0", "--imu-offset-ms", "3")
        self.assertEqual(json.loads(corrected.stdout)["absolute_skew_ns"]["p95"], 0)

    def test_cli_data_and_window_errors(self):
        missing = self.cli()
        self.assertEqual(missing.returncode, 2)
        self.assertIn("images.txt", missing.stderr)
        self.write("1 a.png\n", "1 0 0 1 0 0 0\n")
        for args, message in [
            (("--start-ms", "2"), "slice contains no samples"),
            (("--duration-ms", "0"), "duration must be positive"),
            (("--cycles", "1"), "only for synthetic replay"),
        ]:
            with self.subTest(args=args):
                result = self.cli(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
                self.assertEqual(result.stdout, "")
