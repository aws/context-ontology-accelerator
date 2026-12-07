# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Member coverage must not let a double-counted member cancel a missing one,
and registration fails closed on a foreign source or an unreadable probe."""

from __future__ import annotations

from pathlib import Path

from measure_support import request, write_fixture

from coa_metric_graph.measure_registration import ProbeWarning, Registration
from coa_metric_graph.measure_runtime import execute_measure


def test_a_second_region_and_a_missing_region_do_not_cancel_out(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path, "CANCEL_OUT")
    result = execute_measure(metrics, sources, catalog, request("member_count", group_by="region"))
    assert (result["status"], result["code"]) == ("refused", "incomplete_dimension")


def test_a_registration_for_another_source_is_refused(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    foreign = Registration(source_id="elsewhere", warnings=())
    result = execute_measure(metrics, sources, catalog, request("sum_amount"), registration=foreign)
    assert (result["status"], result["stage"], result["code"]) == ("refused", "configuration", "stale_registration")


def test_a_demoting_warning_still_applies_to_its_own_source(tmp_path: Path) -> None:
    metrics, sources, catalog = write_fixture(tmp_path)
    warning = ProbeWarning(
        predicate="https://example.test/fm/schema/placed", declaration="inverseFunctional", witnesses=1
    )
    result = execute_measure(
        metrics, sources, catalog, request("sum_amount"), registration=Registration(source_id="fm", warnings=(warning,))
    )
    assert (result["status"], result["code"]) == ("refused", "fan_out_refused")
