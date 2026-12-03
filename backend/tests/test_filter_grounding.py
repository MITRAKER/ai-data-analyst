"""Regression for the Retail answer withheld in the live Gemini evaluation."""

from __future__ import annotations

import pytest

from app.agent.events import AgentEvent
from app.agent.orchestrator import DataAnalystAgent
from app.datastore import DataStore
from tests.fakes import FakeLLM, reply, text, tool_use

QUESTION = (
    "Within the Retail channel, what recorded revenue came from order rows with quantity "
    "at least 4, what was total Retail revenue, and what percentage was that cohort? "
    "Report both revenue amounts to two decimals and the percentage to six decimals."
)
RETAIL_SQL = (
    "SELECT SUM(CASE WHEN quantity >= 4 THEN revenue ELSE 0.0 END) AS cohort_revenue, "
    "SUM(revenue) AS total_retail_revenue, "
    "SUM(CASE WHEN quantity >= 4 THEN revenue ELSE 0.0 END) * 100.0 / "
    "SUM(revenue) AS cohort_percentage FROM sales WHERE channel = 'Retail'"
)
ORIGINAL_ANSWER = (
    "Within the Retail channel, order rows with a quantity of at least 4 generated "
    "373393.86 in revenue out of a total Retail revenue of 652081.63, making up "
    "57.261828% of the total."
)


def final(store: DataStore, question: str, sql: str, answer: str) -> AgentEvent:
    llm = FakeLLM(
        [
            reply(tool_use("q", "query_database", sql=sql, purpose="Calculate Retail revenue.")),
            reply(text(answer), stop="end_turn"),
        ]
    )
    return list(DataAnalystAgent(store, llm).run(question, ["sales"]))[-1]


def test_original_gemini_draft_is_released_without_editing_it(store: DataStore) -> None:
    event = final(store, QUESTION, RETAIL_SQL, ORIGINAL_ANSWER)
    assert event["type"] == "answer"
    assert event["text"] == ORIGINAL_ANSWER


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(revenue) FROM sales WHERE channel = 'Retail' AND quantity >= 4",
        "SELECT SUM(revenue) FILTER (WHERE quantity >= 4) FROM sales WHERE channel = 'Retail'",
    ],
)
def test_matching_where_and_aggregate_filters_support_symbolic_restatement(
    store: DataStore, sql: str
) -> None:
    answer = "For Retail order rows with quantity ≥ 4, revenue was 373393.86."
    assert final(store, QUESTION, sql, answer)["type"] == "answer"


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        (QUESTION.replace("at least 4", "at least 7"), ORIGINAL_ANSWER),
        (QUESTION, ORIGINAL_ANSWER.replace("at least 4", "at most 4")),
        (QUESTION, ORIGINAL_ANSWER.replace("quantity of at least 4", "discount of at least 4")),
        (QUESTION, ORIGINAL_ANSWER + " The annual total was 4."),
        (QUESTION, ORIGINAL_ANSWER.replace("at least 4 generated", "at least 4% generated")),
        (QUESTION, ORIGINAL_ANSWER + " Annual revenue was 2,126,675.25."),
    ],
)
def test_cutoff_does_not_substitute_for_numeric_evidence(
    store: DataStore, question: str, answer: str
) -> None:
    event = final(store, question, RETAIL_SQL, answer)
    assert event["type"] == "error"
    assert event.get("guardrail_code") == "unsupported_numeric_claim"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT SUM(revenue) FROM sales WHERE missing_column >= 4",
        "SELECT SUM(revenue) FROM sales /* quantity >= 4 */",
        "SELECT SUM(revenue), 'quantity >= 4' AS annotation FROM sales",
        "SELECT SUM(revenue) FROM sales WHERE quantity >= 4 OR channel = 'Retail'",
        "SELECT SUM(revenue) FROM sales WHERE quantity > 4",
    ],
)
def test_only_a_successful_executed_filter_can_support_its_cutoff(
    store: DataStore, sql: str
) -> None:
    event = final(store, QUESTION, sql, "Orders with quantity at least 4 were considered.")
    assert event["type"] == "error"
    assert event.get("guardrail_code") == "unsupported_numeric_claim"
