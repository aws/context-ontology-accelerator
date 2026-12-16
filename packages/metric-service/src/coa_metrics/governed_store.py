# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Governed objects in the metric-service Neptune store (T5).

``NeptuneEnvelopeStore`` persists every governed envelope as one subject in the
namespace's governed-metrics graph: kind, key, ``formatVersion``, revision and the
envelope JSON literal, plus one subject per bound revision digest. It is the catalog's
single writer. All changes made by one top-level catalog write are flushed as one SPARQL
update request, and a refused write flushes nothing. A ``sqlStatement`` metric also gets
main's legacy triples (its projection), so main's reader and ListMetrics keep serving it. Segments, entities,
fragment and target metrics are never ``GovernedMetric`` classes, so ListMetrics never lists them
(listing is opt-in).

A metric only main wrote keeps its metric-store subject until it is edited: the edit adopts it under
``metric_store_id`` (migrate-on-edit), guarded on the subject as it was read (``adopting``).

Envelopes, revisions, the catalog revision and flush markers live in the namespace's envelope graph
(``coa_common.constants.governed_envelope_graph``), apart from the ontology graph; that graph holds only main's
metric-store subjects (a sqlStatement metric's projection). An earlier release wrote them into the ontology graph:
``move_envelopes_to_envelope_graph`` copies them across, once, when a namespace is first loaded.

``DualReader`` reads what the governed writer did not write: metrics stored by main (legacy triples) and raw
``fragmentSpec`` literals. A corrupt literal is listed with ``corrupt_record`` and never dropped.
"""

from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any

import structlog
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_reader import ReadResult, read_fragment_records
from coa_common.governed_model.ids import derived_ulid
from coa_common.governed_model.metrics import (
    SqlStatementMeasure,
    canonical_metric_request,
    decode_metric,
    encode_metric,
)
from coa_common.governed_model.refusals import (
    CORRUPT_RECORD,
    DUPLICATE_NAME,
    REVISION_CONFLICT,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.store import FORMAT_VERSION as SUPPORTED_FORMAT
from coa_common.governed_model.store import EnvelopeStore, Key, Stored
from coa_common.read_deadline import check_read_deadline

from coa_metrics import neptune_client as nc
from coa_metrics import term_matching  # noqa: F401  (registers the matcher's word comparison for the write checks)

logger = structlog.get_logger(__name__)

ENVELOPE = nc.COA_VOCAB + "governedEnvelope"
KIND = nc.COA_VOCAB + "governedKind"
KEY = nc.COA_VOCAB + "governedKey"
FORMAT_VERSION = nc.COA_VOCAB + "formatVersion"
REVISION = nc.COA_VOCAB + "revision"
DIGEST = nc.COA_VOCAB + "revisionDigest"
GOVERNED_OBJECT = nc.COA_VOCAB + "GovernedObject"
GOVERNED_REVISION = nc.COA_VOCAB + "GovernedRevision"
FRAGMENT_SPEC = nc.COA_VOCAB + "fragmentSpec"
CATALOG_REVISION = nc.COA_VOCAB + "catalogRevision"
FLUSH_TOKEN = nc.COA_VOCAB + "flushToken"
_TYPE = nc.RDF + "type"
_XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"
_XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"


def _envelope_graph(namespace: str) -> str:
    """The graph, as an IRI term, of the namespace's envelopes, revisions, catalog revision and flush markers."""
    return nc._iri(nc._envelope_graph(namespace))


def _subject(key: Key) -> str:
    namespace, kind, name = key
    return f"{nc.COA}{namespace}:governed:{kind}:{name}"


def _catalog_subject(namespace: str) -> str:
    """The subject holding the namespace's catalog revision, which every governed write advances."""
    return f"{nc.COA}{namespace}:governedCatalog"


def _catalog_revision_subject(namespace: str, revision: int) -> str:
    """The subject recording which flush moved the namespace to ``revision``."""
    return f"{_catalog_subject(namespace)}:rev:{revision}"


def _revision_subject(key: Key, revision: int) -> str:
    return f"{_subject(key)}:rev:{revision}"


def _bindings(query: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = nc._sparql_query(query).get("results", {}).get("bindings", [])
    return rows


def _apply_format_stamp(raw: str, stamp: int) -> str:
    """The formatVersion triple is authoritative; a readable envelope carries it so the reader can refuse newer."""
    try:
        envelope = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(envelope, dict) and envelope.get("formatVersion") != stamp:
        envelope["formatVersion"] = stamp
        return json.dumps(envelope, sort_keys=True)
    return raw


def _term(binding: dict[str, Any]) -> str:
    """One SPARQL JSON result value written back as a term, so a snapshot can be matched exactly."""
    if binding.get("type") == "uri":
        return nc._iri(str(binding["value"]))
    if binding.get("type") not in ("literal", "typed-literal"):
        raise ModelError(UNSUPPORTED_KIND, "main's metric holds a blank node; adoption cannot match it exactly")
    literal = nc._literal(str(binding["value"]))
    if "xml:lang" in binding:
        return f"{literal}@{binding['xml:lang']}"
    return f"{literal}^^{nc._iri(binding['datatype'])}" if "datatype" in binding else literal


_REFERENCES = ("dataset", "filters", "allowedDimensions", "allowedFilters", "timeDimension")
_STANDALONE = {"sqlStatement", "fragment", "sparqlStatement"}


def _revision_of(raw: str | None) -> int | None:
    """The revision an envelope's JSON states, or None when it does not parse as one."""
    try:
        revision = json.loads(raw or "")["revision"]
    except (ValueError, KeyError, TypeError):
        return None
    return revision if isinstance(revision, int) and not isinstance(revision, bool) else None


_CME_ATTEMPTS = 4


def _concurrent_modification(exc: Exception) -> bool:
    """Whether Neptune refused the update as a ConcurrentModificationException: rolled back, safe to send again."""
    text = getattr(getattr(exc, "response", None), "text", None) or str(exc)
    return "ConcurrentModificationException" in text


def _update_retrying(update: str) -> None:
    """Send one SPARQL update; Neptune's ConcurrentModificationException is retried, bounded, with jitter.

    This is the storage's own retry: Neptune rolled the transaction back, and the update's guard is evaluated again on
    each try, so a write another writer made meanwhile is still refused as before.
    """
    for attempt in range(_CME_ATTEMPTS):
        try:
            nc._sparql_update(update)
            return
        except Exception as exc:
            if attempt == _CME_ATTEMPTS - 1 or not _concurrent_modification(exc):
                raise
            logger.info("governed_flush_concurrent_modification", attempt=attempt + 1)
            time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))  # noqa: S311  jitter, not security


