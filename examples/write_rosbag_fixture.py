"""Write a tiny fictional camera/IMU rosbag2 using the Jazzy Python API."""

import argparse
from pathlib import Path

CAMERA_TOPIC = "/fictional/image"
IMU_TOPIC = "/fictional/imu"


def write_bag(directory, storage_id, compressed=False, health_pattern=False):
    from rclpy.serialization import serialize_message
    from rosbag2_py import ConverterOptions, SequentialWriter, StorageOptions, TopicMetadata
    from sensor_msgs.msg import CompressedImage, Image, Imu
    from std_msgs.msg import String

    camera_class = CompressedImage if compressed else Image
    writer = SequentialWriter()
    writer.open(StorageOptions(uri=str(directory), storage_id=storage_id), ConverterOptions("", ""))
    try:
        for index, (topic, message_type) in enumerate([
            (CAMERA_TOPIC, f"sensor_msgs/msg/{camera_class.__name__}"),
            (IMU_TOPIC, "sensor_msgs/msg/Imu"),
            ("/fictional/status", "std_msgs/msg/String"),
        ]):
            writer.create_topic(TopicMetadata(
                id=index, name=topic, type=message_type, serialization_format="cdr",
            ))

        # Bag receive timestamps use a deliberately unrelated epoch and delays.
        record_origin = 1_800_000_000_000_000_000
        capture_origin = 42_999_999_999
        writer.write("/fictional/status", serialize_message(String(data="fixture")),
                     record_origin - 100_000_000)
        records = [
            (CAMERA_TOPIC, 0, 0),
            (IMU_TOPIC, 8, 2),
            (CAMERA_TOPIC, 20, 20),  # No neighboring IMU sample.
            (CAMERA_TOPIC, 40, 40),
            (IMU_TOPIC, 44, 39),
            (CAMERA_TOPIC, 60, 60),  # At the exclusive end of the demo window.
            (IMU_TOPIC, 62, 61),
        ]
        if health_pattern:
            records = [
                (CAMERA_TOPIC, 0, 0),
                (IMU_TOPIC, 2, 1),
                (CAMERA_TOPIC, 10, 10),
                (CAMERA_TOPIC, 10, 10),  # Equal record and header times.
                (IMU_TOPIC, 12, 11),
                (IMU_TOPIC, 12, 9),  # Header regresses at the same receive time.
                (IMU_TOPIC, 22, 22),
                (CAMERA_TOPIC, 31, 9),  # Receive gap and a separate header regression.
                (CAMERA_TOPIC, 41, 41),
                (IMU_TOPIC, 43, 43),
            ]
        for topic, record_ms, capture_ms in records:
            message = camera_class() if topic == CAMERA_TOPIC else Imu()
            message.header.stamp.sec, message.header.stamp.nanosec = divmod(
                capture_origin + capture_ms * 1_000_000, 1_000_000_000,
            )
            writer.write(topic, serialize_message(message), record_origin + record_ms * 1_000_000)
    finally:
        writer.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bag", type=Path, help="new directory for the generated bag")
    parser.add_argument("--storage", choices=["sqlite3", "mcap"], default="sqlite3")
    parser.add_argument("--compressed-camera", action="store_true")
    parser.add_argument("--health-pattern", action="store_true", help="include timestamp anomalies")
    args = parser.parse_args()
    if args.bag.exists():
        parser.error("choose a new directory")
    try:
        write_bag(args.bag, args.storage, args.compressed_camera, args.health_pattern)
    except ImportError as error:
        parser.exit(1, f"source ROS 2 Jazzy before generating the fixture: {error}\n")


if __name__ == "__main__":
    main()
