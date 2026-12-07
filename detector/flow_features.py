"""Summarize an offline ICS-Flow export in five-second observation windows."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from math import floor, isfinite
from pathlib import Path
from statistics import median

from .prepare_windows import WINDOW_MS, csv_rows


WINDOW_SECONDS = WINDOW_MS / 1000
TIME_FIELDS = ("start", "end")
LABEL_FIELDS = ("IT_B_Label", "NST_B_Label")
VOLUME_FIELDS = ("sPackets", "rPackets", "sBytesSum", "rBytesSum")
TCP_FIELDS = ("sSynRate", "rSynRate", "sRstRate", "rRstRate")
FLOW_FIELDS = (*TIME_FIELDS, "sAddress", "rAddress", "protocol", *VOLUME_FIELDS, *TCP_FIELDS)
FEATURES = (
    "flow_count", "forward_packets", "reverse_packets", "forward_bytes", "reverse_bytes",
    "distinct_senders", "distinct_receivers", "distinct_paths", "max_receivers_per_sender",
    "non_tcp_fraction", "one_way_fraction", "syn_flow_fraction", "reset_flow_fraction",
    "median_flow_duration_s",
)


@dataclass(frozen=True)
class Flow:
    start: float
    duration: float
    sender: str
    receiver: str
    forward_packets: float
    reverse_packets: float
    forward_bytes: float
    reverse_bytes: float
    tcp: bool
    syn: bool
    reset: bool


@dataclass(frozen=True)
class Window:
    start: float
    end: float
    earliest_flow_start: float
    values: tuple[float, ...]


def finite_value(cell: str, field: str) -> float:
    value = float(cell)
    if not isfinite(value):
        raise ValueError(f"{field} must be finite")
    return value


def summarize(flows: list[Flow]) -> tuple[float, ...]:
    if not flows:
        return (0.0,) * len(FEATURES)
    paths = defaultdict(set)
    for flow in flows:
        if flow.sender and flow.receiver:
            paths[flow.sender].add(flow.receiver)
    count = len(flows)
    return (
        count,
        sum(flow.forward_packets for flow in flows),
        sum(flow.reverse_packets for flow in flows),
        sum(flow.forward_bytes for flow in flows),
        sum(flow.reverse_bytes for flow in flows),
        len({flow.sender for flow in flows if flow.sender}),
        len({flow.receiver for flow in flows if flow.receiver}),
        sum(len(receivers) for receivers in paths.values()),
        max((len(receivers) for receivers in paths.values()), default=0),
        sum(not flow.tcp for flow in flows) / count,
        sum(flow.reverse_packets == 0 for flow in flows) / count,
        sum(flow.syn for flow in flows) / count,
        sum(flow.reset for flow in flows) / count,
        median(flow.duration for flow in flows),
    )


def read_windows(path: Path, *, check_healthy_offset: int | None = None) -> list[Window]:
    origin = min((finite_value(row["start"], "start") for _, row in csv_rows(path, TIME_FIELDS)),
                 default=None)
    if origin is None:
        raise ValueError(f"{path}: no flow records")
    fields = FLOW_FIELDS if check_healthy_offset is None else (*FLOW_FIELDS, *LABEL_FIELDS)
    buckets: dict[int, list[Flow]] = defaultdict(list)
    last_end = origin
    for line, row in csv_rows(path, fields):
        try:
            start = finite_value(row["start"], "start")
            end = finite_value(row["end"], "end")
            volume = [finite_value(row[field], field) for field in VOLUME_FIELDS]
            protocol = row["protocol"].strip().upper()
            if not protocol or not origin <= start <= end or min(volume) < 0:
                raise ValueError("invalid protocol, flow interval, or traffic volume")
            if check_healthy_offset is not None and end < origin + check_healthy_offset:
                if any(row[field] != "0" for field in LABEL_FIELDS):
                    raise ValueError("a flow in the training or calibration block is not labeled healthy")
            tcp = protocol in {"IPV4-TCP", "IPV6-TCP", "TCP"}
            flags = [0.0] * 4
            if tcp:
                for index, field in enumerate(TCP_FIELDS):
                    # The exporter leaves a flag rate blank when that direction has no packets.
                    if row[field].strip() or volume[index % 2] != 0:
                        flags[index] = finite_value(row[field], field)
            if min(flags) < 0:
                raise ValueError("TCP flag rates must be nonnegative")
            bucket = floor((end - origin) / WINDOW_SECONDS)
            buckets[bucket].append(Flow(start, end - start, row["sAddress"].strip(),
                                        row["rAddress"].strip(), *volume, tcp,
                                        any(flags[:2]), any(flags[2:])))
            last_end = max(last_end, end)
        except ValueError as error:
            raise ValueError(f"{path}:{line}: {error}") from error

    # A flow contributes only after its exported end. Unfinished trailing windows are dropped.
    complete = floor((last_end - origin) / WINDOW_SECONDS)
    windows = []
    for index in range(complete):
        start = origin + index * WINDOW_SECONDS
        flows = buckets.get(index, [])
        earliest = min((flow.start for flow in flows), default=start)
        windows.append(Window(start, start + WINDOW_SECONDS, earliest, summarize(flows)))
    if not windows:
        raise ValueError(f"{path}: the capture needs at least one complete five-second window")
    return windows
