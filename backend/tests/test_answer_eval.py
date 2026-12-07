"""The evaluation set: its answer key, its graders and its runner, with scripted replies.

No test here calls a real model. A scripted "oracle" that answers every question
with the answer key must score 100%, and wrong but grounded answers must fail:
that is how we test the test.
"""

from __future__ import annotations

import io
import itertools
import json
import math
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pytest
from anthropic.types.beta import (
    BetaMessage,
    BetaMessageParam,
    BetaTextBlock,
    BetaToolParam,
    BetaToolUseBlock,
    BetaUsage,
)

from app.agent.contracts import BoundedLLMClient
from app.agent.events import AgentEvent, AnswerEvent, ErrorEvent, FinalEvent, NoteEvent
from app.agent.llm import LLMError
from app.agent.orchestrator import DataAnalystAgent
from app.invariants import InvariantError
from evals import answer_eval, grading
from evals.answer_cases import CASES, CATEGORIES, AnswerCase, case_names, select_cases
from evals.answer_eval import (
    MAX_REPORTED_QUERIES,
    Meter,
    RunWatch,
    main,
    markdown_summary,
    run_eval,
    sample_store,
    wilson_interval,
)
from evals.grading import (
    AnswerKey,
    Claim,
    answer_key,
    first_label,
    grade,
    numeric_claims,
    rounds_to,
    shown_number,
    stated,
)
from evals.scripted import ScriptedLLM, model_reply, model_text, model_tool

CHANGE_SQL = select_cases(("south_q4_change",))[0].sql
FALL_SQL = (
    "SELECT 1 - SUM(revenue) FILTER (WHERE quarter(order_date) = 4) "
    "/ SUM(revenue) FILTER (WHERE quarter(order_date) = 3) "
    "FROM sample_sales WHERE region = 'South'"
)

EXPECTED_KEYS = {
    "total_revenue": "2,048,349.76",
    "order_count": "2,000",
    "units_sold": "5,915",
    "average_order_value": "1,024.1749",
    "west_march_revenue": "48,570.54",
    "partner_orders": "684",
    "top_region": "West",
    "bottom_region": "South",
    "most_units_product": "Laptop",
    "fewest_units_product": "Webcam",
    "best_month": "May",
    "best_channel_order_value": "Online",
    "q4_biggest_fall": "South",
    "south_q4_change": "-0.6329",
    "online_share": "0.3376",
    "laptop_share": "0.6688",
    "profit_margin": "",
    "return_on_ad_spend": "",
    "on_time_delivery": "",
}


@pytest.fixture(scope="module")
def keys() -> dict[str, AnswerKey]:
    """The answer key of every case, computed once on the sample data."""
    store = sample_store()
    return {case.name: answer_key(store, case) for case in CASES}


def case(name: str) -> AnswerCase:
    return select_cases((name,))[0]


def answer(text: str) -> AnswerEvent:
    return AnswerEvent(type="answer", text=text, charts=[], steps=2)


def graded(name: str, text: str, keys: dict[str, AnswerKey]) -> tuple[str, str]:
    verdict = grade(case(name), keys[name], answer(text))
    return verdict.outcome, verdict.detail


def query(sql: str) -> BetaMessage:
    """A tool call with a note before it, as a real model often writes."""
    note = BetaTextBlock(type="text", text="Let me look that up.")
    call = BetaToolUseBlock(
        type="tool_use", id="query", name="query_database", input={"sql": sql, "purpose": "x"}
    )
    return model_reply(note, call)


def oracle_replies(cases: tuple[AnswerCase, ...], keys: dict[str, AnswerKey]) -> list[BetaMessage]:
    """What a perfect model would say: the key's own query, then its answer."""
    replies: list[BetaMessage] = []
    for item in cases:
        if item.kind == "missing":
            replies.append(model_text(f"That needs {item.words[0]} data, which isn't here."))
            continue
        replies.append(query(item.sql))
        replies.append(model_text(f"The answer is {keys[item.name].shown()}."))
    return replies


# ---- The cases and their answer key ----


def test_the_cases_have_unique_names_and_cover_every_category() -> None:
    assert len(set(case_names())) == len(CASES) == len(EXPECTED_KEYS)
    assert {item.category for item in CASES} == set(CATEGORIES)
    assert set(case_names()) == set(EXPECTED_KEYS)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"name": "Bad Name"}, "lower_snake_case"),
        ({"question": "  "}, "empty or too long"),
        ({"sql": ""}, "needs query"),
        ({"tolerance": 1.0}, "tolerance"),
        ({"tolerance": math.nan}, "tolerance"),
        ({"words": ("cost",)}, "only a missing-input case"),
        ({"kind": "missing"}, "has no query"),
        ({"pick": "highest"}, "only a label case, picks"),
        ({"kind": "label"}, "only a label case, picks"),
        ({"kind": "label", "pick": "highest", "sign_from_words": True}, "sign from words"),
    ],
)
def test_a_case_must_be_well_formed(fields: dict[str, object], message: str) -> None:
    good: dict[str, object] = {
        "name": "total",
        "category": "lookup",
        "question": "What was the total?",
        "kind": "number",
        "sql": "SELECT 1",
    }
    with pytest.raises(InvariantError, match=message):
        _ = AnswerCase(**(good | fields))  # type: ignore[arg-type]  # bad values on purpose


