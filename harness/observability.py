"""Safe structured tracing and per-run resource budgets."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.errors import LLMError


class BudgetExceeded(LLMError):
    """Raised when an operation would exceed a configured run budget."""

    def __init__(self, budget: str) -> None:
        self.budget = budget
        super().__init__(f"run budget exhausted: {budget}")


@dataclass(frozen=True)
class BudgetLimits:
    """Hard limits for LLM calls, tokens, elapsed seconds, and tool calls."""

    max_llm_calls: int
    max_tokens: int
    max_seconds: float
    max_tool_calls: int


class BudgetGuard:
    """Track consumption and reject work that would cross configured limits."""

    def __init__(self, limits: BudgetLimits) -> None:
        self.limits = limits
        self._started = time.monotonic()
        self.llm_calls = 0
        self.tokens = 0
        self.tool_calls = 0

    def _check_time(self) -> None:
        if time.monotonic() - self._started >= self.limits.max_seconds:
            raise BudgetExceeded("max_seconds")

    def remaining_seconds(self) -> float:
        """Return time remaining in the run, failing once the wall budget expires."""

        self._check_time()
        return max(0.0, self.limits.max_seconds - (time.monotonic() - self._started))

    def ensure_time_remaining(self) -> None:
        """Raise when the run's wall-clock budget has expired."""

        self._check_time()

    def reserve_llm_call(self) -> None:
        """Reserve one actual provider attempt, including retry attempts."""

        self._check_time()
        if self.llm_calls >= self.limits.max_llm_calls:
            raise BudgetExceeded("max_llm_calls")
        self.llm_calls += 1

    def record_tokens(self, count: int) -> None:
        """Record observed usage, rejecting accounting beyond the token cap."""

        if count < 0:
            raise ValueError("token count must be non-negative")
        if self.tokens + count > self.limits.max_tokens:
            raise BudgetExceeded("max_tokens")
        self.tokens += count
        self._check_time()

    def reserve_tool_call(self) -> None:
        """Reserve one tool invocation."""

        self._check_time()
        if self.tool_calls >= self.limits.max_tool_calls:
            raise BudgetExceeded("max_tool_calls")
        self.tool_calls += 1


class NoOpBudgetGuard:
    """Budget interface for standalone use where no run limits are configured."""

    def reserve_llm_call(self) -> None:
        """Accept an LLM attempt without enforcing a call limit."""

    def record_tokens(self, count: int) -> None:
        """Accept reported token usage without enforcing a token limit."""

    def reserve_tool_call(self) -> None:
        """Accept a tool invocation without enforcing a tool limit."""

    def remaining_seconds(self) -> float | None:
        """Return no timeout for an unbudgeted run."""

        return None

    def ensure_time_remaining(self) -> None:
        """Do nothing when no wall-clock limit is configured."""


class TraceSpan:
    """Context manager that records one operation's duration and outcome."""

    def __init__(self, recorder: TraceRecorder, name: str, attributes: dict[str, Any]) -> None:
        self._recorder = recorder
        self._name = name
        self._attributes = attributes
        self._span_attributes: dict[str, Any] = {}
        self._status = "running"
        self._started: float | None = None

    def __enter__(self) -> TraceSpan:
        self._started = time.perf_counter()
        fields = dict(self._attributes)
        fields["span"] = self._name
        self._recorder.emit("span_start", **fields)
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        if exc_type is not None and self._status == "running":
            self._status = "skipped" if isinstance(exc, BudgetExceeded) else "failed"
        elif self._status == "running":
            self._status = "finished"
        fields = dict(self._attributes)
        fields.update(self._span_attributes)
        if exc_type is not None:
            fields["error_type"] = exc_type.__name__
        assert self._started is not None
        elapsed = time.perf_counter() - self._started
        fields.update(
            span=self._name,
            status=self._status,
            duration_ms=max(0, round(elapsed * 1000)),
        )
        self._recorder.emit("span_end", **fields)

    def set_status(self, status: str) -> None:
        """Set an explicit status such as ``retry`` or ``skipped``."""

        self._status = status

    def set_attribute(self, name: str, value: Any) -> None:
        """Attach safe metadata to the span's end event."""

        self._span_attributes[name] = value


class TraceRecorder:
    """Emit JSON-compatible events without recording prompt or PR content."""

    def __init__(
        self,
        *,
        path: str | Path | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self.events: list[dict[str, Any]] = []

    def emit(self, event: str, **fields: Any) -> None:
        """Record one event with a timestamp and safe, caller-provided metadata."""

        payload = {"event": event, "timestamp": time.time(), **fields}
        self.events.append(payload)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(payload, sort_keys=True) + "\n")

    def record_tool_call(
        self,
        budget: BudgetGuard | NoOpBudgetGuard,
        tool: str,
        *,
        duration_ms: int,
        status: str,
    ) -> None:
        """Reserve and record a tool invocation without recording its arguments."""

        budget.reserve_tool_call()
        self.emit("tool_call", tool=tool, duration_ms=duration_ms, status=status)

    def span(self, name: str, **attributes: Any) -> TraceSpan:
        """Create a context-managed span for an operation."""

        return TraceSpan(self, name, attributes)


class NoOpTraceRecorder(TraceRecorder):
    """Recorder with the same API as ``TraceRecorder`` that discards events."""

    def emit(self, event: str, **fields: Any) -> None:
        """Accept trace events without retaining or writing them."""

        del event, fields
