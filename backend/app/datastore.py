"""The datastore: where uploaded datasets live and where SQL runs.

We use DuckDB, an in-process analytical database (think "SQLite for analytics").
It runs inside our Python process, so there is no database server to set up,
and it is very fast at the GROUP BY / aggregate queries a data analyst writes.

Safety model (important, because an AI model writes some of the SQL):
1. DuckDB is opened with `enable_external_access=False`, so SQL cannot read or
   write files on disk (no `read_csv('/etc/passwd')`, no `COPY ... TO`).
   `lock_configuration=True` stops SQL from switching that setting back on.
2. Only a single read-only statement is accepted (see sql_guard.py).
3. Every resource has a limit (Power of Ten rule 3): file size, rows, columns,
   tables, result rows, DuckDB's memory, and the time a query may run.

A dataset can carry a note, such as where it came from. The note is shown with
the dataset's schema, to the agent too. Snapshots of Postgres tables (see
postgres.py) arrive in a staging area first, a schema that is not a dataset,
and are then published all together, in one transaction.
"""

from __future__ import annotations

import io
import json
import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, NotRequired, TypedDict, override

import duckdb
import pandas as pd

from app.invariants import require
from app.sql_filters import NumericFilter, extract_numeric_filters
from app.sql_guard import UnsafeSQLError, ensure_read_only
from app.watchdog import Watchdog

MAX_UPLOAD_BYTES: Final = 50 * 1024 * 1024
MAX_UPLOAD_ROWS: Final = 1_000_000
MAX_COLUMNS: Final = 1_000
MAX_JSON_CELLS: Final = 10_000_000  # sparse records still materialize a dense table
MAX_TABLES: Final = 50
MAX_RESULT_ROWS: Final = 200_000
MAX_SAMPLE_ROWS: Final = 20
QUERY_TIMEOUT_S: Final = 30.0
MEMORY_LIMIT: Final = "2GB"
DATE_SNIFF_ROWS: Final = 50
MAX_SCOPE_AST_BYTES: Final = 2_000_000
MAX_SCOPE_NODES: Final = 50_000
MAX_SCOPE_CTES: Final = 100
SCOPE_INSPECTION_COLUMNS: Final = 3
SCOPED_TABLE_REFS: Final = frozenset({"EMPTY", "BASE_TABLE", "JOIN", "SUBQUERY", "EXPRESSION_LIST"})
SCOPE_DENIED: Final = "SQL references a dataset outside the selected scope."
MAX_NOTE_CHARS: Final = 1_000
MAX_CELL_CHARS: Final = 10_000  # a longer text from a staged table is cut, and ends with "…"
MAX_DECIMAL_DIGITS: Final = 38  # DuckDB's largest DECIMAL
STAGING_SCHEMA: Final = "_staging"  # not a dataset: list_tables() never shows it
SNAPSHOT_PREFIX: Final = "pg_"  # reserved for Postgres snapshots: a CSV never gets such a name
CUT_MARK: Final = "…"
# A number as Postgres writes a numeric: no exponent, and not NaN or Infinity.
NUMBER_PATTERN: Final = r"-?[0-9]+(\.[0-9]+)?"
# A float may also have an exponent, as in 1.5e+20.
FLOAT_PATTERN: Final = NUMBER_PATTERN + r"([eE][-+]?[0-9]+)?"
TIME_BOUNDS: Final = MappingProxyType(
    {
        "date": ("0001-01-01", "9999-12-31"),
        "timestamp": ("0001-01-01", "9999-12-31 23:59:59.999999"),
    }
)

_IDENTIFIER: Final = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_NOT_IDENTIFIER_CHARS: Final = re.compile(r"[^a-z0-9]+")
_ISO_DATE_START: Final = r"\d{4}-\d{2}-\d{2}"


class DatasetError(ValueError):
    """Raised when a dataset can't be loaded or found."""


class ColumnInfo(TypedDict):
    """One column of a dataset."""

    name: str
    type: str


class DatasetSchema(TypedDict):
    """Dataset name and typed columns, available without reading rows."""

    name: str
    columns: list[ColumnInfo]


class DatasetInfo(DatasetSchema):
    """Dataset description with size and a preview in addition to the schema."""

    row_count: int
    sample: list[list[object]]
    note: NotRequired[str]


type StageType = Literal["BIGINT", "BOOLEAN", "VARCHAR"]
# What a staged VARCHAR column becomes when it is published:
# keep (as it is), text (long values cut), date, timestamp, decimal, double.
type Cast = Literal["keep", "text", "date", "timestamp", "decimal", "double"]


