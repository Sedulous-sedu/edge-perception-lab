"""Compare two saved version 1 batch rosbag QA reports."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sys

from rosbag_alignment import HEALTH_BUDGET_FIELDS
from rosbag_batch import invalid_json_constant, unique_object, valid_id


INPUT_STATUSES = ("pass", "budget-fail", "analysis-error")
REVIEW = ("incompatible", "missing", "new", "analysis-error")
OUTCOMES = ("regression", "improvement", "stable", *REVIEW)
TEXT_SETTINGS = (
    "camera_topic", "imu_topic", "source", "capture_clock", "arrival_clock", "window_origin",
)
INTEGER_SETTINGS = {
    "start_ms": 0, "duration_ms": 1, "tolerance_ms": 0, "wait_ms": 0,
    "capacity": 1, "imu_offset_ms": None,
}


def natural(value, minimum=0):
    return type(value) is int and (minimum is None or value >= minimum)


def normalize_session(row):
    status = row["status"]
    if status == "analysis-error":
        if not isinstance(row["error"]["code"], str) or not row["error"]["code"]:
            raise ValueError("analysis-error requires an error code")
        return {"status": status}
    if status not in ("pass", "budget-fail"):
        raise ValueError("unknown session status")
    report = row["report"]
    if not natural(report["alignment_schema"], 1) or report["alignment_schema"] != 1:
        raise ValueError("expected alignment schema 1")
    settings = report["settings"]
    for key in TEXT_SETTINGS:
        if not isinstance(settings[key], str) or not settings[key].strip():
            raise ValueError(f"invalid {key} setting")
    if settings["camera_topic"] == settings["imu_topic"]:
        raise ValueError("camera and IMU topics must differ")
    for key, minimum in INTEGER_SETTINGS.items():
        if not natural(settings[key], minimum):
            raise ValueError(f"invalid {key} setting")
    config = {key: settings[key] for key in (*TEXT_SETTINGS, *INTEGER_SETTINGS)}

    gate = report["health_gate"]
    health = report["stream_health"]
    if not isinstance(gate["checks"], list) or not gate["checks"]:
        raise ValueError("health gate must contain checks")
    checks = {}
    for check in gate["checks"]:
        stream, metric = check["stream"], check["metric"]
        if stream not in ("camera", "imu") or metric not in HEALTH_BUDGET_FIELDS:
            raise ValueError("unknown budget stream or metric")
        key = (stream, metric)
        if key in checks:
            raise ValueError("duplicate budget check")
        limit, observed = check["limit"], check["observed"]
        measured = health[stream][HEALTH_BUDGET_FIELDS[metric]]
        if not (natural(limit) and natural(observed) and natural(measured)
                and measured == observed and check["passed"] is (observed <= limit)):
            raise ValueError("inconsistent budget count, limit, or outcome")
        if metric == "receive-gaps":
            threshold = health[stream]["receive_gap_threshold_ms"]
            if not natural(threshold):
                raise ValueError("receive-gap budget lacks a measured threshold")
            config[f"{stream}_gap_ms"] = threshold
        checks[key] = (limit, observed)
    passed = all(observed <= limit for limit, observed in checks.values())
    if gate["passed"] is not passed or (status == "pass") != passed:
        raise ValueError("session status and budget outcomes disagree")
    return {"status": status, "settings": config, "checks": checks}


def index_report(payload):
    if (not isinstance(payload, dict) or not natural(payload.get("batch_schema"), 1)
            or payload["batch_schema"] != 1 or "manifest_error" in payload):
        raise ValueError("expected a completed batch schema 1 report")
    rows = payload.get("sessions")
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty sessions list")
    sessions = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not valid_id(row.get("id")):
            raise ValueError(f"session at index {index} requires a valid ID")
        session_id = row["id"]
        if session_id in sessions:
            raise ValueError(f"duplicate session ID at index {index}")
        try:
            sessions[session_id] = normalize_session(row)
        except (KeyError, TypeError, ValueError) as error:
            detail = str(error) if isinstance(error, ValueError) else "missing or malformed fields"
            raise ValueError(f"session at index {index}: {detail}") from None
    counts = Counter(session["status"] for session in sessions.values())
    summary = payload.get("summary")
    if (not isinstance(summary, dict) or set(summary) != set(INPUT_STATUSES)
            or any(not natural(summary[key]) or summary[key] != counts[key] for key in INPUT_STATUSES)):
        raise ValueError("batch summary counts do not match its sessions")
    return sessions


def read_report(path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        raise ValueError("could not read report as UTF-8") from None
    return parse_report(text)


def parse_report(text):
    try:
        payload = json.loads(text, object_pairs_hook=unique_object, parse_constant=invalid_json_constant)
    except json.JSONDecodeError as error:
        raise ValueError(f"malformed JSON at line {error.lineno}, column {error.colno}") from None
    except (ValueError, RecursionError):
        raise ValueError("JSON has duplicate keys, unsupported values, or excessive nesting") from None
    return index_report(payload)


def compare_session(session_id, before, after):
    result = {
        "id": session_id,
        "baseline_status": before["status"] if before else None,
        "current_status": after["status"] if after else None,
    }
    if before is None or after is None:
        return {**result, "change": "new" if before is None else "missing"}
    if "analysis-error" in (before["status"], after["status"]):
        return {**result, "change": "analysis-error"}

    old_settings, new_settings = before["settings"], after["settings"]
    changed_settings = sorted(key for key in old_settings.keys() | new_settings.keys()
                              if old_settings.get(key) != new_settings.get(key))
    old_checks, new_checks = before["checks"], after["checks"]
    changed_budgets = []
    for key in sorted(old_checks.keys() | new_checks.keys()):
        old_limit = old_checks.get(key, (None, None))[0]
        new_limit = new_checks.get(key, (None, None))[0]
        if old_limit != new_limit:
            changed_budgets.append({
                "stream": key[0], "metric": key[1],
                "baseline_limit": old_limit, "current_limit": new_limit,
            })
    if changed_settings or changed_budgets:
        return {
            **result, "change": "incompatible",
            "settings_changed": changed_settings, "budgets_changed": changed_budgets,
        }

    checks = []
    for stream, metric in sorted(old_checks):
        limit, old_count = old_checks[stream, metric]
        _, new_count = new_checks[stream, metric]
        change = "stable"
        if old_count <= limit < new_count:
            change = "regression"
        elif new_count <= limit < old_count:
            change = "improvement"
        checks.append({
            "stream": stream, "metric": metric, "limit": limit,
            "baseline": old_count, "current": new_count, "delta": new_count - old_count,
            "change": change,
        })
    changes = {check["change"] for check in checks}
    change = "regression" if "regression" in changes else "improvement" if "improvement" in changes else "stable"
    return {**result, "change": change, "checks": checks}


def compare_reports(baseline, current):
    sessions = [compare_session(key, baseline.get(key), current.get(key))
                for key in sorted(baseline.keys() | current.keys())]
    counts = Counter(row["change"] for row in sessions)
    summary = {outcome: counts[outcome] for outcome in OUTCOMES}
    return {"comparison_schema": 1, "summary": summary, "sessions": sessions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="baseline batch JSON report")
    parser.add_argument("current", type=Path, help="current batch JSON report")
    args = parser.parse_args()
    inputs, errors = {}, {}
    for label, path in (("baseline", args.baseline), ("current", args.current)):
        try:
            inputs[label] = read_report(path)
        except ValueError as error:
            errors[label] = str(error)
    if errors:
        print(json.dumps({"comparison_schema": 1, "input_errors": errors}, indent=2))
        print(f"Invalid input report(s): {', '.join(errors)}", file=sys.stderr)
        return 2

    report = compare_reports(inputs["baseline"], inputs["current"])
    summary = report["summary"]
    print(json.dumps(report, indent=2))
    review = sum(summary[key] for key in REVIEW)
    print(f"Sessions {len(report['sessions'])} | Regressions {summary['regression']} | "
          f"Improvements {summary['improvement']} | Review required {review}", file=sys.stderr)
    return 3 if review else int(bool(summary["regression"]))


if __name__ == "__main__":
    raise SystemExit(main())
