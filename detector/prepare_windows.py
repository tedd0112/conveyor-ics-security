"""Prepare five-second Conveyor Lab traffic summaries and a separate answer key.

Windows are anchored at the start of each recording. The end is exclusive and
partial final windows are dropped. Event intervals supply recording bounds and
evaluation labels. Pause labels and production settings are absent from features.
"""

from __future__ import annotations

import argparse
import csv
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from statistics import median


WINDOW_MS = 5_000
WINDOW_KEY = ("run_id", "window_start_ms", "window_end_ms")
FEATURE_FIELDS = (*WINDOW_KEY, "poll_count", "reply_count", "longest_inter_poll_gap_s", "median_reply_ms")
LABEL_FIELDS = (*WINDOW_KEY, "is_anomaly", "pause_overlap_ms", "anomaly_types", "anomaly_overlap_ms")
TRAFFIC_FIELDS = ("run_id", "elapsed_ms", "request_bytes", "result", "round_trip_ms")
EVENT_FIELDS = ("run_id", "event_type", "start_elapsed_ms", "end_elapsed_ms")
ANOMALY_TYPES = {
    "monitoring_interruption", "slow_replies", "intermittent_timeouts", "variable_latency",
    "reply_outage", "connection_drops", "controller_busy", "polling_gap", "fast_polling",
}


@dataclass(frozen=True)
class LabeledEvent:
    kind: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class Timeline:
    run_id: str
    start_ms: int
    end_ms: int
    anomalies: tuple[LabeledEvent, ...]

    @property
    def pauses(self) -> tuple[tuple[int, int], ...]:
        return tuple((event.start_ms, event.end_ms) for event in self.anomalies
                     if event.kind == "monitoring_interruption")


def recording_pairs(root: Path) -> list[tuple[Path, Path]]:
    if not root.is_dir():
        raise ValueError(f"Recording folder was not found: {root}")
    pairs: dict[tuple[Path, str], dict[str, Path]] = {}
    for path in sorted(root.rglob("*.csv")):
        stem = path.stem.lower()
        prefix, _, suffix = stem.rpartition("-")
        kind = suffix if suffix in {"traffic", "events"} else stem
        if kind in {"traffic", "events"}:
            pairs.setdefault((path.parent, prefix), {})[kind] = path
    if not pairs:
        raise ValueError(f"No Conveyor Lab traffic or event CSVs found in: {root}")
    result = []
    for files in pairs.values():
        if len(files) != 2:
            unmatched = next(iter(files.values()))
            raise ValueError(f"Could not find the matching traffic/event file for: {unmatched}")
        result.append((files["traffic"], files["events"]))
    return result


def csv_rows(path: Path, fields: tuple[str, ...]) -> Iterator[tuple[int, dict[str, str]]]:
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        if reader.fieldnames and len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError(f"{path}: duplicate CSV column names")
        missing = set(fields).difference(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path}: missing columns {', '.join(sorted(missing))}")
        for row in reader:
            if None in row or any(row[field] is None for field in fields):
                raise ValueError(f"{path}:{reader.line_num}: incomplete or malformed CSV row")
            yield reader.line_num, row


def read_timeline(path: Path) -> Timeline:
    rows = list(csv_rows(path, EVENT_FIELDS))
    bounds = [(line, row) for line, row in rows if row["event_type"] == "run"]
    if len(bounds) != 1:
        raise ValueError(f"{path}: expected exactly one run interval")
    _, run = bounds[0]
    run_id = run["run_id"]
    start, end = int(run["start_elapsed_ms"]), int(run["end_elapsed_ms"])
    if not run_id or start < 0 or end - start < WINDOW_MS:
        raise ValueError(f"{path}: the run needs a valid ID and at least five seconds of recording")

    anomalies = []
    for line, row in rows:
        if row["run_id"] != run_id:
            raise ValueError(f"{path}:{line}: event run ID does not match the run interval")
        if row["event_type"] not in ANOMALY_TYPES:
            continue
        event_start, event_end = int(row["start_elapsed_ms"]), int(row["end_elapsed_ms"])
        if not start <= event_start < event_end <= end:
            raise ValueError(f"{path}:{line}: anomaly is empty or outside its run interval")
        anomalies.append(LabeledEvent(row["event_type"], event_start, event_end))
    anomalies.sort(key=lambda event: event.start_ms)
    if any(left.end_ms > right.start_ms for left, right in zip(anomalies, anomalies[1:])):
        raise ValueError(f"{path}: network anomaly intervals overlap")
    return Timeline(run_id, start, end, tuple(anomalies))


