"""Read the traffic-window format shared by fitting and offline scoring."""

from __future__ import annotations

from pathlib import Path

from .normal_profile import FeatureSpec
from .prepare_windows import WINDOW_KEY, WINDOW_MS, csv_rows


WindowKey = tuple[str, int, int]
NumericWindow = dict[str, float | None]


def window_key(row: dict[str, str]) -> WindowKey:
    run_id = row["run_id"]
    start, end = int(row["window_start_ms"]), int(row["window_end_ms"])
    if not run_id.strip() or start < 0 or end - start != WINDOW_MS:
        raise ValueError(f"Expected a run ID and a complete five-second window: {run_id!r}.")
    return run_id, start, end


def read_feature_rows(path: Path, feature_specs: tuple[FeatureSpec, ...]):
    fields = (*WINDOW_KEY, *(feature.name for feature in feature_specs))
    yield from csv_rows(path, fields)


def numeric_window(row: dict[str, str], feature_specs: tuple[FeatureSpec, ...]) -> NumericWindow:
    features = {}
    for feature in feature_specs:
        cell = row[feature.name].strip()
        features[feature.name] = float(cell) if cell else None
    return features
