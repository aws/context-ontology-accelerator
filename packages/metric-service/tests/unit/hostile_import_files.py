# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Import targets and hand-edited OSI, Ossie and COA-native files for the parser abuse and refusal tests."""

from __future__ import annotations

import json
from typing import Any

from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import Source
from coa_metrics import coa_native, ossie

from .governed_fixtures import NS as SOURCE_NS
from .governed_fixtures import _mixed_catalog

NS = "N2"
OSI_HEAD = "osi_spec_version: '1.0'\nmetrics:\n"
NATIVE_HEAD = {"format": coa_native.FORMAT, "schema": coa_native.SCHEMA_ID, "formatVersion": 1}


def target() -> Catalog:
    catalog = Catalog(require_segment_semantics=False)
    catalog.register_source(NS, Source("S1", "sql", "TRINO"))
    return catalog


def ossie_doc() -> dict[str, Any]:
    doc, _ = ossie.export_ossie(_mixed_catalog(), SOURCE_NS, name="n")
    return json.loads(json.dumps(doc))


def ossie_with(path: tuple[Any, ...], value: Any) -> str:
    doc = ossie_doc()
    owner = doc
    for step in path[:-1]:
        owner = owner[step]
    owner[path[-1]] = value
    return json.dumps(doc)


def metric_payload(payload: str) -> str:
    return ossie_with(("metrics", 0, "custom_extensions", 0, "data"), payload)


def native_doc(**members: Any) -> str:
    return json.dumps({**NATIVE_HEAD, "documents": [], **members})
