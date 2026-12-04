"""Deterministic per-run limits with no sleeping, network, or provider keys."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import pytest

from app.agent.budgets import (
    MAX_TOOL_INPUT_BYTES,
    GuardrailViolation,
    RunBudget,
    RunLimits,
    tool_fingerprint,
)
from app.invariants import InvariantError


@dataclass
class FakeClock:
    value: float = 100.0

    def now(self) -> float:
        return self.value


def finish_request(budget: RunBudget, input_tokens: int = 1, output_tokens: int = 1) -> None:
    _ = budget.before_model_call()
    budget.record_usage(input_tokens, output_tokens)


def perform_operation(budget: RunBudget, operation: str) -> None:
    if operation == "model":
        _ = budget.before_model_call()
    elif operation == "tool":
        budget.before_tool_call("query_database", {"sql": "SELECT 1"})
    else:
        budget.checkpoint()


def test_remaining_deadline_and_token_headroom_follow_actual_usage() -> None:
    clock = FakeClock()
    budget = RunBudget(RunLimits(max_total_tokens=100), clock)
    first = budget.before_model_call()
    assert first.timeout_s == 45
    assert first.max_output_tokens == 100
    budget.record_usage(10, 20)
    clock.value += 7
    second = budget.before_model_call()
    assert second.timeout_s == 38
    assert second.max_output_tokens == 70
    assert budget.model_requests == 2
    assert budget.total_tokens == 30


def test_deadline_is_terminal_before_model_or_tool_execution() -> None:
    clock = FakeClock()
    budget = RunBudget(clock=clock)
    clock.value += 45
    with pytest.raises(GuardrailViolation, match="deadline") as first:
        _ = budget.before_model_call()
    assert first.value.code == "deadline"
    with pytest.raises(GuardrailViolation) as repeated:
        budget.before_tool_call("query_database", {"sql": "SELECT 1"})
    assert repeated.value is first.value
    assert budget.violation is first.value
    assert budget.model_requests == 0
    assert budget.tool_calls == 0


def test_late_reply_is_charged_but_cannot_continue_to_tools() -> None:
    clock = FakeClock()
    budget = RunBudget(clock=clock)
    _ = budget.before_model_call()
    clock.value += 46
    with pytest.raises(GuardrailViolation, match="deadline"):
        budget.record_usage(15, 5)
    assert budget.total_tokens == 20
    with pytest.raises(GuardrailViolation, match="deadline"):
        budget.before_tool_call("query_database", {"sql": "SELECT 1"})
    assert budget.tool_calls == 0


def test_model_attempt_limit_counts_requests_before_dispatch() -> None:
    budget = RunBudget(RunLimits(max_model_requests=2), FakeClock())
    finish_request(budget)
    finish_request(budget)
    with pytest.raises(GuardrailViolation, match="request budget"):
        _ = budget.before_model_call()
    assert budget.model_requests == 2


def test_provider_error_latches_failure_without_tool_continuation() -> None:
    budget = RunBudget(clock=FakeClock())
    _ = budget.before_model_call()
    with pytest.raises(GuardrailViolation, match="Provider failed") as first:
        budget.abort("model_error", "Provider failed.")
    for operation in ("model", "tool", "checkpoint"):
        with pytest.raises(GuardrailViolation) as later:
            perform_operation(budget, operation)
        assert later.value is first.value
    assert budget.model_requests == 1
    assert budget.tool_calls == 0


def test_pending_model_cannot_dispatch_another_request_or_tool() -> None:
    for operation in ("model", "tool"):
        budget = RunBudget(clock=FakeClock())
        _ = budget.before_model_call()
        with pytest.raises(GuardrailViolation) as found:
            perform_operation(budget, operation)
        assert found.value.code == "invalid_state"


def test_usage_cannot_be_recorded_twice_or_without_a_request() -> None:
    budget = RunBudget(clock=FakeClock())
    with pytest.raises(GuardrailViolation, match="awaiting"):
        budget.record_usage(1, 1)
    fresh = RunBudget(clock=FakeClock())
    finish_request(fresh)
    with pytest.raises(GuardrailViolation, match="awaiting"):
        fresh.record_usage(1, 1)


@pytest.mark.parametrize("bad", [-1, True, 1.5])
@pytest.mark.parametrize("field", ["input", "output"])
def test_invalid_provider_usage_fails_closed(bad: object, field: str) -> None:
    budget = RunBudget(clock=FakeClock())
    _ = budget.before_model_call()
    value = cast("int", bad)
    with pytest.raises(GuardrailViolation) as found:
        budget.record_usage(value if field == "input" else 1, value if field == "output" else 1)
    assert found.value.code == "invalid_usage"
    assert budget.total_tokens == 0
    with pytest.raises(GuardrailViolation):
        budget.before_tool_call("query_database", {"sql": "SELECT 1"})


def test_usage_overage_is_retained_and_prevents_tools() -> None:
    budget = RunBudget(RunLimits(max_total_tokens=10), FakeClock())
    _ = budget.before_model_call()
    with pytest.raises(GuardrailViolation, match="exceeded"):
        budget.record_usage(8, 4)
    assert budget.total_tokens == 12
    with pytest.raises(GuardrailViolation, match="token budget"):
        budget.before_tool_call("query_database", {"sql": "SELECT 1"})


def test_exact_token_limit_allows_current_reply_but_blocks_next_request() -> None:
    budget = RunBudget(RunLimits(max_total_tokens=10), FakeClock())
    finish_request(budget, 8, 2)
    budget.checkpoint()
    with pytest.raises(GuardrailViolation, match="token budget"):
        _ = budget.before_model_call()


def test_parallel_tool_calls_are_charged_individually() -> None:
    budget = RunBudget(RunLimits(max_tool_calls=2), FakeClock())
    budget.before_tool_call("query_database", {"sql": "SELECT 1"})
    budget.before_tool_call("query_database", {"sql": "SELECT 2"})
    with pytest.raises(GuardrailViolation, match="total tool-call"):
        budget.before_tool_call("query_database", {"sql": "SELECT 3"})
    assert budget.tool_calls == 2


def test_identical_calls_are_detected_despite_dictionary_key_order() -> None:
    budget = RunBudget(clock=FakeClock())
    first: dict[str, object] = {"sql": "SELECT 1", "options": {"a": 1, "b": 2}}
    reordered: dict[str, object] = {"options": {"b": 2, "a": 1}, "sql": "SELECT 1"}
    budget.before_tool_call("query_database", first)
    budget.before_tool_call("query_database", reordered)
    with pytest.raises(GuardrailViolation, match="identical"):
        budget.before_tool_call("query_database", first)
    assert budget.tool_calls == 2
    assert tool_fingerprint("a", first) != tool_fingerprint("b", first)


def test_human_descriptions_cannot_evade_repeated_call_limit() -> None:
    first: dict[str, object] = {"sql": "SELECT 'MixedCase'", "purpose": "First"}
    second: dict[str, object] = {"sql": "SELECT 'MixedCase'", "purpose": "Try again"}
    assert tool_fingerprint("query_database", first) == tool_fingerprint("query_database", second)
    assert tool_fingerprint("make_chart", {"sql": "SELECT 1", "title": "A"}) == tool_fingerprint(
        "make_chart", {"sql": "SELECT 1", "title": "B"}
    )
    assert tool_fingerprint("query_database", first) != tool_fingerprint(
        "query_database", {"sql": "SELECT 'mixedcase'"}
    )


@pytest.mark.parametrize(
    "tool_input", [{"sql": "x" * MAX_TOOL_INPUT_BYTES}, {"value": float("nan")}]
)
def test_invalid_or_oversized_tool_inputs_latch_without_echoing_data(
    tool_input: dict[str, object],
) -> None:
    budget = RunBudget(clock=FakeClock())
    with pytest.raises(GuardrailViolation) as found:
        budget.before_tool_call("query_database", tool_input)
    assert found.value.code == "invalid_tool_input"
    assert budget.tool_calls == 0
    with pytest.raises(GuardrailViolation):
        _ = budget.before_model_call()


def test_invalid_tool_name_and_non_json_input_are_rejected() -> None:
    with pytest.raises(GuardrailViolation, match="tool name"):
        _ = tool_fingerprint("", {})
    with pytest.raises(GuardrailViolation, match="valid JSON"):
        _ = tool_fingerprint("query_database", {"value": object()})


@pytest.mark.parametrize("value", [0, -1, True, 1_000_001])
def test_limits_reject_invalid_token_budgets(value: int) -> None:
    with pytest.raises(InvariantError):
        _ = RunLimits(max_total_tokens=value)


@pytest.mark.parametrize("deadline", [0.0, -1.0, True, float("nan"), float("inf")])
def test_limits_reject_invalid_deadlines(deadline: float) -> None:
    with pytest.raises(InvariantError):
        _ = RunLimits(deadline_s=deadline)
