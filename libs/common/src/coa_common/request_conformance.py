# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one request-level conformance matrix: every layer runs these calls through its entry point.

``CATALOG`` is the namespace the cases assume, in ``RequestCatalog``'s shape (tier1's MeasureCatalog shape):
customers (key customer_id; credit, a decimal; region, a filterable string dimension) and orders (amount, a
filterable decimal; secret), orders many-to-one to customers, the entity customer, the segment credit_at_least
(a required number floor, presets low and high) on customers, and the metric revenue (SUM of orders.amount, which
allows groupBy customers.region and filters on orders.amount). Each case is ``(id, call, expected code or "ok")``.
A case at one level keeps its code when a later level's violation is added: the ``+filter``,
``+group`` and ``+segment`` variants pin that. Standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Parameter:
    """A segment parameter."""

    name: str
    type: str
    default: object | None = None
    minimum: float | None = None
    maximum: float | None = None
    allowed_values: tuple[str, ...] = ()
    iri: bool = False


@dataclass(frozen=True)
class Segment:
    """A segment on a dataset, selecting an entity."""

    name: str
    dataset: str
    entity: str | None
    parameters: dict[str, Parameter] = field(default_factory=dict)
    presets: dict[str, dict[str, object]] = field(default_factory=dict)


@dataclass(frozen=True)
class DatasetField:
    """A field of a dataset."""

    name: str
    datatype: str
    dimension: bool = False
    filterable: bool = False
    allowed_values: tuple[object, ...] = ()
    scale: int | None = None


@dataclass(frozen=True)
class Dataset:
    """A dataset and its fields."""

    name: str
    fields: dict[str, DatasetField]


@dataclass(frozen=True)
class Relationship:
    """A declared join from the many side."""

    name: str
    from_dataset: str
    to_dataset: str
    to_columns: tuple[str, ...]
    cardinality: str


@dataclass(frozen=True)
class Entity:
    """The member a read is about."""

    name: str
    dataset: str
    key: str
    dimensions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Metric:
    """A metric over its base dataset."""

    name: str
    dataset: str
    allowed_dimensions: tuple[str, ...] = ()
    allowed_filters: tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalog:
    """The namespace the matrix assumes."""

    entities: dict[str, Entity]
    datasets: dict[str, Dataset]
    relationships: tuple[Relationship, ...]
    segments: dict[str, Segment]
    metrics: dict[str, Metric]
    max_segments: int = 8
    allow_exclusion: bool = True


CUSTOMERS = Dataset(
    "customers",
    {
        "customer_id": DatasetField("customer_id", "string"),
        "credit": DatasetField("credit", "decimal"),
        "region": DatasetField("region", "string", dimension=True, filterable=True),
    },
)
ORDERS = Dataset(
    "orders",
    {
        "order_id": DatasetField("order_id", "string"),
        "customer_id": DatasetField("customer_id", "string"),
        "amount": DatasetField("amount", "decimal", filterable=True),
        "secret": DatasetField("secret", "string"),
    },
)
FLOOR = Parameter("floor", "number")
CATALOG = Catalog(
    entities={"customer": Entity("customer", "customers", "customer_id", ("customers.region",))},
    datasets={"customers": CUSTOMERS, "orders": ORDERS},
    relationships=(Relationship("orders_to_customers", "orders", "customers", ("customer_id",), "many_to_one"),),
    segments={
        "credit_at_least": Segment(
            "credit_at_least", "customers", "customer", {"floor": FLOOR}, {"low": {"floor": 1}, "high": {"floor": 9}}
        )
    },
    metrics={"revenue": Metric("revenue", "orders", ("customers.region",), ("orders.amount",))},
)

SEGMENT = [{"segment": "credit_at_least", "params": {"floor": 5}}]
UNDECLARED = {"dimension": "orders.nosuch", "operator": "equals", "values": ["x"]}
BAD_GROUP = [{"field": "customers.credit"}]
C: dict[str, Any] = {"entity": "customer"}
SUM: dict[str, Any] = {**C, "segments": SEGMENT, "metrics": ["revenue"]}

