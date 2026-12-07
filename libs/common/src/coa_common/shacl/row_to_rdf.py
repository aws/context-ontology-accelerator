# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Row -> RDF reverse mapping.

``RowToRdf`` turns result rows into an in-memory ``rdflib.Graph`` (subject
``urn:row:{i}``, ``rdf:type`` = mapped class, typed literals for constrained
columns) using the reverse column->property map.

MVP impl (``R2rmlRowToRdf``): read the published ``mappings.r2rml`` from S3 ONCE per
ontology version and parse ``rr:TriplesMap`` -> ``rr:predicateObjectMap`` ->
``rr:objectMap`` (``rr:column``, ``rr:datatype``) plus ``rr:subjectMap``
(``rr:class``) into a cached ``{column: (property_uri, datatype, class_uri)}``
map. Read the existing artifact in-process; do NOT invoke Ontop (latency +
single source of truth).

Reverse-map join key: serve result rows come back keyed by the SQL column
NAME/alias; R2RML stores that column verbatim in ``rr:column`` (wrapped as a
SQL-delimited identifier via ``sql_ident`` in induction's ``build_r2rml``), so we
unwrap the delimiter and key the map on the bare column name.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import structlog
from rdflib import RDF, Graph, Literal, Namespace, URIRef
from rdflib.namespace import XSD

from coa_common.ttl_cache import TtlLruCache

logger = structlog.get_logger(__name__)


class ArtifactReadError(RuntimeError):
    """A published validation artifact exists but could not be read or parsed."""


RR = Namespace("http://www.w3.org/ns/r2rml#")


@dataclass(frozen=True)
class ColumnMapping:
    """Reverse mapping for one source column -> ontology property."""

    property_uri: str
    datatype: str | None  # xsd datatype URI as string, or None (untyped literal)
    class_uri: str | None  # rdf:type of the row subject (from the owning TriplesMap)


class RowToRdf(Protocol):
    """Reverse-map result rows into an rdflib.Graph for SHACL validation."""

    def build_graph(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
        only_columns: frozenset[str] | None = None,
    ) -> Graph:
        """Materialize rows as A-Box individuals (``urn:row:{i}``).

        When ``only_columns`` is given, build triples solely for those columns
        (the constrained set), keeping the in-memory graph small. Columns with no
        reverse mapping are skipped.
        """
        ...

    def resolves_to_constrained(
        self,
        column: str,
        namespace: str,
        ontology_version: str,
        constrained: frozenset[str],
    ) -> bool:
        """True if ``column`` reverse-maps to a property URI in ``constrained``.

        Lets the validator distinguish ``no_constrained_column`` (this returns
        False for every projected column) from ``pruned`` (a column mapped but the
        built graph was still empty, e.g. all-NULL values).
        """
        ...


def _is_absent(value: Any) -> bool:
    """True for NULL and for the empty string.

    A CSV-backed table returns ``''`` for an empty field in a string column. It
    stands for "no value", so it is treated like NULL: no triple is emitted, a
    cross-field rule never compares it, and a required (``sh:minCount``) string
    column holding ``''`` is reported as missing.
    """
    return value is None or (isinstance(value, str) and value == "")


def _typed_literal(value: Any, datatype: str | None) -> Literal:
    """Build an RDF literal honoring the R2RML-declared ``rr:datatype``.

    R2RML semantics: the source column value is typed as the map's declared
    datatype. rdflib's ``Literal(py_value, datatype=...)`` keeps the Python
    value's own type identity, so ``Literal(100, datatype=xsd:decimal)`` fails a
    ``sh:datatype xsd:decimal`` check (rdflib treats the int as xsd:integer). So
    when a datatype is declared we build the literal from the value's STRING
    lexical form, making the declared type authoritative.

    The one exception is ``bool``: ``str(True)`` is ``"True"``, which is NOT a
    valid ``xsd:boolean`` lexical form (must be ``true``/``false``) and would
    spuriously flag a datatype violation on a real boolean column (induction maps
    ``boolean`` -> ``xsd:boolean``). Note ``bool`` is a subclass of ``int``, so it
    must be checked BEFORE any int handling. Normalize it to the XSD lexical
    space. With no declared datatype, fall back to rdflib's native inference,
    except that a string is typed ``xsd:string`` (the same term in RDF 1.1, and
    the form shape loading gives ``sh:in`` / ``sh:hasValue`` members).
    """
    if not datatype:
        return Literal(value, datatype=XSD.string) if isinstance(value, str) else Literal(value)
    if isinstance(value, bool):
        return Literal("true" if value else "false", datatype=URIRef(datatype))
    if isinstance(value, bytes):
        # A BLOB/bytea cell: str(b"abc") == "b'abc'" leaks the Python repr into
        # the literal. Decode to text (best-effort) so a declared xsd:string
        # gets the real value, not the repr.
        return Literal(value.decode("utf-8", errors="replace"), datatype=URIRef(datatype))
    return Literal(str(value), datatype=URIRef(datatype))


def _unwrap_sql_ident(ident: str) -> str:
    """Strip a SQL-delimited identifier wrapper (matching induction's ``sql_ident``).

    ``build_r2rml`` wraps column names as delimited identifiers (double-quoted,
    with embedded quotes doubled). Reverse that so the key matches the plain
    column name serve returns in result rows.
    """
    s = ident.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].replace('""', '"')
    return s


