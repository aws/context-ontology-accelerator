# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The LLM matcher mode: a model proposes the intent, a deterministic grounder decides.

Independent of the spaCy mode — it shares only the matcher contract (``matcher.base``), the
IR (``metric_types``) and value grounding (``values``). The model never writes SQL: it
returns a :class:`ProposedIntent` over the governed catalog, and :class:`IntentGrounder`
turns it into the same ``ResolvedCall`` the spaCy mode produces, declining on anything the
catalog or the value index does not confirm.

Collaborators (each replaceable without touching the others):

- :class:`PromptBuilder` — catalog + question → prompt;
- :class:`IntentExtractor` — prompt → proposed intent (``LLMIntentExtractor`` over any ``LLMClient``);
- :class:`IntentGrounder` — proposed intent → ``ResolvedCall`` or decline.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import replace

import structlog

from coa_serve.exceptions import raised_at
from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.base import EntityQuestion, MatchDecline, MatchResult
from coa_serve.tier1.matcher.llm.catalog import CatalogMetric, MetricCatalog
from coa_serve.tier1.matcher.llm.extractor import IntentExtractor, LLMIntentExtractor
from coa_serve.tier1.matcher.llm.grounder import IntentGrounder
from coa_serve.tier1.matcher.llm.intent import ProposedCondition, ProposedFilter, ProposedIntent
from coa_serve.tier1.matcher.llm.prompt import PromptBuilder
from coa_serve.tier1.matcher.llm.reading import names_catalog_term
from coa_serve.tier1.matcher.shared_terms import shared_term_decline
from coa_serve.tier1.matcher.timing import MatchTiming, measuring, measuring_each, note_llm_matcher, note_model_call
from coa_serve.tier1.metric_types import MetricDefinition
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)


