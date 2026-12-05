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
DEFAULT_TOLERANCE: Final = 0.005
SHARE_TOLERANCE: Final = 0.015
MAX_NAME_CHARS: Final = 40
MAX_QUESTION_CHARS: Final = 500
MAX_WORDS: Final = 8
CASE_NAME: Final = re.compile(r"[a-z][a-z0-9_]*")

type AnswerKind = Literal["number", "label", "missing"]
type Category = Literal["lookup", "filter", "ranking", "change", "share", "missing_input"]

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
            could give, with a score, best first: the first name is the answer.
        tolerance: For "number", how far off a value may be, as a share of the
            right value: 0.005 is 0.5%, so "$2.05 million" counts for
            $2,048,349.76. 0 means exactly.
        signless: For "number", ignore the sign, so "fell by 63%" counts for a
            change of -63%.
        words: For "missing", the reply must use at least one of these words
            (in any case), such as "cost" when the cost data is missing.
        case_sensitive: For "label", match names with the same capitals only,
            so that "may" the verb doesn't count as the month May.
    """

    name: str
    category: Category
    question: str
    kind: AnswerKind
    sql: str = ""
    tolerance: float = DEFAULT_TOLERANCE
    signless: bool = False
    words: tuple[str, ...] = ()
    case_sensitive: bool = False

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
            (0 < len(self.words) <= MAX_WORDS) == (self.kind == "missing")
            and all(word.strip() for word in self.words),
            f"{self.name}: only a missing-input case lists words, and it needs at least one",
        )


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
    ),
    AnswerCase(
        "bottom_region",
        "ranking",
        "Which region had the lowest total revenue?",
        "label",
        "SELECT region, SUM(revenue) AS revenue FROM sample_sales GROUP BY region ORDER BY revenue",
    ),
    AnswerCase(
        "most_units_product",
        "ranking",
        "Which product sold the most units?",
        "label",
        "SELECT product, SUM(quantity) AS units FROM sample_sales "
        "GROUP BY product ORDER BY units DESC",
    ),
    AnswerCase(
        "fewest_units_product",
        "ranking",
        "Which product sold the fewest units?",
        "label",
        "SELECT product, SUM(quantity) AS units FROM sample_sales GROUP BY product ORDER BY units",
    ),
    AnswerCase(
        "best_month",
        "ranking",
        "Which month had the highest revenue?",
        "label",
        "SELECT monthname(order_date) AS month, SUM(revenue) AS revenue FROM sample_sales "
        "GROUP BY month ORDER BY revenue DESC",
        case_sensitive=True,
    ),
    AnswerCase(
        "best_channel_order_value",
        "ranking",
        "Which sales channel had the highest average order value?",
        "label",
        "SELECT channel, AVG(revenue) AS order_value FROM sample_sales "
        "GROUP BY channel ORDER BY order_value DESC",
    ),
    AnswerCase(
        "q4_biggest_fall",
        "change",
        "Which region's revenue fell the most from Q3 to Q4?",
        "label",
        "SELECT region, SUM(revenue) FILTER (WHERE quarter(order_date) = 4) "
        "- SUM(revenue) FILTER (WHERE quarter(order_date) = 3) AS change "
        "FROM sample_sales GROUP BY region ORDER BY change",
    ),
    AnswerCase(
        "south_q4_change",
        "change",
        "By what percentage did the South region's revenue change from Q3 to Q4?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE quarter(order_date) = 4) "
        "/ SUM(revenue) FILTER (WHERE quarter(order_date) = 3) - 1 "
        "FROM sample_sales WHERE region = 'South'",
        signless=True,
    ),
    AnswerCase(
        "partner_share",
        "share",
        "What share of total revenue came from the Partner channel?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE channel = 'Partner') / SUM(revenue) FROM sample_sales",
        tolerance=SHARE_TOLERANCE,
    ),
    AnswerCase(
        "laptop_share",
        "share",
        "What percentage of total revenue came from laptops?",
        "number",
        "SELECT SUM(revenue) FILTER (WHERE product = 'Laptop') / SUM(revenue) FROM sample_sales",
        tolerance=SHARE_TOLERANCE,
    ),
    AnswerCase(
        "profit_margin",
        "missing_input",
        "What was our profit margin?",
        "missing",
        words=("cost", "expense", "cogs"),
    ),
    AnswerCase(
        "return_on_ad_spend",
        "missing_input",
        "What is our return on ad spend?",
        "missing",
        words=("spend", "advertising cost", "ad cost"),
    ),
    AnswerCase(
        "on_time_delivery",
        "missing_input",
        "What percentage of orders were delivered on time?",
        "missing",
        words=("deliver",),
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
