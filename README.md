# Module 9 – Observability Lab: Checkout → Payment

Two small Python HTTP services. The **Checkout Service** calls the **Payment Service** for every order. Both services record structured logs, request latency, success and failure counts, and a shared **trace ID**. Those signals are then used to diagnose a timeout caused by a delay injected into Payment, and to confirm that the system recovers once the delay is removed.

The services use only the Python standard library. There are no external libraries.

## Architecture


### UML component diagram

Solid arrows are HTTP calls and log writes. Dashed `«use»` arrows mean both services import the shared observability module.

```mermaid
flowchart TB
    client["«actor»<br/>Client<br/>curl / demo.py"]
    tracer["«tool»<br/>follow_trace.py"]
    checkout["«component»<br/>Checkout Service<br/>checkout_service.py, port 8001<br/>timeout = 2 s"]
    payment["«component»<br/>Payment Service<br/>payment_service.py, port 8002<br/>injectable delay"]
    obs["«library»<br/>observability.py<br/>trace IDs, JSON logging, Metrics"]
    clog["«artifact»<br/>logs/checkout.log"]
    plog["«artifact»<br/>logs/payment.log"]

    client -->|"POST /checkout<br/>GET /health, /metrics"| checkout
    checkout -->|"POST /pay<br/>header X-Trace-Id"| payment
    client -.->|"POST /admin/delay<br/>GET /metrics"| payment
    checkout -.->|"«use»"| obs
    payment -.->|"«use»"| obs
    checkout -->|"writes JSON lines"| clog
    payment -->|"writes JSON lines"| plog
    tracer -->|"reads, joins on trace_id"| clog
    tracer -->|"reads, joins on trace_id"| plog
```

### How each observability requirement is met

| Requirement | Implementation |
|---|---|
| **Request logs** | Every step is logged with a timestamp, level, service, trace ID and event name: `request_received`, `payment_call_started`, `payment_call_timeout`, `injected_delay`, `request_completed`, and so on. Each line goes to the console in readable form and to `logs/<service>.log` as JSON (one object per line). Console times are in UTC. |
| **Request latency** | Each `request_completed` log line includes `latency_ms`. `GET /metrics` reports avg / p50 / p95 / max / last latency. |
| **Success/failure count** | `GET /metrics` reports `requests_total`, `success_total`, `failure_total`, `error_rate`, and a count of each outcome (`success`, `payment_timeout`, …). It also has a **recent window** (last 10 requests), so you can see recovery right away instead of waiting for the lifetime average to come down. |
| **Shared trace ID** | Checkout reuses an incoming `X-Trace-Id` header or generates a new one. It sends the ID to Payment in the same header, writes it on every log line, and returns it in the response header and body. Payment logs it too, along with `trace_id_propagated=True`. |

## Running the services

You need Python 3.9 or newer (tested on 3.15). Run each command from this folder.

**Terminal 1: Payment Service**
```bash
python payment_service.py
```

**Terminal 2: Checkout Service**
```bash
python checkout_service.py
```

**Terminal 3: full demo (baseline → failure → recovery), about 45 seconds**
```bash
python demo.py                  # options: --delay 5 --baseline 5 --failures 5 --recovery 10
```

Or drive it by hand:

```bash
# one checkout (Git Bash / macOS / Linux)
curl -i -X POST http://127.0.0.1:8001/checkout -H "Content-Type: application/json" \
     -d '{"order_id":"order-1","amount":49.99}'

# inject a 5 s delay into Payment (longer than Checkout's 2 s timeout), then remove it
curl -X POST http://127.0.0.1:8002/admin/delay -d '{"seconds":5}'
curl -X POST http://127.0.0.1:8002/admin/delay -d '{"seconds":0}'

# metrics and health
curl http://127.0.0.1:8001/metrics
curl http://127.0.0.1:8002/metrics
curl http://127.0.0.1:8001/health

# follow one request across both services (you can paste just the start of the ID)
python follow_trace.py <trace_id>
python follow_trace.py --last-failure
```


