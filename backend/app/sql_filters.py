"""Conservative filter facts from a validated native DuckDB SELECT tree.

These facts never make a number general answer evidence. The answer gate must
also bind the same column/operator/value to the user's requested filter and to
the final answer's filter phrase. Complex query forms simply yield no facts.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final

from app.invariants import require

MAX_FILTER_NODES: Final = 128
MAX_SELECT_ITEMS: Final = 64
MAX_FILTERS: Final = 32
MAX_LITERAL_CHARS: Final = 64
MAX_LITERAL_EXPONENT: Final = 30
MAX_COLUMN_PARTS: Final = 2
OPERATORS: Final = (
    ("COMPARE_EQUAL", "=", "="),
    ("COMPARE_NOTEQUAL", "!=", "!="),
    ("COMPARE_GREATERTHAN", ">", "<"),
    ("COMPARE_GREATERTHANOREQUALTO", ">=", "<="),
    ("COMPARE_LESSTHAN", "<", ">"),
    ("COMPARE_LESSTHANOREQUALTO", "<=", ">="),
)
NUMERIC_KINDS: Final = frozenset({"INTEGER", "NUMERIC", "DECIMAL", "FLOAT", "DOUBLE"})


@dataclass(frozen=True, slots=True)
class NumericFilter:
    """An executed simple column comparison, not a free-standing numeric fact."""

    column: str
    operator: str
    value: Decimal


def numeric_literal(node: object) -> Decimal | None:
    """Accept native numeric literals, excluding strings, casts and expressions."""
    if not isinstance(node, dict) or node.get("class") != "CONSTANT":
        return None
    literal = node.get("literal")
    if not isinstance(literal, dict) or literal.get("kind") not in NUMERIC_KINDS:
        return None
    text = literal.get("text")
    if not isinstance(text, str) or len(text) > MAX_LITERAL_CHARS:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite() or abs(value.adjusted()) > MAX_LITERAL_EXPONENT:
        return None
    return value


def simple_column(node: object, qualifier: str) -> str | None:
    """Resolve an unqualified column or one matching the single table alias."""
    require(bool(qualifier), "filter extraction requires a table qualifier")
    if not isinstance(node, dict) or node.get("class") != "COLUMN_REF":
        return None
    names = node.get("column_names")
    if not isinstance(names, list) or not 0 < len(names) <= MAX_COLUMN_PARTS:
        return None
    if not all(isinstance(name, str) and name for name in names):
        return None
    if len(names) == MAX_COLUMN_PARTS and names[0].casefold() != qualifier:
        return None
    return str(names[-1]).casefold()


def comparison(node: object, qualifier: str) -> NumericFilter | None:
    """Normalize one simple column-versus-literal comparison."""
    require(bool(qualifier), "comparison requires a table qualifier")
    if not isinstance(node, dict) or node.get("class") != "COMPARISON":
        return None
    for native, operator, reverse in OPERATORS:
        if node.get("type") != native:
            continue
        column = simple_column(node.get("left"), qualifier)
        value = numeric_literal(node.get("right"))
        if column is not None and value is not None:
            return NumericFilter(column, operator, value)
        column = simple_column(node.get("right"), qualifier)
        value = numeric_literal(node.get("left"))
        if column is not None and value is not None:
            return NumericFilter(column, reverse, value)
    return None


def conjunct_filters(node: object, qualifier: str) -> tuple[NumericFilter, ...]:
    """Walk only AND conjunctions; never descend into OR, NOT or subqueries."""
    require(bool(qualifier), "conjunction requires a table qualifier")
    pending = [node]
    found: list[NumericFilter] = []
    for _ in range(MAX_FILTER_NODES):
        if not pending:
            return tuple(found)
        current = pending.pop()
        if isinstance(current, dict) and current.get("type") == "CONJUNCTION_AND":
            children = current.get("children")
            if not isinstance(children, list) or len(pending) + len(children) > MAX_FILTER_NODES:
                return ()
            pending.extend(children)
        else:
            fact = comparison(current, qualifier)
            if fact is not None and fact not in found:
                found.append(fact)
                if len(found) > MAX_FILTERS:
                    return ()
    return ()


def select_node(tree: object) -> tuple[dict[str, object], str] | None:
    """Accept a single direct physical-table SELECT without CTE indirection."""
    if not isinstance(tree, dict) or tree.get("error") is not False:
        return None
    statements = tree.get("statements")
    if not isinstance(statements, list) or len(statements) != 1:
        return None
    statement = statements[0]
    node = statement.get("node") if isinstance(statement, dict) else None
    if not isinstance(node, dict) or node.get("type") != "SELECT_NODE":
        return None
    ctes, source = node.get("cte_map"), node.get("from_table")
    if (
        not isinstance(ctes, dict)
        or ctes.get("map") != []
        or not isinstance(source, dict)
        or source.get("type") != "BASE_TABLE"
    ):
        return None
    table, alias = source.get("table_name"), source.get("alias")
    if (
        not isinstance(table, str)
        or not table
        or not isinstance(alias, str)
        or source.get("column_name_alias")
        or source.get("sample") is not None
    ):
        return None
    return node, (alias or table).casefold()


def neutral_case_else(node: object) -> bool:
    """Recognize only zero or native NULL as SUM's neutral fallback."""
    if numeric_literal(node) == 0:
        return True
    if not isinstance(node, dict) or node.get("class") != "CONSTANT":
        return False
    literal = node.get("literal")
    return isinstance(literal, dict) and literal.get("kind") == "NULL"


def sum_filters(node: object, qualifier: str) -> tuple[NumericFilter, ...]:
    """Observe direct SUM(column) FILTER or SUM(CASE WHEN ... THEN column ELSE 0)."""
    require(bool(qualifier), "aggregate requires a table qualifier")
    if (
        not isinstance(node, dict)
        or node.get("class") != "FUNCTION"
        or node.get("function_name") != "sum"
        or node.get("schema")
        or node.get("catalog")
    ):
        return ()
    arguments = node.get("arguments")
    if not isinstance(arguments, list) or len(arguments) != 1:
        return ()
    argument = arguments[0]
    expr = argument.get("expression") if isinstance(argument, dict) else None
    if simple_column(expr, qualifier) is not None:
        return conjunct_filters(node.get("filter"), qualifier)
    if not isinstance(expr, dict) or expr.get("class") != "CASE":
        return ()
    checks = expr.get("case_checks")
    check = checks[0] if isinstance(checks, list) and len(checks) == 1 else None
    if (
        not isinstance(check, dict)
        or simple_column(check.get("then_expr"), qualifier) is None
        or not neutral_case_else(expr.get("else_expr"))
    ):
        return ()
    return conjunct_filters(check.get("when_expr"), qualifier)


def extract_numeric_filters(tree: object) -> tuple[NumericFilter, ...]:
    """Extract bounded facts from relevant direct clauses, never a generic AST walk."""
    selected = select_node(tree)
    if selected is None:
        return ()
    node, qualifier = selected
    items = node.get("select_list")
    if not isinstance(items, list) or len(items) > MAX_SELECT_ITEMS:
        return ()
    aliases = {
        item["alias"].casefold()
        for item in items
        if isinstance(item, dict) and isinstance(item.get("alias"), str) and item["alias"]
    }
    facts = list(conjunct_filters(node.get("where_clause"), qualifier))
    for item in items:
        for fact in sum_filters(item, qualifier):
            if fact not in facts:
                facts.append(fact)
            if len(facts) > MAX_FILTERS:
                return ()
    return tuple(fact for fact in facts if fact.column not in aliases)
