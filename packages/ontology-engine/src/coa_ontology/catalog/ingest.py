# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared "ingest an ontology" helper.

Given a ``(GraphStore, VectorStore)`` pair, a byte payload carrying an
ontology (Turtle / RDF-XML / OWL-XML / JSON-LD), and a target namespace,
this module performs the full acceptance pipeline that is shared by:

  - ``POST /ontologies/import`` (file upload)
  - ``POST /ontologies/import-from-url`` (URL fetch)
  - foundational-ontology loads

Proposal accept does not use it: accept publishes an ontology version, and a
deployment (:mod:`coa_ontology.versions.deploy`) materializes it, reusing this
module's projection and embedding helpers.

Pipeline steps (see :func:`ingest_ontology` for details):

  1. Parse the payload with rdflib, resolving the actual format.
  2. Resolve the ontology's identifier (``ontology_id``) — the value
     comes from the caller when known (foundational load, explicit
     import with ``uri=...``) or is derived from the Turtle's
     ``owl:Ontology`` subject.
  3. (Optional) Run tier-1 validators on the parsed graph.
  4. Conflict check against the Dynamo registry — 409 by default,
     wipe + reload when ``replace=True``.
  5. Catalog projection through the ``GraphStore`` abstraction:
     ``create_ontology`` + ``load_turtle`` + ``store_class`` +
     ``store_property`` + ``update_ontology``.
  6. Lexical embedding accumulation via the ``VectorStore``.
  7. Dynamo namespace registry write (last, so a failed ingest does
     not leave a phantom registry row behind).

The helper returns a dict with per-step counts and status fields so
callers can echo the summary in HTTP responses without re-deriving it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import defusedxml
import rdflib.plugins.parsers.rdfxml as _rdfxml_parser
import rdflib.plugins.shared.jsonld.context as _jsonld_context
from coa_common import DEFAULT_EMBED_MODEL_ID
from coa_common.constants import (
    GOVERNED_VOCAB_URI,
    IMPORT_VOCAB_URI,
    VOCAB_URI,
    StructuredBackend,
    is_reserved_ontology_id,
    split_sql_ident_path,
)
from coa_common.ontology_class_text import FIELD_SEPARATOR, TABLE_FIELD, class_text_field
from defusedxml.expatreader import DefusedExpatParser
from rdflib import OWL, RDF, RDFS, Graph, Namespace, URIRef
from rdflib.collection import Collection
from rdflib.namespace import SKOS

from coa_ontology import dynamo_store
from coa_ontology.catalog.graph_source_resolver import GraphSourceLookupError, resolve_graph_sources
from coa_ontology.stores.base import GraphStore, VectorStore
from coa_ontology.validation.schemas import Severity, ValidationFinding, ValidationTier

# ── Security: XXE protection (CWE-611/CWE-502) ──────────────────
# Patch Python's stdlib XML parsers (xml.sax, xml.etree, xml.dom, minidom) at
# import time to reject external entity resolution and external DTDs. rdflib
# delegates RDF/XML parsing to xml.sax, so this must run BEFORE any
# Graph.parse(). Safe to call repeatedly (idempotent).
defusedxml.defuse_stdlib()


# defuse_stdlib() forbids *all* XML entities — including the benign INTERNAL
# string entities that standard OWL ontologies (BFO, IOF, and most OBO
# vocabularies) declare in their DOCTYPE for namespace prefixes, e.g.
#
#     <!DOCTYPE rdf:RDF [ <!ENTITY bfo "http://purl.obolibrary.org/obo/"> ]>
#     ... rdf:about="&bfo;BFO_0000001" ...
#
# Those are literal-string macros with no SYSTEM/PUBLIC identifier: they read
# no files and make no network calls, so they are not an XXE vector. Forbidding
# them (EntitiesForbidden) makes a large class of real ontologies un-ingestable.
#
# rdflib's RDF/XML parser calls make_parser() via its own module-level name, so
# override just that factory: RDF/XML ingest permits INTERNAL entity
# declarations while STILL blocking EXTERNAL entities and external DTDs
# (forbid_external=True) — the actual XXE / CWE-611 vector. Entity-expansion
# ("billion laughs") stays bounded by CPython 3.12's built-in expat
# amplification limit. All other stdlib XML parsing remains fully hardened by
# defuse_stdlib() above.
def _make_rdfxml_parser(*_args: Any, **_kwargs: Any) -> DefusedExpatParser:
    return DefusedExpatParser(forbid_dtd=False, forbid_entities=False, forbid_external=True)


_rdfxml_parser.make_parser = _make_rdfxml_parser

log = logging.getLogger(__name__)

# Registry-row status for an async upload that has been accepted but whose
# background parse+embed hasn't finished. The upload path writes a row with this
# status up-front so it appears in the ontologies list immediately (with an
# in-progress indicator); ``ingest_ontology(overwrite_stub=True)`` then replaces
# it with the fully-ingested row. Kept in sync with the "deleting" status the
# router uses for the delete-in-progress indicator.
ONTOLOGY_STATUS_INGESTING = "ingesting"

# Predicates that carry a human-readable definition/description for a class
# or property. Different ontology families use different ones: schema.org and
# most W3C vocabularies use rdfs:comment, but FIBO and other formal/financial
# ontologies (and SKOS vocabularies, OBO, etc.) put their definitions in
# skos:definition. Capturing only rdfs:comment silently drops FIBO's
# definitions, leaving its classes embedded as bare labels — which tanks
# grounding-match quality against them. OBO's IAO definition is included as
# a third common source.
_DEFINITION_PREDICATES = (
    RDFS.comment,
    SKOS.definition,
    URIRef("http://purl.obolibrary.org/obo/IAO_0000115"),
)

# Annotation predicates an append-mode re-ingest SUPERSEDES rather than
# accumulates. A proposal re-induced after steward curation carries the
# authored description/synonyms only, but the earlier accepted proposal's
# AI-generated ``rdfs:comment`` / ``skos:altLabel`` were already live in the
# same named graph — and RDF set semantics only dedup IDENTICAL literals, so
# both generations ended up on the class and the model had to pick one.
#
# Each live predicate maps to the HISTORY predicate its displaced values move
# to: the previous generation stays inspectable on the subject (``GET
# /graph/class`` surfaces it as ``superseded``) without being live content that
# serve/embeddings read. The rule is deliberately field-scoped: descriptions
# and alternative labels are authored-wins; relationship axioms
# (``rdfs:range``, ``rdfs:subClassOf``, ``owl:ObjectProperty``, R2RML) are NOT
# here, so inferred join paths survive a re-accept — an accuracy benchmark
# showed those beating the authored-only set.
_COA = Namespace(VOCAB_URI)
SUPERSEDED_COMMENT = _COA.supersededComment
SUPERSEDED_DEFINITION = _COA.supersededDefinition
SUPERSEDED_ALT_LABEL = _COA.supersededAltLabel
SUPERSEDED_GLOSSARY_TERM = _COA.supersededGlossaryTerm
SUPERSEDED_TAG = _COA.supersededTag
# Steward-reviewed glossary terms and tags follow the same authored-wins
# rule as descriptions and synonyms: a re-accept replaces them, so removing a
# term during review actually removes it from the ontology.
GLOSSARY_TERM = _COA.glossaryTerm
TAG = _COA.tag
# Per-column / per-relationship cap on each kind of steward term in the NL→SQL
# class text: one column's long list would otherwise crowd every other column out
# of the embedding and the prompt. Matches the Ontop context's per-term cap
# (_MAX_TERMS_IN_PROMPT in the serve T-Box builder), so both paths show the same.
_MAX_TERMS_PER_HINT = 5
# Per-column caps on the column description in the class text. A Glue column
# comment allows 255 characters, and a 100-character cut dropped the deciding
# clause of long steward notes. The SQL writer's text (rich=True) keeps all 255.
# The embedded text (rich=False) stays at 100: the embedding input is cut at
# 8000 characters, and longer notes would push a wide table's last columns out of
# the vector. The T-Box builder in the serve runtime has its own constant
# (_MAX_PROPERTY_DESCRIPTION_CHARS), kept equal to _MAX_COLUMN_COMMENT_CHARS on
# purpose; the two are separate constants and are not linked. Neither is a
# setting. The 255 cap applies only to ontologies accepted after upgrade.
_MAX_COLUMN_COMMENT_CHARS = 255
_MAX_COLUMN_COMMENT_EMBED_CHARS = 100
# Marks a subject whose description the document-to-table bridge wrote. Its
# comment is the definition a SQL author needs, so the stored context text keeps
# it whole instead of cutting it at _MAX_COLUMN_COMMENT_CHARS (the embedded text
# still applies _MAX_COLUMN_COMMENT_EMBED_CHARS), on every re-embedding,
# whichever path runs it.
DEFINITION_SOURCE = _COA.definitionSource
_SUPERSEDED_ANNOTATION_PREDICATES: dict[URIRef, URIRef] = {
    RDFS.comment: SUPERSEDED_COMMENT,
    SKOS.definition: SUPERSEDED_DEFINITION,
    URIRef("http://purl.obolibrary.org/obo/IAO_0000115"): SUPERSEDED_DEFINITION,
    SKOS.altLabel: SUPERSEDED_ALT_LABEL,
    GLOSSARY_TERM: SUPERSEDED_GLOSSARY_TERM,
    TAG: SUPERSEDED_TAG,
}


def _definitions(graph: Graph, subject) -> list[str]:
    """Collect definition/description literals for a subject, deduplicated and order-stable.

    Reads across the predicates ontologies actually use (``rdfs:comment``,
    ``skos:definition``, and the OBO IAO definition property).
    """
    seen: list[str] = []
    for pred in _DEFINITION_PREDICATES:
        for o in graph.objects(subject, pred):
            text = str(o).strip()
            if text and text not in seen:
                seen.append(text)
    return seen


def _supersede_incoming_embeddings(
    vector_store: VectorStore,
    namespace: str,
    ontology_id: str,
    subjects: Iterable[Any],
) -> int:
    """Retire the stale embeddings of ``subjects`` before an append re-embeds them.

    Delegates to :meth:`VectorStore.delete_embeddings_for_entities`; backends
    without the method (older adapters, test doubles) are treated as having
    nothing to retire. A backend failure raises :class:`IngestStoreError`. This
    runs as the FIRST write of an append, before the graph is touched, so a
    failure here aborts with nothing to roll back; continuing instead would
    leave the index disagreeing with the graph (stale AI text still searchable)
    — the exact state this step exists to prevent.

    "Failure" includes a delete that stops with stale embeddings still matching:
    the OpenSearch backend raises :class:`~coa_common.opensearch.DeleteIncompleteError`
    then, rather than returning the partial count, so the accept ends
    ``accept_failed`` and a re-accept retries the same scoped delete. The count
    returned on success is NOT re-checked here: the backend already verified it
    against a recount, and a fresh search right after the delete would read the
    index's lagging view.

    The delete is scoped by ``ontology_id`` in addition to ``entity_uri``. A
    single namespace index can carry embeddings for multiple ontologies
    (foundational reloads with ``allow_append=True``, explicit-target merges),
    and the same IRI can appear in more than one; an unscoped delete would
    take the sibling ontology's embedding down with the current one and
    re-create it under the wrong owner.
    """
    delete = getattr(vector_store, "delete_embeddings_for_entities", None)
    uris = [str(s) for s in subjects]
    if delete is None or not uris or not ontology_id:
        return 0
    try:
        removed = int(delete(uris, ontology_id=ontology_id, namespace=namespace) or 0)
    except Exception as e:
        raise IngestStoreError(f"embedding supersession failed: {e}") from e
    log.info(
        "ingest: append retired %d stale embeddings across %d subjects (namespace=%s ontology_id=%s)",
        removed,
        len(uris),
        namespace,
        ontology_id,
    )
    return removed


def _supersede_incoming_annotations(graph_store: GraphStore, ontology_id: str, subjects: Iterable[Any]) -> int:
    """Clear the live descriptions/alt-labels of ``subjects`` before an append writes them anew.

    Delegates to :meth:`GraphStore.supersede_annotations`; backends without the
    method (older adapters, test doubles) are treated as having nothing to
    supersede. A backend failure is raised as :class:`IngestStoreError` rather
    than swallowed: quietly falling back to the additive behaviour would
    reintroduce the very defect this step exists to remove.

    Ordering note: step 4a (``_supersede_incoming_embeddings``) runs before
    this, so a failure here leaves the stale embeddings already retired. The
    incoming classes are then without a live description or embedding until
    a re-accept converges — an availability gap, not data loss, and the
    accepted proposal enters ``accept_failed`` which is re-acceptable.
    """
    supersede = getattr(graph_store, "supersede_annotations", None)
    subject_uris = [str(s) for s in subjects]
    if supersede is None or not subject_uris:
        return 0
    try:
        removed = int(
            supersede(
                ontology_uri=ontology_id,
                subject_uris=subject_uris,
                predicates={str(p): str(h) for p, h in _SUPERSEDED_ANNOTATION_PREDICATES.items()},
            )
            or 0
        )
    except Exception as e:
        raise IngestStoreError(f"annotation supersession failed: {e}") from e
    log.info(
        "ingest: append superseded %d live annotation triples across %d subjects (ontology_id=%s)",
        removed,
        len(subject_uris),
        ontology_id,
    )
    return removed


