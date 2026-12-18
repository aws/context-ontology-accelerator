# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A graph segment's member variable must anchor it: the subject of a triple, and the object of none.

The graph engine derives each segment's member anchors from the triples whose subject is the member variable, and
refuses a segment where the member is the object of any triple (or the subject of none). One such segment used to
refuse every graph call of its namespace, so create, import and update refuse it by name, with the rule. A record
stored before this check still reads, lists and deletes.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

S = "https://example.test/affinity/schema/"
SCORE = f"?member <{S}appAffinity> ?a .\n?a <{S}score> ?score .\n"
FILTER = "FILTER (?score > ?minScore)"
BACKWARDS = f"?eh <{S}mapsToHousemate> ?member .\n"  # the member is the OBJECT of this triple
NUMBER = {"name": "minScore", "type": "number", "operator": ">"}


def _catalog() -> Catalog:
    c = Catalog()
    c.register_source("N1", Source("G1", "sparql", "1.1"))
    c.create_dataset(
        "N1",
        {
            "name": "housemates",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Housemate"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    return c


def _doc(text: str, name: str = "streamFans") -> dict[str, Any]:
    return {
        "name": name,
        "scope": {"dataset": "housemates"},
        "parameters": [NUMBER],
        "absence": "no_row_or_edge",
        "body": {"sparql": text},
    }


def _refused(doc: dict[str, Any]) -> ModelError:
    with pytest.raises(ModelError) as raised:
        _catalog().create_segment("N1", doc)
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX, raised.value
    return raised.value


def test_a_member_that_is_also_an_object_is_refused_naming_the_segment_and_the_rule() -> None:
    error = _refused(_doc(SCORE + BACKWARDS + FILTER))
    assert "'streamFans'" in error.message
    assert "?member must be the subject of an outgoing triple" in error.message
    assert "never the object of one" in error.message


def test_a_member_that_is_only_an_object_is_refused() -> None:
    text = f"?a <{S}owner> ?member .\n?a <{S}score> ?score .\n{FILTER}"
    assert "outgoing triple" in _refused(_doc(text)).message


def test_the_member_as_subject_of_every_triple_it_appears_in_is_stored() -> None:
    fixed = f"?member <{S}appAffinity> ?a .\n?member <{S}group> ?eh .\n?a <{S}score> ?score .\n{FILTER}"
    assert _catalog().create_segment("N1", _doc(fixed)).name == "streamFans"


def test_an_update_to_the_fixed_shape_is_stored_and_an_update_to_the_broken_one_is_refused() -> None:
    catalog = _catalog()
    stored = catalog.create_segment("N1", _doc(SCORE + FILTER))
    with pytest.raises(ModelError) as raised:
        catalog.update("N1", "segment", stored.segment_id, _doc(SCORE + BACKWARDS + FILTER), 1, "P")
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    assert catalog.get_segment("N1", stored.segment_id).revision == 1


def test_a_segment_stored_before_the_check_still_reads_lists_updates_to_the_fix_and_deletes() -> None:
    catalog = _catalog()
    with patch("coa_common.governed_model.catalog.require_compilable"):  # an older write, before the check
        old = catalog.create_segment("N1", _doc(SCORE + BACKWARDS + FILTER))
    assert catalog.get_segment("N1", old.segment_id).name == "streamFans"
    assert [s.name for s in catalog.segments("N1")] == ["streamFans"]
    fixed = catalog.update("N1", "segment", old.segment_id, _doc(SCORE + FILTER), 1, "P")
    assert fixed.revision == 2
    catalog.delete("N1", "segment", old.segment_id)
    assert catalog.segments("N1") == []