@dataclass(frozen=True, slots=True)
class StagedColumn:
    """A column of a staged table: how its values arrive, and what they become.

    A "decimal" column with precision 0 has no fixed precision yet: publish it
    only after stage_report() has measured its digits (see postgres.py).
    """

    name: str
    stage_type: StageType
    cast: Cast = "keep"
    precision: int = 0  # "decimal" only: digits in all, 1 to 38
    scale: int = 0  # "decimal" only: digits after the point

    def __post_init__(self) -> None:
        require(_IDENTIFIER.fullmatch(self.name) is not None, f"unsafe name: {self.name!r}")
        require(self.cast == "keep" or self.stage_type == "VARCHAR", "only text is converted")
        require(0 <= self.precision <= MAX_DECIMAL_DIGITS, f"precision {self.precision}")
        require(0 <= self.scale <= max(self.precision, 0), f"scale {self.scale}")


@dataclass(frozen=True, slots=True)
class StagedTable:
    """A staged table, ready to be published as a dataset with a note."""

    key: str  # its name in the staging area
    name: str  # its name as a dataset
    columns: tuple[StagedColumn, ...]
    note: str


class ColumnReport(TypedDict):
    """What publishing does to one staged column."""

    lost: int  # values that become NULL: they don't fit the column's type
    cut: int  # texts that are cut to MAX_CELL_CHARS
    digits: int  # "decimal": the most digits before the point
    scale: int  # "decimal": the most digits after the point


class QueryPayload(TypedDict):
    """A query result in a JSON-ready shape."""

    columns: list[str]
    rows: list[list[object]]
    row_count: int
    truncated: bool
    note: NotRequired[str]


def to_identifier(text: str, fallback: str) -> str:
    """Turn any text into a safe SQL identifier: 'Sales Report 2024' -> 'sales_report_2024'.

    Args:
        text: A file name, column header or similar.
        fallback: The name to use when nothing usable is left after cleaning.

    Returns:
        Lowercase letters, digits and underscores, at most 63 characters,
        never starting with a digit.
    """
    name = _NOT_IDENTIFIER_CHARS.sub("_", text.lower()).strip("_") or fallback
    if name[0].isdigit():
        name = f"t_{name}"
    name = name[:63]
    require(_IDENTIFIER.fullmatch(name) is not None, f"not a safe identifier: {name!r}")
    return name


def to_table_name(filename: str) -> str:
    """Turn 'Sales Report 2024.csv' into a safe table name: 'sales_report_2024'.

    Names that start with pg_ belong to Postgres snapshots. The historical
    'csv_' prefix keeps uploads separate from snapshots regardless of file type.
    """
    stem = filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    name = to_identifier(stem, "dataset")
    return to_identifier(f"csv_{name}", "dataset") if name.startswith(SNAPSHOT_PREFIX) else name


def quote_identifier(name: str) -> str:
    """Wrap a table name in double quotes after checking it is a safe identifier."""
    require(_IDENTIFIER.fullmatch(name) is not None, f"unsafe SQL identifier: {name!r}")
    return f'"{name}"'


def string_literal(text: str) -> str:
    """Text as an SQL string literal: it's -> 'it''s'.

    Only for COMMENT ON, the one statement that takes no parameters.
    """
    require(len(text) <= MAX_NOTE_CHARS, f"longer than {MAX_NOTE_CHARS} characters")
    require("\x00" not in text, "a NUL character")
    return "'" + text.replace("'", "''") + "'"


def staged_name(key: str) -> str:
    """A staged table's full name: _staging."t0"."""
    return f"{STAGING_SCHEMA}.{quote_identifier(key)}"


def cast_expression(column: StagedColumn) -> str:
    """The SQL that turns a staged column into its published value."""
    name = quote_identifier(column.name)
    match column.cast:
        case "keep":
            return name
        case "text":
            return (
                f"CASE WHEN length({name}) > {MAX_CELL_CHARS} "
                f"THEN left({name}, {MAX_CELL_CHARS}) || '{CUT_MARK}' ELSE {name} END"
            )
        case "date" | "timestamp":
            # Only years 1 to 9999. DuckDB would read Postgres's "... BC" times as
            # AD, and it stores infinity, which pandas and the charts can't use.
            kind = column.cast.upper()
            value = f"TRY_CAST({name} AS {kind})"
            first, last = TIME_BOUNDS[column.cast]
            return (
                f"CASE WHEN {name} NOT LIKE '%BC' AND {value} BETWEEN {kind} '{first}' "
                f"AND {kind} '{last}' THEN {value} END"
            )
        case "decimal":
            require(column.precision > 0, f"measure the digits of {column.name} first")
            return f"TRY_CAST({name} AS DECIMAL({column.precision}, {column.scale}))"
        case "double":
            number = f"regexp_full_match({name}, '{FLOAT_PATTERN}')"
            return f"CASE WHEN {number} THEN TRY_CAST({name} AS DOUBLE) END"


