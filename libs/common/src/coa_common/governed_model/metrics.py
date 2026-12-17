# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Metrics: how much, as a stored object.

A metric has exactly one measure form. The target form is ``{agg, field}`` over a field
of its base dataset, and every SQL dialect is rendered from it, so no per-dialect text is
stored. ``sqlStatement`` is the legacy full-SELECT form, kept for legacy records only.
``fragment`` is a metric-store fragment metric's body moved to the governed store: its
FragmentSpec storage dict, kept unchanged, with its ``dataSourceId`` and ``sourceTable``,
so FragmentSpec stays the one fragment contract. ``sparqlStatement`` is a raw
SPARQL metric: one query, run as written; it is read-only in this release
(``READ_ONLY_MEASURES``): read when stored, never written, because the previous release
can't read it. ``ratio`` and ``derived`` are
reserved union members: they decode to "not implemented" today, and adding them later adds
members only.

Business ownership (``governance``) is declared by the author; ``definedBy`` and
``updatedBy`` are principal facts the service records on the envelope.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import _shape, aggregates
from coa_common.governed_model.datasets import TIME_GRAINS, Dataset, is_iana_zone
from coa_common.governed_model.governance import Governance, decode_governance, encode_governance
from coa_common.governed_model.refusals import (
    ALIAS_CONFLICT,
    SCHEMA_VALIDATION,
    UNSUPPORTED_KIND,
    UNSUPPORTED_SYNTAX,
    ModelError,
)

GRAINS = frozenset({"FACT", "MEMBER"})
TIME_SEMANTICS = frozenset({"EVENT", "AS_OF"})
"""When a fact happened (EVENT), or the date a snapshot fact is valid for (AS_OF)."""
AGGREGATES = aggregates.served()
NUMERIC_ONLY = frozenset(name for name in AGGREGATES if aggregates.TABLE[name].input == "numeric")
NUMERIC_DATATYPES = frozenset({"integer", "decimal", "double"})
_AGGREGATE_NAMES = "|".join(sorted(AGGREGATES, key=lambda name: (-len(name), name)))
_MEASURE_TEXT = re.compile(rf"^({_AGGREGATE_NAMES})\(\s*([A-Za-z_]\w*\.[A-Za-z_]\w*)\s*\)$")
_COUNT_DISTINCT_TEXT = re.compile(r"^COUNT\(\s*DISTINCT\s+([A-Za-z_]\w*\.[A-Za-z_]\w*)\s*\)$")


@dataclass(frozen=True)
class AggMeasure:
    """The target measure: one aggregate over one field of the base dataset."""

    agg: str
    field: str


@dataclass(frozen=True)
class SqlStatementMeasure:
    """The legacy measure: hand-authored statements per dialect."""

    dialects: tuple[tuple[str, str], ...]
    source_table: str
    data_source_id: str


@dataclass(frozen=True)
class FragmentMeasure:
    """A fragment metric's body: its FragmentSpec storage dict, unchanged, on one table of one source."""

    spec: Mapping[str, Any] = field(hash=False)
    source_table: str
    data_source_id: str


@dataclass(frozen=True)
class SparqlStatementMeasure:
    """A raw SPARQL metric: one full query on one graph source, run as written."""

    query: str
    data_source_id: str


Measure = AggMeasure | SqlStatementMeasure | FragmentMeasure | SparqlStatementMeasure
READ_ONLY_MEASURES: dict[type, str] = {SparqlStatementMeasure: "sparqlStatement"}
"""The forms this release reads but never writes (reader-first): each by its member name."""


@dataclass(frozen=True)
class MetricFilter:
    """A mandatory definition-time filter: a segment and its bound values."""

    segment_id: str
    values: dict[str, Decimal | str] = field(default_factory=dict)


@dataclass(frozen=True)
class AiContext:
    """How an assistant should read the metric: synonyms, instructions and examples, kept verbatim."""

    synonyms: tuple[str, ...] = ()
    instructions: str = ""
    examples: tuple[str, ...] = ()


@dataclass(frozen=True)
class Metric:
    """A stored metric at one revision."""

    metric_id: str
    name: str
    measure: Measure
    dataset: str | None = None
    description: str | None = None
    return_type: str | None = None
    unit: str | None = None
    default_time_grain: str | None = None
    time_dimension: str | None = None
    allowed_dimensions: tuple[str, ...] = ()
    allowed_filters: tuple[str, ...] = ()
    filters: tuple[MetricFilter, ...] = ()
    governance: Governance = Governance()
    scale: int | None = None
    grain: str = "FACT"
    timezone: str | None = None
    time_semantics: str | None = None
    ai_context: AiContext | None = None
    ontology_concepts: tuple[str, ...] = ()
    effective_from: str | None = None
    defined_by: str = ""
    updated_by: str = ""
    revision: int = 1
    label: str | None = None


