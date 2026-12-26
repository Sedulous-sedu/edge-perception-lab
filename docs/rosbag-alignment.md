# Offline rosbag2 camera and IMU alignment

Use a sourced ROS 2 Jazzy environment with `rosbag2_py`, `rclpy`, `sensor_msgs`, and the storage plugin for your bag. Install the project with that environment's Python. ROS is optional for the rest of this repository.

```sh
python3 -m pip install -e .
ros2 bag info /path/to/rosbag-directory
edge-perception-rosbag /path/to/rosbag-directory \
    --camera-topic /camera/image_raw --imu-topic /imu/data \
    --start-ms 0 --duration-ms 5000 --tolerance-ms 3 --wait-ms 12
```

Pass the local directory with `metadata.yaml`, its recorded files, and exact topic names. The camera can be `sensor_msgs/msg/Image` or `sensor_msgs/msg/CompressedImage`. The IMU must be `sensor_msgs/msg/Imu`. Both topics must use CDR serialization. The storage plugin must support receive timestamp ordering, which for MCAP requires a message index. The bridge reads and deserializes records offline. It does not start a ROS node, publish messages, or send commands. The bag is read using Jazzy's [rosbag2 Python reader](https://github.com/ros2/rosbag2/blob/jazzy/rosbag2_py/src/rosbag2_py/_reader.cpp).

## Two timelines

- **Capture time** is the publisher-provided `header.stamp` converted to integer nanoseconds. The matcher compares these values for skew. Check that both publishers stamp capture in the same clock domain. The default assumed IMU offset is zero. Use `--imu-offset-ms` only to subtract a known offset from IMU header stamps.
- **Delivery order in replay** is the rosbag receive timestamp returned by the reader. The first record on either selected topic starts the replay clock. The half-open window includes records from `--start-ms` up to, but excluding, start plus `--duration-ms`. If either stream is absent in that window, adjust the window or check the topics. Matching never uses an out-of-window sample. Records sharing a receive timestamp retain the storage reader's order.
- The wait budget uses the bag timeline with no added jitter or sleeps. Receive stamps express when the bag recorded a message in its own time domain. They do not establish transport latency or clock synchronization. The program never subtracts a header stamp from a receive stamp.

JSON reports pair counts, unmatched counts, camera match rate, and signed and absolute header skew. p95 uses nearest rank. See the [matching policy](timestamp-alignment.md#clock-domains-and-matching) for tolerance and capacity behavior.

## Recorded case study

See the [Málaga 2009 PARKING-0L case study](malaga-parking-0l-case-study.md) for the original source, local MCAP preparation, and a measured wait-budget comparison.

## Generate a fixture without hardware

```sh
demo_dir=$(mktemp -d)
python3 examples/write_rosbag_fixture.py "$demo_dir/camera-imu"
edge-perception-rosbag "$demo_dir/camera-imu" \
    --camera-topic /fictional/image --imu-topic /fictional/imu \
    --duration-ms 60 --wait-ms 8
python3 -m unittest -v test_rosbag_alignment
```

The writer creates a SQLite bag with fictional header and receive timestamps. It also supports `--storage mcap --compressed-camera`. The fixtures are generated locally and contain no captured images, sensor data, or existing bag files.

### Verified results

On Linux x86-64 with Python 3.12.16 and RoboStack ROS 2 Jazzy (rosbag2 0.26.11), the installed command produced the same counts for the generated SQLite Image bag and the generated MCAP CompressedImage bag.

| Wait budget | Camera records | IMU records | Pairs | Camera match rate | p95 absolute header skew |
| --- | ---: | ---: | ---: | ---: | ---: |
| 8 ms | 3 | 2 | 2 | 66.7% | 2 ms |
| 4 ms | 3 | 2 | 1 | 33.3% | 1 ms |

The first IMU header is only 2 ms from its camera header, but its bag record arrives 8 ms later on the replay timeline. Reducing the wait from 8 ms to 4 ms excludes that pair. The middle camera has no nearby IMU sample. A later camera record lands exactly at 60 ms and is outside the slice. These checks exercise the recorded-time window and header skew on generated bags. Real hardware and other ROS distributions were outside the test.
