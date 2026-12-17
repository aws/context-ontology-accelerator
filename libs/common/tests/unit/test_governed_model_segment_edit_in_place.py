# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A segment that metrics use can be edited with a replace import.

A replace used to delete the segment first, and the delete was refused while a metric named it, so a used segment
could not be edited at all, not even its description. It is now updated in place (a new revision). An edit that
leaves every metric holding is accepted; one that would break a metric is refused ``in_use`` and changes nothing.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import import_namespace
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

S = "https://example.test/streaming/"


def _segment(description: str, parameter: str = "minScore") -> dict[str, Any]:
    return {
        "name": "high_scorers",
        "description": description,
        "scope": {"entityId": "housemate"},
        "parameters": [{"name": parameter, "type": "number", "operator": ">", "default": "0.5"}],
        "absence": "no_row_or_edge",
        "body": {"sparql": f"?member <{S}score> ?s .\nFILTER (?s > ?{parameter})"},
    }


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        "N1",
        {
            "name": "housemates",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Housemate"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    catalog.create_entity(
        "N1",
        {"name": "housemate", "identity": {"kind": "RDF_IRI", "class": f"{S}Housemate", "memberVariable": "member"}},
        entity_id="housemate",
    )
    catalog.create_segment("N1", _segment("first"), segment_id="SEG")
    catalog.create_metric(
        "N1",
        {
            "name": "high_scorer_count",
            "dataset": "housemates",
            "measure": {"agg": "COUNT_DISTINCT", "field": "housemates.member"},
            "filters": [{"segment": "SEG", "values": {"minScore": "0.8"}}],
        },
        "P",
        metric_id="M1",
    )
    return catalog


def _replace(catalog: Catalog, document: dict[str, Any]) -> None:
    documents = [{"kind": "segment", "key": "SEG", "document": document}]
    import_namespace(catalog, "N1", {"documents": documents, "loss": []}, principal="P", replace=True)


def test_a_segment_a_metric_uses_can_be_edited() -> None:
    catalog = _catalog()
    before = catalog.get_segment("N1", "SEG").revision
    _replace(catalog, _segment("second"))
    edited = catalog.get_segment("N1", "SEG")
    assert edited.description == "second"
    assert edited.revision == before + 1
    assert catalog.get_metric("N1", "M1").filters[0].values  # the metric still reads it


def test_an_edit_that_would_break_a_metric_is_refused_and_changes_nothing() -> None:
    catalog = _catalog()
    with pytest.raises(ModelError) as refused:
        _replace(catalog, _segment("renamed parameter", parameter="threshold"))
    assert refused.value.code == refusals.IN_USE
    assert catalog.get_segment("N1", "SEG").description == "first"
    assert catalog.get_segment("N1", "SEG").parameters[0].name == "minScore"


def _dataset(name: str, cls: str, *dimensions: str) -> dict[str, Any]:
    fields = [{"name": "member", "datatype": "iri"}]
    fields += [
        {"name": d, "datatype": "integer", "expr": {"predicate": f"{S}{name}_{d}"}, "dimension": True}
        for d in dimensions
    ]
    return {
        "name": name,
        "source": {"dataSourceId": "G1", "graphClass": f"{S}{cls}"},
        "primaryKey": ["member"],
        "fields": fields,
    }


def test_an_entity_naming_two_dimensions_alike_is_refused_naming_only_the_repeated_one() -> None:
    catalog = Catalog()
    catalog.register_source("N1", Source("G1", "sparql", "1.1"))
    catalog.create_dataset("N1", _dataset("alpha", "Alpha", "size", "colour"))
    catalog.create_dataset("N1", _dataset("beta", "Beta", "size"))
    identity = {"kind": "RDF_IRI", "class": f"{S}Alpha", "memberVariable": "member"}
    with pytest.raises(ModelError) as refused:
        catalog.create_entity(
            "N1",
            {"name": "thing", "identity": identity, "dimensions": ["alpha.size", "beta.size", "alpha.colour"]},
            entity_id="thing",
        )
    text = str(refused.value)
    assert refused.value.code == refusals.SCHEMA_VALIDATION
    assert "['size']" in text and "alpha.size" in text and "beta.size" in text
    assert "alpha.colour" not in text  # a field name that does not repeat is not named