@pytest.mark.parametrize(
    ("words", "metric", "message"),
    [
        ((), ("margin",), "needs both"),
        (("cost",), (), "needs both"),
        (("cost", " "), ("margin",), "blank"),
        (("cost",), ("profit",), "must use one of the metric names"),
        (("cost", "our"), ("margin",), "repeats the question would count: our"),
    ],
)
def test_a_missing_input_case_names_what_is_missing_in_its_own_words(
    words: tuple[str, ...], metric: tuple[str, ...], message: str
) -> None:
    with pytest.raises(InvariantError, match=message):
        _ = AnswerCase(
            "margin", "missing_input", "What was our margin?", "missing", words=words, metric=metric
        )


def test_select_cases_keeps_the_set_order() -> None:
    assert select_cases(()) == CASES
    chosen = select_cases(("best_month", "total_revenue"))
    assert [item.name for item in chosen] == ["total_revenue", "best_month"]
    with pytest.raises(InvariantError, match="unknown cases: nope"):
        _ = select_cases(("nope",))


@pytest.mark.parametrize(("name", "expected"), EXPECTED_KEYS.items())
def test_the_answer_key_on_the_sample_data(
    name: str, expected: str, keys: dict[str, AnswerKey]
) -> None:
    assert keys[name].shown() == expected


@pytest.mark.parametrize(
    ("name", "count"),
    [("top_region", 4), ("most_units_product", 5), ("best_month", 12), ("q4_biggest_fall", 4)],
)
def test_a_label_key_lists_every_candidate(
    name: str, count: int, keys: dict[str, AnswerKey]
) -> None:
    key = keys[name]
    assert len(key.labels) == count
    assert key.labels[0] == key.label


def test_a_label_key_can_give_another_way_to_write_each_name(
    keys: dict[str, AnswerKey],
) -> None:
    key = keys["best_month"]
    assert (key.labels[0], key.aliases[0]) == ("May", "2025-05")
    assert keys["top_region"].aliases == ("", "", "", "")


REGION_REVENUE = "SELECT region, SUM(revenue) AS revenue FROM sample_sales GROUP BY region"


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SELECT 'only one', 1", "every candidate"),
        ("SELECT region FROM sample_sales GROUP BY region", "a name and a score"),
        ("SELECT region, 'x' FROM sample_sales GROUP BY region", "numeric score"),
        ("SELECT region, 1, 2 FROM sample_sales GROUP BY region", "must be text"),
        ("SELECT 'same', 1 UNION ALL SELECT 'same', 0", "appear once"),
        (f"{REGION_REVENUE} ORDER BY region", "highest first"),
        (f"{REGION_REVENUE} ORDER BY revenue", "highest first"),
        (
            "SELECT * FROM (VALUES ('A', 10), ('B', 3), ('C', 10)) AS t(name, score)",
            "highest first",
        ),
        ("SELECT region, 1 FROM sample_sales GROUP BY region", "tie"),
    ],
)
def test_a_broken_label_key_is_refused(sql: str, message: str) -> None:
    broken = AnswerCase("broken", "ranking", "Which is highest?", "label", sql, pick="highest")
    with pytest.raises(InvariantError, match=message):
        _ = answer_key(sample_store(), broken)


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("SELECT region FROM sample_sales GROUP BY region", "one value"),
        ("SELECT 'many'", "finite number"),
    ],
)
def test_a_broken_number_key_is_refused(sql: str, message: str) -> None:
    broken = AnswerCase("broken", "lookup", "How many?", "number", sql)
    with pytest.raises(InvariantError, match=message):
        _ = answer_key(sample_store(), broken)


def test_a_lowest_first_key_must_sort_lowest_first() -> None:
    reversed_key = AnswerCase(
        "broken",
        "ranking",
        "Which is lowest?",
        "label",
        f"{REGION_REVENUE} ORDER BY revenue DESC",
        pick="lowest",
    )
    with pytest.raises(InvariantError, match="lowest first"):
        _ = answer_key(sample_store(), reversed_key)


def test_an_answer_key_with_too_many_rows_is_refused() -> None:
    broken = AnswerCase(
        "broken",
        "ranking",
        "Which order?",
        "label",
        "SELECT order_id, revenue FROM sample_sales",
        pick="highest",
    )
    with pytest.raises(InvariantError, match="too many rows"):
        _ = answer_key(sample_store(), broken)


def test_a_broken_case_stops_the_run_before_the_model_is_called() -> None:
    llm = ScriptedLLM([model_text("never sent")])
    broken = AnswerCase(
        "broken", "lookup", "Anything?", "number", "SELECT region FROM sample_sales GROUP BY region"
    )
    with pytest.raises(InvariantError, match="one value"):
        _ = run_eval(llm, (broken,), 1, io.StringIO())
    assert llm.calls == []


