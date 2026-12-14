# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One metric model, read from every store.

A metric whose body is one carrier reads as one shape: its name, its metadata, an explicit ``kind`` and exactly one
body. A governed aggregate metric (a measure over a dataset's field, with its segments) is not one carrier and has no
view in this release: ``from_governed_metric`` refuses it with ``ModelViewError``.

- ``kind: fragment`` with a ``fragment``: an entity, conditions (parameters, presets and ``where`` comparisons) and
  measures, plus an engine part, ``body.sql`` (table, key, joins, columns) or ``body.sparql`` (class, member
  variable, triple patterns). An empty ``measures`` is the member count.
- ``kind: raw`` with a ``raw`` body: SQL dialect statements or one SPARQL ``SELECT`` text, run as written.

The model is a view: nothing is stored in it and no stored record is rewritten. A metric-store metric reads from its
record (a fragment one is ``fragment``, any other ``raw``: the kind is computed on read), a governed segment reads
from its document and its entity's, and a governed metric from its one-carrier measure (``sqlStatement`` and
``sparqlStatement`` are raw, ``fragment`` is fragment). Each ``from_*`` has an exact inverse, ``to_*``, which gives
back the store's own canonical form, so the mapping is total and reversible: a stored fragment's
``omit_when_negated``, ``time_window`` parameters, non-IRI entity classes and ``one_to_many`` joins all have a place.

The shared core is the same for both engines: parameters, presets, comparisons and measures have the same members,
with operators and aggregates in upper case. A comparison's ``term`` is a column in a SQL body and a ``?variable``
in a SPARQL one.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

AGGREGATE = "aggregate"
FRAGMENT = "fragment"
RAW = "raw"
KINDS = (AGGREGATE, FRAGMENT, RAW)
"""The ``kind`` values ``metric_reader`` answers; this model reads ``fragment`` and ``raw`` (aggregates have none)."""

_RECORD_METADATA = (
    ("description", "description"),
    ("label", "label"),  # display-only; nothing matches or resolves on it
    ("unit", "unit"),
    ("return_type", "returnType"),
    ("default_time_grain", "defaultTimeGrain"),
    ("ai_context", "aiContext"),
    ("defined_by", "definedBy"),
    ("effective_from", "effectiveFrom"),
)
_PARAMETER_OPTIONAL: tuple[tuple[str, str, Any], ...] = (  # storage key, view key, the "not set" value
    ("minimum", "minimum", None),
    ("maximum", "maximum", None),
    ("allowed_values", "allowedValues", []),
    ("entity_class", "entityClass", ""),
    ("omit_when_negated", "omitWhenNegated", False),
)
_SEGMENT_METADATA = ("description", "governance")


class ModelViewError(ValueError):
    """A stored record the one model can't show without losing part of it."""


# -- the shared core: parameters, comparisons, joins, measures (SQL storage form) ------------------------------------


def _parameter_view(p: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"name": p["name"], "type": p["type"]}
    if "default" in p and p["default"] is not None:
        out["default"] = p["default"]
    out.update({view: p[stored] for stored, view, unset in _PARAMETER_OPTIONAL if p.get(stored, unset) != unset})
    return out


def _parameter_record(p: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"name": p["name"], "type": p["type"]}
    if "default" in p:
        out["default"] = p["default"]
    out.update({stored: p.get(view, unset) for stored, view, unset in _PARAMETER_OPTIONAL})
    return out


def _where_view(f: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"term": f["column"], "op": str(f["op"]).upper()}
    out.update({k: f[k] for k in ("param", "value") if f.get(k) is not None})
    return out


def _where_record(w: Mapping[str, Any]) -> dict[str, Any]:
    return {"column": w["term"], "op": str(w["op"]).lower(), "param": w.get("param"), "value": w.get("value")}


def _join(j: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "table": j["table"],
        "alias": j["alias"],
        "on": [dict(o) for o in j["on"]],
        "relationship": j["relationship"],
    }


def _measure_view(m: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"name": m["name"], "agg": str(m["agg"]).upper()}
    if m.get("column"):
        out["column"] = m["column"]
    if m.get("parameters"):
        out["parameters"] = [_parameter_view(p) for p in m["parameters"]]
    if m.get("filters"):
        out["where"] = [_where_view(f) for f in m["filters"]]
    if m.get("joins"):
        out["sql"] = {"joins": [_join(j) for j in m["joins"]]}
    return out


def _measure_record(m: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": m["name"],
        "agg": str(m["agg"]).lower(),
        "joins": [_join(j) for j in m.get("sql", {}).get("joins", [])],
        "column": m.get("column", ""),
        "parameters": [_parameter_record(p) for p in m.get("parameters", [])],
        "filters": [_where_record(w) for w in m.get("where", [])],
    }


