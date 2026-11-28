"""Payment Service.

Endpoints
  POST /pay            {"order_id": "...", "amount": 12.34} -> {"status": "approved", "payment_id": "..."}
  GET  /health         liveness check
  GET  /metrics        request counts, error rate and latency (JSON)
  GET  /admin/delay    show the injected delay
  POST /admin/delay    {"seconds": 5} -> inject a delay into every /pay request (0 removes it)

The delay can also be set at startup with PAYMENT_DELAY_SECONDS=5.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
import uuid

from observability import (
    TRACE_HEADER,
    JSONRequestHandler,
    Metrics,
    get_logger,
    log_event,
    new_trace_id,
    serve,
)

SERVICE = "payment"
HOST = os.environ.get("PAYMENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("PAYMENT_PORT", "8002"))
SLOW_REQUEST_MS = 1000  # requests slower than this are logged as WARNING

log = get_logger(SERVICE)
metrics = Metrics(SERVICE)

# Fault injection: extra seconds to sleep inside every /pay request.
_delay_lock = threading.Lock()
_delay_seconds = float(os.environ.get("PAYMENT_DELAY_SECONDS", "0"))


def get_delay() -> float:
    with _delay_lock:
        return _delay_seconds


def set_delay(seconds: float) -> None:
    global _delay_seconds
    with _delay_lock:
        _delay_seconds = seconds


class PaymentHandler(JSONRequestHandler):

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ok", "service": SERVICE})
        elif self.path == "/metrics":
            self.send_json(200, metrics.snapshot())
        elif self.path == "/admin/delay":
            self.send_json(200, {"delay_seconds": get_delay()})
        else:
            self.send_json(404, {"error": "not_found"})

    def do_POST(self):
        if self.path == "/pay":
            self.handle_pay()
        elif self.path == "/admin/delay":
            self.handle_set_delay()
        else:
            self.send_json(404, {"error": "not_found"})

    def handle_pay(self):
        start = time.perf_counter()
        incoming = self.headers.get(TRACE_HEADER)
        self.trace_id = incoming or new_trace_id()
        tid = self.trace_id

        try:
            body = self.read_json()
            order_id = str(body["order_id"])
            amount = float(body["amount"])
        except (ValueError, KeyError, TypeError) as exc:
            message = f"missing field: {exc.args[0]}" if isinstance(exc, KeyError) else str(exc)
            log_event(log, logging.WARNING, "bad_request", tid, error=message)
            self.send_json(400, {"status": "rejected", "error": "bad_request",
                                 "message": message, "trace_id": tid})
            self._finish(start, status=400, ok=False, outcome="bad_request")
            return

        log_event(log, logging.INFO, "request_received", tid,
                  path=self.path, order_id=order_id, amount=amount,
                  trace_id_propagated=incoming is not None)

        delay = get_delay()
        if delay > 0:
            log_event(log, logging.WARNING, "injected_delay", tid, delay_s=delay)
            time.sleep(delay)

        time.sleep(random.uniform(0.02, 0.06))  # simulate talking to a card processor
        payment_id = "pay_" + uuid.uuid4().hex[:12]
        log_event(log, logging.INFO, "payment_approved", tid,
                  order_id=order_id, payment_id=payment_id)

        try:
            self.send_json(200, {"status": "approved", "payment_id": payment_id,
                                 "order_id": order_id, "trace_id": tid})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # The caller (Checkout) already gave up and closed the connection.
            log_event(log, logging.WARNING, "client_disconnected", tid,
                      note="caller closed the connection before the response was sent")
            self._finish(start, status=200, ok=False, outcome="client_disconnected")
            return
        self._finish(start, status=200, ok=True, outcome="approved")

    def handle_set_delay(self):
        try:
            seconds = float(self.read_json().get("seconds", 0))
            if seconds < 0:
                raise ValueError("seconds must be >= 0")
        except (ValueError, TypeError) as exc:
            self.send_json(400, {"error": str(exc)})
            return
        previous = get_delay()
        set_delay(seconds)
        log_event(log, logging.WARNING, "fault_injection_updated", None,
                  previous_delay_s=previous, delay_s=seconds)
        self.send_json(200, {"delay_seconds": seconds, "previous_delay_seconds": previous})

    def _finish(self, start: float, status: int, ok: bool, outcome: str) -> None:
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        metrics.record(ok, latency_ms, outcome)
        extra = {}
        if not ok:
            level = logging.ERROR
        elif latency_ms > SLOW_REQUEST_MS:
            level = logging.WARNING  # succeeded, but slower than callers will wait
            extra["slow"] = True
        else:
            level = logging.INFO
        log_event(log, level, "request_completed", self.trace_id,
                  status=status, outcome=outcome, latency_ms=latency_ms, **extra)


if __name__ == "__main__":
    serve(PaymentHandler, HOST, PORT, log, delay_s=get_delay())
