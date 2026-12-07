# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A COA-native import that fails after its documents were written leaves the namespace as it was.

The import writes the governed documents first and then each carried extension. A malformed carried item fails
only after the documents are in the catalog, so the whole write must be one transaction: the refusal is
``invalid_shape`` and the target store is byte-for-byte unchanged.
"""

from __future__ import annotations

import json

import pytest
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_metrics import coa_native
from coa_metrics.coa_native import INVALID_SHAPE

from .test_stored_segment_bodies_and_all_or_nothing_imports import NS, _graph, _segment

pytestmark = pytest.mark.unit


def test_a_malformed_carried_item_after_the_documents_writes_nothing() -> None:
    source = Catalog()
    entity_id = _graph(source)
    source.create_segment(NS, _segment(entity_id, "fans", "FILTER (?s > ?minScore)"))
    document = json.loads(coa_native.dump(coa_native.export_coa_native(source, NS, name="carried")))
    document["carried"] = [{"items": []}]  # no "path": fails in the carried loop, after import_namespace wrote
    target = Catalog()
    target.register_source(NS, Source("G1", "sparql", "1.1"))
    before = target.store_digest()
    with pytest.raises(ModelError) as raised:
        coa_native.import_coa_native(json.dumps(document), target, NS, principal="P")
    assert raised.value.code == INVALID_SHAPE
    assert target.store_digest() == before
