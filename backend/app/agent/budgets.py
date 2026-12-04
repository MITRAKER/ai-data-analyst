"""Per-run budgets shared by the orchestrator and bounded provider requests.

Native request timeouts must receive the returned allowance. These checkpoints
cannot forcibly interrupt a synchronous call; a process deadline is needed when
hard wall-clock preemption is required. Actual usage is charged after a reply,
so unknown input-token usage can exceed the cap on the final in-flight request.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, NoReturn, Protocol

from app.agent.contracts import LLMError
from app.invariants import require

MAX_DEADLINE_S: Final = 300.0
MAX_MODEL_REQUESTS: Final = 50
MAX_TOTAL_TOKENS: Final = 1_000_000
MAX_TOOL_CALLS: Final = 128
MAX_TOOL_NAME_CHARS: Final = 128
MAX_TOOL_INPUT_BYTES: Final = 100_000

type GuardrailCode = Literal[
    "deadline",
    "model_requests",
    "tokens",
    "tool_calls",
    "repeated_tool",
    "invalid_usage",
    "invalid_tool_input",
    "invalid_state",
    "model_error",
]


class GuardrailViolation(LLMError):  # noqa: N818 -- public guardrail contract uses this domain name
    """A terminal budget failure whose message is safe to display."""

    def __init__(self, code: GuardrailCode, message: str) -> None:
        super().__init__(message)
        self.code: GuardrailCode = code


class Clock(Protocol):
    """A monotonic clock, replaceable without sleeping in tests."""

    def now(self) -> float:
        """Return monotonic elapsed seconds."""
        ...


class SystemClock:
    """The production monotonic clock."""

    def now(self) -> float:
        """Return the process-independent monotonic clock value."""
        return time.monotonic()


@dataclass(frozen=True, slots=True)
class RunLimits:
    """Immutable limits for one question, not shared mutable client state."""

    deadline_s: float = 45.0
    max_model_requests: int = 6
    max_total_tokens: int = 40_000
    max_tool_calls: int = 12
    max_repeated_tool_calls: int = 2

    def __post_init__(self) -> None:
        require(not isinstance(self.deadline_s, bool), "deadline must be a duration, not a boolean")
        require(math.isfinite(self.deadline_s), "deadline must be finite")
        require(0 < self.deadline_s <= MAX_DEADLINE_S, "deadline is out of range")
        bounds = (
            (self.max_model_requests, MAX_MODEL_REQUESTS),
            (self.max_total_tokens, MAX_TOTAL_TOKENS),
            (self.max_tool_calls, MAX_TOOL_CALLS),
            (self.max_repeated_tool_calls, MAX_TOOL_CALLS),
        )
        for value, maximum in bounds:
            require(type(value) is int and 0 < value <= maximum, "budget is out of range")


@dataclass(frozen=True, slots=True)
class ModelAllowance:
    """Remaining request timeout and token headroom for a native provider call."""

    timeout_s: float
    max_output_tokens: int


def tool_fingerprint(name: str, tool_input: Mapping[str, object]) -> str:
    """Fingerprint bounded JSON without retaining or displaying its contents."""
    if not name or len(name) > MAX_TOOL_NAME_CHARS:
        raise GuardrailViolation("invalid_tool_input", "Invalid tool name for run budgeting.")
    try:
        meaningful = {
            key: value
            for key, value in tool_input.items()
            if key != "purpose" and not (name == "make_chart" and key == "title")
        }
        serialized = json.dumps(meaningful, sort_keys=True, allow_nan=False)
        encoded = serialized.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise GuardrailViolation("invalid_tool_input", "Tool input must be valid JSON.") from exc
    if len(encoded) > MAX_TOOL_INPUT_BYTES:
        raise GuardrailViolation("invalid_tool_input", "Tool input exceeded the budget size limit.")
    return hashlib.sha256(name.encode("utf-8") + b":" + encoded).hexdigest()


class RunBudget:
    """Charge requests and tool executions, latching the first terminal failure."""

    def __init__(self, limits: RunLimits = RunLimits(), clock: Clock | None = None) -> None:
        self.limits = limits
        self._clock = clock if clock is not None else SystemClock()
        self._started_at = self._clock.now()
        require(math.isfinite(self._started_at), "clock must return a finite value")
        self._model_requests = 0
        self._total_tokens = 0
        self._tool_calls = 0
        self._repeats: dict[str, int] = {}
        self._pending_model = False
        self._violation: GuardrailViolation | None = None

    @property
    def model_requests(self) -> int:
        """Count attempted model requests, including failed attempts."""
        return self._model_requests

    @property
    def total_tokens(self) -> int:
        """Return all reported input plus output tokens, including overage."""
        return self._total_tokens

    @property
    def tool_calls(self) -> int:
        """Count tool calls admitted for execution, not rejected attempts."""
        return self._tool_calls

    @property
    def violation(self) -> GuardrailViolation | None:
        """Return the first terminal violation without clearing or raising it."""
        return self._violation

    def abort(self, code: GuardrailCode, message: str) -> NoReturn:
        """Latch a failure; subsequent checkpoints preserve the original cause."""
        if self._violation is None:
            self._violation = GuardrailViolation(code, message)
        raise self._violation

    def remaining_seconds(self) -> float:
        """Return remaining time or raise the first terminal failure."""
        if self._violation is not None:
            raise self._violation
        current = self._clock.now()
        require(math.isfinite(current), "clock must return a finite value")
        require(current >= self._started_at, "monotonic clock moved backwards")
        remaining = self.limits.deadline_s - (current - self._started_at)
        if remaining <= 0:
            self.abort("deadline", "Stopped because the run deadline was reached.")
        return remaining

    def checkpoint(self) -> None:
        """Check the deadline and any already latched budget/provider failure."""
        _ = self.remaining_seconds()

    def before_model_call(self) -> ModelAllowance:
        """Admit one attempted request and return its remaining allowance."""
        remaining = self.remaining_seconds()
        if self._pending_model:
            self.abort("invalid_state", "Previous model request has no usage or failure result.")
        if self._model_requests >= self.limits.max_model_requests:
            self.abort("model_requests", "Stopped because the model request budget was reached.")
        token_headroom = self.limits.max_total_tokens - self._total_tokens
        if token_headroom <= 0:
            self.abort("tokens", "Stopped because the token budget was reached.")
        self._model_requests += 1
        self._pending_model = True
        return ModelAllowance(timeout_s=remaining, max_output_tokens=token_headroom)

    def record_usage(self, input_tokens: int, output_tokens: int) -> None:
        """Charge actual usage before permitting tools or another model request."""
        if self._violation is not None:
            raise self._violation
        if not self._pending_model:
            self.abort("invalid_state", "No model request is awaiting token accounting.")
        counts = (input_tokens, output_tokens)
        if any(type(count) is not int or count < 0 for count in counts):
            self.abort("invalid_usage", "Provider token usage must be nonnegative integers.")
        self._total_tokens += input_tokens + output_tokens
        self._pending_model = False
        if self._total_tokens > self.limits.max_total_tokens:
            self.abort("tokens", "Stopped because the provider exceeded the token budget.")
        self.checkpoint()

    def before_tool_call(self, name: str, tool_input: Mapping[str, object]) -> None:
        """Admit each call individually, including parallel calls in one reply."""
        self.checkpoint()
        if self._pending_model:
            self.abort("invalid_state", "Model usage must be recorded before tools run.")
        if self._tool_calls >= self.limits.max_tool_calls:
            self.abort("tool_calls", "Stopped because the total tool-call budget was reached.")
        try:
            fingerprint = tool_fingerprint(name, tool_input)
        except GuardrailViolation as exc:
            self.abort(exc.code, str(exc))
        count = self._repeats.get(fingerprint, 0)
        if count >= self.limits.max_repeated_tool_calls:
            self.abort(
                "repeated_tool", "Stopped because an identical tool call repeated too often."
            )
        self._repeats[fingerprint] = count + 1
        self._tool_calls += 1
