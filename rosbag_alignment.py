"""Align local ROS 2 camera and IMU bag records without playing the bag."""

import argparse
from contextlib import closing
import json
from pathlib import Path

from timestamp_alignment import Event, NS_PER_MS, align

NS_PER_SECOND = 1_000_000_000
CAMERA_TYPES = ("sensor_msgs/msg/Image", "sensor_msgs/msg/CompressedImage")
IMU_TYPES = ("sensor_msgs/msg/Imu",)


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
    args = parser.parse_args()
    if not args.camera_topic.strip() or not args.imu_topic.strip() or args.camera_topic == args.imu_topic:
        parser.error("specify two distinct, nonempty topic names")
    if args.start_ms < 0 or args.duration_ms <= 0:
        parser.error("start must be nonnegative and duration must be positive")
    if min(args.tolerance_ms, args.wait_ms) < 0 or args.capacity < 1:
        parser.error("tolerance and wait must be nonnegative, capacity must be positive")
    try:
        with closing(bag_events(
            args.bag, args.camera_topic, args.imu_topic,
            args.start_ms * NS_PER_MS, args.duration_ms * NS_PER_MS,
        )) as events:
            report = align(
                events, imu_offset_ns=args.imu_offset_ms * NS_PER_MS,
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
    del settings["bag"]
    settings.update(
        source="rosbag2", capture_clock="message_header_stamp",
        arrival_clock="bag_receive_timestamp", window_origin="first_selected_record",
    )
    report["camera_match_rate"] = report["matched_pairs"] / report["camera_samples"]
    print(json.dumps({"alignment_schema": 1, "settings": settings, **report}, indent=2))


if __name__ == "__main__":
    main()