| Setting (environment variable) | Default |
|---|---|
| `CHECKOUT_PORT` / `PAYMENT_PORT` | `8001` / `8002` |
| `PAYMENT_URL` (used by Checkout) | `http://127.0.0.1:8002` |
| `CHECKOUT_TIMEOUT_SECONDS` | `2.0` |
| `PAYMENT_DELAY_SECONDS` | `0` |
| `LOG_DIR` | `./logs` (new runs append, so delete it for a clean run) |


---

## 1. Successful request

The full output is in [evidence/01_successful_request.txt](evidence/01_successful_request.txt).

```
$ curl -i -X POST http://127.0.0.1:8001/checkout -H "Content-Type: application/json" -d '{"order_id":"order-manual","amount":49.99}'
HTTP/1.0 200 OK
Content-Type: application/json
X-Trace-Id: c560f3b2aab647aa9c1029c9c3ba046b

{"status": "confirmed", "order_id": "order-manual", "payment_id": "pay_837b9129a5c1", "trace_id": "c560f3b2aab647aa9c1029c9c3ba046b", "latency_ms": 81.7}
```

The same trace ID appears in both services' logs:

```
$ python follow_trace.py c560f3b2aab647aa9c1029c9c3ba046b
trace_id=c560f3b2aab647aa9c1029c9c3ba046b  events=7  services=checkout, payment
  +     0.0ms  checkout INFO    request_received         path=/checkout order_id=order-manual amount=49.99
  +     0.2ms  checkout INFO    payment_call_started     url=http://127.0.0.1:8002/pay timeout_s=2.0
  +    21.4ms  payment  INFO    request_received         path=/pay order_id=order-manual amount=49.99 trace_id_propagated=True
  +    80.6ms  payment  INFO    payment_approved         order_id=order-manual payment_id=pay_837b9129a5c1
  +    81.1ms  payment  INFO    request_completed        status=200 outcome=approved latency_ms=59.7
  +    81.3ms  checkout INFO    payment_call_succeeded   payment_status=200 payment_id=pay_837b9129a5c1 call_latency_ms=81.0
  +    81.7ms  checkout INFO    request_completed        status=200 outcome=success latency_ms=81.7
```

The baseline phase of `demo.py` sends 5 more successful requests, all under 65 ms:

```
  order-001  HTTP 200     41.6ms  trace_id=0178adad146841d690b94b07c0195be8  payment_id=pay_65428b82ffc7
  order-002  HTTP 200     64.7ms  trace_id=ad09dc6d3fa549509fd212b0665531bb  payment_id=pay_9395c3449337
  ...
  [metrics] checkout: requests=6 success=6 failure=0 error_rate=0.0% | latency avg=48.9ms p95=81.7ms max=81.7ms
```

## 2. Failure test: Payment delay (5 s) longer than the Checkout timeout (2 s)

The full output is in [evidence/02_demo_output.txt](evidence/02_demo_output.txt).

**Checkout detects the timeout and keeps running.** Every request fails at about 2,000 ms with `504 payment_timeout` instead of hanging for 5 s. `/health` answers in 1.4 ms, both while a checkout is stuck waiting on Payment and after all the failures, because each request is handled on its own thread.

```
  POST http://127.0.0.1:8002/admin/delay {"seconds": 5} -> HTTP 200 {'delay_seconds': 5.0, 'previous_delay_seconds': 0.0}
  (while a checkout is waiting on Payment) GET /health -> HTTP 200 {'status': 'ok', 'service': 'checkout'} in 1.4ms
  order-006  HTTP 504   2002.6ms  trace_id=5c6b882448e64feb8f81d683833abc53  error=payment_timeout
  order-007  HTTP 504   2013.3ms  trace_id=5d52fd48ab524df8945c12cffe58ae52  error=payment_timeout
  order-008  HTTP 504   2003.3ms  trace_id=eaf6bddb7c88462280294b983932968a  error=payment_timeout
  order-009  HTTP 504   2003.3ms  trace_id=8247f019669346c491d39b26a7c3b56e  error=payment_timeout
  order-010  HTTP 504   2002.7ms  trace_id=f524f888a27e49e8a0d53e6136ee8a70  error=payment_timeout
  after 5 timeouts: GET /health -> HTTP 200 {'status': 'ok', 'service': 'checkout'} in 1.4ms  => Checkout is still running
```

