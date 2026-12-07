"""Local-only conveyor plant, read-only Modbus TCP telemetry, and dashboard."""

import argparse
import csv
import json
import random
import socket
import socketserver
import struct
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


HOST = "127.0.0.1"
WEB = Path(__file__).resolve().with_name("web")
DEFAULT_OUTPUT = Path(__file__).resolve().with_name("runs")
READ_INPUTS = 4
UNIT_ID = 1
REGISTER_COUNT = 7
POLL_INTERVAL = 1.0
FAST_POLL_INTERVAL = 0.25
ALERT_AFTER = 3.0
SENSOR_POSITION = 0.39
DIVERTER_POSITION = 0.63
RATES = (12, 20, 30)
HEALTHY_TIMING = ("local", "variable")
FAULT_MODES = (
    "slow_replies", "variable_latency", "intermittent_timeouts", "reply_outage",
    "connection_drops", "controller_busy", "polling_gap", "fast_polling",
)
FAULT_DURATIONS = (10, 20, 30)

TRAFFIC_FIELDS = (
    "run_id", "timestamp_utc", "elapsed_ms", "source_ip", "destination_ip",
    "source_port", "destination_port", "transport_protocol", "transaction_id",
    "unit_id", "modbus_function", "request_bytes", "response_bytes", "round_trip_ms",
    "result",
)
EVENT_FIELDS = (
    "run_id", "event_type", "start_utc", "end_utc", "start_elapsed_ms",
    "end_elapsed_ms", "rate_boxes_per_minute", "healthy_timing",
)


@dataclass
class Box:
    number: int
    height: int
    position: float = 0.0
    lane: str = ""


@dataclass
class NetworkFault:
    kind: str
    start: float
    end: float
    polls: int = 0


@dataclass
class Run:
    identifier: str
    start_clock: float
    start_utc: datetime
    initial_rate: int
    healthy_timing: str
    traffic: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    pause_started: float | None = None
    last_reply: float | None = None
    monitor_port: int | None = None
    fault: NetworkFault | None = None
    next_fault_at: float | None = None
    fault_order: list[str] = field(default_factory=list)

    def active_fault(self, now):
        return self.fault if self.fault and now < self.fault.end else None

    def timestamp(self, clock):
        return (self.start_utc + timedelta(seconds=clock - self.start_clock)).isoformat(
            timespec="milliseconds"
        )

    def elapsed_ms(self, clock):
        return round((clock - self.start_clock) * 1000)

    def event(self, event_type, start, end, rate=""):
        return {
            "run_id": self.identifier,
            "event_type": event_type,
            "start_utc": self.timestamp(start),
            "end_utc": self.timestamp(end),
            "start_elapsed_ms": self.elapsed_ms(start),
            "end_elapsed_ms": self.elapsed_ms(end),
            "rate_boxes_per_minute": rate,
            "healthy_timing": self.healthy_timing if event_type == "run" else "",
        }


