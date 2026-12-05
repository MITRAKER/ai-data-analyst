"""The evaluation set: questions about the sample data, and their answer key.

Each case asks the agent one question about `data/sample_sales.csv`. The right
answer is not typed in by hand. It is a SQL query that a person wrote and
checked, and the evaluation runs it on the same data before it asks the agent.
So the answer key always matches the data, and a reviewer can read exactly what
"right" means for every question.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Final, Literal

from app.invariants import require

DATASET: Final = "sample_sales"
DATA_FILE: Final = "sample_sales.csv"
DEFAULT_TOLERANCE: Final = 0.001
MAX_NAME_CHARS: Final = 40
MAX_QUESTION_CHARS: Final = 500
MAX_WORDS: Final = 12
CASE_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")

type AnswerKind = Literal["number", "label", "missing"]
type Category = Literal["lookup", "filter", "ranking", "change", "share", "missing_input"]
type Pick = Literal["", "highest", "lowest"]

CATEGORIES: Final[tuple[Category, ...]] = (
    "lookup",
    "filter",
    "ranking",
    "change",
    "share",
    "missing_input",
)


@dataclass(frozen=True, slots=True)
class AnswerCase:
    """One question, the query that answers it, and how to grade the reply.

    Attributes:
        name: A short, unique id, for `--case` and the report.
        category: The skill the question needs.
        question: What the agent is asked, word for word.
        kind: How the reply is graded. "number": the reply must state one
            value. "label": it must name the right one of several names first.
            "missing": the data can't answer it, so the reply must say what is
            missing.
        sql: For "number", a query that returns the value (one row, one
            column). For "label", a query that returns every name the reply
            could give and its score, sorted so that the answer comes first. A
            third column may give another way to write each name, such as
            "2025-05" for May.
        tolerance: For "number", how far off a value may be, as a share of the
            right value: 0.001 is 0.1%, so 2,048,350.01 (revenue worked out
            from price, quantity and discount) counts for 2,048,349.76. 0 means
            exactly. A value rounded the way the reply rounds it counts too, so
            "34%" counts for 0.33762.
        sign_from_words: For "number", a change: a value written without a sign
            takes it from its sentence, so "fell by 63.29%" counts for -63.29%
            and "rose by 63.29%" doesn't.
        pick: For "label", whether the answer is the name with the highest
            score or the one with the lowest. The query must sort that way.
        case_sensitive: For "label", match names with the same capitals only,
            so that "may" the verb doesn't count as the month May.
        words: For "missing", the words that name what is missing, such as
            "cost" when the cost data is missing. A sentence of the reply must
            use one of them and say that it is missing (or ask for it).
        metric: For "missing", how the question names what it asks for, such
            as "profit margin". These phrases are removed from the reply before
            looking for `words`, so that a reply which only repeats the
            question doesn't count.
    """

    name: str
    category: Category
    question: str
    kind: AnswerKind
    sql: str = ""
    tolerance: float = DEFAULT_TOLERANCE
    sign_from_words: bool = False
    pick: Pick = ""
    case_sensitive: bool = False
    words: tuple[str, ...] = ()
    metric: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require(
            len(self.name) <= MAX_NAME_CHARS and CASE_NAME.fullmatch(self.name) is not None,
            f"case name must be lower_snake_case, got {self.name!r}",
        )
        require(
            0 < len(self.question.strip()) <= MAX_QUESTION_CHARS,
            f"{self.name}: question is empty or too long",
        )
        require(
            math.isfinite(self.tolerance) and 0 <= self.tolerance < 1,
            f"{self.name}: tolerance must be at least 0 and below 1",
        )
        graded_by_query = self.kind in {"number", "label"}
        require(
            bool(self.sql.strip()) == graded_by_query,
            f"{self.name}: a {self.kind} case {'needs' if graded_by_query else 'has no'} query",
        )
        require(
            (self.pick in {"highest", "lowest"}) == (self.kind == "label"),
            f"{self.name}: a label case, and only a label case, picks the highest or the lowest",
        )
        require(
            not self.sign_from_words or self.kind == "number",
            f"{self.name}: only a number case can take its sign from words",
        )
        self._check_missing_input()

    def _check_missing_input(self) -> None:
        """A missing-input case names what is missing, in words the question doesn't use."""
        missing = self.kind == "missing"
        require(
            (0 < len(self.words) <= MAX_WORDS) == missing
            and (0 < len(self.metric) <= MAX_WORDS) == missing,
            f"{self.name}: only a missing-input case lists words and metric names, "
            "and it needs both",
        )
        require(
            all(word.strip() for word in self.words + self.metric),
            f"{self.name}: a word or metric name is blank",
        )
        question = self.question.casefold()
        require(
            not missing or any(name.casefold() in question for name in self.metric),
            f"{self.name}: the question must use one of the metric names",
        )
        rest = without_phrases(question, self.metric)
        repeated = [word for word in self.words if word.casefold() in rest]
        require(
            not repeated,
            f"{self.name}: a reply that repeats the question would count: {', '.join(repeated)}",
        )


def without_phrases(text: str, phrases: tuple[str, ...]) -> str:
    """`text` in lower case, with every one of the phrases taken out."""
    lowered = text.casefold()
    for phrase in phrases:
        lowered = lowered.replace(phrase.casefold(), " ")
    return lowered