def parse_r2rml_reverse_map(r2rml_ttl: str) -> dict[str, ColumnMapping]:
    """Parse an R2RML turtle artifact into ``{column_name: ColumnMapping}``.

    Only datatype ObjectMaps (columns with ``rr:column``) are reversible to a
    literal-bearing property; FK Referencing Object Maps (``rr:parentTriplesMap``,
    no ``rr:column``) are skipped -- they map to object references, not the
    literal values SHACL property constraints check.
    """
    g = Graph()
    g.parse(data=r2rml_ttl, format="turtle")

    # TriplesMap -> class URI (from its subjectMap rr:class)
    tmap_class: dict[Any, str] = {}
    for tmap in g.subjects(RDF.type, RR.TriplesMap):
        subj_map = next(g.objects(tmap, RR.subjectMap), None)
        if subj_map is None:
            continue
        cls = next(g.objects(subj_map, RR["class"]), None)
        if cls is not None:
            tmap_class[tmap] = str(cls)

    mapping: dict[str, ColumnMapping] = {}
    # A bare column name can occur in MORE THAN ONE triples-map (two tables each
    # with e.g. an ``id`` or ``status`` column). Result rows carry the bare column
    # name only, so a plain last-wins ``mapping[col_name] = ...`` would silently
    # bind such a column to whichever table parsed last and validate its value
    # against the WRONG class's property/datatype
    # row_to_rdf.py:160). We detect the collision: if the same bare name reappears
    # with a DIFFERENT property URI, it is ambiguous and we DROP it from the map
    # (mirrors the fail-safe in _resolve_column for Ontop aliases — never guess).
    # A repeat with the SAME property URI (identical mapping) is harmless.
    ambiguous: set[str] = set()
    for tmap in g.subjects(RDF.type, RR.TriplesMap):
        class_uri = tmap_class.get(tmap)
        for pom in g.objects(tmap, RR.predicateObjectMap):
            predicate = next(g.objects(pom, RR.predicate), None)
            obj_map = next(g.objects(pom, RR.objectMap), None)
            if predicate is None or obj_map is None:
                continue
            column = next(g.objects(obj_map, RR.column), None)
            if column is None:
                continue  # FK / referencing object map -- not a literal column
            col_name = _unwrap_sql_ident(str(column))
            datatype = next(g.objects(obj_map, RR.datatype), None)
            cm = ColumnMapping(
                property_uri=str(predicate),
                datatype=str(datatype) if datatype is not None else None,
                class_uri=class_uri,
            )
            prior = mapping.get(col_name)
            if prior is not None and prior.property_uri != cm.property_uri:
                ambiguous.add(col_name)
                continue
            mapping[col_name] = cm
    for name in ambiguous:
        mapping.pop(name, None)
        logger.warning("shacl_ambiguous_reverse_map_column", column=name)
    return mapping


