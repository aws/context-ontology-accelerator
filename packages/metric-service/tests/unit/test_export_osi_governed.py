# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""ExportOsi carries the governed fragment metrics and reports what the OSI file cannot carry."""

from __future__ import annotations

import pytest
import yaml

from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)
from .test_metric_view_model import _namespace, _send  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

EXPORT = "/namespaces/{namespaceId}/export-osi"


def test_the_export_carries_fragment_metrics_and_reports_its_losses() -> None:
    status, body = _send("GET", EXPORT)
    assert status == 200 and {"content", "losses", "withheld"} <= set(body), body
    assert sorted(m["name"] for m in yaml.safe_load(body["content"])["metrics"]) == ["orders_total", "paid_with"]