# Formats we can parse with rdflib, keyed by the ``format`` field that
# the catalog schema exposes. Falls back to ``turtle`` if a caller
# supplies an unexpected value.
_RDFLIB_FORMATS = {
    "turtle": "turtle",
    "ttl": "turtle",
    "rdf-xml": "xml",
    "rdf+xml": "xml",
    "owl-xml": "xml",
    "xml": "xml",
    "json-ld": "json-ld",
    "jsonld": "json-ld",
}


def _sniff_rdf_format(text: str) -> str | None:
    """Best-effort RDF serialization detection from the payload's first bytes.

    Used as a fallback when the declared format fails to parse (e.g. a server
    content-negotiates JSON-LD for a source the catalog records as rdf+xml).
    Returns an rdflib format string, or None when nothing is recognised.
    """
    stripped = text.lstrip()
    if not stripped:
        return None
    if stripped[0] in "{[":
        return "json-ld"
    if stripped.startswith("<?xml") or stripped.startswith("<rdf:") or "<rdf:RDF" in stripped[:512]:
        return "xml"
    # Turtle/N-Triples both parse under "turtle"; @prefix / @base are turtle tells.
    if stripped.startswith("@prefix") or stripped.startswith("@base") or stripped.startswith("PREFIX"):
        return "turtle"
    return None


class IngestError(Exception):
    """Base class for ingest failures. Subclasses map to HTTP status codes."""


class IngestParseError(IngestError):
    """Payload was not valid RDF in the declared / detected format. → 422."""


class RemoteJsonLdContextError(IngestParseError):
    """A JSON-LD payload names a context to load from elsewhere. → 422."""


# ── Security: JSON-LD contexts by reference (SSRF, CWE-918) ─────
# rdflib's JSON-LD parser loads every @context given by reference (an IRI or a
# path, alone or in a list, at any depth, scoped contexts included) and every
# @import, over the network or from a local file. That read has none of the
# fetch route's public-address check, address pinning or size cap, so a payload
# could make the engine call an internal endpoint or read a file. Only inline
# contexts may parse; rdflib has no switch for this (its security notes say
# resources referenced by @context values will be loaded). The check below gives
# the caller a clear refusal; the loader override after it is the guarantee for
# any shape the check might not foresee.
def _context_references(value: Any) -> Iterable[str]:
    """Every string in an @context value, through lists at any depth, as rdflib reads them."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            yield item


def refuse_remote_jsonld_contexts(text: str) -> None:
    """Raise RemoteJsonLdContextError if parsing ``text`` as JSON-LD would load another document."""
    try:
        document = json.loads(text)
    except ValueError:
        return  # not JSON: the JSON-LD parse itself fails, and loads nothing
    pending: list[Any] = [document]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if key == "@import":
                    raise RemoteJsonLdContextError("JSON-LD @import is not supported: inline the context")
                if key == "@context" and any(True for _ in _context_references(value)):
                    raise RemoteJsonLdContextError("A JSON-LD @context given by reference is not supported: inline it")
                pending.append(value)


def _refuse_context_load(*_args: Any, **_kwargs: Any) -> Any:
    raise RemoteJsonLdContextError("A JSON-LD @context given by reference is not supported: inline it")


# rdflib's JSON-LD context module fetches every referenced context through this one
# name (the parser reads the document itself through its own import, untouched).
_jsonld_context.source_to_json = _refuse_context_load


class IngestValidationError(IngestError):
    """Tier-1 validation found blocking issues. → 422.

    The full findings list is attached as ``self.findings``.
    """

    def __init__(self, message: str, findings: list[Any]):
        """Initialize the error with a message and the blocking validation findings.

        Args:
            message: Human-readable description of the validation failure.
            findings: The Tier-1 findings that blocked ingest; stored on ``self.findings``.
        """
        super().__init__(message)
        self.findings = findings


class IngestConflictError(IngestError):
    """An ontology with the same id already exists in this namespace. → 409."""


class IngestStoreError(IngestError):
    """A call to the graph store failed mid-ingest. → 502."""


@dataclass
class IngestMetadata:
    """Caller-supplied hints. Any ``None`` fields fall back to RDF-derived values."""

    ontology_id: str | None = None  # IRI; if omitted, derived from owl:Ontology
    title: str | None = None
    description: str | None = None
    ontology_type: str = "user_created"  # foundational | induced | user_created
    version: str | None = None
    version_iri: str | None = None
    license: str | None = None
    license_tier: str | None = None
    source_registry: str | None = None
    source_url: str | None = None
    format: str | None = None  # "turtle" | "rdf-xml" | "json-ld" | ...
    domain_tags: list[str] | None = None
    imports: list[str] | None = None
    file_path: str | None = None  # local path of the uploaded bytes
    source: str = "import"  # import | import-from-url | proposal-accept
    # Narrows the catalog to the file's own namespace. Set server-side only (``ontology_type`` is caller-supplied).
    platform_foundational: bool = False


_RR = Namespace("http://www.w3.org/ns/r2rml#")


def _parse_r2rml(r2rml_content: bytes | str | Graph | None, what: str) -> Graph | None:
    """Parse an R2RML mapping; None when there is none or it does not parse (logged, never raised).

    A mapping that is already parsed is returned as it is, so a caller that derives several
    things from one mapping parses it once and hands the graph to each helper below.
    """
    if isinstance(r2rml_content, Graph):
        return r2rml_content
    if not r2rml_content:
        return None
    text = r2rml_content.decode("utf-8") if isinstance(r2rml_content, bytes) else r2rml_content
    if not text.strip():
        return None
    try:
        rg = Graph()
        rg.parse(data=text, format="turtle")
    except Exception as e:  # noqa: BLE001 (malformed R2RML must not fail ingest)
        log.warning("r2rml parse failed while deriving %s: %s", what, e)
        return None
    return rg


def _class_datasource_map_from_r2rml(r2rml_content: bytes | str | Graph | None) -> dict[str, str]:
    """Map each R2RML-mapped class URI → its datasource-id, parsed from R2RML.

    Traversal (per the R2RML the inducer emits)::

        <TriplesMap> a rr:TriplesMap ;
            coa:datasourceId "ds-abc123" ;
            rr:subjectMap [ rr:class <ClassURI> ] .

    A class present in the returned dict is R2RML-mapped — i.e. it is the
    ``rr:class`` of some TriplesMap, hence SQL-backed and answerable by the
    structured Tier-2 path. The TWO consumers key on different aspects of the
    same entry, so they must be decoupled:

    * Neptune ``coa:isMapped`` marker (Ontop T-Box answerability) keys on
      MAP MEMBERSHIP — "is this class the rr:class of a TriplesMap" — NOT on the
      datasource-id value. Ontop can resolve a mapped class even without a
      per-class datasource id (it has a ``default`` source fallback).
    * AOSS ``data_source_id`` (NL->SQL routing) uses the VALUE. NL->SQL needs a
      concrete datasource id to route; a class with no id is (correctly) dropped
      by that path's presence filter.

    Therefore a TriplesMap whose ``rr:class`` has NO ``coa:datasourceId`` is
    still recorded, with an EMPTY-STRING value: it counts as mapped (Ontop can
    answer it) but carries no routable id (NL->SQL skips it). Keying membership
    on the id — the previous behavior — wrongly hid a SQL-backed class from
    Ontop whenever its TriplesMap lacked the (routing-only) id annotation.

    NOTE — MULTIPLE MAPPINGS PER CLASS: a class can be the ``rr:class`` of more
    than one TriplesMap (mapped from several datasources / tables — e.g. two
    same-named tables in different datasources both mint the same class IRI).
    This dict keeps the LAST NON-EMPTY datasource-id seen for such a class (a
    later id-less TriplesMap does not blank out an id already found), so the
    other source is dropped for NL->SQL routing (isMapped/Ontop are unaffected —
    they key on membership, not the id). Tracked as a follow-up: widen the return
    type to ``dict[str, set[str]]`` and federate multi-source classes instead of
    pinning one. Until then a multi-source class may route to a single source.

    Returns an empty dict when ``r2rml_content`` is None/empty or unparseable
    (fail-soft: a class with no derivable mapping is simply treated as unmapped).
    """
    rg = _parse_r2rml(r2rml_content, "class-to-datasource map")
    if rg is None:
        return {}

    rr = _RR
    scl = Namespace(VOCAB_URI)
    mapping: dict[str, str] = {}
    for tmap in rg.subjects(RDF.type, rr.TriplesMap):
        ds_id = str(rg.value(tmap, scl.datasourceId) or "")
        for subj_map in rg.objects(tmap, rr.subjectMap):
            cls_uri = rg.value(subj_map, rr["class"])
            if cls_uri is None:
                continue
            key = str(cls_uri)
            # Membership (key present) == mapped, independent of the ds-id, so a
            if key not in mapping:
                mapping[key] = ds_id  # first sighting (may be "")
            elif ds_id:
                mapping[key] = ds_id  # later non-empty id wins; id-less is ignored
    return mapping


def _pom_predicates(rg: Graph, pom: Any) -> list[str]:
    """The properties a PredicateObjectMap maps: ``rr:predicate``, and the ``rr:constant`` of ``rr:predicateMap``."""
    named = [str(p) for p in rg.objects(pom, _RR.predicate)]
    return named + [str(c) for pm in rg.objects(pom, _RR.predicateMap) for c in rg.objects(pm, _RR.constant)]


def _mapped_predicates_from_r2rml(r2rml_content: bytes | str | Graph | None) -> set[str]:
    """Return every property some PredicateObjectMap of the R2RML maps.

    A property is mapped when an ``rr:predicateObjectMap`` names it with
    ``rr:predicate``, or with an ``rr:predicateMap`` whose ``rr:constant`` is the
    property. :func:`projection_specs` marks an attribute or relationship that is not
    in this set when one of its domains (or, for a relationship, one of its ranges) is
    mapped. Empty
    when there is no R2RML or it does not parse.
    """
    rg = _parse_r2rml(r2rml_content, "mapped predicates")
    if rg is None:
        return set()
    return {p for pom in set(rg.objects(None, _RR.predicateObjectMap)) for p in _pom_predicates(rg, pom)}


def _bare_sql_name(literal: Any) -> str:
    """The unquoted last segment of an ``rr:tableName`` or ``rr:column`` (``"sales"."orders"`` gives ``orders``).

    Stripped: whitespace around a name or around its qualifying dot (``"sales" . "orders"``) is the
    mapping's layout, not part of the identifier, and these names are written into the documents and
    into ``coa:physicalName`` as they are.
    """
    return split_sql_ident_path(str(literal))[-1].strip()


@dataclass(frozen=True)
class PhysicalNames:
    """The tables and columns an R2RML mapping reads, keyed by the class each TriplesMap maps.

    ``tables`` holds, per class IRI, the table of each of its TriplesMaps: the
    unquoted last segment of ``rr:tableName`` (the form ``logical_table_names``
    writes), or ``""`` for a map with no ``rr:tableName``. ``columns`` holds, per
    class IRI, every property its TriplesMaps map, with the unquoted ``rr:column``
    of the object map, or ``""`` when the object map reads no column (a join, an
    IRI template). ``property_columns`` holds, per property IRI, the unquoted
    column of every PredicateObjectMap that maps it, with ``""`` for one whose
    object reads no column. ``joins`` holds, per class IRI, every relationship its
    TriplesMaps map through a join (``rr:parentTriplesMap``), with the classes of
    the joined maps, and ``property_classes``, per property IRI, the classes whose
    TriplesMaps map it: where the mapping puts a property, which a domain or range
    moved up to a parent no longer says.
    """

    tables: dict[str, set[str]] = field(default_factory=dict)
    columns: dict[str, dict[str, str]] = field(default_factory=dict)
    property_columns: dict[str, set[str]] = field(default_factory=dict)
    joins: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    property_classes: dict[str, set[str]] = field(default_factory=dict)

    def table_of(self, class_iri: str) -> str:
        """The table of a class read from exactly one table, else ``""``."""
        tables = self.tables.get(class_iri, set())
        return next(iter(tables)) if len(tables) == 1 else ""

    def column_of(self, property_iri: str) -> str:
        """The column of a property all of whose PredicateObjectMaps read that one column, else ``""``."""
        columns = self.property_columns.get(property_iri, set())
        return next(iter(columns)) if len(columns) == 1 else ""

    def joined_classes(self, property_iri: str) -> set[str]:
        """The classes of the maps the joins of a relationship reach, from every class that maps it."""
        return {
            target
            for cls in self.property_classes.get(property_iri, ())
            for target in self.joins.get(cls, {}).get(property_iri, ())
        }


def _physical_names_from_r2rml(r2rml_content: bytes | str | Graph | None) -> PhysicalNames:
    """Read the physical table and column names of every mapped class from the R2RML.

    The NL-to-SQL class documents (:func:`_accumulate_embeddings`) name tables and
    columns this way, so a label edit cannot rename the table or column the SQL
    writer uses, and deploy writes the same names into the graph as
    ``coa:physicalName`` (:func:`projection_specs`). Empty when there is no R2RML or
    it does not parse.

    A logical table that is an ``rr:sqlQuery`` names no table, since a derived
    relation is not a table NL-to-SQL can name, and a class read from several tables
    or a property read from several columns names none either rather than one of
    them arbitrarily; such a term keeps its label.
    """
    names = PhysicalNames()
    rg = _parse_r2rml(r2rml_content, "physical names")
    if rg is None:
        return names
    reads: dict[Any, tuple[set[str], list[str]]] = {}

    def read_by(pom: Any) -> tuple[set[str], list[str]]:
        """The columns a PredicateObjectMap's object reads (``""`` for one that reads none) and what it maps."""
        if pom not in reads:
            read: set[str] = set()
            for om in rg.objects(pom, _RR.objectMap):
                read |= {_bare_sql_name(c) for c in rg.objects(om, _RR.column)} or {""}
            if not read or (pom, _RR.object, None) in rg:
                read.add("")  # a constant object reads no column
            reads[pom] = (read, _pom_predicates(rg, pom))
        return reads[pom]

    for tmap in rg.subjects(RDF.type, _RR.TriplesMap):
        classes = {str(c) for sm in rg.objects(tmap, _RR.subjectMap) for c in rg.objects(sm, _RR["class"])}
        if not classes:
            continue
        tables = sorted(
            _bare_sql_name(t) for lt in rg.objects(tmap, _RR.logicalTable) for t in rg.objects(lt, _RR.tableName)
        )
        columns: dict[str, str] = {}
        joined: dict[str, set[str]] = {}
        for pom in sorted(rg.objects(tmap, _RR.predicateObjectMap), key=str):
            read, predicates = read_by(pom)
            column = min(read - {""}, default="")
            targets = {
                str(c)
                for om in rg.objects(pom, _RR.objectMap)
                for parent in rg.objects(om, _RR.parentTriplesMap)
                for sm in rg.objects(parent, _RR.subjectMap)
                for c in rg.objects(sm, _RR["class"])
            }
            for predicate in predicates:
                if not columns.get(predicate):
                    columns[predicate] = column
                if targets:
                    joined.setdefault(predicate, set()).update(targets)
        for cls in classes:
            names.tables.setdefault(cls, set()).add(tables[0] if tables else "")
            mapped = names.columns.setdefault(cls, {})
            for predicate, column in columns.items():
                if not mapped.get(predicate):
                    mapped[predicate] = column
                names.property_classes.setdefault(predicate, set()).add(cls)
            for predicate, targets in joined.items():
                names.joins.setdefault(cls, {}).setdefault(predicate, set()).update(targets)
    # Per property across the mapping, of the TriplesMaps it types, as the pass above and the
    # designer's check (``ops.triples_maps_of_class``) read it: an untyped node is no table of
    # the ontology, and a column it names must not blank out a name a TriplesMap does give.
    for tmap in rg.subjects(RDF.type, _RR.TriplesMap):
        for pom in rg.objects(tmap, _RR.predicateObjectMap):
            read, predicates = read_by(pom)
            for predicate in predicates:
                names.property_columns.setdefault(predicate, set()).update(read)
    return names


