# ONNX Runtime CPU inference benchmark

Generate a matched pair of FP32 and static INT8 models and run them with ONNX Runtime's CPU execution provider.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[onnx]'
edge-perception-onnx --warmup 36 --repeats 600 --threads 1
python -m unittest -v
```

The optional extra pins NumPy 2.2.6, ONNX 1.18.0, and ONNX Runtime 1.22.1. The commands above were tested with Python 3.12 on Linux x86-64. The camera replay and timestamp alignment commands use the standard library.

## Method

- A generated three-layer convolution stack uses ReLU and global average pooling to map one 96 × 96 grayscale image to 32 untrained features. The weights and images with randomly placed rectangles use fixed seeds. Weights, model files, and fixtures are generated locally.
- Static MinMax calibration uses 16 synthetic images from seed 225. Timing and output comparison use 12 separately generated images from seed 315. The benchmark uses signed activations and per-channel signed weights in QDQ format, following [ONNX Runtime's quantization guidance](https://onnxruntime.ai/docs/performance/model-optimizations/quantization.html).
- Both sessions use `CPUExecutionProvider`, sequential execution, one inter-op thread and the selected number of intra-op threads. Each model gets 36 untimed warmup calls and 600 timed calls by default. Each pair uses the same already-prepared input and alternates which model runs first.
- A monotonic clock surrounds `InferenceSession.run` and includes Python dispatch and output allocation. Model generation, calibration, session setup, warmup, and output error calculations are outside the timed region. p50 and p95 use nearest ranks.
- The report counts operators in each serialized graph and in each CPU-optimized graph, including quantize/dequantize nodes and fused quantized convolution. Model sizes are byte counts of the portable ONNX files before session optimization. Models and the hardware-specific inspection graphs live in a temporary directory.

## Measured on 25 December 2026

Three consecutive installed CLI runs on a Linux x86-64 cloud host reporting an AMD EPYC 7763, Python 3.12.16, and the pinned dependencies above. Each session used one intra-op thread.

| Run | FP32 p50 | FP32 p95 | INT8 p50 | INT8 p95 |
| --- | ---: | ---: | ---: | ---: |
| 1 | 0.1947 ms | 0.3555 ms | 0.2226 ms | 0.3878 ms |
| 2 | 0.2087 ms | 0.4123 ms | 0.2479 ms | 0.4832 ms |
| 3 | 0.2093 ms | 0.4421 ms | 0.2345 ms | 0.4832 ms |

The INT8 model was **17,977 bytes**, down **68.3%** from **56,723 bytes** for FP32. INT8 p50 was 12–19% slower and p95 was 9–17% slower across these runs. The optimized INT8 CPU graph had three `QLinearConv` nodes and also retained quantize, dequantize, and layout conversion operations. The benchmark does not attribute the timing difference to individual operators.

Across 384 held-out feature values, INT8 versus FP32 mean absolute error was **0.0003271** and maximum absolute error was **0.0033660** in feature units. These numbers measure numerical agreement on generated input, with no task labels or accuracy metric. Latency varies with scheduler load and CPU kernels. The experiment covers this synthetic CNN on the CPU above. Real camera inputs, Jetson, and production models were outside the experiment.
