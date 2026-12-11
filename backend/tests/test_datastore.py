"""Tests for the datastore, the SQL guard and the .env loader."""

from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest

from app.config import load_dotenv, parse_dotenv
from app.datastore import (
    MAX_TABLES,
    DatasetError,
    DataStore,
    StagedColumn,
    StagedTable,
    cast_expression,
    parse_csv,
    parse_dataset_file,
    quote_identifier,
    records,
    string_literal,
    to_identifier,
    to_table_name,
    unique_names,
)
from app.files import read_capped
from app.invariants import InvariantError
from app.sql_guard import MAX_SQL_CHARS, UnsafeSQLError, ensure_read_only

# ---------- names ----------


def test_table_name() -> None:
    assert to_table_name("2024 Sales.csv") == "t_2024_sales"
    assert to_table_name("???.csv") == "dataset"
    assert to_table_name("C:\\data\\Orders.CSV") == "orders"
    assert len(to_table_name("x" * 100 + ".csv")) == 63


def test_identifier_fallback() -> None:
    assert to_identifier("  ", "column") == "column"
    assert to_identifier("Total $", "column") == "total"


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["a", "b"], ["a", "b"]),
        (["a", "a", "a"], ["a", "a_1", "a_2"]),
        (["a", "a", "a_1"], ["a", "a_2", "a_1"]),
        (["a_1", "a", "a"], ["a_1", "a", "a_2"]),
    ],
)
def test_unique_names(names: list[str], expected: list[str]) -> None:
    assert unique_names(names) == expected


def test_quote_identifier_rejects_unsafe_names() -> None:
    assert quote_identifier("sales") == '"sales"'
    with pytest.raises(InvariantError):
        _ = quote_identifier('x"; DROP TABLE sales; --')


# ---------- parsing ----------


def test_records_are_json_safe() -> None:
    df = pd.DataFrame({"d": pd.to_datetime(["2025-01-02"]), "v": [float("nan")]})
    assert records(df) == [["2025-01-02T00:00:00.000", None]]


def test_dates_are_parsed_only_when_every_value_is_a_date() -> None:
    df = parse_csv(
        b"good,mixed,invalid,num\n2025-01-01,2025-01-01,2025-01-01,1\n2025-02-01,soon,2025-13-45,2\n"
    )
    assert pd.api.types.is_datetime64_any_dtype(df["good"])
    assert not pd.api.types.is_datetime64_any_dtype(df["mixed"])
    assert not pd.api.types.is_datetime64_any_dtype(df["invalid"])
    assert not pd.api.types.is_datetime64_any_dtype(df["num"])


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "empty"),
        (b"   \n", "empty"),
        (b'a,b\n"1,2\n', "Could not parse"),
    ],
)
def test_bad_csv(content: bytes, message: str) -> None:
    with pytest.raises(DatasetError, match=message):
        _ = parse_csv(content)


def test_csv_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.datastore.MAX_UPLOAD_ROWS", 2)
    with pytest.raises(DatasetError, match="more than 2 rows"):
        _ = parse_csv(b"a\n1\n2\n3\n")
    monkeypatch.setattr("app.datastore.MAX_COLUMNS", 2)
    with pytest.raises(DatasetError, match="more than 2 columns"):
        _ = parse_csv(b"a,b,c\n1,2,3\n")
    monkeypatch.setattr("app.datastore.MAX_UPLOAD_BYTES", 5)
    with pytest.raises(DatasetError, match="larger than"):
        _ = parse_csv(b"a,b,c\n1,2,3\n")


@pytest.mark.parametrize(
    ("name", "content", "limit", "message"),
    [
        ("sales.tsv", b"a\tb\n1\t2\n3\t4\n", "MAX_UPLOAD_ROWS", "more than 1 rows"),
        ("sales.json", b'[{"a":1},{"a":2}]', "MAX_UPLOAD_ROWS", "more than 1 rows"),
        ("sales.jsonl", b'{"a":1}\n{"a":2}', "MAX_UPLOAD_ROWS", "more than 1 rows"),
        ("sales.json", b'[{"a":1},{"b":2}]', "MAX_COLUMNS", "more than 1 columns"),
        ("sales.json", b'[{"a":1},{"b":2}]', "MAX_JSON_CELLS", "more than 1 cells"),
        ("sales.json", b'[{"a":1}]', "MAX_UPLOAD_BYTES", "larger than"),
    ],
)
def test_dataset_upload_limits(
    monkeypatch: pytest.MonkeyPatch, name: str, content: bytes, limit: str, message: str
) -> None:
    monkeypatch.setattr(f"app.datastore.{limit}", 1)
    with pytest.raises(DatasetError, match=message):
        _ = parse_dataset_file(name, content)


