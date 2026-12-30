"""Behavioral tests for trace privacy, usage accounting, and hard budgets."""

from __future__ import annotations

import asyncio
import json

import pytest

from harness.agents.base import AgentRunner
from harness.observability import BudgetExceeded, NoOpTraceRecorder
from tests.factories import build_http_error, build_llm_response
from tests.factories.agent_factory import build_agent_spec, build_prompts_dir
from tests.factories.llm_factory import build_llm_client
from tests.factories.observability_factory import build_budget, build_trace


def test_llm_retry_usage_and_jsonl_trace_are_structured_and_private(tmp_path) -> None:
    trace_path = tmp_path / "trace.jsonl"
    trace = build_trace(path=trace_path)
    budget = build_budget(max_llm_calls=2, max_tokens=20)
    client, transport = build_llm_client(
        build_http_error(503, "temporary provider failure"),
        build_llm_response('{"ok": true}', prompt_tokens=7, completion_tokens=3),
        trace=trace,
        budget=budget,
    )

    result = asyncio.run(client.chat_json("private-system", "private-user"))

    events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    assert result == {"ok": True}
    assert [event["event"] for event in events] == [
        "span_start",
        "span_start",
        "span_end",
        "span_start",
        "span_end",
        "span_end",
    ]
    assert events[4]["status"] == "finished"
    assert events[4]["attempt"] == 2
    assert events[4]["call_metrics"] == {
        "provider": None,
        "model": None,
        "prompt_tokens": 7,
        "completion_tokens": 3,
        "total_tokens": 10,
        "estimated_cost": None,
    }
    assert budget.llm_calls == 2
    assert budget.tokens == 10
    assert client.stats.retries == 1
    assert events[2]["status"] == "failed"
    assert events[-1]["span"] == "llm_request"
    assert events[-1]["status"] == "finished"
    assert events[-1]["retry_count"] == 1
    assert "private-system" not in trace_path.read_text(encoding="utf-8")
    assert "private-user" not in trace_path.read_text(encoding="utf-8")
    assert "sk-super-secret-value" not in trace_path.read_text(encoding="utf-8")
    assert len(transport.calls) == 2


def test_each_budget_rejects_work_at_its_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = build_budget(max_llm_calls=1)
    calls.reserve_llm_call()
    with pytest.raises(BudgetExceeded, match="max_llm_calls"):
        calls.reserve_llm_call()

    tokens = build_budget(max_tokens=5)
    tokens.record_tokens(4)
    with pytest.raises(BudgetExceeded, match="max_tokens"):
        tokens.record_tokens(2)

    tools = build_budget(max_tool_calls=1)
    tools.reserve_tool_call()
    with pytest.raises(BudgetExceeded, match="max_tool_calls"):
        tools.reserve_tool_call()

    now = [0.0]
    monkeypatch.setattr("harness.observability.time.monotonic", lambda: now[0])
    elapsed = build_budget(max_seconds=2)
    elapsed.reserve_llm_call()
    now[0] = 2.0
    with pytest.raises(BudgetExceeded, match="max_seconds"):
        elapsed.reserve_tool_call()


def test_budget_exhaustion_maps_agent_to_skipped_without_an_extra_request(tmp_path) -> None:
    trace = build_trace()
    budget = build_budget(max_llm_calls=0)
    client, transport = build_llm_client(build_llm_response(), trace=trace, budget=budget)
    runner = AgentRunner(
        client,
        prompts_dir=build_prompts_dir(tmp_path),
        trace=trace,
    )

    result = asyncio.run(runner.run(build_agent_spec(), diff="private diff"))

    assert result.status.value == "skipped"
    assert transport.calls == []
    assert [event["event"] for event in trace.events] == [
        "span_start",
        "span_start",
        "span_end",
        "span_end",
    ]
    assert [event.get("span") for event in trace.events] == [
        "agent",
        "llm_request",
        "llm_request",
        "agent",
    ]
    assert trace.events[-1]["status"] == "skipped"
    assert all("private diff" not in json.dumps(event) for event in trace.events)


def test_tool_trace_reserves_budget_without_recording_arguments() -> None:
    trace = build_trace()
    budget = build_budget(max_tool_calls=1)
    trace.record_tool_call(budget, "read_file", duration_ms=8, status="finished")

    assert trace.events[0]["tool"] == "read_file"
    assert "arguments" not in trace.events[0]
    with pytest.raises(BudgetExceeded, match="max_tool_calls"):
        trace.record_tool_call(budget, "read_file", duration_ms=2, status="finished")


def test_no_op_recorder_accepts_events_without_recording_them() -> None:
    trace = NoOpTraceRecorder()

    trace.emit("agent_start", agent="security")
    with trace.span("review") as span:
        span.set_status("finished")

    assert trace.events == []
