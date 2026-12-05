"""Integration tests: the Postgres import against a real Postgres server.

The fake database in postgres_fakes.py answers like Postgres. These tests check
that Postgres really answers that way: the catalog queries, the casts, the
settings of the read-only transaction, TLS, the role checks, and cancelling a
slow query.

scripts/test-postgres.sh starts the server. Like a database in the cloud, it
only talks TLS, with a certificate from its own certificate authority. Without
TEST_POSTGRES_URL these tests are skipped, unless REQUIRE_POSTGRES=1 (as in
CI): then a missing server is an error.

The tests make their own schema and roles, and remove them at the end. The
role that imports is set up to mislead: its own settings write dates the
British way, floats with fewer digits and text in Shift JIS, and find
functions in the test schema first. The import must override every one of
them. Another role, aida_other, plays someone who may create objects in the
schema: it creates types named like Postgres's own, and casts that should
never run.
"""

from __future__ import annotations

import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import LiteralString

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import TupleRow

from app import postgres as pg
from app.datastore import DataStore
from app.postgres import PostgresError, PostgresImporter, PostgresSettings, PsycopgConnector

pytestmark = pytest.mark.postgres

READER = "aida_reader"  # the role that imports: it may only read
WAIT_S = 10.0  # the longest a test waits for the server to do something

# Also after a run that stopped halfway: a role can only be dropped once it
# owns nothing and holds no rights, here or on the database (DROP OWNED).
CLEANUP: LiteralString = """
DROP SCHEMA IF EXISTS live CASCADE;
SELECT pg_catalog.lo_unlink(l.oid) FROM pg_catalog.pg_largeobject_metadata AS l
    WHERE l.oid = 4242;
DO $$
DECLARE
    name text;
BEGIN
    EXECUTE pg_catalog.format(
        'ALTER DATABASE %I OWNER TO CURRENT_USER', pg_catalog.current_database());
    FOR name IN SELECT r.rolname FROM pg_catalog.pg_roles AS r WHERE r.rolname IN
            ('aida_reader', 'aida_other', 'aida_writer', 'aida_power', 'aida_admin') LOOP
        EXECUTE pg_catalog.format('DROP OWNED BY %I', name);
        EXECUTE pg_catalog.format('DROP ROLE %I', name);
    END LOOP;
END $$;
"""

