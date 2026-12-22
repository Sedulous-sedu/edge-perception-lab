"""Replay fictional camera and IMU stamps through bounded approximate matching."""

import argparse
from collections import deque
from dataclasses import dataclass
import json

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
    parser.add_argument("--cycles", type=int, default=1,
                        help="repeat the scenario (6 camera samples per cycle)")
    parser.add_argument("--imu-offset-ms", type=int, default=FIXTURE_IMU_OFFSET_MS,
                        help="signed offset to subtract from IMU stamps")
    parser.add_argument("--tolerance-ms", type=int, default=3,
                        help="maximum absolute corrected stamp difference")
    parser.add_argument("--wait-ms", type=int, default=12,
                        help="how long to keep each camera sample open after arrival")
    parser.add_argument("--capacity", type=int, default=16,
                        help="maximum pending events per stream")
    args = parser.parse_args()
    if not 1 <= args.cycles <= 10000:
        parser.error("cycles must be between 1 and 10000")
    if min(args.tolerance_ms, args.wait_ms) < 0 or args.capacity < 1:
        parser.error("tolerance and wait must be nonnegative, capacity must be positive")

    results = align(
        fixture_events(args.cycles),
        imu_offset_ns=args.imu_offset_ms * NS_PER_MS,
        tolerance_ns=args.tolerance_ms * NS_PER_MS,
        wait_ns=args.wait_ms * NS_PER_MS,
        capacity=args.capacity,
    )
    print(json.dumps({"alignment_schema": 1, "settings": vars(args), **results}, indent=2))


if __name__ == "__main__":
    main()
