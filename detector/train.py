"""Fit and calibrate a Conveyor Lab normal-profile detector by complete run ID."""

from __future__ import annotations

import argparse
import csv
import json
import tempfile
from collections import Counter
from datetime import datetime, timezone
from math import ceil
from pathlib import Path

from .normal_profile import FeatureSpec, NormalProfileModel
from .prepare_windows import WINDOW_KEY, WINDOW_MS, csv_rows
from .window_data import NumericWindow, WindowKey, numeric_window, read_feature_rows, window_key


FEATURES = (
    FeatureSpec("poll_count", minimum_scale=1.0),
    FeatureSpec("reply_count", minimum_scale=1.0),
    FeatureSpec("longest_inter_poll_gap_s", minimum_scale=0.1),
    FeatureSpec("median_reply_ms", minimum_scale=0.25, allow_missing=True),
)
QUANTILE = 0.99


def load_selected_windows(
    path: Path, selected_runs: set[str], feature_specs: tuple[FeatureSpec, ...] = FEATURES,
) -> tuple[dict[WindowKey, NumericWindow], Counter[str]]:
    windows: dict[WindowKey, NumericWindow] = {}
    held_out: Counter[str] = Counter()
    for _, row in read_feature_rows(path, feature_specs):
        run_id = row["run_id"]
        if run_id not in selected_runs:
            held_out[run_id] += 1
            continue
        key = window_key(row)
        if key in windows:
            raise ValueError(f"Duplicate feature window: {key}")
        windows[key] = numeric_window(row, feature_specs)

    missing = selected_runs.difference(key[0] for key in windows)
    if missing:
        raise ValueError(f"No windows for selected runs: {', '.join(sorted(missing))}")
    return windows, held_out


def require_healthy_labels(path: Path, expected: set[WindowKey], selected_runs: set[str]) -> None:
    """Use labels to verify the split, separate from the features passed to the model."""
    seen = set()
    for _, row in csv_rows(path, (*WINDOW_KEY, "is_anomaly", "pause_overlap_ms")):
        if row["run_id"] not in selected_runs:
            continue
        key = window_key(row)
        if key not in expected or key in seen:
            raise ValueError(f"Unexpected or duplicate label window: {key}")
        if int(row["is_anomaly"]) != 0 or int(row["pause_overlap_ms"]) != 0:
            raise ValueError(f"Selected run {key[0]} contains a labeled interruption.")
        seen.add(key)
    if seen != expected:
        raise ValueError(f"Missing healthy labels for {len(expected - seen)} selected windows.")


def train(
    feature_path: Path, label_path: Path, training_ids: list[str], calibration_ids: list[str],
    output: Path,
) -> None:
    if output.exists():
        raise ValueError(f"Choose a new output folder to preserve previous runs: {output}")
    training = set(training_ids)
    calibration = set(calibration_ids)
    if len(training) != len(training_ids) or len(calibration) != len(calibration_ids):
        raise ValueError("Provide each selected run ID once.")
    if not training or not calibration or training & calibration:
        raise ValueError("Training and calibration require separate, nonempty sets of runs.")
    selected = training | calibration

    log: list[str] = []

    def report(message: str) -> None:
        print(message, flush=True)
        log.append(message)

    report("1. Reading five-second windows and checking the run split.")
    windows, held_out = load_selected_windows(feature_path, selected)
    require_healthy_labels(label_path, set(windows), selected)
    counts = Counter(key[0] for key in windows)
    fit_windows = [features for key, features in windows.items() if key[0] in training]
    calibration_windows = [features for key, features in windows.items() if key[0] in calibration]
    for run_id in training_ids:
        report(f"   Training:    {run_id}  ({counts[run_id]} healthy windows)")
    for run_id in calibration_ids:
        report(f"   Calibration: {run_id}  ({counts[run_id]} healthy windows)")
    report(f"   Final test: {len(held_out)} held-out runs, {held_out.total()} windows. No scores computed.")

    report(f"2. Fitting the normal profile on {len(fit_windows)} training windows.")
    model = NormalProfileModel(FEATURES).fit(fit_windows)
    profile = model.fitted_parameters()
    for item in profile:
        report(f"   {item['name']}: center={item['center']:.6g}, scale={item['scale']:.6g}")

    report(f"3. Calibrating the alert cutoff on {len(calibration_windows)} different healthy windows.")
    threshold = model.calibrate(calibration_windows, quantile=QUANTILE)
    rank = ceil(QUANTILE * len(calibration_windows))
    report(f"   Threshold: {threshold:.6g} (rank {rank}/{len(calibration_windows)} at quantile {QUANTILE}).")
    report("   A future score must exceed this threshold to raise an alert.")
    report("4. Saving the learned profile, threshold, and run split. Final evaluation is pending.")

    artifact = {
        "format_version": 1,
        "model": "normal_profile_max_deviation",
        "fitted_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "window_ms": WINDOW_MS,
        "features": profile,
        "threshold": threshold,
        "calibration_quantile": QUANTILE,
        "training_runs": {run_id: counts[run_id] for run_id in training_ids},
        "calibration_runs": {run_id: counts[run_id] for run_id in calibration_ids},
        "held_out_runs": dict(sorted(held_out.items())),
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".training-", dir=output.parent) as temp:
        staged = Path(temp) / "model-run"
        staged.mkdir()
        (staged / "model.json").write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n",
                                          encoding="utf-8")
        (staged / "training.log").write_text("\n".join(log) + "\n", encoding="utf-8")
        staged.rename(output)
    print(f"Saved model.json and training.log in {output}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--features", type=Path, required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--train-run", nargs="+", required=True, metavar="RUN_ID")
    parser.add_argument("--calibration-run", nargs="+", required=True, metavar="RUN_ID")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        train(args.features, args.labels, args.train_run, args.calibration_run, args.output)
    except (ValueError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not train the detector: {error}\n")


if __name__ == "__main__":
    main()
