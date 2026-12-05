"""The evaluation set: its answer key, its graders and its runner, with scripted replies.

No test here calls a real model. A scripted "oracle" that answers every question
with the answer key must score 100%, and wrong but grounded answers must fail:
that is how we test the test.
"""

from __future__ import annotations

import io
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
from app.agent.events import AnswerEvent, ErrorEvent, FinalEvent
from app.agent.llm import LLMError
from app.agent.orchestrator import DataAnalystAgent
from app.invariants import InvariantError
from evals import answer_eval, grading
from evals.answer_cases import CASES, CATEGORIES, AnswerCase, case_names, select_cases
from evals.answer_eval import (
    Meter,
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
    shown_number,
)
from evals.scripted import ScriptedLLM, model_reply, model_text, model_tool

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
    "partner_share": "0.344",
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


def test_a_missing_input_case_needs_words() -> None:
    with pytest.raises(InvariantError, match="needs at least one"):
        _ = AnswerCase("margin", "missing_input", "What was the margin?", "missing")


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


@pytest.mark.parametrize(
    ("kind", "sql", "message"),
    [
        ("number", "SELECT region FROM sample_sales GROUP BY region", "one value"),
        ("number", "SELECT 'many'", "finite number"),
        ("label", "SELECT 'only one', 1", "every candidate"),
        ("label", "SELECT region FROM sample_sales GROUP BY region", "a name and a score"),
        ("label", "SELECT region, 'x' FROM sample_sales GROUP BY region", "numeric score"),
        ("label", "SELECT 'same', 1 UNION ALL SELECT 'same', 0", "appear once"),
        (
            "label",
            "SELECT region, SUM(revenue) FROM sample_sales GROUP BY region ORDER BY region",
            "best first",
        ),
        ("label", "SELECT region, 1 FROM sample_sales GROUP BY region", "tie"),
    ],
)
def test_a_broken_answer_key_is_refused(kind: str, sql: str, message: str) -> None:
    broken = AnswerCase("broken", "lookup", "Anything?", kind, sql)  # type: ignore[arg-type]  # str for the kind on purpose
    with pytest.raises(InvariantError, match=message):
        _ = answer_key(sample_store(), broken)


def test_an_answer_key_with_too_many_rows_is_refused() -> None:
    broken = AnswerCase(
        "broken", "ranking", "Which order?", "label", "SELECT order_id, revenue FROM sample_sales"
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
        Claim(Decimal("2050000.00"), percent=False),
        Claim(Decimal("3.5"), percent=True),
        Claim(Decimal(100), percent=False),
        Claim(Decimal(9990), percent=False),
    )


def test_numbers_out_of_range_are_not_claims() -> None:
    assert numeric_claims(f"{'9' * 70} and 1e999 and 5") == (Claim(Decimal(5), percent=False),)


def test_a_number_that_cannot_be_read_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(_match: object, _suffix: str) -> Decimal:
        raise InvalidOperation

    monkeypatch.setattr(grading, "parsed_claim", unreadable)
    assert numeric_claims("Revenue was 5.") == ()


def test_shown_number() -> None:
    assert shown_number(Decimal("2048349.7600000007")) == "2,048,349.76"
    assert shown_number(Decimal("5915.0")) == "5,915"
    assert shown_number(Decimal("-0.63286")) == "-0.6329"


@pytest.mark.parametrize(
    ("name", "text", "outcome"),
    [
        ("total_revenue", "Total revenue was $2,048,349.76.", "correct"),
        ("total_revenue", "Total revenue was about $2.05 million.", "correct"),
        ("total_revenue", "Total revenue was about $2.1 million.", "wrong"),
        ("order_count", "There are 2,000 orders.", "correct"),
        ("order_count", "There are 1,999 orders.", "wrong"),
        ("units_sold", "In 2025, 5,915 units were sold.", "correct"),
        ("partner_share", "Partner brought in 34.4% of revenue.", "correct"),
        ("partner_share", "Partner brought in about 34%.", "correct"),
        ("partner_share", "Partner brought in 35%.", "wrong"),
        ("partner_share", "Partner's share was 0.344.", "correct"),
        ("partner_share", "Partner's share was -34.4%.", "wrong"),
        ("south_q4_change", "South's revenue fell by 63.3%.", "correct"),
        ("south_q4_change", "South's revenue changed by -63.29%.", "correct"),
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
        ("most_units_product", "Laptops sold the most units.", "correct", "names Laptop first"),
        ("best_month", "May had the highest revenue.", "correct", "names May first"),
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
    ("text", "outcome"),
    [
        ("Profit margin needs cost data, which this dataset doesn't have.", "correct"),
        ("Without COGS, I can't compute a margin.", "correct"),
        ("The margin was healthy.", "wrong"),
    ],
)
def test_the_missing_input_grader(text: str, outcome: str, keys: dict[str, AnswerKey]) -> None:
    assert graded("profit_margin", text, keys)[0] == outcome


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
    assert first["trials"][0]["tool_calls"] == 1
    assert first["trials"][0]["model_calls"] == 2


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
    assert trial["answer"] == ""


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


def test_a_run_without_a_final_event_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_events(_self: object, _question: str, _tables: object) -> Iterator[object]:
        yield from ()

    monkeypatch.setattr(DataAnalystAgent, "run", no_events)
    llm = ScriptedLLM([model_text("unused")])
    report = run_eval(llm, select_cases(("top_region",)), 1, io.StringIO())
    trial = report["results"][0]["trials"][0]
    assert (trial["outcome"], trial["detail"]) == ("error", "no final event within 1000 events")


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
    _ = meter.create_message("system", [], [])
    assert meter.usage().calls == 2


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
    summary = markdown_summary(run_eval(llm, chosen, 1, io.StringIO()))
    assert "**1 of 3 answers correct (33%)** on `sample_sales`." in summary
    assert "| `order_count` | lookup | 1/1 | correct |" in summary
    assert "| `top_region` | ranking | 0/1 | wrong |" in summary
    assert "Outcomes: 1 correct, 1 wrong, 0 blocked, 1 error." in summary
    assert "- `top_region`, trial 1 (wrong): names East first; expected West" in summary
    assert "- `bottom_region`, trial 1 (error): no answer: Provider \\| down" in summary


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


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--trials", "0"], "--trials must be from 1 to 5."),
        (["--trials", "6"], "--trials must be from 1 to 5."),
        (["--min-accuracy", "1.5"], "--min-accuracy must be from 0 to 1."),
        (["--min-accuracy", "nan"], "--min-accuracy must be from 0 to 1."),
    ],
)
def test_the_command_line_refuses_bad_options(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    llm = ScriptedLLM([model_text("unused")])
    assert main(argv, llm=llm) == 2
    assert capsys.readouterr().err == f"{message}\n"
    assert llm.calls == []


def test_the_command_line_refuses_an_unknown_case() -> None:
    with pytest.raises(SystemExit) as stopped:
        _ = main(["--case", "nope"], llm=ScriptedLLM([model_text("unused")]))
    assert stopped.value.code == 2


def test_the_command_line_needs_an_api_key(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--case", "top_region"]) == 2
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err
