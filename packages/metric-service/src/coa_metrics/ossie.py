# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Ossie 0.2 interchange over the governed catalog.

Export writes what Ossie expresses natively; every other relational item goes into ``COA`` custom extensions (one
JSON object as a string) and is named in the loss report. A SQL body uses an Ossie dialect only when it is the same
dialect. Graph objects never enter an Ossie document: each is a ``graph_source`` loss.

Import loads strictly, checks the version and the pinned schema, and builds the governed objects atomically. A file
with no COA extension gets fail-closed defaults; other vendors' extensions are re-emitted byte-for-byte.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Protocol

import jsonschema  # type: ignore[import-untyped, unused-ignore]  # stubs: only with metric-graph's dev extra
import structlog
import yaml
from coa_common.governed_model import _shape
from coa_common.governed_model.bodies import SqlBody, encode_body, parse_sql_predicate, render_sql
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset, Field, encode_dataset
from coa_common.governed_model.entities import Entity, encode_entity
from coa_common.governed_model.metrics import (
    AggMeasure,
    FragmentMeasure,
    Metric,
    SqlStatementMeasure,
    encode_metric,
)
from coa_common.governed_model.refusals import (
    CORRUPT_RECORD,
    DUPLICATE_NAME,
    INVALID_DATASET,
    SCHEMA_VALIDATION,
    UNDECLARED_FIELD,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.relationships import Relationship
from coa_common.governed_model.segments import Segment, encode_segment
from sqlglot.dialects.dialect import Dialect

from coa_metrics import interchange_sources, ossie_foreign, sql_contract
from coa_metrics.governed_sides import (
    SIDES,
    GraphObjects,
    anchored,
    classify_unreadable,
    classifying_objects,
    document_source_id,
    field_segment,
    graph_objects,
)
from coa_metrics.osi_parser import yaml_error_message

logger = structlog.get_logger(__name__)

SCHEMA_PATH = Path(__file__).parent / "schemas/ossie-0.2.pinned.json"
SCHEMA_SHA256 = "3524706a740ee3f030eea27803ba7cbcd971d1b12c538fd66b55da0040e1f542"
VERSION = "0.2.0"
"""The version the export writes and the pinned schema names."""
IMPORTED_VERSIONS = "0.2.x"
_IMPORTED_VERSION = re.compile(r"0\.2\.(?:0|[1-9][0-9]*)(?:-[0-9A-Za-z][0-9A-Za-z.-]*|\.?[A-Za-z][0-9A-Za-z.]*)?")
"""``0.2.<n>`` with an optional pre-release, dev or post suffix, PEP 440 (``0.2.0.dev0``, ``0.2.3rc1``) or semver
(``0.2.0-rc.1``)."""
VENDOR = "COA"
INVALID_SHAPE = "invalid_shape"
INVALID_TYPE = "invalid_type"
UNSUPPORTED_VERSION = "unsupported_version"
GRAPH_ONLY_NAMESPACE = "graph_only_namespace"
"""A namespace with nothing relational: its definitions export in the COA-native format only."""
EXACT_DIALECTS = frozenset({"SNOWFLAKE", "DATABRICKS"})
_TO_OSSIE = {
    "string": "String",
    "integer": "Integer",
    "decimal": "Decimal",
    "double": "Float",
    "boolean": "Boolean",
    "date": "Date",
    "dateTime": "DateTime",
    "dateTimeStamp": "DateTimeTz",
    "iri": "String",
}
_FROM_OSSIE = {
    "String": "string",
    "Integer": "integer",
    "Decimal": "decimal",
    "Float": "double",
    "Boolean": "boolean",
    "Date": "date",
    "DateTime": "dateTime",
    "DateTimeTz": "dateTimeStamp",
}
_TIME_TYPES = frozenset({"date", "dateTime", "dateTimeStamp"})
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SHOWN = 60
_MESSAGE = 200
"""The longest path and reason a schema refusal shows (characters)."""
_PAYLOAD_KEYS = {
    "model": frozenset({"formatVersion", "segments", "metrics", "relationships", "sources"}),
    "dataset": frozenset({"dataSourceId", "sourceKind", "entity"}),
    "field": frozenset(
        {"dimension", "filterable", "scale", "datatype", "predicate", "segment", "entityClass", "fragmentMemberOnly"}
    ),
    "relationship": frozenset({"cardinality"}),
    "metric": frozenset({"metric", "fragmentMetric"}),
}


@dataclass(frozen=True)
class FragmentMetric:
    """A fragment metric as the Ossie export writes it: its member count, and its record."""

    name: str
    description: str
    source_table: str
    data_source_id: str
    member_key: str
    record: str
    """The metric's record, as one JSON text in the metric-record file's record form (numbers exact)."""


class FragmentWriter(Protocol):
    """Writes the fragment metrics an Ossie file carries, within the import's one write."""

    def write(self, records: list[tuple[str, str]], accept_losses: bool = False) -> list[tuple[str, ModelError]]:
        """Admit and write each ``(name, record JSON)``; a refusal raises, or is returned with ``accept_losses``."""

    def undo(self) -> None:
        """The import's write was undone, and what ``write`` wrote with it: announce none of it."""

    def finish(self) -> None:
        """The import is written: announce the metrics written, as CreateMetric does."""


class FragmentsNotWritten(Exception):
    """The fragment metrics could not be written or checked now (a 503); the message names any metric left."""


class SchemaPinError(ModelError):
    """The packaged Ossie schema does not match its pin."""

    def __init__(self, message: str) -> None:
        """A typed pin refusal."""
        super().__init__("schema_pin", message)


def _local_refs(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("$ref", "$dynamicRef") and not (isinstance(item, str) and item.startswith("#")):
                raise SchemaPinError("the pinned schema holds a nonlocal reference")
            _local_refs(item)
    elif isinstance(value, list):
        for item in value:
            _local_refs(item)


def _pinned_schema(schema_path: Path | None = None) -> Any:
    data = (schema_path or SCHEMA_PATH).read_bytes()
    if hashlib.sha256(data).hexdigest() != SCHEMA_SHA256:
        raise SchemaPinError(f"the packaged Ossie schema does not match its pin {SCHEMA_SHA256}")
    return json.loads(data)


def validate(doc: Any, schema_path: Path | None = None) -> None:
    """Check the pin first, then validate ``doc``; a failure is ``schema_validation`` naming the path."""
    schema = _pinned_schema(schema_path)
    _local_refs(schema)
    error = next(iter(jsonschema.Draft202012Validator(schema).iter_errors(doc)), None)
    if error is not None:
        path = "/".join(str(p) for p in error.absolute_path)[:_SHOWN] or "<root>"
        raise ModelError(SCHEMA_VALIDATION, f"Ossie schema: {path}: {_schema_reason(error)}")


def _schema_reason(error: Any) -> str:
    """The validator's reason with each value it quotes cut to a preview: a value may be most of the file."""
    if error.validator == "additionalProperties" and isinstance(error.instance, dict):
        declared = error.schema.get("properties", {})
        unexpected = sorted((k for k in error.instance if k not in declared), key=str)
        return f"Additional properties are not allowed ({_shape.listing(unexpected)} unexpected)"
    return error.message.replace(repr(error.instance), _shape.preview(error.instance))[:_MESSAGE]


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ModelError(INVALID_SHAPE, f"duplicate key {_shape.preview(key)}")
        out[key] = value
    return out


def _json(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates, parse_float=Decimal)
    except ModelError:
        raise
    except json.JSONDecodeError as exc:
        raise ModelError(INVALID_SHAPE, f"not JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}") from exc
    except RecursionError as exc:
        raise ModelError(INVALID_SHAPE, "not JSON this service reads: it nests too deeply") from exc
    except ValueError as exc:  # an integer of more digits than Python reads
        raise ModelError(INVALID_SHAPE, "not JSON this service reads: a number has too many digits") from exc


def _decoded(text: Any) -> Any:
    """``text`` as JSON, or None when it is not readable JSON: the import refuses that entry itself."""
    try:
        return json.loads(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        return None


class _StrictLoader(yaml.SafeLoader):
    """Refuse anchors, aliases, explicit tags and duplicate keys."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        event = self.peek_event()  # type: ignore[no-untyped-call]
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
            raise ModelError(INVALID_SHAPE, "YAML anchors and aliases are refused")
        implicit = getattr(event, "implicit", True)
        explicit = not any(implicit) if isinstance(implicit, tuple) else not implicit
        if getattr(event, "tag", None) not in (None, "!") and explicit:
            raise ModelError(INVALID_SHAPE, "YAML tags are refused")
        return super().compose_node(parent, index)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(k, deep=deep) for k, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ModelError(INVALID_SHAPE, "duplicate YAML key")
        return dict(super().construct_mapping(node, deep=deep))


def load(text: str) -> Any:
    """Load a JSON or YAML document strictly."""
    if text.lstrip().startswith("{"):
        return _json(text)
    try:
        return yaml.load(text, Loader=_StrictLoader)  # nosec B506  # SafeLoader subclass
    except ModelError:
        raise
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as exc:  # TypeError: a list as a mapping key
        raise ModelError(INVALID_SHAPE, yaml_error_message(exc)) from exc


def dump(doc: dict[str, Any]) -> str:
    """Deterministic serialization (JSON, which is also YAML)."""
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


class _Report:
    def __init__(self) -> None:
        self.conversions: list[dict[str, str]] = []
        self.losses: list[dict[str, str]] = []

    def loss(self, obj: str, path: str, reason: str, message: str) -> None:
        self.losses.append({"object": obj, "path": path, "reason": reason, "message": message})

    def as_dict(self) -> dict[str, list[dict[str, str]]]:
        """Sorted, so the report never depends on the order ids were minted in."""
        order = ("object", "path", "reason", "message")
        return {
            "conversions": sorted(self.conversions, key=lambda conversion: sorted(conversion.items())),
            "losses": sorted(self.losses, key=lambda loss: [loss[k] for k in order]),
        }


def _ext(payload: dict[str, Any]) -> dict[str, str]:
    return {"vendor_name": VENDOR, "data": json.dumps(payload, sort_keys=True, ensure_ascii=False)}


def _items(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _coa_payloads(obj: dict[str, Any]) -> list[dict[str, Any]]:
    """The COA extension payloads of one Ossie object."""
    return [
        payload
        for ext in _items(obj.get("custom_extensions"))
        if ext.get("vendor_name") == VENDOR and isinstance(payload := _decoded(ext.get("data")), dict)
    ]


def require_readable_extensions(doc: dict[str, Any]) -> None:
    """Refuse (``invalid_shape``) a COA extension whose data is not readable JSON, before any source is looked up."""
    datasets = _items(doc.get("datasets"))
    owners = [doc, *datasets, *_items(doc.get("metrics")), *(f for d in datasets for f in _items(d.get("fields")))]
    for owner in owners:
        for ext in _items(owner.get("custom_extensions")):
            if ext.get("vendor_name") == VENDOR and isinstance(ext.get("data"), str):
                _json(ext["data"])


def _held_source_id(value: Any) -> str | None:
    """The ``dataSourceId`` of a dataset's payload or a metric's ``sqlStatement``."""
    source_id = value.get("dataSourceId") if isinstance(value, dict) else None
    return source_id if isinstance(source_id, str) else None


def referenced_source_ids(doc: dict[str, Any]) -> set[str]:
    """The sources an Ossie document names: its datasets' and its SQL-statement metrics', in their COA extensions."""
    named = [_held_source_id(p) for d in _items(doc.get("datasets")) for p in _coa_payloads(d)]
    named += [
        _held_source_id(_mapping(p.get("metric")).get("sqlStatement"))
        for m in _items(doc.get("metrics"))
        for p in _coa_payloads(m)
    ]
    named += [document_source_id("metric", m) for p in _coa_payloads(doc) for m in _items(p.get("metrics"))]
    named += [_record_source_id(p.get("fragmentMetric")) for m in _items(doc.get("metrics")) for p in _coa_payloads(m)]
    return {source_id for source_id in named if source_id}


def _record_source_id(text: Any) -> str | None:
    """The ``dataSourceId`` of a fragmentMetric record, when the text is one readable record that names one."""
    record = _decoded(text)
    source_id = record.get("dataSourceId") if isinstance(record, dict) else None
    return source_id if isinstance(source_id, str) else None


def model_sources(doc: dict[str, Any]) -> list[Any]:
    """The ``sources`` the document's COA model extension lists; empty when it lists none."""
    return [entry for p in _coa_payloads(doc) for entry in _items(p.get("sources"))]


def rewrite_source_ids(doc: dict[str, Any], mapping: Mapping[str, str]) -> dict[str, Any]:
    """``doc`` with every COA payload's ``dataSourceId`` mapped to the importing namespace's source."""

    def extensions(obj: dict[str, Any]) -> dict[str, Any]:
        if "custom_extensions" not in obj:
            return obj
        return {**obj, "custom_extensions": [_remapped(ext, mapping) for ext in _items(obj["custom_extensions"])]}

    out = extensions(doc)
    for key in ("datasets", "metrics"):
        if key in out:
            out = {**out, key: [extensions(item) for item in _items(out[key])]}
    return out


def _remapped(ext: dict[str, Any], mapping: Mapping[str, str]) -> dict[str, Any]:
    """One extension entry with its COA payload's ids mapped; another vendor's, or one the import refuses, as is."""
    payload = _decoded(ext.get("data")) if ext.get("vendor_name") == VENDOR else None
    if payload is None:
        return ext
    try:
        data = json.dumps(_mapped_payload(payload, mapping), sort_keys=True, ensure_ascii=False)
    except RecursionError:  # nested too deep to rewrite: the import refuses it
        return ext
    return {**ext, "data": data}


def _mapped_payload(payload: Any, mapping: Mapping[str, str]) -> Any:
    """A COA payload with its ``dataSourceId`` values mapped, the fragmentMetric record's text included."""
    out = interchange_sources.rewritten(payload, mapping)
    if isinstance(out, dict) and isinstance(out.get("fragmentMetric"), str):
        out = {**out, "fragmentMetric": _mapped_record(out["fragmentMetric"], mapping)}
    return out


def _mapped_record(text: str, mapping: Mapping[str, str]) -> str:
    """The record text with its ``dataSourceId`` mapped, every other byte kept (its numbers are exact as written).

    Only the record's own top-level member is rewritten, however it is spelled. A record the edit can't map exactly
    keeps its id, and the route's source check then refuses it.
    """
    try:
        record = json.loads(text, parse_float=Decimal)
    except (ValueError, RecursionError):
        return text
    old = record.get("dataSourceId") if isinstance(record, dict) else None
    new = mapping.get(old) if isinstance(old, str) else None
    if new is None or new == old:
        return text
    span = _member_span(text, "dataSourceId")
    if span is None:
        return text
    mapped = text[: span[0]] + json.dumps(new, ensure_ascii=False) + text[span[1] :]
    try:
        exact = json.loads(mapped, parse_float=Decimal) == {**record, "dataSourceId": new}
    except ValueError:
        exact = False
    return mapped if exact else text


_WHITESPACE = re.compile(r"[ \t\n\r]*")


def _skip(text: str, at: int) -> int:
    """The first position at or after ``at`` that is not JSON whitespace."""
    match = _WHITESPACE.match(text, at)
    return match.end() if match else at


def _member_span(text: str, name: str) -> tuple[int, int] | None:
    """Where the value of the JSON object ``text``'s own member ``name`` is written (the last, as json reads it).

    Its keys are read as JSON reads them (escapes included) and nested values are skipped whole; None when ``text``
    is not one object or holds no such member.
    """
    decoder = json.JSONDecoder()
    at = _skip(text, 0)
    if not text.startswith("{", at):
        return None
    at, span = _skip(text, at + 1), None
    while text.startswith('"', at):
        key, at = decoder.raw_decode(text, at)
        at = _skip(text, at)
        if not text.startswith(":", at):
            return None
        start = _skip(text, at + 1)
        _, at = decoder.raw_decode(text, start)
        span = (start, at) if key == name else span
        at = _skip(text, at)
        if not text.startswith(",", at):
            break
        at = _skip(text, at + 1)
    return span


def _extensions(catalog: Catalog, namespace: str, path: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [_ext(payload)] if payload else []
    return items + catalog.carried(namespace, path)


def _expression(text: str, dialect: str = "ANSI_SQL") -> dict[str, Any]:
    return {"dialects": [{"dialect": dialect, "expression": text}]}


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _without_native_repeats(stored: dict[str, Any], f: Field) -> dict[str, Any]:
    """Drop what the native ``dimension`` already says: ``isTime``, and ``true`` on a non-temporal field."""
    out = dict(stored)
    dimension = out.pop("dimension", None)
    if isinstance(dimension, dict):
        dimension = {k: v for k, v in dimension.items() if k != "isTime"} or None
    elif dimension is True and f.datatype not in _TIME_TYPES:
        dimension = None
    return {**out, "dimension": dimension} if dimension is not None else out


def _native_dimension(f: dict[str, Any], carried: Any, datatype: str) -> Any:
    """The stored dimension from the native ``dimension`` plus what the extension adds (the inverse of the above)."""
    native = f.get("dimension")
    if native is None:
        return carried
    if native.get("is_time"):
        return {**(carried if isinstance(carried, dict) else {}), "isTime": True}
    if carried is not None:
        return carried
    return None if datatype in _TIME_TYPES else True


def _export_field(catalog: Catalog, namespace: str, dataset: Dataset, f: Field) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": f.name,
        "expression": _expression(_sql_identifier(f.column or f.name)),
        "datatype": _TO_OSSIE[f.datatype],
    }
    if f.datatype in _TIME_TYPES or f.dimension is not None:
        out["dimension"] = {"is_time": bool(f.dimension is not None and f.dimension.is_time)}
    stored = {
        k: v
        for k, v in encode_dataset(Dataset(dataset.name, dataset.source, dataset.primary_key, (f,)))["fields"][
            0
        ].items()
        if k in ("dimension", "filterable", "scale", "entityClass")
    }
    payload = {
        **_without_native_repeats(stored, f),
        **({"datatype": f.datatype} if f.datatype in ("iri", "double") else {}),
    }
    if f.predicate is not None:
        payload["predicate"] = f.predicate
    exts = _extensions(catalog, namespace, f"field:{dataset.name}.{f.name}", payload)
    return {**out, "custom_extensions": exts} if exts else out


# Engines COA writes SQL for; it quotes a name reserved by any of them.
_SQL_WRITE_DIALECTS = ("trino", "athena", "redshift", "snowflake", "spark", "duckdb")


@cache
def _sql_reserved() -> frozenset[str]:
    """Upper-cased words COA double-quotes in exported SQL.

    The union of each target engine's reserved keywords (from sqlglot's per-dialect generators), plus the residual
    ANSI words read from the ``sql_reserved_extra.txt`` data file. sqlglot's per-dialect lists are incomplete, so the
    data file fills the gaps; it should shrink as sqlglot marks more of these words reserved.
    """
    words = {
        keyword.strip().upper()
        for dialect in _SQL_WRITE_DIALECTS
        for keyword in (Dialect.get_or_raise(dialect).generator().RESERVED_KEYWORDS or ())
    }
    extra = files("coa_metrics").joinpath("sql_reserved_extra.txt").read_text(encoding="utf-8")
    words.update(word.upper() for line in extra.splitlines() if not line.startswith("#") for word in line.split())
    return frozenset(words)


def _sql_identifier(name: str) -> str:
    if _IDENT.fullmatch(name) and name.upper() not in _sql_reserved():
        return name
    return '"' + name.replace('"', '""') + '"'


def _export_segment_field(catalog: Catalog, namespace: str, dataset: Dataset, segment: Segment) -> dict[str, Any]:
    assert isinstance(segment.body, SqlBody)
    extra = {
        k: v for k, v in encode_segment(segment).items() if k not in ("name", "scope", "body") and v not in ([], {})
    }
    payload = {"segment": {"segmentId": segment.segment_id, **extra}}
    columns = {f.name: f.column or f.name for f in dataset.fields}
    conditions = segment.body.conditions
    physical = tuple(replace(c, field=_sql_identifier(columns[c.field])) for c in conditions)
    if physical != conditions:
        payload["segment"]["predicateFields"] = [c.field for c in conditions]
    field: dict[str, Any] = {
        "name": segment.name,
        "expression": _expression(render_sql(SqlBody(physical))),
        "datatype": "Boolean",
    }
    if segment.description is not None:
        field["description"] = segment.description  # Ossie's own Field.description, for a reader without COA's
    return {
        **field,
        "custom_extensions": _extensions(catalog, namespace, f"field:{dataset.name}.{segment.name}", payload),
    }


def _entity_payload(entity: Entity) -> dict[str, Any]:
    return {"entityId": entity.entity_id, **encode_entity(entity)}


def _export_dataset(
    catalog: Catalog, namespace: str, dataset: Dataset, field_segments: list[Segment]
) -> dict[str, Any]:
    source = dataset.source
    payload: dict[str, Any] = {
        "dataSourceId": source.data_source_id,
        "sourceKind": "table",  # graph datasets never reach the Ossie document
    }
    for entity in catalog.entities(namespace):
        if anchored(entity, dataset):
            payload["entity"] = _entity_payload(entity)
    fields = [_export_field(catalog, namespace, dataset, f) for f in dataset.fields]
    fields += [_export_segment_field(catalog, namespace, dataset, s) for s in field_segments]
    key = {"primary_key": list(dataset.primary_key)} if dataset.primary_key else {}  # Ossie: one or more, or none
    return {
        "name": dataset.name,
        "source": source.table or source.graph_class,
        **key,
        "fields": fields,
        "custom_extensions": _extensions(catalog, namespace, f"dataset:{dataset.name}", payload),
    }


def _export_relationship(catalog: Catalog, namespace: str, rel: Relationship) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": rel.name,
        "from": rel.from_dataset,
        "to": rel.to_dataset,
        "from_columns": list(rel.from_columns),
        "to_columns": list(rel.to_columns),
    }
    payload = {"cardinality": rel.cardinality} if rel.cardinality != "MANY_TO_ONE" else {}
    exts = _extensions(catalog, namespace, f"relationship:{rel.name}", payload)
    return {**out, "custom_extensions": exts} if exts else out


def _metric_rest(metric: Metric) -> dict[str, Any]:
    doc = encode_metric(metric)
    return {
        "metricId": metric.metric_id,
        **{k: v for k, v in doc.items() if k not in ("name", "measure", "description")},
    }


def _export_sql_statement(
    metric: Metric, measure: SqlStatementMeasure, report: _Report
) -> tuple[list[Any], dict[str, Any]]:
    exact = [{"dialect": d, "expression": e} for d, e in measure.dialects if d in EXACT_DIALECTS]
    kept = {d: e for d, e in measure.dialects if d not in EXACT_DIALECTS}
    for dialect in kept:
        report.loss(
            f"metric:{metric.name}",
            f"measure.sqlStatement.dialects.{dialect}",
            "dialect_not_exact",
            f"{dialect} has no exact Ossie dialect; kept in the COA extension",
        )
    statement: dict[str, Any] = {
        "dialects": kept,
        "sourceTable": measure.source_table,
        "dataSourceId": measure.data_source_id,
    }
    order = [d for d, _ in measure.dialects]
    if order != sorted(order):
        statement["dialectOrder"] = order  # the native list cannot say which variant Tier 1 serves first
    return exact, {**_metric_rest(metric), "sqlStatement": statement}


def _render_measure(measure: AggMeasure) -> str:
    """ANSI text for one measure: COUNT_DISTINCT is COUNT(DISTINCT x), never a non-SQL function name."""
    dataset, field = measure.field.split(".", 1)
    reference = f"{_sql_identifier(dataset)}.{_sql_identifier(field)}"
    if measure.agg == "COUNT_DISTINCT":
        return f"COUNT(DISTINCT {reference})"
    return f"{measure.agg}({reference})"


def _table_dataset(catalog: Catalog, namespace: str, metric: Metric) -> bool:
    return catalog.get_dataset(namespace, metric.dataset or "").source.table is not None


def _export_metric(catalog: Catalog, namespace: str, metric: Metric, report: _Report) -> dict[str, Any] | None:
    measure = metric.measure
    if isinstance(measure, SqlStatementMeasure):
        dialects, payload = _export_sql_statement(metric, measure, report)
    elif isinstance(measure, AggMeasure) and _table_dataset(catalog, namespace, metric):
        dialects = _expression(_render_measure(measure))["dialects"]
        payload = _metric_rest(metric)
    else:
        dialects, payload = [], {}
    if not dialects:
        return None
    out: dict[str, Any] = {"name": metric.name, "expression": {"dialects": dialects}}
    if metric.description:
        out["description"] = metric.description
    out["custom_extensions"] = _extensions(catalog, namespace, f"metric:{metric.name}", {"metric": payload})
    return out


def _export_metrics(
    catalog: Catalog, namespace: str, model: dict[str, Any], report: _Report, graph: GraphObjects
) -> list[Any]:
    metrics = []
    for metric in catalog.metrics(namespace):
        if metric.metric_id in graph.metrics or isinstance(metric.measure, FragmentMeasure):
            continue  # a fragment metric is written from its record (fragment_metrics), or is a loss
        native = _export_metric(catalog, namespace, metric, report)
        if native is not None:
            metrics.append(native)
            continue
        model["metrics"].append({"name": metric.name, **_metric_body(metric)})
        if metric.filters:
            report.loss(
                f"metric:{metric.name}",
                "filters",
                "filtered_metric",
                "a segment-filtered metric has no exact native expression; carried in the COA extension",
            )
        elif not isinstance(metric.measure, SqlStatementMeasure):
            report.loss(f"metric:{metric.name}", "metric", "extension_only", "metric carried only in the COA extension")
    return metrics


def _export_relationships(catalog: Catalog, namespace: str, graph: GraphObjects) -> list[Any]:
    return [
        _export_relationship(catalog, namespace, rel)
        for rel in catalog.relationships(namespace)
        if rel.name not in graph.relationships
    ]


def _model_segments(segments: list[Segment], field_ids: set[str], model: dict[str, Any], report: _Report) -> None:
    for s in segments:
        if s.segment_id not in field_ids:
            model["segments"].append({"segmentId": s.segment_id, **encode_segment(s)})
            report.loss(f"segment:{s.name}", "segment", "extension_only", "segment carried only in the COA extension")


_UNREADABLE_GRAPH = "an unreadable graph record; the COA-native export (coa-native-governed-model) reports it"


def _unreadable_losses(catalog: Catalog, namespace: str, graph: GraphObjects, report: _Report) -> None:
    classifying = classifying_objects(catalog, namespace, graph)
    for row in catalog.listing(namespace):
        if row.status == "ok" or row.kind not in SIDES:
            continue
        side = classify_unreadable(catalog, namespace, {"kind": row.kind, "key": row.key}, classifying)
        message = _UNREADABLE_GRAPH if side == "graph" else f"an unreadable {side} record is not exported"
        report.loss(f"{row.kind}:{row.key}", "record", "corrupt_record", message)


_CHECKED_READS: dict[str, Callable[[Catalog, str, str], Any]] = {
    "dataset": Catalog.get_dataset,
    "entity": Catalog.get_entity,
    "relationship": Catalog.get_relationship,
    "segment": Catalog.get_segment,
    "metric": Catalog.get_metric,
}


def _unchecked_losses(catalog: Catalog, namespace: str, unregistered: frozenset[str], report: _Report) -> None:
    """Records stored well-formed that still do not read, such as a metric whose source is not registered."""
    for row in catalog.listing(namespace):
        if row.status != "ok" or row.kind not in _CHECKED_READS:
            continue
        try:
            _CHECKED_READS[row.kind](catalog, namespace, row.key)
        except ModelError as err:
            document = catalog.stored_document(namespace, row)
            label = document.get("name") if isinstance(document.get("name"), str) else row.key
            source_id = document_source_id(row.kind, document)
            if source_id in unregistered:
                message = (
                    f"source {source_id!r} is not registered in namespace {namespace!r}, or the sources registry"
                    " did not answer; the record is not exported"
                )
                report.loss(f"{row.kind}:{label}", "record", "unregistered_source", message)
            else:
                detail = (
                    "the stored record is unreadable" if err.code == CORRUPT_RECORD else err.message
                )  # no decoder text
                message = f"{err.code}: {detail}; the record is not exported"
                report.loss(f"{row.kind}:{label}", "record", "unreadable_record", message)


_EXPORT_OSI = "export them with Export OSI (OSI 1.0), which reads the legacy metric store"


def _legacy_store_losses(legacy_store: dict[str, str], report: _Report) -> None:
    """Metrics only the legacy metric store holds (Create metric, Import OSI, fragment metrics)."""
    for name, reason in sorted(legacy_store.items()):
        message = f"a metric of the legacy metric store, not of the governed model; {_EXPORT_OSI}"
        report.loss(f"metric:{name}", "record", reason, message)


_GRAPH_LOSS = "a graph object; it is exported in the COA-native format (coa-native-governed-model), never in Ossie"


def _graph_member_losses(catalog: Catalog, namespace: str, graph: GraphObjects, report: _Report) -> None:
    """Graph datasets, their fields, and the entities on them."""
    for d in catalog.datasets(namespace):
        if d.name in graph.datasets:
            report.loss(f"dataset:{d.name}", "dataset", "graph_source", _GRAPH_LOSS)
            for f in d.fields:
                report.loss(f"field:{d.name}.{f.name}", "field", "graph_source", _GRAPH_LOSS)
    for e in catalog.entities(namespace):
        if e.entity_id in graph.entities:
            report.loss(f"entity:{e.name}", "entity", "graph_source", _GRAPH_LOSS)


def _graph_losses(catalog: Catalog, namespace: str, graph: GraphObjects, report: _Report) -> None:
    """Every graph object is a loss: it is in the COA-native document, never in Ossie."""
    _graph_member_losses(catalog, namespace, graph, report)
    reaching = [
        (f"relationship:{r.name}", "relationship")
        for r in catalog.relationships(namespace)
        if r.name in graph.relationships
    ]
    reaching += [
        (f"segment:{s.name}", "segment") for s in catalog.segments(namespace) if s.segment_id in graph.segments
    ]
    reaching += [(f"metric:{m.name}", "metric") for m in catalog.metrics(namespace) if m.metric_id in graph.metrics]
    for obj, path in reaching:
        report.loss(obj, path, "graph_source", _GRAPH_LOSS)


def _lose(report: _Report, obj: str, attributes: dict[str, bool]) -> None:
    for path, present in attributes.items():
        if present:
            report.loss(obj, path, "extension_only", f"{path} has no native Ossie form; carried in the COA extension")


def _attribute_losses(catalog: Catalog, namespace: str, native_metrics: set[str], report: _Report) -> None:
    """Each attribute of a native object that only the COA extension carries is a loss."""
    for d in catalog.datasets(namespace):
        if d.source.graph_class is not None:
            continue  # a graph dataset: _graph_losses reports it
        _lose(report, f"dataset:{d.name}", {"entity": any(anchored(e, d) for e in catalog.entities(namespace))})
        for f in d.fields:
            dim = f.dimension
            _lose(
                report,
                f"field:{d.name}.{f.name}",
                {
                    "dimension.grains": bool(dim and dim.grains),
                    "dimension.defaultGrain": bool(dim and dim.default_grain),
                    "filterable": bool(f.filterable),
                    "scale": f.scale is not None,
                    "entityClass": f.entity_class is not None,
                },
            )
    for m in catalog.metrics(namespace):
        if m.name in native_metrics:
            attributes = {
                "allowedDimensions": bool(m.allowed_dimensions),
                "defaultTimeGrain": bool(m.default_time_grain),
                "governance": bool(encode_metric(m).get("governance")),
                "scale": m.scale is not None,
            }
            _lose(report, f"metric:{m.name}", attributes)
            if m.filters:
                report.loss(f"metric:{m.name}", "filters", "filtered_metric", "segment filters have no native form")


def _relationship_losses(catalog: Catalog, namespace: str, graph: GraphObjects, report: _Report) -> None:
    for rel in catalog.relationships(namespace):
        if rel.from_columns and rel.name not in graph.relationships:
            _lose(report, f"relationship:{rel.name}", {"cardinality": rel.cardinality != "MANY_TO_ONE"})


def _legacy_tables(catalog: Catalog, namespace: str) -> list[tuple[str, str]]:
    return sorted(
        {
            (m.measure.source_table, m.measure.data_source_id)
            for m in catalog.metrics(namespace)
            if isinstance(m.measure, SqlStatementMeasure)
        }
    )


def _available_name(name: str, taken: set[str]) -> str:
    candidate = name
    suffix = 2
    while candidate.casefold() in taken:
        candidate = f"{name}_{suffix}"
        suffix += 1
    taken.add(candidate.casefold())
    return candidate


def _synthesized_datasets(
    catalog: Catalog,
    namespace: str,
    report: _Report,
    extra: Sequence[tuple[str, str]] = (),
    taken: Collection[str] | None = None,
) -> list[dict[str, Any]]:
    """Ossie needs a dataset; a namespace of legacy metrics gets one per source table.

    The datasets have no keys, so a re-import stores none of them (``no_primary_key``); each is reported as a loss.
    """
    tables = sorted({*(_legacy_tables(catalog, namespace) if taken is None else []), *extra})
    if not tables:
        raise ModelError(INVALID_DATASET, "the namespace has nothing Ossie can hold: no datasets and no legacy metrics")
    short = [table.rsplit(".", 1)[-1] for table, _ in tables]
    taken_names = {name.casefold() for name in taken or ()}
    names = [
        name if short.count(name) == 1 and name.casefold() not in taken_names else table
        for (table, _), name in zip(tables, short, strict=True)
    ]
    fragment_tables = set(extra)
    used = {name.casefold() for pair, name in zip(tables, names, strict=True) if pair not in fragment_tables}
    used.update(taken_names)
    out = []
    for (table, source_id), name in zip(tables, names, strict=True):
        if (table, source_id) in fragment_tables:
            name = _available_name(name, used)
        payload = {"dataSourceId": source_id, "sourceKind": "table"}
        out.append({"name": name, "source": table, "custom_extensions": [_ext(payload)]})
        report.loss(
            f"dataset:{name}",
            "dataset",
            "synthesized_dataset",
            "no governed dataset exists; written from the legacy metrics' sourceTable so the document is valid",
        )
    return sorted(out, key=lambda d: d["name"])


def export_ossie(
    catalog: Catalog,
    namespace: str,
    name: str,
    *,
    unregistered: frozenset[str] = frozenset(),
    legacy_store: dict[str, str] | None = None,
    source_rows: Mapping[str, Mapping[str, Any]] | None = None,
    fragment_metrics: Sequence[FragmentMetric] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Export ``namespace``'s relational objects as an Ossie 0.2 document and its loss report (validated first).

    Fragment metrics are native metrics (their member count) carrying their record, so a re-import rebuilds them.
    Graph objects go to COA-native; every record is in the document or a reported loss.
    """
    report = _Report()
    graph = graph_objects(catalog, namespace)
    datasets = [d for d in catalog.datasets(namespace) if d.name not in graph.datasets]
    segments = [s for s in catalog.segments(namespace) if s.segment_id not in graph.segments]
    legacy_store = legacy_store or {}
    if not datasets and graph.datasets and not _legacy_tables(catalog, namespace) and not fragment_metrics:
        also = (
            f" The legacy-store metrics {sorted(legacy_store)} are in neither file: {_EXPORT_OSI}."
            if legacy_store
            else ""
        )
        raise ModelError(
            GRAPH_ONLY_NAMESPACE,
            "a graph-only namespace has no relational dataset Ossie can hold; nothing is exported."
            " Use the COA-native export (export-metrics?documentFormat=coa-native, format coa-native-governed-model)."
            + also,
        )
    as_fields = {d.name: [s for s in segments if field_segment(s, d)] for d in datasets}
    model: dict[str, Any] = {"formatVersion": 1, "segments": [], "metrics": [], "relationships": []}
    _model_segments(segments, {s.segment_id for group in as_fields.values() for s in group}, model, report)
    relationships = _export_relationships(catalog, namespace, graph)
    metrics = _export_metrics(catalog, namespace, model, report, graph)
    _attribute_losses(catalog, namespace, {m["name"] for m in metrics}, report)
    _relationship_losses(catalog, namespace, graph, report)
    _graph_losses(catalog, namespace, graph, report)
    _unreadable_losses(catalog, namespace, graph, report)
    _unchecked_losses(catalog, namespace, unregistered, report)
    _legacy_store_losses(legacy_store, report)
    exported = [_export_dataset(catalog, namespace, d, as_fields[d.name]) for d in datasets]
    datasets_out = _with_fragment_datasets(catalog, namespace, exported, fragment_metrics, report)
    metrics += _fragment_metrics(catalog, namespace, fragment_metrics, datasets_out, report)
    doc: dict[str, Any] = {"version": VERSION, "name": name, "datasets": datasets_out}
    if relationships:
        doc["relationships"] = relationships
    if metrics:
        doc["metrics"] = metrics
    payload = {k: v for k, v in model.items() if v}
    referenced = referenced_source_ids({**doc, "custom_extensions": [_ext(payload)]})
    sources = interchange_sources.entries(source_rows or {}, referenced)
    doc["custom_extensions"] = _extensions(
        catalog, namespace, "model", {**payload, "sources": sources} if sources else payload
    )
    validate(doc)
    return doc, report.as_dict()


def _with_fragment_datasets(
    catalog: Catalog,
    namespace: str,
    exported: list[dict[str, Any]],
    fragments: Sequence[FragmentMetric],
    report: _Report,
) -> list[dict[str, Any]]:
    """The exported datasets plus a dataset for each unread fragment pair.

    When no datasets are exported the synthesized ones stand in, and each (table, data source)
    pair no exported dataset reads gets its own dataset.
    """
    held = {(d["source"], _coa_data(d)["dataSourceId"]) for d in exported}
    extra = sorted({(f.source_table, f.data_source_id) for f in fragments} - held)
    if exported and not extra:
        return exported
    if not exported:
        return _synthesized_datasets(catalog, namespace, report, extra)
    added = _synthesized_datasets(catalog, namespace, report, extra, taken={d["name"] for d in exported})
    return sorted([*exported, *added], key=lambda d: d["name"])


def _fragment_member_field(dataset: dict[str, Any], column: str, catalog: Catalog, namespace: str) -> tuple[str, bool]:
    """Resolve the counted field; the flag is True when export had to add a suffixed field for it."""
    fields = dataset.setdefault("fields", [])
    expression = _sql_identifier(column)
    for field in fields:
        sql = _ansi(field["expression"])
        if sql == expression or (sql and _IDENT.fullmatch(sql) and sql.casefold() == expression.casefold()):
            return str(field["name"]), False
    name = _available_name(column, {field["name"].casefold() for field in fields})
    added: dict[str, Any] = {"name": name, "expression": _expression(expression)}
    if dataset.get("primary_key"):
        # Import drops these export-only fields on keyed datasets. It skips keyless datasets entirely.
        added["custom_extensions"] = _extensions(
            catalog, namespace, f"field:{dataset['name']}.{name}", {"fragmentMemberOnly": True}
        )
    fields.append(added)
    return name, name != column


def _fragment_metrics(
    catalog: Catalog,
    namespace: str,
    fragments: Sequence[FragmentMetric],
    datasets: list[dict[str, Any]],
    report: _Report,
) -> list[dict[str, Any]]:
    """Each fragment metric as a native metric: the member count a plain Ossie reader sees, and the record."""
    by_table = {(d["source"], _coa_data(d)["dataSourceId"]): d for d in datasets}
    suffixed: set[tuple[str, str]] = set()
    out = []
    for f in sorted(fragments, key=lambda f: f.name):
        source = (f.source_table, f.data_source_id)
        dataset = by_table[source]
        column = f.member_key.rpartition(".")[2]
        field, renamed = _fragment_member_field(dataset, column, catalog, namespace)
        if renamed:
            suffixed.add((dataset["name"], field))
        if (dataset["name"], field) in suffixed:
            report.loss(
                f"metric:{f.name}",
                "fragment.memberKey",
                "fragment_member_field_conflict",
                f"dataset {dataset['name']!r} already uses {column!r}; field {field!r} reads the member column",
            )
        metric: dict[str, Any] = {
            "name": f.name,
            "expression": _expression(f"COUNT(DISTINCT {_sql_identifier(dataset['name'])}.{_sql_identifier(field)})"),
        }
        if f.description:
            metric["description"] = f.description
        metric["custom_extensions"] = _extensions(catalog, namespace, f"metric:{f.name}", {"fragmentMetric": f.record})
        out.append(metric)
    return out


def _metric_body(metric: Metric) -> dict[str, Any]:
    doc = encode_metric(metric)
    return {"metricId": metric.metric_id, **{k: v for k, v in doc.items() if k != "name"}}


def _split(
    items: list[dict[str, Any]], level: str, path: str, report: dict[str, Any]
) -> tuple[dict[str, Any], list[Any]]:
    """The COA payload (strict, allow-listed) and the other vendors' items to carry."""
    coa: dict[str, Any] = {}
    carried = []
    for item in items:
        if item["vendor_name"] != VENDOR:
            carried.append(item)
            report["carried"].append({"object": path, "vendor_name": item["vendor_name"]})
            continue
        payload = _json(item["data"])
        if not isinstance(payload, dict):
            raise ModelError(INVALID_SHAPE, f"{path}: COA extension data is not one JSON object")
        unknown = sorted(set(payload) - _PAYLOAD_KEYS[level], key=str)
        if unknown:
            raise ModelError(UNDECLARED_FIELD, f"{path}: COA extension does not declare {_shape.listing(unknown)}")
        _no_unquoted_decimals(payload, path)
        coa.update(payload)
    return coa, carried


_INTEGER_KEYS = frozenset({"scale", "formatVersion"})


def _no_unquoted_decimals(value: Any, path: str, key: str = "") -> None:
    """Numbers travel as strings; only the integer slots (scale, formatVersion) take a JSON number."""
    unquoted = isinstance(value, Decimal) or (isinstance(value, int) and not isinstance(value, bool))
    if unquoted and key not in _INTEGER_KEYS:
        raise ModelError(INVALID_TYPE, f"{path}: the number {value} must be a decimal string")
    if isinstance(value, dict):
        for child_key, child in value.items():
            _no_unquoted_decimals(child, path, child_key)
    elif isinstance(value, list):
        for child in value:
            _no_unquoted_decimals(child, path, key)


def keyed_documents(text: str) -> list[dict[str, Any]]:
    """The objects an Ossie file creates under a COA id, as governed documents (``kind``, ``key``, ``document``).

    An unreadable object is left out, for the import's own refusal. A file whose objects can't be listed at all is
    refused here (``invalid_shape``), so the grant check never reads it as a file with no write targets.
    """
    doc = load(text)
    try:
        return [*_model_keyed(_coa_data(doc)), *_metrics_keyed(doc), *_field_segments_keyed(doc)]
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise ModelError(INVALID_SHAPE, "the file's objects could not be listed, so it is not imported") from exc


def _dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _coa_data(owner: Any) -> dict[str, Any]:
    """An Ossie object's readable COA entries merged, as the import reads them."""
    data: dict[str, Any] = {}
    for item in _dicts(owner.get("custom_extensions")) if isinstance(owner, dict) else []:
        try:
            payload = _json(item["data"]) if item.get("vendor_name") == VENDOR else None
        except (ModelError, TypeError, KeyError):
            continue  # this entry is the import's to refuse; every other entry's ids still count
        data.update(payload if isinstance(payload, dict) else {})
    return data


def _model_keyed(model: dict[str, Any]) -> list[dict[str, Any]]:
    metrics = [{"kind": "metric", "key": m.get("metricId"), "document": m} for m in _dicts(model.get("metrics"))]
    segments = [{"kind": "segment", "key": s.get("segmentId"), "document": s} for s in _dicts(model.get("segments"))]
    return metrics + segments


def _metrics_keyed(doc: dict[str, Any]) -> list[dict[str, Any]]:
    keyed = []
    for m in _dicts(doc.get("metrics")):
        coa = _coa_data(m)
        if "fragmentMetric" in coa:  # a fragment metric takes its name only: it is written from its record
            keyed.append({"kind": "metric", "key": "", "document": {"name": m.get("name"), "fragmentMetric": True}})
            continue
        metric = coa.get("metric")
        key = metric.get("metricId") if isinstance(metric, dict) else None
        name = metric.get("name", m.get("name")) if isinstance(metric, dict) else m.get("name")
        keyed.append({"kind": "metric", "key": key if isinstance(key, str) else "", "document": {"name": name}})
    return keyed


def _field_segments_keyed(doc: dict[str, Any]) -> list[dict[str, Any]]:
    keyed = []
    for dataset in _dicts(doc.get("datasets")):
        for f in _dicts(dataset.get("fields")):
            segment = _coa_data(f).get("segment")
            if isinstance(segment, dict):
                document = {"name": f.get("name"), "scope": {"dataset": dataset.get("name")}}
                keyed.append({"kind": "segment", "key": segment.get("segmentId"), "document": document})
    return keyed


def _carry(catalog: Catalog, namespace: str, path: str, carried: list[Any]) -> None:
    if carried:
        catalog.carry(namespace, path, carried)


def _ansi(expression: dict[str, Any]) -> str | None:
    return next((d["expression"] for d in expression["dialects"] if d["dialect"] == "ANSI_SQL"), None)


class _Importer:
    def __init__(self, doc: dict[str, Any], catalog: Catalog, namespace: str, principal: str) -> None:
        self.doc, self.catalog, self.ns, self.principal = doc, catalog, namespace, principal
        self.report: dict[str, Any] = {"imported": 0, "refused": [], "carried": [], "conversions": [], "losses": []}
        self.fragments: list[tuple[str, str]] = []  # (name, record JSON text): written by the FragmentWriter
        self.fragment_carried: dict[str, list[Any]] = {}  # other vendors' items, kept once the record is written
        self.field_segments: list[dict[str, Any]] = []
        # Another tool's document is read by the foreign rules; an item the native import would refuse
        # keeps that refusal, which refuses the file unless the losses are accepted.
        self.foreign = _is_foreign(doc)
        self.plan = ossie_foreign.plan(doc) if self.foreign else ossie_foreign.Plan()
        self.refusals: list[ModelError] = []
        # A foreign item's vendor items wait here until its dataset is stored.
        self.pending: dict[str, list[Any]] = {}

    def _keep(self, path: str, carried: list[Any]) -> None:
        """Carry ``path``'s vendor items now (COA's own document), or once its object is stored."""
        if self.foreign:
            self.pending[path] = carried
        else:
            _carry(self.catalog, self.ns, path, carried)

    def lose(self, obj: str, path: str, reason: str, err: ModelError) -> None:
        """A foreign item COA cannot store: on the report, with the refusal it is given on its own."""
        self.report["losses"].append({"object": obj, "path": path, "reason": reason, "message": err.message})
        self.refusals.append(err)

    def converted(self, obj: str, path: str, reason: str, message: str) -> None:
        self.report["conversions"].append({"object": obj, "path": path, "reason": reason, "message": message})

    def _column(self, f: dict[str, Any]) -> str:
        if self.foreign:
            return ossie_foreign.column(f["expression"]) or ""
        text = _ansi(f["expression"]) or ""
        if text.startswith('"') and text.endswith('"'):
            column = text[1:-1]
            return column if _IDENT.fullmatch(column) else ""
        return text if _IDENT.match(text) else ""

    def _field(self, dataset: dict[str, Any], f: dict[str, Any], foreign: bool, graph: bool) -> dict[str, Any] | None:
        path = f"field:{dataset['name']}.{f['name']}"
        coa, carried = _split(f.get("custom_extensions", []), "field", path, self.report)
        self._keep(path, carried)
        if "fragmentMemberOnly" in coa:
            if len(coa) != 1 or coa["fragmentMemberOnly"] is not True:
                raise ModelError(SCHEMA_VALIDATION, f"{path}: fragmentMemberOnly must be true and stand alone")
            return None
        if "segment" in coa:
            self.field_segments.append({"dataset": dataset["name"], "field": f, "segment": coa["segment"]})
            return None
        column = self._column(f)
        doc: dict[str, Any] = {
            "name": f["name"],
            "datatype": coa.get("datatype", _FROM_OSSIE.get(f.get("datatype", ""), "string")),
        }
        if self.foreign and "datatype" not in f:
            doc["_untyped"] = True
        if "predicate" in coa:
            doc["expr"] = {"predicate": coa["predicate"]}
        elif graph:
            pass
        elif column:
            doc["expr"] = {"column": column}
        else:
            self.report["losses"].append(
                {
                    "object": path,
                    "path": "expression",
                    "reason": "computed_field",
                    "message": "a computed field is not stored as a field",
                }
            )
            self.pending.pop(path, None)  # a lost field keeps none of its vendor items
            return None  # a loss the native import already accepts, so it needs no acceptLosses
        doc.update({k: coa[k] for k in ("filterable", "scale", "entityClass") if k in coa and not foreign})
        dimension = None if foreign else _native_dimension(f, coa.get("dimension"), doc["datatype"])
        if dimension is not None:
            doc["dimension"] = dimension
        return doc

    def dataset(self, d: dict[str, Any], data_source_id: str | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
        path = f"dataset:{d['name']}"
        coa, carried = _split(d.get("custom_extensions", []), "dataset", path, self.report)
        foreign = not coa
        source_id = coa.get("dataSourceId", data_source_id)
        if source_id is None:
            raise ModelError(SCHEMA_VALIDATION, f"{path}: a foreign dataset needs a target data source")
        kind = coa.get("sourceKind", "table")
        graph = kind == "graphClass"
        source = self._foreign_table(d) if self.foreign else d["source"]
        fields = [doc for f in d.get("fields", []) if (doc := self._field(d, f, foreign, graph)) is not None]
        if self.foreign:
            declared = {f["name"] for f in d.get("fields", [])}
            ossie_foreign.complete_fields(d["name"], fields, declared, self.plan, self.report["conversions"])
        doc = {
            "name": d["name"],
            "source": {"dataSourceId": source_id, kind: source},
            "primaryKey": d.get("primary_key", []),
            "fields": fields,
        }
        self._keep(path, carried)
        return doc, coa.get("entity")

    def _foreign_table(self, d: dict[str, Any]) -> str:
        """The table another tool names (1 to 3 identifiers, quotes removed); anything else is refused."""
        named = ossie_foreign.table_name(d["source"])
        if named is None:
            _shape.qualified(d["source"], "dataset.source.table")  # the native import's refusal
            raise ModelError(SCHEMA_VALIDATION, "dataset.source.table is not a table name")
        table, quoted = named
        if quoted:
            self.converted(f"dataset:{d['name']}", "source", "quoted_table_name", f"stored as {table}")
        return table

    def entity(self, payload: dict[str, Any]) -> None:
        body = {k: v for k, v in payload.items() if k != "entityId"}
        self.catalog.create_entity(self.ns, body, entity_id=payload["entityId"])
        self.report["imported"] += 1


def _import_foreign_dataset(imp: _Importer, d: dict[str, Any], data_source_id: str | None) -> dict[str, Any] | None:
    """Store another tool's dataset, or lose it; returns its entity (none for a dataset without a key)."""
    path = f"dataset:{d['name']}"
    imp.pending = {}
    try:
        doc, _ = imp.dataset(d, data_source_id)
        imp.catalog.create_dataset(imp.ns, doc)
    except ModelError as err:
        imp.lose(path, "", "dataset_not_stored", err)  # its vendor items, still pending, are dropped
        return None
    for kept, items in imp.pending.items():
        _carry(imp.catalog, imp.ns, kept, items)
    imp.report["imported"] += 1
    if not doc["primaryKey"]:
        imp.converted(path, "primary_key", "no_primary_key", "stored without a key, and with no entity")
        return None
    return _foreign_entity(doc)


def _import_datasets(imp: _Importer, data_source_id: str | None) -> list[dict[str, Any] | None]:
    if imp.foreign:
        return [_import_foreign_dataset(imp, d, data_source_id) for d in imp.doc["datasets"]]
    entities = []
    for d in imp.doc["datasets"]:
        doc, entity = imp.dataset(d, data_source_id)
        if not doc["primaryKey"]:
            imp.report["losses"].append(
                {
                    "object": f"dataset:{d['name']}",
                    "path": "primary_key",
                    "reason": "no_primary_key",
                    "message": "no entity and no stored dataset",
                }
            )
            continue
        imp.catalog.create_dataset(imp.ns, doc)
        imp.report["imported"] += 1
        entities.append(entity)
    return entities


def _foreign_entity(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "entityId": None,
        "name": f"{doc['name']}_entity",
        "identity": {"kind": "SQL_KEY", "dataset": doc["name"], "key": list(doc["primaryKey"])},
    }


def _import_relationship(imp: _Importer, r: dict[str, Any]) -> None:
    coa, carried = _split(r.get("custom_extensions", []), "relationship", f"relationship:{r['name']}", imp.report)
    imp.catalog.create_relationship(
        imp.ns,
        {
            "name": r["name"],
            "from": r["from"],
            "to": r["to"],
            "cardinality": coa.get("cardinality", "MANY_TO_ONE"),
            "fromColumns": r["from_columns"],
            "toColumns": r["to_columns"],
        },
    )
    imp.report["imported"] += 1
    _carry(imp.catalog, imp.ns, f"relationship:{r['name']}", carried)


def _import_relationships(imp: _Importer, model: dict[str, Any]) -> None:
    for r in imp.doc.get("relationships", []):
        if not imp.foreign:
            _import_relationship(imp, r)
            continue
        try:
            _import_relationship(imp, r)
        except ModelError as err:
            imp.lose(f"relationship:{r['name']}", "", "relationship_not_stored", err)
    for rel in model.get("relationships", []):
        imp.catalog.create_relationship(imp.ns, rel)
        imp.report["imported"] += 1


def _restore_predicate_fields(text: str, names: Any, dataset: Dataset, path: str) -> SqlBody:
    conditions = parse_sql_predicate(text, quoted_columns=True).conditions
    if not isinstance(names, list) or len(names) != len(conditions):
        raise ModelError(SCHEMA_VALIDATION, f"{path}: predicateFields must name a field for each comparison")
    restored = []
    for condition, name in zip(conditions, names, strict=True):
        field = dataset.field(name)
        if field is None:
            raise ModelError(
                SCHEMA_VALIDATION,
                f"{path}: predicateFields names unknown field {name!r} for source column {condition.field!r}",
            )
        column = field.column or field.name
        if column != condition.field:
            raise ModelError(
                SCHEMA_VALIDATION,
                f"{path}: field {name!r} reads source column {column!r}, but the predicate uses {condition.field!r}",
            )
        restored.append(replace(condition, field=field.name))
    return SqlBody(tuple(restored))


def _import_segments(imp: _Importer, model: dict[str, Any]) -> None:
    for seg in model.get("segments", []):
        imp.catalog.create_segment(
            imp.ns, {k: v for k, v in seg.items() if k != "segmentId"}, segment_id=seg["segmentId"]
        )
        imp.report["imported"] += 1
    for item in imp.field_segments:
        text = _ansi(item["field"]["expression"]) or ""
        extra = {k: v for k, v in item["segment"].items() if k != "segmentId"}
        names = extra.pop("predicateFields", None)
        body = {"sql": {"predicate": text}}
        if names is not None:
            dataset = imp.catalog.get_dataset(imp.ns, item["dataset"])
            path = f"field:{dataset.name}.{item['field']['name']}"
            body = encode_body(_restore_predicate_fields(text, names, dataset, path))
        if "description" in item["field"]:  # the field's own description wins, as a metric's native one does
            extra["description"] = item["field"]["description"]
        imp.catalog.create_segment(
            imp.ns,
            {"name": item["field"]["name"], "scope": {"dataset": item["dataset"]}, "body": body, **extra},
            segment_id=item["segment"]["segmentId"],
        )
        imp.report["imported"] += 1


def _native_metric(imp: _Importer, m: dict[str, Any]) -> None:
    coa, carried = _split(m.get("custom_extensions", []), "metric", f"metric:{m['name']}", imp.report)
    if "fragmentMetric" in coa:  # a fragment metric: rebuilt from its record
        imp.fragments.append((m["name"], _shape.text(coa["fragmentMetric"], f"metric:{m['name']}.fragmentMetric")))
        imp.fragment_carried[m["name"]] = carried
        return
    payload = dict(_shape.mapping(coa.get("metric", {}), f"metric:{m['name']}.metric"))
    metric_id = payload.pop("metricId", None)
    doc: dict[str, Any] = {"name": m["name"], **payload}
    if "description" in m:
        doc["description"] = m["description"]
    statement = doc.pop("sqlStatement", None)
    if statement is not None:
        exact = {d["dialect"]: d["expression"] for d in m["expression"]["dialects"] if d["dialect"] in EXACT_DIALECTS}
        doc["measure"] = {"sqlStatement": {**statement, "dialects": {**exact, **statement["dialects"]}}}
        sql_contract.require_statement(m["name"], doc["measure"])
    else:
        measure = _metric_measure(imp, m)
        doc["measure"] = {"agg": measure.agg, "field": measure.field}
        doc.setdefault("dataset", measure.field.partition(".")[0])
    imp.catalog.create_metric(imp.ns, doc, imp.principal, metric_id=metric_id)
    _carry(imp.catalog, imp.ns, f"metric:{m['name']}", carried)


def _metric_measure(imp: _Importer, m: dict[str, Any]) -> AggMeasure:
    """The metric's measure: the ANSI_SQL grammar, or for another tool's file any SQL dialect's, on its field."""
    if imp.foreign:
        found = ossie_foreign.measure(m["expression"])
        if found is not None:
            return ossie_foreign.stored_measure(found, imp.plan)
    return ossie_foreign.parse_measure(_ansi(m["expression"]) or "")


def _import_metrics(imp: _Importer, model: dict[str, Any]) -> None:
    for m in model.get("metrics", []):
        body = {k: v for k, v in m.items() if k != "metricId"}
        sql_contract.require_statement(body.get("name"), body.get("measure"))
        imp.catalog.create_metric(imp.ns, body, imp.principal, metric_id=m["metricId"])
        imp.report["imported"] += 1
    for m in imp.doc.get("metrics", []):
        if not imp.foreign:
            _native_metric(imp, m)
            imp.report["imported"] += 1
            continue
        try:
            _native_metric(imp, m)
        except ModelError as err:
            imp.lose(f"metric:{m['name']}", "expression", "metric_not_stored", err)
            continue
        imp.report["imported"] += 1


def _extension_lists(doc: dict[str, Any]) -> list[Any]:
    """Every custom_extensions list an Ossie document can hold (model, dataset, field, relationship, metric)."""
    owners: list[Any] = [doc, *doc.get("relationships", []), *doc.get("metrics", [])]
    for d in doc.get("datasets", []):
        owners += [d, *d.get("fields", [])]
    return [o.get("custom_extensions", []) for o in owners if isinstance(o, dict)]


def _is_foreign(doc: dict[str, Any]) -> bool:
    """Whether no custom extension is COA's (only a vendor_name decides, not a member saying "COA")."""
    return not any(
        isinstance(item, dict) and item.get("vendor_name") == VENDOR
        for items in _extension_lists(doc)
        if isinstance(items, list)
        for item in items
    )


def _run(imp: _Importer, data_source_id: str | None, accept_losses: bool) -> None:
    model, carried = _split(imp.doc.get("custom_extensions", []), "model", "model", imp.report)
    if model and model.get("formatVersion") != 1:
        shown = _shape.preview(model.get("formatVersion"))
        raise ModelError(UNSUPPORTED_VERSION, f"COA model formatVersion {shown} is not 1")
    if imp.foreign and data_source_id is None and imp.doc.get("datasets"):
        first = str(imp.doc["datasets"][0]["name"])[:_SHOWN]
        raise ModelError(SCHEMA_VALIDATION, f"dataset:{first}: a foreign dataset needs a target data source")
    entities = _import_datasets(imp, data_source_id)
    _import_relationships(imp, model)
    for entity in entities:
        if entity is None:
            continue
        if entity["entityId"] is None:
            imp.catalog.create_entity(imp.ns, {k: v for k, v in entity.items() if k != "entityId"})
            imp.report["imported"] += 1
        else:
            imp.entity(entity)
    _import_segments(imp, model)
    _import_metrics(imp, model)
    _carry(imp.catalog, imp.ns, "model", carried)
    if imp.refusals and not accept_losses:
        raise ossie_foreign.LossesNotAccepted(imp.refusals[0], imp.report["losses"])  # nothing is half-imported


def _write_fragments(imp: _Importer, fragments: FragmentWriter | None, accept_losses: bool) -> None:
    """Write the file's fragment metrics; with ``accept_losses`` a refused one is a named loss (not imported)."""
    if not imp.fragments:
        return
    if fragments is None:
        raise ModelError(
            UNSUPPORTED_KIND,
            "this import cannot write fragment metrics; use ImportMetrics with documentFormat=ossie",
        )
    governed = {m.name for m in imp.catalog.metrics(imp.ns) if not isinstance(m.measure, FragmentMeasure)}
    for name, _ in imp.fragments:  # a fragment metric's own name is refused by its record's admission
        if name in governed:  # one import, one rule: a governed metric of another kind holds the name
            raise ModelError(DUPLICATE_NAME, f"metric {name!r} already exists")
    refused = fragments.write(imp.fragments, accept_losses)
    for name, err in refused:
        imp.report["losses"].append(
            {
                "object": f"metric:{name}",
                "path": "fragmentMetric",
                "reason": "metric_not_stored",
                "message": err.message,
            }
        )
        imp.report["imported"] -= 1
        imp.report["carried"] = [c for c in imp.report["carried"] if c["object"] != f"metric:{name}"]
    not_written = {name for name, _ in refused}
    for name, carried in imp.fragment_carried.items():
        if name not in not_written:
            _carry(imp.catalog, imp.ns, f"metric:{name}", carried)


def _undone(fragments: FragmentWriter | None) -> None:
    if fragments is not None:
        fragments.undo()


def import_ossie(
    text: str,
    catalog: Catalog,
    namespace: str,
    principal: str,
    data_source_id: str | None = None,
    accept_losses: bool = False,
    fragments: FragmentWriter | None = None,
) -> dict[str, Any]:
    """Import an Ossie 0.2 document into ``namespace``, all or nothing; returns the import report.

    Another tool's document that would lose items is refused unless ``accept_losses``. Fragment metrics are written
    inside the same write, so a refusal there imports nothing.
    """
    _pinned_schema()
    doc = load(text)
    version = doc.get("version") if isinstance(doc, dict) else None
    if not isinstance(version, str) or _IMPORTED_VERSION.fullmatch(version) is None:
        message = (
            f"Ossie version {_shape.preview(version)} is not supported: this service imports Ossie {IMPORTED_VERSIONS}"
        )
        raise ModelError(UNSUPPORTED_VERSION, message)
    validate({**doc, "version": VERSION})  # the pinned schema's version const; the rest of the file is checked as is
    imp = _Importer(doc, catalog, namespace, principal)

    def run() -> None:
        _run(imp, data_source_id, accept_losses)
        _write_fragments(imp, fragments, accept_losses)

    try:
        catalog.atomically(run)
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError) as exc:  # RecursionError: nested too deep
        _undone(fragments)
        logger.warning("ossie_import_malformed_payload", namespace=namespace, error=type(exc).__name__)
        raise ModelError(SCHEMA_VALIDATION, "a COA extension payload is malformed, so nothing is imported") from exc
    except BaseException:  # refused, failed, cancelled or timed out: the write stored nothing, and the cause is raised
        _undone(fragments)
        raise
    if fragments is not None:
        fragments.finish()
    if _is_foreign(doc):
        imp.report["conversions"].append(
            {
                "object": "model",
                "path": "",
                "reason": "foreign_defaults",
                "message": "no COA extension: fail-closed defaults",
            }
        )
    return imp.report
