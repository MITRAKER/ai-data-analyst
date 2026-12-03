"""Conservative schema-only routing preserves tools whenever inputs may exist."""

from __future__ import annotations

import pytest

from app.agent.schema_only import schema_only_candidate, schema_only_required
from app.datastore import ColumnInfo, DatasetInfo

DELIVERY = (
    "What percentage of these orders were delivered on or before their promised delivery date?"
)
ROAS = "What was the actual return on advertising spend attributable to paid ads in 2025?"


def info(*extra: tuple[str, str], name: str = "orders") -> DatasetInfo:
    columns = [
        ColumnInfo(name="order_id", type="BIGINT"),
        ColumnInfo(name="order_date", type="TIMESTAMP"),
        ColumnInfo(name="channel", type="VARCHAR"),
        ColumnInfo(name="revenue", type="DOUBLE"),
    ]
    columns.extend(ColumnInfo(name=column, type=kind) for column, kind in extra)
    return DatasetInfo(name=name, columns=columns, row_count=0, sample=[])


@pytest.mark.parametrize(
    "question",
    [
        DELIVERY,
        ROAS,
        "What is our on-time delivery rate?",
        "Can you calculate ROAS from this data?",
    ],
)
def test_clear_missing_roles_select_schema_only(question: str) -> None:
    assert schema_only_candidate(question) is True
    assert schema_only_required(question, [info()]) is True


@pytest.mark.parametrize(
    "column",
    ["promised_delivery_date", "actual_delivery_date", "delivery_status", "on_time", "eta"],
)
def test_either_delivery_role_alone_keeps_tools(column: str) -> None:
    assert schema_only_required(DELIVERY, [info((column, "VARCHAR"))]) is False


@pytest.mark.parametrize(
    "column",
    [
        "ad_spend",
        "attributed_revenue",
        "campaign_id",
        "roas",
        "cost",
        "amount",
        "adRevenue",
        "amount_spent",
    ],
)
def test_either_advertising_role_or_plausible_link_keeps_tools(column: str) -> None:
    assert schema_only_required(ROAS, [info((column, "DOUBLE"))]) is False


def test_complete_roles_on_different_selected_tables_keep_tools() -> None:
    promised = info(("promised_delivery_date", "DATE"), name="orders")
    actual = info(("delivered_at", "TIMESTAMP"), name="fulfillment")
    assert schema_only_required(DELIVERY, [promised, actual]) is False
    spend = info(("ad_spend", "DOUBLE"), name="budgets")
    attributed = info(("attributed_revenue", "DOUBLE"), name="outcomes")
    assert schema_only_required(ROAS, [spend, attributed]) is False


def test_only_selected_metadata_is_considered_and_rows_are_irrelevant() -> None:
    selected = info()
    unselected = info(("ad_spend", "DOUBLE"), name="advertising")
    assert schema_only_required(ROAS, [selected]) is True
    assert schema_only_required(ROAS, [selected, unselected]) is False
    selected["sample"] = [["paid ad spend and delivered_at are mentioned in a cell"]]
    assert schema_only_required(ROAS, [selected]) is True


@pytest.mark.parametrize(
    "extra",
    [
        ("date", "VARCHAR"),
        ("event_time", "TIMESTAMP"),
        ("unclassified", "DATE"),
        ("status", "VARCHAR"),
    ],
)
def test_ambiguous_delivery_fields_keep_tools(extra: tuple[str, str]) -> None:
    assert schema_only_required(DELIVERY, [info(extra)]) is False


@pytest.mark.parametrize(
    "question",
    [
        "What is ROAS and total revenue?",
        "What is the on-time delivery rate? Also show revenue.",
        "What is ROAS using the uploaded campaign file?",
        "What is ROAS using https://example.invalid/data.csv?",
        "What is the on-time delivery rate from another table?",
        "What does ROAS mean?",
        "How do I calculate ROAS?",
        "We need ROAS.",
        "What is total sales revenue?",
        "What is ROAS or revenue?",
        "What is the on-time delivery rate? Show the first orders.",
    ],
)
def test_mixed_educational_or_unknown_references_preserve_tools(question: str) -> None:
    assert schema_only_candidate(question) is False
    assert schema_only_required(question, [info()]) is False


def test_empty_or_incomplete_schema_keeps_normal_path() -> None:
    assert schema_only_required(DELIVERY, []) is False
    unknown = info()
    unknown["columns"] = []
    assert schema_only_required(DELIVERY, [unknown]) is False
    incomplete = info(("", "DOUBLE"))
    assert schema_only_required(ROAS, [incomplete]) is False


def test_campaign_named_schema_does_not_infer_generic_revenue_is_unattributed() -> None:
    assert schema_only_required(ROAS, [info(name="paid_campaigns")]) is False
