# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The namespace's governed catalog as the caller's allowedMetrics grant lets them read it.

A governed metric or segment counts as a metric for grants, matched by name or by id. One the grant does not name
reads exactly as a missing one: it is not listed, and reading it by key raises the store's own "no such record"
refusal. A segment used inside a permitted metric's own definition (a filter) is part of that metric: it stays
readable by key, so the metric reads and binds as for an unrestricted caller, but it is never listed, so it is never
offered, got (GetSegment checks the listing) or evaluated on its own. Datasets, entities and relationships are not
metrics and are unchanged. An unrestricted caller (no declared list) and report mode get the catalog itself.

The SQL compiler needs such a segment to apply the metric's filter: ``projected`` adds it to the compiler's view
under a key no caller can name (one random token per request), and points the metric's filter at that key.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.metrics import Metric
from coa_common.governed_model.refusals import (
    AMBIGUOUS_TERM,
    CORRUPT_RECORD,
    DUPLICATE_DEFINITION,
    DUPLICATE_NAME,
    IN_USE,
    UNKNOWN_REFERENCE,
    ModelError,
)
from coa_common.governed_model.segments import Segment

from coa_metrics.governed_sides import field_segment
from coa_metrics.metric_grant import MetricGrant

logger = structlog.get_logger(__name__)

Key = tuple[str, str, str]


class _ReadableStore:
    """An envelope store that answers for ``hidden`` records as for missing ones.

    It also leaves ``unlisted`` out of every listing; everything else is the wrapped store's.
    """

    def __init__(
        self, inner: Any, namespace: str, hidden: set[tuple[str, str]], unlisted: set[tuple[str, str]]
    ) -> None:
        """``hidden`` and ``unlisted`` are (kind, key) pairs of ``namespace``."""
        self._inner, self._namespace = inner, namespace
        self._hidden, self._unlisted = frozenset(hidden), frozenset(hidden | unlisted)

    def _is_hidden(self, key: Key) -> bool:
        return key[0] == self._namespace and (key[1], key[2]) in self._hidden

    def keys(self, namespace: str, kind: str) -> list[str]:
        """The wrapped store's keys, without the hidden and unlisted ones."""
        keys: list[str] = self._inner.keys(namespace, kind)
        if namespace != self._namespace:
            return keys
        return [k for k in keys if (kind, k) not in self._unlisted]

    def get(self, key: Key) -> Any:
        """The record, or for a hidden one the refusal a missing record gets."""
        if self._is_hidden(key):
            raise ModelError(UNKNOWN_REFERENCE, f"no {key[1]} {key[2]!r} in namespace {key[0]!r}")
        return self._inner.get(key)

    def exists(self, key: Key) -> bool:
        """Whether the record is stored and not hidden."""
        return not self._is_hidden(key) and bool(self._inner.exists(key))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class ReadableCatalog(Catalog):
    """A catalog over a ``_ReadableStore``.

    ``part_of`` maps each segment readable only as part of a permitted metric to its name.
    """

    part_of: dict[str, str]
    namespace: str
    flags: dict[str, Any]

    def _writable(self, namespace: str, metric: Metric) -> Metric:
        for flt in metric.filters:
            if flt.segment_id in self.part_of:
                raise ModelError(UNKNOWN_REFERENCE, f"no segment {flt.segment_id!r} in namespace {namespace!r}")
        return super()._writable(namespace, metric)


def readable(store: Any, namespace: str, grant: MetricGrant | None, **flags: Any) -> Catalog:
    """The catalog over ``store`` that ``grant`` lets its caller read (``flags`` are Catalog's own options)."""
    full = Catalog(store=store, **flags)
    if grant is None or grant.allowed is None:
        return full
    hidden, part_of = _hidden(full, namespace, grant)
    if not grant.strict:  # report mode: the catalog as it is; what strict would hide was logged by the grant
        return full
    view = ReadableCatalog(store=_ReadableStore(store, namespace, hidden, set(part_of_keys(part_of))), **flags)
    view.part_of, view.namespace, view.flags = part_of, namespace, dict(flags)
    return view


