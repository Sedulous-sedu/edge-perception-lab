"""Check the benchmark report and measurement protocol without speed assertions."""

from itertools import count
import json
import subprocess
import sys
import unittest
from unittest.mock import patch

import onnx_benchmark as bench


class ProtocolTests(unittest.TestCase):
    def test_nearest_rank(self):
        self.assertEqual(bench.percentile_ms(range(100, 0, -1), 50), 0.000050)
        self.assertEqual(bench.percentile_ms(range(100, 0, -1), 95), 0.000095)

    def test_measure_uses_equal_calls_and_alternates_order(self):
        calls = []

        class Session:
            def __init__(self, name):
                self.name = name

            def run(self, outputs, feed):
                calls.append((self.name, feed))
                return []

        sessions = {name: Session(name) for name in ("fp32", "int8")}
        with patch.object(bench, "perf_counter_ns", side_effect=count(step=2_000_000)) as clock:
            report = bench.measure(sessions, ["a", "b", "c"], warmup=1, repeats=2)
        self.assertEqual(calls, [
            ("fp32", "a"), ("int8", "a"), ("int8", "b"), ("fp32", "b"),
            ("fp32", "c"), ("int8", "c"),
        ])
        self.assertEqual(clock.call_count, 8)  # No clock reads for warmup.
        self.assertEqual(report, {name: {"p50_ms": 2, "p95_ms": 2} for name in sessions})

    def test_invalid_cli_arguments(self):
        result = subprocess.run(
            [sys.executable, "onnx_benchmark.py", "--repeats", "0"],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("repeats and threads must be positive", result.stderr)


@unittest.skipIf(bench.OPTIONAL_IMPORT_ERROR, "optional ONNX dependencies are not installed")
class OnnxIntegrationTests(unittest.TestCase):
    def test_separate_reproducible_fixture_sets(self):
        calibration = bench.image_feeds(bench.CALIBRATION_SEED, 2)
        evaluation = bench.image_feeds(bench.EVALUATION_SEED, 2)
        names = bench.INPUT_NAME
        for expected, repeat in zip(evaluation, bench.image_feeds(bench.EVALUATION_SEED, 2)):
            bench.np.testing.assert_array_equal(expected[names], repeat[names])
        for left in calibration:
            for right in evaluation:
                self.assertFalse(bench.np.array_equal(left[names], right[names]))

    def test_cli_runs_quantized_convolution_and_compares_outputs(self):
        result = subprocess.run(
            [sys.executable, "onnx_benchmark.py", "--warmup", "2", "--repeats", "3"],
            capture_output=True, text=True, check=True,
        )
        report = json.loads(result.stdout)
        self.assertEqual(report["provider"], "CPUExecutionProvider")
        self.assertEqual(report["settings"]["repeats_per_model"], 3)
        self.assertEqual(report["settings"]["intra_op_threads"], 1)
        fp32, int8 = (report["models"][name] for name in ("fp32", "int8"))
        self.assertEqual(fp32["saved_graph_ops"]["Conv"], 3)
        self.assertIn("QuantizeLinear", int8["saved_graph_ops"])
        self.assertIn("DequantizeLinear", int8["saved_graph_ops"])
        self.assertTrue({"QLinearConv", "ConvInteger"} & int8["optimized_cpu_graph_ops"].keys())
        self.assertLess(int8["model_bytes"], fp32["model_bytes"])
        error = report["output_error"]
        self.assertEqual(error["elements"], 12 * 32)
        self.assertLessEqual(0, error["mean_absolute"])
        self.assertLessEqual(error["mean_absolute"], error["max_absolute"])
        self.assertLess(error["max_absolute"], 0.05)