# -- a SQL fragment (a metric-store fragment metric) -------------------------------------------------------------------


def fragment_view(spec: Mapping[str, Any], data_source_id: str, source_table: str) -> dict[str, Any]:
    """The aggregate body of a stored FragmentSpec (its storage dict) on ``source_table`` of ``data_source_id``."""
    return {
        "entity": {
            "name": source_table,
            "dimensions": list(spec.get("dimensions", {})),
            "matching": {"subject": list(spec.get("subject", [])), "numeric": list(spec.get("numeric", []))},
        },
        "conditions": {
            "parameters": [_parameter_view(p) for p in spec.get("parameters", [])],
            "presets": {phrase: dict(bound) for phrase, bound in spec.get("presets", {}).items()},
            "where": [_where_view(f) for f in spec.get("filters", [])],
        },
        "measures": [_measure_view(m) for m in spec.get("measures", [])],
        "body": {
            "sql": {
                "dataSourceId": data_source_id,
                "table": source_table,
                "key": spec["member_key"],
                "joins": [_join(j) for j in spec.get("joins", [])],
                "columns": dict(spec.get("dimensions", {})),
                "dimensionJoins": {name: _join(j) for name, j in spec.get("dimension_joins", {}).items()},
            }
        },
    }


def fragment_record(fragment: Mapping[str, Any]) -> tuple[dict[str, Any], str, str]:
    """The inverse of :func:`fragment_view`: the FragmentSpec storage dict, its source id and its table."""
    sql = fragment["body"]["sql"]
    conditions, entity = fragment["conditions"], fragment["entity"]
    spec = {
        "member_key": sql["key"],
        "joins": [_join(j) for j in sql["joins"]],
        "filters": [_where_record(w) for w in conditions["where"]],
        "parameters": [_parameter_record(p) for p in conditions["parameters"]],
        "presets": {phrase: dict(bound) for phrase, bound in conditions["presets"].items()},
        "dimensions": {name: sql["columns"][name] for name in entity["dimensions"]},
        "dimension_joins": {name: _join(j) for name, j in sql["dimensionJoins"].items()},
        "subject": list(entity["matching"]["subject"]),
        "numeric": list(entity["matching"]["numeric"]),
        "measures": [_measure_record(m) for m in fragment["measures"]],
    }
    return spec, sql["dataSourceId"], sql["table"]


# -- a metric-store record ---------------------------------------------------------------------------------------------


def record_kind(record: Mapping[str, Any]) -> str:
    """The kind of a metric-store record, computed on read: a fragment metric is fragment, any other raw."""
    return FRAGMENT if record.get("fragment") is not None else RAW


def from_metric_store(record: Mapping[str, Any]) -> dict[str, Any]:
    """The model of one metric-store record (``MetricDefinition``'s fields, the fragment as its storage dict)."""
    view: dict[str, Any] = {"name": record["name"], "kind": record_kind(record)}
    view.update({key: record[field] for field, key in _RECORD_METADATA if record.get(field) is not None})
    if record.get("ontology_concepts"):
        view["ontologyConcepts"] = list(record["ontology_concepts"])
    if record.get("query_backend") == "SPARQL":  # a record without it, or SQL, is a SQL metric: the view says nothing
        view["queryBackend"] = "SPARQL"
    if view["kind"] == RAW:
        view["raw"] = {
            "sql": {
                "dataSourceId": record["data_source_id"],
                "table": record["source_table"],
                "dialects": [dict(d) for d in record["expression_dialects"]],
            }
        }
        return view
    if record.get("expression_dialects"):
        raise ModelViewError(f"metric {record['name']!r} stores both a fragment and dialect statements")
    view["fragment"] = fragment_view(record["fragment"], record["data_source_id"], record["source_table"])
    return view


def to_metric_store(view: Mapping[str, Any]) -> dict[str, Any]:
    """The inverse of :func:`from_metric_store`: the record, every field present as ``MetricDefinition`` has it."""
    record: dict[str, Any] = {"name": view["name"]}
    record.update({field: view.get(key) for field, key in _RECORD_METADATA})
    record["ontology_concepts"] = list(view.get("ontologyConcepts", []))
    record["query_backend"] = view.get("queryBackend", "SQL")
    if view["kind"] == RAW:
        sql = view["raw"]["sql"]
        dialects, source, table, fragment = [dict(d) for d in sql["dialects"]], sql["dataSourceId"], sql["table"], None
    else:
        fragment, source, table = fragment_record(view["fragment"])
        dialects = []
    return {**record, "expression_dialects": dialects, "data_source_id": source, "source_table": table,
            "fragment": fragment}  # fmt: skip


# -- a governed segment (SPARQL, or SQL over a dataset) ----------------------------------------------------------------