LEVEL1 = [  # the request shape
    ("undeclared-member", {**SUM, "nosuch": 1}, "undeclared_field"),
    ("segment-member", {**C, "segments": [{**SEGMENT[0], "x": 1}], "metrics": ["revenue"]}, "undeclared_field"),
    ("entity-not-a-name", {**SUM, "entity": 5}, "invalid_shape"),
    ("segments-not-a-list", {**SUM, "segments": SEGMENT[0]}, "invalid_shape"),
    ("logic-xor", {**SUM, "segmentLogic": "XOR"}, "not_in_enum"),
    ("logic-number", {**SUM, "segmentLogic": 5}, "invalid_type"),
    ("polarity-maybe", {**C, "segments": [{**SEGMENT[0], "polarity": "maybe"}], "metrics": ["revenue"]}, "not_in_enum"),
    ("order-by", {**SUM, "orderBy": "x"}, "unsupported_feature"),
    (
        "two-group-by",
        {**SUM, "groupBy": [{"field": "customers.region"}, {"field": "customers.credit"}]},
        "unsupported_feature",
    ),
    ("two-metrics", {**SUM, "metrics": ["revenue", "revenue"]}, "unsupported_composition"),
    ("nine-segments", {**SUM, "segments": SEGMENT * 9}, "unsupported_composition"),
    ("members-no-bound", {**C, "read": "members", "segments": SEGMENT}, "undeclared_field"),
    ("members-bound-zero", {**C, "read": "members", "maxMembers": 0, "segments": SEGMENT}, "out_of_bounds"),
    ("members-bound-text", {**C, "read": "members", "maxMembers": "5", "segments": SEGMENT}, "invalid_type"),
    (
        "members-sample-limit-zero",
        {**C, "read": "members", "maxMembers": 5, "limit": 0, "segments": SEGMENT},
        "out_of_bounds",
    ),
    (
        "members-sample-limit-negative",
        {**C, "read": "members", "maxMembers": 5, "limit": -1, "segments": SEGMENT},
        "out_of_bounds",
    ),
    (
        "members-sample-limit-above-bound",
        {**C, "read": "members", "maxMembers": 5, "limit": 6, "segments": SEGMENT},
        "out_of_bounds",
    ),
    (
        "members-sample-limit-text",
        {**C, "read": "members", "maxMembers": 5, "limit": "2", "segments": SEGMENT},
        "invalid_type",
    ),
    ("metric-limit", {**SUM, "limit": 2}, "unsupported_feature"),
    (
        "all-excluded",
        {**C, "segments": [{**SEGMENT[0], "polarity": "exclude"}], "metrics": ["revenue"]},
        "unsupported_feature",
    ),
]
GROUPS = [  # each case's outcome on a layer that serves segmentGroups; one that does not refuses it
    ("groups-or", {**SUM, "segmentGroups": [{"logic": "OR", "segments": SEGMENT * 2}]}, "ok"),
    ("groups-empty", {**SUM, "segmentGroups": []}, "unsupported_composition"),
    (
        "groups-nested",
        {**SUM, "segmentGroups": [{"logic": "OR", "segments": SEGMENT * 2, "segmentGroups": []}]},
        "unsupported_composition",
    ),
]
LEVEL2 = [  # the metric and the entity
    ("unknown-metric", {**SUM, "metrics": ["nosuch"]}, "unknown_metric"),
    ("segment-as-metric", {**SUM, "metrics": ["credit_at_least"]}, "wrong_kind"),
    ("unknown-entity", {**SUM, "entity": "nobody"}, "incompatible_member"),
    ("count-unknown-entity", {"entity": "nobody", "read": "count", "segments": SEGMENT}, "incompatible_member"),
]
LEVEL3 = [  # the segments and their parameters
    ("unknown-segment", {**SUM, "segments": [{"segment": "zz"}]}, "unknown_metric"),
    ("metric-as-segment", {**SUM, "segments": [{"segment": "revenue"}]}, "wrong_kind"),
    ("parameter-missing", {**SUM, "segments": [{"segment": "credit_at_least"}]}, "unbound_parameter"),
    (
        "parameter-text",
        {**SUM, "segments": [{"segment": "credit_at_least", "params": {"floor": "high"}}]},
        "invalid_type",
    ),
    (
        "parameter-list",
        {**SUM, "segments": [{"segment": "credit_at_least", "params": {"floor": [5]}}]},
        "invalid_shape",
    ),
    (
        "parameter-undeclared",
        {**SUM, "segments": [{"segment": "credit_at_least", "params": {"floor": 5, "zz": 1}}]},
        "undeclared_field",
    ),
    ("params-not-an-object", {**SUM, "segments": [{"segment": "credit_at_least", "params": [5]}]}, "invalid_shape"),
    ("unknown-preset", {**SUM, "segments": [{"segment": "credit_at_least", "preset": "nope"}]}, "unknown_preset"),
    (
        "preset-conflict",
        {**SUM, "segments": [{"segment": "credit_at_least", "preset": "low", "params": {"floor": 2}}]},
        "binding_conflict",
    ),
]
LEVEL4 = [  # groupBy
    ("group-not-a-dimension", {**SUM, "groupBy": BAD_GROUP}, "undeclared_dimension"),
    ("group-undeclared", {**SUM, "groupBy": [{"field": "customers.nosuch"}]}, "undeclared_dimension"),
]
LEVEL5 = [  # the filters
    ("undeclared-filter", {**SUM, "filters": [UNDECLARED]}, "undeclared_filter"),
    (
        "filter-not-listed",
        {**SUM, "filters": [{"dimension": "customers.region", "operator": "equals", "values": ["W"]}]},
        "undeclared_filter",
    ),
    ("segment-free-count-undeclared-filter", {**C, "read": "count", "filters": [UNDECLARED]}, "undeclared_filter"),
]
OK = [
    ("sum", SUM, "ok"),
    ("sum-preset", {**SUM, "segments": [{"segment": "credit_at_least", "preset": "high"}]}, "ok"),
    ("grouped", {**SUM, "groupBy": [{"field": "customers.region"}]}, "ok"),
    ("filtered", {**SUM, "filters": [{"dimension": "orders.amount", "operator": "gt", "values": [5]}]}, "ok"),
    ("count", {**C, "read": "count", "segments": SEGMENT}, "ok"),
    ("members", {**C, "read": "members", "maxMembers": 5, "segments": SEGMENT}, "ok"),
    ("members-sample", {**C, "read": "members", "maxMembers": 5, "limit": 2, "segments": SEGMENT}, "ok"),
    (
        "filter-only-count",
        {**C, "read": "count", "filters": [{"dimension": "customers.region", "operator": "equals", "values": ["W"]}]},
        "ok",
    ),
    ("segment-free-count", {**C, "read": "count"}, "unsupported_composition"),
]


