"""Train and test a standalone Isolation Forest on saved conveyor recordings."""

from __future__ import annotations

import argparse
import csv
import shutil
import tempfile
from collections import Counter
from pathlib import Path

import joblib

from .evaluate import rule_alerts
from .flow_features import Window
from .ics_flow import QUANTILE, calibrate_threshold, fingerprint, fit_healthy_profile, load_model, save_json, scores
from .prepare_windows import WINDOW_KEY, read_timeline, read_traffic, recording_pairs, traffic_features, write_csv
from .scan import transaction_windows
from .train import FEATURES, load_selected_windows, require_healthy_labels
from .window_data import NumericWindow, WindowKey


FEATURE_NAMES = tuple(feature.name for feature in FEATURES)
REPORT_FIELDS = (*WINDOW_KEY, "score", "threshold", "alert", *FEATURE_NAMES)


def model_windows(raw: dict[WindowKey, NumericWindow]) -> list[Window]:
    # A missing latency occurs when no reply was seen. Reply count remains an explicit feature.
    return [Window(start / 1000, end / 1000, start / 1000,
                   tuple(0.0 if metrics[name] is None else metrics[name] for name in FEATURE_NAMES))
            for (_, start, end), metrics in raw.items()]


def train(features: Path, labels: Path, fit_ids: set[str], cal_ids: set[str], output: Path, seed: int) -> None:
    if output.exists():
        raise ValueError(f"Choose a new model directory: {output}")
    if not fit_ids or not cal_ids or fit_ids & cal_ids:
        raise ValueError("Training and calibration need distinct healthy run IDs.")
    examples, _ = load_selected_windows(features, fit_ids | cal_ids)
    require_healthy_labels(labels, set(examples), fit_ids | cal_ids)
    fit = model_windows({key: value for key, value in examples.items() if key[0] in fit_ids})
    calibration = model_windows({key: value for key, value in examples.items() if key[0] in cal_ids})
    model, manifest = fit_healthy_profile(fit, calibration, seed, features=FEATURE_NAMES)
    manifest.update({"monitoring_point": "Conveyor Lab monitor-to-controller link",
                     "fit_run_ids": sorted(fit_ids), "calibration_run_ids": sorted(cal_ids),
                     "training_features_sha256": fingerprint(features), "training_labels_sha256": fingerprint(labels)})
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-session-train-", dir=output.parent) as temp:
        staged = Path(temp) / "model"
        staged.mkdir()
        joblib.dump(model, staged / "model.joblib", compress=3)
        save_json(staged / "model.json", manifest)
        staged.rename(output)
    print(f"Saved trained model to {output}")


def assessment_rows(windows: dict[WindowKey, NumericWindow], model, threshold: float) -> list[tuple]:
    values = scores(model, model_windows(windows))
    return [(*key, float(score), threshold, int(score > threshold), *(row[field] for field in FEATURE_NAMES))
            for (key, row), score in zip(windows.items(), values, strict=True)]


def recalibrate(features: Path, labels: Path, cal_ids: set[str], parent: Path, output: Path) -> None:
    if output.exists():
        raise ValueError(f"Choose a new model directory: {output}")
    binary = parent / "model.joblib"
    binary_hash = fingerprint(binary)
    manifest, model = load_model(parent, features=FEATURE_NAMES)
    previous_cal = set(manifest["calibration_run_ids"]) | set(manifest.get("prior_calibration_run_ids", ()))
    if not cal_ids or cal_ids & (set(manifest["fit_run_ids"]) | previous_cal):
        raise ValueError("Recalibration requires healthy run IDs the model has not used before.")
    examples, _ = load_selected_windows(features, cal_ids)
    require_healthy_labels(labels, set(examples), cal_ids)
    threshold, alerts = calibrate_threshold(model, model_windows(examples))
    manifest.update({"threshold": threshold, "calibration_quantile": QUANTILE,
                     "calibration_window_count": len(examples), "calibration_alert_count": alerts,
                     "calibration_run_ids": sorted(cal_ids), "prior_calibration_run_ids": sorted(previous_cal),
                     "calibration_features_sha256": fingerprint(features), "calibration_labels_sha256": fingerprint(labels),
                     "source_estimator_sha256": binary_hash})
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-session-recalibrate-", dir=output.parent) as temp:
        staged = Path(temp) / "model"
        staged.mkdir()
        shutil.copyfile(binary, staged / "model.joblib")
        if fingerprint(staged / "model.joblib") != binary_hash:
            raise ValueError("The source estimator changed during recalibration.")
        save_json(staged / "model.json", manifest)
        staged.rename(output)
    print(f"Recalibrated on {len(examples)} healthy windows. Threshold {threshold:.6f}. Saved {output}.")


