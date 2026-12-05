"""Import tables from your own Postgres database, as read-only snapshots.

In one sentence: our code copies the tables you choose from Postgres into
DuckDB, and the agent analyzes the copies. The SQL that the AI writes never
reaches your database.

Why not let the agent query Postgres directly? A read-only transaction stops
writes, but not every side effect. We tried it: a read-only SELECT can still
end other database sessions (`pg_terminate_backend`), send notifications
(`pg_notify`) and take locks. A model that reads untrusted data can be talked
into writing such SQL (prompt injection), so it should never run SQL on a
database that matters. Copies also keep one SQL dialect for the agent, and let
it join your Postgres tables with uploaded CSV files.

Safety model:
1. The connection string comes only from the environment (POSTGRES_URL), never
   from a web request. So nobody can make the server connect somewhere else,
   and the password never travels through the browser.
2. TLS is checked by default (sslmode=verify-full), so nobody on the network
   can read the rows or pose as the database.
3. Postgres runs only the few fixed queries in this file. Table and column
   names are always quoted by psycopg's `sql.Identifier`, never pasted in, and
   only Postgres's own functions and casts are used: search_path is
   pg_catalog, set again before every table, and a type counts as one of
   Postgres's own only when it lives in pg_catalog. A column of a type that
   someone created, such as an enum, becomes text through the type's output
   function, because a cast to text could run code that the type's owner wrote.
4. One read-only transaction (REPEATABLE READ) reads every table, so all the
   tables come from the same moment, and nothing can be written.
5. The role must only read: a superuser, a role with powers such as
   CREATEROLE, a role that owns anything in the database, and a role with any
   right beyond reading, anywhere in the database, are refused. So is a role
   that could use such powers or rights through a role it is a member of.
6. Without POSTGRES_TABLES, only tables owned by trusted roles are imported.
   Importing a view runs its SQL, so views are imported only when you list them.
7. Every import has limits (Power of Ten rule 3): tables, rows, columns, cells,
   text, the memory of one fetch, and a time limit that cancels the query.
8. Rows go to a staging area in DuckDB first. The new snapshots replace the
   old ones all at once, in one transaction, or not at all.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Generator, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, Literal, Protocol, TypedDict, override

import certifi
import pandas as pd
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import TupleRow

from app.datastore import (
    CUT_MARK,
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_DECIMAL_DIGITS,
    MAX_NOTE_CHARS,
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_ROWS,
    SNAPSHOT_PREFIX,
    Cast,
    ColumnReport,
    DataStore,
    StagedColumn,
    StagedTable,
    StageType,
    to_identifier,
    unique_names,
)
from app.invariants import require
from app.watchdog import Watchdog

logger = logging.getLogger(__name__)

MAX_IMPORT_TABLES: Final = 20
MAX_IMPORT_ROWS: Final = MAX_UPLOAD_ROWS
MAX_IMPORT_COLUMNS: Final = MAX_COLUMNS
MAX_IMPORT_CELLS: Final = 10_000_000  # rows x columns, per table
MAX_IMPORT_TEXT_CHARS: Final = MAX_UPLOAD_BYTES  # all the text of one table, like one CSV file
MAX_TOTAL_CELLS: Final = 4 * MAX_IMPORT_CELLS  # all the tables of one import together
MAX_TOTAL_TEXT_CHARS: Final = 4 * MAX_IMPORT_TEXT_CHARS
MAX_NUMBER_CHARS: Final = 100  # a longer number can't be stored exactly anyway
MAX_FLOAT_CHARS: Final = 32  # a float as text, such as -1.7976931348623157e+308
MAX_TIME_CHARS: Final = 40  # a date or time as text, such as 2025-01-31 12:00:00.123456
MAX_SETTING_CHARS: Final = 10_000
MAX_NAME_BYTES: Final = 63  # Postgres's limit for a name
MAX_LABEL_CHARS: Final = 140
MAX_LOG_CHARS: Final = 300
# One fetch holds at most this much, even if every text is as long as allowed:
# libpq's copy of the bytes plus Python's strings, up to 8 bytes per character.
BATCH_BYTES: Final = 64 * 2**20
BYTES_PER_CHAR: Final = 8
BYTES_PER_VALUE: Final = 64
MAX_BATCH_ROWS: Final = 10_000
CONNECT_TIMEOUT_S: Final = 10
STATEMENT_TIMEOUT_MS: Final = 60_000
LOCK_TIMEOUT_MS: Final = 5_000
IDLE_TIMEOUT_MS: Final = 120_000  # longer than a wait for the DataStore's lock
IMPORT_DEADLINE_S: Final = 240.0  # under the 300 seconds that the web UI's server waits
COOLDOWN_S: Final = 15.0  # between two imports, so that clicks can't flood the database
CANCEL_TIMEOUT_S: Final = 10.0
ESTIMATE_MARGIN: Final = 1.5  # Postgres's row count is a guess: refuse early only when far over
KEEPALIVE_IDLE_S: Final = 30
KEEPALIVE_INTERVAL_S: Final = 10
KEEPALIVE_COUNT: Final = 3
TCP_USER_TIMEOUT_MS: Final = 60_000  # give up on a connection that stopped answering
APP_NAME: Final = "ai-data-analyst"
SNAPSHOT_NOTE: Final = "Snapshot of the Postgres table"
DEFAULT_SCHEMA: Final = "public"
DEFAULT_SCHEMAS: Final = (DEFAULT_SCHEMA,)
# Built-in and cloud roles whose members may do more than read: change or lock
# any table, end other sessions, force a checkpoint, reach the server's files
# and programs or other servers, or own the database.
RISKY_ROLES: Final = (
    "pg_write_all_data",
    "pg_maintain",
    "pg_signal_backend",
    "pg_checkpoint",
    "pg_signal_autovacuum_worker",
    "pg_execute_server_program",
    "pg_read_server_files",
    "pg_write_server_files",
    "pg_create_subscription",
    "pg_database_owner",
    "rds_superuser",
    "cloudsqlsuperuser",
    "azure_pg_admin",
    "alloydbsuperuser",
)
SOURCE_FIELDS: Final = 6  # the columns of a row from NAMED_TABLES_SQL or FOUND_TABLES_SQL
ROLE_FIELDS: Final = 6
MAX_NAMED: Final = 10  # the most objects that one message names
MAX_DOMAIN_DEPTH: Final = 16  # domains based on domains: the longest chain that is followed
COLUMN_FIELDS: Final = 4

# A name as SQL writes it: "Quoted" (a quote inside is doubled) or plain.
_NAME_PART: Final = r'"(?:[^"\x00]|"")+"|[A-Za-z_][A-Za-z0-9_$]*'
_NAME: Final = re.compile(_NAME_PART)
_QUALIFIED_NAME: Final = re.compile(rf"({_NAME_PART})(?:\s*\.\s*({_NAME_PART}))?")
_LOWERCASE_NAME: Final = re.compile(r"[a-z_][a-z0-9_$]*")
_NUMERIC_TYPE: Final = re.compile(r"numeric\((\d+),(\d+)\)")
_CONTROL_CHARS: Final = re.compile(r"[\x00-\x1f\x7f]")
# libpq's messages for a failed login, and for TLS problems (lowercase).
_AUTH_FAILURE: Final = re.compile(
    r'authentication failed|no password supplied|role "[^"]*" does not exist'
)
_TLS_FAILURE: Final = re.compile(r"\bssl\b|certificate")

type Kind = Literal[
    "integer",
    "float",
    "decimal",
    "money",
    "boolean",
    "date",
    "timestamp",
    "utc",
    "text",
    "custom",
    "skip",
]
type Row = tuple[object, ...]
type Query = sql.SQL | sql.Composed  # what psycopg runs: never a string pasted together
type Batches = Generator[list[Row], None, None]
type Tls = Literal["verified", "unverified", "off"]

# Postgres's own base types (in pg_catalog) by name. Its other types (text,
# arrays, JSON, ...) are text. A type outside pg_catalog is "custom", whatever
# its name (see read_column).
TYPE_KINDS: Final[MappingProxyType[str, Kind]] = MappingProxyType(
    {
        "int2": "integer",
        "int4": "integer",
        "int8": "integer",
        "float4": "float",
        "float8": "float",
        "numeric": "decimal",
        "money": "money",
        "bool": "boolean",
        "date": "date",
        "timestamp": "timestamp",
        "timestamptz": "utc",
        "bytea": "skip",
    }
)
# How each kind travels into DuckDB's staging area. Numbers other than
# integers, and times, travel as text. DuckDB checks and converts them when
# they are published, and counts the values it can't store, such as NaN.
STAGE_TYPES: Final[MappingProxyType[Kind, StageType]] = MappingProxyType(
    {
        "integer": "BIGINT",
        "float": "VARCHAR",
        "boolean": "BOOLEAN",
        "decimal": "VARCHAR",
        "money": "VARCHAR",
        "date": "VARCHAR",
        "timestamp": "VARCHAR",
        "utc": "VARCHAR",
        "text": "VARCHAR",
        "custom": "VARCHAR",
    }
)
# What each kind becomes when it is published (see datastore.cast_expression).
STAGE_CASTS: Final[MappingProxyType[Kind, Cast]] = MappingProxyType(
    {
        "float": "double",
        "decimal": "decimal",
        "money": "decimal",
        "date": "date",
        "timestamp": "timestamp",
        "utc": "timestamp",
        "text": "text",
        "custom": "text",
    }
)
# pandas types that keep a missing value missing. An integer column with a
# NULL would otherwise become floats, which round big integers.
PANDAS_TYPES: Final[MappingProxyType[StageType, str]] = MappingProxyType(
    {"BIGINT": "Int64", "BOOLEAN": "boolean", "VARCHAR": "string"}
)
# How Postgres sends a column of each kind ({} is its quoted name). Text is
# cut to MAX_CELL_CHARS + 1 characters (see select_expression).
SELECT_TEMPLATES: Final[MappingProxyType[Kind, sql.SQL]] = MappingProxyType(
    {
        "integer": sql.SQL("{}::bigint"),
        "float": sql.SQL("{}::text"),  # every digit, as extra_float_digits is 3
        "boolean": sql.SQL("{}"),
        "decimal": sql.SQL("{}::text"),
        "money": sql.SQL("{}::numeric::text"),
        "date": sql.SQL("{}::text"),
        "timestamp": sql.SQL("{}::text"),
        "utc": sql.SQL("({} AT TIME ZONE 'UTC')::text"),
    }
)
# The most characters that one value of a kind can have as text.
STAGE_CHARS: Final[MappingProxyType[Kind, int]] = MappingProxyType(
    {
        "float": MAX_FLOAT_CHARS,
        "decimal": MAX_NUMBER_CHARS,
        "money": MAX_NUMBER_CHARS,
        "date": MAX_TIME_CHARS,
        "timestamp": MAX_TIME_CHARS,
        "utc": MAX_TIME_CHARS,
        "text": MAX_CELL_CHARS + 1,  # one more, so that DuckDB sees which texts were cut
        "custom": MAX_CELL_CHARS + 1,
    }
)

# Settings for this transaction only (is_local = true): only Postgres's own
# functions are found, every query has time limits, and text, times, intervals,
# floats and bytes are written the same way on every server. They are set again
# before every table, because a listed view or a row-level security policy runs
# its own code, which may change them. set_config() returns each new value.
SETTINGS_SQL: Final = sql.SQL(
    "SELECT pg_catalog.set_config('search_path', 'pg_catalog, pg_temp', true), "
    "pg_catalog.set_config('statement_timeout', %s, true), "
    "pg_catalog.set_config('lock_timeout', %s, true), "
    "pg_catalog.set_config('idle_in_transaction_session_timeout', %s, true), "
    "pg_catalog.set_config('client_encoding', 'UTF8', true), "
    "pg_catalog.set_config('TimeZone', 'UTC', true), "
    "pg_catalog.set_config('DateStyle', 'ISO, YMD', true), "
    "pg_catalog.set_config('IntervalStyle', 'iso_8601', true), "
    "pg_catalog.set_config('extra_float_digits', '3', true), "
    "pg_catalog.set_config('bytea_output', 'hex', true)"
)
SETTINGS: Final = (str(STATEMENT_TIMEOUT_MS), str(LOCK_TIMEOUT_MS), str(IDLE_TIMEOUT_MS))
# The same settings as they are now, in the same order: after a table, they
# show whether its code changed them while its rows were read.
CURRENT_SETTINGS_SQL: Final = sql.SQL(
    "SELECT pg_catalog.current_setting('search_path'), "
    "pg_catalog.current_setting('statement_timeout'), "
    "pg_catalog.current_setting('lock_timeout'), "
    "pg_catalog.current_setting('idle_in_transaction_session_timeout'), "
    "pg_catalog.current_setting('client_encoding'), "
    "pg_catalog.current_setting('TimeZone'), "
    "pg_catalog.current_setting('DateStyle'), "
    "pg_catalog.current_setting('IntervalStyle'), "
    "pg_catalog.current_setting('extra_float_digits'), "
    "pg_catalog.current_setting('bytea_output')"
)
# The roles whose powers and rights the login may use: every role that the
# login (SESSION_USER) or the current role is a member of, themselves included.
# A member may use the rights of a role, or become it with SET ROLE. The login
# counts too: with `options=-c role=reader`, a superuser could log in as itself
# and then act as the reader, and become itself again at any time.
_USED_ROLES: Final = sql.SQL(
    "used AS (SELECT r.oid, r.rolname, r.rolsuper, r.rolcreaterole, r.rolcreatedb, "
    "r.rolbypassrls, r.rolreplication FROM pg_roles AS r "
    "WHERE pg_has_role(SESSION_USER, r.oid, 'MEMBER') "
    "OR pg_has_role(CURRENT_USER, r.oid, 'MEMBER'))"
)
# The powers of those roles, and the risky roles among them.
ROLE_SQL: Final = (
    sql.SQL("WITH ")
    + _USED_ROLES
    + sql.SQL(
        " SELECT bool_or(u.rolsuper), bool_or(u.rolcreaterole), bool_or(u.rolcreatedb), "
        "bool_or(u.rolbypassrls), bool_or(u.rolreplication), ARRAY(SELECT v.rolname::text "
        "FROM used AS v WHERE v.rolname::text = ANY(%s) ORDER BY 1) FROM used AS u"
    )
)
# What those roles own in this database, and the database itself, as
# Postgres describes each object, such as "type shop.status". An owner may
# change or drop what it owns, and with it what depends on it: a type's owner
# may rename the values of an enum that a table uses, or drop the column. The
# whole database counts, not only the imported tables, because such
# dependencies are many, and a role that only reads needs to own nothing.
# (pg_shdepend lists every owner except the bootstrap superuser, which
# ROLE_SQL refuses anyway.)
OWNED_SQL: Final = (
    sql.SQL("WITH ")
    + _USED_ROLES
    + sql.SQL(
        ", db AS (SELECT d.oid FROM pg_database AS d WHERE d.datname = current_database()) "
        "SELECT pg_describe_object(s.classid, s.objid, s.objsubid) FROM pg_shdepend AS s "
        "WHERE s.deptype = 'o' AND s.refclassid = 'pg_authid'::regclass "
        "AND s.refobjid IN (SELECT u.oid FROM used AS u) "
        "AND (s.dbid IN (SELECT db.oid FROM db) OR (s.classid = 'pg_database'::regclass "
        "AND s.objid IN (SELECT db.oid FROM db))) ORDER BY 1 LIMIT %s"
    )
)
# Where those roles, or PUBLIC (every role), hold a right beyond reading: on a
# table, view, sequence or column, anything but SELECT; on a schema, CREATE; on
# this database, CREATE; on a large object, UPDATE. A grant option counts too:
# with it, the role may hand its rights to others. Again the whole database
# counts: Postgres checks the right on the table that a statement names, so a
# change through a parent table, a view, or a foreign key that cascades
# reaches an imported table all the same. Postgres's own catalogs are left
# out: there, PUBLIC may only UPDATE pg_settings, which sets the session's own
# settings, as SET does.
RIGHTS_SQL: Final = (
    sql.SQL("WITH ")
    + _USED_ROLES
    + sql.SQL(
        ", acls(classid, objid, objsubid, acl, allowed) AS ("
        "SELECT 'pg_class'::regclass, c.oid, 0, c.relacl, '{SELECT}'::text[] "
        "FROM pg_class AS c WHERE c.relacl IS NOT NULL AND c.relnamespace NOT IN "
        "('pg_catalog'::regnamespace, 'information_schema'::regnamespace) "
        "UNION ALL SELECT 'pg_class'::regclass, c.oid, a.attnum, a.attacl, '{SELECT}' "
        "FROM pg_attribute AS a JOIN pg_class AS c ON c.oid = a.attrelid "
        "WHERE a.attacl IS NOT NULL AND c.relnamespace NOT IN "
        "('pg_catalog'::regnamespace, 'information_schema'::regnamespace) "
        "UNION ALL SELECT 'pg_namespace'::regclass, n.oid, 0, n.nspacl, '{USAGE}' "
        "FROM pg_namespace AS n WHERE n.nspacl IS NOT NULL "
        "UNION ALL SELECT 'pg_database'::regclass, d.oid, 0, d.datacl, '{CONNECT,TEMPORARY}' "
        "FROM pg_database AS d WHERE d.datname = current_database() AND d.datacl IS NOT NULL "
        "UNION ALL SELECT 'pg_largeobject'::regclass, l.oid, 0, l.lomacl, '{SELECT}' "
        "FROM pg_largeobject_metadata AS l WHERE l.lomacl IS NOT NULL) "
        "SELECT DISTINCT pg_describe_object(o.classid, o.objid, o.objsubid) "
        "FROM acls AS o, aclexplode(o.acl) AS x "
        "WHERE (x.grantee = 0 OR x.grantee IN (SELECT u.oid FROM used AS u)) "
        "AND (x.is_grantable OR x.privilege_type <> ALL(o.allowed)) ORDER BY 1 LIMIT %s"
    )
)
_TABLE_COLUMNS: Final = sql.SQL(
    "SELECT c.oid, n.nspname, c.relname, c.relkind, c.reltuples, "
    "has_any_column_privilege(c.oid, 'SELECT') "
    "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
)
# The tables, views and foreign tables named in POSTGRES_TABLES.
NAMED_TABLES_SQL: Final = _TABLE_COLUMNS + sql.SQL(
    "JOIN ROWS FROM (unnest(%s::text[]), unnest(%s::text[])) AS w(s, t) "
    "ON n.nspname::text = w.s AND c.relname::text = w.t "
    "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') LIMIT %s"
)
# Without POSTGRES_TABLES: the tables (not views) in the schemas, owned by the
# database's owner or POSTGRES_OWNERS, with a column that this role may read
# and that isn't binary. A partition is left out (its table holds its rows),
# and so is a table that belongs to an extension. (This role owns no table:
# OWNED_SQL has checked that.)
FOUND_TABLES_SQL: Final = _TABLE_COLUMNS + sql.SQL(
    "WHERE c.relkind IN ('r', 'p', 'm') AND NOT c.relispartition "
    "AND n.nspname::text = ANY(%s) AND has_any_column_privilege(c.oid, 'SELECT') "
    "AND (c.relowner = (SELECT d.datdba FROM pg_database AS d "
    "WHERE d.datname = current_database()) "
    "OR c.relowner IN (SELECT r.oid FROM pg_roles AS r WHERE r.rolname::text = ANY(%s))) "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend AS e WHERE e.classid = 'pg_class'::regclass "
    "AND e.objid = c.oid AND e.deptype = 'e') "
    "AND EXISTS (SELECT 1 FROM pg_attribute AS a JOIN pg_type AS t ON t.oid = a.atttypid "
    "WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
    "AND has_column_privilege(c.oid, a.attnum, 'SELECT') "
    "AND coalesce(nullif(t.typbasetype, 0), t.oid) <> 'bytea'::regtype) "
    "ORDER BY n.nspname, c.relname LIMIT %s"
)
# The columns of one table that this role may read: each one's base type,
# whether that type is one of Postgres's own (it lives in pg_catalog, where
# only a superuser can create one), and its full type, such as numeric(12,2).
# A domain counts as the type at the bottom of its chain: a domain may be
# based on another domain. The walk stops after MAX_DOMAIN_DEPTH steps; a
# deeper domain counts as a type that someone created.
COLUMNS_SQL: Final = sql.SQL(
    "WITH RECURSIVE chain(attnum, oid, typmod, depth) AS ("
    "SELECT a.attnum, a.atttypid, a.atttypmod, 0 FROM pg_attribute AS a "
    "WHERE a.attrelid = %s::oid AND a.attnum > 0 AND NOT a.attisdropped "
    "UNION ALL SELECT c.attnum, t.typbasetype, t.typtypmod, c.depth + 1 "
    "FROM chain AS c JOIN pg_type AS t ON t.oid = c.oid "
    "WHERE t.typtype = 'd' AND c.depth < %s) "
    "SELECT a.attname, b.typname, b.typnamespace = 'pg_catalog'::regnamespace "
    "AND b.typtype <> 'd', format_type(b.oid, c.typmod) "
    "FROM pg_attribute AS a JOIN chain AS c ON c.attnum = a.attnum "
    "AND c.depth = (SELECT max(d.depth) FROM chain AS d WHERE d.attnum = a.attnum) "
    "JOIN pg_type AS b ON b.oid = c.oid "
    "WHERE a.attrelid = %s::oid AND a.attnum > 0 AND NOT a.attisdropped "
    "AND has_column_privilege(a.attrelid, a.attnum, 'SELECT') "
    "ORDER BY a.attnum LIMIT %s"
)

# Messages for failures. They never hold the password, the host or the user.
AUTH_FAILED: Final = "Postgres refused the login. Check the user and password in POSTGRES_URL."
WRONG_ENCODING: Final = (
    "Postgres sent text that isn't UTF-8: code in the database changed client_encoding "
    "while the rows were read."
)
HOST_REFUSED: Final = (
    "Postgres doesn't accept this login from this computer (see its pg_hba.conf). "
    "If the server only allows TLS, remove sslmode=disable from POSTGRES_URL."
)
TLS_FAILED: Final = (
    "Could not make a verified TLS connection to Postgres. For a database on this "
    "computer or a private network without TLS, add sslmode=disable to POSTGRES_URL. "
    "For a database with its own certificate authority, add "
    "sslrootcert=/path/to/ca.pem (see SECURITY.md)."
)
NO_DATABASE: Final = "The database named in POSTGRES_URL does not exist."
CONNECT_FAILED: Final = (
    "Could not connect to Postgres. Check the host and port in POSTGRES_URL, and that "
    "the database is running. From Docker, a database on your computer is "
    "host.docker.internal."
)
CONNECTION_LOST: Final = "The connection to Postgres was lost."
LEAVE_OUT: Final = " To leave a table out, list the ones to import in POSTGRES_TABLES."
QUERY_FAILURES: Final = MappingProxyType(
    {
        "57014": "Postgres stopped a query that took too long.",
        "42501": "This role may not read it.",
        "55P03": "Another session kept it locked for too long.",
        "42P01": "It doesn't exist any more.",
        "25P02": "An earlier query failed, so the import stopped.",
        "25P03": "The import waited too long between two queries.",
    }
)


class PostgresError(ValueError):
    """An import failed. The message is safe to show: no password, host or user."""


class PostgresConfigError(PostgresError):
    """A POSTGRES_* setting is invalid."""


class ImportBusyError(PostgresError):
    """Another import is running, or one ended a moment ago."""


@dataclass(frozen=True, slots=True)
class TableRef:
    """A table or view in Postgres: its schema and its name, as Postgres stores them."""

    schema: str
    name: str

    @property
    def label(self) -> str:
        """`schema.name` as SQL writes it, safe to show: no control characters, not too long."""
        return safe_text(f"{sql_name(self.schema)}.{sql_name(self.name)}", MAX_LABEL_CHARS)

    def snapshot_name(self) -> str:
        """Its table in DuckDB: pg_orders, or pg_crm_customers outside the public schema."""
        stem = self.name if self.schema == DEFAULT_SCHEMA else f"{self.schema}_{self.name}"
        return to_identifier(f"{SNAPSHOT_PREFIX}{stem}", "pg_table")


@dataclass(frozen=True, slots=True)
class Source:
    """A table to import, as Postgres's catalog describes it."""

    oid: int  # Postgres's own number for the table
    ref: TableRef
    estimate: float  # Postgres's guess of its row count, or -1 if it has none


