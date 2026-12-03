"""Route clear missing-input questions using selected column metadata."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final, Literal

from app.datastore import MAX_COLUMNS, MAX_TABLES, DatasetSchema

MAX_ROUTE_QUESTION_CHARS: Final = 2_000
REQUEST_START: Final = re.compile(r"^(?:what\b|how\b|can you\b|could you\b)")
EDUCATIONAL: Final = re.compile(
    r"\b(?:mean|meaning|define|definition|explain|formula|calculated)\b|"
    r"^how (?:do|does|to|can i)\b|\bwhat data\b"
)
MIXED: Final = re.compile(
    r"\b(?:and|also|plus|then|versus|vs|compare|comparison)\b|as well as|[;,\n]|[.!?]\s+\S"
)
UNKNOWN_REFERENCE: Final = re.compile(
    r"https?://|www\.|[\\/`\"]|\.(?:csv|xlsx?|json|parquet)\b|"
    r"\b(?:join|link|lookup|attached|external|another|other)\b|"
    r"\b(?:table|file|dataset)\s+(?!is\b|has\b|contains\b|provided\b)\w+"
)
SOURCE_REQUEST: Final = re.compile(r"\b(?:from|using|based on)\b")
CURRENT_SOURCE: Final = re.compile(
    r"\b(?:from|using|based on)\s+(?:only\s+)?(?:this|these|the selected)\s+"
    r"(?:data|dataset|file|table|tables|orders)\b"
)
DELIVERY_RATE: Final = re.compile(r"\b(?:percentage|percent|rate|proportion|share)\b")
DELIVERY_TOPIC: Final = re.compile(r"\b(?:delivery|deliveries|delivered|shipments|arrived)\b")
ON_TIME: Final = re.compile(r"\bon[- ]time\b|\bon or before\b|\bby (?:their |the )?promised\b")
AD_RETURN: Final = re.compile(r"\broas\b|\breturn on (?:advertising|ad|paid ad) spend\b")
NON_NAME: Final = re.compile(r"[^a-z0-9]+")
CAMEL_BOUNDARY: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

PROMISED_FIELDS: Final = frozenset(
    {"promised_at", "promise_date", "due_date", "delivery_deadline", "eta"}
)
DELIVERED_FIELDS: Final = frozenset(
    {
        "delivered_at",
        "actual_delivery_date",
        "delivery_date",
        "delivery_status",
        "on_time",
        "ontime",
    }
)
DELIVERY_TOKENS: Final = frozenset(
    {
        "delivery",
        "delivered",
        "deliver",
        "promised",
        "promise",
        "arrival",
        "arrived",
        "shipping",
        "shipped",
        "shipment",
        "fulfillment",
        "eta",
    }
)
CLEAR_ORDER_DATES: Final = frozenset(
    {"order_date", "ordered_at", "order_timestamp", "purchase_date"}
)
AMBIGUOUS_DELIVERY: Final = frozenset({"date", "timestamp", "event_time", "status", "completed_at"})
SPEND_FIELDS: Final = frozenset(
    {
        "ad_spend",
        "advertising_spend",
        "paid_media_spend",
        "marketing_cost",
        "campaign_cost",
        "campaign_spend",
        "spend",
        "cost",
        "costs",
        "budget",
        "expense",
        "expenses",
    }
)
ATTRIBUTION_FIELDS: Final = frozenset(
    {"ad_revenue", "attributed_revenue", "campaign_revenue", "paid_revenue", "roas"}
)
AD_TOKENS: Final = frozenset(
    {
        "ad",
        "ads",
        "advertising",
        "campaign",
        "marketing",
        "attribution",
        "attributed",
        "paid",
        "utm",
        "spend",
        "spent",
        "spending",
        "cost",
        "costs",
        "budget",
        "expense",
        "expenses",
    }
)
AMBIGUOUS_AD_FIELDS: Final = frozenset(
    {"amount", "value", "metric_value", "total_amount", "measure"}
)
EXPLICIT_AD_SPEND: Final = frozenset(
    {"ad_spend", "advertising_spend", "paid_ad_spend", "paid_media_spend"}
)
SPEND_NAME_TOKENS: Final = frozenset({"spend", "spent", "spending"})
ATTRIBUTION_HINTS: Final = frozenset(
    {"channel", "source", "medium", "conversion", "conversions", "gclid", "tracking", "click"}
)
ROAS_MAPPING: Final = re.compile(
    r"\b(?:revenue|sales|numerator|proxy|assume|assuming)\b", re.IGNORECASE
)
NUMERIC_COLUMN: Final = re.compile(r"^(?:[A-Z]*INT\b|DOUBLE\b|FLOAT\b|REAL\b|DECIMAL\b)")

type MetricFamily = Literal["delivery", "roas"]
type ClarificationMode = Literal["missing_inputs", "missing_roas_attribution"]


def metric_family(question: str) -> MetricFamily | None:
    """Recognize one direct metric request, not teaching or mixed linked tasks."""
    if not question or len(question) > MAX_ROUTE_QUESTION_CHARS:
        return None
    text = " ".join(question.casefold().split())
    if not REQUEST_START.search(text) or EDUCATIONAL.search(text) or question.count("?") > 1:
        return None
    if MIXED.search(question.casefold()) or UNKNOWN_REFERENCE.search(text):
        return None
    remaining = CURRENT_SOURCE.sub("", text).replace("on or before", "")
    if SOURCE_REQUEST.search(remaining) or re.search(r"\bor\b", remaining):
        return None
    delivery = bool(
        DELIVERY_RATE.search(text) and DELIVERY_TOPIC.search(text) and ON_TIME.search(text)
    )
    advertising = AD_RETURN.search(text) is not None
    if delivery == advertising:
        return None
    return "delivery" if delivery else "roas"


def schema_only_candidate(question: str) -> bool:
    """Opt in before fetching metadata; no row counts or previews are required."""
    return metric_family(question) is not None


def normalized_name(name: str) -> str:
    """Normalize explicit column conventions, without interpreting row values."""
    return NON_NAME.sub("_", CAMEL_BOUNDARY.sub("_", name).casefold()).strip("_")


def possible_delivery_field(name: str, type_name: str) -> bool:
    """Keep tools for either role or an ambiguous date/status candidate."""
    column = normalized_name(name)
    tokens = frozenset(column.split("_"))
    if column in PROMISED_FIELDS | DELIVERED_FIELDS | AMBIGUOUS_DELIVERY:
        return True
    if tokens & DELIVERY_TOKENS:
        return True
    return (
        "TIME" in type_name.upper() or "DATE" in type_name.upper()
        if column not in CLEAR_ORDER_DATES
        else False
    )


def possible_ad_field(name: str) -> bool:
    """Require explicit spend/attribution absence; ambiguous amounts keep tools."""
    column = normalized_name(name)
    return bool(
        column in SPEND_FIELDS | ATTRIBUTION_FIELDS | AMBIGUOUS_AD_FIELDS
        or frozenset(column.split("_")) & AD_TOKENS
    )


def valid_schema(dataset: DatasetSchema) -> bool:
    """Require bounded, complete column metadata before withholding tools."""
    columns = dataset["columns"]
    return (
        bool(dataset["name"])
        and 0 < len(columns) <= MAX_COLUMNS
        and all(column["name"] and column["type"] for column in columns)
    )


def missing_both_inputs(family: MetricFamily, dataset: DatasetSchema) -> bool:
    """Check that this selected table supplies no plausible metric input."""
    if family == "delivery":
        return not any(
            possible_delivery_field(col["name"], col["type"]) for col in dataset["columns"]
        )
    return not possible_ad_field(dataset["name"]) and not any(
        possible_ad_field(col["name"]) for col in dataset["columns"]
    )


def has_attribution_signal(name: str) -> bool:
    """Keep analysis available when a name could identify attribution."""
    tokens = frozenset(name.split("_"))
    return possible_ad_field(name) or bool(tokens & ATTRIBUTION_HINTS)


def spend_without_attribution(question: str, dataset: DatasetSchema) -> bool:
    """Spot clear spend and leave potential revenue mappings for analysis."""
    if ROAS_MAPPING.search(question):
        return False
    table_tokens = frozenset(normalized_name(dataset["name"]).split("_"))
    if table_tokens & (AD_TOKENS - SPEND_NAME_TOKENS):
        return False
    columns = [(normalized_name(col["name"]), col["type"]) for col in dataset["columns"]]
    return any(
        name in EXPLICIT_AD_SPEND and NUMERIC_COLUMN.match(kind.upper()) for name, kind in columns
    ) and not any(
        has_attribution_signal(name) for name, _ in columns if name not in EXPLICIT_AD_SPEND
    )


def schema_only_mode(question: str, datasets: Sequence[DatasetSchema]) -> ClarificationMode | None:
    """Choose a clarification from complete selected metadata for a recognized request."""
    family = metric_family(question)
    if family is None or not 0 < len(datasets) <= MAX_TABLES:
        return None
    if not all(valid_schema(dataset) for dataset in datasets):
        return None
    if all(missing_both_inputs(family, dataset) for dataset in datasets):
        return "missing_inputs"
    # One clear table supports the targeted missing-attribution check. Other
    # schemas can have linked or already aggregated attribution data.
    if family == "roas" and len(datasets) == 1 and spend_without_attribution(question, datasets[0]):
        return "missing_roas_attribution"
    return None


def schema_only_required(question: str, datasets: Sequence[DatasetSchema]) -> bool:
    """Report whether this question takes a clarification path without tools."""
    return schema_only_mode(question, datasets) is not None