def _agg(doc: Any) -> AggMeasure:
    _shape.members(doc, "measure", ("agg", "field"))
    return AggMeasure(_shape.choice(doc["agg"], AGGREGATES, "measure.agg"), _shape.qualified(doc["field"], "field"))


def _sql_statement(value: Any) -> SqlStatementMeasure:
    doc = _shape.mapping(value, "measure.sqlStatement")
    _shape.members(doc, "measure.sqlStatement", ("dialects", "sourceTable", "dataSourceId"), ("dialectOrder",))
    dialects = _shape.mapping(doc["dialects"], "measure.sqlStatement.dialects")
    if not dialects:
        raise ModelError(SCHEMA_VALIDATION, "measure.sqlStatement.dialects is empty")
    texts = {_shape.text(k, "dialect"): _shape.text(v, f"dialect {k}") for k, v in dialects.items()}
    return SqlStatementMeasure(
        tuple((d, texts[d]) for d in _dialect_order(doc, texts)),
        _source_table(doc["sourceTable"], "measure.sqlStatement.sourceTable"),
        _shape.text(doc["dataSourceId"], "measure.sqlStatement.dataSourceId"),
    )


def _fragment(value: Any) -> FragmentMeasure:
    """The FragmentSpec storage dict as stored, once it reads as a FragmentSpec with a member key."""
    doc = _shape.mapping(value, "measure.fragment")
    _shape.members(doc, "measure.fragment", ("spec", "sourceTable", "dataSourceId"))
    spec = _shape.mapping(doc["spec"], "measure.fragment.spec")
    try:
        member_key = FragmentSpec.from_dict(dict(spec)).member_key
    except ValueError as exc:
        raise ModelError(SCHEMA_VALIDATION, f"measure.fragment.spec is not a fragment: {exc}") from exc
    if not member_key:
        raise ModelError(SCHEMA_VALIDATION, "measure.fragment.spec has no member_key")
    return FragmentMeasure(
        copy.deepcopy(dict(spec)),
        _source_table(doc["sourceTable"], "measure.fragment.sourceTable"),
        _shape.text(doc["dataSourceId"], "measure.fragment.dataSourceId"),
    )


SOURCE_TABLE_MAX = 256
"""CreateMetric's sourceTable bound (SourceTableName): any text up to this length, as the metric store holds it."""


def _sparql_statement(value: Any) -> SparqlStatementMeasure:
    doc = _shape.mapping(value, "measure.sparqlStatement")
    _shape.members(doc, "measure.sparqlStatement", ("query", "dataSourceId"))
    query = _shape.text(doc["query"], "measure.sparqlStatement.query")
    if not query.strip():
        raise ModelError(SCHEMA_VALIDATION, "measure.sparqlStatement.query is blank")
    return SparqlStatementMeasure(query, _shape.text(doc["dataSourceId"], "measure.sparqlStatement.dataSourceId"))


def _source_table(value: Any, where: str) -> str:
    table = _shape.text(value, where)
    if len(table) > SOURCE_TABLE_MAX:
        raise ModelError(SCHEMA_VALIDATION, f"{where} is longer than {SOURCE_TABLE_MAX} characters")
    return table


def _dialect_order(doc: Any, texts: dict[str, str]) -> list[str]:
    """Main's declared order, kept because Tier 1 runs TRINO or else the first entry; sorted when none is stored."""
    if "dialectOrder" not in doc:
        return sorted(texts)
    order = [_shape.text(d, "dialect") for d in _shape.listed(doc["dialectOrder"], "measure.sqlStatement.dialectOrder")]
    if sorted(order) != sorted(texts):
        raise ModelError(
            SCHEMA_VALIDATION, f"measure.sqlStatement.dialectOrder {order} is not the dialects {sorted(texts)}"
        )
    return order


MEASURE_CODECS: dict[str, Callable[[Any], Measure] | None] = {
    "agg": _agg,
    "sqlStatement": lambda doc: _sql_statement(doc["sqlStatement"]),
    "fragment": lambda doc: _fragment(doc["fragment"]),
    "sparqlStatement": lambda doc: _sparql_statement(doc["sparqlStatement"]),
    "ratio": None,
    "derived": None,
}


