# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Open enums on read; the server still refuses an unknown kind on write."""

from __future__ import annotations

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.client_view import UnknownVariant, read_body, read_enum, read_identity
from coa_common.governed_model.sources import Source

pytestmark = pytest.mark.unit

AFFINITY = {"member_key": "m.member_id", "dimensions": {"region": "m.region"}}


def test_client_reads_unknown_enum_value_and_union_member() -> None:
    assert read_enum("SUM", ("COUNT", "SUM")) == "SUM"
    assert read_enum("MEDIAN", ("COUNT", "SUM")) == UnknownVariant("MEDIAN", "MEDIAN")
    assert read_identity({"kind": "PG_NODE", "label": "Person"}) == UnknownVariant(
        "PG_NODE", {"kind": "PG_NODE", "label": "Person"}
    )
    assert read_identity({"kind": "SQL_KEY", "dataset": "customers", "key": ["id"]}).dataset == "customers"
    assert read_body({"openCypher": {"q": "MATCH (n)"}}) == UnknownVariant("openCypher", {"q": "MATCH (n)"})
    assert read_body({"sql": {"predicate": {"all": []}}}) is not None


def test_server_still_refuses_unknown_on_write() -> None:
    catalog = Catalog()
    with pytest.raises(refusals.ModelError) as caught:
        catalog.register_source("N1", Source("X", "openCypher", ""))
    assert caught.value.code == refusals.UNSUPPORTED_KIND