def kept_back(catalog: Catalog, namespace: str) -> tuple[frozenset[tuple[str, str]], frozenset[str]]:
    """What a readable catalog keeps from its caller: the (kind, key) pairs, and the names of the metrics among them.

    Empty for a catalog that keeps nothing back (no grant, an undeclared list, or report mode).
    """
    if not isinstance(catalog, ReadableCatalog):
        return frozenset(), frozenset()
    inner = Catalog(store=catalog.store._inner, **catalog.flags)
    keys = frozenset(set(catalog.store._hidden) | set(part_of_keys(catalog.part_of)))
    names = frozenset(
        str(_document(inner, namespace, row).get("name", ""))
        for row in inner.listing(namespace)
        if row.kind == "metric" and (row.kind, row.key) in keys
    )
    return keys, names


def for_export(catalog: Catalog, namespace: str) -> tuple[Catalog, list[str]]:
    """The catalog an export writes, and the names of the metrics it withholds.

    A permitted metric whose filter uses a part-of segment cannot be exported whole (the segment is outside the
    grant), and exported without it the file would hold a dangling reference that no import accepts. Such a metric
    is hidden too, and the export reports it by name.
    """
    if not isinstance(catalog, ReadableCatalog) or not catalog.part_of:
        return catalog, []
    withheld: dict[str, str] = {}
    for row in catalog.listing(namespace):
        if row.kind != "metric":
            continue
        document = _document(catalog, namespace, row)
        if any(isinstance(f, dict) and f.get("segment") in catalog.part_of for f in document.get("filters") or []):
            withheld[row.key] = str(document.get("name", row.key))
    store: _ReadableStore = catalog.store
    hidden = set(store._hidden) | {("metric", key) for key in withheld}
    view = ReadableCatalog(store=_ReadableStore(store._inner, namespace, hidden, set(part_of_keys(catalog.part_of))),
                           **catalog.flags)  # fmt: skip
    view.part_of, view.namespace, view.flags = catalog.part_of, namespace, catalog.flags
    return view, sorted(withheld.values())


@dataclass(frozen=True)
class Outside:
    """The governed objects a grant keeps from its caller: their keys, and the names a new object would clash with."""

    keys: frozenset[tuple[str, str]] = frozenset()
    metric_names: frozenset[str] = frozenset()
    segment_names: frozenset[tuple[str, str]] = field(default_factory=frozenset)  # (name, scope as JSON)
    paths: frozenset[str] = frozenset()

    def hides_path(self, path: str) -> bool:
        """Whether a carried path is one of these objects' own (by :func:`_carried_paths`), not one sharing a name."""
        return path in self.paths

    def holds(self, dependent: str) -> bool:
        """Whether an in_use dependent (``kind:key``, or ``key (unreadable)``) is one of these objects."""
        kind, _, key = dependent.partition(":")
        return (kind, key) in self.keys or any(dependent == f"{k} (unreadable)" for _, k in self.keys)


def outside_grant(catalog: Catalog, namespace: str, grant: MetricGrant | None) -> Outside:
    """What ``grant`` keeps its caller from in ``catalog``: hidden objects and part-of segments.

    It is empty when the grant keeps nothing: no grant, an undeclared list, or report mode.
    """
    if grant is None or grant.allowed is None or not grant.strict:
        return Outside()
    hidden, part_of = _hidden(catalog, namespace, grant)
    keys = hidden | set(part_of_keys(part_of))
    documents = {(row.kind, row.key): _document(catalog, namespace, row) for row in catalog.listing(namespace)}
    names = {k: d for k, d in documents.items() if k in keys}
    metric_names = frozenset(str(d.get("name", "")) for (kind, _), d in names.items() if kind == "metric")
    return Outside(
        keys=frozenset(keys),
        metric_names=metric_names,
        segment_names=frozenset(
            (str(d.get("name", "")), _scope(d)) for (kind, _), d in names.items() if kind == "segment"
        ),
        paths=_carried_paths(catalog, namespace, keys, metric_names),
    )


def _carried_paths(catalog: Catalog, namespace: str, keys: set[tuple[str, str]], metric_names: Any) -> frozenset[str]:
    """The carried paths the exports write for these objects.

    ``metric:<name>``, and ``field:<dataset>.<name>`` for a segment Ossie writes as a field of its dataset.
    """
    datasets = {d.name: d for d in catalog.datasets(namespace)}
    segments: list[Segment] = [s for s in catalog.segments(namespace) if ("segment", s.segment_id) in keys]
    fields = {
        f"field:{s.scope.dataset}.{s.name}"
        for s in segments
        if s.scope.dataset in datasets and field_segment(s, datasets[s.scope.dataset])
    }
    return frozenset({f"metric:{name}" for name in metric_names} | fields)


