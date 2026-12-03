"""Verify the missing-input path cannot run model-requested tools."""

from __future__ import annotations

import pytest

from app.agent.orchestrator import DataAnalystAgent
from app.agent.tools import tool_definitions
from app.datastore import DataStore
from tests.fakes import FakeLLM, opening_text, reply, text, tool_use

DELIVERY_QUESTION = (
    "What percentage of these orders were delivered on or before their promised delivery date?"
)
AD_QUESTION = "What was the actual return on advertising spend attributable to paid ads in 2025?"


@pytest.mark.parametrize(
    ("question", "clarification"),
    [
        (
            DELIVERY_QUESTION,
            (
                "Please share promised and actual delivery dates linked to each order, "
                "and confirm whether pending orders count."
            ),
        ),
        (AD_QUESTION, "Please provide paid ad spend and matching ad-attributed revenue."),
    ],
)
def test_clear_missing_inputs_are_answered_without_tool_access(
    store: DataStore, question: str, clarification: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbid_row_access(*_args: object, **_kwargs: object) -> None:
        pytest.fail("A schema-only clarification must not read data rows.")

    monkeypatch.setattr(DataStore, "describe", forbid_row_access)
    monkeypatch.setattr(DataStore, "query_df", forbid_row_access)
    llm = FakeLLM([reply(text(clarification), stop="end_turn")])
    events = list(DataAnalystAgent(store, llm).run(question, ["sales"]))
    assert [event["type"] for event in events] == ["answer"]
    assert len(llm.calls) == 1
    assert llm.calls[0].tools == []
    context = opening_text(llm.calls[0])
    assert "order_date" in context
    assert "Sample rows:" not in context


def test_unexpected_model_tool_request_cannot_execute_in_schema_only_mode(store: DataStore) -> None:
    llm = FakeLLM(
        [
            reply(tool_use("q", "query_database", sql="SELECT * FROM sales", purpose="Inspect")),
            reply(text("Unexpected continuation."), stop="end_turn"),
        ]
    )
    events = list(DataAnalystAgent(store, llm).run(DELIVERY_QUESTION, ["sales"]))
    assert [event["type"] for event in events] == ["error"]
    assert events[-1].get("guardrail_code") == "schema_only_tool_request"
    assert len(llm.calls) == 1


def test_incomplete_clarification_ends_the_text_only_request(store: DataStore) -> None:
    llm = FakeLLM([reply(stop="pause_turn")])
    events = list(DataAnalystAgent(store, llm).run(DELIVERY_QUESTION, ["sales"]))
    assert [event["type"] for event in events] == ["error"]
    assert events[-1].get("guardrail_code") == "incomplete_clarification"
    assert len(llm.calls) == 1


def test_having_delivery_columns_preserves_query_access(store: DataStore) -> None:
    _ = store.load_csv(
        "deliveries.csv",
        b"order_id,actual_delivery_date,promised_delivery_date\n1,2025-01-02,2025-01-02\n",
    )
    llm = FakeLLM([reply(text("The delivery data is available."), stop="end_turn")])
    _ = list(DataAnalystAgent(store, llm).run(DELIVERY_QUESTION, ["sales", "deliveries"]))
    assert llm.calls[0].tools == tool_definitions()
