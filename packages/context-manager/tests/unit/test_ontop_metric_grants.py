# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Only metrics the resolved caller profile permits may enter an Ontop prompt."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import VectorHit
from coa_serve.tier1.metric_resolver import MetricResolver
from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.tbox_context import TBoxContext, TBoxContextBuilder
from coa_serve.tier2.strategy import StrategyContext, StrategyOption, StructuredQueryTier

from tests.unit.test_ontop_strategy import _make_sparql_result, _make_tier2_result


def _vkg() -> AsyncMock:
    """A VKG translator; ``known_skew`` is synchronous and keeps no version skew."""
    vkg = AsyncMock()
    vkg.known_skew = MagicMock(return_value=None)
    return vkg


pytestmark = pytest.mark.unit


def _metric(name: str, metric_id: str, description: str, formula: str) -> VectorHit:
    """A hit carrying explicit name/metric_id keys, which win over the URI; production hits carry neither
    (test_ontop_metric_grants_production_hits.py builds those through the vector client)."""
    return VectorHit(
        id=metric_id,
        text=name,
        score=0.9,
        metadata={
            "entity_type": "metric",
            "text": name,
            "name": name,
            "metric_id": metric_id,
            "description": description,
            "formula": formula,
        },
    )


def _resolver(enrichment):
    return MetricResolver(
        seed=[
            {
                "metric_id": "public-id",
                "name": "other",
                "namespace": "ns1",
                "description": "" if enrichment == "allowed-empty" else "public orders",
                "sql_template": "" if enrichment == "allowed-empty" else "COUNT(*)",
            },
            {
                "metric_id": "secret-id",
                "name": "secret_margin",
                "namespace": "ns1",
                "description": "board-only gross margin",
                "sql_template": "SUM(rev)-SUM(cogs)",
            },
        ]
    )


async def _prompts(
    profile: dict, *, hidden_exists: bool = True, option=StrategyOption.ONTOP, retry=False, enrichment=None
):
    vector = AsyncMock()
    vector.count_documents.return_value = 0
    classes = [VectorHit(id="orders", text="orders", score=0.8, metadata={"entity_type": "class"})]
    metrics = [_metric("other", "public-id", "public orders", "COUNT(*)")]
    if hidden_exists:
        name = "other" if enrichment in ("id", "name", "allowed-empty") else "secret_margin"
        metric_id = "public-id" if enrichment == "allowed-empty" else "secret-id"
        metrics.append(_metric(name, metric_id, "board-only gross margin", "SUM(rev)-SUM(cogs)"))

    async def search(embedding, *, entity_type=None, **_):  # the index honours entity_type, as the real client does
        return classes if entity_type == "class" else [] if entity_type == "property" else metrics

    vector.search.side_effect = search
    prompts = []
    hits_received = []
    builder = TBoxContextBuilder(MagicMock(), metric_resolver=_resolver(enrichment))
    translator = AsyncMock()

    async def translate(query, namespace, *, vector_hits=None, profile=None, **kwargs):
        hits_received.append(vector_hits)
        permitted = await builder._permitted_metrics([h for h in vector_hits if h.type == "metric"], profile, namespace)
        context = TBoxContext(
            classes=[],
            properties=[],
            metrics=permitted,
        )
        prompts.append(builder.format_for_prompt(context, namespace))
        result = _make_sparql_result(valid=retry)
        result.tbox_context = context
        return result

    translator.translate.side_effect = translate
    vkg = _vkg()
    vkg.resolve.side_effect = [RuntimeError("cannot translate"), _make_tier2_result()]
    ontop = OntopStrategy(translator, vkg, vector, "ontology-index")
    sql = AsyncMock()
    sql.name = StrategyOption.NL_TO_SQL
    sql.resolve.return_value = None
    tier = StructuredQueryTier([sql, ontop])
    await tier.resolve(
        "How many orders?",
        "ns1",
        StrategyContext(embedding=[0.1], profile=profile),
        option=option,
    )
    assert len(prompts) == (2 if retry else 1)
    assert all(any(hit.type == "ontology_class" for hit in hits) for hits in hits_received)
    return prompts


