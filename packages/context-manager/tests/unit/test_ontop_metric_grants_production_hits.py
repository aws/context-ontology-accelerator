# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Ontop metric grant works on metric hits as production indexes and returns them.

metric-service indexes a metric as ``{entity_uri: "urn:coa:<ns>:metric:<name>", entity_type: "metric", text}`` and
the vector client's ``_to_hit`` passes no ``name`` or ``metric_id`` key on, while the hit's id is the random index
document id. The metric's identity is the name its URI ends with, so a grant that names the metric lets it reach the
prompt, with its authoritative definition; a hidden metric neither takes a retrieval slot from a permitted one nor
reaches the glossary, and the operator log reads the same whether a metric is hidden or missing.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.opensearch import OpenSearchVectorClient
from coa_serve.tier2.ontop import strategy as strategy_module
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.tbox_context import TBoxContextBuilder
from coa_serve.tier2.ontop.types import VectorHit
from coa_serve.tier2.strategy import StrategyContext

from tests.unit.test_ontop_strategy import _make_sparql_result


def _vkg() -> AsyncMock:
    """A VKG translator; ``known_skew`` is synchronous and keeps no version skew."""
    vkg = AsyncMock()
    vkg.known_skew = MagicMock(return_value=None)
    return vkg


pytestmark = pytest.mark.unit

NS = "ns1"
GRANT = {"userId": "alice", "allowedMetrics": ["gross_margin"]}


def _indexed(name: str, doc_id: str, entity_type: str = "metric"):
    """A search result exactly as the vector client shapes an indexed document."""
    source = {
        "_id": doc_id,
        "_score": 0.9,
        "entity_uri": f"urn:coa:{NS}:{entity_type}:{name}",  # metric-service's neptune_client._metric_uri shape
        "entity_type": entity_type,
        "namespace": NS,
        "text": f"{name.replace('_', ' ')} description",
    }
    return OpenSearchVectorClient._to_hit(object.__new__(OpenSearchVectorClient), source)


class _Index:
    """The ontology index: one class, then the other hits in rank order, filtered by entity_type and cut at top_k."""

    def __init__(self, others):
        self.others = others
        self.count_documents = AsyncMock(return_value=0)

    async def search(self, embedding, *, namespace, top_k, index, entity_type=None, **_):
        if entity_type == "class":
            return [_indexed("orders", "class-1", "class")]
        typed = [h for h in self.others if entity_type is None or h.metadata["entity_type"] == entity_type]
        return typed[:top_k]


async def _hits(others, profile) -> list:
    received = []

    async def translate(query, namespace, *, vector_hits=None, **_):
        received.append(vector_hits)
        return _make_sparql_result(valid=False)

    translator = AsyncMock()
    translator.translate.side_effect = translate
    ontop = OntopStrategy(translator, _vkg(), _Index(others), "ontology-index")
    await ontop.resolve("What is the gross margin?", NS, StrategyContext(embedding=[0.1], profile=profile))
    (hits,) = received
    return [h for h in hits if h.type == "metric"]


def _resolver():
    definition = SimpleNamespace(
        metric_id="metric-gm",
        name="gross_margin",
        namespace=NS,
        description="revenue less cost of goods",
        sql_template="SUM(rev) - SUM(cogs)",
        dimensions=[],
    )
    elsewhere = SimpleNamespace(**{**vars(definition), "namespace": "other-ns", "metric_id": "metric-gm-2"})
    resolver = MagicMock()
    resolver.lookup.return_value = None  # the hit carries no metric id, only the index document id
    resolver._snapshot.by_name = {"gross_margin": [elsewhere, definition]}
    resolver.definitions_named = AsyncMock(
        side_effect=lambda name, namespace: [
            item for item in resolver._snapshot.by_name.get(name, []) if item.namespace == namespace
        ]
    )
    resolver.current_definitions = AsyncMock(return_value={"gross_margin": definition})
    return resolver


@pytest.mark.asyncio
async def test_a_permitted_metric_hit_reaches_the_prompt_by_the_name_its_uri_ends_with() -> None:
    hits = await _hits([_indexed("gross_margin", "1%3A0%3AabcDEF")], GRANT)
    assert [h.uri for h in hits] == [f"urn:coa:{NS}:metric:gross_margin"]


@pytest.mark.asyncio
async def test_a_permitted_metric_is_rendered_from_its_definition_in_the_namespace() -> None:
    builder = TBoxContextBuilder(MagicMock(), metric_resolver=_resolver())
    hits = await _hits([_indexed("gross_margin", "1%3A0%3AabcDEF")], GRANT)
    (context,) = await builder._permitted_metrics(hits, GRANT, NS)
    assert (context.name, context.formula) == ("gross_margin", "SUM(rev) - SUM(cogs)")