def schema_subjects(g: Graph) -> tuple[set[URIRef], set[URIRef], set[URIRef]]:
    """Return the named classes, object properties and datatype properties of ``g``.

    Only NAMED subjects count. Foundational ontologies like FIBO declare
    anonymous (blank-node) class expressions (anonymous owl:Restriction /
    owl:unionOf constructs typed as owl:Class), which have no IRI to catalog or
    ground against; projecting them aborted whole module ingests.
    """

    def _named(subjects: Iterable[Any]) -> set[URIRef]:
        return {s for s in subjects if isinstance(s, URIRef)}

    classes = _named(g.subjects(RDF.type, OWL.Class)) | _named(g.subjects(RDF.type, RDFS.Class))
    dt_props = _named(g.subjects(RDF.type, OWL.DatatypeProperty))
    obj_props = (
        _named(g.subjects(RDF.type, OWL.ObjectProperty))
        | _named(g.subjects(RDF.type, RDF.Property))
        | _named(g.subjects(RDF.type, OWL.AnnotationProperty))
        | _named(g.subjects(RDF.type, OWL.FunctionalProperty))
    ) - dt_props
    return classes, obj_props, dt_props


def projection_specs(
    g: Graph,
    classes: set[URIRef],
    obj_props: set[URIRef],
    dt_props: set[URIRef],
    class_to_datasource: dict[str, str],
    *,
    mapped_predicates: Container[str],
    physical_names: PhysicalNames | None = None,
    class_to_graphsource: dict[str, str] | None = None,
    declared_classes: set[URIRef] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build the ``store_classes_batch`` / ``store_properties_batch`` payloads for ``g``.

    Only ``classes`` get a class spec. A superclass, domain or range, and a mapped
    domain or range, may be any class in ``declared_classes``, which defaults to
    ``classes``: a platform foundational load catalogs only its own classes
    (:func:`_catalog_classes`) and keeps its edges to the others.

    A class is ``is_mapped`` when it is a key of ``class_to_datasource``: R2RML
    map membership, see :func:`_class_datasource_map_from_r2rml`. An attribute
    (``owl:DatatypeProperty``) or relationship (``owl:ObjectProperty``) is
    ``unmapped`` when no PredicateObjectMap maps it (it is not in
    ``mapped_predicates``, see :func:`_mapped_predicates_from_r2rml`) although one
    of its ``rdfs:domain`` classes is mapped or, for a relationship, one of its
    ``rdfs:range`` classes: an attribute or relationship added to a mapped class, or
    a relationship into one, without a column or join behind it, which Tier 2 must
    not offer. The range counts because the NL-to-SQL foreign-key walk follows a
    relationship from both ends. Other property kinds (a term typed only
    ``rdf:Property``, ``owl:AnnotationProperty`` or ``owl:FunctionalProperty``) are
    never offered to Tier 2 and are not marked, as the designer's check does not
    list them.

    A class is also ``is_mapped`` when it is a key of ``class_to_graphsource``: an
    import bound it to a graph source (:func:`_class_graphsource_map_from_payload`).
    Only such a class's spec carries ``query_backend`` and ``data_source_id``
    (:func:`_graph_class_markers`). ``unmapped`` reads ``class_to_datasource`` alone:
    a graph class has no R2RML, so no property is marked for being on one or
    reaching one.

    ``physical_name`` is the name ``physical_names`` (:func:`_physical_names_from_r2rml`)
    gives a class read from exactly one table (that table) or a datatype property
    all of whose PredicateObjectMaps read one column (that column); ``""`` for every
    other term, and for every term without ``physical_names``.

    ``mapped_domains`` and ``mapped_ranges`` say where the mapping puts a mapped
    attribute or relationship when its ``rdfs:domain`` or ``rdfs:range`` says
    otherwise, as after the designer moved one up to a parent of its mapped class:
    the classes whose TriplesMaps map it, and for a relationship the classes of the
    maps its joins reach (``rr:parentTriplesMap``; an IRI template names none). Both
    are empty when the domains (or ranges) are exactly those classes, so an unedited
    induction records none. Serve's NL-to-SQL foreign-key walk places the property
    by them, since a parent's table does not hold that column or join.
    """
    names = physical_names or PhysicalNames()
    graph_map = class_to_graphsource or {}
    edge_classes = classes if declared_classes is None else declared_classes

    def any_mapped(prop_uri: URIRef, axis: URIRef) -> bool:
        return any(str(o) in class_to_datasource for o in g.objects(prop_uri, axis))

    def placed(declared: list[str], by_mapping: set[str]) -> list[str]:
        """The classes the mapping puts a property on (or joins it to), when its domain (or range) says otherwise."""
        among = sorted(c for c in by_mapping if URIRef(c) in edge_classes)
        return among if among and set(declared) != set(among) else []

    class_specs: list[dict[str, Any]] = [
        {
            "class_uri": str(cls_uri),
            "labels": [str(o) for o in g.objects(cls_uri, RDFS.label)],
            "comments": _definitions(g, cls_uri),
            "super_classes": [str(o) for o in g.objects(cls_uri, RDFS.subClassOf) if o in edge_classes],
            "is_mapped": str(cls_uri) in class_to_datasource or str(cls_uri) in graph_map,
            "physical_name": names.table_of(str(cls_uri)),
            # Graph markers ride only on graph classes, so a SQL spec keeps the exact
            # keys every GraphStore.store_class already accepts.
            **_graph_class_markers(graph_map.get(str(cls_uri))),
        }
        for cls_uri in classes
    ]
    prop_specs: list[dict[str, Any]] = []
    for prop_uri in obj_props | dt_props:
        prop_defs = _definitions(g, prop_uri)
        # Attributes and relationships only: the kinds serve offers and the designer's check lists.
        relationship = prop_uri in obj_props and (prop_uri, RDF.type, OWL.ObjectProperty) in g
        on_mapped_class = (prop_uri in dt_props or relationship) and (
            any_mapped(prop_uri, RDFS.domain) or (relationship and any_mapped(prop_uri, RDFS.range))
        )
        domains = [str(o) for o in g.objects(prop_uri, RDFS.domain) if o in edge_classes]
        ranges = [str(o) for o in g.objects(prop_uri, RDFS.range) if o in edge_classes]
        attribute_or_relationship = prop_uri in dt_props or relationship
        prop_specs.append(
            {
                "prop_uri": str(prop_uri),
                "label": str(next(g.objects(prop_uri, RDFS.label), "")),
                "comment": prop_defs[0] if prop_defs else "",
                "domains": domains,
                "ranges": ranges,
                "unmapped": str(prop_uri) not in mapped_predicates and on_mapped_class,
                "physical_name": names.column_of(str(prop_uri)) if prop_uri in dt_props else "",
                "mapped_domains": (
                    placed(domains, names.property_classes.get(str(prop_uri), set()))
                    if attribute_or_relationship
                    else []
                ),
                "mapped_ranges": placed(ranges, names.joined_classes(str(prop_uri))) if relationship else [],
            }
        )
    return class_specs, prop_specs


# ── Graph (RDF_SPARQL) binding channel ──────────────────────────────────────
# The graph twin of the R2RML channel above. A graph source has no R2RML, so a
# graph-backed class instead names its registered source with one author
# directive, ``coa_import:dataSourceName``. Import resolves the name and emits the
# server-only ``coa:isMapped`` / ``coa:queryBackend`` / ``coa:dataSourceId`` markers
# from the source record. The directive lives in its own namespace so it survives
# the ``coa:`` anti-forgery strip (it is an input, not a trusted output); it is
# removed before the bulk load so it never reaches the queryable graph.
_DATA_SOURCE_NAME = URIRef(f"{IMPORT_VOCAB_URI}dataSourceName")
_GRAPH_BINDING_VALIDATOR = "graph_source_binding"


def _graph_binding_finding(code: str, message: str, subject: str, source_name: str | None) -> ValidationFinding:
    return ValidationFinding(
        validator=_GRAPH_BINDING_VALIDATOR,
        tier=ValidationTier.tier1_blocking,
        severity=Severity.error,
        code=code,
        message=message,
        subject=subject,
        details={"dataSourceName": source_name} if source_name is not None else None,
    )


def _graph_class_markers(source_id: str | None) -> dict[str, str]:
    """``store_class`` kwargs for a graph-bound class; empty for every other class."""
    if source_id is None:
        return {}
    return {"query_backend": StructuredBackend.RDF_SPARQL.value, "data_source_id": source_id}


def _graph_binding_problem(
    subject_uri: str, values: list[str], is_class: bool, class_to_datasource: dict[str, str]
) -> ValidationFinding | None:
    """The finding for one ``coa_import:dataSourceName`` subject, or None when it binds exactly one name."""
    if not is_class:
        return _graph_binding_finding(
            "graph_source_marker_not_on_class",
            f"coa_import:dataSourceName is only valid on a named owl:Class; {subject_uri} is not one",
            subject_uri,
            values[0] if values else None,
        )
    if len(values) > 1:
        return _graph_binding_finding(
            "graph_source_multiple_names",
            f"Class {subject_uri} names {len(values)} data sources; a class is backed by exactly one",
            subject_uri,
            ", ".join(sorted(values)),
        )
    if not values[0]:
        return _graph_binding_finding(
            "graph_source_name_empty",
            f"Class {subject_uri} has an empty coa_import:dataSourceName",
            subject_uri,
            values[0],
        )
    if subject_uri in class_to_datasource:
        return _graph_binding_finding(
            "graph_source_conflicts_r2rml",
            f"Class {subject_uri} is mapped by R2RML and also names a graph source; "
            "a class is answered by exactly one backend",
            subject_uri,
            values[0],
        )
    return None


def _graph_resolution_findings(names_by_class: dict[str, str], resolved: dict) -> list[ValidationFinding]:
    """One finding per class whose source name did not resolve to exactly one registered graph source."""
    return [
        _graph_binding_finding(
            resolved[name].failure.value, f"Class {class_uri}: {resolved[name].message}", class_uri, name
        )
        for class_uri, name in sorted(names_by_class.items())
        if resolved[name].failure is not None
    ]


def _class_graphsource_map_from_payload(
    g: Graph,
    classes: set,
    namespace: str,
    class_to_datasource: dict[str, str],
) -> dict[str, str]:
    """Map each graph-backed class URI → its resolved ``RDF_SPARQL`` source id.

    Every problem is collected before failing, so one rejected import reports all of
    its bad bindings: a directive on something that is not a named class, several
    names on one class, an empty name, a class that is also the ``rr:class`` of an
    R2RML TriplesMap (a class is answered by exactly one backend), and every name
    that does not resolve to exactly one registered graph source in ``namespace``.
    Any of these rejects the whole import — a graph class is never half-bound.

    Raises:
        IngestValidationError: one class-attributed finding per problem (→ 422).
        IngestStoreError: the sources table could not be read (→ 502).
    """
    subjects = set(g.subjects(_DATA_SOURCE_NAME, None))

    findings: list[ValidationFinding] = []
    names_by_class: dict[str, str] = {}
    for subject in sorted(subjects, key=str):
        values = [str(o).strip() for o in g.objects(subject, _DATA_SOURCE_NAME)]
        problem = _graph_binding_problem(str(subject), values, subject in classes, class_to_datasource)
        if problem is not None:
            findings.append(problem)
        else:
            names_by_class[str(subject)] = values[0]

    if names_by_class:
        try:
            resolved = resolve_graph_sources(names_by_class.values(), namespace)
        except GraphSourceLookupError as e:
            raise IngestStoreError(f"graph source lookup failed: {e}") from e
        findings.extend(_graph_resolution_findings(names_by_class, resolved))

    if findings:
        raise IngestValidationError(
            f"{len(findings)} graph source binding(s) are invalid: "
            + "; ".join(f.message for f in findings[:5])
            + (" …" if len(findings) > 5 else ""),
            findings=findings,
        )
    return {class_uri: str(resolved[name].source_id) for class_uri, name in names_by_class.items()}


def _refuse_existing_backend_conflicts(
    graph_store: GraphStore,
    namespace: str,
    class_to_datasource: dict[str, str],
    class_to_graphsource: dict[str, str],
) -> None:
    """Reject the import when an incoming mapped class is already answered by the other backend in the namespace.

    The payload check only sees this import's R2RML; this one reads the classes other
    imports (or earlier appends) already mapped, so a class never ends up in both the
    SQL and the SPARQL T-Box. Stores without the lookup carry no markers to compare.

    Raises:
        IngestValidationError: one class-attributed finding per conflict (→ 422).
        IngestStoreError: the existing markers could not be read (→ 502).
    """
    lookup = getattr(graph_store, "mapped_class_backends", None)
    incoming = set(class_to_datasource) | set(class_to_graphsource)
    if lookup is None or not incoming:
        return
    try:
        existing = lookup(incoming, namespace)
    except Exception as e:
        # Its own event, apart from the router's ontology_ingest_store_failed: this 502 means
        # only the check's read failed.
        log.warning(
            "ontology_backend_lookup_failed (namespace=%s classes=%d error=%s)",
            namespace,
            len(incoming),
            type(e).__name__,
        )
        raise IngestStoreError(f"existing class backend lookup failed: {e}") from e
    findings: list[ValidationFinding] = []
    for class_uri, backend in sorted(existing.items()):
        if class_uri in class_to_graphsource and backend != StructuredBackend.RDF_SPARQL.value:
            findings.append(
                _graph_binding_finding(
                    "graph_source_conflicts_r2rml",
                    f"Class {class_uri} is already mapped by R2RML in this namespace and cannot also name "
                    "a graph source; a class is answered by exactly one backend",
                    class_uri,
                    None,
                )
            )
        elif class_uri in class_to_datasource and backend == StructuredBackend.RDF_SPARQL.value:
            findings.append(
                _graph_binding_finding(
                    "r2rml_conflicts_graph_source",
                    f"Class {class_uri} is already bound to a graph source in this namespace and cannot also "
                    "be mapped by R2RML; a class is answered by exactly one backend",
                    class_uri,
                    None,
                )
            )
    findings.extend(_graph_source_rebinding_findings(graph_store, namespace, class_to_graphsource, existing))
    if findings:
        raise IngestValidationError(
            f"{len(findings)} class(es) are already answered by another backend or graph source: "
            + "; ".join(f.message for f in findings[:5]),
            findings=findings,
        )


def _graph_source_rebinding_findings(
    graph_store: GraphStore, namespace: str, class_to_graphsource: dict[str, str], existing: dict[str, str]
) -> list[ValidationFinding]:
    """A finding per incoming graph-bound class the namespace already binds to a different graph source.

    Serve picks a graph class's source from the top retrieval hit, so one class bound to two sources
    would be answered from either.
    """
    already_graph = {c for c in class_to_graphsource if existing.get(c) == StructuredBackend.RDF_SPARQL.value}
    lookup = getattr(graph_store, "mapped_class_graph_sources", None)
    if lookup is None or not already_graph:
        return []
    try:
        bound = lookup(already_graph, namespace)
    except Exception as e:
        raise IngestStoreError(f"existing class graph source lookup failed: {e}") from e
    return [
        _graph_binding_finding(
            "graph_source_conflicts_graph_source",
            f"Class {class_uri} is already bound to another graph source in this namespace; "
            "a class is answered by exactly one source",
            class_uri,
            None,
        )
        for class_uri in sorted(already_graph)
        if bound.get(class_uri) and class_to_graphsource[class_uri] not in bound[class_uri]
    ]


def ingest_ontology(
    graph_store: GraphStore,
    vector_store: VectorStore,
    content: bytes | str,
    *,
    namespace: str,
    metadata: IngestMetadata | None = None,
    validate: bool = False,
    allow_append: bool = False,
    source_proposal_id: str | None = None,
    r2rml_content: bytes | str | None = None,
    overwrite_stub: bool = False,
) -> dict:
    """Run the full ingest pipeline.

    Two modes:

    - **Create** (``allow_append=False``, default): enforces single-upload
      semantics. If an ontology with the same ``ontology_id`` already
      exists in the namespace, raises :class:`IngestConflictError`
      without touching any store. This is the mode the ``/upload`` HTTP
      endpoint uses.

    - **Append** (``allow_append=True``): the ontology is allowed to
      already exist; the incoming payload is merged into the existing
      per-ontology named graph. The foundational-ontology load uses this
      mode, and the pre-versioning proposal accept used it to merge
      several induced proposals under one target ontology URI. Specifically:

        * ``create_ontology`` is skipped when the target already
          exists (otherwise it would duplicate the ``dct:created``
          / ``dct:modified`` timestamp triples on each accept).
        * ``store_class`` / ``store_property`` / ``load_turtle`` are
          naturally additive — SPARQL ``INSERT DATA`` and GSP
          ``POST`` merge triples. Identical triples dedup via RDF
          set semantics.
        * Descriptions and alternative labels are the exception: for the
          subjects present in the incoming payload, their live
          ``rdfs:comment`` / ``skos:definition`` / ``skos:altLabel`` are
          removed first (``supersede_annotations``) so the incoming
          values REPLACE them. Other subjects and all relationship
          axioms remain additive.
        * The registry row's ``source_proposals`` list grows with
          every append, and class/property/axiom/embedding counts
          accumulate via DynamoDB ``ADD``. Counts are cumulative
          across all appends — they do not collapse to the dedup'd
          graph cardinality.

    ``source_proposal_id`` is recorded on the registry row when the
    append mode is driven by a proposal. It's the tracking key so the
    row knows which proposals contributed.

    Returns a dict with the shape::

        {
          "ontology_id": str,
          "namespace": str,
          "graph_uri": str,
          "class_count": int,            # counts in THIS payload
          "property_count": int,
          "axiom_count": int,
          "turtle_load": {...},
          "embeddings": {...},
          "registry": {...},             # current registry row after the write
          "appended": bool,              # True if this was an append
          "superseded_annotation_count": int,  # live comment/altLabel triples
                                         # replaced on append; 0 on create
          "superseded_embedding_count": int,   # stale embeddings of the incoming
                                         # subjects retired on append; 0 on create
        }
    """
    md = metadata or IngestMetadata()
    text = content.decode("utf-8") if isinstance(content, bytes) else content

    # ── 1. Parse ────────────────────────────────────────────────────────
    # The declared format (md.format) can be wrong: a server may content-negotiate
    # and return e.g. JSON-LD even though the catalog/record says rdf+xml (FOAF does
    # this). Try the declared format first, then fall back to a format sniffed from
    # the actual bytes so a stale format hint doesn't drop the whole load.
    declared_fmt = _RDFLIB_FORMATS.get((md.format or "turtle").lower(), "turtle")
    sniffed_fmt = _sniff_rdf_format(text)
    candidates = [declared_fmt] + ([sniffed_fmt] if sniffed_fmt and sniffed_fmt != declared_fmt else [])
    g = Graph()
    last_err: Exception | None = None
    for fmt in candidates:
        try:
            if fmt == "json-ld":
                refuse_remote_jsonld_contexts(text)
            g.parse(data=text, format=fmt)
            last_err = None
            break
        except RemoteJsonLdContextError:
            raise
        except Exception as e:  # noqa: BLE001 — try the next candidate format
            last_err = e
    if last_err is not None:
        raise IngestParseError(f"Invalid {md.format or 'turtle'} input: {last_err}") from last_err

    # ── 1b. Strip any caller-supplied coa: trust markers ────────────────
    # ``coa:isMapped`` / ``coa:queryBackend`` / ``coa:dataSourceId`` are
    # TRUST-BOUNDARY markers: the serve Tier-2 gate treats a class carrying them as
    # structured-answerable and routes on them. They must be derivable ONLY
    # server-side (from R2RML for SQL, from a resolved ``coa_import:dataSourceName``
    # for graph), never asserted by the payload. Left in place, a user-uploaded
    # ontology could FORGE ``<Class> coa:isMapped true`` and, since the raw Turtle
    # is bulk-loaded verbatim (step 6), that forged triple would be queryable by
    # the serve gate and force an unbacked class into the structured-query prompt.
    # Strip them here so only store_class can (re)emit them. The coa_import:
    # directive is NOT stripped here — it is consumed below, then removed (step 6).
    # ``coa:physicalName``, the table or column serve's foreign-key walk names a
    # mapped term by, and ``coa:mappedDomain`` / ``coa:mappedRange``, where it places
    # one, are derived from the R2RML the same way and stripped with them. The
    # governed-metric vocabulary goes too: only metric-service writes governed metrics.
    stripped_markers = _strip_derived_markers(g)
    if stripped_markers:
        log.warning(
            "ingest: stripped %d caller-supplied coa:isMapped, coa:physicalName, coa:mappedDomain, "
            "coa:mappedRange, coa:queryBackend, coa:dataSourceId or governed-metric triple(s); they are "
            "server-derived only (ontology_id=%s namespace=%s)",
            stripped_markers,
            md.ontology_id or "?",
            namespace,
        )

    # ── 2. Resolve ontology_id ──────────────────────────────────────────
    ontology_id = _resolve_ontology_id(md.ontology_id, g)

    # Edges may point at any declared class; ``classes`` (what is cataloged) is narrowed below.
    declared_classes, obj_props, dt_props = schema_subjects(g)

    title = md.title or _first_literal(g, ontology_id, RDFS.label) or _local_name(ontology_id)
    description = md.description or _first_literal(g, ontology_id, RDFS.comment)

    # The R2RML mapping is parsed once. It decides which classes are mapped and
    # which properties of a mapped class carry the ``coa:isMapped false`` marker (no
    # PredicateObjectMap behind them), and gives the NL-to-SQL class documents, and
    # the ``coa:physicalName`` markers, their table and column names.
    mapping = _parse_r2rml(r2rml_content, "class markers, property markers and table names")
    class_to_datasource: dict[str, str] = _class_datasource_map_from_r2rml(mapping)
    mapped_predicates = _mapped_predicates_from_r2rml(mapping)
    physical_names = _physical_names_from_r2rml(mapping)
    # The graph twin: classes bound to a registered RDF_SPARQL source by name. Empty
    # for every ontology without the directive, so SQL and legacy imports are
    # unaffected. Validated before ANY write, so a bad binding rejects the import
    # whole. Built before narrowing, so a bound foreign class is kept like a mapped one.
    # NOTE: append (proposal-accept) payloads are induced and never carry the
    # directive; re-binding a class through an append would add a second
    # coa:dataSourceId rather than replace the first.
    class_to_graphsource: dict[str, str] = _class_graphsource_map_from_payload(
        g, declared_classes, namespace, class_to_datasource
    )
    _refuse_existing_backend_conflicts(graph_store, namespace, class_to_datasource, class_to_graphsource)
    classes = _catalog_classes(
        declared_classes,
        ontology_id,
        md.platform_foundational,
        mapped=set(class_to_datasource) | set(class_to_graphsource),
        namespace=namespace,
    )

    # ── 3. Tier-1 validators (optional) ─────────────────────────────────
    if validate:
        findings = _run_tier1_validators(g)
        blocking = [f for f in findings if getattr(f, "severity", None) == "error"]
        if blocking:
            raise IngestValidationError(
                f"Tier-1 validation found {len(blocking)} blocking issue(s).",
                findings=findings,
            )

    # ── 4. Conflict / append branching ─────────────────────────────────
    existing = dynamo_store.get_ontology_registry(namespace, ontology_id)
    # The async upload path writes an "ingesting" STUB row up-front (so the row
    # shows immediately in the ontologies list with a spinner). That stub is NOT
    # a real conflict — this same ingest call is what fills it in. Treat a stub
    # as overwritable so the fresh-write path below replaces it cleanly.
    existing_is_stub = existing is not None and existing.get("status") == ONTOLOGY_STATUS_INGESTING
    if existing and not allow_append and not (overwrite_stub and existing_is_stub):
        raise IngestConflictError(
            f"Ontology {ontology_id!r} already exists in namespace {namespace!r}. Delete it first to re-upload."
        )
    # Append only when a REAL (non-stub) row exists — never treat our own stub as
    # an append target (that would skip create_ontology + accumulate onto zeros).
    appending = bool(existing) and allow_append and not existing_is_stub

    # ── 4a. Retire stale embeddings on append ─────────────────────────────
    # FIRST write of the append, deliberately: the vector store is the least
    # reliable dependency here, so it is the one to fail on while NOTHING has
    # been written to the graph. Ordering this after the graph supersession (as
    # a first cut did) meant a vector-store outage left the graph carrying the
    # steward's text while the index still served the AI text's embedding —
    # exactly the graph/index disagreement this step exists to prevent. The
    # embeddings being retired are those of the subjects this payload
    # re-defines (re-embedded in step 7); the earlier accept indexed the AI
    # description, and AOSS has no
    # client-supplied _id, so delete-then-add is the only way to REPLACE rather
    # than accumulate on re-accept.
    # Same scoping as 4b: exactly the incoming subjects; co-merged proposals'
    # embeddings are untouched. Skipped on a fresh ingest — nothing to retire.
    superseded_embedding_count = 0
    if appending:
        superseded_embedding_count = _supersede_incoming_embeddings(
            vector_store, namespace, ontology_id, declared_classes | obj_props | dt_props
        )

    # ── 4b. Supersede annotations on append ───────────────────────────────
    # Every write below is additive (INSERT DATA / GSP POST), so before them
    # drop the LIVE descriptions and alt-labels of exactly the subjects this
    # payload is about to (re)define. The incoming values then replace the
    # earlier generation instead of standing beside it. Scoped to the incoming
    # subjects only, so a co-merged proposal's classes in the same ontology are
    # untouched; and to annotation predicates only, so relationship axioms
    # survive (see _SUPERSEDED_ANNOTATION_PREDICATES). Skipped on a fresh
    # ingest — there is nothing live to supersede.
    superseded_count = 0
    if appending:
        superseded_count = _supersede_incoming_annotations(
            graph_store, ontology_id, declared_classes | obj_props | dt_props
        )

    # ── 5. Catalog projection ───────────────────────────────────────────
    _s1 = time.perf_counter()
    if not appending:
        graph_store.create_ontology(
            {
                "uri": ontology_id,
                "title": title,
                "ontology_type": md.ontology_type,
                "description": description or f"Imported ontology ({md.source})",
                "version": md.version,
                "license": md.license,
                "license_tier": md.license_tier,
                "source_registry": md.source_registry,
                "source_url": md.source_url,
                "format": md.format or "turtle",
                "domain_tags": md.domain_tags or [],
                "imports": md.imports or [],
            }
        )

    mapped_class_count = sum(
        1 for cls_uri in classes if str(cls_uri) in class_to_datasource or str(cls_uri) in class_to_graphsource
    )
    # Batch the class projection into a few chunked INSERTs when the backend
    # supports it (Neptune DB), instead of one HTTP round-trip per class. Falls
    # back to per-class store_class for backends without the batch method (NA).
    class_specs, prop_specs = projection_specs(
        g,
        classes,
        obj_props,
        dt_props,
        class_to_datasource,
        mapped_predicates=mapped_predicates,
        physical_names=physical_names,
        class_to_graphsource=class_to_graphsource,
        declared_classes=declared_classes,
    )
    # Roll back the ontology on any class/property projection failure — but ONLY
    # on a fresh ingest (an append's pre-existing state is live and must not be
    # wiped on a transient failure). Neptune DB has no multi-statement
    # transaction, so a batch that fails on chunk 2 of 3 (or a per-item loop that
    # throws partway) leaves earlier writes committed; without this the graph is
    # left with a partial class/property set. This mirrors the load_turtle
    try:
        if hasattr(graph_store, "store_classes_batch"):
            graph_store.store_classes_batch(ontology_uri=ontology_id, classes=class_specs)
        else:
            for spec in class_specs:
                graph_store.store_class(ontology_uri=ontology_id, **spec)
    except Exception as e:
        if not appending:
            try:
                graph_store.delete_ontology(ontology_id)
            except Exception:  # pragma: no cover — best effort
                log.exception("cleanup delete_ontology after class projection failure")
        raise IngestStoreError(f"class projection failed: {e}") from e
    # Observability for the Tier-2 answerability marker. A class is hidden from
    # the structured-query path unless it is mapped, so a mismatch here is the
    # single signal that a namespace will be (partly or wholly) "dark" to Tier-2.
    # Emitted always so operators can see it; WARNING when R2RML was supplied
    # (i.e. a structured ingest) yet ZERO classes came out mapped — the canary
    # for "structured namespace accepted but Tier-2 will return nothing" (e.g.
    # malformed/empty R2RML, or a catalog that dropped every rr:class).
    if class_to_datasource and mapped_class_count == 0:
        log.warning(
            "ingest: 0 of %d classes are Tier-2-mapped despite R2RML being supplied "
            "(ontology_id=%s namespace=%s) — the namespace will be DARK to the structured "
            "query path; check the R2RML for rr:class TriplesMaps.",
            len(classes),
            ontology_id,
            namespace,
        )
    else:
        log.info(
            "ingest: Tier-2 mapped %d/%d classes (ontology_id=%s namespace=%s)",
            mapped_class_count,
            len(classes),
            ontology_id,
            namespace,
        )

    # Same fresh-ingest rollback as the class projection above: a partial
    # property write (batch chunk or per-item loop failing partway) must not
    # leave a half-projected ontology behind.
    try:
        if hasattr(graph_store, "store_properties_batch"):
            graph_store.store_properties_batch(ontology_uri=ontology_id, properties=prop_specs)
        else:
            for spec in prop_specs:
                graph_store.store_property(ontology_uri=ontology_id, **spec)
    except Exception as e:
        if not appending:
            try:
                graph_store.delete_ontology(ontology_id)
            except Exception:  # pragma: no cover — best effort
                log.exception("cleanup delete_ontology after property projection failure")
        raise IngestStoreError(f"property projection failed: {e}") from e

    log.info(
        "ingest: step1 catalog projection %.0fms (classes=%d props=%d)",
        (time.perf_counter() - _s1) * 1000,
        len(classes),
        len(obj_props) + len(dt_props),
    )

    # ── 6. Raw Turtle bulk-load ─────────────────────────────────────────
    # Strip any triple whose object is an empty blank node before
    # serialising for the backend. Opus-generated induced ontologies
    # sometimes emit ``rdfs:subClassOf [ ]`` to mean "no superclass",
    # which rdflib parses happily but Neptune's strict RDF 1.1 parser
    # rejects as ``Invalid syntax`` on GSP POST.
    stripped = _strip_dangling_bnode_objects(g)
    if stripped:
        log.info("ingest: stripped %d dangling-bnode triples before load_turtle", stripped)
    # The coa_import: directives have been consumed into class_specs and the
    # embedding map; they are inputs, not ontology content, so keep them out of the
    # queryable graph (an author's source name would otherwise be readable back).
    _strip_import_directives(g)

    # Always serialise from the cleaned rdflib graph — we cannot reuse
    # the caller's original bytes verbatim because those may still
    # contain the dangling BNode constructs we just removed.
    try:
        turtle = g.serialize(format="turtle")
    except Exception as e:
        raise IngestStoreError(f"Could not serialize to Turtle for bulk load: {e}") from e

    _s2 = time.perf_counter()
    try:
        load_result = graph_store.load_turtle(ontology_uri=ontology_id, turtle=turtle)
    except Exception as e:
        # Roll back the catalog writes — but ONLY if this is a fresh
        # ingest. On append the pre-existing state is live and
        # non-recoverable; we must not wipe it on a transient load
        # failure.
        if not appending:
            try:
                graph_store.delete_ontology(ontology_id)
            except Exception:  # pragma: no cover — best effort
                log.exception("cleanup delete_ontology after load_turtle failure")
        raise IngestStoreError(f"load_turtle failed: {e}") from e
    log.info(
        "ingest: step2 load_turtle %.0fms (bytes=%d, status=%s)",
        (time.perf_counter() - _s2) * 1000,
        len(turtle.encode("utf-8")),
        load_result.get("status") if isinstance(load_result, dict) else "?",
    )

    # ── 7. Embedding accumulation (shared vector index per namespace) ──
    _s3 = time.perf_counter()
    embedding_result = _accumulate_embeddings(
        vector_store=vector_store,
        graph=g,
        ontology_id=ontology_id,
        classes=classes,
        obj_props=obj_props,
        dt_props=dt_props,
        namespace=namespace,
        # One id per class: the R2RML and graph channels are exclusive (enforced
        # by _class_graphsource_map_from_payload).
        class_to_datasource={**class_to_datasource, **class_to_graphsource},
        class_to_graphsource=class_to_graphsource,
        physical_names=physical_names,
    )
    log.info(
        "ingest: step3 accumulate_embeddings %.0fms (%s)",
        (time.perf_counter() - _s3) * 1000,
        embedding_result.get("status"),
    )

    if embedding_result.get("status") == "error":
        raise IngestStoreError(f"Embedding accumulation failed: {embedding_result.get('error', 'unknown')}")

    # ── 8. Graph-store ontology metadata update ─────────────────────────
    # On a fresh ingest we overwrite the counts on the graph node to
    # reflect what was just loaded. On append we leave the graph node's
    # counts alone — the DDB registry holds the cumulative state, which
    # is more accurate than the first-proposal snapshot.
    if not appending:
        graph_store.update_ontology(
            ontology_id,
            {
                "class_count": len(classes),
                "property_count": len(obj_props) + len(dt_props),
                "axiom_count": len(g),
                "parse_status": "ok",
            },
        )

    graph_uri = _derive_graph_uri_for_response(graph_store, ontology_id, namespace, load_result)

    # ── 9. Namespace registry write (fully-ingested marker) ─────────────
    dynamo_store.put_namespace_meta(
        namespace,
        data={
            "backend": os.getenv("WORKBENCH_BACKEND", "opensearch_neptune"),
            "embedding_model_id": embedding_result.get("model_id")
            or os.getenv("BEDROCK_EMBED_MODEL_ID", DEFAULT_EMBED_MODEL_ID),
            "embedding_dimensions": int(os.getenv("BEDROCK_EMBED_DIMENSIONS", "1024")),
            "embedding_index": embedding_result.get("index"),
            "graph_uri_prefix": _graph_uri_prefix_for_response(graph_uri),
        },
    )
    if appending:
        # Atomic accumulate: bump counts, append this proposal id to the
        # source_proposals list, refresh timestamps. Preserve the row's
        # ``source`` / ``ontology_type`` / ``title`` / etc. from the
        # initial create.
        registry_row = dynamo_store.extend_ontology_registry(
            namespace,
            ontology_id,
            add_class_count=len(classes),
            add_property_count=len(obj_props) + len(dt_props),
            add_axiom_count=len(g),
            add_embedding_count=embedding_result.get("count") or 0,
            source_proposal=source_proposal_id,
            # Flip parse_status to "ok" on the append/foundational-load path too.
            # The initial create writes "pending"; without setting it here the row
            # (and the ontologies-table ingest indicator) stays "pending" forever
            # after a successful load. The fresh-write branch below sets it too.
            parse_status="ok",
            last_fetched=datetime.now(UTC).isoformat(),
        )
    else:
        registry_row = dynamo_store.put_ontology_registry(
            namespace,
            ontology_id,
            {
                "uri": ontology_id,
                "title": title,
                "description": description,
                "ontology_type": md.ontology_type,
                "version": md.version,
                "version_iri": md.version_iri,
                "license": md.license,
                "license_tier": md.license_tier,
                "source_registry": md.source_registry,
                "source_url": md.source_url,
                "format": md.format or "turtle",
                "domain_tags": md.domain_tags or [],
                "imports": md.imports or [],
                "file_path": md.file_path,
                "source": md.source,
                "source_proposals": [source_proposal_id] if source_proposal_id else [],
                "graph_uri": graph_uri,
                "embedding_index": embedding_result.get("index"),
                "embedding_model_id": embedding_result.get("model_id"),
                "embedding_count": embedding_result.get("count"),
                "class_count": len(classes),
                "property_count": len(obj_props) + len(dt_props),
                "axiom_count": len(g),
                "parse_status": "ok",
                "last_fetched": datetime.now(UTC).isoformat(),
            },
        )

    return {
        "ontology_id": ontology_id,
        "namespace": namespace,
        "graph_uri": graph_uri,
        "class_count": len(classes),
        # Tier-2 answerability: how many of `class_count` carry coa:isMapped.
        # 0 (with a non-empty ontology) means the namespace is dark to the
        # structured-query path — callers/tests can assert on this.
        "mapped_class_count": mapped_class_count,
        "superseded_annotation_count": superseded_count,
        "superseded_embedding_count": superseded_embedding_count,
        "property_count": len(obj_props) + len(dt_props),
        "axiom_count": len(g),
        "turtle_load": load_result,
        "embeddings": embedding_result,
        "registry": _strip_dynamo_internals(registry_row),
        "appended": appending,
    }


# ── Embedding readiness ──────────────────────────────────────────────────

EMBEDDING_SEARCHABLE_STALL_TIMEOUT_S = float(os.getenv("INGEST_EMBEDDING_READY_TIMEOUT_S", "120"))
EMBEDDING_SEARCHABLE_POLL_S = float(os.getenv("INGEST_EMBEDDING_READY_POLL_S", "3"))


def wait_for_embeddings_searchable(
    *,
    vector_store: VectorStore,
    ontology_id: str,
    namespace: str,
    expected_uris: list[str],
    stall_timeout_s: float = EMBEDDING_SEARCHABLE_STALL_TIMEOUT_S,
    poll_s: float = EMBEDDING_SEARCHABLE_POLL_S,
    on_progress: Callable[[int, int], None] | None = None,
) -> bool:
    """Block until every URI in ``expected_uris`` is searchable in the vector index.

    Polls :meth:`VectorStore.list_searchable_entity_uris` (URI-only, vectors
    excluded) and checks that the set of indexed ``entity_uri`` values covers
    the full set written during this ingest. Returns ``True`` once covered.

    ``stall_timeout_s`` is a *no-progress* deadline, not a total wall-clock
    cap: it resets on every iteration that observes more embeddings searchable
    than the previous best. Returns ``False`` only after ``stall_timeout_s``
    elapses with no new embedding appearing — i.e. the index is genuinely
    stuck, not merely slow. This lets a large ontology that's syncing steadily
    take as long as it needs while still bailing out of a truly wedged sync.

    ``on_progress(searchable, total)`` — optional, called once per iteration that
    observes FORWARD PROGRESS. Because this wait has no total wall-clock cap, a
    large-but-healthy sync can outlive a stale-sweep's window; the deployment
    passes a callback that checkpoints it (refreshing its deploy lock) so a live
    sync is never mistaken for a dead worker and swept out from under itself.
    Callback errors are swallowed: a failed heartbeat must not abort a healthy wait.

    Never raises — a probe error is treated as "no progress this iteration"
    and retried until the stall deadline. Returns ``False`` on a genuine stall.

    IMPORTANT — a ``False`` return means LOSS, not benign lag. This wait runs
    only AFTER :func:`_accumulate_embeddings` has confirmed the vector store
    acknowledged every write (``bulk_with_retry`` raises on any doc that fails
    to land). So the docs are known-acknowledged before we start
    polling; if after ``stall_timeout_s`` of no forward progress some URIs are
    STILL not searchable, that is an index that will not converge (a dropped
    write that slipped past acknowledgement, or an index-health problem), NOT a
    write that simply hasn't happened yet. Callers on a correctness-critical
    path (deploying an ontology version) MUST treat ``False`` as fatal rather
    than "lagged" (see :mod:`coa_ontology.versions.deploy`). The bool return is
    retained because non-critical callers legitimately proceed on a slow index,
    but the meaning of ``False`` is "did not converge", not "fine, just slow".
    ``expected_uris`` is the exact list returned under ``embeddings.entity_uris``
    by :func:`ingest_ontology`.
    """
    expected = {u for u in expected_uris if u}
    if not expected:
        return True

    best_present = -1  # forces the first successful probe to count as progress
    stall_deadline = time.perf_counter() + stall_timeout_s
    attempt = 0
    while True:
        attempt += 1
        missing = expected
        try:
            present = set(vector_store.list_searchable_entity_uris(ontology_id, namespace=namespace))
            searchable = len(expected & present)
            missing = expected - present
            if not missing:
                log.info(
                    "ingest: all %d embeddings searchable for %s (after %d poll(s))",
                    len(expected),
                    ontology_id,
                    attempt,
                )
                return True
            # Reset the stall deadline whenever forward progress is observed.
            if searchable > best_present:
                best_present = searchable
                stall_deadline = time.perf_counter() + stall_timeout_s
                log.info(
                    "ingest: embedding sync progress for %s — %d/%d searchable (stall timer reset)",
                    ontology_id,
                    searchable,
                    len(expected),
                )
                if on_progress is not None:
                    try:
                        on_progress(searchable, len(expected))
                    except Exception as cb_err:  # noqa: BLE001 — heartbeat is best-effort
                        log.warning("ingest: embedding-sync progress callback failed: %s", cb_err)
        except Exception as e:  # noqa: BLE001 — transient probe failure → retry until the stall deadline
            log.warning("ingest: embedding readiness probe failed (attempt %d): %s", attempt, e)

        if time.perf_counter() >= stall_deadline:
            log.error(
                "ingest: embedding sync did NOT converge for %s — no progress for %.0fs, "
                "%d of %d still not searchable. The writes were acknowledged, so this is a "
                "convergence/loss failure, not benign lag; correctness-critical callers treat "
                "this as fatal.",
                ontology_id,
                stall_timeout_s,
                len(missing),
                len(expected),
            )
            return False
        time.sleep(poll_s)


def _is_index_not_found(exc: Exception) -> bool:
    """True if ``exc`` indicates the vector index doesn't exist.

    Backend-agnostic (no hard opensearchpy dependency here): match on the
    exception class name / message so a missing index — which for a *deletion*
    wait means the embeddings are definitively gone — is recognized without
    coupling ``ingest`` to a specific vector backend's exception types.
    """
    name = type(exc).__name__
    msg = str(exc).lower()
    return (
        name in ("NotFoundError", "IndexNotFoundError")
        or "index_not_found" in msg
        or "no such index" in msg
        or "resource_not_found" in msg
    )


def wait_for_embeddings_deleted(
    *,
    vector_store: VectorStore,
    ontology_id: str,
    namespace: str,
    deleted_uris: list[str],
    stall_timeout_s: float = EMBEDDING_SEARCHABLE_STALL_TIMEOUT_S,
    poll_s: float = EMBEDDING_SEARCHABLE_POLL_S,
) -> bool:
    """Block until none of ``deleted_uris`` are searchable in the vector index.

    The inverse of :func:`wait_for_embeddings_searchable`: after an ontology's
    embeddings are deleted, AOSS is eventually consistent, so a query issued
    immediately after the delete could still return the just-deleted vectors.
    This polls :meth:`VectorStore.list_searchable_entity_uris` and waits until
    every URI in ``deleted_uris`` has disappeared from the index — i.e. the
    deletions are actually reflected in search results.

    ``deleted_uris`` is the exact set of entity_uris that were present for the
    ontology at delete time (captured before the delete). ``stall_timeout_s``
    is a *no-progress* deadline (resets whenever more of the deleted URIs
    disappear), not a total wall-clock cap — so a large deletion that's
    propagating steadily takes as long as it needs while a genuinely wedged
    index still bails out.

    Never raises — a probe error is treated as "no progress this iteration"
    and retried; a stall is logged but does not fail the caller (the docs are
    deleted durably; only their search-result visibility lagged).
    """
    remaining_target = {u for u in deleted_uris if u}
    if not remaining_target:
        return True

    best_gone = -1  # forces the first successful probe to count as progress
    stall_deadline = time.perf_counter() + stall_timeout_s
    attempt = 0
    while True:
        attempt += 1
        still_present = remaining_target
        try:
            present = set(vector_store.list_searchable_entity_uris(ontology_id, namespace=namespace))
            still_present = remaining_target & present
            gone = len(remaining_target) - len(still_present)
            if not still_present:
                log.info(
                    "delete: all %d embeddings no longer searchable for %s (after %d poll(s))",
                    len(remaining_target),
                    ontology_id,
                    attempt,
                )
                return True
            # Reset the stall deadline whenever more deleted URIs disappear.
            if gone > best_gone:
                best_gone = gone
                stall_deadline = time.perf_counter() + stall_timeout_s
                log.info(
                    "delete: embedding removal progress for %s — %d/%d no longer searchable (stall timer reset)",
                    ontology_id,
                    gone,
                    len(remaining_target),
                )
        except Exception as e:  # noqa: BLE001
            # A "not found" (missing index) means there's nothing left to be
            # searchable — the embeddings are definitively gone, so treat it as
            # success rather than burning the whole stall timeout retrying. Any
            # other probe error is transient → retry until the stall deadline.
            if _is_index_not_found(e):
                log.info(
                    "delete: vector index gone for %s — embeddings not searchable (after %d poll(s))",
                    ontology_id,
                    attempt,
                )
                return True
            log.warning("delete: embedding removal probe failed (attempt %d): %s", attempt, e)

        if time.perf_counter() >= stall_deadline:
            log.warning(
                "delete: embedding removal stalled for %s — no progress for %.0fs, "
                "%d of %d still searchable (deleted durably; search visibility lagged)",
                ontology_id,
                stall_timeout_s,
                len(still_present),
                len(remaining_target),
            )
            return False
        time.sleep(poll_s)


def ingest_ontology_and_wait(
    graph_store: GraphStore,
    vector_store: VectorStore,
    content: bytes | str,
    *,
    namespace: str,
    metadata: IngestMetadata | None = None,
    validate: bool = False,
    allow_append: bool = False,
    source_proposal_id: str | None = None,
    on_embeddings_sync: Callable[[], None] | None = None,
    overwrite_stub: bool = False,
) -> dict:
    """Run :func:`ingest_ontology`, then block until its embeddings are searchable.

    The single entry point for ontology *loading* (foundational/grounding
    load, async S3 import, sync upload) — every loader writes embeddings the
    same way and must wait out the AOSS eventual-consistency window before a
    grounding/serve call can rely on them. Consolidates the previously
    duplicated ``ingest_ontology(...) → extract entity_uris → wait`` blocks so
    the readiness contract lives in exactly one place.

    ``on_embeddings_sync`` is an optional hook invoked immediately before the
    wait begins — callers that expose an "embeddings syncing" status (e.g. the
    async ingest job's ``EMBEDDINGS_SYNC`` state) record it here. It runs only
    when there is at least one embedding to wait for.

    Returns the :func:`ingest_ontology` result dict unchanged, so callers keep
    reading ``result["registry"]`` / ``result["embeddings"]`` exactly as before.

    Note: deploying an ontology version deliberately does NOT route through
    here: it computes and replaces the embeddings itself and calls
    :func:`wait_for_embeddings_searchable` directly.
    """
    result = ingest_ontology(
        graph_store=graph_store,
        vector_store=vector_store,
        content=content,
        namespace=namespace,
        metadata=metadata,
        validate=validate,
        allow_append=allow_append,
        source_proposal_id=source_proposal_id,
        overwrite_stub=overwrite_stub,
    )

    embedded_uris = (result.get("embeddings") or {}).get("entity_uris", [])
    if embedded_uris and on_embeddings_sync is not None:
        on_embeddings_sync()
    wait_for_embeddings_searchable(
        vector_store=vector_store,
        ontology_id=result["ontology_id"],
        namespace=namespace,
        expected_uris=embedded_uris,
    )
    return result


# ── Helpers ─────────────────────────────────────────────────────────────


def _extract_ontology_iri(g: Graph) -> str | None:
    """Return the first ``owl:Ontology`` subject, if any."""
    for s in g.subjects(RDF.type, OWL.Ontology):
        return str(s)
    return None


def _catalog_classes(
    classes: set[URIRef], ontology_id: str, platform_foundational: bool, *, mapped: set[str], namespace: str
) -> set[URIRef]:
    """Return the declared classes to catalog and embed under ``ontology_id``.

    A platform foundational load (e.g. schema.org, which also declares
    ``foaf:Person``) keeps only classes in the ontology's namespace, plus mapped
    or graph-bound ones; an IRI without a trailing ``/`` or ``#`` matches either.
    Every class is kept unless the own-namespace ones are the majority, since an
    ontology IRI is not always its classes' namespace (``.../bfo.owl``). Neptune
    Analytics drops an edge to a skipped class unless that class is cataloged.
    """
    if not platform_foundational:
        return classes
    prefixes = (ontology_id,) if ontology_id.endswith(("/", "#")) else (f"{ontology_id}#", f"{ontology_id}/")
    own = {c for c in classes if str(c).startswith(prefixes)}
    if len(own) * 2 <= len(classes):
        return classes
    own |= {c for c in classes if str(c) in mapped}
    if len(own) < len(classes):
        log.info(
            "ingest: not cataloging %d class(es) outside the ontology IRI (ontology_id=%s namespace=%s, e.g. %s); "
            "edges to them survive only where the raw Turtle is loaded "
            "or the class is already cataloged in this namespace",
            len(classes) - len(own),
            ontology_id,
            namespace,
            sorted(str(c) for c in classes - own)[:5],
        )
    return own


def _first_literal(g: Graph, subject: str, predicate) -> str | None:
    for o in g.objects(URIRef(subject), predicate):
        s = str(o).strip()
        if s:
            return s
    return None


def _local_name(uri: str) -> str:
    tail = uri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
    return tail or uri


def _split_camel(s: str) -> str:
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", s)


def _run_tier1_validators(g: Graph) -> list[Any]:
    """Run the blocking-tier validators on a parsed rdflib graph."""
    from coa_ontology.validation.validators.tier1 import (
        ConnectivityValidator,
        ConsistencyValidator,
        SHACLValidator,
        TaxonomyCycleValidator,
    )

    findings: list[Any] = []
    for v in (
        ConsistencyValidator(),
        TaxonomyCycleValidator(),
        ConnectivityValidator(),
        SHACLValidator(),
    ):
        try:
            findings.extend(v.validate(g))
        except Exception as e:  # pragma: no cover — tier-1 validators shouldn't raise
            log.warning("validator %s raised: %s", v.__class__.__name__, e)
    return findings


def _backend_fields(entity_type: str, uri: str, graph_map: dict[str, str]) -> dict[str, str]:
    """``query_backend`` for a graph-backed class document; empty for every other document (absent == SQL)."""
    return {"query_backend": StructuredBackend.RDF_SPARQL.value} if entity_type == "class" and uri in graph_map else {}


def _accumulate_embeddings(
    *,
    vector_store: VectorStore,
    graph: Graph,
    ontology_id: str,
    classes: set,
    obj_props: set,
    dt_props: set,
    namespace: str,
    class_to_datasource: dict[str, str] | None = None,
    physical_names: PhysicalNames | None = None,
    before_store: Callable[[], None] | None = None,
    class_to_graphsource: dict[str, str] | None = None,
) -> dict:
    """Embed every class + property and upsert into the namespace's vector index.

    A class in ``class_to_graphsource`` is graph-backed: its document also gets
    ``query_backend = "RDF_SPARQL"``, the retrieval-side twin of the T-Box
    ``coa:queryBackend`` gate. Every other document omits the field (absent == SQL).

    The shared index per namespace is owned by the ``VectorStore`` —
    ``store_embeddings_batch`` carries ``namespace`` on each item so
    backends that shard by namespace (OpenSearch index, Neptune
    Analytics namespace-scoped vertex) write into the correct bucket.

    ``physical_names`` (:func:`_physical_names_from_r2rml`) makes the document of
    each mapped class follow its R2RML; see ``_class_text_for``. NL-to-SQL executes
    the names written after ``Table:`` and in ``Columns:``, so those come from the
    mapping and not from a label a steward edited. Without it every class
    document is built from the TBox alone.

    Each column comment is cut to ``_MAX_COLUMN_COMMENT_EMBED_CHARS`` characters in
    the embedded text and to ``_MAX_COLUMN_COMMENT_CHARS`` in the stored
    ``context_text`` (the NL→SQL prompt text), except that a column marked with
    ``DEFINITION_SOURCE`` keeps its whole comment in ``context_text``.
    ``before_store`` runs after every vector is computed and before any is
    written — a caller replacing existing embeddings deletes the old ones there,
    so the window in which the entities have no embedding is only the write.
    """
    from coa_ontology.bedrock_embeddings import BedrockEmbeddingClient

    def _text_for(uri) -> str:
        labels = [str(o) for o in graph.objects(uri, RDFS.label)]
        # Pull definitions from rdfs:comment AND skos:definition (FIBO et al.)
        # so the embedding captures the class's meaning, not just its label.
        comments = _definitions(graph, uri)
        # skos:altLabel carries source synonyms — include them so the embedding
        # captures alternative names the source curated.
        alt_labels = [str(o) for o in graph.objects(uri, SKOS.altLabel)]
        # Glossary terms are retrieval vocabulary: a question phrased in a
        # glossary term should find the class. Tags are not embedded: generic
        # tags ("identifier", "financial") make unrelated terms look alike.
        steward_terms = _literals(uri, GLOSSARY_TERM)
        label_text = " ".join(_split_camel(lbl) for lbl in labels) or _split_camel(_local_name(str(uri)))
        comment_text = " ".join(comments)
        alt_text = " ".join(alt_labels + steward_terms)
        return (label_text + " " + comment_text + " " + alt_text).strip()

    _SCL_NS = Namespace(VOCAB_URI)

    def _literals(subject, predicate) -> list[str]:
        """Sorted, de-duplicated non-empty literal values (stable embedding text)."""
        return sorted({str(o).strip() for o in graph.objects(subject, predicate) if str(o).strip()})

    def _label_of(uri) -> str:
        return str(graph.value(uri, RDFS.label) or _local_name(str(uri)))

    # class → datasource-id map is derived from the R2RML by the caller
    # (``ingest_ontology`` → ``_class_datasource_map_from_r2rml``) and passed in.
    # It is NOT re-derived from ``graph`` here: ``graph`` is the ontology-only
    # payload and never contains R2RML TriplesMaps, so scanning it would always
    # yield an empty map (the bug that left ``data_source_id`` blank on every
    # induced class). A class present in the map is R2RML-mapped; its ds-id
    # string is written to ``data_source_id`` for the serve NL->SQL filter.
    ds_map = class_to_datasource or {}

    def _mapped_columns(cls_uri) -> dict[str, str] | None:
        """Property IRI -> physical column ("" for none) for every property a mapped class's TriplesMaps map.

        None when no mapping was given or no TriplesMap maps the class: its document
        then lists every property of the class, as before mappings were read here.
        Mapped means the mapping maps it, not ``ds_map``: a subjectMap can name several
        classes, of which ``_class_datasource_map_from_r2rml`` keeps one while
        ``projection_specs`` names the table of every one of them, and the document and
        that ``coa:physicalName`` must not disagree.
        """
        return physical_names.columns.get(str(cls_uri)) if physical_names else None

    def _table_of(cls_uri) -> str:
        """The physical table of a mapped class read from exactly one table, else ""."""
        return physical_names.table_of(str(cls_uri)) if physical_names else ""

    def _join_target(cls_uri, prop_uri, prop_range) -> str:
        """The table (else label) a relationship of a mapped class joins to, by its mapping.

        A join names the class it reaches (``rr:parentTriplesMap``), which a range moved
        up to a parent no longer is; the range is used when it is one of them. Without
        a join (an IRI template) only a mapped range names a table.
        """
        targets = physical_names.joins.get(str(cls_uri), {}).get(str(prop_uri), set()) if physical_names else set()
        if targets:
            target = URIRef(str(prop_range) if prop_range is not None and str(prop_range) in targets else min(targets))
            return _table_of(target) or _label_of(target)
        if prop_range is not None and str(prop_range) in ds_map:
            return _table_of(prop_range) or _label_of(prop_range)
        return ""  # an unmapped range is no table to join to

    def _other_labels(uri, name: str) -> list[str]:
        """The term's labels that differ from its physical ``name``, sorted."""
        return sorted({str(o) for o in graph.objects(uri, RDFS.label)} - {name})

    def _mapped_parents(cls_uri) -> list[str]:
        """Tables of this class's ``rdfs:subClassOf`` parents that are mapped tables.

        Mirrors the Ontop context's mapped-parent gate: a grounded class's
        foundational parent (FIBO, Schema.org) has no table behind it, and naming
        it in a SQL prompt invites a query against a table that does not exist.
        Restriction blank nodes (cardinality axioms) are not parents and are skipped.
        """
        return sorted(
            _table_of(parent) or _label_of(parent)
            for parent in graph.objects(cls_uri, RDFS.subClassOf)
            if isinstance(parent, URIRef) and str(parent) in ds_map and parent != cls_uri
        )

    def _primary_key(cls_uri, columns: dict[str, str]) -> list[str]:
        """Column names of the class's ``owl:hasKey`` — the key Ontop's mapping uses."""
        key_list = graph.value(cls_uri, OWL.hasKey)
        if key_list is None:
            return []
        return [columns.get(str(prop)) or _label_of(prop) for prop in Collection(graph, key_list)]

    def _hints(*kinds: tuple[str, list[str]]) -> str:
        """Bracketed ``title: a, b`` kinds, each capped, as the Ontop context writes them; "" when all are empty."""
        hints = [f"{title}: {', '.join(values[:_MAX_TERMS_PER_HINT])}" for title, values in kinds if values]
        return f" [{'; '.join(hints)}]" if hints else ""

    def _term_hints(subject, labels: Iterable[str] = ()) -> str:
        """Bracketed label / synonyms / glossary terms / tags for one column or relationship.

        ``labels`` are the column's TBox labels where they differ from its physical
        name, so the user's words reach the SQL writer without renaming the column.
        """
        return _hints(
            ("label", list(labels)),
            ("synonyms", _literals(subject, SKOS.altLabel)),
            ("glossary", _literals(subject, GLOSSARY_TERM)),
            ("tags", _literals(subject, TAG)),
        )

    def _class_text_for(cls_uri) -> tuple[str, str]:
        """Build structured class text, returning ``(embed_text, context_text)``.

        ``embed_text`` is EMBEDDED for retrieval: names, description, synonyms,
        relationships and columns with their comments, plus the table's glossary
        terms. It deliberately omits all but one per-column hint: enrichment fills
        synonyms, glossary terms and tags for nearly every column, and the vector
        input is cut at 8000 characters, so per-column hints would push a wide
        table's last columns out of the vector. The one per-column hint it carries
        is the label of a column the mapping names otherwise, which only an
        ontology a steward relabelled has.

        ``context_text`` is stored, not embedded, for the serve NL→SQL prompt. It
        adds everything the Ontop context also carries: tags, the mapped parent
        class, the primary key, per-column synonyms / glossary terms / tags, and
        each column's type and ``allowed values: [...]``.

        For a mapped class, with ``physical_names`` given, the document follows the
        R2RML: it lists only the attributes and relationships one of the class's
        TriplesMaps maps, also those whose domain is another class (a parent the
        designer moved one up to), and names a relationship's target by the class
        its join reaches, else by its range when that class is mapped. When the
        class reads exactly one table, tables and columns carry
        their physical names; a label that differs goes into ``Synonyms`` (the
        table) or a ``label:`` hint (a column), in both texts, and the ``Table:``
        head stays when the class lists no column or relationship. A class read
        from several tables keeps its labels, which is what the designer's check
        tells the steward it does (``studio.checks._attribute_column``).
        """
        table = _table_of(cls_uri)
        mapped = _mapped_columns(cls_uri)
        columns = mapped if table and mapped else {}
        name = table or _label_of(cls_uri)
        description = str(graph.value(cls_uri, RDFS.comment) or "")
        synonyms = [str(o) for o in graph.objects(cls_uri, SKOS.altLabel)]
        if table:
            synonyms = [lbl for lbl in _other_labels(cls_uri, table) if lbl not in synonyms] + synonyms
        glossary_terms = _literals(cls_uri, GLOSSARY_TERM)
        tags = _literals(cls_uri, TAG)
        parents = _mapped_parents(cls_uri)
        primary_key = _primary_key(cls_uri, columns)

        # (label, target, comment, hints)
        obj_props_list: list[tuple[str, str, str, str]] = []
        # (label, dtype, comment, distinct_values, label hint, hints, context comment cap or None)
        data_props_list: list[tuple[str, str, str, list[str], str, str, int | None]] = []

        props = list(graph.subjects(RDFS.domain, cls_uri))
        if mapped is not None:
            # Placed by the mapping: what the class's maps map is a column or join of its table even when its
            # domain is another class (a parent it was moved up to, say), listed after the others.
            listed = set(props)
            props += sorted((URIRef(p) for p in mapped if URIRef(p) not in listed), key=str)
        for prop_uri in props:
            if mapped is not None and str(prop_uri) not in mapped:
                continue  # no column or join behind it, so structured queries cannot use it
            prop_label = _label_of(prop_uri)
            prop_comment = str(graph.value(prop_uri, RDFS.comment) or "")
            prop_range = graph.value(prop_uri, RDFS.range)

            if (prop_uri, RDF.type, OWL.ObjectProperty) in graph:
                if mapped is None:
                    range_label = _label_of(prop_range) if prop_range else ""
                else:
                    range_label = _join_target(cls_uri, prop_uri, prop_range)
                obj_props_list.append((prop_label, range_label, prop_comment, _term_hints(prop_uri)))
            elif (prop_uri, RDF.type, OWL.DatatypeProperty) in graph:
                dtype = str(prop_range).split("#")[-1] if prop_range else "string"
                distinct_vals = [str(o) for o in graph.objects(prop_uri, _SCL_NS.distinctValues)]
                column = columns.get(str(prop_uri), "")
                labels = _other_labels(prop_uri, column) if column else []
                hints = _term_hints(prop_uri, labels)
                context_cap = None if (prop_uri, DEFINITION_SOURCE, None) in graph else _MAX_COLUMN_COMMENT_CHARS
                data_props_list.append(
                    (
                        column or prop_label,
                        dtype,
                        prop_comment,
                        distinct_vals,
                        _hints(("label", labels)),
                        hints,
                        context_cap,
                    )
                )

        if not data_props_list and not obj_props_list and not table:
            thin = _text_for(cls_uri)
            return thin, thin

        def _head(*, rich: bool) -> list[str]:
            # Serve reads the table back (coa_common.ontology_class_text). A label that differs from
            # the table is one of the synonyms below, so no ``Business name`` field is written.
            parts = [class_text_field(TABLE_FIELD, name)]
            if description:
                parts.append(f"Description: {description}")
            if synonyms:
                parts.append(f"Synonyms: {', '.join(synonyms)}")
            if glossary_terms:
                parts.append(f"Glossary terms: {', '.join(glossary_terms)}")
            if rich:
                # The rest of what the Ontop context carries, so both
                # serve paths answer from the same approved metadata.
                if tags:
                    parts.append(f"Tags: {', '.join(tags)}")
                if parents:
                    parts.append(f"Kind of: {', '.join(parents)}")
                if primary_key:
                    parts.append(f"Primary key: {', '.join(primary_key)}")
            if obj_props_list:
                rels = ", ".join(
                    f"{label}->{target}" + (f" ({comment})" if comment else "") + (hints if rich else "")
                    for label, target, comment, hints in obj_props_list
                )
                parts.append(f"Relationships: {rels}")
            return parts

        def _cols(*, rich: bool) -> str:
            # rich=False → embedded vector: column names + comments cut at
            # _MAX_COLUMN_COMMENT_EMBED_CHARS (type, sampled values and
            # per-column terms are low-signal for retrieval and would crowd
            # columns out of the 8000-character input).
            # rich=True → generation context: adds type, steward terms and allowed
            # values so the LLM writes correct casts and WHERE literals, and keeps
            # the comment up to _MAX_COLUMN_COMMENT_CHARS (a bridge-written one whole).
            # The label of a column the mapping names otherwise is in both texts:
            # only a renamed column has one, and the vector is the only place a question
            # phrased in the steward's word for it can match.
            return ", ".join(
                (f"{label}:{dtype}" if rich else label)
                + (f" ({comment[: (context_cap if rich else _MAX_COLUMN_COMMENT_EMBED_CHARS)]})" if comment else "")
                + (hints if rich else label_hint)
                + (f" allowed values: [{', '.join(vals[:20])}]" if rich and vals else "")
                for label, dtype, comment, vals, label_hint, hints, context_cap in data_props_list
            )

        embed_parts = _head(rich=False)
        context_parts = _head(rich=True)
        if data_props_list:
            embed_parts.append(f"Columns: {_cols(rich=False)}")
            context_parts.append(f"Columns: {_cols(rich=True)}")

        embed_text = FIELD_SEPARATOR.join(embed_parts)
        context_text = FIELD_SEPARATOR.join(context_parts)
        return embed_text, context_text

    graph_map = class_to_graphsource or {}

    # (uri, entity_type, embed_text, context_text, datasource_id)
    # embed_text is EMBEDDED (retrieval vector); context_text is STORED for the
    # serve NL→SQL generation prompt and may carry per-column allowed values.
    entries: list[tuple[str, str, str, str, str]] = []
    for uri in classes:
        embed_text, context_text = _class_text_for(uri)
        entries.append((str(uri), "class", embed_text, context_text, ds_map.get(str(uri), "")))
    for uri in obj_props | dt_props:
        thin = _text_for(uri)
        entries.append((str(uri), "property", thin, thin, ""))

    if not entries:
        return {"status": "skipped", "reason": "no entities", "count": 0}

    try:
        bedrock = BedrockEmbeddingClient(
            region=os.getenv("BEDROCK_REGION", os.getenv("LLM_REGION", "us-east-1")),
            model_id=os.getenv("BEDROCK_EMBED_MODEL_ID", DEFAULT_EMBED_MODEL_ID),
            dimensions=int(os.getenv("BEDROCK_EMBED_DIMENSIONS", "1024")),
        )
        # Embed only the LEAN text — sampled enum values live in context_text and
        # must not enter the retrieval vector.
        texts = [embed_text for (_, _, embed_text, _, _) in entries]
        vectors = bedrock.embed_texts(texts)
        if before_store is not None:
            before_store()

        items = []
        for (uri, entity_type, embed_text, context_text, ds_id), vec in zip(entries, vectors, strict=True):
            item = {
                "entity_uri": uri,
                "ontology_id": ontology_id,
                "entity_type": entity_type,
                "embedding_type": "lexical",
                "model_id": bedrock.model_id,
                "namespace": namespace,
                "text": embed_text,
                "vector": vec,
            }
            # Only carry context_text when it adds something beyond the embedded
            # text (i.e. sampled enum values were appended) — keeps storage lean.
            if context_text != embed_text:
                item["context_text"] = context_text
            if ds_id:
                item["data_source_id"] = ds_id
            item |= _backend_fields(entity_type, uri, graph_map)
            items.append(item)
        # store_embeddings_batch returns the docs the store confirms it wrote.
        # bulk_with_retry raises PartialIndexError on any doc that fails to
        # land, so a partial write reaches the except-block
        # below rather than being reported as success. We derive count and
        # entity_uris from the STORE'S RETURN VALUE, not len(items): the two
        # must be structurally coupled so "count" can never again be the
        # submission count while fewer docs actually indexed.
        stored = vector_store.store_embeddings_batch(items)
        # Prefer the store's acknowledged docs as authoritative. A store that
        # returns a list of docs tells us exactly what landed; anything else
        # (None/legacy, or a scalar count) is not a per-doc acknowledgement, so
        # we fall back to the submitted items (the write either fully succeeded
        # — bulk_with_retry raises otherwise — or the store isn't list-returning).
        acked = stored if isinstance(stored, list) else items
        # A store that acknowledges FEWER docs than submitted, without raising,
        # is still a partial write — surface it loudly rather than silently
        # under-reporting (belt-and-suspenders alongside PartialIndexError).
        if len(acked) < len(items):
            raise RuntimeError(
                f"vector store acknowledged {len(acked)} of {len(items)} embeddings for {ontology_id} "
                f"(partial write); refusing to report success"
            )
        acked_uris = [d.get("entity_uri") for d in acked if isinstance(d, dict) and d.get("entity_uri")]

        # Best-effort: some vector-store implementations expose the target
        # index name via a helper; most do not. We infer it from the
        # OpenSearch-style naming convention when present so the registry
        # and the namespace META row can carry it for discovery.
        index_name: str | None = None
        resolver = getattr(vector_store, "_index_for_namespace", None)
        if callable(resolver):
            try:
                index_name = resolver(namespace)
            except Exception:  # pragma: no cover
                index_name = None
        return {
            "status": "ok",
            "count": len(acked),
            "classes": sum(1 for e in entries if e[1] == "class"),
            "properties": sum(1 for e in entries if e[1] == "property"),
            "model_id": bedrock.model_id,
            "index": index_name,
            # Exact list of entity URIs the store ACKNOWLEDGED writing to the
            # vector index in this call (not merely submitted). Callers (notably
            # the version deployment) use it to block until every one is
            # searchable, closing the AOSS consistency window.
            "entity_uris": acked_uris,
        }
    except Exception as e:
        log.exception("embedding accumulation failed for %s", ontology_id)
        return {"status": "error", "error": f"{type(e).__name__}: {e}"}


def _derive_graph_uri_for_response(graph_store: GraphStore, ontology_id: str, namespace: str, load_result: Any) -> str:
    """Best-effort resolution of the ontology's named graph URI.

    Prefers the value reported by ``load_turtle`` (Neptune DB returns it
    explicitly). Falls back to the static helper on the Neptune DB store,
    and as a final fallback returns the ontology_id itself (for backends
    that don't model named graphs — Neptune Analytics property graph).
    """
    if isinstance(load_result, dict) and load_result.get("graph_uri"):
        return str(load_result["graph_uri"])
    try:
        from coa_ontology.stores.neptune_db_graph import _ontology_graph_uri

        return _ontology_graph_uri(ontology_id, namespace)
    except Exception:
        return ontology_id


def _strip_dangling_bnode_objects(g: Graph) -> int:
    """Remove triples whose object is a BNode that has no outgoing predicates.

    These arise from Turtle like ``rdfs:subClassOf [ ]`` which rdflib
    parses as ``(subject, rdfs:subClassOf, _:anonBNode)`` where the anon
    BNode carries no further triples. Strict RDF 1.1 parsers (notably
    Neptune DB's GSP endpoint) reject the ``[ ]`` serialisation as
    invalid syntax. Stripping them keeps the graph semantically clean
    ("no known superclass" becomes "no triple") and lets the Turtle
    load without errors.

    Returns the number of triples removed.
    """
    from rdflib import BNode

    removed = 0
    for s, p, o in list(g):
        if isinstance(o, BNode) and not list(g.predicate_objects(o)):
            g.remove((s, p, o))
            removed += 1
    return removed


# The markers only the server writes, never a payload: the projection from the R2RML
# (see :func:`projection_specs`) writes the first four, and an import that resolves a
# class's ``coa_import:dataSourceName`` writes the graph markers ``coa:queryBackend``
# and ``coa:dataSourceId`` (see :func:`_graph_class_markers`) along with its
# ``coa:isMapped``.
_DERIVED_MARKERS = tuple(
    URIRef(f"{VOCAB_URI}{name}")
    for name in ("isMapped", "physicalName", "mappedDomain", "mappedRange", "queryBackend", "dataSourceId")
)


def _resolve_ontology_id(declared: str | None, g: Graph) -> str:
    """The caller's ontology_id, else the payload's owl:Ontology IRI; never the governed-metrics id."""
    ontology_id = declared or _extract_ontology_iri(g)
    if not ontology_id:
        raise IngestParseError(
            "Could not determine ontology_id — no owl:Ontology subject in the "
            "payload and no ontology_id supplied by the caller."
        )
    if is_reserved_ontology_id(ontology_id):
        raise IngestParseError(
            f"ontology_id {ontology_id!r} is reserved for the namespace's governed metrics; import under another id"
        )
    return ontology_id


_GOVERNED_METRIC_CLASS = URIRef(f"{GOVERNED_VOCAB_URI}GovernedMetric")


def _strip_derived_markers(g: Graph) -> int:
    """Remove every server-derived ``coa:`` marker triple in :data:`_DERIVED_MARKERS`, and the governed vocabulary.

    Those are ``coa:isMapped``, ``coa:physicalName``, ``coa:mappedDomain``,
    ``coa:mappedRange``, ``coa:queryBackend`` and ``coa:dataSourceId``.

    ``coa:isMapped`` is a server-derived TRUST-BOUNDARY marker (see the caller):
    the serve Tier-2 filter matches it to decide a class is structured-answerable,
    or that a property is not. It must be emitted ONLY by the projection from the
    R2RML mapping (``store_class`` writes "true" on a mapped class, ``store_property``
    writes "false" on a property that no PredicateObjectMap maps although one of its
    domains, or for a relationship one of its ranges, is mapped) or, on a graph
    class, from a resolved ``coa_import:dataSourceName``, and never accepted from
    caller-supplied Turtle.
    ``coa:physicalName`` (the table of a mapped class, the column of a mapped
    attribute) names what serve's foreign-key walk tells the SQL writer, and
    ``coa:mappedDomain`` / ``coa:mappedRange`` (the classes a mapping puts a property
    on and joins it to) place what it lists, so they are derived the same way.
    ``coa:queryBackend`` / ``coa:dataSourceId`` are what the serve Tier-2 gate routes
    a graph class on; ``store_class`` emits them only from a resolved
    ``coa_import:dataSourceName``, never from caller Turtle.
    Governed-vocabulary triples go too, and every ``rdfs:subClassOf`` the governed-metric class: Tier 1
    loads governed metrics from that vocabulary, so only metric-service may write it.
    Returns the number of triples removed.
    """
    triples = [
        t
        for t in g
        if t[1] in _DERIVED_MARKERS
        or str(t[1]).startswith(GOVERNED_VOCAB_URI)
        or (t[1] == RDFS.subClassOf and t[2] == _GOVERNED_METRIC_CLASS)
    ]
    for triple in triples:
        g.remove(triple)
    return len(triples)


def _strip_import_directives(g: Graph) -> int:
    """Remove every ``coa_import:*`` directive triple; returns the count removed.

    Matched by namespace prefix so any future directive is covered too.
    """
    triples = [t for t in g if str(t[1]).startswith(IMPORT_VOCAB_URI)]
    for triple in triples:
        g.remove(triple)
    if triples:
        log.info("ingest: stripped %d coa_import: directive triples before load_turtle", len(triples))
    return len(triples)


def _graph_uri_prefix_for_response(graph_uri: str) -> str | None:
    """Return the ``{base}/{ns}`` prefix of a per-ontology graph URI.

    The named-graph scheme is ``{base}/{ns}/{quote(ontology_id)}``, so the
    prefix is everything up to (but not including) the final path
    segment.
    """
    if "/" not in graph_uri:
        return None
    return graph_uri.rsplit("/", 1)[0]


def _strip_dynamo_internals(item: dict | None) -> dict:
    if not item:
        return {}
    return {k: v for k, v in item.items() if k not in ("PK", "SK")}