def _with(call: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {**call, **extra}


def _later(level: int, case: tuple[str, dict[str, Any], str]) -> list[tuple[str, dict[str, Any], str]]:
    """The case with each later level's violation added: its code must not change."""
    name, call, code = case
    out = []
    if level < 5:
        out.append((f"{name}+filter", _with(call, filters=[UNDECLARED]), code))
    if level < 4 and "read" not in call and "groupBy" not in call:
        out.append((f"{name}+group", _with(call, groupBy=BAD_GROUP), code))
    if level < 3 and isinstance(call.get("segments"), list) and level != 1:
        out.append((f"{name}+segment", _with(call, segments=[{"segment": "zz"}]), code))
    return out


def group_cases(serves_groups: bool) -> list[tuple[str, dict[str, Any], str]]:
    """The group cases as a layer answers them: by its own 'serves groups' flag."""
    return [(name, call, code if serves_groups else "unsupported_feature") for name, call, code in GROUPS]


def all_cases(*, serves_groups: bool = False) -> list[tuple[str, dict[str, Any], str]]:
    """Every case: each level's violations alone and with every later level's violation added, and the controls.

    The group cases come last, as a layer whose 'serves groups' flag is ``serves_groups`` answers them.
    """
    levels = [LEVEL1, LEVEL2, LEVEL3, LEVEL4, LEVEL5]
    cases = [c for level in levels for c in level] + OK
    later = [v for n, level in enumerate(levels, 1) for c in level for v in _later(n, c)]
    return cases + later + group_cases(serves_groups)


# --- step 2, reach: an opt-in matrix on a wider namespace ----------------

PAGEVIEWS = Dataset("pageviews", {"customer_id": DatasetField("customer_id", "string")})
RETURNS = Dataset("returns", {"customer_id": DatasetField("customer_id", "string")})
TICKETS = Dataset("tickets", {"customer_id": DatasetField("customer_id", "string")})
REACH_CATALOG = Catalog(
    entities=CATALOG.entities,
    datasets={**CATALOG.datasets, "pageviews": PAGEVIEWS, "returns": RETURNS, "tickets": TICKETS},
    relationships=(
        *CATALOG.relationships,
        Relationship("returns_to_customers", "returns", "customers", ("customer_id",), "many_to_one"),
        Relationship("returns_by_agent", "returns", "customers", ("customer_id",), "many_to_one"),
        Relationship("tickets_from_customers", "tickets", "customers", ("customer_id",), "one_to_many"),
    ),
    segments=CATALOG.segments,
    metrics={
        **CATALOG.metrics,
        "visits": Metric("visits", "pageviews"),
        "refunds": Metric("refunds", "returns"),
        "ticket_hours": Metric("ticket_hours", "tickets"),
    },
)
"""CATALOG plus pageviews (no relationship), returns (two to customers) and tickets (one-to-many to customers)."""
REACH = [  # step 2: the metric's dataset must reach the entity many-to-one by one declared path
    ("unreachable-metric", {**SUM, "metrics": ["visits"]}, "unreachable_dimension"),
    ("ambiguous-metric-path", {**SUM, "metrics": ["refunds"]}, "ambiguous_join_path"),
    ("fan-out-metric-path", {**SUM, "metrics": ["ticket_hours"]}, "fan_out_refused"),
]


def reach_cases() -> list[tuple[str, dict[str, Any], str]]:
    """The reach cases on REACH_CATALOG, alone and with each later level's violation: reach comes before groupBy."""
    return REACH + [v for c in REACH for v in _later(2, c)]