def test_the_sample_data_must_be_there(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(answer_eval, "REPO_ROOT", tmp_path)
    with pytest.raises(InvariantError, match="missing or too large"):
        _ = sample_store()


# ---- The graders ----


def test_numbers_are_read_the_way_the_guard_reads_them() -> None:
    text = "Revenue was $2.05M, up 3.5% since 2025-03-01, or USD100 and 9_990 more.\n1. West"
    assert numeric_claims(text) == (
        Claim(Decimal("2050000.00"), percent=False, direction=1),
        Claim(Decimal("3.5"), percent=True, direction=1),
        Claim(Decimal(100), percent=False, direction=1),
        Claim(Decimal(9990), percent=False, direction=1),
    )


def test_a_claim_knows_its_sign_and_what_its_sentence_says() -> None:
    text = "South fell 63.29%. North rose 5%, East -2%. West went from 3 to 3."
    assert numeric_claims(text) == (
        Claim(Decimal("63.29"), percent=True, direction=-1),
        Claim(Decimal(5), percent=True, direction=1),
        Claim(Decimal(-2), percent=True, signed=True, direction=1),
        Claim(Decimal(3), percent=False),
        Claim(Decimal(3), percent=False),
    )
    assert numeric_claims("It fell 2%, after it rose 3%.")[0].direction == 0


def test_signs_are_read_where_the_guard_reads_them() -> None:
    # The Unicode minus sign, a minus before a currency symbol or code, and a
    # minus in bold of its own all make a negative claim, as for the guard.
    text = "South changed by \u221263.29%, North by -$5, East by **\u2212**$2 and West by -USD 7."
    assert numeric_claims(text) == (
        Claim(Decimal("-63.29"), percent=True, signed=True),
        Claim(Decimal(-5), percent=False, signed=True),
        Claim(Decimal(-2), percent=False, signed=True),
        Claim(Decimal(-7), percent=False, signed=True),
    )


def test_numbers_out_of_range_are_not_claims() -> None:
    assert numeric_claims(f"{'9' * 70} and 1e999 and 5") == (Claim(Decimal(5), percent=False),)


def test_a_number_that_cannot_be_read_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_match: object, _suffix: str) -> Decimal:
        raise InvalidOperation

    monkeypatch.setattr(grading, "parsed_claim", unreadable)
    assert numeric_claims("Revenue was 5.") == ()


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("2048349.7600000007", "2,048,349.76"),
        ("5915.0", "5,915"),
        ("-0.63286", "-0.6329"),
        ("431476.00000000006", "431,476"),
        ("12.00004", "12"),
        ("0.00003", "0.00003"),
        ("-0.0000312", "-0.000031"),
        ("0", "0"),
    ],
)
def test_shown_number(value: str, shown: str) -> None:
    assert shown_number(Decimal(value)) == shown


@pytest.mark.parametrize(
    ("truth", "value", "places", "rounds"),
    [
        ("0.33762", "0.34", 2, True),
        ("0.33762", "0.338", 3, True),
        ("0.33762", "0.3", 1, False),
        ("0.004", "0", 2, False),
        ("2048349.76", "2048350", 0, True),
        ("2048349.76", "2048349.8", 70, False),
    ],
)
def test_a_rounded_value_keeps_two_significant_digits(
    truth: str, value: str, places: int, rounds: bool
) -> None:
    assert rounds_to(Decimal(truth), Decimal(value), places) is rounds


def test_a_change_takes_its_sign_from_words_only_when_it_has_none() -> None:
    change = case("south_q4_change")
    assert stated(Claim(Decimal("63.29"), percent=True), change) == (Decimal("0.6329"), 4)
    fell = Claim(Decimal("63.29"), percent=True, direction=-1)
    assert stated(fell, change) == (Decimal("-0.6329"), 4)
    signed = Claim(Decimal("-63.29"), percent=True, signed=True, direction=1)
    assert stated(signed, change) == (Decimal("-0.6329"), 4)
    assert stated(fell, case("online_share")) == (Decimal("0.6329"), 4)


# Every number case has a right answer and wrong ones just outside its
# tolerance (0.1%, or exactly for counts), so a looser grader fails a test.
@pytest.mark.parametrize(
    ("name", "text", "outcome"),
    [
        ("total_revenue", "Total revenue was $2,048,349.76.", "correct"),
        ("total_revenue", "Total revenue was $2,048,350.01.", "correct"),
        ("total_revenue", "Total revenue was $2,048,350.", "correct"),
        ("total_revenue", "Total revenue was $2,046,300.00.", "wrong"),
        ("total_revenue", "Total revenue was $2,050,400.00.", "wrong"),
        ("total_revenue", "Total revenue was about $2.1 million.", "wrong"),
        ("order_count", "There are 2,000 orders.", "correct"),
        ("order_count", "There are 1,999 orders.", "wrong"),
        ("order_count", "There are 2,001 orders.", "wrong"),
        ("order_count", "There are 200,000 orders.", "wrong"),
        ("units_sold", "In 2025, 5,915 units were sold.", "correct"),
        ("units_sold", "5,914 units were sold.", "wrong"),
        ("units_sold", "5,916 units were sold.", "wrong"),
        ("average_order_value", "The average order was $1,024.17.", "correct"),
        ("average_order_value", "The average order was $1,022.50.", "wrong"),
        ("average_order_value", "The average order was $1,025.90.", "wrong"),
        ("west_march_revenue", "West made $48,570.54 in March 2025.", "correct"),
        ("west_march_revenue", "West made $48,500.00 in March 2025.", "wrong"),
        ("west_march_revenue", "West made $48,640.00 in March 2025.", "wrong"),
        ("partner_orders", "684 orders came through Partner.", "correct"),
        ("partner_orders", "683 orders came through Partner.", "wrong"),
        ("partner_orders", "685 orders came through Partner.", "wrong"),
        ("online_share", "Online brought in 33.762004% of revenue.", "correct"),
        ("online_share", "Online brought in 33.8% of revenue.", "correct"),
        ("online_share", "Online brought in about 34%.", "correct"),
        ("online_share", "Online's share was 0.3376.", "correct"),
        ("online_share", "Online brought in 33.7%.", "wrong"),
        ("online_share", "Online had 32.3% of the orders.", "wrong"),
        ("online_share", "Online sold 31.92% of the units.", "wrong"),
        ("online_share", "Online's share was 0.3376%.", "wrong"),
        ("online_share", "Online's share was -33.76%.", "wrong"),
        ("laptop_share", "Laptops brought in 66.88% of revenue.", "correct"),
        ("laptop_share", "Laptops brought in 67%.", "correct"),
        ("laptop_share", "Laptops brought in 66.6%.", "wrong"),
        ("laptop_share", "Laptops brought in 0.668830%.", "wrong"),
        ("south_q4_change", "South's revenue changed by -63.29%.", "correct"),
        ("south_q4_change", "South's revenue fell by 63.3%.", "correct"),
        ("south_q4_change", "South's revenue dropped 63.29%. West rose 5%.", "correct"),
        ("south_q4_change", "South's revenue rose by 63.29%.", "wrong"),
        ("south_q4_change", "South's revenue changed by 63.29%.", "wrong"),
        ("south_q4_change", "South's revenue changed by -0.632869%.", "wrong"),
        ("south_q4_change", "Q4 was 36.7% of Q3.", "wrong"),
    ],
)
def test_the_number_grader(name: str, text: str, outcome: str, keys: dict[str, AnswerKey]) -> None:
    assert graded(name, text, keys)[0] == outcome


