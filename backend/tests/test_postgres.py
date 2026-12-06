"""Tests for the Postgres import, with a fake database: no server needed."""

from __future__ import annotations

import time

import certifi
import pytest

from app import postgres as pg
from app.datastore import MAX_CELL_CHARS, ColumnReport, DatasetError, DataStore, StagedColumn
from app.postgres import (
    Budget,
    Column,
    ImportBusyError,
    Job,
    PostgresConfigError,
    PostgresError,
    PostgresImporter,
    PostgresSettings,
    Source,
    TableRef,
)
from tests.postgres_fakes import (
    READER,
    FakeConnector,
    FakeDatabase,
    FakeTable,
    orders_table,
    small_table,
)

URL = "postgresql://reader:s3cret%40pw@db.example.com:5432/shop"  # pragma: allowlist secret


def importer(
    database: FakeDatabase, tables: str = "", schemas: tuple[str, ...] = ("public",)
) -> PostgresImporter:
    settings = PostgresSettings(url=URL, tables=pg.parse_tables(tables), schemas=schemas)
    return PostgresImporter(settings, FakeConnector(database), cooldown_s=0)


def staging_schemas(store: DataStore) -> int:
    found = store._con.execute(
        "SELECT count(*) FROM duckdb_schemas() WHERE schema_name = '_staging'"
    ).fetchall()
    return int(found[0][0])


# --- Settings --------------------------------------------------------------


def test_parse_tables_follows_sql_names() -> None:
    tables = pg.parse_tables(' orders, CRM.Customers , "Sales 2024", "My.Schema"."A, ""B""" ')
    assert tables == (
        TableRef("public", "orders"),
        TableRef("crm", "customers"),
        TableRef("public", "Sales 2024"),
        TableRef("My.Schema", 'A, "B"'),
    )
    assert pg.parse_tables("orders, ORDERS") == (TableRef("public", "orders"),)
    assert pg.parse_tables("") == ()


@pytest.mark.parametrize("setting", ["orders;", "a.b.c", '"open', "1table", '""'])
def test_parse_tables_refuses_what_is_not_a_name(setting: str) -> None:
    with pytest.raises(PostgresConfigError, match="is not a table name"):
        _ = pg.parse_tables(setting)


def test_parse_tables_limits() -> None:
    with pytest.raises(PostgresConfigError, match="more than 20 tables"):
        _ = pg.parse_tables(",".join(f"t{i}" for i in range(21)))
    with pytest.raises(PostgresConfigError, match="longer than 63 bytes"):
        _ = pg.parse_tables("a" * 64)
    with pytest.raises(PostgresConfigError, match="longer than 10,000 characters"):
        _ = pg.parse_tables("a," * 5_001)


def test_parse_names() -> None:
    assert pg.parse_names('public, CRM, "Odd One", crm', "POSTGRES_SCHEMAS") == (
        "public",
        "crm",
        "Odd One",
    )
    with pytest.raises(PostgresConfigError, match=r"POSTGRES_OWNERS: 'a\.b' is not a name"):
        _ = pg.parse_names("a.b", "POSTGRES_OWNERS")
    with pytest.raises(PostgresConfigError, match="more than 20 names"):
        _ = pg.parse_names(",".join(f"s{i}" for i in range(21)), "POSTGRES_SCHEMAS")


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert pg.settings_from_env() is None
    monkeypatch.setenv("POSTGRES_URL", f"  {URL}  ")
    monkeypatch.setenv("POSTGRES_TABLES", "orders, crm.customers")
    monkeypatch.setenv("POSTGRES_OWNERS", "app_owner")
    settings = pg.settings_from_env()
    assert settings is not None
    assert settings.url == URL
    assert settings.tables == (TableRef("public", "orders"), TableRef("crm", "customers"))
    assert settings.schemas == ("public",)
    assert settings.owners == ("app_owner",)
    assert "s3cret" not in repr(settings)
    monkeypatch.setenv("POSTGRES_SCHEMAS", "sales, crm")
    settings = pg.settings_from_env()
    assert settings is not None
    assert settings.schemas == ("sales", "crm")


