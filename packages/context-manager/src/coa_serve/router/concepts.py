# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The ontology concepts nearest a question.

A k-NN search of the namespace's ontology concept index with the query
embedding. Each hit carries its label, URI and whether it is R2RML-mapped
(Tier-2 capable). A mapped concept whose backing table the caller's
``tableAllowlist`` does not permit is dropped, using the SQL firewall's own name
matching, so a concept returned here never names a table the caller cannot
access. A property carries no table in the index, so under a restricted grant
it is dropped too (fails closed). The concepts ground the intent classifier's
prompt and validate its entities.

A hit's kind and name come from ``VectorHit.ontology_type`` and
``VectorHit.ontology_label``, which Tier 2 reads too.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import structlog
from coa_common import ontology_vector_index_name

from ..clients.base import VectorClient, VectorHit
from ..ontology_text import table_name_from_class_text
from ..tier2.sql_firewall import tables_visible_to
from .types import MAX_CONCEPTS, Concept, ConceptMatches

logger = structlog.get_logger(__name__)

# The concept search is a k-NN query (tens of milliseconds); past this it is
# treated as failed and the router grounds the classifier without concepts.
CONCEPT_SEARCH_TIMEOUT_S = 2.0

_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _label(hit: VectorHit, uri: str) -> str:
    """A short name for the concept: the hit's own name, else its URI's local name split into words.

    The URI fallback is what ingest does for a class with no ``rdfs:label``.
    """
    if label := hit.ontology_label:
        return label
    local = re.split(r"[#/:]", uri)[-1] if uri else ""
    if local:
        return " ".join(_CAMEL.sub(" ", local).replace("_", " ").split())
    return " ".join((hit.text or "").split()[:6])


def _concept_from_hit(hit: VectorHit) -> Concept | None:
    """Build a :class:`Concept` from an ontology k-NN hit, or ``None`` if it isn't one."""
    if not hit.ontology_type:
        return None
    uri = str(hit.metadata.get("uri") or hit.metadata.get("entity_uri") or "")
    label = _label(hit, uri)
    if not label:
        return None
    return Concept(label=label, uri=uri, mapped=bool(hit.data_source_id), score=hit.score)


def _backing_table(hit: VectorHit) -> str:
    """The table a mapped class hit describes, read the way Tier 2 reads it ("" if none)."""
    return table_name_from_class_text(hit.metadata.get("context_text") or hit.text)


def _visible(hit: VectorHit, concept: Concept, profile: dict[str, Any] | None) -> bool:
    """Whether the caller's grant permits naming this concept in the router prompt.

    Without a ``tableAllowlist`` everything is visible. Under one, an unmapped
    class is backed by no table, so it stays; a property names no table in the
    index (ingest writes none), so it is dropped; a mapped class passes only when
    its backing table passes ``tables_visible_to`` (the same check the SQL
    firewall's trace filter uses), and one whose table cannot be read is dropped.
    All of these fail closed.
    """
    if (profile or {}).get("tableAllowlist") is None:
        return True
    if hit.ontology_type == "ontology_property":
        return False
    if not concept.mapped:
        return True
    # ponytail: the index stores only the bare table name, so a grant written only
    # as ``database.table`` cannot be confirmed here and the concept is dropped
    # (fail closed). Matching qualified entries needs the hit's data source
    # resolved to its database through the sources registry.
    table = _backing_table(hit)
    return bool(table) and bool(tables_visible_to([table], profile))


async def find_concepts(
    embedding: list[float],
    namespace: str,
    vector_client: VectorClient | None,
    *,
    ontology_index: str | None,
    profile: dict[str, Any] | None = None,
    top_k: int = MAX_CONCEPTS,
    timeout_s: float = CONCEPT_SEARCH_TIMEOUT_S,
) -> ConceptMatches:
    """Return the nearest ontology concepts, dropping those the caller's grant hides.

    Never raises. With no client or no index it returns an empty result; on a
    search error or timeout it returns an empty result marked ``degraded``. Either
    way the router grounds the classifier without concepts.

    Args:
        embedding: The query embedding (shared with Tier 2 / Tier 3).
        namespace: The target namespace.
        vector_client: The OpenSearch vector client, or ``None`` when unavailable.
        ontology_index: The shared ontology index name (``OSS_ONTOLOGY_INDEX``);
            the search reads the namespace's own index derived from it.
        profile: The caller's grant profile; its ``tableAllowlist`` (when present)
            limits which mapped concepts are returned.
        top_k: How many concepts to return (the grounding cap).
        timeout_s: How long the search may take before it counts as failed.
    """
    if vector_client is None or not ontology_index:
        return ConceptMatches()
    try:
        async with asyncio.timeout(timeout_s):
            hits = await vector_client.search(
                embedding,
                namespace=namespace,
                top_k=top_k,
                index=ontology_vector_index_name(ontology_index, namespace),
            )
    except Exception as exc:  # noqa: BLE001 — a concept-search failure must not block routing
        logger.warning("concept_search_failed", namespace=namespace, error_type=type(exc).__name__)
        return ConceptMatches(degraded=True)

    concepts: list[Concept] = []
    for hit in hits:
        concept = _concept_from_hit(hit)
        if concept is not None and _visible(hit, concept, profile):
            concepts.append(concept)
    return ConceptMatches(concepts=tuple(concepts))