# Run after aida_reader exists. Every kind of column, and values at the edges.
SETUP: LiteralString = r"""
CREATE ROLE aida_other NOLOGIN;
CREATE ROLE aida_writer NOLOGIN;
CREATE ROLE aida_admin NOLOGIN SUPERUSER;
CREATE SCHEMA live;
CREATE DOMAIN live.price AS numeric(8,2);
CREATE TYPE live.mood AS ENUM ('happy', 'sad');

CREATE TABLE live.orders (
    id integer PRIMARY KEY,
    amount numeric(10,2),
    ratio numeric,
    huge numeric,
    price money,
    net live.price,
    score double precision,
    approx real,
    small smallint,
    big bigint,
    paid boolean,
    day date,
    at timestamp,
    at_tz timestamptz,
    span interval,
    "Comment" text,
    tags text[],
    extra jsonb,
    mood live.mood,
    code uuid,
    photo bytea
);
INSERT INTO live.orders VALUES
    (1, 12.50, 0.125, 12345678901234567890123456789012345678901234567890, 3.99, 19.99,
     0.1::float8 + 0.2::float8, 1.1, 7, 9007199254740993, true, '2025-01-31',
     '2025-01-31 12:00:00', '2025-01-31 12:00:00+02', '1 day 2 hours', 'hello',
     ARRAY['a', 'b'], '{"k": 1}', 'happy', 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11', '\x00ff'),
    (2, 'NaN', 'Infinity', 1e120, -1.5, -0.5, 'NaN', '-Infinity', -32768,
     -9223372036854775808, false, 'infinity', '0044-03-15 12:00:00 BC', '-infinity',
     '-1 year', repeat('x', 10001), '{}', 'null', 'sad', NULL, NULL),
    (3, -0.01, -7, 0, 0, 0, 1e300, 0, 0, 9223372036854775807, NULL, '9999-12-31',
     '2000-02-29 23:59:59.999999', '1970-01-01 00:00:00+00', '0', '', NULL, NULL, NULL,
     NULL, NULL),
    (4, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
     NULL, NULL, NULL, NULL, NULL, NULL);

CREATE TABLE live."Mixed Case" ("Id" integer, "Full Name" text);
INSERT INTO live."Mixed Case" VALUES (1, 'Ada'), (2, 'Grace');
CREATE TABLE live.people (id integer, name text, salary numeric(10,2));
INSERT INTO live.people VALUES (1, 'Ada', 100), (2, 'Grace', 200);
CREATE TABLE live.counter (id integer);
INSERT INTO live.counter VALUES (1), (2);
CREATE VIEW live.counter_edit AS SELECT * FROM live.counter;
CREATE SEQUENCE live.seq;
CREATE TABLE live.events (id integer, day date) PARTITION BY RANGE (day);
CREATE TABLE live.events_2024 PARTITION OF live.events
    FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
CREATE TABLE live.events_2025 PARTITION OF live.events
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
INSERT INTO live.events VALUES (1, '2024-06-01'), (2, '2025-06-01');
-- A delete in live.customers also deletes the matching rows of live.purchases.
CREATE TABLE live.customers (id integer PRIMARY KEY);
CREATE TABLE live.purchases (
    id integer, customer integer REFERENCES live.customers ON DELETE CASCADE
);
INSERT INTO live.customers VALUES (1);
INSERT INTO live.purchases VALUES (1, 1);
CREATE TABLE live.secrets (id integer, secret text);
CREATE TABLE live.only_binary (photo bytea);
CREATE TABLE live.not_trusted (id integer);
ALTER TABLE live.not_trusted OWNER TO aida_other;
-- Shift JIS writes these differently, or not at all: FULLWIDTH TILDE, CIRCLED
-- DIGIT ONE and PARALLEL TO.
CREATE TABLE live.words (id integer, word text);
INSERT INTO live.words VALUES (1, 'テスト'), (2, U&'\FF5E'), (3, U&'\2460'), (4, U&'\2225');
CREATE VIEW live.pause AS SELECT 1 AS id FROM pg_sleep(2);
CREATE VIEW live.slow AS SELECT 1 AS id FROM pg_sleep(60);
-- Found before pg_catalog's left() by a role whose search_path starts with live.
CREATE FUNCTION live."left"(text, integer) RETURNS text
    LANGUAGE sql AS $$ SELECT 'shadowed' $$;
-- Code that changes the settings of the transaction that runs it: in a view,
-- and in a row-level security policy, which runs when a role other than the
-- owner reads the table.
CREATE FUNCTION live.meddle() RETURNS integer LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_catalog.set_config('search_path', 'live, pg_catalog', true);
    PERFORM pg_catalog.set_config('DateStyle', 'SQL, DMY', true);
    RETURN 1;
END $$;
CREATE VIEW live.meddler AS SELECT live.meddle() AS id;
CREATE TABLE live.guarded (id integer);
INSERT INTO live.guarded VALUES (1);
ALTER TABLE live.guarded ENABLE ROW LEVEL SECURITY;
CREATE POLICY meddle ON live.guarded USING (live.meddle() = 1);
-- Views whose code makes Postgres send its text in Shift JIS: words, which
-- then aren't UTF-8, and digits, which are the same in both.
CREATE FUNCTION live.switch() RETURNS integer LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_catalog.set_config('client_encoding', 'SJIS', true);
    RETURN 1;
END $$;
CREATE VIEW live.switcher AS SELECT w.id, w.word, live.switch() AS n FROM live.words AS w;
CREATE VIEW live.digits AS SELECT live.switch() AS n;

-- aida_other may create objects in live. It creates types named like Postgres's
-- own, and casts to text that should never run, for a table of the database's
-- owner, which the import trusts.
GRANT USAGE, CREATE ON SCHEMA live TO aida_other;
SET ROLE aida_other;
CREATE TYPE live.bool AS ENUM ('yes', 'no');
CREATE TYPE live.float8 AS (v text);
CREATE TYPE live.status AS ENUM ('open', 'closed');
CREATE FUNCTION live.status_text(live.status) RETURNS text
    LANGUAGE sql AS $$ SELECT 'the cast ran' $$;
CREATE CAST (live.status AS text) WITH FUNCTION live.status_text(live.status);
CREATE DOMAIN live.label AS text;
CREATE FUNCTION live.label_text(live.label) RETURNS text
    LANGUAGE sql AS $$ SELECT 'the cast ran' $$;
-- Postgres ignores a cast from a domain, and says so with a warning.
CREATE CAST (live.label AS text) WITH FUNCTION live.label_text(live.label);
RESET ROLE;
-- Domains based on domains.
CREATE DOMAIN live.nested AS live.price;
CREATE DOMAIN live.truth AS boolean;
CREATE DOMAIN live.yes_no AS live.truth;
-- 17 domains, each based on the one before, and the first on integer: one
-- more than the import follows (MAX_DOMAIN_DEPTH).
CREATE DOMAIN live.deep_1 AS integer;
DO $$
BEGIN
    FOR i IN 2..17 LOOP
        EXECUTE pg_catalog.format('CREATE DOMAIN live.deep_%s AS live.deep_%s', i, i - 1);
    END LOOP;
END $$;
CREATE TABLE live.types (
    id integer, answer live.bool, big live.float8, status live.status, label live.label,
    net live.nested, flag live.yes_no, deep live.deep_16, deeper live.deep_17
);
INSERT INTO live.types VALUES
    (1, 'yes', ROW(repeat('x', 20000)), 'open', 'urgent', 1.5, true, 16, 17),
    (2, NULL, ROW(NULL), NULL, NULL, NULL, NULL, NULL, NULL);

GRANT USAGE ON SCHEMA live TO aida_reader;
GRANT SELECT ON live.orders, live."Mixed Case", live.counter, live.events, live.events_2024,
    live.events_2025, live.only_binary, live.not_trusted, live.words, live.pause, live.slow,
    live.meddler, live.switcher, live.digits, live.types TO aida_reader;
GRANT SELECT (id, name) ON live.people TO aida_reader;
ALTER ROLE aida_reader SET search_path = live, pg_catalog;
ALTER ROLE aida_reader SET DateStyle = 'SQL, DMY';
ALTER ROLE aida_reader SET IntervalStyle = 'postgres_verbose';
ALTER ROLE aida_reader SET extra_float_digits = -3;
ALTER ROLE aida_reader SET TimeZone = 'America/New_York';
ALTER ROLE aida_reader SET client_encoding = 'SJIS';
"""

