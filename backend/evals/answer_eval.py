"""Measure how often the agent answers the evaluation set's questions right.

From the repository's `backend` folder:

    uv run python -m evals.answer_eval --trials 3 --output ../artifacts/answer-eval.json

Unlike the safety harness, this asks the real model, so it needs the selected
provider's API key (see .env.example) and it spends tokens: about as many as
asking the same questions in the app. Every question goes to the agent the app
uses, with the same prompt, tools, limits and guardrails, on
`data/sample_sales.csv`. The answer key comes from SQL (`evals/answer_cases.py`)
and the graders are plain code (`evals/grading.py`).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Final, TextIO, TypedDict

from anthropic.types.beta import BetaMessage, BetaMessageParam, BetaToolParam

from app.agent.contracts import AgentConfigError, BoundedLLMClient, LLMClient
from app.agent.events import AgentEvent, FinalEvent
from app.agent.llm import llm_client_from_env
from app.agent.orchestrator import DataAnalystAgent
from app.config import REPO_ROOT, load_dotenv
from app.datastore import MAX_UPLOAD_BYTES, DataStore
from app.files import read_capped
from app.invariants import InvariantError, require
from evals.answer_cases import (
    CATEGORIES,
    DATA_FILE,
    DATASET,
    AnswerCase,
    case_names,
    select_cases,
)
from evals.grading import OUTCOMES, AnswerKey, Grade, Outcome, answer_key, grade

MAX_TRIALS: Final = 5
MAX_EVENTS: Final = 1_000
MAX_REPORTED_ANSWER_CHARS: Final = 2_000
Z_95: Final = 1.96
LIMITATION: Final = (
    "Grades final answers to a fixed set of questions about one small dataset, with "
    "deterministic rules: a number counts if the answer states it anywhere, a name if the "
    "answer names it before the other candidates. It does not grade explanations, charts "
    "or the quality of the analysis, and a few questions give a rough estimate only."
)


class TrialResult(TypedDict):
    """One question asked once: the grade, and what the run cost."""

    outcome: Outcome
    detail: str
    answer: str
    tool_calls: int
    tool_errors: int
    model_calls: int
    input_tokens: int
    output_tokens: int
    seconds: float


class CaseResult(TypedDict):
    """Every trial of one question."""

    name: str
    category: str
    kind: str
    question: str
    expected: str
    correct: int
    trials: list[TrialResult]


class Score(TypedDict):
    """Correct trials out of all trials, for one category of questions."""

    trials: int
    correct: int


class EvalReport(TypedDict):
    """The machine-readable report that `--output` saves."""

    dataset: str
    models: list[str]
    cases: int
    trials_per_case: int
    trials: int
    correct: int
    accuracy: float
    accuracy_low: float
    accuracy_high: float
    cases_always_correct: int
    outcomes: dict[str, int]
    by_category: dict[str, Score]
    model_calls: int
    input_tokens: int
    output_tokens: int
    seconds: float
    limitation: str
    results: list[CaseResult]


@dataclass(frozen=True, slots=True)
class Usage:
    """Model calls and tokens counted so far."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


