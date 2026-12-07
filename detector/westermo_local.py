"""Fit and evaluate a monitoring-point baseline on disjoint Westermo time blocks."""

from __future__ import annotations

import argparse
import csv
import tempfile
from math import floor
from pathlib import Path
from zipfile import BadZipFile

import joblib

from .flow_features import WINDOW_SECONDS, Window, read_windows
from .ics_flow import ASSESSMENT_FIELDS, assessment_rows, fingerprint, fit_healthy_profile, load_model, save_json, scores
from .prepare_windows import csv_rows, write_csv
from .westermo_transfer import EVENT_CLOCK_OFFSET_S, SOURCE, Event, align_events, assess_tap, extract_flows, read_events


TAP = "bottom"
FIT_MINUTES = 45
TEST_START_MINUTES = 65
RECOVERY_SECONDS = 10
BENIGN_FLOW_LABELS = {"Normal", "GOOD-SSH"}


def scoring_boundary(windows: list[Window], events: list[Event], minutes: int) -> float:
    target = windows[0].start + minutes * 60
    boundary = next((window.start for window in windows if window.start >= target
                     and all(not event.start < window.start < event.end for event in events)), None)
    if boundary is None:
        raise ValueError(f"No event-free split boundary at or after minute {minutes}.")
    return boundary


def healthy_windows(windows: list[Window], events: list[Event], flows: Path) -> set[float]:
    origin = windows[0].start
    anomaly_buckets = set()
    for _, row in csv_rows(flows, ("end", "IT_M_Label", "NST_M_Label")):
        if any(row[field] not in BENIGN_FLOW_LABELS for field in ("IT_M_Label", "NST_M_Label")):
            anomaly_buckets.add(floor((float(row["end"]) - origin) / WINDOW_SECONDS))
    bad_events = [event for event in events if event.abnormal]
    return {window.start for index, window in enumerate(windows)
            if window.values[0] and index not in anomaly_buckets
            and all(window.end <= event.start or event.end + RECOVERY_SECONDS <= window.earliest_flow_start
                    for event in bad_events)}


def score_test(directory: Path, name: str, model, manifest: dict, test: list[Window],
               events: list[Event], healthy: set[float]) -> dict:
    threshold = manifest["threshold"]
    values = scores(model, test)
    path = directory / f"{name}-windows.csv"
    write_csv(path, ASSESSMENT_FIELDS, assessment_rows(test, values, threshold))
    result = assess_tap(path, events, directory / f"{name}-events.csv")
    normal = [bool(value > threshold) for window, value in zip(test, values, strict=True)
              if window.start in healthy]
    return {"threshold": threshold, "screened_healthy_windows": len(normal),
            "screened_healthy_alert_windows": sum(normal), **result}


def evaluate(source: Path, original: Path, output: Path, seed: int) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new report directory: {output}")
    raw_events = read_events(source / "events.txt")
    events = [Event(event.tag, event.start + EVENT_CLOCK_OFFSET_S, event.end + EVENT_CLOCK_OFFSET_S)
              for event in raw_events]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".westermo-local-", dir=output.parent) as temp:
        scratch = Path(temp)
        flows = extract_flows(source, TAP, scratch)
        alignment = align_events(flows, raw_events)
        windows = read_windows(flows)
        healthy = healthy_windows(windows, events, flows)
        fit_end = scoring_boundary(windows, events, FIT_MINUTES)
        test_start = scoring_boundary(windows, events, TEST_START_MINUTES)
        fit = [window for window in windows if window.start in healthy and window.end <= fit_end]
        calibration = [window for window in windows if window.start in healthy
                       and fit_end <= window.earliest_flow_start and window.end <= test_start]
        test = [window for window in windows if test_start <= window.earliest_flow_start]
        if not fit or not calibration or not test or not healthy.intersection(window.start for window in test):
            raise ValueError("The capture has insufficient disjoint fitting, calibration, or test data.")
        holdout_events = [event for event in events if event.start >= test[0].start and event.end <= test[-1].end]
        if not any(event.abnormal for event in holdout_events):
            raise ValueError("The test block contains no complete documented abnormal intervals.")

        model, manifest = fit_healthy_profile(fit, calibration, seed)
        manifest.update({"monitoring_point": TAP, "source": SOURCE,
                         "training_flows_sha256": fingerprint(flows),
                         "events_sha256": fingerprint(source / "events.txt"),
                         "capture_start_unix_s": windows[0].start,
                         "split_seconds_from_capture_start": {"fit_end": fit_end - windows[0].start,
                                                              "calibration_end": test_start - windows[0].start},
                         "healthy_recovery_exclusion_seconds": RECOVERY_SECONDS})
        staged = scratch / "results"
        model_dir = staged / "model"
        model_dir.mkdir(parents=True)
        joblib.dump(model, model_dir / "model.joblib", compress=3)
        save_json(model_dir / "model.json", manifest)
        local_manifest, local_model = load_model(model_dir)
        original_manifest, original_model = load_model(original)
        report = {
            "source": SOURCE,
            "attribution": "Strandberg, Söderman, Dehlaghi-Ghadim, Leon Ortiz, Markovic, Punnekkat, "
                           "Helali Moghadam, and Buffoni. The Westermo network traffic data set (2023). CC BY 4.0.",
            "monitoring_point": TAP,
            "clock_alignment": alignment,
            "scope": "Chronologically separated blocks from one recording at one point. No independent session.",
            "split_rule": "Boundaries are the first five-second boundary at or after minute 45 and minute 65 "
                          "that does not split a documented event. Windows with flows starting before the block are excluded.",
            "healthy_selection": "Observed traffic with no abnormal flow label under either published labeling "
                                 "strategy, outside documented abnormal intervals and the first ten seconds of recovery.",
            "event_metric": "Overlap counts any flagged window intersecting a documented event. A new alert "
                            "counts only when an alert episode begins with a flagged window closing inside the event.",
            "background_metric": "All windows outside documented abnormal events, including recovery. "
                                 "Screened healthy windows apply the stricter training-data criteria.",
            "split_seconds_from_capture_start": manifest["split_seconds_from_capture_start"],
            "fit_healthy_windows": len(fit), "calibration_healthy_windows": len(calibration),
            "test_windows": len(test), "test_abnormal_events": sum(event.abnormal for event in holdout_events),
            "original_benchmark_model": score_test(staged, "original", original_model, original_manifest, test, holdout_events, healthy),
            "local_monitoring_point_model": score_test(staged, "local", local_model, local_manifest, test, holdout_events, healthy),
        }
        save_json(staged / "report.json", report)
        staged.rename(output)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--original", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        report = evaluate(args.source, args.original, args.output, args.seed)
    except (ValueError, KeyError, OSError, csv.Error, BadZipFile) as error:
        parser.exit(1, f"Could not evaluate the local Westermo baseline: {error}\n")
    for name in ("original_benchmark_model", "local_monitoring_point_model"):
        results = report[name]
        print(f"{name}: {results['screened_healthy_alert_windows']}/{results['screened_healthy_windows']} "
              f"screened healthy windows flagged; new alerts in "
              f"{results['abnormal_events_with_new_alert_within_event']}/{report['test_abnormal_events']} anomaly intervals.")


if __name__ == "__main__":
    main()
