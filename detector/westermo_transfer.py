"""Evaluate a frozen ICS-Flow detector on the independent Westermo recording."""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .ics_flow import fingerprint, save_json, scan
from .prepare_windows import csv_rows, write_csv


TAPS = ("left", "bottom", "right")
EVENT_CLOCK_OFFSET_S = -3600
EVENT_MARKER = re.compile(r"^\[(\d+\.\d+) -- [^\]]+\] \[((?:GOOD|BAD)-.+)-(START|END)\]")
SOURCE = "https://github.com/westermo/network-traffic-dataset"


@dataclass(frozen=True)
class Event:
    tag: str
    start: float
    end: float

    @property
    def abnormal(self) -> bool:
        return self.tag.startswith("BAD-")


def read_events(path: Path) -> list[Event]:
    opened = {}
    events = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        marker = EVENT_MARKER.match(line)
        if marker is None:
            continue
        stamp, tag, action = marker.groups()
        time = float(stamp)
        if action == "START":
            if tag in opened:
                raise ValueError(f"Repeated event start: {tag}")
            opened[tag] = time
        else:
            start = opened.pop(tag, None)
            if start is None or start >= time:
                raise ValueError(f"Unpaired or invalid event end: {tag}")
            events.append(Event(tag, start, time))
    if opened or not events:
        raise ValueError("The event log contains missing or unpaired event markers.")
    return sorted(events, key=lambda event: event.start)


def align_events(flows: Path, events: list[Event]) -> dict:
    offsets = (0, EVENT_CLOCK_OFFSET_S)
    matches = Counter()
    labeled = 0
    intervals_by_tag = {}
    for event in events:
        intervals_by_tag.setdefault(event.tag, []).append(event)
    for _, row in csv_rows(flows, ("start", "end", "IT_B_Label", "IT_M_Label")):
        if row["IT_B_Label"] != "1":
            continue
        labeled += 1
        start, end = float(row["start"]), float(row["end"])
        intervals = intervals_by_tag.get(row["IT_M_Label"], ())
        for offset in offsets:
            matches[offset] += any(event.start + offset <= end and start < event.end + offset
                                   for event in intervals)
    if not labeled or matches[EVENT_CLOCK_OFFSET_S] / labeled < 0.99 or matches[0] >= matches[EVENT_CLOCK_OFFSET_S]:
        raise ValueError(f"The publisher's timing labels did not verify event clock alignment: {flows}")
    return {"positive_timing_labeled_flows": labeled, "same_tag_overlap_unadjusted": matches[0],
            "same_tag_overlap_adjusted": matches[EVENT_CLOCK_OFFSET_S]}


def extract_flows(source: Path, tap: str, scratch: Path) -> Path:
    archive_path = source / f"output_{tap}.zip"
    flow_path = scratch / f"output_{tap}.csv"
    with ZipFile(archive_path) as archive:
        member = archive.getinfo(flow_path.name)
        if member.file_size > 32_000_000:
            raise ValueError(f"Flow file exceeds the expected size: {archive_path}")
        with archive.open(member) as input_file, flow_path.open("xb") as output_file:
            shutil.copyfileobj(input_file, output_file)
    return flow_path


