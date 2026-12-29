"""Run offline rosbag timestamp QA for sessions in a local JSON manifest."""

import argparse
from collections import Counter
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys

from rosbag_alignment import HEALTH_GATE_FAILED, __file__ as ANALYZER_PATH, parse_health_budgets

REQUIRED_FIELDS = {
    "id", "bag", "camera_topic", "imu_topic", "start_ms", "duration_ms", "budgets",
}
# Minimum values for optional single-session settings. An offset may be signed.
OPTIONAL_INTEGERS = {
    "tolerance_ms": 0, "wait_ms": 0, "capacity": 1, "imu_offset_ms": None,
    "camera_gap_ms": 0, "imu_gap_ms": 0,
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def invalid_json_constant(token):
    raise ValueError(f"nonstandard JSON value {token}")


def read_manifest(path):
    manifest = json.loads(
        path.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
        parse_constant=invalid_json_constant,
    )
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "sessions"}
            or type(manifest["version"]) is not int or manifest["version"] != 1):
        raise ValueError("manifest must contain version 1 and a sessions list")
    sessions = manifest["sessions"]
    if not isinstance(sessions, list) or not sessions:
        raise ValueError("sessions must be a nonempty list")
    return sessions


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value) is not None


def integer_field(name, value, minimum):
    if type(value) is not int or (minimum is not None and value < minimum):
        bound = f" of at least {minimum}" if minimum is not None else ""
        raise ValueError(f"{name} must be an integer{bound}")


def session_arguments(entry, base):
    if not isinstance(entry, dict) or not REQUIRED_FIELDS <= set(entry):
        raise ValueError("session must contain id, bag, camera_topic, imu_topic, start_ms, duration_ms, and budgets")
    if set(entry) - REQUIRED_FIELDS - OPTIONAL_INTEGERS.keys():
        raise ValueError("session has unknown fields")
    if not valid_id(entry["id"]):
        raise ValueError("id must be 1–64 ASCII letters, digits, dots, underscores, or hyphens and start alphanumeric")
    raw_bag = entry["bag"]
    if not isinstance(raw_bag, str) or not raw_bag.strip() or "\\" in raw_bag or "\0" in raw_bag:
        raise ValueError("bag must be a relative path using forward slashes")
    relative = PurePosixPath(raw_bag)
    if relative.is_absolute() or ":" in raw_bag or ".." in relative.parts:
        raise ValueError("bag must be a relative path inside the manifest directory")
    try:
        bag = (base / relative).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("bag path could not be resolved") from None
    if not bag.is_relative_to(base):
        raise ValueError("bag resolves outside the manifest directory")

    camera, imu = entry["camera_topic"], entry["imu_topic"]
    if (not all(isinstance(topic, str) and topic.strip() and "\0" not in topic
                for topic in (camera, imu)) or camera == imu):
        raise ValueError("camera_topic and imu_topic must be distinct nonempty strings")
    args = [str(bag), f"--camera-topic={camera}", f"--imu-topic={imu}"]
    fields = {"start_ms": 0, "duration_ms": 1, **OPTIONAL_INTEGERS}
    for name, minimum in fields.items():
        if name in entry:
            integer_field(name, entry[name], minimum)
            args.extend(("--" + name.replace("_", "-"), str(entry[name])))

    rows = entry["budgets"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("budgets must be a nonempty list")
    budgets = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"stream", "metric", "max"}
                or not all(isinstance(row[key], str) for key in ("stream", "metric"))):
            raise ValueError("each budget must have a stream string, metric string, and max count")
        integer_field("budget max", row["max"], 0)
        budgets.append((row["stream"], row["metric"], str(row["max"])))
    parse_health_budgets(budgets, {"camera": entry.get("camera_gap_ms"), "imu": entry.get("imu_gap_ms")})
    for budget in budgets:
        args.extend(("--health-budget", *budget))
    return bag, args


def analysis_error(code, message):
    return {"status": "analysis-error", "error": {"code": code, "message": message}}


def analyze_session(bag, args, index):
    try:
        has_metadata = (bag / "metadata.yaml").is_file()
    except OSError:
        return analysis_error("unreadable-bag", "could not inspect the local bag directory")
    if not has_metadata:
        return analysis_error("missing-bag", "bag directory is missing or has no metadata.yaml")
    try:
        child = subprocess.run(
            [sys.executable, ANALYZER_PATH, *args],
            capture_output=True, encoding="utf-8", errors="replace",
        )
    except OSError:
        return analysis_error("analyzer-start", "could not start the single-session analyzer")

    if child.returncode not in (0, HEALTH_GATE_FAILED):
        result = analysis_error(
            "analyzer-exit", "run edge-perception-rosbag for this session to see the analyzer diagnostic",
        )
        result["error"]["analyzer_exit"] = child.returncode
        return result
    passed = child.returncode == 0
    try:
        report = json.loads(child.stdout)
        if report["health_gate"]["passed"] is not passed:
            raise ValueError("report and exit status disagree")
    except (ValueError, KeyError, TypeError):
        return analysis_error("invalid-report", "single-session analyzer did not emit the expected QA report")
    return {
        "status": "pass" if passed else "budget-fail",
        "report_ref": f"/sessions/{index}/report",
        "report": report,
    }


def screen(entries, base):
    ids = Counter(entry["id"] for entry in entries
                  if isinstance(entry, dict) and valid_id(entry.get("id")))
    results, invalid = [], False
    for index, entry in enumerate(entries):
        candidate = entry.get("id") if isinstance(entry, dict) else None
        session_id = candidate if valid_id(candidate) else None
        try:
            if session_id is not None and ids[session_id] > 1:
                raise ValueError("duplicate session id")
            bag, args = session_arguments(entry, base)
        except ValueError as error:
            invalid = True
            outcome = analysis_error("invalid-session", str(error))
        else:
            outcome = analyze_session(bag, args, index)
        results.append({"id": session_id, **outcome})
    return results, invalid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="local version 1 JSON session manifest")
    args = parser.parse_args()
    output = {"batch_schema": 1}
    results, invalid = [], False
    try:
        path = args.manifest.resolve()
        entries = read_manifest(path)
    except (OSError, RuntimeError, ValueError) as error:
        invalid = True
        message = "could not open the manifest" if isinstance(error, (OSError, RuntimeError)) else str(error)
        output["manifest_error"] = message
    else:
        results, invalid = screen(entries, path.parent)
    counts = Counter(result["status"] for result in results)
    output["summary"] = {status: counts[status] for status in ("pass", "budget-fail", "analysis-error")}
    output["sessions"] = results
    print(json.dumps(output, indent=2, allow_nan=False))
    return 2 if invalid else int(bool(counts["budget-fail"] or counts["analysis-error"]))


if __name__ == "__main__":
    raise SystemExit(main())