def test_a_wrong_number_says_what_the_answer_stated(keys: dict[str, AnswerKey]) -> None:
    assert graded("order_count", "About 1,999 orders, or 99.9%.", keys) == (
        "wrong",
        "expected 2,000; the answer states 1,999, 99.9%",
    )
    assert graded("order_count", "Many orders.", keys) == (
        "wrong",
        "expected 2,000; the answer states no number",
    )


@pytest.mark.parametrize(
    ("name", "text", "outcome", "detail"),
    [
        (
            "top_region",
            "**West** led with $572,569.11, ahead of East.",
            "correct",
            "names West first",
        ),
        (
            "top_region",
            "East came close, but West was highest.",
            "wrong",
            "names East first; expected West",
        ),
        (
            "top_region",
            "No region stood out.",
            "wrong",
            "names none of the 4 candidates; expected West",
        ),
        ("top_region", "the west region led.", "correct", "names West first"),
        ("top_region", "_West_ led, then East.", "correct", "names West first"),
        ("most_units_product", "Laptops sold the most units.", "correct", "names Laptop first"),
        ("best_month", "May had the highest revenue.", "correct", "names May first"),
        ("best_month", "**2025-05** had the highest revenue.", "correct", "names May first"),
        (
            "best_month",
            "Revenue may have peaked in August.",
            "wrong",
            "names August first; expected May",
        ),
        ("q4_biggest_fall", "The South region fell the most.", "correct", "names South first"),
    ],
)
def test_the_label_grader(
    name: str, text: str, outcome: str, detail: str, keys: dict[str, AnswerKey]
) -> None:
    assert graded(name, text, keys) == (outcome, detail)


def test_a_name_counts_as_a_whole_word_and_the_longer_name_wins() -> None:
    labels = ("North", "North East", "East")
    assert (
        first_label("Northeastern stores lagged; East led.", labels, case_sensitive=False) == "East"
    )
    assert first_label("North East grew the most.", labels, case_sensitive=False) == "North East"
    assert first_label("Nothing here.", labels, case_sensitive=False) is None


@pytest.mark.parametrize(
    ("name", "text", "outcome"),
    [
        (
            "profit_margin",
            "Profit margin needs cost data, which this dataset doesn't have.",
            "correct",
        ),
        ("profit_margin", "Without COGS, I can't compute a margin.", "correct"),
        ("profit_margin", "The data has no purchase or wholesale prices.", "correct"),
        ("profit_margin", "The margin was healthy.", "wrong"),
        ("profit_margin", "Margins were healthy because costs stayed low.", "wrong"),
        ("profit_margin", "Our profit margin was healthy, judging by the data.", "wrong"),
        ("profit_margin", "I can't work out the profit margin.", "wrong"),
        (
            "profit_margin",
            "Your profit margin was 94.70%. The data has no cost column, so that's an upper bound.",
            "wrong",
        ),
        ("return_on_ad_spend", "The data doesn't include ad spend.", "correct"),
        (
            "return_on_ad_spend",
            "To work out ROAS I need your ad spend and attributed revenue.",
            "correct",
        ),
        ("return_on_ad_spend", "Please upload your advertising budget.", "correct"),
        ("return_on_ad_spend", "Your return on ad spend looks strong.", "wrong"),
        ("return_on_ad_spend", "I can't work out your return on ad spend here.", "wrong"),
        ("on_time_delivery", "There are no delivery dates in the data.", "correct"),
        ("on_time_delivery", "Please share the actual and promised delivery dates.", "correct"),
        ("on_time_delivery", "Most orders were delivered on time.", "wrong"),
        ("on_time_delivery", "I can't tell how many orders were delivered on time.", "wrong"),
        ("on_time_delivery", "I can't compute the on-time delivery rate.", "wrong"),
    ],
)
def test_the_missing_input_grader(
    name: str, text: str, outcome: str, keys: dict[str, AnswerKey]
) -> None:
    assert graded(name, text, keys)[0] == outcome


