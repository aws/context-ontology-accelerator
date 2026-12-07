# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The head of the text ontology ingest stores for a class, written and read in one place.

Ontology ingest embeds a class as fields joined by `` | ``: ``Table: <name>`` first,
then ``Business name: <label>`` when the class's label differs from its table name,
then the description, synonyms, columns and so on. Serve reads the table name back
(to find the class's backing table) and the business name (to show the concept).
Both sides use this module, so a change to the format changes both.
"""

from __future__ import annotations

from dataclasses import dataclass

FIELD_SEPARATOR = " | "
TABLE_FIELD = "Table"
BUSINESS_NAME_FIELD = "Business name"


def class_text_field(name: str, value: str) -> str:
    """One ``<name>: <value>`` field of a class's text."""
    return f"{name}: {value}"


@dataclass(frozen=True)
class ClassTextHead:
    """The table and business name a class's text starts with ("" where absent)."""

    table: str = ""
    business_name: str = ""


def read_class_text_head(text: str | None) -> ClassTextHead:
    """Read the leading ``Table`` and ``Business name`` fields; empty when the text has no ``Table`` field first."""
    fields = (text or "").split(FIELD_SEPARATOR)
    table_prefix = class_text_field(TABLE_FIELD, "")
    if not fields[0].startswith(table_prefix):
        return ClassTextHead()
    business_prefix = class_text_field(BUSINESS_NAME_FIELD, "")
    business = fields[1][len(business_prefix) :] if len(fields) > 1 and fields[1].startswith(business_prefix) else ""
    return ClassTextHead(table=fields[0][len(table_prefix) :].strip(), business_name=business.strip())
