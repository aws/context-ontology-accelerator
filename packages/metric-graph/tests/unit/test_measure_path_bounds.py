# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A fact path and a dimension path each hold 1 to MAX_HOPS hops, and a bad hop is refused at its own index."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from measure_support import MEASURES, PLACED, PRODUCT, SCHEMA

from coa_metric_graph.measure_catalog import MAX_HOPS, load_measure_catalog
from coa_metric_graph.measure_models import DefinitionRefusal, DefinitionRefused, Hop, MeasureCatalog

pytestmark = pytest.mark.unit

HOP = {"predicate": PLACED}


def _load(tmp_path: Path, *, fact: object = None, dimension_path: object = None) -> MeasureCatalog:
    catalog = copy.deepcopy(MEASURES)
    if fact is not None:
        catalog["measures"]["walked"] = {"aggregate": "COUNT_FACTS", "fact": fact}  # type: ignore[index]
    if dimension_path is not None:
        dimension = {"predicate": SCHEMA + "maker", "subject": "fact", "path": dimension_path}
        catalog["dimensions"]["maker"] = dimension  # type: ignore[index]
    path = tmp_path / "measures.json"
    path.write_text(json.dumps(catalog))
    return load_measure_catalog(path)


def _refused_at(tmp_path: Path, **declared: object) -> str:
    with pytest.raises(DefinitionRefusal) as caught:
        _load(tmp_path, **declared)
    payload = caught.value.payload
    assert isinstance(payload, DefinitionRefused)
    assert payload.code == "bad_definition", payload
    return payload.path


@pytest.mark.parametrize("fact", [[], [HOP] * (MAX_HOPS + 1)], ids=["empty", "too-long"])
def test_a_fact_path_outside_one_to_max_hops_is_refused(tmp_path: Path, fact: object) -> None:
    assert _refused_at(tmp_path, fact=fact) == "/measures/walked/fact"


def test_a_fact_path_of_max_hops_loads(tmp_path: Path) -> None:
    catalog = _load(tmp_path, fact=[HOP] * MAX_HOPS)
    walked = next(m for m in catalog.measures if m.name == "walked")
    assert walked.fact_path == (Hop(predicate=PLACED),) * MAX_HOPS


def test_a_non_boolean_inverse_is_refused_at_its_hop(tmp_path: Path) -> None:
    assert _refused_at(tmp_path, fact=[HOP, {"predicate": PLACED, "inverse": "yes"}]) == "/measures/walked/fact/1"


def test_a_dimension_path_over_max_hops_is_refused(tmp_path: Path) -> None:
    assert _refused_at(tmp_path, dimension_path=[{"predicate": PRODUCT}] * (MAX_HOPS + 1)) == "/dimensions/maker/path"


def test_a_bad_dimension_hop_is_refused_at_its_index(tmp_path: Path) -> None:
    assert (
        _refused_at(tmp_path, dimension_path=[{"predicate": PRODUCT}, {"predicate": PRODUCT, "inverse": 1}])
        == "/dimensions/maker/path/1"
    )
