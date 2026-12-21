"""Paced mono8 replay benchmark with configurable queue policies and metrics."""
from __future__ import annotations

import argparse
import csv
import functools
import json
import math
import platform
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

WIDTH, HEIGHT = 320, 180
THRESHOLD = 200
SQUARE_SIZE = 9
BRIGHTNESS = 240
CLIP_LIMIT = 120
SECOND = 10**9
POLICIES = ("fifo", "latest", "drop-newest", "skip-late")
DETECTORS = ("fast", "naive")
_RAMP_128 = bytes(range(128))


@functools.lru_cache(maxsize=16)
def _threshold_lut(threshold: int) -> bytes:
    if not 0 <= threshold <= 255:
        raise ValueError(f"threshold must be in 0..255, got {threshold}")
    return bytes(threshold) + b"\x01" * (256 - threshold)


def _due_ns(origin: int, index: int, fps: int | float) -> int:
    if isinstance(fps, int) or fps.is_integer():
        return origin + (index * SECOND) // int(fps)
    return origin + round(index * SECOND / fps)


def fixture(
    i: int,
    width: int = WIDTH,
    height: int = HEIGHT,
    square_size: int = SQUARE_SIZE,
    brightness: int = BRIGHTNESS,
) -> tuple[bytes, tuple[float, float]]:
    """Generate a deterministic mono8 frame containing one moving bright square."""
    if width < 1 or height < 1:
        raise ValueError("width and height must be positive")
    if not 1 <= square_size <= min(width, height):
        raise ValueError("square_size must be in 1..min(width, height)")
    if not 0 <= brightness <= 255:
        raise ValueError("brightness must be in 0..255")

    max_x = max(1, width - square_size + 1)
    max_y = max(1, height - square_size + 1)
    x = (7 * i) % max_x
    y = (3 * i) % max_y

    total = width * height
    reps, rem = divmod(total, 128)
    pixels = bytearray(_RAMP_128 * reps)
    if rem:
        pixels.extend(_RAMP_128[:rem])

    row_patch = bytes([brightness]) * square_size
    for row in range(y, y + square_size):
        start = row * width + x
        pixels[start : start + square_size] = row_patch

    offset = (square_size - 1) / 2
    return bytes(pixels), (x + offset, y + offset)


def centroid_naive(
    pixels: bytes | bytearray | memoryview,
    width: int = WIDTH,
    threshold: int = THRESHOLD,
) -> tuple[float, float] | None:
    """Reference pure-Python pixel-by-pixel centroid detector."""
    if width < 1:
        raise ValueError("width must be positive")
    sx = sy = count = 0
    for offset, value in enumerate(pixels):
        if value >= threshold:
            row, col = divmod(offset, width)
            sx += col
            sy += row
            count += 1
    return (sx / count, sy / count) if count else None


def centroid_fast(
    pixels: bytes | bytearray | memoryview,
    width: int = WIDTH,
    threshold: int = THRESHOLD,
) -> tuple[float, float] | None:
    """C-accelerated translate+find run-length centroid detector (stdlib only)."""
    if width < 1:
        raise ValueError("width must be positive")
    if threshold == 0:
        total = len(pixels)
        if not total:
            return None
        full_rows, rem = divmod(total, width)
        sx = full_rows * width * (width - 1) // 2 + rem * (rem - 1) // 2
        sy = width * full_rows * (full_rows - 1) // 2 + rem * full_rows
        return (sx / total, sy / total)

    if isinstance(pixels, memoryview):
        pixels = pixels.tobytes()
    mask = pixels.translate(_threshold_lut(threshold))
    find = mask.find
    total_len = len(mask)

    sx = sy = count = 0
    pos = find(b"\x01", 0)
    while pos != -1:
        end = find(b"\x00", pos + 1)
        if end == -1:
            end = total_len
        row, col = divmod(pos, width)
        while pos < end:
            seg_len = min(end - pos, width - col)
            sx += seg_len * (2 * col + seg_len - 1) // 2
            sy += seg_len * row
            count += seg_len
            pos += seg_len
            row += 1
            col = 0
        pos = find(b"\x01", end + 1)
    return (sx / count, sy / count) if count else None