def report_expressions(column: StagedColumn) -> list[str]:
    """Four aggregates over a staged column: lost, cut, digits and scale (see ColumnReport)."""
    name = quote_identifier(column.name)
    number = f"regexp_full_match({name}, '{NUMBER_PATTERN}')"
    if column.cast == "decimal" and column.precision == 0:
        lost = f"count({name}) - count(*) FILTER (WHERE {number})"
    elif column.cast in {"keep", "text"}:
        lost = "0"
    else:
        lost = f"count({name}) - count({cast_expression(column)})"
    cut = (
        f"count(*) FILTER (WHERE length({name}) > {MAX_CELL_CHARS})"
        if column.cast == "text"
        else "0"
    )
    if column.cast != "decimal":
        return [lost, cut, "0", "0"]
    digits = (
        f"coalesce(max(length(split_part(ltrim({name}, '-'), '.', 1))) FILTER (WHERE {number}), 0)"
    )
    scale = f"coalesce(max(length(split_part({name}, '.', 2))) FILTER (WHERE {number}), 0)"
    return [lost, cut, digits, scale]


def unique_names(names: Sequence[str]) -> list[str]:
    """Make every name unique by adding _1, _2, ... to repeats.

    ["a", "a", "a_1"] becomes ["a", "a_2", "a_1"]: a new name never collides
    with a name that is already in the list.
    """
    taken = set(names)
    result: list[str] = []
    used: set[str] = set()
    for name in names:
        candidate = name
        # n + 1 candidates and at most n taken names, so this always finds one.
        for suffix in range(1, len(names) + 2):
            if candidate not in used and (candidate == name or candidate not in taken):
                break
            candidate = f"{name[:58]}_{suffix}"
        require(candidate not in used, f"could not make {name!r} unique")
        used.add(candidate)
        result.append(candidate)
    return result


def records(df: pd.DataFrame) -> list[list[object]]:
    """Rows as JSON-safe lists: dates become ISO strings and NaN becomes None.

    Numbers keep 15 significant digits, the most that pandas writes (its
    default is 10, which would turn 12,345,678,901.23 into 12,345,678,900).
    """
    text = df.to_json(orient="split", date_format="iso", index=False, double_precision=15)
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise TypeError("pandas returned unexpected JSON")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise TypeError("pandas returned unexpected JSON")
    return [list(row) for row in rows]


def validate_upload(content: bytes) -> None:
    """Reject empty input and bound the bytes before parsing any format."""
    if len(content) > MAX_UPLOAD_BYTES:
        raise DatasetError(f"The file is larger than {MAX_UPLOAD_BYTES // 2**20} MB.")
    if not content.strip():
        raise DatasetError("The file is empty.")


def normalize_upload_frame(df: pd.DataFrame, kind: str) -> pd.DataFrame:
    """Apply the same table limits, column names and date detection to every format."""
    if len(df) > MAX_UPLOAD_ROWS:
        raise DatasetError(f"The {kind} has more than {MAX_UPLOAD_ROWS:,} rows.")
    if len(df.columns) > MAX_COLUMNS:
        raise DatasetError(f"The {kind} has more than {MAX_COLUMNS:,} columns.")
    df.columns = pd.Index(unique_names([to_identifier(str(c), "column") for c in df.columns]))
    return parse_date_columns(df)


def parse_csv(content: bytes, *, delimiter: Literal[",", "\t"] = ",") -> pd.DataFrame:
    """Parse a delimited file into a DataFrame with clean columns and real dates."""
    validate_upload(content)
    kind = "TSV" if delimiter == "\t" else "CSV"
    try:
        df = pd.read_csv(
            io.BytesIO(content), sep=delimiter, nrows=MAX_UPLOAD_ROWS + 1, low_memory=False
        )
    except ValueError as exc:  # pandas' parse and decode errors are all ValueErrors
        raise DatasetError(f"Could not parse {kind}: {exc}") from exc
    return normalize_upload_frame(df, kind)


class JsonFields(dict[str, object]):
    """Decode JSON objects without silently dropping a repeated field."""

    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        super().__init__(pairs)
        if len(self) != len(pairs):
            raise DatasetError("JSON row objects must have unique field names.")


