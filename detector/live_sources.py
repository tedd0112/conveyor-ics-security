"""Read live lab observations or listen on a passive Modbus TCP capture interface."""

from __future__ import annotations

import heapq
import json
import queue
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv6Address, ip_address
from math import isfinite
from urllib.parse import urlencode
from urllib.request import urlopen
from xml.etree import ElementTree as ET

from .live_engine import Observation, RESULTS


def simulator_observation(row, timeout_ms):
    sent = float(row["elapsed_ms"])
    result = row["result"]
    if result not in RESULTS:
        raise ValueError(f"Unsupported transaction outcome {result!r}.")
    duration = float(row["round_trip_ms"]) if row["round_trip_ms"] != "" else 0
    latency = duration if result == "ok" else None
    observed = sent + (timeout_ms if result == "timeout" else duration)
    return Observation(sent, observed, int(row["transaction_id"]), int(row["unit_id"]),
                       int(row["modbus_function"]), int(row["request_bytes"]),
                       int(row["response_bytes"]), result, latency)


def watch_simulator(monitor, stop, port):
    external_id = ""
    cursor = 0
    timeout_ms = monitor.config["timeout_observation_ms"]
    while not stop.is_set():
        query = urlencode({"run": external_id, "after": cursor})
        try:
            with urlopen(f"http://127.0.0.1:{port}/telemetry?{query}", timeout=1.5) as response:
                feed = json.load(response)
        except (OSError, ValueError):
            monitor.status("offline", f"Conveyor Lab feed unavailable on local port {port}.")
            stop.wait(1)
            continue
        if not feed["run_id"]:
            if external_id:
                monitor.finish("Simulator session ended")
                external_id = ""
                cursor = 0
            message = "Run complete. Start another conveyor run." if monitor.session else "Ready. Start a conveyor run in the simulator."
            monitor.status("waiting", message)
        else:
            if external_id != feed["run_id"]:
                external_id = feed["run_id"]
                monitor.begin(uuid.uuid4().hex, feed["started_utc"], f"Conveyor monitor to PLC :{feed['modbus_port']}")
            rows = [simulator_observation(row, timeout_ms) for row in feed["rows"]]
            cursor = feed["cursor"]
            elapsed = feed["elapsed_ms"]
            if feed["more"]:
                # The lab completes polls in order. Don't advance into a page we haven't read yet.
                elapsed = min(elapsed, rows[-1].observed_ms)
            monitor.ingest(rows, elapsed, elapsed - timeout_ms - 100)
            if feed["more"]:
                continue
            if feed["active"]:
                monitor.status("monitoring", "Receiving live Modbus transactions from Conveyor Lab.")
            else:
                monitor.finish("Simulator run ended")
                monitor.status("waiting", "Run complete. Start another conveyor run to resume monitoring.")
                external_id = ""
                cursor = 0
        stop.wait(0.25)


def tshark_command(executable, interface, client, server, port):
    capture_filter = f"tcp and host {client} and host {server} and port {port}"
    return [executable, "-n", "-l", "-i", interface, "-f", capture_filter,
            "-d", f"tcp.port=={port},mbtcp", "-Y", "(mbtcp && modbus) || tcp.flags.fin == 1 || tcp.flags.reset == 1", "-T", "pdml",
            "-J", "frame ip ipv6 tcp mbtcp modbus"]


def field(element, name):
    item = element.find(f".//field[@name='{name}']")
    return item.get("show") if item is not None else None


@dataclass(frozen=True)
class CapturedFrame:
    time: float
    source: IPv4Address | IPv6Address
    source_port: int
    destination: IPv4Address | IPv6Address
    destination_port: int
    stream: int
    transaction: int | None = None
    unit: int = 0
    function: int = 0
    size: int = 0
    exception: bool = False


def decode_packet(packet):
    """Return decoded Modbus messages and TCP connection endings."""
    when = field(packet, "frame.time_epoch")
    source = field(packet, "ip.src") or field(packet, "ipv6.src")
    destination = field(packet, "ip.dst") or field(packet, "ipv6.dst")
    stream = field(packet, "tcp.stream")
    source_port = field(packet, "tcp.srcport")
    destination_port = field(packet, "tcp.dstport")
    if not all((when, source, destination, stream, source_port, destination_port)):
        return []
    arrival = float(when)
    if not isfinite(arrival):
        return []
    endpoints = (arrival, ip_address(source), int(source_port), ip_address(destination),
                 int(destination_port), int(stream))
    headers = list(packet.iterfind(".//proto[@name='mbtcp']"))
    messages = list(packet.iterfind(".//proto[@name='modbus']"))
    frames = []
    if len(headers) == len(messages):
        for header, message in zip(headers, messages, strict=True):
            transaction, unit, length, protocol = (field(header, f"mbtcp.{name}") for name in
                                                    ("trans_id", "unit_id", "len", "prot_id"))
            function = field(message, "modbus.func_code")
            if all(value is not None for value in (transaction, unit, length, protocol, function)) and int(protocol, 16) == 0:
                exception = field(message, "modbus.exception_code") is not None
                frames.append(CapturedFrame(*endpoints, int(transaction), int(unit), int(function) & 127,
                                            6 + int(length), exception))
    if field(packet, "tcp.flags.reset") == "1" or field(packet, "tcp.flags.fin") == "1":
        frames.append(CapturedFrame(*endpoints))
    return frames


