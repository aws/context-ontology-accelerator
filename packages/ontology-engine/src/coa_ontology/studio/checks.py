# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checks of a designer draft: instant structural checks, the structured-query check and data comparison.

``instant_checks`` reads the draft's TBox alone, so it is cheap enough to run for every revision.
``structured_check`` reads the draft's TBox and mapping: what structured queries (Ontop and NL-to-SQL)
cannot answer, and the table and column names they keep using; ``removed_mapped`` lists the mapped
terms of the version the draft was built on that the draft deletes.
``data_checks`` compares the draft with what exists outside it: the source catalog, for the tables
and columns the mapping reads (as the version publish checks them), and the governed metrics. Each
data section is best effort: a dependency that fails fills only that section's ``error``, with a
fixed message, and ``errorCode``, its code; the details go to the log. A finding's
``message`` is English; ``messageCode`` and ``messageParams`` give the same sentence as a code of
``messages.ENGLISH`` and its parameters, which the web app writes in the user's language.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from itertools import chain
from typing import Any

from rdflib import OWL, RDF, RDFS, Graph, URIRef
from rdflib.namespace import SH, SKOS
from rdflib.term import Node

from coa_ontology import governed_visibility, rules_store
from coa_ontology.catalog.ingest import _mapped_predicates_from_r2rml, schema_subjects
from coa_ontology.datasource_ids import bare_datasource_id
from coa_ontology.studio import draft as store
from coa_ontology.studio import iris, ops
from coa_ontology.studio.iris import IriError, IriScheme, iri_tail, norm
from coa_ontology.studio.messages import Message, english, message
from coa_ontology.studio.ops import (
    CLASS,
    DATATYPE_PROPERTY,
    OBJECT_PROPERTY,
    RR,
    Draft,
    answered_classes,
    kind_of,
    label_of,
    mapped_classes,
)
from coa_ontology.versions import catalog_gaps, snapshot, storage
from coa_ontology.versions import deploy as version_deploy
from coa_ontology.versions import publish as version_publish

_log = logging.getLogger("studio.checks")
MAX_FINDINGS = 200
ERROR, WARNING, INFO = "error", "warning", "info"
_SEVERITY_ORDER = {ERROR: 0, WARNING: 1, INFO: 2}
_DUPLICATE_LABEL = {
    CLASS: "DUPLICATE_CLASS_LABEL",
    OBJECT_PROPERTY: "DUPLICATE_RELATIONSHIP_LABEL",
    DATATYPE_PROPERTY: "DUPLICATE_ATTRIBUTE_LABEL",
}
TABLES_ERROR = "The source catalog could not be read."
METRICS_ERROR = "Breaking metrics could not be checked; the graph database may be unreachable."
BASE_MAPPING_ERROR = "The table mappings of the version the draft was built on could not be read."
RULES_ERROR = "The rules could not be checked."
# The model's bounds: ``StudioStructuredTermList`` and ``StudioStructuredTerm.tables``.
MAX_STRUCTURED_TERMS = 100
MAX_TERM_TABLES = 20


def _finding(code: str, severity: str, text: Message, iris_: Iterable[Node]) -> dict[str, Any]:
    """A finding of kind ``code``; ``text`` is its sentence, which ``message`` gives in English."""
    return {
        "code": code,
        "severity": severity,
        "message": english(text),
        "messageCode": text["code"],
        "messageParams": text["params"],
        "iris": sorted({str(i) for i in iris_}),
    }


def _name(g: Graph, term: Node) -> str:
    return label_of(g, term) if kind_of(g, term) is not None else (iri_tail(str(term)) or str(term))


def _is_datatype(term: URIRef) -> bool:
    try:
        iris.datatype_iri(str(term))
    except IriError:
        return False
    return True


