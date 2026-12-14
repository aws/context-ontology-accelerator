# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The translate-only action on a graph source translates over the graph source's classes.

The translator built for SQL sources gates the T-Box to SQL-backed classes, so a namespace whose classes are all on a
graph source translated to nothing. The action now uses the SPARQL strategy's own
translator, with the same T-Box and the same denied predicates, for a namespace that has a graph source.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import ConverseResult
from coa_serve.clients.sources_registry import SourceComposition
from coa_serve.main import _handle_translate
from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL
from coa_serve.tier2.ontop.sparql_validator import ValidationResult
from coa_serve.tier2.ontop.tbox_context import TBoxContext
from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from coa_serve.tier2.sparql.strategy import SparqlStrategy

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NS = "shop"
EX = "http://example.org/shop#"
RESPONSE = f"```sparql\nPREFIX ex: <{EX}>\nSELECT ?o WHERE {{ ?o a ex:Order . }}\n```\nConfidence: 0.8\n"
SQL, GRAPH = StructuredBackend.SQL, StructuredBackend.RDF_SPARQL


def _wire(translator: NLtoSPARQL, *, classes_on: StructuredBackend) -> MagicMock:
    """The T-Box builder gates to a backend's classes, as the real one does; the validator accepts the query."""

    async def build(hits, namespace, query="", max_tokens=20_000, backend=SQL, profile=None, allowed_metrics=None):
        order = [{"uri": EX + "Order", "label": "Order", "parent": None}]
        columns = [{"uri": EX + "secret", "label": "secret"}, {"uri": EX + "total", "label": "total"}]
        return TBoxContext(classes=order if backend is classes_on else [], properties=columns)

    builder = MagicMock(build=AsyncMock(side_effect=build), format_for_prompt=MagicMock(return_value="schema"))
    translator._tbox_builder = builder
    translator._validator = MagicMock(validate=AsyncMock(return_value=ValidationResult(valid=True)))
    return builder


def _translator(cls: type[NLtoSPARQL], *, classes_on: StructuredBackend) -> NLtoSPARQL:
    llm = AsyncMock()
    llm.converse.return_value = ConverseResult(text=RESPONSE)
    translator = cls(AsyncMock(), llm)
    _wire(translator, classes_on=classes_on)
    return translator


def _composition(*backends: StructuredBackend, unknown: bool = False) -> SourceComposition:
    if unknown:
        return SourceComposition.unknown_composition()
    return SourceComposition(True, False, structured_backends=frozenset(backends))


GRAPH_SOURCE = {"sourceId": "orders_graph", "name": "Orders graph", "sourceSubType": "RDF_SPARQL"}
SQL_SOURCE = {"sourceId": "orders_sql", "name": "Orders", "sourceSubType": "GLUE_DATABASE"}


async def _translate(
    backends: tuple[StructuredBackend, ...],
    *,
    classes_on: StructuredBackend,
    unknown: bool = False,
    profile: object = None,
    sources: list[dict] | None = None,
    source_error: bool = False,
) -> tuple[dict, NLtoSPARQL, NativeNLtoSPARQL]:
    sql = _translator(NLtoSPARQL, classes_on=classes_on)
    graph = _translator(NativeNLtoSPARQL, classes_on=classes_on)
    registry = MagicMock(
        get_source_composition=AsyncMock(return_value=_composition(*backends, unknown=unknown)),
        list_sources=AsyncMock(return_value=[GRAPH_SOURCE, SQL_SOURCE] if sources is None else sources),
    )
    if source_error:
        registry.list_sources.side_effect = RuntimeError("registry unavailable")
    strategy = SparqlStrategy(graph, registry)
    with (
        patch("coa_serve.main._nl_to_sparql", sql),
        patch("coa_serve.main._sources_registry", registry),
        patch("coa_serve.main._sparql_strategy", strategy),
    ):
        result = await _handle_translate({"query": "how many orders", "namespace": NS}, "req-1", profile)
    return result, sql, graph


