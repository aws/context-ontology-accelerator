# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Shared value types for the Ontop (VKG / NL→SPARQL) Tier-2 path.

``VectorHit`` here is the *typed-for-Tier-2* ontology entity hit — carrying the
entity ``type`` (metric / ontology_class / ontology_property) and ``entity_id``
needed to build T-Box context and route metric vs. class hits. It is distinct
from ``clients.base.VectorHit`` (the raw kNN search result: ``id``/``text``/
``score``/``metadata``) — import the intended one for the layer you're in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# urn:<prefix>:<namespace>:metric:<name>; neither the prefix nor a namespace holds ":", but a name may.
_METRIC_URI_RE = re.compile(r"urn:[^:]+:[^:]+:metric:(?P<name>.+)")


@dataclass
class VectorHit:
    """A typed vector search result for the Ontop Tier-2 path."""

    type: str  # "metric", "ontology_class", "ontology_property"
    score: float
    entity_id: str
    uri: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def metric_hit_identity(metadata: dict[str, Any], fallback_id: str) -> tuple[str, str]:
    """``(metric_id, name)`` of a metric vector hit, as the caller's grant names metrics.

    An indexed metric document carries its identity in ``entity_uri``
    (``urn:coa:<namespace>:metric:<name>``), whose name is everything after that prefix; the hit's own id is the
    index document id. Explicit ``metric_id`` / ``name`` keys, where a producer sets them, win.
    """
    uri = str(metadata.get("entity_uri") or "")
    named = _METRIC_URI_RE.fullmatch(uri)
    name = metadata.get("name") or (named["name"] if named else uri.rsplit(":", 1)[-1]) or fallback_id
    return str(metadata.get("metric_id") or ""), str(name)


def definition_in_namespace(resolver: Any, name: str, namespace: str) -> Any | None:
    """The one governed definition named ``name`` in ``namespace`` from a metric resolver's name index, or None.

    The index holds every namespace's definitions of a name, so only the one of the hit's own namespace is this
    metric; none or several is no definition.
    """
    named = resolver._snapshot.by_name.get(name.lower()) or []
    in_namespace = [d for d in named if getattr(d, "namespace", "") == namespace]
    return in_namespace[0] if len(in_namespace) == 1 else None
