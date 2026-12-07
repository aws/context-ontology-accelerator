# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Bounded current object identities for untyped name-or-id metric grants."""

from __future__ import annotations

import re
from collections.abc import Iterable

from coa_common.constants import GOVERNED_VOCAB_URI, governed_envelope_graph
from coa_common.governed_model.store import EnvelopeStore

from coa_metrics import neptune_client

_KEY = re.compile(r"[A-Za-z0-9_]{1,128}")


def key_candidates(values: Iterable[str]) -> set[str]:
    """Imported keys share the name alphabet; either spelling can name an existing object identity."""
    return {value for value in values if _KEY.fullmatch(value)}


def current_targets(namespace: str, keys: set[str]) -> dict[str, str]:
    """Read only granted keys from the namespace envelope graph, without a catalog cache."""
    if not keys:
        return {}
    graph = governed_envelope_graph(namespace)
    iri = neptune_client._iri
    values = " ".join(neptune_client._literal(key) for key in sorted(keys))
    result = neptune_client._sparql_query(
        f"SELECT ?g ?key ?kind ?envelope WHERE {{ GRAPH {iri(graph)} {{ "
        f"VALUES ?key {{ {values} }} "
        'VALUES ?kind { "metric" "segment" } '
        f"?object {iri(GOVERNED_VOCAB_URI + 'governedKey')} ?key; "
        f"{iri(GOVERNED_VOCAB_URI + 'governedKind')} ?kind; "
        f"{iri(GOVERNED_VOCAB_URI + 'governedEnvelope')} ?envelope . "
        f"}} BIND({iri(graph)} AS ?g) }} LIMIT {len(keys) * 2 + 1}"
    )
    targets: dict[str, str] = {}
    for binding in result["results"]["bindings"]:
        row = {name: value["value"] for name, value in binding.items()}
        key, kind = row.get("key"), row.get("kind")
        if row.get("g") != graph or key not in keys or kind not in {"metric", "segment"}:
            continue
        identity = f"{kind}:{key}"
        if identity in targets:
            raise ValueError("Ambiguous metric grant identity")
        store = EnvelopeStore()
        store.load_raw((namespace, kind, key), row.get("envelope", ""))
        name = store.get((namespace, kind, key)).document.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError("Unreadable metric grant identity")
        targets[identity] = name
    return targets
