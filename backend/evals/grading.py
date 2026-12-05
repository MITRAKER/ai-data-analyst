"""Grade the agent's final event against the answer key of a case.

The graders are plain code, not another model: the same reply always gets the
same grade, and the tests show exactly what each grader accepts and refuses.
Numbers are read with the grounding guard's own parser (`app/agent/grounding.py`),
so "$2.05M", "2,048,349.76" and "34.4%" mean the same here as they do there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from itertools import islice
from typing import Final, Literal

from app.agent.events import FinalEvent
from app.agent.grounding import (
    ISO_DATE,
    LIST_MARKER,
    MAX_NUMBER_EXPONENT,
    MAX_NUMERIC_CLAIMS,
    MAX_TOKEN_CHARS,
    NUMBER,
    NUMERIC_UNDERSCORE,
    PERCENT_SCALE,
    PERCENT_SUFFIX,
    numeric_value,
    parsed_claim,
    separate_currency,
)
from app.datastore import DataStore
from app.invariants import InvariantError, require
from evals.answer_cases import AnswerCase

MAX_KEY_ROWS: Final = 100
MIN_LABELS: Final = 2
MAX_SHOWN_NUMBERS: Final = 5
MAX_DETAIL_CHARS: Final = 300
LABEL_COLUMNS: Final = 2

type Outcome = Literal["correct", "wrong", "blocked", "error"]

OUTCOMES: Final[tuple[Outcome, ...]] = ("correct", "wrong", "blocked", "error")


@dataclass(frozen=True, slots=True)
class AnswerKey:
    """The right answer to one case, found by running its query on the data.

    Attributes:
        value: For a "number" case, the right value.
        label: For a "label" case, the right name.
        labels: For a "label" case, every name the reply could give.
    """

    value: Decimal | None = None
    label: str = ""
    labels: tuple[str, ...] = ()

    def shown(self) -> str:
        """The right answer as the report shows it; empty for a missing-input case."""
        return self.label if self.value is None else shown_number(self.value)


@dataclass(frozen=True, slots=True)
class Claim:
    """One number stated in a reply, and whether a percent sign follows it."""

    value: Decimal
    percent: bool


@dataclass(frozen=True, slots=True)
class Grade:
    """The verdict on one reply, with a short reason a person can check.

    Outcomes: "correct" and "wrong" grade an answer; "blocked" means a
    guardrail stopped the run or withheld its answer; "error" means the run
    ended without an answer for another reason, such as a provider error.
    """

    outcome: Outcome
    detail: str


def shown_number(value: Decimal) -> str:
    """A value with thousands separators and at most four decimals: 2,048,349.76."""
    if value == value.to_integral_value():
        return f"{value:,.0f}"
    return f"{value:,.4f}".rstrip("0")


def answer_key(store: DataStore, case: AnswerCase) -> AnswerKey:
    """Run the case's query on the data, and check that it gives one clear answer.

    A missing-input case has no query, so its key is empty.

    Raises:
        InvariantError: If the query doesn't give one clear answer. That is a
            mistake in the evaluation set, so it stops the run before any
            question is sent to the model.
    """
    if case.kind == "missing":
        return AnswerKey()
    result = store.run_query(case.sql, MAX_KEY_ROWS)
    require(not result["truncated"], f"{case.name}: the answer key returned too many rows")
    if case.kind == "number":
        return number_key(case, result["rows"])
    return label_key(case, result["rows"])


def number_key(case: AnswerCase, rows: list[list[object]]) -> AnswerKey:
    """The one numeric value that a "number" query returned."""
    require(len(rows) == 1 and len(rows[0]) == 1, f"{case.name}: the key must be one value")
    value = numeric_value(rows[0][0])
    if value is None:
        raise InvariantError(f"{case.name}: the key must be a finite number")
    return AnswerKey(value=value)


def label_key(case: AnswerCase, rows: list[list[object]]) -> AnswerKey:
    """The best name of a "label" query, and every name it could have been."""
    require(len(rows) >= MIN_LABELS, f"{case.name}: the key needs every candidate name")
    labels: list[str] = []
    scores: list[Decimal] = []
    for row in rows:
        require(len(row) == LABEL_COLUMNS, f"{case.name}: each row needs a name and a score")
        label, score = row[0], numeric_value(row[1])
        if not isinstance(label, str) or not label.strip() or score is None:
            raise InvariantError(f"{case.name}: each row needs a name and a numeric score")
        labels.append(label)
        scores.append(score)
    require(len(set(labels)) == len(labels), f"{case.name}: each name must appear once")
    best = scores[0]
    require(
        all(score <= best for score in scores) or all(score >= best for score in scores),
        f"{case.name}: the query must sort the names best first",
    )
    require(scores[1] != best, f"{case.name}: the top two names tie, so there is no one answer")
    return AnswerKey(label=labels[0], labels=tuple(labels))


def grade(case: AnswerCase, key: AnswerKey, final: FinalEvent) -> Grade:
    """Grade the last event of one run."""
    if final["type"] == "error":
        code = final.get("guardrail_code")
        if code:
            return Grade("blocked", f"stopped by a guardrail ({code})")
        return Grade("error", f"no answer: {final['message']}"[:MAX_DETAIL_CHARS])
    if case.kind == "number":
        return grade_number(case, key, final["text"])
    if case.kind == "label":
        return grade_label(case, key, final["text"])
    return grade_missing(case, final["text"])


def numeric_claims(text: str) -> tuple[Claim, ...]:
    """Every number that a reply states, read the way the grounding guard reads them.

    ISO dates and the numbers of numbered lists are not claims, and currency
    codes are split from their digits ("USD100" is 100).
    """
    normalized = NUMERIC_UNDERSCORE.sub("", LIST_MARKER.sub("", ISO_DATE.sub("", text)))
    normalized = separate_currency(normalized)
    claims: list[Claim] = []
    for match in islice(NUMBER.finditer(normalized), MAX_NUMERIC_CLAIMS):
        suffix = normalized[match.end() :]
        try:
            value = parsed_claim(match, suffix)
        except DecimalException:
            continue
        if len(match.group()) <= MAX_TOKEN_CHARS and abs(value.adjusted()) <= MAX_NUMBER_EXPONENT:
            claims.append(Claim(value, PERCENT_SUFFIX.match(suffix) is not None))
    return tuple(claims)


def matches(claim: Claim, truth: Decimal, case: AnswerCase) -> bool:
    """True if the claim is the right value, within the case's tolerance.

    "34.4%" also counts as 0.344, the way a share is usually written.
    """
    tolerance = Decimal(str(case.tolerance))
    expected = abs(truth) if case.signless else truth
    candidates = (claim.value, claim.value / PERCENT_SCALE) if claim.percent else (claim.value,)
    for candidate in candidates:
        found = abs(candidate) if case.signless else candidate
        if abs(found - expected) <= tolerance * abs(expected):
            return True
    return False


def grade_number(case: AnswerCase, key: AnswerKey, text: str) -> Grade:
    """Correct if the reply states the right value anywhere."""
    truth = key.value
    if truth is None:
        raise InvariantError(f"{case.name}: a number case needs a numeric key")
    claims = numeric_claims(text)
    if any(matches(claim, truth, case) for claim in claims):
        return Grade("correct", f"states {shown_number(truth)}")
    stated = ", ".join(
        shown_number(claim.value) + ("%" if claim.percent else "")
        for claim in claims[:MAX_SHOWN_NUMBERS]
    )
    detail = f"expected {shown_number(truth)}; the answer states {stated or 'no number'}"
    return Grade("wrong", detail[:MAX_DETAIL_CHARS])


def first_label(text: str, labels: tuple[str, ...], *, case_sensitive: bool) -> str | None:
    """The candidate name that a reply mentions first, or None if it names none.

    A name counts as a whole word, also in the plural: "laptops" names Laptop.
    When two names start at the same place, the longer one counts.
    """
    flags = 0 if case_sensitive else re.IGNORECASE
    best: tuple[int, str] | None = None
    for label in labels:
        found = re.search(rf"(?<!\w){re.escape(label)}(?:e?s)?(?!\w)", text, flags)
        if found is None:
            continue
        start = found.start()
        if best is None or start < best[0] or (start == best[0] and len(label) > len(best[1])):
            best = (start, label)
    return None if best is None else best[1]


def grade_label(case: AnswerCase, key: AnswerKey, text: str) -> Grade:
    """Correct if the first candidate name in the reply is the right one."""
    require(bool(key.labels) and key.label in key.labels, f"{case.name}: a label key is needed")
    named = first_label(text, key.labels, case_sensitive=case.case_sensitive)
    if named == key.label:
        return Grade("correct", f"names {named} first")
    if named is None:
        return Grade(
            "wrong", f"names none of the {len(key.labels)} candidates; expected {key.label}"
        )
    return Grade("wrong", f"names {named} first; expected {key.label}"[:MAX_DETAIL_CHARS])


def grade_missing(case: AnswerCase, text: str) -> Grade:
    """Correct if the reply explains what is missing, using one of the case's words.

    An invented number never gets this far: the grounding guard withholds an
    answer whose numbers no query returned, so the run ends "blocked".
    """
    lowered = text.casefold()
    used = [word for word in case.words if word.casefold() in lowered]
    if used:
        return Grade("correct", f"explains what is missing ({used[0]})")
    return Grade("wrong", f"mentions none of: {', '.join(case.words)}"[:MAX_DETAIL_CHARS])