**The logs clearly show the failed request.** These are lines from each service's own console ([evidence/checkout_console.txt](evidence/checkout_console.txt), [evidence/payment_console.txt](evidence/payment_console.txt)):

```
# Checkout
01:05:22.883Z INFO    [checkout] trace_id=5c6b882448e64feb8f81d683833abc53 event=request_received path=/checkout order_id=order-006 amount=158.11
01:05:22.883Z INFO    [checkout] trace_id=5c6b882448e64feb8f81d683833abc53 event=payment_call_started url=http://127.0.0.1:8002/pay timeout_s=2.0
01:05:24.884Z ERROR   [checkout] trace_id=5c6b882448e64feb8f81d683833abc53 event=payment_call_timeout timeout_s=2.0 phase=response waited_ms=2000.5 order_id=order-006
01:05:24.885Z ERROR   [checkout] trace_id=5c6b882448e64feb8f81d683833abc53 event=request_completed status=504 outcome=payment_timeout latency_ms=2001.0

# Payment
01:05:22.880Z WARNING [payment] trace_id=- event=fault_injection_updated previous_delay_s=0.0 delay_s=5.0
01:05:22.884Z INFO    [payment] trace_id=5c6b882448e64feb8f81d683833abc53 event=request_received path=/pay order_id=order-006 amount=158.11 trace_id_propagated=True
01:05:22.885Z WARNING [payment] trace_id=5c6b882448e64feb8f81d683833abc53 event=injected_delay delay_s=5.0
01:05:27.936Z INFO    [payment] trace_id=5c6b882448e64feb8f81d683833abc53 event=payment_approved order_id=order-006 payment_id=pay_895019f1c6ec
01:05:27.936Z WARNING [payment] trace_id=5c6b882448e64feb8f81d683833abc53 event=client_disconnected note=caller closed the connection before the response was sent
01:05:27.937Z ERROR   [payment] trace_id=5c6b882448e64feb8f81d683833abc53 event=request_completed status=200 outcome=client_disconnected latency_ms=5052.1
```

The same `payment_call_timeout` event as stored in [evidence/checkout.log](evidence/checkout.log):
```json
{"ts": "2026-11-28T01:05:24.884537Z", "level": "ERROR", "service": "checkout", "trace_id": "5c6b882448e64feb8f81d683833abc53", "event": "payment_call_timeout", "timeout_s": 2.0, "phase": "response", "waited_ms": 2000.5, "order_id": "order-006"}
```

**The trace ID follows the request across both services.** `follow_trace.py` merges both log files into one timeline:

```
$ python follow_trace.py 5c6b882448e64feb8f81d683833abc53
trace_id=5c6b882448e64feb8f81d683833abc53  events=9  services=checkout, payment
  +     0.0ms  checkout INFO    request_received         path=/checkout order_id=order-006 amount=158.11
  +     0.1ms  checkout INFO    payment_call_started     url=http://127.0.0.1:8002/pay timeout_s=2.0
  +     1.2ms  payment  INFO    request_received         path=/pay order_id=order-006 amount=158.11 trace_id_propagated=True
  +     1.3ms  payment  WARNING injected_delay           delay_s=5.0
  +  2000.7ms  checkout ERROR   payment_call_timeout     timeout_s=2.0 phase=response waited_ms=2000.5 order_id=order-006
  +  2001.2ms  checkout ERROR   request_completed        status=504 outcome=payment_timeout latency_ms=2001.0
  +  5052.6ms  payment  INFO    payment_approved         order_id=order-006 payment_id=pay_895019f1c6ec
  +  5053.0ms  payment  WARNING client_disconnected      note=caller closed the connection before the response was sent
  +  5053.2ms  payment  ERROR   request_completed        status=200 outcome=client_disconnected latency_ms=5052.1
```

Reading the timeline:
- Payment **received** the request 1 ms after Checkout sent it, so the network and the connection were fine.
- Checkout gave up at exactly its 2 s timeout. `phase=response` means it was connected and waiting for an answer, not failing to connect.
- Payment finished **3 s after the caller had already left**. It approved the payment, but no one received the answer.

