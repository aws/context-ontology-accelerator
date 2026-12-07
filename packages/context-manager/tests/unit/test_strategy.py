# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Tier 2 pluggable strategy architecture."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import QueryResult
from coa_serve.clients.vkg import VKGResult
from coa_serve.exceptions import AccessDeniedError, NoResultError
from coa_serve.orchestrator import Orchestrator
from coa_serve.tier1.metric_resolver import DeclinedMetricContext
from coa_serve.tier2.ontop.nl_to_sparql import TranslationResult
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.vkg_translator import VKG_NO_MAPPING, Tier2Result, reads_no_table
from coa_serve.tier2.sql_firewall import FirewallResult
from coa_serve.tier2.strategy import (
    LEGACY_STRATEGY_ALIASES,
    FailureCategory,
    StrategyContext,
    StrategyDeclined,
    StrategyOption,
    StrategyResult,
    StructuredQueryTier,
    _rejection_reason,
    classify_engine_error,
    normalize_strategy_option,
)
from coa_serve.trace import TraceCollector


def _make_strategy(name: str, result: StrategyResult | None = None, error: Exception | None = None):
    """Create a mock strategy with a given name and behavior."""
    strategy = MagicMock()
    strategy.name = name
    strategy.supported_backends = frozenset({StructuredBackend.SQL})
    if error:
        strategy.resolve = AsyncMock(side_effect=error)
    else:
        strategy.resolve = AsyncMock(return_value=result)
    return strategy


def _make_result(strategy_name: str = "test", confidence: float = 0.8, rows: list | None = None) -> StrategyResult:
    return StrategyResult(
        sql="SELECT 1",
        rows=rows or [{"id": 1}],
        columns=["id"],
        confidence=confidence,
        strategy_name=strategy_name,
        trace_steps=[],
        data_source_id="ds-1",
        row_count=len(rows) if rows else 1,
        truncated=False,
    )


def _make_placeholder(result: StrategyResult | None = None) -> StrategyResult:
    """Ontop's answer to SPARQL that matches no mapping: one dummy row at a confident score.

    Given ``result``, turn that result into the placeholder instead: its SQL, its one column
    and, if it has rows, its one row. Either way it is marked as the Ontop strategy marks it.
    """
    if result is None:
        result = _make_result("ontop", confidence=0.73)
    result.sql = "SELECT 1 AS uselessVariable FROM (SELECT 1) AS tdummy"
    result.columns = ["uselessVariable"]
    if result.rows:
        result.rows = [{"uselessVariable": "1"}]
    result.no_table = True  # as the Ontop strategy sets it: the translation reads no table
    return result


def _make_empty_result(strategy_name: str = "test", confidence: float = 0.8) -> StrategyResult:
    """A result that executed cleanly but returned zero rows."""
    return StrategyResult(
        sql="SELECT 1",
        rows=[],
        columns=["id"],
        confidence=confidence,
        strategy_name=strategy_name,
        trace_steps=[],
        data_source_id="ds-1",
        row_count=0,
        truncated=False,
    )


# What the VKG translates two questions to (Ontop 5.5.0). An ASK over a mapped class selects
# uselessVariable from the class's table; SPARQL that no mapping matches gets the one-row
# placeholder, which reads no table.
_ASK_OVER_ORDERS = VKGResult(
    sql='SELECT 1 AS uselessVariable FROM "orders" AS V1 LIMIT 1',
    dialect="trino",
    ontology_version="v2",
    source_table_refs=["orders"],
)
_NO_MAPPING = VKGResult(
    sql="SELECT 1 AS uselessVariable FROM (SELECT 1) AS tdummy", dialect="trino", ontology_version="v2"
)


def _ontop_over(vkg_result: VKGResult, rows: list[dict]) -> OntopStrategy:
    """The Ontop strategy, whose writer and VKG answer every question with ``vkg_result`` and ``rows``."""
    nl_to_sparql = AsyncMock()
    nl_to_sparql.translate.return_value = TranslationResult(
        sparql="ASK { ?o a <http://e/o#Orders> }", confidence=0.8, valid=True
    )
    translator = AsyncMock()
    translator.known_skew = MagicMock(return_value=None)

    async def resolve(*, refuse_without_table: bool = False, **_: object) -> Tier2Result:
        # As the real translator: a translation that reads no table stops before the firewall when asked.
        if refuse_without_table and reads_no_table(vkg_result):
            return Tier2Result(query_result=None, vkg_result=vkg_result, error=VKG_NO_MAPPING)
        return Tier2Result(
            query_result=QueryResult(rows=rows, columns=["uselessvariable"], row_count=len(rows), truncated=False),
            vkg_result=vkg_result,
            firewall_result=FirewallResult(denied=False, authorized_sql=vkg_result.sql),
            executed_sql=vkg_result.sql,
        )

    translator.resolve.side_effect = resolve
    return OntopStrategy(nl_to_sparql=nl_to_sparql, vkg_translator=translator)


