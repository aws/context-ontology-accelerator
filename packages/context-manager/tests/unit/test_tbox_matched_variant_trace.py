# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The entity fallback names the label variant that matched each class (#1026).

Runs the generated SPARQL on an in-memory rdflib dataset, as
``test_tbox_entity_fallback_vocabulary.py`` does, then checks what the trace shows:
which skos:altLabel / skos:prefLabel a question matched, so a wrong match can be
diagnosed from the playground.
"""

from __future__ import annotations

from typing import Any

import pytest
from coa_common.constants import VOCAB_URI
from coa_common.label_language import LabelPreference
from coa_serve import namespace_language
from coa_serve.tier2.ontop.tbox_context import TBoxContextBuilder, matched_variants_detail
from coa_serve.tier2.sparql.native_context import NativeTBoxContextBuilder
from rdflib import RDF, RDFS, Dataset, Literal, Namespace, URIRef
from rdflib.namespace import OWL, SKOS

pytestmark = pytest.mark.unit

EX = Namespace("https://example.org/ontology#")
IS_MAPPED = URIRef(f"{VOCAB_URI}isMapped")


class _RdfGraphClient:
    def __init__(self, dataset: Dataset):
        self._dataset = dataset

    async def query(self, sparql: str, max_results: int | None = None) -> list[dict[str, Any]]:
        rows = [{str(k): str(v) for k, v in row.asdict().items()} for row in self._dataset.query(sparql)]
        return rows[:max_results] if max_results is not None else rows


@pytest.fixture
def dataset() -> Dataset:
    return Dataset()


@pytest.fixture
def graph(dataset: Dataset):
    return dataset.graph(URIRef("https://test.local/ns/kg"))


@pytest.fixture
def builder(dataset: Dataset) -> TBoxContextBuilder:
    return TBoxContextBuilder(_RdfGraphClient(dataset), graph_uri_template="https://test.local/{namespace}")


@pytest.fixture(autouse=True)
def ja_namespace():
    namespace_language.bind_label_preference(LabelPreference.for_namespace("ja"))
    yield
    namespace_language.bind_label_preference(LabelPreference.untagged_first())


def _mapped_class(graph, uri: URIRef, label: Literal) -> None:
    graph.add((uri, RDF.type, OWL.Class))
    graph.add((uri, IS_MAPPED, Literal(True)))
    graph.add((uri, RDFS.label, label))


class TestMatchedVariantIsRecorded:
    async def test_a_synonym_match_names_the_synonym(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("チャーン", lang="ja")))

        classes, _ = await builder._fetch_by_entities("顧客離脱は何件ありますか", "ns")

        assert [(c["label"], c["matched_via"]) for c in classes] == [("解約", ["顧客離脱"])]

    async def test_a_preferred_label_match_names_the_preferred_label(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("kaiyaku"))
        graph.add((EX.Kaiyaku, SKOS.prefLabel, Literal("解約", lang="ja")))

        classes, _ = await builder._fetch_by_entities("解約の件数を教えて", "ns")

        assert [c["matched_via"] for c in classes] == [["解約"]]

    async def test_a_match_on_the_class_label_itself_names_no_variant(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))

        classes, _ = await builder._fetch_by_entities("解約の件数を教えて", "ns")

        assert [c["label"] for c in classes] == ["解約"]
        assert "matched_via" not in classes[0]

    async def test_every_matched_variant_is_listed_once_in_a_stable_order(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="en")))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("カイヤク", lang="ja")))

        classes, _ = await builder._fetch_by_entities("顧客離脱とカイヤクの件数", "ns")

        assert [c["matched_via"] for c in classes] == [["カイヤク", "顧客離脱"]]

    async def test_more_variants_than_the_cap_list_the_first_three_sorted(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        for name in ("顧客離脱", "顧客流出", "顧客喪失", "顧客解消"):
            graph.add((EX.Kaiyaku, SKOS.altLabel, Literal(name, lang="ja")))

        classes, _ = await builder._fetch_by_entities("顧客離脱 顧客流出 顧客喪失 顧客解消", "ns")

        assert [c["matched_via"] for c in classes] == [sorted(["顧客離脱", "顧客流出", "顧客喪失", "顧客解消"])[:3]]

    async def test_a_preferred_label_equal_to_the_class_label_is_not_a_variant(self, graph, builder) -> None:
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.prefLabel, Literal("解約", lang="ja")))

        classes, _ = await builder._fetch_by_entities("解約の件数を教えて", "ns")

        assert [c["label"] for c in classes] == ["解約"]
        assert "matched_via" not in classes[0]

    async def test_the_class_query_keeps_one_row_per_label_and_parent(self, graph, dataset) -> None:
        """Projecting the matched label would multiply rows per class and reach the row cap sooner."""
        client = _RdfGraphClient(dataset)
        seen: list[str] = []
        query = client.query

        async def recording(sparql: str, max_results: int | None = None):
            seen.append(sparql)
            return await query(sparql, max_results)

        client.query = recording  # type: ignore[method-assign]
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))

        await TBoxContextBuilder(client, graph_uri_template="https://test.local/{namespace}")._fetch_by_entities(
            "顧客離脱は何件ありますか", "ns"
        )

        class_query = next(q for q in seen if "?parentClass" in q and "SELECT DISTINCT ?class ?label" in q)
        assert "?searchLabel" not in class_query.split("WHERE")[0]

    async def test_a_failing_variant_query_still_returns_the_class(self, graph, dataset) -> None:
        client = _RdfGraphClient(dataset)
        query = client.query

        async def failing_variants(sparql: str, max_results: int | None = None):
            if "SELECT DISTINCT ?class ?searchLabel" in sparql:
                raise RuntimeError("boom")
            return await query(sparql, max_results)

        client.query = failing_variants  # type: ignore[method-assign]
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))

        classes, _ = await TBoxContextBuilder(
            client, graph_uri_template="https://test.local/{namespace}"
        )._fetch_by_entities("顧客離脱は何件ありますか", "ns")

        assert [c["label"] for c in classes] == ["解約"]
        assert "matched_via" not in classes[0]

    async def test_the_native_builder_names_the_variant_too(self, graph, dataset) -> None:
        native = NativeTBoxContextBuilder(_RdfGraphClient(dataset), graph_uri_template="https://test.local/{namespace}")
        _mapped_class(graph, EX.Kaiyaku, Literal("解約", lang="ja"))
        graph.add((EX.Kaiyaku, SKOS.altLabel, Literal("顧客離脱", lang="ja")))

        classes, _ = await native._fetch_by_entities("顧客離脱は何件ありますか", "ns")

        assert [c["matched_via"] for c in classes] == [["顧客離脱"]]


class TestMatchedVariantDetail:
    def test_names_each_class_and_its_variants(self) -> None:
        classes = [
            {"uri": "u1", "label": "解約", "matched_via": ["顧客離脱"]},
            {"uri": "u2", "label": "Order"},
            {"uri": "u3", "label": "商品", "matched_via": ["品目", "アイテム"]},
        ]

        assert matched_variants_detail(classes) == "matched: 顧客離脱 -> 解約; 品目, アイテム -> 商品"

    def test_is_empty_when_no_class_matched_through_a_variant(self) -> None:
        assert matched_variants_detail([{"uri": "u", "label": "Order"}]) == ""
