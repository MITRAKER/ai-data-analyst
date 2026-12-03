"""Bounded numerical provenance checks against successful executed evidence.

This checks consistency with observed results, not whether SQL answered the
right business question. Printed Python text and arbitrary string cells are
not independent numerical evidence.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation, localcontext
from itertools import islice
from typing import Final

from app.sql_filters import NumericFilter

MAX_ANSWER_CHARS: Final = 20_000
MAX_NUMERIC_CLAIMS: Final = 200
MAX_EVIDENCE_CELLS: Final = 20_000
MAX_TOKEN_CHARS: Final = 64
MIN_ROUNDING_PLACES: Final = 2
DECIMAL_PRECISION: Final = 64
MAX_NUMBER_EXPONENT: Final = 30
MAX_FILTER_MENTIONS: Final = 32
NUMERICAL_TOLERANCE: Final = Decimal("0.000001")
PERCENT_SCALE: Final = Decimal(100)
NUMBER: Final = re.compile(
    r"(?<![\w.])(?P<value>[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    r"(?:[eE][+-]?\d+)?)(?P<scale>[kKmMbB])?(?![\w])"
)
CURRENCIES: Final = "USD|EUR|GBP|CAD|AUD|NZD|JPY|INR|BDT|CHF|CNY|HKD|SGD|AED|SAR|KRW"
CURRENCY_ADJACENCY: Final = re.compile(
    rf"\b(?:{CURRENCIES})(?=[+-]?(?:\d|\.\d))|(?<=\d)(?:{CURRENCIES})\b", re.IGNORECASE
)
NUMERIC_UNDERSCORE: Final = re.compile(r"(?<=\d)_(?=\d)")
WORD_SCALE: Final = re.compile(r"^\s*(thousand|million|billion)\b", re.IGNORECASE)
PERCENT_SUFFIX: Final = re.compile(r"^\s*(?:%|percent\b)", re.IGNORECASE)
SCALES: Final = (
    ("k", Decimal(1000)),
    ("thousand", Decimal(1000)),
    ("m", Decimal(1_000_000)),
    ("million", Decimal(1_000_000)),
    ("b", Decimal(1_000_000_000)),
    ("billion", Decimal(1_000_000_000)),
)
ISO_DATE: Final = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
DATE_VALUE: Final = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[\d:.+Z-]+)?")
LIST_MARKER: Final = re.compile(r"(?m)^\s*(?:[-*]\s*)?\d+[.)]\s+")
NONFINITE: Final = re.compile(r"\b(?:NaN|Infinity|Inf)\b", re.IGNORECASE)
FILTER_TEXT: Final = re.compile(
    r"\b(?P<column>[a-z_][a-z0-9_]{0,62})`?(?:\s+(?:of|is|was))?\s*"
    r"(?P<operator>>=|<=|!=|<>|≥|≤|>|<|=|\bat\s+least\b|\bat\s+most\b|"
    r"\b(?:greater|more|less|fewer)\s+than\b|\bequal\s+to\b)\s*"
    r"(?P<value>[-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?![\w]|[.,]\d)",
    re.IGNORECASE,
)
FILTER_CURRENCY_SUFFIX: Final = re.compile(rf"^\s*(?:{CURRENCIES})\b", re.IGNORECASE)
FILTER_OPERATORS: Final = (
    ("at least", ">="),
    ("≥", ">="),
    ("at most", "<="),
    ("≤", "<="),
    ("greater than", ">"),
    ("more than", ">"),
    ("less than", "<"),
    ("fewer than", "<"),
    ("equal to", "="),
    ("<>", "!="),
)


@dataclass(frozen=True, slots=True)
class GroundingDecision:
    """A safe verdict; unsupported model text is never echoed in its message."""

    ok: bool
    code: str = "grounded"
    message: str = ""


def blocked(code: str, message: str) -> GroundingDecision:
    """Create a denied final-answer verdict."""
    return GroundingDecision(False, code, message)


def numeric_value(value: object) -> Decimal | None:
    """Accept finite typed numbers, never numbers embedded in strings or booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        found = Decimal(str(value))
    except InvalidOperation:
        return None
    return found if found.is_finite() else None