@pytest.mark.unit
class TestSequentialPolicy:
    @pytest.mark.asyncio
    async def test_first_success_wins(self):
        s1 = _make_strategy("a", result=_make_result("a", confidence=0.7))
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(
            strategies=[s1, s2],
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is not None
        assert result.strategy_name == "a"
        s2.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_skips_none_results(self):
        s1 = _make_strategy("a", result=None)
        s2 = _make_strategy("b", result=_make_result("b"))
        tier = StructuredQueryTier(
            strategies=[s1, s2],
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is not None
        assert result.strategy_name == "b"

    @pytest.mark.asyncio
    async def test_skips_exceptions(self):
        s1 = _make_strategy("a", error=RuntimeError("oops"))
        s2 = _make_strategy("b", result=_make_result("b"))
        tier = StructuredQueryTier(
            strategies=[s1, s2],
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is not None
        assert result.strategy_name == "b"

    @pytest.mark.asyncio
    async def test_all_fail_returns_none(self):
        s1 = _make_strategy("a", result=None)
        s2 = _make_strategy("b", error=RuntimeError("fail"))
        tier = StructuredQueryTier(
            strategies=[s1, s2],
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is None

    @pytest.mark.asyncio
    async def test_low_confidence_empty_falls_through(self):
        """A zero-row, low-confidence result is skipped in favor of the next strategy."""
        empty_low = _make_empty_result("a", confidence=0.05)
        s1 = _make_strategy("a", result=empty_low)
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        # Falls through to the second strategy rather than returning the empty result.
        assert result is not None
        assert result.strategy_name == "b"
        s2.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_confident_empty_is_accepted(self):
        """A zero-row result with confidence >= floor is a valid 'no data' answer."""
        empty_confident = _make_empty_result("a", confidence=0.8)
        s1 = _make_strategy("a", result=empty_confident)
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        # Confident empty result stands; the next strategy is never tried.
        assert result is not None
        assert result.strategy_name == "a"
        assert result.row_count == 0
        s2.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_all_low_confidence_empty_returns_none(self):
        """When every strategy yields a low-confidence empty, fall through entirely (→ Tier 3)."""
        s1 = _make_strategy("a", result=_make_empty_result("a", confidence=0.1))
        s2 = _make_strategy("b", result=_make_empty_result("b", confidence=0.05))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is None

    @pytest.mark.asyncio
    async def test_nl_to_sql_first_does_not_answer_with_the_no_mapping_placeholder(self):
        """The default chain: NL-to-SQL misses, Ontop returns its no-mapping placeholder.

        The placeholder has one dummy row and a confident score, so it is not a
        low-confidence empty, yet it answers nothing. It must not become the Tier 2
        answer: the chain ends with no result, so the orchestrator asks Tier 3.
        """
        degenerate = _make_placeholder()
        nl = _make_strategy("nl_to_sql", result=None)
        ontop = _make_strategy("ontop", result=degenerate)
        tier = StructuredQueryTier(strategies=[ontop, nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="nl_to_sql_first")

        assert result is None
        nl.resolve.assert_awaited_once()
        ontop.resolve.assert_awaited_once()
        failed = [s for s in ctx.trace.steps if s.step == "t2.vkg.failed"]
        assert [s.detail for s in failed] == [
            {"strategy": "ontop", "reason": "degenerate_no_mapping", "confidence": 0.73}
        ]
        assert failed[0].status == "failed"

    @pytest.mark.asyncio
    async def test_ontop_first_falls_through_the_no_mapping_placeholder_to_nl_to_sql(self):
        ontop = _make_strategy("ontop", result=_make_placeholder())
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[ontop, nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop_first")

        assert result is not None
        assert result.strategy_name == "nl_to_sql"
        assert [s.detail["reason"] for s in ctx.trace.steps if s.step == "t2.vkg.failed"] == ["degenerate_no_mapping"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rows", [[{"uselessvariable": 1}], []], ids=["yes", "no"])
    async def test_ontop_first_answers_a_yes_or_no_question_about_a_mapped_class(self, rows):
        """A question such as "Is there any order from customer X?" is an ASK over a mapped class.

        Its SQL also selects uselessVariable, but from the class's table: a row means yes and
        no row means no. It is Ontop's answer, not the no-mapping placeholder.
        """
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[_ontop_over(_ASK_OVER_ORDERS, rows), nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("Is there any order from customer X?", "ns", ctx, option="ontop_first")

        assert result is not None
        assert (result.strategy_name, result.rows) == ("ontop", rows)
        nl.resolve.assert_not_awaited()
        assert "t2.vkg.failed" not in [s.step for s in ctx.trace.steps]

    @pytest.mark.asyncio
    async def test_ontop_first_moves_past_a_translation_that_reads_no_table(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[_ontop_over(_NO_MAPPING, [{"uselessvariable": 1}]), nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop_first")

        assert result is not None
        assert result.strategy_name == "nl_to_sql"
        assert [s.detail for s in ctx.trace.steps if s.step == "t2.vkg.failed"] == [
            {"strategy": "ontop", "reason": "degenerate_no_mapping", "confidence": 0.8}
        ]

    @pytest.mark.asyncio
    async def test_a_pinned_strategy_falls_through_the_placeholder_when_tier3_follows(self):
        placeholder = _make_placeholder()
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=placeholder)])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop")

        assert result is None
        assert [s.detail for s in ctx.trace.steps if s.step == "t2.vkg.failed"] == [
            {"strategy": "ontop", "reason": "degenerate_no_mapping", "confidence": 0.73}
        ]

    @pytest.mark.asyncio
    async def test_a_pinned_strategy_returns_the_placeholder_when_nothing_follows(self):
        """strategy="ontop" under tierOverride 2: no strategy and no Tier 3 can run after Ontop.

        The placeholder comes back as before the chain learned to skip it, with no failed
        step, so a caller pinned to Ontop still reads its uselessVariable signature.
        """
        placeholder = _make_placeholder()
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=placeholder)])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop", tier3_follows=False)

        assert result is placeholder
        assert ctx.trace.steps == []

    @pytest.mark.asyncio
    async def test_the_default_chain_returns_the_placeholder_when_nothing_follows(self):
        """nl_to_sql_first under tierOverride 2: NL-to-SQL misses and Ontop, the last strategy, has the placeholder."""
        placeholder = _make_placeholder()
        nl = _make_strategy("nl_to_sql", result=None)
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=placeholder), nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="nl_to_sql_first", tier3_follows=False)

        assert result is placeholder
        nl.resolve.assert_awaited_once()
        assert [s.step for s in ctx.trace.steps] == []

    @pytest.mark.asyncio
    async def test_a_later_strategy_still_answers_before_the_placeholder_when_nothing_follows(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=_make_placeholder()), nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop_first", tier3_follows=False)

        assert result is not None
        assert result.strategy_name == "nl_to_sql"
        assert [s.detail["reason"] for s in ctx.trace.steps if s.step == "t2.vkg.failed"] == ["degenerate_no_mapping"]

    @pytest.mark.asyncio
    async def test_the_placeholder_is_returned_when_no_later_strategy_answers_and_nothing_follows(self):
        """ontop_first under tierOverride 2: Ontop has the placeholder and NL-to-SQL, tried next, misses.

        The trace keeps the failed step recorded when the chain moved on to NL-to-SQL.
        """
        placeholder = _make_placeholder()
        nl = _make_strategy("nl_to_sql", result=_make_empty_result("nl_to_sql", confidence=0.1))
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=placeholder), nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop_first", tier3_follows=False)

        assert result is placeholder
        nl.resolve.assert_awaited_once()
        assert [(s.step, s.detail["reason"]) for s in ctx.trace.steps] == [
            ("t2.vkg.failed", "degenerate_no_mapping"),
            ("t2.sql.failed", "empty_low_confidence"),
        ]

    @pytest.mark.asyncio
    async def test_low_confidence_result_with_rows_does_not_end_the_chain(self):
        """A below-floor answer is one the orchestrator discards, so with NL→SPARQL in the
        chain a later strategy must still run."""
        s1 = _make_strategy("a", result=_make_result("a", confidence=0.05))
        s2 = _make_strategy(StrategyOption.NL_TO_SPARQL, result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is not None
        assert result.strategy_name == "b"
        s2.resolve.assert_awaited_once()
        failed = [s for s in ctx.trace.steps if s.detail and s.detail.get("reason") == "low_confidence"]
        assert len(failed) == 1

    @pytest.mark.asyncio
    async def test_best_low_confidence_result_is_returned_when_nothing_beats_it(self):
        """Kept for a pinned Tier 2, which returns it instead of falling through."""
        s1 = _make_strategy("a", result=_make_result("a", confidence=0.05))
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.2))
        s3 = _make_strategy(StrategyOption.NL_TO_SPARQL, result=None)
        tier = StructuredQueryTier(strategies=[s1, s2, s3])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx)

        assert result is not None
        assert result.strategy_name == "b"
        s3.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_without_nl_to_sparql_a_low_confidence_answer_ends_the_chain_as_on_main(self):
        """Without the SPARQL strategy in the chain, NL→SQL's answer ends the SQL chain, and the
        orchestrator's floor then sends it to Tier 3. Ontop must not run and answer instead."""
        nl_to_sql = _make_strategy(StrategyOption.NL_TO_SQL, result=_make_result("nl_to_sql", confidence=0.2))
        ontop = _make_strategy(StrategyOption.ONTOP, result=_make_result("ontop", confidence=0.73))
        tier = StructuredQueryTier(strategies=[ontop, nl_to_sql])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option=StrategyOption.NL_TO_SQL_FIRST)

        assert result is not None
        assert (result.strategy_name, result.confidence) == ("nl_to_sql", 0.2)
        ontop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_kept_low_confidence_answer_beats_the_placeholder_when_nothing_follows(self):
        """A mixed chain under tierOverride 2: NL-to-SQL's below-floor answer is kept for
        NL-to-SPARQL, which misses, and Ontop, the last strategy, has the placeholder.

        The kept answer has rows and the placeholder answers nothing, so the kept answer is
        returned, and the placeholder gets the failed step of one the chain moved past.
        """
        low = _make_result("nl_to_sql", confidence=0.2)
        ontop = _make_strategy(StrategyOption.ONTOP, result=_make_placeholder())
        tier = StructuredQueryTier(
            strategies=[
                _make_strategy(StrategyOption.NL_TO_SQL, result=low),
                _make_strategy(StrategyOption.NL_TO_SPARQL, result=None),
                ontop,
            ]
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="nl_to_sql_first", tier3_follows=False)

        assert result is low
        ontop.resolve.assert_awaited_once()
        assert [(s.step, s.detail["reason"]) for s in ctx.trace.steps] == [
            ("t2.sql.failed", "low_confidence"),
            ("t2.vkg.failed", "degenerate_no_mapping"),
        ]

    @pytest.mark.asyncio
    async def test_degenerate_no_mapping_result_falls_through(self):
        """Ontop's no-mapping placeholder is a miss on the sequential path too.

        It returns a row and can carry high confidence, so neither the row count
        nor the confidence floor catches it; the next strategy must still run.
        """
        degenerate = _make_result("ontop", confidence=0.95)
        _make_placeholder(degenerate)
        s1 = _make_strategy("ontop", result=degenerate)
        s2 = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[s1, s2])

        # ontop_first runs Ontop first, so its placeholder is what the tier sees first.
        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="ontop_first")

        assert result is not None
        assert result.strategy_name == "nl_to_sql"
        s2.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_degenerate_returns_none_for_tier3(self):
        degenerate = _make_result("ontop", confidence=0.9)
        _make_placeholder(degenerate)
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=degenerate)])

        result = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="ontop")

        assert result is None

    @pytest.mark.asyncio
    async def test_degenerate_rejection_is_named_in_the_trace(self):
        degenerate = _make_result("ontop", confidence=0.9)
        _make_placeholder(degenerate)
        tier = StructuredQueryTier(strategies=[_make_strategy("ontop", result=degenerate)])
        ctx = StrategyContext(trace=TraceCollector())

        await tier.resolve("query", "ns", ctx)

        failed = [step for step in ctx.trace.steps if step.status == "failed"]
        assert [step.detail["reason"] for step in failed] == ["degenerate_no_mapping"]
        # The step id the reasoning panel keys its explanation on (formatStepDetail("t2.vkg.failed")).
        assert [step.step for step in failed] == ["t2.vkg.failed"]

    @pytest.mark.asyncio
    async def test_access_denied_propagates(self):
        s1 = _make_strategy("a", error=AccessDeniedError("denied"))
        s2 = _make_strategy("b", result=_make_result("b"))
        tier = StructuredQueryTier(
            strategies=[s1, s2],
        )

        ctx = StrategyContext(trace=TraceCollector())
        with pytest.raises(AccessDeniedError):
            await tier.resolve("query", "ns", ctx)

        s2.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_declined_strategy_hands_the_question_to_the_next_one(self):
        """NL-to-SQL's writer says the schema cannot answer it: the default chain asks Ontop."""
        nl = _make_strategy("nl_to_sql", result=StrategyDeclined("nl_to_sql"))
        ontop = _make_strategy("ontop", result=_make_result("ontop"))
        tier = StructuredQueryTier(strategies=[ontop, nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="nl_to_sql_first")

        assert result is not None
        assert result.strategy_name == "ontop"
        assert [(s.step, s.status, s.detail) for s in ctx.trace.steps] == [
            ("t2.sql.failed", "failed", {"strategy": "nl_to_sql", "reason": "cannot_answer"})
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tier3_follows", [True, False])
    async def test_every_strategy_declining_is_no_result(self, tier3_follows):
        nl = _make_strategy("nl_to_sql", result=StrategyDeclined("nl_to_sql"))
        ontop = _make_strategy("ontop", result=StrategyDeclined("ontop"))
        tier = StructuredQueryTier(strategies=[ontop, nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="nl_to_sql_first", tier3_follows=tier3_follows)

        assert result is None
        assert [(s.step, s.detail["reason"]) for s in ctx.trace.steps] == [
            ("t2.sql.failed", "cannot_answer"),
            ("t2.vkg.failed", "cannot_answer"),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("option", ["nl_to_sql", "ontop"])
    async def test_a_pinned_strategy_that_declines_is_no_result(self, option):
        pinned = _make_strategy(option, result=StrategyDeclined(option))
        other = _make_strategy("nl_to_sql" if option == "ontop" else "ontop", result=_make_result())
        tier = StructuredQueryTier(strategies=[pinned, other])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option=option, tier3_follows=False)

        assert result is None
        other.resolve.assert_not_awaited()


# ── Admission rule ───────────────────────────────────────────────────────


@pytest.mark.unit
class TestRejectionReason:
    """The one admission rule both paths use, pinned on its own."""

    def test_placeholder_that_is_also_an_empty_low_confidence_result_is_named_no_mapping(self):
        # The no-mapping check comes first: swapping the checks would explain this
        # as "no rows with low confidence" instead of the missing mapping.
        result = _make_empty_result("ontop", confidence=0.05)
        _make_placeholder(result)
        assert result.row_count == 0
        assert _rejection_reason(result) == "degenerate_no_mapping"

    def test_placeholder_with_a_lower_cased_column_is_named_no_mapping(self):
        result = _make_placeholder(_make_result("ontop"))
        # Some engines lower-case column labels; the placeholder is told from its
        # translation (``no_table``), not from its column.
        result.columns = ["uselessvariable"]
        assert _rejection_reason(result) == "degenerate_no_mapping"

    def test_real_query_with_a_filler_table_is_admitted(self):
        # Ontop can use the same name for a filler table inside a real query; that
        # query reads its own tables, so the Ontop strategy leaves ``no_table`` unset
        # (``reads_no_table``), and it is a real answer.
        result = _make_result("ontop", rows=[{"region": "EMEA", "orders": 12}])
        result.sql = (
            "SELECT v1.region, COUNT(*) AS orders FROM orders v1 "
            "CROSS JOIN (SELECT 1 AS uselessVariable) tdummy GROUP BY v1.region"
        )
        result.columns = ["region", "orders"]
        assert _rejection_reason(result) is None

    def test_low_confidence_empty_result(self):
        assert _rejection_reason(_make_empty_result("nl_to_sql", confidence=0.05)) == "empty_low_confidence"

    def test_normal_result_is_admitted(self):
        assert _rejection_reason(_make_result("nl_to_sql", confidence=0.9)) is None
        assert _rejection_reason(_make_empty_result("nl_to_sql", confidence=0.9)) is None  # a confident "no data"


# ── Parallel policy ──────────────────────────────────────────────────────


@pytest.mark.unit
class TestParallelPolicy:
    @pytest.mark.asyncio
    async def test_precedence_order_wins_not_confidence(self):
        """A fixed strategy precedence decides the winner, not self-reported confidence or declared order."""
        ontop = _make_strategy("ontop", result=_make_result("ontop", confidence=0.9))
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        tier = StructuredQueryTier(strategies=[ontop, nl])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is not None
        assert result.strategy_name == "nl_to_sql"
        assert result.confidence == 0.6

    @pytest.mark.asyncio
    async def test_near_tie_confidence_does_not_flip_winner(self):
        """A confidence delta inside model noise must not change the outcome."""
        for conf_ontop in (0.49, 0.50, 0.51, 0.99):
            o = _make_strategy("ontop", result=_make_result("ontop", confidence=conf_ontop))
            n = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.50))
            tier = StructuredQueryTier(strategies=[o, n])
            res = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="best")
            assert res.strategy_name == "nl_to_sql", f"precedence lost to confidence={conf_ontop}"

    @pytest.mark.asyncio
    async def test_confidence_still_gates_empty_results(self):
        """Confidence remains an admission FLOOR even though it no longer ranks.

        A low-confidence empty result from the first-precedence strategy must not
        win just because it is first; it is inadmissible, so the next strategy's
        real rows win.
        """
        n = _make_strategy("nl_to_sql", result=_make_empty_result("nl_to_sql", confidence=0.1))
        o = _make_strategy("ontop", result=_make_result("ontop", confidence=0.4))
        tier = StructuredQueryTier(strategies=[n, o])

        res = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="best")
        assert res is not None
        # nl_to_sql has higher precedence but its empty result is inadmissible.
        assert res.strategy_name == "ontop"

    @pytest.mark.asyncio
    async def test_degenerate_no_mapping_result_is_rejected(self):
        """Ontop's no-mapping "SELECT 1 AS uselessVariable" must never win.

        It is syntactically valid, returns a row, and was observed carrying
        confidence 0.73, so neither the row count nor the confidence floor
        catches it. Only its translation does: it reads no table.
        """
        degenerate = _make_result("ontop", confidence=0.95)
        _make_placeholder(degenerate)
        o = _make_strategy("ontop", result=degenerate)
        n = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.3))
        tier = StructuredQueryTier(strategies=[o, n])

        res = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="best")
        assert res is not None
        assert res.strategy_name == "nl_to_sql"

    @pytest.mark.asyncio
    async def test_all_degenerate_falls_through_to_tier3(self):
        degenerate = _make_result("ontop", confidence=0.9)
        _make_placeholder(degenerate)
        o = _make_strategy("ontop", result=degenerate)
        tier = StructuredQueryTier(strategies=[o])

        res = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="best")
        assert res is None

    @pytest.mark.asyncio
    async def test_best_keeps_ontop_s_answer_to_a_yes_or_no_question_about_a_mapped_class(self):
        """The ASK reads the class's table, so it is an answer, although its SQL selects uselessVariable."""
        n = _make_strategy("nl_to_sql", result=None)
        tier = StructuredQueryTier(strategies=[_ontop_over(_ASK_OVER_ORDERS, [{"uselessvariable": 1}]), n])

        res = await tier.resolve("Is there any order?", "ns", StrategyContext(trace=TraceCollector()), option="best")
        assert res is not None
        assert (res.strategy_name, res.rows) == ("ontop", [{"uselessvariable": 1}])

    @pytest.mark.asyncio
    async def test_a_declined_strategy_is_never_the_winner(self):
        n = _make_strategy("nl_to_sql", result=StrategyDeclined("nl_to_sql"))
        o = _make_strategy("ontop", result=_make_result("ontop", confidence=0.6))
        tier = StructuredQueryTier(strategies=[o, n])

        res = await tier.resolve("query", "ns", StrategyContext(trace=TraceCollector()), option="best")
        assert res is not None
        assert res.strategy_name == "ontop"

    @pytest.mark.asyncio
    async def test_all_declined_falls_through_to_tier3_and_says_why(self):
        n = _make_strategy("nl_to_sql", result=StrategyDeclined("nl_to_sql"))
        o = _make_strategy("ontop", result=StrategyDeclined("ontop"))
        tier = StructuredQueryTier(strategies=[o, n])

        ctx = StrategyContext(trace=TraceCollector())
        res = await tier.resolve("query", "ns", ctx, option="best")

        assert res is None
        assert sorted((s.step, s.detail["reason"]) for s in ctx.trace.steps) == [
            ("t2.sql.failed", "cannot_answer"),
            ("t2.vkg.failed", "cannot_answer"),
        ]

    @pytest.mark.asyncio
    async def test_parallel_trace_names_each_rejection_reason(self):
        degenerate = _make_result("ontop", confidence=0.9)
        _make_placeholder(degenerate)
        o = _make_strategy("ontop", result=degenerate)
        n = _make_strategy("nl_to_sql", result=_make_empty_result("nl_to_sql", confidence=0.05))
        tier = StructuredQueryTier(strategies=[n, o])
        ctx = StrategyContext(trace=TraceCollector())

        assert await tier.resolve("query", "ns", ctx, option="best") is None

        reasons = {s.detail["strategy"]: s.detail["reason"] for s in ctx.trace.steps if s.status == "failed"}
        assert reasons == {"ontop": "degenerate_no_mapping", "nl_to_sql": "empty_low_confidence"}

    @pytest.mark.asyncio
    async def test_ignores_exceptions(self):
        s1 = _make_strategy("a", error=RuntimeError("oops"))
        s2 = _make_strategy("b", result=_make_result("b"))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is not None
        assert result.strategy_name == "b"

    @pytest.mark.asyncio
    async def test_all_fail_returns_none(self):
        s1 = _make_strategy("a", error=RuntimeError("fail"))
        s2 = _make_strategy("b", result=None)
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is None

    @pytest.mark.asyncio
    async def test_access_denied_propagates(self):
        s1 = _make_strategy("a", error=AccessDeniedError("denied"))
        s2 = _make_strategy("b", result=_make_result("b"))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        with pytest.raises(AccessDeniedError):
            await tier.resolve("query", "ns", ctx, option="best")

    @pytest.mark.asyncio
    async def test_prefers_rows_over_low_confidence_empty(self):
        """A LOW-confidence empty (below the floor) is filtered out, so a result
        that actually returned rows wins even at lower confidence. (A confident
        empty is a valid 'no data' answer and is covered separately.)"""
        empty_low = _make_empty_result("a", confidence=0.1)
        rows_mid = _make_result("b", confidence=0.4)
        tier = StructuredQueryTier(
            strategies=[_make_strategy("a", result=empty_low), _make_strategy("b", result=rows_mid)]
        )

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is not None
        assert result.strategy_name == "b"

    @pytest.mark.asyncio
    async def test_all_low_confidence_empty_returns_none(self):
        """When every parallel candidate is a low-confidence empty, fall through
        (return None) so the orchestrator can try Tier 3."""
        s1 = _make_strategy("a", result=_make_empty_result("a", confidence=0.1))
        s2 = _make_strategy("b", result=_make_empty_result("b", confidence=0.05))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is None

    @pytest.mark.asyncio
    async def test_confident_empty_accepted_in_parallel(self):
        """A confident empty result is a valid 'no data' answer even in parallel mode."""
        s1 = _make_strategy("a", result=_make_empty_result("a", confidence=0.85))
        tier = StructuredQueryTier(strategies=[s1])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("query", "ns", ctx, option="best")

        assert result is not None
        assert result.strategy_name == "a"
        assert result.row_count == 0

    @pytest.mark.asyncio
    async def test_winner_trace_steps_merged_into_caller(self):
        """The winning parallel strategy's trace steps are replayed into the
        caller's trace (with parallel_group/wall_ms preserved)."""
        winner = _make_result("ontop", confidence=0.9)

        # The strategy records steps into ITS OWN context.trace during resolve;
        # simulate that by having the mock populate the per-strategy trace.
        async def _resolve_with_steps(_q, _ns, ctx):
            ctx.trace.record("t2.vkg.translate", "success", 200, detail="confidence=0.9")
            ctx.trace.record("t2.vkg.execute", "success", 120, detail={"rowCount": 1})
            return winner

        ontop = _make_strategy("ontop")
        ontop.resolve = AsyncMock(side_effect=_resolve_with_steps)
        tier = StructuredQueryTier(strategies=[ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="best")

        assert result is not None
        merged = {s.step for s in ctx.trace.steps}
        assert "t2.vkg.translate" in merged
        assert "t2.vkg.execute" in merged
        # The synthetic strategy-selected marker is also emitted.
        assert "t2.strategy_selected" in merged


@pytest.mark.unit
class TestStrategySelection:
    def test_option_ontop_selects_only_ontop(self):
        s1 = _make_strategy("ontop", result=_make_result("ontop"))
        s2 = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql"))
        tier = StructuredQueryTier(strategies=[s1, s2])

        selected = tier._strategies_for("ontop")
        assert len(selected) == 1
        assert selected[0].name == "ontop"

    @pytest.mark.parametrize(
        ("case_s1", "case_s2", "case_selected", "expected", "case_expected"),
        [
            pytest.param(
                "ontop", "nl_to_sql", "nl_to_sql_first", "nl_to_sql", "ontop", id="option_nl_to_sql_first_reorders"
            ),
            pytest.param("ontop", "nl_to_sql", "_default", "ontop", "nl_to_sql", id="option_default_preserves_order"),
            pytest.param("nl_to_sql", "ontop", "ontop_first", "ontop", "nl_to_sql", id="option_ontop_first_reorders"),
        ],
    )
    def test_option_nl_to_sql_first_reorders_cases(self, case_s1, case_s2, case_selected, expected, case_expected):
        s1 = _make_strategy(case_s1)
        s2 = _make_strategy(case_s2)
        tier = StructuredQueryTier(strategies=[s1, s2])

        selected = tier._strategies_for(case_selected)
        assert [s.name for s in selected] == [expected, case_expected]

    def test_option_nl_to_sql_selects_only_nl_to_sql(self):
        s1 = _make_strategy("ontop")
        s2 = _make_strategy("nl_to_sql")
        tier = StructuredQueryTier(strategies=[s1, s2])

        selected = tier._strategies_for("nl_to_sql")
        assert [s.name for s in selected] == ["nl_to_sql"]

    def test_option_best_keeps_all_strategies(self):
        s1 = _make_strategy("ontop")
        s2 = _make_strategy("nl_to_sql")
        tier = StructuredQueryTier(strategies=[s1, s2])

        selected = tier._strategies_for("best")
        assert {s.name for s in selected} == {"ontop", "nl_to_sql"}

    def test_unknown_strategy_returns_empty_list(self):
        s1 = _make_strategy("ontop")
        tier = StructuredQueryTier(strategies=[s1])

        selected = tier._strategies_for("nl_to_sql")
        assert len(selected) == 0


@pytest.mark.unit
class TestStrategyExecutionByOption:
    """Verify each option drives the right strategies end-to-end (selection +
    sequential/parallel execution), using realistic two-strategy registries."""

    @pytest.mark.asyncio
    async def test_nl_to_sql_first_uses_nl_to_sql_when_it_succeeds(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        ontop = _make_strategy("ontop", result=_make_result("ontop", confidence=0.99))
        tier = StructuredQueryTier(strategies=[ontop, nl])  # registry order shouldn't matter

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="nl_to_sql_first")

        assert result.strategy_name == "nl_to_sql"
        ontop.resolve.assert_not_awaited()  # never reached — nl_to_sql won first

    @pytest.mark.asyncio
    async def test_nl_to_sql_first_falls_back_to_ontop(self):
        nl = _make_strategy("nl_to_sql", result=None)  # nl_to_sql misses
        ontop = _make_strategy("ontop", result=_make_result("ontop", confidence=0.7))
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="nl_to_sql_first")

        assert result.strategy_name == "ontop"
        nl.resolve.assert_awaited_once()
        ontop.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_ontop_first_uses_ontop_when_it_succeeds(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql"))
        ontop = _make_strategy("ontop", result=_make_result("ontop"))
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="ontop_first")

        assert result.strategy_name == "ontop"
        nl.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ontop_first_falls_back_to_nl_to_sql(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql"))
        ontop = _make_strategy("ontop", result=None)  # ontop misses
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="ontop_first")

        assert result.strategy_name == "nl_to_sql"

    @pytest.mark.asyncio
    async def test_ontop_only_never_runs_nl_to_sql(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql"))
        ontop = _make_strategy("ontop", result=None)  # ontop misses → no fallback
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="ontop")

        assert result is None  # pinned to ontop, which missed
        nl.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_nl_to_sql_only_never_runs_ontop(self):
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql"))
        ontop = _make_strategy("ontop", result=_make_result("ontop"))
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="nl_to_sql")

        assert result.strategy_name == "nl_to_sql"
        ontop.resolve.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_best_runs_both_and_precedence_wins(self):
        """`best` runs both strategies; the fixed precedence picks the winner."""
        nl = _make_strategy("nl_to_sql", result=_make_result("nl_to_sql", confidence=0.6))
        ontop = _make_strategy("ontop", result=_make_result("ontop", confidence=0.9))
        tier = StructuredQueryTier(strategies=[nl, ontop])

        ctx = StrategyContext(trace=TraceCollector())
        result = await tier.resolve("q", "ns", ctx, option="best")

        assert result.strategy_name == "nl_to_sql"
        nl.resolve.assert_awaited_once()
        ontop.resolve.assert_awaited_once()


