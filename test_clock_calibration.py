"""Test offline clock estimates without camera, IMU, or ROS dependencies."""

from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from clock_calibration import MAX_NS, calibrate, fit_affine, read_anchors


ROOT = Path(__file__).resolve().parent
TRAINING = ROOT / "examples" / "clock_training_anchors.csv"
HOLDOUT = ROOT / "examples" / "clock_holdout_anchors.csv"


class CalibrationTests(unittest.TestCase):
    def test_exact_fit_at_near_int64_epoch_with_nanosecond_span(self):
        start = MAX_NS - 20
        fit = fit_affine([(start, start + 3), (start + 1, start + 5)])
        self.assertEqual(fit.offset_ns_at_origin, Fraction(3))
        self.assertEqual(fit.drift_ns_per_ns, Fraction(1))
        self.assertEqual(fit.predict(start + 2), start + 7)

    def test_least_squares_estimates_fractional_coefficients(self):
        fit = fit_affine([(0, 3), (2, 6), (4, 12)])
        self.assertEqual(fit.offset_ns_at_origin, Fraction(5, 2))
        self.assertEqual(fit.drift_ns_per_ns, Fraction(5, 4))

    def test_known_drift_and_holdout_noise(self):
        train = read_anchors(TRAINING, "training")
        holdout = read_anchors(HOLDOUT, "holdout")
        report = calibrate(train, holdout, 40)
        self.assertEqual(report["model"]["offset_ns_at_origin"], {"numerator": 5_000_000, "denominator": 1})
        self.assertEqual(report["model"]["drift_ppm"], 25)
        self.assertEqual(report["training"]["residuals_ns"], [30, -30, -30, 30])
        self.assertEqual(report["holdout"]["residuals_ns"], [10, -20, 30, -40])
        self.assertEqual(report["holdout"]["mean_abs_residual_ns"], 25)
        self.assertEqual(report["holdout"]["p95_abs_residual_ns"], 40)
        self.assertEqual(report["holdout"]["outside_training_span"], 1)
        self.assertTrue(report["holdout_limit"]["passed"])
        noisier = [(source, reference + 100) for source, reference in holdout]
        checked = calibrate(train, noisier, 40)
        self.assertFalse(checked["holdout_limit"]["passed"])
        self.assertEqual(checked["model"], report["model"])

    def test_insufficient_or_degenerate_sets(self):
        with self.assertRaisesRegex(ValueError, "at least 2"):
            fit_affine([(0, 1)])
        with self.assertRaisesRegex(ValueError, "zero span"):
            fit_affine([(0, 1), (0, 2)])
        with self.assertRaisesRegex(ValueError, "holdout requires"):
            calibrate([(0, 0), (1, 1)], [])

    def test_bad_order_invalid_pairs_and_overlap(self):
        for anchors in (
            [(1, 1), (0, 2)], [(0, 2), (1, 1)], [(0, 2), (1, 2)],
            [(0, 0), (True, 1)], [(0, 0), (MAX_NS + 1, 1)],
            [(0, 0), (1,)], [(0, 0), (1, 1), (1, 2)],
        ):
            with self.subTest(anchors=anchors):
                with self.assertRaises(ValueError):
                    fit_affine(anchors)
        for holdout in ([(0, 1)], [(5, 10)], [(5, 11)]):
            with self.subTest(holdout=holdout):
                with self.assertRaisesRegex(ValueError, "combined splits"):
                    calibrate([(0, 0), (10, 10)], holdout)

    def test_cli_stable_report_and_inclusive_limit(self):
        command = [sys.executable, str(ROOT / "clock_calibration.py"), str(TRAINING), str(HOLDOUT)]
        output = subprocess.check_output(command + ["--max-holdout-error-ns", "40"])
        self.assertEqual(subprocess.check_output(command + ["--max-holdout-error-ns", "40"]), output)
        failed = subprocess.run(command + ["--max-holdout-error-ns", "39"], capture_output=True)
        self.assertEqual(failed.returncode, 1)
        failed_report = json.loads(failed.stdout)
        self.assertFalse(failed_report["holdout_limit"]["passed"])
        self.assertEqual(failed_report["holdout"], json.loads(output)["holdout"])
        self.assertIsNone(json.loads(subprocess.check_output(command))["holdout_limit"]["passed"])
        invalid = subprocess.run(command + ["--max-holdout-error-ns", "-1"], capture_output=True)
        self.assertEqual(invalid.returncode, 2)

    def test_bad_csv_is_rejected_with_input_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.csv"
            for content in (
                b"reference_ns,source_ns\n1,2\n",
                b"source_ns,reference_ns\n1.1,2\n",
                b"source_ns,reference_ns\n1,2,3\n",
                b"source_ns,reference_ns\n9223372036854775808,0\n",
                b'source_ns,reference_ns\n"1,2\n',
                b"source_ns,reference_ns\n\xff\n",
            ):
                with self.subTest(content=content):
                    path.write_bytes(content)
                    result = subprocess.run(
                        [sys.executable, str(ROOT / "clock_calibration.py"), str(path), str(HOLDOUT)],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("training", result.stderr)
                    self.assertEqual(result.stdout, "")