def evaluate(recordings: Path, model_dir: Path, test_ids: set[str], output: Path) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new evaluation directory: {output}")
    manifest, model = load_model(model_dir, features=FEATURE_NAMES)
    model_runs = set(manifest["fit_run_ids"]) | set(manifest["calibration_run_ids"])
    model_runs.update(manifest.get("prior_calibration_run_ids", ()))
    if not test_ids or test_ids & model_runs:
        raise ValueError("The test runs must be separate from training and calibration.")
    frozen_model = {name: fingerprint(model_dir / name) for name in ("model.joblib", "model.json")}
    threshold = manifest["threshold"]
    seen = set()
    all_rows = []
    results = []
    counts = Counter()
    by_type = {}
    for traffic, events in recording_pairs(recordings):
        timeline = read_timeline(events)
        if timeline.run_id not in test_ids:
            continue
        if timeline.run_id in seen:
            raise ValueError(f"Duplicate test run: {timeline.run_id}")
        seen.add(timeline.run_id)
        requests, replies = read_traffic(traffic, timeline)
        windows = {(run_id, start, end): dict(zip(FEATURE_NAMES, values, strict=True))
                   for run_id, start, end, *values in traffic_features(timeline, requests, replies)}
        rows = assessment_rows(windows, model, threshold)
        all_rows.extend(rows)
        end_of_test = rows[-1][2]
        if any(event.end_ms > end_of_test for event in timeline.anomalies):
            raise ValueError(f"An anomaly falls outside the complete test windows: {timeline.run_id}")
        flagged = [(row[1], row[2]) for row in rows if row[5]]
        model_onsets = [end for index, (_, end) in enumerate(flagged)
                        if index == 0 or flagged[index - 1][1] != flagged[index][0]]
        rule_onsets = [alert.start_ms for alert in rule_alerts(timeline.start_ms, end_of_test, replies)]
        if not timeline.anomalies:
            counts.update(healthy_windows=len(rows), healthy_flagged_windows=len(flagged),
                          healthy_ml_alert_episodes=len(model_onsets), healthy_rule_alert_episodes=len(rule_onsets))
        for event in timeline.anomalies:
            start, end = event.start_ms, event.end_ms
            hit = next((stamp for stamp in model_onsets if start < stamp <= end), None)
            rule_hit = next((stamp for stamp in rule_onsets if start < stamp <= end), None)
            overlap = any(left < end and start < right for left, right in flagged)
            tally = by_type.setdefault(event.kind, {"documented": 0, "ml_new_alerts": 0, "ml_overlaps": 0, "rule_new_alerts": 0})
            tally["documented"] += 1
            tally["ml_new_alerts"] += hit is not None
            tally["ml_overlaps"] += overlap
            tally["rule_new_alerts"] += rule_hit is not None
            results.append({"run_id": timeline.run_id, "type": event.kind, "start_ms": start, "end_ms": end,
                            "ml_overlapping_alert": overlap,
                            "ml_new_alert_delay_s": (hit - start) / 1000 if hit is not None else None,
                            "rule_new_alert_delay_s": round((rule_hit - start) / 1000, 3) if rule_hit is not None else None})
    if seen != test_ids or not results or not counts["healthy_windows"]:
        raise ValueError("Evaluation needs every selected run, including healthy and anomaly recordings.")
    if frozen_model != {name: fingerprint(model_dir / name) for name in frozen_model}:
        raise ValueError("Model artifacts changed during evaluation.")
    report = {"test_run_ids": sorted(seen), "model_sha256": frozen_model, "threshold": threshold,
              "healthy_test": dict(counts), "by_anomaly_type": by_type, "events": results,
              "method": "Compare new alerts during each documented event. Report overlapping ML windows separately. "
                        "False alerts are counted on the separate healthy recording."}
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-session-evaluate-", dir=output.parent) as temp:
        staged = Path(temp) / "evaluation"
        staged.mkdir()
        save_json(staged / "report.json", report)
        write_csv(staged / "test-windows.csv", REPORT_FIELDS, all_rows)
        staged.rename(output)
    print(f"Evaluated {len(seen)} held-out recordings and {len(results)} anomalies. Saved {output}.")
    return report


def scan(traffic: Path, run_id: str, duration: int, model_dir: Path, output: Path) -> None:
    if output.exists():
        raise ValueError(f"Choose a new score file: {output}")
    manifest, model = load_model(model_dir, features=FEATURE_NAMES)
    windows = dict(transaction_windows(traffic, run_id, duration))
    rows = assessment_rows(windows, model, manifest["threshold"])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-session-scan-", dir=output.parent) as temp:
        staged = Path(temp) / "scores.csv"
        write_csv(staged, REPORT_FIELDS, rows)
        staged.rename(output)
    print(f"Scored {len(rows)} windows and flagged {sum(row[5] for row in rows)}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    trainer = modes.add_parser("train")
    recalibrator = modes.add_parser("recalibrate")
    for mode in (trainer, recalibrator):
        mode.add_argument("--features", type=Path, required=True)
        mode.add_argument("--labels", type=Path, required=True)
        mode.add_argument("--calibration-run", nargs="+", required=True)
    trainer.add_argument("--fit-run", nargs="+", required=True)
    trainer.add_argument("--seed", type=int, default=42)
    evaluator = modes.add_parser("evaluate")
    evaluator.add_argument("--recordings", type=Path, required=True)
    evaluator.add_argument("--test-run", nargs="+", required=True)
    scanner = modes.add_parser("scan")
    scanner.add_argument("--traffic", type=Path, required=True)
    scanner.add_argument("--run-id", required=True)
    scanner.add_argument("--duration-ms", type=int, required=True)
    for mode in (recalibrator, evaluator, scanner):
        mode.add_argument("--model", type=Path, required=True)
    for mode in (trainer, recalibrator, evaluator, scanner):
        mode.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "train":
            train(args.features, args.labels, set(args.fit_run), set(args.calibration_run), args.output, args.seed)
        elif args.command == "recalibrate":
            recalibrate(args.features, args.labels, set(args.calibration_run), args.model, args.output)
        elif args.command == "evaluate":
            evaluate(args.recordings, args.model, set(args.test_run), args.output)
        else:
            scan(args.traffic, args.run_id, args.duration_ms, args.model, args.output)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not {args.command} conveyor data: {error}\n")


if __name__ == "__main__":
    main()