def move_envelopes_to_envelope_graph(namespace: str) -> bool:
    """Copy the envelopes an earlier release wrote into the ontology graph to the envelope graph; True when it did.

    That release wrote the envelopes, revision records, catalog revision and flush markers into the namespace's
    ontology graph, which ontology reads can reach, and read them back there; this one keeps them in the envelope
    graph alone. A namespace the envelope graph has no catalog revision for, and whose ontology graph holds governed
    objects, is one it never wrote: its governed subjects are moved, in one update (one transaction), so nothing
    is half moved and a second writer finds nothing left to move. Main's metric subjects stay where they are.

    Raises:
        Exception: the transport's, when the read or the update fails: the store must not read as empty, or a write
            would start a catalog beside the unmoved one and strand it.
    """
    old, new = nc._iri(nc._named_graph(namespace)), _envelope_graph(namespace)
    held = nc._sparql_query(f"ASK {{ GRAPH {old} {{ ?s {nc._iri(_TYPE)} {nc._iri(GOVERNED_OBJECT)} }} }}")
    if not held.get("boolean"):
        return False
    prefix = f"{nc.COA}{namespace}:governed"
    catalog = nc._iri(_catalog_subject(namespace))
    _update_retrying(
        f"DELETE {{ GRAPH {old} {{ ?s ?p ?o }} }} INSERT {{ GRAPH {new} {{ ?s ?p ?o }} }} WHERE {{ "
        f"GRAPH {old} {{ ?s ?p ?o FILTER(STRSTARTS(STR(?s), {nc._literal(prefix + ':')}) "
        f"|| STRSTARTS(STR(?s), {nc._literal(prefix + 'Catalog')})) }} "
        f"FILTER NOT EXISTS {{ GRAPH {new} {{ {catalog} {nc._iri(CATALOG_REVISION)} ?r }} }} }}"
    )
    logger.info("governed_envelopes_moved_to_envelope_graph", namespace=namespace)
    return True


def _guarded_delete(graph: str, subject: str, guard: str) -> str:
    return f"DELETE {{ GRAPH {graph} {{ {subject} ?p ?o }} }} WHERE {{ {guard} GRAPH {graph} {{ {subject} ?p ?o }} }}"


def _values(props: dict[str, list[dict[str, Any]]], predicate: str) -> list[dict[str, Any]]:
    return props.get(predicate, [])


def _text(props: dict[str, list[dict[str, Any]]], predicate: str) -> str | None:
    """The one plain literal of ``predicate``, else None (missing, repeated or not a literal)."""
    values = _values(props, predicate)
    ok = (
        len(values) == 1
        and values[0].get("type") == "literal"
        and values[0].get("datatype", _XSD_STRING) == _XSD_STRING
    )
    return str(values[0]["value"]) if ok else None


def _integer(props: dict[str, list[dict[str, Any]]], predicate: str) -> int | None:
    """The one xsd:integer literal of ``predicate``, else None."""
    values = _values(props, predicate)
    if len(values) != 1 or values[0].get("datatype") != _XSD_INTEGER:
        return None
    try:
        return int(values[0]["value"])
    except ValueError:
        return None


def _names(props: dict[str, list[dict[str, Any]]], rdf_class: str, kind: str, name: str) -> bool:
    """Whether the subject is typed ``rdf_class`` and its kind and key triples name the subject itself."""
    types = [v["value"] for v in _values(props, _TYPE)]
    return types == [rdf_class] and _text(props, KIND) == kind and _text(props, KEY) == name


def _is_revision_subject(subject: str, props: dict[str, list[dict[str, Any]]]) -> bool:
    types = {v["value"] for v in _values(props, _TYPE)}
    return GOVERNED_REVISION in types or (GOVERNED_OBJECT not in types and ":rev:" in subject)


def _agrees(raw: str, stamp: int, revision: int) -> bool:
    """A parsable envelope must carry the stamp and revision its triples state (an unparsable one is caught later)."""
    try:
        envelope = json.loads(raw)
    except ValueError:
        return True
    if not isinstance(envelope, dict):
        return True
    return bool(envelope.get("formatVersion") == stamp and envelope.get("revision") == revision)