def parse_measure_text(text: str) -> AggMeasure:
    """Parse authoring text such as ``SUM(orders.amount)``; anything else is unsupported."""
    distinct = _COUNT_DISTINCT_TEXT.match(text.strip())
    if distinct is not None:
        return AggMeasure("COUNT_DISTINCT", distinct.group(1))
    match = _MEASURE_TEXT.match(text.strip())
    if match is None:
        raise ModelError(UNSUPPORTED_SYNTAX, f"measure text {text!r} is outside the measure grammar")
    return AggMeasure(match.group(1), match.group(2))


def decode_measure(value: Any) -> Measure:
    """Decode exactly one measure form."""
    if isinstance(value, str):
        return parse_measure_text(value)
    doc = _shape.mapping(value, "measure")
    target = "agg" in doc or "field" in doc
    forms = [k for k in doc if k in MEASURE_CODECS and k not in ("agg", "field")] + (["agg"] if target else [])
    if len(forms) != 1:
        raise ModelError(SCHEMA_VALIDATION, f"a measure has exactly one form, not {sorted(forms)}")
    codec = MEASURE_CODECS[forms[0]]
    if codec is None:
        raise ModelError(UNSUPPORTED_KIND, f"measure form {forms[0]!r} is reserved and not implemented")
    if forms[0] != "agg":
        _shape.members(doc, "measure", (forms[0],))
    return codec(doc)


def _filter(value: Any) -> MetricFilter:
    doc = _shape.mapping(value, "metric.filters[]")
    _shape.members(doc, "metric.filters[]", ("segment",), ("values",))
    return MetricFilter(
        _shape.text(doc["segment"], "filters[].segment"), dict(_shape.mapping(doc.get("values", {}), "v"))
    )


def _refs(doc: Any, key: str) -> tuple[str, ...]:
    return tuple(_shape.qualified(r, f"metric.{key}[]") for r in _shape.listed(doc.get(key, []), key, allow_empty=True))


_METRIC_OPTIONAL = (
    "label",
    "dataset",
    "description",
    "returnType",
    "unit",
    "defaultTimeGrain",
    "timeDimension",
    "allowedDimensions",
    "allowedFilters",
    "filters",
    "governance",
    "scale",
    "grain",
    "timezone",
    "timeSemantics",
    "aiContext",
    "ontologyConcepts",
    "effectiveFrom",
)
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_METRIC_STORE_NAME = re.compile(r'[^\x00-\x20<>"{}|\\^`]{1,128}')
"""Main's raw SQL metric name: 1-128 characters an IRI can hold, as CreateMetric and the OSI 1.0 import store it."""


def _name(doc: Any, measure: Measure) -> str:
    """A raw SQL metric keeps main's name rule; every other kind is a plain identifier."""
    if isinstance(measure, SqlStatementMeasure):
        return _shape.text(doc["name"], "metric.name", _METRIC_STORE_NAME)
    return _shape.ident(doc["name"], "metric.name")


def _optional_text(doc: Any, key: str) -> str | None:
    return None if key not in doc else _shape.text(doc[key], f"metric.{key}")


def _timezone(doc: Any) -> str | None:
    zone = _optional_text(doc, "timezone")
    if zone is not None and not is_iana_zone(zone):
        raise ModelError(SCHEMA_VALIDATION, f"metric.timezone {zone!r} is not an IANA zone")
    return zone


def _verbatim_texts(value: Any, where: str) -> tuple[str, ...]:
    """Texts kept as CreateMetric stored them: any string, the empty one included."""
    items = _shape.listed(value, where, allow_empty=True)
    if not all(isinstance(v, str) for v in items):
        raise ModelError(SCHEMA_VALIDATION, f"{where}[] must be text")
    return tuple(items)


def _ai_context(doc: Any) -> AiContext | None:
    """The metric store's aiContext, verbatim; every member optional."""
    if "aiContext" not in doc:
        return None
    ai = _shape.mapping(doc["aiContext"], "metric.aiContext")
    _shape.members(ai, "metric.aiContext", (), ("synonyms", "instructions", "examples"))
    instructions = ai.get("instructions", "")
    if not isinstance(instructions, str):
        raise ModelError(SCHEMA_VALIDATION, "metric.aiContext.instructions must be text")
    return AiContext(
        synonyms=_verbatim_texts(ai.get("synonyms", []), "metric.aiContext.synonyms"),
        instructions=instructions,
        examples=_verbatim_texts(ai.get("examples", []), "metric.aiContext.examples"),
    )