def assess_tap(assessment: Path, events: list[Event], details: Path) -> dict:
    fields = ("window_start_unix_s", "window_end_unix_s", "alert", "flow_count")
    windows = [(float(row[fields[0]]), float(row[fields[1]]), row["alert"] == "1", int(row["flow_count"]) == 0)
               for _, row in csv_rows(assessment, fields)]
    if not windows or any(event.start < windows[0][0] or event.end > windows[-1][1] for event in events):
        raise ValueError(f"Some event intervals fall outside complete scored windows: {assessment}")
    abnormal = [event for event in events if event.abnormal]
    background = [alert for start, end, alert, _ in windows
                  if all(end <= event.start or event.end <= start for event in abnormal)]
    alerts = [(start, end) for start, end, alert, _ in windows if alert]
    onsets = [(start, end) for index, (start, end, alert, _) in enumerate(windows)
              if alert and (index == 0 or not windows[index - 1][2])]
    by_tag = {}
    rows = []
    for event in events:
        overlap = next((end for start, end in alerts if event.start < end and start < event.end), None)
        onset = any(event.start < end <= event.end for _, end in onsets)
        totals = by_tag.setdefault(event.tag, {"documented": 0, "overlap_alerts": 0, "new_alerts": 0})
        totals["documented"] += 1
        totals["overlap_alerts"] += overlap is not None
        totals["new_alerts"] += onset
        rows.append((event.tag, event.start, event.end, int(overlap is not None), int(onset),
                     round(overlap - event.start, 3) if overlap is not None else None))

    write_csv(details, ("event", "start_unix_s", "end_unix_s", "overlap_alert", "new_alert_within_event",
                        "first_overlapping_alert_delay_s"), rows)
    abnormal_totals = [count for tag, count in by_tag.items() if tag.startswith("BAD-")]
    return {
        "scored_windows": len(windows), "alert_windows": len(alerts),
        "empty_windows": sum(empty for _, _, _, empty in windows),
        "background_windows": len(background), "background_alert_windows": sum(background),
        "background_alert_rate": sum(background) / len(background) if background else None,
        "abnormal_events_with_overlapping_alert": sum(count["overlap_alerts"] for count in abnormal_totals),
        "abnormal_events_with_new_alert_within_event": sum(count["new_alerts"] for count in abnormal_totals),
        "by_event": by_tag,
    }


def evaluate(source: Path, model: Path, output: Path) -> dict:
    if output.exists():
        raise ValueError(f"Choose a new report directory: {output}")
    raw_events = read_events(source / "events.txt")
    events = [Event(event.tag, event.start + EVENT_CLOCK_OFFSET_S, event.end + EVENT_CLOCK_OFFSET_S)
              for event in raw_events]
    model_files = [model / name for name in ("model.joblib", "model.json")]
    original_model = {path.name: fingerprint(path) for path in model_files}
    manifest = json.loads(model_files[1].read_text(encoding="utf-8"))
    report = {
        "source": SOURCE,
        "attribution": "Strandberg, Söderman, Dehlaghi-Ghadim, Leon Ortiz, Markovic, Punnekkat, "
                       "Helali Moghadam, and Buffoni. The Westermo network traffic data set (2023). CC BY 4.0.",
        "dataset": "Reduced flow exports from three monitoring points on one independent recording.",
        "original_model_sha256": original_model,
        "threshold": manifest["threshold"],
        "event_log_offset_seconds": EVENT_CLOCK_OFFSET_S,
        "event_log_sha256": fingerprint(source / "events.txt"),
        "documented_abnormal_intervals": sum(event.abnormal for event in events),
        "documented_benign_intervals": sum(not event.abnormal for event in events),
        "metric_definitions": {
            "background": "Complete windows outside documented BAD intervals. This can include recovery traffic.",
            "overlap": "A flagged window overlaps the event. An already active alert counts.",
            "new_alert": "An alert episode starts with a flagged window that closes during the event. "
                         "This stricter metric does not credit an alert that was already active.",
        },
        "monitoring_points": {},
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".westermo-eval-", dir=output.parent) as temp:
        scratch = Path(temp)
        report_dir = scratch / "evaluation"
        report_dir.mkdir()
        for tap in TAPS:
            archive_path = source / f"output_{tap}.zip"
            flow_path = extract_flows(source, tap, scratch)
            alignment = align_events(flow_path, raw_events)
            assessment = report_dir / f"{tap}-windows.csv"
            scan(flow_path, model, assessment)
            result = assess_tap(assessment, events, report_dir / f"{tap}-events.csv")
            report["monitoring_points"][tap] = {"archive_sha256": fingerprint(archive_path),
                                                 "clock_alignment": alignment, **result}
        if original_model != {path.name: fingerprint(path) for path in model_files}:
            raise ValueError("Model artifacts changed during evaluation.")
        save_json(report_dir / "report.json", report)
        report_dir.rename(output)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        evaluate(args.source, args.model, args.output)
    except (ValueError, KeyError, OSError, csv.Error, BadZipFile) as error:
        parser.exit(1, f"Could not evaluate Westermo traffic: {error}\n")


if __name__ == "__main__":
    main()
