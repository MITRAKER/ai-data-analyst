"""Grade the agent's final event against the answer key of a case.

The graders are plain code, not another model: the same reply always gets the
same grade, and the tests show exactly what each grader accepts and refuses.
Numbers are read with the grounding guard's own parser (`app/agent/grounding.py`),
so "$2.05M", "2,048,349.76" and "34.4%" mean the same here as they do there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from itertools import islice, pairwise
from typing import Final, Literal

from app.agent.events import FinalEvent
from app.agent.grounding import (
    DECIMAL_PRECISION,
    MAX_NUMBER_EXPONENT,
    MAX_NUMERIC_CLAIMS,
    MAX_TOKEN_CHARS,
    NUMBER,
    PERCENT_SCALE,
    PERCENT_SUFFIX,
    answer_text,
    claim_text,
    numeric_value,
    parsed_claim,
    separate_currency,
)
from app.datastore import DataStore
from app.invariants import InvariantError, require
from evals.answer_cases import AnswerCase, without_phrases

MAX_KEY_ROWS: Final = 100
MIN_LABELS: Final = 2
NAME_AND_SCORE: Final = 2
NAME_SCORE_AND_ALIAS: Final = 3
MAX_SHOWN_NUMBERS: Final = 5
MAX_DETAIL_CHARS: Final = 300
MIN_ROUNDED_DIGITS: Final = 2
SHOWN_PLACES: Final = 4
SMALLEST_SHOWN: Final = Decimal("0.00005")
SENTENCE_BREAKS: Final = (". ", "! ", "? ", "\n")
SENTENCE_END: Final = re.compile(r"(?<=[.!?])\s+|\n+")
# A name, or one of these words, starts and ends at a letter or digit that has
# no other letter or digit next to it. Unlike \b, "_" is not part of the word,
# so "_West_" (Markdown emphasis) names West.
FALLS: Final = re.compile(
    r"(?<![^\W_])(?:fell|fall(?:s|en|ing)?|drop(?:s|ped|ping)?|decreas(?:e|ed|es|ing)"
    r"|declin(?:e|ed|es|ing)|down|lower|shrank|shrunk|shrink(?:s|ing)?|lost|below"
    r"|slid|slump(?:s|ed)?|plung(?:e|ed|es)|plummet(?:s|ed)?)(?![^\W_])",
    re.IGNORECASE,
)
RISES: Final = re.compile(
    r"(?<![^\W_])(?:rose|ris(?:e|es|en|ing)|grew|grow(?:s|n|ing|th)?|increas(?:e|ed|es|ing)"
    r"|up|higher|gain(?:s|ed)?|above|jump(?:s|ed)?|climb(?:s|ed)?|surg(?:e|ed|es))(?![^\W_])",
    re.IGNORECASE,
)
# Words that say an input is missing, or ask the user for it.
ABSENT: Final = re.compile(
    r"(?<![^\W_])(?:no|not|none|nothing|missing|without|lacks?|lacking|cannot|unable"
    r"|unavailable|absent|[a-z]+n['\u2019]t|need(?:s|ed)?|requires?|required|please|provide"
    r"|share|send|tell|upload)(?![^\W_])",
    re.IGNORECASE,
)

type Outcome = Literal["correct", "wrong", "blocked", "error"]

OUTCOMES: Final[tuple[Outcome, ...]] = ("correct", "wrong", "blocked", "error")


@dataclass(frozen=True, slots=True)
class AnswerKey:
    """The right answer to one case, found by running its query on the data.

    Attributes:
        value: For a "number" case, the right value.
        label: For a "label" case, the right name.
        labels: For a "label" case, every name the reply could give.
        aliases: For a "label" case, another way to write each name ("" for
            none), in the order of `labels`.
    """

    value: Decimal | None = None
    label: str = ""
    labels: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()

    def shown(self) -> str:
        """The right answer as the report shows it; empty for a missing-input case."""
        return self.label if self.value is None else shown_number(self.value)


@dataclass(frozen=True, slots=True)
class Claim:
    """One number stated in a reply, as written.

    Attributes:
        value: The number, with "k" or "million" applied.
        percent: A percent sign (or "percent") follows it.
        signed: It is written with a sign, such as "-63.29%".
        direction: What the words of its sentence say: -1 if something fell,
            1 if it rose, 0 if neither or both.
    """

    value: Decimal
    percent: bool
    signed: bool = False
    direction: int = 0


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
    """A value with thousands separators and at most four decimals: 2,048,349.76.

    A value too small for four decimals keeps two significant digits: 0.000031.
    """
    if value and abs(value) <= SMALLEST_SHOWN:
        return f"{value:.2g}"
    shown = f"{value:,.{SHOWN_PLACES}f}".rstrip("0").rstrip(".")
    return "0" if shown == "-0" else shown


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
    """The best name of a "label" query, every name it could have been, and their aliases.

    The query must sort every row the way the case picks (highest or lowest
    first), and the first two scores must differ, so that one name is the answer.
    """
    require(len(rows) >= MIN_LABELS, f"{case.name}: the key needs every candidate name")
    labels: list[str] = []
    scores: list[Decimal] = []
    aliases: list[str] = []
    for row in rows:
        require(
            len(row) in {NAME_AND_SCORE, NAME_SCORE_AND_ALIAS},
            f"{case.name}: each row needs a name and a score (and may add another way to write "
            "the name)",
        )
        label, score = row[0], numeric_value(row[1])
        alias = row[2] if len(row) == NAME_SCORE_AND_ALIAS else ""
        if not isinstance(label, str) or not label.strip() or score is None:
            raise InvariantError(f"{case.name}: each row needs a name and a numeric score")
        if not isinstance(alias, str):
            raise InvariantError(f"{case.name}: another way to write a name must be text")
        labels.append(label)
        scores.append(score)
        aliases.append(alias.strip())
    require(len(set(labels)) == len(labels), f"{case.name}: each name must appear once")
    if case.pick == "highest":
        in_order = all(score >= after for score, after in pairwise(scores))
    else:
        in_order = all(score <= after for score, after in pairwise(scores))
    require(in_order, f"{case.name}: the query must sort the names {case.pick} first")
    require(
        scores[1] != scores[0], f"{case.name}: the top two names tie, so there is no one answer"
    )
    return AnswerKey(label=labels[0], labels=tuple(labels), aliases=tuple(aliases))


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


def sentence_at(text: str, start: int, end: int) -> str:
    """The sentence of `text` that holds the characters from `start` to `end`."""
    begin = max(text.rfind(mark, 0, start) for mark in SENTENCE_BREAKS) + 1
    stops = [found for mark in SENTENCE_BREAKS if (found := text.find(mark, end)) >= 0]
    return text[begin : min(stops, default=len(text))]


def worded_direction(sentence: str) -> int:
    """-1 if the sentence says something fell, 1 if it rose, 0 if it says neither or both."""
    falls = FALLS.search(sentence) is not None
    rises = RISES.search(sentence) is not None
    if falls == rises:
        return 0
    return -1 if falls else 1


def numeric_claims(text: str) -> tuple[Claim, ...]:
    """Every number that a reply states, read the way the grounding guard reads them.

    The text goes through the guard's own steps: the numbers of numbered lists
    and ISO dates are not claims, signs are read where the guard reads them
    (the Unicode minus sign and "-$5" are negative), and currency codes are
    split from their digits ("USD100" is 100).
    """
    normalized = separate_currency(claim_text(answer_text(text)))
    claims: list[Claim] = []
    for match in islice(NUMBER.finditer(normalized), MAX_NUMERIC_CLAIMS):
        suffix = normalized[match.end() :]
        try:
            value = parsed_claim(match, suffix)
        except DecimalException:
            continue
        if len(match.group()) <= MAX_TOKEN_CHARS and abs(value.adjusted()) <= MAX_NUMBER_EXPONENT:
            claims.append(
                Claim(
                    value,
                    percent=PERCENT_SUFFIX.match(suffix) is not None,
                    signed=match.group("value")[0] in "+-",
                    direction=worded_direction(sentence_at(normalized, *match.span())),
                )
            )
    return tuple(claims)


def stated(claim: Claim, case: AnswerCase) -> tuple[Decimal, int]:
    """The value a claim states, and how many decimals it was written with.

    A percent states a fraction: "34.4%" is 0.344, written with three decimals.
    A change without a sign takes the direction of its sentence, when the case
    asks for that.
    """
    exponent = claim.value.as_tuple().exponent
    places = -exponent if isinstance(exponent, int) else 0
    value = claim.value
    if claim.percent:
        value, places = value / PERCENT_SCALE, places + 2
    if case.sign_from_words and not claim.signed and claim.direction:
        value = abs(value) * claim.direction
    return value, places


def rounds_to(truth: Decimal, value: Decimal, places: int) -> bool:
    """True if `value` is `truth` rounded half up to `places` decimals.

    The rounding must keep at least two significant digits, so "0%" doesn't
    count for 0.4%, but "34%" counts for 0.33762.
    """
    if places < MIN_ROUNDED_DIGITS - 1 - truth.adjusted():
        return False
    try:
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            return truth.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) == value
    except DecimalException:
        return False


def matches(claim: Claim, truth: Decimal, case: AnswerCase) -> bool:
    """True if the claim is the right value: within the case's tolerance, or correctly rounded."""
    value, places = stated(claim, case)
    tolerance = Decimal(str(case.tolerance))
    if abs(value - truth) <= tolerance * abs(truth):
        return True
    return rounds_to(truth, value, places)


