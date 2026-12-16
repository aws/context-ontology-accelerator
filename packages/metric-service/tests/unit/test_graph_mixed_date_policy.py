# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A source policy declaring a time field as both xsd:date and xsd:dateTime is a typed refusal on the graph route."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from coa_metrics.api import graph_source

pytestmark = pytest.mark.unit

TV_DEMO = Path(__file__).parent / "fixtures" / "tv_demo"
STARTED_AT = "https://example.test/tv/schema/startedAt"
XSD = "http://www.w3.org/2001/XMLSchema#"
REQUEST = {"metrics": ["total_minutes"], "entity": "housemate"}


def mixed_files(tmp_path: Path) -> graph_source.GraphFiles:
    folder = tmp_path / "tv"
    shutil.copytree(TV_DEMO, folder)
    sources = json.loads((folder / "sources.json").read_text())
    policy = next(iter(sources["sources"].values()))["predicate_policy"]
    policy[STARTED_AT]["datatypes"] = [XSD + "dateTime", XSD + "date"]
    (folder / "sources.json").write_text(json.dumps(sources))
    return folder / "segments.yaml", folder / "sources.json", folder / "measures.json"


@pytest.mark.parametrize("route", [graph_source.evaluate_graph, graph_source.compile_graph])
def test_a_mixed_date_policy_is_a_refusal_naming_the_field_not_an_outage(tmp_path: Path, route) -> None:
    result = route(mixed_files(tmp_path), REQUEST)
    assert result["status"] == "refused"
    assert "declares both xsd:date and xsd:dateTime" in result["message"]