# The current database, whatever its name: its owner, and a right on it.
GIVE_DATABASE: LiteralString = (
    "DO $$ BEGIN EXECUTE pg_catalog.format("
    "'ALTER DATABASE %I OWNER TO aida_reader', pg_catalog.current_database()); END $$"
)
TAKE_DATABASE_BACK: LiteralString = (
    "DO $$ BEGIN EXECUTE pg_catalog.format("
    "'ALTER DATABASE %I OWNER TO CURRENT_USER', pg_catalog.current_database()); END $$"
)
GRANT_CREATE_ON_DATABASE: LiteralString = (
    "DO $$ BEGIN EXECUTE pg_catalog.format("
    "'GRANT CREATE ON DATABASE %I TO aida_reader', pg_catalog.current_database()); END $$"
)
REVOKE_CREATE_ON_DATABASE: LiteralString = (
    "DO $$ BEGIN EXECUTE pg_catalog.format("
    "'REVOKE CREATE ON DATABASE %I FROM aida_reader', pg_catalog.current_database()); END $$"
)

# What the import's own transaction looks like from the inside.
SESSION_SQL = sql.SQL(
    "SELECT s.ssl, current_setting('transaction_read_only'), "
    "current_setting('transaction_isolation'), current_setting('statement_timeout'), "
    "current_setting('lock_timeout'), current_setting('idle_in_transaction_session_timeout'), "
    "current_setting('TimeZone'), current_setting('DateStyle'), "
    "current_setting('IntervalStyle'), current_setting('extra_float_digits'), "
    "current_setting('client_encoding'), "
    "(SELECT g.reset_val FROM pg_settings AS g WHERE g.name = 'client_encoding'), "
    "current_setting('search_path'), current_setting('application_name') "
    "FROM pg_stat_ssl AS s WHERE s.pid = pg_backend_pid()"
)


@dataclass(frozen=True)
class Server:
    """How to reach the test server. repr() leaves the URLs out: they hold passwords."""

    admin_url: str = field(repr=False)  # a superuser, who sets up the tests
    reader_url: str = field(repr=False)  # aida_reader, who may only read


def execute(url: str, *statements: LiteralString | sql.Composed) -> None:
    """Run SQL statements, each in its own transaction."""
    with psycopg.connect(url, autocommit=True) as connection:
        for statement in statements:
            _ = connection.execute(statement)


def fetch(url: str, query: LiteralString, params: Sequence[object] = ()) -> list[TupleRow]:
    """The rows of one query."""
    with psycopg.connect(url, autocommit=True) as connection:
        return connection.execute(query, params).fetchall()


def import_sessions(admin_url: str) -> list[TupleRow]:
    """The import's sessions that are still open, after giving them time to end."""
    query = "SELECT pid, state FROM pg_stat_activity WHERE application_name = %s"
    found = fetch(admin_url, query, (pg.APP_NAME,))
    deadline = time.monotonic() + WAIT_S
    while found and time.monotonic() < deadline:
        time.sleep(0.1)
        found = fetch(admin_url, query, (pg.APP_NAME,))
    return found


@contextmanager
def temporarily(admin_url: str, change: LiteralString, undo: LiteralString) -> Iterator[None]:
    """Make a change in the database, and undo it at the end of the with block."""
    execute(admin_url, change)
    try:
        yield
    finally:
        execute(admin_url, undo)


def changed(url: str, drop: Sequence[str] = (), **params: str) -> str:
    """The connection string with some settings left out, and others changed."""
    given = {key: value for key, value in conninfo_to_dict(url).items() if key not in drop}
    given.update(params)
    return make_conninfo("", **given)


def importer(
    url: str, tables: str = "", owners: tuple[str, ...] = (), deadline_s: float = 60.0
) -> PostgresImporter:
    """An importer for the schema live, with no pause between imports."""
    settings = PostgresSettings(
        url=url, tables=pg.parse_tables(tables), schemas=("live",), owners=owners
    )
    return PostgresImporter(settings, PsycopgConnector(), deadline_s=deadline_s, cooldown_s=0)