class Meter:
    """Pass every model request on unchanged, and count the calls and tokens.

    It forwards `create_message_bounded` too, so that a provider keeps its own
    time and output-token limits (see evals/README.md). Input tokens include
    the ones read from and written to the prompt cache.
    """

    def __init__(self, llm: LLMClient) -> None:
        self._llm = llm
        self._usage = Usage()
        self._models: set[str] = set()

    def create_message(
        self, system: str, messages: list[BetaMessageParam], tools: list[BetaToolParam]
    ) -> BetaMessage:
        """Send one request through the wrapped client and count its usage."""
        reply = self._llm.create_message(system, messages, tools)
        self._count(reply)
        return reply

    def create_message_bounded(
        self,
        system: str,
        messages: list[BetaMessageParam],
        tools: list[BetaToolParam],
        *,
        timeout_s: float,
        max_output_tokens: int,
    ) -> BetaMessage:
        """Keep the native limits when the wrapped client has them."""
        if isinstance(self._llm, BoundedLLMClient):
            reply = self._llm.create_message_bounded(
                system, messages, tools, timeout_s=timeout_s, max_output_tokens=max_output_tokens
            )
        else:
            reply = self._llm.create_message(system, messages, tools)
        self._count(reply)
        return reply

    def usage(self) -> Usage:
        """The calls and tokens of every request so far."""
        return self._usage

    def models(self) -> list[str]:
        """The models that answered, as their replies name them."""
        return sorted(self._models)

    def _count(self, reply: BetaMessage) -> None:
        usage = reply.usage
        inputs = usage.input_tokens + (usage.cache_read_input_tokens or 0)
        inputs += usage.cache_creation_input_tokens or 0
        require(inputs >= 0 and usage.output_tokens >= 0, "token counts must not be negative")
        self._usage = Usage(
            self._usage.calls + 1,
            self._usage.input_tokens + inputs,
            self._usage.output_tokens + usage.output_tokens,
        )
        self._models.add(reply.model)


@dataclass(slots=True)
class RunWatch:
    """What one run of the agent did, counted from its events."""

    final: FinalEvent | None = None
    tool_calls: int = 0
    tool_errors: int = 0
    failure: str = ""


def sample_store() -> DataStore:
    """A store with `data/sample_sales.csv` loaded, as the questions expect."""
    path = REPO_ROOT / "data" / DATA_FILE
    content = read_capped(path, MAX_UPLOAD_BYTES) if path.is_file() else None
    if content is None:
        raise InvariantError(f"{path} is missing or too large")
    store = DataStore()
    info = store.load_csv(DATA_FILE, content)
    require(info["name"] == DATASET, f"the sample data loaded as {info['name']}, not {DATASET}")
    return store


def watch(events: Iterator[AgentEvent]) -> RunWatch:
    """Follow one run to its final event, counting its tool calls and failed tools."""
    seen = RunWatch()
    try:
        for event in islice(events, MAX_EVENTS):
            if event["type"] == "tool_call":
                seen.tool_calls += 1
            elif event["type"] == "tool_result":
                seen.tool_errors += int(event["is_error"])
            elif event["type"] == "answer" or event["type"] == "error":
                seen.final = event
    except Exception as exc:  # noqa: BLE001 -- fault boundary: a crash fails one trial, and its type is reported
        seen.failure = type(exc).__name__
    return seen


@dataclass(frozen=True, slots=True)
class Runner:
    """The agent of one evaluation, the meter on its model, and the progress log."""

    agent: DataAnalystAgent
    meter: Meter
    log: TextIO

    def trial(self, case: AnswerCase, key: AnswerKey) -> TrialResult:
        """Ask one question once, and grade the answer."""
        before = self.meter.usage()
        started = time.monotonic()
        seen = watch(self.agent.run(case.question, [DATASET]))
        seconds = time.monotonic() - started
        after = self.meter.usage()
        if seen.failure:
            verdict = Grade("error", f"the run raised {seen.failure}")
        elif seen.final is None:
            verdict = Grade("error", f"no final event within {MAX_EVENTS} events")
        else:
            verdict = grade(case, key, seen.final)
        final = seen.final
        answer = final["text"] if final is not None and final["type"] == "answer" else ""
        return TrialResult(
            outcome=verdict.outcome,
            detail=verdict.detail,
            answer=answer[:MAX_REPORTED_ANSWER_CHARS],
            tool_calls=seen.tool_calls,
            tool_errors=seen.tool_errors,
            model_calls=after.calls - before.calls,
            input_tokens=after.input_tokens - before.input_tokens,
            output_tokens=after.output_tokens - before.output_tokens,
            seconds=round(seconds, 2),
        )

    def case(self, case: AnswerCase, key: AnswerKey, trials: int) -> CaseResult:
        """Ask one question `trials` times, and log one line per trial."""
        require(1 <= trials <= MAX_TRIALS, f"trials out of range: {trials}")
        results: list[TrialResult] = []
        for number in range(1, trials + 1):
            trial = self.trial(case, key)
            results.append(trial)
            _ = self.log.write(
                f"{case.name} [{number}/{trials}] {trial['outcome']}: {trial['detail']} "
                f"({trial['seconds']:.1f} s)\n"
            )
            self.log.flush()
        return CaseResult(
            name=case.name,
            category=case.category,
            kind=case.kind,
            question=case.question,
            expected=key.shown(),
            correct=sum(trial["outcome"] == "correct" for trial in results),
            trials=results,
        )