class Simulation:
    def __init__(self, output, *, random_faults=False, fault_seed=None):
        self.output = output
        self.lock = threading.Lock()
        self.random = random.Random()
        self.network_random = random.Random()
        self.fault_random = random.Random(fault_seed)
        self.random_faults = random_faults
        self.run = None
        self.saved = None
        self.completed_telemetry = None
        self.rate = 20
        self.healthy_timing = "local"
        self.boxes = []
        self.sensor_height = 0
        self.diverter = False
        self.counts = {"short": 0, "tall": 0}
        self.next_arrival = 0.0
        self.next_box = 1
        self.last_tick = time.monotonic()

    def start(self):
        if self.run:
            raise ValueError("A run is already recording.")
        now = time.monotonic()
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        self.run = Run(run_id, now, datetime.now(timezone.utc), self.rate, self.healthy_timing)
        self.schedule_next_fault(self.run, now)
        self.random.seed(42)
        self.boxes = []
        self.sensor_height = 0
        self.diverter = False
        self.counts = {"short": 0, "tall": 0}
        self.next_arrival = now
        self.next_box = 1
        self.last_tick = now

    def tick(self):
        with self.lock:
            if not self.run:
                return
            now = time.monotonic()
            self.advance_fault_schedule(self.run, now)
            advance = min(now - self.last_tick, 0.25) * 0.18
            self.last_tick = now
            if now >= self.next_arrival:
                self.boxes.append(Box(self.next_box, self.random.choice((120, 230))))
                self.next_box += 1
                self.next_arrival = now + (60 / self.rate) * self.random.uniform(0.85, 1.15)

            moving = []
            self.sensor_height = 0
            self.diverter = False
            for box in self.boxes:
                box.position += advance
                if SENSOR_POSITION <= box.position and not box.lane:
                    box.lane = "tall" if box.height >= 180 else "short"
                if abs(box.position - SENSOR_POSITION) < 0.04:
                    self.sensor_height = box.height
                if abs(box.position - DIVERTER_POSITION) < 0.06 and box.lane == "tall":
                    self.diverter = True
                if box.position >= 1:
                    self.counts[box.lane] += 1
                else:
                    moving.append(box)
            self.boxes = moving

    def registers(self):
        with self.lock:
            return (
                int(self.run is not None), int(self.sensor_height > 0),
                self.sensor_height, int(self.diverter), self.counts["short"] % 65536,
                self.counts["tall"] % 65536, self.rate,
            )

    def poll_target(self):
        with self.lock:
            if self.run and self.run.pause_started is None:
                fault = self.run.active_fault(time.monotonic())
                if fault is None or fault.kind != "polling_gap":
                    return self.run
            return None

    def poll_interval(self, target):
        with self.lock:
            fault = target.active_fault(time.monotonic()) if self.run is target else None
            return FAST_POLL_INTERVAL if fault and fault.kind == "fast_polling" else POLL_INTERVAL

    def attach_monitor(self, target, port):
        with self.lock:
            if self.run is target:
                target.monitor_port = port

    def monitor_reply(self, port):
        """Apply network conditions only to the simulator's own monitoring client."""
        with self.lock:
            run = self.run
            if run is None or run.monitor_port != port:
                return "reply", 0.0
            fault = run.active_fault(time.monotonic())
            if fault:
                fault.polls += 1
                if fault.kind == "slow_replies":
                    return "reply", self.network_random.uniform(0.16, 0.28)
                if fault.kind == "variable_latency":
                    delay = (0.13, 0.27) if fault.polls % 2 else (0.0, 0.02)
                    return "reply", self.network_random.uniform(*delay)
                if fault.kind == "reply_outage" or (fault.kind == "intermittent_timeouts" and fault.polls % 4 == 0):
                    return "omit", 0.0
                if fault.kind == "connection_drops" and fault.polls % 3 != 0:
                    return "disconnect", 0.0
                if fault.kind == "controller_busy" and fault.polls % 3 != 0:
                    return "busy", 0.0
            if run.healthy_timing == "variable":
                return "reply", self.network_random.uniform(0.0, 0.035)
            return "reply", 0.0

    def record_poll(self, target, started, source_port, destination_port, transaction_id,
                    request_bytes, response_bytes, result):
        finished = time.monotonic()
        with self.lock:
            if self.run is not target:
                return
            if result == "ok":
                target.last_reply = finished
            target.traffic.append(dict(zip(TRAFFIC_FIELDS, (
                target.identifier, target.timestamp(started), target.elapsed_ms(started),
                HOST, HOST, source_port, destination_port, "TCP", transaction_id,
                UNIT_ID, READ_INPUTS, request_bytes, response_bytes,
                round((finished - started) * 1000, 3) if response_bytes else "", result,
            ))))

    def set_rate(self, rate):
        if type(rate) is not int or rate not in RATES:
            raise ValueError("Choose 12, 20, or 30 boxes per minute.")
        if self.rate == rate:
            return
        self.rate = rate
        if self.run:
            now = time.monotonic()
            self.run.events.append(self.run.event("production_rate_changed", now, now, rate))
            self.next_arrival = min(self.next_arrival, now + 60 / rate)

    def toggle_pause(self):
        if not self.run:
            raise ValueError("Start a run first.")
        now = time.monotonic()
        if self.run.fault and now < self.run.fault.end:
            raise ValueError("Wait for the current network fault to finish before pausing.")
        if self.run.pause_started is None:
            self.run.pause_started = now
        else:
            self.run.events.append(self.run.event("monitoring_interruption", self.run.pause_started, now))
            self.run.pause_started = None
            self.schedule_next_fault(self.run, now)

    def set_fault_mode(self, mode):
        if self.run:
            raise ValueError("Select the network scenario mode before starting a run.")
        if mode not in ("manual", "random"):
            raise ValueError("Choose manual faults or random faults.")
        self.random_faults = mode == "random"

    def schedule_next_fault(self, run, now):
        run.next_fault_at = now + self.fault_random.uniform(12, 24) if self.random_faults else None

    def advance_fault_schedule(self, run, now):
        if run.fault and now >= run.fault.end:
            self.finish_fault(run, now)
            self.schedule_next_fault(run, now)
        if run.fault or run.pause_started is not None or run.next_fault_at is None or now < run.next_fault_at:
            return
        if not run.fault_order:
            run.fault_order = self.fault_random.sample(FAULT_MODES, len(FAULT_MODES))
        run.fault = NetworkFault(run.fault_order.pop(), now, now + self.fault_random.randint(10, 16))
        run.next_fault_at = None

    def set_healthy_timing(self, mode):
        if self.run:
            raise ValueError("Select healthy reply timing before starting a run.")
        if mode not in HEALTHY_TIMING:
            raise ValueError("Choose local or variable healthy reply timing.")
        self.healthy_timing = mode

    def trigger_fault(self, mode, duration):
        if mode not in FAULT_MODES or type(duration) is not int or duration not in FAULT_DURATIONS:
            raise ValueError("Choose a valid network fault and a duration of 10, 20, or 30 seconds.")
        run = self.run
        if not run or run.pause_started is not None:
            raise ValueError("Start a run with monitoring active before applying a network fault.")
        now = time.monotonic()
        if run.fault:
            if now < run.fault.end:
                raise ValueError("A network fault is already active.")
            self.finish_fault(run, now)
        run.fault = NetworkFault(mode, now, now + duration)
        run.next_fault_at = None

    def finish_fault(self, run, now):
        fault = run.fault
        if fault is None:
            return
        end = min(now, fault.end)
        if run.elapsed_ms(end) > run.elapsed_ms(fault.start):
            run.events.append(run.event(fault.kind, fault.start, end))
        run.fault = None

    def stop(self):
        if not self.run:
            raise ValueError("There is no active run to save.")
        run = self.run
        now = time.monotonic()
        self.finish_fault(run, now)
        events = [run.event("run", run.start_clock, now, run.initial_rate), *run.events]
        if run.pause_started is not None:
            events.append(run.event("monitoring_interruption", run.pause_started, now))
        events.sort(key=lambda event: event["start_elapsed_ms"])

        self.output.mkdir(parents=True, exist_ok=True)
        folder = self.output / run.identifier
        with tempfile.TemporaryDirectory(prefix=".saving-", dir=self.output) as staging:
            staged_run = Path(staging) / run.identifier
            staged_run.mkdir()
            write_csv(staged_run / "traffic.csv", TRAFFIC_FIELDS, run.traffic)
            write_csv(staged_run / "events.csv", EVENT_FIELDS, events)
            staged_run.rename(folder)

        self.saved = {"run_id": run.identifier, "traffic_rows": len(run.traffic), "event_rows": len(events)}
        self.completed_telemetry = (run, now)
        self.run = None
        self.sensor_height = 0
        self.diverter = False

    def command(self, action, rate, mode=None, duration=None):
        with self.lock:
            if action == "start":
                self.start()
            elif action == "stop":
                self.stop()
            elif action == "rate":
                self.set_rate(rate)
            elif action == "pause":
                self.toggle_pause()
            elif action == "timing":
                self.set_healthy_timing(mode)
            elif action == "scenario_mode":
                self.set_fault_mode(mode)
            elif action == "fault":
                self.trigger_fault(mode, duration)
            else:
                raise ValueError("Unknown dashboard action.")

    def state(self):
        with self.lock:
            now = time.monotonic()
            run = self.run
            paused = run is not None and run.pause_started is not None
            fault = run.active_fault(now) if run else None
            silence = now - (run.last_reply or run.start_clock) if run else 0
            return {
                "running": run is not None, "paused": paused,
                "healthy_timing": self.healthy_timing,
                "fault_mode": "random" if self.random_faults else "manual",
                "fault": fault.kind if fault else None,
                "fault_seconds_left": max(1, int(fault.end - now + 0.999)) if fault else 0,
                "alerts": bool(run and silence >= ALERT_AFTER),
                "monitoring": "paused" if paused else "live" if run and run.last_reply
                else "waiting" if run else "idle",
                "elapsed_seconds": int(now - run.start_clock) if run else 0,
                "rate": self.rate, "counts": self.counts.copy(), "saved": self.saved,
                "sensor_height": self.sensor_height, "diverter": self.diverter,
                "traffic_rows": len(run.traffic) if run else 0,
                "recent_traffic": run.traffic[-8:][::-1] if run else [],
                "boxes": [{
                    "id": box.number, "height": box.height, "position": box.position,
                    "lane": box.lane,
                } for box in self.boxes],
            }

    def saved_csv(self, run_id, filename):
        with self.lock:
            if not self.saved or self.saved["run_id"] != run_id:
                return None
            return self.output / self.saved["run_id"] / filename

    def telemetry(self, run_id, after):
        """Expose completed network transactions to a separate local observer."""
        with self.lock:
            run = self.run
            ended = None
            if self.completed_telemetry and self.completed_telemetry[0].identifier == run_id:
                run, ended = self.completed_telemetry
            if run is None:
                return {"run_id": None}
            first = min(after, len(run.traffic)) if run.identifier == run_id else 0
            rows = run.traffic[first:first + 256]
            return {
                "run_id": run.identifier,
                "started_utc": run.start_utc.isoformat(),
                "elapsed_ms": run.elapsed_ms(ended if ended is not None else time.monotonic()),
                "active": ended is None,
                "cursor": first + len(rows),
                "more": first + len(rows) < len(run.traffic),
                "rows": rows,
            }


