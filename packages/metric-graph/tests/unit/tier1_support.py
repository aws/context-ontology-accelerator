# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The Tier 1 fixture: the filter catalog with the entity's member class declared, and C1, C2, C3 typed.

The member universe of a filtered count or members read is the catalog's memberClass; a
filter-only cohort needs it. The customers C1, C2, C3 are ex:Customer instances here.
"""

from __future__ import annotations

import json
from pathlib import Path

from measure_support import SCHEMA, write_fixture
from test_measure_filter_operators import SKU_FUNCTIONAL, catalog

RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
CUSTOMER = SCHEMA + "Customer"


def typed_paths(
    tmp_path: Path,
    *,
    member_class: bool = True,
    extra: str = "",
    predicates: tuple[str, ...] = (),
    policy: dict[str, object] | None = None,
    **measures: object,
) -> tuple[Path, Path, Path]:
    raw = {**catalog(), **measures}
    if member_class:
        raw["memberClass"] = CUSTOMER
    if raw.pop("allowed_region", False):
        raw["filterable"]["region"] = {**raw["filterable"]["region"], "allowedValues": ["West", "East", "North"]}  # type: ignore[index]
    files = write_fixture(
        tmp_path, measures=raw, policy=policy or SKU_FUNCTIONAL, extra_predicates=(RDF_TYPE, *predicates),
        **({} if member_class else {"member_class": None}),
    )  # fmt: skip
    trig = Path(json.loads(files[1].read_text())["sources"]["fm"]["dataset_path"])
    typed = "".join(f"id:{member} a <{CUSTOMER}> . " for member in ("C1", "C2", "C3"))
    trig.write_text(trig.read_text().replace("\n}\n", f"\n{typed}{extra}\n}}\n"))
    return files
