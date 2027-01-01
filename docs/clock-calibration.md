# Offline clock calibration from paired anchors

Supply two UTF-8 CSV files with the header `source_ns,reference_ns`. Every row must contain two signed 64-bit integer nanosecond timestamps that refer to the same event. Establish those pairs independently before running the command. The CLI uses at least two training anchors and at least one separate holdout anchor. Timestamps must strictly increase in both clocks within each file and when the files are merged on source time. Duplicate stamps and conflicting clock order are invalid.

## Reproduce the generated experiment

```sh
python3 -m pip install -e .
edge-perception-clock-calibrate examples/clock_training_anchors.csv \
    examples/clock_holdout_anchors.csv --max-holdout-error-ns 40
```

The fictional anchors start near a Unix-scale epoch. They were generated with a **+5,000,000 ns** offset at the first training anchor and **+25 ppm** drift. Training noise is `[30, -30, -30, 30]` ns and holdout noise is `[10, -20, 30, -40]` ns.

| Measured from the example | Value |
| --- | ---: |
| Fitted offset at source origin | +5,000,000 ns |
| Fitted drift | +25 ppm |
| Holdout mean absolute residual | 25 ns |
| Holdout p95 and maximum absolute residual | 40 ns |
| Holdout anchors outside the training span | 1 |

The 40 ns inclusive limit passes. Running the same command with a 39 ns limit emits the same fit and residuals and exits `1`. An invalid input exits `2`. A completed run exits `0` if the limit passes or is omitted. The limit status is `null` when no limit is supplied.

## Interpret the fit

The mapping estimates **reference nanoseconds from source nanoseconds**.

```text
estimated reference = source + offset at origin + drift × (source − source origin)
```

The source origin is the first training source stamp. A positive offset means the estimated reference stamp is larger at that origin. Drift in ppm is the dimensionless drift coefficient multiplied by 1,000,000. A positive drift means the reference ticks faster per unit of source time.

Ordinary least squares fits reference-minus-source differences against source time relative to the origin. Integer accumulators and rational coefficients preserve nanosecond distinctions at large epochs. The model reports its two coefficients as exact numerator and denominator pairs. Residuals are observed reference minus estimated reference, in input order. The displayed metrics use floating-point numbers and p95 is nearest rank. The optional limit is evaluated against the exact maximum absolute holdout residual.

The fit assumes a single affine relationship and correct anchor pairing. A small training span can make the rate estimate sensitive to noise. Clock resets, mispaired events and outliers can invalidate the fit. A low training residual can also occur with only two anchors. Use holdout residuals to assess prediction and treat estimates outside the training span as extrapolation. This is an offline experiment with generated data. The alignment and rosbag tools retain their existing fixed-offset behavior, and the experiment provides no evidence of physical sensor synchronization or transport latency.