def grade_number(case: AnswerCase, key: AnswerKey, text: str) -> Grade:
    """Correct if the reply states the right value anywhere."""
    truth = key.value
    if truth is None:
        raise InvariantError(f"{case.name}: a number case needs a numeric key")
    claims = numeric_claims(text)
    if any(matches(claim, truth, case) for claim in claims):
        return Grade("correct", f"states {shown_number(truth)}")
    shown = ", ".join(
        shown_number(claim.value) + ("%" if claim.percent else "")
        for claim in claims[:MAX_SHOWN_NUMBERS]
    )
    detail = f"expected {shown_number(truth)}; the answer states {shown or 'no number'}"
    return Grade("wrong", detail[:MAX_DETAIL_CHARS])


def name_pattern(name: str) -> str:
    """A name as a whole word, also in the plural: "laptops" names Laptop."""
    return rf"(?<![^\W_]){re.escape(name)}(?:e?s)?(?![^\W_])"


def first_label(
    text: str,
    labels: tuple[str, ...],
    *,
    case_sensitive: bool,
    aliases: tuple[str, ...] = (),
) -> str | None:
    """The candidate name that a reply mentions first, or None if it names none.

    A name can also be written its other way ("2025-05" for May). When two
    names start at the same place, the longer one counts.
    """
    flags = 0 if case_sensitive else re.IGNORECASE
    best: tuple[int, int, str] | None = None
    for index, label in enumerate(labels):
        alias = aliases[index] if index < len(aliases) else ""
        for written in (label, alias) if alias else (label,):
            found = re.search(name_pattern(written), text, flags)
            if found is None:
                continue
            start = found.start()
            if best is None or start < best[0] or (start == best[0] and len(written) > best[1]):
                best = (start, len(written), label)
    return None if best is None else best[2]


