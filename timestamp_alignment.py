"""Replay synthetic or recorded camera and IMU stamps through bounded approximate matching."""

import argparse
from collections import deque
from dataclasses import dataclass
from heapq import merge
from itertools import chain
import json
import math
from pathlib import Path
import re

NS_PER_MS = 1_000_000
FIXTURE_IMU_OFFSET_MS = 8


@dataclass(frozen=True)
class Event:
    stream: str
    stamp_ns: int
    arrival_ns: int


def fixture_events(cycles):
    """Generate camera events at 25 Hz and IMU events at 100 Hz before losses."""
    for cycle in range(cycles):
        base = 240 * cycle
        events = [
            Event("camera", (base + i * 40) * NS_PER_MS, (base + i * 40) * NS_PER_MS)
            for i in range(6)
        ]
        for i in range(24):
            if i == 4:  # Missing IMU sample near camera 1.
                continue
            nominal_ms = base + i * 10
            jitter_ms = (1, -1, 0, 2, -2)[i % 5]
            # IMU 8 arrives after camera 2's deadline. IMU 16 arrives at
            # camera 4's deadline, after the newer IMU 17 has arrived.
            delay_ms = {8: 17, 16: 12, 17: 1}.get(i, 2)
            events.append(Event(
                "imu",
                (nominal_ms + jitter_ms + FIXTURE_IMU_OFFSET_MS) * NS_PER_MS,
                (nominal_ms + delay_ms) * NS_PER_MS,
            ))
        # Stable sorting preserves fixture order for simultaneous arrivals.
        yield from sorted(events, key=lambda event: event.arrival_ns)


def _timestamp_ns(token):
    """Convert decimal seconds exactly, independent of float or Decimal context."""
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", token):
        raise ValueError("expected a nonnegative decimal timestamp in seconds")
    seconds, _, fraction = token.partition(".")
    fraction = fraction.rstrip("0")
    if len(fraction) > 9:
        raise ValueError("timestamp has sub-nanosecond precision")
    return int(seconds) * 1_000_000_000 + int(fraction.ljust(9, "0"))


def _timestamp_rows(file, stream, columns):
    previous = None
    for number, line in enumerate(file, 1):
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        try:
            if len(fields) != columns:
                raise ValueError(f"expected {columns} whitespace-separated columns")
            stamp = _timestamp_ns(fields[0])
            if previous is not None and stamp < previous:
                raise ValueError("timestamps must be nondecreasing")
            if stream == "imu" and not all(math.isfinite(float(value)) for value in fields[1:]):
                raise ValueError("expected six finite IMU values")
        except ValueError as error:
            raise ValueError(f"{Path(file.name).name}:{number}: {error}") from error
        previous = stamp
        yield stamp, stream


def davis_events(directory, *, start_ns, duration_ns):
    """Load a half-open acquisition slice and simulate zero-delay arrivals."""
    images = directory / "images.txt"
    imu = directory / "imu.txt"
    with images.open(encoding="utf-8-sig") as images_file, imu.open(encoding="utf-8-sig") as imu_file:
        camera_rows = _timestamp_rows(images_file, "camera", 2)
        imu_rows = _timestamp_rows(imu_file, "imu", 7)
        first_camera = next(camera_rows, None)
        first_imu = next(imu_rows, None)
        if first_camera is None or first_imu is None:
            empty = images if first_camera is None else imu
            raise ValueError(f"{empty.name}: no timestamp rows")

        origin = min(first_camera[0], first_imu[0])
        stop_ns = start_ns + duration_ns
        rows = merge(chain((first_camera,), camera_rows), chain((first_imu,), imu_rows))
        for stamp, stream in rows:
            relative = stamp - origin
            if relative >= stop_ns:
                break
            if relative >= start_ns:
                yield Event(stream, relative, relative)


