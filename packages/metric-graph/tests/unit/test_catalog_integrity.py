# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from coa_metric_graph.admission import (
    canonical_json,
    export_catalog,
    load_catalog,
    mapping,
    sequence,
    text,
    validate_schema,
)
from coa_metric_graph.models import AdmissionError, Catalog

METRICS = Path(__file__).resolve().parents[2] / "examples" / "metrics.yaml"


def mutate_admitted_state(catalog: Catalog, location: str) -> None:
    metrics = sequence(catalog.payload["metrics"], "test")
    first = mapping(metrics[0], "test")
    if location == "default":
        parameters = mapping(first["parameters"], "test")
        mapping(parameters["minimum"], "test")["default"] = 7
    elif location == "body":
        first["body"] = text(first["body"], "test").replace(">=", ">")
    elif location == "preset":
        interest = mapping(metrics[1], "test")
        presets = mapping(interest["presets"], "test")
        mapping(presets["jazz_direct"], "test")["minimum"] = 7
    elif location == "source":
        source = mapping(catalog.payload["source"], "test")
        source["graph"] = "https://example.test/graph/other"
        dataset = mapping(sequence(catalog.envelope["datasets"], "test")[0], "test")
        dataset["source"] = text(dataset["source"], "test").replace("graph/primary", "graph/other")
    elif location == "native_metadata":
        dataset = mapping(sequence(catalog.envelope["datasets"], "test")[0], "test")
        dataset["description"] = "A changed admitted dataset description"
    else:
        extension = mapping(sequence(catalog.envelope["custom_extensions"], "test")[0], "test")
        extension["data"] = text(extension["data"], "test").replace('"default": 6', '"default": 7')


@pytest.mark.parametrize("location", ["default", "body", "preset", "source", "native_metadata", "extension"])
def test_export_refuses_nested_drift_from_admitted_catalog(location: str) -> None:
    catalog = load_catalog(METRICS)
    admitted_state = deepcopy((catalog.envelope, catalog.payload))
    admitted_metrics = catalog.metrics
    admitted_graph = catalog.graph
    mutate_admitted_state(catalog, location)
    assert (catalog.envelope, catalog.payload) != admitted_state
    assert catalog.metrics == admitted_metrics and catalog.graph == admitted_graph
    validate_schema("ossie-schema.pinned.json", catalog.envelope)
    validate_schema("coa-sparql-profile.schema.json", catalog.payload)

    with pytest.raises(AdmissionError) as caught:
        export_catalog(catalog)

    assert caught.value.payload.stage == "export"
    assert caught.value.payload.code == "stale_catalog"


def test_untouched_catalog_roundtrip_preserves_complete_admitted_state(tmp_path: Path) -> None:
    catalog = load_catalog(METRICS)
    destination = tmp_path / "roundtrip.yaml"
    destination.write_text(export_catalog(catalog))
    restored = load_catalog(destination)

    assert restored.metrics == catalog.metrics
    assert restored.payload == catalog.payload
    assert (restored.source_id, restored.graph, restored.predicates) == (
        catalog.source_id,
        catalog.graph,
        catalog.predicates,
    )
    envelope = dict(catalog.envelope)
    restored_envelope = dict(restored.envelope)
    envelope["custom_extensions"] = canonical_json(catalog.payload)
    restored_envelope["custom_extensions"] = canonical_json(restored.payload)
    assert restored_envelope == envelope