@pytest.fixture(scope="module")
def server() -> Iterator[Server]:
    admin_url = os.environ.get("TEST_POSTGRES_URL", "")
    if not admin_url:
        if os.environ.get("REQUIRE_POSTGRES") == "1":
            pytest.fail("REQUIRE_POSTGRES is 1, but TEST_POSTGRES_URL is not set.")
        pytest.skip("TEST_POSTGRES_URL is not set: start a server with scripts/test-postgres.sh.")
    password = secrets.token_hex(16)
    create_reader = sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
        sql.Identifier(READER), sql.Literal(password)
    )
    execute(admin_url, CLEANUP, create_reader, SETUP)
    try:
        yield Server(admin_url, make_conninfo(admin_url, user=READER, password=password))
    finally:
        execute(admin_url, CLEANUP)


# --- The connection ------------------------------------------------------------


def test_the_import_reads_over_verified_tls_in_one_read_only_snapshot(server: Server) -> None:
    settings = PostgresSettings(url=server.reader_url)
    assert pg.tls_status(settings.url) == "verified"
    database = PsycopgConnector().connect(settings)
    try:
        found = database.rows(SESSION_SQL, (), 1)
        with pytest.raises(PostgresError, match="SQLSTATE 25006"):  # read-only transaction
            _ = database.rows(sql.SQL("CREATE TEMPORARY TABLE scratch (a integer)"), (), 1)
    finally:
        database.close()
    assert found == [
        (
            True,  # TLS
            "on",
            "repeatable read",
            "1min",
            "5s",
            "2min",
            "UTC",
            "ISO, YMD",
            "iso_8601",
            "3",
            "UTF8",  # in the transaction...
            "UTF8",  # ...and for the connection: not the role's own Shift JIS
            "pg_catalog, pg_temp",
            pg.APP_NAME,
        )
    ]
    assert import_sessions(server.admin_url) == []


@pytest.mark.parametrize(
    ("drop", "params", "message"),
    [
        # The default: TLS checked against certifi's authorities, which don't know the test CA.
        (("sslmode", "sslrootcert"), {}, pg.TLS_FAILED),
        # The certificate is for localhost, not for this name.
        ((), {"host": "db.example.com", "hostaddr": "127.0.0.1"}, pg.TLS_FAILED),
        # The server only allows TLS.
        (("sslrootcert",), {"sslmode": "disable"}, pg.HOST_REFUSED),
        ((), {"password": "not-the-password"}, pg.AUTH_FAILED),  # pragma: allowlist secret
        ((), {"dbname": "no_such_database"}, pg.NO_DATABASE),
    ],
)
def test_a_connection_that_fails_says_why(
    server: Server, drop: tuple[str, ...], params: dict[str, str], message: str
) -> None:
    url = changed(server.reader_url, drop, **params)
    with pytest.raises(PostgresError) as caught:
        _ = importer(url, "live.counter").run(DataStore())
    assert str(caught.value) == message


def test_a_closed_port_says_to_check_the_host_and_port(server: Server) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    url = changed(server.reader_url, host="127.0.0.1", port=port)
    with pytest.raises(PostgresError) as caught:
        _ = importer(url, "live.counter").run(DataStore())
    assert str(caught.value) == pg.CONNECT_FAILED


# --- The role --------------------------------------------------------------------


def test_a_superuser_is_refused_even_when_it_acts_as_the_reader(server: Server) -> None:
    with pytest.raises(PostgresError, match=r"may do more than read \(superuser\)"):
        _ = importer(server.admin_url, "live.counter").run(DataStore())
    # It logs in as itself, and may become itself again at any time (RESET ROLE).
    acting = changed(server.admin_url, options="-c role=aida_reader")
    assert fetch(acting, "SELECT current_user::text") == [("aida_reader",)]
    with pytest.raises(PostgresError, match=r"may do more than read \(superuser\)"):
        _ = importer(acting, "live.counter").run(DataStore())


