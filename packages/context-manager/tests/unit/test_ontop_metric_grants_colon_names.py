# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A metric's grant identity is its whole name, which may hold ``:``, not the last ``:`` segment of its URI."""

import pytest
from coa_serve.tier2.ontop.types import metric_hit_identity

from tests.unit.test_ontop_metric_grants_production_hits import NS, _hits, _indexed

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("name", "expected"),
    [("eu:revenue", "eu:revenue"), ("a:b:c", "a:b:c"), ("metric:x", "metric:x"), ("gross_margin", "gross_margin")],
)
def test_the_identity_is_the_name_after_the_namespace_metric_prefix(name, expected):
    assert metric_hit_identity({"entity_uri": f"urn:coa:{NS}:metric:{name}"}, "doc-1") == ("", expected)


def test_a_uri_of_another_shape_keeps_its_last_segment():
    assert metric_hit_identity({"entity_uri": "uri:C"}, "3") == ("", "C")


@pytest.mark.asyncio
async def test_a_hidden_colon_named_metric_never_reads_as_the_granted_one() -> None:
    hits = await _hits([_indexed("eu:revenue", "doc-eu")], {"userId": "alice", "allowedMetrics": ["revenue"]})
    assert hits == []


@pytest.mark.asyncio
async def test_a_granted_colon_named_metric_reaches_the_prompt() -> None:
    hits = await _hits([_indexed("eu:revenue", "doc-eu")], {"userId": "alice", "allowedMetrics": ["eu:revenue"]})
    assert [h.uri for h in hits] == [f"urn:coa:{NS}:metric:eu:revenue"]