def write_csv(path, columns, rows):
    with path.open("w", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def read_exact(connection, length):
    result = bytearray()
    while len(result) < length:
        chunk = connection.recv(length - len(result))
        if not chunk:
            raise EOFError
        result.extend(chunk)
    return bytes(result)


def read_frame(connection):
    transaction, protocol, length, unit = struct.unpack(">HHHB", read_exact(connection, 7))
    if protocol != 0 or not 2 <= length <= 254:
        raise ValueError("Invalid Modbus TCP header.")
    return transaction, unit, read_exact(connection, length - 1)


def frame(transaction, unit, pdu):
    return struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu


class ModbusHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(4)
        try:
            while True:
                transaction, unit, pdu = read_frame(self.request)
                if unit != UNIT_ID:
                    return
                function = pdu[0]
                if function != READ_INPUTS:
                    reply = bytes((function | 0x80, 1))
                elif len(pdu) != 5:
                    reply = bytes((READ_INPUTS | 0x80, 3))
                else:
                    address, count = struct.unpack(">HH", pdu[1:])
                    registers = self.server.simulation.registers()
                    if not 1 <= count <= 125:
                        reply = bytes((READ_INPUTS | 0x80, 3))
                    elif address + count > len(registers):
                        reply = bytes((READ_INPUTS | 0x80, 2))
                    else:
                        values = registers[address:address + count]
                        reply = bytes((READ_INPUTS, 2 * count)) + struct.pack(f">{count}H", *values)
                        action, delay = self.server.simulation.monitor_reply(self.client_address[1])
                        if action == "omit":
                            continue
                        if action == "disconnect":
                            return
                        if action == "busy":
                            reply = bytes((READ_INPUTS | 0x80, 6))
                        if delay:
                            time.sleep(delay)
                self.request.sendall(frame(transaction, unit, reply))
        except (EOFError, OSError, ValueError):
            return


class ModbusServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def monitor_loop(simulation, port, shutdown):
    connection = None
    current_run = None
    transaction_id = 0
    try:
        while not shutdown.is_set():
            target = simulation.poll_target()
            if target is not current_run:
                if connection:
                    connection.close()
                    connection = None
                transaction_id = 0
                current_run = target
            if target:
                started = time.monotonic()
                request = frame(transaction_id, UNIT_ID, struct.pack(">BHH", READ_INPUTS, 0, REGISTER_COUNT))
                source_port = ""
                sent_bytes = 0
                received_bytes = 0
                result = "ok"
                try:
                    if connection is None:
                        connection = socket.create_connection((HOST, port), timeout=0.7)
                        simulation.attach_monitor(target, connection.getsockname()[1])
                    source_port = connection.getsockname()[1]
                    connection.sendall(request)
                    sent_bytes = len(request)
                    reply_transaction, unit, pdu = read_frame(connection)
                    received_bytes = 7 + len(pdu)
                    if (reply_transaction != transaction_id or unit != UNIT_ID
                            or len(pdu) != 2 + 2 * REGISTER_COUNT
                            or tuple(pdu[:2]) != (READ_INPUTS, 2 * REGISTER_COUNT)):
                        result = "protocol_error"
                except TimeoutError:
                    result = "timeout"
                except (EOFError, OSError):
                    result = "connection_error"
                except ValueError:
                    result = "protocol_error"
                if result != "ok" and connection:
                    connection.close()
                    connection = None
                simulation.record_poll(target, started, source_port, port, transaction_id,
                                       sent_bytes, received_bytes, result)
                transaction_id = (transaction_id + 1) % 65536
                shutdown.wait(max(0.0, simulation.poll_interval(target) - (time.monotonic() - started)))
            else:
                shutdown.wait(0.15)
    finally:
        if connection:
            connection.close()


class Dashboard(BaseHTTPRequestHandler):
    STATIC = {
        "/": ("index.html", "text/html; charset=utf-8"),
        "/style.css": ("style.css", "text/css; charset=utf-8"),
        "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    }

    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *_):
        pass

    def local_request(self):
        return self.headers.get("Host") in {
            f"{HOST}:{self.server.server_port}", f"localhost:{self.server.server_port}"
        }

    def reply(self, body, content_type, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def reply_json(self, data, status=200):
        self.reply(json.dumps(data).encode(), "application/json", status)

    def do_GET(self):
        if not self.local_request():
            self.send_error(403)
            return
        url = urlsplit(self.path)
        path = url.path
        if path in self.STATIC:
            filename, content_type = self.STATIC[path]
            self.reply((WEB / filename).read_bytes(), content_type)
        elif path == "/state":
            state = self.server.simulation.state()
            state["modbus_port"] = self.server.modbus_port
            self.reply_json(state)
        elif path == "/telemetry":
            args = parse_qs(url.query)
            try:
                after = int(args.get("after", ["0"])[0])
                if after < 0:
                    raise ValueError
            except ValueError:
                self.reply_json({"error": "A nonnegative cursor is required."}, 400)
                return
            feed = self.server.simulation.telemetry(args.get("run", [""])[0], after)
            feed["modbus_port"] = self.server.modbus_port
            self.reply_json(feed)
        else:
            parts = path.split("/")
            if len(parts) != 4 or parts[1] != "download" or parts[3] not in {"traffic.csv", "events.csv"}:
                self.send_error(404)
                return
            saved = self.server.simulation.saved_csv(parts[2], parts[3])
            if saved is None or not saved.is_file():
                self.send_error(404)
                return
            self.reply(saved.read_bytes(), "text/csv; charset=utf-8",
                       filename=f"{parts[2]}-{parts[3]}")

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not self.local_request() or (origin and origin != f"http://{self.headers.get('Host')}"):
            self.send_error(403)
            return
        if self.path != "/command":
            self.send_error(404)
            return
        if self.headers.get_content_type() != "application/json":
            self.reply_json({"error": "Send a JSON dashboard command."}, 415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 1024:
                raise ValueError("Dashboard command is too large or empty.")
            command = json.loads(self.rfile.read(length))
            if not isinstance(command, dict):
                raise ValueError("Invalid dashboard command.")
            self.server.simulation.command(
                command.get("action"), command.get("rate"), command.get("mode"), command.get("duration"),
            )
        except ValueError as error:
            self.reply_json({"error": str(error)}, 400)
        except OSError:
            self.reply_json({"error": "Could not save this run. Check available disk space and try again."}, 500)
        else:
            self.reply_json({"ok": True})


def stop_when_host_exits(dashboard):
    while sys.stdin.buffer.read(4096):
        pass
    dashboard.shutdown()


def run_dashboard(http_port, modbus_port, output, open_browser, *, random_faults=False, fault_seed=None,
                  exit_on_stdin=False):
    simulation = Simulation(output, random_faults=random_faults, fault_seed=fault_seed)
    shutdown = threading.Event()
    with ModbusServer((HOST, modbus_port), ModbusHandler) as modbus:
        with ThreadingHTTPServer((HOST, http_port), Dashboard) as dashboard:
            modbus.simulation = simulation
            dashboard.simulation = simulation
            dashboard.modbus_port = modbus.server_address[1]

            def plant_loop():
                while not shutdown.wait(0.05):
                    simulation.tick()

            modbus_worker = threading.Thread(target=modbus.serve_forever, daemon=True)
            plant_worker = threading.Thread(target=plant_loop, daemon=True)
            monitor_worker = threading.Thread(
                target=monitor_loop, args=(simulation, dashboard.modbus_port, shutdown), daemon=True,
            )
            modbus_worker.start()
            plant_worker.start()
            monitor_worker.start()
            if exit_on_stdin:
                threading.Thread(target=stop_when_host_exits, args=(dashboard,), daemon=True).start()
            url = f"http://{HOST}:{dashboard.server_port}"
            print(f"Dashboard: {url}", flush=True)
            print(f"Modbus TCP: {HOST}:{dashboard.modbus_port} (read-only)", flush=True)
            try:
                if open_browser:
                    webbrowser.open(url)
                dashboard.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                shutdown.set()
                monitor_worker.join()
                plant_worker.join()
                modbus.shutdown()
                with simulation.lock:
                    if simulation.run:
                        simulation.stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=int, default=8765)
    parser.add_argument("--modbus-port", type=int, default=15020)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    parser.add_argument("--random-faults", action="store_true", help="start with randomized network scenarios selected")
    parser.add_argument("--fault-seed", type=int, help="repeat the order and timing of randomized network scenarios")
    parser.add_argument("--exit-on-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        run_dashboard(args.http_port, args.modbus_port, args.output.resolve(), args.open,
                      random_faults=args.random_faults, fault_seed=args.fault_seed,
                      exit_on_stdin=args.exit_on_stdin)
    except OSError as error:
        parser.exit(1, f"Could not run simulator: {error}\n")


if __name__ == "__main__":
    main()
