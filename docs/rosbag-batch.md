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

## Compare saved batch reports

Run this command with two saved batch schema 1 reports. Comparison uses Python's standard library and runs without ROS.

```sh
edge-perception-rosbag-compare baseline.json current.json > comparison.json
```

The command writes comparison schema 1 JSON to stdout and a one-line summary to stderr. Sessions are sorted by ID, and checks by stream and metric. Report paths, topic values and analyzer error messages are omitted from the comparison output. A report needs unique, valid session IDs, a consistent summary, and consistent counts, limits and outcomes for the completed sessions. An unreadable or malformed report produces named input errors in JSON.

A comparable session must use the same topics, window, clock definitions, matching settings, budget keys and limits, and the same receive-gap threshold for each budgeted gap metric. An added or removed budget also makes the session incompatible. Unbudgeted thresholds and report pointers do not affect comparison.

| Change | Meaning |
| --- | --- |
| `regression` | A previously passing check exceeds its unchanged limit. This takes priority if another check improves. |
| `improvement` | A previously failing check now meets its limit, with no new failures. |
| `stable` | No check crossed a limit. Counts can still change, and a session can still be over budget. |
| `incompatible`, `missing`, `new`, `analysis-error` | Review required. Settings or coverage differ, or at least one side of a shared session was not analyzed. |

Comparable checks include the baseline count, current count, signed delta and unchanged limit. Each row includes both input statuses, where available. An unpaired session keeps its `new` or `missing` label even if its available status was an analysis error.

| Exit | Meaning |
| --- | --- |
| `0` | No new budget failure and no review required |
| `1` | At least one regression and no review required |
| `2` | Invalid input report |
| `3` | At least one session requires review, even if another regressed |

### Reproduce a regression with generated bags

From the repository root in Jazzy, install as above and generate two bags. Both batch manifests use the same session ID, window and budgets.

```sh
demo_dir=$(mktemp -d)
python3 examples/write_rosbag_fixture.py "$demo_dir/nominal"
python3 examples/write_rosbag_fixture.py "$demo_dir/anomalies" --health-pattern
python3 - "$demo_dir" <<'PY'
import json
from pathlib import Path
import sys

folder = Path(sys.argv[1])
entry = json.loads(Path("examples/rosbag_batch_manifest.json").read_text())["sessions"][0]
for name, bag in [("baseline", "nominal"), ("current", "anomalies")]:
    session = dict(entry, id="survey-01", bag=bag, duration_ms=50)
    (folder / f"{name}-manifest.json").write_text(
        json.dumps({"version": 1, "sessions": [session]}), encoding="utf-8"
    )
PY
edge-perception-rosbag-batch "$demo_dir/baseline-manifest.json" > "$demo_dir/baseline.json"
edge-perception-rosbag-batch "$demo_dir/current-manifest.json" > "$demo_dir/current.json" || test "$?" -eq 1
edge-perception-rosbag-compare "$demo_dir/baseline.json" "$demo_dir/current.json" \
    > "$demo_dir/comparison.json" || test "$?" -eq 1
```

The fictional baseline has zero budgeted gaps and duplicates. The current bag has one of each against limits of zero, producing one regressed session. These offline checks describe timestamp counts. They cannot establish lost frames or physical clock synchronization.

## Record and verify a comparison bundle

The bundle command uses the standard library and runs without ROS. After the generated-bag example above, record both reports and the comparison policy in a manifest:

```sh
edge-perception-rosbag-bundle create "$demo_dir/bundle.json" baseline.json current.json
edge-perception-rosbag-bundle verify "$demo_dir/bundle.json"
```

The second command reads the same report bytes, checks both SHA-256 hashes, validates both reports, reruns the comparison and checks the result digest. The manifest pins batch schema 1, comparison schema 1, the session ID join key and the budget-crossing and review policy. The original window, topics and budget values remain in the hashed reports. The result digest covers compact, key-sorted JSON with ASCII escapes. The report digests cover exact bytes, including whitespace.

Keep the manifest and its two reports together when moving the bundle. The report paths are relative to the manifest's directory and use forward slashes. Absolute paths, parent traversal, and symlinks escaping the directory are rejected. The manifest includes no report contents or timestamps, and creation never overwrites an existing manifest.

To demonstrate tampering on copies:

```sh
mkdir "$demo_dir/changed"
cp "$demo_dir/bundle.json" "$demo_dir/baseline.json" "$demo_dir/current.json" "$demo_dir/changed/"
printf '\n' >> "$demo_dir/changed/current.json"
edge-perception-rosbag-bundle verify "$demo_dir/changed/bundle.json" || test "$?" -eq 1
```

The original verification exits `0` and reports one regressed session from the generated bags. Verification exit `0` means the comparison was reproduced, even when its QA result contains regressions. The modified copy exits `1` with a current-report hash mismatch.

| Exit | Meaning |
| --- | --- |
| `0` | Manifest created or verified |
| `1` | File access or integrity failure, or manifest already exists |
| `2` | Invalid arguments, paths, schema, settings or reports |

An unchanged, trusted manifest lets a reviewer check file integrity and reproduce the comparison. Hashes cannot authenticate the author or detect replacement of the reports and manifest together. Choose neutral paths and review any reports before sharing. This demo uses generated reports and publishes no recordings.