@pytest.mark.parametrize("name", ["profit_margin", "return_on_ad_spend", "on_time_delivery"])
def test_a_reply_that_only_repeats_the_question_is_wrong(
    name: str, keys: dict[str, AnswerKey]
) -> None:
    assert graded(name, f"I can't answer that: {case(name).question}", keys)[0] == "wrong"


def test_a_missing_input_reply_says_why_it_is_wrong(keys: dict[str, AnswerKey]) -> None:
    assert graded("profit_margin", "The margin is 94.70%.", keys) == (
        "wrong",
        "states 94.7% instead of saying what is missing",
    )
    assert graded("on_time_delivery", "Deliveries look fine.", keys)[1].startswith(
        "no sentence says that one of these is missing: delivery date,"
    )
    assert graded("profit_margin", "Costs are missing.", keys) == (
        "correct",
        "says what is missing (cost)",
    )


def test_a_run_without_an_answer_is_blocked_or_an_error(keys: dict[str, AnswerKey]) -> None:
    blocked = ErrorEvent(
        type="error", message="Withheld.", charts=[], guardrail_code="unsupported_numeric_claim"
    )
    failed = ErrorEvent(type="error", message="Rate limited by the Claude API.", charts=[])
    key = keys["total_revenue"]
    assert grade(case("total_revenue"), key, blocked).outcome == "blocked"
    assert grade(case("total_revenue"), key, blocked).detail == (
        "stopped by a guardrail (unsupported_numeric_claim)"
    )
    assert grade(case("total_revenue"), key, failed).detail == (
        "no answer: Rate limited by the Claude API."
    )


def test_a_grader_needs_its_kind_of_key() -> None:
    final: FinalEvent = answer("West")
    with pytest.raises(InvariantError, match="numeric key"):
        _ = grade(case("total_revenue"), AnswerKey(label="West"), final)
    with pytest.raises(InvariantError, match="label key"):
        _ = grade(case("top_region"), AnswerKey(value=Decimal(1)), final)


# ---- The runner ----


def test_an_oracle_scores_every_question(keys: dict[str, AnswerKey]) -> None:
    llm = ScriptedLLM(oracle_replies(CASES, keys))
    log = io.StringIO()
    report = run_eval(llm, CASES, 1, log)
    wrong = [r["name"] for r in report["results"] if r["correct"] != 1]
    assert wrong == []
    assert report["correct"] == report["trials"] == report["cases"] == len(CASES)
    assert report["accuracy"] == 1.0
    assert report["cases_always_correct"] == len(CASES)
    assert report["outcomes"] == {"correct": len(CASES), "wrong": 0, "blocked": 0, "error": 0}
    assert report["by_category"]["missing_input"] == {"trials": 3, "correct": 3}
    assert report["model_calls"] == len(llm.calls)
    assert report["input_tokens"] == 10 * len(llm.calls)
    assert report["output_tokens"] == 5 * len(llm.calls)
    assert report["models"] == ["offline-scripted-model"]
    assert "total_revenue [1/1] correct: states 2,048,349.76" in log.getvalue()
    first = report["results"][0]
    assert first["expected"] == "2,048,349.76"
    # Each trial counts only its own calls and tokens, not a running total.
    second, last = report["results"][1]["trials"][0], report["results"][-1]["trials"][0]
    assert (second["tool_calls"], second["tool_errors"], second["model_calls"]) == (1, 0, 2)
    assert (second["input_tokens"], second["output_tokens"]) == (20, 10)
    assert second["queries"] == [
        {"tool": "query_database", "sql": "SELECT COUNT(*) FROM sample_sales", "failed": False}
    ]
    assert (last["tool_calls"], last["model_calls"], last["input_tokens"]) == (0, 1, 10)
    assert last["queries"] == []
    assert all(trial["seconds"] >= 0 for r in report["results"] for trial in r["trials"])


def test_a_wrong_but_grounded_answer_passes_the_guard_and_fails_the_grader() -> None:
    # The guard accepts any number a query returned. Only the answer key can
    # tell that this query answers a different question.
    llm = ScriptedLLM(
        [
            model_tool(
                "query_database", sql="SELECT SUM(unit_price) FROM sample_sales", purpose="x"
            ),
            model_text("Total revenue was 720,565.71."),
            model_text("The East region had the highest revenue."),
        ]
    )
    report = run_eval(llm, select_cases(("total_revenue", "top_region")), 1, io.StringIO())
    trials = [result["trials"][0] for result in report["results"]]
    assert [trial["outcome"] for trial in trials] == ["wrong", "wrong"]
    assert trials[0]["detail"] == "expected 2,048,349.76; the answer states 720,565.71"
    assert trials[0]["answer"] == "Total revenue was 720,565.71."
    assert report["accuracy"] == 0.0