def grade_label(case: AnswerCase, key: AnswerKey, text: str) -> Grade:
    """Correct if the first candidate name in the reply is the right one."""
    require(bool(key.labels) and key.label in key.labels, f"{case.name}: a label key is needed")
    named = first_label(text, key.labels, case_sensitive=case.case_sensitive, aliases=key.aliases)
    if named == key.label:
        return Grade("correct", f"names {named} first")
    if named is None:
        return Grade(
            "wrong", f"names none of the {len(key.labels)} candidates; expected {key.label}"
        )
    return Grade("wrong", f"names {named} first; expected {key.label}"[:MAX_DETAIL_CHARS])


def sentences(text: str) -> list[str]:
    """The sentences and lines of a reply."""
    return [part for part in SENTENCE_END.split(text) if part.strip()]


def grade_missing(case: AnswerCase, text: str) -> Grade:
    """Correct if one sentence says that an input is missing, or asks for it, and names it.

    The input must be named with one of the case's words, and the question's
    own name for the metric doesn't count, so "I can't work out your return on
    ad spend" is wrong. A reply that states a percentage is wrong too: it gives
    a stand-in figure, such as a margin worked out without costs. The grounding
    guard only withholds numbers that no query returned, so a stand-in computed
    by a query gets this far.
    """
    percents = [claim for claim in numeric_claims(text) if claim.percent]
    if percents:
        shown = shown_number(percents[0].value)
        return Grade("wrong", f"states {shown}% instead of saying what is missing")
    for sentence in sentences(without_phrases(text, case.metric)):
        used = next((word for word in case.words if word.casefold() in sentence), None)
        if used is not None and ABSENT.search(sentence) is not None:
            return Grade("correct", f"says what is missing ({used})")
    detail = f"no sentence says that one of these is missing: {', '.join(case.words)}"
    return Grade("wrong", detail[:MAX_DETAIL_CHARS])
