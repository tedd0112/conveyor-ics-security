"""Score saved ICS traffic with a fitted model and export the alert evidence."""

from __future__ import annotations

import argparse
import csv
import tempfile
from collections.abc import Iterable
from pathlib import Path

from .normal_profile import NormalProfileModel, load_profile
from .prepare_windows import FEATURE_FIELDS, WINDOW_KEY, WINDOW_MS, Timeline, read_traffic, traffic_features
from .window_data import NumericWindow, WindowKey, numeric_window, read_feature_rows, window_key


ASSESSMENT_FIELDS = (*WINDOW_KEY, "alert", "score", "threshold", "top_feature", "observed",
                     "healthy_median", "signed_deviation", "missing_features")


def prepared_windows(path: Path, model: NormalProfileModel) -> Iterable[tuple[WindowKey, NumericWindow]]:
    seen = set()
    for line, row in read_feature_rows(path, model.features):
        try:
            key = window_key(row)
            if key in seen:
                raise ValueError(f"Duplicate window: {key}")
            seen.add(key)
            yield key, numeric_window(row, model.features)
        except ValueError as error:
            raise ValueError(f"{path}:{line}: {error}") from error


def transaction_windows(path: Path, run_id: str, duration_ms: int) -> Iterable[tuple[WindowKey, NumericWindow]]:
    if not run_id.strip() or duration_ms < WINDOW_MS:
        raise ValueError("Provide a run ID and a recording duration of at least 5000 ms.")
    timeline = Timeline(run_id, 0, duration_ms, ())
    requests, replies = read_traffic(path, timeline)
    for run, start, end, *values in traffic_features(timeline, requests, replies):
        yield (run, start, end), dict(zip(FEATURE_FIELDS[len(WINDOW_KEY):], values, strict=True))


def write_assessments(output: Path, model: NormalProfileModel,
                      windows: Iterable[tuple[WindowKey, NumericWindow]]) -> tuple[int, int]:
    if output.exists():
        raise ValueError(f"Choose a new report path: {output}")
    count = alerts = 0
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".scanning-", dir=output.parent) as temp:
        staged = Path(temp) / "assessments.csv"
        with staged.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(ASSESSMENT_FIELDS)
            for key, features in windows:
                try:
                    result = model.assess(features)
                except ValueError as error:
                    raise ValueError(f"Could not score window {key}: {error}") from error
                score = result.window_score
                strongest = score.evidence[0]
                writer.writerow((*key, int(result.is_anomaly), score.score, result.threshold,
                                 strongest.name, strongest.observed, strongest.normal_center,
                                 strongest.signed_deviation, "|".join(score.missing_features)))
                count += 1
                alerts += result.is_anomaly
        if not count:
            raise ValueError("The input contains no complete windows.")
        staged.rename(output)
    return count, alerts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True, help="fitted model.json")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--features", type=Path, help="prepared five-second feature CSV")
    inputs.add_argument("--traffic", type=Path, help="one saved request/reply CSV")
    parser.add_argument("--run-id", help="recording ID for --traffic")
    parser.add_argument("--duration-ms", type=int, help="total capture duration for --traffic")
    parser.add_argument("--output", type=Path, required=True, help="new assessment CSV")
    args = parser.parse_args()
    if args.traffic is not None and (args.run_id is None or args.duration_ms is None):
        parser.error("--traffic requires --run-id and --duration-ms")
    if args.features is not None and (args.run_id is not None or args.duration_ms is not None):
        parser.error("--run-id and --duration-ms apply to --traffic only")

    try:
        _, model = load_profile(args.model, WINDOW_MS)
        windows = (prepared_windows(args.features, model) if args.features is not None
                   else transaction_windows(args.traffic, args.run_id, args.duration_ms))
        count, alerts = write_assessments(args.output, model, windows)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not scan traffic: {error}\n")
    print(f"Assessed {count} windows, flagged {alerts}. Report saved to {args.output}")


if __name__ == "__main__":
    main()