def _axis_findings(g: Graph, scheme: IriScheme, props: Iterable[URIRef]) -> list[dict[str, Any]]:
    """Domains and ranges that name no class of the draft, and datatype ranges that are no datatype."""
    out: list[dict[str, Any]] = []
    for p in sorted(props, key=str):
        kind = kind_of(g, p)
        for d in sorted((x for x in g.objects(p, RDFS.domain) if isinstance(x, URIRef)), key=str):
            if kind_of(g, d) != CLASS:
                severity = ERROR if scheme.in_space(str(d)) else WARNING
                text = message("DANGLING_DOMAIN", property=_name(g, p), domain=_name(g, d))
                out.append(_finding("DANGLING_DOMAIN", severity, text, [p, d]))
        for r in sorted((x for x in g.objects(p, RDFS.range) if isinstance(x, URIRef)), key=str):
            if kind == OBJECT_PROPERTY and kind_of(g, r) != CLASS:
                severity = ERROR if scheme.in_space(str(r)) else WARNING
                text = message("DANGLING_RANGE", property=_name(g, p), range=_name(g, r))
                out.append(_finding("DANGLING_RANGE", severity, text, [p, r]))
            elif kind == DATATYPE_PROPERTY and not _is_datatype(r):
                if kind_of(g, r) == CLASS:
                    text = message("DATATYPE_RANGE_NOT_DATATYPE", property=_name(g, p), range=_name(g, r))
                    out.append(_finding("DATATYPE_RANGE_NOT_DATATYPE", ERROR, text, [p, r]))
                else:
                    text = message("UNKNOWN_DATATYPE_RANGE", property=_name(g, p), range=r)
                    out.append(_finding("DANGLING_RANGE", ERROR, text, [p, r]))
    return out


def _cycles(g: Graph, classes: set[URIRef]) -> list[list[URIRef]]:
    """Every ``rdfs:subClassOf`` cycle among the named classes (Tarjan's strongly connected components)."""
    edges: dict[URIRef, list[URIRef]] = {
        c: sorted({p for p in g.objects(c, RDFS.subClassOf) if isinstance(p, URIRef) and p in classes}, key=str)
        for c in classes
    }
    index: dict[URIRef, int] = {}
    low: dict[URIRef, int] = {}
    stack: list[URIRef] = []
    on_stack: set[URIRef] = set()
    found: list[list[URIRef]] = []
    counter = 0
    for root in sorted(classes, key=str):
        if root in index:
            continue
        # Iterative DFS: a deep taxonomy must not hit the recursion limit.
        work: list[tuple[URIRef, int]] = [(root, 0)]
        while work:
            node, i = work.pop()
            if i == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)
            if i < len(edges[node]):
                work.append((node, i + 1))
                nxt = edges[node][i]
                if nxt not in index:
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                continue
            if low[node] == index[node]:
                component = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    component.append(w)
                    if w == node:
                        break
                if len(component) > 1 or node in edges[node]:
                    found.append(sorted(component, key=str))
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return found


def _has_label(g: Graph, term: URIRef) -> bool:
    return any(True for p in (RDFS.label, SKOS.prefLabel) for _ in g.objects(term, p))


def instant_checks(d: Draft, scheme: IriScheme) -> dict[str, Any]:
    """The structural findings of a draft, worst first, at most ``MAX_FINDINGS``; ``counts`` counts them all."""
    g = d.tbox
    classes, obj_props, dt_props = schema_subjects(g)
    own_classes = {c for c in classes if kind_of(g, c) == CLASS}
    props = {p for p in obj_props | dt_props if kind_of(g, p) in (OBJECT_PROPERTY, DATATYPE_PROPERTY)}
    findings = _axis_findings(g, scheme, props)
    for cycle in _cycles(g, own_classes):
        names = " -> ".join(_name(g, c) for c in cycle)
        findings.append(_finding("SUBCLASS_CYCLE", ERROR, message("SUBCLASS_CYCLE", classes=names), cycle))
    terms = sorted(own_classes | props, key=str)
    for t in terms:
        if scheme.in_space(str(t)) and not _has_label(g, t):
            text = message("MISSING_LABEL", term=iri_tail(str(t)) or t)
            findings.append(_finding("MISSING_LABEL", WARNING, text, [t]))
    groups: dict[tuple[str, str], list[URIRef]] = {}
    for t in terms:
        if _has_label(g, t):
            groups.setdefault((kind_of(g, t) or "", norm(label_of(g, t))), []).append(t)
    for (kind, _), same in sorted(groups.items()):
        if len(same) > 1:
            code = _DUPLICATE_LABEL.get(kind, "DUPLICATE_TERM_LABEL")
            text = message(code, count=len(same), label=label_of(g, same[0]))
            findings.append(_finding("DUPLICATE_LABEL", WARNING, text, same))
    used = {o for p in props for axis in (RDFS.domain, RDFS.range) for o in g.objects(p, axis)}
    for c in sorted(own_classes, key=str):
        linked = (
            c in used
            or any(p in own_classes for p in g.objects(c, RDFS.subClassOf))
            or any(s in own_classes for s in g.subjects(RDFS.subClassOf, c))
            or (c, OWL.equivalentClass, None) in g
        )
        if scheme.in_space(str(c)) and not linked:
            findings.append(_finding("ISOLATED_CLASS", INFO, message("ISOLATED_CLASS", term=_name(g, c)), [c]))
    findings.sort(key=lambda f: (_SEVERITY_ORDER[f["severity"]], f["code"], f["iris"]))
    counts = {s: sum(1 for f in findings if f["severity"] == s) for s in (ERROR, WARNING, INFO)}
    return {"findings": findings[:MAX_FINDINGS], "counts": counts, "truncated": len(findings) > MAX_FINDINGS}