def test_an_invalid_url_is_refused_without_its_password(monkeypatch: pytest.MonkeyPatch) -> None:
    # pragma: allowlist nextline secret
    monkeypatch.setenv("POSTGRES_URL", "postgresql://u:s3cret@host/db?bogus_option=1")
    with pytest.raises(PostgresConfigError, match="not a valid connection string") as caught:
        _ = pg.settings_from_env()
    assert "s3cret" not in str(caught.value)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (URL, {"sslmode": "verify-full", "sslrootcert": certifi.where()}),
        (URL + "?sslmode=disable", {}),
        (URL + "?sslmode=require", {}),
        (URL + "?sslmode=verify-ca", {"sslrootcert": certifi.where()}),
        (URL + "?sslmode=verify-full&sslrootcert=/ca.pem", {}),
        ("host=db sslrootcert=/ca.pem", {"sslmode": "verify-full"}),
    ],
)
def test_tls_is_verified_unless_the_url_says_otherwise(url: str, expected: dict[str, str]) -> None:
    assert pg.tls_parameters(url) == expected


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("", "verified"),
        ("?sslmode=verify-full", "verified"),
        ("?sslmode=verify-ca", "unverified"),
        ("?sslmode=require", "unverified"),
        # These fall back to no TLS without a word: no protection at all.
        ("?sslmode=prefer", "off"),
        ("?sslmode=allow", "off"),
        ("?sslmode=disable", "off"),
    ],
)
def test_tls_status(mode: str, expected: str) -> None:
    assert pg.tls_status(URL + mode) == expected


# --- Messages ----------------------------------------------------------------


def test_scrub_hides_the_password_and_the_url() -> None:
    message = f'failed for "s3cret@pw" at {URL}\nDETAIL: more'
    assert pg.scrub(message, URL) == 'failed for "***" at POSTGRES_URL'
    assert pg.scrub("   ", "host=db") == "unknown error"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ('FATAL: no pg_hba.conf entry for host "1.2.3.4", SSL off', pg.HOST_REFUSED),
        ('FATAL: password authentication failed for user "reader"', pg.AUTH_FAILED),
        ("fe_sendauth: no password supplied", pg.AUTH_FAILED),
        ('FATAL: role "reader" does not exist', pg.AUTH_FAILED),
        ("server does not support SSL, but SSL was required", pg.TLS_FAILED),
        ("certificate verify failed", pg.TLS_FAILED),
        ('FATAL: database "shop" does not exist', pg.NO_DATABASE),
        ("Connection refused", pg.CONNECT_FAILED),
        ('could not translate host name "roles.example.com" to address', pg.CONNECT_FAILED),
    ],
)
def test_connect_failure_messages(message: str, expected: str) -> None:
    assert pg.connect_failure(message) == expected


def test_query_failure_messages() -> None:
    assert pg.query_failure(None) == pg.CONNECTION_LOST
    assert pg.query_failure("42501") == "This role may not read it."
    assert pg.query_failure("XX000") == "Postgres reported an error (SQLSTATE XX000)."


def test_small_helpers() -> None:
    assert pg.safe_text("a\nb\x00c", 10) == "a?b?c"
    assert pg.safe_text("abcdef", 4) == "abc…"
    assert pg.sql_name("orders") == "orders"
    assert pg.sql_name('My "Big" Table') == '"My ""Big"" Table"'
    assert pg.count_of(1, "row") == "1 row"
    assert pg.count_of(2_500, "row") == "2,500 rows"
    assert pg.too_long(1.2).startswith("The import took longer than 1 second ")


def test_table_names() -> None:
    assert TableRef("public", "Orders").label == 'public."Orders"'
    assert TableRef("public", "Orders").snapshot_name() == "pg_orders"
    assert TableRef("crm", "customers").snapshot_name() == "pg_crm_customers"
    assert TableRef("public", "x" * 200).label.endswith("…")


# --- Columns -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("base", "full", "expected"),
    [
        ("int4", "integer", Column("c", "integer")),
        ("numeric", "numeric(10,2)", Column("c", "decimal", 10, 2)),
        ("numeric", "numeric", Column("c", "decimal")),
        ("numeric", "numeric(50,2)", Column("c", "decimal")),
        ("numeric", "numeric(2,5)", Column("c", "decimal")),
        ("money", "money", Column("c", "money")),
        ("timestamptz", "timestamp with time zone", Column("c", "utc")),
        ("bytea", "bytea", Column("c", "skip")),
        ("jsonb", "jsonb", Column("c", "text")),
    ],
)
def test_read_column(base: str, full: str, expected: Column) -> None:
    assert pg.read_column("c", base, True, full) == expected


