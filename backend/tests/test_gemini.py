"""Native Gemini transport, provider selection, and multi-turn tool contracts."""

from __future__ import annotations

import http.client
import json

import pytest
from anthropic.types.beta import BetaMessageParam

from app.agent.contracts import BoundedLLMClient
from app.agent.gemini import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_HOST,
    MAX_RESPONSE_BYTES,
    REQUEST_TIMEOUT_S,
    GeminiClient,
    GeminiHTTPTransport,
    GeminiSettings,
    gemini_client_from_env,
    history,
    native_block,
    translated_reply,
)
from app.agent.llm import AgentConfigError, ClaudeClient, LLMError, llm_client_from_env
from app.agent.orchestrator import DataAnalystAgent
from app.agent.tools import tool_definitions
from app.datastore import DataStore
from app.invariants import InvariantError


def reply_bytes(parts: list[dict[str, object]], reason: str = "STOP") -> bytes:
    return json.dumps(
        {
            "candidates": [{"content": {"parts": parts}, "finishReason": reason}],
            "modelVersion": "test-gemini",
            "responseId": "response-1",
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 3,
                "thoughtsTokenCount": 2,
            },
        }
    ).encode()


class ScriptedTransport:
    def __init__(self, replies: list[bytes]) -> None:
        self.replies = replies
        self.requests: list[dict[str, object]] = []
        self.timeouts: list[float] = []

    def generate(self, payload: dict[str, object]) -> bytes:
        self.requests.append(payload)
        return self.replies[len(self.requests) - 1]

    def generate_bounded(self, payload: dict[str, object], *, timeout_s: float) -> bytes:
        self.timeouts.append(timeout_s)
        return self.generate(payload)


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body

    def read(self, size: int) -> bytes:
        return self.body[:size]


class FakeConnection:
    def __init__(self, response: FakeResponse, failure: Exception | None = None) -> None:
        self.response = response
        self.failure = failure
        self.requests: list[tuple[str, str, bytes, dict[str, str]]] = []
        self.closed = False

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        self.requests.append((method, path, body, headers))
        if self.failure is not None:
            raise self.failure

    def getresponse(self) -> FakeResponse:
        return self.response

    def close(self) -> None:
        self.closed = True


def fake_http(
    monkeypatch: pytest.MonkeyPatch,
    connection: FakeConnection,
    *,
    expected_timeout: float = REQUEST_TIMEOUT_S,
) -> None:
    def connect(host: str, timeout: float) -> FakeConnection:
        assert host == GEMINI_HOST
        assert timeout == expected_timeout
        return connection

    monkeypatch.setattr(http.client, "HTTPSConnection", connect)


def test_native_request_and_usage_contract() -> None:
    server = ScriptedTransport([reply_bytes([{"text": "Hello"}])])
    client = GeminiClient(server, GeminiSettings(model="custom-model", max_tokens=123))
    reply = client.create_message("system", [{"role": "user", "content": "hi"}], tool_definitions())
    payload = json.loads(json.dumps(server.requests[0]))
    assert payload["contents"] == [{"role": "user", "parts": [{"text": "hi"}]}]
    assert payload["systemInstruction"] == {"parts": [{"text": "system"}]}
    assert payload["generationConfig"] == {"maxOutputTokens": 123, "candidateCount": 1}
    declarations = payload["tools"][0]["functionDeclarations"]
    assert [tool["name"] for tool in declarations] == ["query_database", "run_python", "make_chart"]
    assert declarations[0]["parametersJsonSchema"] == tool_definitions()[0]["input_schema"]
    assert "strict" not in declarations[0]
    assert reply.model == "test-gemini"
    assert reply.stop_reason == "end_turn"
    assert reply.usage.input_tokens == 10
    assert reply.usage.output_tokens == 5


def test_schema_only_agent_request_omits_gemini_function_declarations(store: DataStore) -> None:
    clarification = "Please provide paid-ad spend and attributed revenue for the requested period."
    server = ScriptedTransport([reply_bytes([{"text": clarification}])])
    agent = DataAnalystAgent(store, GeminiClient(server, GeminiSettings()))
    question = "What was the actual return on advertising spend attributable to paid ads in 2025?"
    events = list(agent.run(question, ["sales"]))
    assert len(server.requests) == 1
    assert len(server.timeouts) == 1
    assert "tools" not in server.requests[0]
    assert "Sample rows:" not in json.dumps(server.requests[0]["contents"])
    assert [event["type"] for event in events] == ["answer"]


