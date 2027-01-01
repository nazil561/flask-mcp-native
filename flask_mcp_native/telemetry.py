"""Small, dependency-free SIEM JSONL telemetry helpers.

Telemetry events intentionally use an allow-list: request bodies, headers,
credentials, and response bodies are never copied into SIEM records.
"""
from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Mapping


class JSONLTelemetry:
    """Write one JSON object per line, falling back to stderr if a sink fails."""

    def __init__(self, sink: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self.sink = sink
        self._lock = threading.Lock()

    def emit(self, event: Mapping[str, Any]) -> None:
        safe = dict(event)
        safe.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
        with self._lock:
            if self.sink is not None:
                try:
                    self.sink(safe)
                    return
                except Exception:
                    # A telemetry backend must never break application calls.
                    pass
            try:
                sys.stderr.write(json.dumps(safe, sort_keys=True, ensure_ascii=False, default=str) + "\n")
                sys.stderr.flush()
            except Exception:
                # Last-resort observability must remain fail-safe.
                pass


def siem_event(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Return a secret-safe SIEM event containing metadata only."""
    allowed = (
        "event", "trace_id", "payload_sha256", "tool", "method", "endpoint",
        "path", "status_code", "duration_ms", "tokens", "source", "auth_method",
        "error", "hook_decisions", "branch_id", "commit_id", "policies_applied",
        "replay_flags",
    )
    result = {key: entry[key] for key in allowed if key in entry}
    result.setdefault("event", "mcp.tool.call")
    return result