@pytest.mark.parametrize("base", ["bool", "int4", "numeric", "bytea", "mood"])
def test_a_type_outside_pg_catalog_is_custom_whatever_its_name(base: str) -> None:
    assert pg.read_column("c", base, False, f"shop.{base}") == Column("c", "custom")


def test_snapshot_query_casts_every_kind() -> None:
    columns = [
        Column("id", "integer"),
        Column("amount", "decimal"),
        Column("price", "money"),
        Column("at", "utc"),
        Column("day", "date"),
        Column("Note", "text"),
        Column("ok", "boolean"),
        Column("f", "float"),
        Column("mood", "custom"),
    ]
    query = pg.snapshot_query(TableRef("crm", "Customers"), columns).as_string(None)
    assert query == (
        'SELECT "id"::bigint, '
        'CASE WHEN length("amount"::text) > 100 THEN \'NaN\' ELSE "amount"::text END, '
        "CASE WHEN length(\"price\"::numeric::text) > 100 THEN 'NaN' "
        'ELSE "price"::numeric::text END, '
        '("at" AT TIME ZONE \'UTC\')::text, "day"::text, left("Note"::text, 10001), '
        '"ok", "f"::text, '
        'left(CASE WHEN num_nulls("mood") = 0 THEN concat("mood") END, 10001) '
        'FROM "crm"."Customers" LIMIT 1000001'
    )


def test_staged_columns() -> None:
    assert pg.staged_column(Column("a", "decimal", 10, 2), "a") == StagedColumn(
        "a", "VARCHAR", "decimal", 10, 2
    )
    assert pg.staged_column(Column("a", "money"), "a").cast == "decimal"
    assert pg.staged_column(Column("a", "date"), "a").cast == "date"
    assert pg.staged_column(Column("a", "utc"), "a").cast == "timestamp"
    assert pg.staged_column(Column("a", "text"), "a").cast == "text"
    assert pg.staged_column(Column("a", "custom"), "a") == StagedColumn("a", "VARCHAR", "text")
    assert pg.staged_column(Column("a", "float"), "a") == StagedColumn("a", "VARCHAR", "double")
    assert pg.staged_column(Column("a", "integer"), "a") == StagedColumn("a", "BIGINT")


def test_batch_rows_bounds_the_memory_of_one_fetch() -> None:
    assert pg.batch_rows([Column("a", "integer")]) == pg.MAX_BATCH_ROWS
    texts = [Column(f"t{i}", "text") for i in range(10)]
    size = pg.batch_rows(texts)
    assert size * 10 * (MAX_CELL_CHARS + 1) * pg.BYTES_PER_CHAR <= pg.BATCH_BYTES
    assert pg.batch_rows([Column(f"t{i}", "text") for i in range(1_000)]) == 1
    customs = [Column(f"c{i}", "custom") for i in range(10)]
    assert pg.batch_rows(customs) == size  # a custom type arrives as text, cut like text


def report(lost: int = 0, cut: int = 0, digits: int = 0, scale: int = 0) -> ColumnReport:
    return ColumnReport(lost=lost, cut=cut, digits=digits, scale=scale)


def test_settle_measured_decimals() -> None:
    measured = StagedColumn("a", "VARCHAR", "decimal")
    assert pg.settle(measured, report(digits=5, scale=2)) == StagedColumn(
        "a", "VARCHAR", "decimal", 7, 2
    )
    assert pg.settle(measured, report(digits=40, scale=2)).cast == "double"
    assert pg.settle(measured, report()).cast == "double"  # no number at all
    fixed = StagedColumn("a", "VARCHAR", "decimal", 10, 2)
    assert pg.settle(fixed, report(digits=40)) == fixed
    assert pg.settle(StagedColumn("a", "BIGINT"), report()) == StagedColumn("a", "BIGINT")