def test_roundtrip_keeps_signed_parallel_calls_and_matching_results() -> None:
    parts: list[dict[str, object]] = [
        {"text": "Checking totals", "thought": True, "thoughtSignature": "signed-thought"},
        {
            "functionCall": {"name": "query_database", "args": {"sql": "SELECT 1"}, "id": "call-a"},
            "thoughtSignature": "signed-call",
        },
        {"functionCall": {"name": "query_database", "args": {"sql": "SELECT 2"}, "id": "call-b"}},
    ]
    server = ScriptedTransport([reply_bytes(parts), reply_bytes([{"text": "Done"}])])
    client = GeminiClient(server, GeminiSettings())
    messages: list[BetaMessageParam] = [{"role": "user", "content": "hi"}]
    reply = client.create_message("s", messages, [])
    assert reply.stop_reason == "tool_use"
    messages.append({"role": "assistant", "content": reply.content})
    messages.append(
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "call-b",
                    "content": "two",
                    "is_error": False,
                },
                {
                    "type": "tool_result",
                    "tool_use_id": "call-a",
                    "content": "blocked",
                    "is_error": True,
                },
            ],
        }
    )
    _ = client.create_message("s", messages, [])
    payload = json.loads(json.dumps(server.requests[1]))
    assert payload["contents"][1] == {"role": "model", "parts": parts}
    assert payload["contents"][2]["parts"] == [
        {
            "functionResponse": {
                "name": "query_database",
                "id": "call-b",
                "response": {"output": "two"},
            }
        },
        {
            "functionResponse": {
                "name": "query_database",
                "id": "call-a",
                "response": {"error": "blocked"},
            }
        },
    ]


def test_orchestrator_runs_real_sql_and_replays_call_without_native_id(store: DataStore) -> None:
    parts: list[dict[str, object]] = [
        {
            "functionCall": {
                "name": "query_database",
                "args": {"sql": "SELECT COUNT(*) AS total FROM sales", "purpose": "Count orders"},
            },
            "thoughtSignature": "opaque-signed-part",
        }
    ]
    server = ScriptedTransport(
        [reply_bytes(parts), reply_bytes([{"text": "There are 2,000 orders."}])]
    )
    events = list(
        DataAnalystAgent(store, GeminiClient(server, GeminiSettings())).run("Count orders")
    )
    assert [event["type"] for event in events] == ["tool_call", "tool_result", "answer"]
    final = events[-1]
    assert final["type"] == "answer"
    assert final["text"] == "There are 2,000 orders."
    payload = json.loads(json.dumps(server.requests[1]))
    assert payload["contents"][1]["parts"] == parts
    result = payload["contents"][2]["parts"][0]["functionResponse"]
    assert result["name"] == "query_database"
    assert "id" not in result
    assert "2000" in result["response"]["output"]


def test_native_http_request_uses_header_key_and_fixed_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection(FakeResponse(200, b"{}"))
    fake_http(monkeypatch, connection)
    assert GeminiHTTPTransport("secret-test-key", "test-model").generate({"contents": []}) == b"{}"
    method, path, body, headers = connection.requests[0]
    assert method == "POST"
    assert path == "/v1beta/models/test-model:generateContent"
    assert "secret-test-key" not in path
    assert headers["x-goog-api-key"] == "secret-test-key"
    assert json.loads(body) == {"contents": []}
    assert connection.closed


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "key or project"),
        (403, "key or project"),
        (404, "model unavailable"),
        (429, "quota or rate limit"),
        (500, "API error"),
    ],
)
def test_http_errors_are_safe_and_close_connection(
    monkeypatch: pytest.MonkeyPatch, status: int, message: str
) -> None:
    connection = FakeConnection(FakeResponse(status, b"echoed-secret-test-key"))
    fake_http(monkeypatch, connection)
    with pytest.raises(LLMError, match=message) as found:
        _ = GeminiHTTPTransport("secret-test-key", "test-model").generate({})
    assert "secret-test-key" not in str(found.value)
    assert connection.closed


@pytest.mark.parametrize(
    "failure", [OSError("secret-test-key"), http.client.HTTPException("secret-test-key")]
)
def test_network_errors_are_safe(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    connection = FakeConnection(FakeResponse(200, b"{}"), failure)
    fake_http(monkeypatch, connection)
    with pytest.raises(LLMError, match="Could not reach") as found:
        _ = GeminiHTTPTransport("secret-test-key", "test-model").generate({})
    assert "secret-test-key" not in str(found.value)
    assert connection.closed


def test_http_response_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(FakeResponse(200, b"x" * (MAX_RESPONSE_BYTES + 1)))
    fake_http(monkeypatch, connection)
    with pytest.raises(LLMError, match="size limit"):
        _ = GeminiHTTPTransport("test", "test-model").generate({})
    assert connection.closed


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"{}",
        b'{"candidates": [{"content": {"parts": []}}]}',
        reply_bytes([{"text": "hidden"}], "SAFETY"),
        reply_bytes([{"functionCall": {"args": {}}}]),
    ],
)
def test_bad_or_blocked_response_never_becomes_success(body: bytes) -> None:
    with pytest.raises(LLMError):
        _ = translated_reply(body, GeminiSettings())


def test_max_tokens_and_empty_tools() -> None:
    server = ScriptedTransport([reply_bytes([{"text": "Partial"}], "MAX_TOKENS")])
    reply = GeminiClient(server, GeminiSettings()).create_message("s", [], [])
    assert reply.stop_reason == "max_tokens"
    assert "tools" not in server.requests[0]