def centroid(
    pixels: bytes | bytearray | memoryview,
    width: int = WIDTH,
    threshold: int = THRESHOLD,
) -> tuple[float, float] | None:
    """Default centroid detector (fast stdlib implementation)."""
    return centroid_fast(pixels, width=width, threshold=threshold)


def _get_detector(name: str) -> Callable[[bytes, int, int], tuple[float, float] | None]:
    if name == "fast":
        return centroid_fast
    if name == "naive":
        return centroid_naive
    raise ValueError(f"unknown detector {name!r}; expected one of {DETECTORS}")


def _centroid_matches(
    detected: tuple[float, float] | None,
    expected: tuple[float, float] | None,
    tolerance: float,
) -> bool:
    if detected is None or expected is None:
        return detected is expected
    if tolerance == 0.0:
        return detected == expected
    return (
        math.isclose(detected[0], expected[0], abs_tol=tolerance)
        and math.isclose(detected[1], expected[1], abs_tol=tolerance)
    )


def summary(samples: Sequence[int] | Iterable[int]) -> dict[str, float]:
    """Compute nearest-rank percentiles and summary statistics in milliseconds."""
    ordered = sorted(samples)
    n = len(ordered)
    if n == 0:
        raise ValueError("samples must not be empty")
    result = {
        f"p{p}": ordered[(n * p - 1) // 100] / 1e6
        for p in (50, 95, 99, 100)
    }
    mean_ns = sum(ordered) / n
    var_ns = sum((x - mean_ns) ** 2 for x in ordered) / n
    result["min"] = ordered[0] / 1e6
    result["mean"] = mean_ns / 1e6
    result["stddev"] = math.sqrt(var_ns) / 1e6
    return result


def _spin_wait(duration_ns: int, clock: Callable[[], int]) -> None:
    target = clock() + duration_ns
    while clock() < target:
        pass


def _next_frame_index(
    policy: str,
    next_idx: int,
    frames: int,
    origin: int,
    fps: int | float,
    prev_end: int,
) -> tuple[int | None, int]:
    """Select the next frame index to process and return (index, dropped_count)."""
    if policy == "fifo":
        return (next_idx if next_idx < frames else None), 0

    dropped = 0
    if policy == "latest":
        due_next = _due_ns(origin, next_idx, fps)
        if due_next > prev_end:
            return next_idx, 0
        # All frames with due <= prev_end are already queued; keep only the newest.
        while next_idx + 1 < frames and _due_ns(origin, next_idx + 1, fps) <= prev_end:
            next_idx += 1
            dropped += 1
        return next_idx, dropped

    if policy == "drop-newest":
        while next_idx < frames and _due_ns(origin, next_idx, fps) < prev_end:
            next_idx += 1
            dropped += 1
        return (next_idx if next_idx < frames else None), dropped

    if policy == "skip-late":
        while next_idx < frames and prev_end > _due_ns(origin, next_idx + 1, fps):
            next_idx += 1
            dropped += 1
        return (next_idx if next_idx < frames else None), dropped

    raise ValueError(f"unknown policy {policy!r}; expected one of {POLICIES}")


def replay(
    frames: int,
    fps: int | float,
    delay_ms: int | float = 0,
    clock: Callable[[], int] = time.perf_counter_ns,
    sleep: Callable[[float], None] = time.sleep,
    *,
    policy: str = "fifo",
    detector: str = "fast",
    cpu_load_ms: int | float = 0,
    width: int = WIDTH,
    height: int = HEIGHT,
    threshold: int = THRESHOLD,
    square_size: int = SQUARE_SIZE,
    tolerance: float = 0.0,
    collect_samples: bool = False,
) -> dict:
    """Run a paced synthetic frame replay and return structured timing metrics."""
    if not 1 <= frames <= 100_000:
        raise ValueError(f"frames must be in 1..100000, got {frames}")
    if not 1 <= fps <= 1000:
        raise ValueError(f"fps must be in 1..1000, got {fps}")
    if not 0 <= delay_ms <= 1000:
        raise ValueError(f"delay_ms must be in 0..1000, got {delay_ms}")
    if not 0 <= cpu_load_ms <= 1000:
        raise ValueError(f"cpu_load_ms must be in 0..1000, got {cpu_load_ms}")
    if tolerance < 0:
        raise ValueError(f"tolerance must be >= 0, got {tolerance}")
    if policy not in POLICIES:
        raise ValueError(f"unknown policy {policy!r}; expected one of {POLICIES}")

    detect_fn = _get_detector(detector)
    clip_len = min(frames, CLIP_LIMIT)
    clip = [
        fixture(i, width=width, height=height, square_size=square_size)
        for i in range(clip_len)
    ]
    # Warm up the detector once before starting the timing clock.
    detect_fn(clip[0][0], width, threshold)

    cpu_load_ns = round(cpu_load_ms * 1e6)
    delay_seconds = delay_ms / 1000.0

    waiting: list[int] = []
    queueing: list[int] = []
    jitter: list[int] = []
    detect_times: list[int] = []
    delay_times: list[int] = []
    service: list[int] = []
    age: list[int] = []
    tardiness: list[int] = []
    sample_rows: list[dict] | None = [] if collect_samples else None

    misses = 0
    errors = 0
    dropped_frames = 0
    consecutive_misses = 0
    max_consecutive_misses = 0

    origin = clock()
    prev_end = origin
    next_idx = 0

    while next_idx < frames:
        idx, dropped = _next_frame_index(policy, next_idx, frames, origin, fps, prev_end)
        dropped_frames += dropped
        if idx is None:
            break
        next_idx = idx + 1

        pixels, expected = clip[idx % clip_len]
        due = _due_ns(origin, idx, fps)
        deadline = _due_ns(origin, idx + 1, fps)

        while (remaining := due - clock()) > 0:
            sleep(remaining / SECOND)

        start = clock()
        detected = detect_fn(pixels, width, threshold)
        after_detect = clock()
        if delay_ms:
            sleep(delay_seconds)
        if cpu_load_ns:
            _spin_wait(cpu_load_ns, clock)
        end = clock()

        wait_ns = start - due
        queue_ns = max(0, prev_end - due)
        jitter_ns = start - max(due, prev_end)
        detect_ns = after_detect - start
        delay_ns = end - after_detect
        service_ns = end - start
        age_ns = end - due
        tardy_ns = max(0, end - deadline)

        is_miss = end > deadline
        is_error = not _centroid_matches(detected, expected, tolerance)

        waiting.append(wait_ns)
        queueing.append(queue_ns)
        jitter.append(jitter_ns)
        detect_times.append(detect_ns)
        delay_times.append(delay_ns)
        service.append(service_ns)
        age.append(age_ns)
        tardiness.append(tardy_ns)

        if is_miss:
            misses += 1
            consecutive_misses += 1
            if consecutive_misses > max_consecutive_misses:
                max_consecutive_misses = consecutive_misses
        else:
            consecutive_misses = 0

        if is_error:
            errors += 1

        if sample_rows is not None:
            sample_rows.append(
                {
                    "frame": idx,
                    "due_ms": (due - origin) / 1e6,
                    "start_ms": (start - origin) / 1e6,
                    "end_ms": (end - origin) / 1e6,
                    "queue_ms": queue_ns / 1e6,
                    "jitter_ms": jitter_ns / 1e6,
                    "wait_ms": wait_ns / 1e6,
                    "detect_ms": detect_ns / 1e6,
                    "delay_ms": delay_ns / 1e6,
                    "service_ms": service_ns / 1e6,
                    "age_ms": age_ns / 1e6,
                    "tardiness_ms": tardy_ns / 1e6,
                    "deadline_miss": int(is_miss),
                    "centroid_error": int(is_error),
                }
            )

        prev_end = end

    processed = len(service)
    elapsed_ns = max(0, prev_end - origin)
    period_ms = 1000.0 / fps
    service_summary = summary(service)
    achieved_fps = (processed * SECOND / elapsed_ns) if elapsed_ns > 0 else 0.0

    report: dict = {
        "schema": 2,
        "frames": frames,
        "processed_frames": processed,
        "dropped_frames": dropped_frames,
        "fps": fps,
        "period_ms": period_ms,
        "achieved_fps": achieved_fps,
        "elapsed_ms": elapsed_ns / 1e6,
        "utilization": service_summary["mean"] / period_ms,
        "delay_ms": delay_ms,
        "cpu_load_ms": cpu_load_ms,
        "policy": policy,
        "detector": detector,
        "width": width,
        "height": height,
        "threshold": threshold,
        "python": platform.python_version(),
        "os": platform.system(),
        "arch": platform.machine(),
        "deadline_misses": misses,
        "miss_rate": misses / processed,
        "max_consecutive_misses": max_consecutive_misses,
        "centroid_errors": errors,
        "wait_ms": summary(waiting),
        "queue_ms": summary(queueing),
        "jitter_ms": summary(jitter),
        "detect_ms": summary(detect_times),
        "delay_actual_ms": summary(delay_times),
        "service_ms": service_summary,
        "age_ms": summary(age),
        "tardiness_ms": summary(tardiness),
    }
    if sample_rows is not None:
        report["samples"] = sample_rows
    return report


def write_csv(samples: Sequence[dict], path: str | Path) -> None:
    """Write per-frame trace samples to a CSV file."""
    if not samples:
        raise ValueError("samples must not be empty")
    fieldnames = list(samples[0].keys())
    with Path(path).open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(samples)


def write_jsonl(samples: Sequence[dict], path: str | Path) -> None:
    """Write per-frame trace samples to a JSONL file."""
    with Path(path).open("w", encoding="utf-8") as fh:
        for row in samples:
            fh.write(json.dumps(row) + "\n")


def compare_reports(baseline: dict, candidate: dict) -> dict:
    """Compute metric deltas between two replay report dictionaries."""
    deltas: dict = {
        "baseline_policy": baseline.get("policy", "fifo"),
        "candidate_policy": candidate.get("policy", "fifo"),
        "baseline_detector": baseline.get("detector", "unknown"),
        "candidate_detector": candidate.get("detector", "unknown"),
        "deadline_misses_delta": candidate["deadline_misses"] - baseline["deadline_misses"],
        "dropped_frames_delta": candidate.get("dropped_frames", 0) - baseline.get("dropped_frames", 0),
        "centroid_errors_delta": candidate["centroid_errors"] - baseline["centroid_errors"],
        "achieved_fps_delta": (
            candidate.get("achieved_fps", 0.0) - baseline.get("achieved_fps", 0.0)
        ),
        "metrics": {},
    }
    for key in ("wait_ms", "queue_ms", "jitter_ms", "detect_ms", "service_ms", "age_ms"):
        if key in baseline and key in candidate:
            deltas["metrics"][key] = {
                stat: candidate[key][stat] - baseline[key][stat]
                for stat in ("p50", "p95", "p99", "p100")
                if stat in baseline[key] and stat in candidate[key]
            }
    return deltas


def format_comparison(deltas: dict) -> str:
    """Format a report comparison dictionary as a concise table."""
    lines = [
        f"Policy:   {deltas['baseline_policy']} -> {deltas['candidate_policy']}",
        f"Detector: {deltas['baseline_detector']} -> {deltas['candidate_detector']}",
        f"Misses Δ: {deltas['deadline_misses_delta']:+d} | "
        f"Drops Δ: {deltas['dropped_frames_delta']:+d} | "
        f"Errors Δ: {deltas['centroid_errors_delta']:+d} | "
        f"Achieved FPS Δ: {deltas['achieved_fps_delta']:+.2f}",
        "",
        f"{'Metric':<12} {'p50 Δ':>10} {'p95 Δ':>10} {'p99 Δ':>10} {'p100 Δ':>10}",
        "-" * 56,
    ]
    for metric, stats in deltas["metrics"].items():
        lines.append(
            f"{metric:<12} "
            f"{stats.get('p50', 0.0):>+9.3f}  "
            f"{stats.get('p95', 0.0):>+9.3f}  "
            f"{stats.get('p99', 0.0):>+9.3f}  "
            f"{stats.get('p100', 0.0):>+9.3f}"
        )
    return "\n".join(lines)


def _parse_number(raw: str) -> int | float:
    val = float(raw)
    return int(val) if val.is_integer() and "." not in raw and "e" not in raw.lower() else val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frames", type=int, default=120)
    parser.add_argument("--fps", type=_parse_number, default=30)
    parser.add_argument(
        "--delay-ms",
        type=_parse_number,
        default=0,
        help="extra sleep per frame to simulate a blocking stage",
    )
    parser.add_argument(
        "--cpu-load-ms",
        type=_parse_number,
        default=0,
        help="extra busy-wait CPU time per frame to simulate compute load",
    )
    parser.add_argument("--policy", choices=POLICIES, default="fifo")
    parser.add_argument("--detector", choices=DETECTORS, default="fast")
    parser.add_argument("--width", type=int, default=WIDTH)
    parser.add_argument("--height", type=int, default=HEIGHT)
    parser.add_argument("--threshold", type=int, default=THRESHOLD)
    parser.add_argument("--square-size", type=int, default=SQUARE_SIZE)
    parser.add_argument("--tolerance", type=float, default=0.0)
    parser.add_argument("--include-samples", action="store_true")
    parser.add_argument("--csv", type=Path, help="write per-frame trace to CSV")
    parser.add_argument("--jsonl", type=Path, help="write per-frame trace to JSONL")
    parser.add_argument("--out", type=Path, help="write JSON report to file")
    parser.add_argument(
        "--compare",
        nargs=2,
        metavar=("BASELINE", "CANDIDATE"),
        type=Path,
        help="compare two saved JSON reports instead of running a replay",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="output comparison result as JSON",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.compare is not None:
        base_path, cand_path = args.compare
        baseline = json.loads(base_path.read_text(encoding="utf-8"))
        candidate = json.loads(cand_path.read_text(encoding="utf-8"))
        deltas = compare_reports(baseline, candidate)
        rendered = json.dumps(deltas, indent=2) if args.json else format_comparison(deltas)
        if args.out is not None:
            args.out.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return 0

    need_samples = args.include_samples or args.csv is not None or args.jsonl is not None
    try:
        report = replay(
            frames=args.frames,
            fps=args.fps,
            delay_ms=args.delay_ms,
            cpu_load_ms=args.cpu_load_ms,
            policy=args.policy,
            detector=args.detector,
            width=args.width,
            height=args.height,
            threshold=args.threshold,
            square_size=args.square_size,
            tolerance=args.tolerance,
            collect_samples=need_samples,
        )
    except ValueError as exc:
        parser.error(str(exc))

    samples = report.get("samples")
    if args.csv is not None and samples is not None:
        write_csv(samples, args.csv)
    if args.jsonl is not None and samples is not None:
        write_jsonl(samples, args.jsonl)
    if not args.include_samples:
        report.pop("samples", None)

    rendered = json.dumps(report, indent=2)
    if args.out is not None:
        args.out.write_text(rendered + "\n", encoding="utf-8")
    else:
        print(rendered)
    return int(bool(report["centroid_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
