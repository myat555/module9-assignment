"""Shared observability helpers used by both services.

Provides:
  * Trace IDs     - generated at the edge (Checkout) and propagated in the X-Trace-Id header.
  * Structured logs - one JSON object per line in logs/<service>.log, plus a readable console line.
  * Metrics       - in-memory request counts, success/failure counts, error rate and latency
                    percentiles, exposed as JSON at GET /metrics.

Only the Python standard library is used, so there is nothing to install.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections import Counter, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TRACE_HEADER = "X-Trace-Id"
LOG_DIR = os.environ.get(
    "LOG_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
)


# --------------------------------------------------------------------------- trace IDs

def new_trace_id() -> str:
    """Return a new 32-hex-character trace ID (same shape as a W3C trace-id)."""
    return uuid.uuid4().hex


# --------------------------------------------------------------------------- logging

class _JsonFormatter(logging.Formatter):
    """Machine-readable log line: easy to grep, filter and join across services."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, timezone.utc)
        payload = {
            "ts": ts.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": record.name,
            "trace_id": getattr(record, "trace_id", None),
            "event": record.getMessage(),
        }
        payload.update(getattr(record, "fields", {}))
        return json.dumps(payload)


class _ConsoleFormatter(logging.Formatter):
    """Human-readable log line for the terminal."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, timezone.utc)
        stamp = ts.strftime("%H:%M:%S.") + f"{ts.microsecond // 1000:03d}Z"  # UTC
        trace_id = getattr(record, "trace_id", None) or "-"
        fields = " ".join(f"{k}={v}" for k, v in getattr(record, "fields", {}).items())
        return (
            f"{stamp} {record.levelname:<7} [{record.name}] "
            f"trace_id={trace_id} event={record.getMessage()} {fields}".rstrip()
        )


def get_logger(service: str) -> logging.Logger:
    """Logger that writes JSON lines to logs/<service>.log and readable lines to stdout."""
    logger = logging.getLogger(service)
    if logger.handlers:  # already configured
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False

    os.makedirs(LOG_DIR, exist_ok=True)
    file_handler = logging.FileHandler(os.path.join(LOG_DIR, f"{service}.log"), encoding="utf-8")
    file_handler.setFormatter(_JsonFormatter())
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(_ConsoleFormatter())

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


def log_event(logger: logging.Logger, level: int, event: str,
              trace_id: str | None = None, **fields) -> None:
    """Emit one structured log event, e.g. log_event(log, logging.ERROR, "payment_call_timeout", tid, waited_ms=2003)."""
    logger.log(level, event, extra={"trace_id": trace_id, "fields": fields})


# --------------------------------------------------------------------------- metrics

def _percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


class Metrics:
    """Thread-safe in-memory request metrics for one service.

    Keeps lifetime totals plus a sliding window of the most recent requests. The window
    makes recovery visible immediately: the lifetime error rate only decays slowly after
    an incident, while the recent-window error rate drops back to 0% as soon as requests
    succeed again.
    """

    def __init__(self, service: str, window: int = 10):
        self.service = service
        self.window = window
        self._lock = threading.Lock()
        self._started = time.time()
        self._total = 0
        self._success = 0
        self._failure = 0
        self._outcomes: Counter[str] = Counter()
        self._latencies: list[float] = []
        self._recent: deque[tuple[bool, float]] = deque(maxlen=window)

    def record(self, ok: bool, latency_ms: float, outcome: str) -> None:
        with self._lock:
            self._total += 1
            if ok:
                self._success += 1
            else:
                self._failure += 1
            self._outcomes[outcome] += 1
            self._latencies.append(latency_ms)
            self._recent.append((ok, latency_ms))

    def snapshot(self) -> dict:
        with self._lock:
            latencies = list(self._latencies)
            recent = list(self._recent)
            total, success, failure = self._total, self._success, self._failure
            outcomes = dict(self._outcomes)

        recent_latencies = [lat for _, lat in recent]
        recent_failures = sum(1 for ok, _ in recent if not ok)
        return {
            "service": self.service,
            "uptime_s": round(time.time() - self._started, 1),
            "requests_total": total,
            "success_total": success,
            "failure_total": failure,
            "error_rate": round(failure / total, 3) if total else 0.0,
            "outcomes": outcomes,
            "latency_ms": {
                "avg": round(sum(latencies) / len(latencies), 1) if latencies else 0.0,
                "p50": round(_percentile(latencies, 50), 1),
                "p95": round(_percentile(latencies, 95), 1),
                "max": round(max(latencies), 1) if latencies else 0.0,
                "last": round(latencies[-1], 1) if latencies else 0.0,
            },
            "recent_window": {
                "size": self.window,
                "requests": len(recent),
                "failures": recent_failures,
                "error_rate": round(recent_failures / len(recent), 3) if recent else 0.0,
                "avg_latency_ms": round(sum(recent_latencies) / len(recent_latencies), 1)
                if recent_latencies else 0.0,
                "p95_latency_ms": round(_percentile(recent_latencies, 95), 1),
            },
        }


# --------------------------------------------------------------------------- HTTP plumbing

class JSONRequestHandler(BaseHTTPRequestHandler):
    """Base handler with JSON helpers. Echoes the trace ID back in every response."""

    server_version = "Module9Lab/1.0"
    trace_id: str | None = None

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    def send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.trace_id:
            self.send_header(TRACE_HEADER, self.trace_id)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002 - signature from BaseHTTPRequestHandler
        # Silence http.server's default access log; the services emit structured logs instead.
        pass


def serve(handler_cls: type[BaseHTTPRequestHandler], host: str, port: int,
          logger: logging.Logger, **startup_fields) -> None:
    """Run a threaded HTTP server until Ctrl+C. Each request gets its own thread, so one
    slow request never blocks the others (or the /health and /metrics endpoints)."""
    server = ThreadingHTTPServer((host, port), handler_cls)
    log_event(logger, logging.INFO, "service_started", host=host, port=port, **startup_fields)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        log_event(logger, logging.INFO, "service_stopped")
