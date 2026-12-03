"""Native Gemini REST adapter, retaining signed model parts across tool turns.

The orchestrator still consumes Anthropic-shaped messages. Each translated
assistant block carries its original Gemini part as provider metadata, so the
next request replays thought signatures and function-call IDs unchanged. No
conversation state lives on the shared client object.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
from dataclasses import dataclass
from http import HTTPStatus
from typing import Final, Protocol, runtime_checkable
from uuid import uuid4

from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaToolParam
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent.contracts import AgentConfigError, LLMError, validate_request_bounds
from app.invariants import require

DEFAULT_GEMINI_MODEL: Final = "gemini-3.5-flash-lite"
GEMINI_HOST: Final = "generativelanguage.googleapis.com"
MAX_RESPONSE_BYTES: Final = 2_000_000
MAX_MESSAGES: Final = 128
MAX_PARTS: Final = 128
MAX_MODEL_CHARS: Final = 128
REQUEST_TIMEOUT_S: Final = 60.0
MAX_OUTPUT_TOKENS: Final = 16_000
MODEL_NAME: Final = re.compile(r"[A-Za-z0-9_.-]+")


@dataclass(frozen=True, slots=True)
class GeminiSettings:
    """The selected Gemini model and bounded output size."""

    model: str = DEFAULT_GEMINI_MODEL
    max_tokens: int = MAX_OUTPUT_TOKENS

    def __post_init__(self) -> None:
        if len(self.model) > MAX_MODEL_CHARS or MODEL_NAME.fullmatch(self.model) is None:
            raise AgentConfigError("GEMINI_MODEL must be a model name, not a URL or path.")
        require(self.max_tokens > 0, "max_tokens must be positive")


class GeminiTransport(Protocol):
    """A bounded JSON request transport, replaceable by a fake in tests."""

    def generate(self, payload: dict[str, object]) -> bytes:
        """Send the request and return JSON bytes, or raise LLMError."""
        ...


@runtime_checkable
class BoundedGeminiTransport(Protocol):
    """A transport that applies a native per-request blocking-operation timeout."""

    def generate_bounded(self, payload: dict[str, object], *, timeout_s: float) -> bytes:
        """Send one request with its remaining native timeout."""
        ...


def status_error(status: int) -> LLMError:
    """Map provider failures without exposing response bodies or credentials."""
    if status in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        return LLMError("Gemini rejected the key or project access. Check GEMINI_API_KEY.")
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return LLMError("Gemini quota or rate limit reached. Try again later.")
    if status == HTTPStatus.NOT_FOUND:
        return LLMError("Gemini model unavailable. Check GEMINI_MODEL and project access.")
    return LLMError(f"Gemini API error ({status}).")


class GeminiHTTPTransport:
    """Call only Google's fixed HTTPS endpoint; never put the key in the URL."""

    def __init__(self, api_key: str, model: str) -> None:
        require(bool(api_key.strip()), "Gemini transport needs a key")
        self._api_key = api_key
        self._model = model

    def generate(self, payload: dict[str, object]) -> bytes:
        """Read a size-limited response and translate transport failures."""
        return self.generate_bounded(payload, timeout_s=REQUEST_TIMEOUT_S)

    def generate_bounded(self, payload: dict[str, object], *, timeout_s: float) -> bytes:
        """Apply a socket timeout without claiming hard wall-clock preemption."""
        require(math.isfinite(timeout_s) and timeout_s > 0, "request timeout must be positive")
        connection = http.client.HTTPSConnection(
            GEMINI_HOST, timeout=min(timeout_s, REQUEST_TIMEOUT_S)
        )
        try:
            connection.request(
                "POST",
                f"/v1beta/models/{self._model}:generateContent",
                body=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": self._api_key},
            )
            response = connection.getresponse()
            if response.status != HTTPStatus.OK:
                raise status_error(response.status)
            data = response.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise LLMError("Gemini response exceeded the size limit.")
        except (OSError, http.client.HTTPException) as exc:
            raise LLMError("Could not reach the Gemini API.") from exc
        finally:
            connection.close()
        return data


class FunctionCall(BaseModel):
    """A native function call; additional native fields survive replay."""

    model_config = ConfigDict(extra="allow")
    name: str = Field(min_length=1)
    args: dict[str, object] = Field(default_factory=dict)
    id: str | None = None


