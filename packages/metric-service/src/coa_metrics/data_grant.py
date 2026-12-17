# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a caller's table and column grant lets them read of a namespace's governed definitions.

Serve keeps a restricted table's names and values from its caller, and the SQL firewall refuses a column the grant
denies. The listing surfaces read the grant the same way: a definition that reads a table the ``tableAllowlist``
leaves out, or compares a column the ``columnDenylist`` denies, is not readable. A graph source is named by its id;
any denied name on it restricts the whole source, since a graph read cannot prove which predicates it leaves out.
A restriction that cannot be read restricts everything it could name.
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from coa_common.governed_model.bodies import body_fields
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.datasets import Dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity
from coa_common.governed_model.metrics import AggMeasure, Metric, SparqlStatementMeasure, SqlStatementMeasure
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.relationships import Relationship
from coa_common.governed_model.segments import Segment
from coa_common.sql_safety import select_tier1_sql_expression

from coa_metrics.lookups import ColumnMetadata, DataSourceLookup


@functools.cache
def _firewall() -> ModuleType:
    """Serve's SQL firewall, loaded when a grant is first read: main's metric routes import without serve."""
    return importlib.import_module("coa_serve.tier2.sql_firewall")  # bundled in the metric Lambda


def graph_source_restricted(source_id: str, profile: dict[str, Any] | None) -> bool:
    """Whether the grant keeps its holder from reading the graph source ``source_id``, as serve's Tier 2 reads it."""
    if not profile:
        return False
    if profile.get("tableAllowlist") is not None and not _firewall().tables_visible_to([source_id], profile):
        return True
    # Keys are matched as serve matches them: bare name, any case.
    denied = _firewall().column_denylist_for(source_id, profile)
    return denied is None or bool(denied)


def _bare(name: str) -> str:
    return str(name).strip().rsplit(".", 1)[-1].strip().strip('"`[]').lower()


def _denied_columns(table: str, profile: dict[str, Any]) -> frozenset[str] | None:
    """The columns the grant denies on ``table``, lower-cased; None when the denylist cannot be read."""
    denylist = profile.get("columnDenylist")
    if denylist is None:
        return frozenset()
    if not isinstance(denylist, dict):
        return None
    denied: set[str] = set()
    for key, columns in denylist.items():
        if _bare(key) != _bare(table):
            continue
        if not isinstance(columns, list):
            return None
        denied.update(str(c).lower() for c in columns)
    return frozenset(denied)


def table_readable(table: str, columns: Iterable[str] | None, profile: dict[str, Any] | None) -> bool:
    """``table`` and ``columns`` under ``profile`` (None: columns not known, so any denied column restricts)."""
    profile = profile or {}
    if profile.get("tableAllowlist") is not None and not _firewall().tables_visible_to([table], profile):
        return False
    denied = _denied_columns(table, profile)
    if denied is None:
        return False
    return not denied if columns is None else not {c.lower() for c in columns} & denied


def _sql_tables(source: str, dialects: list[dict[str, str]]) -> set[str] | None:
    """The tables a SQL body reads: its source table and each dialect's; None when a statement's can't be listed."""
    from coa_metrics.validator import _resolve_dialect

    if not source or not isinstance(dialects, list) or not dialects:
        return None
    statements = set()
    for entry in dialects:
        match entry:
            case {"dialect": str(dialect), "expression": str(sql)}:
                statements.add((_resolve_dialect(dialect), sql))
            case _:
                return None
    statements.add(("trino", select_tier1_sql_expression(dialects)))
    tables = {source}
    for parser, statement in statements:
        read = _firewall().SQLFirewall.definition_tables(statement, parser) if parser else None
        if read is None:
            return None
        tables.update(read)
    return tables


_FRAGMENT_MEMBERS = frozenset(
    {"memberKey", "joins", "filters", "parameters", "presets", "dimensions", "dimensionJoins", "subject", "numeric",
     "measures"}
)  # fmt: skip
_STORED_FRAGMENT_MEMBERS = (_FRAGMENT_MEMBERS - {"memberKey", "dimensionJoins"}) | {"member_key", "dimension_joins"}
_MEASURE_MEMBERS = frozenset({"name", "agg", "joins", "column", "parameters", "filters"})
_AGGREGATE_MEMBERS = frozenset({"dataset", "measure", "filters", "allowedDimensions"})


def _join_tables(joins: Any) -> set[str] | None:
    """The tables a list of joins reads; None when it is not a list of joins naming a table."""
    if not isinstance(joins, list) or not all(isinstance(j, dict) and isinstance(j.get("table"), str) for j in joins):
        return None
    return {j["table"] for j in joins}


