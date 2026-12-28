"""Portable bridge tests plus hardware-free Jazzy integration when available."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from rosbag_alignment import (
    StreamHealth, evaluate_health_budgets, header_ns, observe_stream_health,
    parse_health_budgets, validate_topic, window_events,
)
from timestamp_alignment import Event


class BridgeTests(unittest.TestCase):
    def test_header_stamp_integer_precision(self):
        self.assertEqual(header_ns(1_800_000_000, 1), 1_800_000_000_000_000_001)
        self.assertEqual(header_ns(-1, 999_999_999), -1)
        with self.assertRaisesRegex(ValueError, "nanosec"):
            header_ns(1, 1_000_000_000)

    def test_window_is_half_open_and_does_not_decode_excluded_records(self):
        decoded = []

        def decode(topic, stamp):
            decoded.append(stamp)
            return topic, stamp

        origin = 1_800_000_000_000_000_000
        records = [
            ("imu", 500, origin),
            ("camera", 100, origin + 8),
            ("imu", 101, origin + 12),
            ("camera", 200, origin + 16),
        ]
        self.assertEqual(list(window_events(records, decode, 8, 8)),
                         [Event("camera", 100, 8), Event("imu", 101, 12)])
        self.assertEqual(decoded, [100, 101])

    def test_decreasing_record_times_are_rejected(self):
        records = [("camera", 100, 10), ("imu", 101, 9)]
        with self.assertRaisesRegex(ValueError, "receive timestamps decreased"):
            list(window_events(records, lambda topic, stamp: (topic, stamp), 0, 20))

    def test_topic_type_and_serialization_validation(self):
        with self.assertRaisesRegex(ValueError, "absent"):
            validate_topic({}, "/camera", ("sensor_msgs/msg/Image",))
        with self.assertRaisesRegex(ValueError, "expected sensor_msgs/msg/Image"):
            validate_topic({"/camera": ("std_msgs/msg/String", "cdr")},
                           "/camera", ("sensor_msgs/msg/Image",))
        with self.assertRaisesRegex(ValueError, "expected CDR"):
            validate_topic({"/camera": ("sensor_msgs/msg/Image", "other")},
                           "/camera", ("sensor_msgs/msg/Image",))

    def test_cli_rejects_missing_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run([
                sys.executable, "rosbag_alignment.py", directory,
                "--camera-topic", "/camera", "--imu-topic", "/imu",
            ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("directory containing metadata.yaml", result.stderr)

    def test_cli_explains_missing_ros(self):
        if all(importlib.util.find_spec(name) for name in ("rosbag2_py", "rclpy", "sensor_msgs")):
            self.skipTest("ROS dependencies are present")
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "metadata.yaml").touch()
            result = subprocess.run([
                sys.executable, "rosbag_alignment.py", directory,
                "--camera-topic", "/camera", "--imu-topic", "/imu",
            ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Source the Jazzy environment", result.stderr)


class StreamHealthTests(unittest.TestCase):
    def test_gap_is_strict_and_measured_per_stream(self):
        records = [
            Event("camera", 0, 0), Event("imu", 0, 1),
            Event("imu", 1, 5_000_001), Event("camera", 1, 10_000_000),
            Event("imu", 2, 10_000_002), Event("camera", 2, 20_000_001),
        ]
        health = {"camera": StreamHealth(10), "imu": StreamHealth(5)}
        self.assertEqual(list(observe_stream_health(records, health)), records)
        for stream in health.values():
            self.assertEqual(stream.report()["receive_gaps_above_threshold"], 1)

    def test_receive_ties_preserve_header_adjacency_and_recovery(self):
        records = [("camera", stamp, arrival) for stamp, arrival in
                   [(100, 0), (100, 0), (90, 0), (95, 0), (95, 0), (110, 0)]]
        events = window_events(records, lambda topic, stamp: (topic, stamp), 0, 1)
        health = {"camera": StreamHealth(0)}
        observed = list(observe_stream_health(events, health))
        self.assertEqual([event.stamp_ns for event in observed], [100, 100, 90, 95, 95, 110])
        self.assertEqual(health["camera"].report(), {
            "records": 6, "receive_gap_threshold_ms": 0, "receive_gaps_above_threshold": 0,
            "adjacent_duplicate_headers": 2, "header_regressions": 1,
        })

    def test_missing_one_record_and_unconfigured_threshold(self):
        records = [("camera", 10, 0), ("imu", 20, 10), ("camera", 10, 20)]
        events = window_events(records, lambda topic, stamp: (topic, stamp), 10, 10)
        health = {"camera": StreamHealth(0), "imu": StreamHealth(None)}
        self.assertEqual(list(observe_stream_health(events, health)), [Event("imu", 20, 10)])
        for name, count, gaps in [("camera", 0, 0), ("imu", 1, None)]:
            report = health[name].report()
            self.assertEqual(report["records"], count)
            self.assertEqual(report["receive_gaps_above_threshold"], gaps)
            self.assertEqual(report["adjacent_duplicate_headers"], 0)
            self.assertEqual(report["header_regressions"], 0)

    def test_cli_rejects_negative_threshold_before_opening_bag(self):
        result = subprocess.run([
            sys.executable, "rosbag_alignment.py", "unused",
            "--camera-topic", "/camera", "--imu-topic", "/imu", "--imu-gap-ms", "-1",
        ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("gap thresholds must be nonnegative", result.stderr)


class HealthBudgetTests(unittest.TestCase):
    def test_exact_budget_and_exceeded_budget_report_all_checks(self):
        budgets = parse_health_budgets([
            ("camera", "receive-gaps", "1"),
            ("imu", "header-regressions", "0"),
        ], {"camera": 10, "imu": None})
        report = evaluate_health_budgets(budgets, {
            "camera": {"receive_gaps_above_threshold": 1},
            "imu": {"header_regressions": 1},
        })
        self.assertEqual(report, {
            "passed": False,
            "checks": [
                {"stream": "camera", "metric": "receive-gaps",
                 "observed": 1, "limit": 1, "passed": True},
                {"stream": "imu", "metric": "header-regressions",
                 "observed": 1, "limit": 0, "passed": False},
            ],
        })

    def test_cli_rejects_invalid_settings_before_opening_bag(self):
        command = [
            sys.executable, "rosbag_alignment.py", "unused",
            "--camera-topic", "/camera", "--imu-topic", "/imu",
        ]
        for settings, message in [
            (["--health-budget", "camera", "receive-gaps", "0", "--imu-gap-ms", "10"],
             "camera receive-gaps budget requires --camera-gap-ms"),
            (["--health-budget", "other", "receive-gaps", "0"], "stream must be camera or imu"),
            (["--health-budget", "imu", "other", "0"], "metric must be one of"),
            (["--health-budget", "imu", "duplicate-headers", "-1"], "nonnegative integer"),
            (["--health-budget", "imu", "duplicate-headers", "1.5"], "nonnegative integer"),
            (["--health-budget", "imu", "duplicate-headers"], "expected 3 arguments"),
            (["--health-budget", "imu", "duplicate-headers", "0",
              "--health-budget", "imu", "duplicate-headers", "1"], "duplicate health budget"),
        ]:
            with self.subTest(settings=settings):
                result = subprocess.run(command + settings, capture_output=True, text=True)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
                self.assertEqual(result.stdout, "")


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("rosbag2_py", "rclpy", "sensor_msgs")),
    "ROS 2 Jazzy Python packages are optional",
)
class JazzyIntegrationTests(unittest.TestCase):
    def test_generated_bag_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            bag = str(Path(directory, "fixture"))
            for storage, flags in [("sqlite3", []), ("mcap", ["--compressed-camera"])]:
                with self.subTest(storage=storage):
                    destination = bag + "-" + storage
                    subprocess.run([
                        sys.executable, "examples/write_rosbag_fixture.py",
                        destination, "--storage", storage, *flags,
                    ], check=True, capture_output=True, text=True)
                    cli = shutil.which("edge-perception-rosbag")
                    command = [cli] if cli else [sys.executable, "rosbag_alignment.py"]
                    command += [destination, "--camera-topic", "/fictional/image", "--imu-topic", "/fictional/imu"]
                    result = subprocess.check_output(command + ["--duration-ms", "60", "--wait-ms", "8"])
                    report = json.loads(result)
                    self.assertEqual(report["settings"]["arrival_clock"], "bag_receive_timestamp")
                    self.assertEqual(report["settings"]["capture_clock"], "message_header_stamp")
                    self.assertEqual(report["camera_samples"], 3)
                    self.assertEqual(report["imu_samples"], 2)
                    self.assertEqual(report["matched_pairs"], 2)
                    self.assertAlmostEqual(report["camera_match_rate"], 2 / 3)
                    self.assertEqual(report["signed_skew_ns"], {"min": -1_000_000, "max": 2_000_000})
                    self.assertEqual(report["absolute_skew_ns"]["p95"], 2_000_000)
                    short = json.loads(subprocess.check_output(command + ["--duration-ms", "60", "--wait-ms", "4"]))
                    self.assertEqual(short["matched_pairs"], 1)
                    self.assertEqual(short["absolute_skew_ns"]["p95"], 1_000_000)
                    empty = subprocess.run(command + ["--duration-ms", "8"], capture_output=True, text=True)
                    self.assertEqual(empty.returncode, 1)
                    self.assertIn("no records in the selected window for /fictional/imu", empty.stderr)
                    unsupported = subprocess.run(
                        command + ["--camera-topic", "/fictional/status"], capture_output=True, text=True,
                    )
                    self.assertEqual(unsupported.returncode, 1)
                    self.assertIn("std_msgs/msg/String", unsupported.stderr)

    def test_installed_cli_stream_health_preserves_matches(self):
        with tempfile.TemporaryDirectory() as directory:
            bag = str(Path(directory, "health"))
            subprocess.run([
                sys.executable, "examples/write_rosbag_fixture.py", bag, "--health-pattern",
            ], check=True, capture_output=True, text=True)
            cli = shutil.which("edge-perception-rosbag")
            command = [cli] if cli else [sys.executable, "rosbag_alignment.py"]
            command += [
                bag, "--camera-topic", "/fictional/image", "--imu-topic", "/fictional/imu",
                "--duration-ms", "50",
            ]

            def run(*args):
                result = subprocess.run(command + list(args), check=True, capture_output=True, text=True)
                return json.loads(result.stdout)

            baseline = run()
            self.assertNotIn("stream_health", baseline)
            self.assertEqual(baseline["alignment_schema"], 1)
            self.assertEqual(baseline["matched_pairs"], 4)
            actual = run("--camera-gap-ms", "10", "--imu-gap-ms", "20")
            health = actual.pop("stream_health")
            self.assertEqual(actual, baseline)
            self.assertEqual(health, {
                "camera": {
                    "records": 5, "receive_gap_threshold_ms": 10, "receive_gaps_above_threshold": 1,
                    "adjacent_duplicate_headers": 1, "header_regressions": 1,
                },
                "imu": {
                    "records": 5, "receive_gap_threshold_ms": 20, "receive_gaps_above_threshold": 1,
                    "adjacent_duplicate_headers": 0, "header_regressions": 1,
                },
            })
            camera_only = run("--camera-gap-ms", "10")["stream_health"]
            self.assertIsNone(camera_only["imu"]["receive_gaps_above_threshold"])
            self.assertEqual(camera_only["imu"]["header_regressions"], 1)

            single = run("--duration-ms", "10", "--camera-gap-ms", "0", "--imu-gap-ms", "0")
            for stream in single["stream_health"].values():
                self.assertEqual(stream["records"], 1)
                self.assertEqual(stream["receive_gaps_above_threshold"], 0)
            empty = subprocess.run(
                command + ["--duration-ms", "2", "--camera-gap-ms", "10"],
                capture_output=True, text=True,
            )
            self.assertEqual(empty.returncode, 1)
            self.assertIn("no records in the selected window for /fictional/imu", empty.stderr)

    def test_installed_cli_health_budgets_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            bag = str(Path(directory, "gate"))
            subprocess.run([
                sys.executable, "examples/write_rosbag_fixture.py", bag, "--health-pattern",
            ], check=True, capture_output=True, text=True)
            cli = shutil.which("edge-perception-rosbag")
            command = [cli] if cli else [sys.executable, "rosbag_alignment.py"]
            command += [
                bag, "--camera-topic", "/fictional/image", "--imu-topic", "/fictional/imu",
                "--duration-ms", "50",
            ]

            def run(*args):
                result = subprocess.run(command + list(args), capture_output=True, text=True)
                self.assertTrue(result.stdout, result.stderr)
                return result.returncode, json.loads(result.stdout)

            status, alignment = run()
            self.assertEqual(status, 0)
            self.assertNotIn("stream_health", alignment)
            self.assertNotIn("health_gate", alignment)
            self.assertEqual(alignment["alignment_schema"], 1)
            self.assertEqual(alignment["matched_pairs"], 4)

            limits = ["--camera-gap-ms", "10", "--health-budget", "camera", "receive-gaps", "1",
                      "--health-budget", "imu", "header-regressions"]
            for max_regressions, expected in [("1", 0), ("0", 3)]:
                with self.subTest(max_regressions=max_regressions):
                    status, report = run(*limits, max_regressions)
                    self.assertEqual(status, expected)
                    self.assertEqual(report.pop("health_gate"), {
                        "passed": expected == 0,
                        "checks": [
                            {"stream": "camera", "metric": "receive-gaps",
                             "observed": 1, "limit": 1, "passed": True},
                            {"stream": "imu", "metric": "header-regressions",
                             "observed": 1, "limit": int(max_regressions), "passed": expected == 0},
                        ],
                    })
                    health = report.pop("stream_health")
                    self.assertIsNone(health["imu"]["receive_gaps_above_threshold"])
                    self.assertEqual(report, alignment)

            status, report = run("--health-budget", "camera", "duplicate-headers", "0")
            self.assertEqual(status, 3)
            self.assertIsNone(report["stream_health"]["camera"]["receive_gaps_above_threshold"])
            self.assertEqual(report["health_gate"]["checks"][0]["observed"], 1)
            missing_stream = subprocess.run(
                command + ["--duration-ms", "2", "--health-budget", "camera", "duplicate-headers", "0"],
                capture_output=True, text=True,
            )
            self.assertEqual(missing_stream.returncode, 1)
            self.assertIn("no records in the selected window for /fictional/imu", missing_stream.stderr)
            self.assertEqual(missing_stream.stdout, "")