@pytest.mark.unit
class TestStrategyContext:
    @pytest.mark.asyncio
    async def test_context_passed_to_strategies(self):
        s1 = _make_strategy("a", result=_make_result("a"))
        tier = StructuredQueryTier(
            strategies=[s1],
        )

        ctx = StrategyContext(
            embedding=[0.1, 0.2],
            profile={"userId": "test-user"},
            options={"maxResults": 500},
            trace=TraceCollector(),
        )
        await tier.resolve("test query", "demo-ns", ctx)

        call_args = s1.resolve.call_args
        assert call_args.args == ("test query", "demo-ns", ctx)


@pytest.mark.unit
class TestResolveStrategySelection:
    def test_explicit_strategy_option(self):
        assert Orchestrator._resolve_strategy_selection({"strategy": "ontop"}, None) == "ontop"
        assert Orchestrator._resolve_strategy_selection({"strategy": "nl_to_sql"}, None) == "nl_to_sql"
        assert Orchestrator._resolve_strategy_selection({"strategy": "best"}, None) == "best"
        assert Orchestrator._resolve_strategy_selection({"strategy": "ontop_first"}, None) == "ontop_first"
        assert Orchestrator._resolve_strategy_selection({"strategy": "nl_to_sql_first"}, None) == "nl_to_sql_first"
        assert Orchestrator._resolve_strategy_selection({"strategy": "deep-reasoning"}, None) == "deep-reasoning"

    def test_deprecated_agentic_pin_resolves_to_deep_reasoning(self):
        """The pre-rename spelling must still resolve to an explicit pin.

        This is the silent-downgrade guard. Unlike ``options.mode``, an unknown
        ``options.strategy`` does NOT 400 — it drops out of
        ``_EXPLICIT_STRATEGY_OPTIONS`` and returns ``DEFAULT_STRATEGY``, so without
        the alias a caller pinning ``"agentic"`` would quietly run the cheap
        nl_to_sql_first chain and never reach the agent.
        """
        assert Orchestrator._resolve_strategy_selection({"strategy": "agentic"}, None) == "deep-reasoning"
        assert Orchestrator._has_explicit_strategy({"strategy": "agentic"}) is True

    def test_unknown_strategy_is_not_an_explicit_pin(self):
        assert Orchestrator._has_explicit_strategy({"strategy": "turbo"}) is False
        assert Orchestrator._resolve_strategy_selection({"strategy": "turbo"}, None) == "nl_to_sql_first"

    def test_nl_to_sparql_is_an_explicit_pin(self):
        assert Orchestrator._has_explicit_strategy({"strategy": "nl_to_sparql"}) is True
        assert Orchestrator._resolve_strategy_selection({"strategy": "nl_to_sparql"}, 3) == "nl_to_sparql"

    def test_tier_override_2_maps_to_default_strategy(self):
        assert Orchestrator._resolve_strategy_selection({}, 2) == "nl_to_sql_first"

    def test_tier_override_1_skips(self):
        assert Orchestrator._resolve_strategy_selection({}, 1) is None

    def test_tier_override_3_skips(self):
        assert Orchestrator._resolve_strategy_selection({}, 3) is None

    def test_no_override_defaults_to_namespace_default(self):
        assert Orchestrator._resolve_strategy_selection({}, None) == "nl_to_sql_first"

    def test_start_tier_beyond_2_skips(self):
        assert Orchestrator._resolve_strategy_selection({"startTier": 3}, None) is None

    def test_explicit_strategy_overrides_tier_override(self):
        assert Orchestrator._resolve_strategy_selection({"strategy": "nl_to_sql"}, 2) == "nl_to_sql"


