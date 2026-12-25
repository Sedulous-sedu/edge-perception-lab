"""Portable bridge tests plus hardware-free Jazzy integration when available."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from rosbag_alignment import header_ns, validate_topic, window_events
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
