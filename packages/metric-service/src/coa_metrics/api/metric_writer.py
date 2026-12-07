# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The one metric writer: CreateMetric, UpdateMetric and the OSI 1.0 import write through the governed catalog.

Every metric is a governed envelope. A raw SQL metric's envelope also writes its projection, main's metric-store
subject, in the same SPARQL update; a fragment metric is the envelope alone. A name is held once per namespace, across
kinds: the catalog refuses a governed name, and the store refuses a name a metric-store subject holds.

A metric only main wrote is migrated on its first edit: the edit is a create under ``metric_store_id``, guarded on
main's subject exactly as it was read, which it replaces. A main write since the read makes nothing apply.

A raw SQL body main accepts that the governed form can't hold (a repeated dialect, or a source the governed source
mapping can't represent) is written as main wrote it: the metric-store subject alone, logged ``adoption_refused``
with its code. It reads, and is edited, as main's. A namespace's unmappable source never fails the writer: it is left
unregistered, logged by code.

Writes of different metrics never conflict: the store guards each raw SQL or fragment write on that metric alone
(``NeptuneEnvelopeStore._per_key``).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import (
    DUPLICATE_NAME,
    REVISION_CONFLICT,
    SCHEMA_VALIDATION,
    UNKNOWN_REFERENCE,
    UNSUPPORTED_KIND,
    ModelError,
)
from coa_common.governed_model.sources import Source, source_from_record
from coa_common.governed_model.store import Stored
from coa_serve.clients.sources_registry import SourceRegistryUnavailableError

from coa_metrics import governed_sides, governed_store, metric_reader
from coa_metrics import neptune_client as nc
from coa_metrics.api import evaluate_metrics, governed_deletes
from coa_metrics.api.main_writer import WriterUnavailableError

logger = structlog.get_logger(__name__)


def _missing(name: str) -> ModelError:
    return ModelError(UNKNOWN_REFERENCE, f"metric {name!r} was deleted while it was edited")