class LLMMatcher:
    """:class:`~coa_serve.tier1.matcher.base.Matcher` that asks a model, then grounds its answer."""

    # The model also names the subject the question counts or lists, so the route reads no parse for it, even for a
    # question declined before the model was asked.
    reads_subjects = True
    name = "llm"

    def __init__(self, extractor: IntentExtractor) -> None:
        """Bind the intent source (a model in production, a stub in tests)."""
        self._extractor = extractor

    async def match(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MatchResult:
        """Propose with the model, then ground deterministically; any unconfirmed part declines."""
        if getattr(values, "incomplete_classes", ()):
            return await _read_by_trigger(question, definitions, values, language)
        note_llm_matcher()
        catalog = self._askable(question, definitions, values, language)
        if isinstance(catalog, MatchDecline):
            return catalog
        return await self._read_one(question, catalog, values, language)

    async def match_many(
        self,
        question: str,
        entities: Sequence[EntityQuestion],
        language: str,
        timings: Sequence[MatchTiming],
    ) -> list[MatchResult]:
        """``match`` for every entity, with one model call for all the entities the model is asked about.

        Each entity is checked alone first, exactly as ``match`` checks it: one with unread value columns is read by
        the rule-based matcher, a term two of its definitions share or a question naming nothing it knows declines.
        None of those reaches the model. The rest are read in one call when there are several and the extractor can
        (``extract_entities``); every reading is then grounded against its own entity's catalog and values, so each
        entity's result is the call or decline ``match`` would give it. A grounding failure declines only its own
        entity (and is logged with its traceback): the other entities keep their results.
        """
        results: list[MatchResult | None] = [None] * len(entities)
        asked: list[tuple[int, MetricCatalog]] = []
        for i, (entity, timing) in enumerate(zip(entities, timings, strict=True)):
            if getattr(entity.values, "incomplete_classes", ()):
                with measuring(timing):
                    results[i] = await _read_by_trigger(question, entity.definitions, entity.values, language)
                continue
            with measuring(timing):
                note_llm_matcher()
                catalog = self._askable(question, entity.definitions, entity.values, language)
            if isinstance(catalog, MatchDecline):
                results[i] = catalog
            else:
                asked.append((i, catalog))
        extract_entities = getattr(self._extractor, "extract_entities", None)
        if len(asked) == 1 or extract_entities is None:
            for i, catalog in asked:
                with measuring(timings[i]):
                    try:
                        results[i] = await self._read_one(question, catalog, entities[i].values, language)
                    except Exception as e:  # a grounding failure: this entity declines, as in the shared read below
                        logger.warning(
                            "tier1_llm_matcher_ground_error",
                            entity=entities[i].entity,
                            error=type(e).__name__,
                            raised_at=raised_at(e),
                        )
                        results[i] = MatchDecline(f"grounding failed ({type(e).__name__})")
        elif asked:
            read = [(entities[i].entity, catalog, entities[i].values) for i, catalog in asked]
            called = time.perf_counter()
            with measuring_each([timings[i] for i, _ in asked]):
                try:
                    proposed = await extract_entities(question, read, language)
                except Exception as e:  # model-call boundary (throttling, outage): a decline, per the Matcher contract
                    logger.warning("tier1_llm_matcher_model_error", error=type(e).__name__)
                    proposed = MatchDecline(f"model call failed ({type(e).__name__})")
                finally:
                    note_model_call(called)
            if isinstance(proposed, MatchDecline):  # the whole read declined: every asked entity gets that decline
                for i, _ in asked:
                    results[i] = proposed
            else:
                readings = proposed.readings([entities[i].entity for i, _ in asked])
                for i, catalog in asked:
                    reading = readings[entities[i].entity]
                    if isinstance(reading, str):  # no usable reading for this entity: it declines, the others stand
                        results[i] = MatchDecline(reading, subjects=proposed.subjects)
                        continue
                    try:
                        results[i] = self._ground(question, catalog, entities[i].values, language, reading)
                    except Exception as e:  # one entity's grounding failing keeps the other entities' results
                        logger.warning(
                            "tier1_llm_matcher_ground_error",
                            entity=entities[i].entity,
                            error=type(e).__name__,
                            raised_at=raised_at(e),
                        )
                        results[i] = MatchDecline(f"grounding failed ({type(e).__name__})", subjects=proposed.subjects)
        missed = [entities[i].entity for i, r in enumerate(results) if r is None]
        if missed:  # every slot is filled above; fail here, not later in the caller's strict zip
            raise RuntimeError(f"no result for entities {missed}")
        return [r for r in results if r is not None]

    def _askable(
        self, question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
    ) -> MetricCatalog | MatchDecline:
        """The catalog to ask the model about, or why the model is not asked for these definitions."""
        catalog = MetricCatalog.from_definitions(definitions)
        if catalog is None:
            return MatchDecline("no fragment metrics")
        with lexicon.using(language):
            shared = shared_term_decline(question, catalog.space, catalog.phrases())
        if shared is not None:
            return shared  # a term two definitions say: no model reading settles it, so none is asked for
        if not names_catalog_term(question, catalog, values):
            # Nothing the catalog knows is named: decline without asking the model to stretch.
            return MatchDecline("the question names no catalog value or segment")
        return catalog

    async def _read_one(
        self, question: str, catalog: MetricCatalog, values: ValueResolver, language: str
    ) -> MatchResult:
        """Ask the model about one catalog, then ground its intent."""
        called = time.perf_counter()
        try:
            proposed = await self._extractor.extract(question, catalog, values, language)
        except Exception as e:  # model-call boundary (throttling, outage): a decline, per the Matcher contract
            logger.warning("tier1_llm_matcher_model_error", error=type(e).__name__)
            return MatchDecline(f"model call failed ({type(e).__name__})")
        finally:
            note_model_call(called)
        if isinstance(proposed, MatchDecline):
            return proposed
        return self._ground(question, catalog, values, language, proposed)

    @staticmethod
    def _ground(
        question: str, catalog: MetricCatalog, values: ValueResolver, language: str, proposed: ProposedIntent
    ) -> MatchResult:
        """The grounded call for ``proposed``, or its decline carrying what the model recognised."""
        with lexicon.using(language):  # the grounder reads the question's negation and number words in its language
            grounded = IntentGrounder(catalog, values, question).ground(proposed)
        if isinstance(grounded, MatchDecline):
            # What the model recognised still helps Tier 2 (as context, never as an answer).
            recognised = tuple(dict.fromkeys(c.metric for c in proposed.conditions if c.metric in catalog.metrics))
            return replace(grounded, metrics=recognised, subjects=proposed.subjects)
        return replace(grounded, matched_by="llm", subjects=proposed.subjects)


async def _read_by_trigger(
    question: str, definitions: Sequence[MetricDefinition], values: ValueResolver, language: str
) -> MatchResult:
    """The rule-based reading, for a value index that could not read every column.

    The question's explicit trigger supplies the class; a model's choice cannot rule out the unread columns.
    """
    from coa_serve.tier1.matcher.spacy import SpacyMatcher  # local: the spaCy mode imports this package's contract

    return await SpacyMatcher().match(question, definitions, values, language)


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