class NeptuneEnvelopeStore(EnvelopeStore):
    """An envelope store mirrored in memory and persisted to Neptune on ``flush``."""

    _scoped_metric: str | None = None
    """The one metric name a read-only mirror holds; None for the whole namespace."""

    def __init__(self, namespaces: list[str], *, metric_name: str | None = None) -> None:
        """Load every governed envelope and revision digest of ``namespaces``.

        With ``metric_name``, a read-only mirror of the metric of that name (by the name each metric envelope carries)
        and the namespaces' datasets, without revision history: what one metric's read needs, not the whole graph.
        """
        super().__init__()
        self._scoped_metric = metric_name
        self._dirty: set[Key] = set()
        self._persisted: dict[Key, str] = {}
        self._corrupt: dict[Key, str] = {}
        self._namespaces = list(namespaces)
        self._adopting: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._catalog_revisions: dict[str, int | None] = {}
        self._catalog_corrupt: set[str] = set()
        self._reload()

    def _reload(self) -> None:
        """Replace the mirror with what the store holds now."""
        self._records: dict[Key, str] = {}
        self._history: dict[tuple[str, str, str, int], str] = {}
        self._dirty, self._persisted, self._corrupt = set(), {}, {}
        self._catalog_corrupt = set()
        for namespace in self._namespaces:
            self._load(namespace)
        self._clean = self.snapshot()

    def _read_catalog_revision(self, namespace: str) -> int | None:
        check_read_deadline()
        rows = _bindings(f"""SELECT ?r WHERE {{ GRAPH {_envelope_graph(namespace)} {{
            {nc._iri(_catalog_subject(namespace))} {nc._iri(CATALOG_REVISION)} ?r }} }}""")
        revision = _integer({CATALOG_REVISION: [row["r"] for row in rows]}, CATALOG_REVISION) if rows else None
        if rows and revision is None:
            self._catalog_corrupt.add(namespace)  # repeated or ill-typed: writes refuse it, reads go on
        return revision

    def _load(self, namespace: str) -> None:
        """Read every governed subject; one that is incomplete, repeated or ill-typed is kept as corrupt."""
        self._catalog_revisions[namespace] = self._read_catalog_revision(namespace)
        if (
            self._catalog_revisions[namespace] is None
            and namespace not in self._catalog_corrupt
            and move_envelopes_to_envelope_graph(namespace)
        ):
            self._catalog_revisions[namespace] = self._read_catalog_revision(namespace)
        check_read_deadline()
        prefix = f"{nc.COA}{namespace}:governed:"
        scope = ""
        if self._scoped_metric is not None:
            scope = (
                f"{{ ?s {nc._iri(nc.GOVERNED_NAME)} {nc._literal(self._scoped_metric)} }} "
                f"UNION {{ ?s {nc._iri(KIND)} {nc._literal('dataset')} }} "
            )
        subjects: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for row in _bindings(f"""SELECT ?s ?p ?o WHERE {{ GRAPH {_envelope_graph(namespace)} {{
            {scope}?s ?p ?o FILTER(STRSTARTS(STR(?s), {nc._literal(prefix)})) }} }}"""):
            subjects.setdefault(row["s"]["value"], {}).setdefault(row["p"]["value"], []).append(row["o"])
        for subject, props in sorted(subjects.items()):
            if _is_revision_subject(subject, props):
                self._load_revision(namespace, subject[len(prefix) :], props)
            else:
                self._load_object(namespace, subject[len(prefix) :], props)

    def _load_object(self, namespace: str, local: str, props: dict[str, list[dict[str, Any]]]) -> None:
        kind, _, name = local.partition(":")
        key = (namespace, kind, name)
        raw = _text(props, ENVELOPE)
        stamp, revision = _integer(props, FORMAT_VERSION), _integer(props, REVISION)
        self._records[key] = self._persisted[key] = raw or ""
        if raw is None or stamp is None or revision is None or not _names(props, GOVERNED_OBJECT, kind, name):
            self._mark_corrupt(key, "is missing, repeats or mistypes a required triple")
        elif stamp > SUPPORTED_FORMAT:
            self._records[key] = self._persisted[key] = _apply_format_stamp(raw, stamp)
        elif not _agrees(raw, stamp, revision):
            self._mark_corrupt(key, f"has formatVersion {stamp} and revision {revision} unlike its envelope")

    def _load_revision(self, namespace: str, local: str, props: dict[str, list[dict[str, Any]]]) -> None:
        base, _, number = local.rpartition(":rev:")
        kind, _, name = base.partition(":")
        key = (namespace, kind, name)
        revision, digest = _integer(props, REVISION), _text(props, DIGEST)
        if revision is None or digest is None or str(revision) != number:
            self._mark_corrupt(key, f"has an incomplete or ill-typed revision record {number!r}")
        elif not _names(props, GOVERNED_REVISION, kind, name):
            self._mark_corrupt(key, f"has a revision record {number!r} naming another object")
        else:
            self._history[(*key, revision)] = digest

    def _mark_corrupt(self, key: Key, problem: str) -> None:
        """Keep the record listed and every read of it refused, never dropped."""
        self._corrupt[key] = f"stored {key[1]} {key[2]!r} {problem}"
        self._records.setdefault(key, "")

    def get(self, key: Key) -> Stored:
        """Parse one stored envelope; a record the loader found corrupt is refused ``corrupt_record``."""
        if key in self._corrupt:
            raise ModelError(CORRUPT_RECORD, self._corrupt[key])
        return super().get(key)

    # -- writes are journaled; flush sends them as one update ------------------------------

    def put(self, key: Key, document: dict[str, Any], revision: int, facts: dict[str, Any] | None = None) -> None:
        """Write to the mirror and journal the key."""
        super().put(key, document, revision, facts)
        self._corrupt.pop(key, None)
        self._dirty.add(key)

    def delete(self, key: Key) -> None:
        """Remove from the mirror and journal the key."""
        super().delete(key)
        self._corrupt.pop(key, None)
        self._dirty.add(key)

    def load_raw(self, key: Key, raw: str) -> None:
        """Load one record as found; it is persisted like any other write."""
        super().load_raw(key, raw)
        self._corrupt.pop(key, None)
        self._dirty.add(key)

    def snapshot(self) -> Any:
        """The mirror, the history, the corrupt records and the journal."""
        return super().snapshot(), dict(self._corrupt), set(self._dirty)

    def restore(self, state: Any) -> None:
        """Return to a snapshot; journaled keys after it are forgotten, so nothing of a refused write is sent."""
        mirror, corrupt, dirty = state
        super().restore(mirror)
        self._corrupt, self._dirty = dict(corrupt), set(dirty)

    def flush(self) -> None:
        """Send every journaled change as one SPARQL update request (Neptune applies it as one transaction).

        The first operation checks the guard once (the catalog revision this mirror read, and any adopted
        snapshot) and, only if it holds, writes a marker for this flush; every later operation requires the
        marker, so a delete earlier in the request cannot falsify the check for the next one. The last
        operation advances the revision, binds the token to it and removes the marker. If another writer
        advanced it first, nothing applies: the mirror is reloaded and the write is refused
        ``revision_conflict``, so names stay unique and a revision binds one digest.
        """
        if not self._dirty:
            return
        if self._scoped_metric is not None:
            raise RuntimeError("a store scoped to one metric is read-only")
        namespaces = sorted({key[0] for key in self._dirty})
        token = uuid.uuid4().hex
        per_key = self._per_key()
        try:
            self._refuse_corrupt_catalog(namespaces)
            released = self._released_legacy_names()
            for key in sorted(self._dirty):
                self._refuse_foreign_legacy_subject(key, released)
                self._refuse_held_governed_name(key)
            marker = self._marker(namespaces[0], token)
            deletes: list[str] = []
            inserts: list[str] = []
            for key in sorted(self._dirty):
                deletes += self._deletes(key, marker)
                inserts += self._inserts(key, marker)
            fresh = self._fresh_subject_conditions(released) + self._free_name_conditions()
            guard = self._key_guard() if per_key else self._guard(namespaces)
            gate = f"INSERT {{ {marker} }} WHERE {{ {guard} {fresh} }}"
            advance = self._advance_any(namespaces, marker) if per_key else self._advance(namespaces, marker, token)
            _update_retrying(" ;\n".join([gate, *deletes, *inserts, *advance]))
        except ModelError:
            self.restore(self._clean)
            raise
        except Exception as exc:
            applied = self._landed() if per_key else self._applied_despite(namespaces, token)
            logger.warning(
                "governed_flush_transport_error",
                namespaces=namespaces,
                applied=applied,
                error=type(exc).__name__,
            )
            if not applied:
                self.restore(self._clean)  # nothing was persisted: the mirror returns to the last committed state
                raise
        if not (self._landed() if per_key else self._committed(namespaces, token)):
            self._namespaces += [ns for ns in namespaces if ns not in self._namespaces]
            self._reload()
            raise ModelError(REVISION_CONFLICT, f"the governed store of {namespaces} changed since it was read; retry")
        self._settle_journal(namespaces, per_key)

    def _settle_journal(self, namespaces: list[str], per_key: bool = False) -> None:
        for key in self._dirty:
            if key in self._records:
                self._persisted[key] = self._records[key]
            else:
                self._persisted.pop(key, None)
        for namespace in namespaces:
            following = (self._catalog_revisions.get(namespace) or 0) + 1
            if per_key and self._stored_catalog_revision(namespace) != following:
                # Another writer advanced it too: this mirror never read that change, so a later namespace-guarded
                # flush from it must not pass (it reloads, and is refused revision_conflict).
                following = -1
            self._catalog_revisions[namespace] = following
        self._dirty.clear()
        self._clean = self.snapshot()

    @staticmethod
    def _marker(namespace: str, token: str) -> str:
        """The pattern of this flush's marker: present only after the gate operation found the guard holding."""
        graph, subject = _envelope_graph(namespace), nc._iri(f"{_catalog_subject(namespace)}:flush:{token}")
        return f"GRAPH {graph} {{ {subject} {nc._iri(FLUSH_TOKEN)} {nc._literal(token)} }}"

    def _refuse_corrupt_catalog(self, namespaces: list[str]) -> None:
        corrupt = sorted(set(namespaces) & self._catalog_corrupt)
        if corrupt:
            raise ModelError(
                CORRUPT_RECORD, f"the catalog revision of {corrupt} is repeated or not an integer; repair it to write"
            )

    def _guard(self, namespaces: list[str]) -> str:
        """A WHERE pattern that holds only while each namespace is at the catalog revision this mirror read."""
        parts = []
        for namespace in namespaces:
            graph, subject = _envelope_graph(namespace), nc._iri(_catalog_subject(namespace))
            revision = self._catalog_revisions.get(namespace)
            stated = f"{subject} {nc._iri(CATALOG_REVISION)}"
            parts.append(
                f"GRAPH {graph} {{ {stated} {revision} }}"
                if revision is not None
                else f"FILTER NOT EXISTS {{ GRAPH {graph} {{ {stated} ?unread }} }}"
            )
        return " ".join(parts + self._adoption_conditions())

    def _adoption_conditions(self) -> list[str]:
        """Patterns that hold only while each adopted main subject is still exactly its snapshot."""
        conditions = []
        for i, ((namespace, name), snapshot) in enumerate(sorted(self._adopting.items(), key=lambda item: item[0])):
            graph, uri = nc._iri(nc._named_graph(namespace)), nc._iri(nc._metric_uri(namespace, name))
            present = " ".join(f"{uri} {nc._iri(row['p']['value'])} {_term(row['o'])} ." for row in snapshot)
            conditions.append(
                f"GRAPH {graph} {{ {present} }} "
                f"{{ SELECT (COUNT(*) AS ?adopted{i}) WHERE {{ GRAPH {graph} {{ {uri} ?ap{i} ?ao{i} }} }} }} "
                f"FILTER(?adopted{i} = {len(snapshot)})"
            )
        return conditions

    def _stored_catalog_revision(self, namespace: str) -> int | None:
        """The catalog revision stored now; None when it can't be read (the write committed all the same)."""
        try:
            return self._read_catalog_revision(namespace)
        except Exception as exc:
            logger.warning("governed_catalog_revision_unread", error=type(exc).__name__)
            return None

    def _per_key(self) -> bool:
        """Whether this flush only creates or replaces metrics that reference no other object (raw SQL, fragment).

        Such a flush is guarded on the metrics it writes alone (their stored revisions, their names, main's subjects
        they replace), not on the namespace's catalog revision, so writes of different metrics never conflict.
        Any other change (a delete, another kind, a metric with references) is
        guarded on the whole namespace, since its integrity checks read other objects.
        """
        for key in self._dirty:
            raw, persisted = self._records.get(key), self._persisted.get(key)
            if key[1] != "metric" or raw is None or _revision_of(raw) is None:
                return False
            if persisted and _revision_of(persisted) is None:
                return False
            document = json.loads(raw).get("document") or {}
            if any(document.get(k) for k in _REFERENCES) or not set(document.get("measure") or {}) & _STANDALONE:
                return False
        return True

    def _key_guard(self) -> str:
        """A WHERE pattern that holds only while each written metric is still at the revision this mirror read."""
        parts = []
        for key in sorted(self._dirty):
            graph, subject = _envelope_graph(key[0]), nc._iri(_subject(key))
            persisted = self._persisted.get(key)
            parts.append(
                f"GRAPH {graph} {{ {subject} {nc._iri(REVISION)} {_revision_of(persisted)} }}"
                if persisted
                else f"FILTER NOT EXISTS {{ GRAPH {graph} {{ {subject} ?kp ?ko }} }}"
            )
        return " ".join(parts + self._adoption_conditions())

    @staticmethod
    def _advance_any(namespaces: list[str], marker: str) -> list[str]:
        """The last operation of a per-key flush: advance each catalog revision from whatever is stored now."""
        stated, tokened = nc._iri(CATALOG_REVISION), nc._iri(FLUSH_TOKEN)
        deletes, inserts, where = [], [], []
        for i, namespace in enumerate(namespaces):
            graph, subject = _envelope_graph(namespace), nc._iri(_catalog_subject(namespace))
            deletes.append(f"GRAPH {graph} {{ {subject} {stated} ?r{i} . {subject} {tokened} ?t{i} }}")
            inserts.append(f"GRAPH {graph} {{ {subject} {stated} ?n{i} }}")
            where.append(
                f"OPTIONAL {{ GRAPH {graph} {{ {subject} {stated} ?r{i} }} }} "
                f"OPTIONAL {{ GRAPH {graph} {{ {subject} {tokened} ?t{i} }} }} BIND(COALESCE(?r{i}, 0) + 1 AS ?n{i})"
            )
        removed = " ".join([*deletes, marker])
        return [f"DELETE {{ {removed} }} INSERT {{ {' '.join(inserts)} }} WHERE {{ {marker} {' '.join(where)} }}"]

    def _landed(self) -> bool:
        """Whether every written metric is stored now at the revision this flush wrote, bound to its digest.

        That is a per-key flush's commit: the digest is the envelope's own, so another writer's revision never matches.
        """
        try:
            for key in self._dirty:
                revision = _revision_of(self._records.get(key))
                digest = self._history.get((*key, revision)) if revision is not None else None
                if digest is None:
                    return False
                subject, history = nc._iri(_subject(key)), nc._iri(_revision_subject(key, revision or 0))
                pattern = (
                    f"{subject} {nc._iri(REVISION)} {revision} . {history} {nc._iri(DIGEST)} {nc._literal(digest)}"
                )
                if not nc._sparql_query(f"ASK {{ GRAPH {_envelope_graph(key[0])} {{ {pattern} }} }}").get(
                    "boolean", False
                ):
                    return False
        except Exception as exc:
            logger.warning("governed_flush_verify_failed", error=type(exc).__name__)
            return False
        return True

    def _refuse_held_governed_name(self, key: Key) -> None:
        """A metric may not take a name another stored envelope holds, readable or not (one name per namespace)."""
        name = self._metric_name(self._records.get(key)) if key[1] == "metric" else None
        if name is None or name == self._metric_name(self._persisted.get(key)):
            return
        if any(k != key and k[:2] == key[:2] and self._metric_name(r) == name for k, r in self._records.items()):
            raise ModelError(DUPLICATE_NAME, f"metric {name!r} already exists")

    def _free_name_conditions(self) -> str:
        """Gate patterns that hold only while no other envelope holds a name this flush gives a metric."""
        out = []
        for i, key in enumerate(sorted(self._dirty)):
            name = self._metric_name(self._records.get(key)) if key[1] == "metric" else None
            if name is None or name == self._metric_name(self._persisted.get(key)):
                continue
            written = ", ".join(nc._iri(_subject(k)) for k in sorted(self._dirty) if k[0] == key[0])
            out.append(  # an envelope this flush deletes or renames releases its name in the same flush
                f"FILTER NOT EXISTS {{ GRAPH {_envelope_graph(key[0])} {{ ?held{i} {nc._iri(nc.GOVERNED_NAME)} "
                f"{nc._literal(name)} FILTER(?held{i} NOT IN ({written})) }} }}"
            )
        return (" " + " ".join(out)) if out else ""

    def _advance(self, namespaces: list[str], marker: str, token: str) -> list[str]:
        """The last operation: advance every touched catalog revision; the token is bound to the new revision.

        Only one writer can move a namespace from n to n+1 (the gate's guard), so ``rev:n+1``'s token is permanent
        evidence of which flush committed, even after later writers. The catalog subject's own token,
        written before this evidence existed, is removed.
        """
        stated, tokened = nc._iri(CATALOG_REVISION), nc._iri(FLUSH_TOKEN)
        deletes, inserts, optional = [], [], []
        for i, namespace in enumerate(namespaces):
            graph, subject = _envelope_graph(namespace), nc._iri(_catalog_subject(namespace))
            following = (self._catalog_revisions.get(namespace) or 0) + 1
            deletes.append(f"GRAPH {graph} {{ {subject} {stated} ?r{i} . {subject} {tokened} ?t{i} }}")
            evidence = nc._iri(_catalog_revision_subject(namespace, following))
            inserts.append(
                f"GRAPH {graph} {{ {subject} {stated} {following} . {evidence} {tokened} {nc._literal(token)} }}"
            )
            optional.append(
                f"OPTIONAL {{ GRAPH {graph} {{ {subject} {stated} ?r{i} }} }} "
                f"OPTIONAL {{ GRAPH {graph} {{ {subject} {tokened} ?t{i} }} }}"
            )
        where = f"{marker} {' '.join(optional)}"
        removed = " ".join([*deletes, marker])  # the advance also removes this flush's marker
        return [f"DELETE {{ {removed} }} INSERT {{ {' '.join(inserts)} }} WHERE {{ {where} }}"]

    def _applied_despite(self, namespaces: list[str], token: str) -> bool:
        """After a transport error, whether the update applied anyway (its response was lost; a-m2)."""
        try:
            return self._committed(namespaces, token)
        except Exception as exc:
            logger.warning("governed_flush_verify_failed", namespaces=namespaces, error=type(exc).__name__)
            return False

    def _committed(self, namespaces: list[str], token: str) -> bool:
        """Whether every touched namespace's next catalog revision is bound to this flush's token."""
        for namespace in namespaces:
            following = (self._catalog_revisions.get(namespace) or 0) + 1
            rows = _bindings(f"""SELECT ?t WHERE {{ GRAPH {_envelope_graph(namespace)} {{
                {nc._iri(_catalog_revision_subject(namespace, following))} {nc._iri(FLUSH_TOKEN)} ?t }} }}""")
            if [row["t"]["value"] for row in rows] != [token]:
                return False
        return True

    def main_subject(self, namespace: str, name: str) -> list[dict[str, Any]]:
        """Every ``?p ?o`` binding of main's metric subject ``name`` (empty when main has none)."""
        graph, uri = nc._iri(nc._named_graph(namespace)), nc._iri(nc._metric_uri(namespace, name))
        return _bindings(f"SELECT ?p ?o WHERE {{ GRAPH {graph} {{ {uri} ?p ?o }} }}")

    @contextmanager
    def adopting(self, namespace: str, name: str, snapshot: list[dict[str, Any]]) -> Iterator[None]:
        """Within this block a write may replace main's metric subject ``name`` with its governed projection (A5).

        The write applies only while main's subject is still exactly ``snapshot``: main's own writes do not
        advance the catalog revision, so a main update or delete since the snapshot makes nothing apply and
        the write is refused ``revision_conflict``.
        """
        self._adopting[(namespace, name)] = snapshot
        try:
            yield
        finally:
            self._adopting.pop((namespace, name), None)

    def _released_legacy_names(self) -> set[tuple[str, str]]:
        """Legacy names whose governed projection this flush deletes or renames away (free to reuse in it)."""
        released = set()
        for key in self._dirty:
            old = self._legacy_name(self._persisted.get(key)) if key[1] == "metric" else None
            new = self._legacy_name(self._records.get(key)) if key[1] == "metric" else None
            if old is not None and (new is None or new[0] != old[0]):
                released.add((key[0], old[0]))
        return released

    def _new_legacy_target(self, key: Key, released: set[tuple[str, str]]) -> tuple[str, str] | None:
        """The metric-store subject a dirty metric's name claims for the first time, which must not exist yet."""
        new = self._metric_name(self._records.get(key)) if key[1] == "metric" else None
        old = self._metric_name(self._persisted.get(key)) if key[1] == "metric" else None
        if new is None or old == new or (key[0], new) in self._adopting.keys() | released:
            return None
        return key[0], new

    def _fresh_subject_conditions(self, released: set[tuple[str, str]]) -> str:
        """Gate patterns that hold only while each new projection's subject is still absent.

        A main create that races the pre-flush ASK then makes nothing apply (``revision_conflict``) instead of
        merging onto main's subject.
        """
        targets = {t for key in self._dirty if (t := self._new_legacy_target(key, released)) is not None}
        absent = []
        for ns, name in sorted(targets):
            graph, uri = nc._iri(nc._named_graph(ns)), nc._iri(nc._metric_uri(ns, name))
            absent.append(f"FILTER NOT EXISTS {{ GRAPH {graph} {{ {uri} ?mp ?mo }} }}")
        return " ".join(absent)

    def _refuse_foreign_legacy_subject(self, key: Key, released: set[tuple[str, str]]) -> None:
        """A new legacy projection may not land on a metric subject main wrote (never merge onto or delete it)."""
        target = self._new_legacy_target(key, released)
        if target is None:
            return
        graph, uri = nc._iri(nc._named_graph(target[0])), nc._iri(nc._metric_uri(*target))
        if nc._sparql_query(f"ASK {{ GRAPH {graph} {{ {uri} ?p ?o }} }}").get("boolean", False):
            raise ModelError(DUPLICATE_NAME, f"metric {target[1]!r} already exists")

    def _deletes(self, key: Key, guard: str) -> list[str]:
        """Every delete runs before any insert, so a flush may reuse a legacy name it releases (a-m1)."""
        shared = nc._iri(nc._named_graph(key[0]))  # main's projection: the legacy metric subjects
        ops = [_guarded_delete(_envelope_graph(key[0]), nc._iri(_subject(key)), guard)]
        ops += self._legacy_delete(key, shared, guard)
        adopted = self._metric_name(self._records.get(key)) if key[1] == "metric" else None
        if adopted is not None and (key[0], adopted) in self._adopting:
            ops.append(_guarded_delete(shared, nc._iri(nc._metric_uri(key[0], adopted)), guard))
        return ops

    def _inserts(self, key: Key, guard: str) -> list[str]:
        """The envelope and its revisions go to the envelope graph; main's projection to the shared graph."""
        raw = self._records.get(key)
        envelope = ([] if raw is None else self._object_triples(key, raw)) + self._history_triples(key)
        projection = [] if raw is None else self._legacy_triples(key, raw)
        blocks = [
            f"GRAPH {graph} {{\n  {chr(10).join(triples)}\n}}"
            for graph, triples in ((_envelope_graph(key[0]), envelope), (nc._iri(nc._named_graph(key[0])), projection))
            if triples
        ]
        return [f"INSERT {{ {' '.join(blocks)} }} WHERE {{ {guard} }}"] if blocks else []

    def _object_triples(self, key: Key, raw: str) -> list[str]:
        subject = nc._iri(_subject(key))
        try:
            envelope = json.loads(raw)
            version, revision = int(envelope["formatVersion"]), int(envelope["revision"])
        except (ValueError, KeyError, TypeError):
            version, revision = SUPPORTED_FORMAT, 0
        name = self._metric_name(raw) if key[1] == "metric" else None
        return [
            f"{subject} {nc._iri(_TYPE)} {nc._iri(GOVERNED_OBJECT)} .",
            f"{subject} {nc._iri(KIND)} {nc._literal(key[1])} .",
            f"{subject} {nc._iri(KEY)} {nc._literal(key[2])} .",
            f"{subject} {nc._iri(FORMAT_VERSION)} {version} .",
            f"{subject} {nc._iri(REVISION)} {revision} .",
            f"{subject} {nc._iri(ENVELOPE)} {nc._literal(raw)} .",
        ] + ([f"{subject} {nc._iri(nc.GOVERNED_NAME)} {nc._literal(name)} ."] if name is not None else [])

    def _history_triples(self, key: Key) -> list[str]:
        out = []
        for (ns, kind, name, revision), digest in sorted(self._history.items()):
            if (ns, kind, name) != key:
                continue
            h = nc._iri(_revision_subject(key, revision))
            out += [
                f"{h} {nc._iri(_TYPE)} {nc._iri(GOVERNED_REVISION)} .",
                f"{h} {nc._iri(KIND)} {nc._literal(kind)} .",
                f"{h} {nc._iri(KEY)} {nc._literal(name)} .",
                f"{h} {nc._iri(REVISION)} {revision} .",
                f"{h} {nc._iri(DIGEST)} {nc._literal(digest)} .",
            ]
        return out

    # -- main's legacy projection for sqlStatement metrics -----------------

    @staticmethod
    def _metric_name(raw: str | None) -> str | None:
        try:
            return str(json.loads(raw)["document"]["name"]) if raw is not None else None
        except (ValueError, KeyError, TypeError):
            return None

    @staticmethod
    def _legacy_name(raw: str | None) -> tuple[str, dict[str, Any]] | None:
        if raw is None:
            return None
        try:
            envelope = json.loads(raw)
            return str(envelope["document"]["name"]), dict(envelope["legacy"])
        except (ValueError, KeyError, TypeError):
            return None

    def _legacy_delete(self, key: Key, graph: str, guard: str) -> list[str]:
        old = self._legacy_name(self._persisted.get(key)) if key[1] == "metric" else None
        if old is None:
            return []
        return [_guarded_delete(graph, nc._iri(nc._metric_uri(key[0], old[0])), guard)]

    def _legacy_triples(self, key: Key, raw: str) -> list[str]:
        legacy = self._legacy_name(raw) if key[1] == "metric" else None
        if legacy is None:
            return []
        name, projection = legacy
        envelope = json.loads(raw)
        definition = served_definition(name, envelope["document"], projection, _last_writer(envelope))
        return nc._base_vocabulary_triples() + nc.MetricNeptuneClient()._build_triples(key[0], definition)