@pytest.mark.asyncio
async def test_hidden_metrics_take_no_retrieval_slot_from_a_permitted_one() -> None:
    hidden = [_indexed(f"secret_{i}", f"doc-{i}") for i in range(10)]
    hits = await _hits([*hidden, _indexed("gross_margin", "doc-gm")], GRANT)
    assert [h.uri.rsplit(":", 1)[-1] for h in hits] == ["gross_margin"]


@pytest.mark.asyncio
async def test_the_retrieval_log_is_the_same_for_a_hidden_and_a_missing_metric(monkeypatch) -> None:
    def logged(others) -> list:
        log = MagicMock()
        monkeypatch.setattr(strategy_module, "logger", log)
        return log

    calls = []
    for others in (
        [_indexed("secret_margin", "doc-s"), _indexed("gross_margin", "doc-gm")],
        [_indexed("gross_margin", "doc-gm")],
    ):
        log = logged(others)
        await _hits(others, GRANT)
        calls.append([c for c in log.info.call_args_list + log.debug.call_args_list if "hits" in c.args[0]])
    hidden, missing = calls
    assert hidden == missing


@pytest.mark.asyncio
async def test_a_hidden_metric_hit_reaches_no_glossary_lookup(monkeypatch) -> None:
    builder = TBoxContextBuilder(MagicMock(), metric_resolver=_resolver())
    looked_up = []

    async def ai_context(hits, namespace, graph_iris=None):
        looked_up.extend(h.uri for h in hits)
        return []

    monkeypatch.setattr(builder, "_fetch_ai_context", ai_context)
    monkeypatch.setattr(builder, "_graph_iris", AsyncMock(return_value=[]), raising=False)
    hits = [_indexed("secret_margin", "doc-s"), _indexed("gross_margin", "doc-gm")]
    shaped = await _hits(hits, {"userId": "alice"})  # unrestricted retrieval: the builder must apply the grant itself
    await builder.build(shaped, NS, profile=GRANT)
    assert f"urn:coa:{NS}:metric:secret_margin" not in looked_up


async def test_a_failed_definition_lookup_keeps_the_hit_out_for_a_constrained_caller(monkeypatch) -> None:
    resolver = _resolver()
    resolver.current_definitions.side_effect = RuntimeError("store unavailable")
    log = MagicMock()
    monkeypatch.setattr("coa_serve.tier2.ontop.tbox_context.logger", log)
    builder = TBoxContextBuilder(MagicMock(), metric_resolver=resolver)
    hit = VectorHit(
        type="metric",
        score=0.9,
        entity_id="doc-gm",
        uri=f"urn:coa:{NS}:metric:gross_margin",
        metadata=_indexed("gross_margin", "doc-gm").metadata,
    )
    assert await builder._permitted_metrics([hit], GRANT, NS) == []
    assert log.warning.call_args.args[0] == "metric_resolver_lookup_failed"


_TypedIndex = _Index  # the index honours an entity_type filter, as the real client does


async def _typed_hits(others, profile, **strategy_kwargs) -> list:
    received = []

    async def translate(query, namespace, *, vector_hits=None, **_):
        received.append(vector_hits)
        return _make_sparql_result(valid=False)

    translator = AsyncMock()
    translator.translate.side_effect = translate
    ontop = OntopStrategy(translator, _vkg(), _TypedIndex(others), "ontology-index", **strategy_kwargs)
    await ontop.resolve("What is the gross margin?", NS, StrategyContext(embedding=[0.1], profile=profile))
    (hits,) = received
    return [h for h in hits if h.type == "metric"]


@pytest.mark.asyncio
async def test_classes_and_hidden_metrics_ranked_first_take_no_slot_from_a_permitted_metric() -> None:
    classes = [_indexed(f"table_{i}", f"cls-{i}", "class") for i in range(45)]
    hidden = [_indexed(f"secret_{i}", f"doc-{i}") for i in range(10)]
    hits = await _typed_hits([*classes, *hidden, _indexed("gross_margin", "doc-gm")], GRANT)
    assert [h.uri.rsplit(":", 1)[-1] for h in hits] == ["gross_margin"]


@pytest.mark.asyncio
async def test_a_grant_naming_a_metric_only_by_its_id_lets_it_reach_the_prompt() -> None:
    by_id = {"userId": "alice", "allowedMetrics": ["metric-gm"]}
    hits = await _typed_hits([_indexed("gross_margin", "doc-gm")], by_id, metric_resolver=_resolver())
    assert [h.uri for h in hits] == [f"urn:coa:{NS}:metric:gross_margin"]
    builder = TBoxContextBuilder(MagicMock(), metric_resolver=_resolver())
    (context,) = await builder._permitted_metrics(hits, by_id, NS)
    assert context.name == "gross_margin"