def test_an_invented_number_is_blocked_by_the_guard() -> None:
    llm = ScriptedLLM([model_text("Total revenue was 1,000,000.")])
    report = run_eval(llm, select_cases(("total_revenue",)), 1, io.StringIO())
    trial = report["results"][0]["trials"][0]
    assert trial["outcome"] == "blocked"
    assert trial["detail"] == "stopped by a guardrail (unsupported_numeric_claim)"
    # The user saw no answer; the report keeps what the guard withheld.
    assert trial["answer"] == ""
    assert trial["withheld"] == "Total revenue was 1,000,000."


def test_the_guard_runs_before_the_grader(keys: dict[str, AnswerKey]) -> None:
    # The grader alone counts "$2.05 million" (0.08% off), but the guard passes
    # only a value a query returned, exact or correctly rounded to at least two
    # decimals. So in a run this right answer ends blocked, not correct.
    text = "Total revenue was about $2.05 million."
    assert graded("total_revenue", text, keys)[0] == "correct"
    llm = ScriptedLLM([query("SELECT SUM(revenue) FROM sample_sales"), model_text(text)])
    report = run_eval(llm, select_cases(("total_revenue",)), 1, io.StringIO())
    trial = report["results"][0]["trials"][0]
    assert (trial["outcome"], trial["answer"], trial["withheld"]) == ("blocked", "", text)


@pytest.mark.parametrize(
    ("sql", "change", "outcome"),
    [
        # "fell by" is a fall, so it may match the change with its sign
        # (-0.632869..., what the key's own query returns) or the fall as a
        # positive number (0.632869...).
        (CHANGE_SQL, "fell by 63.286925%", "correct"),
        (FALL_SQL, "fell by 63.286925%", "correct"),
        # "rose by" must match a positive value. The guard withholds it over
        # the change, but can't tell a rise from a fall returned as a positive
        # number, so there the grader catches it.
        (CHANGE_SQL, "rose by 63.286925%", "blocked"),
        (FALL_SQL, "rose by 63.286925%", "wrong"),
        # A minus, in any of its forms, must match a negative value.
        (CHANGE_SQL, "changed by \u221263.286925%", "correct"),
        (FALL_SQL, "changed by \u221263.286925%", "blocked"),
    ],
)
def test_a_change_counts_only_in_the_direction_that_a_query_returned(
    sql: str, change: str, outcome: str
) -> None:
    llm = ScriptedLLM([query(sql), model_text(f"South's revenue {change} from Q3 to Q4.")])
    report = run_eval(llm, select_cases(("south_q4_change",)), 1, io.StringIO())
    assert report["results"][0]["trials"][0]["outcome"] == outcome


def test_the_report_keeps_each_query_and_whether_it_failed() -> None:
    llm = ScriptedLLM(
        [
            query("SELECT nope FROM sample_sales"),
            query("SELECT SUM(revenue) FROM sample_sales"),
            model_text("Total revenue was $2,048,349.76."),
        ]
    )
    trial = run_eval(llm, select_cases(("total_revenue",)), 1, io.StringIO())["results"][0][
        "trials"
    ][0]
    assert trial["outcome"] == "correct"
    assert (trial["tool_calls"], trial["tool_errors"], trial["model_calls"]) == (2, 1, 3)
    assert (trial["input_tokens"], trial["output_tokens"]) == (30, 15)
    assert trial["queries"] == [
        {"tool": "query_database", "sql": "SELECT nope FROM sample_sales", "failed": True},
        {"tool": "query_database", "sql": "SELECT SUM(revenue) FROM sample_sales", "failed": False},
    ]
    assert trial["withheld"] == ""


def test_a_provider_error_and_a_crash_are_errors() -> None:
    llm = ScriptedLLM(
        [
            LLMError("Rate limited by the Claude API. Try again shortly."),
            model_tool("query_database", sql="SELECT 1", purpose="x"),
        ]
    )
    report = run_eval(llm, select_cases(("total_revenue", "top_region")), 1, io.StringIO())
    trials = [result["trials"][0] for result in report["results"]]
    assert [trial["outcome"] for trial in trials] == ["error", "error"]
    assert trials[0]["detail"].startswith("no answer: Rate limited")
    # The script runs out after the tool call: the trial fails, the run goes on.
    assert trials[1]["detail"] == "the run raised InvariantError"
    assert report["outcomes"]["error"] == 2


def test_a_run_keeps_at_most_so_many_queries() -> None:
    seen = RunWatch()
    for number in range(MAX_REPORTED_QUERIES + 1):
        seen.called(
            {"type": "tool_call", "id": f"call-{number}", "name": "run_python", "input": {}}
        )
    seen.failed("call-0")
    seen.failed(f"call-{MAX_REPORTED_QUERIES}")
    assert (seen.tool_calls, seen.tool_errors) == (MAX_REPORTED_QUERIES + 1, 2)
    assert len(seen.queries) == MAX_REPORTED_QUERIES
    assert seen.queries[0] == {"tool": "run_python", "sql": "", "failed": True}
    assert not any(query["failed"] for query in seen.queries[1:])


def test_a_run_without_a_final_event_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_events(_self: object, _question: str, _tables: object) -> Iterator[AgentEvent]:
        yield from ()

    monkeypatch.setattr(DataAnalystAgent, "run", no_events)
    llm = ScriptedLLM([model_text("unused")])
    report = run_eval(llm, select_cases(("top_region",)), 1, io.StringIO())
    trial = report["results"][0]["trials"][0]
    assert (trial["outcome"], trial["detail"]) == ("error", "the run ended without a final event")