def _last_writer(facts: dict[str, Any]) -> str | None:
    """Main's ``definedBy``: the principal of the last write, as main's CreateMetric and UpdateMetric record it."""
    return facts.get("updatedBy") or facts.get("definedBy") or None


def metric_store_id(namespace: str, name: str) -> str:
    """The governed id of a metric main wrote: the same for the same namespace and name, before and after it moves."""
    return derived_ulid("coa:metric-store-metric", namespace, name)


def served_definition(
    name: str, document: dict[str, Any], projection: dict[str, Any], defined_by: str | None
) -> nc.MetricDefinition:
    """The definition main's reader serves for a governed sqlStatement metric (its legacy projection)."""
    return nc.MetricDefinition(
        name=name,
        description=document.get("description", ""),
        expression_dialects=[
            nc.MetricDialect(dialect=d["dialect"], expression=d["expression"]) for d in projection["expressionDialects"]
        ],
        data_source_id=projection["dataSourceId"],
        source_table=projection["sourceTable"],
        default_time_grain=document.get("defaultTimeGrain"),
        unit=document.get("unit"),
        return_type=document.get("returnType"),
        defined_by=defined_by,
        label=document.get("label"),
        **_served_metric_store_members(document),
    )


def stored_definition(name: str, stored: Stored) -> nc.MetricDefinition | None:
    """A governed metric as CreateMetric's definition: a raw SQL metric's projection, or a fragment metric's body.

    None for any other kind (UpdateMetric's body can't carry it).
    """
    measure, writer = stored.document.get("measure") or {}, _last_writer(stored.facts)
    if "sqlStatement" in measure and isinstance(stored.facts.get("legacy"), dict):
        return served_definition(name, stored.document, stored.facts["legacy"], writer)
    if "fragment" not in measure:
        return None
    body = measure["fragment"]
    return nc.MetricDefinition(
        name=name,
        description=stored.document.get("description", ""),
        expression_dialects=[],
        data_source_id=body["dataSourceId"],
        source_table=body["sourceTable"],
        default_time_grain=stored.document.get("defaultTimeGrain"),
        unit=stored.document.get("unit"),
        return_type=stored.document.get("returnType"),
        defined_by=writer,
        label=stored.document.get("label"),
        fragment=FragmentSpec.from_dict(dict(body["spec"])),
        **_served_metric_store_members(stored.document),
    )