def json_lines(text: str) -> list[object]:
    """Read a bounded number of JSON lines while allowing blank lines."""
    rows: list[object] = []
    for line in io.StringIO(text):
        if line.strip():
            if len(rows) == MAX_UPLOAD_ROWS:
                raise DatasetError(f"The JSON Lines file has more than {MAX_UPLOAD_ROWS:,} rows.")
            rows.append(json.loads(line, object_pairs_hook=JsonFields))
    return rows


def validated_json_rows(raw: object) -> list[dict[str, object]]:
    """Validate row shape, finite scalars and the dense table size before loading."""
    if not isinstance(raw, list):
        raise DatasetError("JSON must contain an array of row objects.")
    if len(raw) > MAX_UPLOAD_ROWS:
        raise DatasetError(f"The JSON has more than {MAX_UPLOAD_ROWS:,} rows.")
    rows: list[dict[str, object]] = []
    columns: set[str] = set()
    for row in raw:
        if not isinstance(row, dict) or any(isinstance(v, (list, dict)) for v in row.values()):
            raise DatasetError(
                "JSON must contain flat row objects without arrays or nested objects."
            )
        if any(isinstance(v, float) and not math.isfinite(v) for v in row.values()):
            raise DatasetError("JSON numbers must be finite.")
        columns.update(row)
        if len(columns) > MAX_COLUMNS:
            raise DatasetError(f"The JSON has more than {MAX_COLUMNS:,} columns.")
        rows.append(row)
    if not columns:
        raise DatasetError("JSON must contain at least one column.")
    if len(rows) * len(columns) > MAX_JSON_CELLS:
        raise DatasetError(
            f"The JSON table has more than {MAX_JSON_CELLS:,} cells. Split the file."
        )
    return rows


def parse_json_dataset(content: bytes, *, lines: bool) -> pd.DataFrame:
    """Parse UTF-8 JSON records, preserving scalar types before DuckDB import."""
    validate_upload(content)
    kind = "JSON Lines" if lines else "JSON"
    try:
        decoded = content.decode("utf-8-sig")
        raw: object = (
            json_lines(decoded) if lines else json.loads(decoded, object_pairs_hook=JsonFields)
        )
    except DatasetError:
        raise
    except (ValueError, RecursionError) as exc:
        raise DatasetError(f"Could not parse {kind}. Use UTF-8 and valid JSON records.") from exc
    rows = validated_json_rows(raw)
    return normalize_upload_frame(pd.DataFrame(rows, dtype=object), kind)


def parse_dataset_file(filename: str, content: bytes) -> pd.DataFrame:
    """Choose a supported parser from the filename and only read the uploaded bytes."""
    match filename.lower().rpartition(".")[1:]:
        case (".", "csv"):
            return parse_csv(content)
        case (".", "tsv"):
            return parse_csv(content, delimiter="\t")
        case (".", "json"):
            return parse_json_dataset(content, lines=False)
        case (".", "jsonl" | "ndjson"):
            return parse_json_dataset(content, lines=True)
        case _:
            raise DatasetError("Please upload a CSV, TSV, JSON, JSONL, or NDJSON file.")


def parse_date_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Convert text columns that hold ISO dates (2025-01-31) into real dates.

    pandas reads dates as text. Converting them lets SQL such as
    `date_trunc('month', order_date)` work. A column is converted only if
    every value parses; otherwise it stays text.
    """
    for col in df.columns:
        series = df[col]
        if not (pd.api.types.is_string_dtype(series) or pd.api.types.is_object_dtype(series)):
            continue
        present = series.dropna()
        sample = present.astype(str).head(DATE_SNIFF_ROWS)
        if sample.empty or not sample.str.match(_ISO_DATE_START).all():
            continue
        parsed = pd.to_datetime(series, errors="coerce", format="ISO8601")
        if int(parsed.notna().sum()) == len(present):
            df[col] = parsed
    return df


def scope_ctes(value: object) -> list[tuple[str, object]]:
    """Read ordered CTE bindings from DuckDB's native serialized SQL tree."""
    if not isinstance(value, dict) or not isinstance(value.get("map"), list):
        raise UnsafeSQLError("Could not validate SQL dataset scope: unsupported CTE structure.")
    entries = value["map"]
    if len(entries) > MAX_SCOPE_CTES:
        raise UnsafeSQLError("SQL dataset scope contains too many CTEs.")
    bindings: list[tuple[str, object]] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            raise UnsafeSQLError("Could not validate SQL dataset scope: invalid CTE binding.")
        definition = entry.get("value")
        if not isinstance(definition, dict) or not isinstance(definition.get("query_node"), dict):
            raise UnsafeSQLError("Could not validate SQL dataset scope: invalid CTE query.")
        bindings.append((entry["key"].casefold(), definition["query_node"]))
    return bindings