# ── Structured queries ──────────────────────────────────────────────────────


def _group(terms: list[dict[str, Any]]) -> dict[str, Any]:
    """Terms sorted by label then IRI, at most ``MAX_STRUCTURED_TERMS`` of them; ``count`` counts them all."""
    terms.sort(key=lambda t: (t["label"].casefold(), t["label"], t["iri"]))
    return {"count": len(terms), "terms": terms[:MAX_STRUCTURED_TERMS]}


def _mapped_ends(g: Graph, p: URIRef, axis: URIRef, mapped: set[URIRef]) -> list[URIRef]:
    """The mapped classes among the ``axis`` (``rdfs:domain`` or ``rdfs:range``) of ``p``, sorted by IRI."""
    return sorted((x for x in g.objects(p, axis) if isinstance(x, URIRef) and x in mapped), key=str)


def _attribute_column(
    r2rml: Graph, p: URIRef, domains: list[URIRef], tables: dict[URIRef, set[ops.Table]]
) -> str | None:
    """The column NL-to-SQL names attribute ``p`` by: its ``rr:column`` in a mapped domain that reads one table."""
    for c in domains:
        if len(tables[c]) != 1:
            continue  # NL-to-SQL describes a class read from several tables by its labels
        maps = ops.triples_maps_of_class(r2rml, c)
        columns = sorted(
            ops.sql_name(column)
            for tmap, pom in ops.property_maps(r2rml, p)
            if tmap in maps
            for om in r2rml.objects(pom, RR.objectMap)
            for column in r2rml.objects(om, RR.column)
        )
        if columns:
            return columns[0]
    return None