class MetricWriter:
    """One namespace's governed catalog, its sources registered as the metrics written need them."""

    def __init__(self, namespace: str) -> None:
        """Read the namespace's governed store and register the sources its objects name."""
        self.namespace = namespace
        self.store = governed_store.NeptuneEnvelopeStore([namespace])
        self.catalog = Catalog(store=self.store, require_segment_semantics=True)
        self._registered: set[str] = set()
        self._unmapped: dict[str, str] = {}
        self._batch = False
        self._within = False
        self._register(governed_sides.named_source_ids(self.catalog, namespace))

    def _register(self, source_ids: set[str], admitted: str | None = None) -> None:
        """Register each source the registry holds, and the written metric's own.

        ``admitted`` is the written metric's source, which the handler already checked (approved, with its table): one
        the registry doesn't hold (a permissive dev lookup) is registered as a SQL source, as the metric store took it.
        """
        wanted = (source_ids | ({admitted} if admitted else set())) - self._registered
        if wanted:
            try:
                items = evaluate_metrics.run_sync(governed_deletes._lookup(self.namespace, wanted))
            except SourceRegistryUnavailableError as exc:
                raise WriterUnavailableError("the sources registry is unavailable") from exc
            for source_id, item in items.items():
                if not item:
                    continue
                try:
                    self.catalog.register_source(self.namespace, source_from_record(item))
                except ModelError as err:  # a record the governed mapping can't represent: left unregistered
                    self._unmapped[source_id] = err.code
                    logger.info("source_unmapped", code=err.code)
            self._registered |= wanted
        if admitted and self.catalog.source(self.namespace, admitted) is None:
            self.catalog.register_source(self.namespace, Source(admitted, "sql", "TRINO"))

    def governed(self, name: str) -> tuple[str, Stored] | None:
        """The governed metric named ``name``: its id and record, or None."""
        for key in self.catalog.metric_ids(self.namespace):
            try:
                stored = self.store.get((self.namespace, "metric", key))
            except ModelError:
                continue
            if stored.document.get("name") == name:
                return key, stored
        return None

    def _old_form(self, metric: nc.MetricDefinition) -> str | None:
        """Why the governed form can't hold the raw SQL ``metric`` (the refusal code), or None when it can."""
        if metric.fragment is not None:
            return None
        dialects = [d.dialect for d in metric.expression_dialects]
        if len(set(dialects)) != len(dialects):
            return SCHEMA_VALIDATION
        code = self._unmapped.get(metric.data_source_id)
        if code is not None and self.governed(metric.name) is not None:
            # Already governed: it stays governed, and its projection stays main's bytes. The source is registered
            # for admission only, as the metric store took it; Evaluate reads it through its own registration.
            self._admit_unmapped(metric.data_source_id)
            return None
        return code

    def _admit_unmapped(self, source_id: str) -> None:
        if self.catalog.source(self.namespace, source_id) is None:
            self.catalog.register_source(self.namespace, Source(source_id, "sql", "TRINO"))

    def stored(self, name: str) -> tuple[nc.MetricDefinition | None, list[dict[str, Any]]]:
        """The metric ``name`` as an edit reads it, and main's subject as read then (a migrate is guarded on it)."""
        if self.governed(name) is not None:
            return self.definition(name), []
        snapshot = self.store.main_subject(self.namespace, name)
        return (nc.MetricNeptuneClient()._parse_metric(name, snapshot) if snapshot else None), snapshot

    def definition(self, name: str) -> nc.MetricDefinition | None:
        """The governed metric ``name`` as CreateMetric's definition, or None (none, or a kind it can't carry)."""
        found = self.governed(name)
        return None if found is None else governed_store.stored_definition(name, found[1])

    def model(self, name: str) -> dict[str, Any] | None:
        """The metric ``name`` as a read answers it in ``model`` (before schema visibility), or None."""
        found = metric_reader.read_one(self.namespace, name)
        return None if found is None else found.shape

    def create(self, metric: nc.MetricDefinition, principal: str) -> None:
        """Create ``metric``; ``duplicate_name`` when either store holds its name."""
        self._register(set(), metric.data_source_id)
        code = self._old_form(metric)
        if code is not None:
            self._write_old_form(metric, code, create=True)
            return
        try:
            self.catalog.create_metric(self.namespace, governed_store.governed_request(metric), principal)
        except ModelError as err:  # the store refused the write: another writer took the name first
            if err.code == REVISION_CONFLICT and not self._batch and self._held(metric.name):
                raise ModelError(DUPLICATE_NAME, f"metric {metric.name!r} already exists") from err
            raise

    def _held(self, name: str) -> bool:
        return self.governed(name) is not None or bool(self.store.main_subject(self.namespace, name))

    def save(self, metric: nc.MetricDefinition, principal: str, snapshot: list[dict[str, Any]] | None = None) -> str:
        """Replace the metric ``metric.name`` (migrating one only main wrote), or create it: updated or created.

        ``snapshot`` is main's subject as the edit read it (``stored``): an edit replaces the metric it read or
        nothing, so a metric deleted since is ``unknown_reference`` (404), never created again. Without it (an
        import), the metric is replaced or created.
        """
        self._register(set(), metric.data_source_id)
        code = self._old_form(metric)
        if code is not None:
            return self._write_old_form(metric, code, create=False, snapshot=snapshot)
        document = governed_store.governed_request(metric)
        found = self.governed(metric.name)
        if found is not None:
            self.catalog.update(self.namespace, "metric", found[0], document, found[1].revision, principal)
            return "updated"
        taken = self.store.main_subject(self.namespace, metric.name) if snapshot is None else snapshot
        if not taken:
            if snapshot is not None:
                raise _missing(metric.name)
            self.catalog.create_metric(self.namespace, document, principal)
            return "created"
        try:
            governed_store.migrate_on_edit(self.catalog, self.namespace, metric.name, document, principal, taken)
        except ModelError as err:
            if err.code == REVISION_CONFLICT and not self.store.main_subject(self.namespace, metric.name):
                raise _missing(metric.name) from err
            raise
        return "updated"

    def _write_old_form(
        self, metric: nc.MetricDefinition, code: str, *, create: bool, snapshot: list[dict[str, Any]] | None = None
    ) -> str:
        """Main's write of ``metric``: its metric-store subject alone.

        The fallback for a metric with no governed record.
        """
        if self.governed(metric.name) is not None:  # only a repeated dialect gets here (``_old_form``)
            raise ModelError(  # a governed metric's projection is never rewritten behind its envelope
                UNSUPPORTED_KIND,
                f"metric {metric.name!r} is a governed metric, which holds each dialect once; list each dialect once",
            )
        if self._batch or self._within:  # the old form is written outside the caller's one write: refuse it there
            raise ModelError(
                UNSUPPORTED_KIND,
                f"metric {metric.name!r} can't be written in this import ({code}: a repeated dialect or a source "
                "the governed model can't represent); write it with CreateMetric or the OSI 1.0 import",
            )
        logger.info("adoption_refused", code=code)
        client = nc.MetricNeptuneClient()
        taken = [] if create else self.store.main_subject(self.namespace, metric.name) if snapshot is None else snapshot
        if taken:
            if governed_store.replace_main_subject(self.namespace, metric.name, taken, metric):
                return "updated"
            if not self.store.main_subject(self.namespace, metric.name):
                raise _missing(metric.name)
            raise ModelError(REVISION_CONFLICT, f"metric {metric.name!r} changed while it was edited")
        if snapshot is not None:
            raise _missing(metric.name)
        try:
            client.create_metric(self.namespace, metric)
        except nc.MetricNameTakenError as exc:
            raise ModelError(DUPLICATE_NAME, f"metric {metric.name!r} already exists") from exc
        return "created"

    @classmethod
    def within(cls, catalog: Catalog, namespace: str) -> MetricWriter:
        """A writer on ``catalog``, an import's own, so its writes are part of that import's one write."""
        writer = cls.__new__(cls)
        writer.namespace, writer.store, writer.catalog = namespace, catalog.store, catalog
        writer._registered = set()
        writer._unmapped = {}
        writer._batch = False
        writer._within = True
        return writer

    def write_all(self, metrics: Sequence[nc.MetricDefinition], principal: str) -> list[tuple[int, ModelError]]:
        """Create every metric in one write, or none: each refused one by its place (-1: the write as a whole).

        Each is admitted as ``create`` admits it. A refusal when the store writes (a name a metric main wrote holds,
        or another writer first) also writes none of them.
        """
        refused: list[tuple[int, ModelError]] = []

        def change() -> None:
            for index, metric in enumerate(metrics):
                try:
                    self.create(metric, principal)
                except ModelError as err:
                    refused.append((index, err))
            if refused:
                raise _BatchRefused

        self._batch = True
        try:
            self.catalog.atomically(change)
        except _BatchRefused:
            return refused
        except ModelError as err:
            named = (i for i, m in enumerate(metrics) if err.message == f"metric {m.name!r} already exists")
            return [(next(named, -1), err)]
        finally:
            self._batch = False
        return []


class _BatchRefused(Exception):
    """A metric of ``write_all``'s batch was refused: the batch is undone."""