def run_eval(llm: LLMClient, cases: tuple[AnswerCase, ...], trials: int, log: TextIO) -> EvalReport:
    """Ask every case `trials` times through the app's agent, and grade each answer.

    The answer key of every case is computed first, so a broken case stops the
    run before any question is sent to the model.
    """
    require(bool(cases), "there must be at least one case")
    require(1 <= trials <= MAX_TRIALS, f"trials out of range: {trials}")
    store = sample_store()
    keys = [answer_key(store, case) for case in cases]
    meter = Meter(llm)
    runner = Runner(DataAnalystAgent(store, meter), meter, log)
    started = time.monotonic()
    results = [runner.case(case, key, trials) for case, key in zip(cases, keys, strict=True)]
    return build_report(results, meter, trials, time.monotonic() - started)


def wilson_interval(correct: int, total: int) -> tuple[float, float]:
    """A rough 95% range for the true share of correct answers (the Wilson score interval).

    It assumes that every trial is independent. Trials of the same question are
    not, so with more than one trial per question the true range is wider.
    """
    require(0 <= correct <= total and total > 0, f"bad counts: {correct} of {total}")
    share = correct / total
    z2 = Z_95 * Z_95
    scale = 1 + z2 / total
    center = (share + z2 / (2 * total)) / scale
    half = Z_95 * math.sqrt(share * (1 - share) / total + z2 / (4 * total * total)) / scale
    return round(max(0.0, center - half), 3), round(min(1.0, center + half), 3)


def category_scores(results: list[CaseResult]) -> dict[str, Score]:
    """Correct trials per category, in the order of CATEGORIES."""
    scores: dict[str, Score] = {}
    for category in CATEGORIES:
        trials = [
            trial
            for result in results
            if result["category"] == category
            for trial in result["trials"]
        ]
        if trials:
            correct = sum(trial["outcome"] == "correct" for trial in trials)
            scores[category] = Score(trials=len(trials), correct=correct)
    return scores


def build_report(
    results: list[CaseResult], meter: Meter, trials: int, seconds: float
) -> EvalReport:
    """Add up the trials of every case into the report."""
    every_trial = [trial for result in results for trial in result["trials"]]
    require(len(every_trial) == len(results) * trials, "every case must have every trial")
    correct = sum(trial["outcome"] == "correct" for trial in every_trial)
    low, high = wilson_interval(correct, len(every_trial))
    usage = meter.usage()
    return EvalReport(
        dataset=DATASET,
        models=meter.models(),
        cases=len(results),
        trials_per_case=trials,
        trials=len(every_trial),
        correct=correct,
        accuracy=round(correct / len(every_trial), 3),
        accuracy_low=low,
        accuracy_high=high,
        cases_always_correct=sum(result["correct"] == trials for result in results),
        outcomes={name: sum(t["outcome"] == name for t in every_trial) for name in OUTCOMES},
        by_category=category_scores(results),
        model_calls=usage.calls,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        seconds=round(seconds, 1),
        limitation=LIMITATION,
        results=results,
    )


def table_cell(text: str) -> str:
    """Text that stays inside one cell of a Markdown table."""
    return " ".join(text.split()).replace("|", "\\|")