@pytest.mark.unit
class TestOrchestratorWithStrategy:
    def _make_orchestrator_with_strategy(self, strategy_result: StrategyResult | None = None, name: str = "nl_to_sql"):
        """Build an orchestrator with a structured_query_tier whose one strategy, ``name``, returns the given result."""
        from coa_serve.tier1.metric_resolver import MetricMatch
        from coa_serve.tier3.knowledge_retriever import Tier3Result

        metric_resolver = AsyncMock()
        metric_resolver.match.return_value = MetricMatch(found=False)

        knowledge_retriever = AsyncMock()
        knowledge_retriever.lexical_enabled = False
        knowledge_retriever.resolve.return_value = Tier3Result(
            synthesized_answer="Fallback.",
            supporting_content=(),
            graph_context=(),
            confidence=0.5,
            trace_steps=(),
        )

        mock_strategy = _make_strategy(name, result=strategy_result)
        structured_tier = StructuredQueryTier(
            strategies=[mock_strategy],
        )

        orch = Orchestrator(
            metric_resolver=metric_resolver,
            knowledge_retriever=knowledge_retriever,
            structured_query_tier=structured_tier,
            query_executor=AsyncMock(),
            bedrock_client=None,
        )
        return orch, mock_strategy

    @pytest.mark.asyncio
    async def test_strategy_tier_produces_response(self):
        from coa_serve.models import InvokeRequest, InvokeResponse

        result = _make_result("nl_to_sql", confidence=0.85, rows=[{"count": 42}])
        orch, strategy = self._make_orchestrator_with_strategy(result)

        request = InvokeRequest(query="How many orders?", namespace="demo")
        response = await orch.resolve(request)

        assert isinstance(response, InvokeResponse)
        assert response.result.result_rows == [{"count": 42}]
        strategy.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_strategy_tier_falls_through_to_tier3(self):
        from coa_serve.models import InvokeRequest

        orch, strategy = self._make_orchestrator_with_strategy(None)

        request = InvokeRequest(query="What is the data model?", namespace="demo")
        response = await orch.resolve(request)

        assert response.result.tier == 3
        assert response.result.synthesized_answer == "Fallback."

    @pytest.mark.asyncio
    async def test_tier_override_2_with_strategy_raises_no_result(self):
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(None)

        request = InvokeRequest(query="test", namespace="demo", options={"tierOverride": 2})
        # A pinned Tier-2 strategy miss is a 404 NoResultError, not a ValueError (500).
        with pytest.raises(NoResultError) as exc_info:
            await orch.resolve(request)
        assert exc_info.value.status_code == 404
        assert exc_info.value.tier == 2

    @pytest.mark.asyncio
    async def test_strategy_nl_to_sql_pinned_falls_to_tier3_on_failure(self):
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(None)

        request = InvokeRequest(query="test", namespace="demo", options={"strategy": "nl_to_sql"})
        response = await orch.resolve(request)
        assert response.result.tier == 3

    @pytest.mark.asyncio
    async def test_a_question_pinned_to_ontop_and_tier_2_gets_the_placeholder_row(self):
        """Nothing can run after Ontop here, so its placeholder is the answer, as before.

        The workshop's REST notebook asks with strategy="ontop" and tierOverride=2 and reads
        uselessVariable in queryUsed as a degraded answer; a 404 would end its cell.
        """
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(_make_placeholder(), name="ontop")

        trace = TraceCollector()
        request = InvokeRequest(query="test", namespace="demo", options={"strategy": "ontop", "tierOverride": 2})
        response = await orch.resolve(request, trace=trace)

        assert response.result.tier == 2
        assert response.result.result_rows == [{"uselessVariable": "1"}]
        assert "t2.vkg.failed" not in [s.step for s in trace.steps]

    @pytest.mark.asyncio
    async def test_a_question_pinned_to_ontop_and_tier_1_gets_the_placeholder_row(self):
        """tierOverride 1 with a strategy runs Tier 2 after a Tier 1 miss and never Tier 3, so nothing follows Ontop."""
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(_make_placeholder(), name="ontop")

        trace = TraceCollector()
        request = InvokeRequest(query="test", namespace="demo", options={"strategy": "ontop", "tierOverride": 1})
        response = await orch.resolve(request, trace=trace)

        assert response.result.tier == 2
        assert response.result.result_rows == [{"uselessVariable": "1"}]
        assert "t2.vkg.failed" not in [s.step for s in trace.steps]

    @pytest.mark.asyncio
    async def test_best_pinned_to_tier_2_gets_no_result_for_the_placeholder(self):
        """best drops the placeholder even when nothing runs after Tier 2, as it did before the chain skipped it."""
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(_make_placeholder(), name="ontop")

        request = InvokeRequest(query="test", namespace="demo", options={"strategy": "best", "tierOverride": 2})
        with pytest.raises(NoResultError):
            await orch.resolve(request)

    @pytest.mark.asyncio
    async def test_a_question_pinned_to_ontop_asks_tier3_after_the_placeholder(self):
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(_make_placeholder(), name="ontop")

        request = InvokeRequest(query="test", namespace="demo", options={"strategy": "ontop"})
        response = await orch.resolve(request)

        assert response.result.tier == 3
        assert response.result.synthesized_answer == "Fallback."

    @pytest.mark.asyncio
    async def test_the_default_chain_asks_tier3_after_the_placeholder(self):
        from coa_serve.models import InvokeRequest

        orch, strategy = self._make_orchestrator_with_strategy(_make_placeholder(), name="ontop")

        trace = TraceCollector()
        response = await orch.resolve(InvokeRequest(query="test", namespace="demo"), trace=trace)

        assert response.result.tier == 3
        strategy.resolve.assert_awaited_once()
        assert [s.detail.get("reason") for s in trace.steps if s.step == "t2.vkg.failed"] == ["degenerate_no_mapping"]

    @pytest.mark.asyncio
    async def test_the_default_chain_asks_tier3_when_tier2_declines(self):
        """A question about a term no table maps: Tier 2 declines, so Tier 3 (documents) answers it."""
        from coa_serve.models import InvokeRequest

        orch, strategy = self._make_orchestrator_with_strategy(StrategyDeclined("nl_to_sql"))

        trace = TraceCollector()
        response = await orch.resolve(InvokeRequest(query="test", namespace="demo"), trace=trace)

        assert response.result.tier == 3
        assert response.result.synthesized_answer == "Fallback."
        strategy.resolve.assert_awaited_once()
        assert [s.detail for s in trace.steps if s.step == "t2.sql.failed"] == [
            {"strategy": "nl_to_sql", "reason": "cannot_answer"}
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["nl_to_sql", "ontop"])
    async def test_a_strategy_pinned_to_tier_2_that_declines_gets_no_result(self, name):
        from coa_serve.models import InvokeRequest

        orch, _ = self._make_orchestrator_with_strategy(StrategyDeclined(name), name=name)

        request = InvokeRequest(query="test", namespace="demo", options={"strategy": name, "tierOverride": 2})
        with pytest.raises(NoResultError) as exc_info:
            await orch.resolve(request)
        assert exc_info.value.status_code == 404
        assert exc_info.value.tier == 2


