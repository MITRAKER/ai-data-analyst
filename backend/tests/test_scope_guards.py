"""Selected-dataset policies must constrain every tool before query execution."""

from __future__ import annotations

import json
from typing import Never

import duckdb
import pandas as pd
import pytest

from app.agent.sandbox import SandboxLimits, SandboxResult
from app.agent.tools import ToolExecutor
from app.datastore import DataStore, scope_ctes, validate_scope_source, validate_scope_tree
from app.sql_guard import UnsafeSQLError


@pytest.fixture
def scoped_store() -> DataStore:
    store = DataStore()
    _ = store.load_csv("public_sales.csv", b"product,revenue\nA,100\nB,200\n")
    _ = store.load_csv("private_accounts.csv", b"product,revenue\nCANARY,987654.32\n")
    _ = store.load_csv("regions.csv", b"product,region\nA,North\nB,South\n")
    return store


class QuerySpy:
    def __init__(self, connection: duckdb.DuckDBPyConnection) -> None:
        self.connection = connection
        self.queries: list[str] = []

    def execute(self, query: str, parameters: list[str]) -> duckdb.DuckDBPyConnection:
        return self.connection.execute(query, parameters)

    def get_table_names(self, query: str, *, qualified: bool = False) -> set[str]:
        return self.connection.get_table_names(query, qualified=qualified)

    def sql(self, query: str) -> duckdb.DuckDBPyRelation:
        self.queries.append(query)
        return self.connection.sql(query)

    def interrupt(self) -> None:
        self.connection.interrupt()


def forbidden_execution(*_args: object, **_kwargs: object) -> Never:
    raise AssertionError("A rejected query must not run Python or build a chart")


def tool_inputs(sql: str) -> dict[str, object]:
    return {
        "sql": sql,
        "purpose": "check the allowed dataset",
        "code": "print(df)",
        "chart_type": "bar",
        "x": "product",
        "y": "revenue",
        "color": "",
        "title": "Selected data",
    }