def _sparql_where_view(f: Mapping[str, Any]) -> dict[str, Any]:
    value = f["value"]
    out: dict[str, Any] = {"term": f"?{f['var']}", "op": f["op"]}
    return {**out, "param": value["param"]} if set(value) == {"param"} else {**out, "value": dict(value)}


def _sparql_where_record(w: Mapping[str, Any]) -> dict[str, Any]:
    term = str(w["term"])
    if not term.startswith("?"):
        raise ModelViewError(f"a SPARQL comparison's term is a ?variable, not {term!r}")
    value = {"param": w["param"]} if "param" in w else dict(w["value"])
    return {"var": term[1:], "op": w["op"], "value": value}


def _sql_where_view(c: Mapping[str, Any]) -> dict[str, Any]:
    value = c["value"]
    out: dict[str, Any] = {"term": c["field"], "op": c["op"]}
    return {**out, "param": value["param"]} if set(value) == {"param"} else {**out, "value": dict(value)}


def _sql_where_record(w: Mapping[str, Any]) -> dict[str, Any]:
    value = {"param": w["param"]} if "param" in w else dict(w["value"])
    return {"field": w["term"], "op": w["op"], "value": value}


def _dimension_names(refs: list[str]) -> list[str]:
    """Each entity dimension's name in the view: its field name, or the whole reference when two field names clash."""
    short = [ref.partition(".")[2] or ref for ref in refs]
    return short if len(set(short)) == len(short) else list(refs)


def _entity_view(entity_id: str | None, entity: Mapping[str, Any] | None, dataset: str | None) -> dict[str, Any]:
    scoped: dict[str, Any] = {"id": entity_id} if entity_id is not None else {"dataset": dataset}
    if entity is None:
        return scoped
    return {
        **scoped,
        "name": entity["name"],
        "dimensions": _dimension_names(list(entity["dimensions"])),
        "matching": {"subject": list(entity["matching"]["subject"]), "numeric": list(entity["matching"]["numeric"])},
    }


def _identity_view(entity: Mapping[str, Any]) -> dict[str, Any]:
    """The entity's identity and dimension columns, for the engine part: RDF_IRI by class, SQL_KEY by dataset key."""
    identity, refs = entity["identity"], list(entity["dimensions"])
    if identity["kind"] == "SQL_KEY":
        out: dict[str, Any] = {"entityDataset": identity["dataset"], "key": list(identity["key"])}
    else:
        out = {"class": identity["class"], "identityVariable": identity["memberVariable"]}
    return {**out, "columns": dict(zip(_dimension_names(refs), refs, strict=True))}


def _segment_body_view(segment: Mapping[str, Any], entity: Mapping[str, Any] | None) -> dict[str, Any]:
    body = segment["body"]
    if "sparql" in body:
        tree = body["sparql"]
        out: dict[str, Any] = {
            "languageVersion": tree["languageVersion"],
            "memberVariable": tree["memberVariable"],
            "patterns": [dict(t) for t in tree["pattern"]],
        }
    else:
        out = {"dataset": segment["scope"]["dataset"]} if "dataset" in segment["scope"] else {}
        if "dialect" in body["sql"]:
            out["dialect"] = body["sql"]["dialect"]
    if entity is not None:
        out.update(_identity_view(entity))
    return {"sparql" if "sparql" in body else "sql": out}


