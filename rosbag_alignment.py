"""Align local ROS 2 camera and IMU bag records without playing the bag."""

import argparse
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path

from timestamp_alignment import Event, NS_PER_MS, align

NS_PER_SECOND = 1_000_000_000
CAMERA_TYPES = ("sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage")
IMU_TYPES = ("sensor_msgs/msg/Imu",)
HEALTH_GATE_FAILED = 3
HEALTH_BUDGET_FIELDS = {
    "receive-gaps": "receive_gaps_above_threshold",
    "duplicate-headers": "adjacent_duplicate_headers",
    "header-regressions": "header_regressions",
}


@dataclass
class StreamHealth:
    gap_threshold_ms: int | None
    previous: Event | None = None
    records: int = 0
    receive_gaps: int = 0
    duplicate_headers: int = 0
    header_regressions: int = 0

    def observe(self, event):
        self.records += 1
        if self.previous is not None:
            delta_ns = event.arrival_ns - self.previous.arrival_ns
            if self.gap_threshold_ms is not None and delta_ns > self.gap_threshold_ms * NS_PER_MS:
                self.receive_gaps += 1
            self.duplicate_headers += event.stamp_ns == self.previous.stamp_ns
            self.header_regressions += event.stamp_ns < self.previous.stamp_ns
        self.previous = event

    def report(self):
        return {
            "records": self.records,
            "receive_gap_threshold_ms": self.gap_threshold_ms,
            "receive_gaps_above_threshold": self.receive_gaps if self.gap_threshold_ms is not None else None,
            "adjacent_duplicate_headers": self.duplicate_headers,
            "header_regressions": self.header_regressions,
        }


def observe_stream_health(events, health):
    """Observe each in-window event once and preserve bag order for the matcher."""
    for event in events:
        health[event.stream].observe(event)
        yield event


def parse_health_budgets(entries, thresholds):
    budgets = {}
    for stream, metric, raw_limit in entries:
        if stream not in thresholds:
            raise ValueError("health budget stream must be camera or imu")
        if metric not in HEALTH_BUDGET_FIELDS:
            raise ValueError(f"health budget metric must be one of: {', '.join(HEALTH_BUDGET_FIELDS)}")
        try:
            limit = int(raw_limit)
        except ValueError:
            raise ValueError("health budget count must be a nonnegative integer") from None
        if limit < 0:
            raise ValueError("health budget count must be a nonnegative integer")
        key = (stream, metric)
        if key in budgets:
            raise ValueError(f"duplicate health budget for {stream} {metric}")
        if metric == "receive-gaps" and thresholds[stream] is None:
            raise ValueError(f"{stream} receive-gaps budget requires --{stream}-gap-ms")
        budgets[key] = limit
    return budgets


def evaluate_health_budgets(budgets, health_report):
    checks = []
    for (stream, metric), limit in budgets.items():
        observed = health_report[stream][HEALTH_BUDGET_FIELDS[metric]]
        checks.append({
            "stream": stream,
            "metric": metric,
            "observed": observed,
            "limit": limit,
            "passed": observed <= limit,
        })
    return {"passed": all(check["passed"] for check in checks), "checks": checks}


def header_ns(seconds, nanoseconds):
    if not 0 <= nanoseconds < NS_PER_SECOND:
        raise ValueError("header stamp nanosec must be in [0, 1000000000)")
    return seconds * NS_PER_SECOND + nanoseconds


def window_events(records, decode, start_ns, duration_ns):
    """Convert filtered (topic, payload, receive_ns) records to matcher events."""
    origin = previous = None
    for topic, payload, record_ns in records:
        if previous is not None and record_ns < previous:
            raise ValueError("bag receive timestamps decreased; use a receive-time-ordered bag")
        previous = record_ns
        if origin is None:
            origin = record_ns
        elapsed = record_ns - origin
        if elapsed >= start_ns + duration_ns:
            break
        if elapsed >= start_ns:
            stream, capture_ns = decode(topic, payload)
            yield Event(stream, capture_ns, elapsed)


def validate_topic(metadata, topic, supported):
    if topic not in metadata:
        raise ValueError(f"topic {topic!r} is absent; check the names with ros2 bag info")
    message_type, serialization = metadata[topic]
    if message_type not in supported:
        raise ValueError(f"topic {topic!r} has type {message_type}; expected {' or '.join(supported)}")
    if serialization != "cdr":
        raise ValueError(f"topic {topic!r} uses {serialization!r}; expected CDR serialization")
    return message_type


