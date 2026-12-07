"""Serve the standalone ICS detector dashboard on the local workstation."""

from __future__ import annotations

import argparse
import csv
import io
import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import webbrowser
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from .live_engine import Monitor
from .live_sources import watch_capture, watch_simulator


HOST = "127.0.0.1"
ROOT = Path(__file__).resolve().parents[1]
WEB = Path(__file__).with_name("live_web")
DEFAULT_BUNDLE = ROOT / "outputs" / "conveyor-detector-candidate-v1"
DESKTOP_BUNDLE = ROOT / "outputs" / "ICS Detector Desktop" / "conveyor-detector-candidate-v1"
DEFAULT_DB = ROOT / "outputs" / "live-dashboard" / "monitor.sqlite3"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
CSV_COLUMNS = ("sent_ms", "observed_ms", "transaction_id", "unit_id", "function", "request_bytes",
               "response_bytes", "result", "latency_ms")


def report_html(report):
    def value(key):
        raw = report[key]
        return escape(str(raw)) if raw is not None else "—"

    def seconds(stamp):
        return f"{stamp / 1000:.2f} s" if stamp is not None else "—"

    def cells(items):
        return "<tr>" + "".join(f"<td>{escape(str(item))}</td>" for item in items) + "</tr>"

    alert_rows = "".join(cells((
            alert["title"], alert["severity"], seconds(alert["opened_ms"]), seconds(alert["closed_ms"]),
            {None: "Open at report time", "cleared": "Cleared", "session_ended": "Session ended"}[alert["end_reason"]],
            alert["description"],
        )) for alert in report["alerts"]
    ) or '<tr><td colspan="6">No alerts during this reporting period.</td></tr>'
    traffic_rows = "".join(cells((
        seconds(row["observed_ms"]), row["transaction_id"], row["unit_id"], row["function"],
        f"{row['latency_ms']:.3f}" if row["latency_ms"] is not None else "—",
        {"ok": "Successful", "timeout": "Timeout", "connection_error": "Connection error",
         "protocol_error": "Protocol error"}[row["result"]],
    )) for row in report.get("recent_traffic", ()))
    recent_traffic = f"""<h2>Recent observed transactions</h2><table><thead><tr><th>Session time</th>
<th>Transaction</th><th>Unit</th><th>Function</th><th>Reply latency (ms)</th><th>Outcome</th></tr></thead>
<tbody>{traffic_rows}</tbody></table>""" if traffic_rows else ""
    counts = report["counts"]
    condition = value("end_reason") if report["end_reason"] else (
        "Monitoring in progress" if report["capture_state"] == "monitoring" else "Source unavailable at snapshot")
    score = f"{report['score']:.4f}" if report["score"] is not None else "Awaiting first window"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>ICS Detector | Session report</title><style>