def test_snapshot_note_says_what_changed() -> None:
    job = Job(Source(1, TableRef("public", "t"), -1), "pg_t", "t0", "2026-01-02 03:04")
    columns = [Column("a", "utc"), Column("b", "decimal"), Column("c", "skip")]
    staged = [StagedColumn("a", "VARCHAR", "timestamp"), StagedColumn("b", "VARCHAR", "double")]
    note = pg.snapshot_note(
        job, 1, columns, staged, [report(lost=1, cut=1), report(digits=39, scale=1)]
    )
    assert note == (
        "Snapshot of the Postgres table public.t, taken 2026-01-02 03:04 UTC, 1 row. "
        "Times that had a time zone are in UTC. Left empty because DuckDB can't store them: "
        "1 value (NaN or infinite numbers, and dates outside the years 1 to 9999). "
        "Cut to 10,000 characters and ending in …: 1 text. "
        "Numbers with more than 38 digits are approximate in: b. Binary columns left out: c."
    )
    plain = pg.snapshot_note(job, 0, [Column("a", "text")], [staged[0]], [report()])
    assert plain.endswith("UTC, 0 rows.")


# --- Choosing the tables -----------------------------------------------------


@pytest.mark.parametrize(
    ("role", "powers"),
    [
        # A superuser is a member of every role, risky ones included: "superuser" says it all.
        ((True, True, True, True, True, ["pg_maintain"]), "superuser"),
        ((False, True, True, False, True, []), "CREATEROLE, CREATEDB, REPLICATION"),
        ((False, False, False, False, False, ["pg_checkpoint", "pg_signal_backend"]),
         "pg_checkpoint, pg_signal_backend"),
    ],
)  # fmt: skip
def test_a_role_that_may_do_more_than_read_is_refused(
    role: tuple[object, ...], powers: str
) -> None:
    with pytest.raises(PostgresError) as caught:
        pg.check_role(FakeDatabase([], role=role))
    assert str(caught.value) == (
        f"POSTGRES_URL logs in as a role that may do more than read ({powers}), by itself or "
        "through a role it is a member of. Log in as a role that may only read the tables "
        "(see SECURITY.md)."
    )
    pg.check_role(FakeDatabase([], role=READER))


def test_named_tables_keep_the_order_given() -> None:
    database = FakeDatabase([small_table("a"), small_table("b"), small_table("c", schema="crm")])
    sources = pg.named_sources(database, pg.parse_tables("crm.c, b"))
    assert [source.ref.label for source in sources] == ["crm.c", "public.b"]


def test_named_tables_that_are_missing_or_unreadable() -> None:
    hidden = small_table("hidden")
    hidden.readable = False
    database = FakeDatabase([small_table("a"), hidden])
    with pytest.raises(PostgresError, match=r'Not found: public."A", public.nope\.'):
        _ = pg.named_sources(database, pg.parse_tables('a, "A", nope'))
    with pytest.raises(PostgresError, match=r"This role may not read: public\.hidden"):
        _ = pg.named_sources(database, pg.parse_tables("a, hidden"))


def test_found_tables() -> None:
    settings = PostgresSettings(url=URL, schemas=("public", "crm"))
    database = FakeDatabase([small_table("a"), small_table("b", schema="crm")])
    assert len(pg.found_sources(database, settings)) == 2
    with pytest.raises(PostgresError, match="Found no table that this role may read in public"):
        _ = pg.found_sources(FakeDatabase([]), PostgresSettings(url=URL))
    many = FakeDatabase([small_table(f"t{i}") for i in range(21)])
    with pytest.raises(PostgresError, match="More than 20 tables in public"):
        _ = pg.found_sources(many, PostgresSettings(url=URL))


def test_a_role_that_owns_anything_is_refused() -> None:
    database = FakeDatabase([])
    pg.refuse_owner(database)
    database.owned = ["schema live", "type shop.status"]
    with pytest.raises(PostgresError) as caught:
        pg.refuse_owner(database)
    assert str(caught.value) == (
        "POSTGRES_URL logs in as a role that owns schema live, type shop.status, by itself or "
        "through a role it is a member of. An owner may change or drop what it owns, and what "
        "depends on it, such as a column of its type. Log in as a role that owns nothing "
        "(see SECURITY.md)."
    )
    # A long list is cut.
    database.owned = [f"table public.t{index:02}" for index in range(30)]
    with pytest.raises(
        PostgresError, match=r"owns table public\.t00, .*, table public\.t09, …, by"
    ):
        pg.refuse_owner(database)


