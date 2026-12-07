# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""No ontology read reaches the governed envelope graph, for any caller.

Every ontology-engine read selects its graphs under the namespace's ``{base}/{ns}`` prefix (a graph search, a vertex
read, a listing), or names one ontology's ``{base}/{ns}/{id}`` (a download). The metric service writes the governed
envelopes, which hold every governed object's full document, to ``urn:coa:{ns}:governed``, outside both, whatever the
graph base is configured to be. So the envelopes need no per-caller filter on these reads.
"""

from __future__ import annotations

import pytest
from coa_common.constants import GOVERNED_METRICS_ONTOLOGY_ID, governed_envelope_graph
from coa_ontology.stores import neptune_db_graph

pytestmark = pytest.mark.unit

NAMESPACES = ["ns-1", "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"]


@pytest.mark.parametrize("base", [None, "https://ontology.example.test", "urn:coa:graphs", "urn:coa"])
@pytest.mark.parametrize("namespace", NAMESPACES)
def test_the_envelope_graph_is_outside_every_graph_an_ontology_read_selects(
    monkeypatch: pytest.MonkeyPatch, base: str | None, namespace: str
) -> None:
    if base is not None:
        monkeypatch.setattr(neptune_db_graph, "_resolve_graph_base", lambda: base)
    envelopes = governed_envelope_graph(namespace)
    assert not envelopes.startswith(neptune_db_graph._namespace_graph_prefix(namespace) + "/")
    for ontology_id in (GOVERNED_METRICS_ONTOLOGY_ID, "urn:coa:vocab#Other", "sales"):
        assert neptune_db_graph._ontology_graph_uri(ontology_id, namespace) != envelopes