So the root cause is Payment latency. The trace also shows a real-world hazard: the card was charged even though the customer saw a failure. Production systems handle this with idempotency keys and retries that are safe to repeat.

**Metrics during the failure** (`GET /metrics` on Checkout). The lifetime totals include the 6 baseline successes, and the recent window holds those successes plus the 5 timeouts:

```json
{
  "service": "checkout",
  "requests_total": 11,
  "success_total": 6,
  "failure_total": 5,
  "error_rate": 0.455,
  "outcomes": { "success": 6, "payment_timeout": 5 },
  "latency_ms": { "avg": 936.4, "p50": 81.7, "p95": 2001.8, "max": 2001.8, "last": 2001.3 },
  "recent_window": { "size": 10, "requests": 10, "failures": 5, "error_rate": 0.5,
                     "avg_latency_ms": 1021.9, "p95_latency_ms": 2001.8 }
}
```
Payment's own metrics at the same moment: `latency p95=5054.7ms`, which shows that Payment is the slow service.

## 3. Recovery: delay removed

```
  POST http://127.0.0.1:8002/admin/delay {"seconds": 0} -> HTTP 200 {'delay_seconds': 0.0, 'previous_delay_seconds': 5.0}
  order-011  HTTP 200     38.0ms  trace_id=8efed88543cf42b0bc5d07413677c1ad  payment_id=pay_345f2a72ee08
  order-012  HTTP 200     47.8ms  trace_id=1c8f1e9a82ba42ee8bc4445089f0aaf7  payment_id=pay_0ccf2af6c6d6
  ...
  order-020  HTTP 200     29.2ms  trace_id=d47bd8aff06146c28e6135998edcce24  payment_id=pay_41d82fb34203

  [metrics] checkout: requests=21 success=16 failure=5 error_rate=23.8% | latency avg=513.6ms p95=2001.6ms max=2001.8ms | last 10: error_rate=0.0% avg=48.6ms p95=60.7ms
  [metrics] payment : requests=21 success=16 failure=5 error_rate=23.8% | latency avg=1233.3ms p95=5052.1ms max=5054.7ms | last 10: error_rate=0.0% avg=46.0ms p95=59.0ms
```

**Checkout metrics across the three phases** (from `GET /metrics`):

| Checkout metric | After baseline | During failure | After recovery |
|---|---|---|---|
| Error rate, last 10 requests | 0.0% | **50.0%** | **0.0%** |
| Error rate, lifetime | 0.0% | 45.5% | 23.8% (falling) |
| Avg latency, last 10 requests | 48.9 ms | **1,021.9 ms** | **48.6 ms** |
| p95 latency, last 10 requests | 81.7 ms | 2,001.8 ms | 60.7 ms |
| Payment p95 latency, last 10 | 59.7 ms | 5,054.7 ms | 59.0 ms |

**As measured by the demo client:**
```
  phase      requests failures error rate  avg latency  p95 latency
  baseline          5        0       0.0%       47.6ms       64.7ms
  failure           5        5     100.0%     2005.1ms     2013.3ms
  recovery         10        0       0.0%       51.0ms       64.2ms
```

Requests succeed again, the error rate drops back to 0% (the lifetime rate keeps falling with each success), and latency returns to the same ~50 ms as the baseline.



## Reflection

In this lab, Checkout's error rate over the last 10 requests jumped from 0% to 50%, and p95 latency rose from under 100 ms to almost exactly 2,000 ms, which matches the timeout and points straight at a slow dependency. Logs tell what each service saw: Checkout logged `payment_call_timeout phase=response`, so it had connected to Payment and was waiting on it, while Payment logged an `injected_delay` and requests taking about 5,050 ms. The shared trace ID ties those separate views into one story. Following a single ID across both log files showed that Payment got the request within 1 ms, took 5 s, and finished 3 s after Checkout had already given up, which places the root cause in Payment rather than in the network or in Checkout. Together they cover the whole diagnosis: metrics detect and size the problem, traces locate it, and logs explain it, and the same metrics then confirm the fix.
