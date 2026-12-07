# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Playground shows a graph answer's executed SPARQL because the caller may already read it.

serve shows the governed EvaluateMetrics route's SPARQL without debug. That is safe only while the route authorizes
the caller exactly as the definition view's segment reads do, so this pins the three routes to one Cedar action.
"""

from __future__ import annotations

import pytest
from coa_control_plane.authorization import handler

pytestmark = pytest.mark.unit

EVALUATE = ("/namespaces/{namespaceId}/evaluate-metrics", "POST")
DEFINITION_READS = (
    ("/namespaces/{namespaceId}/evaluate-metrics/catalog", "GET"),  # the definition view's actual source
    ("/namespaces/{namespaceId}/evaluate-metrics/compile", "POST"),  # shows the statement EvaluateMetrics runs
    ("/namespaces/{namespaceId}/segments", "GET"),
    ("/namespaces/{namespaceId}/segments/{segmentId}", "GET"),
)


def test_evaluate_metrics_and_the_definition_reads_share_one_cedar_action():
    mapping = handler._PATH_MAPPING
    evaluate = mapping[EVALUATE[0]][EVALUATE[1]]
    reads = {mapping[path][method] for path, method in DEFINITION_READS}
    assert reads == {evaluate} == {("readMetric", "Metric")}


@pytest.mark.parametrize(
    ("path", "method", "action"),
    [
        ("/namespaces/{namespaceId}/import-metrics", "POST", ("manageMetric", "Metric")),
        ("/namespaces/{namespaceId}/export-metrics", "GET", ("viewSource", "Metric")),
    ],
)
def test_unified_interchange_keeps_the_existing_cedar_authority(path, method, action):
    assert handler._PATH_MAPPING[path][method] == action


@pytest.mark.parametrize(
    "path",
    [
        "import-ossie",
        "export-ossie",
        "import-coa-native",
        "export-coa-native",
        "import-metric-records",
        "export-metric-records",
        "governed-model/import",
        "governed-model/validate",
    ],
)
def test_removed_stack_only_routes_have_no_authorizer_alias(path):
    assert f"/namespaces/{{namespaceId}}/{path}" not in handler._PATH_MAPPING