def fragment_definitions(namespace: str, names: list[str] | None = None) -> list[nc.MetricDefinition]:
    """Every readable governed fragment metric as CreateMetric's definition; only ``names`` when given.

    OSI 1.0 export carries them next to the metric-store metrics, as it did when they were metric-store subjects.
    """
    store = NeptuneEnvelopeStore([namespace])
    out = []
    for key in store.keys(namespace, "metric"):
        try:
            stored = store.get((namespace, "metric", key))
            name = str(stored.document.get("name"))
            if "fragment" in (stored.document.get("measure") or {}) and (names is None or name in names):
                definition = stored_definition(name, stored)
                out += [definition] if definition is not None else []
        except (ModelError, ValueError, KeyError, TypeError):
            continue  # an unreadable record names nothing; the routes list it
    return out


def _served_metric_store_members(document: dict[str, Any]) -> dict[str, Any]:
    """aiContext, ontologyConcepts and effectiveFrom as main's reader serves them, when the document holds them."""
    out: dict[str, Any] = {}
    ai = document.get("aiContext")
    if ai is not None:
        out["ai_context"] = nc.MetricAiContext(
            synonyms=list(ai.get("synonyms", [])),
            instructions=ai.get("instructions", ""),
            examples=list(ai.get("examples", [])),
        )
    if document.get("ontologyConcepts"):
        out["ontology_concepts"] = list(document["ontologyConcepts"])
    if document.get("effectiveFrom") is not None:
        out["effective_from"] = document["effectiveFrom"]
    return out


