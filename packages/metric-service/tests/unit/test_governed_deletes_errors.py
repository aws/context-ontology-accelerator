# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A governed delete or an export says "the sources registry is unavailable" only when the registry did not answer."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics import governed_sides
from coa_metrics.api import evaluate_metrics, governed_deletes, interchange
from coa_serve.clients.sources_registry import SourceRegistryUnavailableError

pytestmark = pytest.mark.unit


class _Registry:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def lookup_source(self, namespace: str, data_source_id: str) -> dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {}


def test_a_catalog_read_bug_is_not_reported_as_the_registry_being_unavailable() -> None:
    with (
        patch.object(governed_sides, "named_source_ids", side_effect=KeyError("measure")),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
        pytest.raises(KeyError),
    ):
        governed_deletes.register_sources(MagicMock(), "ns-1")


def test_a_registry_that_did_not_answer_is_503_with_its_cause_kept() -> None:
    timed_out = SourceRegistryUnavailableError("TimeoutError")
    with (
        patch.object(governed_sides, "named_source_ids", return_value={"S1"}),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry(timed_out)),
        pytest.raises(governed_deletes.GovernedDeleteRefusedError) as refused,
    ):
        governed_deletes.register_sources(MagicMock(), "ns-1")
    assert refused.value.response["statusCode"] == 503
    assert refused.value.__cause__ is timed_out


def test_an_export_s_catalog_read_bug_is_not_reported_as_the_registry_being_unavailable() -> None:
    with (
        patch.object(governed_sides, "named_source_ids", side_effect=KeyError("measure")),
        patch.object(evaluate_metrics, "_sources_registry", return_value=_Registry()),
        pytest.raises(KeyError),
    ):
        interchange._register_named_sources(MagicMock(), "ns-1")