def colliding(outside: Outside, documents: list[dict[str, Any]]) -> ModelError | None:
    """The refusal a visible object of the same key or name would give a document, for one the grant keeps out.

    A name can't be created twice, so an object outside the grant still blocks it; the refusal names only the
    caller's own key or name, exactly as for a visible collision, and nothing of the hidden object. The key or name
    is taken whatever else is wrong with the file, so it is checked first. A document without a text kind and key
    and an object document is left to the import's own refusal, which every caller gets alike.
    """
    for item in documents:
        kind, key, document = item.get("kind"), item.get("key"), item.get("document")
        if not (isinstance(kind, str) and isinstance(key, str) and isinstance(document, dict)):
            continue
        name = str(document.get("name", ""))
        if kind == "metric" and name in outside.metric_names:
            return ModelError(DUPLICATE_NAME, f"metric {name!r} already exists")
        if kind == "segment" and (name, _scope(document)) in outside.segment_names:
            return ModelError(DUPLICATE_NAME, f"segment {name!r} already exists in this scope")
        if (kind, key) in outside.keys:
            return ModelError(DUPLICATE_NAME, f"{kind} {key!r} already exists")
    return None


def as_found(catalog: Catalog, namespace: str, grant: MetricGrant | None, **flags: Any) -> Catalog:
    """The catalog over ``catalog``'s store that lists what the caller lists, once :func:`drop_hidden` has run.

    A segment readable only inside a permitted metric stays readable for that metric and is left out of every
    listing, so a new object answers as in a namespace without it. A dry run must run on this catalog itself.
    """
    if grant is None or grant.allowed is None or not grant.strict:
        return catalog
    _, part_of = _hidden(catalog, namespace, grant)
    if not part_of:
        return catalog
    view = ReadableCatalog(store=_ReadableStore(catalog.store, namespace, set(), set(part_of_keys(part_of))), **flags)
    view.part_of, view.namespace, view.flags = part_of, namespace, dict(flags)
    return view


def drop_hidden(catalog: Catalog, namespace: str, grant: MetricGrant | None) -> None:
    """Remove the objects ``grant`` hides from ``catalog``'s pending write, for a dry run that is rolled back.

    The catalog is then the namespace as its caller finds it: what the grant hides is missing, and a segment a
    permitted metric uses stays, as that metric needs it.
    """
    if grant is None or grant.allowed is None or not grant.strict:
        return
    hidden, _ = _hidden(catalog, namespace, grant)
    for kind, key in sorted(hidden):
        catalog.store.delete((namespace, kind, key))


class _DryRun(Exception):
    """Raised at the end of a dry run so that its write is rolled back."""


def dry_run(catalog: Catalog, attempt: Callable[[], Any]) -> None:
    """Run ``attempt`` inside one write of ``catalog`` that is always rolled back; raises the attempt's refusal."""

    def rolled_back() -> None:
        attempt()
        raise _DryRun

    try:
        catalog.atomically(rolled_back)  # a raise restores the snapshot before any flush to the store
    except _DryRun:
        return


CORRUPT_RECORD_MESSAGE = "A stored object this change reads is unreadable; ask an operator to repair it, then retry."


def redacted(err: ModelError, outside: Outside) -> dict[str, Any]:
    """Keep integrity feedback to dependency existence, regardless of dependent kind or grant visibility."""
    if err.code == IN_USE:
        return {"code": err.code, "message": "Other objects depend on this one; remove those references first."}
    if err.code in (AMBIGUOUS_TERM, DUPLICATE_DEFINITION) and any(outside.holds(d) for d in err.dependents):
        return {  # one code whatever the hidden object is: neither its kind nor its definition is the caller's to learn
            "code": AMBIGUOUS_TERM,
            "message": "a phrase of this definition is already answered to by an object outside your grant; "
            "choose another name, synonym or trigger",
        }
    if err.code == CORRUPT_RECORD:  # the store's message carries the decoder's exception text: logged, not shown
        logger.warning("governed_refusal_corrupt_record", detail=err.message)
        return {"code": err.code, "message": CORRUPT_RECORD_MESSAGE}
    return {"code": err.code, "message": err.message}


