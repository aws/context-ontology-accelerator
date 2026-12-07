# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""How serve reads the text the ontology index stores for a class.

Shared by Tier 2 (NL→SQL) and the router, so a component that chooses between
tiers does not depend on one tier's private helpers.
"""

from __future__ import annotations

from coa_common.ontology_class_text import TABLE_FIELD, class_text_field, read_class_text_head


def table_name_from_class_text(text: str) -> str:
    """The bare table name a retrieved class's text describes, or "" if none.

    Class text starts "Table: <name> | ..." (read with ingest's own reader,
    ``coa_common.ontology_class_text``). Anything not in that shape falls back to
    its first whitespace-delimited token. Empty or whitespace-only text gives "".
    """
    if not text:
        return ""
    table = read_class_text_head(text).table
    # A "Table: " head with an empty name is still a class head: no fallback to its first token.
    if table or text.startswith(class_text_field(TABLE_FIELD, "")):
        return table.lower()
    parts = text.split()
    return parts[0].lower() if parts else ""
