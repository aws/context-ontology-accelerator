# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""How serve reads a class's table name from the text the ontology index stores."""

from __future__ import annotations

import pytest
from coa_serve.ontology_text import table_name_from_class_text

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("text", "table"),
    [
        ("Table: Orders | Description: one row per order", "orders"),
        ("Table: orders | Business name: 受注 | Columns: id", "orders"),
        ("Table:  | Business name: y", ""),  # a class head with no name: no fallback to a token
        ("orders some text", "orders"),  # not a class head: its first token
        ("   ", ""),  # once raised IndexError and failed the request
        ("", ""),
    ],
)
def test_table_name_from_class_text(text, table):
    assert table_name_from_class_text(text) == table
