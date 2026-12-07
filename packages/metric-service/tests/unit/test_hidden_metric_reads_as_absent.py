# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""On the view=models routes an ungranted metric answers as an absent one, whatever state the store is in."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from coa_metrics import metric_reader

from . import h2_recorder as h2

pytestmark = [pytest.mark.unit, pytest.mark.real_metric_grants]

ONE = "/namespaces/{namespaceId}/metrics/{name}"


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_an_ungranted_metric_on_a_broken_store_answers_as_an_absent_one(method: str) -> None:
    with h2.built("sql-demo-mixed"), h2._caller(["some_granted_metric"]):
        absent = h2._send(method, ONE, name="no_such_metric", query={"view": "models"})
        with patch.object(metric_reader, "read_one", side_effect=RuntimeError("store unreadable")):
            hidden = h2._send(method, ONE, name="household_total", query={"view": "models"})
    assert absent["status"] == 404, absent
    assert hidden == absent
