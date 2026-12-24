"""Compare generated FP32 and static INT8 convolution models on ONNX Runtime CPU."""

import argparse
from collections import Counter
from itertools import cycle
import json
from pathlib import Path
import platform
from tempfile import TemporaryDirectory
from time import perf_counter_ns

try:
    import numpy as np
    import onnx
    from onnx import TensorProto, helper, numpy_helper
    import onnxruntime as ort
    from onnxruntime.quantization import (
        CalibrationDataReader, CalibrationMethod, QuantFormat, QuantType,
        quant_pre_process, quantize_static,
    )
except ModuleNotFoundError as error:
    OPTIONAL_IMPORT_ERROR = str(error)
else:
    OPTIONAL_IMPORT_ERROR = None


CPU_PROVIDER = "CPUExecutionProvider"
INPUT_NAME = "image"
INPUT_SHAPE = (1, 1, 96, 96)
CALIBRATION_COUNT = 16
EVALUATION_COUNT = 12
CALIBRATION_SEED = 225
EVALUATION_SEED = 315
WEIGHT_SEED = 1109


def image_feeds(seed, count):
    """Create noisy grayscale patches with a bright rectangle in each patch."""
    rng = np.random.default_rng(seed)
    feeds = []
    for _ in range(count):
        image = rng.normal(0.12, 0.04, INPUT_SHAPE).astype(np.float32)
        top, left = rng.integers(0, 64, size=2)
        height, width = rng.integers(8, 33, size=2)
        image[:, :, top:top + height, left:left + width] += rng.uniform(0.45, 0.8)
        np.clip(image, 0, 1, out=image)
        feeds.append({INPUT_NAME: image})
    return feeds


def build_fp32(path):
    rng = np.random.default_rng(WEIGHT_SEED)
    nodes, weights = [], []
    previous = INPUT_NAME
    for i, (channels_in, channels_out, stride) in enumerate([(1, 16, 2), (16, 32, 2), (32, 32, 1)]):
        shape = (channels_out, channels_in, 3, 3)
        values = rng.normal(0, 1 / (channels_in * 9) ** 0.5, shape).astype(np.float32)
        weight = f"weight_{i}"
        conv = f"conv_{i}"
        activation = f"relu_{i}"
        weights.append(numpy_helper.from_array(values, weight))
        nodes.append(helper.make_node(
            "Conv", [previous, weight], [conv], name=conv,
            pads=[1, 1, 1, 1], strides=[stride, stride],
        ))
        nodes.append(helper.make_node("Relu", [conv], [activation], name=activation))
        previous = activation
    nodes.append(helper.make_node("GlobalAveragePool", [previous], ["features"], name="pool"))
    graph = helper.make_graph(
        nodes, "generated_patch_features",
        [helper.make_tensor_value_info(INPUT_NAME, TensorProto.FLOAT, INPUT_SHAPE)],
        [helper.make_tensor_value_info("features", TensorProto.FLOAT, (1, 32, 1, 1))],
        initializer=weights,
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)], ir_version=10)
    onnx.checker.check_model(model)
    onnx.save(model, path)


def quantize(fp32_path, int8_path, calibration):
    class Reader(CalibrationDataReader):
        def __init__(self):
            self.feeds = iter(calibration)

        def get_next(self):
            return next(self.feeds, None)

    quantize_static(
        fp32_path, int8_path, Reader(), quant_format=QuantFormat.QDQ,
        activation_type=QuantType.QInt8, weight_type=QuantType.QInt8, per_channel=True,
        calibrate_method=CalibrationMethod.MinMax, op_types_to_quantize=["Conv"],
        calibration_providers=[CPU_PROVIDER],
    )
    onnx.checker.check_model(str(int8_path))


def graph_counts(path):
    model = onnx.load(path)
    return dict(sorted(Counter(node.op_type for node in model.graph.node).items()))


def cpu_session(path, optimized_path, threads):
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.optimized_model_filepath = str(optimized_path)
    session = ort.InferenceSession(str(path), options, providers=[CPU_PROVIDER])
    if session.get_providers() != [CPU_PROVIDER]:
        raise RuntimeError("unexpected execution provider")
    return session