def structured_check(d: Draft, *, base_maps_tables: bool, only: set[str] | None = None) -> dict[str, Any]:
    """What structured queries cannot answer in ``d``, and the mapped terms they know by another name.

    The definitions are the engine's (deploy marks the same terms): a class is mapped when it is the
    ``rr:class`` of a TriplesMap (:func:`mapped_classes`), a property when a PredicateObjectMap maps it
    (``ops.property_maps``), and a property is unmapped on a mapped class when it is not mapped and one
    of its domains is, or, for a relationship, one of its ranges (the NL-to-SQL foreign-key walk follows
    a relationship from both ends). Its ``domainIri`` is that mapped class: the first mapped domain by
    IRI, else the first mapped range. ``unmappedClasses`` leaves out a class that is not mapped but that
    a mapped class reaches by a forward ``rdfs:subClassOf|owl:equivalentClass`` path, or that itself
    states ``owl:equivalentClass`` to a mapped class (:func:`answered_classes`, serve's rule): structured
    queries answer it through that mapped class. A mapped class or attribute is listed in ``labelDiffers`` when its
    label is not the table or column name NL-to-SQL keeps writing; a class read from several tables (a
    table is a datasource and a qualified name, ``ops.map_tables``) is listed in ``multiTableClasses``
    instead.
    ``only`` keeps the terms whose IRI it holds (the accept preview passes the terms the diff adds or
    changes); ``mapsNoTable`` is about the whole draft: it maps no table, although the version it was
    built on (``base_maps_tables``) did. No I/O.
    """
    g, r2rml = d.tbox, d.r2rml
    classes, obj_props, dt_props = schema_subjects(g)
    mapped = mapped_classes(r2rml)
    answered = answered_classes(g, mapped)
    tables = {c: ops.class_tables(r2rml, c) for c in mapped}
    unmapped_classes: list[dict[str, Any]] = []
    unmapped_properties: list[dict[str, Any]] = []
    label_differs: list[dict[str, Any]] = []
    multi_table: list[dict[str, Any]] = []
    for c in classes:
        if kind_of(g, c) != CLASS or (only is not None and str(c) not in only):
            continue
        term = {"iri": str(c), "label": label_of(g, c)}
        if c not in mapped:
            if c not in answered:
                unmapped_classes.append(term)
        elif len(tables[c]) > 1:
            multi_table.append({**term, "tables": ops.table_names(tables[c])[:MAX_TERM_TABLES]})
        elif tables[c]:
            ((_, path),) = tables[c]
            if term["label"] != path[-1]:
                label_differs.append({**term, "physicalName": path[-1]})
    for p in obj_props | dt_props:
        kind = kind_of(g, p)
        if kind not in (OBJECT_PROPERTY, DATATYPE_PROPERTY) or (only is not None and str(p) not in only):
            continue
        domains = _mapped_ends(g, p, RDFS.domain, mapped)
        ends = domains or (_mapped_ends(g, p, RDFS.range, mapped) if kind == OBJECT_PROPERTY else [])
        if not ends:
            continue
        term = {"iri": str(p), "label": label_of(g, p)}
        if not ops.property_maps(r2rml, p):
            unmapped_properties.append({**term, "domainIri": str(ends[0])})
        elif kind == DATATYPE_PROPERTY:
            column = _attribute_column(r2rml, p, domains, tables)
            if column is not None and term["label"] != column:
                label_differs.append({**term, "physicalName": column})
    return {
        "unmappedClasses": _group(unmapped_classes),
        "unmappedProperties": _group(unmapped_properties),
        "labelDiffers": _group(label_differs),
        "multiTableClasses": _group(multi_table),
        "mapsNoTable": base_maps_tables and not mapped,
    }


def _pom_reads(r2rml: Graph, tmap: Node, pom: Node) -> tuple[frozenset[ops.Table], frozenset[tuple[Any, ...]]]:
    """What PredicateObjectMap ``pom`` of TriplesMap ``tmap`` reads, whatever property it maps.

    The tables ``tmap`` reads, and each object map's column, template or constant, or the tables of the
    TriplesMap it joins with and the join's columns. A map that is a blank node is another node in each
    parse of the mapping; what it reads stays the same.
    """
    reads: set[tuple[Any, ...]] = {(RR.constant, o) for o in r2rml.objects(pom, RR.object)}
    for om in r2rml.objects(pom, RR.objectMap):
        reads.update(
            (kind, value) for kind in (RR.column, RR.template, RR.constant) for value in r2rml.objects(om, kind)
        )
        for parent in r2rml.objects(om, RR.parentTriplesMap):
            joins = frozenset(
                (child, column)
                for condition in r2rml.objects(om, RR.joinCondition)
                for child in r2rml.objects(condition, RR.child)
                for column in r2rml.objects(condition, RR.parent)
            )
            reads.add((RR.parentTriplesMap, frozenset(ops.map_tables(r2rml, parent)), joins))
    return frozenset(ops.map_tables(r2rml, tmap)), frozenset(reads)


def deleted_mapped_terms(d: Draft, base_r2rml: Graph) -> tuple[list[URIRef], list[URIRef]]:
    """The classes and the properties that ``base_r2rml`` maps and ``d`` deletes, each sorted by IRI.

    A class is deleted when no class of ``d`` has its IRI, and ``d``'s mapping keeps none of the class's
    TriplesMaps and reads none of its tables: a rename or a merge moves the maps with the class, and a
    table the draft still reads is still answered. A property is deleted when no property of ``d`` has
    its IRI and ``d``'s mapping keeps none of the PredicateObjectMaps that mapped it, the same node or
    one that reads the same (:func:`_pom_reads`): a rename moves them too, and a map that is a blank
    node is another node once the draft is stored. Mapped means what deploy reads:
    :func:`mapped_classes`, and every property that a PredicateObjectMap names, also a predicate the
    base ontology does not declare (:func:`removed_mapped` leaves those out). No I/O.
    """
    classes, obj_props, dt_props = schema_subjects(d.tbox)
    properties = obj_props | dt_props
    kept = set(d.r2rml.subjects())
    read = {table for t in d.r2rml.subjects(RDF.type, RR.TriplesMap) for table in ops.map_tables(d.r2rml, t)}
    reads = {_pom_reads(d.r2rml, t, pom) for t, pom in d.r2rml.subject_objects(RR.predicateObjectMap)}
    removed_classes = [
        c
        for c in mapped_classes(base_r2rml)
        if c not in classes
        and not ops.triples_maps_of_class(base_r2rml, c) & kept
        and not ops.class_tables(base_r2rml, c) & read
    ]
    removed_properties = [
        p
        for p in map(URIRef, _mapped_predicates_from_r2rml(base_r2rml))
        if p not in properties
        and not any(
            pom in kept or _pom_reads(base_r2rml, t, pom) in reads for t, pom in ops.property_maps(base_r2rml, p)
        )
    ]
    return sorted(removed_classes, key=str), sorted(removed_properties, key=str)