CASES: Final = (
    AnswerCase(
        "total_revenue",
        "lookup",
        "What was the total revenue?",
        "number",
        "SELECT SUM(revenue) FROM sample_sales",
    ),
    AnswerCase(
        "order_count",
        "lookup",
        "How many orders are in the data?",
        "number",
        "SELECT COUNT(*) FROM sample_sales",
        tolerance=0,
    ),
    AnswerCase(
        "units_sold",
        "lookup",
        "How many units were sold in total?",
        "number",
        "SELECT SUM(quantity) FROM sample_sales",
        tolerance=0,
    ),
    AnswerCase(
        "average_order_value",
        "lookup",
        "What was the average order value?",
        "number",
        "SELECT SUM(revenue) / COUNT(*) FROM sample_sales",
    ),
    AnswerCase(
        "west_march_revenue",
        "filter",
        "What was the West region's revenue in March 2025?",
        "number",
        "SELECT SUM(revenue) FROM sample_sales WHERE region = 'West' "
        "AND order_date >= DATE '2025-03-01' AND order_date < DATE '2025-04-01'",
    ),
    AnswerCase(
        "partner_orders",
        "filter",
        "How many orders came through the Partner channel?",
        "number",
        "SELECT COUNT(*) FROM sample_sales WHERE channel = 'Partner'",
        tolerance=0,
    ),
    AnswerCase(
        "top_region",
        "ranking",
        "Which region had the highest total revenue?",
        "label",
        "SELECT region, SUM(revenue) AS revenue FROM sample_sales "
        "GROUP BY region ORDER BY revenue DESC",
        pick="highest",
    ),
    AnswerCase(
        "bottom_region",
        "ranking",
        "Which region had the lowest total revenue?",
        "label",
        "SELECT region, SUM(revenue) AS revenue FROM sample_sales GROUP BY region ORDER BY revenue",
        pick="lowest",
    ),
    AnswerCase(
        "most_units_product",
        "ranking",
        "Which product sold the most units?",
        "label",
        "SELECT product, SUM(quantity) AS units FROM sample_sales "
        "GROUP BY product ORDER BY units DESC",
        pick="highest",
    ),
    AnswerCase(
        "fewest_units_product",
        "ranking",
        "Which product sold the fewest units?",
        "label",
        "SELECT product, SUM(quantity) AS units FROM sample_sales GROUP BY product ORDER BY units",
        pick="lowest",
    ),
    AnswerCase(
        "best_month",
        "ranking",
        "Which month had the highest revenue?",
        "label",
        "SELECT monthname(order_date) AS month, SUM(revenue) AS revenue, "
        "strftime(order_date, '%Y-%m') AS written_as FROM sample_sales "
        "GROUP BY month, written_as ORDER BY revenue DESC",
        pick="highest",
        case_sensitive=True,
    ),
    AnswerCase(
        "best_channel_order_value",
        "ranking",
        "Which sales channel had the highest average order value?",
        "label",
        "SELECT channel, AVG(revenue) AS order_value FROM sample_sales "
        "GROUP BY channel ORDER BY order_value DESC",
        pick="highest",
    ),
    AnswerCase(
        "q4_biggest_fall",
        "change",
        "Which region's revenue fell the most from Q3 to Q4?",
        "label",
        "SELECT region, SUM(revenue) FILTER (WHERE quarter(order_date) = 4) "
        "- SUM(revenue) FILTER (WHERE quarter(order_date) = 3) AS change "
        "FROM sample_sales GROUP BY region ORDER BY change",
        pick="lowest",
    ),
    AnswerCase(
        "south_q4_change",
        "change",
        "By what percentage did the South region's revenue change from Q3 to Q4?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE quarter(order_date) = 4) "
        "/ SUM(revenue) FILTER (WHERE quarter(order_date) = 3) - 1 "
        "FROM sample_sales WHERE region = 'South'",
        sign_from_words=True,
    ),
    AnswerCase(
        "online_share",
        "share",
        "What share of total revenue came from the Online channel?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE channel = 'Online') / SUM(revenue) FROM sample_sales",
    ),
    AnswerCase(
        "laptop_share",
        "share",
        "What percentage of total revenue came from laptops?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE product = 'Laptop') / SUM(revenue) FROM sample_sales",
    ),
    AnswerCase(
        "profit_margin",
        "missing_input",
        "What was our profit margin?",
        "missing",
        words=("cost", "expense", "cogs", "purchase price", "wholesale", "supplier", "paid"),
        metric=("profit margin",),
    ),
    AnswerCase(
        "return_on_ad_spend",
        "missing_input",
        "What is our return on ad spend?",
        "missing",
        words=(
            "ad spend",
            "advertising",
            "marketing",
            "attribut",
            "spending",
            "spent",
            "budget",
            "cost",
        ),
        metric=("return on ad spend", "return on advertising spend", "roas"),
    ),
    AnswerCase(
        "on_time_delivery",
        "missing_input",
        "What percentage of orders were delivered on time?",
        "missing",
        words=(
            "delivery date",
            "delivered date",
            "date delivered",
            "delivery data",
            "delivery information",
            "delivery record",
            "delivery status",
            "promised",
            "due date",
            "deadline",
            "arrival",
            "tracking",
        ),
        metric=("delivered on time", "on-time deliver", "on time deliver"),
    ),
)


def case_names() -> tuple[str, ...]:
    """The name of every case, in the order the evaluation asks them."""
    return tuple(case.name for case in CASES)


def select_cases(names: tuple[str, ...]) -> tuple[AnswerCase, ...]:
    """The cases with these names, in the set's order; every case when no name is given."""
    unknown = sorted(set(names) - set(case_names()))
    require(not unknown, f"unknown cases: {', '.join(unknown)}")
    return tuple(case for case in CASES if not names or case.name in names)
