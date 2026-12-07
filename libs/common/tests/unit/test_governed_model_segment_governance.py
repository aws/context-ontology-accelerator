# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Segments carry author-declared governance too."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.segments import encode_segment
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

GOVERNANCE = {"businessOwner": "growth", "sla": {"freshness": "PT6H", "support": "business-hours"}}


def _catalog() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source("N1", Source("S1", "sql", "POSTGRESQL"))
    catalog.create_dataset(
        "N1",
        {
            "name": "customers",
            "source": {"dataSourceId": "S1", "table": "customers"},
            "primaryKey": ["customer_id"],
            "fields": [{"name": "customer_id", "datatype": "string"}, {"name": "is_test", "datatype": "boolean"}],
        },
    )
    return catalog


def _doc(**extra: object) -> dict:
    return {
        "name": "real",
        "scope": {"dataset": "customers"},
        "body": {"sql": {"predicate": "is_test = FALSE"}},
        **extra,
    }


def test_segment_governance_reads_back() -> None:
    catalog = _catalog()
    segment = catalog.create_segment("N1", _doc(governance=GOVERNANCE))
    read = catalog.get_segment("N1", segment.segment_id)
    assert read.governance.business_owner == "growth"
    assert encode_segment(read)["governance"] == GOVERNANCE


def test_segment_governance_is_validated() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _catalog().create_segment("N1", _doc(governance={"sla": {"freshness": "hourly"}}))
    assert caught.value.code == refusals.SCHEMA_VALIDATION


def test_segment_documents_never_carry_principal_facts() -> None:
    with pytest.raises(refusals.ModelError) as caught:
        _catalog().create_segment("N1", _doc(definedBy="P"))
    assert caught.value.code == refusals.UNDECLARED_FIELD


def test_segment_without_governance_encodes_as_before() -> None:
    segment = _catalog().create_segment("N1", _doc())
    assert "governance" not in encode_segment(segment)