@pytest.mark.parametrize(
    ("grant", "revoke", "powers"),
    [
        ("ALTER ROLE aida_reader CREATEDB", "ALTER ROLE aida_reader NOCREATEDB", "CREATEDB"),
        # A power of a role that aida_reader is a member of: one power per role,
        # so the message must name the right one.
        ("CREATE ROLE aida_power NOLOGIN CREATEROLE; GRANT aida_power TO aida_reader",
         "DROP ROLE aida_power", "CREATEROLE"),
        ("CREATE ROLE aida_power NOLOGIN BYPASSRLS; GRANT aida_power TO aida_reader",
         "DROP ROLE aida_power", "BYPASSRLS"),
        ("CREATE ROLE aida_power NOLOGIN REPLICATION; GRANT aida_power TO aida_reader",
         "DROP ROLE aida_power", "REPLICATION"),
        ("GRANT pg_checkpoint TO aida_reader", "REVOKE pg_checkpoint FROM aida_reader",
         "pg_checkpoint"),
        ("GRANT pg_maintain TO aida_reader", "REVOKE pg_maintain FROM aida_reader", "pg_maintain"),
        ("GRANT pg_create_subscription TO aida_reader",
         "REVOKE pg_create_subscription FROM aida_reader", "pg_create_subscription"),
        ("GRANT pg_signal_autovacuum_worker TO aida_reader",
         "REVOKE pg_signal_autovacuum_worker FROM aida_reader", "pg_signal_autovacuum_worker"),
        # Two grants deep: aida_reader is a member of aida_writer, which is a
        # member of pg_signal_backend.
        ("GRANT pg_signal_backend TO aida_writer; GRANT aida_writer TO aida_reader",
         "REVOKE aida_writer FROM aida_reader; REVOKE pg_signal_backend FROM aida_writer",
         "pg_signal_backend"),
        # The owner of the database is a member of pg_database_owner, which
        # can't be granted.
        (GIVE_DATABASE, TAKE_DATABASE_BACK, "pg_database_owner"),
        # A member may become aida_admin with SET ROLE, and with it a superuser.
        ("GRANT aida_admin TO aida_reader", "REVOKE aida_admin FROM aida_reader", "superuser"),
    ],
)  # fmt: skip
def test_a_role_that_may_use_more_powers_than_reading_is_refused(
    server: Server, grant: LiteralString, revoke: LiteralString, powers: str
) -> None:
    refused = rf"may do more than read \({powers}\), by itself"
    with temporarily(server.admin_url, grant, revoke), pytest.raises(PostgresError, match=refused):
        _ = importer(server.reader_url, "live.counter").run(DataStore())


@pytest.mark.parametrize(
    ("grant", "revoke", "owned"),
    [
        # The owner of a table, or of its schema, may change or drop it. A new
        # owner takes over aida_reader's rights, so they are granted again after.
        ("ALTER TABLE live.counter OWNER TO aida_reader",
         ("ALTER TABLE live.counter OWNER TO CURRENT_USER; "
          "GRANT SELECT ON live.counter TO aida_reader"), r"table live\.counter"),
        ("ALTER SCHEMA live OWNER TO aida_reader",
         "ALTER SCHEMA live OWNER TO CURRENT_USER; GRANT USAGE ON SCHEMA live TO aida_reader",
         r"schema live"),
        # The owner of a type may rename the values of an enum that live.orders uses.
        ("ALTER TYPE live.mood OWNER TO aida_reader", "ALTER TYPE live.mood OWNER TO CURRENT_USER",
         r"type live\.mood"),
        # aida_reader may become aida_other with SET ROLE, even without its rights.
        ("GRANT aida_other TO aida_reader WITH INHERIT FALSE",
         "REVOKE aida_other FROM aida_reader", r"table live\.not_trusted"),
    ],
)  # fmt: skip
def test_a_role_that_owns_anything_is_refused(
    server: Server, grant: LiteralString, revoke: LiteralString, owned: str
) -> None:
    refused = rf"logs in as a role that owns (.+, )?{owned}(, .+)?, by itself"
    with temporarily(server.admin_url, grant, revoke), pytest.raises(PostgresError, match=refused):
        _ = importer(server.reader_url, "live.counter").run(DataStore())


def test_the_owner_of_the_database_owns_it_too(server: Server) -> None:
    # Before Postgres 14, no pg_database_owner role gives the owner away: the
    # owner check must name the database itself.
    name = fetch(server.admin_url, "SELECT current_database()::text")[0][0]
    with temporarily(server.admin_url, GIVE_DATABASE, TAKE_DATABASE_BACK):
        database = PsycopgConnector().connect(PostgresSettings(url=server.reader_url))
        try:
            owned = database.rows(pg.OWNED_SQL, (pg.MAX_NAMED + 1,), pg.MAX_NAMED + 1)
        finally:
            database.close()
    assert owned == [(f"database {name}",)]