async def test_a_graph_source_namespace_translates_over_its_graph_classes() -> None:
    result, sql, graph = await _translate((GRAPH,), classes_on=GRAPH)
    assert result["statusCode"] == 200 and "ex:Order" in result["sparqlQuery"]
    assert graph._tbox_builder.build.call_args.kwargs["backend"] is GRAPH
    sql._tbox_builder.build.assert_not_called()


async def test_a_sql_source_namespace_still_translates_with_the_sql_translator() -> None:
    result, sql, graph = await _translate((SQL,), classes_on=SQL)
    assert result["statusCode"] == 200 and sql._tbox_builder.build.call_args.kwargs["backend"] is SQL
    graph._tbox_builder.build.assert_not_called()


async def test_a_mixed_namespace_tries_sql_first_then_the_graph_translator() -> None:
    both = (SQL, GRAPH)
    on_sql, sql, graph = await _translate(both, classes_on=SQL)
    assert on_sql["statusCode"] == 200 and graph._tbox_builder.build.call_args is None
    on_graph, _, graph = await _translate(both, classes_on=GRAPH)
    assert on_graph["statusCode"] == 200 and graph._tbox_builder.build.call_args.kwargs["backend"] is GRAPH


async def test_an_unknown_composition_keeps_the_sql_translator() -> None:
    _, sql, graph = await _translate((), classes_on=SQL, unknown=True)
    assert sql._tbox_builder.build.await_count == 1 and graph._tbox_builder.build.call_args is None


async def test_a_namespace_with_no_classes_on_either_backend_translates_to_nothing() -> None:
    result, _, _ = await _translate((GRAPH,), classes_on=SQL)
    assert result["statusCode"] == 200 and result["sparqlQuery"] == ""  # an empty translation, not an error


async def test_the_callers_denied_predicates_stay_out_of_the_graph_translation() -> None:
    denied = EX + "secret"
    profile = {"columnDenylist": {"orders_graph": [denied]}}
    _, _, graph = await _translate((GRAPH,), classes_on=GRAPH, profile=profile)
    shown = graph._tbox_builder.format_for_prompt.call_args.args[0]
    assert [p["uri"] for p in shown.properties] == [EX + "total"]
    assert graph._tbox_builder.build.await_count == 1


async def test_a_caller_whose_table_allowlist_leaves_out_the_graph_source_gets_no_translation() -> None:
    # Tier 2 SPARQL refuses such a caller before it runs; the translate-only action must not show them the classes.
    profile = {"tableAllowlist": ["orders_sql"]}
    result, _, _ = await _translate((GRAPH,), classes_on=GRAPH, profile=profile)
    assert result["statusCode"] == 200 and result["sparqlQuery"] == ""  # an empty translation, not an error


async def test_a_table_allowlist_naming_the_graph_source_translates() -> None:
    result, _, _ = await _translate((GRAPH,), classes_on=GRAPH, profile={"tableAllowlist": ["orders_graph"]})
    assert result["statusCode"] == 200


@pytest.mark.parametrize(
    "denylist",
    [
        {"orders_graph": ["secret"]},  # a bare name: no predicate can be matched against it
        {"orders_graph": [EX + "secret", "total"]},
        {"orders_graph": "not a list"},
        ["not", "a", "mapping"],
        {"*": [EX + "secret"]},  # keyed by "*" rather than the source's id: denies nothing here
        {"Orders graph": [EX + "secret"]},  # keyed by the source's name rather than its id
    ],
)
async def test_a_denylist_the_graph_source_cannot_enforce_gets_no_translation(denylist: object) -> None:
    result, _, _ = await _translate((GRAPH,), classes_on=GRAPH, profile={"columnDenylist": denylist})
    assert result["statusCode"] == 200 and result["sparqlQuery"] == ""  # an empty translation, not an error


async def test_an_unreadable_source_list_gets_no_translation() -> None:
    result, _, _ = await _translate((GRAPH,), classes_on=GRAPH, sources=None, source_error=True)
    assert result["statusCode"] == 200 and result["sparqlQuery"] == ""  # an empty translation, not an error
