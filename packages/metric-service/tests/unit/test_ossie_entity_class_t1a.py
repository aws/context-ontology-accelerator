# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An IRI field's entityClass survives an Ossie export and re-import.

Ossie has no native form for the class of a field's values, so it travels in the field's COA extension, as
filterable and scale do, and the loss report names it as extension-only. After a round trip the field keeps it, so
the evaluate catalog serves the same metrics.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import ossie
from coa_metrics.api.evaluate_catalog import catalog_view

pytestmark = pytest.mark.unit

NS = "N1"
APP = "https://example.test/affinity/schema/App"


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    return catalog


def _with_a_classed_target() -> Catalog:
    catalog = _catalog()
    catalog.create_dataset(
        NS,
        {
            "name": "app_scores",
            "source": {"dataSourceId": "S1", "table": "affinity.app_scores"},
            "primaryKey": ["record_id"],
            "fields": [
                {"name": "record_id", "datatype": "string"},
                {"name": "target", "datatype": "iri", "filterable": True, "entityClass": APP},
                {"name": "score", "datatype": "decimal", "scale": 2},
            ],
        },
    )
    catalog.create_metric(
        NS,
        {
            "name": "app_score_avg",
            "dataset": "app_scores",
            "measure": {"agg": "AVG", "field": "app_scores.score"},
            "allowedFilters": ["app_scores.target"],
            "scale": 4,
        },
        "P",
    )
    return catalog


def _served(catalog: Catalog) -> dict[str, Any]:
    """The evaluate catalog without its ids, which a re-import mints anew."""
    view = catalog_view(catalog, NS)
    return {
        "metrics": [{k: v for k, v in m.items() if k != "metricId"} for m in view["metrics"]],
        **{k: v for k, v in view.items() if k not in ("metrics", "entities", "segments")},
    }


def test_an_ossie_round_trip_keeps_the_field_s_entity_class_and_the_served_catalog() -> None:
    source = _with_a_classed_target()
    doc, _ = ossie.export_ossie(source, NS, name="t1a")
    target = _catalog()
    ossie.import_ossie(ossie.dump(doc), target, NS, principal="R")
    (dataset,) = target.datasets(NS)
    assert {f.name: f.entity_class for f in dataset.fields}["target"] == APP
    assert _served(target) == _served(source)  # a SQL metric: no metricFilterFields entry either side
    assert ossie.dump(ossie.export_ossie(target, NS, name="t1a")[0]) == ossie.dump(doc)


def test_the_loss_report_names_the_entity_class_as_extension_only() -> None:
    _, report = ossie.export_ossie(_with_a_classed_target(), NS, name="t1a")
    target_losses = {(x["path"], x["reason"]) for x in report["losses"] if x["object"] == "field:app_scores.target"}
    assert ("entityClass", "extension_only") in target_losses