body{{font:15px/1.6 system-ui,sans-serif;color:#142833;margin:45px auto;padding:0 24px;max-width:970px}}
h1{{font-size:36px;margin:0 0 6px}}h2{{margin:30px 0 10px}}p{{margin:6px 0}}.sub{{color:#405763}}
dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}}dl div{{border:1px solid #d5e0e0;padding:12px}}
dt{{font-size:13px}}dd{{margin:0;font-size:23px;font-weight:650}}table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #d5e0e0;padding:9px;text-align:left}}th{{background:#edf5f2}}
@media print{{body{{margin:0;max-width:none}}tr{{break-inside:avoid}}}}
</style></head><body><main>
<p class="sub">ICS Detector · Modbus TCP</p><h1>Live monitoring report</h1>
<p>{value("link")} · {value("source")}</p><p>{condition}</p>
<p class="sub">Session start {value("started_utc")} · Report generated {value("created_utc")}</p>
<p class="sub">Observation window {seconds(report["elapsed_ms"])} from session start · Report {value("report_id")}</p>
<dl><div><dt>Transactions</dt><dd>{sum(counts.values())}</dd></div>
<div><dt>Successful replies</dt><dd>{counts['ok']}</dd></div><div><dt>Timeouts</dt><dd>{counts['timeout']}</dd></div>
<div><dt>Connection and protocol errors</dt><dd>{counts['connection_error'] + counts['protocol_error']}</dd></div>
<div><dt>Average reply latency (ms)</dt><dd>{value("average_reply_ms")}</dd></div>
<div><dt>Maximum reply latency (ms)</dt><dd>{value("maximum_reply_ms")}</dd></div></dl>
<h2>Detector alerts</h2><table><thead><tr><th>Signal</th><th>Severity</th><th>Opened</th><th>Closed</th><th>Status</th><th>Evidence</th></tr></thead>
<tbody>{alert_rows}</tbody></table>
{recent_traffic}
<h2>Model and scope</h2><p>Model {value("bundle")} · Latest Isolation Forest score {score} at {seconds(report['score_window_ms'])} · Threshold {value("threshold")}</p>
<p>The times in the alert table are relative to the session start. An alert records a deviation on the observed link. An operator can use other evidence to determine the cause.</p>
</main></body></html>""".encode("utf-8")


class Dashboard(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def allowed(self):
        port = self.server.server_port
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def response_headers(self, content_type, size, status=200, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()

    def payload(self, body, content_type, status=200, filename=None):
        self.response_headers(content_type, len(body), status, filename)
        self.wfile.write(body)

    def json(self, value, status=200):
        self.payload(json.dumps(value, allow_nan=False).encode(), "application/json; charset=utf-8", status)

    def do_GET(self):
        if not self.allowed():
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        monitor = self.server.monitor
        if path in STATIC:
            filename, content_type = STATIC[path]
            self.payload((WEB / filename).read_bytes(), content_type)
        elif path == "/api/state":
            self.json(monitor.state())
        elif path == "/api/reports":
            self.json(monitor.reports())
        elif path.startswith("/api/reports/"):
            parts = path.split("/")
            report = monitor.report(parts[3]) if len(parts) == 5 else None
            if not report or parts[4] not in {"summary.html", "traffic.csv"}:
                self.send_error(404)
                return
            session, last_id, snapshot = report
            name = f"ics-{snapshot['created_utc'][:10]}-{parts[3][:8]}"
            if parts[4] == "summary.html":
                self.payload(report_html(snapshot), "text/html; charset=utf-8", filename=f"{name}.html")
            else:
                self.traffic_csv(monitor.database, session, last_id, snapshot["started_utc"], f"{name}-traffic.csv")
        else:
            self.send_error(404)

    def traffic_csv(self, database, session, last_id, started_utc, filename):
        with tempfile.SpooledTemporaryFile(max_size=1_048_576) as output:
            text = io.TextIOWrapper(output, encoding="utf-8", newline="")
            writer = csv.writer(text)
            writer.writerow(("session_id", "request_utc", "observed_utc", *CSV_COLUMNS))
            started = datetime.fromisoformat(started_utc)

            def iso(elapsed):
                return (started + timedelta(milliseconds=elapsed)).isoformat(timespec="milliseconds")

            db = sqlite3.connect(database)
            try:
                columns = ", ".join(CSV_COLUMNS)
                rows = db.execute(f"SELECT {columns} FROM traffic WHERE session=? AND id<=? ORDER BY id",
                                  (session, last_id))
                writer.writerows((session, iso(row[0]), iso(row[1]), *row) for row in rows)
            finally:
                db.close()
            text.flush()
            text.detach()
            size = output.tell()
            output.seek(0)
            self.response_headers("text/csv; charset=utf-8", size, filename=filename)
            shutil.copyfileobj(output, self.wfile)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not self.allowed() or (origin and origin != f"http://{self.headers.get('Host')}"):
            self.send_error(403)
        elif self.path != "/api/reports":
            self.send_error(404)
        elif self.headers.get("X-ICS-Dashboard") != "report":
            self.send_error(403)
        else:
            try:
                result = self.server.monitor.generate_report()
            except ValueError as error:
                self.json({"error": str(error)}, 409)
            except sqlite3.Error:
                self.json({"error": "The report could not be saved to the local database."}, 500)
            else:
                self.json(result, 201)


def capture_worker(monitor, stop, target, settings):
    try:
        target(monitor, stop, settings)
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        monitor.status("offline", f"Monitoring stopped: {error}")
        monitor.finish("Monitoring stopped")


def port_number(text):
    port = int(text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Provide a TCP port from 1 to 65535.")
    return port


def stop_when_host_exits(web):
    while sys.stdin.buffer.read(4096):
        pass
    web.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=port_number, default=8766)
    parser.add_argument("--simulator-port", type=port_number, default=8765)
    available_bundle = DESKTOP_BUNDLE if (DESKTOP_BUNDLE / "signals.json").is_file() else DEFAULT_BUNDLE
    parser.add_argument("--bundle", type=Path, default=available_bundle)
    parser.add_argument("--database", type=Path, default=DEFAULT_DB)
    parser.add_argument("--open", action="store_true", help="open the dashboard in the default browser")
    parser.add_argument("--interface", help="TShark interface name or number for passive packet capture")
    parser.add_argument("--client", type=ip_address, help="monitor IP address in passive capture mode")
    parser.add_argument("--server", type=ip_address, help="controller IP address in passive capture mode")
    parser.add_argument("--modbus-port", type=port_number, default=502)
    parser.add_argument("--tshark", default="tshark", help="TShark executable path")
    parser.add_argument("--exit-on-stdin", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.interface and (args.client is None or args.server is None or args.client.version != args.server.version):
        parser.error("The capture interface requires client and server IP addresses from the same IP family.")
    if (args.client or args.server) and not args.interface:
        parser.error("Provide --interface to use packet capture instead of the local simulator feed.")
    stop = threading.Event()
    try:
        if args.interface:
            monitor = Monitor(args.database, args.bundle, "Passive capture", "Starting the capture interface.")
            target, source_settings = watch_capture, args
        else:
            monitor = Monitor(args.database, args.bundle, "Conveyor Lab", "Connecting to Conveyor Lab.")
            target, source_settings = watch_simulator, args.simulator_port
    except (OSError, sqlite3.Error, ValueError, KeyError) as error:
        parser.exit(1, f"Could not load the dashboard: {error}\n")
    with ThreadingHTTPServer((HOST, args.http_port), Dashboard) as web:
        web.monitor = monitor
        worker = threading.Thread(target=capture_worker, args=(monitor, stop, target, source_settings), daemon=True)
        worker.start()
        if args.exit_on_stdin:
            threading.Thread(target=stop_when_host_exits, args=(web,), daemon=True).start()
        url = f"http://{HOST}:{web.server_port}"
        print(f"ICS Detector dashboard: {url}", flush=True)
        try:
            if args.open:
                webbrowser.open(url)
            web.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join(6)
            if not worker.is_alive():
                monitor.finish("Dashboard stopped")
    monitor.db.close()


if __name__ == "__main__":
    main()