def validate_scope_source(
    node: dict[str, object], allowed: frozenset[str], ctes: frozenset[str], catalog: str
) -> None:
    """Admit selected base tables and lexical CTEs, rejecting dynamic data sources."""
    raw_kind = node.get("type")
    kind = raw_kind if isinstance(raw_kind, str) else ""
    if kind in {"TABLE_FUNCTION", "RECURSIVE_CTE_NODE"}:
        raise UnsafeSQLError(
            "Table functions and recursive CTEs are not allowed in selected scope."
        )
    if "alias" in node and "sample" in node and kind not in SCOPED_TABLE_REFS:
        raise UnsafeSQLError("Could not validate SQL dataset scope: unsupported table reference.")
    if kind != "BASE_TABLE":
        return
    table = node.get("table_name")
    schema = node.get("schema_name", "")
    database = node.get("catalog_name", "")
    if not isinstance(table, str) or not isinstance(schema, str) or not isinstance(database, str):
        raise UnsafeSQLError("Could not validate SQL dataset scope: invalid table reference.")
    table, schema, database = table.casefold(), schema.casefold(), database.casefold()
    if not schema and not database and table in ctes:
        return
    if table not in allowed or schema not in {"", "main"} or database not in {"", catalog}:
        raise UnsafeSQLError(SCOPE_DENIED)


def parse_scope_tree(text: str) -> dict[str, object]:
    """Require a bounded, complete native parse instead of accepting an empty AST."""
    if len(text) > MAX_SCOPE_AST_BYTES:
        raise UnsafeSQLError("SQL dataset scope tree exceeds its byte limit.")
    try:
        tree = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise UnsafeSQLError("Could not validate SQL dataset scope.") from exc
    if not isinstance(tree, dict) or tree.get("error") is not False:
        raise UnsafeSQLError("Could not validate SQL dataset scope.")
    statements = tree.get("statements")
    if not isinstance(statements, list) or len(statements) != 1:
        raise UnsafeSQLError("Could not validate SQL dataset scope: missing statement.")
    statement = statements[0]
    if not isinstance(statement, dict) or not isinstance(statement.get("node"), dict):
        raise UnsafeSQLError("Could not validate SQL dataset scope: missing query node.")
    return tree


def validate_scope_tree(tree: object, allowed: frozenset[str], catalog: str) -> None:
    """Walk a bounded native AST with lexical CTE visibility; never recurse."""
    require(bool(catalog), "scope checking needs the current database name")
    pending: list[tuple[object, frozenset[str]]] = [(tree, frozenset())]
    for _ in range(MAX_SCOPE_NODES):
        if not pending:
            return
        value, visible = pending.pop()
        if isinstance(value, dict):
            node = dict(value)
            validate_scope_source(node, allowed, visible, catalog)
            bindings = scope_ctes(node["cte_map"]) if "cte_map" in node else []
            for name, query in bindings:
                pending.append((query, visible))
                visible = visible | {name}
            if len(visible) > MAX_SCOPE_CTES:
                raise UnsafeSQLError("SQL dataset scope contains too many visible CTEs.")
            pending.extend((child, visible) for key, child in node.items() if key != "cte_map")
        elif isinstance(value, list):
            pending.extend((child, visible) for child in value)
        if len(pending) > MAX_SCOPE_NODES:
            raise UnsafeSQLError("SQL dataset scope tree exceeds its size limit.")
    raise UnsafeSQLError("SQL dataset scope tree exceeds its processing limit.")


class QueryWatchdog(Watchdog):
    """Interrupts a DuckDB query that runs longer than a time limit.

    DuckDB has no statement timeout of its own, so we add one.
    """

    def __init__(self, con: duckdb.DuckDBPyConnection, timeout_s: float) -> None:
        super().__init__(name="duckdb-watchdog", timeout_s=timeout_s)
        self._con = con

    @override
    def on_timeout(self) -> None:
        self._con.interrupt()


def relation_columns(relation: duckdb.DuckDBPyRelation) -> list[ColumnInfo]:
    """Read column metadata without evaluating the relation's rows."""
    return [
        ColumnInfo(name=name, type=str(kind))
        for name, kind in zip(relation.columns, relation.types, strict=True)
    ]