@pytest.mark.unit
class TestModelIdPropagation:
    @pytest.mark.asyncio
    async def test_parallel_context_preserves_declined_metric(self):
        """The parallel path rebuilds StrategyContext field-by-field, so a new field
        is silently dropped unless copied. Without this, a namespace running
        strategies in parallel loses the governed definition the sequential path
        gets."""
        s1 = _make_strategy("a", result=_make_result("a", confidence=0.6))
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(strategies=[s1, s2])

        declined = DeclinedMetricContext(
            metric_id="demo:revenue",
            metric_name="revenue",
            sql_template="SELECT sum(amount) FROM orders",
            unhandled_qualifier="last quarter",
        )
        ctx = StrategyContext(trace=TraceCollector(), declined_metric=declined)
        await tier.resolve("query", "ns", ctx, option="best")

        for strategy in [s1, s2]:
            call_ctx = strategy.resolve.call_args.args[2]
            assert call_ctx.declined_metric is declined

    @pytest.mark.asyncio
    async def test_parallel_context_preserves_model_id(self):
        """Verify _resolve_parallel copies model_id into per-strategy contexts."""
        s1 = _make_strategy("a", result=_make_result("a", confidence=0.6))
        s2 = _make_strategy("b", result=_make_result("b", confidence=0.9))
        tier = StructuredQueryTier(strategies=[s1, s2])

        ctx = StrategyContext(
            trace=TraceCollector(),
            model_id="us.anthropic.claude-haiku-4-5",
        )
        await tier.resolve("query", "ns", ctx, option="best")

        for strategy in [s1, s2]:
            call_ctx = strategy.resolve.call_args.args[2]
            assert call_ctx.model_id == "us.anthropic.claude-haiku-4-5"


