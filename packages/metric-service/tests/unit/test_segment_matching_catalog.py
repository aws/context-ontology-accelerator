# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A segment's matching words and value synonyms reach the readers: GetSegment, ListSegments and the evaluate catalog.

The Tier 1 matcher reads them from the evaluate catalog, for SQL and graph segments alike.
"""

from __future__ import annotations

import copy

import pytest
from coa_control_plane_server.models.get_segment_response_content import GetSegmentResponseContent

from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_segment_description import SEGMENTS, SQL_DOCUMENTS, SQL_SEGMENTS, _load, _send

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

MATCHING = {"triggers": ["spent more than", "ordered over"], "synonyms": ["big spenders"]}


def _matched() -> dict:
    doc = copy.deepcopy(SQL_SEGMENTS[1])
    doc["document"]["matching"] = MATCHING
    return doc


def test_get_segment_answers_its_matching_words_in_the_smithy_shape() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, _matched()])
    status, body = _send("GET", SEGMENTS + "/{segmentId}", "N1", path={"segmentId": "orders_over"})
    assert status == 200, body
    matching = GetSegmentResponseContent.model_validate(body).segment.matching
    assert matching is not None
    assert (matching.triggers, matching.synonyms) == (MATCHING["triggers"], MATCHING["synonyms"])


def test_the_evaluate_catalog_carries_matching_words_and_omits_them_when_undeclared() -> None:
    _load("N1", "orders_db", [*SQL_DOCUMENTS, _matched(), SQL_SEGMENTS[0]])
    status, body = _send("GET", "/namespaces/{namespaceId}/evaluate-metrics/catalog", "N1")
    assert status == 200, body
    by_name = {s["name"]: s for s in body["segments"]}
    assert by_name["orders_over"]["matching"] == MATCHING
    assert "matching" not in by_name["big_orders"]
