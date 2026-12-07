# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Datasets and their fields.

A dataset binds to a registered source by id only: the endpoint, graph and predicate
allowlist stay on the source record, so a dataset document that carries them is refused.
A field is a typed expression (a column of a table, or a predicate of a graph class)
with an optional dimension declaration and time role.
"""

from __future__ import annotations

import zoneinfo
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

from coa_common.filter_options import value_fits
from coa_common.governed_model import _shape
from coa_common.governed_model.refusals import SCHEMA_VALIDATION, ModelError

DATATYPES = frozenset({"string", "integer", "decimal", "double", "boolean", "date", "dateTime", "dateTimeStamp", "iri"})
TIME_DATATYPES = frozenset({"date", "dateTime", "dateTimeStamp"})
TIME_GRAINS = ("DAY", "WEEK", "MONTH", "QUARTER", "YEAR")
MISSING_POLICIES = frozenset({"UNKNOWN_GROUP"})


@dataclass(frozen=True)
class DatasetSource:
    """Where a dataset's rows live: a table, or the instances of a graph class."""

    data_source_id: str
    table: str | None = None
    graph_class: str | None = None


@dataclass(frozen=True)
class Dimension:
    """A field's dimension declaration. Absent ``missing`` means fail-closed coverage."""

    is_time: bool = False
    multi_valued: bool = False
    missing: str | None = None
    grains: tuple[str, ...] = ()
    default_grain: str | None = None
    stored_timezone: str | None = None


@dataclass(frozen=True)
class Field:
    """A typed field: a column or a predicate."""

    name: str
    datatype: str
    column: str | None = None
    predicate: str | None = None
    dimension: Dimension | None = None
    filterable: bool = False
    scale: int | None = None
    allowed_values: tuple[object, ...] = ()  # the values a filter on this field may take; () is any
    precision: int | None = None  # a decimal's total digits, beside its scale; None is the engine's
    entity_class: str | None = None  # the class of an iri field's values, as a segment's entity parameter

    @property
    def time_queryable(self) -> bool:
        """A time field is queryable by time only if its values carry an offset or a zone is declared."""
        if self.dimension is None or not self.dimension.is_time:
            return False
        return self.datatype == "dateTimeStamp" or self.dimension.stored_timezone is not None


@dataclass(frozen=True)
class Dataset:
    """A dataset bound to one registered source, with its primary key (empty when the source declares none)."""

    name: str
    source: DatasetSource
    primary_key: tuple[str, ...]
    fields: tuple[Field, ...]

    def field(self, name: str) -> Field | None:
        """The field called ``name``, if declared."""
        return next((f for f in self.fields if f.name == name), None)


@cache
def _zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


def is_iana_zone(name: str) -> bool:
    """Whether ``name`` is an IANA timezone this runtime knows."""
    return name in _zones()


def _source(value: Any) -> DatasetSource:
    doc = _shape.mapping(value, "dataset.source")
    _shape.members(doc, "dataset.source", ("dataSourceId",), ("table", "graphClass"))
    if ("table" in doc) == ("graphClass" in doc):
        raise ModelError(SCHEMA_VALIDATION, "dataset.source needs exactly one of table or graphClass")
    source_id = _shape.text(doc["dataSourceId"], "dataset.source.dataSourceId")
    if "table" in doc:
        return DatasetSource(source_id, table=_shape.table(doc["table"], "dataset.source.table"))
    return DatasetSource(source_id, graph_class=_shape.iri(doc["graphClass"], "dataset.source.graphClass"))


def _grains(doc: Any, where: str) -> tuple[tuple[str, ...], str | None]:
    grains = tuple(_shape.choice(g, TIME_GRAINS, f"{where}.grains[]") for g in doc.get("grains", []))
    default = doc.get("defaultGrain")
    if default is not None:
        _shape.choice(default, TIME_GRAINS, f"{where}.defaultGrain")
        if grains and default not in grains:
            raise ModelError(SCHEMA_VALIDATION, f"{where}.defaultGrain {default!r} is not an allowed grain")
    return grains, default


def _time_role(doc: Any, where: str, datatype: str) -> tuple[tuple[str, ...], str | None, str | None]:
    is_time = _shape.flag(doc.get("isTime", False), f"{where}.isTime")
    if not is_time:
        if any(k in doc for k in ("grains", "defaultGrain", "storedTimezone")):
            raise ModelError(SCHEMA_VALIDATION, f"{where} declares a time role without isTime: true")
        return (), None, None
    if datatype not in TIME_DATATYPES:
        raise ModelError(SCHEMA_VALIDATION, f"{where}.isTime needs a date or dateTime field, not {datatype}")
    zone = doc.get("storedTimezone")
    if zone is not None and zone not in _zones():
        raise ModelError(SCHEMA_VALIDATION, f"{where}.storedTimezone {zone!r} is not an IANA zone")
    return (*_grains(doc, where), zone)


def _dimension(value: Any, where: str, datatype: str) -> Dimension | None:
    if value is True:
        return Dimension()
    if value is None or value is False:
        return None
    doc = _shape.mapping(value, where)
    _shape.members(doc, where, (), ("isTime", "multiValued", "missing", "grains", "defaultGrain", "storedTimezone"))
    grains, default, zone = _time_role(doc, where, datatype)
    missing = doc.get("missing")
    return Dimension(
        is_time=bool(doc.get("isTime", False)),
        multi_valued=_shape.flag(doc.get("multiValued", False), f"{where}.multiValued"),
        missing=None if missing is None else _shape.choice(missing, MISSING_POLICIES, f"{where}.missing"),
        grains=grains,
        default_grain=default,
        stored_timezone=zone,
    )