class DataStore:
    """Holds the uploaded datasets in DuckDB and runs read-only SQL on them."""

    def __init__(
        self,
        path: str = ":memory:",
        memory_limit: str = MEMORY_LIMIT,
        query_timeout_s: float = QUERY_TIMEOUT_S,
    ) -> None:
        require(query_timeout_s > 0, "query_timeout_s must be positive")
        self._con = duckdb.connect(
            path,
            config={
                "enable_external_access": False,
                "lock_configuration": True,
                "memory_limit": memory_limit,
            },
        )
        # One DuckDB connection shared across web requests: a lock keeps
        # concurrent requests from stepping on each other.
        self._lock = threading.Lock()
        self._timeout_s = query_timeout_s

    def load_csv(self, filename: str, content: bytes) -> DatasetInfo:
        """Parse CSV bytes and store them as a table named after the file.

        Raises:
            DatasetError: If the file is empty, too big, not valid CSV, or
                there are already too many datasets.
        """
        return self._store_upload(filename, parse_csv(content))

    def load_file(self, filename: str, content: bytes) -> DatasetInfo:
        """Load a delimited or flat JSON upload into the same dataset store."""
        df = parse_dataset_file(filename, content)
        try:
            return self._store_upload(filename, df)
        except (duckdb.ConversionException, duckdb.InvalidInputException, UnicodeError) as exc:
            raise DatasetError(
                "Could not import the file as a table. Check the column values."
            ) from exc

    def _store_upload(self, filename: str, df: pd.DataFrame) -> DatasetInfo:
        """Publish parsed upload data under its sanitized table name."""
        table = to_table_name(filename)
        target = quote_identifier(table)
        create = f"CREATE OR REPLACE TABLE {target} AS SELECT * FROM _upload"  # noqa: S608 -- target passed quote_identifier()
        with self._lock:
            existing = self._notes()
            if table not in existing and len(existing) >= MAX_TABLES:
                raise DatasetError(f"There are already {MAX_TABLES} datasets. Remove some first.")
            _ = self._con.register("_upload", df)
            try:
                _ = self._con.execute(create)
            finally:
                _ = self._con.unregister("_upload")
        return self.describe(table)

    def list_tables(self) -> list[str]:
        """Names of all datasets, in alphabetical order."""
        with self._lock:
            return list(self._notes())

    def _require_dataset(self, table: str) -> None:
        """Require a dataset while the connection lock is held."""
        if table not in self._notes():
            raise DatasetError(f"Unknown dataset: {table}")

    def describe_schema(self, table: str) -> DatasetSchema:
        """Return selected table columns without counting or sampling data rows."""
        with self._lock:
            self._require_dataset(table)
            relation = self._con.table(quote_identifier(table))
            return DatasetSchema(name=table, columns=relation_columns(relation))

    def describe(self, table: str, sample_rows: int = 5) -> DatasetInfo:
        """Schema, row count, a few sample rows and the note.

        This is exactly what the AI model sees before it writes SQL.

        Raises:
            DatasetError: If there is no dataset with that name.
        """
        require(0 <= sample_rows <= MAX_SAMPLE_ROWS, f"sample_rows out of range: {sample_rows}")
        with self._lock:
            notes = self._notes()
            if table not in notes:
                raise DatasetError(f"Unknown dataset: {table}")
            relation = self._con.table(quote_identifier(table))
            columns = relation_columns(relation)
            counts = relation.aggregate("count(*)").fetchall()
            sample = relation.limit(sample_rows).df()
        require(len(counts) == 1, "count(*) must return one row")
        row_count = counts[0][0]
        require(isinstance(row_count, int), "count(*) must return an integer")
        info = DatasetInfo(
            name=table, row_count=int(row_count), columns=columns, sample=records(sample)
        )
        if notes[table]:
            info["note"] = notes[table]
        return info

    def _notes(self) -> dict[str, str]:
        """Every dataset with its note ("" for none), by name. The lock must be held."""
        rows = self._con.sql(
            "SELECT table_name, comment FROM duckdb_tables() "
            "WHERE database_name = current_database() AND schema_name = 'main' "
            "ORDER BY table_name"
        ).fetchall()
        return {str(row[0]): str(row[1] or "") for row in rows}

    def stage(self, key: str, columns: Sequence[StagedColumn]) -> None:
        """Create an empty staged table, replacing any staged table with that key."""
        require(0 < len(columns) <= MAX_COLUMNS, f"{len(columns)} columns")
        ddl = ", ".join(f"{quote_identifier(c.name)} {c.stage_type}" for c in columns)
        with self._lock:
            _ = self._con.execute(f"CREATE SCHEMA IF NOT EXISTS {STAGING_SCHEMA}")
            _ = self._con.execute(f"CREATE OR REPLACE TABLE {staged_name(key)} ({ddl})")

    def append(self, key: str, df: pd.DataFrame) -> None:
        """Add rows to a staged table. The DataFrame's columns are in the table's order."""
        insert = f"INSERT INTO {staged_name(key)} SELECT * FROM _upload"  # noqa: S608 -- staged_name() quotes the key
        with self._lock:
            _ = self._con.register("_upload", df)
            try:
                _ = self._con.execute(insert)
            except duckdb.Error as exc:  # such as DuckDB's memory limit
                raise DatasetError(f"Could not store the rows: {exc}") from exc
            finally:
                _ = self._con.unregister("_upload")

    def stage_report(self, key: str, columns: Sequence[StagedColumn]) -> list[ColumnReport]:
        """What publishing would do to each column: values lost and cut, digits of decimals."""
        require(0 < len(columns) <= MAX_COLUMNS, f"{len(columns)} columns")
        aggregates = [expression for c in columns for expression in report_expressions(c)]
        # count(*) makes it one row, even when every other expression is a constant 0.
        query = f"SELECT count(*), {', '.join(aggregates)} FROM {staged_name(key)}"  # noqa: S608 -- built from quoted names and fixed SQL
        with self._lock:
            try:
                found = self._con.execute(query).fetchall()
            except duckdb.Error as exc:
                raise DatasetError(f"Could not check the rows: {exc}") from exc
        require(len(found) == 1, "an aggregate returns one row")
        values = [int(str(value)) for value in found[0][1:]]
        require(len(values) == 4 * len(columns), "four aggregates per column")
        return [
            ColumnReport(
                lost=values[i], cut=values[i + 1], digits=values[i + 2], scale=values[i + 3]
            )
            for i in range(0, len(values), 4)
        ]

    def publish(self, tables: Sequence[StagedTable], marker: str) -> list[str]:
        """Turn staged tables into datasets in one transaction: all of them, or none.

        The new set replaces the old one: every other dataset whose note starts
        with `marker` is dropped. A dataset with another note, such as an
        uploaded CSV, is never replaced.

        Returns:
            The names of the datasets that were dropped.

        Raises:
            DatasetError: If a name belongs to a dataset whose note doesn't start
                with `marker`, there would be too many datasets, or DuckDB
                can't store the rows.
        """
        require(bool(tables) and bool(marker), "nothing to publish")
        require(all(t.note.startswith(marker) for t in tables), "every note starts with the marker")
        with self._lock:
            notes = self._notes()
            stale = self._check_publish(tables, marker, notes)
            statements: list[str] = []
            for table in tables:
                select = ", ".join(
                    f"{cast_expression(c)} AS {quote_identifier(c.name)}" for c in table.columns
                )
                target, source = quote_identifier(table.name), staged_name(table.key)
                statements.append(
                    f"CREATE OR REPLACE TABLE {target} AS SELECT {select} FROM {source}"  # noqa: S608 -- quoted names and fixed SQL
                )
                statements.append(f"COMMENT ON TABLE {target} IS {string_literal(table.note)}")
            statements.extend(f"DROP TABLE {quote_identifier(name)}" for name in stale)
            self._write(statements)
        return stale

    def _check_publish(
        self, tables: Sequence[StagedTable], marker: str, notes: dict[str, str]
    ) -> list[str]:
        """The datasets that publish() drops. The lock must be held.

        Raises:
            DatasetError: If a name belongs to another dataset, or there would
                be too many datasets.
        """
        names = {table.name for table in tables}
        require(len(names) == len(tables), "every staged table has its own name")
        taken = sorted(n for n in names if n in notes and not notes[n].startswith(marker))
        if taken:
            raise DatasetError(
                f"These names belong to other datasets: {', '.join(taken)}. Nothing was replaced."
            )
        stale = [
            name for name, note in notes.items() if note.startswith(marker) and name not in names
        ]
        if len(notes) - len(stale) + len(names - notes.keys()) > MAX_TABLES:
            raise DatasetError(
                f"That would make more than {MAX_TABLES} datasets. Remove some first."
            )
        return stale

    def drop_marked(self, marker: str) -> list[str]:
        """Drop every dataset whose note starts with `marker`, in one transaction.

        Returns:
            The names of the datasets that were dropped.
        """
        require(bool(marker), "a marker")
        with self._lock:
            names = [name for name, note in self._notes().items() if note.startswith(marker)]
            if names:
                self._write([f"DROP TABLE {quote_identifier(name)}" for name in names])
        return names

    def drop_staging(self) -> None:
        """Drop every staged table."""
        with self._lock:
            _ = self._con.execute(f"DROP SCHEMA IF EXISTS {STAGING_SCHEMA} CASCADE")

    def _write(self, statements: Sequence[str]) -> None:
        """Run statements in one transaction: all of them, or none. The lock must be held.

        Raises:
            DatasetError: If DuckDB refuses one.
        """
        require(bool(statements), "nothing to write")
        try:
            _ = self._con.begin()
            try:
                for statement in statements:
                    _ = self._con.execute(statement)
            except BaseException:
                _ = self._con.rollback()  # leave nothing half-written behind
                raise
            _ = self._con.commit()
        except duckdb.Error as exc:
            raise DatasetError(f"Could not store the datasets: {exc}") from exc

    def query_df(
        self,
        sql: str,
        max_rows: int,
        *,
        allowed_tables: Sequence[str] | None = None,
        observed_filters: list[NumericFilter] | None = None,
        require_dataset: bool = False,
    ) -> tuple[pd.DataFrame, bool]:
        """Run one read-only SELECT and return (rows, truncated).

        A supplied dataset allowlist is enforced before the model's query
        executes. It admits selected physical tables, joins, and nonrecursive
        CTEs; dynamic table sources are denied. None keeps standalone behavior.
        Evidence-producing tools also require a selected table used by the query.

        Raises:
            UnsafeSQLError: If the SQL is not a single SELECT, fails, or runs
                longer than the time limit, or violates the selected scope.
        """
        require(0 < max_rows <= MAX_RESULT_ROWS, f"max_rows out of range: {max_rows}")
        require(not require_dataset or allowed_tables is not None, "dataset evidence needs a scope")
        cleaned = ensure_read_only(sql)
        tree: dict[str, object] | None = None
        with self._lock:
            watchdog = QueryWatchdog(self._con, self._timeout_s)
            watchdog.start()
            try:
                if allowed_tables is not None:
                    tree = self._ensure_selected_scope(cleaned, allowed_tables)
                # Bind only after scope validation. DuckDB excludes unused CTEs
                # from the required tables, so merely naming a dataset is insufficient.
                if require_dataset and not self._con.get_table_names(cleaned):
                    raise UnsafeSQLError("This analysis query must read a selected dataset.")
                # Ask for one extra row so we can tell the caller the result was cut off.
                df = self._con.sql(cleaned).limit(max_rows + 1).df()
            except duckdb.InterruptException as exc:
                raise UnsafeSQLError(
                    f"The query ran longer than {self._timeout_s:.0f} seconds and was stopped. "
                    "Filter or aggregate more, and avoid joins that multiply rows."
                ) from exc
            except duckdb.Error as exc:
                # Return the database's own message: the agent reads it and fixes its SQL.
                raise UnsafeSQLError(f"SQL error: {exc}") from exc
            finally:
                _ = watchdog.finish()
        if observed_filters is not None and tree is not None:
            observed_filters.extend(extract_numeric_filters(tree))
        return df.head(max_rows), len(df) > max_rows

    def _ensure_selected_scope(self, sql: str, allowed_tables: Sequence[str]) -> dict[str, object]:
        """Check native references before binding or executing any model-written SQL.

        Called with the datastore lock held. Native parsing rejects dynamic
        sources without binding their arguments. Nonrecursive
        CTE names are visible only in their lexical scope and after definition.
        This is a per-analysis dataset boundary, not user/tenant authentication.
        """
        rows = self._con.execute(
            "SELECT json_serialize_sql(?), current_database(), "
            "(SELECT coalesce(list(table_name), []::VARCHAR[]) FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE')",
            [sql],
        ).fetchall()
        if len(rows) != 1:
            raise UnsafeSQLError("Could not validate SQL dataset scope.")
        row = rows[0]
        if (
            len(row) != SCOPE_INSPECTION_COLUMNS
            or not isinstance(row[0], str)
            or not isinstance(row[1], str)
            or not isinstance(row[2], list)
        ):
            raise UnsafeSQLError("Could not validate SQL dataset scope.")
        tree = parse_scope_tree(row[0])
        allowed = frozenset(name.casefold() for name in allowed_tables)
        known = frozenset(name.casefold() for name in row[2] if isinstance(name, str))
        if not allowed.issubset(known):
            raise UnsafeSQLError("Selected scope contains an unknown or unsupported dataset.")
        validate_scope_tree(tree, allowed, row[1].casefold())
        return tree

    def run_query(
        self,
        sql: str,
        max_rows: int,
        *,
        allowed_tables: Sequence[str] | None = None,
        observed_filters: list[NumericFilter] | None = None,
        require_dataset: bool = False,
    ) -> QueryPayload:
        """Run one read-only SELECT and return the result in a JSON-ready shape."""
        df, truncated = self.query_df(
            sql,
            max_rows,
            allowed_tables=allowed_tables,
            observed_filters=observed_filters,
            require_dataset=require_dataset,
        )
        return QueryPayload(
            columns=[str(c) for c in df.columns],
            rows=records(df),
            row_count=len(df),
            truncated=truncated,
        )