def bag_events(directory, camera_topic, imu_topic, start_ns, duration_ns):
    if not (directory / "metadata.yaml").is_file():
        raise ValueError("pass a local rosbag2 directory containing metadata.yaml")
    try:
        import rosbag2_py
        from rclpy.serialization import deserialize_message
        from sensor_msgs.msg import CompressedImage, Image, Imu
    except (ImportError, OSError) as error:
        raise RuntimeError(
            "ROS 2 Jazzy Python packages are unavailable. Source the Jazzy environment "
            "and install rosbag2_py, rclpy, sensor_msgs, and the bag's storage plugin."
        ) from error

    reader = rosbag2_py.SequentialReader()
    try:
        reader.open(rosbag2_py.StorageOptions(uri=str(directory), storage_id=""),
                    rosbag2_py.ConverterOptions("", ""))
    except RuntimeError as error:
        raise RuntimeError(f"cannot open rosbag2 directory; check metadata and storage plugin: {error}") from error

    with closing(reader):
        metadata = {
            info.name: (info.type, info.serialization_format)
            for info in reader.get_all_topics_and_types()
        }
        camera_type = validate_topic(metadata, camera_topic, CAMERA_TYPES)
        validate_topic(metadata, imu_topic, IMU_TYPES)
        reader.set_filter(rosbag2_py.StorageFilter(topics=[camera_topic, imu_topic]))
        order = rosbag2_py.ReadOrder(rosbag2_py.ReadOrderSortBy.ReceivedTimestamp, False)
        if not reader.set_read_order(order):
            raise RuntimeError("storage plugin cannot read in receive timestamp order")
        message_classes = {
            camera_topic: ("camera", Image if camera_type == CAMERA_TYPES[0] else CompressedImage),
            imu_topic: ("imu", Imu),
        }

        def decode(topic, payload):
            stream, message_class = message_classes[topic]
            try:
                stamp = deserialize_message(payload, message_class).header.stamp
                return stream, header_ns(stamp.sec, stamp.nanosec)
            except (RuntimeError, ValueError) as error:
                raise ValueError(f"cannot read header stamp on {topic!r}: {error}") from error

        def records():
            while reader.has_next():
                yield reader.read_next()

        yield from window_events(records(), decode, start_ns, duration_ns)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bag", type=Path, help="local rosbag2 directory")
    parser.add_argument("--camera-topic", required=True, help="exact Image or CompressedImage topic name")
    parser.add_argument("--imu-topic", required=True, help="exact Imu topic name")
    parser.add_argument("--start-ms", type=int, default=0, help="start after the first selected record")
    parser.add_argument("--duration-ms", type=int, default=10_000, help="record-time window length")
    parser.add_argument("--imu-offset-ms", type=int, default=0, help="offset to subtract from IMU header stamps")
    parser.add_argument("--tolerance-ms", type=int, default=3, help="maximum absolute header skew")
    parser.add_argument("--wait-ms", type=int, default=12, help="wait budget on the record timeline")
    parser.add_argument("--capacity", type=int, default=16, help="maximum pending records per stream")
    parser.add_argument("--camera-gap-ms", type=int, help="flag camera receive gaps above this threshold")
    parser.add_argument("--imu-gap-ms", type=int, help="flag IMU receive gaps above this threshold")
    parser.add_argument(
        "--health-budget", action="append", nargs=3, metavar=("STREAM", "METRIC", "MAX"),
        default=[],
        help="repeatable limit for camera or imu. Metrics are receive-gaps, "
             "duplicate-headers, and header-regressions.",
    )
    args = parser.parse_args()
    if not args.camera_topic.strip() or not args.imu_topic.strip() or args.camera_topic == args.imu_topic:
        parser.error("specify two distinct, nonempty topic names")
    if args.start_ms < 0 or args.duration_ms <= 0:
        parser.error("start must be nonnegative and duration must be positive")
    if min(args.tolerance_ms, args.wait_ms) < 0 or args.capacity < 1:
        parser.error("tolerance and wait must be nonnegative, capacity must be positive")
    thresholds = {"camera": args.camera_gap_ms, "imu": args.imu_gap_ms}
    if any(value is not None and value < 0 for value in thresholds.values()):
        parser.error("gap thresholds must be nonnegative")
    try:
        budgets = parse_health_budgets(args.health_budget, thresholds)
    except ValueError as error:
        parser.error(str(error))
    health = (
        {stream: StreamHealth(value) for stream, value in thresholds.items()}
        if budgets or any(value is not None for value in thresholds.values()) else None
    )
    try:
        with closing(bag_events(
            args.bag, args.camera_topic, args.imu_topic,
            args.start_ms * NS_PER_MS, args.duration_ms * NS_PER_MS,
        )) as events:
            alignment_events = events if health is None else observe_stream_health(events, health)
            report = align(
                alignment_events, imu_offset_ns=args.imu_offset_ms * NS_PER_MS,
                tolerance_ns=args.tolerance_ms * NS_PER_MS, wait_ns=args.wait_ms * NS_PER_MS,
                capacity=args.capacity,
            )
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"rosbag alignment: {error}\n")

    empty = [topic for key, topic in [
        ("camera_samples", args.camera_topic), ("imu_samples", args.imu_topic),
    ] if report[key] == 0]
    if empty:
        parser.exit(1, f"rosbag alignment: no records in the selected window for {', '.join(empty)}; "
                       "check the topics or change --start-ms and --duration-ms\n")
    settings = vars(args).copy()
    for key in ("bag", "camera_gap_ms", "imu_gap_ms", "health_budget"):
        del settings[key]
    settings.update(
        source="rosbag2", capture_clock="message_header_stamp",
        arrival_clock="bag_receive_timestamp", window_origin="first_selected_record",
    )
    report["camera_match_rate"] = report["matched_pairs"] / report["camera_samples"]
    if health is not None:
        report["stream_health"] = {stream: counter.report() for stream, counter in health.items()}
    if budgets:
        report["health_gate"] = evaluate_health_budgets(budgets, report["stream_health"])
    print(json.dumps({"alignment_schema": 1, "settings": settings, **report}, indent=2))
    if budgets and not report["health_gate"]["passed"]:
        parser.exit(HEALTH_GATE_FAILED)


if __name__ == "__main__":
    main()
