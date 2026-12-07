# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph Tier 1 reads a columnDenylist entry for its source the way Tier 2 does: by bare name, any case, unquoted."""

from __future__ import annotations

import pytest
from coa_serve.tier1.graph.labels import _source_restricted

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("key", ["G1", "g1", "ns.G1", '"G1"', "db.`g1`", " G1 "])
def test_an_entry_tier2_reads_as_the_source_restricts_it(key):
    assert _source_restricted("G1", {"columnDenylist": {key: ["http://ex.org/p"]}})


@pytest.mark.parametrize("key", ["G10", "G1.x", "other"])
def test_an_entry_for_another_name_leaves_the_source_readable(key):
    assert not _source_restricted("G1", {"columnDenylist": {key: ["http://ex.org/p"]}})


@pytest.mark.parametrize("denylist", [["G1"], {"ns.G1": "http://ex.org/p"}])
def test_a_denylist_that_cannot_be_read_restricts(denylist):
    assert _source_restricted("G1", {"columnDenylist": denylist})
