"""Record and verify the integrity of two saved batch QA reports."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from rosbag_batch import invalid_json_constant, unique_object
from rosbag_compare import compare_reports, parse_report


ROLES = ("baseline", "current")
SETTINGS = {
    "batch_schema": 1,
    "comparison_schema": 1,
    "session_key": "id",
    "policy": "budget-crossings-and-review-v1",
}


class IntegrityError(Exception):
    """A file could not be read or written, or an expected digest differed."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def comparison_digest(comparison):
    encoded = json.dumps(comparison, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return digest(encoded.encode("utf-8"))


def relative_report(value, base):
    if (not isinstance(value, str) or not value or not value.strip()
            or any(char in value for char in ("\\", ":", "\0"))):
        raise ValueError("report paths must use portable relative paths")
    path = PurePosixPath(value)
    if path.is_absolute() or value == "." or ".." in path.parts or path.as_posix() != value:
        raise ValueError("report paths must be normalized and remain inside the manifest directory")
    try:
        resolved = (base / path).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("could not resolve relative report path") from None
    if not resolved.is_relative_to(base):
        raise ValueError("report path resolves outside the manifest directory")
    return resolved


def read_bytes(path, label):
    try:
        if path.is_file():
            return path.read_bytes()
    except OSError:
        pass
    raise IntegrityError(f"{label} is missing or unreadable")


def snapshot_reports(base, paths, expected=None):
    snapshots, reports = {}, {}
    for role in ROLES:
        data = read_bytes(relative_report(paths[role], base), f"{role} report")
        sha256 = digest(data)
        if expected is not None and sha256 != expected[role]["sha256"]:
            raise IntegrityError(f"{role} report SHA-256 mismatch")
        try:
            reports[role] = parse_report(data.decode("utf-8"))
        except UnicodeError:
            raise ValueError(f"{role} report is not UTF-8") from None
        except ValueError as error:
            raise ValueError(f"invalid {role} report. {error}") from None
        snapshots[role] = {"path": paths[role], "sha256": sha256}
    comparison = compare_reports(reports["baseline"], reports["current"])
    return snapshots, comparison


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def read_manifest(path):
    data = read_bytes(path, "manifest")
    try:
        manifest = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=invalid_json_constant)
    except (ValueError, RecursionError):
        raise ValueError("manifest must be valid UTF-8 JSON with unique keys") from None
    if (not isinstance(manifest, dict)
            or set(manifest) != {"bundle_schema", "hash_algorithm", "reports", "comparison"}
            or type(manifest["bundle_schema"]) is not int or manifest["bundle_schema"] != 1
            or manifest["hash_algorithm"] != "sha256"):
        raise ValueError("expected bundle schema 1 with SHA-256")
    comparison = manifest["comparison"]
    if (not isinstance(comparison, dict) or set(comparison) != SETTINGS.keys() | {"result_sha256"}
            or any(type(comparison[key]) is not type(value) or comparison[key] != value
                   for key, value in SETTINGS.items()) or not is_digest(comparison["result_sha256"])):
        raise ValueError("unsupported comparison settings or invalid result hash")
    reports = manifest["reports"]
    if not isinstance(reports, dict) or set(reports) != set(ROLES):
        raise ValueError("manifest needs baseline and current reports")
    for entry in reports.values():
        if (not isinstance(entry, dict) or set(entry) != {"path", "sha256"}
                or not isinstance(entry["path"], str) or not is_digest(entry["sha256"])):
            raise ValueError("each report must specify a path and a lowercase SHA-256 hash")
    return manifest


def write_manifest(path, manifest):
    data = (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    try:
        with path.open("xb") as destination:
            destination.write(data)
    except FileExistsError:
        raise IntegrityError("manifest already exists") from None
    except OSError:
        raise IntegrityError("could not write the manifest") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="write a new integrity manifest")
    create.add_argument("manifest", type=Path)
    create.add_argument("baseline", help="baseline report path relative to the manifest")
    create.add_argument("current", help="current report path relative to the manifest")
    verify = commands.add_parser("verify", help="check inputs and reproduce the comparison digest")
    verify.add_argument("manifest", type=Path)
    args = parser.parse_args()

    try:
        base = args.manifest.parent.resolve()
        if args.command == "create":
            reports, comparison = snapshot_reports(base, {
                "baseline": args.baseline, "current": args.current,
            })
            write_manifest(args.manifest, {
                "bundle_schema": 1, "hash_algorithm": "sha256", "reports": reports,
                "comparison": {**SETTINGS, "result_sha256": comparison_digest(comparison)},
            })
            status = "created"
        else:
            manifest = read_manifest(args.manifest)
            reports = manifest["reports"]
            _, comparison = snapshot_reports(
                base, {role: reports[role]["path"] for role in ROLES}, expected=reports,
            )
            if comparison_digest(comparison) != manifest["comparison"]["result_sha256"]:
                raise IntegrityError("reproduced comparison SHA-256 mismatch")
            status = "verified"
    except (OSError, RuntimeError):
        print(json.dumps({"status": "error", "message": "could not resolve manifest directory"}))
        return 1
    except IntegrityError as error:
        print(json.dumps({"status": "error", "message": str(error)}))
        return 1
    except ValueError as error:
        print(json.dumps({"status": "error", "message": str(error)}))
        return 2

    print(json.dumps({"status": status, "comparison_summary": comparison["summary"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
