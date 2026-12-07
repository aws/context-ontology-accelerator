# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from test_catalog_integrity import mutate_admitted_state

from coa_metric_graph import admission
from coa_metric_graph.admission import MAX_INPUT_BYTES, catalog_from_yaml, export_catalog, load_catalog
from coa_metric_graph.models import Catalog

METRICS = Path(__file__).resolve().parents[2] / "examples" / "metrics.yaml"


def assert_admitted_meaning(restored: Catalog, admitted: Catalog) -> None:
    assert restored.metrics == admitted.metrics
    assert restored.payload == admitted.payload
    assert (restored.source_id, restored.graph, restored.predicates) == (
        admitted.source_id,
        admitted.graph,
        admitted.predicates,
    )
    assert {key: value for key, value in restored.envelope.items() if key != "custom_extensions"} == {
        key: value for key, value in admitted.envelope.items() if key != "custom_extensions"
    }


@pytest.mark.parametrize("location", ["default", "body", "preset", "source", "native_metadata", "extension"])
def test_export_keeps_admitted_meaning_after_alias_mutation(location: str, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = load_catalog(METRICS)
    admitted = load_catalog(METRICS)
    original = admission.canonical_json
    entered: list[bool] = []

    def interleaved(value: object) -> str:
        if not entered:
            entered.append(True)
            mutate_admitted_state(catalog, location)
            admission.validate_schema("ossie-schema.pinned.json", catalog.envelope)
            admission.validate_schema("coa-sparql-profile.schema.json", catalog.payload)
        return original(value)

    monkeypatch.setattr(admission, "canonical_json", interleaved)
    exported = export_catalog(catalog)
    assert entered == [True]
    assert catalog.metrics == admitted.metrics and catalog.graph == admitted.graph
    assert_admitted_meaning(catalog_from_yaml(exported), admitted)


@pytest.mark.parametrize("exact_limit", [False, True])
def test_bounded_fallback_keeps_admitted_snapshot_after_alias_mutation(
    exact_limit: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = yaml.safe_load(METRICS.read_text())
    envelope.pop("description")
    raw = "description: |-\n" + "  x\n" * 30000 + yaml.safe_dump(envelope, sort_keys=False, allow_unicode=True)
    if exact_limit:
        raw += " " * (MAX_INPUT_BYTES - len(raw.encode("utf-8")))
    catalog = catalog_from_yaml(raw)
    admitted = catalog_from_yaml(raw)
    original = admission.canonical_json
    entered: list[bool] = []

    def interleaved(value: object) -> str:
        if not entered:
            entered.append(True)
            mutate_admitted_state(catalog, "default")
            mutate_admitted_state(catalog, "native_metadata")
        return original(value)

    monkeypatch.setattr(admission, "canonical_json", interleaved)
    exported = export_catalog(catalog)
    assert entered == [True]
    assert exported == raw and len(exported.encode("utf-8")) <= MAX_INPUT_BYTES
    assert_admitted_meaning(catalog_from_yaml(exported), admitted)
