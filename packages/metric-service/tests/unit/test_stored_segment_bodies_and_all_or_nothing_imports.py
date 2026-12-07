# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A stored segment body is never parsed again, and an import with a segment the graph can't hold writes nothing.

A stored body is a tree, so the parser never runs on a stored record. The only stored segment it can refuse
is a text-form body written to the store directly. Such a record lists as corrupt, with its reason named, and the
namespace's segments, the evaluate catalog and serve's graph catalog keep the good segment.
Imports stay all or nothing. A governed import, or a COA-native file, with one segment the graph
engine cannot load is refused as a whole, naming the rule, and nothing is written.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from coa_common.governed_model import refusals
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.legacy import export_namespace, import_namespace
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import Source
from coa_metrics import coa_native
from coa_metrics.api.evaluate_catalog import catalog_view
from coa_serve.tier1.graph.catalog import parse_catalog

pytestmark = pytest.mark.unit

NS = "N1"
S = "https://example.test/affinity/schema/"
XSD = "http://www.w3.org/2001/XMLSchema#"
BODY = f"?member <{S}appAffinity> ?a .\n?a <{S}target> ?app .\n?a <{S}score> ?s .\n"
PARAMETERS = [
    {"name": "app", "type": "entity", "entityClass": f"{S}App"},
    {"name": "minScore", "type": "number", "operator": ">"},
]


def _graph(catalog: Catalog) -> str:
    catalog.register_source(NS, Source("G1", "sparql", "1.1"))
    catalog.create_dataset(
        NS,
        {
            "name": "households",
            "source": {"dataSourceId": "G1", "graphClass": f"{S}Household"},
            "primaryKey": ["member"],
            "fields": [{"name": "member", "datatype": "iri"}],
        },
    )
    entity = catalog.create_entity(
        NS, {"name": "household", "identity": {"kind": "RDF_IRI", "class": f"{S}Household", "memberVariable": "member"}}
    )
    return entity.entity_id


def _segment(entity_id: str, name: str, filters: str) -> dict[str, Any]:
    text = BODY + filters
    return {
        "name": name,
        "scope": {"entityId": entity_id},
        "parameters": PARAMETERS,
        "absence": "no_row_or_edge",
        "body": {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}},
    }


def test_a_stored_text_body_the_parser_refuses_lists_as_corrupt_and_breaks_no_read() -> None:
    """FILTER depth 33 in a text body planted in the store; the good segment still reads everywhere."""
    catalog = Catalog()
    entity_id = _graph(catalog)
    good = catalog.create_segment(NS, _segment(entity_id, "fans", "FILTER (?s > ?minScore)"))
    deep = "FILTER " + "(" * 33 + "?s > ?minScore" + ")" * 33
    planted = json.loads(catalog.raw(NS, "segment", good.segment_id))  # a real envelope, its document replaced
    planted["document"] = _segment(entity_id, "deep", deep)
    catalog.load_raw(NS, "segment", "PLANTED", json.dumps(planted))

    rows = {row.key: (row.status, row.code) for row in catalog.listing(NS) if row.kind == "segment"}
    assert rows == {good.segment_id: ("ok", None), "PLANTED": ("corrupt", refusals.CORRUPT_RECORD)}
    with pytest.raises(ModelError) as raised:
        catalog.get_segment(NS, "PLANTED")
    assert "parentheses nested more than 32 deep" in str(raised.value)
    assert [s.segment_id for s in catalog.segments(NS)] == [good.segment_id]

    view = catalog_view(catalog, NS)
    assert [s["segmentId"] for s in view["segments"]] == [good.segment_id]
    served = {**view, "segments": [*view["segments"], {"segmentId": "PLANTED", **planted["document"]}]}
    assert [s.name for s in parse_catalog(served).segments] == ["fans"]  # serve skips the undecodable one


def test_a_governed_import_with_one_uncompilable_segment_is_refused_whole_and_writes_nothing() -> None:
    """The literal FILTER is named with its rule; neither segment is written."""
    source = Catalog()
    entity_id = _graph(source)
    source.create_segment(NS, _segment(entity_id, "fans", "FILTER (?s > ?minScore)"))
    exported = export_namespace(source, NS)
    bad = _segment(entity_id, "literal", "FILTER (?s > ?minScore && ?s <= 1)")
    exported["documents"].append({"kind": "segment", "key": "BAD1", "document": bad})
    target = Catalog()
    target.register_source(NS, Source("G1", "sparql", "1.1"))
    before = target.store_digest()
    with pytest.raises(ModelError) as raised:
        import_namespace(target, NS, exported, principal="P")
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    assert "use a parameter instead" in str(raised.value)
    assert target.store_digest() == before


def test_a_coa_native_file_with_one_uncompilable_segment_is_refused_whole_and_writes_nothing() -> None:
    """A COA-native stored tree whose FILTER compares with a number literal is validated."""
    source = Catalog()
    entity_id = _graph(source)
    source.create_segment(NS, _segment(entity_id, "fans", "FILTER (?s > ?minScore)"))
    document = json.loads(coa_native.dump(coa_native.export_coa_native(source, NS, name="stored-bodies")))
    segments = [d for d in document["documents"] if d["kind"] == "segment"]
    bad = copy.deepcopy(segments[0])
    bad["key"] = "01JBADLITERALSEGMENT000000"
    bad["document"]["name"] = "literal"
    literal = {"var": "s", "op": "LTE", "value": {"literal": "1", "datatype": XSD + "integer"}}
    bad["document"]["body"]["sparql"]["filters"].append(literal)
    document["documents"].append(bad)
    target = Catalog()
    target.register_source(NS, Source("G1", "sparql", "1.1"))
    before = target.store_digest()
    with pytest.raises(ModelError) as raised:
        coa_native.import_coa_native(json.dumps(document), target, NS, principal="P")
    assert raised.value.code == refusals.UNSUPPORTED_SYNTAX
    assert "the number 1 is a literal value" in str(raised.value)
    assert target.store_digest() == before