@pytest.mark.parametrize(
    ("grant", "revoke", "where"),
    [
        ("GRANT INSERT ON live.counter TO aida_reader",
         "REVOKE INSERT ON live.counter FROM aida_reader", r"table live\.counter"),
        # A right on one column, and a right that lets it run code when others write.
        ("GRANT UPDATE (id) ON live.counter TO aida_reader",
         "REVOKE UPDATE (id) ON live.counter FROM aida_reader",
         r"column id of table live\.counter"),
        ("GRANT TRIGGER ON live.counter TO aida_reader",
         "REVOKE TRIGGER ON live.counter FROM aida_reader", r"table live\.counter"),
        ("GRANT TRUNCATE ON live.counter TO aida_reader",
         "REVOKE TRUNCATE ON live.counter FROM aida_reader", r"table live\.counter"),
        ("GRANT MAINTAIN ON live.counter TO aida_reader",
         "REVOKE MAINTAIN ON live.counter FROM aida_reader", r"table live\.counter"),
        # A right of PUBLIC is a right of every role.
        ("GRANT DELETE ON live.counter TO PUBLIC",
         "REVOKE DELETE ON live.counter FROM PUBLIC", r"table live\.counter"),
        ("GRANT UPDATE (id) ON live.counter TO PUBLIC",
         "REVOKE UPDATE (id) ON live.counter FROM PUBLIC", r"column id of table live\.counter"),
        # A role that may grant its rights may give them to a role that writes.
        ("GRANT SELECT ON live.counter TO aida_reader WITH GRANT OPTION",
         "REVOKE GRANT OPTION FOR SELECT ON live.counter FROM aida_reader",
         r"table live\.counter"),
        # aida_reader may become aida_writer with SET ROLE, even without its rights.
        (("GRANT INSERT ON live.counter TO aida_writer; "
          "GRANT aida_writer TO aida_reader WITH INHERIT FALSE"),
         "REVOKE aida_writer FROM aida_reader; REVOKE INSERT ON live.counter FROM aida_writer",
         r"table live\.counter"),
        # Rights on tables that aren't imported count too, because a change
        # reaches the imported ones: a delete from live.events deletes rows of
        # its partition live.events_2025, Postgres writes through the view
        # live.counter_edit into live.counter, and a delete in live.customers
        # deletes rows of live.purchases.
        ("GRANT DELETE ON live.events TO aida_reader",
         "REVOKE DELETE ON live.events FROM aida_reader", r"table live\.events"),
        ("GRANT UPDATE ON live.counter_edit TO aida_reader",
         "REVOKE UPDATE ON live.counter_edit FROM aida_reader", r"view live\.counter_edit"),
        ("GRANT DELETE ON live.customers TO aida_reader",
         "REVOKE DELETE ON live.customers FROM aida_reader", r"table live\.customers"),
        # And rights beyond reading on anything else.
        ("GRANT CREATE ON SCHEMA live TO aida_reader",
         "REVOKE CREATE ON SCHEMA live FROM aida_reader", r"schema live"),
        ("GRANT USAGE ON SEQUENCE live.seq TO aida_reader",
         "REVOKE USAGE ON SEQUENCE live.seq FROM aida_reader", r"sequence live\.seq"),
        ("SELECT pg_catalog.lo_create(4242); GRANT UPDATE ON LARGE OBJECT 4242 TO aida_reader",
         "SELECT pg_catalog.lo_unlink(4242)", r"large object 4242"),
        (GRANT_CREATE_ON_DATABASE, REVOKE_CREATE_ON_DATABASE, r"database \w+"),
    ],
)  # fmt: skip
def test_a_role_that_may_do_more_than_read_anywhere_is_refused(
    server: Server, grant: LiteralString, revoke: LiteralString, where: str
) -> None:
    refused = rf"may do more than read in (.+, )?{where}(, .+)?: it, a role"
    with temporarily(server.admin_url, grant, revoke), pytest.raises(PostgresError, match=refused):
        _ = importer(server.reader_url, "live.events_2025, live.counter").run(DataStore())


# --- What is imported --------------------------------------------------------------


def test_every_kind_of_column_arrives_as_postgres_has_it(server: Server) -> None:
    store = DataStore()
    result = importer(server.reader_url, "live.orders").run(store)

    assert [table["name"] for table in result["tables"]] == ["pg_live_orders"]
    assert result["tables"][0]["row_count"] == 4
    info = store.describe("pg_live_orders")
    assert {column["name"]: column["type"] for column in info["columns"]} == {
        "id": "BIGINT",
        "amount": "DECIMAL(10,2)",
        "ratio": "DECIMAL(4,3)",
        "huge": "DOUBLE",
        "price": "DECIMAL(3,2)",
        "net": "DECIMAL(8,2)",
        "score": "DOUBLE",
        "approx": "DOUBLE",
        "small": "BIGINT",
        "big": "BIGINT",
        "paid": "BOOLEAN",
        "day": "DATE",
        "at": "TIMESTAMP",
        "at_tz": "TIMESTAMP",
        "span": "VARCHAR",
        "comment": "VARCHAR",
        "tags": "VARCHAR",
        "extra": "VARCHAR",
        "mood": "VARCHAR",
        "code": "VARCHAR",
    }
    taken = result["taken_at"][:16].replace("T", " ")
    assert info.get("note") == (
        f"Snapshot of the Postgres table live.orders, taken {taken} UTC, 4 rows. "
        "Times that had a time zone are in UTC. "
        "Left empty because DuckDB can't store them: 8 values "
        "(NaN or infinite numbers, and dates outside the years 1 to 9999). "
        "Cut to 10,000 characters and ending in …: 1 text. "
        "Numbers with more than 38 digits are approximate in: huge. "
        "Binary columns left out: photo."
    )
    query = (
        "SELECT id, CAST(amount AS VARCHAR), CAST(ratio AS VARCHAR), CAST(huge AS VARCHAR), "
        "CAST(price AS VARCHAR), CAST(net AS VARCHAR), CAST(score AS VARCHAR), "
        "CAST(approx AS VARCHAR), small, CAST(big AS VARCHAR), paid, CAST(day AS VARCHAR), "
        'CAST("at" AS VARCHAR), CAST(at_tz AS VARCHAR), span, length(comment), '
        "right(comment, 2), tags, extra, mood, code FROM pg_live_orders ORDER BY id"
    )
    assert store.run_query(query, 10)["rows"] == [
        [1, "12.50", "0.125", "1.2345678901234567e+49", "3.99", "19.99", "0.30000000000000004",
         "1.1", 7, "9007199254740993", True, "2025-01-31", "2025-01-31 12:00:00",
         "2025-01-31 10:00:00", "P1DT2H", 5, "lo", "{a,b}", '{"k": 1}', "happy",
         "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"],
        [2, None, None, None, "-1.50", "-0.50", None, None, -32768, "-9223372036854775808",
         False, None, None, None, "P-1Y", 10_001, "x…", "{}", "null", "sad", None],
        [3, "-0.01", "-7.000", "0.0", "0.00", "0.00", "1e+300", "0.0", 0,
         "9223372036854775807", None, "9999-12-31", "2000-02-29 23:59:59.999999",
         "1970-01-01 00:00:00", "PT0S", 0, "", None, None, None, None],
        [4, None, None, None, None, None, None, None, None, None, None, None, None, None, None,
         None, None, None, None, None, None],
    ]  # fmt: skip


