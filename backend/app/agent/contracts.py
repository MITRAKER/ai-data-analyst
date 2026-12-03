"""Provider-independent model interface and errors shared by model adapters."""

from __future__ import annotations

import math
from typing import Protocol, runtime_checkable

from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaToolParam

from app.invariants import require


class AgentConfigError(RuntimeError):
    """The agent cannot run because a provider setting is missing or invalid."""


class LLMError(RuntimeError):
    """A model request failed; the message is safe to show to the user."""


def validate_request_bounds(timeout_s: float, max_output_tokens: int) -> None:
    """Reject invalid internal allowances before any provider request is sent."""
    require(
        math.isfinite(timeout_s) and timeout_s > 0, "request timeout must be finite and positive"
    )
    require(type(max_output_tokens) is int and max_output_tokens > 0, "output cap must be positive")


class LLMClient(Protocol):
    """A provider that returns replies in the agent's existing message format."""

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        """Send one model request, raising LLMError if it fails."""
        ...


@runtime_checkable
class BoundedLLMClient(LLMClient, Protocol):
    """A provider that can apply native per-request time and output-token limits.

    Native timeouts bound blocking operations, not arbitrary thread execution.
    The caller still checks its monotonic run deadline after each reply.
    """

    def create_message_bounded(
        self,
        system: str,
        messages: list[BetaMessageParam],
        tools: list[BetaToolParam],
        *,
        timeout_s: float,
        max_output_tokens: int,
    ) -> BetaMessage:
        """Send one bounded request without hidden retries or provider fallback."""
        ...