class TransactionMatcher:
    def __init__(self, client, server, port, timeout_ms):
        self.client = client
        self.server = server
        self.port = port
        self.timeout_ms = timeout_ms
        self.pending = {}
        self.deadlines = []

    def expire(self, elapsed):
        rows = []
        while self.deadlines and self.deadlines[0][0] < elapsed:
            deadline, key = heapq.heappop(self.deadlines)
            request = self.pending.get(key)
            if request and request[0] + self.timeout_ms == deadline:
                sent, function, request_bytes = self.pending.pop(key)
                rows.append(Observation(sent, deadline, key[1], key[2], function, request_bytes, 0, "timeout"))
        return rows

    def accept(self, frame, stamp):
        key = (frame.stream, frame.transaction, frame.unit)
        if frame.source == self.client and frame.destination == self.server and frame.destination_port == self.port:
            if key not in self.pending:
                self.pending[key] = (stamp, frame.function, frame.size)
                heapq.heappush(self.deadlines, (stamp + self.timeout_ms, key))
        elif frame.source == self.server and frame.source_port == self.port and frame.destination == self.client:
            request = self.pending.get(key)
            if request and request[0] <= stamp:
                sent, requested_function, request_bytes = self.pending.pop(key)
                if frame.exception or frame.function != requested_function:
                    return Observation(sent, stamp, frame.transaction, frame.unit, requested_function,
                                       request_bytes, frame.size, "protocol_error")
                return Observation(sent, stamp, frame.transaction, frame.unit, requested_function,
                                   request_bytes, frame.size, "ok", stamp - sent)
        return None

    def disconnect(self, stream, stamp):
        rows = []
        for key in [key for key, request in self.pending.items() if key[0] == stream and request[0] <= stamp]:
            sent, function, request_bytes = self.pending.pop(key)
            rows.append(Observation(sent, stamp, key[1], key[2], function, request_bytes, 0, "connection_error"))
        return rows


def read_packets(pipe, messages, stop):
    parser = ET.XMLPullParser(events=("start", "end"))
    root = None
    try:
        while not stop.is_set():
            chunk = pipe.read1(65_536)
            if not chunk:
                break
            parser.feed(chunk)
            for event, elem in parser.read_events():
                if event == "start" and root is None:
                    root = elem
                if event == "end" and elem.tag == "packet":
                    for frame in decode_packet(elem):
                        messages.put_nowait(frame)
                    root.remove(elem)
    except (OSError, ET.ParseError, ValueError, queue.Full) as error:
        stop.error = str(error) or "Packet decoder fell behind live capture."
    finally:
        stop.set()


def watch_capture(monitor, stop, args):
    command = tshark_command(args.tshark, args.interface, args.client, args.server, args.modbus_port)
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as error:
        monitor.status("offline", f"Could not start TShark: {error}")
        return
    messages = queue.Queue(maxsize=8192)
    stderr = deque(maxlen=6)
    reader_stop = threading.Event()
    reader_stop.error = ""
    reader = threading.Thread(target=read_packets, args=(process.stdout, messages, reader_stop), daemon=True)
    diagnostics = threading.Thread(target=lambda: stderr.extend(iter(process.stderr.readline, b"")), daemon=True)
    reader.start()
    diagnostics.start()
    epoch = time.time()
    clock = time.monotonic()
    timeout_ms = monitor.config["timeout_observation_ms"]
    matcher = TransactionMatcher(args.client, args.server, args.modbus_port, timeout_ms)
    latest = 0.0
    monitor.status("waiting", "Listening for Modbus traffic on the selected interface.")
    try:
        while not stop.is_set():
            batch = []
            for _ in range(4096):
                try:
                    frame = messages.get_nowait()
                except queue.Empty:
                    break
                stamp = (frame.time - epoch) * 1000
                if stamp < 0:
                    continue
                latest = max(latest, stamp)
                batch.extend(matcher.expire(stamp))
                if frame.transaction is None:
                    batch.extend(matcher.disconnect(frame.stream, stamp))
                    continue
                observed = matcher.accept(frame, stamp)
                if observed:
                    batch.append(observed)
            elapsed = latest
            capture_ended = reader_stop.is_set() and messages.empty()
            if messages.empty() and not reader_stop.is_set():
                # Let the capture pipeline deliver packets already observed at the NIC.
                elapsed = max(latest, (time.monotonic() - clock) * 1000 - 350)
                batch.extend(matcher.expire(elapsed))
            if batch and monitor.session is None:
                start = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
                monitor.begin(uuid.uuid4().hex, start, f"{args.client} to {args.server}:{args.modbus_port}")
                monitor.status("monitoring", "Reading Modbus TCP from the selected interface.")
            if monitor.session is not None and (batch or not capture_ended):
                monitor.ingest(batch, elapsed, elapsed - timeout_ms - 100)
            if capture_ended:
                diagnostics.join(0.2)
                detail = reader_stop.error or b"".join(stderr).decode(errors="replace").strip()
                monitor.status("offline", f"Packet capture stopped. {detail}".strip())
                break
            stop.wait(0.1)
    finally:
        monitor.finish("Packet capture ended")
        reader_stop.set()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        reader.join(1)
        diagnostics.join(1)
        process.stdout.close()
        process.stderr.close()