@dataclass(frozen=True, slots=True)
class Column:
    """One column to import: its name in Postgres, and what it becomes."""

    name: str
    kind: Kind
    precision: int = 0  # "decimal" with numeric(p,s): p, else 0 (DuckDB measures the digits)
    scale: int = 0

    def __post_init__(self) -> None:
        require(0 <= self.scale <= self.precision <= MAX_DECIMAL_DIGITS, "precision and scale")


@dataclass(frozen=True, slots=True)
class PostgresSettings:
    """Where the database is and what to import. repr() leaves the URL out."""

    url: str = field(repr=False)
    tables: tuple[TableRef, ...] = ()
    schemas: tuple[str, ...] = DEFAULT_SCHEMAS
    owners: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require(bool(self.url.strip()), "the Postgres URL must not be empty")
        require(len(self.tables) <= MAX_IMPORT_TABLES, "too many tables")
        require(0 < len(self.schemas) <= MAX_IMPORT_TABLES, "1 to 20 schemas")
        require(len(self.owners) <= MAX_IMPORT_TABLES, "too many owners")


class ImportedTable(TypedDict):
    """A table that was imported."""

    name: str
    source: str
    row_count: int
    note: str


class ImportResult(TypedDict):
    """What one import did."""

    taken_at: str  # when the snapshots were taken, ISO 8601 in UTC
    tables: list[ImportedTable]
    removed: list[str]  # older snapshots that the import dropped


