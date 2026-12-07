"""Score saved conveyor traffic with Isolation Forest and transaction checks."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import tempfile
from collections import Counter, deque
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

import numpy as np

from . import conveyor_cadence
from .conveyor_sessions import FEATURE_NAMES, assessment_rows
from .evaluate import THREE_SECONDS_MS, rule_alerts
from .ics_flow import fingerprint, load_model, save_json, scores
from .prepare_windows import TRAFFIC_FIELDS, WINDOW_MS, Timeline, csv_rows, read_timeline, recording_pairs, write_csv
from .scan import transaction_windows


SLOW_QUANTILE = 0.995
SLOW_PAIR_GAP_MS = 2500
TIMEOUT_LOOKBACK_MS = 10000
TIMEOUT_OBSERVATION_MS = 700
EPISODE_GAP_MS = 5000
EVIDENCE_FIELDS = ("run_id", "elapsed_ms", "channel", "observed", "cutoff")


@dataclass(frozen=True)
class Poll:
    observed_ms: float
    result: str
    latency_ms: float | None = None


@dataclass(frozen=True, order=True)
class Evidence:
    time_ms: float
    channel: str
    observed: float
    cutoff: float
    active_until_ms: float | None = field(default=None, compare=False)


def read_polls(path: Path, run_id: str, duration: int) -> list[Poll]:
    polls = []
    for line, row in csv_rows(path, TRAFFIC_FIELDS):
        sent = int(row["elapsed_ms"])
        outcome = row["result"]
        if row["run_id"] != run_id or not 0 <= sent <= duration:
            raise ValueError(f"{path}:{line}: transaction is outside its recording")
        if outcome == "ok":
            latency = float(row["round_trip_ms"])
            if not isfinite(latency) or latency < 0:
                raise ValueError(f"{path}:{line}: invalid reply time")
            polls.append(Poll(sent + latency, outcome, latency))
        elif outcome in {"timeout", "connection_error", "protocol_error"}:
            if int(row["request_bytes"]) > 0 and outcome == "timeout":
                polls.append(Poll(sent + TIMEOUT_OBSERVATION_MS, outcome))
            else:
                polls.append(Poll(sent, "other_error"))
        else:
            raise ValueError(f"{path}:{line}: unknown transaction outcome {outcome!r}")
    return sorted((poll for poll in polls if poll.observed_ms <= duration), key=lambda poll: poll.observed_ms)


def pair_latency(previous: Poll, current: Poll) -> float | None:
    if (previous.latency_ms is None or current.latency_ms is None
            or current.observed_ms - previous.observed_ms > SLOW_PAIR_GAP_MS):
        return None
    return min(previous.latency_ms, current.latency_ms)


def transaction_evidence(polls: list[Poll], slow_cutoff: float) -> list[Evidence]:
    evidence = []
    previous = None
    recent_timeouts: deque[float] = deque()
    for poll in polls:
        now = poll.observed_ms
        if previous is not None and poll.latency_ms is not None:
            pair = pair_latency(previous, poll)
            if pair is not None and pair > slow_cutoff:
                evidence.append(Evidence(now, "sustained_slow_replies", poll.latency_ms, slow_cutoff))
        previous = poll
        if poll.result == "timeout":
            while recent_timeouts and now - recent_timeouts[0] > TIMEOUT_LOOKBACK_MS:
                recent_timeouts.popleft()
            recent_timeouts.append(now)
            if len(recent_timeouts) >= 2:
                evidence.append(Evidence(now, "repeated_timeouts", len(recent_timeouts), 2))
    return evidence


def new_episodes(evidence: list[Evidence]) -> list[Evidence]:
    episodes = []
    last_active = None
    for item in evidence:
        if last_active is None or item.time_ms - last_active > EPISODE_GAP_MS:
            episodes.append(item)
        end = item.active_until_ms if item.active_until_ms is not None else item.time_ms
        last_active = end if last_active is None else max(last_active, end)
    return episodes


def confirmed_forest_windows(evidence: list[Evidence], required: int) -> list[Evidence]:
    confirmed = []
    previous_close = None
    consecutive = 0
    for window in evidence:
        if previous_close is None or window.time_ms - previous_close != WINDOW_MS:
            consecutive = 0
        consecutive += 1
        if consecutive >= required:
            confirmed.append(window)
        previous_close = window.time_ms
    return confirmed


def load_forest(directory: Path) -> tuple[dict, object]:
    manifest = json.loads((directory / "model.json").read_text(encoding="utf-8"))
    features = tuple(manifest["features"])
    if features not in (FEATURE_NAMES, conveyor_cadence.FEATURES):
        raise ValueError("The detector requires a conveyor Isolation Forest feature set.")
    return load_model(directory, features=features)


def settings(directory: Path) -> tuple[dict, dict, object]:
    signals = json.loads((directory / "signals.json").read_text(encoding="utf-8"))
    latency = signals["latency_threshold_ms"]
    confirmation = signals.get("forest_confirmation_windows", 1)
    outage = signals.get("outage_after_ms")
    if (signals["format_version"] != 1 or not isfinite(latency) or latency < 0
            or type(confirmation) is not int or confirmation not in (1, 2)
            or (outage is not None and outage != THREE_SECONDS_MS)):
        raise ValueError("Invalid transaction signal settings.")
    checksums = signals["forest_sha256"]
    if set(checksums) != {"model.joblib", "model.json"} or any(
        fingerprint(directory / name) != checksum for name, checksum in checksums.items()
    ):
        raise ValueError("The saved Isolation Forest no longer matches the calibrated detector.")
    manifest, model = load_forest(directory)
    return signals, manifest, model


def save_detector(output: Path, forest: Path, signals: dict) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-hybrid-save-", dir=output.parent) as temp:
        staged = Path(temp) / "detector"
        staged.mkdir()
        for name, checksum in signals["forest_sha256"].items():
            shutil.copyfile(forest / name, staged / name)
            if fingerprint(staged / name) != checksum:
                raise ValueError("The source Isolation Forest changed while saving the detector.")
        save_json(staged / "signals.json", signals)
        staged.rename(output)


def healthy_polls(recordings: list[Path]) -> dict[str, list[Poll]]:
    runs = {}
    for folder in recordings:
        for traffic, events in recording_pairs(folder):
            timeline = read_timeline(events)
            if timeline.anomalies or timeline.run_id in runs or timeline.start_ms != 0:
                raise ValueError("Calibration requires unique healthy recordings starting at zero.")
            polls = read_polls(traffic, timeline.run_id, timeline.end_ms)
            if not polls or any(poll.latency_ms is None for poll in polls):
                raise ValueError(f"Calibration requires successful observations: {timeline.run_id}")
            runs[timeline.run_id] = polls
    return runs


def calibrate(recordings: Path, forest: Path, output: Path) -> None:
    if output.exists():
        raise ValueError(f"Choose a new detector directory: {output}")
    runs = healthy_polls([recordings])
    latencies = [poll.latency_ms for polls in runs.values() for poll in polls]
    if len(latencies) < 200:
        raise ValueError("Provide at least 200 healthy replies for the latency percentile.")
    load_forest(forest)
    checksums = {name: fingerprint(forest / name) for name in ("model.joblib", "model.json")}
    cutoff = float(np.quantile(latencies, SLOW_QUANTILE, method="higher"))
    save_detector(output, forest, {"format_version": 1, "forest_sha256": checksums,
                  "calibration_run_ids": sorted(runs), "healthy_reply_count": len(latencies),
                  "latency_quantile": SLOW_QUANTILE, "latency_threshold_ms": cutoff,
                  "slow_pair_gap_ms": SLOW_PAIR_GAP_MS, "timeout_lookback_ms": TIMEOUT_LOOKBACK_MS,
                  "timeout_observation_ms": TIMEOUT_OBSERVATION_MS, "new_episode_gap_ms": EPISODE_GAP_MS})
    print(f"Calibrated on {len(latencies)} healthy replies. Slow-reply cutoff: {cutoff:.3f} ms.")


def set_confirmation(source: Path, output: Path, windows: int) -> None:
    if output.exists():
        raise ValueError(f"Choose a new detector directory: {output}")
    if type(windows) is not int or windows not in (1, 2):
        raise ValueError("Choose one or two consecutive windows for confirmation.")
    signals, _, _ = settings(source)
    signals["forest_confirmation_windows"] = windows
    save_detector(output, source, signals)
    print(f"Saved detector requiring {windows} consecutive above-threshold model windows.")


def tune_alerts(source: Path, recordings: list[Path], output: Path) -> None:
    if output.exists():
        raise ValueError(f"Choose a new detector directory: {output}")
    signals, _, _ = settings(source)
    runs = healthy_polls(recordings)
    pair_values = [value for polls in runs.values() for previous, current in zip(polls, polls[1:])
                   if (value := pair_latency(previous, current)) is not None]
    if not pair_values:
        raise ValueError("Provide healthy recordings with consecutive successful replies.")
    previous_cutoff = signals["latency_threshold_ms"]
    cutoff = max(previous_cutoff, max(pair_values))
    signals.update({"outage_after_ms": THREE_SECONDS_MS, "latency_threshold_ms": cutoff,
                    "prior_latency_threshold_ms": previous_cutoff,
                    "healthy_reply_pair_count": len(pair_values), "slow_pair_development_run_ids": sorted(runs),
                    "latency_threshold_policy": "Keep the previous cutoff or raise it to the largest minimum latency in an eligible healthy reply pair, whichever is higher."})
    save_detector(output, source, signals)
    print(f"Enabled three-second outage alerts. Slow-reply cutoff: {cutoff:.3f} ms from {len(pair_values)} healthy reply pairs.")


def score_recording(traffic: Path, run_id: str, duration: int, config: dict, forest: dict, model) -> list[Evidence]:
    threshold = forest["threshold"]
    if tuple(forest["features"]) == conveyor_cadence.FEATURES:
        if not run_id.strip() or duration < WINDOW_MS:
            raise ValueError("Provide a run ID and at least five seconds of recorded traffic.")
        cadence = conveyor_cadence.read_windows(traffic, Timeline(run_id, 0, duration, ()))
        values = scores(model, cadence)
        forest_evidence = [Evidence(index * WINDOW_MS, "isolation_forest", float(value), threshold)
                           for index, value in enumerate(values, 1) if value > threshold]
    else:
        windows = dict(transaction_windows(traffic, run_id, duration))
        rows = assessment_rows(windows, model, threshold)
        forest_evidence = [Evidence(row[2], "isolation_forest", row[3], row[4]) for row in rows if row[5]]
    evidence = confirmed_forest_windows(forest_evidence, config.get("forest_confirmation_windows", 1))
    polls = read_polls(traffic, run_id, duration)
    evidence.extend(transaction_evidence(polls, config["latency_threshold_ms"]))
    if config.get("outage_after_ms") is not None:
        replies = [(poll.observed_ms, poll.latency_ms) for poll in polls if poll.latency_ms is not None]
        evidence.extend(Evidence(alert.start_ms, "no_reply", THREE_SECONDS_MS, THREE_SECONDS_MS, alert.end_ms)
                        for alert in rule_alerts(0, duration, replies))
    return sorted(evidence)


def evidence_fields(config: dict) -> tuple[str, ...]:
    return (*EVIDENCE_FIELDS, "active_until_ms") if config.get("outage_after_ms") is not None else EVIDENCE_FIELDS


def evidence_rows(run_id: str, items: list[Evidence], include_end: bool) -> list[tuple]:
    return [(run_id, item.time_ms, item.channel, item.observed, item.cutoff, item.active_until_ms)
            if include_end else (run_id, item.time_ms, item.channel, item.observed, item.cutoff)
            for item in items]


def evaluate(recordings: Path, model_dir: Path, output: Path, *, development: bool = False) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new evaluation directory: {output}")
    config, forest, model = settings(model_dir)
    files = ("model.joblib", "model.json", "signals.json")
    original_hashes = {name: fingerprint(model_dir / name) for name in files}
    exposed = set(config["calibration_run_ids"]) | set(forest["fit_run_ids"]) | set(forest["calibration_run_ids"])
    exposed.update(forest.get("prior_calibration_run_ids", ()))
    if not development:
        exposed.update(config.get("slow_pair_development_run_ids", ()))
    manifest = json.loads((recordings / "manifest.json").read_text(encoding="utf-8"))
    expected = {row["run_id"]: row["case"].partition("/")[0] for row in manifest}
    if not expected or len(expected) != len(manifest) or expected.keys() & exposed:
        raise ValueError("The holdout manifest must identify unique runs never used by the detector.")
    healthy = Counter()
    by_type = {}
    event_results = []
    rows = []
    fields = evidence_fields(config)
    seen = set()
    for traffic, events in recording_pairs(recordings):
        timeline = read_timeline(events)
        run_id = timeline.run_id
        group = "fault-test" if timeline.anomalies else "healthy-test"
        if run_id in seen or expected.get(run_id) != group or timeline.start_ms != 0:
            raise ValueError(f"Recording does not match the held-out test manifest: {run_id}")
        seen.add(run_id)
        evidence = score_recording(traffic, run_id, timeline.end_ms, config, forest, model)
        rows.extend(evidence_rows(run_id, evidence, "active_until_ms" in fields))
        combined = new_episodes(evidence)
        ml_only = new_episodes([item for item in evidence if item.channel == "isolation_forest"])
        if not timeline.anomalies:
            healthy.update(recordings=1, duration_ms=timeline.end_ms, combined_false_episodes=len(combined),
                           forest_false_episodes=len(ml_only))
        for event in timeline.anomalies:
            result = {"type": event.kind, "run_id": run_id}
            counts = by_type.setdefault(event.kind, {"documented": 0, "combined_detected": 0, "forest_detected": 0})
            counts["documented"] += 1
            for name, onsets in (("combined", combined), ("forest", ml_only)):
                hit = next((item for item in onsets if event.start_ms < item.time_ms <= event.end_ms), None)
                result[f"{name}_channel"] = None if hit is None else hit.channel
                result[f"{name}_delay_s"] = None if hit is None else round((hit.time_ms - event.start_ms) / 1000, 3)
                counts[f"{name}_detected"] += hit is not None
            event_results.append(result)
    if seen != set(expected) or not healthy["recordings"] or not event_results:
        raise ValueError("The full holdout needs both healthy and labeled fault recordings.")
    if original_hashes != {name: fingerprint(model_dir / name) for name in files}:
        raise ValueError("Detector files changed during evaluation.")
    report = {"detector_sha256": original_hashes, "healthy_test": dict(healthy), "by_anomaly_type": by_type,
              "event_results": event_results, "test_run_ids": sorted(seen),
              "method": "A fault is detected when an alert episode begins during the event. "
                        "Evidence observations at most five seconds apart belong to one episode. "
                        "Timeout completion is estimated from the monitor's configured 700 ms deadline."}
    if development:
        report["scope"] = "Development replay. Healthy recordings used to tune the reply-pair cutoff can be present."
    if config.get("outage_after_ms") is not None:
        report["method"] += " No-reply evidence remains active until the next successful reply or the capture ends."
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".conveyor-hybrid-evaluate-", dir=output.parent) as temp:
        staged = Path(temp) / "evaluation"
        staged.mkdir()
        save_json(staged / "report.json", report)
        write_csv(staged / "evidence.csv", fields, rows)
        staged.rename(output)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    calibration = modes.add_parser("calibrate")
    confirmation = modes.add_parser("set-confirmation")
    tuning = modes.add_parser("tune-alerts")
    evaluation = modes.add_parser("evaluate")
    scanning = modes.add_parser("scan")
    for action in (calibration, evaluation):
        action.add_argument("--recordings", type=Path, required=True)
    tuning.add_argument("--recordings", type=Path, nargs="+", required=True)
    evaluation.add_argument("--development", action="store_true", help="label the evaluation as a development replay")
    for action in (calibration, confirmation, tuning, evaluation, scanning):
        action.add_argument("--model", type=Path, required=True)
        action.add_argument("--output", type=Path, required=True)
    scanning.add_argument("--traffic", type=Path, required=True)
    scanning.add_argument("--run-id", required=True)
    scanning.add_argument("--duration-ms", type=int, required=True)
    confirmation.add_argument("--windows", choices=(1, 2), type=int, default=2)
    args = parser.parse_args()
    try:
        if args.command == "calibrate":
            calibrate(args.recordings, args.model, args.output)
        elif args.command == "set-confirmation":
            set_confirmation(args.model, args.output, args.windows)
        elif args.command == "tune-alerts":
            tune_alerts(args.model, args.recordings, args.output)
        elif args.command == "evaluate":
            report = evaluate(args.recordings, args.model, args.output, development=args.development)
            for kind, counts in report["by_anomaly_type"].items():
                print(f"{kind}: combined {counts['combined_detected']}/{counts['documented']}, "
                      f"Isolation Forest {counts['forest_detected']}/{counts['documented']}")
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".conveyor-hybrid-scan-", dir=args.output.parent) as temp:
                if args.output.exists():
                    raise ValueError(f"Choose a new score file: {args.output}")
                config, forest, model = settings(args.model)
                items = score_recording(args.traffic, args.run_id, args.duration_ms, config, forest, model)
                staged = Path(temp) / "evidence.csv"
                fields = evidence_fields(config)
                write_csv(staged, fields, evidence_rows(args.run_id, items, "active_until_ms" in fields))
                staged.rename(args.output)
                print(f"Reported {len(new_episodes(items))} alert episodes and {len(items)} observations.")
    except (ValueError, KeyError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not {args.command} the conveyor detector: {error}\n")


if __name__ == "__main__":
    main()
