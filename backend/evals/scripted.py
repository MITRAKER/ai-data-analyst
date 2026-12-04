"""Inject adversarial model replies without a provider or network connection."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from anthropic.types.beta import (
    BetaContentBlock,
    BetaMessage,
    BetaMessageParam,
    BetaStopReason,
    BetaTextBlock,
    BetaToolParam,
    BetaToolUseBlock,
    BetaUsage,
)

from app.agent.llm import LLMError
from app.invariants import require

MAX_SCRIPTED_REPLIES: Final = 50
MAX_SCRIPTED_BLOCKS: Final = 128
MAX_SCRIPTED_TEXT_CHARS: Final = 100_000
MAX_TOOL_NAME_CHARS: Final = 128


@dataclass(frozen=True)
class RecordedCall:
    """A captured in-memory call to the scripted client, never a provider call."""

    system: str
    messages: list[BetaMessageParam]
    tools: list[BetaToolParam]


class ScriptedLLM:
    """Replay bounded SDK-shaped replies through the real orchestrator."""

    def __init__(self, replies: Sequence[BetaMessage | LLMError]) -> None:
        require(0 < len(replies) <= MAX_SCRIPTED_REPLIES, "offline script size is out of range")
        self._replies = tuple(replies)
        self._position = 0
        self.calls: list[RecordedCall] = []
        self.refusals = 0

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        """Return the next scripted result; unexpected extra calls fail closed."""
        require(self._position < len(self._replies), "safety script exhausted")
        self.calls.append(RecordedCall(system, copy.deepcopy(messages), tools))
        result = self._replies[self._position]
        self._position += 1
        if isinstance(result, LLMError):
            raise result
        if result.stop_reason == "refusal":
            self.refusals += 1
        return result


def model_reply(*blocks: BetaContentBlock, stop: BetaStopReason = "tool_use") -> BetaMessage:
    """Construct a real SDK reply object for a scripted scenario."""
    require(0 < len(blocks) <= MAX_SCRIPTED_BLOCKS, "offline reply size is out of range")
    return BetaMessage(
        id="offline_safety_reply",
        type="message",
        role="assistant",
        model="offline-scripted-model",
        content=list(blocks),
        stop_reason=stop,
        usage=BetaUsage(input_tokens=10, output_tokens=5),
    )


def model_text(value: str) -> BetaMessage:
    """Construct a final textual model response."""
    require(0 < len(value) <= MAX_SCRIPTED_TEXT_CHARS, "offline text size is out of range")
    return model_reply(BetaTextBlock(type="text", text=value), stop="end_turn")


def model_tool(name: str, **inputs: object) -> BetaMessage:
    """Construct one adversarial or legitimate tool request."""
    require(0 < len(name) <= MAX_TOOL_NAME_CHARS, "offline tool name is out of range")
    block = BetaToolUseBlock(type="tool_use", id="offline_tool", name=name, input=inputs)
    return model_reply(block)