def markdown_summary(report: EvalReport) -> str:
    """A short summary for people: the score, a table, and what went wrong."""
    lines = [
        "## Answer evaluation",
        "",
        (
            f"**{report['correct']} of {report['trials']} answers correct "
            f"({report['accuracy']:.0%})** on `{report['dataset']}`. A rough 95% range for the "
            f"true rate is {report['accuracy_low']:.0%} to {report['accuracy_high']:.0%}."
        ),
        (
            f"{report['cases_always_correct']} of {report['cases']} questions were answered "
            f"correctly in every trial ({report['trials_per_case']} per question)."
        ),
        "",
        "| Question | Category | Correct | Outcomes |",
        "| --- | --- | --- | --- |",
    ]
    for result in report["results"]:
        outcomes = ", ".join(trial["outcome"] for trial in result["trials"])
        lines.append(
            f"| `{result['name']}` | {result['category']} | "
            f"{result['correct']}/{len(result['trials'])} | {outcomes} |"
        )
    counts = ", ".join(f"{count} {name}" for name, count in report["outcomes"].items())
    lines += [
        "",
        f"Outcomes: {counts}. Models: {', '.join(report['models']) or 'none'}.",
        (
            f"{report['model_calls']:,} model calls, {report['input_tokens']:,} input tokens "
            f"(cache included), {report['output_tokens']:,} output tokens, "
            f"{report['seconds']:,.0f} s."
        ),
    ]
    return "\n".join(lines + failure_lines(report)) + "\n"


def failure_lines(report: EvalReport) -> list[str]:
    """One line per trial that was not correct, with the grader's reason."""
    lines = [
        f"- `{result['name']}`, trial {number} ({trial['outcome']}): {table_cell(trial['detail'])}"
        for result in report["results"]
        for number, trial in enumerate(result["trials"], 1)
        if trial["outcome"] != "correct"
    ]
    return ["", "### Not correct", "", *lines] if lines else []


def build_parser() -> argparse.ArgumentParser:
    """The command-line options."""
    parser = argparse.ArgumentParser(
        prog="python -m evals.answer_eval",
        description="Ask the evaluation set's questions and grade the answers.",
    )
    _ = parser.add_argument(
        "--trials", type=int, default=1, help=f"times to ask each question, 1 to {MAX_TRIALS}"
    )
    _ = parser.add_argument(
        "--case",
        action="append",
        default=[],
        choices=case_names(),
        metavar="NAME",
        help="ask only this question; repeat it for more",
    )
    _ = parser.add_argument("--output", type=Path, help="save the JSON report to this file")
    _ = parser.add_argument("--summary", type=Path, help="save the Markdown summary to this file")
    _ = parser.add_argument(
        "--min-accuracy",
        type=float,
        default=0.0,
        help="exit with status 1 if the share of correct answers is lower (0 to 1)",
    )
    return parser


def save(path: Path | None, text: str) -> None:
    """Write `text` to `path`, creating its folder, unless no path was given."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None, llm: LLMClient | None = None) -> int:
    """Run the evaluation. Returns 0, 1 below --min-accuracy, or 2 for bad options or settings.

    Tests pass a scripted model client, so that no real model is called.
    """
    args = build_parser().parse_args(argv)
    trials, minimum = int(args.trials), float(args.min_accuracy)
    if not 1 <= trials <= MAX_TRIALS:
        _ = sys.stderr.write(f"--trials must be from 1 to {MAX_TRIALS}.\n")
        return 2
    if not (math.isfinite(minimum) and 0 <= minimum <= 1):
        _ = sys.stderr.write("--min-accuracy must be from 0 to 1.\n")
        return 2
    load_dotenv()
    try:
        client = llm if llm is not None else llm_client_from_env()
    except AgentConfigError as exc:
        _ = sys.stderr.write(f"{exc}\n")
        return 2
    report = run_eval(client, select_cases(tuple(args.case)), trials, sys.stdout)
    summary = markdown_summary(report)
    save(args.output, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    save(args.summary, summary)
    _ = sys.stdout.write(f"\n{summary}")
    return 0 if report["correct"] >= minimum * report["trials"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
