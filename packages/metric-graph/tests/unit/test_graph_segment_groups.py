# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""At the graph route, the graph compiler serves groups, and the flag hands them to the shared rules."""

from __future__ import annotations

import dataclasses

import pytest

from coa_metric_graph import shared_options
from coa_metric_graph.request_admission import RequestCatalog
from coa_metric_graph.shared_options import request_validation

# The checkout's conformance matrix, loaded as the other graph tests load coa_common (shared_options), so the file
# also runs on its own (with PYTHONPATH=src only), not just after a test that put libs/common on the path.
rc = shared_options.load(shared_options.CHECKOUT, "request_conformance")

pytestmark = pytest.mark.unit

EMPTY = {
    "entity": "customer",
    "metrics": ["revenue"],
    "segments": [{"segment": "credit_at_least", "params": {"floor": 5}}],
    "segmentGroups": [],
}


def test_the_graph_catalog_serves_groups_by_default() -> None:
    """The graph compiler serves segmentGroups, so the graph layer's flag is on."""
    assert RequestCatalog.__dataclass_fields__["serves_segment_groups"].default is True


def test_the_flag_hands_a_grouped_call_to_the_shared_rules() -> None:
    fields = {f.name: getattr(rc.CATALOG, f.name) for f in dataclasses.fields(rc.CATALOG)}
    catalog = RequestCatalog(**{k: v for k, v in fields.items() if k in RequestCatalog.__dataclass_fields__})
    off = dataclasses.replace(catalog, serves_segment_groups=False)
    assert request_validation.validate_request(EMPTY, off).detail == "not served: ['segmentGroups']"
    served = dataclasses.replace(off, serves_segment_groups=True)
    assert request_validation.validate_request(EMPTY, served).detail == "an empty segmentGroups is a flat request"