def removed_mapped(base: Draft, classes: list[URIRef], properties: list[URIRef]) -> dict[str, Any]:
    """``removedMappedClasses`` and ``removedMappedProperties`` for what :func:`deleted_mapped_terms` found.

    Every term is described from ``base``, the version the draft was built on: its label; for a class
    the tables it was mapped from; for a property ``domainIri``, the first (by IRI) of the classes whose
    TriplesMaps mapped it, and ``physicalName`` when every one of its PredicateObjectMaps read the same
    single column (an attribute with one column). A predicate that ``base``'s ontology does not declare
    an attribute or relationship (``rdfs:label`` read from a column, say) is no term of the designer
    and is left out; its table is listed under its class when the class is deleted. No I/O.
    """
    g, r2rml = base.tbox, base.r2rml
    removed_classes = [
        {
            "iri": str(c),
            "label": label_of(g, c),
            "tables": ops.table_names(ops.class_tables(r2rml, c))[:MAX_TERM_TABLES],
        }
        for c in classes
    ]
    removed_properties: list[dict[str, Any]] = []
    for p in properties:
        if kind_of(g, p) not in ops.PROPERTY_KINDS:
            continue
        pairs = ops.property_maps(r2rml, p)
        term: dict[str, Any] = {"iri": str(p), "label": label_of(g, p)}
        domains = sorted(
            (
                c
                for tmap, _ in pairs
                for sm in r2rml.objects(tmap, RR.subjectMap)
                for c in r2rml.objects(sm, RR["class"])
            ),
            key=str,
        )
        if domains:
            term["domainIri"] = str(domains[0])
        columns = [
            {ops.sql_name(c) for om in r2rml.objects(pom, RR.objectMap) for c in r2rml.objects(om, RR.column)}
            for _, pom in pairs
        ]
        if columns and all(len(names) == 1 for names in columns) and len(set.union(*columns)) == 1:
            (term["physicalName"],) = columns[0]
        removed_properties.append(term)
    return {
        "removedMappedClasses": _group(removed_classes),
        "removedMappedProperties": _group(removed_properties),
    }


def _version_mapping(namespace: str, version: int | None) -> Graph:
    """The mapping of version ``version``; empty when there is no version yet or it maps nothing."""
    if version is None:
        return Graph()
    r2rml = storage.read_version_file(namespace, version, "mappings.r2rml")  # absent when it maps nothing
    return snapshot.parse_turtle(r2rml, what="R2RML") if r2rml else Graph()