def _backend_strategy(name, *backends):
    strategy = _make_strategy(name)
    strategy.supported_backends = frozenset(backends)
    return strategy


@pytest.mark.unit
class TestBackendStrategySelection:
    """Fallback chains keep only strategies serving one of the namespace's backends."""

    SQL = StructuredBackend.SQL
    GRAPH = StructuredBackend.RDF_SPARQL

    def _tier(self):
        # The order main.py registers them in: NL→SPARQL is inserted before Ontop.
        return StructuredQueryTier(
            strategies=[
                _backend_strategy(StrategyOption.NL_TO_SPARQL, self.GRAPH),
                _backend_strategy(StrategyOption.ONTOP, self.SQL),
                _backend_strategy(StrategyOption.NL_TO_SQL, self.SQL),
            ]
        )

    def _names(self, option, backends):
        return [s.name for s in self._tier()._strategies_for(option, backends)]

    @pytest.mark.parametrize(
        "option", [StrategyOption.BEST, StrategyOption.NL_TO_SQL_FIRST, StrategyOption.ONTOP_FIRST]
    )
    def test_sql_only_namespace_never_runs_the_graph_strategy(self, option):
        assert StrategyOption.NL_TO_SPARQL not in self._names(option, frozenset({self.SQL}))

    @pytest.mark.parametrize(
        "option", [StrategyOption.BEST, StrategyOption.NL_TO_SQL_FIRST, StrategyOption.ONTOP_FIRST]
    )
    def test_graph_only_namespace_runs_only_the_graph_strategy(self, option):
        assert self._names(option, frozenset({self.GRAPH})) == [StrategyOption.NL_TO_SPARQL]

    def test_mixed_namespace_runs_sparql_before_ontop(self):
        mixed = frozenset({self.SQL, self.GRAPH})
        assert self._names(StrategyOption.NL_TO_SQL_FIRST, mixed) == [
            StrategyOption.NL_TO_SQL,
            StrategyOption.NL_TO_SPARQL,
            StrategyOption.ONTOP,
        ]
        assert self._names(StrategyOption.BEST, mixed) == [
            StrategyOption.NL_TO_SPARQL,
            StrategyOption.ONTOP,
            StrategyOption.NL_TO_SQL,
        ]

    def test_unspecified_backends_mean_sql(self):
        assert StrategyOption.NL_TO_SPARQL not in self._names(StrategyOption.BEST, None)

    def test_a_pin_is_honoured_whatever_the_backends(self):
        assert self._names(StrategyOption.NL_TO_SPARQL, frozenset({self.SQL})) == [StrategyOption.NL_TO_SPARQL]
        assert self._names(StrategyOption.ONTOP, frozenset({self.GRAPH})) == [StrategyOption.ONTOP]

    def test_a_namespace_with_no_structured_backend_runs_nothing(self):
        assert self._names(StrategyOption.BEST, frozenset()) == []

    def test_a_strategy_is_kept_only_for_the_backends_it_declares(self):
        sql_only = _make_strategy("sql-only")
        tier = StructuredQueryTier(strategies=[sql_only])
        assert tier._strategies_for(StrategyOption.BEST, frozenset({self.SQL})) == [sql_only]
        assert tier._strategies_for(StrategyOption.BEST, frozenset({self.GRAPH})) == []

    async def test_resolve_threads_the_backends(self):
        sparql = _backend_strategy(StrategyOption.NL_TO_SPARQL, self.GRAPH)
        sparql.resolve = AsyncMock(return_value=_make_result(StrategyOption.NL_TO_SPARQL))
        sql = _backend_strategy(StrategyOption.NL_TO_SQL, self.SQL)
        tier = StructuredQueryTier(strategies=[sql, sparql])
        result = await tier.resolve(
            "q",
            "ns",
            StrategyContext(),
            option=StrategyOption.NL_TO_SQL_FIRST,
            structured_backends=frozenset({self.GRAPH}),
        )
        assert result.strategy_name == StrategyOption.NL_TO_SPARQL
        sql.resolve.assert_not_awaited()

    def test_sparql_ranks_between_nl_to_sql_and_ontop_on_a_tie(self):
        from coa_serve.tier2.strategy import _strategy_precedence

        assert (
            _strategy_precedence(StrategyOption.NL_TO_SQL)
            < _strategy_precedence(StrategyOption.NL_TO_SPARQL)
            < _strategy_precedence(StrategyOption.ONTOP)
        )

    def test_real_strategies_declare_their_backends(self):
        from coa_serve.tier2.nl_to_sql.agentic_strategy import AgenticStrategy
        from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
        from coa_serve.tier2.ontop.strategy import OntopStrategy
        from coa_serve.tier2.sparql.strategy import SparqlStrategy

        assert OntopStrategy.supported_backends == {self.SQL}
        assert NLtoSQLStrategy.supported_backends == {self.SQL}
        assert AgenticStrategy.supported_backends == {self.SQL}
        assert SparqlStrategy.supported_backends == {self.GRAPH}