def percentile_ms(samples_ns, percentile):
    values = sorted(samples_ns)
    return values[(len(values) * percentile - 1) // 100] / 1_000_000


def measure(sessions, feeds, warmup, repeats):
    """Alternate model order for each pair of calls on the same input."""
    timings = {name: [] for name in sessions}
    names = tuple(sessions)
    for i, feed in zip(range(warmup + repeats), cycle(feeds)):
        order = names if i % 2 == 0 else reversed(names)
        for name in order:
            run = sessions[name].run
            if i < warmup:
                run(None, feed)
                continue
            start = perf_counter_ns()
            outputs = run(None, feed)
            end = perf_counter_ns()
            del outputs
            timings[name].append(end - start)
    return {
        name: {"p50_ms": percentile_ms(samples, 50), "p95_ms": percentile_ms(samples, 95)}
        for name, samples in timings.items()
    }


def output_error(sessions, evaluation):
    differences = []
    for feed in evaluation:
        expected = sessions["fp32"].run(None, feed)[0]
        quantized = sessions["int8"].run(None, feed)[0]
        if expected.shape != quantized.shape:
            raise RuntimeError("FP32 and INT8 output shapes differ")
        differences.append(np.abs(quantized.astype(np.float64) - expected))
    errors = np.concatenate([sample.ravel() for sample in differences])
    if not np.isfinite(errors).all():
        raise RuntimeError("nonfinite model output")
    return {
        "elements": int(errors.size),
        "mean_absolute": float(errors.mean()),
        "max_absolute": float(errors.max()),
    }


def benchmark(warmup, repeats, threads):
    calibration = image_feeds(CALIBRATION_SEED, CALIBRATION_COUNT)
    evaluation = image_feeds(EVALUATION_SEED, EVALUATION_COUNT)
    with TemporaryDirectory(prefix="edge-perception-onnx-") as directory:
        root = Path(directory)
        original = root / "original.onnx"
        paths = {"fp32": root / "fp32.onnx", "int8": root / "int8.onnx"}
        build_fp32(original)
        quant_pre_process(original, paths["fp32"], skip_optimization=True)
        quantize(paths["fp32"], paths["int8"], calibration)

        qdq = graph_counts(paths["int8"])
        if not (qdq.get("QuantizeLinear") and qdq.get("DequantizeLinear")):
            raise RuntimeError("INT8 model does not contain expected QDQ operators")
        model_reports, sessions = {}, {}
        for name, path in paths.items():
            optimized = root / f"{name}-cpu.onnx"
            sessions[name] = cpu_session(path, optimized, threads)
            model_reports[name] = {
                "model_bytes": path.stat().st_size,
                "saved_graph_ops": graph_counts(path),
                "optimized_cpu_graph_ops": graph_counts(optimized),
            }
        int8_ops = model_reports["int8"]["optimized_cpu_graph_ops"]
        if not (int8_ops.get("QLinearConv") or int8_ops.get("ConvInteger")):
            raise RuntimeError("optimized CPU graph contains no quantized convolution")

        for name, latency in measure(sessions, evaluation, warmup, repeats).items():
            model_reports[name].update(latency)
        errors = output_error(sessions, evaluation)

    return {
        "schema": 1,
        "environment": {
            "system": platform.system(), "machine": platform.machine(),
            "python": platform.python_version(), "numpy": np.__version__,
            "onnx": onnx.__version__, "onnxruntime": ort.__version__,
        },
        "provider": CPU_PROVIDER,
        "settings": {
            "input_shape": INPUT_SHAPE, "warmup_per_model": warmup,
            "repeats_per_model": repeats, "intra_op_threads": threads,
            "inter_op_threads": 1, "execution_mode": "ORT_SEQUENTIAL",
            "calibration_count": CALIBRATION_COUNT, "calibration_seed": CALIBRATION_SEED,
            "evaluation_count": EVALUATION_COUNT, "evaluation_seed": EVALUATION_SEED,
        },
        "models": model_reports,
        "output_error": errors,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmup", type=int, default=36, help="untimed calls per model")
    parser.add_argument("--repeats", type=int, default=600, help="timed calls per model")
    parser.add_argument("--threads", type=int, default=1, help="intra-op CPU threads per session")
    args = parser.parse_args()
    if args.warmup < 0 or args.repeats < 1 or args.threads < 1:
        parser.error("warmup must be nonnegative, repeats and threads must be positive")
    if OPTIONAL_IMPORT_ERROR:
        parser.error(f'{OPTIONAL_IMPORT_ERROR}. Install with python -m pip install -e ".[onnx]"')
    try:
        report = benchmark(**vars(args))
    except RuntimeError as error:
        parser.exit(1, f"benchmark failed: {error}\n")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