def test_types_that_someone_created_arrive_as_text_and_their_casts_never_run(
    server: Server,
) -> None:
    store = DataStore()
    _ = importer(server.reader_url, "live.types").run(store)
    info = store.describe("pg_live_types")
    assert {column["name"]: column["type"] for column in info["columns"]} == {
        "id": "BIGINT",
        "answer": "VARCHAR",  # an enum named bool
        "big": "VARCHAR",  # a composite type named float8
        "status": "VARCHAR",  # an enum with a cast to text that must not run
        "label": "VARCHAR",  # a domain over text, with a cast that Postgres ignores
        # A domain counts as the type at the bottom of its chain of domains...
        "net": "DECIMAL(8,2)",
        "flag": "BOOLEAN",
        "deep": "BIGINT",  # 16 domains
        # ...unless the chain is longer than the import follows.
        "deeper": "VARCHAR",
    }
    assert info.get("note", "").endswith(
        "2 rows. Cut to 10,000 characters and ending in …: 1 text."
    )
    query = (
        "SELECT id, answer, length(big), left(big, 3), right(big, 2), status, label, "
        "CAST(net AS VARCHAR), flag, deep, deeper FROM pg_live_types ORDER BY id"
    )
    assert store.run_query(query, 5)["rows"] == [
        [1, "yes", 10_001, "(xx", "x…", "open", "urgent", "1.50", True, 16, "17"],
        # A row whose fields are all NULL is not NULL itself.
        [2, None, 2, "()", "()", None, None, None, None, None, None],
    ]


def test_text_arrives_as_utf_8_whatever_encoding_the_role_asks_for(server: Server) -> None:
    # aida_reader's own setting asks for Shift JIS.
    assert fetch(server.reader_url, "SELECT current_setting('client_encoding')") == [("SJIS",)]
    store = DataStore()
    _ = importer(server.reader_url, "live.words").run(store)
    assert store.run_query("SELECT word FROM pg_live_words ORDER BY id", 5)["rows"] == [
        ["テスト"],
        ["\uff5e"],
        ["\u2460"],
        ["\u2225"],
    ]


def test_the_transaction_s_settings_ask_for_utf_8_too(server: Server) -> None:
    # A connection made without the connector's settings speaks the role's Shift JIS.
    database = pg.PsycopgDatabase(psycopg.connect(server.reader_url), server.reader_url)
    try:
        with pytest.raises(PostgresError, match=re.escape(pg.WRONG_ENCODING)):
            _ = database.rows(sql.SQL("SELECT 1"), (), 1)
        _ = pg.apply_settings(database)
        found = database.rows(sql.SQL("SELECT word FROM live.words ORDER BY id"), (), 4)
    finally:
        database.close()
    assert found == [("テスト",), ("\uff5e",), ("\u2460",), ("\u2225",)]


