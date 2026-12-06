"""Test doubles for the Postgres import: a database that answers from Python objects.

The fake answers the same fixed catalog queries as Postgres would, so the tests
check OUR code: which tables are chosen, how rows are staged and converted,
and that every limit holds. tests/test_postgres_live.py runs the same import
against a real Postgres server.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field

from app import postgres as pg
from app.postgres import Batches, Database, PostgresError, PostgresSettings, Query, Row

# superuser, CREATEROLE, CREATEDB, BYPASSRLS, REPLICATION, risky roles: a role that may only read.
READER: tuple[object, ...] = (False, False, False, False, False, [])
# The settings as Postgres writes them after SETTINGS_SQL, in its order.
PINNED: Row = (
    "pg_catalog, pg_temp",
    "1min",
    "5s",
    "2min",
    "UTF8",
    "UTC",
    "ISO, YMD",
    "iso_8601",
    "3",
    "hex",
)
CANCEL_WAIT_S = 5.0
QUERY_NAMES = (
    "SETTINGS_SQL",
    "CURRENT_SETTINGS_SQL",
    "ROLE_SQL",
    "OWNED_SQL",
    "RIGHTS_SQL",
    "NAMED_TABLES_SQL",
    "FOUND_TABLES_SQL",
    "COLUMNS_SQL",
)


def catalog_column(name: str, base_type: str, full_type: str) -> Row:
    """A column as COLUMNS_SQL returns it: name, type name, whether pg_catalog's, full type."""
    schema, _, type_name = base_type.rpartition(".")
    return (name, type_name, schema == "", full_type)


@dataclass
class FakeTable:
    """A table in the fake database: its columns as the catalog describes them, and its rows.

    Each row holds the values as Postgres sends them after select_expression():
    integers, booleans, and text for every other kind. Binary columns are left
    out of the rows, as they are left out of the query.

    A column's base type is a type of Postgres's own, such as "int4", or a
    type outside pg_catalog with its schema, such as "shop.mood".
    """

    schema: str
    name: str
    columns: list[tuple[str, str, str]]  # name, base type, full type
    rows: list[Row] = field(default_factory=list)
    oid: int = 0
    estimate: float = -1.0
    kind: str = "r"
    readable: bool = True
    meddles: bool = False  # reading its rows changes the settings, as a view's code could

    def catalog_row(self) -> Row:
        """The table as NAMED_TABLES_SQL and FOUND_TABLES_SQL return it."""
        return (self.oid, self.schema, self.name, self.kind, self.estimate, self.readable)