def _effective_from(doc: Any) -> str | None:
    if "effectiveFrom" not in doc:
        return None
    return _shape.text(doc["effectiveFrom"], "metric.effectiveFrom (YYYY-MM-DD)", _DATE)


def decode_metric(value: Any, metric_id: str, principals: tuple[str, str] = ("", ""), revision: int = 1) -> Metric:
    """Admit a metric document (lookup-free checks only), or raise ``ModelError``."""
    doc = _shape.mapping(value, "metric")
    _shape.members(doc, "metric", ("name", "measure"), _METRIC_OPTIONAL)
    measure = decode_measure(doc["measure"])
    if isinstance(measure, AggMeasure) and "dataset" not in doc:
        raise ModelError(SCHEMA_VALIDATION, "a target metric names its base dataset")
    grain = doc.get("defaultTimeGrain")
    return Metric(
        metric_id=metric_id,
        name=_name(doc, measure),
        measure=measure,
        label=_optional_text(doc, "label"),
        dataset=None if "dataset" not in doc else _shape.ident(doc["dataset"], "metric.dataset"),
        description=None if "description" not in doc else str(doc["description"]),
        return_type=_optional_text(doc, "returnType"),
        unit=_optional_text(doc, "unit"),
        default_time_grain=None if grain is None else _shape.choice(grain, TIME_GRAINS, "metric.defaultTimeGrain"),
        time_dimension=None if "timeDimension" not in doc else _shape.qualified(doc["timeDimension"], "timeDimension"),
        allowed_dimensions=_refs(doc, "allowedDimensions"),
        allowed_filters=_refs(doc, "allowedFilters"),
        filters=tuple(_filter(f) for f in _shape.listed(doc.get("filters", []), "metric.filters", allow_empty=True)),
        governance=decode_governance(doc.get("governance", {}), "metric.governance"),
        scale=None if "scale" not in doc else _shape.scale(doc["scale"], "metric.scale"),
        grain=_shape.choice(doc.get("grain", "FACT"), GRAINS, "metric.grain"),
        timezone=_timezone(doc),
        time_semantics=None
        if "timeSemantics" not in doc
        else _shape.choice(doc["timeSemantics"], TIME_SEMANTICS, "metric.timeSemantics"),
        ai_context=_ai_context(doc),
        ontology_concepts=_verbatim_texts(doc.get("ontologyConcepts", []), "metric.ontologyConcepts"),
        effective_from=_effective_from(doc),
        defined_by=principals[0],
        updated_by=principals[1],
        revision=revision,
    )


def _encode_measure(measure: Measure) -> dict[str, Any]:
    if isinstance(measure, AggMeasure):
        return {"agg": measure.agg, "field": measure.field}
    if isinstance(measure, FragmentMeasure):
        fragment = {"spec": copy.deepcopy(dict(measure.spec)), "sourceTable": measure.source_table}
        return {"fragment": {**fragment, "dataSourceId": measure.data_source_id}}
    if isinstance(measure, SparqlStatementMeasure):
        return {"sparqlStatement": {"query": measure.query, "dataSourceId": measure.data_source_id}}
    statement: dict[str, Any] = {"dialects": dict(measure.dialects), "sourceTable": measure.source_table}
    order = [d for d, _ in measure.dialects]
    if order != sorted(order):
        statement["dialectOrder"] = order  # stored only when it differs, so sorted documents are unchanged
    return {"sqlStatement": {**statement, "dataSourceId": measure.data_source_id}}


def encode_metric(metric: Metric) -> dict[str, Any]:
    """The canonical stored document (id, revision and principals live on the envelope)."""
    out: dict[str, Any] = {"name": metric.name, "measure": _encode_measure(metric.measure)}
    optional = {
        "label": metric.label,
        "dataset": metric.dataset,
        "description": metric.description,
        "returnType": metric.return_type,
        "unit": metric.unit,
        "defaultTimeGrain": metric.default_time_grain,
        "timeDimension": metric.time_dimension,
        "timezone": metric.timezone,
        "timeSemantics": metric.time_semantics,
    }
    out.update({k: v for k, v in optional.items() if v is not None})
    lists = {"allowedDimensions": list(metric.allowed_dimensions), "allowedFilters": list(metric.allowed_filters)}
    out.update({k: v for k, v in lists.items() if v})
    if metric.filters:
        out["filters"] = [
            {"segment": f.segment_id, "values": {n: str(v) for n, v in f.values.items()}} for f in metric.filters
        ]
    governance = encode_governance(metric.governance)
    if governance:
        out["governance"] = governance
    if metric.scale is not None:
        out["scale"] = metric.scale
    if metric.grain != "FACT":
        out["grain"] = metric.grain
    out.update(_metric_store_members(metric))
    return out


