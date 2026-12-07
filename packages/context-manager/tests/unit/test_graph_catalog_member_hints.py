# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery metadata must not change the graph definitions serve binds."""

import copy

import pytest
from coa_serve.tier1.graph.catalog import parse_catalog

from .graph_tier1_fakes import CATALOG_BODY

pytestmark = pytest.mark.unit


def test_canonical_member_hints_preserve_the_graph_catalog() -> None:
    before = parse_catalog(CATALOG_BODY)
    assert before.segments, "the fixture must exercise the strict segment decoder"
    discovered = copy.deepcopy(CATALOG_BODY)
    names = {entity["entityId"]: entity["name"] for entity in discovered["entities"]}
    for segment in discovered["segments"]:
        segment["entity"] = names[segment["scope"]["entityId"]]
    assert parse_catalog(discovered) == before