class R2rmlRowToRdf:
    """MVP ``RowToRdf``: reverse-map via the published R2RML artifact.

    ``artifact_reader(namespace, ontology_version) -> str | None`` fetches the
    raw r2rml turtle (``None`` when absent). The parsed reverse map is cached in
    the injected ``cache`` keyed by ``(namespace, ontology_version)`` so parsing
    happens once per published version.
    """

    def __init__(
        self,
        artifact_reader: Callable[[str, str], str | None],
        cache: TtlLruCache[tuple[str, str], dict[str, ColumnMapping]],
    ) -> None:
        """Store the r2rml artifact reader and the reverse-map cache."""
        self._read = artifact_reader
        self._cache = cache

    def _reverse_map(self, namespace: str, ontology_version: str) -> dict[str, ColumnMapping]:
        key = (namespace, ontology_version)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            r2rml_ttl = self._read(namespace, ontology_version)
            parsed = parse_r2rml_reverse_map(r2rml_ttl) if r2rml_ttl and r2rml_ttl.strip() else {}
        except Exception as e:
            # A mapping that exists but cannot be read or parsed is a validator
            # error, not "nothing is mapped": not cached, and the validator reports
            # validator_error (withheld under blocking) instead of a benign skip.
            logger.warning(
                "shacl_r2rml_reverse_map_failed",
                namespace=namespace,
                ontology_version=ontology_version,
                error=type(e).__name__,
            )
            raise ArtifactReadError("the R2RML mapping could not be read") from e
        self._cache.set(key, parsed)
        return parsed

    def projected_property_uris(self, columns: list[str], namespace: str, ontology_version: str) -> frozenset[str]:
        """Property URIs for the PROJECTED columns that resolve to a mapping.

        Used to narrow ``sh:minCount`` to the projected surface: a required
        property whose column WAS projected (even if NULL in every row) stays in
        this set, so a genuinely-missing required value still fires minCount; a
        property whose column was NOT projected (partial projection) or that only
        appears as a foreign-key reference (no literal object map, so no reverse-
        map entry) is absent, so its minCount is suppressed as a false positive.
        """
        rev = self._reverse_map(namespace, ontology_version)
        if not rev:
            return frozenset()
        uris: set[str] = set()
        for col in columns:
            cm = _resolve_column(col, rev)
            if cm is not None:
                uris.add(cm.property_uri)
        return frozenset(uris)

    def build_graph(
        self,
        rows: list[dict[str, Any]],
        columns: list[str],
        namespace: str,
        ontology_version: str,
        only_columns: frozenset[str] | None = None,
    ) -> Graph:
        """Build an RDF graph of the rows, one subject per row, using the r2rml reverse map.

        Columns are typed and emitted only when they resolve to a mapped property;
        NULL and empty-string values and (when ``only_columns`` is given) unlisted properties are skipped.
        Returns an empty graph when no reverse map is available.
        """
        rev = self._reverse_map(namespace, ontology_version)
        g = Graph()
        if not rev:
            return g

        # Resolve each projected column to its ColumnMapping ONCE: the
        # resolution depends only on (col, rev), which is constant across rows, so
        # doing it inside the per-row loop re-ran the prefix scan for every row.
        # Columns that don't resolve (or fail the only_columns gate) are dropped
        # here so the hot loop only iterates the columns that actually emit.
        mapped: list[tuple[str, ColumnMapping]] = []
        for col in columns:
            cm = _resolve_column(col, rev)
            if cm is not None:
                mapped.append((col, cm))
        # Every mapped column decides which classes a row carries; only the
        # listed (constrained) ones are emitted as property triples.
        resolved = [(col, cm) for col, cm in mapped if only_columns is None or cm.property_uri in only_columns]
        if not resolved:
            return g
        mapped_classes = {cm.class_uri for _col, cm in mapped if cm.class_uri}

        for i, row in enumerate(rows):
            subject = URIRef(f"urn:row:{i}")
            # Type the row subject with every class that has at least one non-NULL
            # mapped column in this row, constrained or not. On a join row
            # spanning several classes each class keeps its own constraints. A
            # class whose columns are ALL NULL while another class on the row is
            # present is the unmatched side of an outer join, so it is not typed
            # and its sh:minCount does not fire. A row whose mapped columns are all
            # NULL still stands for its entity, so every mapped class is typed.
            # Property triples are emitted for non-NULL values only, so a NULL
            # required value fails sh:minCount.
            present_classes = {
                cm.class_uri for col, cm in mapped if cm.class_uri and col in row and not _is_absent(row[col])
            } or mapped_classes
            for class_uri in sorted(present_classes):
                g.add((subject, RDF.type, URIRef(class_uri)))
            for col, cm in resolved:
                value = row.get(col)
                if _is_absent(value):
                    continue  # NULL or '' -> absent property (lets sh:minCount catch it)
                g.add((subject, URIRef(cm.property_uri), _typed_literal(value, cm.datatype)))
        return g

    def resolves_to_constrained(
        self,
        column: str,
        namespace: str,
        ontology_version: str,
        constrained: frozenset[str],
    ) -> bool:
        """True when ``column`` maps to a property URI present in ``constrained``."""
        rev = self._reverse_map(namespace, ontology_version)
        cm = _resolve_column(column, rev)
        return cm is not None and cm.property_uri in constrained