def structured(
    namespace: str,
    state: store.StudioState,
    d: Draft,
    only: set[str] | None = None,
    base_tbox: Graph | None = None,
) -> dict[str, Any]:
    """:func:`structured_check` of ``d``, and :func:`removed_mapped` against the version it was built on.

    That version's mapping is read for ``mapsNoTable`` and the deletions, and its ontology, unless the
    caller passes it (``base_tbox``), only when the draft deletes a mapped term: their labels are only
    there. ``only`` limits the :func:`structured_check` groups, not the deletions, which a diff lists as
    removed. It also keeps the properties that version maps and ``d`` does not, which no diff of the
    ontology lists when only their mapping went (a re-induction that no longer reads a column), and,
    with ``base_tbox``, the classes that version answered and ``d`` does not (:func:`answered_classes`),
    which an edit to another term can leave unanswered (a mapped class no longer below its parent).
    ``error`` says that version could not be read: ``mapsNoTable`` is then false and nothing is listed
    as deleted.
    """
    error = None
    try:
        base_r2rml = _version_mapping(namespace, state.base_version)
        classes, properties = deleted_mapped_terms(d, base_r2rml)
        if (classes or properties) and base_tbox is None and state.base_version is not None:
            ontology = storage.require_version_file(namespace, state.base_version, "ontology.ttl")
            base_tbox = snapshot.parse_turtle(ontology, what="ontology")
    except Exception:  # noqa: BLE001 - the rest is read from the draft and still holds
        _log.warning("studio checks: the mapping of v%s could not be read", state.base_version, exc_info=True)
        base_r2rml, classes, properties, error = Graph(), [], [], BASE_MAPPING_ERROR
    base = Draft(base_tbox if base_tbox is not None else Graph(), base_r2rml)
    if only is not None:
        only = only | (_mapped_predicates_from_r2rml(base_r2rml) - _mapped_predicates_from_r2rml(d.r2rml))
    if only is not None and base_tbox is not None:
        was_answered = answered_classes(base_tbox, mapped_classes(base_r2rml))
        only = only | {str(c) for c in was_answered - answered_classes(d.tbox, mapped_classes(d.r2rml))}
    return {
        **structured_check(d, base_maps_tables=bool(mapped_classes(base_r2rml)), only=only),
        **removed_mapped(base, classes, properties),
        "error": error,
    }


# ── Data comparison ─────────────────────────────────────────────────────────


def _tables(namespace: str, item: dict[str, Any], state: store.StudioState, d: Draft, r2rml_nt: str) -> dict:
    """What the draft's mapping reads that the source catalog does not have (as the version publish checks it).

    ``missing`` are the tables, and ``missingColumns`` the columns of the other mapped tables
    (:mod:`coa_ontology.versions.catalog_gaps`).
    """
    if not r2rml_nt.strip():
        return {"checked": False, "missing": [], "missingColumns": []}
    metadata = item.get("metadata") or {}
    datasources = {bare_datasource_id(str(x)) for x in metadata.get("datasource_ids") or []}
    datasources |= version_publish._datasource_ids(d.r2rml)
    gaps = catalog_gaps.catalog_gaps(namespace, state.ontology_id, r2rml_nt, datasources)
    return {"checked": True, "missing": gaps.tables, "missingColumns": gaps.columns}


def _metrics(namespace: str, state: store.StudioState, d: Draft) -> dict:
    classes = {str(c) for c in schema_subjects(d.tbox)[0]}
    shown, hidden = governed_visibility.visible_metrics(
        version_deploy.find_breaking_metrics(namespace, state.ontology_id, classes)
    )
    return {"breaking": shown, **({"hidden": True} if hidden else {})}


# A section's ``errorCode`` for each of its fixed errors: the web app writes it in the user's language.
ERROR_CODES = {
    TABLES_ERROR: "TABLES_UNREADABLE",
    METRICS_ERROR: "METRICS_UNCHECKED",
    BASE_MAPPING_ERROR: "BASE_MAPPING_UNREADABLE",
    RULES_ERROR: "RULES_UNCHECKED",
}


def with_error_code(section: dict[str, Any]) -> dict[str, Any]:
    """``section`` (the structured check) with ``errorCode``, the code of its fixed ``error``, when it has one."""
    error = section.get("error")
    return {**section, "errorCode": ERROR_CODES[error]} if error else section


def _section(what: str, error: str, run: Any) -> dict[str, Any]:
    try:
        result: dict[str, Any] = run()
    except Exception:  # noqa: BLE001 - one dependency down must not hide the other checks
        _log.warning("studio checks: the %s section failed", what, exc_info=True)
        return {"error": error, "errorCode": ERROR_CODES[error]}
    return {**result, "error": None}


def data_checks(namespace: str, item: dict[str, Any], state: store.StudioState, rev: store.Revision) -> dict[str, Any]:
    """The draft compared with the source catalog and the governed metrics."""
    d = rev.draft
    return {
        "tables": _section("tables", TABLES_ERROR, lambda: _tables(namespace, item, state, d, rev.r2rml_nt)),
        "metrics": _section("metrics", METRICS_ERROR, lambda: _metrics(namespace, state, d)),
    }


