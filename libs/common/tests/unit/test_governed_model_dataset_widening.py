# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A replaced dataset is updated in place only when it gains fields and nothing else changes.

Everything else a replace names is deleted and recreated, so the entities, segments and relationships on a dataset
are kept only for a pure widening. In particular a replace that also moves the dataset to another table must not
pass as a widening, or the entity on it would silently read the new table.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from coa_common.governed_model import legacy

pytestmark = pytest.mark.unit

STORED = {
    "name": "orders",
    "source": {"table": "orders"},
    "key": "order_id",
    "fields": [{"name": "order_id", "datatype": "string"}, {"name": "total", "datatype": "decimal"}],
}
NEW_FIELD = {"name": "region", "datatype": "string"}


class _Catalog:
    """The two reads the widening check makes: the dataset's row and its stored document."""

    def listing(self, namespace: str) -> list[Any]:
        return [SimpleNamespace(kind="dataset", key="orders")]

    def stored_document(self, namespace: str, row: Any) -> dict[str, Any]:
        return STORED


def _widens(document: dict[str, Any]) -> bool:
    return legacy._widens(_Catalog(), "ns", {"kind": "dataset", "key": "orders", "document": document})


def test_a_dataset_that_only_gains_a_field_widens() -> None:
    assert _widens({**STORED, "fields": [*STORED["fields"], NEW_FIELD]})


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(STORED, id="identical fields"),
        pytest.param({**STORED, "fields": STORED["fields"][:1]}, id="a field dropped"),
        pytest.param(
            {**STORED, "fields": [STORED["fields"][0], {"name": "total", "datatype": "string"}, NEW_FIELD]},
            id="a field changed while one is added",
        ),
        pytest.param(
            {**STORED, "source": {"table": "orders_v2"}, "fields": [*STORED["fields"], NEW_FIELD]},
            id="another table while a field is added",
        ),
        pytest.param({**STORED, "key": "id", "fields": [*STORED["fields"], NEW_FIELD]}, id="another key"),
    ],
)
def test_any_other_replace_is_not_a_widening(document: dict[str, Any]) -> None:
    assert not _widens(document)
