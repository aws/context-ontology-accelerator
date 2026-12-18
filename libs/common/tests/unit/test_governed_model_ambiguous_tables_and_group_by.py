# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""An unmapped record on a table two datasets bind is ambiguous, and group-by field references are validated."""

from __future__ import annotations

import copy

import pytest
from coa_common.fragment_contract import FragmentSpec
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.fragment_reader import FragmentRecord, migrate_fragments
from coa_common.governed_model.sources import Capabilities, Source

pytestmark = pytest.mark.unit

FIELDS = [{"name": n, "datatype": "string"} for n in ("member_id", "region", "status")]


def _catalog() -> Catalog:
    catalog = Catalog()
    catalog.register_source(
        "N1", Source("S1", "sql", "TRINO", Capabilities(("MEASURE",), ("SUM", "COUNT"), True, (), 9))
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "members",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["member_id"],
            "fields": FIELDS,
        },
    )
    catalog.create_dataset(
        "N1",
        {
            "name": "member_regions",
            "source": {"dataSourceId": "S1", "table": "members"},
            "primaryKey": ["region"],
            "fields": FIELDS[1:],
        },
    )
    return catalog


def test_unmapped_record_on_a_table_two_datasets_bind_is_ambiguous_not_conflicting() -> None:
    catalog = _catalog()
    catalog.create_entity(
        "N1", {"name": "regions", "identity": {"kind": "SQL_KEY", "dataset": "member_regions", "key": ["region"]}}
    )
    spec = {"member_key": "m.member_id", "filters": [{"column": "m.status", "op": "eq", "param": None, "value": "a"}]}
    record = FragmentRecord("a", "S1", "members", FragmentSpec.from_dict(copy.deepcopy(spec)))
    rows = migrate_fragments(catalog, "N1", [record], "P")
    assert [(r.status, r.code) for r in rows] == [("needs_author", "ambiguous_dataset")]


@pytest.mark.parametrize("field", ["nope.x", "members.nope"])
def test_an_unknown_field_reference_is_refused(field: str) -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _catalog().resolve_field("N1", field)
    assert caught.value.code == refusals.UNKNOWN_REFERENCE
