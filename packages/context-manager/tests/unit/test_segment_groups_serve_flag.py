# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At tier1, groups are off until tier1's compiler serves them (MeasureCatalog.serves_segment_groups)."""

from __future__ import annotations

import dataclasses

import pytest
from coa_common import request_conformance as rc
from coa_serve.tier1.call_binding import bind_metric_request
from coa_serve.tier1.metric_types import ComposeRefusal

from .test_tier1_shared_request_matrix import _catalog

pytestmark = pytest.mark.unit

A = {"segment": "credit_at_least", "params": {"floor": 5}}
EMPTY = {"entity": "customer", "metrics": ["revenue"], "segments": [A], "segmentGroups": []}


def test_tier1_does_not_serve_groups_by_default() -> None:
    catalog = _catalog(rc.CATALOG)
    assert catalog.serves_segment_groups is False
    refused = bind_metric_request(EMPTY, catalog)
    assert isinstance(refused, ComposeRefusal) and refused.detail == "not served: ['segmentGroups']"


def test_the_flag_hands_a_grouped_call_to_the_shared_rules() -> None:
    refused = bind_metric_request(EMPTY, dataclasses.replace(_catalog(rc.CATALOG), serves_segment_groups=True))
    assert isinstance(refused, ComposeRefusal) and refused.detail == "an empty segmentGroups is a flat request"