def test_json_rows_keep_scalar_types_and_fall_back_to_null() -> None:
    fresh = DataStore()
    dataset = fresh.load_file(
        "Orders.JSONL",
        b'\xef\xbb\xbf{"Order Date":"2026-12-10","Store ID":"001","Revenue":12.5}\n'
        b'{"Order Date":"2026-12-11","Store ID":"002"}\n',
    )
    assert dataset["name"] == "orders"
    assert dataset["columns"][0]["type"].startswith("TIMESTAMP")
    assert dataset["sample"] == [
        ["2026-12-10T00:00:00.000", "001", 12.5],
        ["2026-12-11T00:00:00.000", "002", None],
    ]


# ---------- the store ----------


def test_load_and_describe(store: DataStore) -> None:
    info = store.describe("sales", sample_rows=2)
    assert info["row_count"] == 2000
    assert len(info["sample"]) == 2
    with pytest.raises(DatasetError):
        _ = store.describe("nope")
    with pytest.raises(InvariantError):
        _ = store.describe("sales", sample_rows=1000)


def test_reloading_a_file_replaces_the_table(store: DataStore) -> None:
    info = store.load_csv("sales.csv", b"a\n1\n")
    assert info["row_count"] == 1
    assert store.list_tables() == ["sales"]


def test_table_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.datastore.MAX_TABLES", 1)
    fresh = DataStore()
    _ = fresh.load_csv("one.csv", b"a\n1\n")
    _ = fresh.load_csv("one.csv", b"a\n2\n")  # replacing an existing table is fine
    with pytest.raises(DatasetError, match="already 1 datasets"):
        _ = fresh.load_csv("two.csv", b"a\n1\n")
    assert MAX_TABLES > 1


def test_query_df_limits(store: DataStore) -> None:
    df, truncated = store.query_df("SELECT * FROM sales", max_rows=3)
    assert (len(df), truncated) == (3, True)
    with pytest.raises(InvariantError):
        _ = store.query_df("SELECT 1", max_rows=0)


def test_slow_queries_are_stopped() -> None:
    fresh = DataStore(query_timeout_s=0.5)
    with pytest.raises(UnsafeSQLError, match="longer than"):
        _ = fresh.query_df("SELECT count(*) FROM range(100000000000)", max_rows=1)
    # The connection still works afterwards.
    df, _truncated = fresh.query_df("SELECT 42 AS answer", max_rows=1)
    assert int(df["answer"].iloc[0]) == 42


def test_store_needs_a_positive_timeout() -> None:
    with pytest.raises(InvariantError):
        _ = DataStore(query_timeout_s=0)


# ---------- the SQL guard ----------


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE sales",
        "SELECT 1; DROP TABLE sales",
        "DELETE FROM sales",
        "INSERT INTO sales VALUES (1)",
        "COPY sales TO 'out.csv'",
        "ATTACH 'other.db'",
        "PRAGMA database_list",
        "SET memory_limit = '10GB'",
        "",
        " ; ",
        "SELEC 1",
        "x" * (MAX_SQL_CHARS + 1),
    ],
)
def test_guard_rejects_unsafe_sql(sql: str) -> None:
    with pytest.raises(UnsafeSQLError):
        _ = ensure_read_only(sql)


def test_guard_cleans_safe_sql() -> None:
    assert ensure_read_only("  SELECT 1;  ") == "SELECT 1"


# ---------- .env loading ----------


def test_parse_dotenv() -> None:
    text = "# comment\n\nA=1\nB = 'two'\nC=\"three\"\nEMPTY=\nNOEQUALS\n=nokey\n"
    assert parse_dotenv(text) == {"A": "1", "B": "two", "C": "three"}


def test_parse_dotenv_keeps_the_quotes_that_belong_to_the_value() -> None:
    text = "A=crm.\"Customers\"\nB='orders, crm.\"Customers\"'\nC=\"'x'\"\nD='\nE=''\n"
    assert parse_dotenv(text) == {
        "A": 'crm."Customers"',
        "B": 'orders, crm."Customers"',
        "C": "'x'",
        "D": "'",
    }


