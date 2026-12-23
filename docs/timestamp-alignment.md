# Camera and IMU Timestamp Alignment

Replay a fictional 25 Hz camera and 100 Hz IMU to measure the tradeoff between waiting for late samples and pairing more camera frames. This benchmark uses a virtual clock and advances through arrivals without sleeping. Each 240 ms cycle has six camera timestamps and 23 IMU timestamps after one intentionally missing sample.

## Run the benchmark

```sh
python3 timestamp_alignment.py
python3 timestamp_alignment.py --wait-ms 5
python3 -m unittest -v
```

An editable install with `python3 -m pip install -e .` also exposes `edge-perception-align`. Use `--help` for all inputs. `--cycles` repeats the same scenario on a continuous virtual timeline.

## Clock domains and matching

- **Stamps** describe acquisition time. Camera stamps define the shared acquisition epoch. The fictional IMU clock reads 8 ms ahead. Subtract the supplied `--imu-offset-ms` before comparing stamps. The benchmark assumes a known constant offset and injects stamp jitter up to 2 ms. It does not estimate offsets or drift.
- **Arrival time** tracks delivery on a separate shared replay timeline. Arrivals must be in nondecreasing order. Capture stamps can arrive out of order. Each camera is eligible for a match through its arrival time plus `--wait-ms`, inclusive. The matcher processes all arrivals at that time before finalizing the camera. End of input finalizes pending cameras using the samples already received.
- **Selection** processes cameras in arrival order and chooses the unused IMU with the smallest absolute corrected stamp difference, within the inclusive `--tolerance-ms`. Ties favor the earlier corrected stamp, then first arrival for duplicate stamps. A matched IMU is consumed once. The policy is greedy. A later delivery cannot undo a completed match.
- **Capacity** limits each stream to `--capacity` queued samples. On overflow, discard the oldest arrival on that stream before appending. Evictions are counted as unmatched. Search cost per finalized frame is linear in the IMU queue size. Reporting retains the matched skews to compute exact percentiles.

Signed skew is corrected IMU stamp minus camera stamp. Absolute skew uses nearest-rank percentiles. Skew is `null` when nothing matches. Unmatched IMU counts include surplus samples from the higher-rate stream, as well as late and evicted samples.

In the default scenario the camera at 40 ms has no nearby IMU delivery, and the nearest IMU for the 80 ms camera arrives at 97 ms, after its 92 ms deadline. The closest IMU for the 160 ms camera arrives at 172 ms, after a newer sample has already arrived. The 12 ms wait includes it. A 5 ms wait misses that delivery, yielding three pairs and three unmatched camera samples.

## Default JSON output

```json
{
  "alignment_schema": 1,
  "settings": {
    "cycles": 1,
    "imu_offset_ms": 8,
    "tolerance_ms": 3,
    "wait_ms": 12,
    "capacity": 16
  },
  "camera_samples": 6,
  "imu_samples": 23,
  "matched_pairs": 4,
  "unmatched_camera": 2,
  "unmatched_imu": 19,
  "camera_capacity_evictions": 0,
  "imu_capacity_evictions": 3,
  "signed_skew_ns": {
    "min": -1000000,
    "max": 1000000
  },
  "absolute_skew_ns": {
    "p50": 1000000,
    "p95": 1000000,
    "max": 1000000
  }
}
```

This models the acquisition stamps and delivery delays a ROS 2 image and IMU subscriber would have to handle. It runs entirely in the Python standard library. ROS 2 transport, timestamp conversion, and physical sensors have not been exercised.

## Recorded timestamps from UZH RPG DAVIS

Download a DAVIS text ZIP such as `shapes_rotation` from the [official UZH RPG dataset page](https://rpg.ifi.uzh.ch/davis_data.html) or its [UZH Department of Informatics listing](https://www.ifi.uzh.ch/en/rpg/software_datasets/davis_datasets.html). Extract `images.txt` and `imu.txt` into one local directory. UZH documents two columns for image references and seven for IMU measurements. The importer uses timestamps in decimal seconds and requires nondecreasing order within each file. Blank lines and `#` comments are allowed. Referenced images are never opened.

```sh
python3 -m pip install -e .
edge-perception-align --davis-dir /path/to/timestamp-files --start-ms 0 --duration-ms 5000
for tolerance in 1 2 5; do
    edge-perception-align --davis-dir /path/to/timestamp-files \
        --start-ms 0 --duration-ms 5000 --tolerance-ms "$tolerance"
done
```

The slice starts at `--start-ms` (default 0) and excludes the endpoint at start plus `--duration-ms` (default 10000). Both streams share one origin, the earliest initial timestamp, and are cropped before any configured IMU offset is applied. Timestamps are converted to integer nanoseconds without rounding. Sub-nanosecond values are rejected. Both files must contain timestamp rows. A slice with samples from only one stream is valid. A slice with no samples exits with an error. Samples outside the slice cannot participate in matches near its edges.

The text format contains capture stamps. The importer **simulates arrival at the original capture stamp** and adds zero simulated jitter. The default assumed IMU offset is zero. Supplying `--imu-offset-ms` adjusts IMU stamps for matching without changing simulated arrival times. This measures alignment under the stated model. It provides no measurement of host delivery latency, ROS 2 transport, or clock offset.

Compare `camera_samples`, `imu_samples`, `matched_pairs`, `camera_match_rate` (matched pairs divided by camera samples), and `absolute_skew_ns.p95`. The rate is `null` for a slice with zero camera samples, and skew is `null` when no pair matches.

The importer was tested with fictional rows conforming to the documented format. The official archive download returned HTTP 503 during verification, so no recorded-data results are included. Obtain data from UZH under its published terms. The repository includes no dataset rows or files.