class Part(BaseModel):
    """A native model part, including its opaque thought signature."""

    model_config = ConfigDict(extra="allow")
    text: str | None = None
    thought: bool = False
    thought_signature: str | None = Field(default=None, alias="thoughtSignature")
    function_call: FunctionCall | None = Field(default=None, alias="functionCall")


class Content(BaseModel):
    """A bounded collection of native response parts."""

    parts: list[Part] = Field(default_factory=list, max_length=MAX_PARTS)


class Candidate(BaseModel):
    """One generated candidate and its completion status."""

    content: Content = Field(default_factory=Content)
    finish_reason: str = Field(default="STOP", alias="finishReason")


class Usage(BaseModel):
    """Token accounting returned by Gemini, including hidden thinking output."""

    prompt_tokens: int = Field(default=0, ge=0, alias="promptTokenCount")
    candidate_tokens: int = Field(default=0, ge=0, alias="candidatesTokenCount")
    thought_tokens: int = Field(default=0, ge=0, alias="thoughtsTokenCount")


class GeminiReply(BaseModel):
    """The response fields the agent uses; malformed responses are rejected."""

    candidates: list[Candidate] = Field(default_factory=list, max_length=1)
    usage: Usage = Field(default_factory=Usage, alias="usageMetadata")
    model_version: str = Field(default="", alias="modelVersion")
    response_id: str = Field(default="", alias="responseId")


def native_block(block: object) -> dict[str, object]:
    """Normalize either a typed assistant block or a message parameter block."""
    if isinstance(block, BaseModel):
        return block.model_dump()
    if isinstance(block, dict):
        return dict(block)
    raise LLMError("Unsupported content in Gemini conversation history.")


def assistant_part(block: dict[str, object]) -> dict[str, object]:
    """Replay original native parts; translate plain text/tool blocks otherwise."""
    original = block.get("gemini_part")
    if isinstance(original, dict):
        return dict(original)
    if block.get("type") == "text":
        return {"text": block.get("text", "")}
    if block.get("type") == "tool_use":
        return {"functionCall": {"name": block["name"], "args": block["input"]}}
    raise LLMError("Unsupported assistant content in Gemini conversation history.")


def function_result(
    block: dict[str, object], calls: dict[str, dict[str, object]]
) -> dict[str, object]:
    """Match a result to its native function name and optional native ID."""
    tool_id = block.get("tool_use_id")
    if not isinstance(tool_id, str) or tool_id not in calls:
        raise LLMError("Gemini tool result has no matching function call.")
    call = calls[tool_id]
    key = "error" if block.get("is_error") else "output"
    result: dict[str, object] = {"name": call["name"], "response": {key: block.get("content", "")}}
    if "id" in call:
        result["id"] = call["id"]
    return {"functionResponse": result}


def history(messages: list[BetaMessageParam]) -> list[dict[str, object]]:
    """Translate full history without losing parallel calls or signed parts."""
    require(len(messages) <= MAX_MESSAGES, "conversation exceeds the message limit")
    calls: dict[str, dict[str, object]] = {}
    contents: list[dict[str, object]] = []
    for message in messages:
        content = message.get("content", "")
        parts: list[dict[str, object]] = []
        if isinstance(content, str):
            parts.append({"text": content})
        else:
            for item in content:
                block = native_block(item)
                if message["role"] == "assistant":
                    part = assistant_part(block)
                    call = part.get("functionCall")
                    if block.get("type") == "tool_use" and isinstance(call, dict):
                        calls[str(block["id"])] = dict(call)
                    parts.append(part)
                elif block.get("type") == "tool_result":
                    parts.append(function_result(block, calls))
                elif block.get("type") == "text":
                    parts.append({"text": block.get("text", "")})
                else:
                    raise LLMError("Unsupported user content in Gemini conversation history.")
        require(len(parts) <= MAX_PARTS, "message exceeds the part limit")
        contents.append(
            {"role": "model" if message["role"] == "assistant" else "user", "parts": parts}
        )
    return contents


