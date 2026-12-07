# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The LLM matcher mode: a model proposes the intent, a deterministic grounder decides.

The model never writes SQL: it returns a :class:`ProposedIntent` over the governed catalog, and
:class:`IntentGrounder` turns it into the same ``ResolvedCall`` the spaCy mode produces,
declining on anything the catalog or the value index does not confirm.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import structlog

from coa_serve.tier1.matcher.base import MatchDecline, MatchResult
from coa_serve.tier1.matcher.llm.catalog import CatalogMetric, MetricCatalog
from coa_serve.tier1.matcher.llm.extractor import IntentExtractor, LLMIntentExtractor
from coa_serve.tier1.matcher.llm.grounder import IntentGrounder
from coa_serve.tier1.matcher.llm.intent import ProposedCondition, ProposedFilter, ProposedIntent
from coa_serve.tier1.matcher.llm.prompt import PromptBuilder
from coa_serve.tier1.matcher.llm.reading import names_catalog_term
from coa_serve.tier1.metric_types import MetricDefinition
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)


class LLMMatcher:
    """:class:`~coa_serve.tier1.matcher.base.Matcher` that asks a model, then grounds its answer."""

    name = "llm"

    def __init__(self, extractor: IntentExtractor) -> None:
        """Bind the intent source (a model in production, a stub in tests)."""
        self._extractor = extractor

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Propose with the model, then ground deterministically; any unconfirmed part declines."""
        catalog = MetricCatalog.from_definitions(definitions)
        if catalog is None:
            return MatchDecline("no fragment metrics")
        if not names_catalog_term(question, catalog, values):
            # Nothing the catalog knows is named: decline without asking the model to stretch.
            return MatchDecline("the question names no catalog value or segment")
        try:
            proposed = await self._extractor.extract(question, catalog, values, language)
        except Exception as e:  # model-call boundary (throttling, outage): a decline, per the Matcher contract
            logger.warning("tier1_llm_matcher_model_error", error=type(e).__name__)
            return MatchDecline(f"model call failed ({type(e).__name__})")
        if isinstance(proposed, MatchDecline):
            return proposed
        grounded = IntentGrounder(catalog, values, question).ground(proposed)
        if isinstance(grounded, MatchDecline):
            # What the model recognised still helps Tier 2 (as context, never as an answer).
            recognised = tuple(dict.fromkeys(c.metric for c in proposed.conditions if c.metric in catalog.metrics))
            return replace(grounded, metrics=recognised)
        return replace(grounded, matched_by="llm")


__all__ = [
    "CatalogMetric",
    "IntentExtractor",
    "IntentGrounder",
    "LLMIntentExtractor",
    "LLMMatcher",
    "MetricCatalog",
    "PromptBuilder",
    "ProposedCondition",
    "ProposedFilter",
    "ProposedIntent",
]
