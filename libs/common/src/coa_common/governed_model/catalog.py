# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Namespace-scoped catalog of governed objects.

Every object is stored as one envelope (``store.EnvelopeStore``) and decoded again on
every read, so a readback proves the stored form, not an in-memory copy. Cross-object
checks (registered source, references, reachability, unique names) run before a write,
and a refused write stores nothing.

Updates name the revision they were read at, and a stale one is ``revision_conflict``.
An update or delete that would leave another object with a dangling or
unreachable reference is undone and refused ``in_use``, naming those objects.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

import structlog

from coa_common.governed_model import _shape
from coa_common.governed_model.ambiguity import (
    Claims,
    claims_of,
    metric_terms,
    require_unambiguous_across,
    require_unambiguous_metric,
    require_unambiguous_segment,
)
from coa_common.governed_model.bodies import body_fields, body_language, check_comparison_types
from coa_common.governed_model.compilable import require_compilable
from coa_common.governed_model.datasets import Dataset, Field, decode_dataset, encode_dataset
from coa_common.governed_model.entities import Entity, RdfIriIdentity, decode_entity, encode_entity
from coa_common.governed_model.ids import new_ulid
from coa_common.governed_model.languages import language
from coa_common.governed_model.metrics import (
    NUMERIC_DATATYPES,
    NUMERIC_ONLY,
    READ_ONLY_MEASURES,
    FragmentMeasure,
    Metric,
    MetricFilter,
    SparqlStatementMeasure,
    SqlStatementMeasure,
    decode_metric,
    encode_metric,
)
from coa_common.governed_model.refusals import (
    AMBIGUOUS_TERM,
    CONFLICTING_ENTITY,
    CORRUPT_RECORD,
    CROSS_SOURCE,
    DUPLICATE_DEFINITION,
    DUPLICATE_NAME,
    IN_USE,
    INVALID_DATASET,
    REGISTRATION_PROBE_FAILED,
    REVISION_CONFLICT,
    SCHEMA_VALIDATION,
    UNBOUND_PARAMETER,
    UNKNOWN_REFERENCE,
    UNREACHABLE_DIMENSION,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.relationships import Relationship, decode_relationship, encode_relationship
from coa_common.governed_model.segments import (
    Segment,
    SegmentScope,
    check_value,
    decode_segment,
    encode_segment,
    missing_semantics,
)
from coa_common.governed_model.sources import Capabilities, Source, admit_source
from coa_common.governed_model.store import EnvelopeStore, Stored

logger = structlog.get_logger(__name__)
KINDS = ("dataset", "relationship", "entity", "segment", "metric")
_KEY = re.compile(r"[A-Za-z0-9_]{1,128}")
"""An object's key: the store keeps its revisions under ``<key>:rev:<n>``, so a key is a plain identifier, of 1-128
characters as the delete routes and the API model take it."""
_STORED_KEY = re.compile(r"[A-Za-z0-9_]+")
"""A key an earlier build may have stored (no length limit): accepted only when that object is written again."""
_REVISION_SHAPE = re.compile(r":rev:")
"""The store keeps an object's revisions as ``<key>:rev:<n>``: a carried path with that shape would read as one."""
_UNSTORABLE = re.compile(r'[\x00-\x20<>"{}|\\^`]|\s')
"""What a store subject can't hold (an IRI reference forbids it): a carried path with it is refused at import."""


def _encodable(path: str) -> bool:
    """Whether the store can write ``path`` as UTF-8 (a lone surrogate it can't)."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@dataclass(frozen=True)
class ProbeResult:
    """What a registration probe found for one relationship: early warning, never a guarantee.

    ``demoted`` means the data contradicts the declared cardinality, so compilers treat the
    relationship as undeclared (one-to-many). The declaration itself is kept.
    """

    demoted: bool = False
    warnings: tuple[str, ...] = ()


RelationshipProbe = Callable[["Catalog", str, Relationship], ProbeResult]
"""Called with the candidate relationship before it is stored, on create and on revise."""


def _with_probe(rel: Relationship, facts: dict[str, Any]) -> Relationship:
    """Attach the persisted registration-probe outcome to a decoded relationship."""
    probe = facts.get("registrationProbe", {})
    return replace(rel, demoted=bool(probe.get("demoted", False)), warnings=tuple(probe.get("warnings", ())))


def _refuse_read_only_form(doc: Any) -> None:
    """Refuse a metric document whose measure is a form this release only reads, by the form's name alone.

    A later release's record of such a form may carry members this one doesn't know: it is still read-only here.
    """
    measure = doc.get("measure") if isinstance(doc, Mapping) else None
    form = next((f for f in READ_ONLY_MEASURES.values() if isinstance(measure, Mapping) and f in measure), None)
    if form is not None:
        raise ModelError(UNSUPPORTED_KIND, f"measure form {form!r} is read-only in this release; it is not written")


def _metric_facts(metric: Metric, principals: dict[str, Any]) -> dict[str, Any]:
    """Envelope facts: the principals, plus main's legacy projection for sqlStatement metrics only."""
    facts = {k: v for k, v in principals.items() if k != "legacy"}
    if isinstance(metric.measure, SqlStatementMeasure):
        facts["legacy"] = {
            "expressionDialects": [{"dialect": d, "expression": e} for d, e in metric.measure.dialects],
            "sourceTable": metric.measure.source_table,
            "dataSourceId": metric.measure.data_source_id,
        }
    return facts


@dataclass(frozen=True)
class Listed:
    """One listing row: every stored record appears, readable or not."""

    kind: str
    key: str
    status: str
    code: str | None = None


class Catalog:
    """Governed objects of every namespace, over one envelope store."""

    def __init__(
        self,
        new_id: Callable[[], str] = new_ulid,
        relationship_probe: RelationshipProbe | None = None,
        store: Any = None,
        require_time_declarations: bool = False,
        require_segment_semantics: bool = True,
        refuse_ambiguous_terms: bool = True,
    ) -> None:
        """Start empty: ``new_id`` mints ids, ``relationship_probe`` probes relationships, ``store`` keeps envelopes.

        ``require_time_declarations`` admits a metric with a time dimension only when it declares its time
        semantics and a zone. ``require_segment_semantics`` registers a segment only when each
        compared parameter declares its operator and the segment its absence semantics; it is on by default,
        and fixtures that predate the declarations opt out explicitly. ``require_time_declarations``
        is off by default, so today's documents, stored objects and reference fixtures are kept.
        ``refuse_ambiguous_terms`` refuses a write that gives a phrase of questions a second meaning (``ambiguity``);
        only a fixture that stands for a catalog an earlier build stored, collisions and all, switches it off.
        """
        self._new_id = new_id
        self._require_time = require_time_declarations
        self._require_semantics = require_segment_semantics
        self._refuse_ambiguity = refuse_ambiguous_terms
        self._tolerating = 0
        self._superseded: dict[tuple[str, str], Any] = {}
        self._probe = relationship_probe
        self._sources: dict[tuple[str, str], Source] = {}
        self._store = store if store is not None else EnvelopeStore()
        self._depth = 0
        self._rewritten: frozenset[tuple[str, str, str]] = frozenset()

    @contextmanager
    def rewriting(self, keys: set[tuple[str, str, str]]) -> Iterator[None]:
        """Within this block, an object stored under one of ``keys`` (namespace, kind, key) may be created again.

        It may be so even where today's key rule would refuse the key new: a key an earlier build stored, re-imported
        unchanged.
        """
        self._rewritten = frozenset(keys)
        try:
            yield
        finally:
            self._rewritten = frozenset()

    def _rewrites_stored(self, namespace: str, kind: str, key: str) -> bool:
        return (namespace, kind, key) in self._rewritten and bool(_STORED_KEY.fullmatch(key))

    @property
    def store(self) -> Any:
        """The envelope store this catalog writes through (its single writer)."""
        return self._store

    # -- generic read --------------------------------------------------------------------

    def _decode(self, kind: str, key: str, stored: Stored) -> Any:
        decoders: dict[str, Callable[[], Any]] = {
            "dataset": lambda: decode_dataset(stored.document),
            "relationship": lambda: _with_probe(decode_relationship(stored.document), stored.facts),
            "entity": lambda: decode_entity(stored.document, entity_id=key),
            "segment": lambda: decode_segment(stored.document, segment_id=key, revision=stored.revision),
            "metric": lambda: decode_metric(
                stored.document,
                key,
                (stored.facts.get("definedBy", ""), stored.facts.get("updatedBy", "")),
                stored.revision,
            ),
        }
        return decoders[kind]()

    def _read(self, namespace: str, kind: str, key: str) -> Any:
        stored = self._store.get((namespace, kind, key))
        try:
            return self._decode(kind, key, stored)
        except (ModelError, KeyError, TypeError, AttributeError) as exc:
            raise ModelError(CORRUPT_RECORD, f"stored {kind} {key!r} does not decode: {exc}") from exc

    def _all(self, namespace: str, kind: str, read: Callable[[str, str], Any]) -> list[Any]:
        """Every readable object of ``kind``; unreadable ones appear only in ``listing``."""
        out = []
        for key in self._store.keys(namespace, kind):
            try:
                out.append(read(namespace, key))
            except ModelError:
                continue
        return out

    def _unreadable(self, namespace: str, kinds: tuple[str, ...] = KINDS) -> list[str]:
        """Stored records that cannot be read: they might hold a conflicting name or a reference."""
        return [f"{row.kind}:{row.key}" for row in self.listing(namespace) if row.status != "ok" and row.kind in kinds]

    def _refuse_if_unreadable(self, namespace: str, kind: str) -> None:
        unreadable = self._unreadable(namespace, (kind,))
        if unreadable:
            raise ModelError(CORRUPT_RECORD, f"uniqueness cannot be checked while {unreadable} are unreadable")

    def listing(self, namespace: str) -> list[Listed]:
        """Every stored record of every kind, flagged ``corrupt`` with its code when it cannot be read."""
        rows = []
        for kind in KINDS:
            for key in self._store.keys(namespace, kind):
                try:
                    self._read(namespace, kind, key)
                    rows.append(Listed(kind, key, "ok"))
                except ModelError as error:
                    rows.append(Listed(kind, key, "corrupt", error.code))
        return rows

    # -- storage facts -------------------------------------------------------------------

    def revision(self, namespace: str, kind: str, key: str) -> int:
        """The current revision of one stored object."""
        return self._store.get((namespace, kind, key)).revision

    def revision_digest(self, namespace: str, kind: str, key: str, revision: int) -> str:
        """The digest permanently bound to one revision."""
        return self._store.revision_digest((namespace, kind, key), revision)

    def format_version(self, namespace: str, kind: str, key: str) -> int:
        """The ``formatVersion`` of one stored record."""
        return self._store.get((namespace, kind, key)).format_version

    def store_digest(self) -> str:
        """A digest over every stored record."""
        return self._store.digest()

    def raw(self, namespace: str, kind: str, key: str) -> str:
        """The stored bytes of one record."""
        return self._store.raw((namespace, kind, key))

    def load_raw(self, namespace: str, kind: str, key: str, raw: str) -> None:
        """Load a record as found in a backing store."""
        self._store.load_raw((namespace, kind, key), raw)
        self._settle()

    # -- sources and datasets ----------------------------------------------------------

    def register_source(self, namespace: str, source: Source) -> None:
        """Register a source in one namespace."""
        self._sources[(namespace, admit_source(source).data_source_id)] = source

    def source(self, namespace: str, data_source_id: str) -> Source | None:
        """The source registered under ``data_source_id`` in ``namespace``."""
        return self._sources.get((namespace, data_source_id))

    def _check_dataset(self, namespace: str, dataset: Dataset) -> Dataset:
        source = self.source(namespace, dataset.source.data_source_id)
        if source is None:
            raise ModelError(INVALID_DATASET, f"source {dataset.source.data_source_id!r} is not registered here")
        spec = language(source.language)
        if spec is None or (dataset.source.table is not None) != (spec.dataset_form == "table"):
            raise ModelError(
                SCHEMA_VALIDATION, f"dataset {dataset.name!r} form does not fit a {source.language} source"
            )
        return dataset

    def create_dataset(self, namespace: str, doc: Any) -> Dataset:
        """Admit and store a dataset whose source is registered in ``namespace``."""
        dataset = self._check_dataset(namespace, decode_dataset(doc))
        self._create(namespace, "dataset", dataset.name, encode_dataset(dataset))
        self._settle()
        return self.get_dataset(namespace, dataset.name)

    def get_dataset(self, namespace: str, name: str) -> Dataset:
        """Read a stored dataset back from its envelope."""
        dataset: Dataset = self._read(namespace, "dataset", name)
        return dataset

    def datasets(self, namespace: str) -> list[Dataset]:
        """Every readable dataset in ``namespace``."""
        return self._all(namespace, "dataset", self.get_dataset)

    def resolve_field(self, namespace: str, ref: str) -> tuple[Dataset, Field]:
        """Resolve ``dataset.field`` inside ``namespace``, or refuse ``unknown_reference``."""
        dataset_name, _, field_name = ref.partition(".")
        dataset = self.get_dataset(namespace, dataset_name)
        found = dataset.field(field_name)
        if found is None:
            raise ModelError(UNKNOWN_REFERENCE, f"dataset {dataset_name!r} declares no field {field_name!r}")
        return dataset, found

    # -- relationships ---------------------------------------------------------------

    def _check_relationship(self, namespace: str, rel: Relationship) -> Relationship:
        ends = (self.get_dataset(namespace, rel.from_dataset), self.get_dataset(namespace, rel.to_dataset))
        if ends[0].source.data_source_id != ends[1].source.data_source_id:
            raise ModelError(CROSS_SOURCE, f"relationship {rel.name!r} joins datasets of two sources")
        tables = all(d.source.table is not None for d in ends)
        graphs = all(d.source.graph_class is not None for d in ends)
        if (rel.from_columns and not tables) or (rel.graph is not None and not graphs):
            raise ModelError(SCHEMA_VALIDATION, f"relationship {rel.name!r} has a path form its datasets cannot use")
        for dataset, columns in zip(ends, (rel.from_columns, rel.to_columns), strict=True):
            missing = [c for c in columns if dataset.field(c) is None]
            if missing:
                raise ModelError(UNKNOWN_REFERENCE, f"dataset {dataset.name!r} declares no fields {missing}")
        self._check_relationship_keys(rel, ends)
        return rel

    @staticmethod
    def _check_relationship_keys(rel: Relationship, ends: tuple[Dataset, Dataset]) -> None:
        """The one side is joined on its primary key; a one-to-one is keyed on both sides (no fan-out either way)."""
        if not rel.from_columns:
            return
        keyed = [(ends[1], rel.to_columns)] + ([(ends[0], rel.from_columns)] if rel.cardinality == "ONE_TO_ONE" else [])
        for dataset, columns in keyed:
            if set(columns) != set(dataset.primary_key):
                raise ModelError(
                    SCHEMA_VALIDATION, f"{rel.name!r} must join {dataset.name} on its key {dataset.primary_key}"
                )

    def _probe_facts(self, namespace: str, rel: Relationship) -> dict[str, Any]:
        try:
            result = self._probe(self, namespace, rel) if self._probe is not None else ProbeResult()
        except Exception as exc:
            raise ModelError(  # never echo executor text: it can carry hosts or credentials
                REGISTRATION_PROBE_FAILED, f"registration probe for {rel.name!r} failed ({type(exc).__name__})"
            ) from exc
        if not isinstance(result.demoted, bool) or not all(isinstance(w, str) for w in result.warnings):
            raise ModelError(
                REGISTRATION_PROBE_FAILED, f"registration probe for {rel.name!r} returned a malformed result"
            )
        return {"registrationProbe": {"demoted": result.demoted, "warnings": list(result.warnings)}}

    def create_relationship(self, namespace: str, doc: Any) -> Relationship:
        """Admit and store a relationship between two datasets of one source in ``namespace``."""
        rel = self._check_relationship(namespace, decode_relationship(doc))
        facts = self._probe_facts(namespace, rel)
        self._create(namespace, "relationship", rel.name, encode_relationship(rel), facts)
        self._settle()
        return self.get_relationship(namespace, rel.name)

    def get_relationship(self, namespace: str, name: str) -> Relationship:
        """Read a stored relationship back from its envelope."""
        rel: Relationship = self._read(namespace, "relationship", name)
        return rel

    def relationship_names(self, namespace: str) -> list[str]:
        """Every stored relationship name in ``namespace``."""
        return self._store.keys(namespace, "relationship")

    def relationships(self, namespace: str) -> list[Relationship]:
        """Every readable relationship in ``namespace``."""
        return self._all(namespace, "relationship", self.get_relationship)

    def reachable_datasets(self, namespace: str, dataset: str) -> set[str]:
        """Datasets reachable from ``dataset`` along many-to-one steps (one-to-one runs both ways)."""
        steps: dict[str, set[str]] = {}
        for rel in self.relationships(namespace):
            if rel.demoted:
                continue  # the data contradicts the declaration, so it is not a many-to-one step
            steps.setdefault(rel.from_dataset, set()).add(rel.to_dataset)
            if rel.cardinality == "ONE_TO_ONE":
                steps.setdefault(rel.to_dataset, set()).add(rel.from_dataset)
        reached, frontier = {dataset}, [dataset]
        while frontier:
            for nxt in steps.get(frontier.pop(), set()) - reached:
                reached.add(nxt)
                frontier.append(nxt)
        return reached

    # -- entities --------------------------------------------------------------------

    @staticmethod
    def _anchor(entity: Entity) -> str:
        identity = entity.identity
        return identity.class_iri if isinstance(identity, RdfIriIdentity) else identity.dataset

    def _check_entity(self, namespace: str, entity: Entity) -> Entity:
        identity = entity.identity
        if isinstance(identity, RdfIriIdentity):
            if not any(d.source.graph_class == identity.class_iri for d in self.datasets(namespace)):
                raise ModelError(UNKNOWN_REFERENCE, f"no dataset declares class {identity.class_iri!r}")
        else:
            dataset = self.get_dataset(namespace, identity.dataset)
            undeclared = [k for k in identity.key if dataset.field(k) is None]
            if undeclared:
                raise ModelError(SCHEMA_VALIDATION, f"entity key names undeclared fields {undeclared}")
        reachable = (
            None if isinstance(identity, RdfIriIdentity) else self.reachable_datasets(namespace, identity.dataset)
        )
        names = [ref.partition(".")[2] for ref in entity.dimensions]
        repeated = sorted({n for n in names if names.count(n) > 1})
        if repeated:
            where = [ref for ref in entity.dimensions if ref.partition(".")[2] in repeated]
            raise ModelError(
                SCHEMA_VALIDATION,
                f"entity dimensions repeat the field name {repeated} across datasets ({where}); "
                "a dimension is named by its field, so give each one a distinct field name",
            )
        for ref in entity.dimensions:
            dataset, found = self.resolve_field(namespace, ref)
            if found.dimension is None:
                raise ModelError(SCHEMA_VALIDATION, f"{ref} is not a declared dimension")
            if reachable is not None and dataset.name not in reachable:
                raise ModelError(UNREACHABLE_DIMENSION, f"{ref} is not reachable many-to-one from the entity's dataset")
        return entity

    def _check_entity_unique(self, namespace: str, entity: Entity) -> None:
        self._refuse_if_unreadable(namespace, "entity")
        for other in self.entities(namespace):
            if other.entity_id == entity.entity_id:
                continue
            if other.name == entity.name:
                raise ModelError(DUPLICATE_NAME, f"entity {entity.name!r} already exists")
            if self._anchor(other) == self._anchor(entity):
                raise ModelError(CONFLICTING_ENTITY, f"entity {other.name!r} already covers {self._anchor(entity)!r}")

    def create_entity(self, namespace: str, doc: Any, entity_id: str | None = None) -> Entity:
        """Admit and store an entity; the service assigns its ``entityId`` (an import keeps the exported one)."""
        entity = self._check_entity(namespace, decode_entity(doc, entity_id=entity_id or self._new_id()))
        self._check_entity_unique(namespace, entity)
        self._create(namespace, "entity", entity.entity_id, encode_entity(entity))
        self._settle()
        return self.get_entity(namespace, entity.entity_id)

    def get_entity(self, namespace: str, entity_id: str) -> Entity:
        """Read a stored entity back from its envelope."""
        entity: Entity = self._read(namespace, "entity", entity_id)
        return entity

    def entity_ids(self, namespace: str) -> list[str]:
        """Every stored entity id in ``namespace``."""
        return self._store.keys(namespace, "entity")

    def entities(self, namespace: str) -> list[Entity]:
        """Every readable entity in ``namespace``."""
        return self._all(namespace, "entity", self.get_entity)

    # -- segments --------------------------------------------------------------------

    def _segment_dataset(self, namespace: str, scope: SegmentScope) -> Dataset | None:
        """The dataset whose fields an SQL body may name (none for a graph entity)."""
        if scope.dataset is not None:
            return self.get_dataset(namespace, scope.dataset)
        identity = self.get_entity(namespace, scope.entity_id or "").identity
        return None if isinstance(identity, RdfIriIdentity) else self.get_dataset(namespace, identity.dataset)

    def _require_segment_semantics(self, segment: Segment) -> None:
        missing = missing_semantics(segment) if self._require_semantics else []
        if missing:
            raise ModelError(SCHEMA_VALIDATION, f"segment {segment.name!r} must declare {missing}")

    def _check_segment(self, namespace: str, segment: Segment) -> Segment:
        dataset = self._segment_dataset(namespace, segment.scope)
        if dataset is None:
            spec = language(body_language(segment.body))
            if spec is None or spec.dataset_form != "graphClass":
                raise ModelError(SCHEMA_VALIDATION, "a graph entity's segment needs a sparql body")
            return segment
        source = self.source(namespace, dataset.source.data_source_id)
        if source is None or source.language != body_language(segment.body):
            raise ModelError(SCHEMA_VALIDATION, f"the body language does not match dataset {dataset.name!r}")
        dialect = getattr(segment.body, "dialect", None)
        if dialect is not None and dialect != source.dialect:
            raise ModelError(SCHEMA_VALIDATION, f"body dialect {dialect!r} is not source dialect {source.dialect!r}")
        missing = sorted(f for f in body_fields(segment.body) if dataset.field(f) is None)
        if missing:
            raise ModelError(UNKNOWN_REFERENCE, f"dataset {dataset.name!r} declares no fields {missing}")
        check_comparison_types(segment, dataset)
        return segment

    def _check_segment_unique(self, namespace: str, segment: Segment) -> None:
        self._refuse_if_unreadable(namespace, "segment")
        for other in self.segments(namespace):
            if other.segment_id != segment.segment_id and (other.name, other.scope) == (segment.name, segment.scope):
                raise ModelError(DUPLICATE_NAME, f"segment {segment.name!r} already exists in this scope")

    def _member_spaces(self, namespace: str) -> Callable[[SegmentScope], dict[str, str]]:
        """A scope's member spaces: key -> the name a refusal shows (an entity's, or a bare dataset's).

        Each entity's member datasets and each dataset's reach are worked out once, however many scopes are asked.
        """
        entities = self.entities(namespace)
        datasets = self.datasets(namespace)
        members: dict[str, frozenset[str]] = {}
        for entity in entities:
            identity = entity.identity
            members[entity.entity_id] = (
                frozenset(d.name for d in datasets if d.source.graph_class == identity.class_iri)
                if isinstance(identity, RdfIriIdentity)
                else frozenset({identity.dataset})
            )
        by_id = {e.entity_id: e for e in entities}
        reached: dict[str, set[str]] = {}

        def spaces(scope: SegmentScope) -> dict[str, str]:
            if scope.entity_id is not None:
                entity = by_id.get(scope.entity_id)
                return {f"entity:{scope.entity_id}": f"entity {entity.name if entity else scope.entity_id!r}"}
            name = scope.dataset or ""
            if name not in reached:
                reached[name] = self.reachable_datasets(namespace, name)
            found = {
                f"entity:{e.entity_id}": f"entity {e.name!r}" for e in entities if members[e.entity_id] & reached[name]
            }
            return found or {f"dataset:{name}": f"dataset {name!r}"}

        return spaces

    def _ambiguity(self, check: Callable[[], None]) -> None:
        """Run an ambiguity check: a refusal stands, unless the write tolerates old ambiguity (then it is logged)."""
        if not self._refuse_ambiguity:
            return
        try:
            check()
        except ModelError as error:
            if error.code not in (AMBIGUOUS_TERM, DUPLICATE_DEFINITION) or not self._tolerating:
                raise
            logger.warning("governed_term_ambiguity_kept", code=error.code, detail=error.message)

    @contextmanager
    def tolerating_ambiguity(self) -> Iterator[None]:
        """Within this block a write that carries an ambiguity in is logged, not refused.

        For writes that carry a catalog stored (or exported) earlier, ambiguity and all: an export's import, the
        legacy metric import, the adoption of main's metrics. Authored writes never use it.
        """
        self._tolerating += 1
        try:
            yield
        finally:
            self._tolerating -= 1

    @contextmanager
    def replacing(self, previous: dict[tuple[str, str], Any]) -> Iterator[None]:
        """Within this block an object written under a ``(kind, key)`` of ``previous`` supersedes that stored object.

        A phrase the superseded object already answered to is then not new ambiguity (a replace import).
        """
        self._superseded = dict(previous)
        try:
            yield
        finally:
            self._superseded = {}

    def stored_objects(self, namespace: str, keys: Iterable[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        """The readable stored segments and metrics among ``keys`` (an unreadable or other record is left out)."""
        out: dict[tuple[str, str], Any] = {}
        for kind, key in keys:
            if kind in ("segment", "metric"):
                try:
                    out[(kind, key)] = self._read(namespace, kind, key)
                except ModelError:
                    continue
        return out

    def _check_segment_ambiguity(self, namespace: str, segment: Segment, previous: Segment | None = None) -> None:
        """Refuse a segment that shares a phrase, preset or fixed condition with its member space, or a metric of it.

        Write time only: stored catalogs are never re-checked, and the segments of other spaces are never compared.
        """
        if not self._refuse_ambiguity:
            return
        previous = previous or self._superseded.get(("segment", segment.segment_id))
        self._ambiguity(lambda: self._segment_clash(namespace, segment, previous))

    def _segment_clash(self, namespace: str, segment: Segment, previous: Segment | None) -> None:
        spaces = self._member_spaces(namespace)
        mine = spaces(segment.scope)
        stored = [s for s in self.segments(namespace) if s.segment_id != segment.segment_id]
        cache: dict[int, Claims] = {}

        def claims(s: Segment) -> Claims:
            return cache.setdefault(id(s), claims_of(s))

        for key, label in mine.items():
            peers = [other for other in stored if key in spaces(other.scope)]
            require_unambiguous_segment(segment, peers, label, previous, claims)
        known = tuple(claims_of(previous).names + claims_of(previous).synonyms) if previous is not None else ()
        for metric in self._all(namespace, "metric", lambda ns, k: self._read(ns, "metric", k)):
            shared = [k for k in (spaces(SegmentScope(dataset=metric.dataset)) if metric.dataset else {}) if k in mine]
            if shared:
                require_unambiguous_across(metric, segment, mine[shared[0]], new_is_metric=False, previous_terms=known)

    def _metric_definition(self, namespace: str, metric: Metric) -> object:
        """What makes two metrics one calculation: the measure over its dataset and the filters with defaults filled."""
        filters = []
        for flt in metric.filters:
            try:
                declared = {p.name: p.default for p in self.get_segment(namespace, flt.segment_id).parameters}
            except ModelError:
                declared = {}
            values = {**{n: d for n, d in declared.items() if d is not None}, **flt.values}
            filters.append((flt.segment_id, tuple(sorted((n, str(v)) for n, v in values.items()))))
        return (metric.measure, metric.dataset, tuple(sorted(filters)))

    def _check_metric_ambiguity(self, namespace: str, metric: Metric, previous: Metric | None = None) -> None:
        """Refuse a metric whose name or synonym is another metric's (or a segment's of its member space)."""
        if not self._refuse_ambiguity:
            return
        previous = previous or self._superseded.get(("metric", metric.metric_id))
        self._ambiguity(lambda: self._metric_clash(namespace, metric, previous))

    def _metric_clash(self, namespace: str, metric: Metric, previous: Metric | None) -> None:
        require_unambiguous_metric(
            metric, self.metrics(namespace), lambda m: self._metric_definition(namespace, m), previous
        )
        if not metric.dataset:
            return
        spaces = self._member_spaces(namespace)
        mine = spaces(SegmentScope(dataset=metric.dataset))
        known = tuple(metric_terms(previous)) if previous is not None else ()
        for segment in self.segments(namespace):
            shared = [k for k in spaces(segment.scope) if k in mine]
            if shared:
                require_unambiguous_across(metric, segment, mine[shared[0]], new_is_metric=True, previous_terms=known)

    def create_segment(self, namespace: str, doc: Any, segment_id: str | None = None) -> Segment:
        """Admit and store a segment; the service assigns its ``segmentId`` (an import keeps the exported one)."""
        segment = self._check_segment(namespace, decode_segment(doc, segment_id=segment_id or self._new_id()))
        self._require_segment_semantics(segment)
        require_compilable(segment)
        self._check_segment_unique(namespace, segment)
        self._check_segment_ambiguity(namespace, segment)
        self._create(namespace, "segment", segment.segment_id, encode_segment(segment))
        self._settle()
        return self.get_segment(namespace, segment.segment_id)

    def get_segment(self, namespace: str, segment_id: str) -> Segment:
        """Read a stored segment back from its envelope."""
        segment: Segment = self._read(namespace, "segment", segment_id)
        return segment

    def segment_ids(self, namespace: str) -> list[str]:
        """Every stored segment id in ``namespace``."""
        return self._store.keys(namespace, "segment")

    def segments(self, namespace: str) -> list[Segment]:
        """Every readable segment in ``namespace``."""
        return self._all(namespace, "segment", self.get_segment)

    # -- metrics ---------------------------------------------------------------------

    def _check_measure(self, namespace: str, metric: Metric) -> set[str]:
        """Check the measure's references; return the datasets reachable from the base."""
        measure = metric.measure
        if isinstance(measure, SqlStatementMeasure | FragmentMeasure | SparqlStatementMeasure):
            if self.source(namespace, measure.data_source_id) is None:
                raise ModelError(INVALID_DATASET, f"source {measure.data_source_id!r} is not registered here")
            return set()
        base = self.get_dataset(namespace, metric.dataset or "")
        if measure.field.partition(".")[0] != base.name:
            raise ModelError(SCHEMA_VALIDATION, f"the measure field {measure.field} is not on {base.name!r}")
        found = self.resolve_field(namespace, measure.field)[1]
        if measure.agg in NUMERIC_ONLY and found.datatype not in NUMERIC_DATATYPES:
            raise ModelError(SCHEMA_VALIDATION, f"{measure.agg} needs a numeric field, not {found.datatype}")
        return self.reachable_datasets(namespace, base.name)

    def _check_reachable_field(self, namespace: str, ref: str, reachable: set[str], dimension: bool) -> Field:
        dataset, found = self.resolve_field(namespace, ref)
        if dimension and found.dimension is None:
            raise ModelError(SCHEMA_VALIDATION, f"{ref} is not a declared dimension")
        if dataset.name not in reachable:
            raise ModelError(UNREACHABLE_DIMENSION, f"{ref} is not reachable many-to-one from the base dataset")
        return found

    def _check_metric_fields(self, namespace: str, metric: Metric, reachable: set[str]) -> None:
        for ref in metric.allowed_dimensions:
            self._check_reachable_field(namespace, ref, reachable, dimension=True)
        for ref in metric.allowed_filters:
            self._check_reachable_field(namespace, ref, reachable, dimension=False)
        if metric.time_dimension is not None:
            self._check_time_dimension(namespace, metric.time_dimension, reachable)

    def _check_time_dimension(self, namespace: str, ref: str, reachable: set[str]) -> None:
        """A time dimension is a declared time field reachable many-to-one; otherwise ``schema_validation``."""
        dataset, found = self.resolve_field(namespace, ref)
        if found.dimension is None or not found.dimension.is_time:
            raise ModelError(SCHEMA_VALIDATION, f"{ref} is not a time field")
        if dataset.name not in reachable:
            raise ModelError(SCHEMA_VALIDATION, f"time field {ref} is not reachable many-to-one from the base dataset")

    def _filter_anchors(self, namespace: str, scope: SegmentScope) -> set[str]:
        """The datasets a metric reaches a segment through: its scope's, or a graph entity's member datasets."""
        dataset = self._segment_dataset(namespace, scope)
        if dataset is not None:
            return {dataset.name}
        identity = self.get_entity(namespace, scope.entity_id or "").identity
        assert isinstance(identity, RdfIriIdentity)
        return {d.name for d in self.datasets(namespace) if d.source.graph_class == identity.class_iri}

    def _bind_filter(self, namespace: str, flt: MetricFilter, reachable: set[str]) -> MetricFilter:
        segment = self.get_segment(namespace, flt.segment_id)
        if not self._filter_anchors(namespace, segment.scope) & reachable:
            raise ModelError(UNREACHABLE_DIMENSION, f"segment {segment.name!r} is not reachable from the base dataset")
        params = {p.name: p for p in segment.parameters}
        undeclared = sorted(set(flt.values) - set(params))
        if undeclared:
            raise ModelError(SCHEMA_VALIDATION, f"segment {segment.name!r} declares no parameters {undeclared}")
        values = {n: check_value(params[n], v, f"filter {segment.name}.{n}") for n, v in flt.values.items()}
        unbound = sorted(n for n, p in params.items() if p.default is None and n not in values)
        if unbound:
            raise ModelError(UNBOUND_PARAMETER, f"segment {segment.name!r} needs values for {unbound}")
        return MetricFilter(flt.segment_id, values)

    def _writable(self, namespace: str, metric: Metric) -> Metric:
        """``metric``, unless its measure form is one this release only reads (``READ_ONLY_MEASURES``).

        A fragment's sourceTable is written only as a table name, since the Tier 1 composer puts it in FROM. A stored
        one is still read as any text (SourceTableName took any), so an older record doesn't turn unreadable.
        """
        form = READ_ONLY_MEASURES.get(type(metric.measure))
        if form is not None:
            raise ModelError(UNSUPPORTED_KIND, f"measure form {form!r} is read-only in this release; it is not written")
        if isinstance(metric.measure, FragmentMeasure):
            _shape.table(metric.measure.source_table, "measure.fragment.sourceTable")
        if isinstance(metric.measure, SqlStatementMeasure) and any(
            d.strip().upper() == "SPARQL" for d, _ in metric.measure.dialects
        ):
            # SPARQL is no SQL dialect: main would serve the query as SQL, which never answers. A SPARQL metric is
            # written through CreateMetric (queryBackend SPARQL, with its checks), never as a SQL statement.
            raise ModelError(
                UNSUPPORTED_KIND,
                "measure.sqlStatement cannot carry dialect SPARQL: create a SPARQL metric with CreateMetric "
                "(queryBackend SPARQL, on a graph source)",
            )
        return metric

    def _check_metric(self, namespace: str, metric: Metric) -> Metric:
        reachable = self._check_measure(namespace, metric)
        self._check_metric_fields(namespace, metric, reachable)
        return replace(metric, filters=tuple(self._bind_filter(namespace, f, reachable) for f in metric.filters))

    def _check_time_declarations(self, namespace: str, metric: Metric) -> None:
        """Admission only (never on read): a time-aware metric declares its semantics and a zone."""
        if not self._require_time or metric.time_dimension is None:
            return
        if metric.time_semantics is None:
            raise ModelError(SCHEMA_VALIDATION, f"metric {metric.name!r} has a time dimension but no timeSemantics")
        dimension = self.resolve_field(namespace, metric.time_dimension)[1].dimension
        if metric.timezone is None and (dimension is None or dimension.stored_timezone is None):
            raise ModelError(
                SCHEMA_VALIDATION, f"metric {metric.name!r} declares no timezone, nor does {metric.time_dimension}"
            )

    def _admit_metric_revision(self, namespace: str, metric: Metric) -> None:
        self._check_time_declarations(namespace, metric)
        self._check_metric_unique(namespace, metric)

    def _check_metric_unique(self, namespace: str, metric: Metric) -> None:
        """One name per namespace, read from every stored metric document.

        A metric that doesn't check here (its source isn't registered in this catalog) still holds its name.
        """
        self._refuse_if_unreadable(namespace, "metric")
        for key in self._store.keys(namespace, "metric"):
            if (
                key != metric.metric_id
                and self._store.get((namespace, "metric", key)).document.get("name") == metric.name
            ):
                raise ModelError(DUPLICATE_NAME, f"metric {metric.name!r} already exists")

    def create_metric(
        self, namespace: str, doc: Any, principal: str, metric_id: str | None = None, updated_by: str | None = None
    ) -> Metric:
        """Admit and store a metric; the service assigns its ``metricId`` (an import keeps a backfilled one).

        ``principal`` is ``definedBy``; ``updated_by`` defaults to it (an adoption keeps main's author).
        """
        _refuse_read_only_form(doc)
        new_id = metric_id or self._new_id()
        editor = principal if updated_by is None else updated_by
        metric = self._check_metric(
            namespace, self._writable(namespace, decode_metric(doc, new_id, (principal, editor)))
        )
        self._check_time_declarations(namespace, metric)
        self._check_metric_unique(namespace, metric)
        self._check_metric_ambiguity(namespace, metric)
        facts = _metric_facts(metric, {"definedBy": principal, "updatedBy": editor})
        self._create(namespace, "metric", metric.metric_id, encode_metric(metric), facts)
        self._settle()
        return self.get_metric(namespace, metric.metric_id)

    def get_metric(self, namespace: str, metric_id: str) -> Metric:
        """Read a stored metric back, with its filter values bound to their segments."""
        stored: Metric = self._read(namespace, "metric", metric_id)
        return self._check_metric(namespace, stored)

    def metric_ids(self, namespace: str) -> list[str]:
        """Every stored metric id in ``namespace``."""
        return self._store.keys(namespace, "metric")

    def metrics(self, namespace: str) -> list[Metric]:
        """Every readable metric in ``namespace``."""
        return self._all(namespace, "metric", self.get_metric)

    # -- writes ------------------------------------------------------------------------

    def _create(self, namespace: str, kind: str, key: str, document: dict[str, Any], facts: Any = None) -> None:
        if not (isinstance(key, str) and (_KEY.fullmatch(key) or self._rewrites_stored(namespace, kind, key))):
            raise ModelError(
                SCHEMA_VALIDATION, f"{kind} key {_shape.preview(key)} must be 1-128 letters, digits and underscores"
            )
        if self._store.exists((namespace, kind, key)):
            raise ModelError(DUPLICATE_NAME, f"{kind} {key!r} already exists")
        self._store.put((namespace, kind, key), document, self._store.next_revision((namespace, kind, key)), facts)

    def _checked(self, namespace: str, kind: str, obj: Any) -> Any:
        checks: dict[str, Callable[[str, Any], Any]] = {
            "dataset": self._check_dataset,
            "relationship": self._check_relationship,
            "entity": self._check_entity,
            "segment": self._check_segment,
            "metric": self._check_metric,
        }
        return checks[kind](namespace, obj)

    def _broken(self, namespace: str) -> list[str]:
        """Readable objects whose references no longer hold."""
        broken = []
        for kind in KINDS:
            for key in self._store.keys(namespace, kind):
                try:
                    obj = self._read(namespace, kind, key)
                except ModelError:
                    continue
                try:
                    self._checked(namespace, kind, obj)
                except ModelError:
                    broken.append(f"{kind}:{key}")
        return broken

    def _commit_or_undo(
        self,
        namespace: str,
        change: Callable[[], None],
        *,
        tolerate_existing: bool = False,
        removed: tuple[tuple[str, str], ...] = (),
    ) -> None:
        def breakage() -> list[str]:
            return self._broken(namespace) + [f"{key} (unreadable)" for key in self._unreadable(namespace)]

        before = set(breakage()) if tolerate_existing else set()
        # An object that was broken already still must not be left naming a removed one: its references are
        # read from the stored documents, whatever else about it fails to check.
        referrers = self._referrers(namespace, removed) if tolerate_existing else []
        state = self._store.snapshot()
        change()
        broken = sorted(set(referrers) | {b for b in breakage() if b not in before})
        if broken:
            self._store.restore(state)
            raise ModelError(IN_USE, f"the change would break {broken}", dependents=broken)

    def _referrers(self, namespace: str, removed: tuple[tuple[str, str], ...]) -> list[str]:
        """The objects outside ``removed`` whose stored documents name a removed key in a reference field."""
        keys = {key for _, key in removed}
        out = []
        for kind in KINDS:
            for key in self._store.keys(namespace, kind):
                if (kind, key) in removed:
                    continue
                try:
                    document = self._store.get((namespace, kind, key)).document
                except ModelError:
                    continue
                if _names_any(document, keys):
                    out.append(f"{kind}:{key}")
        return out

    @staticmethod
    def _encode(kind: str, obj: Any) -> dict[str, Any]:
        encoders: dict[str, Callable[[Any], dict[str, Any]]] = {
            "dataset": encode_dataset,
            "relationship": encode_relationship,
            "entity": encode_entity,
            "segment": encode_segment,
            "metric": encode_metric,
        }
        return encoders[kind](obj)

    def _check_unique(self, namespace: str, kind: str, obj: Any) -> None:
        uniques: dict[str, Callable[[str, Any], None]] = {
            "entity": self._check_entity_unique,
            "segment": self._check_segment_unique,
            "metric": self._admit_metric_revision,
        }
        if kind in uniques:
            uniques[kind](namespace, obj)

    def _check_ambiguity(self, namespace: str, kind: str, key: str, obj: Any, stored: Stored) -> None:
        """An update's ambiguity check: a phrase the stored revision already answered to is not new."""
        try:
            previous = self._decode(kind, key, stored)
        except (ModelError, KeyError, TypeError, AttributeError):
            previous = None  # an unreadable revision makes every phrase new
        if kind == "segment":
            self._check_segment_ambiguity(namespace, obj, previous)
        else:
            self._check_metric_ambiguity(namespace, obj, previous)

    def update(
        self,
        namespace: str,
        kind: str,
        key: str,
        doc: Any,
        expected_revision: int,
        principal: str,
        *,
        tolerate_existing: bool = False,
    ) -> Any:
        """Publish revision n+1 of one object read at revision ``expected_revision``.

        ``tolerate_existing`` refuses only for breakage the change causes: an object already broken before it does
        not block it.
        """
        stored = self._store.get((namespace, kind, key))
        if stored.revision != expected_revision:
            raise ModelError(REVISION_CONFLICT, f"{kind} {key!r} is at revision {stored.revision}")
        if kind == "metric":
            _refuse_read_only_form(doc)
        facts = {**stored.facts, "updatedBy": principal} if kind == "metric" else stored.facts
        candidate = Stored(stored.revision + 1, doc, facts)
        decoded = self._decode(kind, key, candidate)
        obj = self._checked(namespace, kind, self._writable(namespace, decoded) if kind == "metric" else decoded)
        if kind == "segment":
            self._require_segment_semantics(obj)
            require_compilable(obj)
        facts = _metric_facts(obj, facts) if kind == "metric" else facts
        if kind == "relationship":
            facts = {**facts, **self._probe_facts(namespace, obj)}
        if kind in ("dataset", "relationship") and obj.name != key:
            raise ModelError(SCHEMA_VALIDATION, f"a {kind} is keyed by its name; create a new one to rename it")
        self._check_unique(namespace, kind, obj)
        if kind in ("segment", "metric"):
            self._check_ambiguity(namespace, kind, key, obj, stored)
        document = self._encode(kind, obj)
        self._commit_or_undo(
            namespace,
            lambda: self._store.put((namespace, kind, key), document, candidate.revision, facts),
            tolerate_existing=tolerate_existing,
        )
        self._settle()
        return self._checked(namespace, kind, self._read(namespace, kind, key))

    def carry(self, namespace: str, path: str, items: list[dict[str, Any]]) -> None:
        """Keep other vendors' extension items for one object path, re-emitted byte-for-byte on export.

        A path the store can't hold is refused here, inside the import's write, so the import and its validation
        answer 400 rather than the store's write failing.
        """
        if not path or _UNSTORABLE.search(path) or _REVISION_SHAPE.search(path) or not _encodable(path):
            raise ModelError(SCHEMA_VALIDATION, f"carried path {path!r} is not a path the store can hold")
        key = (namespace, "carried", path)
        self._store.put(key, {"items": items}, self._store.next_revision(key))
        self._settle()

    def carried(self, namespace: str, path: str) -> list[dict[str, Any]]:
        """The opaque items carried for one object path."""
        try:
            items: list[dict[str, Any]] = self._store.get((namespace, "carried", path)).document["items"]
        except ModelError:
            return []
        return items

    def atomically(self, change: Callable[[], None]) -> None:
        """Run several writes as one: if any raises, the store returns to its prior state."""
        state = self._store.snapshot()
        self._depth += 1
        try:
            change()
        except Exception:
            self._store.restore(state)
            raise
        finally:
            self._depth -= 1
        self._settle()

    def _settle(self) -> None:
        """Hand a completed top-level write to a persistent store as one unit (its single writer)."""
        flush = getattr(self._store, "flush", None)
        if self._depth == 0 and flush is not None:
            flush()

    def delete(self, namespace: str, kind: str, key: str, *, tolerate_existing: bool = False) -> None:
        """Remove one object, unless another object still references it.

        ``tolerate_existing`` refuses only for breakage the delete causes: an object already broken before it (a
        dataset whose source is gone) does not block deleting something else.
        """
        self._store.get((namespace, kind, key))
        self._commit_or_undo(
            namespace,
            lambda: self._store.delete((namespace, kind, key)),
            tolerate_existing=tolerate_existing,
            removed=((kind, key),),
        )
        self._settle()

    def delete_all(self, namespace: str, keys: list[tuple[str, str]], *, tolerate_existing: bool = False) -> None:
        """Remove several objects as one change, unless an object outside them still references one."""
        for kind, key in keys:
            self._store.get((namespace, kind, key))

        def remove() -> None:
            for kind, key in keys:
                self._store.delete((namespace, kind, key))

        self._commit_or_undo(namespace, remove, tolerate_existing=tolerate_existing, removed=tuple(keys))
        self._settle()

    # -- discovery -----------------------------------------------------------------------

    def capabilities(self, namespace: str, data_source_id: str) -> Capabilities:
        """The source's capability declaration; no read path checks it yet."""
        source = self.source(namespace, data_source_id)
        if source is None:
            raise ModelError(INVALID_DATASET, f"source {data_source_id!r} is not registered here")
        return source.capabilities

    def stored_document(self, namespace: str, row: Listed) -> dict[str, Any]:
        """The stored document of one listed record."""
        return self._store.get((namespace, row.kind, row.key)).document

    def record_keys(self, namespace: str) -> list[tuple[str, str]]:
        """Every stored (kind, key) in ``namespace``."""
        return [(kind, key) for kind in KINDS for key in self._store.keys(namespace, kind)]


_REFERENCE_FIELDS = frozenset({"segment", "segmentId", "metric", "metricId", "entityId"})


def _names_any(document: Any, keys: set[str]) -> bool:
    """Whether a stored document names one of ``keys`` in a reference field (a filter's segment, a scope's entity)."""
    if isinstance(document, dict):
        return any(
            (field in _REFERENCE_FIELDS and isinstance(value, str) and value in keys) or _names_any(value, keys)
            for field, value in document.items()
        )
    if isinstance(document, list):
        return any(_names_any(item, keys) for item in document)
    return False
