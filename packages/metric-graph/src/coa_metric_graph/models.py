# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Immutable carriers for the finite graph profile and its runtime boundary."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Scalar = Decimal | int | str


class Frozen(BaseModel):
    """Forbid extra fields and mutation on typed carriers."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Refused(Frozen):
    """A deliberate refusal, distinct from an unexpected runtime failure."""

    status: Literal["refused"] = "refused"
    stage: str
    code: str
    message: str


class AdmissionError(ValueError):
    """Carry a typed refusal through a parser's failure boundary."""

    def __init__(self, stage: str, code: str, message: str) -> None:
        """Construct a parser failure with its externally returned payload."""
        super().__init__(message)
        self.payload = Refused(stage=stage, code=code, message=message)


class Term(Frozen):
    """A parsed variable or a fixed RDF term."""

    kind: Literal["variable", "iri", "string", "number"]
    value: str


class Triple(Frozen):
    """One fixed-predicate triple pattern."""

    subject: Term
    predicate: Term
    object: Term


class Comparison(Frozen):
    """One simple relational filter."""

    left: Term
    operator: Literal["=", "!=", "<", "<=", ">", ">="]
    right: Term


class Count(Frozen):
    """A count threshold: each test compares the member's distinct ``counted`` values over the triples (0 if none)."""

    counted: Term
    tests: tuple[Comparison, ...]  # each test's left is ``counted``, standing for its count


class Body(Frozen):
    """A flat connected body represented without executable text; with ``count``, a count threshold over it."""

    triples: tuple[Triple, ...]
    filters: tuple[Comparison, ...]
    count: Count | None = None


class Parameter(Frozen):
    """One common parameter concept with exact normalized metadata."""

    name: str
    type: Literal["number", "enum", "entity"]
    has_default: bool = False
    default: Scalar | None = None
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    allowed_values: tuple[str, ...] = ()


class Preset(Frozen):
    """A named immutable set of governed bindings."""

    name: str
    values: tuple[tuple[str, Scalar], ...]


class Metric(Frozen):
    """A governed positive graph fragment."""

    name: str
    source_id: str
    member: str
    body: Body
    parameters: tuple[Parameter, ...]
    presets: tuple[Preset, ...]
    entity: str | None = None  # the segment's entity, when it declares one


class Catalog(Frozen):
    """The complete admitted model and backend catalog."""

    envelope: dict[str, object]
    payload: dict[str, object]
    source_id: str
    graph: str
    metrics: tuple[Metric, ...]
    admitted_yaml: str = Field(default="", exclude=True, repr=False)


class PredicatePolicy(Frozen):
    """Trusted cardinality and value declarations for one predicate (source policy, not imported metadata)."""

    predicate: str
    functional: bool = False
    inverse_functional: bool = False
    iri_valued: bool = False
    multi_valued: bool = False
    datatypes: tuple[str, ...] = ()


class Source(Frozen):
    """Execution authority provided independently of imported metadata."""

    id: str
    dataset_path: str
    graph: str
    max_rows: int
    timeout_seconds: float
    predicate_policy: tuple[PredicatePolicy, ...] = ()
    max_groups: int = 1000
    significant_digits: int | None = None  # a declared numeric precision (15 for Neptune); None: undeclared
    datetime_storage: Literal["lexical", "utc"] = "lexical"  # "utc": stored xsd:dateTime reads back as an instant
    fact_identity: tuple[str, ...] | None = None  # fact predicates, one IRI per real fact; None: unrecorded


class Condition(Frozen):
    """A single ordered metric occurrence with normalized bindings."""

    metric: Metric
    values: tuple[tuple[str, Scalar], ...]
    # (parameter, operator, bounds): a number the caller compares its own way (eq, gt, gte, lt, lte, or between with
    # a low and a high); its first bound is also its value above.
    stated: tuple[tuple[str, str, tuple[Scalar, ...]], ...] = ()


class Compiled(Frozen):
    """A completely guarded query with trusted execution settings."""

    status: Literal["ok"] = "ok"
    read: Literal["members", "count"]
    source_id: str
    query: str
    source: Source


class QueryCell(Frozen):
    """An RDF IRI or literal lexical form returned by a trusted operation; an unbound cell is recorded, not raised."""

    kind: Literal["iri", "literal", "blank", "unbound"]
    value: str = ""
    datatype: str | None = None  # a literal's datatype; None if the operation did not record it


class QueryRows(Frozen):
    """A bounded immutable observation of the local RDF query."""

    columns: tuple[str, ...]
    rows: tuple[tuple[QueryCell, ...], ...]


class Success(Frozen):
    """A successful complete result with its exact generated query."""

    status: Literal["ok"] = "ok"
    read: Literal["members", "count"]
    source_id: str
    query: str
    members: tuple[str, ...] | None = None
    count: int | None = None
