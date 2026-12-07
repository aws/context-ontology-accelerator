# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A SQL segment predicate outside the typed grammar is unsupported_syntax at definition; nothing is stored.

The grammar is a conjunction of ``field op value`` comparisons on one dataset. OR, a function call, parentheses,
nesting and NOT are refused in both authored forms (``{"sql": {"predicate": ...}}`` and ``{"sqlText": ...}``), and
the namespace holds no segment afterwards; the same dataset takes a predicate inside the grammar.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

OUTSIDE = [
    "region = 'West' OR region = 'East'",
    "lower(region) = 'west'",
    "(region = 'West')",
    "region = 'West' AND (credit > 5 OR credit < 1)",
    "NOT region = 'West'",
]
FORMS = {"sql": lambda p: {"sql": {"predicate": p}}, "sqlText": lambda p: {"sqlText": p}}


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    fields = [
        {"name": "customer_id", "datatype": "string"},
        {"name": "region", "datatype": "string"},
        {"name": "credit", "datatype": "decimal"},
    ]
    source = {"dataSourceId": "S1", "table": "customers"}
    catalog.create_dataset(
        "N1", {"name": "customers", "source": source, "primaryKey": ["customer_id"], "fields": fields}
    )
    return catalog


def _segment(body: dict[str, Any]) -> dict[str, Any]:
    return {"name": "s", "scope": {"dataset": "customers"}, "body": body, "absence": "no_row_or_edge"}


@pytest.mark.parametrize("form", sorted(FORMS))
@pytest.mark.parametrize("predicate", OUTSIDE)
def test_a_predicate_outside_the_grammar_is_refused_and_not_stored(form: str, predicate: str) -> None:
    catalog = _catalog()
    with pytest.raises(ModelError) as refused:
        catalog.create_segment("N1", _segment(FORMS[form](predicate)))
    assert refused.value.code == "unsupported_syntax"
    assert catalog.segments("N1") == []


@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_conjunction_of_comparisons_is_stored(form: str) -> None:
    catalog = _catalog()
    catalog.create_segment("N1", _segment(FORMS[form]("region = 'West' AND credit > 5")))
    assert [s.name for s in catalog.segments("N1")] == ["s"]
