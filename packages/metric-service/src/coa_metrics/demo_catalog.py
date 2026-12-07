# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DEV-ONLY in-memory stand-ins for the metric service: a local SPARQL store, a sources registry and a demo catalog.

The dev-only local API (``packages/metric-service/scripts/local_api.py``) and the unit tests serve the real handlers
over these: ``install`` points the Neptune transport and the sources registry at them, ``load_demo_catalog`` imports a
demo's governed documents. Nothing here changes authorization: the handlers' grant rules apply unchanged.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from coa_common.governed_model.catalog import Catalog
from coa_common.sparql_parse_lock import PARSE_LOCK
from rdflib import Dataset
from rdflib.plugins.sparql.algebra import translateQuery, translateUpdate
from rdflib.plugins.sparql.parser import parseQuery, parseUpdate

from coa_metrics import neptune_client
from coa_metrics.api import evaluate_catalog, evaluate_metrics, governed_import
from coa_metrics.governed_store import NeptuneEnvelopeStore

_saved: dict[str, Any] = {}


class LocalSparql:
    """A SPARQL 1.1 engine over one in-memory RDFLib dataset, standing in for Neptune."""

    def __init__(self) -> None:
        """Start with an empty dataset."""
        self.dataset = Dataset()
        self._lock = threading.Lock()

    def query(self, text: str) -> dict[str, Any]:
        """Run a query and return SPARQL JSON results; it parses under the process-wide parse lock."""
        with PARSE_LOCK:
            prepared = translateQuery(parseQuery(text), initNs=dict(self.dataset.namespaces()))
        with self._lock:
            result: dict[str, Any] = json.loads(self.dataset.query(prepared).serialize(format="json") or b"{}")
        return result

    def update(self, text: str) -> None:
        """Run an update request; it parses under the process-wide parse lock."""
        with PARSE_LOCK:
            prepared = translateUpdate(parseUpdate(text), initNs=dict(self.dataset.namespaces()))
        with self._lock:
            self.dataset.update(prepared)


class LocalSources:
    """Main's registered data-source items, held in memory."""

    def __init__(self, namespaces: frozenset[str] = frozenset()) -> None:
        """Start with no sources, serving ``namespaces``."""
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.registered_at: dict[tuple[str, str], float] = {}
        self.namespaces = namespaces

    def register(self, namespace: str, item: dict[str, Any]) -> None:
        """Hold main's item for ``namespace``, keyed by namespace and sourceId as main's registry is."""
        self.items[(namespace, item["sourceId"])] = item
        self.registered_at[(namespace, item["sourceId"])] = datetime.now(UTC).timestamp()  # Smithy epoch seconds

    def listed(self, namespace: str, source_type: str | None = None) -> dict[str, Any]:
        """The namespace's sources in the ListSources shape.

        A demo source is registered by the loader as verified, so an item without a status lists as APPROVED, and
        one without a type as DATABASE (as main stores an RDF_SPARQL source).
        """
        items = [
            {
                "sourceId": item["sourceId"],
                "namespaceId": ns,
                "name": item.get("name", item["sourceId"]),
                "sourceType": item.get("sourceType", "DATABASE"),
                "sourceSubType": item["sourceSubType"],
                "status": item.get("status", "APPROVED"),
                "createdAt": self.registered_at[(ns, source_id)],
            }
            for (ns, source_id), item in sorted(self.items.items())
            if ns == namespace
        ]
        return {"items": [i for i in items if source_type is None or i["sourceType"] == source_type]}

    async def namespace_exists(self, namespace: str) -> bool:
        """Whether the local API serves ``namespace``."""
        return namespace in self.namespaces

    async def get_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        """The registered item, or ``{}``; one registered without a status reads APPROVED, as the listing shows it."""
        item = self.items.get((namespace, data_source_id), {})
        return {**item, "status": item.get("status", "APPROVED")} if item else {}

    # In memory a missing record is definitive; no transport timeout can mask an unavailable registry.
    lookup_source = get_source

    async def list_sources(self, namespace: str) -> list[dict[str, Any]]:
        """Every registered item of ``namespace``."""
        return [item for (ns, _), item in sorted(self.items.items()) if ns == namespace]


def install(store: LocalSparql, sources: LocalSources, env: dict[str, str]) -> None:
    """Point the Neptune transport, the sources registry and the environment at the local stand-ins."""
    _saved.setdefault("query", neptune_client._sparql_query)
    _saved.setdefault("update", neptune_client._sparql_update)
    _saved.setdefault("registry", evaluate_metrics._sources_registry)
    _saved.setdefault("env", {k: os.environ.get(k) for k in env})
    neptune_client._sparql_query = store.query  # type: ignore[assignment]
    neptune_client._sparql_update = store.update  # type: ignore[assignment]
    evaluate_metrics._sources_registry = lambda: sources  # type: ignore[assignment,return-value]
    os.environ.update(env)


def uninstall() -> None:
    """Restore what ``install`` replaced."""
    if not _saved:
        return
    neptune_client._sparql_query = _saved.pop("query")
    neptune_client._sparql_update = _saved.pop("update")
    evaluate_metrics._sources_registry = _saved.pop("registry")
    for key, value in _saved.pop("env").items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def load_demo_catalog(namespace: str, path: Path, sources: LocalSources) -> dict[str, Any]:
    """Register the catalog's source as main would hold it, then import its governed documents."""
    doc = json.loads(path.read_text())
    sources.register(namespace, doc["source"])
    exported = {"documents": doc["documents"], "loss": doc.get("loss", [])}
    return governed_import.import_model(namespace, doc["source"], exported, principal="local-demo")


def discovery(namespace: str) -> dict[str, Any]:
    """DEV-ONLY: what the evaluate panel offers, read from the governed store (``evaluate_catalog.catalog_view``)."""
    catalog = Catalog(store=NeptuneEnvelopeStore([namespace]), require_segment_semantics=True)
    return evaluate_catalog.catalog_view(catalog, namespace)