@pytest.mark.parametrize("option", [StrategyOption.ONTOP, StrategyOption.NL_TO_SQL_FIRST])
@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.asyncio
async def test_a_hidden_metric_and_a_missing_metric_produce_identical_prompts(option, retry) -> None:
    profile = {"userId": "alice", "allowedMetrics": ["other"]}
    hidden = await _prompts(profile, option=option, retry=retry)
    missing = await _prompts(profile, hidden_exists=False, option=option, retry=retry)
    assert hidden == missing
    assert all("Metric: other" in prompt for prompt in hidden)
    assert all(
        word not in prompt
        for prompt in hidden
        for word in ("secret_margin", "board-only gross margin", "SUM(rev)-SUM(cogs)")
    )


@pytest.mark.parametrize("grant", [[], "secret_margin", {"secret_margin": True}, [None], ["other", 3], 7])
@pytest.mark.asyncio
async def test_an_empty_or_unreadable_metric_grant_adds_no_metrics_to_the_prompt(grant) -> None:
    prompts = await _prompts({"userId": "alice", "allowedMetrics": grant})
    assert all("Metric:" not in prompt for prompt in prompts)


@pytest.mark.parametrize("grant", [["other"], ["public-id"]])
@pytest.mark.asyncio
async def test_a_metric_granted_by_name_or_id_still_reaches_the_prompt(grant) -> None:
    prompts = await _prompts({"userId": "alice", "allowedMetrics": grant})
    assert all("Metric: other" in prompt and "secret_margin" not in prompt for prompt in prompts)


@pytest.mark.asyncio
async def test_an_absent_metric_constraint_retains_both_metric_hits() -> None:
    prompts = await _prompts({"userId": "alice"})
    assert all("Metric: other" in prompt and "Metric: secret_margin" in prompt for prompt in prompts)


@pytest.mark.parametrize("enrichment", ["id", "name"])
@pytest.mark.asyncio
async def test_an_allowed_vector_name_cannot_expose_a_hidden_authoritative_definition(enrichment) -> None:
    profile = {"userId": "alice", "allowedMetrics": ["other"]}
    hidden = await _prompts(profile, enrichment=enrichment, retry=True)
    missing = await _prompts(profile, enrichment=enrichment, hidden_exists=False, retry=True)
    assert hidden == missing
    assert all("Metric: other" in prompt and "secret_margin" not in prompt for prompt in hidden)


@pytest.mark.asyncio
async def test_the_real_translator_passes_the_caller_profile_to_context_assembly() -> None:
    llm = AsyncMock()
    translator = NLtoSPARQL(AsyncMock(), llm)
    translator._tbox_builder.build = AsyncMock(return_value=TBoxContext(classes=[], properties=[]))
    profile = {"userId": "alice", "allowedMetrics": ["other"]}
    strategy = OntopStrategy(translator, _vkg())
    await strategy.resolve("How many orders?", "ns1", StrategyContext(profile=profile))
    assert translator._tbox_builder.build.call_args.kwargs.get("profile") == profile
    llm.converse.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_permitted_definition_fields_do_not_fall_back_to_conflicting_vector_metadata() -> None:
    prompts = await _prompts(
        {"userId": "alice", "allowedMetrics": ["public-id"]}, enrichment="allowed-empty", retry=True
    )
    assert all("Metric: other" in prompt for prompt in prompts)
    assert all(
        word not in prompt
        for prompt in prompts
        for word in ("secret_margin", "board-only gross margin", "SUM(rev)-SUM(cogs)")
    )


@pytest.mark.asyncio
async def test_an_unrestricted_profile_cannot_fill_empty_fields_from_stale_vector_metadata() -> None:
    prompts = await _prompts({"userId": "alice"}, enrichment="allowed-empty")
    assert all("board-only gross margin" not in prompt and "SUM(rev)-SUM(cogs)" not in prompt for prompt in prompts)
