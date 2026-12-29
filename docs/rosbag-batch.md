# Batch rosbag timestamp QA

Install the project in a sourced ROS 2 Jazzy Python environment with the storage plugins used by your bags. The batch command checks local recordings sequentially using the same analyzer and timestamp budgets as [the single-session command](rosbag-alignment.md#offline-dataset-qa-preflight).

```sh
python3 -m pip install -e .
demo_dir=$(mktemp -d)
mkdir "$demo_dir/recordings"
cp examples/rosbag_batch_manifest.json "$demo_dir/sessions.json"
python3 examples/write_rosbag_fixture.py "$demo_dir/recordings/nominal"
python3 examples/write_rosbag_fixture.py "$demo_dir/recordings/anomalies" --health-pattern

status=0
edge-perception-rosbag-batch "$demo_dir/sessions.json" > "$demo_dir/qa.json" || status=$?
printf 'Exit %s\n' "$status"
python3 -c 'import json, sys; print(json.load(sys.stdin)["summary"])' < "$demo_dir/qa.json"
```

## Manifest version 1

The root JSON object has `version: 1` and a nonempty `sessions` list. See the [example manifest](../examples/rosbag_batch_manifest.json). Each session has:

| Field | Value |
| --- | --- |
| `id` | Unique name of 1–64 ASCII letters, digits, dots, underscores, or hyphens. Start with a letter or digit. |
| `bag` | Relative rosbag directory containing `metadata.yaml`, resolved from the manifest file's directory. Use forward slashes. Absolute paths, parent traversal, and symlinks escaping the directory are invalid. |
| `camera_topic`, `imu_topic` | Exact, distinct topic names. |
| `start_ms`, `duration_ms` | Explicit integer window. Start must be nonnegative and duration positive. |
| `budgets` | Nonempty list of objects with `stream`, `metric`, and integer `max`. Use the [single-session budget names and inclusive limits](rosbag-alignment.md#offline-dataset-qa-preflight). |
| Optional integer settings | `camera_gap_ms`, `imu_gap_ms`, `tolerance_ms`, `wait_ms`, `capacity`, and `imu_offset_ms`. Each receive-gap budget requires its stream's gap threshold. Omitted settings use the single-session defaults. |

Manifest paths resolve independently of the working directory. Duplicate IDs invalidate every entry bearing that ID. Other valid sessions still run after session validation or recording errors.

## Report and exit codes

Batch schema 1 lists sessions in manifest order, with `pass`, `budget-fail`, or `analysis-error` status. Both completed statuses include the full single-session `report`, including match counts, observed timestamp counters, and budget results. `report_ref` is a JSON Pointer into the same output, for example `/sessions/2/report`. An analysis error has a machine-readable `error.code` and a short message. Child stderr can contain local paths, so it is omitted. If an analyzer exit is reported, run the single-session command for that entry to see the original diagnostic.

| Exit code | Meaning |
| --- | --- |
| `0` | Every session passed |
| `1` | At least one budget failure or recording analysis error |
| `2` | Invalid manifest or session settings, even if other sessions ran |

## Verified generated demo

On ROS 2 Jazzy with rosbag2 0.26.11 and Python 3.12.16 on Linux x86-64, the installed command returned exit `1` and the summary `{"pass": 1, "budget-fail": 1, "analysis-error": 1}`.

| Session | Status | Outcome |
| --- | --- | --- |
| `nominal` | `pass` | 2 matched pairs. Both camera counts were zero. |
| `missing` | `analysis-error` | `missing-bag` |
| `anomalies` | `budget-fail` | 4 matched pairs. One receive gap above 20 ms and one duplicate header each exceeded a zero limit. |

The two generated bags contain fictional timestamps, and the missing entry is intentional. The command checks offline dataset quality. These measurements do not establish live latency, synchronization, or whether frames were lost or frozen.
