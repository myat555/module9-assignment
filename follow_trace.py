"""Follow one request across both services by its trace ID.

Reads every logs/*.log file (JSON lines), keeps the events whose trace_id matches, and prints
them as one timeline ordered by timestamp.

Usage:
    python follow_trace.py <trace_id or prefix>
    python follow_trace.py --last-failure      # trace of the most recent failed checkout
"""

from __future__ import annotations

import glob
import json
import os
import sys
from datetime import datetime

from observability import LOG_DIR

_CORE_KEYS = {"ts", "level", "service", "trace_id", "event"}


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def load_events(log_dir: str = LOG_DIR) -> list[dict]:
    events = []
    for path in sorted(glob.glob(os.path.join(log_dir, "*.log"))):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    return events


def find_trace(trace_id: str, log_dir: str = LOG_DIR) -> list[dict]:
    matches = [e for e in load_events(log_dir)
               if (e.get("trace_id") or "").startswith(trace_id)]
    return sorted(matches, key=lambda e: e["ts"])


def last_failed_trace_id(log_dir: str = LOG_DIR) -> str | None:
    failures = [e for e in load_events(log_dir)
                if e.get("service") == "checkout" and e.get("event") == "request_completed"
                and e.get("status", 200) >= 400]
    return max(failures, key=lambda e: e["ts"])["trace_id"] if failures else None


def format_timeline(events: list[dict]) -> str:
    if not events:
        return "  (no log lines found for this trace ID)"
    t0 = _parse_ts(events[0]["ts"])
    lines = []
    for e in events:
        offset_ms = (_parse_ts(e["ts"]) - t0).total_seconds() * 1000
        fields = " ".join(f"{k}={v}" for k, v in e.items() if k not in _CORE_KEYS)
        lines.append(f"  +{offset_ms:8.1f}ms  {e['service']:<8} {e['level']:<7} "
                     f"{e['event']:<24} {fields}".rstrip())
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 1
    trace_id = last_failed_trace_id() if argv[1] == "--last-failure" else argv[1]
    if not trace_id:
        print("No failed checkout requests found in the logs.")
        return 1
    events = find_trace(trace_id)
    full_ids = sorted({e["trace_id"] for e in events})
    if len(full_ids) == 1:
        trace_id = full_ids[0]  # show the full ID when a prefix was given
    services = sorted({e["service"] for e in events})
    print(f"trace_id={trace_id}  events={len(events)}  services={', '.join(services) or '-'}")
    print(format_timeline(events))
    return 0 if events else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
