# Edge Perception Lab

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/core%20dependencies-stdlib%20only-2EA44F)
![License](https://img.shields.io/badge/license-MIT-blue)
![Schema](https://img.shields.io/badge/report%20schema-v2-6E40C9)

**Can a vision loop keep up with its input?**  
Edge Perception Lab is a zero-dependency, deterministic Python benchmark that replays a synthetic `mono8` video stream at a fixed cadence and cleanly attributes every millisecond of frame latency across **queueing backlog**, **OS scheduler jitter**, **detector compute**, and **stage blocking delay** — with selectable backpressure policies and exact correctness checks.

---

## Why This Exists

When a perception pipeline falls behind its camera rate, a single "latency" number hides the real root cause. A steady `15 ms` stage running at `100 fps` (`10 ms` budget) does not just add `5 ms` of latency — in a naive FIFO loop, **every frame arrives later than the last**, causing frame age to grow linearly without bound while service time looks completely flat.

Edge Perception Lab makes that distinction measurable, reproducible, and easy to explain:

- **Zero external dependencies** — runs anywhere with Python 3.10+.
- **Exact latency attribution** — separates `queue_ms` (backlog) from `jitter_ms` (OS wakeup overshoot), and `detect_ms` from `delay_actual_ms`.
- **Policy comparison out of the box** — benchmark `fifo`, `latest` (drop-oldest), `drop-newest`, and `skip-late` on the exact same workload.
- **~20× faster stdlib detector** — C-accelerated `bytes.translate` + `bytes.find` run-length centroid with exact mathematical parity to the reference pixel loop.
- **Trace export & diffing** — export per-frame CSV/JSONL traces or compare two saved JSON reports directly via `--compare`.

---

## Quick Start

Run from the repository root with Python 3.10+:

```sh
# 1. Default run: 120 frames at 30 fps (FIFO, fast detector)
python3 replay.py

# 2. Overload demo: 10 ms frame budget with 15 ms blocking stage
python3 replay.py --frames 20 --fps 100 --delay-ms 15 --out slow_fifo.json
python3 replay.py --frames 20 --fps 100 --delay-ms 15 --policy latest --out slow_latest.json

# 3. Compare two runs side-by-side
python3 replay.py --compare slow_fifo.json slow_latest.json

# 4. Export per-frame latency trace for plotting drift/backlog
python3 replay.py --frames 60 --fps 100 --delay-ms 15 --csv trace.csv

# 5. Run the unit test suite
python3 -m unittest -v
```

> **Windows note:** If `python3` is not on your `PATH`, use `python` or `py -3`. On Windows, `time.sleep` overshoot depends on the OS timer resolution and is isolated inside `jitter_ms` and `delay_actual_ms`.

---

## Camera and IMU Timestamp Replay

Use the standalone alignment benchmark to see how a shorter wait window changes which synthetic camera samples can be paired with IMU samples.

```sh
python3 timestamp_alignment.py
python3 timestamp_alignment.py --wait-ms 5
```

The default run pairs 4 of 6 camera samples with 1 ms p95 absolute skew. A 5 ms wait pairs 3 of 6. See the [alignment policy and reproducible JSON report](docs/timestamp-alignment.md). For recorded timestamps, see [offline DAVIS import](docs/timestamp-alignment.md#recorded-timestamps-from-uzh-rpg-davis). Use the [ROS 2 Jazzy bridge](docs/rosbag-alignment.md) for local rosbag2 recordings.

The recorded [Málaga PARKING-0L case study](docs/malaga-parking-0l-case-study.md) found 11 of 37 matches at a 0 ms wait and 23 of 37 at 4 ms in one five-second MCAP slice. The sweep measures offline pairing on recorded timestamps.

---

## Clock Calibration with Paired Anchors

Estimate an offline source-to-reference clock map from known anchor pairs with `edge-perception-clock-calibrate`. The [generated experiment](docs/clock-calibration.md) keeps holdout anchors separate and reports the error against a stated tolerance.

---

## Batch rosbag QA

Run `edge-perception-rosbag-batch sessions.json > qa.json` from a ROS 2 Jazzy environment. The report keeps each session's status and full analysis, including failed budgets. See the [manifest and generated-session demo](docs/rosbag-batch.md). Use `edge-perception-rosbag-compare baseline.json current.json` to [check saved reports for regressions](docs/rosbag-batch.md#compare-saved-batch-reports). Use the [integrity bundle](docs/rosbag-batch.md#record-and-verify-a-comparison-bundle) to verify the comparison later.

---

## ONNX Runtime CPU Benchmark

An optional `onnx` extra compares locally generated FP32 and static INT8 convolution models on the CPU. The [benchmark guide](docs/onnx-cpu-benchmark.md) includes the command, measured latency and output error, and graph verification.

---

## Architecture

```mermaid
flowchart LR
    subgraph Prep["Before Timing (Excluded from Clock)"]
        A["fixture(i)\nDeterministic mono8 frames\n(up to 120 buffered)"] --> B["Warmup Call\nPrime detector once"]
    end

    subgraph Loop["Monotonic Pacing Loop (origin = clock())"]
        B --> C["Policy Selector\nfifo | latest | drop-newest | skip-late"]
        C -->|dropped| D["dropped_frames++"]
        C -->|selected frame i| E["Wait until due_i\n(retry on early wake)"]
        E --> F["Detector Stage\nfast (LUT+find) or naive"]
        F --> G["Optional Stage Load\n--delay-ms (sleep)\n--cpu-load-ms (spin)"]
        G --> H["Timing Attribution\nqueue | jitter | detect | delay\nage | tardiness | misses"]
    end

    subgraph Out["Post-Run Reporting"]
        H --> I["JSON Report (schema: 2)\np50 / p95 / p99 / p100\nmin / mean / stddev"]
        H --> J["Optional Traces\n--csv | --jsonl | --include-samples"]
        I --> K["--compare A B\nRegression / Policy Deltas"]
    end
```

### Synthetic Scene

Each frame is a `320×180` (`57,600`-byte, configurable) 8-bit grayscale image:
- **Background:** repeating intensity ramp `0..127` (always below the default threshold `200`, never false-triggers).
- **Target:** a `9×9` bright square (`240`) shifting `+7 px` horizontally and `+3 px` vertically per frame with independent modulo wrap.
- **Ground truth:** exact analytical center `(x + (s - 1) / 2, y + (s - 1) / 2)`, verified after timing so checking never distorts latency.
- **Looping:** runs longer than 120 frames reuse the prebuilt clip in order without allocation jitter.

---

## Frame Latency Anatomy

Every processed frame records five monotonic timestamps (`origin`-anchored nanoseconds):

```text
  due_i                  prev_end        start      after_detect       end         deadline (due_{i+1})
    |-----------------------|--------------|-------------|--------------|---------------|
    |<------ queue_ms ----->|<- jitter_ms->|<-detect_ms->|<-delay_act.->|
    |<------------- wait_ms -------------->|<------- service_ms ------->|
    |<---------------------------- age_ms ----------------------------->|
                                                                        |<tardiness_ms->| (if end > deadline)
```

Exact per-frame identities (guaranteed on every sample):

- `wait_ms` = `queue_ms + jitter_ms`
- `service_ms` = `detect_ms + delay_actual_ms`
- `age_ms` = `wait_ms + service_ms`
- `tardiness_ms` = `max(0, end - due_{i+1})`

> **Why percentiles don't add up:** Aggregate `p95(age_ms)` need not equal `p95(wait_ms) + p95(service_ms)` because the slowest wait and slowest service often occur on different frames. Use `--csv` or `--jsonl` to inspect per-frame attribution.

### What Each Metric Tells You

| Metric | Root Cause When High |
| --- | --- |
| `queue_ms` | **Overload / backlog.** Consumer was still busy with the previous frame (`prev_end > due_i`). Fix by speeding up the stage, lowering FPS, or switching away from `fifo`. |
| `jitter_ms` | **Scheduler / timer noise.** Consumer was idle waiting for `due_i`, but the OS woke it late. Fix with OS timer tuning, CPU pinning, or real-time priority. |
| `detect_ms` | **Compute cost.** Time spent purely inside the centroid detector. |
| `delay_actual_ms` | **Blocking / load cost.** Actual elapsed time of `--delay-ms` sleep plus `--cpu-load-ms` spin (includes sleep overshoot). |
| `age_ms` | **End-to-end staleness.** How old the frame was when results finally became available. |
| `tardiness_ms` | **Deadline overrun.** How far past `due_{i+1}` the frame completed. |
| `utilization` | `mean(service_ms) / period_ms`. Above `1.0` means the pipeline cannot keep up without dropping frames. |

---

## Backpressure Policies Under Overload

Consider **20 frames at 100 fps** (`10 ms` period) with a **`15 ms` stage delay** (`utilization ≈ 1.55`):

```text
Time (ms):  0    10   20   30   40   50   60
Arrivals:   F0   F1   F2   F3   F4   F5   F6

fifo        [==F0==][==F1==][==F2==][==F3==]...    (never drops -> queue grows every frame)
latest      [==F0==][==F1==][==F3==][==F5==]...    (drops stale F2, F4 -> age stays bounded)
drop-newest [==F0==]        [==F2==]        ...    (drops F1, F3 arriving while busy -> queue = 0)
skip-late   [==F0==][==F1==][==F3==][==F5==]...    (skips frames already past their deadline)
```

### Measured Comparison (Python 3.13, Windows AMD64)

Exact command: `replay.py --frames 20 --fps 100 --delay-ms 15 --policy <POLICY>`

| Policy | Processed | Dropped | Misses | Achieved FPS | `queue_ms` p100 | `jitter_ms` p50 | `age_ms` p50 | `age_ms` p100 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fifo` | 20 | 0 | 20 | 63.92 | **107.01 ms** | 0.023 ms | 66.04 ms | **122.87 ms** |
| `latest` | 14 | 6 | 14 | **64.96** | 9.93 ms | 0.020 ms | 19.93 ms | 25.50 ms |
| `drop-newest` | 10 | 10 | 10 | 50.94 | **0.00 ms** | 0.389 ms | **16.03 ms** | **16.37 ms** |
| `skip-late` | 13 | 7 | 13 | 64.33 | 9.77 ms | 0.024 ms | 21.09 ms | 25.46 ms |

```mermaid
xychart-beta
    title "Max Frame Age (age_ms p100) Under 15 ms Delay @ 100 fps"
    x-axis ["fifo", "latest", "skip-late", "drop-newest"]
    y-axis "Milliseconds (lower is fresher)" 0 --> 130
    bar [122.87, 25.50, 25.46, 16.37]
```

**Takeaway:**
- Use **`fifo`** when every frame must be processed (e.g., offline analytics, recording).
- Use **`latest`** (drop-oldest) for real-time control/robotics — it keeps frame age bounded (`−97 ms` vs `fifo`) while preserving peak throughput (`64.96 fps`).
- Use **`drop-newest`** when zero queueing delay (`queue_ms == 0`) matters more than throughput.
- Use **`skip-late`** when frames past their deadline carry no value.

---

## Detector Optimization (`fast` vs `naive`)

The default `centroid_fast()` avoids iterating over all `57,600` bytes in Python bytecode:

```mermaid
flowchart LR
    subgraph Naive["naive: Pure-Python Loop"]
        N1["for offset, value in enumerate(pixels)\n57,600 Python iterations/frame"] --> N2["if value >= threshold:\naccumulate sx, sy, count"]
    end

    subgraph Fast["fast: C-Accelerated Run-Length Scan"]
        F1["bytes.translate(lut)\n1 single C pass over buffer"] --> F2["bytes.find(0x01 / 0x00)\nOnly ~9 bright runs/frame"] --> F3["Closed-form row sum\nn * (2*col + n - 1) // 2"]
    end
```

### Measured Speedup (`320×180`, 120 frames @ 100 fps, Python 3.13, Windows AMD64)

| Detector | `min` | `p50` | `mean` | `p95` | `p100` | Centroid Errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive` (Python loop) | `1.397 ms` | `2.009 ms` | `2.114 ms` | `3.081 ms` | `3.990 ms` | `0` |
| `fast` (`translate` + `find`) | `0.029 ms` | `0.101 ms` | `0.106 ms` | `0.171 ms` | `0.234 ms` | `0` |
| **Speedup** | **~48×** | **~20×** | **~20×** | **~18×** | **~17×** | Exact parity |

Verified mathematically identical across all 120 clip frames, row-boundary wrapping runs, scattered clusters, empty frames, `threshold=0`, and arbitrary non-multiple-of-128 resolutions.

---

## CLI Reference

| Flag | Default | Description |
| --- | --- | --- |
| `--frames` | `120` | Number of scheduled frames (`1..100000`) |
| `--fps` | `30` | Target frame rate, int or float (`1..1000`, e.g. `29.97`) |
| `--delay-ms` | `0` | Extra `time.sleep` per frame (`0..1000`, simulates blocking I/O) |
| `--cpu-load-ms` | `0` | Extra busy-wait per frame (`0..1000`, simulates CPU-bound work) |
| `--policy` | `fifo` | Backpressure policy: `fifo`, `latest`, `drop-newest`, `skip-late` |
| `--detector` | `fast` | Detector implementation: `fast` or `naive` |
| `--width`, `--height` | `320`, `180` | Frame dimensions in pixels |
| `--threshold` | `200` | Brightness threshold (`0..255`) |
| `--square-size` | `9` | Side length of the moving bright square |
| `--tolerance` | `0.0` | Allowed absolute centroid error before counting a mismatch |
| `--include-samples` | off | Embed per-frame timing rows inside the JSON report |
| `--csv PATH` | — | Write per-frame trace rows to CSV |
| `--jsonl PATH` | — | Write per-frame trace rows to JSONL |
| `--out PATH` | stdout | Write JSON report (or comparison output) to file |
| `--compare A B [--json]` | — | Diff two saved JSON reports (table or JSON) |

**Exit codes:** `0` = valid run with zero centroid errors (even when deadlines are missed or frames dropped), `1` = centroid mismatch detected, `2` = invalid arguments.

---

## Sample Report (`schema: 2`)

```json
{
  "schema": 2,
  "frames": 20,
  "processed_frames": 14,
  "dropped_frames": 6,
  "fps": 100,
  "period_ms": 10.0,
  "achieved_fps": 64.96,
  "elapsed_ms": 215.5,
  "utilization": 1.54,
  "delay_ms": 15,
  "cpu_load_ms": 0,
  "policy": "latest",
  "detector": "fast",
  "width": 320,
  "height": 180,
  "threshold": 200,
  "deadline_misses": 14,
  "miss_rate": 1.0,
  "max_consecutive_misses": 14,
  "centroid_errors": 0,
  "wait_ms": { "p50": 4.91, "p95": 9.91, "p99": 9.95, "p100": 9.95, "min": 0.01, "mean": 4.82, "stddev": 3.41 },
  "queue_ms": { "p50": 4.89, "p95": 9.89, "p99": 9.93, "p100": 9.93, "min": 0.0, "mean": 4.80, "stddev": 3.40 },
  "jitter_ms": { "p50": 0.02, "p95": 0.05, "p99": 0.06, "p100": 0.06, "min": 0.0, "mean": 0.02, "stddev": 0.01 },
  "detect_ms": { "p50": 0.10, "p95": 0.17, "p99": 0.23, "p100": 0.23, "min": 0.03, "mean": 0.11, "stddev": 0.04 },
  "service_ms": { "p50": 15.32, "p95": 16.01, "p99": 16.12, "p100": 16.12, "min": 15.10, "mean": 15.40, "stddev": 0.28 },
  "age_ms": { "p50": 19.93, "p95": 25.10, "p99": 25.50, "p100": 25.50, "min": 15.12, "mean": 20.22, "stddev": 3.44 },
  "tardiness_ms": { "p50": 9.93, "p95": 15.10, "p99": 15.50, "p100": 15.50, "min": 5.12, "mean": 10.22, "stddev": 3.44 }
}
```
*(Illustrative structure; exact timings depend on OS, CPU load, and timer resolution.)*

---

## Comparison Output Example

```text
$ python3 replay.py --compare slow_fifo.json slow_latest.json
Policy:   fifo -> latest
Detector: fast -> fast
Misses Δ: -7 | Drops Δ: +7 | Errors Δ: +0 | Achieved FPS Δ: +0.80

Metric            p50 Δ      p95 Δ      p99 Δ     p100 Δ
--------------------------------------------------------
wait_ms        -49.679   -103.603   -109.996   -109.996
queue_ms       -49.680   -103.591   -109.992   -109.992
jitter_ms       +0.000     +0.003     -0.008     -0.008
detect_ms       -0.103     -0.484     -0.836     -0.836
service_ms      +0.102     -0.766     -0.927     -0.927
age_ms         -49.844   -104.060   -111.153   -111.153
```

---

## Packaging & Tests

Install locally as an editable CLI (`edge-perception-replay`):

```sh
pip install -e .
edge-perception-replay --frames 30 --fps 60
```

CI runs `python -m unittest -v` and a CLI smoke test on **Ubuntu & Windows** across Python **3.10, 3.12, and 3.13** via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

---

## Scope & Limitations

This benchmark intentionally models a simple, deterministic synthetic scene to isolate **scheduling, queueing, and latency attribution**. It cannot establish real camera capture latency, ISP/DMA overhead, general computer vision accuracy, or ROS 2 / middleware transport performance. Always compare multiple runs at identical settings and system load.

---

## License

MIT License — see [LICENSE](LICENSE).
