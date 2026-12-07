# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Current namespace-scoped metric names for the legacy Serve identity format."""

from __future__ import annotations

import os
import re
from typing import Any, Protocol
from urllib.parse import quote

from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, GOVERNED_VOCAB_URI, URN_PREFIX, governed_envelope_graph
from coa_common.governed_model.ids import derived_ulid
from coa_common.governed_model.store import EnvelopeStore

from .exceptions import GrantUnreadableError

PROFILE_NAMES = "_coa_metric_names"
_SAFE_NAMESPACE = re.compile(r"^[A-Za-z0-9_.-]+$")
_KEY = re.compile(r"[A-Za-z0-9_]{1,128}")
_PAGE = 1000


class GraphQuery(Protocol):
    """The shared bounded read-only graph transport."""

    async def query(self, sparql: str, *, max_results: int = 1000) -> list[dict[str, Any]]:
        """Return flat SPARQL bindings."""
        ...


async def resolve_names(allowed: list[str] | None, namespace: str, graph: GraphQuery | None) -> list[str]:
    """Resolve current names without a catalog cache; unknown ids add no authority.

    The caller puts an overall timeout around these paginated, individually bounded reads. An empty grant needs no
    lookup. Imported keys can look like names, so declared key-shaped strings are resolved too. Segment names never
    become metric aliases.
    """
    if not allowed:
        return []
    prefixes = (f"urn:{URN_PREFIX}:{namespace}:metric:", f"{namespace}:")
    names = {value.removeprefix(prefix) for value in allowed for prefix in prefixes if value.startswith(prefix)}
    identifiers = {value for value in allowed if _KEY.fullmatch(value)}
    if not identifiers:
        return sorted(names)
    if graph is None or not _SAFE_NAMESPACE.fullmatch(namespace):
        raise GrantUnreadableError("Unable to verify current metric permissions")

    envelope_graph = governed_envelope_graph(namespace)
    values = " ".join(f'"{value}"' for value in sorted(identifiers))
    rows = await graph.query(
        f"SELECT ?g ?key ?kind ?envelope WHERE {{ GRAPH <{envelope_graph}> {{ "
        f"VALUES ?key {{ {values} }} "
        'VALUES ?kind { "metric" "segment" } '
        f"?object <{GOVERNED_VOCAB_URI}governedKey> ?key; "
        f"<{GOVERNED_VOCAB_URI}governedKind> ?kind; <{GOVERNED_VOCAB_URI}governedEnvelope> ?envelope . "
        f"}} BIND(<{envelope_graph}> AS ?g) }} LIMIT {len(identifiers) * 2 + 1}",
        max_results=len(identifiers) * 2 + 1,
    )
    unresolved = set(identifiers)
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key, kind = row.get("key"), row.get("kind")
        if row.get("g") != envelope_graph or key not in identifiers or kind not in {"metric", "segment"}:
            continue
        pair = (kind, key)
        if pair in seen:
            raise GrantUnreadableError("Unable to verify current metric permissions")
        seen.add(pair)
        store = EnvelopeStore()
        store.load_raw((namespace, kind, key), row.get("envelope", ""))
        name = store.get((namespace, kind, key)).document.get("name")
        if not isinstance(name, str) or not name:
            raise GrantUnreadableError("Unable to verify current metric permissions")
        unresolved.discard(key)
        if kind == "metric":
            names.add(name)
    unresolved = {key for key in unresolved if len(key) == 26 and key.isascii() and key.isalnum()}
    if unresolved:
        template = os.environ.get("GRAPH_URI_TEMPLATE") or "https://ontology-workbench.local/{namespace}"
        prefix = template.split("{namespace}", 1)[0]
        metric_graph = f"{prefix}{namespace}/{quote(GOVERNED_METRICS_ONTOLOGY_ID, safe='')}"
        offset = 0
        while unresolved:
            rows = await graph.query(
                f"SELECT DISTINCT ?g ?name WHERE {{ GRAPH <{metric_graph}> {{ "
                f"?object <http://www.w3.org/2000/01/rdf-schema#label> ?name; "
                f"<http://www.w3.org/2000/01/rdf-schema#subClassOf> <{GOVERNED_VOCAB_URI}GovernedMetric> . "
                f"}} BIND(<{metric_graph}> AS ?g) }} ORDER BY ?name LIMIT {_PAGE} OFFSET {offset}",
                max_results=_PAGE,
            )
            for row in rows:
                name = row.get("name")
                if row.get("g") != metric_graph or not isinstance(name, str):
                    continue
                key = derived_ulid("coa:metric-store-metric", namespace, name)
                if key in unresolved:
                    names.add(name)
                    unresolved.remove(key)
            if len(rows) < _PAGE:
                break
            offset += len(rows)
    return sorted(names)