def test_cut_off_function_call_is_not_executed() -> None:
    data = reply_bytes(
        [{"functionCall": {"name": "query_database", "args": {"sql": "SELECT 1"}}}],
        "MAX_TOKENS",
    )
    with pytest.raises(LLMError, match="cut off"):
        _ = translated_reply(data, GeminiSettings())


def test_thought_only_response_is_not_an_empty_success() -> None:
    data = reply_bytes([{"thought": True, "text": "Thinking", "thoughtSignature": "signed"}])
    with pytest.raises(LLMError, match="no final answer"):
        _ = translated_reply(data, GeminiSettings())


def test_provider_factory_preserves_claude_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    assert isinstance(llm_client_from_env(), ClaudeClient)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    with pytest.raises(AgentConfigError, match="GEMINI_API_KEY is not set"):
        _ = llm_client_from_env()
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")
    assert isinstance(llm_client_from_env(), GeminiClient)
    monkeypatch.setenv("GEMINI_MODEL", "custom-gemini")
    assert gemini_client_from_env()._settings.model == "custom-gemini"
    monkeypatch.setenv("LLM_PROVIDER", "unsupported")
    with pytest.raises(AgentConfigError, match="LLM_PROVIDER"):
        _ = llm_client_from_env()


def test_gemini_settings_validate_model_and_output() -> None:
    assert GeminiSettings().model == DEFAULT_GEMINI_MODEL
    for model in ("", " ", "https://other-host", "../escape", "x" * 129):
        with pytest.raises(AgentConfigError, match="GEMINI_MODEL"):
            _ = GeminiSettings(model=model)
    with pytest.raises(InvariantError, match="max_tokens"):
        _ = GeminiSettings(max_tokens=0)


def test_history_plain_blocks_and_unmatched_tools() -> None:
    messages: list[BetaMessageParam] = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "tool",
                    "name": "query_database",
                    "input": {"sql": "SELECT 1"},
                }
            ],
        },
    ]
    assert len(history(messages)) == 3
    messages.append(
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "missing", "content": "x"}],
        }
    )
    with pytest.raises(LLMError, match="no matching"):
        _ = history(messages)
    with pytest.raises(LLMError, match="Unsupported content"):
        _ = native_block(None)


@pytest.mark.parametrize(
    "message",
    [
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "foreign", "signature": "sig"}],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "abc"},
                }
            ],
        },
    ],
)
def test_unsupported_history_is_not_silently_dropped(message: BetaMessageParam) -> None:
    with pytest.raises(LLMError, match="Unsupported"):
        _ = history([message])


@pytest.mark.parametrize(("requested", "expected"), [(7, 7), (500, 123)])
def test_bounded_client_passes_timeout_and_clamps_output_to_settings(
    requested: int, expected: int
) -> None:
    server = ScriptedTransport([reply_bytes([{"text": "Done"}])])
    client = GeminiClient(server, GeminiSettings(max_tokens=123))
    assert isinstance(client, BoundedLLMClient)
    reply = client.create_message_bounded(
        "system",
        [{"role": "user", "content": "hi"}],
        [],
        timeout_s=2.5,
        max_output_tokens=requested,
    )
    assert reply.stop_reason == "end_turn"
    assert server.timeouts == [2.5]
    assert server.requests[0]["generationConfig"] == {
        "maxOutputTokens": expected,
        "candidateCount": 1,
    }


@pytest.mark.parametrize(("timeout", "expected"), [(2.5, 2.5), (120.0, REQUEST_TIMEOUT_S)])
def test_native_bounded_transport_applies_remaining_socket_timeout(
    monkeypatch: pytest.MonkeyPatch, timeout: float, expected: float
) -> None:
    connection = FakeConnection(FakeResponse(200, b"{}"))
    fake_http(monkeypatch, connection, expected_timeout=expected)
    assert GeminiHTTPTransport("test", "model").generate_bounded({}, timeout_s=timeout) == b"{}"
    assert len(connection.requests) == 1
    assert connection.closed


def test_bounded_client_refuses_a_transport_without_native_timeout() -> None:
    class UnboundedTransport:
        def generate(self, payload: dict[str, object]) -> bytes:
            _ = payload
            pytest.fail("The unbounded transport must never be called.")

    client = GeminiClient(UnboundedTransport(), GeminiSettings())
    with pytest.raises(LLMError, match="does not support bounded"):
        _ = client.create_message_bounded("s", [], [], timeout_s=1, max_output_tokens=10)


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_bounded_client_rejects_invalid_timeout_before_transport(timeout: float) -> None:
    server = ScriptedTransport([])
    client = GeminiClient(server, GeminiSettings())
    with pytest.raises(InvariantError, match="timeout"):
        _ = client.create_message_bounded("s", [], [], timeout_s=timeout, max_output_tokens=10)
    assert server.requests == []


@pytest.mark.parametrize("cap", [0, -1, True])
def test_bounded_client_rejects_invalid_output_cap_before_transport(cap: int) -> None:
    server = ScriptedTransport([])
    client = GeminiClient(server, GeminiSettings())
    with pytest.raises(InvariantError, match="output cap"):
        _ = client.create_message_bounded("s", [], [], timeout_s=1, max_output_tokens=cap)
    assert server.requests == []
