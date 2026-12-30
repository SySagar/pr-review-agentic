"""Factories for observability tests."""

from __future__ import annotations

from harness.observability import BudgetGuard, BudgetLimits, TraceRecorder


def build_budget(**overrides: int | float) -> BudgetGuard:
    limits: dict[str, int | float] = {
        "max_llm_calls": 3,
        "max_tokens": 100,
        "max_seconds": 30,
        "max_tool_calls": 2,
    }
    limits.update(overrides)
    return BudgetGuard(BudgetLimits(**limits))


def build_trace(**kwargs: object) -> TraceRecorder:
    return TraceRecorder(**kwargs)
