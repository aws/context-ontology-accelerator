# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 binds nothing from a catalog whose bodies were withheld for the caller.

The metric service withholds a segment's SPARQL body from a caller without viewOntology, leaving its ``bodyKind``, and
a non-aggregate measure the same way. Graph Tier 1 reads the catalog with the caller's own token: with no body there is
nothing to read labels with or to bind, so it binds no segment and the question goes on to the tiers after it. A
caller who may see the bodies binds as before.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from coa_serve.tier1.graph.catalog import parse_catalog

from .graph_tier1_fakes import CATALOG_BODY

pytestmark = pytest.mark.unit


def _withheld(body: dict[str, Any]) -> dict[str, Any]:
    """The catalog as a caller without viewOntology receives it."""
    out = copy.deepcopy(body)
    for segment in out["segments"]:
        if "sparql" in (segment.get("body") or {}):
            del segment["body"]
            segment["bodyKind"] = "sparql"
    for metric in out["metrics"]:
        if "sparqlStatement" in (metric.get("measure") or {}):
            metric["measure"] = {"bodyKind": "sparql"}
    return out


def test_a_full_catalog_has_bindable_graph_segments() -> None:
    assert parse_catalog(CATALOG_BODY).segments


def test_a_withheld_catalog_has_no_bindable_segment_and_keeps_its_entities() -> None:
    full, withheld = parse_catalog(CATALOG_BODY), parse_catalog(_withheld(CATALOG_BODY))
    assert withheld.segments == ()
    assert withheld.entities == full.entities
