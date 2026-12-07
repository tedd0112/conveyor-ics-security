"""Compare a frozen Conveyor Lab detector with the three-second no-reply rule."""

from __future__ import annotations

import argparse
import csv
import json
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median

from .normal_profile import NormalProfileModel, load_profile
from .prepare_windows import (
    FEATURE_FIELDS, WINDOW_MS, read_timeline, read_traffic, recording_pairs, summarize,
)
from .train import load_selected_windows
from .window_data import NumericWindow


THREE_SECONDS_MS = 3_000
METHODS = ("normal_profile", "three_second_rule")


@dataclass(frozen=True)
class Alert:
    start_ms: float
    end_ms: float
    score: float | None = None
    evidence_feature: str | None = None


def model_alerts(model: NormalProfileModel, windows: list[tuple[int, NumericWindow]]) -> list[Alert]:
    alerts: list[Alert] = []
    opened: tuple[int, float, str] | None = None
    for end, features in windows:
        assessment = model.assess(features)
        if assessment.is_anomaly:
            if opened is None:
                strongest = assessment.window_score.evidence[0]
                opened = (end, assessment.window_score.score, strongest.name)
        elif opened is not None:
            start, score, feature = opened
            alerts.append(Alert(start, end, score, feature))
            opened = None
    if opened is not None:
        start, score, feature = opened
        if start < windows[-1][0]:
            alerts.append(Alert(start, windows[-1][0], score, feature))
    return alerts


def rule_alerts(start: int, end: int, replies: list[tuple[float, float]]) -> list[Alert]:
    """Replay the simulator's time-since-last-successful-reply rule continuously."""
    alerts = []
    last_reply = start
    receipt_times = [time for time, _ in replies if start <= time < end]
    for next_reply in [*receipt_times, end]:
        alert_start = last_reply + THREE_SECONDS_MS
        if alert_start < next_reply:
            alerts.append(Alert(alert_start, next_reply))
        last_reply = next_reply
    return alerts


def event_results(pauses: list[tuple[int, int]], alerts: list[Alert]) -> list[float | None]:
    return [
        next((round((alert.start_ms - start) / 1000, 3)
              for alert in alerts if start <= alert.start_ms < end), None)
        for start, end in pauses
    ]


def evaluate(model_path: Path, features_path: Path, recordings: Path, output: Path) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new report path to preserve the existing evaluation: {output}")
    artifact, model = load_profile(model_path, WINDOW_MS)
    held_out = artifact["held_out_runs"]
    selected = set(held_out)
    if not selected or selected.intersection(artifact["training_runs"]):
        raise ValueError("The model must identify held-out runs separate from training.")
    if selected.intersection(artifact["calibration_runs"]):
        raise ValueError("Calibration runs must stay out of final evaluation.")
    windows, _ = load_selected_windows(features_path, selected, model.features)
    if dict(Counter(key[0] for key in windows)) != held_out:
        raise ValueError("Held-out feature counts differ from the saved model's run split.")

    runs = []
    seen = set()
    normal_ms = 0
    normal_alerts = Counter()
    delays: dict[str, list[float]] = {name: [] for name in METHODS}
    for traffic_path, event_path in recording_pairs(recordings):
        timeline = read_timeline(event_path)
        if timeline.run_id not in selected:
            continue
        if len(timeline.anomalies) != len(timeline.pauses):
            raise ValueError("This evaluator measures monitoring pauses. Use a multi-scenario "
                             "comparison for recordings with other network faults.")
        if timeline.run_id in seen:
            raise ValueError(f"Duplicate held-out raw recording: {timeline.run_id}")
        seen.add(timeline.run_id)
        requests, replies = read_traffic(traffic_path, timeline)
        raw_features, _ = summarize(timeline, requests, replies)
        expected = {
            tuple(row[:3]): dict(zip(FEATURE_FIELDS[3:], row[3:])) for row in raw_features
        }
        prepared = {key: values for key, values in windows.items() if key[0] == timeline.run_id}
        if expected != prepared:
            raise ValueError(f"Held-out features do not match raw recording {timeline.run_id}.")

        model_input = [(key[2], values) for key, values in sorted(prepared.items())]
        start, end = timeline.start_ms, model_input[-1][0]
        if any(right > end for _, right in timeline.pauses):
            raise ValueError(f"An interruption falls outside complete windows: {timeline.run_id}")
        pauses = list(timeline.pauses)
        alerts = {
            "normal_profile": model_alerts(model, model_input),
            "three_second_rule": rule_alerts(start, end, replies),
        }
        matched_delays = {name: event_results(pauses, episodes) for name, episodes in alerts.items()}
        for name, matches in matched_delays.items():
            delays[name].extend(delay for delay in matches if delay is not None)
        if not pauses:
            normal_ms += end - start
            for name, episodes in alerts.items():
                normal_alerts[name] += len(episodes)
        runs.append({
            "run_id": timeline.run_id,
            "duration_s": (end - start) / 1000,
            "windows": len(model_input),
            "pauses": [
                {"start_ms": left, "end_ms": right,
                 "detection_delay_s": {name: matched_delays[name][i] for name in METHODS}}
                for i, (left, right) in enumerate(pauses)
            ],
            "alerts": {name: [asdict(alert) for alert in episodes] for name, episodes in alerts.items()},
        })
    if seen != selected:
        raise ValueError(f"Missing raw held-out recordings: {', '.join(sorted(selected - seen))}")
    pause_count = sum(len(run["pauses"]) for run in runs)
    result = {
        "model_artifact": str(model_path.resolve()),
        "threshold": model.threshold,
        "held_out_windows": len(windows),
        "pause_events": pause_count,
        "normal_test_seconds": normal_ms / 1000,
        "scoring": {
            "event": "A new alert must start during the recorded pause.",
            "delay": "Time from recorded pause start to the first qualifying alert.",
            "false_alarm": "One alert episode on a held-out recording with no labeled pauses.",
            "timing": "Model scores at each five-second window end. The rule is replayed continuously "
                      "from logged successful-reply times. Both use the complete-window recording span.",
        },
        "comparison": {
            name: {
                "pauses_detected": len(delays[name]),
                "median_detection_delay_s": round(median(delays[name]), 3) if delays[name] else None,
                "normal_false_alerts": normal_alerts[name],
                "normal_false_alerts_per_hour": round(normal_alerts[name] * 3_600_000 / normal_ms, 3)
                if normal_ms else None,
            } for name in METHODS
        },
        "runs": runs,
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".evaluation-", dir=output.parent) as temp:
        staged = Path(temp) / output.name
        staged.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        staged.rename(output)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--features", type=Path, required=True)
    parser.add_argument("--recordings", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = evaluate(args.model, args.features, args.recordings, args.output)
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not evaluate the detector: {error}\n")
    for name, metrics in report["comparison"].items():
        print(f"{name}: {metrics['pauses_detected']}/{report['pause_events']} pauses detected, "
              f"median delay {metrics['median_detection_delay_s']} s, "
              f"{metrics['normal_false_alerts']} false alerts on the normal run")
    print(f"Saved evaluation to {args.output}")


if __name__ == "__main__":
    main()
