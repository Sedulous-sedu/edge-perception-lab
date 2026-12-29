"""Portable manifest tests and installed CLI regressions on generated Jazzy bags."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from rosbag_batch import screen, session_arguments

ROOT = Path(__file__).resolve().parent


def session(session_id, bag, *, duration=60):
    return {
        "id": session_id, "bag": bag, "camera_topic": "/fictional/image",
        "imu_topic": "/fictional/imu", "start_ms": 0, "duration_ms": duration,
        "camera_gap_ms": 20,
        "budgets": [
            {"stream": "camera", "metric": "receive-gaps", "max": 0},
            {"stream": "camera", "metric": "duplicate-headers", "max": 0},
        ],
    }


class ManifestTests(unittest.TestCase):
    def test_rejects_invalid_session_settings(self):
        base = ROOT
        base_entry = session("session-01", "bag")
        for change in [
            {"bag": "../other"}, {"bag": "/root/bag"}, {"bag": "C:/bag"}, {"bag": r"a\b"},
            {"bag": "bad\0path"}, {"id": "space here"}, {"camera_topic": ""},
            {"imu_topic": "/fictional/image"}, {"duration_ms": 0}, {"start_ms": True},
            {"camera_gap_ms": "5"}, {"camera_gap_ms": None}, {"unexpected": 1},
            {"budgets": []},
            {"budgets": [{"stream": "camera", "metric": "duplicate-headers", "max": False}]},
            {"budgets": [{"stream": "imu", "metric": "receive-gaps", "max": 0}]},
            {"budgets": [{"stream": "imu", "metric": "wrong", "max": 0}]},
            {"budgets": [{"stream": "imu", "metric": "duplicate-headers", "max": -1}]},
            {"budgets": base_entry["budgets"] * 2},
        ]:
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    session_arguments(base_entry | change, base)

    def test_rejects_symlink_outside_manifest(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            base = root / "manifest"
            base.mkdir()
            try:
                (base / "link").symlink_to(root, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks are unavailable")
            with self.assertRaisesRegex(ValueError, "outside the manifest directory"):
                session_arguments(session("escape", "link/bag"), base)

    def test_all_duplicate_ids_rejected_without_stopping_others(self):
        results, invalid = screen([
            session("same", "one"), session("other", "missing"),
            {"id": "same"}, {"id": "bad"},
        ], ROOT)
        self.assertTrue(invalid)
        self.assertEqual([row["id"] for row in results], ["same", "other", "same", "bad"])
        self.assertEqual([row["error"]["code"] for row in results],
                         ["invalid-session", "missing-bag", "invalid-session", "invalid-session"])
        self.assertEqual(results[0]["error"]["message"], "duplicate session id")
        self.assertEqual(results[2]["error"]["message"], "duplicate session id")

    def test_cli_manifest_errors_are_json(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "sessions.json"
            command = [sys.executable, str(ROOT / "rosbag_batch.py"), str(manifest)]
            for contents in (None, "{", '{"version":true,"sessions":[]}',
                             '{"version":1,"version":1,"sessions":[]}',
                             '{"version":1,"sessions":[]}', '{"version":NaN,"sessions":[]}'):
                with self.subTest(contents=contents):
                    if contents is not None:
                        manifest.write_text(contents, encoding="utf-8")
                    result = subprocess.run(command, capture_output=True, text=True)
                    self.assertEqual(result.returncode, 2)
                    output = json.loads(result.stdout)
                    self.assertIn("manifest_error", output)
                    self.assertEqual(output["sessions"], [])

    def test_cli_invalid_entry_has_input_exit_and_keeps_other_results(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "sessions.json"
            manifest.write_text(json.dumps({
                "version": 1, "sessions": [{"id": "invalid"}, session("missing", "absent")],
            }), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(ROOT / "rosbag_batch.py"), str(manifest)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            rows = json.loads(result.stdout)["sessions"]
            self.assertEqual([row["error"]["code"] for row in rows], ["invalid-session", "missing-bag"])


@unittest.skipUnless(
    all(importlib.util.find_spec(name) for name in ("rosbag2_py", "rclpy", "sensor_msgs")),
    "ROS 2 Jazzy Python packages are optional",
)
class JazzyBatchTests(unittest.TestCase):
    def test_installed_batch_matches_single_session_reports_and_keeps_errors(self):
        batch_cli = shutil.which("edge-perception-rosbag-batch")
        single_cli = shutil.which("edge-perception-rosbag")
        batch = [batch_cli] if batch_cli else [sys.executable, str(ROOT / "rosbag_batch.py")]
        single = [single_cli] if single_cli else [sys.executable, str(ROOT / "rosbag_alignment.py")]
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "recordings").mkdir()
            (base / "other-cwd").mkdir()
            for name, extra in [("pass", []), ("fail", ["--health-pattern"])]:
                subprocess.run([
                    sys.executable, str(ROOT / "examples/write_rosbag_fixture.py"),
                    str(base / "recordings" / name), *extra,
                ], check=True, capture_output=True, text=True)

            good = session("nominal", "recordings/pass")
            bad = session("anomalies", "recordings/fail", duration=50)
            absent = session("missing", "recordings/absent")
            invalid_topic = good | {"id": "wrong-topic", "camera_topic": "/nonexistent"}
            manifest = base / "sessions.json"

            def run(entries):
                manifest.write_text(json.dumps({"version": 1, "sessions": entries}), encoding="utf-8")
                return subprocess.run(
                    batch + ["../sessions.json"], cwd=base / "other-cwd",
                    capture_output=True, text=True,
                )

            entries = [good, absent, bad, invalid_topic]
            mixed = run(entries)
            self.assertEqual(mixed.returncode, 1, mixed.stderr)
            self.assertEqual(run(entries).stdout, mixed.stdout)
            self.assertNotIn(str(base), mixed.stdout)
            report = json.loads(mixed.stdout)
            self.assertEqual(report["batch_schema"], 1)
            self.assertEqual(report["summary"], {"pass": 1, "budget-fail": 1, "analysis-error": 2})
            rows = report["sessions"]
            self.assertEqual([row["status"] for row in rows],
                             ["pass", "analysis-error", "budget-fail", "analysis-error"])
            self.assertEqual(rows[1]["error"]["code"], "missing-bag")
            self.assertEqual(rows[3]["error"]["analyzer_exit"], 1)

            for index, entry, expected in [(0, good, 0), (2, bad, 3)]:
                result = subprocess.run(
                    single + [str(base / entry["bag"]), "--camera-topic", "/fictional/image",
                              "--imu-topic", "/fictional/imu", "--start-ms", "0",
                              "--duration-ms", str(entry["duration_ms"]), "--camera-gap-ms", "20",
                              "--health-budget", "camera", "receive-gaps", "0",
                              "--health-budget", "camera", "duplicate-headers", "0"],
                    capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(rows[index]["report"], json.loads(result.stdout))
                self.assertEqual(rows[index]["report_ref"], f"/sessions/{index}/report")
            all_good = run([good])
            self.assertEqual(all_good.returncode, 0, all_good.stderr)
            self.assertEqual(json.loads(all_good.stdout)["summary"]["pass"], 1)
