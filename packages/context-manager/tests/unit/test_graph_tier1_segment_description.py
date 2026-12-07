# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve's graph Tier 1 loads a described catalog segment.

The catalog decodes each segment strictly (``catalog._segment``) and skips one it cannot decode, so a serve image
that does not admit ``description`` would drop every described segment. This one admits it, and the described
segment loads to the same GraphSegment as its undescribed copy.
"""

from __future__ import annotations

import copy

import pytest
from coa_serve.tier1.graph.catalog import parse_catalog

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"
# An evaluate catalog containing the household entity and the appAffinity segment.
CATALOG = {
    "entities": [{"entityId": "household", "name": "household", "dimensions": ["households.dma"]}],
    "segments": [
        {
            "segmentId": "appAffinity",
            "name": "appAffinity",
            "scope": {"entityId": "household"},
            "parameters": [
                {"name": "app", "type": "entity", "entityClass": f"{S}App"},
                {
                    "name": "minScore",
                    "type": "number",
                    "minimum": "0",
                    "maximum": "1",
                    "default": "0.5",
                    "operator": ">",
                },
            ],
            "presets": {},
            "body": {
                "sparql": {
                    "languageVersion": "1.1",
                    "memberVariable": "member",
                    "pattern": [
                        {"s": {"var": "member"}, "p": f"{S}appAffinity", "o": {"var": "a"}},
                        {"s": {"var": "a"}, "p": f"{S}target", "o": {"param": "app"}},
                        {"s": {"var": "a"}, "p": f"{S}score", "o": {"var": "score"}},
                    ],
                    "filters": [{"var": "score", "op": "GT", "value": {"param": "minScore"}}],
                }
            },
            "absence": "no_row_or_edge",
        }
    ],
    "metrics": [],
}


def test_a_described_segment_loads_to_the_same_graph_segment() -> None:
    described = copy.deepcopy(CATALOG)
    described["segments"][0]["description"] = "Households with an app affinity above the threshold."
    (plain,) = parse_catalog(CATALOG).segments
    (loaded,) = parse_catalog(described).segments
    assert loaded == plain