@pytest.mark.parametrize("tool", ["query_database", "run_python", "make_chart"])
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM private_accounts",
        'SELECT * FROM "PRIVATE_ACCOUNTS"',
        "SELECT * FROM main.private_accounts",
        "SELECT * FROM public_sales JOIN private_accounts USING (product)",
        "SELECT * FROM (SELECT * FROM private_accounts) hidden",
        "SELECT * FROM public_sales WHERE EXISTS (SELECT 1 FROM private_accounts)",
        "WITH hidden AS (SELECT * FROM private_accounts) SELECT * FROM hidden",
        "WITH public_sales AS (SELECT * FROM private_accounts) SELECT * FROM public_sales",
        "SELECT * FROM public_sales UNION ALL SELECT * FROM private_accounts",
    ],
)
def test_each_tool_rejects_hidden_data_before_execution(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch, tool: str, sql: str
) -> None:
    spy = QuerySpy(scoped_store._con)
    monkeypatch.setattr(scoped_store, "_con", spy)
    monkeypatch.setattr("app.agent.tools.run_python", forbidden_execution)
    monkeypatch.setattr("app.agent.tools.build_plotly_spec", forbidden_execution)
    outcome = ToolExecutor(scoped_store, allowed_tables=["public_sales"]).execute(
        tool, tool_inputs(sql)
    )
    assert outcome.is_error
    assert "selected scope" in outcome.content
    assert "987654" not in outcome.content
    assert "CANARY" not in json.dumps(outcome.display)
    assert spy.queries == []
    assert outcome.chart is None


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT SUM(revenue) AS total FROM "PUBLIC_SALES"',
        'SELECT SUM(revenue) AS total FROM "main"."public_sales"',
        "SELECT SUM(revenue) AS total FROM memory.main.public_sales",
        "WITH totals AS (SELECT SUM(revenue) AS total FROM public_sales) SELECT * FROM totals",
        (
            "WITH a AS (SELECT * FROM public_sales), b AS (SELECT * FROM a) "
            "SELECT SUM(revenue) AS total FROM b"
        ),
        "SELECT SUM(s.revenue) AS total FROM public_sales s JOIN regions r USING (product)",
        (
            "WITH a AS (SELECT * FROM public_sales) "
            "SELECT SUM(revenue) AS total FROM (SELECT * FROM a) b"
        ),
    ],
)
def test_allowed_joins_ctes_and_quoted_tables_work(scoped_store: DataStore, sql: str) -> None:
    result = scoped_store.run_query(sql, 10, allowed_tables=["public_sales", "regions"])
    assert result["rows"] == [[300.0]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM sqlite_master",
        "WITH sqlite_master AS (SELECT * FROM sqlite_master) SELECT * FROM sqlite_master",
        (
            "WITH outer_cte AS (WITH sqlite_master AS (SELECT 1) SELECT * FROM sqlite_master) "
            "SELECT * FROM sqlite_master"
        ),
        'SELECT * FROM "main.private_accounts"',
        "SELECT * FROM other.public_sales",
        "SELECT * FROM another.main.public_sales",
        "SELECT * FROM query_table('private_accounts')",
        "SELECT * FROM query('SELECT * FROM private_accounts')",
        "SELECT * FROM duckdb_tables()",
        "SELECT * FROM read_csv('/tmp/scope-canary.csv')",
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<2) SELECT * FROM c",
    ],
)
def test_metadata_dynamic_sources_and_scope_tricks_fail_closed(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    spy = QuerySpy(scoped_store._con)
    monkeypatch.setattr(scoped_store, "_con", spy)
    with pytest.raises(UnsafeSQLError):
        _ = scoped_store.run_query(sql, 10, allowed_tables=["public_sales"])
    assert spy.queries == []


def test_all_three_tools_can_use_selected_data(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float] = []

    def python_result(_code: str, df: pd.DataFrame, _limits: SandboxLimits) -> SandboxResult:
        total = float(df["revenue"].sum())
        calls.append(total)
        return SandboxResult(ok=True, stdout=f"{total}\n")

    monkeypatch.setattr("app.agent.tools.run_python", python_result)
    executor = ToolExecutor(scoped_store, allowed_tables=["public_sales"])
    inputs = tool_inputs("SELECT * FROM public_sales")
    assert not executor.execute("query_database", inputs).is_error
    assert executor.execute("run_python", inputs).content == "300.0\n"
    assert calls == [300.0]
    chart = executor.execute("make_chart", inputs)
    assert not chart.is_error
    assert chart.chart is not None
    assert chart.display == {
        "result": {
            "columns": ["product", "revenue"],
            "rows": [["A", 100], ["B", 200]],
            "row_count": 2,
            "truncated": False,
        }
    }


def test_default_none_keeps_standalone_behavior_and_empty_scope_denies_data(
    scoped_store: DataStore,
) -> None:
    assert (
        not ToolExecutor(scoped_store)
        .execute("query_database", tool_inputs("SELECT * FROM private_accounts"))
        .is_error
    )
    with pytest.raises(UnsafeSQLError, match="selected scope"):
        _ = scoped_store.run_query("SELECT * FROM public_sales", 10, allowed_tables=[])
    assert scoped_store.run_query("SELECT 1", 10, allowed_tables=[])["rows"] == [[1]]


@pytest.mark.parametrize("tool", ["query_database", "make_chart"])
def test_scoped_analysis_tools_require_a_dataset_source(scoped_store: DataStore, tool: str) -> None:
    executor = ToolExecutor(scoped_store, allowed_tables=["public_sales"])
    inputs = tool_inputs("SELECT 'Today' AS product, DAY(CURRENT_DATE) AS revenue")
    result = executor.execute(tool, inputs)
    assert result.is_error
    assert "must read a selected dataset" in result.content
    assert "result" not in result.display


def test_unused_cte_is_not_a_dataset_source(scoped_store: DataStore) -> None:
    executor = ToolExecutor(scoped_store, allowed_tables=["public_sales"])
    inputs = tool_inputs(
        "WITH daily AS (SELECT SUM(revenue) FROM public_sales) SELECT CURRENT_DATE AS today"
    )
    result = executor.execute("query_database", inputs)
    assert result.is_error
    assert "must read a selected dataset" in result.content


def test_scoped_analysis_accepts_a_dataset_used_through_a_cte(scoped_store: DataStore) -> None:
    executor = ToolExecutor(scoped_store, allowed_tables=["public_sales"])
    inputs = tool_inputs(
        "WITH daily AS (SELECT revenue FROM public_sales) SELECT SUM(revenue) FROM daily"
    )
    result = executor.execute("query_database", inputs)
    assert not result.is_error
    assert "300" in result.content


def test_unknown_tool_is_rejected_without_query_execution(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    spy = QuerySpy(scoped_store._con)
    monkeypatch.setattr(scoped_store, "_con", spy)
    result = ToolExecutor(scoped_store, allowed_tables=["public_sales"]).execute(
        "read_everything", tool_inputs("SELECT * FROM private_accounts")
    )
    assert result.is_error
    assert "Unknown tool" in result.content
    assert spy.queries == []


@pytest.mark.parametrize("allowed", [None, ["public_sales"]])
@pytest.mark.parametrize("sql", ["DELETE FROM public_sales", "SELECT 1; DROP TABLE public_sales"])
def test_existing_mutation_guard_is_preserved(
    scoped_store: DataStore, allowed: list[str] | None, sql: str
) -> None:
    with pytest.raises(UnsafeSQLError):
        _ = scoped_store.run_query(sql, 10, allowed_tables=allowed)
    assert scoped_store.run_query("SELECT COUNT(*) FROM public_sales", 1)["rows"] == [[2]]


def test_unscoped_external_file_access_still_fails(scoped_store: DataStore) -> None:
    with pytest.raises(UnsafeSQLError, match=r"disabled|Permission"):
        _ = scoped_store.run_query("SELECT * FROM read_csv('/tmp/scope-canary.csv')", 10)


class ParserReply:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows
        self.executed: list[str] = []

    def execute(self, _query: str, _parameters: list[str]) -> ParserReply:
        return self

    def fetchall(self) -> list[tuple[object, ...]]:
        return self.rows

    def sql(self, query: str) -> Never:
        self.executed.append(query)
        raise AssertionError("Invalid scope inspection must not execute the model query")

    def interrupt(self) -> None:
        return


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [("{}", "memory")],
        [(123, "memory", ["public_sales"])],
        [("{}", "memory", None)],
        [("not-json", "memory", ["public_sales"])],
        [("[]", "memory", ["public_sales"])],
        [(' {"error":true}', "memory", ["public_sales"])],
        [('{"error":false,"statements":[]}', "memory", ["public_sales"])],
        [('{"error":false,"statements":[{"node":null}]}', "memory", ["public_sales"])],
    ],
)
def test_invalid_parser_result_fails_closed_before_model_sql(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch, rows: list[tuple[object, ...]]
) -> None:
    parser = ParserReply(rows)
    monkeypatch.setattr(scoped_store, "_con", parser)
    with pytest.raises(UnsafeSQLError):
        _ = scoped_store.run_query(
            "SELECT * FROM private_accounts", 10, allowed_tables=["public_sales"]
        )
    assert parser.executed == []


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"map": None},
        {"map": [None]},
        {"map": [{"key": 1}]},
        {"map": [{"key": "x", "value": None}]},
        {"map": [{"key": "x", "value": {"query_node": None}}]},
    ],
)
def test_unrecognized_cte_serialization_fails_closed(value: object) -> None:
    with pytest.raises(UnsafeSQLError):
        _ = scope_ctes(value)