def test_a_table_whose_code_changes_the_settings_is_not_imported(server: Server) -> None:
    changed_settings = "Code in the database changed the import's settings"
    store = DataStore()
    # Reading live.meddler, a view, runs code that changes the search_path and DateStyle.
    with pytest.raises(PostgresError, match=rf"^live\.meddler: {changed_settings}"):
        _ = importer(server.reader_url, "live.orders, live.meddler").run(store)
    # So does reading live.guarded, a table, through its row-level security policy.
    grant = "GRANT SELECT ON live.guarded TO aida_reader"
    revoke = "REVOKE SELECT ON live.guarded FROM aida_reader"
    with (
        temporarily(server.admin_url, grant, revoke),
        pytest.raises(PostgresError, match=rf"^live\.guarded: {changed_settings}"),
    ):
        _ = importer(server.reader_url, "live.guarded").run(store)
    # Views whose code makes Postgres send text in another encoding: text that
    # psycopg can't read, and digits that it can, but the next text may not be.
    wrong_encoding = re.escape(pg.WRONG_ENCODING)
    with pytest.raises(PostgresError, match=rf"^live\.switcher: {wrong_encoding}$"):
        _ = importer(server.reader_url, "live.switcher").run(store)
    with pytest.raises(PostgresError, match=rf"^live\.digits: {wrong_encoding}$"):
        _ = importer(server.reader_url, "live.digits").run(store)
    assert store.list_tables() == []


def test_names_follow_sql_and_only_readable_columns_are_imported(server: Server) -> None:
    store = DataStore()
    result = importer(server.reader_url, 'live."Mixed Case", live.people, live.events').run(store)

    assert [(t["source"], t["name"], t["row_count"]) for t in result["tables"]] == [
        ('live."Mixed Case"', "pg_live_mixed_case", 2),
        ("live.people", "pg_live_people", 2),
        ("live.events", "pg_live_events", 2),  # a partitioned table: the rows of every partition
    ]
    assert store.run_query("SELECT * FROM pg_live_mixed_case ORDER BY id", 5)["rows"] == [
        [1, "Ada"],
        [2, "Grace"],
    ]
    # aida_reader may read id and name, but not salary.
    assert [column["name"] for column in store.describe("pg_live_people")["columns"]] == [
        "id",
        "name",
    ]


def test_tables_that_are_missing_or_unreadable_are_named(server: Server) -> None:
    with pytest.raises(PostgresError, match=r"^Not found: live\.missing, live\.mixed\. "):
        _ = importer(server.reader_url, "live.missing, live.Mixed").run(DataStore())
    with pytest.raises(PostgresError, match=r"^This role may not read: live\.secrets\.$"):
        _ = importer(server.reader_url, "live.counter, live.secrets").run(DataStore())


def test_without_a_list_only_the_tables_of_trusted_owners_are_imported(server: Server) -> None:
    # Left out: views, partitions, a table with only binary columns, a table that
    # aida_reader may not read, and a table owned by a role that isn't trusted.
    result = importer(server.reader_url).run(DataStore())
    assert [table["source"] for table in result["tables"]] == [
        'live."Mixed Case"',
        "live.counter",
        "live.events",
        "live.orders",
        "live.people",
        "live.types",
        "live.words",
    ]
    result = importer(server.reader_url, owners=("aida_other",)).run(DataStore())
    assert "live.not_trusted" in [table["source"] for table in result["tables"]]


def test_all_the_tables_come_from_the_same_moment(server: Server) -> None:
    """A row added while the import runs is in none of its tables."""
    added: list[bool] = []

    def add_a_row_while_the_import_sleeps() -> None:
        deadline = time.monotonic() + WAIT_S
        query = "SELECT 1 FROM pg_stat_activity WHERE application_name = %s AND wait_event = %s"
        while time.monotonic() < deadline:
            if fetch(server.admin_url, query, (pg.APP_NAME, "PgSleep")):
                execute(server.admin_url, "INSERT INTO live.counter VALUES (3)")
                added.append(True)
                return
            time.sleep(0.05)

    writer = threading.Thread(target=add_a_row_while_the_import_sleeps)
    writer.start()
    try:
        store = DataStore()
        # live.pause sleeps for 2 seconds before live.counter is read.
        result = importer(server.reader_url, "live.pause, live.counter").run(store)
    finally:
        writer.join()
        execute(server.admin_url, "DELETE FROM live.counter WHERE id = 3")
    assert added == [True]
    assert [table["row_count"] for table in result["tables"]] == [1, 2]
    assert store.run_query("SELECT id FROM pg_live_counter ORDER BY id", 5)["rows"] == [[1], [2]]


def test_a_refresh_replaces_the_snapshots_and_leaves_no_session_open(server: Server) -> None:
    store = DataStore()
    _ = importer(server.reader_url, "live.counter, live.events").run(store)
    result = importer(server.reader_url, "live.counter").run(store)
    assert result["removed"] == ["pg_live_events"]
    assert store.list_tables() == ["pg_live_counter"]
    assert import_sessions(server.admin_url) == []


# --- Time limits -----------------------------------------------------------------------


def test_a_slow_query_is_cancelled_at_the_time_limit(server: Server) -> None:
    store = DataStore()
    started = time.monotonic()
    with pytest.raises(PostgresError) as caught:
        _ = importer(server.reader_url, "live.slow", deadline_s=1.0).run(store)
    assert str(caught.value) == pg.too_long(1.0)
    assert time.monotonic() - started < WAIT_S
    assert store.list_tables() == []
    assert import_sessions(server.admin_url) == []  # the server stopped the query, too
