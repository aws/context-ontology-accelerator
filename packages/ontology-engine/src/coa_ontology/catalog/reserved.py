# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The one refusal of the governed-metrics ontology id, for every route that takes an ontology id.

Such a route would read, replace or drop the namespace's governed metrics, past the metric grants and in_use guards.
"""

from __future__ import annotations

from coa_common.constants import is_reserved_ontology_id
from fastapi import HTTPException


def refuse_reserved(ontology_id: str | None) -> None:
    """Raise 400 when ``ontology_id`` is the governed-metrics ontology id (also once or twice percent-decoded)."""
    if is_reserved_ontology_id(ontology_id):
        raise HTTPException(
            400, f"ontology_id {ontology_id!r} is reserved for the namespace's governed metrics; use another id"
        )
