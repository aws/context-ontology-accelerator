# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Author-declared governance shared by metrics and segments.

Business owner and SLA are what the author declares. ``definedBy``/``updatedBy`` are
principal facts the service records on the envelope; neither ever fills the other.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from coa_common.governed_model import _shape

_DURATION = re.compile(r"^P(?!$)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?$")


@dataclass(frozen=True)
class Governance:
    """Author-declared ownership and service level."""

    business_owner: str | None = None
    freshness: str | None = None
    support: str | None = None


def decode_governance(value: Any, where: str) -> Governance:
    """Decode author-declared ownership and service level (never filled from the principal)."""
    doc = _shape.mapping(value, where)
    _shape.members(doc, where, (), ("businessOwner", "sla"))
    sla = _shape.mapping(doc.get("sla", {}), f"{where}.sla")
    _shape.members(sla, f"{where}.sla", (), ("freshness", "support"))
    owner = doc.get("businessOwner")
    return Governance(
        business_owner=None if owner is None else _shape.text(owner, "governance.businessOwner"),
        freshness=None if "freshness" not in sla else _shape.text(sla["freshness"], "sla.freshness", _DURATION),
        support=None if "support" not in sla else _shape.text(sla["support"], "sla.support"),
    )


def encode_governance(g: Governance) -> dict[str, Any]:
    """The stored form; empty when nothing is declared."""
    sla = {k: v for k, v in (("freshness", g.freshness), ("support", g.support)) if v is not None}
    out: dict[str, Any] = {} if g.business_owner is None else {"businessOwner": g.business_owner}
    return {**out, "sla": sla} if sla else out