def governed_request(metric: nc.MetricDefinition) -> dict[str, Any]:
    """A CreateMetric definition as the canonical governed document: the one conversion.

    Raw SQL becomes ``measure.sqlStatement``; a fragment becomes ``measure.fragment``, its FragmentSpec storage dict
    unchanged. label, aiContext, ontologyConcepts and effectiveFrom are kept verbatim.
    """
    request: dict[str, Any] = {"name": metric.name, "description": metric.description}
    if metric.fragment is not None:
        body = {"spec": metric.fragment.to_dict(), "sourceTable": metric.source_table}
        request["measure"] = {"fragment": {**body, "dataSourceId": metric.data_source_id}}
    else:
        request["expression"] = {
            "dialects": [{"dialect": d.dialect, "expression": d.expression} for d in metric.expression_dialects]
        }
        request.update({"dataSourceId": metric.data_source_id, "sourceTable": metric.source_table})
    optional = {
        "label": metric.label,
        "defaultTimeGrain": metric.default_time_grain,
        "returnType": metric.return_type,
        "unit": metric.unit,
    }
    request.update({k: v for k, v in optional.items() if v})  # main writes no triple for an empty one either
    request.update(_metric_store_members(metric))
    return canonical_metric_request(request)


def _metric_store_members(metric: nc.MetricDefinition) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if metric.ai_context is not None:
        ai = metric.ai_context
        out["aiContext"] = {"synonyms": ai.synonyms, "instructions": ai.instructions, "examples": ai.examples}
    if metric.ontology_concepts:
        out["ontologyConcepts"] = list(metric.ontology_concepts)
    if metric.effective_from:
        out["effectiveFrom"] = metric.effective_from
    return out


