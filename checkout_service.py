"""Checkout Service.

Endpoints
  POST /checkout   {"order_id": "...", "amount": 12.34}
                   -> 200 {"status": "confirmed", ...}          payment approved
                   -> 504 {"status": "failed", "error": "payment_timeout", ...}
                   -> 502 {"status": "failed", "error": "payment_unavailable" | "payment_rejected", ...}
  GET  /health     liveness check
  GET  /metrics    request counts, error rate and latency (JSON)

Every request gets a trace ID (taken from the incoming X-Trace-Id header, or generated here)
that is sent to the Payment Service, written to every log line, and returned to the caller.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request

from observability import (
    TRACE_HEADER,
    JSONRequestHandler,
    Metrics,
    get_logger,
    log_event,
    new_trace_id,
    serve,
)

SERVICE = "checkout"
HOST = os.environ.get("CHECKOUT_HOST", "127.0.0.1")
PORT = int(os.environ.get("CHECKOUT_PORT", "8001"))
PAYMENT_URL = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8002").rstrip("/")
TIMEOUT_S = float(os.environ.get("CHECKOUT_TIMEOUT_SECONDS", "2.0"))

log = get_logger(SERVICE)
metrics = Metrics(SERVICE)


class PaymentTimeout(Exception):
    """Payment did not answer within TIMEOUT_S.

    phase="connect":  no TCP connection in time  -> Payment is probably down/unreachable.
    phase="response": connected, but no reply in time -> Payment is up but slow.
    """

    def __init__(self, phase: str):
        super().__init__(phase)
        self.phase = phase


class PaymentUnavailable(Exception):
    """Payment could not be reached (connection refused, reset, ...)."""


def call_payment(trace_id: str, order_id: str, amount: float) -> tuple[int, dict]:
    """POST /pay on the Payment Service, propagating the trace ID. Returns (status, body)."""
    request = urllib.request.Request(
        f"{PAYMENT_URL}/pay",
        data=json.dumps({"order_id": order_id, "amount": amount}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", TRACE_HEADER: trace_id},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:  # Payment answered, but with 4xx/5xx
        try:
            body = json.loads(exc.read() or b"{}")
        except ValueError:
            body = {}
        return exc.code, body
    except (TimeoutError, socket.timeout) as exc:
        # Raised unwrapped while waiting for the response: we connected, Payment is just slow.
        raise PaymentTimeout("response") from exc
    except urllib.error.URLError as exc:
        # urllib wraps errors raised while connecting/sending the request in URLError.
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise PaymentTimeout("connect") from exc
        raise PaymentUnavailable(str(exc.reason)) from exc
    except OSError as exc:
        raise PaymentUnavailable(str(exc)) from exc


class CheckoutHandler(JSONRequestHandler):

    def do_GET(self):
        if self.path == "/health":
            self.send_json(200, {"status": "ok", "service": SERVICE})
        elif self.path == "/metrics":
            self.send_json(200, metrics.snapshot())
        else:
            self.send_json(404, {"error": "not_found"})

    def do_POST(self):
        if self.path == "/checkout":
            self.handle_checkout()
        else:
            self.send_json(404, {"error": "not_found"})

    def handle_checkout(self):
        start = time.perf_counter()
        self.trace_id = self.headers.get(TRACE_HEADER) or new_trace_id()
        tid = self.trace_id

        try:
            body = self.read_json()
            order_id = str(body["order_id"])
            amount = float(body["amount"])
            if amount <= 0:
                raise ValueError("amount must be positive")
        except (ValueError, KeyError, TypeError) as exc:
            message = f"missing field: {exc.args[0]}" if isinstance(exc, KeyError) else str(exc)
            log_event(log, logging.WARNING, "bad_request", tid, error=message)
            self.respond(start, 400, "bad_request",
                         {"status": "failed", "error": "bad_request", "message": message})
            return

        log_event(log, logging.INFO, "request_received", tid,
                  path=self.path, order_id=order_id, amount=amount)
        log_event(log, logging.INFO, "payment_call_started", tid,
                  url=f"{PAYMENT_URL}/pay", timeout_s=TIMEOUT_S)

        call_start = time.perf_counter()
        try:
            status, payment = call_payment(tid, order_id, amount)
        except PaymentTimeout as exc:
            waited_ms = round((time.perf_counter() - call_start) * 1000, 1)
            log_event(log, logging.ERROR, "payment_call_timeout", tid,
                      timeout_s=TIMEOUT_S, phase=exc.phase, waited_ms=waited_ms,
                      order_id=order_id)
            self.respond(start, 504, "payment_timeout", {
                "status": "failed", "error": "payment_timeout", "order_id": order_id,
                "timeout_phase": exc.phase,
                "message": f"Payment Service did not respond within {TIMEOUT_S}s",
            })
            return
        except PaymentUnavailable as exc:
            log_event(log, logging.ERROR, "payment_call_failed", tid,
                      error=str(exc), order_id=order_id)
            self.respond(start, 502, "payment_unavailable", {
                "status": "failed", "error": "payment_unavailable", "order_id": order_id,
                "message": f"Payment Service unreachable: {exc}",
            })
            return

        call_ms = round((time.perf_counter() - call_start) * 1000, 1)
        if status == 200 and payment.get("status") == "approved":
            log_event(log, logging.INFO, "payment_call_succeeded", tid,
                      payment_status=status, payment_id=payment.get("payment_id"),
                      call_latency_ms=call_ms)
            self.respond(start, 200, "success", {
                "status": "confirmed", "order_id": order_id,
                "payment_id": payment.get("payment_id"),
            })
        else:
            log_event(log, logging.ERROR, "payment_call_rejected", tid,
                      payment_status=status, payment_body=payment, call_latency_ms=call_ms)
            self.respond(start, 502, "payment_rejected", {
                "status": "failed", "error": "payment_rejected", "order_id": order_id,
            })

    def respond(self, start: float, status: int, outcome: str, payload: dict) -> None:
        """Send the response, then record metrics and the final request log line."""
        payload["trace_id"] = self.trace_id
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        payload["latency_ms"] = latency_ms
        self.send_json(status, payload)

        ok = status < 400
        metrics.record(ok, latency_ms, outcome)
        log_event(log, logging.INFO if ok else logging.ERROR, "request_completed", self.trace_id,
                  status=status, outcome=outcome, latency_ms=latency_ms)


if __name__ == "__main__":
    serve(CheckoutHandler, HOST, PORT, log, payment_url=PAYMENT_URL, timeout_s=TIMEOUT_S)