# ── Governance rules ────────────────────────────────────────────────────────


def _rule_refs(rule: rules_store.Rule) -> tuple[set[URIRef], set[tuple[URIRef, URIRef]]]:
    """The classes and properties ``rule`` names, and each (property, datatype) it checks values against.

    Its own SHACL names them as ``sh:targetClass``, ``sh:targetSubjectsOf``, ``sh:targetObjectsOf``, ``sh:class``,
    ``sh:path`` and the properties a value is compared with (``sh:lessThan``, ``sh:lessThanOrEquals``, ``sh:equals``,
    ``sh:disjoint``), with ``sh:datatype``; a rule defined by its spec, as its class, ``property_path`` and the
    ``target_class``, ``other_property``, ``other_subject_path`` (the property a cross-node rule hops through) and
    ``xsd_type`` parameters. The SPARQL of a rule is not read.
    """
    names = {URIRef(rule.class_uri)} if rule.class_uri else set()
    if rule.turtle and rule.turtle.strip():
        g = Graph().parse(data=rule.turtle, format="turtle")
        targets = (SH.targetClass, SH.targetSubjectsOf, SH.targetObjectsOf, SH["class"], SH.path)
        compared = (SH.lessThan, SH.lessThanOrEquals, SH.equals, SH.disjoint)
        names |= {o for p in chain(targets, compared) for o in g.objects(None, p) if isinstance(o, URIRef)}
        paths = [(shape, path) for shape, path in g.subject_objects(SH.path) if isinstance(path, URIRef)]
        datatypes = {(path, t) for shape, path in paths for t in g.objects(shape, SH.datatype) if isinstance(t, URIRef)}
        return names, datatypes
    spec = rule.spec or {}
    params = spec.get("params") or {}
    path, datatype = spec.get("property_path"), params.get("xsd_type")
    named_params = (params.get(k) for k in ("target_class", "other_property", "other_subject_path"))
    names |= {URIRef(v) for v in (path, *named_params) if v and isinstance(v, str)}
    if spec.get("constraint_type") == "datatype" and path and datatype and isinstance(path, str):
        return names, {(URIRef(path), URIRef(str(datatype)))}
    return names, set()


# The rules section's groups: the rules that name terms the draft removed, renamed, or check another datatype.
_RULE_GROUPS = ("removed", "renamed", "datatypes")


def _rule_group(rules: list[dict[str, Any]]) -> dict[str, Any]:
    """At most ``MAX_STRUCTURED_TERMS`` rules; ``count`` counts them all."""
    return {"count": len(rules), "rules": rules[:MAX_STRUCTURED_TERMS]}


def rules_check(namespace: str, proposal_id: str, state: store.StudioState, d: Draft) -> dict[str, Any]:
    """The Active rules of Governance > Rules that name terms the draft removed or renamed, or check another datatype.

    A term is removed or renamed only when it is in the draft's IRI space and the version the draft was built on has
    it, so a rule about the terms of another ontology of the namespace is not listed; renamed is where the change sets
    in effect moved its IRI, merges included (``draft.renames``). That version is read only when a rule names such a
    term the draft lacks. A
    datatype is compared with the attribute's ``rdfs:range`` in the draft. A rule whose own SHACL does not parse is
    left out, as publishing it reports. Each group lists the rules by name, at most ``MAX_STRUCTURED_TERMS``.
    """
    active = sorted(
        rules_store.list_rules(namespace, status=rules_store.STATUS_ACTIVE),
        key=lambda r: (r.name.casefold(), r.rule_id),
    )
    present = {str(t) for t in chain(*schema_subjects(d.tbox))}
    scheme = store.scheme(namespace, state)
    base: Graph | None = None
    base_terms: set[str] = set()
    moved: dict[str, str] = {}
    removed: list[dict[str, Any]] = []
    renamed: list[dict[str, Any]] = []
    datatypes: list[dict[str, Any]] = []
    for rule in active:
        try:
            names, checked = _rule_refs(rule)
        except Exception:  # noqa: BLE001 - rdflib raises several kinds on a bad rule
            _log.warning("studio checks: rule %s could not be read", rule.rule_id, exc_info=True)
            continue
        # A draft removes and renames terms of its own IRI space only (``ops``).
        missing = sorted(str(n) for n in names if str(n) not in present and scheme.in_space(str(n)))
        if missing and state.base_version is not None and base is None:
            ontology = storage.require_version_file(namespace, state.base_version, "ontology.ttl")
            base = snapshot.parse_turtle(ontology, what="ontology")
            base_terms = {str(t) for t in chain(*schema_subjects(base))}
            moved = {r["fromIri"]: r["toIri"] for r in store.renames(namespace, proposal_id, state)}
        gone = [iri for iri in missing if iri in base_terms]
        moves = [{"iri": iri, "newIri": moved[iri]} for iri in gone if moved.get(iri) in present]
        dropped = [iri for iri in gone if moved.get(iri) not in present]
        entry = {"ruleId": rule.rule_id, "name": rule.name}
        if dropped and base is not None:
            removed.append({**entry, "terms": [{"iri": iri, "label": label_of(base, URIRef(iri))} for iri in dropped]})
        if moves:
            renamed.append({**entry, "terms": moves})
        attributes = []
        for path, datatype in sorted(checked):
            ranges = sorted(str(r) for r in d.tbox.objects(path, RDFS.range) if isinstance(r, URIRef))
            if kind_of(d.tbox, path) == DATATYPE_PROPERTY and ranges and str(datatype) not in ranges:
                label = label_of(d.tbox, path)
                attributes.append({"iri": str(path), "label": label, "datatype": str(datatype), "range": ranges[0]})
        if attributes:
            datatypes.append({**entry, "attributes": attributes})
    return {
        "active": len(active),
        "removed": _rule_group(removed),
        "renamed": _rule_group(renamed),
        "datatypes": _rule_group(datatypes),
    }