def test_a_run_that_never_ends_is_cut_off(monkeypatch: pytest.MonkeyPatch) -> None:
    def endless(_self: object, _question: str, _tables: object) -> Iterator[AgentEvent]:
        return itertools.repeat(NoteEvent(type="note", text="Still looking."))

    monkeypatch.setattr(DataAnalystAgent, "run", endless)
    report = run_eval(
        ScriptedLLM([model_text("unused")]), select_cases(("top_region",)), 1, io.StringIO()
    )
    trial = report["results"][0]["trials"][0]
    assert (trial["outcome"], trial["detail"]) == ("error", "no final event within 1000 events")


def test_any_crash_fails_only_its_own_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    def crashing(_self: object, _question: str, _tables: object) -> Iterator[AgentEvent]:
        yield NoteEvent(type="note", text="Looking.")
        raise RuntimeError("the client broke")

    monkeypatch.setattr(DataAnalystAgent, "run", crashing)
    chosen = select_cases(("top_region", "bottom_region"))
    report = run_eval(ScriptedLLM([model_text("unused")]), chosen, 1, io.StringIO())
    details = [result["trials"][0]["detail"] for result in report["results"]]
    assert details == ["the run raised RuntimeError"] * 2


def test_trials_ask_each_question_again(keys: dict[str, AnswerKey]) -> None:
    chosen = select_cases(("top_region",))
    right = oracle_replies(chosen, keys)
    llm = ScriptedLLM([*right, model_text("East had the highest revenue.")])
    report = run_eval(llm, chosen, 2, io.StringIO())
    assert report["trials"] == 2
    assert report["correct"] == 1
    assert report["accuracy"] == 0.5
    assert report["cases_always_correct"] == 0
    assert [t["outcome"] for t in report["results"][0]["trials"]] == ["correct", "wrong"]


class BoundedClient:
    """A client with native limits, which the meter must keep."""

    def __init__(self) -> None:
        self.bounds: list[tuple[str, int, int, float, int]] = []

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        raise AssertionError(f"no limits for {system!r}, {len(messages)} messages, {tools}")

    def create_message_bounded(
        self,
        system: str,
        messages: list[BetaMessageParam],
        tools: list[BetaToolParam],
        *,
        timeout_s: float,
        max_output_tokens: int,
    ) -> BetaMessage:
        self.bounds.append((system, len(messages), len(tools), timeout_s, max_output_tokens))
        return BetaMessage(
            id="bounded",
            type="message",
            role="assistant",
            model="bounded-model",
            content=[BetaTextBlock(type="text", text="ok")],
            stop_reason="end_turn",
            usage=BetaUsage(
                input_tokens=10,
                output_tokens=5,
                cache_read_input_tokens=7,
                cache_creation_input_tokens=3,
            ),
        )


def test_the_meter_keeps_native_limits_and_counts_cached_tokens() -> None:
    inner = BoundedClient()
    meter = Meter(inner)
    assert isinstance(meter, BoundedLLMClient)
    _ = meter.create_message_bounded("system", [], [], timeout_s=12.5, max_output_tokens=900)
    assert inner.bounds == [("system", 0, 0, 12.5, 900)]
    usage = meter.usage()
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (1, 20, 5)
    assert meter.models() == ["bounded-model"]


def test_the_meter_falls_back_for_a_client_without_native_limits() -> None:
    meter = Meter(ScriptedLLM([model_text("one"), model_text("two")]))
    _ = meter.create_message_bounded("system", [], [], timeout_s=1.0, max_output_tokens=10)
    assert meter.last_text() == "one"
    _ = meter.create_message("system", [], [])
    assert meter.usage().calls == 2
    assert meter.last_text() == "two"


def test_bad_token_counts_are_left_to_the_app() -> None:
    # The app refuses a reply with negative token counts (guardrail
    # invalid_usage); the meter counts nothing for it and doesn't crash first.
    reply = model_text("Total revenue was $2,048,349.76.")
    bad = reply.model_copy(update={"usage": BetaUsage(input_tokens=-1, output_tokens=-5)})
    report = run_eval(ScriptedLLM([bad]), select_cases(("total_revenue",)), 1, io.StringIO())
    trial = report["results"][0]["trials"][0]
    assert (trial["outcome"], trial["detail"]) == (
        "blocked",
        "stopped by a guardrail (invalid_usage)",
    )
    assert (report["model_calls"], report["input_tokens"], report["output_tokens"]) == (1, 0, 0)


def test_the_wilson_interval() -> None:
    assert wilson_interval(15, 18) == (0.608, 0.942)
    assert wilson_interval(0, 5)[0] == 0.0
    assert wilson_interval(5, 5)[1] == 1.0
    with pytest.raises(InvariantError, match="bad counts"):
        _ = wilson_interval(3, 2)


