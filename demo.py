"""End-to-end demo: baseline -> Payment delay (timeout failure) -> recovery.

Start both services first (see README.md), then in a third terminal:
    python demo.py [--delay 5] [--baseline 5] [--failures 5] [--recovery 10]

The demo must run on the same machine as the services because it reads logs/*.log to
follow a failed request's trace ID across both services.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request

from follow_trace import find_trace, format_timeline

CHECKOUT_URL = os.environ.get("CHECKOUT_URL", "http://127.0.0.1:8001").rstrip("/")
PAYMENT_URL = os.environ.get("PAYMENT_URL", "http://127.0.0.1:8002").rstrip("/")

_order_numbers = itertools.count(1)


def http(method: str, url: str, payload: dict | None = None, timeout: float = 30):
    """Tiny HTTP client. Returns (status, json_body, elapsed_ms)."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    elapsed_ms = (time.perf_counter() - start) * 1000
    return status, json.loads(raw or b"{}"), elapsed_ms


def banner(title: str) -> None:
    print("\n" + "=" * 100 + f"\n{title}\n" + "=" * 100, flush=True)


def one_checkout(phase: str) -> dict:
    order_id = f"order-{next(_order_numbers):03d}"
    amount = round(random.uniform(10, 200), 2)
    status, body, elapsed = http("POST", f"{CHECKOUT_URL}/checkout",
                                 {"order_id": order_id, "amount": amount})
    detail = (f"payment_id={body.get('payment_id')}" if status == 200
              else f"error={body.get('error')}")
    print(f"  {order_id}  HTTP {status}  {elapsed:7.1f}ms  "
          f"trace_id={body.get('trace_id')}  {detail}", flush=True)
    return {"phase": phase, "order_id": order_id, "status": status,
            "latency_ms": elapsed, "trace_id": body.get("trace_id")}


def summarize(m: dict) -> str:
    lat, win = m["latency_ms"], m["recent_window"]
    return (f"requests={m['requests_total']} success={m['success_total']} "
            f"failure={m['failure_total']} error_rate={m['error_rate']:.1%} | "
            f"latency avg={lat['avg']}ms p95={lat['p95']}ms max={lat['max']}ms | "
            f"last {win['requests']}: error_rate={win['error_rate']:.1%} "
            f"avg={win['avg_latency_ms']}ms p95={win['p95_latency_ms']}ms")


def show_metrics() -> None:
    _, checkout, _ = http("GET", f"{CHECKOUT_URL}/metrics")
    _, payment, _ = http("GET", f"{PAYMENT_URL}/metrics")
    print(f"\n  [metrics] checkout: {summarize(checkout)}")
    print(f"  [metrics] payment : {summarize(payment)}")
    print("\n  GET /metrics (checkout):")
    print("\n".join("    " + line for line in json.dumps(checkout, indent=2).splitlines()))


def pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, int(round(p / 100 * len(ordered))) - 1)] if ordered else 0.0


def print_summary(results: list[dict]) -> None:
    banner("SUMMARY (measured by the demo client)")
    print(f"  {'phase':<10} {'requests':>8} {'failures':>8} {'error rate':>10} "
          f"{'avg latency':>12} {'p95 latency':>12}")
    for phase in ("baseline", "failure", "recovery"):
        rows = [r for r in results if r["phase"] == phase]
        if not rows:
            continue
        lat = [r["latency_ms"] for r in rows]
        failures = sum(1 for r in rows if r["status"] >= 400)
        print(f"  {phase:<10} {len(rows):>8} {failures:>8} {failures / len(rows):>10.1%} "
              f"{sum(lat) / len(lat):>10.1f}ms {pct(lat, 95):>10.1f}ms")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--delay", type=float, default=5.0,
                        help="seconds of delay to inject into Payment (default 5)")
    parser.add_argument("--baseline", type=int, default=5)
    parser.add_argument("--failures", type=int, default=5)
    parser.add_argument("--recovery", type=int, default=10)
    args = parser.parse_args()

    for name, url in (("checkout", CHECKOUT_URL), ("payment", PAYMENT_URL)):
        try:
            http("GET", f"{url}/health", timeout=3)
        except OSError as exc:
            print(f"{name} service is not reachable at {url} ({exc}).\n"
                  f"Start it first: python {name}_service.py")
            return 1

    results: list[dict] = []

    # ------------------------------------------------------------------ phase 1
    banner("PHASE 1 - BASELINE: Checkout -> Payment with no delay")
    status, body, _ = http("POST", f"{PAYMENT_URL}/admin/delay", {"seconds": 0})
    print(f"  POST {PAYMENT_URL}/admin/delay {{\"seconds\": 0}} -> HTTP {status} {body}")
    results += [one_checkout("baseline") for _ in range(args.baseline)]
    show_metrics()

    # ------------------------------------------------------------------ phase 2
    banner(f"PHASE 2 - FAILURE: inject a {args.delay:g}s delay into Payment "
           f"(longer than the Checkout timeout)")
    status, body, _ = http("POST", f"{PAYMENT_URL}/admin/delay", {"seconds": args.delay})
    print(f"  POST {PAYMENT_URL}/admin/delay {{\"seconds\": {args.delay:g}}} -> HTTP {status} {body}")

    # Fire the first failing checkout in the background and probe /health while it is stuck.
    holder: list[dict] = []
    worker = threading.Thread(target=lambda: holder.append(one_checkout("failure")))
    worker.start()
    time.sleep(0.5)
    status, body, elapsed = http("GET", f"{CHECKOUT_URL}/health")
    print(f"  (while a checkout is waiting on Payment) GET /health -> HTTP {status} {body} "
          f"in {elapsed:.1f}ms", flush=True)
    worker.join()
    results += holder + [one_checkout("failure") for _ in range(args.failures - 1)]

    status, body, elapsed = http("GET", f"{CHECKOUT_URL}/health")
    print(f"  after {args.failures} timeouts: GET /health -> HTTP {status} {body} "
          f"in {elapsed:.1f}ms  => Checkout is still running")

    print(f"  waiting {args.delay:g}s so the delayed Payment requests finish and log their outcome...",
          flush=True)
    time.sleep(args.delay)
    show_metrics()

    failed = next((r for r in results if r["phase"] == "failure" and r["status"] >= 400), None)
    if failed:
        banner(f"TRACE of failed request {failed['order_id']} "
               f"(python follow_trace.py {failed['trace_id']})")
        events = find_trace(failed["trace_id"])
        print(f"  trace_id={failed['trace_id']}  events={len(events)}  "
              f"services={', '.join(sorted({e['service'] for e in events}))}")
        print(format_timeline(events))

    # ------------------------------------------------------------------ phase 3
    banner("PHASE 3 - RECOVERY: remove the Payment delay")
    status, body, _ = http("POST", f"{PAYMENT_URL}/admin/delay", {"seconds": 0})
    print(f"  POST {PAYMENT_URL}/admin/delay {{\"seconds\": 0}} -> HTTP {status} {body}")
    results += [one_checkout("recovery") for _ in range(args.recovery)]
    show_metrics()

    print_summary(results)
    return 0


if __name__ == "__main__":
    sys.exit(main())