def test_a_role_that_may_do_more_than_read_anywhere_is_refused() -> None:
    database = FakeDatabase([])
    pg.refuse_rights(database)
    database.rights = ["column note of table public.orders", "table public.customers"]
    with pytest.raises(PostgresError) as caught:
        pg.refuse_rights(database)
    assert str(caught.value) == (
        "POSTGRES_URL logs in as a role that may do more than read in column note of table "
        "public.orders, table public.customers: it, a role it is a member of, or PUBLIC holds a "
        "right there beyond reading, or may grant its rights to others. Through a parent "
        "table, a view or a foreign key, a change can reach the imported tables. "
        "Log in as a role that may only read (see SECURITY.md)."
    )


def test_the_role_is_checked_before_any_table_is_chosen() -> None:
    database = FakeDatabase([small_table("a")])
    database.rights = ["table public.a"]
    with pytest.raises(PostgresError, match="may do more than read"):
        _ = importer(database, "a").run(DataStore())
    assert database.queries == ["ROLE_SQL", "OWNED_SQL", "RIGHTS_SQL"]


def test_two_tables_may_not_get_the_same_name() -> None:
    database = FakeDatabase([small_table("Orders"), small_table("orders")])
    sources = pg.named_sources(database, pg.parse_tables('"Orders", orders'))
    with pytest.raises(PostgresError, match=r'public\."Orders" and public\.orders would both'):
        _ = pg.snapshot_names(sources)


def test_columns_that_can_not_be_read() -> None:
    database = FakeDatabase([small_table("a")])
    source = pg.named_sources(database, pg.parse_tables("a"))[0]
    database.tables[0].columns = []
    with pytest.raises(PostgresError, match="may not read any of its columns"):
        _ = pg.read_columns(database, source)
    database.tables[0].columns = [("x", "int4", "integer")] * 1_001
    with pytest.raises(PostgresError, match="more than 1,000 columns"):
        _ = pg.read_columns(database, source)


# --- Importing ---------------------------------------------------------------


def test_import_converts_every_kind_of_column() -> None:
    database = FakeDatabase([orders_table()])
    store = DataStore()
    result = importer(database, "orders").run(store)

    assert [table["name"] for table in result["tables"]] == ["pg_orders"]
    assert result["tables"][0]["row_count"] == 3
    assert result["removed"] == []
    assert result["taken_at"].endswith("+00:00")
    assert database.closed
    assert 'FROM "public"."orders" LIMIT 1000001' in database.snapshot_queries[0]
    info = store.describe("pg_orders")
    assert {c["name"]: c["type"] for c in info["columns"]} == {
        "id": "BIGINT",
        "amount": "DECIMAL(10,2)",
        "ratio": "DECIMAL(4,3)",
        "price": "DECIMAL(3,2)",
        "score": "DOUBLE",
        "paid": "BOOLEAN",
        "day": "DATE",
        "at": "TIMESTAMP",
        "at_tz": "TIMESTAMP",
        "comment": "VARCHAR",
    }
    note = info.get("note", "")
    assert note.startswith("Snapshot of the Postgres table public.orders, taken ")
    assert "4 values (NaN or infinite numbers" in note
    assert "Cut to 10,000 characters and ending in …: 1 text." in note
    assert "Times that had a time zone are in UTC." in note
    assert note.endswith("Binary columns left out: photo.")
    rows = store.run_query(
        'SELECT amount, ratio, price, score, CAST(day AS VARCHAR), CAST("at" AS VARCHAR), '
        "CAST(at_tz AS VARCHAR), length(comment), right(comment, 2) FROM pg_orders ORDER BY id",
        10,
    )["rows"]
    assert rows == [
        [12.5, 0.125, 3.99, 2.5e-05, "2025-01-31", "2025-01-31 12:00:00", "2025-01-31 10:00:00",
         5, "lo"],
        [None, -7.0, -1.0, None, None, None, None, 10_001, "x…"],
        [None, None, None, None, None, None, None, None, None],
    ]  # fmt: skip
    assert staging_schemas(store) == 0