def migrate_on_edit(
    catalog: Catalog,
    namespace: str,
    name: str,
    document: dict[str, Any],
    principal: str,
    snapshot: list[dict[str, Any]] | None = None,
) -> bool:
    """Write ``document`` in place of main's metric-store subject ``name``: False when main holds none.

    The governed metric is created under ``metric_store_id``, guarded on main's subject exactly as read here, which
    the same update replaces (by the projection of a raw SQL metric, by nothing for another kind). Main's author stays
    ``definedBy``; ``principal`` is ``updatedBy``. A main write since the read applies nothing: ``revision_conflict``.
    """
    store = catalog.store
    snapshot = store.main_subject(namespace, name) if snapshot is None else snapshot
    if not snapshot:
        return False
    author = nc.MetricNeptuneClient()._parse_metric(name, snapshot).defined_by or ""
    with store.adopting(namespace, name, snapshot):
        catalog.create_metric(
            namespace, document, author, metric_id=metric_store_id(namespace, name), updated_by=principal
        )
    return True


def replace_main_subject(
    namespace: str, name: str, snapshot: list[dict[str, Any]], metric: nc.MetricDefinition
) -> bool:
    """Replace main's metric-store subject ``name`` by ``metric``, as main's UpdateMetric does.

    False when the subject is no longer exactly ``snapshot`` (main changed or deleted it since): nothing is written.
    Whether it applied is read from an evidence subject the same update writes beside it, which main never touches,
    so a main write right after ours doesn't make ours read as refused; evidence left behind is only logged.
    """
    client = nc.MetricNeptuneClient()
    graph, uri = nc._iri(nc._named_graph(namespace)), nc._iri(nc._metric_uri(namespace, name))
    token = uuid.uuid4().hex
    evidence = f"{nc._iri(f'{nc.COA}{namespace}:metricWrite:{token}')} {nc._iri(nc.WRITE_TOKEN)} {nc._literal(token)} ."
    triples = [*client._build_triples(namespace, metric), evidence]
    present = " ".join(f"{uri} {nc._iri(row['p']['value'])} {_term(row['o'])} ." for row in snapshot)
    guard = (
        f"GRAPH {graph} {{ {present} }} {{ SELECT (COUNT(*) AS ?held) WHERE {{ GRAPH {graph} {{ {uri} ?hp ?ho }} }} }} "
        f"FILTER(?held = {len(snapshot)})"
    )
    _update_retrying(
        f"DELETE {{ GRAPH {graph} {{ {uri} ?p ?o }} }} INSERT {{ GRAPH {graph} {{ {' '.join(triples)} }} }} "
        f"WHERE {{ {guard} GRAPH {graph} {{ {uri} ?p ?o }} }}"
    )
    if not nc._sparql_query(f"ASK {{ GRAPH {graph} {{ {evidence[:-2]} }} }}").get("boolean", False):
        return False
    try:
        nc._sparql_update(f"DELETE DATA {{ GRAPH {graph} {{ {evidence} }} }}")
    except Exception as exc:  # the metric is written: evidence left behind marks only that write
        logger.warning("metric_write_evidence_not_released", error=type(exc).__name__)
    return True


def delete_metric_envelopes(catalog: Catalog, namespace: str, names: set[str], batch: int | None = None) -> set[str]:
    """Delete the governed metrics named in ``names``, as one change; the names that had one.

    ``catalog`` is the namespace's, with its sources registered, so the reference check sees the other objects as
    they are. The legacy deletes (DELETE /metrics/{name}, BulkDeleteMetrics) call this so the evaluate catalog stops
    serving what they delete (D1). An adopted metric's legacy subject is its projection, so it goes with it.

    Metrics are matched by their stored name, readable or not: an envelope whose source is gone does not read, and
    must go with its legacy half all the same. Breakage that was there before (an object on a gone source)
    does not block the delete; only breakage the delete causes does.

    ``batch`` bounds how many go in one change (one SPARQL update); None sends them all as one.

    Raises:
        ModelError: ``in_use`` when the delete would leave another governed object broken; that batch is not
            deleted (earlier batches stay deleted, and a retry finishes the rest).
    """
    found = []
    for row in catalog.listing(namespace):
        if row.kind != "metric":
            continue
        try:
            name = catalog.stored_document(namespace, row).get("name")
        except ModelError:
            continue  # a record that does not even parse names nothing
        if name in names:
            found.append((str(name), row.key))
    keys = [("metric", metric_id) for _, metric_id in found]
    size = batch or len(keys) or 1
    for start in range(0, len(keys), size):  # each batch is its own change and its own update
        catalog.delete_all(namespace, keys[start : start + size], tolerate_existing=True)
    return {name for name, _ in found}