def _metric_store_members(metric: Metric) -> dict[str, Any]:
    """aiContext, ontologyConcepts and effectiveFrom, only when the metric has them."""
    out: dict[str, Any] = {}
    if metric.ai_context is not None:
        ai = metric.ai_context
        out["aiContext"] = {
            "synonyms": list(ai.synonyms),
            "instructions": ai.instructions,
            "examples": list(ai.examples),
        }
    if metric.ontology_concepts:
        out["ontologyConcepts"] = list(metric.ontology_concepts)
    if metric.effective_from is not None:
        out["effectiveFrom"] = metric.effective_from
    return out


# -- rendering ---------------------------------------------------------------------------

DIALECTS = frozenset({"POSTGRESQL", "TRINO", "REDSHIFT", "SQLITE"})
_SQL_AGG = {
    "COUNT": "COUNT({})",
    "COUNT_DISTINCT": "COUNT(DISTINCT {})",
    "SUM": "SUM({})",
    "AVG": "AVG({})",
    "MIN": "MIN({})",
    "MAX": "MAX({})",
}


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def render_measure_sql(metric: Metric, dataset: Dataset, dialect: str) -> str:
    """Render the ungrouped query for a target SQL metric from its one stored measure."""
    if dialect not in DIALECTS:
        raise ModelError(UNSUPPORTED_KIND, f"dialect {dialect!r} has no renderer")
    measure = metric.measure
    if not isinstance(measure, AggMeasure) or dataset.source.table is None:
        raise ModelError(SCHEMA_VALIDATION, "only a target metric on a table dataset renders SQL")
    column = dataset.field(measure.field.partition(".")[2])
    if column is None or column.column is None:
        raise ModelError(SCHEMA_VALIDATION, f"{measure.field} has no column")
    table = ".".join(_quote(part) for part in dataset.source.table.split("."))
    aggregate = _SQL_AGG[measure.agg].format(f"t.{_quote(column.column)}")
    return f"SELECT {aggregate} AS {_quote(metric.name)} FROM {table} AS t"


_FLAT_LEGACY = ("dataSourceId", "sourceTable", "expression")


def _flat_dialects(expression: Any) -> dict[str, Any]:
    """Main's ordered dialect list as the canonical map plus its order; a repeated dialect is refused."""
    doc = _shape.mapping(expression, "expression")
    _shape.members(doc, "expression", ("dialects",))
    pairs: dict[str, str] = {}
    for item in _shape.listed(doc["dialects"], "expression.dialects"):
        entry = _shape.mapping(item, "expression.dialects[]")
        _shape.members(entry, "expression.dialects[]", ("dialect", "expression"))
        dialect = _shape.text(entry["dialect"], "dialect")
        if dialect in pairs:
            raise ModelError(SCHEMA_VALIDATION, f"dialect {dialect} is listed twice; one entry would be dropped")
        pairs[dialect] = _shape.text(entry["expression"], "expression")
    order = list(pairs)
    return {"dialects": pairs} | ({"dialectOrder": order} if order != sorted(order) else {})


def canonical_metric_request(request: Any) -> dict[str, Any]:
    """Convert main's flat legacy shape to the canonical document.

    ``dataSourceId`` + ``sourceTable`` + ``expression`` become ``measure.sqlStatement``. A request
    that also carries a canonical ``measure`` must agree with it, or it is ``alias_conflict``.
    """
    doc = dict(_shape.mapping(request, "metric request"))
    flat = {k: doc.pop(k) for k in _FLAT_LEGACY if k in doc}
    if not flat:
        return doc
    if len(flat) != len(_FLAT_LEGACY):
        raise ModelError(SCHEMA_VALIDATION, f"the legacy shape needs all of {list(_FLAT_LEGACY)}")
    statement = {
        **_flat_dialects(flat["expression"]),
        "sourceTable": flat["sourceTable"],
        "dataSourceId": flat["dataSourceId"],
    }
    converted = {"sqlStatement": statement}
    if "measure" in doc and doc["measure"] != converted:
        raise ModelError(ALIAS_CONFLICT, "the legacy fields and measure disagree")
    return {**doc, "measure": converted}