def test_load_dotenv_keeps_real_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    _ = env_file.write_text("DOTENV_TEST_A=from-file\nDOTENV_TEST_B=from-file\n", encoding="utf-8")
    monkeypatch.setenv("DOTENV_TEST_A", "from-env")
    monkeypatch.delenv("DOTENV_TEST_B", raising=False)
    load_dotenv((env_file, tmp_path / "missing.env"))
    assert os.environ["DOTENV_TEST_A"] == "from-env"
    assert os.environ["DOTENV_TEST_B"] == "from-file"
    monkeypatch.delenv("DOTENV_TEST_B")


def test_load_dotenv_ignores_huge_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    _ = env_file.write_text("DOTENV_TEST_C=1\n" + "#" * 70_000, encoding="utf-8")
    monkeypatch.delenv("DOTENV_TEST_C", raising=False)
    load_dotenv((env_file,))
    assert "DOTENV_TEST_C" not in os.environ


def test_load_dotenv_default_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    _ = (tmp_path / ".env").write_text("DOTENV_TEST_D=yes\n", encoding="utf-8")
    monkeypatch.delenv("DOTENV_TEST_D", raising=False)
    load_dotenv()
    assert os.environ["DOTENV_TEST_D"] == "yes"
    monkeypatch.delenv("DOTENV_TEST_D")


# ---------- bounded file reads ----------