def matching_number(claim: Decimal, observed: Decimal) -> bool:
    """Allow tiny serialization noise and correctly rounded decimal displays."""
    try:
        with localcontext() as context:
            context.prec = DECIMAL_PRECISION
            if abs(claim - observed) <= NUMERICAL_TOLERANCE:
                return True
            exponent = claim.as_tuple().exponent
            if not isinstance(exponent, int):
                return False
            places = -exponent
            return (
                places >= MIN_ROUNDING_PLACES
                and observed.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP) == claim
            )
    except DecimalException:
        return False


def parsed_claim(match: re.Match[str], suffix: str) -> Decimal:
    """Normalize conventional numeric abbreviations without treating them as text."""
    value = Decimal(match.group("value").replace(",", ""))
    if abs(value.adjusted()) > MAX_NUMBER_EXPONENT:
        return value
    scale = (match.group("scale") or "").lower()
    word = WORD_SCALE.match(suffix)
    if not scale and word is not None:
        scale = word.group(1).lower()
    with localcontext() as context:
        context.prec = DECIMAL_PRECISION
        for label, multiplier in SCALES:
            if scale == label:
                value *= multiplier
                break
    return value


def filter_operator(text: str) -> str:
    """Normalize familiar comparison phrases to the SQL operator."""
    operator = " ".join(text.lower().split())
    for spelling, canonical in FILTER_OPERATORS:
        if operator == spelling:
            return canonical
    return operator


def filter_mentions(text: str) -> dict[tuple[int, int], NumericFilter]:
    """Find plain numeric comparisons and retain each cutoff's exact text span."""
    if len(text) > MAX_ANSWER_CHARS:
        return {}
    mentions: dict[tuple[int, int], NumericFilter] = {}
    for match in islice(FILTER_TEXT.finditer(text), MAX_FILTER_MENTIONS):
        token = match.group("value")
        suffix = text[match.end() :]
        if (
            len(token) > MAX_TOKEN_CHARS
            or PERCENT_SUFFIX.match(suffix)
            or WORD_SCALE.match(suffix)
            or FILTER_CURRENCY_SUFFIX.match(suffix)
        ):
            continue
        mentions[match.span("value")] = NumericFilter(
            match.group("column").casefold(),
            filter_operator(match.group("operator")),
            Decimal(token.replace(",", "")),
        )
    return mentions


def separate_currency(text: str) -> str:
    """Separate currency codes without moving numeric text spans."""
    chars = list(text)
    for match in CURRENCY_ADJACENCY.finditer(text):
        chars[match.start() : match.end()] = " " * len(match.group())
    return "".join(chars)


