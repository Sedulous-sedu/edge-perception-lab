"""Fit an offline source-to-reference clock map from explicitly paired anchors."""

import argparse
import csv
from dataclasses import dataclass
from fractions import Fraction
from heapq import merge
import json
from pathlib import Path
import re


MIN_NS = -(1 << 63)
MAX_NS = (1 << 63) - 1


@dataclass(frozen=True)
class ClockFit:
    source_origin_ns: int
    offset_ns_at_origin: Fraction
    drift_ns_per_ns: Fraction

    def predict(self, source_ns):
        return (source_ns + self.offset_ns_at_origin
                + self.drift_ns_per_ns * (source_ns - self.source_origin_ns))


def read_anchors(path, label):
    try:
        with path.open(encoding="utf-8", newline="") as file:
            rows = csv.reader(file, strict=True)
            if next(rows, None) != ["source_ns", "reference_ns"]:
                raise ValueError(f"{label} CSV must start with source_ns,reference_ns")
            anchors = []
            for row in rows:
                if not row:
                    continue
                if len(row) != 2 or any(
                    re.fullmatch(r"[+-]?[0-9]{1,19}", cell.strip()) is None for cell in row
                ):
                    raise ValueError(f"{label} CSV line {rows.line_num} needs two integer nanosecond stamps")
                anchor = tuple(int(cell) for cell in row)
                if any(not MIN_NS <= stamp <= MAX_NS for stamp in anchor):
                    raise ValueError(f"{label} CSV line {rows.line_num} exceeds signed 64-bit nanoseconds")
                anchors.append(anchor)
            return anchors
    except (OSError, UnicodeError, csv.Error):
        raise ValueError(f"could not read {label} as UTF-8 anchor CSV") from None


def validate_anchors(anchors, label, minimum):
    if len(anchors) < minimum:
        raise ValueError(f"{label} requires at least {minimum} anchor pair(s)")
    for anchor in anchors:
        if (not isinstance(anchor, (tuple, list)) or len(anchor) != 2
                or any(type(stamp) is not int or not MIN_NS <= stamp <= MAX_NS for stamp in anchor)):
            raise ValueError(f"{label} requires signed 64-bit integer nanosecond pairs")
    if minimum > 1 and all(source == anchors[0][0] for source, _ in anchors):
        raise ValueError(f"{label} source timestamps have zero span")
    ensure_order(anchors, label)


def ensure_order(anchors, label):
    previous = None
    for anchor in anchors:
        if previous is not None and (anchor[0] <= previous[0] or anchor[1] <= previous[1]):
            raise ValueError(f"{label} source and reference stamps must both strictly increase")
        previous = anchor


def fit_affine(training):
    """Fit reference minus source against centered source time with exact OLS."""
    validate_anchors(training, "training", 2)
    origin = training[0][0]
    count = len(training)
    sum_x = sum_offset = sum_xx = sum_xoffset = 0
    for source, reference in training:
        x = source - origin
        offset = reference - source
        sum_x += x
        sum_offset += offset
        sum_xx += x * x
        sum_xoffset += x * offset
    drift = Fraction(count * sum_xoffset - sum_x * sum_offset, count * sum_xx - sum_x ** 2)
    intercept = (sum_offset - drift * sum_x) / count
    return ClockFit(origin, intercept, drift)


def residual_metrics(fit, anchors):
    residuals = [reference - fit.predict(source) for source, reference in anchors]
    absolute = sorted(abs(residual) for residual in residuals)
    count = len(residuals)
    return {
        "anchors": count,
        "source_span_ns": anchors[-1][0] - anchors[0][0],
        "residuals_ns": [float(residual) for residual in residuals],
        "mean_abs_residual_ns": float(sum(absolute) / count),
        "p95_abs_residual_ns": float(absolute[(95 * count - 1) // 100]),
        "max_abs_residual_ns": float(absolute[-1]),
    }, absolute[-1]


def ratio(value):
    return {"numerator": value.numerator, "denominator": value.denominator}


def calibrate(training, held_out, max_holdout_error_ns=None):
    if (max_holdout_error_ns is not None
            and (type(max_holdout_error_ns) is not int or max_holdout_error_ns < 0)):
        raise ValueError("maximum holdout error must be a nonnegative integer")
    fit = fit_affine(training)
    validate_anchors(held_out, "holdout", 1)
    ensure_order(merge(training, held_out, key=lambda anchor: anchor[0]), "combined splits")
    train_metrics, _ = residual_metrics(fit, training)
    holdout_metrics, holdout_max = residual_metrics(fit, held_out)
    holdout_metrics["outside_training_span"] = sum(
        source < training[0][0] or source > training[-1][0] for source, _ in held_out
    )
    return {
        "clock_calibration_schema": 1,
        "model": {
            "direction": "source_to_reference",
            "source_origin_ns": fit.source_origin_ns,
            "offset_ns_at_origin": ratio(fit.offset_ns_at_origin),
            "drift_ns_per_ns": ratio(fit.drift_ns_per_ns),
            "drift_ppm": float(fit.drift_ns_per_ns * 1_000_000),
        },
        "training": train_metrics,
        "holdout": holdout_metrics,
        "holdout_limit": {
            "max_abs_residual_ns": max_holdout_error_ns,
            "passed": None if max_holdout_error_ns is None else holdout_max <= max_holdout_error_ns,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("training", type=Path, help="paired CSV anchors used to fit the map")
    parser.add_argument("holdout", type=Path, help="separate paired CSV anchors used only for evaluation")
    parser.add_argument("--max-holdout-error-ns", type=int,
                        help="inclusive limit for the maximum absolute holdout residual")
    args = parser.parse_args()
    try:
        report = calibrate(
            read_anchors(args.training, "training"), read_anchors(args.holdout, "holdout"),
            args.max_holdout_error_ns,
        )
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(report, indent=2, allow_nan=False))
    return int(report["holdout_limit"]["passed"] is False)


if __name__ == "__main__":
    raise SystemExit(main())
