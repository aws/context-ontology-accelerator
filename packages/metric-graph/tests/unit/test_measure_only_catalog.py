# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A catalog with no segments admits, so a measure-only call still runs; every refusal with segments is unchanged.

A caller whose metric grant hides every stored segment, or a namespace with measures and no segments, writes the
runtime a catalog whose ``metrics`` list is empty. That catalog has no member anchors to compare with its member view,
so the anchor check is skipped and the bundled member view is kept, as written. The rest of admission runs as before:
a catalog that does hold segments must still match its member view's anchors exactly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from coa_metric_graph.admission import catalog_from_yaml
from coa_metric_graph.models import AdmissionError

pytestmark = pytest.mark.unit

METRICS = Path(__file__).resolve().parents[2] / "examples" / "metrics.yaml"


def _catalog_text(segments: Any = None, member_view: Any = None) -> str:
    envelope = yaml.safe_load(METRICS.read_text())
    (extension,) = envelope["custom_extensions"]
    payload = json.loads(extension["data"])
    if segments is not None:
        payload["metrics"] = segments(payload["metrics"])
    extension["data"] = json.dumps(payload)
    if member_view is not None:
        envelope["datasets"][0]["source"] = member_view(envelope["datasets"][0]["source"])
    return yaml.safe_dump(envelope, sort_keys=False)


def test_a_catalog_with_no_segments_admits_with_its_member_view_kept() -> None:
    catalog = catalog_from_yaml(_catalog_text(segments=lambda _: []))
    assert catalog.metrics == ()
    assert catalog.envelope["datasets"][0]["source"] == yaml.safe_load(METRICS.read_text())["datasets"][0]["source"]


def test_a_catalog_with_segments_and_mismatched_anchors_is_still_refused() -> None:
    extra = "<https://example.test/never/an/anchor>"
    with pytest.raises(AdmissionError, match="Metadata anchors do not match"):
        catalog_from_yaml(_catalog_text(member_view=lambda view: view.replace("IN (", f"IN ({extra}, ", 1)))


def test_a_catalog_with_no_segments_still_needs_a_well_formed_member_view() -> None:
    with pytest.raises(AdmissionError, match="Metadata"):
        catalog_from_yaml(_catalog_text(segments=lambda _: [], member_view=lambda view: "SELECT ?x WHERE { ?x ?p ?o }"))