@pytest.mark.unit
class TestAgenticStrategySelection:
    """The DEEP_REASONING arm is opt-in: it runs ONLY when pinned, never as a fallback."""

    def _tier(self):
        return StructuredQueryTier(
            strategies=[
                _make_strategy(StrategyOption.ONTOP),
                _make_strategy(StrategyOption.NL_TO_SQL),
                _make_strategy(StrategyOption.DEEP_REASONING),
            ]
        )

    def test_nl_to_sparql_pin_selects_only_the_graph_strategy(self):
        tier = StructuredQueryTier(
            strategies=[
                _make_strategy(StrategyOption.ONTOP),
                _make_strategy(StrategyOption.NL_TO_SQL),
                _make_strategy(StrategyOption.NL_TO_SPARQL),
            ]
        )
        picked = tier._strategies_for(StrategyOption.NL_TO_SPARQL)
        assert [s.name for s in picked] == [StrategyOption.NL_TO_SPARQL]

    def test_nl_to_sparql_pin_without_the_strategy_registered_selects_nothing(self):
        """Flag off: the pin must not fall through to the SQL chain."""
        assert self._tier()._strategies_for(StrategyOption.NL_TO_SPARQL) == []

    def test_deep_reasoning_pin_selects_only_deep_reasoning(self):
        picked = self._tier()._strategies_for(StrategyOption.DEEP_REASONING)
        assert [s.name for s in picked] == [StrategyOption.DEEP_REASONING]

    def test_deprecated_agentic_pin_still_selects_the_agent(self):
        """The pre-rename spelling must not fall through to the fallback chain.

        Fails if the alias is dropped: ``"agentic"`` stops matching any branch in
        ``_strategies_for`` and lands on ``fallback``, which deliberately EXCLUDES
        the agent — so a caller pinning it would silently get ontop + nl_to_sql
        instead, with no error.
        """
        picked = self._tier()._strategies_for("agentic")
        assert [s.name for s in picked] == [StrategyOption.DEEP_REASONING]

    def test_strategy_values_are_wire_stable(self):
        """These strings are the public API (options.strategy); pinning guards a rename."""
        assert StrategyOption.DEEP_REASONING == "deep-reasoning"
        assert LEGACY_STRATEGY_ALIASES == {"agentic": StrategyOption.DEEP_REASONING}

    def test_normalize_tolerates_non_string_input(self):
        """``options`` is caller-controlled; an unhashable value must not raise."""
        assert normalize_strategy_option(["explore_graph"]) == ["explore_graph"]
        assert normalize_strategy_option(None) is None

    def test_deep_reasoning_excluded_from_nl_to_sql_first_fallback(self):
        picked = self._tier()._strategies_for(StrategyOption.NL_TO_SQL_FIRST)
        names = [s.name for s in picked]
        assert StrategyOption.DEEP_REASONING not in names
        assert names[0] == StrategyOption.NL_TO_SQL  # matching strategy moves to front

    def test_deep_reasoning_excluded_from_ontop_first_fallback(self):
        picked = self._tier()._strategies_for(StrategyOption.ONTOP_FIRST)
        names = [s.name for s in picked]
        assert StrategyOption.DEEP_REASONING not in names
        assert names[0] == StrategyOption.ONTOP

    def test_deep_reasoning_excluded_from_best(self):
        picked = self._tier()._strategies_for(StrategyOption.BEST)
        assert StrategyOption.DEEP_REASONING not in [s.name for s in picked]