# Ontop/VKG emits SELECT ... AS "<origColumn><suffix>" where the suffix Ontop
# appends to keep aliases unique is a run of DIGITS (optionally with interior
# letters, e.g. "1m47"). Result-row keys therefore differ from the R2RML rr:column
# names on the Tier-2 Ontop path. We resolve a row key back to its column mapping
# by exact match first, then by the LONGEST R2RML column that is a prefix of the
# key whose remainder starts with a DIGIT (Ontop's suffix always leads with a
# digit). Requiring a digit-led remainder disambiguates cleanly: for key
# "claim_amount_identifier1m20", the candidate "claim_amount" leaves "_identifier…"
# (starts "_", rejected) so the longer real column "claim_amount_identifier" wins.
_ONTOP_ALIAS_SUFFIX_RE = re.compile(r"^\d")


def _resolve_column(col: str, rev: dict[str, ColumnMapping]) -> ColumnMapping | None:
    """Map a (possibly Ontop-aliased) result column key to its ColumnMapping.

    Exact match wins. Otherwise fall back to the longest mapped column that is a
    prefix of ``col`` with a DIGIT-led remainder (Ontop's uniquifier suffix). If
    TWO DISTINCT mapped columns are viable prefixes (e.g. ``v`` and ``v1`` both
    prefix an aliased ``v1m47``), the alias is ambiguous under the digit-led
    heuristic — we do NOT guess, since resolving to the wrong column would
    silently validate a value against the wrong constraints. Return None and log.
    """
    exact = rev.get(col)
    if exact is not None:
        return exact
    candidates: list[tuple[int, ColumnMapping]] = []
    for name, cm in rev.items():
        if len(name) < len(col) and col.startswith(name):
            remainder = col[len(name) :]
            if _ONTOP_ALIAS_SUFFIX_RE.match(remainder):
                candidates.append((len(name), cm))
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    # Ambiguous when the two longest viable prefixes map to DIFFERENT properties.
    if len(candidates) > 1 and candidates[0][1].property_uri != candidates[1][1].property_uri:
        logger.warning(
            "shacl_ambiguous_ontop_alias",
            column=col,
            candidate_count=len(candidates),
        )
        return None
    return candidates[0][1]


__all__ = [
    "RR",
    "ColumnMapping",
    "R2rmlRowToRdf",
    "RowToRdf",
    "parse_r2rml_reverse_map",
]