def translated_parts(parts: list[Part]) -> list[dict[str, object]]:
    """Attach native parts to agent-compatible blocks for exact future replay."""
    blocks: list[dict[str, object]] = []
    for part in parts:
        raw = part.model_dump(exclude_unset=True, by_alias=True)
        if part.function_call is not None:
            call = part.function_call
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call.id or f"gemini_{uuid4().hex}",
                    "name": call.name,
                    "input": call.args,
                    "gemini_part": raw,
                }
            )
        elif part.thought:
            blocks.append(
                {
                    "type": "thinking",
                    "thinking": part.text or "",
                    "signature": part.thought_signature or "",
                    "gemini_part": raw,
                }
            )
        else:
            blocks.append({"type": "text", "text": part.text or "", "gemini_part": raw})
    return blocks


def translated_reply(data: bytes, settings: GeminiSettings) -> BetaMessage:
    """Validate a native response and preserve the existing agent reply contract."""
    try:
        reply = GeminiReply.model_validate_json(data)
    except ValidationError as exc:
        raise LLMError("Gemini returned an invalid response.") from exc
    if not reply.candidates:
        raise LLMError("Gemini returned no answer; the request may have been blocked.")
    candidate = reply.candidates[0]
    if candidate.finish_reason not in {"STOP", "MAX_TOKENS"}:
        raise LLMError("Gemini could not complete this request.")
    if not candidate.content.parts:
        raise LLMError("Gemini returned an empty answer.")
    blocks = translated_parts(candidate.content.parts)
    has_tools = any(block["type"] == "tool_use" for block in blocks)
    if has_tools and candidate.finish_reason == "MAX_TOKENS":
        raise LLMError("Gemini function call was cut off; no tools were executed.")
    if not has_tools and not any(
        block["type"] == "text" and str(block["text"]).strip() for block in blocks
    ):
        raise LLMError("Gemini returned no final answer.")
    stop_reason = "max_tokens" if candidate.finish_reason == "MAX_TOKENS" else "end_turn"
    return BetaMessage.model_validate(
        {
            "id": reply.response_id or f"gemini_{uuid4().hex}",
            "type": "message",
            "role": "assistant",
            "model": reply.model_version or settings.model,
            "content": blocks,
            "stop_reason": "tool_use" if has_tools else stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": reply.usage.prompt_tokens,
                "output_tokens": reply.usage.candidate_tokens + reply.usage.thought_tokens,
            },
        }
    )


class GeminiClient:
    """An LLMClient using native Gemini function calls and response signatures."""

    def __init__(self, transport: GeminiTransport, settings: GeminiSettings) -> None:
        self._transport = transport
        self._settings = settings

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        """Generate one reply without automatically executing or retrying tools."""
        payload = self._payload(system, messages, tools, self._settings.max_tokens)
        return translated_reply(self._transport.generate(payload), self._settings)

    def create_message_bounded(
        self,
        system: str,
        messages: list[BetaMessageParam],
        tools: list[BetaToolParam],
        *,
        timeout_s: float,
        max_output_tokens: int,
    ) -> BetaMessage:
        """Apply the run's native timeout/output allowance without retries."""
        validate_request_bounds(timeout_s, max_output_tokens)
        if not isinstance(self._transport, BoundedGeminiTransport):
            raise LLMError("Gemini transport does not support bounded requests.")
        cap = min(self._settings.max_tokens, max_output_tokens)
        payload = self._payload(system, messages, tools, cap)
        data = self._transport.generate_bounded(payload, timeout_s=timeout_s)
        return translated_reply(data, self._settings)

    def _payload(
        self,
        system: str,
        messages: list[BetaMessageParam],
        tools: list[BetaToolParam],
        max_output_tokens: int,
    ) -> dict[str, object]:
        """Build the same native payload for regular and bounded calls."""
        require(max_output_tokens > 0, "output cap must be positive")
        declarations = [
            {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parametersJsonSchema": tool["input_schema"],
            }
            for tool in tools
        ]
        payload: dict[str, object] = {
            "contents": history(messages),
            "systemInstruction": {"parts": [{"text": system}]},
            "generationConfig": {"maxOutputTokens": max_output_tokens, "candidateCount": 1},
        }
        if declarations:
            payload["tools"] = [{"functionDeclarations": declarations}]
        return payload


def gemini_client_from_env() -> GeminiClient:
    """Build Gemini from its own key and configurable model; never use Claude keys."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise AgentConfigError(
            "GEMINI_API_KEY is not set. Add it to your environment or .env file."
        )
    settings = GeminiSettings(
        model=os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    )
    return GeminiClient(GeminiHTTPTransport(key, settings.model), settings)