@dataclass(slots=True)
class EvidenceLedger:
    """Per-run bounded facts from selected schema and successful SQL payloads."""

    numbers: set[Decimal] = field(default_factory=set)
    dates: set[str] = field(default_factory=set)
    cells: int = 0
    overflow: bool = False
    truncated: bool = False
    requested_filters: frozenset[NumericFilter] = frozenset()
    verified_filters: set[NumericFilter] = field(default_factory=set)

    def observe_value(self, value: object) -> None:
        """Record one typed cell within the evidence bound."""
        self.cells += 1
        if self.cells > MAX_EVIDENCE_CELLS:
            self.overflow = True
            return
        found = numeric_value(value)
        if found is not None:
            self.numbers.add(found)
        elif isinstance(value, str) and DATE_VALUE.fullmatch(value):
            self._observe_date(value)

    def _observe_date(self, value: str) -> None:
        """Recognize only a complete ISO date, not arbitrary uploaded text."""
        try:
            parsed = date.fromisoformat(value[:10])
        except ValueError:
            return
        self.dates.add(parsed.isoformat())
        self.numbers.update(Decimal(n) for n in (parsed.year, parsed.month, parsed.day))

    def observe_schema(self, info: Mapping[str, object]) -> None:
        """Trust row-count metadata/dates, never infer metrics from preview values."""
        self.observe_value(info.get("row_count"))
        sample = info.get("sample")
        if isinstance(sample, list):
            for row in sample[:MAX_EVIDENCE_CELLS]:
                if isinstance(row, list):
                    for value in row[:MAX_EVIDENCE_CELLS]:
                        if isinstance(value, str) and DATE_VALUE.fullmatch(value):
                            self.observe_value(value)

    def _observe_row(self, row: list[object]) -> None:
        """Record a bounded result row without parsing string instructions."""
        for value in row[:MAX_EVIDENCE_CELLS]:
            self.observe_value(value)
            if self.overflow:
                break

    def observe_result(
        self,
        display: Mapping[str, object],
        *,
        is_error: bool,
        filters: tuple[NumericFilter, ...] = (),
    ) -> None:
        """Accept successful structured SQL results; ignore stdout/error strings."""
        if is_error:
            return
        payload = display.get("result")
        if not isinstance(payload, dict):
            return
        self.truncated = self.truncated or payload.get("truncated") is True
        rows = payload.get("rows")
        if isinstance(rows, list):
            self.verified_filters.update(self.requested_filters.intersection(filters))
            self.observe_value(len(rows))
            for row in rows[:MAX_EVIDENCE_CELLS]:
                if isinstance(row, list):
                    self._observe_row(row)
                if self.overflow:
                    break

    def supports(self, claim: Decimal, *, percent: bool) -> bool:
        """A percent can display a computed fraction, but an arbitrary scalar cannot."""
        candidates = (claim, claim / PERCENT_SCALE) if percent else (claim,)
        return any(
            matching_number(candidate, observed)
            for candidate in candidates
            for observed in self.numbers
        )

    def check(self, text: str) -> GroundingDecision:
        """Withhold unsupported numerical/date claims before emitting an answer."""
        if not text.strip():
            return blocked("empty_answer", "No verifiable answer was produced.")
        if len(text) > MAX_ANSWER_CHARS or self.overflow:
            return blocked("evidence_limit", "The answer exceeds the verifiable evidence limit.")
        if NONFINITE.search(text):
            return blocked("nonfinite_claim", "The answer contains an unverifiable numeric value.")
        if any(match.group() not in self.dates for match in ISO_DATE.finditer(text)):
            return blocked(
                "unsupported_date", "The answer includes a date not verified by results."
            )
        normalized = NUMERIC_UNDERSCORE.sub("", LIST_MARKER.sub("", ISO_DATE.sub("", text)))
        allowed_spans = (
            {
                span
                for span, mention in filter_mentions(normalized).items()
                if mention in self.verified_filters
            }
            if self.verified_filters
            else set()
        )
        # Keep indices aligned with the filter spans when separating currency codes.
        return self._check_numbers(separate_currency(normalized), allowed_spans)

    def _check_numbers(
        self, normalized: str, filter_spans: set[tuple[int, int]]
    ) -> GroundingDecision:
        """Validate a bounded set of scalar claims after date/list normalization."""
        for count, match in enumerate(NUMBER.finditer(normalized), start=1):
            if count > MAX_NUMERIC_CLAIMS or len(match.group()) > MAX_TOKEN_CHARS:
                return blocked("claim_limit", "The answer has too many numerical claims to verify.")
            suffix = normalized[match.end() :]
            try:
                claim = parsed_claim(match, suffix)
            except DecimalException:
                return blocked("number_range", "A numeric claim exceeds the supported range.")
            if abs(claim.adjusted()) > MAX_NUMBER_EXPONENT:
                return blocked("number_range", "A numeric claim exceeds the supported range.")
            if match.span() in filter_spans:
                continue
            percent = PERCENT_SUFFIX.match(suffix) is not None
            if not self.supports(claim, percent=percent):
                return blocked(
                    "unsupported_numeric_claim",
                    "The answer was withheld because a number was not supported by query results.",
                )
        return GroundingDecision(True)