def read_traffic(path: Path, timeline: Timeline) -> tuple[list[int], list[tuple[float, float]]]:
    requests = []
    replies = []
    for line, row in csv_rows(path, TRAFFIC_FIELDS):
        elapsed = int(row["elapsed_ms"])
        size = int(row["request_bytes"])
        if (row["run_id"] != timeline.run_id or not timeline.start_ms <= elapsed <= timeline.end_ms
                or size < 0):
            raise ValueError(f"{path}:{line}: traffic row does not match its run interval")
        if size:
            requests.append(elapsed)
        if row["result"] == "ok":
            latency = float(row["round_trip_ms"])
            if not size or not isfinite(latency) or latency < 0:
                raise ValueError(f"{path}:{line}: successful poll has invalid request size or reply time")
            # Use when the reply became observable, so a window never uses a future reply.
            replies.append((elapsed + latency, latency))
    return sorted(requests), sorted(replies)


def traffic_features(timeline: Timeline, requests: list[int], replies: list[tuple[float, float]]):
    """Yield the feature rows from traffic and recording bounds alone."""
    request_index = reply_index = 0
    last_request = timeline.start_ms
    for start in range(timeline.start_ms, timeline.end_ms - WINDOW_MS + 1, WINDOW_MS):
        end = start + WINDOW_MS
        first_request = request_index
        longest_gap = 0
        while request_index < len(requests) and requests[request_index] < end:
            request = requests[request_index]
            longest_gap = max(longest_gap, request - last_request)
            last_request = request
            request_index += 1
        longest_gap = max(longest_gap, end - last_request)

        latencies = []
        while reply_index < len(replies) and replies[reply_index][0] < end:
            latencies.append(replies[reply_index][1])
            reply_index += 1

        yield (timeline.run_id, start, end, request_index - first_request, len(latencies),
               longest_gap / 1000, median(latencies) if latencies else None)


def summarize(timeline: Timeline, requests: list[int], replies: list[tuple[float, float]]):
    features = list(traffic_features(timeline, requests, replies))
    labels = []
    for run_id, start, end, *_ in features:
        overlaps = {}
        for event in timeline.anomalies:
            duration = min(end, event.end_ms) - max(start, event.start_ms)
            if duration > 0:
                overlaps[event.kind] = overlaps.get(event.kind, 0) + duration
        labels.append((run_id, start, end, int(bool(overlaps)), overlaps.get("monitoring_interruption", 0),
                       "|".join(sorted(overlaps)), sum(overlaps.values())))
    return features, labels


def write_csv(path: Path, fields: tuple[str, ...], rows: list) -> None:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(fields)
        writer.writerows(rows)


def prepare(input_dir: Path, output_dir: Path) -> None:
    if output_dir.exists():
        raise ValueError(f"Choose a new output folder to preserve existing files: {output_dir}")
    all_features, all_labels = [], []
    seen = set()
    for traffic_path, event_path in recording_pairs(input_dir):
        timeline = read_timeline(event_path)
        if timeline.run_id in seen:
            raise ValueError(f"Duplicate recording ID: {timeline.run_id}. Keep one copy per run.")
        seen.add(timeline.run_id)
        features, labels = summarize(timeline, *read_traffic(traffic_path, timeline))
        all_features.extend(features)
        all_labels.extend(labels)
        print(f"{timeline.run_id}: {len(features)} windows, {len(timeline.anomalies)} network scenarios")

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".preparing-", dir=output_dir.parent) as temp:
        staged = Path(temp) / "prepared"
        staged.mkdir()
        write_csv(staged / "traffic_windows.csv", FEATURE_FIELDS, all_features)
        write_csv(staged / "window_labels.csv", LABEL_FIELDS, all_labels)
        staged.rename(output_dir)
    print(f"Saved {len(all_features)} windows from {len(seen)} recordings in {output_dir}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="folder containing Conveyor Lab recordings")
    parser.add_argument("output", type=Path, help="new folder for the two prepared CSVs")
    args = parser.parse_args()
    try:
        prepare(args.input.resolve(), args.output.resolve())
    except (ValueError, OSError, csv.Error) as error:
        parser.exit(1, f"Could not prepare recordings: {error}\n")


if __name__ == "__main__":
    main()
