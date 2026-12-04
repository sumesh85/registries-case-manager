"""Case-scoped tool calls: checked, capped, and logged before any result is returned.

Plain Python with no MCP or other framework import. A domain's MCP server calls `CaseGuard` around every tool
and turns `Refused` into its framework's tool error.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from core.audit import tracer
from core.cases import CaseStore
from core.detectors import SourceUnavailable

DEFAULT_CALL_CAP = 30  # calls per case per run; starting value, set from replay runs


class Refused(Exception):
    """A tool call that returns no data. The message is safe to show the caller: it never holds argument values."""


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


@dataclass
class CaseGuard:
    """`caller` and `run_id` come from the launch configuration, never from a tool argument."""

    store: CaseStore
    domain: str
    caller: str
    run_id: str
    cap: int = DEFAULT_CALL_CAP
    _calls: Counter = field(default_factory=Counter)

    def call(self, tool: str, case_id: int | None, purpose: str | None, args: dict[str, Any],
             fn: Callable[[dict[str, Any] | None], Any]) -> Any:
        """Run `fn(case)` for a known case of this domain (`fn(None)` when `case_id` is None), then log the call.

        `fn` raises `Refused` for a check of its own (e.g. an entity that isn't on the case). If the log can't be
        written the exception propagates and no data is returned.
        """
        with tracer.start_as_current_span("tool_call", attributes={"tool.name": tool}) as span:
            try:
                result = self._call(tool, case_id, purpose, args, fn)
            except Refused:
                span.set_attribute("tool.outcome", "refused")
                raise
            span.set_attribute("tool.outcome", "ok")
            return result

    def _call(self, tool, case_id, purpose, args, fn):
        entry = self._entry(tool, case_id, purpose, args)
        case = None
        if case_id is not None:
            case = self.store.case_by_id(case_id)
            if case is None or case["domain"] != self.domain:
                self._stop(entry, "refused", "unknown case")
            if self._calls[case_id] >= self.cap:
                self._stop(entry, "refused", "call cap reached for this case")
            self._calls[case_id] += 1
        try:
            result = fn(case)
        except Refused as exc:
            self._stop(entry, "refused", str(exc))
        except SourceUnavailable as exc:
            self._stop(entry, "error", f"source unavailable: {exc.source}")
        except Exception:
            self._stop(entry, "error", "tool failed")
        payload = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        entry["result_hash"] = _hash(payload)
        self.store.log_tool_call(entry)
        return result

    def refuse_arguments(self, tool: str, raw_args: Any, reason: str) -> None:
        """Log a call rejected before it reached its tool (bad arguments, unknown tool). Field names only."""
        self.store.log_tool_call({**self._entry(tool, None, None, raw_args), "outcome": "refused", "reason": reason})

    def _entry(self, tool: str, case_id: int | None, purpose: str | None, args: Any) -> dict[str, Any]:
        return {"at": datetime.now(UTC).isoformat(), "run_id": self.run_id, "caller": self.caller, "tool": tool,
                "case_id": case_id, "purpose": purpose, "args_hash": _hash(args), "outcome": "ok", "reason": None,
                "result_hash": None}

    def _stop(self, entry: dict[str, Any], outcome: str, reason: str) -> None:
        entry.update(outcome=outcome, reason=reason)
        self.store.log_tool_call(entry)
        raise Refused(reason)
