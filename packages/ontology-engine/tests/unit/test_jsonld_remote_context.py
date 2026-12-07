# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A JSON-LD payload must never make the engine load another document (SSRF, CWE-918).

rdflib's JSON-LD parser loads every @context given by reference and every @import, over the
network or from a file, outside the fetch route's address checks and size cap. Ingest and the
fetch route refuse such payloads before rdflib sees them.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_ontology.catalog.ingest import (
    IngestMetadata,
    IngestParseError,
    RemoteJsonLdContextError,
    ingest_ontology,
    refuse_remote_jsonld_contexts,
)
from rdflib import Graph

pytestmark = pytest.mark.unit

_LOADER = "rdflib.plugins.shared.jsonld.context.source_to_json"
_GRAPH = [{"@id": "http://example.org/o#Person", "@type": "http://www.w3.org/2002/07/owl#Class"}]


def _doc(context) -> str:
    return json.dumps({"@context": context, "@graph": _GRAPH})


_REFUSED = {
    "remote IRI": _doc("http://169.254.169.254/latest/meta-data/"),
    "relative path": _doc("context.jsonld"),
    "file IRI": _doc("file:///etc/passwd"),
    "IRI in a list": _doc([{"owl": "http://www.w3.org/2002/07/owl#"}, "https://example.com/ctx.jsonld"]),
    "scoped context": _doc({"knows": {"@id": "http://example.org/knows", "@context": "https://example.com/c"}}),
    "context on a nested node": json.dumps(
        {"@graph": [{"@id": "http://example.org/o#X", "@context": "https://example.com/c"}]}
    ),
    "@import": _doc({"@import": "https://example.com/ctx.jsonld"}),
    # rdflib reads lists of contexts at any depth.
    "IRI in a nested list": _doc([["http://169.254.169.254/latest/meta-data/"]]),
    "IRI in a list after an inline context": _doc([{"owl": "http://www.w3.org/2002/07/owl#"}, ["https://x/c"]]),
    "path in a nested list": _doc([["../../etc/passwd"]]),
    "empty reference": _doc(""),
    "top-level array of nodes": json.dumps([{"@context": [["https://x/c"]], "@id": "http://example.org/o#X"}]),
}


@pytest.fixture()
def loader():
    """Stands in for rdflib's context loader: any call is a document the payload made us read."""
    with patch(_LOADER, side_effect=AssertionError("rdflib loaded a remote context")) as mock:
        yield mock


@pytest.mark.parametrize("text", list(_REFUSED.values()), ids=list(_REFUSED))
def test_a_context_by_reference_is_refused(text: str) -> None:
    with pytest.raises(RemoteJsonLdContextError):
        refuse_remote_jsonld_contexts(text)


def test_rdflib_itself_refuses_to_load_a_context() -> None:
    # Behind the check, importing ingest also replaces rdflib's context loader, so a shape the
    # check did not foresee still loads nothing.
    with pytest.raises(RemoteJsonLdContextError):
        Graph().parse(data=_REFUSED["IRI in a nested list"], format="json-ld")


def test_without_the_check_rdflib_would_load_it(loader: MagicMock) -> None:
    # The threat the check closes: rdflib itself goes to fetch a context by reference.
    with pytest.raises(AssertionError, match="loaded a remote context"):
        Graph().parse(data=_REFUSED["remote IRI"], format="json-ld")
    assert loader.called


@pytest.mark.parametrize(
    "text",
    [
        _doc({"owl": "http://www.w3.org/2002/07/owl#"}),
        _doc(None),
        json.dumps(_GRAPH),
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",  # not JSON: left to the parser
    ],
    ids=["inline context", "null context", "no context", "not JSON"],
)
def test_inline_contexts_pass(text: str) -> None:
    refuse_remote_jsonld_contexts(text)


def _ingest(content: str, declared_format: str):
    graph_store, vector_store = MagicMock(), MagicMock()
    with (
        patch("coa_ontology.catalog.ingest.dynamo_store") as ds,
        patch(
            "coa_ontology.catalog.ingest._accumulate_embeddings",
            return_value={"status": "ok", "count": 0, "model_id": "test", "index": "test"},
        ),
    ):
        ds.get_ontology_registry.return_value = None
        return ingest_ontology(
            graph_store,
            vector_store,
            content,
            namespace="ns-test",
            metadata=IngestMetadata(ontology_id="http://example.org/o#", format=declared_format, source="unit-test"),
            validate=False,
            allow_append=True,
        )


@pytest.mark.parametrize("declared_format", ["json-ld", "turtle"])
def test_ingest_refuses_a_remote_context_without_loading_it(loader: MagicMock, declared_format: str) -> None:
    # "turtle": the declared parse fails, and the JSON-LD sniffed from the bytes is refused too.
    with pytest.raises(IngestParseError, match="by reference"):
        _ingest(_REFUSED["remote IRI"], declared_format)
    loader.assert_not_called()


def test_ingest_still_parses_an_inline_context(loader: MagicMock) -> None:
    result = _ingest(_doc({"owl": "http://www.w3.org/2002/07/owl#"}), "json-ld")
    assert result["class_count"] >= 1
    loader.assert_not_called()
