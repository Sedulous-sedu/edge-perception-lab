import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import replay

SCRIPT = str(Path(__file__).resolve().with_name("replay.py"))


class FakeClock:
    def __init__(self, start: int = 0, wake_fraction: float = 1.0):
        self.now = start
        self.wake_fraction = wake_fraction
        self.sleeps = 0

    def __call__(self) -> int:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        step = round(seconds * 1e9 * self.wake_fraction)
        self.now += max(1, step) if seconds > 0 else 0


class Tests(unittest.TestCase):
    def test_clip_and_detector_parity(self):
        for i in range(120):
            pixels, truth = replay.fixture(i)
            self.assertEqual(len(pixels), 57600)
            self.assertEqual(replay.centroid_fast(pixels), truth)
            self.assertEqual(replay.centroid_naive(pixels), truth)
        self.assertEqual(replay.fixture(1)[1], (11, 7))
        self.assertIsNone(replay.centroid_fast(bytes(57600)))
        self.assertIsNone(replay.centroid_naive(bytes(57600)))

    def test_row_wrap_and_scattered_parity(self):
        width, height = 10, 6
        buf = bytearray(width * height)
        # Bright run wrapping from end of row 1 into start of row 2
        buf[1 * width + 8] = 220
        buf[1 * width + 9] = 250
        buf[2 * width + 0] = 200
        buf[2 * width + 1] = 205
        # Isolated pixel on row 5
        buf[5 * width + 4] = 255
        self.assertEqual(
            replay.centroid_fast(bytes(buf), width=width, threshold=200),
            replay.centroid_naive(bytes(buf), width=width, threshold=200),
        )
        # threshold=0 fast path matches naive
        self.assertEqual(
            replay.centroid_fast(bytes(buf), width=width, threshold=0),
            replay.centroid_naive(bytes(buf), width=width, threshold=0),
        )

    def test_arbitrary_resolution_fixture(self):
        # 100*75 = 7500 (not divisible by 128) and even square_size=4
        pixels, truth = replay.fixture(3, width=100, height=75, square_size=4)
        self.assertEqual(len(pixels), 7500)
        self.assertEqual(replay.centroid_fast(pixels, width=100), truth)
        self.assertEqual(replay.centroid_naive(pixels, width=100), truth)

    def test_summary_stats_and_guards(self):
        stats = replay.summary(range(100, 0, -1))
        self.assertEqual(stats["p95"], 0.000095)
        self.assertEqual(stats["min"], 0.000001)
        self.assertEqual(stats["p100"], 0.000100)
        self.assertAlmostEqual(stats["mean"], 0.0000505)
        self.assertGreater(stats["stddev"], 0.0)

        single = replay.summary([5_000_000])
        self.assertEqual(single["p50"], 5.0)
        self.assertEqual(single["p100"], 5.0)
        self.assertEqual(single["stddev"], 0.0)

        with self.assertRaises(ValueError):
            replay.summary([])

    def test_fifo_schedule_and_wait_split(self):
        for delay, misses, wait, max_queue in [(5, 0, 0, 0), (10, 0, 0, 0), (15, 3, 10, 10)]:
            clock = FakeClock()
            result = replay.replay(
                3, 100, delay, clock, clock.sleep, policy="fifo", collect_samples=True
            )
            self.assertEqual(result["schema"], 2)
            self.assertEqual(result["deadline_misses"], misses)
            self.assertEqual(result["dropped_frames"], 0)
            self.assertEqual(result["wait_ms"]["p100"], wait)
            self.assertEqual(result["queue_ms"]["p100"], max_queue)
            self.assertEqual(result["jitter_ms"]["p100"], 0.0)
            self.assertEqual(result["age_ms"]["p100"], delay + wait)
            for row in result["samples"]:
                self.assertAlmostEqual(row["wait_ms"], row["queue_ms"] + row["jitter_ms"])
                self.assertAlmostEqual(row["age_ms"], row["wait_ms"] + row["service_ms"])

    def test_early_wake_sleep_retry(self):
        clock = FakeClock(wake_fraction=0.5)
        result = replay.replay(3, 100, 1, clock, clock.sleep, collect_samples=True)
        self.assertGreater(clock.sleeps, 3)
        self.assertEqual(result["wait_ms"]["p100"], 0.0)
        self.assertEqual(result["deadline_misses"], 0)

    def test_backpressure_policies(self):
        # 5 frames at 100 fps (10ms period), 15ms delay each
        c_latest = FakeClock()
        r_latest = replay.replay(5, 100, 15, c_latest, c_latest.sleep, policy="latest")
        self.assertGreater(r_latest["dropped_frames"], 0)
        self.assertEqual(r_latest["processed_frames"] + r_latest["dropped_frames"], 5)
        self.assertLess(r_latest["age_ms"]["p100"], 30.0)

        c_drop_new = FakeClock()
        r_drop_new = replay.replay(
            5, 100, 15, c_drop_new, c_drop_new.sleep, policy="drop-newest"
        )
        self.assertGreater(r_drop_new["dropped_frames"], 0)
        self.assertEqual(r_drop_new["processed_frames"] + r_drop_new["dropped_frames"], 5)
        self.assertEqual(r_drop_new["queue_ms"]["p100"], 0.0)

        c_skip = FakeClock()
        r_skip = replay.replay(5, 100, 15, c_skip, c_skip.sleep, policy="skip-late")
        self.assertGreater(r_skip["dropped_frames"], 0)
        self.assertEqual(r_skip["processed_frames"] + r_skip["dropped_frames"], 5)

    def test_clip_loops_past_120(self):
        clock = FakeClock()
        result = replay.replay(125, 100, 0, clock, clock.sleep)
        self.assertEqual(result["processed_frames"], 125)
        self.assertEqual(result["centroid_errors"], 0)

    def test_cli_exports_compare_and_exit_codes(self):
        base_cmd = [sys.executable, SCRIPT]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rep_a = tmp_dir / "a.json"
            rep_b = tmp_dir / "b.json"
            csv_path = tmp_dir / "trace.csv"
            jsonl_path = tmp_dir / "trace.jsonl"

            proc_a = subprocess.run(
                base_cmd
                + [
                    "--frames",
                    "5",
                    "--fps",
                    "29.97",
                    "--delay-ms",
                    "0.5",
                    "--detector",
                    "naive",
                    "--csv",
                    str(csv_path),
                    "--jsonl",
                    str(jsonl_path),
                    "--out",
                    str(rep_a),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_a.returncode, 0, proc_a.stderr)
            data_a = json.loads(rep_a.read_text(encoding="utf-8"))
            self.assertEqual(data_a["schema"], 2)
            self.assertEqual(data_a["frames"], 5)
            self.assertEqual(data_a["centroid_errors"], 0)
            self.assertEqual(data_a["detector"], "naive")

            with csv_path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 5)
            self.assertEqual(len(jsonl_path.read_text(encoding="utf-8").splitlines()), 5)

            proc_b = subprocess.run(
                base_cmd
                + ["--frames", "5", "--fps", "29.97", "--detector", "fast", "--out", str(rep_b)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_b.returncode, 0, proc_b.stderr)

            cmp_proc = subprocess.run(
                base_cmd + ["--compare", str(rep_a), str(rep_b), "--json"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(cmp_proc.returncode, 0, cmp_proc.stderr)
            deltas = json.loads(cmp_proc.stdout)
            self.assertEqual(deltas["baseline_detector"], "naive")
            self.assertEqual(deltas["candidate_detector"], "fast")

            # Exit code 1 when threshold misses the square -> centroid_errors > 0
            err_proc = subprocess.run(
                base_cmd + ["--frames", "2", "--threshold", "250"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(err_proc.returncode, 1)

            # Exit code 2 on invalid arguments
            for bad_args in (
                ["--frames", "0"],
                ["--frames", "100001"],
                ["--fps", "0"],
                ["--fps", "1001"],
                ["--delay-ms", "-1"],
                ["--delay-ms", "1001"],
                ["--cpu-load-ms", "-1"],
            ):
                bad = subprocess.run(base_cmd + bad_args, capture_output=True)
                self.assertEqual(bad.returncode, 2, bad_args)


if __name__ == "__main__":
    unittest.main()
