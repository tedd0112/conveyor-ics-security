"""Read saved Ethernet captures into five-second packet-metadata windows."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import floor, isfinite
from pathlib import Path

import dpkt

from .flow_features import WINDOW_SECONDS, Window


FEATURES = (
    "packet_count", "captured_bytes", "tcp_packets", "udp_packets", "arp_packets",
    "icmp_packets", "tcp_syn_without_ack", "tcp_resets", "tcp_port_502_packets",
    "distinct_ip_senders", "distinct_ip_receivers", "distinct_ip_paths", "max_ip_receivers_per_sender",
)


@dataclass(frozen=True)
class Capture:
    start: float
    end: float
    packets: int
    out_of_order_packets: int
    windows: list[Window]
    modbus_pair_packets: Counter[tuple[bytes, bytes]]


def open_reader(stream):
    magic = stream.read(4)
    stream.seek(0)
    reader = dpkt.pcapng.Reader(stream) if magic == b"\x0a\x0d\x0d\x0a" else dpkt.pcap.Reader(stream)
    if reader.datalink() != dpkt.pcap.DLT_EN10MB:
        raise ValueError("An Ethernet capture is required.")
    return reader


def read_capture(path: Path) -> Capture:
    counts = defaultdict(Counter)
    paths = defaultdict(set)
    modbus = Counter()
    first = latest = previous = None
    packets = out_of_order = 0
    with path.open("rb") as stream:
        for timestamp, frame in open_reader(stream):
            stamp = float(timestamp)
            if not isfinite(stamp):
                raise ValueError(f"{path}: packet timestamp is not finite")
            if first is None:
                first = latest = stamp
            if stamp < first:
                raise ValueError(f"{path}: packet time precedes the first packet timestamp")
            bucket = floor((stamp - first) / WINDOW_SECONDS)
            packets += 1
            out_of_order += previous is not None and stamp < previous
            latest = max(latest, stamp)
            previous = stamp
            features = counts[bucket]
            features["packet_count"] += 1
            features["captured_bytes"] += len(frame)
            try:
                network = dpkt.ethernet.Ethernet(frame).data
            except dpkt.UnpackError as error:
                raise ValueError(f"{path}: Ethernet frame {packets} is malformed") from error
            if isinstance(network, dpkt.arp.ARP):
                features["arp_packets"] += 1
            if not isinstance(network, (dpkt.ip.IP, dpkt.ip6.IP6)):
                continue
            ip_pair = network.src, network.dst
            paths[bucket].add(ip_pair)
            transport = network.data
            if isinstance(transport, dpkt.tcp.TCP):
                features["tcp_packets"] += 1
                if transport.flags & dpkt.tcp.TH_SYN and not transport.flags & dpkt.tcp.TH_ACK:
                    features["tcp_syn_without_ack"] += 1
                features["tcp_resets"] += bool(transport.flags & dpkt.tcp.TH_RST)
                if 502 in (transport.sport, transport.dport):
                    features["tcp_port_502_packets"] += 1
                    modbus[tuple(sorted(ip_pair))] += 1
            elif isinstance(transport, dpkt.udp.UDP):
                features["udp_packets"] += 1
            elif isinstance(transport, (dpkt.icmp.ICMP, dpkt.icmp6.ICMP6)):
                features["icmp_packets"] += 1

    if first is None or latest - first < WINDOW_SECONDS:
        raise ValueError(f"{path}: the capture has no complete five-second window")
    windows = []
    for index in range(floor((latest - first) / WINDOW_SECONDS)):
        start = first + index * WINDOW_SECONDS
        packet_counts = counts.get(index, Counter())
        ip_paths = paths.get(index, set())
        peer_counts = Counter(src for src, _ in ip_paths)
        values = {**packet_counts, "distinct_ip_senders": len(peer_counts),
                  "distinct_ip_receivers": len({dst for _, dst in ip_paths}),
                  "distinct_ip_paths": len(ip_paths), "max_ip_receivers_per_sender": max(peer_counts.values(), default=0)}
        windows.append(Window(start, start + WINDOW_SECONDS, start, tuple(values.get(name, 0) for name in FEATURES)))
    return Capture(first, latest, packets, out_of_order, windows, modbus)
