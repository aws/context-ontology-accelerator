# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A registration probe is a final query like any other: the execution firewall checks it before it runs.

A probe the firewall refuses never runs; its declaration is demoted, as an unreadable probe's is, so a read relying on
it refuses at composition.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from measure_support import AMOUNT, write_fixture

from coa_metric_graph import measure_registration
from coa_metric_graph.measure_runtime import register_measures

OTHER_GRAPH = "https://example.test/fm/other-graph"  # outside the trusted graph, so the firewall refuses


def test_every_probe_the_catalog_needs_passes_the_firewall_and_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []
    real = measure_registration.real_measure_operation
    monkeypatch.setattr(measure_registration, "real_measure_operation", lambda d, q: ran.append(q) or real(d, q))
    assert register_measures(*write_fixture(tmp_path)).warnings == ()
    assert ran


def test_a_probe_the_firewall_refuses_never_runs_and_demotes_its_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def out_of_scope(graph: str, predicate: str, declaration: str) -> str:
        return f"SELECT (COUNT(*) AS ?witnesses) WHERE {{ GRAPH <{OTHER_GRAPH}> {{ ?s <{predicate}> ?a . }} }}"

    ran: list[str] = []
    monkeypatch.setattr(measure_registration, "probe_query", out_of_scope)
    monkeypatch.setattr(measure_registration, "real_measure_operation", lambda d, q: ran.append(q))
    registration = register_measures(*write_fixture(tmp_path))
    assert ran == []
    assert AMOUNT in {warning.predicate for warning in registration.warnings}