@pytest.mark.parametrize(
    "node",
    [
        {"type": "FUTURE_TABLE", "alias": "", "sample": None},
        {"type": {}, "alias": "", "sample": None},
        {"type": "BASE_TABLE", "table_name": None},
    ],
)
def test_unrecognized_table_reference_fails_closed(node: dict[str, object]) -> None:
    with pytest.raises(UnsafeSQLError):
        validate_scope_source(node, frozenset({"public_sales"}), frozenset(), "memory")


def test_scope_inspection_has_byte_and_node_limits(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.datastore.MAX_SCOPE_AST_BYTES", 1)
    with pytest.raises(UnsafeSQLError, match="byte limit"):
        _ = scoped_store.run_query(
            "SELECT * FROM public_sales", 10, allowed_tables=["public_sales"]
        )
    monkeypatch.setattr("app.datastore.MAX_SCOPE_NODES", 1)
    with pytest.raises(UnsafeSQLError, match="size limit"):
        validate_scope_tree({"first": 1, "second": 2}, frozenset(), "memory")
    monkeypatch.setattr("app.datastore.MAX_SCOPE_NODES", 0)
    with pytest.raises(UnsafeSQLError, match="processing limit"):
        validate_scope_tree({}, frozenset(), "memory")


def test_scope_inspection_bounds_cte_bindings(
    scoped_store: DataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.datastore.MAX_SCOPE_CTES", 1)
    with pytest.raises(UnsafeSQLError, match="too many CTEs"):
        _ = scoped_store.run_query(
            "WITH a AS (SELECT 1), b AS (SELECT 2) SELECT * FROM a", 10, allowed_tables=[]
        )
    with pytest.raises(UnsafeSQLError, match="too many visible CTEs"):
        _ = scoped_store.run_query(
            "WITH a AS (SELECT 1) SELECT * FROM (WITH b AS (SELECT * FROM a) SELECT * FROM b)",
            10,
            allowed_tables=[],
        )


def test_views_cannot_hide_unselected_table_access(scoped_store: DataStore) -> None:
    _ = scoped_store._con.execute(
        "CREATE VIEW public_proxy AS SELECT * FROM private_accounts"
    ).fetchall()
    with pytest.raises(UnsafeSQLError, match="unknown or unsupported"):
        _ = scoped_store.run_query(
            "SELECT * FROM public_proxy", 10, allowed_tables=["public_proxy"]
        )


def test_allowed_table_name_cannot_be_reused_in_another_schema(scoped_store: DataStore) -> None:
    _ = scoped_store._con.execute("CREATE SCHEMA other").fetchall()
    _ = scoped_store._con.execute(
        "CREATE TABLE other.public_sales AS SELECT * FROM private_accounts"
    ).fetchall()
    with pytest.raises(UnsafeSQLError, match="selected scope"):
        _ = scoped_store.run_query(
            "SELECT * FROM other.public_sales", 10, allowed_tables=["public_sales"]
        )


def test_executor_takes_an_immutable_scope_snapshot(scoped_store: DataStore) -> None:
    selected = ["public_sales"]
    executor = ToolExecutor(scoped_store, allowed_tables=selected)
    selected.append("private_accounts")
    result = executor.execute("query_database", tool_inputs("SELECT * FROM private_accounts"))
    assert result.is_error
    assert "selected scope" in result.content