def align(events, *, imu_offset_ns, tolerance_ns, wait_ns, capacity):
    """Match each camera once using the IMU samples available at its deadline."""
    if tolerance_ns < 0 or wait_ns < 0 or capacity < 1:
        raise ValueError("tolerance and wait must be nonnegative, capacity must be positive")

    cameras = deque()
    imu = deque()
    camera_count = imu_count = camera_evicted = imu_evicted = 0
    previous_arrival = None
    skews = []

    def match(camera):
        candidates = (
            (abs(stamp - camera.stamp_ns), stamp, index)
            for index, stamp in enumerate(imu)
            if abs(stamp - camera.stamp_ns) <= tolerance_ns
        )
        best = min(candidates, default=None)
        if best is not None:
            _, stamp, index = best
            del imu[index]
            skews.append(stamp - camera.stamp_ns)

    for event in events:
        if previous_arrival is not None and event.arrival_ns < previous_arrival:
            raise ValueError("events must be replayed in nondecreasing arrival order")
        previous_arrival = event.arrival_ns

        # Wait through the entire deadline tick, including simultaneous arrivals.
        while cameras and cameras[0].arrival_ns + wait_ns < event.arrival_ns:
            match(cameras.popleft())

        if event.stream == "camera":
            camera_count += 1
            if len(cameras) == capacity:
                cameras.popleft()
                camera_evicted += 1
            cameras.append(event)
        elif event.stream == "imu":
            imu_count += 1
            if len(imu) == capacity:
                imu.popleft()
                imu_evicted += 1
            imu.append(event.stamp_ns - imu_offset_ns)
        else:
            raise ValueError(f"unknown stream: {event.stream}")

    while cameras:
        match(cameras.popleft())

    absolute = sorted(abs(skew) for skew in skews)
    matched = len(skews)
    return {
        "camera_samples": camera_count,
        "imu_samples": imu_count,
        "matched_pairs": matched,
        "unmatched_camera": camera_count - matched,
        "unmatched_imu": imu_count - matched,
        "camera_capacity_evictions": camera_evicted,
        "imu_capacity_evictions": imu_evicted,
        "signed_skew_ns": {"min": min(skews), "max": max(skews)} if matched else None,
        "absolute_skew_ns": {
            "p50": absolute[(50 * matched - 1) // 100],
            "p95": absolute[(95 * matched - 1) // 100],
            "max": absolute[-1],
        } if matched else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int,
                        help="repeat the synthetic scenario (default: 1)")
    parser.add_argument("--davis-dir", type=Path,
                        help="directory containing DAVIS images.txt and imu.txt")
    parser.add_argument("--start-ms", type=int,
                        help="DAVIS slice start from the first timestamp (default: 0)")
    parser.add_argument("--duration-ms", type=int,
                        help="DAVIS slice length (default: 10000)")
    parser.add_argument("--imu-offset-ms", type=int,
                        help="offset to subtract from IMU stamps (synthetic: 8, DAVIS: 0)")
    parser.add_argument("--tolerance-ms", type=int, default=3,
                        help="maximum absolute corrected stamp difference")
    parser.add_argument("--wait-ms", type=int, default=12,
                        help="how long to keep each camera sample open after arrival")
    parser.add_argument("--capacity", type=int, default=16,
                        help="maximum pending events per stream")
    args = parser.parse_args()
    if min(args.tolerance_ms, args.wait_ms) < 0 or args.capacity < 1:
        parser.error("tolerance and wait must be nonnegative, capacity must be positive")

    if args.davis_dir is None:
        if args.start_ms is not None or args.duration_ms is not None:
            parser.error("--start-ms and --duration-ms require --davis-dir")
        cycles = 1 if args.cycles is None else args.cycles
        if not 1 <= cycles <= 10000:
            parser.error("cycles must be between 1 and 10000")
        events = fixture_events(cycles)
        settings = {"cycles": cycles}
        default_offset = FIXTURE_IMU_OFFSET_MS
    else:
        if args.cycles is not None:
            parser.error("--cycles is available only for synthetic replay")
        start_ms = 0 if args.start_ms is None else args.start_ms
        duration_ms = 10000 if args.duration_ms is None else args.duration_ms
        if start_ms < 0 or duration_ms <= 0:
            parser.error("start must be nonnegative and duration must be positive")
        events = davis_events(
            args.davis_dir, start_ns=start_ms * NS_PER_MS, duration_ns=duration_ms * NS_PER_MS,
        )
        settings = {
            "source": "uzh_rpg_davis",
            "arrival_model": "simulated_from_capture_stamps",
            "simulated_jitter_ns": 0,
            "start_ms": start_ms,
            "duration_ms": duration_ms,
        }
        default_offset = 0

    offset_ms = default_offset if args.imu_offset_ms is None else args.imu_offset_ms
    settings.update(
        imu_offset_ms=offset_ms, tolerance_ms=args.tolerance_ms,
        wait_ms=args.wait_ms, capacity=args.capacity,
    )
    try:
        results = align(
            events, imu_offset_ns=offset_ms * NS_PER_MS,
            tolerance_ns=args.tolerance_ms * NS_PER_MS,
            wait_ns=args.wait_ms * NS_PER_MS, capacity=args.capacity,
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))

    if args.davis_dir is not None:
        cameras = results["camera_samples"]
        if cameras == 0 and results["imu_samples"] == 0:
            parser.error("DAVIS slice contains no samples")
        results["camera_match_rate"] = results["matched_pairs"] / cameras if cameras else None
    print(json.dumps({"alignment_schema": 1, "settings": settings, **results}, indent=2))


if __name__ == "__main__":
    main()
