# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The class-text head that ontology ingest writes and serve reads."""

from __future__ import annotations

import pytest
from coa_common.ontology_class_text import (
    BUSINESS_NAME_FIELD,
    FIELD_SEPARATOR,
    TABLE_FIELD,
    ClassTextHead,
    class_text_field,
    read_class_text_head,
)

pytestmark = pytest.mark.unit


def _write(*fields: tuple[str, str]) -> str:
    return FIELD_SEPARATOR.join(class_text_field(name, value) for name, value in fields)


def test_what_is_written_is_read_back():
    text = _write((TABLE_FIELD, "orders"), (BUSINESS_NAME_FIELD, "受注"), ("Description", "One row: per order"))
    assert read_class_text_head(text) == ClassTextHead(table="orders", business_name="受注")


def test_without_a_business_name_only_the_table_is_read():
    text = _write((TABLE_FIELD, "orders"), ("Description", "Business name: not this one"))
    assert read_class_text_head(text) == ClassTextHead(table="orders")


@pytest.mark.parametrize("text", [None, "", "   ", "Orders placed by customers", "Description: x | Table: orders"])
def test_text_without_a_leading_table_field_reads_as_empty(text):
    assert read_class_text_head(text) == ClassTextHead()