def test_a_type_that_someone_created_arrives_as_text() -> None:
    # Types outside pg_catalog, whatever their names: Postgres sends them as text.
    tickets = FakeTable(
        schema="public",
        name="tickets",
        columns=[
            ("id", "int4", "integer"),
            ("status", "shop.bool", "shop.bool"),
            ("extra", "shop.bytea", "shop.bytea"),
        ],
        rows=[(1, "open", "()"), (2, None, None)],
    )
    store = DataStore()
    result = importer(FakeDatabase([tickets]), "tickets").run(store)
    assert result["tables"][0]["note"].endswith("UTC, 2 rows.")  # no binary column left out
    info = store.describe("pg_tickets")
    assert [column["type"] for column in info["columns"]] == ["BIGINT", "VARCHAR", "VARCHAR"]
    rows = store.run_query("SELECT * FROM pg_tickets ORDER BY id", 5)["rows"]
    assert rows == [[1, "open", "()"], [2, None, None]]


def test_the_settings_are_set_again_before_every_table_and_checked_after_it() -> None:
    # A listed view runs its own code, which may change them for the rest of the transaction.
    database = FakeDatabase([small_table("a"), small_table("b")])
    _ = importer(database, "a, b").run(DataStore())
    table = ["SETTINGS_SQL", "COLUMNS_SQL", "snapshot", "CURRENT_SETTINGS_SQL"]
    checks = ["ROLE_SQL", "OWNED_SQL", "RIGHTS_SQL"]
    assert database.queries == [*checks, "NAMED_TABLES_SQL", *table, *table]


def test_a_table_whose_code_changes_the_settings_is_not_imported() -> None:
    meddler = small_table("meddler")
    meddler.meddles = True
    database = FakeDatabase([small_table("a"), meddler])
    store = DataStore()
    with pytest.raises(PostgresError) as caught:
        _ = importer(database, "a, meddler").run(store)
    assert str(caught.value) == (
        "public.meddler: Code in the database changed the import's settings while the rows "
        "were read, so values may have been read wrong. A view or a row-level security "
        "policy runs code that changes them."
    )
    assert store.list_tables() == []


@pytest.mark.parametrize(("base", "value"), [("bool", "yes"), ("int8", "seven")])
def test_a_value_of_another_type_stops_the_import_with_a_message(base: str, value: str) -> None:
    odd = FakeTable(schema="public", name="odd", columns=[("v", base, base)], rows=[(value,)])
    with pytest.raises(
        PostgresError, match=r"Postgres sent a value that is not \w+ for the column v\."
    ):
        _ = importer(FakeDatabase([odd]), "odd").run(DataStore())


def test_refresh_replaces_every_old_snapshot_and_keeps_csv_files(sample_bytes: bytes) -> None:
    database = FakeDatabase([small_table("a"), small_table("b")])
    store = DataStore()
    _ = store.load_csv("pg_sales.csv", sample_bytes)  # stays a CSV dataset: csv_pg_sales
    _ = importer(database, "a, b").run(store)
    assert store.list_tables() == ["csv_pg_sales", "pg_a", "pg_b"]

    database.tables[0].rows.append((3, "row 3"))
    result = importer(database, "a").run(store)
    assert result["removed"] == ["pg_b"]
    assert store.list_tables() == ["csv_pg_sales", "pg_a"]
    assert store.describe("pg_a")["row_count"] == 3


def test_a_failed_import_changes_nothing() -> None:
    big = small_table("big")
    big.estimate = 2_000_000
    database = FakeDatabase([small_table("a"), big])
    store = DataStore()
    _ = importer(database, "a").run(store)
    with pytest.raises(PostgresError, match=r"public.big: It has about 2,000,000 rows") as caught:
        _ = importer(database, "a, big").run(store)
    assert pg.LEAVE_OUT not in str(caught.value)  # the tables are listed already
    assert store.list_tables() == ["pg_a"]
    assert staging_schemas(store) == 0


def test_without_a_list_every_found_table_is_imported_and_a_failure_says_how_to_skip_it() -> None:
    database = FakeDatabase([small_table("a"), small_table("b", schema="crm")])
    store = DataStore()
    result = importer(database, schemas=("public", "crm")).run(store)
    assert [table["source"] for table in result["tables"]] == ["public.a", "crm.b"]
    database.tables[1].columns = [("photo", "bytea", "bytea")]
    with pytest.raises(PostgresError, match=r"crm\.b: It has only binary columns") as caught:
        _ = importer(database, schemas=("public", "crm")).run(store)
    assert str(caught.value).endswith(pg.LEAVE_OUT)


