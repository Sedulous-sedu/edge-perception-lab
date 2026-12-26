# Recorded case study: Málaga 2009 PARKING-0L

PARKING-0L is a historical camera and IMU recording collected in November 2008 and converted by the dataset publishers from the original rawlog to ROS 2 MCAP. This case study uses the left compressed camera stream and Xsens IMU. It reports aggregate alignment metrics. Recordings stay outside the repository.

## Source and attribution

- [Official Málaga 2009 dataset page](https://w3.ual.es/~jlblanco/datasets/malaga-2009-dataset/) and [Zenodo deposit](https://doi.org/10.5281/zenodo.24021075).
- File `malaga2009_parking_0L.mcap` (780,129,050 bytes). The Zenodo file request returned HTTP 403 in the test environment. The [authors' official Drive mirror](https://drive.google.com/file/d/1fsw0eL_0uIWgTmrv_C2iC5aHwuFgdQQF/view) delivered a file matching the published MD5 `308bb33977ffb12f76303158e1072b38`.
- Dataset license [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Please cite J. L. Blanco, F. A. Moreno and J. González, “A Collection of Outdoor Robotic Datasets with centimeter-accuracy Ground Truth,” *Autonomous Robots* 27, 327–351 (2009). [Paper DOI](https://doi.org/10.1007/s10514-009-9138-7).

## Reproduce with ROS 2 Jazzy

Use a Jazzy Python environment with the MCAP plugin installed. Download the file from the original dataset page or its official mirror into a local scratch directory outside the repository. Set `data_dir` to that directory. From the repository root, install the CLI and prepare the bag:

```sh
python3 -m pip install -e .
data_dir=/path/to/local/data
printf '%s  %s\n' 308bb33977ffb12f76303158e1072b38 \
    "$data_dir/malaga2009_parking_0L.mcap" | md5sum --check
bag="$data_dir/parking-0L"
mkdir -p "$bag"
ln "$data_dir/malaga2009_parking_0L.mcap" "$bag/parking_0.mcap"
python3 - "$bag" <<'PY'
import sys
from rosbag2_py import Reindexer, StorageOptions

Reindexer().reindex(StorageOptions(uri=sys.argv[1], storage_id="mcap"))
PY
```

Renaming the local link to `parking_0.mcap` follows rosbag2's split-file naming convention. The reindexer writes `metadata.yaml` for the directory. It does not rewrite the recorded messages. The original MCAP supported indexed receive-time order via the Jazzy reader. The reader reported these types and CDR serialization:

| Topic | Type |
| --- | --- |
| `/camera_left/image_raw/compressed` | `sensor_msgs/msg/CompressedImage` |
| `/xsens/imu` | `sensor_msgs/msg/Imu` |

```sh
for wait in 0 4 12; do
    edge-perception-rosbag "$bag" \
        --camera-topic /camera_left/image_raw/compressed --imu-topic /xsens/imu \
        --start-ms 30000 --duration-ms 5000 --imu-offset-ms 0 \
        --tolerance-ms 3 --capacity 512 --wait-ms "$wait"
done
```

The window is `[30 s, 35 s)` relative to the first record on either selected topic. Every run used a 3 ms inclusive tolerance, zero assumed IMU offset, and capacity 512 per stream. The wait budget controls eligibility on the bag record timeline. Pair skew uses the message headers.

## Measured results

Ran the installed `edge-perception-rosbag` CLI on 27 December 2026 UAE time, on Debian 13 Linux x86-64 with Python 3.12.16, RoboStack ROS 2 Jazzy, and rosbag2 0.26.11. Each run read **37 camera records and 500 IMU records**. Neither queue evicted samples.

| Wait budget | Matched camera records | Unmatched camera records | Unmatched IMU records | Camera match rate | p50 absolute header skew | p95 absolute header skew |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 ms | 11 | 26 | 489 | 29.73% | 2.008438 ms | 2.777815 ms |
| 4 ms | 23 | 14 | 477 | 62.16% | 1.623630 ms | 2.681256 ms |
| 12 ms | 23 | 14 | 477 | 62.16% | 1.623630 ms | 2.681256 ms |

Going from 0 ms to 4 ms allowed 12 more pairs in this window. The 12 ms wait gave the same result as 4 ms at a fixed 3 ms tolerance. The higher-rate IMU stream can leave surplus samples unmatched. Header skew percentiles are calculated over the pairs each run matched.

An independent Jazzy reader pass found that **all 537 selected records** had a bag receive timestamp equal to their message header stamp. In this converted MCAP, the wait comparison tests how much later on the recorded timeline an eligible IMU sample can appear. The file provides no independent timing reference for transport latency or clock synchronization. The measurements cover one five-second window and do not establish alignment behavior for the full collection.
