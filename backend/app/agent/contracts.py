"""Provider-independent model interface and errors shared by model adapters."""

from __future__ import annotations

from typing import Protocol

from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaToolParam


class AgentConfigError(RuntimeError):
    """The agent cannot run because a provider setting is missing or invalid."""


class LLMError(RuntimeError):
    """A model request failed; the message is safe to show to the user."""


class LLMClient(Protocol):
    """A provider that returns replies in the agent's existing message format."""

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        """Send one model request, raising LLMError if it fails."""
        ...