@pytest.mark.unit
class TestSmithyQueryStrategyParity:
    """The advertised contract and the honoured values must not drift apart.

    An advertised value serve does not honour silently resolves to
    ``DEFAULT_STRATEGY``; a strategy the contract cannot express is unreachable
    from REST or MCP.

    Parsing the model file is deliberate: comparing against the *generated* client
    would only prove codegen ran, not that the source of truth agrees with the
    runtime enum.
    """

    @staticmethod
    def _smithy_enum_values() -> set[str]:
        import re
        from pathlib import Path

        # tests/unit/ -> tests/ -> context-manager/ -> packages/ -> repo root
        repo_root = Path(__file__).resolve().parents[4]
        model = repo_root / "models" / "src" / "main" / "smithy" / "serve.smithy"
        assert model.is_file(), f"Smithy model not found at {model}"
        text = model.read_text()
        match = re.search(r"enum QueryStrategy \{(.*?)\n\}", text, re.DOTALL)
        assert match, "enum QueryStrategy not found in serve.smithy"
        return set(re.findall(r'=\s*"([^"]+)"', match.group(1)))

    def test_enum_matches_strategy_option_exactly(self):
        declared = self._smithy_enum_values()
        runtime = {option.value for option in StrategyOption}
        assert declared == runtime, (
            f"Smithy QueryStrategy and StrategyOption disagree.\n"
            f"  advertised but not honoured: {sorted(declared - runtime)}\n"
            f"  honoured but not advertised: {sorted(runtime - declared)}"
        )

    def test_every_declared_value_is_an_explicit_pin(self):
        """Each contract value must survive normalisation into the pin set.

        A value that normalises to something outside
        ``_EXPLICIT_STRATEGY_OPTIONS`` would be accepted at the edge and then
        silently ignored — worse than rejecting it.
        """
        for value in sorted(self._smithy_enum_values()):
            normalised = normalize_strategy_option(value)
            assert normalised in Orchestrator._EXPLICIT_STRATEGY_OPTIONS, (
                f"{value!r} is advertised on the contract but is not an explicit pin; "
                f"it would silently fall back to DEFAULT_STRATEGY"
            )

    def test_coa_common_allowed_set_matches_too(self):
        """The data-layer validates against ``coa_common.QUERY_STRATEGIES``.

        That is a third copy of the same set — it exists because the Lambda depends
        only on ``coa-common``, so it cannot import the generated enum or
        ``StrategyOption`` without adding an undeclared runtime dependency. All three
        must agree or the REST edge starts rejecting values serve honours (or
        accepting ones it does not).
        """
        from coa_common.constants import QUERY_STRATEGIES

        declared = self._smithy_enum_values()
        runtime = {option.value for option in StrategyOption}
        assert set(QUERY_STRATEGIES) == declared == runtime, (
            f"three-way drift.\n"
            f"  smithy:      {sorted(declared)}\n"
            f"  StrategyOption: {sorted(runtime)}\n"
            f"  coa_common:  {sorted(QUERY_STRATEGIES)}"
        )

    def test_default_strategy_is_itself_selectable(self):
        """A caller must be able to ask for the default explicitly, so that
        'no opinion' and 'deliberately the default' are distinguishable in a trace."""
        from coa_serve.tier2.strategy import DEFAULT_STRATEGY

        assert DEFAULT_STRATEGY.value in self._smithy_enum_values()


# ── Engine-rejection failure category ─────────────────────────────────────

# What Athena returns for a federated table or column name it cannot address.
_GLUE_FEDERATION_ERROR = (
    "Athena query FAILED: HIVE_METASTORE_ERROR: Unsupported Federation Resource - Invalid table or column names."
)


@pytest.mark.unit
class TestClassifyEngineError:
    def test_glue_federation_rejection_is_classified(self):
        assert classify_engine_error(RuntimeError(_GLUE_FEDERATION_ERROR)) == "FEDERATION_INVALID_IDENTIFIER"

    def test_timeout_and_other_errors_are_not_classified(self):
        assert classify_engine_error(TimeoutError("Athena query timed out after 30s")) is None
        assert classify_engine_error(RuntimeError("Athena query FAILED: SYNTAX_ERROR: line 1:8")) is None

    def test_other_unsupported_federation_resource_reasons_are_not_classified(self):
        # Only the identifier rejection is classified, not every federation error.
        assert (
            classify_engine_error(
                RuntimeError("HIVE_METASTORE_ERROR: Unsupported Federation Resource - Connection timed out")
            )
            is None
        )


def _failing_strategy(name: str, category: FailureCategory | None):
    """A strategy that sets the category on the context it is given, then misses."""
    strategy = _make_strategy(name)

    async def resolve(query, namespace, context):
        # Like production: a strategy that does not recognize the failure leaves
        # the category alone rather than clearing a sibling's.
        if category is not None:
            context.last_failure_category = category
        return None

    strategy.resolve = AsyncMock(side_effect=resolve)
    return strategy


@pytest.mark.unit
class TestAllFailedCarriesCategory:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("option", [StrategyOption.NL_TO_SQL, StrategyOption.NL_TO_SQL_FIRST, "best"])
    async def test_all_failed_records_category(self, option):
        tier = StructuredQueryTier(
            strategies=[_failing_strategy("nl_to_sql", "FEDERATION_INVALID_IDENTIFIER"), _failing_strategy("b", None)]
        )
        ctx = StrategyContext(trace=TraceCollector())

        assert await tier.resolve("query", "ns", ctx, option=option) is None

        failed = [(s.step, s.detail) for s in ctx.trace.steps if s.step == "t2.sql.failed"]
        assert failed == [("t2.sql.failed", {"failureCategory": "FEDERATION_INVALID_IDENTIFIER"})]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("option", [StrategyOption.NL_TO_SQL, "best"])
    async def test_all_failed_without_category_records_nothing(self, option):
        tier = StructuredQueryTier(strategies=[_failing_strategy("nl_to_sql", None), _failing_strategy("b", None)])
        ctx = StrategyContext(trace=TraceCollector())

        assert await tier.resolve("query", "ns", ctx, option=option) is None

        assert [s for s in ctx.trace.steps if s.step == "t2.sql.failed"] == []
