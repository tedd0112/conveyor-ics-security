"""Compare a frozen conveyor model, recalibration, and fitting on longer healthy runs."""

from __future__ import annotations

import argparse
import csv
import json
import tempfile
from pathlib import Path
from statistics import median

from .conveyor_sessions import evaluate, recalibrate, train
from .ics_flow import fingerprint, save_json
from .prepare_windows import WINDOW_MS, prepare


def load_groups(recordings: Path) -> dict[str, set[str]]:
    runs = json.loads((recordings / "manifest.json").read_text(encoding="utf-8"))
    groups: dict[str, set[str]] = {name: set() for name in ("fit", "calibration", "healthy-test", "fault-test")}
    seen = set()
    for run in runs:
        run_id = run["run_id"]
        if run_id in seen:
            raise ValueError(f"Duplicate recording ID in the trial manifest: {run_id}")
        seen.add(run_id)
        group, _, _ = run["case"].partition("/")
        if group not in groups:
            raise ValueError(f"Unexpected recording group: {group}")
        groups[group].add(run_id)
    if not all(groups.values()):
        raise ValueError("The trial needs disjoint fitting, calibration, healthy test, and fault test recordings.")
    return groups


def summarize(report: dict, model_path: Path) -> dict:
    manifest = json.loads((model_path / "model.json").read_text(encoding="utf-8"))
    healthy = report["healthy_test"]
    duration = healthy["healthy_windows"] * WINDOW_MS / 1000
    delays = [event["ml_new_alert_delay_s"] for event in report["events"] if event["ml_new_alert_delay_s"] is not None]
    hits = {f"{event['run_id']}:{event['start_ms']}" for event in report["events"]
            if event["ml_new_alert_delay_s"] is not None}
    return {"fit_window_count": manifest["fit_window_count"],
            "calibration_window_count": manifest["calibration_window_count"],
            "calibration_alert_count": manifest["calibration_alert_count"],
            "threshold": report["threshold"], "healthy_test_seconds": duration,
            "healthy_test_windows": healthy["healthy_windows"],
            "healthy_flagged_windows": healthy["healthy_flagged_windows"],
            "healthy_alert_episodes": healthy["healthy_ml_alert_episodes"],
            "healthy_alert_episodes_per_hour": healthy["healthy_ml_alert_episodes"] * 3600 / duration,
            "documented_fault_events": len(report["events"]), "new_alerts_during_fault_events": len(delays),
            "median_new_alert_delay_s": median(delays) if delays else None,
            "events_with_new_alerts": sorted(hits), "by_anomaly_type": report["by_anomaly_type"]}


def compare(recordings: Path, original: Path, output: Path, seed: int) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new trial output directory: {output}")
    groups = load_groups(recordings)
    test_ids = groups["healthy-test"] | groups["fault-test"]
    original_hash = fingerprint(original / "model.joblib")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-calibration-trial-", dir=output.parent) as temp:
        staged = Path(temp) / "trial"
        staged.mkdir()
        prepared = staged / "windows"
        prepare(recordings, prepared)
        features, labels = prepared / "traffic_windows.csv", prepared / "window_labels.csv"
        recalibrated = staged / "recalibrated-model"
        extended = staged / "extended-fit-model"
        recalibrate(features, labels, groups["calibration"], original, recalibrated)
        train(features, labels, groups["fit"], groups["calibration"], extended, seed)
        if fingerprint(recalibrated / "model.joblib") != original_hash:
            raise ValueError("The recalibrated estimator differs from the original.")

        models = {"original": original, "recalibrated": recalibrated, "extended-fit": extended}
        results = {}
        for name, model in models.items():
            report = evaluate(recordings, model, test_ids, staged / f"{name}-evaluation")
            results[name] = summarize(report, model)
        baseline = results["original"]
        for name in ("recalibrated", "extended-fit"):
            result = results[name]
            result["reduced_healthy_alert_episodes"] = result["healthy_alert_episodes"] < baseline["healthy_alert_episodes"]
            result["retained_all_original_detections"] = set(baseline["events_with_new_alerts"]).issubset(result["events_with_new_alerts"])

        comparison = {"run_ids_by_split": {name: sorted(ids) for name, ids in groups.items()},
                      "original_estimator_sha256": original_hash,
                      "metric": "Compare false alert episodes on the same complete healthy runs. "
                                "A preserved detection is a new alert in each documented fault the original caught.",
                      "model_results": results}
        save_json(staged / "comparison.json", comparison)
        staged.rename(output)
    return comparison


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recordings", type=Path, required=True)
    parser.add_argument("--original", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        comparison = compare(args.recordings, args.original, args.output, args.seed)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not complete the calibration trial: {error}\n")
    for name, result in comparison["model_results"].items():
        print(f"{name}: {result['healthy_alert_episodes']} healthy alert episodes, "
              f"new alerts in {result['new_alerts_during_fault_events']}/{result['documented_fault_events']} fault events")


if __name__ == "__main__":
    main()
