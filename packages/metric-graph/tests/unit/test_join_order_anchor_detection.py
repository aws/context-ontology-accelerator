# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Only a real compiler anchor may request an ordered Neptune plan."""

import pytest

from coa_metric_graph.neptune_executor import needs_join_order

pytestmark = pytest.mark.unit

_FAKE = "GRAPH <urn:fake> { { SELECT DISTINCT ?member WHERE {"


@pytest.mark.parametrize(
    "text",
    [
        f'SELECT ?member WHERE {{ ?member <urn:name> "{_FAKE}" . }}',
        f"SELECT ?member WHERE {{ ?member <urn:name> ?name . # {_FAKE}\n }}",
    ],
)
def test_anchor_shaped_text_inside_data_or_a_comment_does_not_force_join_order(text):
    assert not needs_join_order(text)