def _segment_where(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    if "sparql" in body:
        return [_sparql_where_view(f) for f in body["sparql"].get("filters", [])]
    return [_sql_where_view(c) for c in body["sql"]["predicate"]["all"]]


def from_segment(
    segment: Mapping[str, Any], entity: Mapping[str, Any] | None = None, entity_id: str | None = None
) -> dict[str, Any]:
    """The model of a governed segment's stored document: an aggregate whose measure is its member count.

    ``entity`` is the stored document of the entity the segment is scoped to (``scope.entityId``), when known.
    """
    scope = segment["scope"]
    view: dict[str, Any] = {"name": segment["name"], "kind": FRAGMENT}
    view.update({k: segment[k] for k in _SEGMENT_METADATA if k in segment})
    fragment: dict[str, Any] = {
        "entity": _entity_view(scope.get("entityId", entity_id), entity, scope.get("dataset")),
        "conditions": {
            "parameters": [dict(p) for p in segment.get("parameters", [])],
            "presets": {phrase: dict(bound) for phrase, bound in segment.get("presets", {}).items()},
            "where": _segment_where(segment["body"]),
        },
        "measures": [],
        "body": _segment_body_view(segment, entity),
    }
    if "absence" in segment:
        fragment["absence"] = segment["absence"]
    view["fragment"] = fragment
    return view


def _segment_body_record(fragment: Mapping[str, Any]) -> dict[str, Any]:
    body, where = fragment["body"], fragment["conditions"]["where"]
    if "sparql" in body:
        tree = body["sparql"]
        out: dict[str, Any] = {
            "languageVersion": tree["languageVersion"],
            "memberVariable": tree["memberVariable"],
            "pattern": [dict(t) for t in tree["patterns"]],
        }
        if where:
            out["filters"] = [_sparql_where_record(w) for w in where]
        return {"sparql": out}
    sql: dict[str, Any] = {"predicate": {"all": [_sql_where_record(w) for w in where]}}
    if "dialect" in body["sql"]:
        sql["dialect"] = body["sql"]["dialect"]
    return {"sql": sql}


def _entity_record(fragment: Mapping[str, Any]) -> dict[str, Any] | None:
    entity = fragment["entity"]
    if "name" not in entity:
        return None
    (part,) = fragment["body"].values()
    if "class" in part:
        identity = {"kind": "RDF_IRI", "class": part["class"], "memberVariable": part["identityVariable"]}
    else:
        identity = {"kind": "SQL_KEY", "dataset": part["entityDataset"], "key": list(part["key"])}
    return {
        "name": entity["name"],
        "identity": identity,
        "dimensions": [part["columns"][d] for d in entity["dimensions"]],
        "matching": {"subject": list(entity["matching"]["subject"]), "numeric": list(entity["matching"]["numeric"])},
    }


def to_segment(view: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The inverse of :func:`from_segment`: the segment's stored document, and its entity's when the view has it."""
    fragment = view["fragment"]
    entity = fragment["entity"]
    scope = {"entityId": entity["id"]} if "id" in entity else {"dataset": fragment["body"]["sql"]["dataset"]}
    segment: dict[str, Any] = {
        "name": view["name"],
        "scope": scope,
        "parameters": [dict(p) for p in fragment["conditions"]["parameters"]],
        "presets": {phrase: dict(bound) for phrase, bound in fragment["conditions"]["presets"].items()},
        "body": _segment_body_record(fragment),
    }
    if "absence" in fragment:
        segment["absence"] = fragment["absence"]
    segment.update({k: view[k] for k in _SEGMENT_METADATA if k in view})
    return segment, _entity_record(fragment)


# -- a governed metric held in one carrier (sqlStatement, sparqlStatement or fragment) ---------------------------------


def _raw_sql_view(statement: Mapping[str, Any]) -> dict[str, Any]:
    order = statement.get("dialectOrder") or sorted(statement["dialects"])
    dialects = [{"dialect": d, "expression": statement["dialects"][d]} for d in order]
    return {"sql": {"dataSourceId": statement["dataSourceId"], "table": statement["sourceTable"], "dialects": dialects}}


def _raw_sql_record(sql: Mapping[str, Any]) -> dict[str, Any]:
    order = [d["dialect"] for d in sql["dialects"]]
    statement: dict[str, Any] = {"dialects": {d["dialect"]: d["expression"] for d in sql["dialects"]}}
    if order != sorted(order):
        statement["dialectOrder"] = order
    return {"sqlStatement": {**statement, "sourceTable": sql["table"], "dataSourceId": sql["dataSourceId"]}}


def _governed_body(measure: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
    if "sqlStatement" in measure:
        return RAW, "raw", _raw_sql_view(measure["sqlStatement"])
    if "sparqlStatement" in measure:
        return RAW, "raw", {"sparql": dict(measure["sparqlStatement"])}
    if "fragment" in measure:
        held = measure["fragment"]
        return FRAGMENT, "fragment", fragment_view(held["spec"], held["dataSourceId"], held["sourceTable"])
    raise ModelViewError(f"a measure {sorted(measure)} reads with its dataset and segments, not as one carrier")


def from_governed_metric(document: Mapping[str, Any]) -> dict[str, Any]:
    """The model of a governed metric's stored document whose measure is one carrier; every other member is kept."""
    kind, key, body = _governed_body(document["measure"])
    rest = {k: v for k, v in document.items() if k not in ("name", "measure")}
    return {"name": document["name"], "kind": kind, **rest, key: body}


def to_governed_metric(view: Mapping[str, Any]) -> dict[str, Any]:
    """The inverse of :func:`from_governed_metric`: the canonical stored document."""
    rest = {k: v for k, v in view.items() if k not in ("name", "kind", "raw", "fragment")}
    if view["kind"] == FRAGMENT:
        spec, source, table = fragment_record(view["fragment"])
        measure: dict[str, Any] = {"fragment": {"spec": spec, "sourceTable": table, "dataSourceId": source}}
    elif "sparql" in view["raw"]:
        measure = {"sparqlStatement": dict(view["raw"]["sparql"])}
    else:
        measure = _raw_sql_record(view["raw"]["sql"])
    return {"name": view["name"], "measure": measure, **rest}