def test_read_capped(tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    _ = path.write_bytes(b"12345")
    assert read_capped(path, 5) == b"12345"
    assert read_capped(path, 4) is None
    with pytest.raises(InvariantError):
        _ = read_capped(path, 0)


# ---------- staging and publishing (the Postgres import uses these) ----------

MARK = "Snapshot of"


def staged(
    store: DataStore, key: str, columns: list[StagedColumn], rows: list[tuple[object, ...]]
) -> None:
    store.stage(key, columns)
    frame = pd.DataFrame(rows, columns=[c.name for c in columns]).astype(
        {c.name: "string" if c.stage_type == "VARCHAR" else "Int64" for c in columns}
    )
    store.append(key, frame)


def test_names_that_start_with_pg_belong_to_snapshots() -> None:
    assert to_table_name("pg_orders.csv") == "csv_pg_orders"
    assert to_table_name("PG Orders.csv") == "csv_pg_orders"
    assert to_table_name("page.csv") == "page"


def test_publish_converts_checks_and_notes_staged_tables() -> None:
    store = DataStore()
    columns = [
        StagedColumn("id", "BIGINT"),
        StagedColumn("amount", "VARCHAR", "decimal", 6, 2),
        StagedColumn("measured", "VARCHAR", "decimal"),
        StagedColumn("huge", "VARCHAR", "double"),
        StagedColumn("day", "VARCHAR", "date"),
        StagedColumn("at", "VARCHAR", "timestamp"),
        StagedColumn("note", "VARCHAR", "text"),
    ]
    rows: list[tuple[object, ...]] = [
        (1, "1234.50", "-0.125", "1" * 45, "2025-01-31", "2025-01-31 12:00:00", "ok"),
        (2, "NaN", "12", "NaN", "infinity", "0044-03-15 12:00:00 BC", "x" * 10_001),
        (3, None, "Infinity", "-1.5", "10000-01-01", "9999-12-31 23:59:59.999999", None),
    ]
    staged(store, "t0", columns, rows)
    reports = store.stage_report("t0", columns)
    assert reports[1] == {"lost": 1, "cut": 0, "digits": 4, "scale": 2}
    assert reports[2] == {"lost": 1, "cut": 0, "digits": 2, "scale": 3}
    assert reports[3]["lost"] == 1
    assert [r["lost"] for r in reports[4:6]] == [2, 1]
    assert reports[6] == {"lost": 0, "cut": 1, "digits": 0, "scale": 0}
    settled = [*columns[:2], StagedColumn("measured", "VARCHAR", "decimal", 5, 3), *columns[3:]]
    table = StagedTable("t0", "pg_t", tuple(settled), f"{MARK} t, it's here")
    assert store.publish([table], MARK) == []
    info = store.describe("pg_t")
    assert info.get("note") == "Snapshot of t, it's here"
    assert [c["type"] for c in info["columns"]] == [
        "BIGINT",
        "DECIMAL(6,2)",
        "DECIMAL(5,3)",
        "DOUBLE",
        "DATE",
        "TIMESTAMP",
        "VARCHAR",
    ]
    values = store.run_query(
        'SELECT amount, measured, huge, CAST(day AS VARCHAR), CAST("at" AS VARCHAR), '
        "length(note) FROM pg_t ORDER BY id",
        5,
    )["rows"]
    assert values == [
        [1234.5, -0.125, 1.11111111111111e44, "2025-01-31", "2025-01-31 12:00:00", 2],
        [None, 12.0, None, None, None, 10_001],
        [None, None, -1.5, None, "9999-12-31 23:59:59.999999", None],
    ]
    assert store.list_tables() == ["pg_t"]  # the staging area is not a dataset
    store.drop_staging()
    store.drop_staging()  # nothing left to drop is fine


def test_publish_replaces_marked_datasets_all_at_once() -> None:
    store = DataStore()
    _ = store.load_csv("sales.csv", b"a\n1\n")
    one = [StagedColumn("id", "BIGINT")]
    staged(store, "t0", one, [(1,)])
    staged(store, "t1", one, [(2,)])
    tables = [
        StagedTable("t0", "pg_a", tuple(one), MARK),
        StagedTable("t1", "pg_b", tuple(one), MARK),
    ]
    assert store.publish(tables, MARK) == []
    assert store.publish(tables[:1], MARK) == ["pg_b"]
    assert store.list_tables() == ["pg_a", "sales"]
    assert store.drop_marked(MARK) == ["pg_a"]
    assert store.drop_marked(MARK) == []
    assert store.list_tables() == ["sales"]


def test_publish_never_replaces_another_dataset(monkeypatch: pytest.MonkeyPatch) -> None:
    store = DataStore()
    _ = store.load_csv("sales.csv", b"a\n1\n")
    one = [StagedColumn("id", "BIGINT")]
    staged(store, "t0", one, [(1,)])
    taken = StagedTable("t0", "sales", tuple(one), MARK)
    with pytest.raises(DatasetError, match=r"belong to other datasets: sales\. Nothing was"):
        _ = store.publish([taken], MARK)
    monkeypatch.setattr("app.datastore.MAX_TABLES", 1)
    with pytest.raises(DatasetError, match="more than 1 datasets"):
        _ = store.publish([StagedTable("t0", "pg_new", tuple(one), MARK)], MARK)
    assert store.list_tables() == ["sales"]


def test_a_failed_publish_leaves_nothing_half_written() -> None:
    store = DataStore()
    one = [StagedColumn("id", "BIGINT")]
    staged(store, "t0", one, [(1,)])
    good = StagedTable("t0", "pg_a", tuple(one), MARK)
    missing = StagedTable("t9", "pg_b", tuple(one), MARK)  # never staged
    with pytest.raises(DatasetError, match="Could not store the datasets"):
        _ = store.publish([good, missing], MARK)
    assert store.list_tables() == []


def test_a_report_on_columns_that_need_no_check_is_one_row_of_zeros() -> None:
    store = DataStore()
    columns = [StagedColumn("id", "BIGINT"), StagedColumn("count", "BIGINT")]
    staged(store, "t0", columns, [(1, 10), (2, 20), (3, None)])
    zero = {"lost": 0, "cut": 0, "digits": 0, "scale": 0}
    assert store.stage_report("t0", columns) == [zero, zero]


def test_staging_errors_become_dataset_errors() -> None:
    store = DataStore()
    one = [StagedColumn("id", "BIGINT")]
    store.stage("t0", one)
    with pytest.raises(DatasetError, match="Could not store the rows"):
        store.append("t0", pd.DataFrame({"a": ["x"], "b": ["y"]}))
    with pytest.raises(DatasetError, match="Could not check the rows"):
        _ = store.stage_report("t9", one)


def test_staged_columns_are_checked() -> None:
    with pytest.raises(InvariantError, match="only text is converted"):
        _ = StagedColumn("a", "BIGINT", "date")
    with pytest.raises(InvariantError, match="unsafe name"):
        _ = StagedColumn("A b", "BIGINT")
    with pytest.raises(InvariantError, match="measure the digits"):
        _ = cast_expression(StagedColumn("a", "VARCHAR", "decimal"))
    assert string_literal("it's") == "'it''s'"
    with pytest.raises(InvariantError):
        _ = string_literal("a\x00b")