def _scope(document: dict[str, Any]) -> str:
    return json.dumps(document.get("scope") or {}, sort_keys=True)


def part_of_keys(part_of: dict[str, str]) -> list[tuple[str, str]]:
    """The store keys of the part-of segments."""
    return [("segment", segment_id) for segment_id in part_of]


def _hidden(catalog: Catalog, namespace: str, grant: MetricGrant) -> tuple[set[tuple[str, str]], dict[str, str]]:
    """The (kind, key) pairs the grant hides, and the segments readable only inside a permitted metric."""
    documents = {(row.kind, row.key): _document(catalog, namespace, row) for row in catalog.listing(namespace)}
    metrics = {k: d for (kind, k), d in documents.items() if kind == "metric"}
    segments = {k: d for (kind, k), d in documents.items() if kind == "segment"}
    readable_metrics = {k for k, d in metrics.items() if grant.permits_object(str(d.get("name", "")), k)}
    readable_segments = {
        k for k, d in segments.items() if grant.permits_object(str(d.get("name", "")), k, kind="segment")
    }
    referenced = {
        str(f.get("segment")) for k in readable_metrics for f in metrics[k].get("filters") or [] if isinstance(f, dict)
    }
    part_of = {k: str(segments[k].get("name", "")) for k in sorted(referenced & set(segments) - readable_segments)}
    hidden = {("metric", k) for k in set(metrics) - readable_metrics}
    hidden |= {("segment", k) for k in set(segments) - readable_segments - set(part_of)}
    return hidden, part_of


def _document(catalog: Catalog, namespace: str, row: Any) -> dict[str, Any]:
    """The stored document of a metric or segment row; {} when unreadable (it is then matched by its key alone)."""
    if row.kind not in ("metric", "segment"):
        return {}
    try:
        document = catalog.stored_document(namespace, row)
    except ModelError:
        return {}
    return document if isinstance(document, dict) else {}


def projected(catalog: Catalog, build: Any) -> Any:
    """``build(catalog)`` (the compiler's view), with every part-of segment addressable by its metric only.

    For a ``ReadableCatalog`` with part-of segments, the view is built over the same records with those segments
    listed, then each is moved to a key no caller can name and the permitted metrics' filters follow it.
    """
    if not isinstance(catalog, ReadableCatalog) or not catalog.part_of:
        return build(catalog)
    listed = Catalog(store=_listed_part_of(catalog), **catalog.flags)
    for source_id in sorted({d.source.data_source_id for d in catalog.datasets(catalog.namespace)}):
        source = catalog.source(catalog.namespace, source_id)
        if source is not None:
            listed.register_source(catalog.namespace, source)
    full = build(listed)
    token = secrets.token_hex(16)
    private = {}
    for segment_id, name in catalog.part_of.items():
        hidden_key = f"\x00{token}:{segment_id}"
        for key in (segment_id, name):
            if full.segments.get(key) is not None and full.segments[key] is full.segments.get(segment_id):
                private[key] = hidden_key
    segments = {k: v for k, v in full.segments.items() if k not in private}
    segments |= {private[sid]: full.segments[sid] for sid in catalog.part_of if sid in private}
    # A listed segment is named by its name whenever no other listed one shares it, as for an unrestricted caller:
    # a part-of segment of the same name neither blocks nor reveals it.
    shown = catalog.segments(catalog.namespace)
    names = [s.name for s in shown]
    for s in shown:
        if names.count(s.name) == 1 and s.segment_id in full.segments:
            segments[s.name] = full.segments[s.segment_id]
    metrics = {
        name: replace(m, filters=tuple(replace(f, segment=private.get(f.segment, f.segment)) for f in m.filters))
        for name, m in full.metrics.items()
    }
    return replace(full, segments=segments, metrics=metrics)


def _listed_part_of(catalog: ReadableCatalog) -> _ReadableStore:
    store: _ReadableStore = catalog.store
    return _ReadableStore(store._inner, store._namespace, set(store._hidden), set())