def checks(namespace: str, proposal_id: str) -> dict[str, Any]:
    """Every check of the draft's current revision (``GET .../studio/checks``)."""
    item = store.get_proposal(namespace, proposal_id)
    state = store.require_state(item, editable=False)
    rev = store.load_revision(namespace, proposal_id, state.revision)
    return {
        "revision": state.revision,
        "instant": instant_checks(rev.draft, store.scheme(namespace, state)),
        "structured": with_error_code(structured(namespace, state, rev.draft)),
        "data": data_checks(namespace, item, state, rev),
        "rules": _section("rules", RULES_ERROR, lambda: rules_check(namespace, proposal_id, state, rev.draft)),
    }


# The severity of each structured-query group's line in the web app's Checks tab.
_STRUCTURED_SEVERITY = {
    "removedMappedClasses": WARNING,
    "removedMappedProperties": WARNING,
    "unmappedProperties": WARNING,
    "multiTableClasses": WARNING,
    "unmappedClasses": INFO,
    "labelDiffers": INFO,
}


def line_counts(result: dict[str, Any]) -> dict[str, int]:
    """How many lines of each severity the Checks tab shows for ``result``, a :func:`checks` result.

    It counts what the web app's tab draws: every structural finding; a line for each non-empty
    structured-query group, for ``mapsNoTable`` and for its ``error``; and in the data sections an error
    for the missing tables, one for the missing columns and one for the governed metrics that would break,
    however many and whether or not the caller may see them, and a warning for a section that could not
    be checked; and in the rules section a warning for each kind of rule it lists, whatever their number, or
    for the section when it could not be checked. Read it before the lists are cut.
    """
    counts = {s: result["instant"]["counts"].get(s, 0) for s in (ERROR, WARNING, INFO)}
    structured = result.get("structured") or {}
    lines = [WARNING for key in ("mapsNoTable", "error") if structured.get(key)]
    lines += [s for key, s in _STRUCTURED_SEVERITY.items() if (structured.get(key) or {}).get("count")]
    data = result.get("data") or {}
    tables, metrics = data.get("tables") or {}, data.get("metrics") or {}
    for section in (tables, metrics):
        if section.get("error"):
            lines.append(WARNING)
    if not tables.get("error"):
        lines += [ERROR for key in ("missing", "missingColumns") if tables.get(key)]
    if not metrics.get("error") and (metrics.get("breaking") or metrics.get("hidden")):
        lines.append(ERROR)
    rules = result.get("rules") or {}
    lines += [WARNING for key in _RULE_GROUPS if (rules.get(key) or {}).get("count")]
    if rules.get("error"):
        lines.append(WARNING)
    for severity in lines:
        counts[severity] += 1
    return counts