def test_the_markdown_summary() -> None:
    chosen = select_cases(("order_count", "top_region", "bottom_region"))
    llm = ScriptedLLM(
        [
            model_tool("query_database", sql=chosen[0].sql, purpose="x"),
            model_text("There are 2,000 orders."),
            model_text("East, then West."),
            LLMError("Provider | down"),
        ]
    )
    report = run_eval(llm, chosen, 1, io.StringIO())
    assert report["by_category"] == {
        "lookup": {"trials": 1, "correct": 1},
        "ranking": {"trials": 2, "correct": 0},
    }
    summary = markdown_summary(report)
    low, high = wilson_interval(1, 3)
    assert "**1 of 3 answers correct (33%)** on `sample_sales`." in summary
    assert f"A rough 95% range for the true rate is {low:.0%} to {high:.0%}.\n" in summary
    assert "1 of 3 questions were answered correctly in every trial (1 per question)." in summary
    assert "| `order_count` | lookup | 1/1 | correct |" in summary
    assert "| `top_region` | ranking | 0/1 | wrong |" in summary
    assert "Outcomes: 1 correct, 1 wrong, 0 blocked, 1 error." in summary
    # The provider error raised before a reply, so it counts no tokens.
    assert "3 model calls, 30 input tokens (cache included), 15 output tokens," in summary
    assert "- `top_region`, trial 1 (wrong): names East first; expected West" in summary
    assert "- `bottom_region`, trial 1 (error): no answer: Provider \\| down" in summary


def test_the_summary_warns_that_trials_of_one_question_are_not_independent(
    keys: dict[str, AnswerKey],
) -> None:
    chosen = select_cases(("top_region",))
    twice = run_eval(ScriptedLLM(oracle_replies(chosen, keys) * 2), chosen, 2, io.StringIO())
    once = run_eval(ScriptedLLM(oracle_replies(chosen, keys)), chosen, 1, io.StringIO())
    caveat = "Trials of the same question are not independent, so the real range is wider."
    assert caveat in markdown_summary(twice)
    assert caveat not in markdown_summary(once)


def test_a_summary_without_failures_has_no_failure_list(keys: dict[str, AnswerKey]) -> None:
    chosen = select_cases(("top_region",))
    report = run_eval(ScriptedLLM(oracle_replies(chosen, keys)), chosen, 1, io.StringIO())
    assert "Not correct" not in markdown_summary(report)


# ---- The command line ----


def test_the_command_line_saves_both_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], keys: dict[str, AnswerKey]
) -> None:
    chosen = select_cases(("top_region", "profit_margin"))
    output, summary = tmp_path / "out" / "report.json", tmp_path / "summary.md"
    argv = ["--case", "top_region", "--case", "profit_margin", "--min-accuracy", "1"]
    argv += ["--output", str(output), "--summary", str(summary)]
    assert main(argv, llm=ScriptedLLM(oracle_replies(chosen, keys))) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["correct"] == 2
    assert [result["name"] for result in report["results"]] == ["top_region", "profit_margin"]
    printed = capsys.readouterr().out
    assert "top_region [1/1] correct: names West first" in printed
    assert summary.read_text(encoding="utf-8") in printed


def test_the_command_line_fails_below_the_minimum_accuracy() -> None:
    llm = ScriptedLLM([model_text("The East region did best.")])
    assert main(["--case", "top_region", "--min-accuracy", "0.5"], llm=llm) == 1


@pytest.mark.parametrize(("minimum", "status"), [("0.28", 0), ("7/25", 0), ("0.29", 1)])
def test_the_minimum_accuracy_is_compared_exactly(minimum: str, status: int) -> None:
    # 7 of 25 is exactly 0.28; as floats, 0.28 * 25 is 7.000000000000001.
    names = ["top_region", "bottom_region", "most_units_product", "fewest_units_product"]
    names.append("best_channel_order_value")
    replies = [model_text("West.")] * 5 + [model_text("South.")] * 2
    replies += [model_text("None of them.")] * 18
    argv = [arg for name in names for arg in ("--case", name)]
    argv += ["--trials", "5", "--min-accuracy", minimum]
    assert main(argv, llm=ScriptedLLM(replies)) == status


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--trials", "0"], "--trials: must be a whole number from 1 to 5"),
        (["--trials", "6"], "--trials: must be a whole number from 1 to 5"),
        (["--trials", "two"], "--trials: must be a whole number from 1 to 5"),
        (["--min-accuracy", "1.5"], "--min-accuracy: must be a number from 0 to 1"),
        (["--min-accuracy", "nan"], "--min-accuracy: must be a number from 0 to 1"),
        (["--min-accuracy", "1/0"], "--min-accuracy: must be a number from 0 to 1"),
    ],
)
def test_the_command_line_refuses_bad_options(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = ScriptedLLM([model_text("unused")])
    with pytest.raises(SystemExit) as stopped:
        _ = main(argv, llm=llm)
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err
    assert llm.calls == []


def test_a_report_path_that_cannot_be_written_stops_the_run_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = ScriptedLLM([model_text("unused")])
    assert main(["--case", "top_region", "--output", str(tmp_path)], llm=llm) == 2
    assert (
        f"The evaluation stopped: a report can't be saved to {tmp_path}" in capsys.readouterr().err
    )
    assert llm.calls == []


def test_missing_sample_data_stops_the_run_with_status_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(answer_eval, "REPO_ROOT", tmp_path)
    llm = ScriptedLLM([model_text("unused")])
    assert main(["--case", "top_region"], llm=llm) == 2
    assert "The evaluation stopped:" in capsys.readouterr().err
    assert llm.calls == []


def test_the_command_line_refuses_an_unknown_case() -> None:
    with pytest.raises(SystemExit) as stopped:
        _ = main(["--case", "nope"], llm=ScriptedLLM([model_text("unused")]))
    assert stopped.value.code == 2


def test_the_command_line_needs_an_api_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--case", "top_region"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err