def safe_text(text: str, max_chars: int) -> str:
    """Text from the database, safe to show: no control characters, and not too long."""
    require(max_chars > 1, f"max_chars must be more than 1, got {max_chars}")
    clean = _CONTROL_CHARS.sub("?", text)
    return clean if len(clean) <= max_chars else clean[: max_chars - 1] + "…"


def count_of(count: int, word: str) -> str:
    """A count and its word: 1 row, 25,000 rows."""
    return f"{count:,} {word}" if count == 1 else f"{count:,} {word}s"


def sql_name(name: str) -> str:
    """A name as SQL writes it: orders, or "Orders" in double quotes when it needs them."""
    if _LOWERCASE_NAME.fullmatch(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def split_setting(setting: str, what: str) -> list[str]:
    """Split a setting at its commas, but not at a comma inside "double quotes".

    Raises:
        PostgresConfigError: If the setting is too long.
    """
    if len(setting) > MAX_SETTING_CHARS:
        raise PostgresConfigError(f"{what} is longer than {MAX_SETTING_CHARS:,} characters.")
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    for char in setting:
        if char == '"':
            quoted = not quoted  # "" inside quotes flips twice: still quoted
        if char == "," and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def unquote(part: str, what: str) -> str:
    """A name as Postgres stores it: "Orders" keeps its case, and Orders becomes orders.

    Raises:
        PostgresConfigError: If the name is longer than Postgres allows.
    """
    name = part[1:-1].replace('""', '"') if part.startswith('"') else part.lower()
    if len(name.encode()) > MAX_NAME_BYTES:
        raise PostgresConfigError(f"{what}: a name is longer than {MAX_NAME_BYTES} bytes.")
    return name


def parse_tables(setting: str) -> tuple[TableRef, ...]:
    """Read POSTGRES_TABLES: `orders, crm."Customers"`. A name without a schema is in public.

    Names follow SQL: a plain name means lowercase, and a name in double quotes
    keeps its capitals, spaces and dots.

    Raises:
        PostgresConfigError: If an entry is not a table name, or there are too many.
    """
    entries = split_setting(setting, "POSTGRES_TABLES")
    if len(entries) > MAX_IMPORT_TABLES:
        raise PostgresConfigError(f"POSTGRES_TABLES lists more than {MAX_IMPORT_TABLES} tables.")
    tables: list[TableRef] = []
    for entry in entries:
        found = _QUALIFIED_NAME.fullmatch(entry)
        if found is None:
            raise PostgresConfigError(
                f"POSTGRES_TABLES: {safe_text(entry, MAX_LABEL_CHARS)!r} is not a table name. "
                'Write table or schema.table, with a name in "double quotes" when it has '
                "capitals or other characters."
            )
        first, second = found.group(1), found.group(2)
        if second is None:
            tables.append(TableRef(DEFAULT_SCHEMA, unquote(first, "POSTGRES_TABLES")))
        else:
            schema = unquote(first, "POSTGRES_TABLES")
            tables.append(TableRef(schema, unquote(second, "POSTGRES_TABLES")))
    return tuple(dict.fromkeys(tables))  # without repeats, in the order given


def parse_names(setting: str, what: str) -> tuple[str, ...]:
    """Read a list of schemas or roles: `public, crm`.

    Raises:
        PostgresConfigError: If an entry is not a name, or there are too many.
    """
    entries = split_setting(setting, what)
    if len(entries) > MAX_IMPORT_TABLES:
        raise PostgresConfigError(f"{what} lists more than {MAX_IMPORT_TABLES} names.")
    names: list[str] = []
    for entry in entries:
        if _NAME.fullmatch(entry) is None:
            raise PostgresConfigError(
                f"{what}: {safe_text(entry, MAX_LABEL_CHARS)!r} is not a name."
            )
        names.append(unquote(entry, what))
    return tuple(dict.fromkeys(names))


def settings_from_env() -> PostgresSettings | None:
    """The import settings, or None when POSTGRES_URL is not set.

    Raises:
        PostgresConfigError: If a setting is invalid.
    """
    url = os.environ.get("POSTGRES_URL", "").strip()
    if not url:
        return None
    try:
        _ = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        # The parser's message can quote the URL, password included: don't pass it on.
        raise PostgresConfigError(
            "POSTGRES_URL is not a valid connection string. Use the form "
            # pragma: allowlist nextline secret
            "postgresql://user:password@host:5432/database, with special characters "
            "in the password %-encoded (@ as %40)."
        ) from None
    schemas = parse_names(os.environ.get("POSTGRES_SCHEMAS", ""), "POSTGRES_SCHEMAS")
    return PostgresSettings(
        url=url,
        tables=parse_tables(os.environ.get("POSTGRES_TABLES", "")),
        schemas=schemas or DEFAULT_SCHEMAS,
        owners=parse_names(os.environ.get("POSTGRES_OWNERS", ""), "POSTGRES_OWNERS"),
    )


def tls_parameters(url: str) -> dict[str, str]:
    """TLS settings to add to the URL's own: check the server, unless the URL says otherwise.

    libpq's default (sslmode=prefer) falls back to no TLS without a word, and
    checks no certificate. So we ask for verify-full: TLS, a certificate from a
    trusted authority, and the host name on it. The trusted authorities are
    certifi's list, unless the URL names its own (sslrootcert).
    """
    given = conninfo_to_dict(url)
    extra: dict[str, str] = {}
    mode = str(given.get("sslmode") or "")
    if not mode:
        mode = extra["sslmode"] = "verify-full"
    if mode in {"verify-ca", "verify-full"} and not given.get("sslrootcert"):
        extra["sslrootcert"] = certifi.where()
    return extra


def tls_status(url: str) -> Tls:
    """How the connection is protected: verified TLS, TLS without a check, or none.

    sslmode=prefer and sslmode=allow count as none: they fall back to no TLS
    without a word, for example when someone on the network answers that the
    server has no TLS. The password then travels in the clear.
    """
    mode = str(conninfo_to_dict(url).get("sslmode") or "verify-full")
    if mode == "verify-full":
        return "verified"
    return "unverified" if mode in {"require", "verify-ca"} else "off"


def scrub(message: str, url: str) -> str:
    """A database error message for the log: no password, on one short line."""
    password = str(conninfo_to_dict(url).get("password") or "")
    text = message.replace(url, "POSTGRES_URL")
    text = text.replace(password, "***") if password else text
    lines = text.strip().splitlines()
    return safe_text(lines[0] if lines else "unknown error", MAX_LOG_CHARS)


def connect_failure(message: str) -> str:
    """The message to show for a failed connection.

    libpq gives no error code when a connection fails, so we read its text.
    """
    text = message.lower()
    if "pg_hba.conf" in text:
        return HOST_REFUSED
    if _AUTH_FAILURE.search(text):
        return AUTH_FAILED
    if _TLS_FAILURE.search(text):
        return TLS_FAILED
    if "database" in text and "does not exist" in text:
        return NO_DATABASE
    return CONNECT_FAILED


def query_failure(sqlstate: str | None) -> str:
    """The message to show for a failed query, by its SQLSTATE error code."""
    if sqlstate is None:
        return CONNECTION_LOST
    return QUERY_FAILURES.get(sqlstate, f"Postgres reported an error (SQLSTATE {sqlstate}).")


def too_long(seconds: float) -> str:
    """The message for an import that passed its time limit."""
    return (
        f"The import took longer than {count_of(round(seconds), 'second')} and was stopped. "
        "Import fewer or smaller tables, or a view that sums them up."
    )


def read_column(name: str, type_name: str, builtin: bool, full_type: str) -> Column:
    """What a Postgres column becomes, from its base type and its full type.

    A type's name proves nothing: anyone who may create objects in a schema
    can create a type called bool there. So the name counts only for a type
    of Postgres's own (builtin), and every other type is "custom".
    """
    if not builtin:
        return Column(name, "custom")
    kind = TYPE_KINDS.get(type_name, "text")
    found = _NUMERIC_TYPE.fullmatch(full_type) if kind == "decimal" else None
    if found is not None:
        precision, scale = int(found.group(1)), int(found.group(2))
        if 0 < precision <= MAX_DECIMAL_DIGITS and scale <= precision:
            return Column(name, kind, precision, scale)
    return Column(name, kind)


def select_expression(column: Column) -> sql.Composable:
    """How Postgres sends one column: as a number, a boolean, or text that DuckDB checks."""
    name = sql.Identifier(column.name)
    match column.kind:
        case "decimal" | "money":
            # Every digit, as text. money becomes numeric first: no currency sign.
            value = SELECT_TEMPLATES[column.kind].format(name)
            return sql.SQL("CASE WHEN length({v}) > {n} THEN 'NaN' ELSE {v} END").format(
                v=value, n=sql.Literal(MAX_NUMBER_CHARS)
            )
        case "text":
            # A type of Postgres's own: only a superuser can define its cast to text.
            return sql.SQL("left({}::text, {})").format(name, sql.Literal(MAX_CELL_CHARS + 1))
        case "custom":
            # A type that someone created, such as an enum. Its owner may define
            # a cast to text that runs any code, so we never cast: concat()
            # writes the value with the type's output function, as psql shows
            # it. num_nulls() keeps NULL apart from a row whose fields are all
            # NULL, which IS NULL would mix up.
            return sql.SQL("left(CASE WHEN num_nulls({v}) = 0 THEN concat({v}) END, {n})").format(
                v=name, n=sql.Literal(MAX_CELL_CHARS + 1)
            )
        case _:
            require(column.kind in SELECT_TEMPLATES, f"{column.kind} columns are not read")
            return SELECT_TEMPLATES[column.kind].format(name)


def snapshot_query(table: TableRef, columns: Sequence[Column]) -> sql.Composed:
    """The one query that reads a table's rows: the chosen columns, at most one row too many."""
    require(bool(columns), "a snapshot needs at least one column")
    require(all(column.kind != "skip" for column in columns), "binary columns are left out")
    return sql.SQL("SELECT {} FROM {}.{} LIMIT {}").format(
        sql.SQL(", ").join(select_expression(column) for column in columns),
        sql.Identifier(table.schema),
        sql.Identifier(table.name),
        sql.Literal(MAX_IMPORT_ROWS + 1),
    )


def staged_column(column: Column, name: str) -> StagedColumn:
    """How a column waits in DuckDB's staging area, and what it becomes when published."""
    require(column.kind in STAGE_TYPES, f"{column.kind} columns are not imported")
    cast = STAGE_CASTS.get(column.kind, "keep")
    return StagedColumn(name, STAGE_TYPES[column.kind], cast, column.precision, column.scale)


def batch_rows(columns: Sequence[Column]) -> int:
    """Rows per fetch, so that one fetch holds at most about BATCH_BYTES."""
    require(bool(columns), "at least one column")
    chars = sum(STAGE_CHARS.get(column.kind, 0) for column in columns)
    row_bytes = len(columns) * BYTES_PER_VALUE + chars * BYTES_PER_CHAR
    return max(1, min(MAX_BATCH_ROWS, BATCH_BYTES // row_bytes))


def to_series(cells: Sequence[object], column: StagedColumn) -> pd.Series:
    """One column of a batch, with a type that keeps NULLs as NULLs.

    Raises:
        PostgresError: If Postgres sent a value of another type.
    """
    try:
        return pd.Series(list(cells), dtype=PANDAS_TYPES[column.stage_type])
    except (TypeError, ValueError):
        raise PostgresError(
            f"Postgres sent a value that is not {column.stage_type} for the column {column.name}."
        ) from None


def to_frame(batch: Sequence[Row], staged: Sequence[StagedColumn]) -> pd.DataFrame:
    """One batch of rows as a DataFrame.

    Raises:
        PostgresError: If Postgres sent a value of another type than the column's.
    """
    require(bool(batch), "a batch has at least one row")
    values = list(zip(*batch, strict=True))
    require(len(values) == len(staged), "every row has one value per column")
    data = {
        column.name: to_series(cells, column) for column, cells in zip(staged, values, strict=True)
    }
    return pd.DataFrame(data, columns=[column.name for column in staged])


def text_chars(frame: pd.DataFrame, staged: Sequence[StagedColumn]) -> int:
    """How many characters of text a batch holds, in the columns that stay text.

    Numbers and times also travel as text, but each is short, and the limits on
    cells bound them. Counting them would refuse a long table of dates.
    """
    total = 0
    for column in staged:
        if column.cast == "text":
            total += int(frame[column.name].str.len().sum())
    return total


def settle(column: StagedColumn, report: ColumnReport) -> StagedColumn:
    """Give a measured decimal column its precision, or make it a double if it has too many."""
    if column.cast != "decimal" or column.precision > 0:
        return column
    digits = report["digits"] + report["scale"]
    if digits == 0 or digits > MAX_DECIMAL_DIGITS:
        return replace(column, cast="double")
    return replace(column, precision=digits, scale=report["scale"])


@dataclass(frozen=True, slots=True)
class Job:
    """One table of an import: where it comes from and where it goes."""

    source: Source
    name: str  # the snapshot's name in DuckDB
    key: str  # its name in the staging area
    taken: str  # when the snapshot was taken, in UTC


def snapshot_note(
    job: Job,
    row_count: int,
    columns: Sequence[Column],
    staged: Sequence[StagedColumn],
    reports: Sequence[ColumnReport],
) -> str:
    """The note on a snapshot: where and when it comes from, and what changed on the way.

    The agent reads it too, so it says what an empty or cut value means.
    """
    require(len(staged) == len(reports), "one report per staged column")
    rows = count_of(row_count, "row")
    parts = [f"{SNAPSHOT_NOTE} {job.source.ref.label}, taken {job.taken} UTC, {rows}."]
    if any(column.kind == "utc" for column in columns):
        parts.append("Times that had a time zone are in UTC.")
    lost = sum(report["lost"] for report in reports)
    if lost:
        parts.append(
            f"Left empty because DuckDB can't store them: {count_of(lost, 'value')} "
            "(NaN or infinite numbers, and dates outside the years 1 to 9999)."
        )
    cut = sum(report["cut"] for report in reports)
    if cut:
        parts.append(
            f"Cut to {MAX_CELL_CHARS:,} characters and ending in {CUT_MARK}: "
            f"{count_of(cut, 'text')}."
        )
    approximate = [
        column.name
        for column, report in zip(staged, reports, strict=True)
        if column.cast == "double" and report["digits"] + report["scale"] > MAX_DECIMAL_DIGITS
    ]
    if approximate:
        parts.append(
            f"Numbers with more than {MAX_DECIMAL_DIGITS} digits are approximate in: "
            f"{', '.join(approximate)}."
        )
    skipped = [column.name for column in columns if column.kind == "skip"]
    if skipped:
        parts.append(f"Binary columns left out: {', '.join(skipped)}.")
    return safe_text(" ".join(parts), MAX_NOTE_CHARS)


class Database(Protocol):
    """The few things an import needs from Postgres. Tests pass a fake one.

    Every query runs in the same read-only transaction.
    """

    def rows(self, query: Query, params: Sequence[object], max_rows: int) -> list[Row]:
        """Run one query and return at most max_rows rows.

        Raises:
            PostgresError: If the query fails or returns more than max_rows rows.
        """
        ...

    def batches(self, query: Query, size: int, max_batches: int) -> Batches:
        """Run one query and yield its rows in at most max_batches batches.

        Raises:
            PostgresError: If the query fails.
        """
        ...

    def cancel(self) -> None:
        """Ask Postgres to stop the running query. Safe to call from another thread."""
        ...

    def close(self) -> None:
        """Close the connection, which ends the transaction."""
        ...


class Connector(Protocol):
    """Opens connections to Postgres. Tests pass a fake one."""

    def connect(self, settings: PostgresSettings) -> Database:
        """Open a connection and start its read-only transaction.

        Raises:
            PostgresError: If the connection fails.
        """
        ...


class PsycopgDatabase:
    """A `Database` on a real psycopg connection."""

    def __init__(self, connection: psycopg.Connection[TupleRow], url: str) -> None:
        self._connection = connection
        self._url = url

    def rows(self, query: Query, params: Sequence[object], max_rows: int) -> list[Row]:
        """Run one query and return at most max_rows rows."""
        require(max_rows > 0, f"max_rows must be positive, got {max_rows}")
        try:
            found = self._connection.execute(query, params).fetchmany(max_rows + 1)
        except psycopg.Error as exc:
            raise self._failure(exc) from None
        except UnicodeError:
            raise PostgresError(WRONG_ENCODING) from None
        self._check_encoding()
        if len(found) > max_rows:
            raise PostgresError(f"The database returned more than {max_rows:,} rows.")
        return found

    def batches(self, query: Query, size: int, max_batches: int) -> Batches:
        """Yield the rows of one query in batches, from a cursor on the server."""
        require(size > 0, f"size must be positive, got {size}")
        require(max_batches > 0, f"max_batches must be positive, got {max_batches}")
        try:
            # A named cursor stays on the server, so rows arrive one batch at a time.
            with self._connection.cursor(name="snapshot") as cursor:
                _ = cursor.execute(query)
                for _ in range(max_batches):
                    batch = cursor.fetchmany(size)
                    self._check_encoding()
                    if not batch:
                        return
                    yield batch
        except psycopg.Error as exc:
            raise self._failure(exc) from None
        except UnicodeError:
            raise PostgresError(WRONG_ENCODING) from None

    def cancel(self) -> None:
        """Ask Postgres to stop the running query."""
        try:
            self._connection.cancel_safe(timeout=CANCEL_TIMEOUT_S)
        except psycopg.Error as exc:
            logger.warning("Could not cancel the Postgres query: %s", scrub(str(exc), self._url))

    def close(self) -> None:
        """Close the connection."""
        self._connection.close()

    def _check_encoding(self) -> None:
        """Stop if the text no longer comes as UTF-8: code in the database changed it.

        psycopg reads text in the encoding that Postgres says it sends, so the
        text would arrive with other characters, or not at all.
        """
        if self._connection.info.encoding != "utf-8":
            raise PostgresError(WRONG_ENCODING)

    def _failure(self, exc: psycopg.Error) -> PostgresError:
        """Log the details of a failed query, and return an error that is safe to show."""
        logger.warning("A Postgres query failed: %s", scrub(str(exc), self._url))
        return PostgresError(query_failure(exc.sqlstate))


class PsycopgConnector:
    """A `Connector` for real Postgres servers."""

    def connect(self, settings: PostgresSettings) -> Database:
        """Open a connection with TLS and time limits, and start a read-only transaction."""
        try:
            conninfo = make_conninfo(
                settings.url,
                connect_timeout=CONNECT_TIMEOUT_S,
                application_name=APP_NAME,
                # Before the role's own setting, which may name another encoding.
                client_encoding="UTF8",
                # Notice a connection that died, instead of waiting for it forever.
                keepalives=1,
                keepalives_idle=KEEPALIVE_IDLE_S,
                keepalives_interval=KEEPALIVE_INTERVAL_S,
                keepalives_count=KEEPALIVE_COUNT,
                tcp_user_timeout=TCP_USER_TIMEOUT_MS,
                **tls_parameters(settings.url),
            )
            connection = psycopg.connect(conninfo)
        except psycopg.Error as exc:
            logger.warning("Could not connect to Postgres: %s", scrub(str(exc), settings.url))
            raise PostgresError(connect_failure(str(exc))) from None
        # The first query starts the transaction that every later query shares:
        # BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY.
        connection.read_only = True
        connection.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        database = PsycopgDatabase(connection, settings.url)
        try:
            _ = apply_settings(database)
        except BaseException:
            database.close()
            raise
        return database


def apply_settings(database: Database) -> Row:
    """Set the transaction's settings (see SETTINGS_SQL).

    Returns:
        Their values, as Postgres writes them.

    Raises:
        PostgresError: If the query fails.
    """
    found = database.rows(SETTINGS_SQL, SETTINGS, 1)
    require(len(found) == 1, "one row of settings")
    return found[0]


def check_settings(database: Database, expected: Row) -> None:
    """Stop if the settings are no longer the ones that apply_settings() set.

    A listed view, or a row-level security policy, runs its own code while the
    rows are read, and that code may change them: then dates, numbers or text
    may have been read wrong. (Code that changes them and changes them back
    before the end goes unseen: SECURITY.md says which code runs.)

    Raises:
        PostgresError: If they changed.
    """
    found = database.rows(CURRENT_SETTINGS_SQL, (), 1)
    if found != [expected]:
        raise PostgresError(
            "Code in the database changed the import's settings while the rows were read, "
            "so values may have been read wrong. A view or a row-level security policy "
            "runs code that changes them."
        )


def check_role(database: Database) -> None:
    """Stop if the role may do more than read: a superuser, CREATEROLE, a risky role, ...

    Its powers count, and so do those of every role it is a member of, and of
    the login itself (see ROLE_SQL).

    Raises:
        PostgresError: If it may.
    """
    found = database.rows(ROLE_SQL, (list(RISKY_ROLES),), 1)
    require(len(found) == 1 and len(found[0]) == ROLE_FIELDS, "one row about the role")
    superuser, create_role, create_db, bypass_rls, replication, members = found[0]
    flags = (
        ("superuser", superuser),
        ("CREATEROLE", create_role),
        ("CREATEDB", create_db),
        ("BYPASSRLS", bypass_rls),
        ("REPLICATION", replication),
    )
    require(isinstance(members, list), "the risky roles come as a list")
    roles = [str(member) for member in members] if isinstance(members, list) else []
    powers = [power for power, held in flags if held is True] + roles
    if superuser is True:
        powers = ["superuser"]  # a member of every role, who may do anything: that says it all
    if powers:
        raise PostgresError(
            f"POSTGRES_URL logs in as a role that may do more than read ({', '.join(powers)}), "
            "by itself or through a role it is a member of. "
            "Log in as a role that may only read the tables (see SECURITY.md)."
        )


def to_source(row: Row) -> Source:
    """A table from a row of NAMED_TABLES_SQL or FOUND_TABLES_SQL."""
    require(len(row) == SOURCE_FIELDS, f"{SOURCE_FIELDS} columns per table")
    oid, schema, name, _kind, estimate, _readable = row
    ref = TableRef(schema=str(schema), name=str(name))
    return Source(oid=int(str(oid)), ref=ref, estimate=float(str(estimate)))


def named_sources(database: Database, tables: Sequence[TableRef]) -> list[Source]:
    """The tables named in POSTGRES_TABLES, in the order given.

    Raises:
        PostgresError: If one is missing, or this role may not read it.
    """
    require(0 < len(tables) <= MAX_IMPORT_TABLES, f"{len(tables)} tables")
    schemas, names = [table.schema for table in tables], [table.name for table in tables]
    found = database.rows(NAMED_TABLES_SQL, (schemas, names, len(tables) + 1), len(tables))
    sources: dict[TableRef, Source] = {}
    unreadable: list[str] = []
    for row in found:
        source = to_source(row)
        sources[source.ref] = source
        if row[-1] is not True:
            unreadable.append(source.ref.label)
    missing = [table.label for table in tables if table not in sources]
    if missing:
        raise PostgresError(
            f"Not found: {', '.join(missing)}. Names in POSTGRES_TABLES follow SQL: "
            'write "Orders" in double quotes for a name with capitals.'
        )
    if unreadable:
        raise PostgresError(f"This role may not read: {', '.join(unreadable)}.")
    return [sources[table] for table in tables]


def found_sources(database: Database, settings: PostgresSettings) -> list[Source]:
    """The tables to import when POSTGRES_TABLES is empty (see FOUND_TABLES_SQL).

    Raises:
        PostgresError: If there are none, or too many.
    """
    limit = MAX_IMPORT_TABLES + 1
    params = (list(settings.schemas), list(settings.owners), limit)
    found = database.rows(FOUND_TABLES_SQL, params, limit)
    schemas = ", ".join(sql_name(schema) for schema in settings.schemas)
    if not found:
        raise PostgresError(
            f"Found no table that this role may read in {schemas}. Without POSTGRES_TABLES, "
            "only tables owned by the database's owner, or by a role in POSTGRES_OWNERS, "
            "are imported."
        )
    if len(found) > MAX_IMPORT_TABLES:
        raise PostgresError(
            f"More than {MAX_IMPORT_TABLES} tables in {schemas}. "
            "List the ones to import in POSTGRES_TABLES."
        )
    return [to_source(row) for row in found]


def some_of(labels: Sequence[str]) -> str:
    """The first MAX_NAMED labels, joined, and "…" if there are more."""
    more = ", …" if len(labels) > MAX_NAMED else ""
    return ", ".join(labels[:MAX_NAMED]) + more


def refuse_owner(database: Database) -> None:
    """Stop if the role, or a role it is a member of, owns anything (see OWNED_SQL).

    Raises:
        PostgresError: If it does. The message names what it owns.
    """
    found = database.rows(OWNED_SQL, (MAX_NAMED + 1,), MAX_NAMED + 1)
    if found:
        owned = some_of([str(row[0]) for row in found])
        raise PostgresError(
            f"POSTGRES_URL logs in as a role that owns {owned}, by itself or through a role "
            "it is a member of. An owner may change or drop what it owns, and what depends on "
            "it, such as a column of its type. Log in as a role that owns nothing "
            "(see SECURITY.md)."
        )


def refuse_rights(database: Database) -> None:
    """Stop if the role may do more than read anywhere in the database (see RIGHTS_SQL).

    Raises:
        PostgresError: If it may. The message names where.
    """
    found = database.rows(RIGHTS_SQL, (MAX_NAMED + 1,), MAX_NAMED + 1)
    if found:
        where = some_of([str(row[0]) for row in found])
        raise PostgresError(
            f"POSTGRES_URL logs in as a role that may do more than read in {where}: it, a "
            "role it is a member of, or PUBLIC holds a right there beyond reading, or may "
            "grant its rights to others. Through a parent table, a view or a foreign key, a "
            "change can reach the imported tables. Log in as a role that may only read "
            "(see SECURITY.md)."
        )


def snapshot_names(sources: Sequence[Source]) -> list[str]:
    """The snapshot's name in DuckDB for each table.

    Raises:
        PostgresError: If two tables would get the same name.
    """
    names: dict[str, Source] = {}
    for source in sources:
        name = source.ref.snapshot_name()
        if name in names:
            raise PostgresError(
                f"{names[name].ref.label} and {source.ref.label} would both become {name}. "
                "List only one of them in POSTGRES_TABLES, or import a view with another name."
            )
        names[name] = source
    return list(names)


def read_columns(database: Database, source: Source) -> list[Column]:
    """The columns of a table that this role may read.

    Raises:
        PostgresError: If there are none, or too many.
    """
    limit = MAX_IMPORT_COLUMNS + 1
    found = database.rows(COLUMNS_SQL, (source.oid, MAX_DOMAIN_DEPTH, source.oid, limit), limit)
    if not found:
        raise PostgresError("This role may not read any of its columns.")
    if len(found) > MAX_IMPORT_COLUMNS:
        raise PostgresError(f"It has more than {MAX_IMPORT_COLUMNS:,} columns.")
    require(all(len(row) == COLUMN_FIELDS for row in found), "four fields per column")
    return [read_column(str(row[0]), str(row[1]), row[2] is True, str(row[3])) for row in found]


class Budget:
    """What one import may still use: time, and the cells and text of all its tables."""

    def __init__(self, seconds: float) -> None:
        require(seconds > 0, f"seconds must be positive, got {seconds}")
        self._seconds = seconds
        self._end = time.monotonic() + seconds
        self._cells = 0
        self._chars = 0

    def spend(self, cells: int, chars: int) -> None:
        """Count a batch of rows, and stop the import when it passes a limit.

        Raises:
            PostgresError: If the import took too long, or holds too much.
        """
        require(cells >= 0 and chars >= 0, "a batch can't hold less than nothing")
        self._cells += cells
        self._chars += chars
        if self._cells > MAX_TOTAL_CELLS:
            raise PostgresError(
                f"The tables have more than {MAX_TOTAL_CELLS:,} cells in all. "
                "Import fewer or smaller tables."
            )
        if self._chars > MAX_TOTAL_TEXT_CHARS:
            raise PostgresError(
                f"The tables hold more than {MAX_TOTAL_TEXT_CHARS // 2**20} MB of text in all. "
                "Import fewer or smaller tables."
            )
        if time.monotonic() > self._end:
            raise PostgresError(too_long(self._seconds))


class CancelWatchdog(Watchdog):
    """Cancels the running Postgres query when the import's time is up."""

    def __init__(self, database: Database, timeout_s: float) -> None:
        super().__init__(name="postgres-watchdog", timeout_s=timeout_s)
        self._database = database

    @override
    def on_timeout(self) -> None:
        self._database.cancel()


def stream_rows(
    database: Database, store: DataStore, job: Job, columns: Sequence[Column], budget: Budget
) -> tuple[int, list[StagedColumn]]:
    """Copy a table's rows into the staging area, batch by batch.

    Returns:
        The number of rows, and the staged columns.

    Raises:
        PostgresError: If the table passes a limit.
    """
    names = unique_names([to_identifier(column.name, "column") for column in columns])
    staged = [staged_column(column, name) for column, name in zip(columns, names, strict=True)]
    store.stage(job.key, staged)
    size = batch_rows(columns)
    query = snapshot_query(job.source.ref, columns)
    rows = chars = 0
    with closing(database.batches(query, size, MAX_IMPORT_ROWS // size + 2)) as batches:
        for batch in batches:
            rows += len(batch)
            if rows > MAX_IMPORT_ROWS:
                raise PostgresError(
                    f"It has more than {MAX_IMPORT_ROWS:,} rows. "
                    "Import a view that filters or sums it up instead."
                )
            if rows * len(columns) > MAX_IMPORT_CELLS:
                raise PostgresError(
                    f"It has more than {MAX_IMPORT_CELLS:,} cells (rows x columns)."
                )
            frame = to_frame(batch, staged)
            batch_chars = text_chars(frame, staged)
            chars += batch_chars
            if chars > MAX_IMPORT_TEXT_CHARS:
                raise PostgresError(f"Its text is larger than {MAX_IMPORT_TEXT_CHARS // 2**20} MB.")
            budget.spend(len(batch) * len(columns), batch_chars)
            store.append(job.key, frame)
    return rows, staged


def import_table(
    database: Database, store: DataStore, job: Job, budget: Budget
) -> tuple[StagedTable, int]:
    """Stage one table, ready to publish.

    Returns:
        The staged table, and its number of rows.

    Raises:
        PostgresError: If the table can't be read, or passes a limit.
        DatasetError: If DuckDB can't store it.
    """
    # Again: code that ran for a table imported before this one may have changed them.
    settings = apply_settings(database)
    columns = read_columns(database, job.source)
    kept = [column for column in columns if column.kind != "skip"]
    if not kept:
        raise PostgresError("It has only binary columns, which are not imported.")
    if job.source.estimate > MAX_IMPORT_ROWS * ESTIMATE_MARGIN:
        raise PostgresError(
            f"It has about {job.source.estimate:,.0f} rows, more than {MAX_IMPORT_ROWS:,}. "
            "Import a view that filters or sums it up instead."
        )
    row_count, staged = stream_rows(database, store, job, kept, budget)
    check_settings(database, settings)
    reports = store.stage_report(job.key, staged)
    settled = [settle(column, report) for column, report in zip(staged, reports, strict=True)]
    note = snapshot_note(job, row_count, columns, settled, reports)
    return StagedTable(key=job.key, name=job.name, columns=tuple(settled), note=note), row_count


def import_all(
    database: Database, store: DataStore, settings: PostgresSettings, budget: Budget
) -> ImportResult:
    """Import every chosen table, and publish them together: all of them, or none.

    Raises:
        PostgresError: If the role may do more than read, a table can't be
            imported, or the import passes a limit. The message names the table.
        DatasetError: If DuckDB can't store the snapshots.
    """
    check_role(database)
    refuse_owner(database)
    refuse_rights(database)
    if settings.tables:
        sources = named_sources(database, settings.tables)
    else:
        sources = found_sources(database, settings)
    names = snapshot_names(sources)
    now = datetime.now(UTC)
    taken = now.strftime("%Y-%m-%d %H:%M")
    staged: list[StagedTable] = []
    imported: list[ImportedTable] = []
    for index, (source, name) in enumerate(zip(sources, names, strict=True)):
        job = Job(source=source, name=name, key=f"t{index}", taken=taken)
        try:
            table, row_count = import_table(database, store, job, budget)
        except PostgresError as exc:
            hint = "" if settings.tables else LEAVE_OUT
            raise PostgresError(f"{source.ref.label}: {exc}{hint}") from None
        staged.append(table)
        imported.append(
            ImportedTable(name=name, source=source.ref.label, row_count=row_count, note=table.note)
        )
    removed = store.publish(staged, SNAPSHOT_NOTE)
    return ImportResult(
        taken_at=now.isoformat(timespec="seconds"), tables=imported, removed=removed
    )


class PostgresImporter:
    """Copies the chosen Postgres tables into a DataStore, one import at a time."""

    def __init__(
        self,
        settings: PostgresSettings,
        connector: Connector,
        deadline_s: float = IMPORT_DEADLINE_S,
        cooldown_s: float = COOLDOWN_S,
    ) -> None:
        require(deadline_s > 0, f"deadline_s must be positive, got {deadline_s}")
        require(cooldown_s >= 0, f"cooldown_s must not be negative, got {cooldown_s}")
        self._settings = settings
        self._connector = connector
        self._deadline_s = deadline_s
        self._cooldown_s = cooldown_s
        self._running = threading.Lock()
        self._finished_at: float | None = None
        self._last: ImportResult | None = None

    @property
    def settings(self) -> PostgresSettings:
        """What this importer imports, and from where."""
        return self._settings

    @property
    def last_result(self) -> ImportResult | None:
        """What the last successful import did, if there was one."""
        return self._last

    def run(self, store: DataStore) -> ImportResult:
        """Import the chosen tables, replacing the snapshots of the last import.

        Raises:
            ImportBusyError: If another import is running, or one ended a moment ago.
            PostgresError: If the import fails. Nothing is replaced then.
            DatasetError: If DuckDB can't store the snapshots.
        """
        if not self._running.acquire(blocking=False):
            raise ImportBusyError("An import is already running. Try again when it has finished.")
        try:
            if self._finished_at is not None:
                wait = self._finished_at + self._cooldown_s - time.monotonic()
                if wait > 0:
                    raise ImportBusyError(
                        f"An import just ended. Try again in {max(1, round(wait))} seconds."
                    )
            try:
                self._last = self._run_once(store)
            finally:
                self._finished_at = time.monotonic()
            return self._last
        finally:
            self._running.release()

    def _run_once(self, store: DataStore) -> ImportResult:
        """Connect, import and disconnect, within the time limit."""
        budget = Budget(self._deadline_s)
        database = self._connector.connect(self._settings)
        watchdog = CancelWatchdog(database, self._deadline_s)
        watchdog.start()
        try:
            with closing(database):
                return import_all(database, store, self._settings, budget)
        except PostgresError:
            if watchdog.finish():  # the watchdog cancelled the query
                raise PostgresError(too_long(self._deadline_s)) from None
            raise
        finally:
            _ = watchdog.finish()
            store.drop_staging()