class FakeDatabase:
    """Answers the import's queries from FakeTables, and streams their rows."""

    def __init__(self, tables: Sequence[FakeTable], role: Row = READER) -> None:
        self.tables = list(tables)
        for index, table in enumerate(self.tables, start=1):
            table.oid = table.oid or 1000 + index
        self.role = role
        self.owned: list[str] = []  # what the role owns, as OWNED_SQL describes it
        self.rights: list[str] = []  # where it may do more than read (RIGHTS_SQL)
        self.settings: Row = ()
        self.queries: list[str] = []  # the name of each query, in order: "ROLE_SQL", ...
        self.snapshot_queries: list[str] = []
        self.current: FakeTable | None = None
        self.cancelled = threading.Event()
        self.closed = False
        self.slow = False  # batches() waits until cancel() is called, like a slow query

    def rows(self, query: Query, params: Sequence[object], max_rows: int) -> list[Row]:
        found = self._answer(query, params)
        if len(found) > max_rows:
            raise PostgresError(f"The database returned more than {max_rows:,} rows.")
        return found

    def _answer(self, query: Query, params: Sequence[object]) -> list[Row]:
        self.queries.extend(name for name in QUERY_NAMES if getattr(pg, name) is query)
        if query is pg.SETTINGS_SQL:
            assert params == pg.SETTINGS
            self.settings = PINNED
            return [PINNED]
        if query is pg.CURRENT_SETTINGS_SQL:
            return [self.settings]
        if query is pg.ROLE_SQL:
            return [self.role]
        if query is pg.OWNED_SQL or query is pg.RIGHTS_SQL:
            found = self.owned if query is pg.OWNED_SQL else self.rights
            limit = params[0]
            assert isinstance(limit, int)
            return [(label,) for label in found[:limit]]
        return self._tables_answer(query, params)

    def _tables_answer(self, query: Query, params: Sequence[object]) -> list[Row]:
        if query is pg.NAMED_TABLES_SQL:
            schemas, names = params[0], params[1]
            assert isinstance(schemas, list)
            assert isinstance(names, list)
            wanted = set(zip(schemas, names, strict=True))
            return [t.catalog_row() for t in self.tables if (t.schema, t.name) in wanted]
        if query is pg.FOUND_TABLES_SQL:
            schemas = params[0]
            assert isinstance(schemas, list)
            found = [t for t in self.tables if t.schema in schemas and t.kind != "v"]
            return [t.catalog_row() for t in found if t.readable]
        if query is pg.COLUMNS_SQL:
            self.current = next(t for t in self.tables if t.oid == params[0])
            return [catalog_column(*column) for column in self.current.columns]
        raise AssertionError(f"unexpected query: {query!r}")

    def batches(self, query: Query, size: int, max_batches: int) -> Batches:
        assert self.current is not None, "the columns are read before the rows"
        self.queries.append("snapshot")
        self.snapshot_queries.append(query.as_string(None))
        if self.slow:
            assert self.cancelled.wait(CANCEL_WAIT_S), "the watchdog should cancel the query"
            raise PostgresError(pg.query_failure("57014"))
        if self.current.meddles:
            self.settings = ("public", *PINNED[1:])
        rows = self.current.rows
        for start in range(0, len(rows), size)[:max_batches]:
            yield rows[start : start + size]

    def cancel(self) -> None:
        self.cancelled.set()

    def close(self) -> None:
        self.closed = True


class FakeConnector:
    """Hands out one FakeDatabase, or fails like a connection that can't be made."""

    def __init__(
        self, database: FakeDatabase | None = None, error: PostgresError | None = None
    ) -> None:
        self.database = database
        self.error = error
        self.connects = 0

    def connect(self, settings: PostgresSettings) -> Database:
        assert settings.url
        self.connects += 1
        if self.error is not None:
            raise self.error
        assert self.database is not None
        return self.database


def orders_table() -> FakeTable:
    """A table with a column of every kind, and values that test the edges."""
    return FakeTable(
        schema="public",
        name="orders",
        columns=[
            ("id", "int4", "integer"),
            ("amount", "numeric", "numeric(10,2)"),
            ("ratio", "numeric", "numeric"),
            ("price", "money", "money"),
            ("score", "float8", "double precision"),
            ("paid", "bool", "boolean"),
            ("day", "date", "date"),
            ("at", "timestamp", "timestamp without time zone"),
            ("at_tz", "timestamptz", "timestamp with time zone"),
            ("Comment", "text", "text"),
            ("photo", "bytea", "bytea"),
        ],
        rows=[
            (1, "12.50", "0.125", "3.99", "2.5e-05", True, "2025-01-31", "2025-01-31 12:00:00",
             "2025-01-31 10:00:00", "hello"),
            (2, "NaN", "-7", "-1.00", "NaN", False, "infinity", "0044-03-15 12:00:00 BC",
             None, "x" * 10_001),
            (3, None, None, None, None, None, None, None, None, None),
        ],
    )  # fmt: skip


def small_table(name: str, schema: str = "public", rows: int = 2) -> FakeTable:
    """A small table with an id and a name."""
    return FakeTable(
        schema=schema,
        name=name,
        columns=[("id", "int8", "bigint"), ("name", "text", "text")],
        rows=[(index, f"row {index}") for index in range(1, rows + 1)],
    )