class DualReader:
    """Reads the records the governed writer did not write: main's legacy metrics and raw fragment literals."""

    def __init__(self, namespace: str) -> None:
        """Read from ``namespace``'s governed-metrics graph."""
        self.namespace = namespace

    def legacy_metrics(self) -> list[nc.MetricDefinition]:
        """Every metric main's reader serves, by name."""
        client = nc.MetricNeptuneClient()
        return sorted(client.list_metrics(self.namespace, limit=10_000), key=lambda m: m.name)

    def fragment_records(self, names: set[str] | None = None) -> list[ReadResult]:
        """Every stored fragmentSpec literal, readable or flagged corrupt (never dropped); only ``names`` when given.

        The names are filtered before any literal is parsed, so a record outside them is never read as a fragment.
        """
        graph = nc._iri(nc._named_graph(self.namespace))
        rows = _bindings(f"""SELECT ?s ?spec ?ds ?table WHERE {{ GRAPH {graph} {{
            ?s {nc._iri(FRAGMENT_SPEC)} ?spec .
            OPTIONAL {{ ?s {nc._iri(nc.COA_VOCAB + "dataSourceId")} ?ds }}
            OPTIONAL {{ ?s {nc._iri(nc.COA_VOCAB + "sourceTable")} ?table }} }} }} ORDER BY ?s""")
        raw = []
        for row in rows:
            entry = {"name": row["s"]["value"].rsplit(":", 1)[-1], "fragmentSpec": row["spec"]["value"]}
            if names is not None and entry["name"] not in names:
                continue
            entry.update(
                {k: row[v]["value"] for k, v in (("dataSourceId", "ds"), ("sourceTable", "table")) if v in row}
            )
            raw.append(entry)
        return read_fragment_records(raw)


@dataclass(frozen=True)
class AdoptionRow:
    """What adoption did with one metric main wrote: ``adopted``, ``already_governed`` or ``refused``."""

    name: str
    status: str
    code: str | None = None
    reason: str | None = None


def _refuse_unless_served_unchanged(metric: nc.MetricDefinition, request: dict[str, Any]) -> None:
    """Adoption may not change what main serves, and so what Tier 1 executes; refuse naming what differs."""
    if metric.fragment is not None:
        raise ModelError(UNSUPPORTED_KIND, f"metric {metric.name!r} is a fragment metric; it does not adopt as SQL")
    governed = decode_metric(request, "adoption", (metric.defined_by or "", ""))
    measure = governed.measure
    if not isinstance(measure, SqlStatementMeasure):
        raise ModelError(UNSUPPORTED_KIND, f"metric {metric.name!r} does not adopt as a sqlStatement metric")
    projection = {
        "expressionDialects": [{"dialect": d, "expression": e} for d, e in measure.dialects],
        "dataSourceId": measure.data_source_id,
        "sourceTable": measure.source_table,
    }
    served = served_definition(metric.name, encode_metric(governed), projection, metric.defined_by or None)
    changed = [f.name for f in fields(nc.MetricDefinition) if getattr(served, f.name) != getattr(metric, f.name)]
    if changed:
        raise ModelError(UNSUPPORTED_KIND, f"adopting {metric.name!r} would change what main serves: {changed}")


def _adopt_one(
    catalog: Catalog,
    store: NeptuneEnvelopeStore,
    namespace: str,
    name: str,
    adopter: tuple[str, Callable[[], str] | None],
) -> AdoptionRow:
    """Adopt one main metric from a single snapshot of its subject, guarded on that snapshot."""
    principal, new_id = adopter
    try:
        snapshot = store.main_subject(namespace, name)
        if not snapshot:
            raise ModelError(REVISION_CONFLICT, f"main's metric {name!r} was deleted after it was listed")
        metric = nc.MetricNeptuneClient()._parse_metric(name, snapshot)
        request = governed_request(metric)
        _refuse_unless_served_unchanged(metric, request)
        with store.adopting(namespace, name, snapshot), catalog.tolerating_ambiguity():  # main already serves it
            metric_id = new_id() if new_id is not None else metric_store_id(namespace, name)
            catalog.create_metric(
                namespace, request, metric.defined_by or "", metric_id=metric_id, updated_by=principal
            )
    except ModelError as error:
        return AdoptionRow(name, "refused", error.code, error.message)
    return AdoptionRow(name, "adopted")


def adopt_main_metrics(
    catalog: Catalog, namespace: str, principal: str, new_id: Callable[[], str] | None = None
) -> list[AdoptionRow]:
    """Explicitly migrate every metric main wrote into a governed sqlStatement metric (A5, a-M2).

    Each adoption is its own write: main's subject is replaced by the governed projection of the same
    definition, so main's reader serves what it served before, and ``definedBy`` stays main's author
    (left unrecorded when main recorded none); ``principal`` is ``updatedBy``. An adoption that would change
    the served definition (dialect order, a repeated dialect) is refused. Nothing else may land on a
    main-written subject.
    The governed metric takes ``metric_store_id`` (as ``migrate_on_edit`` does, so a grant by id keeps meaning the same
    metric), or ``new_id()`` when given. A metric adoption cannot carry is refused with the reason and left untouched;
    a re-run is idempotent.
    """
    store = catalog.store
    if not isinstance(store, NeptuneEnvelopeStore):
        raise ModelError(UNSUPPORTED_KIND, "adoption needs the catalog's Neptune envelope store")
    governed = {m.name for m in catalog.metrics(namespace) if isinstance(m.measure, SqlStatementMeasure)}
    rows = []
    for name in sorted({m.name for m in DualReader(namespace).legacy_metrics()}):
        if name in governed:
            rows.append(AdoptionRow(name, "already_governed"))
            continue
        rows.append(_adopt_one(catalog, store, namespace, name, (principal, new_id)))
    return rows


def governed_names(catalog: Catalog, namespace: str) -> frozenset[str]:
    """The names ``catalog``'s governed metrics hold."""
    return frozenset(
        str(document.get("name", ""))
        for row in catalog.listing(namespace)
        if row.kind == "metric" and row.status == "ok"
        for document in [catalog.stored_document(namespace, row)]
        if isinstance(document, dict)
    )


def governed_metric_names(namespace: str) -> frozenset[str]:
    """The names the namespace's governed metrics hold, read from the governed store itself (not the metric view)."""
    return governed_names(Catalog(store=NeptuneEnvelopeStore([namespace])), namespace)