def _fragment_tables(source: Any, spec: Any, *, stored: bool = False) -> set[str] | None:
    """Every table a fragment reads: its source, its joins, its dimension joins and each measure's joins.

    None when the fragment has a member this does not know, or a member of the wrong type: it can't be listed whole.
    Columns are checked by table (any denied column on a read table restricts), so every alias resolves to one of these.
    """
    members = _STORED_FRAGMENT_MEMBERS if stored else _FRAGMENT_MEMBERS
    if not isinstance(spec, Mapping) or set(spec) - members or not isinstance(source, str):
        return None
    dimension_joins = spec.get("dimension_joins" if stored else "dimensionJoins", {})
    measures = spec.get("measures", [])
    if not isinstance(dimension_joins, dict) or not isinstance(measures, list):
        return None
    if not all(isinstance(m, dict) and not set(m) - _MEASURE_MEMBERS for m in measures):
        return None
    parts = [
        _join_tables(spec.get("joins", [])),
        _join_tables(list(dimension_joins.values())),
        *(_join_tables(m.get("joins", [])) for m in measures),
    ]
    if any(part is None for part in parts):
        return None
    return {source}.union(*(part for part in parts if part is not None))


def _aggregate_readable(aggregate: Any, grant: DataGrant | None) -> bool:
    """An aggregate's field, dimensions and filter segments, resolved through ``grant``'s catalog."""
    if grant is None or not isinstance(aggregate, dict) or set(aggregate) - _AGGREGATE_MEMBERS:
        return False
    fields = [aggregate.get("measure", {}).get("field"), *aggregate.get("allowedDimensions", [])]
    segments = [f.get("segment") for f in aggregate.get("filters", []) if isinstance(f, dict)]
    return all(grant.field_readable(str(f)) for f in fields if f) and all(
        grant._segment_id_readable(str(s)) for s in segments
    )


def definition_readable(shape: dict[str, Any], profile: dict[str, Any] | None, grant: DataGrant | None = None) -> bool:
    """Whether a metric read (``Metric`` or main's ``MetricDefinition`` shape) touches only what ``profile`` allows.

    A raw SQL body reads its source table and its statements' tables; a fragment every table it joins; a SPARQL body
    its graph source; an aggregate its fields and filter segments, resolved through ``grant``'s catalog. Under a
    grant, a shape this can't list whole is not readable.
    """
    if not profile:
        return True
    tables: set[str] | None = None
    if "sql" in shape or "expression" in shape:
        body = shape.get("sql") or shape
        dialects = (body.get("expression") or {}).get("dialects") or []
        tables = _sql_tables(str(body.get("sourceTable") or ""), dialects)
    elif "fragment" in shape:
        body = shape["fragment"]
        tables = _fragment_tables(body.get("sourceTable"), body.get("spec")) if isinstance(body, dict) else None
    elif "sparql" in shape:
        return isinstance(shape["sparql"], dict) and not graph_source_restricted(
            str(shape["sparql"].get("dataSourceId", "")), profile
        )
    elif "aggregate" in shape:
        return _aggregate_readable(shape["aggregate"], grant)
    return tables is not None and all(table_readable(t, None, profile) for t in tables)


class VisibleLookup(DataSourceLookup):
    """A source catalog as the caller's table and column grant shows it: what it does not show is absent."""

    def __init__(self, inner: DataSourceLookup, profile: dict[str, Any]) -> None:
        """Read ``inner`` through ``profile`` (``tableAllowlist``, ``columnDenylist``)."""
        self._inner = inner
        self._profile = profile

    def _visible(self, table: str) -> bool:
        if self._profile.get("tableAllowlist") is None:
            return True
        return bool(_firewall().tables_visible_to([table], self._profile))

    def data_source_exists(self, data_source_id: str) -> bool:
        """As the catalog says: the source itself is not a table."""
        return self._inner.data_source_exists(data_source_id)

    def catalog_available(self, data_source_id: str) -> bool:
        """As the catalog says."""
        return self._inner.catalog_available(data_source_id)

    def table_exists(self, data_source_id: str, table_name: str) -> bool:
        """Only a table the grant shows exists."""
        return self._visible(table_name) and self._inner.table_exists(data_source_id, table_name)

    def known_tables(self, data_source_id: str) -> set[str]:
        """The catalog's tables the grant shows."""
        return {t for t in self._inner.known_tables(data_source_id) if self._visible(t)}

    def get_table_columns(self, data_source_id: str, table_name: str) -> list[ColumnMetadata] | None:
        """A shown table's columns, without the ones the grant denies; None for a table it does not show."""
        if not self._visible(table_name):
            return None
        columns = self._inner.get_table_columns(data_source_id, table_name)
        denied = _denied_columns(table_name, self._profile)
        if columns is None or denied is None:
            return None
        return [c for c in columns if c.name.lower() not in denied]

    def get_primary_key(self, data_source_id: str, table_name: str) -> list[str] | None:
        """A shown table's primary key."""
        return self._inner.get_primary_key(data_source_id, table_name) if self._visible(table_name) else None

    def table_rejection_reason(self, data_source_id: str, table_name: str) -> str | None:
        """Why a shown table was rejected; a table the grant does not show has no reason but absence."""
        return self._inner.table_rejection_reason(data_source_id, table_name) if self._visible(table_name) else None


def visible_lookup(lookup: DataSourceLookup | None, profile: dict[str, Any] | None) -> DataSourceLookup | None:
    """``lookup`` as the caller's table and column grant shows it; unchanged when no grant restricts them."""
    return lookup if lookup is None or not profile else VisibleLookup(lookup, profile)


