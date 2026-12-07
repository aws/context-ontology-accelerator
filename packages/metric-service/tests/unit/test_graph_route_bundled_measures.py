# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A bundled measure never silently answers for a governed metric it contradicts.

On the bundled route a catalog's hand-written measure keeps running for the governed metric of the same name (it
carries what the translation cannot, e.g. a time window). When the stored metric computes something else (its
aggregate, fact predicate or value/key predicate differ from the bundled measure's), the call is refused
incoherent_metadata (registered, public) with no execution, instead of running the bundled definition. An unedited
metric answers exactly as before (the TV demo UI calls).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from coa_metrics.demo_catalog import LocalSources, load_demo_catalog

from .test_evaluate_metrics_graph import TV_CALLS, TV_DEMO, _call, _wire_expected
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

MINUTES_CALL = next(c for c in TV_CALLS if c["name"] == "their viewing minutes in September 2026 (New York time)")


def _manifest(
    tmp_path: Path,
    edit: dict[str, Any] | None = None,
    metric_edit: dict[str, Any] | None = None,
    field_edit: dict[str, Any] | None = None,
) -> Path:
    catalog = json.loads((TV_DEMO / "demo_catalog.json").read_text())
    for item in catalog["documents"]:
        if item["kind"] == "metric" and item["key"] == "total_minutes":
            item["document"]["measure"] = {**item["document"]["measure"], **(edit or {})}
            item["document"].update(metric_edit or {})
        if item["kind"] == "dataset" and item["key"] == "events" and field_edit:
            for field in item["document"]["fields"]:
                if field["name"] == "minutes":
                    field.update(field_edit)
    edited = tmp_path / "demo_catalog.json"
    edited.write_text(json.dumps(catalog))
    load_demo_catalog("N1", edited, LocalSources())
    files = {"metrics": "segments.yaml", "sources": "sources.json", "measures": "measures.json"}
    manifest = tmp_path / "demo.json"
    manifest.write_text(json.dumps({"namespaces": {"N1": {k: str(TV_DEMO / v) for k, v in files.items()}}}))
    return manifest


REFUSED = {"status": "refused", "code": "incoherent_metadata", "answerExecutions": 0}


def test_an_unedited_governed_metric_still_answers_with_the_bundled_measure(tmp_path: Path) -> None:
    _, body, _ = _call(MINUTES_CALL["call"], _manifest(tmp_path))
    observed = {k: v for k, v in body.items() if k not in ("query", "answerExecutions", "columns", "rows")}
    assert observed == _wire_expected(MINUTES_CALL["expected"])


@pytest.mark.parametrize("edit", [{"agg": "MAX"}, {"agg": "AVG"}], ids=["sum-to-max", "sum-to-avg"])
def test_an_edited_governed_metric_is_refused_not_answered_by_the_bundled_measure(
    tmp_path: Path, edit: dict[str, Any]
) -> None:
    _, body, _ = _call(MINUTES_CALL["call"], _manifest(tmp_path, edit))
    observed = {k: body.get(k) for k in ("status", "code", "answerExecutions")}
    assert observed == REFUSED, body


@pytest.mark.parametrize(
    ("metric_edit", "field_edit"),
    [
        ({"scale": 4}, None),  # FD-1 probe: a scale-only edit
        ({"timezone": "UTC"}, None),  # FD-1 probe: a timezone-only edit
        ({"timeSemantics": "AS_OF"}, None),
        ({"defaultTimeGrain": "QUARTER"}, None),
        ({"allowedDimensions": ["households.dma"]}, None),
        (None, {"scale": 2}),  # the measured field's declared scale
    ],
    ids=["scale", "timezone", "time-semantics", "default-grain", "allowed-dimensions", "field-scale"],
)
def test_an_edit_to_any_declared_field_is_refused_unless_it_equals_the_bundled_one(
    tmp_path: Path, metric_edit: dict[str, Any] | None, field_edit: dict[str, Any] | None
) -> None:
    """Fail closed on every answer-affecting field the governed metric declares, unless equal."""
    _, body, _ = _call(MINUTES_CALL["call"], _manifest(tmp_path, metric_edit=metric_edit, field_edit=field_edit))
    observed = {k: body.get(k) for k in ("status", "code", "answerExecutions")}
    assert observed == REFUSED, body
