# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A columnDenylist entry names a graph source the way serve reads it: by bare name, case- and quote-insensitive."""

from __future__ import annotations

import pytest
from coa_metrics.data_grant import graph_source_restricted

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("key", ["G1", "g1", "ns.G1", '"G1"', "db.`g1`", " G1 "])
def test_an_entry_serve_reads_as_the_source_restricts_it(key):
    assert graph_source_restricted("G1", {"columnDenylist": {key: ["http://ex.org/p"]}})


@pytest.mark.parametrize("key", ["G10", "G1.x", "other"])
def test_an_entry_for_another_name_leaves_the_source_readable(key):
    assert not graph_source_restricted("G1", {"columnDenylist": {key: ["http://ex.org/p"]}})


@pytest.mark.parametrize("profile", [{"columnDenylist": {"G1": []}}, {"columnDenylist": {}}, {}, None])
def test_no_denied_name_on_the_source_leaves_it_readable(profile):
    assert not graph_source_restricted("G1", profile)


@pytest.mark.parametrize("denylist", [["G1"], {"ns.G1": "http://ex.org/p"}])
def test_a_denylist_that_cannot_be_read_restricts(denylist):
    assert graph_source_restricted("G1", {"columnDenylist": denylist})