@dataclass(frozen=True)
class DataGrant:
    """The caller's table and column grant over one namespace's catalog; no profile reads everything."""

    catalog: Catalog
    namespace: str
    profile: dict[str, Any] | None

    def _dataset_readable(self, dataset: Dataset, fields: Iterable[str] = ()) -> bool:
        if dataset.source.table is None:
            return not graph_source_restricted(dataset.source.data_source_id, self.profile)
        columns = [found.column or found.name for name in fields if (found := dataset.field(name)) is not None]
        return table_readable(dataset.source.table, columns, self.profile)

    def dataset_readable(self, dataset: Dataset) -> bool:
        """The dataset's table (or graph source) is one the caller may read."""
        return not self.profile or self._dataset_readable(dataset)

    def dataset_listable(self, dataset: Dataset) -> bool:
        """The dataset's table (or graph source) and every column of its primary key are ones the caller may read.

        A dataset whose key the caller may not read is not listed at all: its ``primaryKey`` and key field would name
        the denied column, and Tier 1 cannot compose over a dataset without its key.
        """
        return not self.profile or self._dataset_readable(dataset, dataset.primary_key)

    def relationship_readable(self, relationship: Relationship) -> bool:
        """Every column a relationship joins on, at both ends, is one the caller may read."""
        if not self.profile:
            return True
        ends = (
            (relationship.from_dataset, relationship.from_columns),
            (relationship.to_dataset, relationship.to_columns),
        )
        return all(self.field_readable(f"{dataset}.{column}") for dataset, columns in ends for column in columns)

    def field_readable(self, ref: str) -> bool:
        """A ``dataset.field`` reference the caller may read."""
        try:
            dataset, found = self.catalog.resolve_field(self.namespace, ref)
        except ModelError:
            return False
        return self._dataset_readable(dataset, [found.name])

    def _class_datasets(self, class_iri: str) -> list[Dataset]:
        return [d for d in self.catalog.datasets(self.namespace) if d.source.graph_class == class_iri]

    def _anchors_readable(self, datasets: list[Dataset], fields: Iterable[str] = ()) -> bool:
        if not datasets:  # a graph class no dataset binds: no source id the grant could name
            return not graph_source_restricted("", self.profile)
        return all(self._dataset_readable(d, fields) for d in datasets)

    def entity_readable(self, entity: Entity) -> bool:
        """The entity's identity dataset (its key) or its graph class's datasets are readable."""
        if not self.profile:
            return True
        identity = entity.identity
        if isinstance(identity, RdfIriIdentity):
            return self._anchors_readable(self._class_datasets(identity.class_iri))
        try:
            dataset = self.catalog.get_dataset(self.namespace, identity.dataset)
        except ModelError:
            return False
        return self._dataset_readable(dataset, identity.key)

    def segment_readable(self, segment: Segment) -> bool:
        """The segment's dataset, and every field its body compares, are readable."""
        if not self.profile:
            return True
        scope = segment.scope
        try:
            if scope.dataset is not None:
                datasets = [self.catalog.get_dataset(self.namespace, scope.dataset)]
            else:
                identity = self.catalog.get_entity(self.namespace, scope.entity_id or "").identity
                datasets = (
                    self._class_datasets(identity.class_iri)
                    if isinstance(identity, RdfIriIdentity)
                    else [self.catalog.get_dataset(self.namespace, identity.dataset)]
                )
        except ModelError:
            return False
        return self._anchors_readable(datasets, body_fields(segment.body))

    def metric_readable(self, metric: Metric) -> bool:
        """The metric's measure, the fields it may split or filter by, and the segments it filters on are readable."""
        if not self.profile:
            return True
        if not self._measure_readable(metric):
            return False
        refs = [*metric.allowed_dimensions, *metric.allowed_filters, *filter(None, [metric.time_dimension])]
        if not all(self.field_readable(ref) for ref in refs):
            return False
        return all(self._segment_id_readable(f.segment_id) for f in metric.filters)

    def _measure_readable(self, metric: Metric) -> bool:
        measure = metric.measure
        if isinstance(measure, AggMeasure):
            return self.field_readable(measure.field)
        if isinstance(measure, SparqlStatementMeasure):
            return not graph_source_restricted(measure.data_source_id, self.profile)
        if isinstance(measure, SqlStatementMeasure):
            tables = _sql_tables(
                measure.source_table, [{"dialect": d, "expression": sql} for d, sql in measure.dialects]
            )
        else:
            tables = _fragment_tables(measure.source_table, measure.spec, stored=True)
        return tables is not None and all(table_readable(table, None, self.profile) for table in tables)

    def _segment_id_readable(self, segment_id: str) -> bool:
        try:
            return self.segment_readable(self.catalog.get_segment(self.namespace, segment_id))
        except ModelError:
            return False

    def entity_dimensions(self, entity: Entity) -> list[str]:
        """The entity's dimensions the caller may read."""
        return [d for d in entity.dimensions if not self.profile or self.field_readable(d)]
