"""Fit an Isolation Forest with request and reply gaps in place of window counts."""

from __future__ import annotations

import argparse
import csv
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from statistics import median

import joblib

from .flow_features import Window
from .ics_flow import fit_healthy_profile, save_json
from .prepare_windows import WINDOW_MS, Timeline, read_timeline, read_traffic, recording_pairs


FEATURES = ("longest_request_gap_s", "longest_reply_gap_s", "median_reply_ms")


def gaps(times: Sequence[float], start: int, end: int) -> Iterator[tuple[float, slice]]:
    last = float(start)
    index = 0
    for stop in range(start + WINDOW_MS, end + 1, WINDOW_MS):
        first = index
        longest = 0.0
        while index < len(times) and times[index] < stop:
            longest = max(longest, times[index] - last)
            last = times[index]
            index += 1
        yield max(longest, stop - last) / 1000, slice(first, index)


def read_windows(traffic: Path, timeline: Timeline) -> list[Window]:
    requests, replies = read_traffic(traffic, timeline)
    request_gaps = gaps(requests, timeline.start_ms, timeline.end_ms)
    reply_gaps = gaps([stamp for stamp, _ in replies], timeline.start_ms, timeline.end_ms)
    windows = []
    for index, ((request_gap, _), (reply_gap, observed)) in enumerate(zip(request_gaps, reply_gaps, strict=True)):
        start = timeline.start_ms + index * WINDOW_MS
        receipt_times = [latency for _, latency in replies[observed]]
        latency = median(receipt_times) if receipt_times else 0.0
        windows.append(Window(start / 1000, (start + WINDOW_MS) / 1000, start / 1000,
                              (request_gap, reply_gap, latency)))
    return windows


def healthy_recordings(root: Path) -> tuple[set[str], list[Window]]:
    runs = set()
    windows = []
    for traffic, events in recording_pairs(root):
        timeline = read_timeline(events)
        if timeline.anomalies or timeline.run_id in runs:
            raise ValueError(f"Expected a unique healthy recording: {timeline.run_id}")
        runs.add(timeline.run_id)
        windows.extend(read_windows(traffic, timeline))
    return runs, windows


def train(fit_path: Path, cal_path: Path, output: Path, seed: int) -> None:
    if output.exists():
        raise ValueError(f"Choose a new model directory: {output}")
    fit_runs, fit = healthy_recordings(fit_path)
    cal_runs, calibration = healthy_recordings(cal_path)
    if fit_runs & cal_runs:
        raise ValueError("Training and calibration runs must be separate.")
    model, manifest = fit_healthy_profile(fit, calibration, seed, features=FEATURES)
    manifest.update({"monitoring_point": "Conveyor Lab monitor-to-controller link",
                     "fit_run_ids": sorted(fit_runs), "calibration_run_ids": sorted(cal_runs)})
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-cadence-train-", dir=output.parent) as temp:
        staged = Path(temp) / "model"
        staged.mkdir()
        joblib.dump(model, staged / "model.joblib", compress=3)
        save_json(staged / "model.json", manifest)
        staged.rename(output)
    print(f"Saved cadence model to {output}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fit", type=Path, required=True)
    parser.add_argument("--calibration", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    try:
        train(args.fit, args.calibration, args.output, args.seed)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not fit the cadence model: {error}\n")


if __name__ == "__main__":
    main()