def _field(value: Any, source: DatasetSource) -> Field:
    doc = _shape.mapping(value, "dataset.fields[]")
    _shape.members(
        doc,
        "dataset.fields[]",
        ("name", "datatype"),
        ("expr", "dimension", "filterable", "scale", "precision", "allowedValues", "entityClass"),
    )
    name = _shape.ident(doc["name"], "field.name")
    where = f"field {name}"
    datatype = _shape.choice(doc["datatype"], DATATYPES, f"{where}.datatype")
    expr = _shape.mapping(doc.get("expr", {"column": name} if source.table else {}), f"{where}.expr")
    if source.table is not None:
        _shape.members(expr, f"{where}.expr", ("column",))
        column, predicate = _shape.ident(expr["column"], f"{where}.expr.column"), None
    else:
        _shape.members(expr, f"{where}.expr", (), ("predicate",))
        column = None
        predicate = _shape.iri(expr["predicate"], f"{where}.expr.predicate") if "predicate" in expr else None
    for member in ("scale", "precision"):
        if member in doc and datatype != "decimal":
            raise ModelError(SCHEMA_VALIDATION, f"{where}.{member} applies to decimal fields only")
    precision = None if "precision" not in doc else _shape.scale(doc["precision"], f"{where}.precision")
    scale = None if "scale" not in doc else _shape.scale(doc["scale"], f"{where}.scale")
    if precision is not None and (precision < 1 or (scale is not None and scale > precision)):
        raise ModelError(SCHEMA_VALIDATION, f"{where}.precision is at least 1 and at least its scale")
    if "entityClass" in doc and datatype != "iri":
        raise ModelError(SCHEMA_VALIDATION, f"{where}.entityClass applies to iri fields only")
    entity_class = _shape.iri(doc["entityClass"], f"{where}.entityClass") if "entityClass" in doc else None
    return Field(
        name,
        datatype,
        column,
        predicate,
        _dimension(doc.get("dimension"), f"{where}.dimension", datatype),
        filterable=_shape.flag(doc.get("filterable", False), f"{where}.filterable"),
        scale=scale,
        allowed_values=_allowed_values(doc, datatype, where),
        precision=precision,
        entity_class=entity_class,
    )


def _allowed_values(doc: Mapping[str, Any], datatype: str, where: str) -> tuple[object, ...]:
    if "allowedValues" not in doc:
        return ()
    values = doc["allowedValues"]
    if not isinstance(values, list) or not values:
        raise ModelError(SCHEMA_VALIDATION, f"{where}.allowedValues is a non-empty list")
    if any(v is None or not value_fits(datatype, v) for v in values):
        raise ModelError(SCHEMA_VALIDATION, f"{where}.allowedValues are {datatype} values")
    return tuple(values)


def decode_dataset(value: Any) -> Dataset:
    """Admit a dataset document (lookup-free checks only), or raise ``ModelError``."""
    doc = _shape.mapping(value, "dataset")
    _shape.members(doc, "dataset", ("name", "source", "primaryKey", "fields"))
    source = _source(doc["source"])
    fields = tuple(_field(f, source) for f in _shape.listed(doc["fields"], "dataset.fields"))
    _shape.unique([f.name for f in fields], "dataset.fields")
    declared = {f.name for f in fields}
    # A dataset may declare no key; it then has no entity, and Tier 1
    # refuses its metrics until a key is declared (MISSING_DECLARATION).
    keys = _shape.listed(doc["primaryKey"], "dataset.primaryKey", allow_empty=True)
    key = tuple(_shape.ident(k, "dataset.primaryKey[]") for k in keys)
    undeclared = [k for k in key if k not in declared]
    if undeclared:
        raise ModelError(SCHEMA_VALIDATION, f"dataset.primaryKey names undeclared fields {undeclared}")
    return Dataset(_shape.ident(doc["name"], "dataset.name"), source, key, fields)


def _encode_dimension(d: Dimension) -> dict[str, Any] | bool:
    out: dict[str, Any] = {}
    if d.is_time:
        out["isTime"] = True
    if d.multi_valued:
        out["multiValued"] = True
    optional = {"missing": d.missing, "defaultGrain": d.default_grain, "storedTimezone": d.stored_timezone}
    out.update({k: v for k, v in optional.items() if v is not None})
    if d.grains:
        out["grains"] = list(d.grains)
    return out or True


def _encode_field(f: Field) -> dict[str, Any]:
    out: dict[str, Any] = {"name": f.name, "datatype": f.datatype}
    if f.column is not None:
        out["expr"] = {"column": f.column}
    elif f.predicate is not None:
        out["expr"] = {"predicate": f.predicate}
    if f.dimension is not None:
        out["dimension"] = _encode_dimension(f.dimension)
    if f.filterable:
        out["filterable"] = True
    if f.scale is not None:
        out["scale"] = f.scale
    if f.precision is not None:
        out["precision"] = f.precision
    if f.allowed_values:
        out["allowedValues"] = list(f.allowed_values)
    if f.entity_class is not None:
        out["entityClass"] = f.entity_class
    return out


def encode_dataset(dataset: Dataset) -> dict[str, Any]:
    """The canonical stored document; ``decode_dataset`` of it returns an equal dataset."""
    source: dict[str, Any] = {"dataSourceId": dataset.source.data_source_id}
    if dataset.source.table is not None:
        source["table"] = dataset.source.table
    else:
        source["graphClass"] = dataset.source.graph_class
    return {
        "name": dataset.name,
        "source": source,
        "primaryKey": list(dataset.primary_key),
        "fields": [_encode_field(f) for f in dataset.fields],
    }
