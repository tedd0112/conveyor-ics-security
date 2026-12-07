"""Score timestamped Modbus observations and keep a local monitoring journal."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from . import conveyor_cadence
from .conveyor_hybrid import Poll, pair_latency, settings
from .flow_features import Window
from .ics_flow import scores
from .prepare_windows import WINDOW_MS


SIGNALS = {
    "no_reply": ("PLC replies missing", "High", "No successful reply arrived within the configured interval."),
    "repeated_timeouts": ("Repeated request timeouts", "Warning", "Two or more observed requests timed out within ten seconds."),
    "sustained_slow_replies": ("Sustained slow replies", "Warning", "Consecutive successful replies exceeded the calibrated latency threshold."),
    "unstable_reply_latency": ("Unstable reply latency", "Warning", "Several consecutive replies varied sharply in response time."),
    "connection_failures": ("Repeated connection failures", "Warning", "Two or more transactions lost their TCP connection within ten seconds."),
    "modbus_reply_errors": ("Repeated Modbus reply errors", "Warning", "Two or more Modbus requests received error replies or unexpected responses within ten seconds."),
    "rapid_polling": ("Rapid Modbus polling", "Warning", "At least six requests were observed within two seconds on this link."),
    "isolation_forest": ("Unusual traffic pattern", "Watch", "The Isolation Forest flagged consecutive windows of request gaps, reply gaps, and latency."),
}
RESULTS = ("ok", "timeout", "connection_error", "protocol_error")
ERROR_SIGNALS = {"timeout": "repeated_timeouts", "connection_error": "connection_failures",
                 "protocol_error": "modbus_reply_errors"}
FAST_POLL_WINDOW_MS = 2_000
FAST_POLL_LIMIT = 6
JITTER_WINDOW_MS = 4_500
JITTER_CHANGE_MS = 80
CHART_MS = 60_000


@dataclass(frozen=True)
class Observation:
    sent_ms: float
    observed_ms: float
    transaction: int
    unit: int
    function: int
    request_bytes: int
    response_bytes: int
    result: str
    latency_ms: float | None = None


class GapWindow:
    def __init__(self):
        self.last = 0.0
        self.samples = deque()

    def close(self, stop):
        longest = 0.0
        values = []
        while self.samples and self.samples[0][0] < stop:
            stamp, value = self.samples.popleft()
            longest = max(longest, stamp - self.last)
            self.last = stamp
            values.append(value)
        return max(longest, stop - self.last) / 1000, values


class Session:
    def __init__(self, identifier, started, source, link):
        self.id = identifier
        self.started_utc = started
        self.source = source
        self.link = link
        self.elapsed_ms = 0.0
        self.end_reason = None
        self.requests = GapWindow()
        self.replies = GapWindow()
        self.last_good = None
        self.watch_from = None
        self.previous = None
        self.failures = {result: deque() for result in ERROR_SIGNALS}
        self.poll_times = deque()
        self.reply_latencies = deque(maxlen=4)
        self.open_alerts = {}
        self.counts = dict.fromkeys(RESULTS, 0)
        self.next_window = WINDOW_MS
        self.last_id = 0
        self.score = None
        self.score_window_ms = None
        self.high_windows = 0


class Monitor:
    def __init__(self, database: Path, bundle: Path, source: str, waiting: str):
        self.config, self.manifest, self.model = settings(bundle)
        if tuple(self.manifest["features"]) != conveyor_cadence.FEATURES:
            raise ValueError("Live monitoring requires the calibrated conveyor cadence model.")
        self.bundle = bundle.name
        self.database = database
        self.source = source
        self.source_state = "waiting"
        self.source_message = waiting
        self.session = None
        self.lock = threading.RLock()
        database.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(database, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS traffic (
                id INTEGER PRIMARY KEY, session TEXT, sent_ms REAL, observed_ms REAL,
                transaction_id INTEGER, unit_id INTEGER, function INTEGER, request_bytes INTEGER,
                response_bytes INTEGER, result TEXT, latency_ms REAL
            );
            CREATE INDEX IF NOT EXISTS traffic_by_session ON traffic(session, id);
            CREATE INDEX IF NOT EXISTS traffic_by_time ON traffic(session, observed_ms);
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY, session TEXT, channel TEXT, opened_ms REAL, last_ms REAL,
                closed_ms REAL, end_reason TEXT, value REAL, threshold REAL
            );
            CREATE INDEX IF NOT EXISTS alerts_by_session ON alerts(session, id);
            CREATE TABLE IF NOT EXISTS reports (
                id TEXT PRIMARY KEY, session TEXT, created_utc TEXT, last_row INTEGER, snapshot TEXT
            );
        """)

    def status(self, state, message):
        with self.lock:
            self.source_state = state
            self.source_message = message

    def begin(self, identifier, started, link):
        with self.lock:
            self.finish("Session changed")
            self.session = Session(identifier, started, self.source, link)

    def finish(self, reason):
        with self.lock, self.db:
            session = self.session
            if session and session.end_reason is None:
                session.end_reason = reason
                for channel in list(session.open_alerts):
                    self.close_alert(channel, session.elapsed_ms, "session_ended")

    def raise_alert(self, channel, stamp, value, threshold):
        session = self.session
        current = session.open_alerts.get(channel)
        gap = self.config["new_episode_gap_ms"]
        if current and channel != "no_reply" and stamp - current[1] > gap:
            self.close_alert(channel, current[1] + gap)
            current = None
        if current:
            identifier, last = current
            stamp = max(last, stamp)
            self.db.execute("UPDATE alerts SET last_ms=?, value=? WHERE id=?", (stamp, value, identifier))
        else:
            identifier = self.db.execute(
                "INSERT INTO alerts(session, channel, opened_ms, last_ms, value, threshold) VALUES (?, ?, ?, ?, ?, ?)",
                (session.id, channel, stamp, stamp, value, threshold),
            ).lastrowid
        session.open_alerts[channel] = (identifier, stamp)

    def close_alert(self, channel, stamp, reason="cleared"):
        identifier, last = self.session.open_alerts.pop(channel)
        self.db.execute("UPDATE alerts SET closed_ms=?, end_reason=? WHERE id=?",
                        (max(last, stamp), reason, identifier))

    def check_outage(self, stamp):
        session = self.session
        limit = self.config["outage_after_ms"]
        from_ms = session.last_good if session.last_good is not None else session.watch_from
        if from_ms is not None and stamp - from_ms >= limit:
            if "no_reply" not in session.open_alerts:
                self.raise_alert("no_reply", from_ms + limit, limit, limit)

    def expire_evidence(self, stamp, *, include_model):
        gap = self.config["new_episode_gap_ms"]
        for channel, (_, last) in list(self.session.open_alerts.items()):
            if channel == "isolation_forest" and not include_model:
                continue
            if channel != "no_reply" and stamp - last > gap:
                self.close_alert(channel, last + gap)

    def record(self, observation):
        session = self.session
        row = observation
        now = row.observed_ms
        if row.request_bytes:
            session.requests.samples.append((row.sent_ms, None))
            if session.watch_from is None:
                session.watch_from = row.sent_ms
            self.check_rate(row)
        self.check_outage(now)
        if row.result == "ok":
            session.replies.samples.append((now, row.latency_ms))
            session.last_good = now
            if "no_reply" in session.open_alerts:
                self.close_alert("no_reply", now)
        current = Poll(now, row.result, row.latency_ms)
        latency_cutoff = self.config["latency_threshold_ms"]
        if session.previous and current.latency_ms is not None:
            slow_pair = pair_latency(session.previous, current)
            if slow_pair is not None and slow_pair > latency_cutoff:
                self.raise_alert("sustained_slow_replies", now, current.latency_ms, latency_cutoff)
        session.previous = current
        self.check_transaction_result(row)
        session.last_id = self.db.execute(
            """INSERT INTO traffic(session, sent_ms, observed_ms, transaction_id, unit_id, function,
                       request_bytes, response_bytes, result, latency_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session.id, row.sent_ms, now, row.transaction, row.unit, row.function, row.request_bytes,
             row.response_bytes, row.result, row.latency_ms),
        ).lastrowid
        session.counts[row.result] += 1

    def check_rate(self, row):
        times = self.session.poll_times
        times.append(row.sent_ms)
        if len(times) > 1 and times[-1] < times[-2]:
            times = self.session.poll_times = deque(sorted(times))
        while times[-1] - times[0] > FAST_POLL_WINDOW_MS:
            times.popleft()
        if len(times) >= FAST_POLL_LIMIT:
            self.raise_alert("rapid_polling", row.observed_ms, len(times), FAST_POLL_LIMIT)

    def check_transaction_result(self, row):
        session = self.session
        latencies = session.reply_latencies
        now = row.observed_ms
        if row.latency_ms is not None:
            latencies.append((now, row.latency_ms))
            if len(latencies) == latencies.maxlen and now - latencies[0][0] <= JITTER_WINDOW_MS:
                values = [latency for _, latency in latencies]
                if all(abs(first - second) >= JITTER_CHANGE_MS for first, second in zip(values, values[1:])):
                    self.raise_alert("unstable_reply_latency", now, max(values) - min(values), JITTER_CHANGE_MS)
            return
        latencies.clear()
        if row.result == "timeout" and not row.request_bytes:
            return
        recent = session.failures.get(row.result)
        if recent is not None:
            while recent and now - recent[0] > self.config["timeout_lookback_ms"]:
                recent.popleft()
            recent.append(now)
            if len(recent) >= 2:
                self.raise_alert(ERROR_SIGNALS[row.result], now, len(recent), 2)

    def score_through(self, watermark):
        session = self.session
        threshold = self.manifest["threshold"]
        while session.next_window <= watermark:
            stop = session.next_window
            session.next_window += WINDOW_MS
            request_gap, _ = session.requests.close(stop)
            reply_gap, latencies = session.replies.close(stop)
            if session.watch_from is None or stop <= session.watch_from:
                continue
            start_s, stop_s = (stop - WINDOW_MS) / 1000, stop / 1000
            window = Window(start_s, stop_s, start_s,
                            (request_gap, reply_gap, median(latencies) if latencies else 0.0))
            session.score = float(scores(self.model, [window])[0])
            session.score_window_ms = stop
            session.high_windows = session.high_windows + 1 if session.score > threshold else 0
            if session.high_windows >= self.config["forest_confirmation_windows"]:
                self.raise_alert("isolation_forest", stop, session.score, threshold)

    def ingest(self, rows, elapsed_ms, watermark):
        with self.lock, self.db:
            session = self.session
            for row in sorted(rows, key=lambda row: row.observed_ms):
                self.expire_evidence(row.observed_ms, include_model=False)
                self.record(row)
            # Multiple requests may be in flight and finish in a different order.
            if rows:
                session.requests.samples = deque(sorted(session.requests.samples))
            self.score_through(watermark)
            session.elapsed_ms = max(session.elapsed_ms, elapsed_ms)
            self.check_outage(elapsed_ms)
            self.expire_evidence(watermark, include_model=True)

    def state(self):
        with self.lock:
            output = {"source": self.source, "state": self.source_state, "message": self.source_message,
                      "bundle": self.bundle, "threshold": self.manifest["threshold"],
                      "signals": list(SIGNALS), "session": None}
            session = self.session
            if session is None:
                return output
            end = session.elapsed_ms
            alerts = self.alerts(session.id, 40)
            rows = self.db.execute("SELECT * FROM traffic WHERE session=? ORDER BY id DESC LIMIT 80",
                                   (session.id,))
            first = max(0, end - CHART_MS)
            points = self.db.execute("""
                SELECT CAST(observed_ms / 1000 AS INTEGER) AS second, AVG(latency_ms) AS latency_ms,
                       SUM(CASE WHEN result='timeout' THEN 1 ELSE 0 END) AS timeouts
                FROM traffic WHERE session=? AND observed_ms>=? GROUP BY second ORDER BY second
            """, (session.id, first))
            output["session"] = {**self.details(session), "traffic": [dict(row) for row in rows],
                                 "chart": [dict(point) for point in points], "chart_start_ms": first,
                                 "alerts": alerts, "active_alerts": len(session.open_alerts),
                                 "alert_count": self.db.execute("SELECT COUNT(*) FROM alerts WHERE session=?",
                                                                (session.id,)).fetchone()[0]}
            return output

    @staticmethod
    def details(session):
        return {"id": session.id, "started_utc": session.started_utc, "source": session.source,
                "link": session.link, "elapsed_ms": session.elapsed_ms, "end_reason": session.end_reason,
                "counts": dict(session.counts), "score": session.score, "score_window_ms": session.score_window_ms,
                "last_reply_ms": session.last_good}

    def alerts(self, session_id, limit=-1):
        rows = self.db.execute("SELECT * FROM alerts WHERE session=? ORDER BY opened_ms DESC, id DESC LIMIT ?",
                               (session_id, limit))
        return [{**dict(row), **dict(zip(("title", "severity", "description"), SIGNALS[row["channel"]]))}
                for row in rows]

    def generate_report(self):
        with self.lock, self.db:
            session = self.session
            if session is None or not session.last_id:
                raise ValueError("Wait for the first live transaction before generating a report.")
            identifier = uuid.uuid4().hex
            created = datetime.now(timezone.utc).isoformat()
            metadata = {**self.details(session), "bundle": self.bundle, "threshold": self.manifest["threshold"],
                        "report_id": identifier, "created_utc": created, "capture_state": self.source_state}
            metrics = dict(self.db.execute("""
                SELECT ROUND(AVG(latency_ms), 3) AS average_reply_ms, ROUND(MAX(latency_ms), 3) AS maximum_reply_ms
                FROM traffic WHERE session=?
            """, (session.id,)).fetchone())
            recent = self.db.execute("""
                SELECT observed_ms, transaction_id, unit_id, function, result, latency_ms
                FROM traffic WHERE session=? ORDER BY id DESC LIMIT 20
            """, (session.id,))
            snapshot = {**metadata, **metrics, "alerts": self.alerts(session.id),
                        "recent_traffic": [dict(row) for row in recent]}
            self.db.execute("INSERT INTO reports VALUES (?, ?, ?, ?, ?)",
                            (identifier, session.id, created, session.last_id, json.dumps(snapshot)))
            return self.report_card(snapshot)

    @staticmethod
    def report_card(report):
        return {key: report[key] for key in ("report_id", "created_utc", "source", "link", "elapsed_ms", "counts")} | {
            "alerts": len(report["alerts"]), "transactions": sum(report["counts"].values()),
        }

    def reports(self):
        with self.lock:
            rows = self.db.execute("SELECT snapshot FROM reports ORDER BY created_utc DESC")
            return [self.report_card(json.loads(row[0])) for row in rows]

    def report(self, identifier):
        with self.lock:
            row = self.db.execute("SELECT * FROM reports WHERE id=?", (identifier,)).fetchone()
            if row:
                return row["session"], row["last_row"], json.loads(row["snapshot"])
