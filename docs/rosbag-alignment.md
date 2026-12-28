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

## Optional stream-health diagnostics

Add `--camera-gap-ms`, `--imu-gap-ms`, or both to the existing command. Supply nonnegative integer thresholds in milliseconds based on the streams you expect. With either flag, the JSON gains a `stream_health` object with a camera and an IMU entry. The schema and matching report stay the same without the flags. Turning on diagnostics leaves matching results unchanged.

| Field | Meaning |
| --- | --- |
| `records` | Selected records in this stream inside the replay window, including unmatched records |
| `receive_gap_threshold_ms` | Operator-supplied threshold, or `null` if omitted for this stream |
| `receive_gaps_above_threshold` | Adjacent same-stream bag receive intervals **strictly greater** than the threshold, or `null` without a threshold |
| `adjacent_duplicate_headers` | Raw header stamps equal to the previous header stamp from this stream |
| `header_regressions` | Raw header stamps earlier than the previous header stamp from this stream |

A gap exactly equal to the threshold does not count. The diagnostic compares only adjacent records inside the selected window, with no comparison across either window boundary. Equal receive stamps keep the reader's order. A header is compared with its immediate predecessor, including the first header after a regression. The configured IMU offset applies to matching only. A one-record stream has no adjacent pairs. An empty stream still produces the existing CLI error.

Diagnostics make a single pass and hold one prior event plus counters per stream. These are timestamp observations. A receive gap cannot establish dropped frames. Repeated headers cannot establish frozen image content. Neither timeline establishes live latency or clock synchronization.

### Reproduce the diagnostic counts

```sh
demo_dir=$(mktemp -d)
python3 examples/write_rosbag_fixture.py "$demo_dir/stream-health" --health-pattern
edge-perception-rosbag "$demo_dir/stream-health" \
    --camera-topic /fictional/image --imu-topic /fictional/imu --duration-ms 50 \
    --camera-gap-ms 10 --imu-gap-ms 20
```

The generated SQLite fixture contains five records per stream. It includes exact-threshold intervals, receive-time ties, repeated headers, and regressions followed by advancing stamps.

Verified on Linux x86-64 with Python 3.12.16 and Jazzy rosbag2 0.26.11. The CLI reported:

| Stream | Receive gaps above threshold | Adjacent duplicate headers | Header regressions |
| --- | ---: | ---: | ---: |
| Camera (10 ms threshold) | 1 | 1 | 1 |
| IMU (20 ms threshold) | 1 | 0 | 1 |

The fixture matched four of five camera records with or without diagnostics. The default JSON matched the previous implementation byte for byte on this fixture.

## Offline dataset QA preflight

Add one or more `--health-budget STREAM METRIC MAX` options to check a recording before using it in an offline dataset pipeline. Each limit applies only to its named stream (`camera` or `imu`) and metric (`receive-gaps`, `duplicate-headers`, or `header-regressions`). The maximum count is an inclusive nonnegative integer. A `receive-gaps` budget requires that stream's `--camera-gap-ms` or `--imu-gap-ms` threshold. Header-only budgets work without receive-gap thresholds.

A budget enables stream diagnostics automatically. The JSON adds `health_gate.passed` and a `health_gate.checks` list with each requested stream, metric, observed count, limit, and result. Matching and the rest of the alignment report stay the same. When no budget is supplied, the report and exit behavior stay the same.

| Exit code | Meaning |
| --- | --- |
| `0` | Analysis completed and every configured budget passed |
| `1` | ROS environment or recording error, including an empty selected stream |
| `2` | Invalid CLI arguments or budget settings |
| `3` | Analysis completed and at least one budget was exceeded. The full JSON is still written to stdout. |

The generated fixture above has one camera receive gap above 10 ms and one IMU header regression. These commands accept one regression in the first run and reject it in the second:

```sh
for max_regressions in 1 0; do
    status=0
    edge-perception-rosbag "$demo_dir/stream-health" \
        --camera-topic /fictional/image --imu-topic /fictional/imu --duration-ms 50 \
        --camera-gap-ms 10 --health-budget camera receive-gaps 1 \
        --health-budget imu header-regressions "$max_regressions" \
        > "$demo_dir/report-$max_regressions.json" || status=$?
    printf 'IMU regression limit %s returned exit %s\n' "$max_regressions" "$status"
done
```

The first run exits `0` and the second exits `3`. The second report contains:

```json
{
  "health_gate": {
    "passed": false,
    "checks": [
      {"stream": "camera", "metric": "receive-gaps", "observed": 1, "limit": 1, "passed": true},
      {"stream": "imu", "metric": "header-regressions", "observed": 1, "limit": 0, "passed": false}
    ]
  }
}
```

Both runs match four of the five camera records. These fictional timestamps demonstrate CLI behavior. The gate is for offline dataset QA. Its counters cannot establish lost or frozen frames, and the gate is unsuitable for live safety or motor-control decisions.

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