def test_a_name_that_another_dataset_has_is_not_replaced() -> None:
    store = DataStore()
    _ = store._con.execute("CREATE TABLE pg_a AS SELECT 42 AS answer")
    with pytest.raises(DatasetError, match="These names belong to other datasets: pg_a"):
        _ = importer(FakeDatabase([small_table("a")]), "a").run(store)
    assert store.run_query("SELECT answer FROM pg_a", 1)["rows"] == [[42]]
    assert staging_schemas(store) == 0


@pytest.mark.parametrize(
    ("limit", "value", "message"),
    [
        ("MAX_IMPORT_ROWS", 2, "It has more than 2 rows"),
        ("MAX_IMPORT_CELLS", 5, "It has more than 5 cells"),
        ("MAX_IMPORT_TEXT_CHARS", 10, "Its text is larger than"),
        ("MAX_TOTAL_CELLS", 5, "more than 5 cells in all"),
        ("MAX_TOTAL_TEXT_CHARS", 10, "of text in all"),
    ],
)
def test_limits_stop_the_import(
    monkeypatch: pytest.MonkeyPatch, limit: str, value: int, message: str
) -> None:
    monkeypatch.setattr(pg, limit, value)
    database = FakeDatabase([small_table("a", rows=3)])
    store = DataStore()
    with pytest.raises(PostgresError, match=message):
        _ = importer(database, "a").run(store)
    assert store.list_tables() == []


def test_numbers_and_times_do_not_count_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "MAX_IMPORT_TEXT_CHARS", 10)
    days = FakeTable(
        schema="public",
        name="days",
        columns=[("day", "date", "date"), ("score", "float8", "double precision")],
        rows=[("2025-01-31", "1.5e+20")] * 3,
    )
    store = DataStore()
    result = importer(FakeDatabase([days]), "days").run(store)
    assert result["tables"][0]["row_count"] == 3
    assert store.run_query("SELECT score FROM pg_days LIMIT 1", 1)["rows"] == [[1.5e20]]


def test_budget_stops_at_the_time_limit() -> None:
    budget = Budget(0.001)
    time.sleep(0.01)
    with pytest.raises(PostgresError, match="took longer than 0 seconds"):
        budget.spend(1, 1)


def test_the_watchdog_cancels_a_slow_query() -> None:
    database = FakeDatabase([small_table("a")])
    database.slow = True
    settings = PostgresSettings(url=URL, tables=pg.parse_tables("a"))
    slow = PostgresImporter(settings, FakeConnector(database), deadline_s=0.2, cooldown_s=0)
    store = DataStore()
    with pytest.raises(PostgresError, match="took longer than 0 seconds"):
        _ = slow.run(store)
    assert database.cancelled.is_set()
    assert database.closed
    assert slow.last_result is None


def test_a_failure_that_is_not_about_time_keeps_its_message() -> None:
    connector = FakeConnector(error=PostgresError(pg.AUTH_FAILED))
    failing = PostgresImporter(PostgresSettings(url=URL), connector, cooldown_s=0)
    with pytest.raises(PostgresError, match="refused the login"):
        _ = failing.run(DataStore())
    hidden = small_table("a")
    hidden.readable = False
    with pytest.raises(PostgresError, match="This role may not read"):
        _ = importer(FakeDatabase([hidden]), "a").run(DataStore())


def test_one_import_at_a_time_and_a_pause_between_imports() -> None:
    database = FakeDatabase([small_table("a")])
    settings = PostgresSettings(url=URL, tables=pg.parse_tables("a"))
    paced = PostgresImporter(settings, FakeConnector(database), cooldown_s=60)
    store = DataStore()
    before = paced.last_result
    result = paced.run(store)
    assert before is None
    assert paced.last_result == result
    assert paced.settings == settings
    with pytest.raises(ImportBusyError, match="Try again in 60 seconds"):
        _ = paced.run(store)
    assert paced._running.acquire(blocking=False)
    try:
        with pytest.raises(ImportBusyError, match="already running"):
            _ = paced.run(store)
    finally:
        paced._running.release()


def test_after_the_pause_an_import_may_run_again() -> None:
    again = importer(FakeDatabase([small_table("a")]), "a")
    _ = again.run(DataStore())
    assert again.run(DataStore())["tables"][0]["name"] == "pg_a"
